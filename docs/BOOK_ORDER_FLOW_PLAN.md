# Book orders: current flow, and a plan to unify it

**Written 2027-01-01.** Sections 1–5 described the system as it stood that
morning. Sections 8–9 recorded what to do and what had to be decided; those
decisions were taken the same day, and **every phase has since
been built** — see the note at the end of each.

This covers the book business only — Aksharathelicham and the three older titles.
Printing, academic orders and the store-PC side are out of scope.

---

## 1. The finding that shapes everything else

You named three streams an order can arrive through: Printosky WhatsApp, a phone
call, and a teacher forwarding an address. Here is what each can actually sell
**today**:

| Stream | Code path | Can it sell Aksharathelicham? | State |
| --- | --- | --- | --- |
| Printosky WhatsApp | `book_bot._start` → menu from `bc.BOOK_KEYS` | **No** — `BOOK_KEYS` is the three older titles only | **Paused by default** (`BOOKS_SALE_PAUSED` defaults to `1`, since 31 Dec 2026) |
| Phone call | none — staff type it in | **Yes**, since #148 | Manual, admin Book Orders page; a failed payment request now alerts |
| Teacher forwarding | `bc.parse_anu_order` ORDER template | **No** — the alias table has no `aksharathelicham` entry | Live |
| Website form | `POST /order/book` → `/order/book/payment` | **Yes** — it is the only title it sells | Live |

So of the three streams you named, **only the phone-call path can take an order
for the book you are actually selling**, and it can only do so because of the
pre-booking work merged an hour ago. WhatsApp is switched off *and* has the
wrong catalogue; the teacher template silently cannot express the new edition.

That is the gap to close before any unification work is worth doing.

### Where each stream lands

All four write to one table — `book_orders` — which is the good news: a single
place to track already exists. They differ in `source` and in entry status:

| Stream | `source` | Entry status | Money state on arrival |
| --- | --- | --- | --- |
| Website | `website` | `awaiting_payment` → `payment_review` | customer-typed UPI ref, unverified |
| WhatsApp bot | `whatsapp` | `collecting` → `awaiting_payment` | screenshot to Anu |
| Teacher / Anu | `divya` | `awaiting_payment` (Payment: pending) or `confirmed` | QR sent to the customer; unpaid balance recovered from commission |
| Manual (walk-in) | `walk_in` | `confirmed`, `delivered`, or `awaiting_payment` (not paid yet) | as staff declare |

---

## 2. Current flow

```mermaid
flowchart TD
    subgraph intake["Intake"]
        WA["Printosky WhatsApp<br/>919495706405"]
        PHONE["Phone call<br/>9446903907"]
        TEACHER["Teacher forwards<br/>to Anu 9072034907"]
        WEB["printosky.com/books"]
    end

    WA --> PAUSED{"BOOKS_SALE_PAUSED<br/>default = 1"}
    PAUSED -->|"paused"| TURNED["Customer told<br/>ordering is on hold"]
    PAUSED -->|"enabled"| CART["Cart flow<br/>3 older titles only"]

    PHONE --> MANUAL["Staff type it into<br/>admin Book Orders"]
    TEACHER --> ANU["Anu forwards: ORDER template<br/>or free-form"]
    WEB --> WEBFORM["Step 1 details<br/>Step 2 UPI reference"]

    CART --> ORDERS[("book_orders")]
    MANUAL --> ORDERS
    ANU --> ORDERS
    WEBFORM --> ORDERS

    ORDERS --> REVIEW["Admin: Payments to verify"]
    REVIEW --> CONFIRM["Staff mark Full / Part / Not received"]
    CONFIRM --> CONFIRMED["status = confirmed"]
    CONFIRMED --> DISPATCH["Dispatch: courier slip, mark shipped"]
    DISPATCH --> DELIVERED["status = delivered"]
    CONFIRMED --> LEDGER["Divya settlement ledger<br/>50 per book"]
```

### Status lifecycle

```mermaid
flowchart LR
    COLLECTING["collecting"] --> AWAITING["awaiting_payment"]
    AWAITING --> REVIEW["payment_review"]
    REVIEW --> PARTIAL["partially_paid"]
    REVIEW --> CONFIRMED["confirmed"]
    PARTIAL --> CONFIRMED
    CONFIRMED --> DISPATCHED["dispatched"]
    DISPATCHED --> DELIVERED["delivered"]
    AWAITING --> CANCELLED["cancelled"]
    REVIEW --> REJECTED["rejected"]
```

