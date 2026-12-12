"""Live mode: keeps both sources moving so incremental extraction has something to catch.

Every loop it:
  * creates new PENDING transactions (+ started/confirmed events)
  * resolves older pending ones -> success/failed   (Mongo updates: status, updated_at, status_history)
  * moves money in Postgres wallets                  (Postgres UPDATEs -> trigger bumps updated_at)
  * sometimes signs up a user / submits or reviews KYC

NOT deterministic on purpose: this is "the real world, now".
"""
from __future__ import annotations

import random
import time
import uuid
from datetime import datetime, timedelta, timezone

from generator import mongo_sink, postgres_sink
from generator.pricing import Pricing
from generator.world import (
    BANK_CODES, SYSTEM_REASONS, WAT, counterparty_kind, draw_amount, event_doc, is_stuck,
    make_user, masked_ref, min_kobo, ms, round_down, txn_doc, weighted,
)

SAMPLE_USERS_SQL = """
select u.id::text, w.id::text, u.signup_channel,
       coalesce((select max(k.tier) from core.kyc_records k
                 where k.user_id = u.id and k.status = 'approved'), 1)
from core.users u
join core.wallets w on w.user_id = u.id
where u.status = 'active'
order by random()
limit 300
"""


class Live:
    def __init__(self, sim: dict, pricing: Pricing, interval: float):
        self.sim, self.pricing, self.interval = sim, pricing, interval
        self.rng = random.Random()
        self.mix = sim["transaction_mix"]
        self.mix_weights = {k: v["weight"] for k, v in self.mix.items()}
        self.version = sorted(sim["app_releases"], key=lambda r: r["day"])[-1]["version"]
        self.conn = postgres_sink.connect()
        self.client, self.db = mongo_sink.connect()
        self.users: list[dict] = []

    # ---- helpers
    def _event(self, session, kind, client_ts, user_id, platform, props, now):
        return event_doc(event_id=str(uuid.uuid4()), user_id=user_id, session_id=session,
                         event_type=kind, platform=platform, app_version=self.version,
                         client_ts=ms(client_ts), received_at=now, properties=props,
                         network_type=weighted(self.rng, self.sim["schema_drift"]["values"]))

    def _sample_users(self) -> None:
        rows = self.conn.execute(SAMPLE_USERS_SQL).fetchall()
        self.users = [{"id": r[0], "wallet_id": r[1], "channel": r[2], "tier": r[3]} for r in rows]

    # ---- 1. new pending transactions
    def create_pending(self, now: datetime) -> int:
        rng, docs, events = self.rng, [], []
        for _ in range(rng.randint(2, 12)):
            u = rng.choice(self.users)
            txn_type = weighted(rng, self.mix_weights)
            recipient = rng.choice(self.users) if txn_type == "intra" else None
            if recipient and recipient["id"] == u["id"]:
                txn_type, recipient = "interbank", None
            spec = self.mix[txn_type]
            amount = draw_amount(rng, spec)
            single = self.pricing.limits(u["tier"]).single
            if spec.get("direction", "debit") == "debit" and single and amount > single:
                amount = max(min_kobo(spec), round_down(single))
            fee, levy, commission = self.pricing.charges(txn_type, amount)

            kind = counterparty_kind(txn_type)
            subtype = None
            if kind == "internal":
                cp = {"type": "internal", "user_id": recipient["id"], "wallet_id": recipient["wallet_id"]}
            elif kind == "external_bank":
                cp = {"type": "external_bank", "bank_code": rng.choice(BANK_CODES),
                      "account_number_masked": f"******{rng.randrange(10_000):04d}"}
            else:
                subtype = weighted(rng, spec["billers"])
                cp = {"type": "biller", "biller_code": subtype, "customer_ref_masked": masked_ref(rng, txn_type)}

            txn_id = str(uuid.uuid4())
            t = ms(now - timedelta(milliseconds=rng.randint(0, int(self.interval * 1000))))
            docs.append(txn_doc(
                txn_id=txn_id, reference=f"TV-{t.astimezone(WAT):%Y%m%d}-L{txn_id[:8].upper()}",
                user_id=u["id"], wallet_id=u["wallet_id"], txn_type=txn_type, spec=spec,
                subtype=subtype, amount=amount, fee=fee, levy=levy, commission=commission,
                status="pending", failure_reason=None, counterparty=cp, channel=u["channel"],
                history=[{"status": "pending", "at": t}], created_at=t, updated_at=t,
            ))
            session = str(uuid.uuid4())
            events += [
                self._event(session, "transaction_started", t - timedelta(seconds=12), u["id"],
                            u["channel"], {"txn_type": txn_type}, now),
                self._event(session, "transaction_confirmed", t, u["id"], u["channel"],
                            {"txn_type": txn_type, "transaction_id": txn_id}, now),
            ]
        self.db.transactions.insert_many(docs)
        self.db.app_events.insert_many(events)
        return len(docs)

    # ---- 2. resolve pending transactions (this is what makes updated_at move!)
    def _move_money(self, doc: dict) -> str | None:
        """Postgres side. Returns a failure reason, or None if the money moved."""
        amount = int(doc["amount_kobo"])
        total = amount + int(doc["fee_kobo"]) + int(doc["levy_kobo"])
        with self.conn.transaction():
            if doc["direction"] == "debit":
                cur = self.conn.execute(
                    "update core.wallets set balance_kobo = balance_kobo - %s "
                    "where id = %s and balance_kobo >= %s", (total, doc["wallet_id"], total))
                if cur.rowcount == 0:          # atomic balance check: no row updated = not enough money
                    return "insufficient_funds"
                if doc["counterparty"]["type"] == "internal":
                    self.conn.execute("update core.wallets set balance_kobo = balance_kobo + %s where id = %s",
                                      (amount, doc["counterparty"]["wallet_id"]))
            else:
                self.conn.execute("update core.wallets set balance_kobo = balance_kobo + %s where id = %s",
                                  (amount, doc["wallet_id"]))
        return None

    def resolve_pending(self, now: datetime) -> tuple[int, int]:
        rng, ok, failed, events = self.rng, 0, 0, []
        stuck_rate = self.sim["messiness"]["stuck_pending_rate"]
        pending = list(self.db.transactions.find(
            {"status": "pending", "created_at": {"$lt": now - timedelta(seconds=20)}}).limit(300))
        for doc in pending:
            if is_stuck(doc["_id"], stuck_rate) or rng.random() < 0.5:   # some settle later
                continue
            kind = doc["counterparty"]["type"]
            if rng.random() < self.sim["outcomes"]["system_failure_rate"]:
                reason = rng.choice(SYSTEM_REASONS[kind])
            else:
                # NOTE: Postgres first, then Mongo: the cross-database problem from Q24.
                # A crash between the two would leave money moved but the tx still pending.
                # Fine for a simulator; real systems use the outbox pattern / sagas.
                reason = self._move_money(doc)
            status = "failed" if reason else "success"
            res = self.db.transactions.update_one(
                {"_id": doc["_id"], "status": "pending"},
                {"$set": {"status": status, "failure_reason": reason, "updated_at": now},
                 "$push": {"status_history": {"status": status, "at": now}}})
            if res.modified_count:
                ok += status == "success"
                failed += status == "failed"
                props = {"txn_type": doc["txn_type"], "transaction_id": doc["_id"]}
                if reason:
                    props["failure_reason"] = reason
                events.append(self._event(str(uuid.uuid4()), f"transaction_{'completed' if not reason else 'failed'}",
                                          now, doc["user_id"], doc["channel"], props, now))
        if events:
            self.db.app_events.insert_many(events)
        return ok, failed

    # ---- 3. signups and KYC (Postgres INSERTs and UPDATEs)
    def maybe_signup(self, now: datetime) -> int:
        if self.rng.random() >= 0.3:
            return 0
        n = 1_000_000 + self.conn.execute("select count(*) from core.users").fetchone()[0]
        u = make_user(self.rng, self.sim, n, 0, now)
        with self.conn.transaction():
            postgres_sink.insert_rows(self.conn, [u.row], [u.wallet_row], [u.kyc_plan[0].as_row(now)])
        s = str(uuid.uuid4())
        self.db.app_events.insert_many([
            self._event(s, "app_opened", now - timedelta(seconds=300), None, u.channel, {}, now),
            self._event(s, "signup_started", now - timedelta(seconds=280), None, u.channel, {}, now),
            self._event(s, "otp_verified", now - timedelta(seconds=120), None, u.channel, {}, now),
            self._event(s, "signup_completed", now, u.id, u.channel, {}, now),
        ])
        return 1

    def kyc_activity(self, now: datetime) -> int:
        rng, kc = self.rng, self.sim["kyc"]
        candidates = [u for u in self.users if u["tier"] < 3]
        if candidates and rng.random() < 0.3:              # someone submits an upgrade
            u = rng.choice(candidates)
            tier = u["tier"] + 1
            with self.conn.transaction():
                self.conn.execute(
                    "insert into core.kyc_records (id, user_id, tier, status, bvn, nin, created_at, updated_at) "
                    "values (%s, %s, %s, 'pending', %s, %s, %s, %s)",
                    (str(uuid.uuid4()), u["id"], tier, "22" + f"{rng.randrange(10**9):09d}",
                     f"{rng.randrange(10**11):011d}" if tier == 3 else None, now, now))
            s = str(uuid.uuid4())
            self.db.app_events.insert_many([
                self._event(s, "kyc_started", now - timedelta(seconds=90), u["id"], u["channel"], {"target_tier": tier}, now),
                self._event(s, "kyc_submitted", now, u["id"], u["channel"], {"target_tier": tier}, now),
            ])
        reviewed = 0
        rows = self.conn.execute("select id from core.kyc_records where status = 'pending' and created_at < %s limit 10",
                                 (now - timedelta(minutes=1),)).fetchall()
        for (kyc_id,) in rows:                            # back-office review -> UPDATE (trigger sets updated_at)
            if rng.random() >= kc["rejection_rate"]:
                self.conn.execute("update core.kyc_records set status = 'approved', verified_at = %s where id = %s",
                                  (now, kyc_id))
            else:
                self.conn.execute("update core.kyc_records set status = 'rejected', rejection_reason = %s where id = %s",
                                  (rng.choice(kc["rejection_reasons"]), kyc_id))
            reviewed += 1
        return reviewed

    # ---- loop
    def run(self, iterations: int | None) -> None:
        print(f"live mode: every {self.interval}s - press Ctrl+C to stop")
        i = 0
        try:
            while iterations is None or i < iterations:
                if i % 20 == 0:
                    self._sample_users()
                    if not self.users:
                        raise SystemExit("no users in Postgres - run the backfill first (make seed)")
                now = ms(datetime.now(timezone.utc))
                created = self.create_pending(now)
                ok, failed = self.resolve_pending(now)
                joined = self.maybe_signup(now)
                reviewed = self.kyc_activity(now)
                print(f"[{now.astimezone(WAT):%H:%M:%S} WAT] +{created} pending | resolved {ok} ok / "
                      f"{failed} failed | signups +{joined} | kyc reviewed {reviewed}")
                i += 1
                if iterations is None or i < iterations:
                    time.sleep(self.interval)
        except KeyboardInterrupt:
            print("\nstopped")
        finally:
            self.conn.close()
            self.client.close()
