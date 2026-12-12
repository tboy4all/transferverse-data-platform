"""Deterministic simulation of TransferVerse's first N days. Pure Python: no database here.

Same config + same seed  ->  same users, IDs, references, transactions and events.
That is what makes the backfill safe to re-run after a crash (Q24):
re-running produces identical records, and the sinks skip the ones already written.

Days are WAT business days. All timestamps are stored in UTC.
"""
from __future__ import annotations

import math
import random
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from itertools import accumulate
from zoneinfo import ZoneInfo

from bson import Int64

from generator.pricing import Pricing

UTC = timezone.utc
WAT = ZoneInfo("Africa/Lagos")

# Fixed namespace: uuid5(NAMESPACE, "user/42") is the same on every machine, every run.
NAMESPACE = uuid.UUID("6f1c0e2a-7c55-4b8e-9a43-2d1f0c9e5a10")

FIRST_NAMES = [
    "Adaeze", "Chinedu", "Ngozi", "Emeka", "Oluwaseun", "Funmilayo", "Tunde", "Bisi", "Ibrahim",
    "Aisha", "Musa", "Zainab", "Chiamaka", "Ifeanyi", "Kelechi", "Amaka", "Segun", "Yetunde",
    "Abubakar", "Hauwa", "Uche", "Nkechi", "Femi", "Kemi", "Babatunde", "Halima", "Obinna",
    "Chioma", "Tobi", "Damilola", "Ese", "Efe", "Osagie", "Ivie", "Nneka", "Gbenga", "Bola",
    "Sani", "Fatima", "Joy",
]
LAST_NAMES = [
    "Okafor", "Adeyemi", "Okonkwo", "Bello", "Abubakar", "Eze", "Ogunleye", "Nwosu", "Ibrahim",
    "Adewale", "Chukwu", "Olawale", "Mohammed", "Obi", "Balogun", "Danjuma", "Ojo", "Akinola",
    "Nnamdi", "Usman", "Edet", "Etim", "Okoro", "Lawal", "Afolabi", "Ogbu", "Yusuf", "Onyeka",
    "Igwe", "Uchenna",
]
PHONE_PREFIXES = [
    "803", "806", "813", "816", "703", "706", "810", "814", "903", "906", "802", "808", "812",
    "701", "708", "902", "907", "805", "807", "815", "705", "905", "809", "817", "818", "909",
]
BANK_CODES = ["044", "058", "033", "057", "011", "070", "232", "035", "214", "050", "032", "076"]

SYSTEM_REASONS = {
    "external_bank": ["bank_timeout", "nibss_unavailable", "internal_error"],
    "internal": ["internal_error"],
    "biller": ["biller_unavailable", "internal_error"],
}


# ---------------------------------------------------------------- small helpers
def uid(*parts) -> str:
    return str(uuid.uuid5(NAMESPACE, "/".join(str(p) for p in parts)))


