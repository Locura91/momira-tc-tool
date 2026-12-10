# Momira TC Tool — Developer Notes for Claude

## Deployment (CRITICAL — Claude deploys, never the human)

After every code change, Claude must commit and push to `main`. GitHub Actions then auto-deploys.

- **Server**: `/opt/momira-tc-tool` on Hetzner at `188.245.10.216`
- **Service**: `systemctl restart momira-tc.service`
- **Workflow**: `.github/workflows/deploy.yml` — triggers on push to `main` or `claude/great-mendel-ypbtm9`
- **Secrets already set in GitHub**: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `APP_PASSWORD`, `AVIATIONSTACK_API_KEY`
- **No manual SSH needed** — push to `main` = deployed. Claude does not ask the human to deploy.
- **Dev branch**: `claude/great-mendel-ypbtm9` also auto-deploys (use for in-progress work).

## TC API credentials (on server .env — do NOT commit passwords)

- **Env vars**: `TRAVELC_USERNAME`, `TRAVELC_PASSWORD`, `TRAVELC_MICROSITE_ID` in `/opt/momira-tc-tool/.env`
- **Microsite ID**: `momiratravel`
- **Booking API**: `GET /booking/getBookings/{micrositeId}/{bookingReference}` — returns full BookedTripVO with transport/transfer/ticket services, passenger counts, contacts.

## Pricing tiers (bulk update rule — CRITICAL)

When building bulk update tools for **transport**, **transfers**, or **tickets**:

- Prices in TC may include cheaper per-unit prices for larger packs (e.g. 5–9 packs cheaper than 1–4).
- We manually maintain tiered pricing:
  - **1–4 packs** → one price (higher)
  - **5–9 packs** → one price (usually also higher than raw TC prices)
- If a cheaper price exists in the system, **show it as informational only** (e.g. "A cheaper price of €X is available for this quantity").
- **Never auto-apply the cheaper price when the user clicks Apply/Confirm.** Always keep the existing (higher) price.
- Reason: applying granular per-quantity prices requires significant manual work and the difference is usually only €1–5, not worth it.

**Summary rule**: display cheaper prices as a warning/hint, but the Apply action must leave prices unchanged (or apply the same existing price, not the cheaper one).

## ClosedTour cluster pricing type (CRITICAL — API limitation confirmed)

For **ClosedTour clusters**, the TC API only accepts **DISTRIBUTION** pricing type on write.
OCCUPANCY pricing type is **not accepted** by the cluster API endpoint.

- The TC API endpoint `PUT /closedtour/{supplierId}/{closedTourCode}` requires `priceType: "DISTRIBUTION"` in the option payload.
- Even though TC stores and returns prices as `singlePrice/doublePrice/triplePrice/quadruplePrice` fields (confirmed from live BKI-3 JSON), the write path must use DISTRIBUTION.
- **Never use OCCUPANCY as the priceType for ClosedTour cluster options.**
- This applies to both create (`POST`) and update (`PUT`) of ClosedTour options.
- Confirmed by product owner observation: TC UI also only shows distribution mode for cluster editing.

## ClosedTour pricing structure (CRITICAL)

When creating or building prices for a **ClosedTour**:

- Prices may only be set for these occupancy types: **single room**, **double room**, **triple room**, **quadruple room**. No other occupancy types exist.
- **Seasonal pricing** (e.g. high season vs low season): one modality CAN have multiple price_list entries with **non-overlapping** date ranges. Different seasons = different rows in the same modality's price_list, NOT separate modalities.
- **Separate modalities** are needed ONLY when the **type of service** differs (e.g. "Standard" vs "Deluxe" cabin, English vs German guide). NOT for group-size pricing tiers.
- Date ranges within one modality must NEVER overlap — overlapping ranges require separate modalities.

## ClosedTour pricing rules (derived from real DMC documents)

- **Price ordering invariant**: singlePrice >= doublePrice >= triplePrice >= quadruplePrice ALWAYS (fewer people sharing = higher per-person cost).
- **Quadruple price default**: if not explicitly stated, quadruplePrice = doublePrice (a quad booking = two double rooms). Code-enforced in builder.py.
- **Single supplement**: singlePrice = doublePrice + single supplement. Never copy doublePrice as singlePrice unless the document explicitly waives the supplement.
- **Per-night pricing**: multiply by number of nights before entering prices. A "per cabin" rate must be divided by occupancy count to get per-person price.
- **Tour code → modality code**: if the document provides a tour code, use it as the modality_code.
- **TC 2-hour airport buffer**: tour start_time = airport arrival + 2h; tour end_time = flight departure − 2h.
- **Group-size tiers → occupancy prices, NOT separate modalities**: DMC documents often list per-group-size prices (1 pax, 2-3 pax, 4-6 pax). These map to singlePrice/doublePrice/triplePrice/quadruplePrice within ONE modality. Max 9 passengers per booking. Tiers beyond 4 pax are informational only.
- **minPax → singlePrice rule (CRITICAL, code-enforced)**: When a tour has minPax ≥ 2, a solo traveler must pay for `minPax` seats. Therefore **singlePrice = doublePrice × minPax**. NEVER set singlePrice = doublePrice when minPax ≥ 2. Example: minPax=2, doublePrice=339 → singlePrice=678. The pax-tier mapping is: 2-pax column → doublePrice, 3-pax column → triplePrice, 4-pax column → quadruplePrice. singlePrice is never read from the document directly when minPax ≥ 2; it is always computed from doublePrice.
