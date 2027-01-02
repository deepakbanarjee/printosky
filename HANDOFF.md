# Handoff — book orders, 2 January 2027

For a new session to continue from. This file ships in PR #155; if that PR is
closed, everything below is on `main` and deployed by Vercel and Netlify.

## Shipped 1 and 2 January

| PR | What |
|---|---|
| #152 | Order board, no repeated customer messages, shop number for human help, pre-sale over (full payment only) |
| #153 | All book payments go to `msqr.printosky@sib`, never Oxygen |
| #154 | Payment screenshot loop fixed, DTDC question removed, "തുടരൂ" button |
| #155 | Order and payment details read from screenshots and messages |

## PR #155: how capture works

Code: `payment_capture.py`. Table: `payment_captures` (SCHEMA v47), **created in the
live database on 2 January**. Rules: `docs/BOOK_ORDER_FLOW_PLAN.md`, last section.

- Customer payments: details are saved on the order, shown to Anu and in admin.
- Anu (90720 34907) and the shop (94469 03907) can forward payment screenshots,
  bank messages and order screenshots. Payments match by order code, then
  transaction number, then phone; otherwise the sender picks from a list.
- Anu's orders are teacher orders, confirmed unpaid. The shop's wait for payment.
- Admin, Book Orders: "Payments not matched to an order".

### Check first

1. **The live reader has never run on a real screenshot.** Tests use a stand-in.
   Send one from each of: a customer with an unpaid order, Anu, the shop. Then:
   `select * from payment_captures order by id desc limit 10`
   and Vercel logs for `payment_capture`. A failure alerts as `capture.read`.
2. Reading takes a few seconds and allows 25. Watch for webhook timeouts.
3. Cost: `select count(*), sum(cost_inr) from pb_api_calls where engine = 'payment_capture'`.

### Known limits

- Orders typed or forwarded as text from the shop number are not picked up.
- A customer's screenshot is read only if their number has an unpaid order.
- If an order screenshot also shows a payment but lacks the phone or name, the
  payment must be matched by hand in admin after the order is saved.

## Waiting on the owner

- **Two orders marked paid have made-up looking transaction numbers and are in
  packing:** XTR-20270102-25294277 (Rs 925, "123456789101") and
  XTR-20270101-5C64819E (Rs 325, "HHHFGHJK"). Tests, or check the bank?
- **Payments still to verify:** XTR-20270101-EF5EFFA0 (Rs 600, looks like the owner's
  test), XTR-20270102-40BE5BD6 (Rs 325, ref 233452378964, which does not look recent),
  XTR-20270101-E96167CC (ref CICAGIT8WAXKAW). XTR-20270101-F6BA4733 has Rs 225 due.
- One real payment through the new QR: does it reach Printosky's account, and does
  the order code show on the bank statement?
- Which account name does 90720 34907 show in GPay / PhonePe? The bot
  still offers that number under the QR ("Can't scan?") and for website balances. If
  it is not a Printosky account, those payments get a "not the Printosky account"
  warning, and the messages need changing.
- Optional: the home-delivery warning as one line in the order summary.

## Decisions already made

- Teacher orders stay confirmed without payment ("No, keep as is").
- Calls 9 to 5; WhatsApp any time, answered in working hours.
- Each PR merge needs the owner's own go-ahead.

## Noticed, not fixed

- Notes-marketplace replies pass a dict to `_send`.
- A failed dispatch message is swallowed in `_handle_admin_book_order_dispatch`.
- Website customers who never messaged the bot may get no WhatsApp messages
  (24-hour window). Anu's forwards depend on her window too (`waba_window.py`).

## Store PCs (from the 1 January handoff, not rechecked)

### The store PCs are 107 days behind — nothing shipped today is running in the shop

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
- `tests/test_autoprint_e2e.py::test_full_pipeline_e2e` fails now and then in
  parallel runs (also on `main`); it passes alone.
- Staff replies in `book_bot.py` go to `_staff()`: whoever is acting (Anu or the
  shop), else Anu. Do not send to `VERIFIER_PHONE` directly from that code.
- `payment_captures` is evidence; `book_payments` is the money. Only a person's
  Full / Part / Not received moves money.

## Running the tests

```bash
python -m pytest tests/ --ignore=tests/test_browser_admin.py \
  --ignore=tests/test_browser_mis.py -q --tb=short -n 4 --dist loadfile
```
3809 passing, 103 skipped.
