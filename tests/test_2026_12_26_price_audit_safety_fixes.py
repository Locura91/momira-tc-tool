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
