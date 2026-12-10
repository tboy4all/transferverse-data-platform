# Source contract — MongoDB Atlas (`transferverse` database)

This document describes the shape of the two MongoDB collections the analytics platform reads from,
**why** each field exists, and the rules the data must follow. It is the agreement between the
app team (who write the data) and the data team (who read it).

Files:

| File | Purpose |
|---|---|
| `generator/mongo/setup_collections.js` | Creates the collections, validators and indexes (safe to re-run) |
| `generator/mongo/samples/transactions.sample.json` | 7 example transactions covering every shape |
| `generator/mongo/samples/app_events.sample.json` | 7 example events: one full funnel + edge cases |

---

## 1. Global rules

| Rule | Why |
|---|---|
| **Money is BSON `long` (Int64), in kobo** (₦1 = 100 kobo) | Floats are inexact (0.1 + 0.2 ≠ 0.3). Int32 overflows at 2,147,483,647 kobo = **₦21.4M**, below Tier 3 limits |
| **All timestamps are BSON `date`, stored in UTC** | One unambiguous time. Converted to WAT (Africa/Lagos, UTC+1) only in the gold layer |
| **`_id` is the business UUID (string)** | One ID instead of two → one less index on the 512 MB free tier. Joins cleanly to Postgres UUIDs |
| **No hard deletes** | A deleted document leaves nothing for the extractor to see |
| **New fields are allowed; renaming/retyping fields is not** (without telling the data team) | Additive change is safe thanks to the bronze JSON envelope; renames silently break metrics |

---

## 2. Collection `transactions`

**Grain: one document per transaction**, created by the *initiator*.
An intra transfer from Ada to Bola is **one** document (`user_id` = Ada, Bola in `counterparty`),
not two ledger entries — two would double-count every transfer in "daily transactions".

| Field | Type | Example | Meaning / why |
|---|---|---|---|
| `_id` | string (UUID) | `d4444444-…` | The transaction ID. Renamed to `transaction_id` in silver |
| `reference` | string, **unique** | `TV-20261104-000004` | Human/bank reference for support and reconciliation. Unique index = no duplicate payment |
| `user_id` | string (UUID) | `a2222222-…` | **Initiator** → `core.users.id` in Postgres |
| `wallet_id` | string (UUID) | `b2222222-…` | Initiator's wallet → `core.wallets.id` |
| `category` | enum | `transfer` | `transfer` \| `bills` \| `lifestyle` — top of the hierarchy |
| `txn_type` | string | `interbank` | See catalog §2.2 |
| `subtype` | string \| null | `WAEC`, `MTN` | Third level of the hierarchy (biller / exam body) |
| `direction` | enum | `debit` | From the initiator's side: `debit` = money out (user acted), `credit` = money in (received → does **not** make a user "active") |
| `amount_kobo` | long ≥ 1 | `12000000` | Value moved (₦120,000) |
| `fee_kobo` | long ≥ 0 | `1000` | Fee from the pricing rules **at creation time**. Counts as revenue **only if `status = success`** |
| `levy_kobo` | long ≥ 0 | `5000` | Government levy. **Pass-through — never revenue** |
| `commission_kobo` | long ≥ 0 | `2000` | What the biller pays TransferVerse. Revenue if success |
| `currency` | string(3) | `NGN` | Future-proofing for multi-currency |
| `status` | string | `failed` | Expected: `pending` → `success` \| `failed`. **Not enforced** by the validator (see §4) |
| `failure_reason` | string \| null | `bank_timeout` | See §2.3 — classified as user- or system-caused |
| `counterparty` | object | see §2.1 | Who received the money — shape depends on `counterparty.type` |
| `channel` | enum | `android` | `android` \| `ios` \| `web` |
| `status_history` | array of `{status, at}` | | Every status change with its time → time-to-settle analysis (v2) |
| `created_at` | date | | When the transaction was initiated. Basis of "daily transactions" (WAT date) |
| `updated_at` | date | | Last change. **The extractor's watermark** |

### 2.1 `counterparty` — one field, three shapes (discriminator pattern)

`counterparty.type` tells the reader which fields follow:

| `type` | Used by | Fields |
|---|---|---|
| `external_bank` | interbank, withdrawal, wallet_funding | `bank_code` (CBN code, e.g. `033`), `account_number_masked` |
| `internal` | intra | `user_id`, `wallet_id` (a TransferVerse user — joinable to Postgres) |
| `biller` | all bills | `biller_code` (e.g. `MTN`), `customer_ref_masked` (phone/meter/smartcard) |

Account numbers and customer references are **masked at the source** — the full value never reaches the lake.

### 2.2 Transaction type catalog & pricing (lives in `generator/config/fees.yaml`)

| category | txn_type | subtype examples | direction | Customer fee | Levy | Commission |
|---|---|---|---|---|---|---|
| transfer | `interbank` | – | debit | ₦10 | ₦50 if amount ≥ ₦10,000 | – |
| transfer | `intra` | – | debit | free | – | – |
| transfer | `withdrawal` (to user's own linked bank account) | – | debit | ₦10 ⚠️ | – ⚠️ | – |
| transfer | `wallet_funding` | – | **credit** | free | – | – |
| bills | `airtime`, `data` | MTN, AIRTEL, GLO, 9MOBILE | debit | free | – | ⚠️ ~2% |
| bills | `electricity` | IKEDC, EKEDC, AEDC | debit | free | – | ⚠️ ~1% |
| bills | `tv` | DSTV, GOTV, STARTIMES | debit | free | – | ⚠️ ~1.5% |
| bills | `water`, `betting` | – | debit | free | – | ⚠️ ~1% |
| bills | `education` | WAEC, JAMB | debit | free | – | ⚠️ ₦50 flat |
| lifestyle | `gift_card` | – | debit | ⚠️ 1.5%, cap ₦2,000 | – | – |
| lifestyle | `travel` | – | debit | ⚠️ ₦500 | – | – |

⚠️ = simulation assumption, to be confirmed with the business. Nigerian transfer charges and the
₦50 levy have changed in recent reforms — verify current rules before treating these as real.

### 2.3 Failure reasons

| failure_reason | Class | Meaning |
|---|---|---|
| `insufficient_funds` | user | Balance too low |
| `limit_exceeded` | user | Above the KYC tier limit → upgrade nudge opportunity |
| `invalid_pin` | user | Wrong PIN |
| `invalid_account` | user | Recipient account doesn't exist |
| `bank_timeout` | system | Receiving bank didn't respond |
| `nibss_unavailable` | system | Interbank switch down |
| `biller_unavailable` | system | MTN/DSTV/etc. API down |
| `internal_error` | system | Our own bug |

Gold reports **system failure rate** and **user failure rate** separately; the CEO mainly cares about *system*.

---

## 3. Collection `app_events`

**Grain: one document per thing the user did in the app.** Events are **immutable** — never updated —
so they have no `updated_at`; the watermark is `received_at`.

| Field | Type | Example | Meaning / why |
|---|---|---|---|
| `_id` | string (UUID) | `e4444444-…` | Event ID |
| `user_id` | string \| null | `a1111111-…` | **null before login** (e.g. `app_opened`) |
| `session_id` | string (UUID) | | Groups events of one app visit. UUID so phones can't collide |
| `event_type` | string | `transaction_completed` | From the catalog §3.1, `object_action` naming |
| `platform` | enum | `android` | `android` \| `ios` \| `web` |
| `app_version` | string | `1.4.2` | "Did release 1.5.0 break something?" |
| `client_ts` | date | | **Phone clock** — when the user did it. Can be wrong or hours late |
| `received_at` | date | | **Server clock** — when we got it. **The extractor's watermark** |
| `properties` | object | `{txn_type: "intra"}` | Event-specific details. Reference IDs, **don't copy** transaction data |

Why two timestamps: a phone offline at 09:00 may only deliver its events at 14:00. A watermark on
`client_ts` would already have moved past 09:00 and **the event would never be extracted**.

Why so few fields: MongoDB stores every field **name** inside every document. With ~500k events,
each extra field costs space many times over — and things like device model, IP or GPS are PII anyway.

### 3.1 Event catalog

Product types go into `properties.txn_type`, **not** into the event name. Four generic transaction
events cover every product (airtime, data, TV, withdrawal, …) and keep working when new products launch —
instead of 40+ events like `airtime_started`, `tv_started`, …

| Journey | event_type | properties |
|---|---|---|
| Onboarding | `app_opened` | – |
| | `signup_started` | – |
| | `otp_verified` | – |
| | `signup_completed` | – |
| Auth | `login_succeeded` | `method` (pin / biometric) |
| | `login_failed` | `reason` |
| | `logged_out` | – |
| KYC | `kyc_started` | `target_tier` |
| | `kyc_submitted` | `target_tier` |
| Navigation | `screen_viewed` | `screen` |
| Money | `transaction_started` | `txn_type` |
| | `transaction_confirmed` (PIN entered) | `txn_type`, `transaction_id` |
| | `transaction_completed` | `txn_type`, `transaction_id` |
| | `transaction_failed` | `txn_type`, `transaction_id`, `failure_reason` |

KYC **approval** is not an app event — it happens in the backend and lives in Postgres `kyc_records`.

### 3.2 Funnels this enables

| Funnel | Steps | Business question |
|---|---|---|
| Signup | `app_opened` → `signup_started` → `otp_verified` → `signup_completed` | Where do new users drop off? (OTP SMS delivery is a classic Nigerian pain point) |
| Transaction | `transaction_started` → `transaction_confirmed` → `transaction_completed` | Of users who start paying, how many finish? Split by `txn_type` |
| KYC | `kyc_started` → `kyc_submitted` → approved (Postgres) | How many users try to upgrade, and how many succeed? |

---

## 4. Validation: schemaless is both an advantage and a risk

- **Advantage (app team):** ship fast, add fields without migrations, polymorphic data
  (`counterparty`) fits naturally.
- **Risk (data team):** nothing stops wrong types, typos in field names, inconsistent values or missing fields.

**Our balance:** a `$jsonSchema` validator that enforces **types and required fields** (e.g. money must be `long`),
but deliberately:

- does **not** restrict `status` values → real-world messiness (`"SUCCESS"`) can still arrive, and silver/dbt tests must handle it;
- does **not** set `additionalProperties: false` → new fields (schema drift, e.g. `network_type` from day 45) are accepted.

> Schemaless moves validation from the database to the pipeline. We added a light validator at the
> source and strict tests in silver.

---

## 5. Indexes (each one costs space on the 512 MB tier)

| Collection | Index | Why |
|---|---|---|
| transactions | `_id` (automatic) | Primary key |
| transactions | `updated_at` | Fast incremental extraction (watermark) |
| transactions | `reference` (unique) | No duplicate payments (idempotency) |
| app_events | `_id` (automatic) | Primary key |
| app_events | `received_at` | Fast incremental extraction (watermark) |

---

## 6. Size budget (Atlas M0 = 512 MB)

| | Docs | Avg size | Data |
|---|---|---|---|
| transactions | ~100,000 | ~0.8 KB | ~80 MB |
| app_events | ~500,000 | ~0.3 KB | ~150 MB |
| indexes | | | ~40 MB |
| **Total** | | | **≈ 270 MB** (headroom ≈ 240 MB) |

---

## 7. Sample data — what each example demonstrates

**transactions.sample.json**

| _id prefix | Shows |
|---|---|
| `d4444444` | Interbank ≥ ₦10k, **failed** (system: `bank_timeout`) — fee + levy recorded but not earned |
| `d2222222` | Intra transfer, `counterparty.type = internal` |
| `d1111111` | Wallet funding — `direction = credit` (receiving, not "active") |
| `d5555555` | Airtime with commission, created **23:30 UTC = 00:30 WAT next day** (timezone boundary) |
| `d6666666` | WAEC, still **pending** (subtype + pending handling) |
| `d7777777` | Withdrawal to own bank account |
| `d8888888` | Data purchase with messy status **`"SUCCESS"`** (passes the validator on purpose) |

**app_events.sample.json**: `e1`–`e5` are one complete session (anonymous `app_opened` → login →
started → confirmed → completed, linked to transaction `d2222222`); `e6` arrives **5 hours late**
(offline phone); `e7` contains the new drift field **`network_type`**.

> The sample IDs (`a1111111-…`) do not exist in Postgres yet → they are **orphans**, which is fine for
> learning. The generator's `reset` / `backfill` will clear them and create consistent data.
