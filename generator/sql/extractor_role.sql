-- =====================================================================
-- Read-only database user for the EXTRACTOR (least privilege).
-- The generator uses the admin `postgres` user (it must write);
-- the pipeline only ever READS, so a bug in it can never change source data.
--
-- Run in the Supabase SQL editor AFTER schema.sql.
-- Replace CHANGE_ME with a strong password, put that password in .env
-- (SUPABASE_EXTRACTOR_PASSWORD), and DO NOT commit the real password here.
-- =====================================================================

-- 1. The role (a login user)
create role tv_extractor with login password 'CHANGE_ME';

-- 2. Lock #1 — privileges: may enter the schema and SELECT, nothing else
grant usage  on schema core to tv_extractor;
grant select on all tables in schema core to tv_extractor;
alter default privileges in schema core grant select on tables to tv_extractor;

-- 3. Lock #2 — Row Level Security: RLS is ON (schema.sql), so without these
--    policies tv_extractor would see ZERO rows (silently, no error!).
--    These policies allow it to read every row, and ONLY tv_extractor.
create policy extractor_read_all on core.users
    for select to tv_extractor using (true);

create policy extractor_read_all on core.wallets
    for select to tv_extractor using (true);

create policy extractor_read_all on core.kyc_records
    for select to tv_extractor using (true);