`confirm_book_order()` refuses to move a website order to `confirmed` until the
full amount is in — so `confirmed` means *paid*, everywhere. Any new path that
stamps `confirmed` without money is a revenue overstatement; that is exactly
what #148 fixed for manual entry.

**The teacher stream was the last path still doing it** (fixed 2027-01-02). It
created every forwarded order `confirmed`, including the ones the template marks
`Payment: pending`, and never asked anybody to pay. Now:

- `Payment: pending` creates the order `awaiting_payment` and sends the customer
  the amount-locked QR. `Payment: divya` / `oxygen` still create `confirmed`,
  because somebody is holding the cash.
- It **still ships on Divya's word** — `db_cloud.DIVYA_TRUST_STATUSES` and
  `list_fulfillable_book_orders()` keep it on the pick list, the courier slips
  and the manifest importer, and `book_board` shows it as pack-work rather than
  as a customer to chase.
- An unpaid balance is **recovered from her commission** on the settlement
  statement (`divya_ledger`): her line is `commission - outstanding`, and flips
  to "she owes" once the shortfall passes what she earned on that order.
- Confirming such an order records `payment_collected_by = 'oxygen'`, because
  confirming *is* the shop saying the money arrived; otherwise the order and her
  statement would disagree about the same money.
- A payment that arrives after dispatch still finds its order
  (`get_unpaid_book_order`), and does not drag a parcel already with the courier
  back to a pre-shipping status.

---

## 3. How courier is calculated

One function: `book_catalog.courier_charge(items)`.

**Until 1 Jan 2027:** ₹75 for the first 1 kg, +₹40 per additional 500 g slab,
7% off the courier at 5+ books.

**From 1 Jan 2027 (built):** the courier bills per **1 kg bracket**. A book that
opens a new bracket costs **₹75**; a book riding inside a bracket already paid
for costs **₹25**. Then the bulk discount — **5% from 5 kg, 7.5% from 10 kg**,
higher tier wins, never compounded, on the courier charge alone and never on
the book price. Pickup at the office is ₹0.

**From 2 Jan 2027:** the pre-sale is over. Every order is paid in full up front,
and the India Post option with its ₹15 premium is gone: one rate for everyone.
Customers who pre-booked at ₹100 a copy owe the balance now.

For Aksharathelicham (450 g) that works out as +₹75 on every odd copy and +₹25
on every even one:

| Copies | Weight | Courier | Books | Total to pay |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 450 g | ₹75 | ₹250 | **₹325** |
| 2 | 900 g | ₹100 | ₹500 | **₹600** |
| 3 | 1350 g | ₹175 | ₹750 | **₹925** |
| 4 | 1800 g | ₹200 | ₹1000 | **₹1200** |
| 5 | 2250 g | ₹275 | ₹1250 | **₹1525** |
| 6 | 2700 g | ₹300 | ₹1500 | **₹1800** |
| 10 | 4500 g | ₹500 | ₹2500 | **₹3000** |
| 12 | 5400 g | ₹570 | ₹3000 | **₹3570** |

**One thing to know about the implementation.** It is written by weight, not by
copy number, so it stays right for mixed orders and for the withdrawn titles
(500 g and 250 g), which do not alternate at all. That also means the
alternation is only an approximation of it: 450 g does not divide 1 kg, so the
drift accumulates and the **11th copy opens no new bracket** — 11 copies weigh
4950 g — and bills ₹25, not ₹75. The two agree exactly for 1–10 copies. Weight
is what the courier actually charges, which is the reason the rule was given in
the first place.

**One rule sits outside all of this:** an order from Divya's own number is
courier-free and commission-free. That is enforced in three places —
`divya_order_terms()`, `create_walk_in_order()` and `confirm_book_order()` — so
no intake path can bypass it.

## 4. Payment capture today, and why reconciliation fails

This is the weakest part of the system, and it is why nobody can tell you
whether AJAYAN E's ₹100 arrived.

**Two different payees, depending on the channel:**

