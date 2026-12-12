# TransferVerse Data Platform: Project Context (handoff)

> Paste or attach this file at the start of a new chat session so work can continue where it stopped.
> Last updated: 2026-12-11. Keep it updated at the end of every session.

## 1. How we work (instructions for the assistant)

- I'm doing my **first data engineering project**, assigned by my Lead Data Engineer. I want to **learn**, not just receive answers.
- Act as a **Senior Data & Platform Engineer (12+ years)**. Work **Socratically**: ask me a question before giving the answer, review my answer, then explain.
- When giving an answer, **always explain WHY** each tool/choice is used (and what we give up).
- Must be **cost-effective and not overkill**. Architecture first, then implementation.
- I run all code on my machine (Linux, VS Code, Docker) and paste errors/outputs back.
- Taught stack: Git, Docker, AWS, Terraform, Kafka, PySpark/Spark, dbt, Airflow, Python, Linux, Airbyte.

## 2. The brief

TransferVerse: Nigerian fintech, launched 2026, went from <100 to hundreds of thousands of transactions/day after 3 weeks. Slim margins.
Sources: **Supabase Postgres** (users, wallets, KYC) + **MongoDB Atlas** (transactions, app events). No warehouse.
Business questions: daily transactions + trend · failure % · DAU/WAU/MAU · fee per transaction · volume by transaction type.
Deliverables: GitHub repo + README, architecture diagram, how the business gets answers, short decisions/tradeoffs write-up, fake-data generator for both sources.

## 3. Architecture decisions (locked)

| Area | Decision | Why |
|---|---|---|
| Latency | **Hourly batch, no Kafka** | No question needs sub-hour freshness; Kafka = idle cost + ops |
| Scale | ~1 GB/day raw JSON → ~40–70 GB/yr Parquet. **No Spark** | Fits a single machine / serverless engine |
| Pattern | **ELT**, **Medallion**: bronze → silver → gold | Raw replay, source overwrites history, audit, protects prod |
| E + L | **Custom Python extractor** (pymongo/psycopg → Parquet → S3 API) | Airbyte needs ~8 GB RAM; we build watermark, retries, drift detection ourselves |
| T | **dbt**: silver (`stg_*`, `int_*`), gold (`fct_*`, `dim_*`, `agg_*`) | SQL, tested, version-controlled |
| Local (default, $0) | **SeaweedFS** (S3 stand-in) + **DuckDB** (dbt target `dev`) | MinIO CE archived / images removed from Docker Hub Sept 2026 |
| Prod (Terraform blueprint) | **S3 + Glue + Athena (Iceberg)**, dbt-athena; Airflow + Metabase on 1× EC2 t3.large | Zero idle cost for storage/query; MWAA too expensive |
| Orchestration | **Airflow** (LocalExecutor; local = `standalone` single container) | Retries, backfills, UI |
| Serving | **Metabase** reads gold only; Athena workgroup scan limit | Cheap, no-code; cost guardrail |
| Budget | Only ~$200 AWS credits → **run locally**; optional apply→demo→destroy + $5 AWS Budget alarm | |
| Python tooling | **uv**. Root `pyproject.toml` (generator + extractor, Py 3.12); **separate uv project `dbt/pyproject.toml`** | Lockfile reproducibility; dependency isolation |
| Secrets | `.env` (git-ignored) + `.env.example`; prod → SSM Parameter Store | |
| Region (open) | Ask Lead: af-south-1 vs cheaper region (NDPA data residency) | |

## 4. Data & metric decisions

- **Timezone:** store UTC, report in **WAT (Africa/Lagos)** in gold.
- **Money:** BIGINT/Int64 **kobo**, never FLOAT. Mongo amounts must be `Int64` (Int32 overflows at ₦21.4M).
- **Incremental extraction:** `updated_at > watermark − 15 min`; watermark = max `updated_at` received; **write data first, save watermark LAST** (at-least-once); dedupe in silver by latest `updated_at`; deterministic file names per batch (idempotent).
- **Bronze envelope:** `_id, updated_at, _ingested_at, _batch_id, _source, document (full JSON string)` → never loses data on schema drift; drift detector warns on new keys.
- **Active user:** ≥1 **successful, user-initiated (debit)** transaction. Failed ≠ active, receive-only ≠ active. Track "attempting users" separately. Official DAU/WAU/MAU = calendar (ISO week Mon–Sun, calendar month, WAT); rolling 7/30-day for trend.
- **Failure rate:** `failed / (success + failed)` (pending excluded), shown with pending rate + stuck-pending (>24h); split **system vs user** failures via `failure_reason`.
- **Fee per transaction:** SUM(fee) of successful ÷ count successful. **Levy is pass-through, NOT revenue.** Commission (billers) is revenue. Fee recorded at creation; earned only if success.
- **Volume by type:** count AND naira value, category → type → subtype.
- **fct_transactions grain:** one row per transaction (latest state).
- **KYC:** tier limits enforced in generator (`kyc_limits.yaml`, verify vs current CBN circular); `kyc_records` = append-only history → point-in-time join (SCD2 idea); dbt test: no successful tx above tier limit.
- **PII:** BVN/NIN HMAC-hashed by extractor (`PII_HMAC_KEY`) and never raw in lake (deliberate exception); names/phone/email/DOB masked in gold (DOB → age band).

