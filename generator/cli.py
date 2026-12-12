"""TransferVerse data generator.

    uv run python -m generator.cli setup                 # schema + validators + indexes (safe to re-run)
    uv run python -m generator.cli backfill [--days N]   # history, deterministic, resumable
    uv run python -m generator.cli live [--interval 10] [--iterations N]
    uv run python -m generator.cli stats
    uv run python -m generator.cli reset [--yes]         # delete ALL generated data
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from generator import mongo_sink, postgres_sink, settings
from generator.pricing import Pricing
from generator.world import World


# ---------------------------------------------------------------- checkpoint
def _ckpt_key(sim: dict) -> dict:
    return {"seed": sim["seed"], "start_date": str(sim["start_date"])}


def load_checkpoint(sim: dict) -> int:
    """Last day fully written. Only a SPEED-UP: correctness comes from deterministic IDs + skip-duplicates."""
    if not settings.CHECKPOINT.exists():
        return 0
    data = json.loads(settings.CHECKPOINT.read_text())
    if {k: data.get(k) for k in ("seed", "start_date")} != _ckpt_key(sim):
        print("checkpoint is for a different seed/start_date - ignoring it")
        return 0
    return int(data.get("last_completed_day", 0))


def save_checkpoint(sim: dict, day: int) -> None:
    settings.CHECKPOINT.parent.mkdir(parents=True, exist_ok=True)
    settings.CHECKPOINT.write_text(json.dumps({**_ckpt_key(sim), "last_completed_day": day}))


# ---------------------------------------------------------------- commands
def cmd_setup(_args) -> None:
    with postgres_sink.connect() as conn:
        postgres_sink.setup(conn)
    client, db = mongo_sink.connect()
    try:
        mongo_sink.setup(db)
    finally:
        client.close()
    print("done. Reminder: run generator/sql/extractor_role.sql once by hand (it contains a password).")


def cmd_backfill(args) -> None:
    cfg = settings.load_config()
    sim = cfg["sim"]
    world = World(sim, Pricing(cfg["fees"], cfg["kyc"]), now=datetime.now(timezone.utc))
    last_day = min(args.days or world.days, world.days)
    done = load_checkpoint(sim)
    max_mb = sim["guardrails"]["max_mongo_mb"]
    print(f"backfill days 1..{last_day} ({world.date_of(1)} .. {world.date_of(last_day)}), "
          f"already written: {done}")

    conn = postgres_sink.connect()
    client, db = mongo_sink.connect()
    started = time.monotonic()
    try:
        for day in range(1, last_day + 1):
            batch = world.simulate_day(day)          # ALWAYS simulate: balances depend on every day
            if day <= done:
                continue                             # ...but only WRITE days not written yet
            postgres_sink.write_day(conn, batch)     # parents first (users, wallets, KYC)
            mongo_sink.write_day(db, batch)          # then children (transactions, events)
            save_checkpoint(sim, day)                # bookmark LAST (same rule as the watermark)
            size = mongo_sink.size_mb(db)
            print(f"day {day:>2} {batch.date} | users +{len(batch.users):>4} | kyc +{len(batch.kyc):>4} | "
                  f"tx {len(batch.transactions):>5} | events {len(batch.events):>6} | mongo {size:5.0f} MB")
            if size > max_mb:
                raise SystemExit(f"STOP: Mongo is {size:.0f} MB > guardrail {max_mb} MB (Atlas M0 = 512 MB). "
                                 "Lower volume in simulation.yaml, run reset, then backfill again.")
        postgres_sink.update_balances(conn, world.balances())
        print(f"wallet balances updated. finished in {time.monotonic() - started:.0f}s")
    finally:
        conn.close()
        client.close()


def cmd_live(args) -> None:
    from generator.live import Live            # imported here: only needed for this command
    cfg = settings.load_config()
    Live(cfg["sim"], Pricing(cfg["fees"], cfg["kyc"]), args.interval).run(args.iterations)


def cmd_stats(_args) -> None:
    with postgres_sink.connect() as conn:
        pg = postgres_sink.stats(conn)
    client, db = mongo_sink.connect()
    try:
        mg = mongo_sink.stats(db)
    finally:
        client.close()
    print(json.dumps({"postgres": pg, "mongo": mg}, indent=2, default=str))


def cmd_reset(args) -> None:
    if not args.yes:
        answer = input("This DELETES all users, wallets, KYC, transactions and events. Type 'reset': ")
        if answer.strip() != "reset":
            print("cancelled")
            return
    with postgres_sink.connect() as conn:
        postgres_sink.reset(conn)
    client, db = mongo_sink.connect()
    try:
        mongo_sink.reset(db)
    finally:
        client.close()
    settings.CHECKPOINT.unlink(missing_ok=True)
    print("reset done (validators, indexes, schema and RLS are kept)")


def main() -> None:
    p = argparse.ArgumentParser(prog="generator", description="TransferVerse fake-data generator")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="create schema, validators, indexes").set_defaults(func=cmd_setup)
    b = sub.add_parser("backfill", help="write the simulated history")
    b.add_argument("--days", type=int, help="only the first N days (quick test)")
    b.set_defaults(func=cmd_backfill)
    lv = sub.add_parser("live", help="keep generating and updating data")
    lv.add_argument("--interval", type=float, default=10)
    lv.add_argument("--iterations", type=int)
    lv.set_defaults(func=cmd_live)
    sub.add_parser("stats", help="counts and sizes").set_defaults(func=cmd_stats)
    r = sub.add_parser("reset", help="delete all generated data")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(func=cmd_reset)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