def ms(dt: datetime) -> datetime:
    """MongoDB stores milliseconds. Truncate everywhere so both sources agree."""
    return dt.replace(microsecond=(dt.microsecond // 1000) * 1000)


def weighted(rng: random.Random, mapping: dict):
    keys = list(mapping)
    return rng.choices(keys, weights=[mapping[k] for k in keys])[0]


def is_stuck(txn_id: str, rate: float) -> bool:
    """Deterministic: the backfill and live mode agree on which transactions never settle."""
    return int(txn_id.replace("-", "")[:8], 16) % 10_000 < rate * 10_000


def counterparty_kind(txn_type: str) -> str:
    if txn_type == "intra":
        return "internal"
    if txn_type in ("interbank", "withdrawal", "wallet_funding"):
        return "external_bank"
    return "biller"


def min_kobo(spec: dict) -> int:
    return int(spec["amount_ngn"][0]) * 100


def round_down(kobo: int) -> int:        # to whole ₦100
    return (kobo // 10_000) * 10_000


def round_up(kobo: int) -> int:
    return -(-kobo // 10_000) * 10_000


def draw_amount(rng: random.Random, spec: dict) -> int:
    """Log-uniform: many small payments, few big ones. Rounded like real people do."""
    lo, hi = spec["amount_ngn"]
    naira = math.exp(rng.uniform(math.log(lo), math.log(hi)))
    step = 50 if naira < 5_000 else 100
    return max(lo, int(round(naira / step) * step)) * 100


def masked_ref(rng: random.Random, txn_type: str) -> str:
    if txn_type in ("airtime", "data"):
        return f"0{rng.choice(PHONE_PREFIXES)}****{rng.randrange(1000):03d}"
    return f"****{rng.randrange(10_000):04d}"


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def random_time_in_day(rng: random.Random, d: date, hour_weights: list) -> datetime:
    hour = rng.choices(range(24), weights=hour_weights)[0]
    local = datetime.combine(d, time(hour), tzinfo=WAT) + timedelta(seconds=rng.randint(0, 3599))
    return local.astimezone(UTC)


# ---------------------------------------------------------------- document builders
def txn_doc(*, txn_id, reference, user_id, wallet_id, txn_type, spec, subtype, amount, fee, levy,
            commission, status, failure_reason, counterparty, channel, history, created_at,
            updated_at) -> dict:
    return {
        "_id": txn_id,
        "reference": reference,
        "user_id": user_id,
        "wallet_id": wallet_id,
        "category": spec["category"],
        "txn_type": txn_type,
        "subtype": subtype,
        "direction": spec.get("direction", "debit"),
        "amount_kobo": Int64(amount),          # Int64, or the validator rejects it
        "fee_kobo": Int64(fee),
        "levy_kobo": Int64(levy),
        "commission_kobo": Int64(commission),
        "currency": "NGN",
        "status": status,
        "failure_reason": failure_reason,
        "counterparty": counterparty,
        "channel": channel,
        "status_history": history,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def event_doc(*, event_id, user_id, session_id, event_type, platform, app_version, client_ts,
              received_at, properties, network_type=None) -> dict:
    doc = {
        "_id": event_id,
        "user_id": user_id,
        "session_id": session_id,
        "event_type": event_type,
        "platform": platform,
        "app_version": app_version,
        "client_ts": client_ts,
        "received_at": received_at,
        "properties": properties,
    }
    if network_type is not None:           # schema drift: only newer app versions send it
        doc["network_type"] = network_type
    return doc


# ---------------------------------------------------------------- users & KYC
@dataclass
class KycPlan:
    """One KYC attempt as it unfolds over time; as_row() shows it as of a given moment."""
    id: str
    user_id: str
    tier: int
    submitted_at: datetime
    reviewed_at: datetime
    approved: bool
    rejection_reason: str | None
    bvn: str | None
    nin: str | None
    date_of_birth: date

    def as_row(self, now: datetime) -> dict | None:
        if self.submitted_at > now:
            return None
        row = {
            "id": self.id, "user_id": self.user_id, "tier": self.tier, "status": "pending",
            "rejection_reason": None, "bvn": self.bvn, "nin": self.nin,
            "date_of_birth": self.date_of_birth, "verified_at": None,
            "created_at": self.submitted_at, "updated_at": self.submitted_at,
        }
        if self.reviewed_at <= now:
            row["updated_at"] = self.reviewed_at
            if self.approved:
                row["status"], row["verified_at"] = "approved", self.reviewed_at
            else:
                row["status"], row["rejection_reason"] = "rejected", self.rejection_reason
        return row


@dataclass
class User:
    n: int
    id: str
    wallet_id: str
    signup_day: int
    signup_at: datetime
    channel: str
    weight: float
    linked_bank: str
    linked_last4: str
    row: dict
    wallet_row: dict
    kyc_plan: list
    approvals: list = field(default_factory=list)   # [(verified_at, tier)]
    balance: int = 0                                # kobo, tracked in memory

    def tier_at(self, t: datetime) -> int:
        return max([tier for at, tier in self.approvals if at <= t], default=1)


def make_user(rng: random.Random, sim: dict, n: int, day: int, signup_at: datetime) -> User:
    uc, kc = sim["users"], sim["kyc"]
    user_id, wallet_id = uid("user", n), uid("wallet", n)
    first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
    is_test = rng.random() < uc["test_account_rate"]
    if is_test:
        first, last = "QA", f"Tester{n}"
    channel = weighted(rng, uc["signup_channel_weights"])
    email = f"{first}.{last}{n}@example.com".lower() if rng.random() < uc["email_rate"] else None
    # (n * prime + offset) mod 10^k is one-to-one -> phone and account numbers never collide
    phone = f"+234{rng.choice(PHONE_PREFIXES)}{(n * 7919 + 1234567) % 10_000_000:07d}"
    account_number = f"9{(n * 104729 + 123456789) % 10**9:09d}"

    row = {
        "id": user_id, "first_name": first, "last_name": last, "phone_number": phone,
        "email": email, "residence_state": weighted(rng, uc["state_weights"]),
        "signup_channel": channel, "status": "active", "is_test_account": is_test,
        "created_at": signup_at, "updated_at": signup_at,
    }
    wallet_row = {
        "id": wallet_id, "user_id": user_id, "account_number": account_number, "currency": "NGN",
        "balance_kobo": 0, "status": "active", "created_at": signup_at, "updated_at": signup_at,
    }

    dob = date(signup_at.year - rng.randint(18, 60), rng.randint(1, 12), rng.randint(1, 28))
    bvn = "22" + f"{rng.randrange(10**9):09d}"
    nin = f"{rng.randrange(10**11):011d}"
    plans = [KycPlan(uid("kyc", n, 1), user_id, 1, signup_at,
                     signup_at + timedelta(seconds=rng.randint(30, 180)), True, None, None, None, dob)]
    t = signup_at
    for tier in (2, 3):
        if rng.random() >= kc[f"tier{tier}_submit_rate"]:
            break
        submitted = t + timedelta(days=rng.uniform(*kc[f"tier{tier}_submit_after_days"]))
        reviewed = submitted + timedelta(minutes=rng.uniform(*kc["review_minutes"]))
        approved = rng.random() >= kc["rejection_rate"]
        plans.append(KycPlan(uid("kyc", n, tier), user_id, tier, submitted, reviewed, approved,
                             None if approved else rng.choice(kc["rejection_reasons"]),
                             bvn, nin if tier == 3 else None, dob))
        if not approved:
            break
        t = reviewed

    user = User(
        n=n, id=user_id, wallet_id=wallet_id, signup_day=day, signup_at=signup_at, channel=channel,
        weight=rng.lognormvariate(0, uc["activity_sigma"]) * (3 if is_test else 1),
        linked_bank=rng.choice(BANK_CODES), linked_last4=f"{rng.randrange(10_000):04d}",
        row=row, wallet_row=wallet_row, kyc_plan=plans,
    )
    user.approvals = [(p.reviewed_at, p.tier) for p in plans if p.approved]
    return user


# ---------------------------------------------------------------- one day of output
@dataclass
class DayBatch:
    day: int
    date: date
    users: list = field(default_factory=list)
    wallets: list = field(default_factory=list)
    kyc: list = field(default_factory=list)
    transactions: list = field(default_factory=list)
    events: list = field(default_factory=list)


class World:
    def __init__(self, sim: dict, pricing: Pricing, now: datetime):
        self.sim, self.pricing, self.now = sim, pricing, ms(now)
        self.seed = sim["seed"]
        self.start = date.fromisoformat(str(sim["start_date"]))
        self.days = int(sim["days"])
        self.mix = sim["transaction_mix"]
        self.mix_weights = {k: v["weight"] for k, v in self.mix.items()}
        self.hours = sim["volume"]["hour_weights_wat"]
        self.releases = sorted((r["day"], r["version"]) for r in sim["app_releases"])
        self.drift = sim["schema_drift"]
        self.mess = sim["messiness"]
        self.out = sim["outcomes"]

        self.users_by_day: dict[int, list[User]] = {d: [] for d in range(1, self.days + 1)}
        self.kyc_by_day: dict[int, list] = defaultdict(list)
        self.pool: list[User] = []
        self._cum: list[float] = []
        self.spent_today: dict[int, int] = {}
        self._build_users()

    # ---- calendar
    def date_of(self, day: int) -> date:
        return self.start + timedelta(days=day - 1)

    def day_of(self, dt: datetime) -> int:
        return (dt.astimezone(WAT).date() - self.start).days + 1

    # ---- volume curve: launch -> viral S-curve -> plateau
    def tx_target(self, day: int) -> int:
        v = self.sim["volume"]
        launch, viral = v["launch"], v["viral"]
        rng = random.Random(f"{self.seed}/volume/{day}")
        if day <= launch["days"]:
            frac = (day - 1) / max(1, launch["days"] - 1)
            base = launch["start_tx"] + frac * (launch["end_tx"] - launch["start_tx"])
        elif day <= launch["days"] + viral["days"]:
            x = (day - launch["days"]) / viral["days"]
            s = 1 / (1 + math.exp(-10 * (x - 0.5)))
            base = launch["end_tx"] + s * (viral["end_tx"] - launch["end_tx"])
        else:
            base = viral["end_tx"]
        d = self.date_of(day)
        base *= v["weekday_factor"][d.weekday()]
        if d.day in v["payday_days"]:
            base *= v["payday_factor"]
        base *= 1 + rng.uniform(-v["noise"], v["noise"])
        return max(1, round(base))

    def _build_users(self) -> None:
        v, n = self.sim["volume"], 0
        for day in range(1, self.days + 1):
            rng = random.Random(f"{self.seed}/users/{day}")
            count = max(v["min_new_users_per_day"], round(self.tx_target(day) * v["new_users_per_tx"]))
            times = sorted(random_time_in_day(rng, self.date_of(day), self.hours) for _ in range(count))
            for t in times:
                n += 1
                u = make_user(rng, self.sim, n, day, t)
                self.users_by_day[day].append(u)
                for p in u.kyc_plan[1:]:
                    kd = self.day_of(p.submitted_at)
                    if kd <= self.days:
                        self.kyc_by_day[kd].append((u, p))

    def _version(self, rng: random.Random, day: int) -> str:
        current = [v for d0, v in self.releases if d0 <= day]
        if len(current) >= 2 and rng.random() < 0.3:     # not everyone updates the app at once
            return current[-2]
        return current[-1]

    # ---- events
    def _event(self, rng, event_id, session, kind, client_ts, user_id, platform, version, props):
        client_ts = ms(client_ts)
        if rng.random() < self.mess["late_event_rate"]:
            received = client_ts + timedelta(hours=rng.uniform(*self.mess["late_event_hours"]))
        else:
            received = client_ts + timedelta(milliseconds=rng.randint(150, 2500))
        network = None
        if version_tuple(version) >= version_tuple(self.drift["from_version"]):
            network = weighted(rng, self.drift["values"])
        if received > self.now:            # hasn't reached our server yet
            return None
        return event_doc(event_id=event_id, user_id=user_id, session_id=session, event_type=kind,
                         platform=platform, app_version=version, client_ts=client_ts,
                         received_at=ms(received), properties=props, network_type=network)

    def _signup_events(self, rng, day, u: User) -> list:
        s, v, t = uid("signup-session", u.n), self._version(rng, day), u.signup_at
        steps = [("app_opened", -300, None), ("signup_started", -280, None),
                 ("otp_verified", -120, None), ("signup_completed", 0, u.id)]
        return [self._event(rng, uid("ev-signup", u.n, i), s, kind, t + timedelta(seconds=off),
                            who, u.channel, v, {}) for i, (kind, off, who) in enumerate(steps)]

    # ---- transactions
    def _pick_recipient(self, rng, u: User, t: datetime) -> User | None:
        for _ in range(3):
            r = rng.choices(self.pool, cum_weights=self._cum)[0]
            if r.n != u.n and r.signup_at <= t:
                return r
        return None

    def _in_incident(self, inc: dict, day: int, t: datetime) -> bool:
        start = datetime.combine(self.date_of(day), time(inc["start_hour_wat"]), tzinfo=WAT)
        return start <= t < start + timedelta(hours=inc["hours"])

    def _counterparty(self, rng, txn_type, spec, u: User, recipient: User | None):
        kind = counterparty_kind(txn_type)
        if kind == "internal":
            return {"type": "internal", "user_id": recipient.id, "wallet_id": recipient.wallet_id}, None
        if kind == "external_bank":
            if txn_type == "interbank":
                bank, last4 = rng.choice(BANK_CODES), f"{rng.randrange(10_000):04d}"
            else:                                  # withdrawal / funding: the user's own bank
                bank, last4 = u.linked_bank, u.linked_last4
            return {"type": "external_bank", "bank_code": bank,
                    "account_number_masked": "******" + last4}, None
        code = weighted(rng, spec["billers"])
        return {"type": "biller", "biller_code": code,
                "customer_ref_masked": masked_ref(rng, txn_type)}, code

    def _limit_check(self, rng, u: User, t, spec, direction, amount) -> tuple[int, str | None]:
        lim = self.pricing.limits(u.tier_at(t))
        if direction == "debit":
            caps = [c for c in (lim.single,
                                None if lim.daily is None else lim.daily - self.spent_today.get(u.n, 0))
                    if c is not None]
            room = min(caps) if caps else None
        else:
            room = None if lim.max_balance is None else lim.max_balance - u.balance
        if room is None or amount <= room:
            return amount, None
        reduced = round_down(room)
        if reduced < min_kobo(spec) or rng.random() < self.out["limit_attempt_rate"]:
            return amount, "limit_exceeded"       # tried anyway -> fails
        return reduced, None                      # rational user lowers the amount

    def _transaction(self, rng, day, seq, t, u: User, forced: str | None):
        out = self.out
        txn_type = forced or weighted(rng, self.mix_weights)
        recipient = None
        if txn_type == "intra":
            recipient = self._pick_recipient(rng, u, t)
            if recipient is None:
                txn_type = "interbank"
        spec = self.mix[txn_type]
        direction = spec.get("direction", "debit")

        amount, reason = self._limit_check(rng, u, t, spec, direction, draw_amount(rng, spec))
        fee, levy, commission = self.pricing.charges(txn_type, amount)

        # Not enough money? Most users top up, some send what they have, the rest fail.
        if reason is None and direction == "debit" and u.balance < amount + fee + levy:
            r = rng.random()
            if r < out["topup_when_broke_rate"]:
                needed = amount + fee + levy - u.balance
                txn_type, recipient = "wallet_funding", None
                spec, direction = self.mix[txn_type], "credit"
                amount = max(draw_amount(rng, spec), round_up(needed))
                amount, reason = self._limit_check(rng, u, t, spec, direction, amount)
            elif (r < out["topup_when_broke_rate"] + out["spend_what_you_have_rate"]
                  and round_down(u.balance - fee - levy) >= min_kobo(spec)):
                amount = round_down(u.balance - fee - levy)
            else:
                reason = "insufficient_funds"
            fee, levy, commission = self.pricing.charges(txn_type, amount)

        kind = counterparty_kind(txn_type)
        if reason is None and direction == "debit":
            for r_name, rate in out["user_failure_rates"].items():
                if r_name == "invalid_account" and kind != "external_bank":
                    continue
                if rng.random() < rate:
                    reason = r_name
                    break
        if reason is None:
            rate, inc_reason = out["system_failure_rate"], None
            for inc in out.get("incidents", []):
                if inc["day"] == day and txn_type in inc["txn_types"] and self._in_incident(inc, day, t):
                    rate, inc_reason = inc["failure_rate"], inc["reason"]
            if rng.random() < rate:
                reason = inc_reason or rng.choice(SYSTEM_REASONS[kind])

        txn_id = uid("txn", day, seq)
        if rng.random() < out["late_settlement_rate"]:
            delay = timedelta(minutes=rng.uniform(*out["late_settlement_minutes"]))
        else:
            delay = timedelta(seconds=rng.uniform(*out["settlement_seconds"]))
        resolved = ms(t + delay)
        pending = is_stuck(txn_id, self.mess["stuck_pending_rate"]) or resolved > self.now
        counterparty, subtype = self._counterparty(rng, txn_type, spec, u, recipient)
        final = "failed" if reason else "success"

        if not pending and final == "success":          # money only moves on success
            if direction == "debit":
                u.balance -= amount + fee + levy
                self.spent_today[u.n] = self.spent_today.get(u.n, 0) + amount
                if recipient:
                    recipient.balance += amount
            else:
                u.balance += amount

        status = "pending" if pending else final
        if status == "success" and rng.random() < self.mess["status_casing_rate"]:
            status = rng.choice(self.mess["status_casing_variants"])      # messiness #6
        history = [{"status": "pending", "at": t}]
        if not pending:
            history.append({"status": status, "at": resolved})

        user_id, wallet_id = u.id, u.wallet_id
        if rng.random() < self.mess["orphan_rate"]:                         # messiness #4
            user_id, wallet_id = uid("ghost-user", day, seq), uid("ghost-wallet", day, seq)

        doc = txn_doc(
            txn_id=txn_id, reference=f"TV-{self.date_of(day):%Y%m%d}-{seq:06d}",
            user_id=user_id, wallet_id=wallet_id, txn_type=txn_type, spec=spec, subtype=subtype,
            amount=amount, fee=fee, levy=levy, commission=commission, status=status,
            failure_reason=reason if (final == "failed" and not pending) else None,
            counterparty=counterparty, channel=u.channel, history=history,
            created_at=t, updated_at=history[-1]["at"],
        )
        outcome = None if pending else (final, resolved, reason)
        return doc, self._txn_events(rng, day, seq, t, u, user_id, txn_type, txn_id, outcome)

    def _txn_events(self, rng, day, seq, t, u: User, user_id, txn_type, txn_id, outcome) -> list:
        session, v = uid("session", day, seq), self._version(rng, day)
        steps = []
        if rng.random() >= self.sim["volume"]["session_reuse_rate"]:
            steps += [("app_opened", -40, None, {}),
                      ("login_succeeded", -25, user_id,
                       {"method": weighted(rng, {"pin": 60, "biometric": 40})})]
        steps += [("transaction_started", -12, user_id, {"txn_type": txn_type}),
                  ("transaction_confirmed", 0, user_id,
                   {"txn_type": txn_type, "transaction_id": txn_id})]
        events = [self._event(rng, uid("ev", day, seq, i), session, kind,
                              t + timedelta(seconds=off), who, u.channel, v, props)
                  for i, (kind, off, who, props) in enumerate(steps)]
        if outcome:
            final, at, reason = outcome
            props = {"txn_type": txn_type, "transaction_id": txn_id}
            if final == "failed":
                props["failure_reason"] = reason
            kind = "transaction_completed" if final == "success" else "transaction_failed"
            events.append(self._event(rng, uid("ev", day, seq, len(steps)), session, kind, at,
                                      user_id, u.channel, v, props))
        return events

    # ---- the main entry point
    def simulate_day(self, day: int) -> DayBatch:
        rng = random.Random(f"{self.seed}/day/{day}")
        d = self.date_of(day)
        batch = DayBatch(day=day, date=d)
        new_users = self.users_by_day[day]
        self.pool.extend(new_users)
        self._cum = list(accumulate(u.weight for u in self.pool))
        self.spent_today = {}

        # 1. signups (Postgres rows + signup funnel events)
        for u in new_users:
            if u.signup_at > self.now:
                continue
            batch.users.append(u.row)
            batch.wallets.append(u.wallet_row)
            row = u.kyc_plan[0].as_row(self.now)
            if row:
                batch.kyc.append(row)
            batch.events += self._signup_events(rng, day, u)
        for i in range(round(len(new_users) * self.sim["users"]["signup_dropout_rate"])):
            t = random_time_in_day(rng, d, self.hours)
            channel, v, s = weighted(rng, self.sim["users"]["signup_channel_weights"]), self._version(rng, day), uid("dropout", day, i)
            steps = [("app_opened", 0), ("signup_started", 20)] + ([("otp_verified", 140)] if rng.random() < 0.4 else [])
            batch.events += [self._event(rng, uid("ev-dropout", day, i, j), s, kind, t + timedelta(seconds=off),
                                         None, channel, v, {}) for j, (kind, off) in enumerate(steps)]

        # 2. KYC upgrades submitted today
        for u, p in self.kyc_by_day.get(day, []):
            row = p.as_row(self.now)
            if not row:
                continue
            batch.kyc.append(row)
            s, v = uid("kyc-session", p.id), self._version(rng, day)
            batch.events += [
                self._event(rng, uid("ev-kyc", p.id, 0), s, "kyc_started",
                            p.submitted_at - timedelta(seconds=rng.randint(60, 600)), u.id, u.channel, v,
                            {"target_tier": p.tier}),
                self._event(rng, uid("ev-kyc", p.id, 1), s, "kyc_submitted", p.submitted_at, u.id,
                            u.channel, v, {"target_tier": p.tier}),
            ]

        # 3. transactions, processed in time order so balances make sense
        target = self.tx_target(day)
        planned = []
        for u in new_users:
            if rng.random() < self.sim["users"]["first_funding_rate"]:
                planned.append((u.signup_at + timedelta(minutes=rng.uniform(2, 90)), u, "wallet_funding"))
        for u in rng.choices(self.pool, cum_weights=self._cum, k=max(0, target - len(planned))):
            t = random_time_in_day(rng, d, self.hours)
            if t < u.signup_at:
                t = u.signup_at + timedelta(minutes=rng.uniform(2, 30))
            planned.append((t, u, None))
        planned = [p + (i,) for i, p in enumerate(planned)]
        planned.sort(key=lambda p: (p[0], p[3]))          # index breaks ties -> deterministic order

        for seq, (t, u, forced, _) in enumerate(planned, start=1):
            doc, events = self._transaction(rng, day, seq, ms(t), u, forced)
            if doc["created_at"] > self.now:              # hasn't happened yet
                continue
            batch.transactions.append(doc)
            batch.events += events

        # 4. abandoned sessions: started a payment, never confirmed (funnel drop-off)
        for i in range(round(target * self.sim["volume"]["abandon_rate"])):
            u = rng.choices(self.pool, cum_weights=self._cum)[0]
            t = max(random_time_in_day(rng, d, self.hours), u.signup_at + timedelta(minutes=5))
            s, v = uid("abandon", day, i), self._version(rng, day)
            steps = [("app_opened", -40, None, {}), ("login_succeeded", -25, u.id, {"method": "pin"}),
                     ("transaction_started", 0, u.id, {"txn_type": weighted(rng, self.mix_weights)})]
            batch.events += [self._event(rng, uid("ev-abandon", day, i, j), s, kind, t + timedelta(seconds=off),
                                         who, u.channel, v, props)
                             for j, (kind, off, who, props) in enumerate(steps)]

        batch.events = [e for e in batch.events if e is not None]
        return batch

    def balances(self) -> list[tuple[int, str]]:
        """Final wallet balances for users that exist, as (balance_kobo, wallet_id)."""
        return [(u.balance, u.wallet_id) for users in self.users_by_day.values() for u in users
                if u.balance != 0 and u.signup_at <= self.now]
