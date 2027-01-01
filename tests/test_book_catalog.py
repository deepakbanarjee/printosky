"""Unit tests for book_catalog pure logic (selection/qty parsing, totals)."""

import pytest

import book_catalog as bc


# ── parse_selection ───────────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("text,expected", [
    ("1", ["aksharathelicham"]),
    ("all", ["aksharathelicham"]),
    ("ALL", ["aksharathelicham"]),
    ("set", ["aksharathelicham"]),
    ("everything", ["aksharathelicham"]),
    ("1,1", ["aksharathelicham"]),           # de-duplicated
    ("1 1", ["aksharathelicham"]),
])
def test_parse_selection_valid(text, expected):
    assert bc.parse_selection(text) == expected


@pytest.mark.unit
@pytest.mark.parametrize("text", ["2", "3", "4", "1,3", "1,2,3"])
def test_parse_selection_rejects_the_withdrawn_numbers(text):
    """2, 3 and 4 used to mean Vidyamrut, Easy English and the set. They are
    withdrawn, so these must not resolve to anything — least of all be taken
    as the one title still on sale, which would put a book the customer did not
    ask for into their cart."""
    assert bc.parse_selection(text) is None


@pytest.mark.unit
def test_order_template_accepts_the_title_on_sale():
    r = bc.parse_anu_order(
        "ORDER\nName: Sreeja P\nPhone: 9947184088\n"
        "Address: Kanjany PO, Thrissur, 680612\n"
        "Aksharathelicham: 3\nPayment: pending\nDelivery: courier")
    assert r["ok"] is True and r["errors"] == []
    assert r["items"] == {"aksharathelicham": 3}


@pytest.mark.unit
@pytest.mark.parametrize("line,expect", [
    ("Aksharamrutham: 2", "Aksharamrutham is no longer available"),
    ("Aksharamrutham: 2\nEasy English: 1",
     "Aksharamrutham and Easy English are no longer available"),
])
def test_order_template_refuses_a_withdrawn_title(line, expect):
    """A pre-printed form must not book a copy that cannot be supplied — that
    would surface at dispatch, with the customer already told it was coming."""
    r = bc.parse_anu_order(
        "ORDER\nName: Sreeja P\nPhone: 9947184088\n"
        f"Address: Kanjany PO, Thrissur, 680612\n{line}\n"
        "Payment: pending\nDelivery: courier")
    assert r["ok"] is False
    assert any(expect in e for e in r["errors"])
    assert any("Aksharathelicham" in e for e in r["errors"])   # says what to order instead


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "Aksharamrutham", "aksharamrutham 2", "അക്ഷരാമൃതം",
    "Vidyamrut", "hindi book", "ഹിന്ദി", "Easy English", "ഇംഗ്ലീഷ്",
])
def test_names_a_withdrawn_title(text):
    assert bc.names_a_withdrawn_title(text) is True


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "Aksharathelicham", "aksharathelicham 3", "അക്ഷരത്തെളിച്ചം",
    "", "  ", "2 copies", "the new edition",
])
def test_does_not_mistake_the_title_on_sale_for_a_withdrawn_one(text):
    """Aksharathelicham and Aksharamrutham share the "akshara" stem. Reading the
    new edition as a withdrawn title would turn every order away."""
    assert bc.names_a_withdrawn_title(text) is False


@pytest.mark.unit
@pytest.mark.parametrize("text", ["", "  ", "9", "0", "abc", "5", "1,9", "banana"])
def test_parse_selection_invalid(text):
    assert bc.parse_selection(text) is None


# ── parse_qty ─────────────────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("text,expected", [
    ("1", 1),
    ("2", 2),
    ("10", 10),
    ("2 books", 2),
    (" 3 ", 3),
    ("99", 99),
])
def test_parse_qty_valid(text, expected):
    assert bc.parse_qty(text) == expected


@pytest.mark.unit
@pytest.mark.parametrize("text", ["", "0", "-1", "abc", "100", "1000"])
def test_parse_qty_invalid(text):
    assert bc.parse_qty(text) is None


# ── compute_totals ────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_totals_single_book():
    t = bc.compute_totals({"malayalam": 1})
    assert t["books_total"] == 200.0
    assert t["courier"] == 75.0
    assert t["grand_total"] == 275.0
    assert t["is_set"] is False


@pytest.mark.unit
def test_totals_two_books_no_set_price():
    # Any 2 books → individual offer prices, no set discount.
    t = bc.compute_totals({"malayalam": 1, "english": 1})
    assert t["books_total"] == 400.0      # 200 + 200
    # 1000 g -> 1 bracket (₹75) + 1 book riding along (₹25) = ₹100
    assert t["grand_total"] == 500.0
    assert t["is_set"] is False