| Channel | Payee | Where it is |
| --- | --- | --- |
| WhatsApp QR (`printosky-payment-qr-v2.png`) | `9072034907-3@ibl` — Anu's PhonePe | `brand-kit/build_qr_posters.py:12` |
| Website QR (`pay-sib-qr.png`) | `bhqr.2323001A@sib` — SIB merchant | `website/books.html` |

> **Corrected 2027-01-02.** `bhqr.2323001A@sib` is **Oxygen's** account, not
> Printosky's. Every channel now pays Printosky's own SIB merchant account,
> `msqr.printosky@sib`, and the static fallbacks carry the same QR as its stand.

So money lands in **two separate accounts** depending on how the customer
ordered, and neither is reconciled against `book_orders` by anything.

**Both QRs are static and carry no amount and no order reference.** The
consequences:

- The customer types the amount themselves, so they can pay the wrong figure.
- The payment arrives with no link to an order, so verification is a human
  comparing a reference by eye.
- There is **no bank integration of any kind** in this repo — no statement
  import, no UPI transaction API. `bhqr.2323001A@sib` appears only as a QR image
  and a display string.

That last point is worth stating plainly: **today, "payment verified" means a
person looked at a bank app and believed it.** No amount of work on intake
changes that until a reconciliation source exists.

---

## 5. Can we make a custom QR per the calculated rate?

> **Built, 2027-01-01.** `upi_intent.py`, live on both channels. The section
> below is the reasoning that led to it; two things learned in the building are
> worth keeping:
>
> - **The quiet zone is not decorative.** At a 3-module border the QR still
>   renders and still looks correct, but spec-compliant decoders cannot locate
>   the finder patterns at all — it simply never scans. `build_qr_png` uses 4,
>   and a test pins it.
> - **`segno` over `qrcode`:** pure Python, no Pillow, ~700 bytes a code, which
>   matters on a Vercel cold start.

**Yes — and it is the single highest-value change available.** A UPI QR is just
a QR encoding of a `upi://pay?…` intent string, and the spec carries both the
amount and a reference field:

```
upi://pay?pa=bhqr.2323001A@sib
         &pn=Printosky
         &am=325.00          ← the exact amount, locked
         &cu=INR
         &tn=XTR-20270101-F6BA4733   ← note shown to the payer
         &tr=XTR20270101F6BA4733     ← transaction reference
```

Two delivery shapes, and we should use both:

| Where | Shape | Why |
| --- | --- | --- |
| Website, on a phone | **A tappable link/button**, not a QR | `upi://pay?…` opens GPay/PhonePe with the amount already filled. No scanning, no typing. This is a far better flow than the current scan-your-own-screen QR. |
| WhatsApp, and desktop web | **A generated QR image per order** | WhatsApp will not reliably linkify `upi://`, so the bot sends a PNG built for that order. |

**What this fixes:**

1. The amount is locked — no more wrong-figure payments.
2. `tr` / `tn` carry the order code, so the payment is self-identifying. Once a
   reconciliation source exists, matching becomes automatic rather than manual.
3. It removes the "type your UPI transaction ID" step that was rejecting real
   payers this morning, because we would no longer need the customer to tell us
   what they paid — we would already know what we asked for.

**What it does not fix:** it still does not tell us the money *arrived*. A
locked-amount QR with an order reference makes reconciliation *possible*; it
needs a statement source to make it *automatic*.

**Feasibility notes, honestly stated:**

- **Library:** `segno` is pure Python with no C dependencies — safe on Vercel.
  `qrcode` is already used in `brand-kit/build_qr_posters.py`, but that is a
  local build tool and is not in `requirements.txt`.
- **Unverified:** whether SIB surfaces `tr` back to you on the statement for a
  BHQR merchant collection — that round-trip is the whole point, and I cannot
  confirm it from here. **This needs one test payment and a look at the
  statement before we build on it.**
- Dynamic amounts are standard for a merchant BHQR handle. Anu's personal
  `@ibl` VPA is a P2P handle and is a weaker foundation; I would move all book
  payments to the SIB merchant handle and retire the PhonePe QR for books.

---

## 6. Options for one intake, one tracking place

### Option A — Leave intake alone, unify the console
Fix the catalogue gaps (WhatsApp + teacher template can sell Aksharathelicham),
and make the admin Book Orders page the single board, with a source column and
filters.

