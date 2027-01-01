# -*- coding: utf-8 -*-
"""The admin console's JS copy of the courier maths must match book_catalog.

admin.html recomputes the order total in the browser so staff see a live
preview as they type. That is a second implementation of pricing, and nothing
was holding the two together: when the courier rate changed on 2027-01-01 the
JS kept the old slab formula AND an Aksharathelicham weight of 500 g rather
than 450, so staff were quoted a courier charge the server did not agree with.

This runs the real JS against the real Python and compares every combination.
"""
import json
import re
import shutil
import subprocess

import pytest

import book_catalog as bc

ADMIN_HTML = "website/admin.html"


def _extract_js() -> str:
    """Pull _calcBookOrder out of admin.html, exactly as it ships."""
    src = open(ADMIN_HTML, encoding="utf-8").read()
    start = src.index("function _roundHalfEven(")
    # The function ends at the first line that closes it at column 0.
    end = src.index("function _renderOrderPreview(", start)
    return src[start:end]


@pytest.mark.unit
def test_the_extracted_function_is_the_one_that_ships():
    js = _extract_js()
    assert "function _calcBookOrder(" in js
    assert "function _roundHalfEven(" in js
    assert "brackets" in js                    # the 2027-01-01 rate, not the old slabs


@pytest.mark.unit
@pytest.mark.parametrize("delivery", ["courier", "xtraa_office"])
def test_js_preview_matches_python_for_every_cart(delivery):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the mirror cannot be executed here")

    carts = []
    for ak in range(0, 13):
        for ml in range(0, 3):
            for hi in range(0, 3):
                for en in range(0, 3):
                    if ak or ml or hi or en:
                        carts.append((ak, ml, hi, en))

    script = _extract_js() + """
const carts = %s;
const out = carts.map(c => _calcBookOrder(c[1], c[2], c[3], %s, c[0]));
console.log(JSON.stringify(out));
""" % (json.dumps(carts), json.dumps(delivery))
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    js_results = json.loads(proc.stdout)

    for (ak, ml, hi, en), js in zip(carts, js_results):
        items = {k: v for k, v in (("aksharathelicham", ak), ("malayalam", ml),
                                   ("hindi", hi), ("english", en)) if v}
        py = bc.compute_totals(items)
        # Collection at the Xtraa office ships nothing, so no courier is due.
        courier = 0 if delivery == "xtraa_office" else py["courier"]
        label = f"{items} by {delivery}"
        assert js["booksTotal"] == py["books_total"], f"books differ for {label}"
        assert js["courier"] == courier, f"courier differs for {label}"
        assert js["grandTotal"] == py["books_total"] + courier, \
            f"grand total differs for {label}"


@pytest.mark.unit
def test_the_js_weight_table_matches_the_python_one():
    """Caught the 500 g Aksharathelicham: the formula can be right and still
    bill wrongly if the weights behind it are not."""
    js = _extract_js()
    weights = dict(re.findall(r"(ak|ml|hi|en) \* (\d+)",
                              js[js.index("const weight"):js.index("\n", js.index("const weight"))]))
    expected = {"ak": bc._WEIGHT_G["aksharathelicham"], "ml": bc._WEIGHT_G["malayalam"],
                "hi": bc._WEIGHT_G["hindi"], "en": bc._WEIGHT_G["english"]}
    assert {k: int(v) for k, v in weights.items()} == expected