@pytest.mark.unit
def test_totals_all_three_uses_set_price():
    t = bc.compute_totals({"malayalam": 1, "hindi": 1, "english": 1})
    assert t["books_total"] == 549.0      # set price, not 550
    # 1250 g -> 2 brackets (₹150) + 1 rider (₹25) = ₹175 courier
    assert t["grand_total"] == 724.0
    assert t["is_set"] is True


@pytest.mark.unit
def test_totals_two_complete_sets():
    t = bc.compute_totals({"malayalam": 2, "hindi": 2, "english": 2})
    assert t["books_total"] == 1098.0     # 549 * 2
    # 2500 g -> 3 brackets (₹225) + 3 riders (₹75) = ₹300. Under 5 kg, so no
    # discount: the bulk tiers are by weight now, not by copy count.
    assert t["courier"] == 300.0
    assert t["grand_total"] == 1398.0
    assert t["is_set"] is True


@pytest.mark.unit
def test_courier_bulk_discount_tiers_are_by_weight():
    """5% from 5 kg, 7.5% from 10 kg — on the courier charge only."""
    ak = "aksharathelicham"                      # 450 g each

    # 11 copies = 4950 g: under 5 kg, no discount.
    # 5 brackets (₹375) + 6 riders (₹150) = ₹525.
    assert bc.courier_charge({ak: 11}) == 525.0

    # 12 copies = 5400 g: 5% off. 6 brackets + 6 riders = ₹600 -> ₹570.
    assert bc.courier_charge({ak: 12}) == 570.0

    # 22 copies = 9900 g: still 5%. ₹1050 -> ₹998.
    assert bc.courier_charge({ak: 22}) == 998.0

    # 23 copies = 10350 g: 7.5%. ₹1125 -> ₹1041. The higher tier wins; the
    # two are not compounded.
    assert bc.courier_charge({ak: 23}) == 1041.0


@pytest.mark.unit
def test_courier_alternates_75_and_25_per_copy():
    """The rule as it was given: a copy that opens a new 1 kg bracket costs
    ₹75, a copy riding inside a bracket already paid for costs ₹25.

    For Aksharathelicham (450 g) that is +₹75 on every odd copy and +₹25 on
    every even one, which holds to 10 copies. It is written by weight, not by
    copy number, so the 11th copy is ₹25 and not ₹75: 11 copies weigh 4950 g
    and open no new bracket. That divergence is the point of expressing it by
    weight — the courier bills the parcel, not the copy count.
    """
    ak = "aksharathelicham"
    expected = {1: 75, 2: 100, 3: 175, 4: 200, 5: 275,
                6: 300, 7: 375, 8: 400, 9: 475, 10: 500}
    for copies, charge in expected.items():
        assert bc.courier_charge({ak: copies}) == float(charge), f"{copies} copies"

    # The 11th copy rides along; it does not open a bracket.
    assert bc.courier_charge({ak: 11}) == 525.0


@pytest.mark.unit
def test_courier_india_post_premium_is_never_discounted():
    """The premium is added after the discount, as it always was."""
    ak = "aksharathelicham"
    plain = bc.courier_charge({ak: 12})                              # 5% tier
    posted = bc.courier_charge({ak: 12, bc.INDIA_POST_KEY: 1})
    assert posted == plain + bc.INDIA_POST_PREMIUM


@pytest.mark.unit
def test_courier_floor_for_a_title_with_no_weight_on_record():
    """An unknown key must not ride along for ₹25 — a parcel still costs ₹75."""
    assert bc.courier_charge({"some_new_title": 1}) == 75.0


@pytest.mark.unit
def test_totals_all_three_uneven_qty_partial_set():
    # All three present, unequal qty → extract min() sets, price remainder individually.
    # 2ML+1HI+1EN: 1 complete set (549) + 1 extra ML (200) = 749
    t = bc.compute_totals({"malayalam": 2, "hindi": 1, "english": 1})
    assert t["books_total"] == 749.0
    assert t["is_set"] is True

    # 3ML+2HI+2EN: 2 sets (1098) + 1 extra ML (200) = 1298
    t2 = bc.compute_totals({"malayalam": 3, "hindi": 2, "english": 2})
    assert t2["books_total"] == 1298.0
    assert t2["is_set"] is True


@pytest.mark.unit
def test_totals_empty_cart_has_no_courier():
    t = bc.compute_totals({})
    assert t["books_total"] == 0.0
    assert t["courier"] == 0.0
    assert t["grand_total"] == 0.0


@pytest.mark.unit
def test_totals_ignores_zero_qty():
    t = bc.compute_totals({"malayalam": 2, "hindi": 0, "english": 0})
    assert t["books_total"] == 400.0
    assert t["is_set"] is False