- **Cheap**, ~a day. No new surface to maintain.
- Staff still retype phone orders. Payment still reconciled by eye.
- **Does not** solve money tracking.

### Option B — Option A, plus per-order dynamic QR  ← **recommended**
Everything in A, then every intake path generates a locked-amount QR / UPI link
carrying the order code, from one helper, against one payee.

- Kills wrong-amount payments and the "type your transaction ID" rejection path.
- Makes later auto-reconciliation a small job instead of a rebuild.
- ~2–3 days. Needs the one test payment above before committing.
- Still no proof of arrival until a statement source exists.

### Option C — B, plus a payment gateway for books
Put Razorpay (already integrated for academic orders) in front of book payments.

- Gives **real, automatic payment confirmation** — webhook-driven, no human step.
  This is the only option that actually answers "did the payment come in?"
- Costs ~2 % per transaction, and moves money into the gateway's settlement
  cycle rather than straight into the SIB account.
- ~1 week including the pre-booking/balance split.
- Worth it if book volume grows; overkill at one order a day.

**My recommendation: B now, and treat C as the answer whenever verification
becomes the bottleneck.** B is cheap, removes today's real failures, and is a
strict prerequisite for C — none of it is wasted if you later go to C.

---

## 7. Proposed flow (Option B)

```mermaid
flowchart TD
    WA["WhatsApp bot<br/>catalogue fixed, sales resumed"]
    PHONE["Phone call"]
    TEACHER["Teacher forward<br/>template gains Aksharathelicham"]
    WEB["Website form"]

    PHONE --> MANUAL["Admin: New book order"]
    TEACHER --> ANU["Anu forwards"]

    WA --> INTAKE["One intake helper<br/>validate, price, create"]
    MANUAL --> INTAKE
    ANU --> INTAKE
    WEB --> INTAKE

    INTAKE --> PRICE["book_catalog: books + courier<br/>Divya rule applied once"]
    PRICE --> ORDER[("book_orders<br/>source tags the stream")]
    ORDER --> QR["Build upi:// intent<br/>amount locked, order code in tr"]

    QR --> LINK["Web: tappable Pay button"]
    QR --> PNG["WhatsApp: QR image for this order"]

    LINK --> PAID["Customer pays the exact amount"]
    PNG --> PAID
    PAID --> VERIFY["Admin: Payments to verify<br/>one board, every stream"]
    VERIFY --> CONFIRMED["confirmed"]
    CONFIRMED --> DISPATCH["Dispatch + courier slip"]
    CONFIRMED --> LEDGER["Divya ledger"]

    VERIFY -. "Option C later" .-> AUTO["Gateway webhook<br/>confirms automatically"]
```

---

## 8. Phased plan

**Phase 1 — close the catalogue gaps (half a day).** Nothing below matters if
two of three streams cannot sell the book.
- Add `aksharathelicham` to the teacher ORDER template aliases.
- Decide and act on `BOOKS_SALE_PAUSED`: either resume WhatsApp book sales with
  the new edition in the menu, or make the paused reply point at the web form
  and the phone number, so it stops being a dead end.
- ~~Add pre-booking to the WhatsApp and teacher paths.~~ Pre-sale ended.

**Phase 2 — one payee, one QR builder. Built.**
- `upi_intent.py` builds `upi://pay?…&am=…&tr=<order code>` against one payee
  (`UPI_PAYEE_VPA`, the SIB merchant handle). It raises rather than returning a
  half-built string: a payment link wrong in a way nobody notices is worse than
  no link, because the customer pays and believes they are done.
- **Still gated:** one real test payment, to see whether `tr` comes back on the
  SIB daily statement. Until someone has looked, `tr` is a hope, not a fact.
  The amount lock and the note stand on their own either way.

**Phase 3 — deliver the QR down every channel. Built.**
- Web: a tappable Pay button above a generated, amount-locked QR. On a phone
  that beats asking someone to scan a code on the screen they are holding.
- WhatsApp: per-order QR at the amount being asked for, so the code and the
  caption cannot disagree.
- Both fall back to the static QR if the intent cannot be built, and both alert
  when they do — a customer on that fallback is back to the old failure.
- The UPI transaction ID is now optional: a payment screenshot is accepted
  instead, on the website as well as WhatsApp.

