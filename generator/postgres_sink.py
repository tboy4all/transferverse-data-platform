"""Writes to Supabase Postgres. Every insert is ON CONFLICT DO NOTHING -> safe to re-run."""
from __future__ import annotations

import psycopg

from generator import settings

USERS_SQL = """
insert into core.users (id, first_name, last_name, phone_number, email, residence_state,
                        signup_channel, status, is_test_account, created_at, updated_at)
values (%(id)s, %(first_name)s, %(last_name)s, %(phone_number)s, %(email)s, %(residence_state)s,
        %(signup_channel)s, %(status)s, %(is_test_account)s, %(created_at)s, %(updated_at)s)
on conflict (id) do nothing
"""

WALLETS_SQL = """
insert into core.wallets (id, user_id, account_number, currency, balance_kobo, status,
                          created_at, updated_at)
values (%(id)s, %(user_id)s, %(account_number)s, %(currency)s, %(balance_kobo)s, %(status)s,
        %(created_at)s, %(updated_at)s)
on conflict (id) do nothing
"""

KYC_SQL = """
insert into core.kyc_records (id, user_id, tier, status, rejection_reason, bvn, nin, date_of_birth,
                              verified_at, created_at, updated_at)
values (%(id)s, %(user_id)s, %(tier)s, %(status)s, %(rejection_reason)s, %(bvn)s, %(nin)s,
        %(date_of_birth)s, %(verified_at)s, %(created_at)s, %(updated_at)s)
on conflict (id) do nothing
"""


def connect() -> psycopg.Connection:
    # autocommit=True + explicit `with conn.transaction()` blocks = we decide exactly what is atomic
    return psycopg.connect(**settings.postgres_kwargs(), autocommit=True)


def setup(conn: psycopg.Connection) -> None:
    conn.execute(settings.SCHEMA_SQL.read_text(encoding="utf-8"))   # idempotent file
    rls = conn.execute(
        "select count(*) filter (where rowsecurity), count(*) from pg_tables where schemaname = 'core'"
    ).fetchone()
    print(f"postgres: schema.sql applied - {rls[1]} tables in core, RLS on {rls[0]}")


def insert_rows(conn: psycopg.Connection, users: list, wallets: list, kyc: list) -> None:
    with conn.cursor() as cur:       # parents first: users -> wallets -> kyc (foreign keys)
        if users:
            cur.executemany(USERS_SQL, users)
        if wallets:
            cur.executemany(WALLETS_SQL, wallets)
        if kyc:
            cur.executemany(KYC_SQL, kyc)


def write_day(conn: psycopg.Connection, batch) -> None:
    with conn.transaction():          # one day = one Postgres transaction (all or nothing)
        insert_rows(conn, batch.users, batch.wallets, batch.kyc)


def update_balances(conn: psycopg.Connection, balances: list[tuple[int, str]]) -> None:
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "update core.wallets set balance_kobo = %s where id = %s and balance_kobo is distinct from %s",
            [(b, w, b) for b, w in balances],
        )


def reset(conn: psycopg.Connection) -> None:
    conn.execute("truncate core.kyc_records, core.wallets, core.users")


def stats(conn: psycopg.Connection) -> dict:
    q = """
    select (select count(*) from core.users),
           (select count(*) from core.users where is_test_account),
           (select count(*) from core.wallets),
           (select coalesce(sum(balance_kobo), 0) / 100 from core.wallets),
           (select count(*) from core.kyc_records),
           (select count(*) from core.kyc_records where status = 'pending')
    """
    r = conn.execute(q).fetchone()
    return {"users": r[0], "test_accounts": r[1], "wallets": r[2], "total_balance_ngn": r[3],
            "kyc_records": r[4], "kyc_pending": r[5]}