# ── line_items ────────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_line_items_ordered_and_priced():
    lines = bc.line_items({"english": 2, "malayalam": 1})
    # Canonical order: malayalam before english.
    assert [l["key"] for l in lines] == ["malayalam", "english"]
    assert lines[0]["line_total"] == 200.0
    assert lines[1]["qty"] == 2
    assert lines[1]["line_total"] == 400.0


@pytest.mark.unit
def test_line_items_skips_zero():
    lines = bc.line_items({"malayalam": 1, "hindi": 0})
    assert len(lines) == 1
    assert lines[0]["key"] == "malayalam"


# ── parse_payment_text ────────────────────────────────────────────────────────

@pytest.mark.unit
def test_parse_payment_text_canara_bank_sms():
    # The exact message Rasmi pasted instead of a screenshot.
    sms = ("Rs.275.00 paid thru A/C XX7606 on 13-6-26 13:21:36 to OXYGEN "
           "STUDENTS, UPI Ref 616443327414. If not done, SMS BLOCKUPI to "
           "9901771222.-Canara Bank")
    r = bc.parse_payment_text(sms)
    assert r is not None
    assert r["ref"] == "616443327414"
    assert r["amount"] == 275.0


@pytest.mark.unit
@pytest.mark.parametrize("text,ref", [
    ("Paid ₹664 to Oxygen, UPI transaction ID 410112233445", "410112233445"),
    ("₹275 sent. UTR: ABCD12345678", "ABCD12345678"),
    ("Transaction successful Ref no 998877665544 amount Rs 225", "998877665544"),
    ("credited Rs.150 txn 123456789012", "123456789012"),
    ("Payment received. UPI Reference 555000111222", "555000111222"),
])
def test_parse_payment_text_recognises_references(text, ref):
    r = bc.parse_payment_text(text)
    assert r is not None
    assert r["ref"] == ref


@pytest.mark.unit
def test_parse_payment_text_paid_claim_without_reference():
    # A 'paid' claim with an amount but no reference still routes (ref None).
    r = bc.parse_payment_text("I have paid Rs 275 just now")
    assert r is not None
    assert r["amount"] == 275.0


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "", "  ", "ok", "1", "books", "Aksharamrutham", "how many days will it take",
    "9876543210", "thanks", "no preference", "yes confirm", "275",
])
def test_parse_payment_text_ignores_ordinary_chat(text):
    assert bc.parse_payment_text(text) is None


# ── Divya rule: is_divya_phone / divya_order_terms ────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("phone", [
    "919526738641",        # canonical stored form (with country code)
    "9526738641",          # bare 10-digit
    "+91 95267 38641",     # +91 prefix and spacing (how the owner typed it)
    "09526738641",         # leading 0
    "91-9526738641",       # punctuation
])
def test_is_divya_phone_matches_her_number(phone):
    assert bc.is_divya_phone(phone) is True


@pytest.mark.unit
@pytest.mark.parametrize("phone", [
    "919947184088",        # a real customer (Rajeena)
    "9947184088",
    "", "   ", None, "12345", "9526738642",   # off-by-one digit must NOT match
])
def test_is_divya_phone_rejects_everyone_else(phone):
    assert bc.is_divya_phone(phone) is False


@pytest.mark.unit
def test_divya_order_terms_customer_pays_courier_and_earns_commission():
    # Any normal customer, any channel: courier billed, Divya earns ₹50/book.
    t = bc.divya_order_terms("919947184088", {"malayalam": 1, "english": 1})
    assert t["books_total"] == 400.0
    assert t["courier"] == 100.0           # 1000 g -> 1 bracket + 1 rider
    assert t["grand_total"] == 500.0
    assert t["commission"] == 50.0        # 1 Malayalam book * ₹50
    assert t["pradeep_commission"] == 50.0 # 1 English book * ₹50
    assert t["via_divya"] is True


@pytest.mark.unit
def test_divya_order_terms_divya_self_order_is_free_of_courier_and_commission():
    # Divya orders for herself: pays the book cost alone — no courier, no commission.
    t = bc.divya_order_terms("919526738641", {"malayalam": 1, "english": 1})
    assert t["books_total"] == 400.0
    assert t["courier"] == 0.0
    assert t["grand_total"] == 400.0       # books only
    assert t["commission"] == 0.0
    assert t["via_divya"] is False


@pytest.mark.unit
def test_divya_order_terms_office_pickup_no_courier_but_commission_stands():
    # xtraa_office pickup → no courier, but a customer order still earns commission.
    t = bc.divya_order_terms("919947184088", {"malayalam": 1},
                             delivery_method="xtraa_office")
    assert t["courier"] == 0.0
    assert t["grand_total"] == 200.0
    assert t["commission"] == 50.0
    assert t["via_divya"] is True


