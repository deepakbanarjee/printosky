# Supabase Schema — Printosky + OSP-Academics

**Roadmap reference:** [`roadmap-2026-05.md`](../) TASK-019.
**Project:** `mlhuwlnwwwxdnqafelko` (printosky.com).
**Generated:** 2026-05-12 from live `information_schema`.

This document is the canonical schema reference for the shared Supabase database used by `printosky` (this repo) and `osp-academics` (sibling repo at `C:/PY/osp-academics/`). It lists every table, who owns it, and the columns + types as they exist in production *right now*.

---

## How to use this doc

1. **Before adding a column** anywhere in either repo, find the table below. Confirm the owner. Edit the doc in the same PR as the migration. Drift between this doc and live Supabase should be caught by `scripts/check_schema.py` (TASK-016).
2. **Before reading from a table** in either repo, check the owner column. Don't read columns owned by the other product without coordinating; ownership encodes who has the freedom to break the column.
3. **Convention:** the `printosky` repo owns this file. PRs from `osp-academics` that add columns must include the migration SQL in `printosky/api/migrations/` and an update here.

---

## Quick stats

| | |
|---|---|
| Tables | 37 |
| Views | 3 (`epson_daily`, `konica_daily`, `pb_api_calls_by_job`) — all `security_invoker=true` |
| Foreign keys | **1** (`referral_credits.referrer_code → referrers.code`) |
| Tables without RLS | **2** (both 18 Aug incident backups) — see [Security gaps](#security-gaps) |
| Owning products | printosky (32), osp-academics (1), shared (3) |

The schema is heavily denormalized — only one FK exists in the whole database. Cross-table integrity is enforced at the application layer (or not at all). Worth documenting per-table; not worth a mass FK-introduction project.

---

## Owner legend

- 🟦 **printosky** — owned by this repo. Migrations land in `api/migrations/`. Read/write from `db_cloud.py` and `api/index.py`.
- 🟪 **osp-academics** — owned by the sibling repo. Migrations should land there but historically have landed here.
- 🟧 **shared** — both products write. Schema changes require sync across both repos.

---

## Tables

### Print job pipeline 🟦

#### `jobs` 🟦
Single print-job records. Primary key for everything print-related.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `job_id` | text | NO | — | **PK** — `OSP-YYYYMMDD-NNNN` |
| `store_id` | text | NO | `'OSP'` | partition key (multi-store) |
| `received_at` | text | YES | — | ISO-8601 string (legacy from SQLite) |
| `filename` | text | YES | — | original filename |
| `file_extension` | text | YES | — | |
| `file_size_kb` | real | YES | — | |
| `source` | text | YES | — | `whatsapp` / `walk-in` / `b2b` |
| `sender` | text | YES | — | customer phone |
| `status` | text | YES | — | `Pending` / `Paid` / `Printed` / `Delivered` |
| `customer_name` | text | YES | — | |
| `service_type` | text | YES | — | |
| `amount_quoted` | real | YES | — | ₹ |
| `amount_collected` | real | YES | — | ₹ |
| `payment_mode` | text | YES | — | `upi` / `cash` / `razorpay` |
| `completed_at` | text | YES | — | |
| `page_count` | integer | YES | `0` | |
| `filepath` | text | YES | — | local hot-folder path |
| `copies` | integer | YES | `1` | |
| `finishing` | text | YES | — | `staple` / `spiral` / `thermal` / `lam_*` / etc. |
| `invoiced` | boolean | YES | `false` | |
| `invoice_number` | text | YES | — | |
| `notes` | text | YES | — | staff annotations |
| `razorpay_payment_id` | text | YES | — | |
| `printer` | text | YES | — | `Konica` / `Epson` |
| `colour` | text | YES | — | `bw` / `colour` / `mixed` |
| `size` | text | YES | — | `A4` / `A3` / `Legal` / ... |
| `printed_by` | text | YES | — | staff id |
| `file_source` | text | YES | — | |
| `colour_page_map` | text | YES | — | JSON: which pages are colour |
| `colour_confirmed` | integer | YES | `0` | bool-as-int (legacy) |
| `parent_job_id` | text | YES | — | for sub-jobs |
| `is_sub_job` | integer | YES | `0` | bool-as-int |
| `sub_job_type` | text | YES | — | |
| `collation_warning` | integer | YES | `0` | bool-as-int |
| `dtp_pages` | integer | YES | `0` | DTP work |
| `graph_count` | integer | YES | `0` | |
| `editing_minutes` | integer | YES | `0` | |
| `file_url` | text | YES | — | Supabase Storage URL |
| `assigned_store_id` | text | YES | — | **multistore routing** (TASK-006) |
| `pickup_code` | text | YES | — | unique 7-char code (multistore) |
| `pickup_ready_at` | timestamptz | YES | — | |
| `delivered_at` | timestamptz | YES | — | |
| `take_rate_amount` | real | YES | — | platform fee for partner stores |
| `route_transfer_id` | text | YES | — | Razorpay Route transfer id |
| `print_spec` | jsonb | YES | — | full-fidelity auto-print settings (v35) |
| `service_kind` | text | YES | — | **v38** post-press service without printing: `copy` / `scan` / `laminate` / `foil` / `bind` / `cut` / `punch` / `photo` / `dtp` / `other`. **NULL = ordinary print job** |
| `service_meta` | jsonb | YES | — | v38 — per-kind quantities priced by `rate_card.calculate_service_quote()` |
| `finishing_store_id` | text | YES | — | v38 — store doing the finishing, when not the selling store |
| `finishing_status` | text | YES | — | v38 — `sent` / `at_finisher` / `returned` |
| `dropoff_reminded_at` | text | YES | — | v41 — when the "bring your item in" nudge went. NULL = not yet reminded, and a booking is never cancelled before it is |
| `finishing_sent_at` | text | YES | — | v40 — when the job LEFT for the finisher. What the 48h digest line ages from; NULL = out, age unknown. **Not** `received_at`, which is when the customer handed it over |
| `print_amount` | real | YES | — | v38 — ₹ split of `amount_quoted`: printing |
| `finishing_amount` | real | YES | — | v38 — ₹ split of `amount_quoted`: finishing, as charged |
| `finishing_internal_amount` | real | YES | — | v38 — ₹ the finishing store keeps on an inter-store job |
| `item_received_at` | timestamptz | YES | — | v38 — customer's physical item reached the counter (drop-off bookings) |

`service_kind IS NULL` is the print-job path and must stay so: every existing
"pending print" / printer-breakdown query filters on it rather than learning a
new table. Migration: [`api/migrations/SCHEMA_v38_service_jobs.sql`](../api/migrations/SCHEMA_v38_service_jobs.sql);
store SQLite gets the same columns as `TEXT`/`REAL` from
[`db_migrations.SERVICE_JOB_COLUMNS`](../db_migrations.py), applied by
`watcher.setup_database()` on every start because store PCs never run `fix_db.py`.

#### `job_batches` 🟦
Multi-job WhatsApp orders that share a single payment link.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `batch_id` | text | NO | — | **PK** |
| `phone` | text | YES | — | |
| `job_ids` | text | YES | — | comma-separated `job_id` list |
| `status` | text | YES | `'pending'` | |
| `total_amount` | real | YES | — | ₹ |
| `razorpay_link_id` | text | YES | — | |
| `link_sent_at` | text | YES | — | |

#### `job_events` 🟦
Status-transition audit log per job.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `job_id` | text | NO | — | |
| `staff_id` | text | YES | — | who triggered |
| `action` | text | NO | — | |
| `from_status` | text | YES | — | |
| `to_status` | text | YES | — | |
| `notes` | text | YES | — | |
| `duration_sec` | integer | YES | — | |
| `created_at` | timestamptz | YES | `now()` | |

#### `job_reviews` 🟦
Post-job rating / feedback collected via WhatsApp.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `job_id` | text | NO | — | |
| `phone` | text | YES | — | |
| `rating` | integer | YES | — | 1–5 |
| `feedback` | text | YES | — | |
| `review_sent` | integer | YES | `0` | bool-as-int |
| `created_at` | timestamptz | YES | `now()` | |

#### `konica_jobs` 🟦
Raw Konica printer job log (one row per Konica-side job).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `store_id` | text | NO | `'OSP'` | |
| `job_number` | integer | NO | — | Konica's internal job # |
| `job_type` | text | YES | — | `Print` / `Copy` / `Scan` / `Fax` |
| `user_name` | text | YES | — | Windows username (see KONICA_USER_PC_MAP) |
| `file_name` | text | YES | — | |
| `result` | text | YES | — | `OK` / error |
| `num_pages` | integer | YES | — | requested |
| `pages_printed` | integer | YES | — | actual |
| `mono_pages` | integer | YES | — | |
| `color_pages` | integer | YES | — | (US spelling here, intentional — Konica's XML) |
| `copies` | integer | YES | — | |
| `job_date` | text | YES | — | `YYYY/MM/DD HH:MM:SS` (Konica format) |
| `print_end_date` | text | YES | — | |
| `paper_size` | text | YES | — | |
| `paper_type` | text | YES | — | |
| `attributed_to` | text | YES | — | staff_id; populated by `attribute_konica_jobs()` (currently 0/4507 — see [[feature-graveyard-triage-2026-05]]) |

#### `epson_jobs` 🟦
Raw Epson printer job log. Heavier than Konica (173k rows from delta-polling).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `store_id` | text | NO | `'OSP'` | |
| `source` | text | NO | `'delta'` | `delta` (SNMP) / `webui` |
| `job_number` | text | YES | — | |
| `job_type` | text | YES | — | |
| `user_name` | text | YES | — | |
| `file_name` | text | YES | — | |
| `result` | text | YES | — | |
| `pages_printed` | integer | YES | — | |
| `mono_pages` | integer | YES | — | |
| `color_pages` | integer | YES | — | |
| `copies` | integer | YES | — | |
| `paper_size` | text | YES | — | |
| `job_date` | text | YES | — | |
| `print_end_date` | text | YES | — | |
| `snmp_total_before` | bigint | YES | — | total counter before this job |
| `snmp_total_after` | bigint | YES | — | total counter after |
| `delta_pages` | integer | YES | — | derived (after − before) |
| `attributed_job_id` | text | YES | — | link to `jobs.job_id` if matched |
| `imported_at` | text | YES | — | |

#### `daily_summary` 🟦
Per-day, per-store roll-up. Written by an end-of-day cron.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `store_id` | text | NO | `'OSP'` | **PK part 1** |
| `date` | text | NO | — | **PK part 2** — `YYYY-MM-DD` |
| `total_jobs` | integer | YES | — | |
| `completed` | integer | YES | — | |
| `pending` | integer | YES | — | |
| `revenue` | real | YES | — | ₹ |
| `cash` | real | YES | — | ₹ |
| `upi` | real | YES | — | ₹ |
| `synced_at` | text | YES | — | |

#### `routing_decisions` 🟦
Multistore routing engine decisions (one per dispatched job).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `job_id` | text | NO | — | |
| `decided_at` | timestamptz | NO | `now()` | |
| `eligible_stores` | jsonb | NO | — | list of `store_id` |
| `scores_json` | jsonb | NO | — | per-store score breakdown |
| `chosen_store_id` | text | NO | — | |
| `reason` | text | YES | — | human-readable |
| `reroute_count` | integer | NO | `0` | |
| `notes` | text | YES | — | |

#### `partners` 🟦
Multistore partner-store registry.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `store_id` | text | NO | — | **PK** |
| `name` | text | NO | — | |
| `type` | text | YES | `'Spoke'` | `Hub` / `Spoke` |
| `contact` | text | YES | — | |
| `phone` | text | YES | — | |
| `location` | text | YES | — | |
| `territory` | text | YES | — | |
| `equipment` | text | YES | — | |
| `commission` | real | YES | `0` | % |
| `status` | text | YES | `'Active'` | |
| `notes` | text | YES | — | |
| `joined_at` | text | YES | — | |
| `kyc_status` | text | YES | `'pending'` | |
| `capabilities_json` | jsonb | YES | `'{}'` | what jobs this store can fulfil |
| `capacity_jobs_per_day` | integer | YES | `0` | |
| `pickup_address` | text | YES | — | |
| `pickup_hours_json` | jsonb | YES | `'{}'` | |
| `geo_lat` | double precision | YES | — | |
| `geo_lng` | double precision | YES | — | |
| `take_rate_pct` | real | YES | `10.0` | platform %, default 10 |
| `route_account_id` | text | YES | — | Razorpay Route sub-merchant id (TASK-002) |
| `dispatch_whatsapp` | text | YES | — | partner staff WhatsApp number |
| `display_pickup_label` | text | YES | — | e.g. "Oxygen Thrissur" |

#### `processed_webhooks` 🟦
Webhook idempotency dedupe table (TASK-013).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `event_id` | text | NO | — | **PK** — wamid / razorpay event id, or `say:<hash>` for an outbound message (`repeat_guard.py`) |
| `handler` | text | NO | — | `meta` / `razorpay_print` / `razorpay_acad` / `outbound` |
| `received_at` | timestamptz | NO | `now()` | |
| `result` | jsonb | YES | — | optional handler return |

---

### WhatsApp bot 🟦

#### `bot_sessions` 🟦
State-machine state per customer phone.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `phone` | text | NO | — | **PK** — `91XXXXXXXXXX` |
| `job_id` | text | YES | — | current draft job |
| `step` | text | YES | — | state machine step |
| `size` / `colour` / `layout` / `multiup_per` / `multiup_sided` | text | YES | — | per-step selections |
| `copies` | integer | YES | — | |
| `finishing` | text | YES | — | |
| `delivery` | integer | YES | `0` | bool-as-int |
| `page_count` | integer | YES | `0` | |
| `batch_id` / `current_job_index` / `jobs_json` | mixed | YES | — | batch mode |
| `saved_json` / `job_settings_json` | text | YES | `'{}'` | session blobs |
| `updated_at` | text | YES | — | legacy text timestamp |
| `prev_step` | text | YES | — | for back-button |
| `referral_code` | text | YES | — | captured `ref_CODE` in greeting |
| `needs_human` | boolean | NO | `false` | **TASK-009** — `help` keyword flag |
| `last_help_request_at` | timestamptz | YES | — | **TASK-009** — most recent help request |

#### `conversation_log` 🟦
Inbound + outbound message history.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `phone` | text | NO | — | |
| `direction` | text | NO | — | `inbound` / `outbound` |
| `message_type` | text | NO | `'text'` | `text` / `image` / `document` / `audio` / `video` |
| `body` | text | YES | — | text body or caption |
| `filename` | text | YES | — | for media |
| `job_id` | text | YES | — | link to `jobs.job_id` |
| `created_at` | timestamptz | NO | `now()` | |
| `media_url` | text | YES | — | Supabase Storage URL for media |

#### `whatsapp_contacts` 🟦
Phone → name map, last-seen timestamp.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `phone` | text | NO | — | **PK** |
| `name` | text | YES | — | from Meta profile.name |
| `last_seen_at` | timestamptz | YES | — | last inbound message time |
| `created_at` | timestamptz | NO | `now()` | |
| `first_ad_source_id` | text | YES | — | **v42** — Meta ad id of the ad that first brought them in |
| `first_ctwa_clid` | text | YES | — | v42 — click id of that first ad click |
| `first_ad_at` | timestamptz | YES | — | v42 — when it happened. NULL = never arrived from an ad. Written once, never overwritten |

#### `ad_clicks` 🟦
Click-to-WhatsApp ad arrivals — the join between Meta ad spend and revenue.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigserial | NO | sequence | **PK** |
| `phone` | text | **YES** | — | WhatsApp number. NULL on Instagram rows (v45) |
| `igsid` | text | YES | — | Instagram-Scoped ID. NULL on WhatsApp rows (v45) |
| `channel` | text | NO | `'whatsapp'` | `whatsapp` / `instagram` |
| `wamid` | text | YES | — | **unique** — the message that carried the referral (a wamid, or an Instagram `mid`) |
| `source_type` | text | YES | — | `ad` / `post` |
| `source_id` | text | YES | — | Meta ad id — groups clicks per ad |
| `source_url` | text | YES | — | |
| `ctwa_clid` | text | YES | — | click id; the only handle the Conversions API accepts |
| `headline` / `body` | text | YES | — | ad copy as served to this person |
| `clicked_at` | timestamptz | NO | `now()` | |

Written by `_process_meta_webhook` from the `referral` object Meta attaches to
the first message after an ad click. Meta sends it **once** and never resends
it, so a failed write alerts rather than logging — see
[FAIL_LOUD.md](FAIL_LOUD.md). Migration:
[`api/migrations/SCHEMA_v42_ad_attribution.sql`](../api/migrations/SCHEMA_v42_ad_attribution.sql),
extended for Instagram by
[`SCHEMA_v45_instagram_dm.sql`](../api/migrations/SCHEMA_v45_instagram_dm.sql).

`phone` and `igsid` are the two identities a click can arrive with, and a
`CHECK` requires exactly one of them to be present. An IGSID is deliberately
NOT stored in `phone`: `_normalize_phone()` strips every non-digit and
prepends `91` to anything ten digits long, so an IGSID that went through it
would come out as a phone number belonging to somebody else.
Store PCs never read this table; it is cloud-only.

Read back by `db_cloud.ad_report()` behind `GET /admin/ads/report?days=N`
(admin-password auth), which powers the **Ads** tab on the admin console.
Revenue is credited first-touch and only forwards — a customer belongs to the
first ad they ever clicked, and only orders dated at or after that click count,
so an existing customer who taps an ad cannot hand it their order history.
Spend is deliberately absent: Meta never sends it to this database.

The report also follows the **referral chain** — `ad_clicks.phone` →
`referrers.label` → `referral_credits` → the referred order's own value — and
reports it as `referred_revenue`, separate from direct. The live campaign
("Print your Thesis for ₹0") pays the clicker in free printing for recruiting
classmates, so its clicker is worth ₹0 direct by design; scoring it on direct
revenue alone would call a working ad a failure. An order is never counted in
both halves.

#### `instagram_threads` 🟦
One row per person who has DMed the Printosky Instagram profile. The
`whatsapp_contacts` of a channel with no phone numbers.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `igsid` | text | NO | — | **PK** — Instagram-Scoped ID: unique to this person *and* this business account |
| `username` | text | YES | — | @handle, when Meta sends it |
| `name` | text | YES | — | |
| `first_ad_id` | text | YES | — | the ad that introduced them — first touch, never overwritten |
| `first_ad_ref` | text | YES | — | the ad's `ref` payload |
| `first_ad_at` | timestamptz | YES | — | |
| `welcomed_at` | timestamptz | YES | — | the welcome-once guard |
| `needs_human` | boolean | NO | `false` | what the chat-audit digest counts |
| `last_inbound_at` / `last_outbound_at` | timestamptz | YES | — | |
| `created_at` / `updated_at` | timestamptz | NO | `now()` | |

Written by `api/index._handle_instagram_message`. Migration:
[`api/migrations/SCHEMA_v45_instagram_dm.sql`](../api/migrations/SCHEMA_v45_instagram_dm.sql).

**`welcomed_at` is a column here and a query on WhatsApp.** The WhatsApp side
asks `conversation_log` whether an outbound exists since the click
(`db_cloud.ad_welcome_already_sent`); a thread with no phone number cannot be
looked up that way, and a welcome that fires on every message reads as a
broken bot. Both err towards *already sent* on a failed lookup: one missing
welcome is a single silent message, a repeating one is visibly broken.

**Instagram is not in the SLA sweep.** `sla_breaches()` groups
`conversation_log` by `phone`, and its cooldown lives in `whatsapp_contacts`,
which an IGSID never matches — so an Instagram thread in that sweep would be
alerted every 30 minutes forever. v45 filters the function to
`channel = 'whatsapp'`; `needs_human` here plus the `instagram.queue`
watchdog check is what watches this channel instead.

#### `ad_conversions` 🟦
What Meta was told back — the other half of `ad_clicks`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigserial | NO | sequence | **PK** |
| `order_id` | text | NO | — | **unique** — job id, batch id or order code. Also sent as Meta's `event_id` |
| `phone` | text | NO | — | |
| `ctwa_clid` | text | NO | — | the click being credited |
| `source_id` | text | YES | — | Meta ad id, denormalised for the report |
| `event_name` | text | NO | `'Purchase'` | |
| `value_inr` | numeric | YES | — | what the order was worth |
| `currency` | text | NO | `'INR'` | |
| `ok` | boolean | NO | `false` | did Meta accept it |
| `error` | text | YES | — | why it did not |
| `fbtrace_id` | text | YES | — | Meta's own handle for the request |
| `sent_at` | timestamptz | NO | `now()` | |

Written by `meta_capi.report_purchase()` from both payment paths —
`_process_razorpay_payment` (single and batch, keyed on the payment's
reference so a batch is one conversion, not one per job) and
`db_cloud.mark_job_paid_manual` for cash and counter UPI. Migration:
[`api/migrations/SCHEMA_v43_ad_conversions.sql`](../api/migrations/SCHEMA_v43_ad_conversions.sql).

**The failed rows are the point.** A boolean "sent" column on `jobs` would keep
the successes and lose every conversion Meta refused, which is the same silence
`ad_clicks` exists to end. `db_cloud.ad_conversion_exists()` therefore matches
on `ok = true`: a failed row must not become its own tombstone, or the first
outage would retire that conversion permanently. The retry queue is
`SELECT * FROM ad_conversions WHERE NOT ok`.

Counts surface on `ad_report()` as `conversions` (`sent` / `failed` /
`value_inr` / `last_error` / `configured`). Needs `META_CAPI_DATASET_ID` set;
until it is, an attributable conversion alerts rather than vanishing — see
[FAIL_LOUD.md](FAIL_LOUD.md).

#### `customer_profiles` 🟦
Last-used selections per phone — pre-fills bot prompts.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `phone` | text | NO | — | **PK** |
| `last_size` / `last_colour` / `last_layout` / `last_finishing` | text | YES | — | |
| `last_copies` | integer | YES | — | |
| `last_delivery` | integer | YES | `0` | bool-as-int |
| `updated_at` | text | YES | — | |

---

### Printer hardware 🟦

#### `printer_counters` 🟦
Page-count snapshots over time. Konica + Epson.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `store_id` | text | NO | `'OSP'` | |
| `printer` | text | NO | — | **lowercase** — `konica` / `epson` |
| `polled_at` | text | NO | — | ISO-8601 string |
| `method` | text | YES | — | `snmp` / `webui` |
| `total_pages` / `print_bw` / `copy_bw` / `print_colour` / `copy_colour` | bigint | YES | — | |

#### `printer_supplies` 🟦
Toner/ink level snapshots. Konica + Epson, ~50k rows polling continuously.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `store_id` | text | NO | `'OSP'` | |
| `polled_at` | text | NO | — | |
| `printer` | text | NO | — | **lowercase** — `konica` / `epson` |
| `supply_index` | integer | NO | — | per-printer supply slot |
| `description` | text | YES | — | `Ink Cyan` / `Toner Black` / etc. |
| `max_capacity` | integer | YES | — | |
| `current_level` | integer | YES | — | |
| `pct` | real | YES | — | computed `current_level / max_capacity * 100` |

#### `supply_changes` 🟦
Detected toner/ink replacement events (level jumped up).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `store_id` | text | NO | `'OSP'` | |
| `changed_at` | text | NO | — | |
| `printer` | text | NO | — | |
| `supply_index` | integer | NO | — | |
| `description` | text | YES | — | |
| `level_before` / `level_after` | integer | YES | — | |
| `pct_before` / `pct_after` | real | YES | — | |

---

### Staff / operations 🟦

#### `staff` 🟦
Staff member registry.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | text | NO | — | **PK** — lowercase name |
| `name` | text | NO | — | |
| `pin_hash` | text | NO | — | PBKDF2 (commit `7340794`) |
| `pin_salt` | text | YES | — | required for new PINs; legacy SHA-256 has `NULL` salt |
| `active` | integer | YES | `1` | bool-as-int |
| `created_at` | timestamptz | YES | `now()` | |

#### `staff_sessions` 🟦
Staff login history with idle-logout flag.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | — | **PK** |
| `staff_id` | text | YES | — | |
| `pc_id` | text | YES | — | `PC1` / `PC2` / `PC3` |
| `store_id` | text | YES | — | |
| `login_at` | timestamptz | YES | — | |
| `logout_at` | timestamptz | YES | — | NULL = still logged in |
| `idle_logout` | boolean | YES | `false` | set by `session_timeout.py` |

#### `work_sessions` 🟦
Per-job time tracking (start/pause/resume/end).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `job_id` | text | NO | — | |
| `staff_id` | text | NO | — | |
| `started_at` / `paused_at` / `resumed_at` / `ended_at` | text | YES | — | |
| `total_sec` | integer | YES | — | |
| `paused_sec` | integer | YES | `0` | |
| `notes` | text | YES | — | |
| `created_at` | timestamptz | YES | `now()` | |

#### `rate_card` 🟦
Pricing config. **Mirror of `rate_card.py`** — kept in sync manually. Loaded on print_server boot.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `key` | text | NO | — | **PK** — e.g. `a4_bw_single` |
| `label` | text | NO | — | human label |
| `price` | real | NO | — | ₹ |
| `category` | text | NO | `'print'` | `print` / `finishing` / `dtp` / ... |
| `staff_quote` | boolean | YES | `false` | true = outsourced, needs staff intervention |
| `updated_at` | text | YES | — | |

---

### Marketing 🟦

#### `discount_codes` 🟦
Review-redemption discount codes.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `code` | text | NO | — | **PK** |
| `phone` | text | NO | — | |
| `pct_off` | integer | YES | `10` | |
| `source` | text | YES | `'review'` | |
| `used` | integer | YES | `0` | bool-as-int |
| `created_at` | timestamptz | YES | `now()` | |

#### `referrers` 🟦
Referral campaign codes (e.g. shared with influencers).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `code` | text | NO | — | **PK** |
| `label` | text | NO | — | display name |
| `platform` | text | YES | `'whatsapp'` | |
| `total_orders` | integer | YES | `0` | |
| `total_credited` | integer | YES | `0` | ₹ |
| `created_at` | timestamptz | YES | `now()` | |
| `credit_amount` | integer | NO | `20` | ₹ per referred order |

#### `referral_credits` 🟦
Earned credits per referral-attributed order.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `referrer_code` | text | NO | — | **FK → `referrers.code`** *(only FK in the database)* |
| `customer_phone` | text | NO | — | |
| `order_id` | text | NO | — | |
| `amount_inr` | integer | NO | `20` | |
| `created_at` | timestamptz | YES | `now()` | |
| `redeemed_at` | timestamptz | YES | — | NULL = unredeemed |
| `redeemed_order_id` | text | YES | — | |
| `redeemed_by` | text | YES | — | staff_id |

---

### Academic / Project Builder

#### `academic_orders` 🟪 (osp-academics)
Owned by the sibling `osp-academics` repo. The Phase 1 / Phase 2 / docx generation pipeline reads + writes this. **Schema changes here must be coordinated with osp-academics's `academic_pipeline_worker.py`.**

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `project_id` | text | NO | — | **PK** — `PRJ-…` |
| `customer_name` / `whatsapp_phone` / `course` / `topic` | text | NO | — | |
| `study_area` | text | YES | — | |
| `sample_size` | integer | YES | `100` | |
| `tables_json` | text | YES | — | survey table designs |
| `status` | text | NO | `'order_received'` | state machine |
| `advance_paid` / `balance_paid` | boolean | YES | `false` | |
| `advance_amount` / `balance_amount` | numeric | YES | `500` | ₹ |
| `razorpay_advance_link` / `razorpay_balance_link` | text | YES | — | |
| `phase1_docx_path` / `phase2_docx_path` | text | YES | — | Supabase Storage |
| `drive_url` | text | YES | — | Google Drive backup |
| `payment_mode` | text | YES | — | |
| `college` / `department` / `semester` / `year` / `guide_name` / `guide_designation` / `hod_name` / `register_number` | text | YES | — | cover-page metadata |
| `revision_note` | text | YES | — | |
| `created_at` / `updated_at` | timestamptz | YES | `now()` | |
| `store_id` | text | NO | `'OSP'` | |

#### `project_builder_orders` 🟧 (shared)
Self-serve Project Builder orders. Written by `printosky/api/index.py` (Razorpay webhook handler); read by `osp-academics` (format-fixer pipeline). **No RLS** — see [Security gaps](#security-gaps).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | text | NO | — | **PK** |
| `created_at` | timestamptz | YES | `now()` | |
| `tier` | text | YES | — | service tier |
| `university` / `whatsapp_phone` / `student_name` | text | YES | — | |
| `razorpay_order_id` / `razorpay_payment_id` | text | YES | — | |
| `amount_inr` | integer | YES | — | |
| `storage_path` / `download_url` | text | YES | — | Supabase Storage |
| `status` | text | YES | `'paid'` | |
| `expires_at` | timestamptz | YES | — | download link expiry |

---

### DTP / manuscript transcription 🟦

#### `manuscript_transcripts` 🟦
The handwritten-manuscript OCR queue behind `website/dtp.html`. A staff upload inserts a row at `status='pending'` with the PDF in the `manuscripts` storage bucket; `tools/cloud_transcription_worker.py` on the DTP PC claims it (`pending` → `transcribing`), transcribes page by page with Gemini, and writes `content` + `confidence_data` back after every page so the console can follow along live and a crashed run resumes where it stopped.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | NO | `gen_random_uuid()` | **PK** |
| `filename` | text | NO | — | UNIQUE; also the storage object name |
| `pdf_url` | text | YES | — | public URL in the `manuscripts` bucket |
| `total_pages` / `transcribed_pages` | integer | NO | `0` | resume point for a crashed run |
| `status` | text | NO | `'pending'` | `pending` → `transcribing` → `completed` \| `failed` |
| `mode` | text | NO | `'standard'` | `urgent` picks the bigger Gemini model |
| `content` | text | YES | — | the transcript, appended per page |
| `confidence_data` | jsonb | NO | `'[]'` | per-word OCR confidence `[{word, confidence, flagged, page}]`, read by the low-confidence reviewer in `website/dtp.html`. **Currently always empty** — no Gemini 3.x model supports logprobs, and a trial of asking the model to self-report doubt produced 1 tag in 57 pages (above the flag threshold at that). Column and reviewer kept; nothing populates them |
| `uploaded_by_store` | text | NO | — | store/PC that uploaded it |
| `created_at` / `updated_at` | timestamptz | NO | `now()` | `updated_at` maintained by trigger |

Nothing retries a row that reaches `failed` — the worker only ever claims `pending` and resumes `transcribing` — so a failure here alerts through `ops_watchdog` (`transcription_worker.job`) and is re-queued by hand from the console. `confidence_data` was written by the worker for ten days before the column existed: every write 400'd and the job was marked failed. Add the column **in the same PR as the code that writes it**.

---

#### `transcript_corrections` 🟦
What staff actually fixed. `website/dtp.html` has always let them edit a transcript and save, but the save PATCHes `content` in place — the model's original text was overwritten and lost, so there was no record of how much rework the OCR creates or which words it gets wrong repeatedly. One row per corrected **page**, written by the console after the transcript save lands.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | NO | `gen_random_uuid()` | **PK** |
| `transcript_id` | uuid | NO | — | `manuscript_transcripts.id` |
| `filename` | text | NO | — | denormalised for reading without a join |
| `page` | integer | NO | — | 1-based, matches the `=== PAGE n ===` markers |
| `before_text` / `after_text` | text | NO | — | full page text, model's version and human's |
| `corrected_by` / `store_id` | text | YES | — | store identity; the console has no per-staff login |
| `created_at` | timestamptz | NO | `now()` | |

Stored raw and uninterpreted on purpose. Pulling word-level `before → after` pairs out of these needs Malayalam chillu normalisation (`ൺ` and `ണ്‍` are visually identical, different codepoints — a naive diff reads every one as a correction), and that belongs in Python where it is testable, next to the rule deciding which corrections recur often enough to teach the model. Both are Stage 2, deliberately left undesigned until there are real corrections to design against.

---

#### `book_feedback` 🟦
Star rating and comment left against a book order. Written by the WhatsApp book bot.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | identity | **PK** |
| `order_code` | text | NO | — | the `book_orders` row this rates |
| `phone` | text | YES | — | |
| `rating` | smallint | YES | — | |
| `comment` | text | YES | — | |
| `created_at` / `updated_at` | timestamptz | NO | `now()` | |

#### `book_returns` 🟦
A returned or replaced book order, and how the money was settled. Note the settlement columns are the record of who owes whom after courier costs both ways — `settlement_direction` (`none`/`refund`/`collect`), `settlement_amount`, `settlement_status`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | identity | **PK** |
| `return_code` | text | NO | — | |
| `order_code` | text | NO | — | the order being returned |
| `phone` / `name` | text | YES | — | |
| `returned_items` | jsonb | NO | `'{}'` | |
| `reason` / `condition` / `notes` | text | YES | — | |
| `resolution` | text | NO | `'replacement'` | |
| `replacement_order_code` | text | YES | — | the new order, when replaced |
| `replacement_items` | jsonb | YES | — | |
| `price_delta` | numeric | NO | `0` | |
| `inward_courier` / `outward_courier` | numeric | NO | `0` | ₹ each way |
| `courier_borne_by` | text | NO | `'customer'` | |
| `settlement_direction` | text | NO | `'none'` | |
| `settlement_amount` | numeric | NO | `0` | |
| `settlement_mode` / `settlement_note` | text | YES | — | |
| `settlement_status` | text | NO | `'none'` | |
| `status` | text | NO | `'requested'` | |
| `created_by` | text | YES | — | |
| `created_at` / `updated_at` | timestamptz | NO | `now()` | |

#### `contact_notes` 🟦
Free-text staff notes against a WhatsApp contact, shown in the admin console.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `phone` | text | NO | — | |
| `note` | text | NO | — | |
| `created_by` | text | YES | — | |
| `created_at` | timestamptz | NO | `now()` | |

#### `store_role_leases` 🟦
Which box currently owns a coordinated role for a store — the lease that stops two PCs at one store both polling the printers. See [MULTI_BOX.md](MULTI_BOX.md); `device_lease.hold()` acquires and renews it every cycle.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `store_id` / `role` | text | NO | — | **PK** (composite) |
| `owner_device` | text | YES | — | `store_devices.device_id` holding it |
| `acquired_at` / `expires_at` | timestamptz | YES | — | an expired lease is free to take |
| `updated_at` | timestamptz | NO | `now()` | |

---


### B2B

#### `b2b_clients` 🟦
Corporate accounts. Status of the feature itself: see [[feature-graveyard-triage-2026-05]] — owner decision pending whether to keep, extend, or decommission.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `phone` | text | NO | — | **PK** |
| `company_name` | text | NO | — | |
| `contact_name` / `email` / `gst_number` / `address` / `notes` | text | YES | — | |
| `discount_pct` | real | YES | `0` | |
| `credit_limit` / `balance_due` | real | YES | `0` | |
| `payment_mode` | text | YES | `'NEFT'` | |
| `registered_at` | text | YES | — | |
| `active` | boolean | YES | `true` | |

#### `b2b_payments` 🟦
B2B payment ledger.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | bigint | NO | sequence | **PK** |
| `phone` | text | YES | — | |
| `amount` | real | YES | — | ₹ |
| `mode` | text | YES | — | `cash` / `upi` / `cheque` / `neft` |
| `reference` | text | YES | — | cheque/UTR number |
| `paid_at` | text | YES | — | |
| `notes` | text | YES | — | |

---

## Views

All three views are `security_invoker=true` (set 2026-12-15). Before that they
ran as their owner (`postgres`) and so **bypassed RLS on their base tables** —
see the `security_definer_view` entry under Security gaps. No application code
reads any of them; they exist for ad-hoc reporting.

### `epson_daily` (VIEW) 🟦
Per-day aggregate over `epson_jobs`.

`day` (date) · `store_id` · `job_count` · `total_pages` · `mono_pages` · `colour_pages`

### `konica_daily` (VIEW) 🟦
Per-day aggregate over `konica_jobs`.

`day` (date) · `store_id` · `job_count` · `total_pages` · `mono_pages` · `colour_pages` · `total_copies`

### `pb_api_calls_by_job` (VIEW) 🟦
Per-job aggregate over `pb_api_calls` — project-builder AI spend and token usage.
`anon` grant revoked 2026-12-15 as well as the invoker change, since nothing reads it.

`job_token` · `engine` · `university` · `started_at` · `finished_at` · `call_count` · token sums · `total_cost_usd` · `total_cost_inr` · `slowest_call_ms` · `total_engine_ms` · `error_count`

---

## Security gaps

Checked against `pg_class.relrowsecurity` on 2026-08-29. `project_builder_orders`, `referrers` and `referral_credits` were listed here as RLS-disabled; **all three now have RLS enabled** and the risk described below no longer applies to them.

**No table in `public` has RLS disabled.** The last two were the 18 Aug incident leftovers below; RLS was enabled and the `anon`/`authenticated` grants revoked on 2026-12-15, after a Supabase advisor flagged them as `rls_disabled_in_public` (critical). Their rows were preserved (339 + 811).

| Table | Status | Risk |
|---|---|---|
| `backup_20260818_nattika_counters` | RLS enabled 2026-12-15, no policies (fail closed); `anon`/`authenticated` revoked | 339 rows of Nattika printer counters, snapshotted by hand during the 18 Aug incident. Was readable **and writable** with the anon key until 2026-12-15. |
| `backup_20260818_nattika_epson_jobs` | RLS enabled 2026-12-15, no policies (fail closed); `anon`/`authenticated` revoked | 811 rows of Nattika Epson job history — filenames and user names among them. Was readable **and writable** with the anon key until 2026-12-15. |

### `function_search_path_mutable` — closed 2026-12-15

`_academic_orders_set_updated_at`, `_manuscript_transcripts_set_updated_at`,
`_store_devices_stamp_version_change` and `sla_breaches` had no `search_path`
set, so a caller could change which schema an unqualified name resolved to. All
four are `SECURITY INVOKER`, which limits the blast radius, but the linter flags
them regardless.

Pinned to `SET search_path = ''` on all four. That is safe because every object
reference is already qualified (`public.conversation_log` in `sla_breaches`) and
the rest are `pg_catalog` built-ins (`now()`, `make_interval()`), which resolve
without a `search_path` since `pg_catalog` is always searched implicitly.

Verified on the live database, not just by the linter:

- `sla_breaches` reads all 8 172 `conversation_log` rows and returns 111 breaches
  over a 5-year window (0 over the default 48 h), so it genuinely still queries
  the table.
- All three triggers were fired by an `UPDATE ... RETURNING` inside a transaction
  that was then rolled back: each overrode a deliberately-wrong `'epoch'` value
  (or stamped `app_version_since`) with `now()`. Rollback confirmed: zero epoch
  rows and zero probe version strings remain.
- The patched `SCHEMA_v45_instagram_dm.sql` text was replayed verbatim against
  the database to prove a fresh apply reproduces the hardened function rather
  than regressing it.

The same `SET search_path = ''` was added to the six migration files that create
these functions, so re-applying migrations keeps the fix.

**`anon` EXECUTE on `sla_breaches` — revoked 2026-12-15.** The ACL was
`{postgres=X,anon=X,authenticated=X,service_role=X}`: `anon` held `EXECUTE`
despite v44/v45's `REVOKE ALL ... FROM PUBLIC`, because that only drops the
PUBLIC pseudo-role grant while Supabase's default privileges grant `anon`
directly. v44's own comment states the intent — "v16 already revoked anon's read
on `conversation_log`, and this keeps the function from becoming a way around
that" — so the revoke was always meant to bite and simply did not.

Safe to revoke because the only caller, `db_cloud._sla_breaches_rpc()` via
`api/index.py:2950`, runs on `SUPABASE_SERVICE_KEY`. Vercel's API refused to list
that project's env vars (403), so this was established from the database instead:
`processed_webhooks` holds 2 431 rows, newest 2026-12-14, and it has RLS enabled
with no policies — only `service_role` can write there. (`db_cloud._client()`
falls back to `SUPABASE_KEY`, the anon key, when the service key is absent, which
is why this mattered.)

Verified after: ACL is `{postgres=X,authenticated=X,service_role=X}`,
`anon` EXECUTE false, `service_role` EXECUTE true, function still returns 111
rows over a 5-year window. An explicit `REVOKE ... FROM anon` was added to both
v44 and v45, since `CREATE OR REPLACE` preserves an ACL but a drop-and-recreate
would let Supabase's default privileges grant `anon` again. v44's copy is wrapped
in a `DO ... EXCEPTION WHEN undefined_object` guard, matching how that file
already guards its `service_role` GRANT. v45's revoke is guarded the same way,
after two red CI runs: **two** harnesses apply these migrations to a plain
`postgres:16` — `tests/test_sla_breaches_sql.py` and
`tests/test_latest_messages_sql.py` — and each creates only `service_role`.
Guarding the migration covers every harness, present and future; creating the
role in each harness does not, which is how the second red run happened.

**Still open:** `authenticated` retains `EXECUTE`. Not revoked — the ask was
`anon`, and it is a narrower concern since a logged-in staff session is already
trusted with `conversation_log` by the `auth.role() = 'authenticated'` policy.

### `security_definer_view` — closed 2026-12-15

`konica_daily`, `epson_daily` and `pb_api_calls_by_job` were `SECURITY DEFINER`
(owner `postgres`, no `security_invoker`), with `SELECT` granted to `anon`.
Their base tables all deny `anon` — `konica_jobs` and `epson_jobs` have a policy
requiring `auth.role() = 'authenticated'`, and `pb_api_calls` has no policy at
all — but the views ignored that. Measured as `anon` before the fix:

| Probe | Rows returned as `anon` |
|---|---|
| `konica_jobs` / `epson_jobs` / `pb_api_calls` (direct) | 0 · 0 · 0 |
| `konica_daily` / `epson_daily` / `pb_api_calls_by_job` (views) | 217 · 285 · 712 |

`pb_api_calls_by_job` was the worst of the three: it exposed per-job AI spend and
`job_token`, and `job_token` is also the object name of the generated preview in
the **public** `incoming-files` bucket (`project-builder/previews-v*/<job_token>.docx`).
Three of the leaked tokens were confirmed to match stored objects, so the view
gave an unauthenticated path from "read a view" to "download a customer's
generated document".

Fixed by `security_invoker = true` on all three, plus revoking the `anon` grant
on `pb_api_calls_by_job`. Verified: all three now return 0 rows as `anon`, and
the advisor no longer reports `security_definer_view`.

**Still open:** the `incoming-files`, `manuscripts` and `academic-outputs`
buckets are `public = true`, so any object name that leaks anywhere else is
still fetchable without auth — see [Storage buckets](#storage-buckets) below.

### Storage buckets

Four buckets. `notes` was built private from the start and is the pattern the
others should follow: `upload_note_pdf()` stores a **path**, and
`note_signed_url()` mints a short-lived signed URL at read time.

| Bucket | `public` | Objects | Anon write? |
|---|---|---|---|
| `incoming-files` | **true** | 393 | no (no policy) |
| `manuscripts` | **true** | 49 | **no — revoked 2026-12-15** |
| `academic-outputs` | **true** | 0 | no (no policy) |
| `notes` | false | — | no |

#### Anon write and delete on `manuscripts` — closed 2026-12-15

The bucket carried four policies granting the `public` role — which `anon`
inherits — `SELECT`, `INSERT`, `UPDATE` and `DELETE` on its objects
("Public Read Access", "Anyone Can Upload", "Anyone Can Update", "Anyone Can
Delete", each `USING (bucket_id = 'manuscripts')`). `anon` also holds
table-level `SELECT/INSERT/UPDATE/DELETE` on `storage.objects`, so anyone with
the project's anon key — it ships in `website/dtp.html:354`, as Supabase
intends — could **enumerate all 49 customer manuscripts and overwrite or delete
any of them** through the Storage API. This was worse than a read leak: it was
anonymous write.

Measured before and after with `set local role`:

| Probe | Before | After |
|---|---|---|
| `storage.objects` in `manuscripts`, as `anon` | 49 rows | **0 rows** |
| same, as `authenticated` | 49 rows | 49 rows |

Replaced with `authenticated`-only policies
(`manuscripts_{read,insert,update,delete}_authenticated`) in
`supabase/migrations/20261215183000_manuscripts_storage_require_authenticated.sql`.
Nothing legitimate lost access: `dtp.html` already calls `ensureAuth()` for a
real `supabase_jwt` from `/.netlify/functions/auth` and re-auths and retries on a
401 (`sbAuthFail`) — the `|| SUPABASE_KEY` fallback in its fetch headers is
exactly what these policies were propping up — and the server-side tools
(`tools/sync_local_to_supabase.py`, `tools/fix_old_transcripts.py`) use the
service key, which bypasses RLS.

SQL-level `DELETE` could not be used to prove the exploit: a
`storage.protect_delete()` trigger blocks direct deletion from storage tables.
The Storage API path is the one the policy governs, and proving it would have
meant deleting a real customer file, so the policy text and the `anon`
table-grant are the evidence here, not a measured delete.

#### Public downloads — readers migrated, flip still pending

All three buckets are still `public = true`, so
`/storage/v1/object/public/<bucket>/<name>` bypasses RLS entirely and any known
object name is fetchable by anyone. Names are not all unguessable
(`WA_2026-04-30_photo.jpg`), and `pb_api_calls_by_job` leaked preview tokens
until it was fixed above.

**The readers have been migrated to signed URLs; the flip itself has not been
done.** Flipping is not a toggle — before the migration it would have broken
every reader at once:

- `store_puller.download_url()` does a plain unauthenticated `requests.get` of
  `jobs.file_url`. **173 live jobs** (172 `Pending`, 1 `Paid`) held a
  `/object/public/` URL, so the store would have stopped printing them.
- 314 persisted public URLs across `jobs.file_url` (282) and
  `manuscript_transcripts.pdf_url` (32).

##### How it works now

`db_cloud.storage_ref()` reduces whatever a row holds — a stored public URL, an
already-signed URL, or a bare object key — to `(bucket, object_key)`, and
`db_cloud.signed_url()` mints a one-hour URL for it. This mirrors
`tools/storage_cleanup.py:object_key()`, which learned the hard way that
comparing raw URL strings reports live files as unreferenced.

**Writers were deliberately left alone.** `jobs.file_url`,
`manuscript_transcripts.pdf_url` and `pb_operator_queue.delivered_download_url`
keep storing the permanent public-form URL, which is now a *reference* rather
than a working link. That means no backfill of the 314 rows, and old and new
rows read identically. Readers sign at read time:

| Reader | How |
|---|---|
| `store_puller.download_url()` | `_sign()` → `db_cloud.signed_url()` before the GET |
| `db_cloud.get_media_url()` | returns a signed URL (was `get_public_url`) |
| `db_cloud.upload_pb_doc()`, operator-queue delivery | signed link returned, public-form reference stored |
| `api/handlers_pb.py` preview v2/v3/v4, `v4_persistence.upload_result_docx()` | `signed_url(path)` |
| `jobs.html`, `admin.html`, `print-queue.html`, `dtp.html` | `storageUrl()` → `GET /admin/storage/sign` |
| `project-builder-v2/v3/v4.html` | prefer the server's `download_url`; public path kept only as a fallback for an older API build |
| `tools/cloud_transcription_worker.py`, `tools/reanalyze_manuscript.py` | authenticated `sb.storage.from_().download()` |

Two corrections to the earlier inventory, found while doing the work:

1. **v2 and v3 never returned the URL at all.** Both computed it, checked it for
   emptiness, then discarded it — the browser rebuilt
   `/object/public/...` from `file_token`. They now return `download_url`.
2. **`website/drdivyam/studio.html` is not a consumer of these buckets.** Its
   `study_materials` table does not exist in this project and its
   `uploadUrl`/`publicUrl` backend is not in this repo — it points at a
   different Supabase project. Left alone.

`GET /admin/storage/sign?ref=...` (`api/handlers_admin.py`) is the console path:
the service key signs for any bucket, including `incoming-files`, which has no
SELECT policy at all so no browser role can sign for it directly. It accepts a
staff PIN, the admin password, *or* the console's Supabase session JWT —
`print-queue.html` signs in with the admin password and keeps no PIN.

`signed_url()` is deliberately **fail-soft**: if signing fails it alerts through
`ops_watchdog` (`storage.sign`) and returns the stored reference unchanged. That
is what makes this safe to pull onto a store PC *before* the flip. After the
flip a signing failure is loud and the download fails cleanly.

##### What is left

Flipping `public = false` on `incoming-files`, `manuscripts` and
`academic-outputs`. Order matters: this code must be deployed **and every store
PC must have pulled it** (`PULL_UPDATE.bat`; store PCs keep running whatever
they last pulled) first. Flipping before that stops printing.

#### Staff and customers share one role

`authenticated` does not mean "staff". `netlify/functions/auth.js` signs into
one shared Supabase Auth user after checking a staff PIN or the admin password,
but `website/account.html` also signs *customers* in with OAuth and email OTP —
and those sessions carry the same `authenticated` role.

So the `manuscripts_*_authenticated` policies above, like the **18 existing
policies in `public`** that key on `authenticated` / `auth.role()`, are open to
any customer who signs up, not only to staff. Today that is near-theoretical —
`auth.users` holds **2** rows — but it is a latent hole, and it is why the
manuscripts fix is described above as closing *anonymous* write rather than
restricting writes to staff.

Fixing it properly means separating staff identity from customer identity and
revisiting all 18 policies, not just the storage ones. Not attempted here.

**Recommended action:** the exposure is closed, but the tables are still dead weight — drop both once the incident data is confirmed no longer needed (see SPRINT_BACKLOG S9-12), and remove them from `ignored_tables` in `config/schema_manifest.yaml` at the same time. They are listed there so the drift check is not permanently red over two temporary tables; that listing is a deliberate exception, not an endorsement.

---

## Conventions

1. **Timestamp columns** are inconsistent — some are `timestamp with time zone` (preferred, newer), some are `text` storing ISO-8601 strings (legacy from when these were SQLite columns). New columns should use `timestamptz`. Don't rewrite the old ones without a coordinated migration.
2. **Booleans-as-int** (`0`/`1` integer columns instead of `boolean`) appear in older tables (`jobs.invoiced` is boolean but `jobs.colour_confirmed`, `jobs.is_sub_job`, etc. are integers). Legacy SQLite-compat artifact. New columns must use `boolean`.
3. **Printer name casing:** the `printer` column in `printer_counters`, `printer_supplies`, `supply_changes` uses **lowercase** (`konica` / `epson`). The `jobs.printer` column uses **TitleCase** (`Konica` / `Epson`). Don't unify without checking every read site — `mis.html` filters on the lowercase form.
4. **`store_id`** defaults to `'OSP'` (the Oxygen Students Paradise store). Multistore work (TASK-006, PHASE-E) lights up additional values from the `partners` table.
5. **PKs**: 4 tables use natural keys (`bot_sessions.phone`, `whatsapp_contacts.phone`, `jobs.job_id`, `partners.store_id`). The rest use `bigint` surrogate ids.
6. **No FKs except one.** Application code enforces referential integrity. Be careful when deleting rows from "parent" tables (`jobs`, `staff`, `partners`) — children won't cascade.

---

## Coordinating schema changes between repos

The `osp-academics` repo writes to `academic_orders` and `project_builder_orders`. New columns there should land via:

1. PR to `printosky` adding the SQL migration to `api/migrations/SCHEMA_vNN_*.sql` and updating this file.
2. Same PR (or a follow-up before deploy) to `osp-academics` updating the worker code.
3. Apply the migration to live Supabase before merging the code PR — both repos read the schema at module load (cloud mode in `db_cloud.py`), so the column must exist before the new code runs.

The schema-integrity check at `scripts/check_schema.py` (TASK-016, on `feature/task-016` branch) will catch drift if either repo forgets the doc update.

---

See also: [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`SECURITY.md`](SECURITY.md) · [vault `roadmap-2026-05.md`](../) · [vault `feature-graveyard-triage-2026-05.md`](../)
