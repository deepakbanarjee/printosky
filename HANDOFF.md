# Handoff — books workstream, 2027-01-01

Everything below is merged to `main` and deployed to Vercel + Netlify.
Nothing is in flight. Two PRs went in today; both are closed.

---

## What shipped today

### PR #149 → `f3a6422` — catalogue and courier

- **Courier rate changed.** ₹75 for each 1 kg bracket a parcel opens, ₹25 for a
  book riding inside a bracket already paid for. Bulk discount **on the courier
  charge only** — 5% from 5 kg, 7.5% from 10 kg. Implemented by weight, not by
  copy count, which is why the 11th copy bills ₹25 rather than ₹75 (11 × 450 g
  = 4950 g opens no new bracket). Owner was told; not corrected.
- **Aksharathelicham (₹250) is the only title on sale.** Aksharamrutham,
  Vidyamrut and Easy English are withdrawn from every intake path but kept in
  the catalogue so historical orders still price and render. A withdrawn title
  is refused *and named*, never quietly swapped for the new edition.
- **WhatsApp book selling resumed** (`BOOKS_SALE_PAUSED` now defaults open).

### PR #150 → `08767aa` — payment capture

- **Payee:** `msqr.printosky@sib` (Printosky). Never `bhqr.2323001A@sib`, which is Oxygen.
- **`upi_intent.py`** — per-order `upi://pay?…&am=…&tr=<order code>`. Amount
  locked, order code carried. Live on web and WhatsApp.
- **Website** — tappable *Pay ₹X now* button above a generated QR; payment
  screenshot accepted as an alternative to the UPI transaction ID.
- **WhatsApp** — per-order QR at the amount being asked for (the pre-booking
  path encodes the booking, not the grand total).
- **`chat_capture.py`** + 📷 **From chat** in admin — staff screenshot a
  WhatsApp chat, Haiku reads name/phone/address/PIN/copies, the form fills,
  **staff confirm before anything saves**.
- **`waba_window.py`** + hourly cron — keeps Anu's 24h WhatsApp window open.
- **Admin price preview fixed** — it had drifted from the server in five ways.
  `tests/test_admin_courier_mirror.py` now runs the shipping JS under node
  against `book_catalog` for every cart, so it cannot drift again.

---

## Open items, most important first

### 1. The store PCs are 107 days behind — nothing shipped today is running in the shop

`store_devices` as of 2027-01-01:

| Store | Device | Running | Stuck since | Last heartbeat |
|---|---|---|---|---|
| **OSP** | `DESKTOP-3NJM40G` | `main@63ff977` (10 Sep) | 107.6 days | 15 h ago |
| PRIOFF | `DESKTOP-SFO6ES9` | `fix/test-isolation-…@d9767e9` | 112.5 days | 21 days ago |
| PRINTK | `DESKTOP-MMGVTNI` | `main@bb17c8a` | 106.5 days | 106 days ago |

OSP is **30 commits behind** `main` and has been heartbeating daily the whole
time — so it boots fine and does not update. `app_version` is written on every
heartbeat (`device_lease.heartbeat`), so that reading is current, not stale.

This is the exact failure `docs/AUTO_UPDATE.md` describes: `AUTO_UPDATE.bat`
only runs from `BOOT_PRINTOSKY.bat`, the chain `SETUP_AUTOSTART.bat` registers.
A PC where that was never run relaunches the same old code every morning and
its `store_pc.boot_update` alert never fires either. The doc notes this already
happened once at OSP.

`/cron/store-pc-check` exists and is called every 30 min from `sla-cron.yml`,
but `decide_build_staleness` dedupes on `already_alerted`, so a box stuck on
one version appears to alert once and then go quiet. **Worth confirming** —
if that is right, the staleness alert is effectively single-shot and that is a
fail-loud bug in its own right.

**Fix is on the machine, not from the cloud.** There is no remote update
channel: `print_server` has no update endpoint and is LAN-only. Someone at OSP
needs to run `SETUP_AUTOSTART.bat` **once, as Administrator** (so it
self-updates from then on), then `PULL_UPDATE.bat` + restart the watcher, or
reboot.

Until that happens the shop still sends the **static** QR and quotes the
**old** courier rate. The website, admin console and Vercel API are unaffected
— they deploy from `main` and are current.

### 2. One test payment — does `tr` reach the SIB statement?

Pay through the new QR, then check whether the order reference appears on the
daily statement. This is the gate on ever matching payments to orders
automatically. Cannot be checked from code. The amount lock is worth having
either way.

### 3. The live vision call has never run

`chat_capture.read_chat_screenshot` is tested only against a stubbed model —
there was no `ANTHROPIC_API_KEY` in the build container. Everything around it
(normalising, refusing, routing, the UI) is covered. Watch the first real
screenshot.

### 4. Watch for the first WABA window reminder

If Anu gets no nudge within a day or so, check the `ops_alert` template and
`/cron/waba-window`. The alert it raises when the window has **already** shut
is the one that matters: it means payment screenshots are silently not
reaching her.

### 5. Phase 4 of the plan is unbuilt

One board: source column + per-source filters on Book Orders, and a single
"needs attention" count across streams. See
`docs/BOOK_ORDER_FLOW_PLAN.md` §8.

---

## Things worth knowing before touching this code

- **QR quiet zone must be ≥ 4 modules.** At 3 the code renders and looks
  correct but spec-compliant scanners cannot locate it at all. Pinned by a test.
- **`segno` must be declared in `api/requirements.txt`, not just the root one.**
  Vercel's legacy `builds` array installs only from the former. A root-only
  declaration builds green and ships a production where every QR silently falls
  back to the static image.
- **Python's `round()` is banker's rounding; JavaScript's `Math.round` is not.**
  550 × 0.95 = 522.5 → server 522, naive JS 523. `admin.html` has
  `_roundHalfEven` for this.
- **`anu_parser.BOOK_TITLES` is stale** — it still lists only the three
  withdrawn titles, so the LLM fallback path cannot produce Aksharathelicham.
  Noticed but not fixed; out of scope for what was asked.
- `tests/test_docx_engine_nvidia.py` fails locally with
  `ModuleNotFoundError: anthropic` — pre-existing, identical on `main`, passes
  in CI.

## Running the tests

```bash
python -m pytest tests/ --ignore=tests/test_browser_admin.py \
  --ignore=tests/test_browser_mis.py -q --tb=short
```
3655 passing, 103 skipped, 1 pre-existing failure (above).

## Branch

`claude/fervent-franklin-5opczr`, merged and level with `main` at `08767aa`.