# ── parse_anu_order: multi-line address must not be truncated ────────────────

@pytest.mark.unit
def test_parse_anu_order_preserves_multiline_address():
    # Real addresses often span several lines (house name / PO / district / PIN)
    # with no "key:" prefix on the continuation lines — those must be folded
    # into the address, not silently dropped.
    text = (
        "ORDER\n"
        "Name: Jaise Abraham\n"
        "Phone: 9847012345\n"
        "Address: Near Temple\n"
        "Nedumkunnam PO\n"
        "Kottayam 686542\n"
        "Aksharathelicham: 1\n"
        "Payment: pending\n"
        "Delivery: courier"
    )
    parsed = bc.parse_anu_order(text)
    assert parsed["ok"] is True
    assert parsed["address"] == "Near Temple\nNedumkunnam PO\nKottayam 686542"


@pytest.mark.unit
def test_parse_anu_order_single_line_address_unaffected():
    text = (
        "ORDER\n"
        "Name: Priya\n"
        "Phone: 9947184088\n"
        "Address: House name, Thrissur - 680001\n"
        "Aksharathelicham: 1\n"
        "Payment: oxygen\n"
        "Delivery: courier"
    )
    parsed = bc.parse_anu_order(text)
    assert parsed["ok"] is True
    assert parsed["address"] == "House name, Thrissur - 680001"


@pytest.mark.unit
def test_parse_anu_order_continuation_after_qty_line_is_ignored():
    # A stray non-colon line after a book-quantity line (not an address) must
    # not silently attach itself to anything.
    text = (
        "ORDER\n"
        "Name: Priya\n"
        "Phone: 9947184088\n"
        "Address: Thrissur - 680001\n"
        "Aksharathelicham: 1\n"
        "some stray note\n"
        "Payment: oxygen\n"
        "Delivery: courier"
    )
    parsed = bc.parse_anu_order(text)
    assert parsed["ok"] is True
    assert parsed["address"] == "Thrissur - 680001"
    assert parsed["items"] == {"aksharathelicham": 1}


from book_catalog import parse_customer_order


class TestParseCustomerOrder:
    def test_single_title_default_qty(self):
        assert parse_customer_order("Aksharamrutham") == {"malayalam": 1}

    def test_title_with_qty(self):
        assert parse_customer_order("aksharamrutham 2 copy") == {"malayalam": 2}

    def test_qty_before_title(self):
        assert parse_customer_order("2 easy english") == {"english": 2}

    def test_language_words(self):
        assert parse_customer_order("malayalam book venam") == {"aksharathelicham": 1}

    def test_multi_book_defaults_one_each(self):
        assert parse_customer_order("malayalam and hindi") == {"aksharathelicham": 1, "hindi": 1}

    def test_the_edition_on_sale(self):
        assert parse_customer_order("2 Aksharathelicham") == {"aksharathelicham": 2}
        assert parse_customer_order("അക്ഷരത്തെളിച്ചം വേണം") == {"aksharathelicham": 1}

    def test_split_on_sale_separates_withdrawn_titles(self):
        from book_catalog import split_on_sale
        assert split_on_sale({"aksharathelicham": 2, "hindi": 1}) == \
            ({"aksharathelicham": 2}, ["hindi"])
        assert split_on_sale(None) == ({}, [])

    def test_vidyamrut_alias(self):
        assert parse_customer_order("vidyamrut 3") == {"hindi": 3}

    def test_no_book_returns_none(self):
        assert parse_customer_order("how much for delivery") is None

    def test_empty_returns_none(self):
        assert parse_customer_order("") is None


from book_catalog import is_book_faq, book_faq_text, BOOKS


class TestBookFaq:
    def test_price_words(self):
        for m in ("what is the price", "ethra rupees", "how much", "book cost"):
            assert is_book_faq(m) is True

    def test_delivery_words(self):
        for m in ("delivery how many days", "when will i get it", "courier charge"):
            assert is_book_faq(m) is True

    def test_payment_words(self):
        for m in ("gpay number", "how to pay", "upi"):
            assert is_book_faq(m) is True

    def test_non_faq(self):
        assert is_book_faq("aksharamrutham") is False
        assert is_book_faq("hi") is False

    def test_faq_text_lists_prices_from_catalog(self):
        txt = book_faq_text()
        assert str(int(BOOKS["aksharathelicham"]["price"])) in txt   # 250
        assert "3" in txt and "5 days" in txt                        # 3-5 days

    def test_faq_text_does_not_quote_a_withdrawn_title(self):
        """Quoting a price for a book that can no longer be bought is a
        promise the shop cannot keep."""
        txt = book_faq_text()
        for key in bc.LEGACY_BOOK_KEYS:
            assert BOOKS[key]["label"].split(" (")[0] not in txt
