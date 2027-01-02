-- SCHEMA v47 — what was read from payment and order screenshots / messages
--
-- One row per picture or message Anu, the shop or a customer sends us: the
-- transaction number, amount, payer, payee and any order details read from it.
-- book_payments stays the money ledger (a person still says what was received);
-- this table is the evidence, and also holds payments nobody has matched to an
-- order yet, which book_payments cannot because its order_code is NOT NULL.
--
-- Additive and idempotent. No existing table is touched.

CREATE TABLE IF NOT EXISTS payment_captures (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at    timestamptz NOT NULL DEFAULT now(),
    source        text        NOT NULL,               -- anu | shop | customer | website
    sender        text,
    kind          text        NOT NULL,               -- payment | order | both | unreadable
    state         text        NOT NULL DEFAULT 'unmatched',
    media_url     text,
    raw_text      text,
    amount        numeric,
    utr           text,                               -- 12-digit UPI/bank reference
    app_txn_id    text,                               -- the payment app's own ID
    paid_at       text,                               -- as printed; formats vary by app
    payer         text,
    payee         text,
    app           text,
    pay_status    text,                               -- success | pending | failed | not_shown
    order_details jsonb,
    order_code    text,
    payment_id    bigint,                             -- book_payments.id
    flags         jsonb       NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT payment_captures_state_chk
        CHECK (state IN ('unmatched', 'awaiting_order', 'matched', 'dismissed'))
);

CREATE INDEX IF NOT EXISTS idx_payment_captures_utr     ON payment_captures (utr);
CREATE INDEX IF NOT EXISTS idx_payment_captures_app_txn ON payment_captures (app_txn_id);
CREATE INDEX IF NOT EXISTS idx_payment_captures_payment ON payment_captures (payment_id);
CREATE INDEX IF NOT EXISTS idx_payment_captures_state   ON payment_captures (state);

-- Server-only: RLS on with no policies, so only the service role gets in.
ALTER TABLE payment_captures ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON payment_captures FROM anon, authenticated;
