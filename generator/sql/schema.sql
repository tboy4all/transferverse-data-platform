-- =====================================================================
-- TransferVerse operational schema (Supabase Postgres)
--
-- Conventions (each one is a decision — see docs/decisions.md):
--   * Own schema `core`, not `public`  -> not auto-exposed by Supabase's REST API
--   * UUID primary keys                 -> generated anywhere, not guessable
--   * Money as BIGINT kobo              -> exact arithmetic, never FLOAT
--   * TIMESTAMPTZ everywhere            -> stored in UTC, converted to WAT in gold
--   * updated_at maintained by TRIGGER  -> the extractor's watermark can be trusted
--   * No hard deletes (use status)      -> deletes are invisible to updated_at extraction
--   * CHECK constraints on enums        -> Postgres enforces clean values
--
-- Safe to re-run (idempotent): uses IF NOT EXISTS / OR REPLACE.
-- =====================================================================

create schema if not exists core;

-- ---------------------------------------------------------------------
-- Trigger function: always stamp updated_at on UPDATE, whatever the app does
-- (INSERTs keep the value provided, so the backfill can write historical dates)
-- ---------------------------------------------------------------------
create or replace function core.set_updated_at()
returns trigger
language plpgsql
as $$
begin
    new.updated_at := now();
    return new;
end;
$$;

-- ---------------------------------------------------------------------
-- USERS
-- ---------------------------------------------------------------------
create table if not exists core.users (
    id               uuid        primary key default gen_random_uuid(),
    first_name       text        not null,
    last_name        text        not null,
    phone_number     text        not null unique
                                 check (phone_number ~ '^\+234[0-9]{10}$'),   -- E.164 Nigeria
    email            text        unique,                                      -- optional: phone-first app
    residence_state  text,                                                    -- e.g. 'Lagos', 'FCT'
    signup_channel   text        not null
                                 check (signup_channel in ('android', 'ios', 'web')),
    status           text        not null default 'active'
                                 check (status in ('active', 'suspended', 'closed')),
    is_test_account  boolean     not null default false,                      -- QA users, excluded in gold
    created_at       timestamptz not null default now(),
    updated_at       timestamptz not null default now()
);

comment on column core.users.first_name   is 'PII (confidential) - masked in gold';
comment on column core.users.last_name    is 'PII (confidential) - masked in gold';
comment on column core.users.phone_number is 'PII (confidential) - masked in gold';
comment on column core.users.email        is 'PII (confidential) - masked in gold';

-- ---------------------------------------------------------------------
-- WALLETS  (one wallet per user per currency; today: NGN only)
-- ---------------------------------------------------------------------
create table if not exists core.wallets (
    id              uuid        primary key default gen_random_uuid(),
    user_id         uuid        not null references core.users (id) on delete restrict,
    account_number  varchar(10) not null unique
                                check (account_number ~ '^[0-9]{10}$'),   -- NUBAN: text, not a number
    currency        char(3)     not null default 'NGN',
    balance_kobo    bigint      not null default 0 check (balance_kobo >= 0),
    status          text        not null default 'active'
                                check (status in ('active', 'frozen', 'closed')),
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    unique (user_id, currency)                                             -- enforces "one wallet per user"
);

-- ---------------------------------------------------------------------
-- KYC_RECORDS  (append-only HISTORY: one row per verification attempt)
-- Tier effective from verified_at of the latest APPROVED row (point-in-time join in silver)
-- ---------------------------------------------------------------------
create table if not exists core.kyc_records (
    id                uuid        primary key default gen_random_uuid(),
    user_id           uuid        not null references core.users (id) on delete restrict,
    tier              smallint    not null check (tier between 1 and 3),
    status            text        not null default 'pending'
                                  check (status in ('pending', 'approved', 'rejected')),
    rejection_reason  text,
    bvn               char(11)    check (bvn ~ '^[0-9]{11}$'),
    nin               char(11)    check (nin ~ '^[0-9]{11}$'),
    date_of_birth     date,
    verified_at       timestamptz,
    created_at        timestamptz not null default now(),   -- = when the user submitted
    updated_at        timestamptz not null default now(),
    check (status <> 'approved' or verified_at is not null),
    check (status <> 'rejected' or rejection_reason is not null)
);

comment on column core.kyc_records.bvn           is 'RESTRICTED - HMAC-hashed by the extractor, never lands raw in the lake';
comment on column core.kyc_records.nin           is 'RESTRICTED - HMAC-hashed by the extractor, never lands raw in the lake';
comment on column core.kyc_records.date_of_birth is 'PII (confidential) - only age_band exposed in gold';

-- ---------------------------------------------------------------------
-- INDEXES: updated_at on every table = fast incremental extraction
-- ---------------------------------------------------------------------
create index if not exists idx_users_updated_at       on core.users (updated_at);
create index if not exists idx_wallets_updated_at     on core.wallets (updated_at);
create index if not exists idx_kyc_records_updated_at on core.kyc_records (updated_at);
create index if not exists idx_kyc_records_user_time  on core.kyc_records (user_id, verified_at);

-- ---------------------------------------------------------------------
-- ROW LEVEL SECURITY (defence in depth)
-- With RLS on and NO policy, non-owner roles (anon, authenticated, tv_extractor)
-- see ZERO rows. The owner (`postgres`, used by the generator) bypasses RLS.
-- Read access for the extractor is granted explicitly in extractor_role.sql.
-- ---------------------------------------------------------------------
alter table core.users       enable row level security;
alter table core.wallets     enable row level security;
alter table core.kyc_records enable row level security;

-- ---------------------------------------------------------------------
-- TRIGGERS: keep updated_at honest
-- ---------------------------------------------------------------------
create or replace trigger trg_users_updated_at
    before update on core.users
    for each row execute function core.set_updated_at();

create or replace trigger trg_wallets_updated_at
    before update on core.wallets
    for each row execute function core.set_updated_at();

create or replace trigger trg_kyc_records_updated_at
    before update on core.kyc_records
    for each row execute function core.set_updated_at();