**Phase 3a — capture what arrives by phone and by forward. Built.**
- Staff screenshot the chat; `chat_capture.py` reads name, phone, address, PIN
  and copies out of it and fills the existing new-order form. Nothing is saved
  until staff confirm — vision extraction of a Malayalam address is good, not
  perfect, and an address nobody read is a parcel that comes back.
- Values that cannot be what they claim are dropped *and named*, so the field
  reads as unfinished rather than done. A missing copy count stays 0 rather
  than becoming 1.

**Phase 3b — keep the verifier reachable. Built.**
- Meta delivers free-form WhatsApp only within 24h of the recipient's last
  message. Every payment screenshot and Full/Part prompt sent to Anu is
  free-form, so when her window shuts verification stops — while the sends
  still report success. An hourly sweep nudges her before it closes, through
  the approved template, and alerts loudly once it has.

**Phase 4 — one board. Built.**
- `book_board.py` decides what each order needs from staff. The Book Orders page
  opens on "Needs attention", with a count per stream and a source filter, and
  the tab carries the total. The rules are in one place, so the page and the
  daily message cannot disagree.
- Work the shop has to do (check a payment, pack, hand to the courier) never
  drops off. Waiting on someone else (unpaid, delivery not confirmed) stops
  counting after 45 days and is listed under "Older, no reply" instead: on the
  day it was built there were 74 parcels from June–August never marked
  delivered, and counting them would have buried the two payments that mattered.
- `/cron/book-board` messages the owner at 10:10 IST when something is late, and
  says nothing otherwise. A board that cannot be read is an error everywhere,
  never an empty list.
- Staff can cancel an order nobody paid for. It is refused once any payment has
  been sent in.

**Phase 4a — typed orders match the menu. Built.** Phase 1 withdrew the older
titles from the menus, but typing one still booked it, "Aksharathelicham" was not
recognised when typed, and the teacher's "which book?" buttons and ORDER template
listed only withdrawn titles. All of them now go through
`book_catalog.split_on_sale`.

---

### Messages to customers (added with Phase 4)

- **No message twice.** `repeat_guard.py` checks every automated message against
  `conversation_log` before it leaves. If the bot could only repeat itself, the
  customer gets the Printosky number once and staff are alerted.
- **When a person has to answer**, the customer is told so and given
  94469 03907: WhatsApp any time (answered in working hours), calls 9 to 5. The
  wording lives in `customer_contact.py`.

## 9. The open questions, and the answers given

1. **WhatsApp book sales** → *resume with the new edition.* **Built:**
   `BOOKS_SALE_PAUSED` now defaults to open and the menu sells Aksharathelicham.
2. **The three older titles** → *discontinued.* **Built:** they are withdrawn
   from every intake path and kept in the catalogue so past orders still price
   and render. A withdrawn title is refused and named rather than quietly
   swapped for the new edition.
3. **One payee or two?** → *PhonePe has been pointed at Printosky*, so book
   money no longer splits by channel. No code change: the QR images are
   unchanged and now settle to the same place.
4. **Is the ₹100 booking per copy or per order?** → *per copy*, as built. Ended 2 Jan 2027.
5. **A SIB statement export** → *available, daily.* This is what makes
   reconciliation possible once the order reference is carried on the payment,
   and it means Option C may never be needed.

**All phases are built.** Still open: one test payment to confirm that `tr`
survives to the daily statement. That round-trip cannot be checked from code.

## Payment and order capture (`payment_capture.py`)

Anu, the shop (`BOOK_ALERT_PHONE`) and customers send screenshots and payment
messages. Each becomes a `payment_captures` row (SCHEMA v47): transaction number,
amount, date, payer, payee, order details, warnings.

- **Customer:** the order is known; details go into Anu's check message and admin.
- **Anu / shop, payment:** matched by order code, then by a transaction number already
  sent, then by phone. Otherwise the sender picks from a list. Name or amount alone
  never decides. Not placed: admin, "Payments not matched to an order".
- **Anu / shop, order screenshot:** shown for a yes/no. Anu's are teacher orders
  (confirmed unpaid); the shop's wait for payment.
- **Anything else in a picture** from them is still a print job.

A person always decides whether money was received. Images are read by Claude; if that
fails the picture is still saved, and `capture.read` alerts.
