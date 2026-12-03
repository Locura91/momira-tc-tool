# Ticket: Per-vehicle transport option supplement saved in admin is not returned by the API

**Microsite:** momiratravel  **Supplier:** 51758  **Transport:** TRANSPORT-418742 (option "Hiace")

## Problem
For a per-vehicle transport (`pricePerPax: false`), a price supplement entered and saved in the
admin UI is **not** returned by the contract API. The admin screen shows the supplement (e.g. 35
USD on the "Hiace" option), but a GET of that option returns every supplement field as `0.0`.
Re-saving the supplement in the admin UI does not change the API response — it stays `0.0`.

## Steps to reproduce
1. In admin, open TRANSPORT-418742 → Prices → Hiace option → set a supplement (e.g. 35) → Save.
2. Call `GET /resources/transport/51758/TRANSPORT-418742/Hiace`.

## Expected
The API returns the saved supplement, e.g. `"adultPriceSupplement": 35.0`.

## Actual
```json
"prices": [{
  "adultPriceSupplement": 0.0,
  "adultRTPriceSupplement": 0.0,
  "childrenPriceSupplement": 0.0,
  "childrenRTPriceSupplement": 0.0,
  "startDate": "2026-08-25",
  "endDate": "2049-12-31"
}]
```
All supplement fields are `0.0`, although the admin UI shows 35.

## Impact
Because the API never returns the supplement, it cannot be read for duplication, price refresh, or
any integration — the admin value and the API value disagree.

## Questions
1. Why does an admin-saved per-vehicle supplement not persist to the contract API?
2. Where is the admin-entered supplement stored, and how do we read/write it via the API?
3. If we write `adultPriceSupplement` via `PUT /resources/transport/{supplierId}/{transportId}`,
   will it persist and appear in the admin UI for per-vehicle transports?
