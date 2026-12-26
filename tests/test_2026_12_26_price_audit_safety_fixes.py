"""Price audit step 1: page-by-page reading, visible failures, currency and destination guards."""
import json

import pytest

import ai_extractor
import price_refresh as pr


def _table(dep, arr, price, currency="USD"):
    return {"departure": dep, "arrival": arr, "guide_type": "", "currency": currency,
            "route_label": f"{dep} - {arr}", "brackets": [{"min_pax": 1, "max_pax": 3, "price": price}]}


def _route(dep, arr, currency="USD"):
    return {"kind": "Transfer", "name": f"{dep} - {arr}", "departure_name": dep, "arrival_name": arr,
            "currency": currency, "price_per_pax": False,
            "options": [{"code": "occ1", "min_pax": 1, "max_pax": 1, "unit_price": 10}]}


def test_destination_missing_from_document_stays_empty():
    found = pr._match_routes_to_tables(
        [_route("Dubai Airport (DXB)", "Hatta")],
        [_table("Dubai International Airport", "Jebel Ali Hotels", 44.52)])
    assert not found[0]["found"]


def test_zone_row_still_matches_one_of_its_areas():
    found = pr._match_routes_to_tables(
        [_route("Dubai Airport (DXB)", "Palm Jumeirah")],
        [_table("Dubai International Airport", "Jumeirah Hotels, Palm Jumeirah Hotels", 36.50)])
    assert found[0]["brackets"][0]["price"] == 37


def test_other_currency_is_never_used():
    routes = [_route("Queen Alia Airport", "Petra")]
    jod, usd = _table("Queen Alia Airport", "Petra", 82, "JOD"), _table("Queen Alia Airport", "Petra", 116, "USD")
    assert pr._match_routes_to_tables(routes, [jod, usd])[0]["brackets"][0]["price"] == 116
    assert not pr._match_routes_to_tables(routes, [jod])[0]["found"]


def test_place_names_keep_their_letters():
    assert pr._normalize_place("Porto Heli") == "porto heli"
    assert pr._normalize_place("Santo Domingo") == "santo domingo"
    assert pr._normalize_place("Toulum Hotels") == "toulum"


@pytest.mark.parametrize("reply", [
    {"tables": json.dumps({"tables": []})},
    {"tables": json.dumps([_table("A", "B", 1)])},
    {"tables": [json.dumps(_table("A", "B", 1))]},
])
def test_tables_sent_as_strings_are_understood(monkeypatch, reply):
    monkeypatch.setattr(ai_extractor, "_call_claude", lambda *a, **k: reply)
    errors = []
    pr._extract_all_tables("--- Page 1 ---\nx", errors=errors)
    assert not errors


def test_unreadable_page_is_reported(monkeypatch):
    def fake(_prompt, content, *a, **k):
        if "BROKEN" in content:
            return {"tables": ["A - B"]}
        return {"tables": [_table("A", "B", 1)]}
    monkeypatch.setattr(ai_extractor, "_call_claude", fake)
    text = "--- Page 1 ---\n" + "ok\n" * 2000 + "--- Page 2 ---\n" + "BROKEN\n" * 1100
    errors = []
    tables = pr._extract_all_tables(text, errors=errors)
    assert tables and len(errors) == 1 and errors[0].startswith("Page 2")


def test_nothing_readable_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("cut off")
    monkeypatch.setattr(ai_extractor, "_call_claude", boom)
    with pytest.raises(RuntimeError):
        pr.lookup_prices_two_stage([_route("A", "B")], "--- Page 1 ---\nx")


def test_long_documents_are_split_and_nothing_is_lost():
    text = "".join(f"--- Page {n} ---\n" + f"row {n} 12.50\n" * 500 for n in range(1, 6))
    chunks = pr._document_chunks(text)
    assert all(len(c) <= pr._EXTRACTION_BATCH_CHARS for c in chunks)
    assert sum(c.count(" 12.50") for c in chunks) == 2500


def test_categories_are_offered_standard_first():
    text = "LUXURY TRANSFERS\nSTANDARD TRANSFERS\nVIP Transfer: BMW 7\nPREMIUM TRANSFERS"
    assert pr.document_categories(text) == ["Standard", "Premium", "Luxury", "VIP"]
    assert pr.document_categories("One-way Deluxe transfer Phuket") == ["Deluxe"]