## 5. Source designs (built and verified)

**Postgres (`generator/sql/schema.sql`)**: schema `core`; UUID PKs; `users` (first_name, last_name, phone_number +234…, email, residence_state, signup_channel, status, is_test_account, timestamps); `wallets` (user_id FK, account_number varchar(10) NUBAN, currency, balance_kobo ≥ 0, status, UNIQUE(user_id, currency)); `kyc_records` (tier 1–3, status pending/approved/rejected, rejection_reason, bvn, nin, date_of_birth, verified_at). `updated_at` TRIGGERS + indexes; CHECK constraints; no hard deletes; **RLS enabled**. `extractor_role.sql`: read-only `tv_extractor` + SELECT RLS policies.

**Mongo (`docs/source_contract_mongodb.md`)**: `transactions` (one doc per transaction, `_id` = UUID, reference unique, user_id = initiator, category/txn_type/subtype, direction, amount/fee/levy/commission_kobo Int64, status (not enum'd), failure_reason, counterparty with discriminator `type`: external_bank | internal | biller, channel, status_history[], created_at, updated_at). `app_events` (`_id` = UUID, user_id nullable, session_id, event_type, platform, app_version, client_ts, **received_at = watermark**, properties{}). Validators in `generator/mongo/validators/*.validator.json` (types + required, allow drift). Indexes: `ix_updated_at`, `ux_reference` (unique), `ix_received_at`. Validator **proven** to reject Int32 amounts via mongosh.

**Fee model (fees.yaml, ⚠️ = assumption):** interbank ₦10 (+₦50 levy if ≥ ₦10k); intra free; withdrawal ₦10⚠️; wallet_funding free (credit); bills (airtime, data, electricity, tv, water, betting, education WAEC/JAMB) free + commission⚠️; gift_card 1.5% cap ₦2k⚠️; travel ₦500⚠️.

**Simulation:** 60 days; days 1–21 <100 tx/day → viral ramp → plateau ~3,000/day (1:100 scale) ≈ 100k tx, ~20k users, ~270 MB (Atlas M0 = 512 MB). Modes: `setup`, `reset`, `backfill`, `live` (inserts + pending → final updates).
**Planted messiness:** late status updates, stuck pending (~0.5%), lookback duplicates, orphans, schema drift (`network_type` from day 45), status casing (`SUCCESS`), 23:00–23:59 UTC tx (WAT boundary), test accounts, late mobile events.

**Q24 decision (generator safety):** deterministic generation (fixed seed + uuid5 IDs), parents before children (Postgres then Mongo), upserts (`ON CONFLICT DO NOTHING`, Mongo `_id` upsert), day-by-day checkpoints, `reset` for a clean slate.

## 6. Progress

| Step | Status |
|---|---|
| 0 Prereqs (Docker, uv, Git, Atlas M0, Supabase) | ✅ |
| 1 Skeleton + SeaweedFS lake (`make smoke` OK) | ✅ (todo: pin SeaweedFS version tag) |
| 2a Postgres schema + RLS + read-only role | ✅ |
| 2b Mongo collections + validators + indexes (`make mongo-setup`) + samples | ✅ verified |
| 2c Python generator written: `generator/{settings,pricing,world,postgres_sink,mongo_sink,live,cli}.py` + `config/*.yaml`; Makefile `gen-setup / seed [DAYS=N] / live / stats / gen-reset` | 🧪 **written, user testing** (setup_collections.js + make mongo-setup removed) |
| 3 Extractor → bronze | ⬜ |
| 4 dbt silver/gold (+ tests) | ⬜ |
| 5 Airflow (compose profiles, mem limits) | ⬜ |
| 6 Metabase dashboard (watch DuckDB single-writer lock) | ⬜ |
| 7 Terraform AWS blueprint | ⬜ |
| 8 GitHub Actions CI | ⬜ |
| 9 Docs: README, decisions.md, business_questions.md | ⬜ |

**Planned:** generator `setup` command replaces `setup_collections.js` (then delete JS + `make mongo-setup`).

## 7. Environment notes

- Repo: `~/Documents/CDE/Project/transferverse-data-platform` (Linux, VS Code). RAM 22 GB but only ~5.7 GB free → use compose profiles + memory limits.
- Disable the VS Code **MSSQL** extension for this workspace (false errors on Postgres SQL).
- `.env` values must be **unquoted** (Docker `--env-file` keeps quotes).
- Atlas UI auto-converts numbers to Long → test validators via mongosh, not the UI.
- Atlas SRV DNS can time out (`queryTxt ETIMEOUT`) → retry or `--dns 8.8.8.8`.

## 8. Lessons for decisions.md (real incidents)

1. MinIO archived → swapped to SeaweedFS by changing one line (depend on the S3 API, not a vendor).
2. Atlas UI changed the input type → test through the real data path.
3. mongosh `runCommand` fails silently → always check server responses and verify.
4. DNS timeout → extractor needs retries with backoff.
5. RLS with no policy returns 0 rows silently → explicit policies + "0 rows" warning in extractor.
