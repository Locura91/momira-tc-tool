#!/usr/bin/env python3
"""One-shot diagnostic: test the AI transfer route matching with a minimal example.
Run on the server where ANTHROPIC_API_KEY is set in .env."""
import os, sys, json

# Load .env if present
env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(env_path):
    for line in open(env_path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())

if not os.environ.get("ANTHROPIC_API_KEY"):
    print("ERROR: No ANTHROPIC_API_KEY found")
    sys.exit(1)

import price_refresh, ai_extractor

# Minimal test: 2 fake transfer routes + a small document snippet
test_routes = [
    {
        "kind": price_refresh.KIND_TRANSFER,
        "name": "One-way transfer Bangkok Airport – Bangkok Hotel",
        "departure_name": "Bangkok Airport",
        "arrival_name": "Bangkok Hotel",
        "currency": "EUR",
        "price_per_pax": True,
        "options": [
            {"code": "__default__", "min_pax": 1, "max_pax": 9, "unit_price": 50.0,
             "name": "default rate"},
            {"code": "occ1", "min_pax": 1, "max_pax": 1, "unit_price": 50.0, "name": "1 pax"},
            {"code": "occ2", "min_pax": 2, "max_pax": 2, "unit_price": 50.0, "name": "2 pax"},
            {"code": "occ3", "min_pax": 3, "max_pax": 3, "unit_price": 50.0, "name": "3 pax"},
        ],
    },
]

test_doc = """ASIAN TRAILS (THAILAND) CO., LTD.
Transfer Rates - Bangkok
Valid: 01 Apr 2025 - 31 Mar 2026

One-way transfer Bangkok Suvarnabhumi Airport | Don Muang Airport – Bangkok Hotel or v.v.
Vehicle Only:
1 pax: USD 54.00
2 pax: USD 28.00
3-5 pax: USD 20.00
6-9 pax: USD 17.00

With Guide:
1 pax: USD 72.00
2 pax: USD 37.00
3-5 pax: USD 26.00
6-9 pax: USD 22.00
"""

print("=" * 60)
print("TESTING AI ROUTE MATCHING")
print("=" * 60)
print(f"Model: claude-sonnet-5")
print(f"Routes: {len(test_routes)}")
print(f"Doc length: {len(test_doc)} chars")
print()

import logging
logging.basicConfig(level=logging.INFO, format='%(name)s: %(message)s')

try:
    findings = price_refresh.lookup_prices(test_routes, test_doc, model="claude-sonnet-5")
    print("FINDINGS:")
    for idx, f in sorted(findings.items()):
        print(f"  Route {idx}: found={f.get('found')}")
        print(f"    matched_row={f.get('matched_row')!r}")
        print(f"    brackets={json.dumps(f.get('brackets'), indent=6)}")
        print(f"    confidence={f.get('confidence')}")
        print(f"    note={f.get('note')!r}")
except Exception as e:
    print(f"ERROR: {type(e).__name__}: {e}")
    import traceback
    traceback.print_exc()