def test_area_in_the_product_name_beats_the_city_on_the_record():
    route = _route("Dubai Airport (DXB)", "Dubai")
    route["name"] = "**One-way transfer Dubai Airport (DXB) - Jumeirah / Palm Jumeirah **"
    found = pr._match_routes_to_tables([route], [
        _table("Dubai Airport DXB", "Dubai up to Burj Khalifa Area", 34.25),
        _table("Dubai Airport DXB", "Jumeirah Hotels, Palm Jumeirah Hotels", 36.50)])
    assert found[0]["brackets"][0]["price"] == 37


def test_one_airport_does_not_get_the_other_airports_price():
    route = _route("Dubai World Central Airport (DWC)", "Sharjah")
    route["name"] = "One-way transfer Dubai World Central Airport (DWC) - Sharjah"
    found = pr._match_routes_to_tables(
        [route], [_table("Dubai International Airport", "Sharjah Hotels", 60)])
    assert not found[0]["found"]


def test_a_one_airport_sheet_never_prices_another_airport(monkeypatch):
    """Neither the word matching nor the AI's second check may do it."""
    text = "--- Page 1 ---\nDubai Airport DXB - Standard Private Transfers\nSharjah Hotels 60.00"
    dwc = _route("Dubai World Central Airport (DWC)", "Sharjah")
    dxb = _route("Dubai Airport (DXB)", "Sharjah")

    def fake(_prompt, content, *a, **k):
        if "--- DOCUMENT PART ---" in content:
            return {"tables": [_table("Dubai Airport DXB", "Sharjah Hotels", 60)]}
        return {"routes": [{"index": 0, "found": True, "currency": "USD", "confidence": "high",
                            "brackets": [{"min_pax": 1, "max_pax": 3, "price": 60}]}]}
    monkeypatch.setattr(ai_extractor, "_call_claude", fake)

    found = pr.lookup_prices_two_stage([dwc, dxb], text)
    assert not found[0]["found"] and "DWC" in found[0]["note"]
    assert found[1]["found"]
    assert not pr.lookup_prices([dwc], text)[0]["found"]


def test_on_a_one_airport_sheet_every_route_must_touch_that_airport():
    tables = [_table("Dubai Airport DXB", "Sharjah Hotels", 60),
              _table("Dubai Airport DXB", "AUH Airport", 111.30)]
    assert pr._off_the_only_airport(_route("Abu Dhabi Airport (AUH)", "Sharjah"), tables)
    assert not pr._off_the_only_airport(_route("Abu Dhabi Airport (AUH)", "Dubai Airport (DXB)"), tables)
    assert not pr._off_the_only_airport(_route("Sharjah", "Dubai Airport (DXB)"), tables)


def test_a_typo_before_the_word_transfer_is_not_part_of_the_airport():
    route = _route("Dubai Jebel Ali Airport (DWC)", "Jumeirah ")
    route["name"] = "ne-way transfer Dubai World Central Airport (DWC) - Jumeirah / Palm Jumeirah "
    assert pr.route_places(route)[0] == "Dubai World Central Airport (DWC)"
    text = "STANDARD TRANSFERS\nDubai World Central Airport\nJumeirah Hotels, Palm Jumeirah Hotels 52.3"
    assert not pr._airport_not_in_document(route, text)
    found = pr._match_routes_to_tables([route], [
        _table("Dubai World Central Airport", "Jumeirah Hotels, Palm Jumeirah Hotels", 52.3)])
    assert found[0]["brackets"][0]["price"] == 53


def test_price_table_shows_each_airport_first_with_vehicle_columns():
    def t(start, end, prices):
        return {"departure": start, "arrival": end, "currency": "US$", "guide_type": "",
                "brackets": [{"min_pax": a, "max_pax": b, "price": p} for a, b, p in prices]}
    rows = pr.price_table([
        t("Jumeirah", "Dubai World Central Airport (DWC)", [(1, 2, 52.3), (3, 4, 61.64)]),
        t("Dubai Airport (DXB)", "Jumeirah", [(1, 2, 36.5), (3, 4, 54.3), (5, 6, 96.2)]),
    ], "Standard")
    assert [r["From (airport first)"] for r in rows] == [
        "Dubai Airport (DXB)", "Dubai World Central Airport (DWC)"]
    assert rows[0]["Car (1–2)"] == "36.50" and rows[0]["Minibus (5–6)"] == "96.20"
    assert rows[1]["To"] == "Jumeirah" and rows[1]["Minibus (5–6)"] == ""
    assert rows[1]["Currency"] == "USD" and "Guide" not in rows[1]
