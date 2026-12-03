# Transport Duplication — Supplement Prices: Full Architecture Guide

_Last updated: 2026-12-03_

## TC API Structure (confirmed from live TRANSPORT-406543)

A transport in Travel Compositor has **two levels**:

### Level 1 — Parent transport (1st API call)
`GET/POST/PUT /transport/{supplierId}/{transportCode}`

Key fields:
- `vehiclePrice` — the shared base price for ALL options (per-vehicle transports, `pricePerPax: false`)
- `baseAdultPrice` — the shared base price for per-pax transports (`pricePerPax: true`)
- `optionCodes` — list of option codes, e.g. `["Sedan", "Hiace"]`
- `startDate` / `endDate` — validity window for the whole product

The parent does **not** store any supplement values. It only stores the base price.

### Level 2 — Option/modality (2nd API call, one per bracket)
`GET/POST/PUT /transport/{supplierId}/{transportCode}/{optionCode}`

Key fields:
- `minPassengers` / `maxPassengers` — the pax bracket (e.g. 1–3, 1–8)
- `prices[]` — array of price supplement entries (one per season/period)
  - `adultPriceSupplement` — additional cost on top of vehiclePrice (or baseAdultPrice)
  - `childrenPriceSupplement`, `infantPriceSupplement`
  - `startDate`, `endDate` — validity window for this supplement entry
  - **If `prices[]` is empty**: this option costs exactly the base price (zero supplement = the base bracket)

**Critical rule**: Even for per-vehicle transports (`pricePerPax: false`), supplements are stored in `adultPriceSupplement` — there is no separate "vehicle supplement" field. The entire supplement delta goes into `adultPriceSupplement`.

**Example — Luxor → Hurghada (TRANSPORT-406543):**
```
Parent: vehiclePrice = 100 USD, pricePerPax = false
  Option "Sedan" (1–3 pax):  prices = []           → effective price = 100 (base)
  Option "Hiace" (1–8 pax):  prices[0].adultPriceSupplement = 25  → effective price = 125
```

---

## Duplication Flow 1 — Missing Reverse Direction

**Entry point**: `flows/missing_transports.py` → batch calls `transfer_gap_finder.create_duplicate_transport()`

### Steps:
1. **Fetch full parent**: `GET /transport/{supplierId}/{transportCode}` — needed for datasheets/name
2. **Fetch each option**: `GET /transport/{supplierId}/{transportCode}/{optionCode}` — includes full `prices[]`
3. **Build swap payloads**:
   - Parent: `build_and_rewrite_transport_swap_payload()` — swaps departure↔arrival, regenerates name/datasheets
   - Options: `build_transport_option_swap_payload()` — `copy.deepcopy` of full option; regenerates `code` only; all `prices[]` entries copied as-is
4. **POST parent** (inactive, `optionCodes = []`)
5. **POST each option** with full prices → TC creates option WITH supplement on this new transport's id
6. **PUT parent** (links `optionCodes`, sets `active = true`)

**Result**: supplement prices are fully preserved on the reverse-direction transport. ✅

---

## Duplication Flow 2 — Pair with New Departure Time

**Entry point**: `flows/transport_duplicate_pair_time.py` → `_publish_time_shifted_transport()`

This creates copies of BOTH directions (A→B and B→A) at a new departure time.

### Steps:
1. **Fetch full parent**: `GET /transport/{supplierId}/{transportCode}`
2. **Fetch each option**: `GET /transport/{supplierId}/{transportCode}/{optionCode}` — includes full `prices[]`
3. **POST parent** as exact copy (inactive, `optionCodes = []`, original times)
4. **POST each option** with regenerated code (`{origCode}X{last6ofNewId}`) + full `prices[]` copied from source
   - Code regeneration is CRITICAL: if the source option code already exists on TC, posting it would upsert the EXISTING option (zeroing the new one's supplement). The `X{id_tail}` suffix ensures uniqueness.
5. **PUT parent** — sets new departure time, calculates arrival (departure + same duration), links options, activates

**Result**: supplement prices are fully preserved on the time-shifted transport. ✅

---

## Duplication Flow 3 — Manual Single Duplicate (by ID)

**Entry point**: `flows/duplicate_transport.py` — human-reviewed flow

### Steps:
1. **Fetch full parent + options** (same as above)
2. Human reviews and can **edit** supplement values in a data table before publishing
3. **POST parent** (inactive)
4. **POST each option** with the (possibly edited) prices
5. **PUT parent** (link + activate)

Supplements shown as editable: per-pax transports show `adult_supplement`, `children_supplement`, `infant_supplement`. Per-vehicle transports show a single `price_supplement` column (which maps to `adultPriceSupplement`).

---

## Key Invariants (confirmed from production)

| Rule | Detail |
|------|--------|
| Base bracket | The option with `prices = []` (no supplement entries) is the base. It costs exactly `vehiclePrice` or `baseAdultPrice`. |
| Supplement field | Always `adultPriceSupplement`, even for per-vehicle transports. No separate vehicle-delta field exists in TC's schema. |
| Option code uniqueness | A new transport must have option codes that don't exist on any other live transport. Reusing a code causes TC to upsert the wrong option. The pair+time flow appends `X{last6ofNewId}` to enforce this. |
| POST + prices: per-pax | `pricePerPax=true`: TC **does** persist `prices[]` on POST. A follow-up PUT would reset to 0 — do NOT PUT. |
| POST + prices: per-vehicle | `pricePerPax=false`: TC **ignores** `prices[]` on POST, creates a 0 supplement entry. A follow-up PUT is **required** to write the real supplement. |
| startDate/endDate required | A price entry with no `startDate`/`endDate` is rejected on write. If the document provides no dates, copy from the parent's own `startDate`/`endDate`. |
| Children/infant supplements | For per-vehicle transports, only `adultPriceSupplement` is meaningful. `childrenPriceSupplement` and `infantPriceSupplement` are set to 0. |

---

## What Needs Watching

- **Bulk price update comparison bug**: 144 FTS routes currently show as "changed" even when TC already has the correct supplement. Under investigation — diagnostic logging added. The write logic is correct; only the read/compare side is suspect.
- **Supplement startDate in future**: TC allows storing a supplement with a future `startDate` (e.g. `2027-01-08`). Our tool reads this correctly via fallback in `_select_price_entry`. No action needed.
