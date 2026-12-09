"""
Confirm the "price for 2 persons" distribution logic.

Product-owner rule (2026-12-09): when a document says "Price for 2 persons = X",
the stated price is the TOTAL for a group of 2. Distribution:
  - Odd pax (1, 3, 5, 7, 9): full stated price per person
  - Even pax (2, 4, 6, 8): ceil(stated_price / 2) per person

Also: if no child price is mentioned, child price = adult price.
"""
import math


def price_for_2_persons_occupancy(stated_price: float, max_pax: int = 9):
    """Expand a 'price for 2 persons' into per-headcount occupancy rows."""
    rows = []
    for n in range(1, max_pax + 1):
        if n % 2 == 1:
            amount = stated_price
        else:
            amount = math.ceil(stated_price / 2)
        rows.append({"occupancy": n, "amount": amount})
    return rows


def price_for_2_persons_closed_tour(stated_price: float):
    """Expand into singlePrice/doublePrice/triplePrice/quadruplePrice."""
    return {
        "singlePrice": stated_price,
        "doublePrice": math.ceil(stated_price / 2),
        "triplePrice": stated_price,
        "quadruplePrice": math.ceil(stated_price / 2),
    }


def test_legendary_south_tour_221():
    result = price_for_2_persons_occupancy(221)
    assert result[0] == {"occupancy": 1, "amount": 221}
    assert result[1] == {"occupancy": 2, "amount": 111}
    assert result[2] == {"occupancy": 3, "amount": 221}
    assert result[3] == {"occupancy": 4, "amount": 111}
    assert result[4] == {"occupancy": 5, "amount": 221}
    assert result[5] == {"occupancy": 6, "amount": 111}
    assert result[6] == {"occupancy": 7, "amount": 221}
    assert result[7] == {"occupancy": 8, "amount": 111}
    assert result[8] == {"occupancy": 9, "amount": 221}


def test_closed_tour_221():
    result = price_for_2_persons_closed_tour(221)
    assert result == {
        "singlePrice": 221,
        "doublePrice": 111,
        "triplePrice": 221,
        "quadruplePrice": 111,
    }


def test_even_stated_price():
    result = price_for_2_persons_occupancy(200, max_pax=4)
    assert result[0]["amount"] == 200
    assert result[1]["amount"] == 100
    assert result[2]["amount"] == 200
    assert result[3]["amount"] == 100


def test_odd_stated_price_rounds_up():
    result = price_for_2_persons_occupancy(205, max_pax=2)
    assert result[0]["amount"] == 205
    assert result[1]["amount"] == 103  # ceil(205/2) = 103


def test_child_price_equals_adult_when_not_mentioned():
    stated = 223
    rows = price_for_2_persons_occupancy(stated, max_pax=4)
    for row in rows:
        row["child_amount"] = row["amount"]
    assert rows[0]["child_amount"] == 223
    assert rows[1]["child_amount"] == 112
