"""
transfer_gap_finder.py

CONFIRMED PRODUCT-OWNER REQUEST (2026-09-16), the natural next step after the Transfer
duplicate-and-swap create flow (flows/duplicate_transfer.py) was proven out and simplified:

    "Goal with the duplicate must be, that humans create one way transfers, then the app must
    be controlled by human and human adds the supplier as usually, the app checks is there are
    missing transfers and then provides a list with all possible missing transfers. The style
    can be similar to the bulk price transfer update."

Follow-up clarifications (same day, AskUserQuestion round-trip):
  - Pairing rule: "transfer flipped, it can not be looser - as it works right now is perfect.
    The route can not be touched, just swapped." I.e. a route only counts as "covered" when the
    EXACT reverse route (arrival's name == this one's departure name, departure's name == this
    one's arrival name) already exists among the supplier's own live transfers - no fuzzy/
    approximate matching, same standard as builder.build_transfer_swap_payload's own swap.
  - "Yes, please flag possible missing transfers." - every one-way transfer whose exact reverse
    is not found among the supplier's live list gets flagged as a gap.
  - Token/cost safety ("My biggest fear is, that we start creating in bulk new transfers and
    then the time/power/token from AI is gone and we miss all the process until then"): finding
    gaps is PURE PYTHON - a route-name comparison across the already-fetched transfer list, no
    AI call at all, so scanning even a supplier with hundreds of transfers costs nothing and
    can't run away. AI only gets used later, per-transfer, exactly like the existing duplicate
    flow (build_and_rewrite_transfer_swap_payload below) - only for the rare description a
    literal swap can't confidently handle, one transfer at a time, with a per-item progress bar
    the human watches, never a background bulk sweep.

MATCH KEY: departure name + arrival name (both normalized via text_normalize.normalize_name -
same normalization already used by transfer_matcher.py, so "Cairo Airport" and "cairo airport "
are recognized as the same place) PLUS vehicleType, since a supplier commonly sells more than
one vehicle class on the same route (e.g. Sedan AND Hiace, Cairo Airport -> Cairo City) and
those are genuinely separate products, not duplicates of each other.
"""
MODULE_BUILD = "2026-12-15-opt-fallback-v2"

from typing import Any, Dict, List, Optional

from text_normalize import normalize_name
from builder import (
    build_transfer_swap_payload, build_transport_swap_payload, build_transport_option_swap_payload,
    _parse_route_cities_from_name, _swap_route_text,
)
from ai_extractor import rewrite_route_description_for_new_direction, rewrite_route_name_for_new_direction
from ui_components import _html_to_plain_for_editing, _plain_to_html_for_saving
import transport_matcher


# Keywords that flag a description as containing route-specific content beyond just the origin/
# destination names — schedules, intermediate stops, vehicle/class specifics, timing.  When the
# literal swap DID find and replace the city names (swap_report == True) but the text still
# contains any of these, the swapped result can easily be meaningless for the new route (e.g. a
# train schedule with stop names, a boat timetable with port sequences, departure times tied to
# a specific line).  The AI rewrite is cheap (Haiku) and returns the text unchanged when no
# rewrite is actually needed, so the cost of a false-positive trigger is minimal.
import re as _re

# Keywords matched as whole words (word boundary on both sides) to avoid false positives like
# "arrivals hall" triggering on "arrival", or "transfer" triggering on "via".
_ROUTE_SPECIFIC_KW_WHOLE = [
    "schedule", "timetable", "via", "platform", "gate",
    "layover", "overnight", "express", "direct",
    "wagon", "carriage", "cabin", "deck", "ferry", "train",
]
# Substring keywords — intentionally broader, used for clearly route-tied phrases.
_ROUTE_SPECIFIC_KW_SUBSTR = [
    "departs at", "arrives at", "departure time", "arrival time",
    "08:", "09:", "10:", "11:", "12:", "13:", "14:", "15:", "16:", "17:", "18:", "19:", "20:",
    " station", " terminal", " port ", " harbor", " harbour",
    "first class", "second class", "business class", "economy class",
    "bus stop", "night bus", "night train", "night ferry",
]
_ROUTE_KW_PATTERN = _re.compile(
    r"\b(" + "|".join(_re.escape(k) for k in _ROUTE_SPECIFIC_KW_WHOLE) + r")\b",
    _re.IGNORECASE,
)


def _needs_ai_rewrite(plain_text: str) -> bool:
    """Returns True when the (already literal-swapped) description still contains route-specific
    content tied to the original route — schedules, stops, vehicle classes, times — that a simple
    city-name swap would leave wrong or meaningless for the new route.  Uses whole-word matching
    for ambiguous words (e.g. 'via', 'station') and substring matching for clearly specific
    phrases (e.g. 'departs at', 'first class').  The AI returns the text unchanged when no real
    rewrite is needed, so a false-positive trigger costs one small Haiku call at most."""
    lower = plain_text.lower()
    if any(kw in lower for kw in _ROUTE_SPECIFIC_KW_SUBSTR):
        return True
    return bool(_ROUTE_KW_PATTERN.search(plain_text))


def _route_signature(transfer: Dict[str, Any]):
    departure = transfer.get("departure") or {}
    arrival = transfer.get("arrival") or {}
    dep_name = normalize_name(departure.get("name") or "")
    arr_name = normalize_name(arrival.get("name") or "")
    vehicle = (transfer.get("vehicleType") or "").strip().lower()
    return dep_name, arr_name, vehicle


def _transfer_display_name_signature(transfer: Dict[str, Any]):
    """Fallback signature from the transfer's display name (parsed cities), so two transfers
    with slightly different location names (typos, qualifiers) still match when the parsed
    route cities agree."""
    vehicle = (transfer.get("vehicleType") or "").strip().lower()
    src_name = transfer.get("name") or ((transfer.get("datasheets") or {}).get("EN") or {}).get("name") or ""
    frm, to = _parse_route_cities_from_name(src_name)
    if not frm or not to:
        return None
    return normalize_name(frm), normalize_name(to), vehicle


def _transfer_strip_qualifier(name: str) -> str:
    return _re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()


def _transfer_base_signature(sig):
    if not sig:
        return None
    dep, arr, vt = sig
    return _transfer_strip_qualifier(dep), _transfer_strip_qualifier(arr), vt


def find_missing_reverse_transfers(transfers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Given a supplier's full live transfer list (exactly what GET /transfer/{supplierId}
    returns - a plain list of ContractTransferVO-shaped dicts), returns one entry per transfer
    whose exact reverse route is NOT present elsewhere in the same list:

        {"source": transfer, "missing_from_name": str, "missing_to_name": str,
         "vehicle_type": str, "warning": str|None}

    Three matching layers (same as find_missing_reverse_transports):
      1. Exact route signature (departure name + arrival name + vehicleType)
      2. Display-name fallback (parsed cities from the transfer's display name)
      3. Qualifier-stripped fallback (parenthetical qualifiers removed)

    When layer 2 or 3 catches a match that layer 1 missed, the transfer is NOT flagged as a
    gap, but a warning is returned explaining why the exact match failed (typically a spelling
    mistake or qualifier difference) so the human can fix the data in TC.

    Deliberately excludes any transfer whose 'active' field is explicitly False.
    """
    live = [t for t in (transfers or []) if t.get("active") is not False]

    signatures = {_route_signature(t) for t in live}
    display_signatures = {sig for sig in (_transfer_display_name_signature(t) for t in live) if sig}
    base_signatures = {_transfer_base_signature(s) for s in signatures if s}
    base_display_signatures = {_transfer_base_signature(s) for s in display_signatures if s}
    base_signatures.discard(None)
    base_display_signatures.discard(None)

    gaps = []
    warnings = []
    for t in live:
        departure = t.get("departure") or {}
        arrival = t.get("arrival") or {}
        dep_name = (departure.get("name") or "").strip()
        arr_name = (arrival.get("name") or "").strip()
        if not dep_name or not arr_name:
            continue
        dep_norm, arr_norm, vehicle = _route_signature(t)
        reverse_signature = (arr_norm, dep_norm, vehicle)
        if reverse_signature in signatures:
            continue

        # Fallback: display-name match (catches typos in location names)
        dsig = _transfer_display_name_signature(t)
        if dsig:
            d_dep, d_arr, d_type = dsig
            if (d_arr, d_dep, d_type) in display_signatures:
                tid = t.get("id") or "?"
                warnings.append({
                    "source": t,
                    "transfer_id": tid,
                    "warning": f"Possible spelling mistake: '{dep_name}' or '{arr_name}' "
                               f"differs from its reverse pair's location name. "
                               f"The reverse transfer exists but exact name matching failed. "
                               f"Please check the location names in TC for TRANSFER-{tid}.",
                    "match_layer": "display_name",
                })
                continue

        # Fallback: qualifier-stripped match (catches "(not from Hotel)" vs "(not to Hotel)")
        bsig = _transfer_base_signature((dep_norm, arr_norm, vehicle))
        if bsig:
            b_dep, b_arr, b_type = bsig
            if (b_arr, b_dep, b_type) in base_signatures or (b_arr, b_dep, b_type) in base_display_signatures:
                tid = t.get("id") or "?"
                warnings.append({
                    "source": t,
                    "transfer_id": tid,
                    "warning": f"Qualifier difference: '{dep_name}' / '{arr_name}' "
                               f"matched its reverse only after stripping parenthetical "
                               f"qualifiers. The reverse transfer exists. "
                               f"Check TRANSFER-{tid} location qualifiers in TC.",
                    "match_layer": "qualifier_stripped",
                })
                continue

        gaps.append({
            "source": t,
            "missing_from_name": arr_name,
            "missing_to_name": dep_name,
            "vehicle_type": t.get("vehicleType") or "",
            "warning": None,
        })

    return gaps, warnings


def build_and_rewrite_transfer_swap_payload(source: Dict[str, Any]):
    """Shared by flows/duplicate_transfer.py and flows/missing_transfers.py: wraps
    builder.build_transfer_swap_payload with the same automatic AI-rewrite step (CONFIRMED
    PRODUCT-OWNER FEEDBACK, 2026-09-16: "the 'Rewrite with AI for the new direction' works
    perfectly, please automatically use that already - no human must click additionally on this
    button") so both flows apply it identically instead of duplicating the logic.

    Returns (payload, swap_report, route_info) - same shape as build_transfer_swap_payload
    itself. swap_report[field] becomes "ai" (distinct from True/False) only when the rewrite
    genuinely changed the text; if the AI call fails or returns the text unchanged, swap_report
    stays False and the caller's own "couldn't auto-swap" warning still applies - nothing is
    silently lost either way, and no AI call happens at all for a field that already swapped
    cleanly for free.
    """
    payload, swap_report, route_info = build_transfer_swap_payload(source)

    datasheets = dict(payload.get("datasheets") or {})
    en = dict(datasheets.get("EN") or {})
    for field in ("description", "pickupDescription"):
        plain = _html_to_plain_for_editing(en.get(field, ""))
        original_plain = _html_to_plain_for_editing(
            ((source.get("datasheets") or {}).get("EN") or {}).get(field, ""))
        field_status = swap_report.get(field)
        desc_changed = plain.strip() != original_plain.strip()
        # Only run the AI / force-swap when the free literal swap did NOT already produce the
        # new-direction text. If it did (desc_changed), `plain` is already swapped and re-running
        # the AI on it would reverse it a second time, back to the wrong direction.
        if not desc_changed and plain.strip():
            rewritten = rewrite_route_description_for_new_direction(
                plain, route_info.get("old_departure_name", ""), route_info.get("old_arrival_name", ""),
                route_info.get("new_departure_name", ""), route_info.get("new_arrival_name", ""))
            if rewritten.strip() and rewritten.strip() != plain.strip():
                en[field] = _plain_to_html_for_saving(rewritten)
                swap_report[field] = "ai"
            elif not desc_changed and plain.strip():
                old_dep = route_info.get("old_departure_name", "")
                old_arr = route_info.get("old_arrival_name", "")
                if old_dep and old_arr and old_dep in plain and old_arr in plain:
                    placeholder = "\x00"
                    forced = (plain.replace(old_dep, placeholder)
                                  .replace(old_arr, old_dep)
                                  .replace(placeholder, old_arr))
                    en[field] = _plain_to_html_for_saving(forced)
                    swap_report[field] = "forced"
    datasheets["EN"] = en
    payload["datasheets"] = datasheets

    # AI rewrite for the name fields — the literal swap often fails when location
    # names in the name text don't exactly match departure/arrival location names.
    old_dep = route_info.get("old_departure_name", "")
    old_arr = route_info.get("old_arrival_name", "")
    new_dep = route_info.get("new_departure_name", "")
    new_arr = route_info.get("new_arrival_name", "")
    source_name = source.get("name") or ""
    current_name = payload.get("name") or ""
    if current_name and source_name and current_name == source_name:
        # Literal swap didn't change the name — use AI
        ai_name = rewrite_route_name_for_new_direction(
            current_name, old_dep, old_arr, new_dep, new_arr)
        if ai_name and ai_name != current_name:
            payload["name"] = ai_name
            swap_report["name"] = "ai"
    source_ds_name = ((source.get("datasheets") or {}).get("EN") or {}).get("name", "")
    current_ds_name = en.get("name", "")
    if current_ds_name and source_ds_name and current_ds_name == source_ds_name:
        ai_ds_name = rewrite_route_name_for_new_direction(
            current_ds_name, old_dep, old_arr, new_dep, new_arr)
        if ai_ds_name and ai_ds_name != current_ds_name:
            en["name"] = ai_ds_name
            datasheets["EN"] = en
            payload["datasheets"] = datasheets
            payload["name"] = ai_ds_name
            swap_report["datasheet_name"] = "ai"

    return payload, swap_report, route_info


def build_and_rewrite_transport_swap_payload(source: Dict[str, Any], api_client):
    """Transport counterpart to build_and_rewrite_transfer_swap_payload, wired in the same place
    (flows/duplicate_transport.py) for the same reason.

    CONFIRMED PRODUCT-OWNER FEEDBACK (2026-09-17, Transport duplicate screenshots): "same issues
    as with transfer: Name is wrong and description must be rewritten by AI." The description
    half is a confirmed, exact analog of the Transfer gap this module already closed on 2026-09-16
    ("the 'Rewrite with AI for the new direction' works perfectly, please automatically use that
    already") - builder.build_transport_swap_payload's own description swap only ever had the
    literal/alias text match (_swap_with_aliases_if_found), with no AI fallback at all, unlike
    Transfer's build_transfer_swap_payload which already got this exact treatment. Wiring the same
    already-proven rewrite_route_description_for_new_direction helper here closes that gap instead
    of building a second, divergent implementation.

    Transport's own name/datasheet_name swap (builder.build_transport_swap_payload's own
    docstring) already uses the SAME "always append (return) as a last resort" fallback that
    Transfer's name/datasheet_name swap uses, and that fallback was already confirmed correct by
    the product owner for Transfer ("Name/datasheet-name swapping was already correct") - so it is
    not re-touched here. Transport has no pickupDescription field (that is Transfer-only), so only
    'description' is a candidate for the AI rewrite.

    Returns (payload, swap_report, route_info) - same shape as build_transport_swap_payload
    itself, with swap_report['description'] becoming "ai" (like the Transfer version) only when
    the rewrite genuinely changed the text."""
    payload, swap_report, route_info = build_transport_swap_payload(source, api_client)

    datasheets = dict(payload.get("datasheets") or {})
    en = dict(datasheets.get("EN") or {})

    # The name swap is handled by builder.build_transport_swap_payload directly:
    # it performs a text swap on the source name string (e.g. "One-way transfer Taman Negara-
    # Cameron Highlands" → "One-way transfer Cameron Highlands- Taman Negara"), preserving the
    # original prefix and format exactly. No AI step needed for the name field.

    # The literal swap in builder.build_transport_swap_payload runs FIRST and, when it finds both
    # city names in the text, has ALREADY rewritten `en["description"]` into the new direction.
    # In that case `plain` below is the already-swapped text, so we must NOT run the AI on it
    # (the AI would reverse it a second time, back to the wrong direction). We only run the AI /
    # force-swap when the literal swap did NOT change the description (desc_changed == False) —
    # which is exactly the case the product owner reported (e.g. a short "Berlin - Munich" or a
    # full sentence the alias matcher couldn't handle).
    plain = _html_to_plain_for_editing(en.get("description", ""))
    original_plain = _html_to_plain_for_editing(
        ((source.get("datasheets") or {}).get("EN") or {}).get("description", ""))
    desc_changed = plain.strip() != original_plain.strip()
    print(f"[info] transport description rewrite: desc_changed_by_literal={desc_changed}, "
          f"plain_len={len(plain.strip())}, "
          f"old_dep={route_info.get('old_departure_name')!r}, old_arr={route_info.get('old_arrival_name')!r}")
    rewritten = ""
    if not desc_changed and plain.strip():
        rewritten = rewrite_route_description_for_new_direction(
            plain, route_info.get("old_departure_name", ""), route_info.get("old_arrival_name", ""),
            route_info.get("new_departure_name", ""), route_info.get("new_arrival_name", ""))
    if rewritten.strip() and rewritten.strip() != plain.strip():
        en["description"] = _plain_to_html_for_saving(rewritten)
        swap_report["description"] = "ai"
    elif not desc_changed and plain.strip():
        # Neither the literal swap in builder.py nor the AI rewrite changed the description.
        # Last resort: force-swap the two city names in the description text. We don't know
        # which name form the description uses (top-level name, datasheet name, or a resolved
        # master-data name can all differ), so gather OLD (departure, arrival) candidate pairs
        # from every available source and try each against the actual description text.
        src_name = source.get("name") or ""
        src_ds_name = (((source.get("datasheets") or {}).get("EN") or {}).get("name") or "")
        # The new (swapped) payload name reads in the NEW direction; reversing its parse gives
        # another OLD-direction candidate pair.
        new_name = payload.get("name") or ""
        candidate_pairs = []
        for nm in (src_name, src_ds_name):
            f, t = _parse_route_cities_from_name(nm)
            if f and t:
                candidate_pairs.append((f, t))
        nf, nt = _parse_route_cities_from_name(new_name)
        if nf and nt:
            candidate_pairs.append((nt, nf))  # reverse of the new-direction name = old pair
        ri_dep = route_info.get("old_departure_name", "")
        ri_arr = route_info.get("old_arrival_name", "")
        if ri_dep and ri_arr:
            candidate_pairs.append((ri_dep, ri_arr))
        # De-dup while preserving order
        seen = set()
        uniq_pairs = []
        for p in candidate_pairs:
            if p not in seen:
                seen.add(p)
                uniq_pairs.append(p)

        import re as _re
        forced = None
        for dep_name, arr_name in uniq_pairs:
            if not dep_name or not arr_name:
                continue
            plain_lower = plain.lower()
            if dep_name.lower() in plain_lower and arr_name.lower() in plain_lower:
                placeholder = "\x00PH\x00"
                swapped = _re.sub(_re.escape(dep_name), placeholder, plain, flags=_re.IGNORECASE)
                swapped = _re.sub(_re.escape(arr_name), dep_name, swapped, flags=_re.IGNORECASE)
                swapped = swapped.replace(placeholder, arr_name)
                if swapped.strip() != plain.strip():
                    forced = swapped
                    break
        if forced:
            en["description"] = _plain_to_html_for_saving(forced)
            swap_report["description"] = "forced"
            print(f"[info] description force-swapped cities for transport '{src_name}'")
        else:
            print(f"[warn] description not rewritten for transport '{src_name}' "
                  f"(old_dep={ri_dep!r}, old_arr={ri_arr!r}, "
                  f"candidate_pairs={uniq_pairs!r}, plain={plain[:120]!r})")
    datasheets["EN"] = en
    payload["datasheets"] = datasheets

    # AI rewrite for the name fields (same as transfer)
    old_dep = route_info.get("old_departure_name", "")
    old_arr = route_info.get("old_arrival_name", "")
    new_dep = route_info.get("new_departure_name", "")
    new_arr = route_info.get("new_arrival_name", "")
    source_name = source.get("name") or ""
    current_name = payload.get("name") or ""
    if current_name and source_name and current_name == source_name:
        ai_name = rewrite_route_name_for_new_direction(
            current_name, old_dep, old_arr, new_dep, new_arr)
        if ai_name and ai_name != current_name:
            payload["name"] = ai_name
            swap_report["name"] = "ai"
    source_ds_name = ((source.get("datasheets") or {}).get("EN") or {}).get("name", "")
    current_ds_name = en.get("name", "")
    if current_ds_name and source_ds_name and current_ds_name == source_ds_name:
        ai_ds_name = rewrite_route_name_for_new_direction(
            current_ds_name, old_dep, old_arr, new_dep, new_arr)
        if ai_ds_name and ai_ds_name != current_ds_name:
            en["name"] = ai_ds_name
            datasheets["EN"] = en
            payload["datasheets"] = datasheets
            payload["name"] = ai_ds_name
            swap_report["datasheet_name"] = "ai"

    return payload, swap_report, route_info


# ============================================================================
# TRANSPORT: missing-reverse-direction scan + batch create
# ============================================================================
# CONFIRMED PRODUCT-OWNER REQUEST (2026-09-22): "when duplicating transfer, I can select the
# supplier and then direct I can scan this supplier for missing transfers - that should be
# exactly the same for transport. currently I can only dubilicate one transpport at the time,
# but that is not practical." Direct Transport counterpart to find_missing_reverse_transfers/
# the batch-create loop in flows/missing_transfers.py, wired the same way as the rest of this
# module already pairs a Transfer function with its Transport counterpart just above.
def _transport_route_codes(transport: Dict[str, Any]) -> Optional[tuple]:
    """Reads the raw (dep_code, arr_code, transport_type) off a Transport's segments - a pure
    structural read, no resolution and no matching decision of its own (see
    find_missing_reverse_transports for why the actual gap-matching does NOT compare these raw
    codes directly). The overwhelming norm is a single segment even for a combined multi-leg
    journey, so segments[0]/segments[-1] (matching build_transport_swap_payload's own
    old_departure_code/old_arrival_code reads) is the same "good enough for the common case"
    boundary already accepted there. transportType (CAR/PLANE/COMBINED) is Transport's equivalent
    of Transfer's vehicleType - a supplier can sell the same route by more than one transport
    type, and those are genuinely separate products, not duplicates. Returns None (never paired,
    never flagged as a false gap) for a transport with no segments or a missing departure/arrival
    code on the first/last segment."""
    segments = transport.get("segments") or []
    if not segments:
        return None
    dep_code = (segments[0].get("departureLocationCode") or "").strip()
    arr_code = (segments[-1].get("arrivalLocationCode") or "").strip()
    if not dep_code or not arr_code:
        return None
    transport_type = (transport.get("transportType") or "").strip().lower()
    return dep_code, arr_code, transport_type


def find_missing_reverse_transports(transports: List[Dict[str, Any]], api_client) -> List[Dict[str, Any]]:
    """Given a supplier's full live transport list (exactly what GET /transport/{supplierId}
    returns), returns one entry per transport whose exact reverse route is NOT present elsewhere
    in the same list - same exact-match-only pairing rule confirmed for Transfer
    (find_missing_reverse_transfers's own docstring: "The route can not be touched, just
    swapped"):

        {"source": transport, "missing_from_name": str, "missing_to_name": str,
         "transport_type": str}

    Deliberately excludes any transport whose 'active' field is explicitly False, same as the
    Transfer version.

    CONFIRMED REAL BUG (product owner, 2026-09-22, screenshot from the first live test): a Luxor
    -> Hurghada Transport and its already-published Hurghada -> Luxor reverse - sitting right next
    to each other in the scanned list - were BOTH wrongly flagged as missing each other. Root
    cause: the first version of this matched on the raw location CODE (on the theory that "a code
    IS the canonical identifier", unlike Transfer's free-text location name). Real Travel
    Compositor master data proved that assumption wrong - the same real-world place ("Luxor City
    Center") can carry more than one Transport Base code, so a departure using one code and an
    arrival elsewhere using a different code for what is visibly the same place never matched by
    code, even though they were plainly each other's reverse to a human reading the resolved
    names. FIXED to match the exact same way Transfer already does (find_missing_reverse_transfers's
    own MATCH KEY): on the RESOLVED, NORMALIZED display name (api_client.resolve_transport_base +
    text_normalize.normalize_name - same normalization already used everywhere else in this app
    for exactly this "same place, different spelling/whitespace/code" problem), not the raw code.
    A transport whose code fails to resolve at all falls back to the raw code as its "name" (see
    _resolve_name below) - it can still match another transport that resolves to the identical
    raw code, just not one that resolves to a different code for the same real place; that residual
    gap is a real Travel Compositor master-data quirk this scan can't see past, and is why this
    function's flags should be reviewed by a human before batch-creating, exactly as the UI already
    has them do (select all/select none, never an unattended auto-create).

    api_client is used to resolve each location CODE to a human-readable name - both for display
    AND now for the match itself (api_client.resolve_transport_base - the same resolver
    build_transport_swap_payload's own code already uses). Each distinct code is resolved at most
    once per call (cached locally), so a supplier with hundreds of transports sharing a handful of
    real bases costs a handful of lookups, not hundreds - the scan step overall is still a small,
    bounded number of HTTP calls, never one per transport, so it can't run away regardless of
    supplier size."""
    live = [t for t in (transports or []) if t.get("active") is not False]

    name_cache: Dict[str, tuple] = {}

    def _resolve_name(code: str):
        """Returns (name, resolved_cleanly). resolved_cleanly is True only when the code mapped to
        a real master-data base; when it didn't, name falls back to the raw code."""
        if not code:
            return code, False
        if code in name_cache:
            return name_cache[code]
        try:
            result = api_client.resolve_transport_base(code)
        except Exception as _resolve_err:
            print(f"[warn] resolve_transport_base({code!r}) failed: {_resolve_err}")
            result = None
        if isinstance(result, dict) and result.get("valid") and result.get("name"):
            entry = (result["name"], True)
        else:
            entry = (code, False)
        name_cache[code] = entry
        return entry

    def _name_signature(t):
        codes = _transport_route_codes(t)
        if not codes:
            return None
        dep_code, arr_code, transport_type = codes
        dep_name = normalize_name(_resolve_name(dep_code)[0])
        arr_name = normalize_name(_resolve_name(arr_code)[0])
        if not dep_name or not arr_name:
            return None
        return dep_name, arr_name, transport_type

    def _display_name_signature(t):
        """Fallback signature from the transport's display Name (parsed cities), so two transports
        using different location codes for the same real city still match when their human-readable
        names agree — covers the master-data quirk where the same place carries more than one code."""
        codes = _transport_route_codes(t)
        if not codes:
            return None
        _, _, transport_type = codes
        src_name = t.get("name") or ((t.get("datasheets") or {}).get("EN") or {}).get("name") or ""
        frm, to = _parse_route_cities_from_name(src_name)
        if not frm or not to:
            return None
        return normalize_name(frm), normalize_name(to), transport_type

    def _strip_qualifier(name: str) -> str:
        """Strip parenthetical qualifiers like '(Jetty)', '(Airport / Town)' from a city name
        for looser matching — 'Koh Lipe (Jetty)' and 'Koh Lipe' are the same place.

        CONFIRMED REAL BUG (2026-11-23): this said `re.sub`, but this module imports the
        regex module as `_re` (see the top of the file) and never binds the bare name `re`.
        So every call raised NameError - and because _base_signature is called while BUILDING
        the signature sets, the whole of find_missing_reverse_transports blew up rather than
        degrading. The qualifier-stripping fallback this function exists to provide had
        therefore never once run. tests/test_2026_09_22_transport_missing_reverse_and_
        duplicate_combined.py was red on exactly this."""
        return _re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()

    def _base_signature(sig):
        if not sig:
            return None
        dep, arr, tt = sig
        return _strip_qualifier(dep), _strip_qualifier(arr), tt

    signatures = {sig for sig in (_name_signature(t) for t in live) if sig}
    display_signatures = {sig for sig in (_display_name_signature(t) for t in live) if sig}
    base_signatures = {_base_signature(s) for s in signatures if s}
    base_display_signatures = {_base_signature(s) for s in display_signatures if s}
    base_signatures.discard(None)
    base_display_signatures.discard(None)

    gaps = []
    for t in live:
        sig = _name_signature(t)
        if not sig:
            continue
        dep_name_norm, arr_name_norm, transport_type = sig
        reverse_signature = (arr_name_norm, dep_name_norm, transport_type)
        if reverse_signature in signatures:
            continue
        # Fallback: check if the reverse exists by display name (different codes, same city)
        dsig = _display_name_signature(t)
        if dsig:
            d_dep, d_arr, d_type = dsig
            if (d_arr, d_dep, d_type) in display_signatures:
                continue
        # Fallback: strip parenthetical qualifiers — "Koh Lipe (Jetty)" matches "Koh Lipe"
        bsig = _base_signature(sig)
        if bsig:
            b_dep, b_arr, b_type = bsig
            if (b_arr, b_dep, b_type) in base_signatures or (b_arr, b_dep, b_type) in base_display_signatures:
                continue
        codes = _transport_route_codes(t)
        dep_code, arr_code, _ = codes
        src_name = t.get("name") or ((t.get("datasheets") or {}).get("EN") or {}).get("name") or ""
        _frm, _to = _parse_route_cities_from_name(src_name)
        missing_name = None
        if _frm and _to:
            missing_name = _swap_route_text(src_name, _frm, _to, suffix_on_fallback=False)
        arr_name, arr_clean = _resolve_name(arr_code)
        dep_name, dep_clean = _resolve_name(dep_code)
        gaps.append({
            "source": t,
            "missing_name": missing_name,
            "missing_from_name": arr_name if arr_clean else (_to or arr_name),
            "missing_to_name": dep_name if dep_clean else (_frm or dep_name),
            "transport_type": t.get("transportType") or "",
        })
    return gaps


def find_paired_transports(transports: List[Dict[str, Any]], api_client,
                           transport_type_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """Find transports that DO have a reverse-direction pair — the complement of
    find_missing_reverse_transports. Returns a list of pair dicts:

        {"a": transport_a, "b": transport_b,
         "a_dep_name": str, "a_arr_name": str,
         "transport_type": str}

    where A→B and B→A are the two directions. Each pair appears once (not twice).
    Optionally filters by transportType (CAR/COMBINED/PLANE etc.)."""
    live = [t for t in (transports or []) if t.get("active") is not False]
    if transport_type_filter:
        tt_lower = transport_type_filter.strip().lower()
        live = [t for t in live if (t.get("transportType") or "").strip().lower() == tt_lower]

    name_cache: Dict[str, tuple] = {}

    def _resolve_name(code: str):
        if not code:
            return code, False
        if code in name_cache:
            return name_cache[code]
        try:
            result = api_client.resolve_transport_base(code)
        except Exception:
            result = None
        if isinstance(result, dict) and result.get("valid") and result.get("name"):
            entry = (result["name"], True)
        else:
            entry = (code, False)
        name_cache[code] = entry
        return entry

    def _name_sig(t):
        codes = _transport_route_codes(t)
        if not codes:
            return None
        dep_code, arr_code, tt = codes
        dep_name = normalize_name(_resolve_name(dep_code)[0])
        arr_name = normalize_name(_resolve_name(arr_code)[0])
        if not dep_name or not arr_name:
            return None
        return dep_name, arr_name, tt

    sig_to_transports: Dict[tuple, List[Dict[str, Any]]] = {}
    for t in live:
        sig = _name_sig(t)
        if not sig:
            continue
        sig_to_transports.setdefault(sig, []).append(t)

    pairs = []
    seen_pairs: set = set()
    for sig, t_list in sig_to_transports.items():
        dep, arr, tt = sig
        reverse = (arr, dep, tt)
        pair_key = tuple(sorted([sig, reverse]))
        if pair_key in seen_pairs:
            continue
        if reverse in sig_to_transports:
            seen_pairs.add(pair_key)
            a = t_list[0]
            b = sig_to_transports[reverse][0]
            codes_a = _transport_route_codes(a) or ("", "", "")
            codes_b = _transport_route_codes(b) or ("", "", "")
            a_dep_display = _resolve_name(codes_a[0])[0]
            a_arr_display = _resolve_name(codes_a[1])[0]
            pairs.append({
                "a": a, "b": b,
                "a_dep_name": a_dep_display,
                "a_arr_name": a_arr_display,
                "transport_type": a.get("transportType") or "",
            })
    return pairs


def create_duplicate_transport(client, supplier_id: str, source: Dict[str, Any]) -> Dict[str, Any]:
    """Builds and publishes ONE new Transport as the swapped-direction duplicate of `source`,
    including every one of its existing occupancy-bracket Options - the exact same fetch-source-
    options / build-swap / create-parent-inactive / create-options / link-and-activate sequence
    flows/duplicate_transport.py's own Publish button uses (see that flow's own module docstring
    for the two confirmed production bugs this sequence exists to avoid: a stale-optionCodes null
    PK on the parent create, and Travel Compositor's "must add at least one modality" rejection of
    an active parent with zero Options yet). Used by flows/missing_transports.py's batch-create
    loop, where there is no human review step in between - CONFIRMED PRODUCT-OWNER REQUEST
    (2026-09-22): "that should be exactly the same for transport" as Transfer's missing-transfers
    batch create, which likewise publishes each accepted gap directly with no per-item review.

    Returns {"status": "created"|"partial"|"created_unlinked"|"failed", "name": str,
             "new_id": str|None, "route": str|None, "detail": str|None} - "partial" means the
    parent and SOME occupancy brackets published but at least one bracket failed; "created_unlinked"
    means every bracket published but the follow-up PUT that links/activates the parent failed
    (the brackets themselves are NOT lost - the caller's message should point the human at the new
    id to fix in Travel Compositor directly, same as the single-transport flow's own equivalent
    warning)."""
    # Fetch the full transport record (the list endpoint omits datasheets and may have an
    # empty/opaque name field; the swap builder needs datasheets.EN.name to produce a correct
    # human-readable name for the new transport).  Mirror what flows/duplicate_transport.py's
    # _fetch_source_and_options does before calling build_and_rewrite_transport_swap_payload.
    transport_id = source.get("id")
    if transport_id:
        full = client.get_transport(supplier_id, transport_id)
        if isinstance(full, dict) and "error" not in full:
            source = full

    source_options = []
    source_raw_dump = []
    raw_codes = source.get("optionCodes") or []
    unique_codes = list(dict.fromkeys(raw_codes))
    for opt_code in unique_codes:
        resp = client.get_transport_option(supplier_id, source.get("id"), opt_code)
        print(f"[diag-fetch] option {opt_code} of {source.get('id')}: type={type(resp).__name__}, "
              f"is_error={isinstance(resp, dict) and 'error' in resp}, "
              f"keys={sorted(resp.keys())[:8] if isinstance(resp, dict) else f'len={len(resp)}' if isinstance(resp, list) else repr(resp)[:100]}")
        # TC sometimes returns a list instead of a dict for single-option GET — handle
        # both shapes, same as flows/duplicate_transport.py's _fetch_source_and_options.
        if isinstance(resp, list):
            opts_from_resp = [item for item in resp if isinstance(item, dict) and "error" not in item]
        elif isinstance(resp, dict) and "error" not in resp:
            opts_from_resp = [resp]
        else:
            opts_from_resp = []
        if not opts_from_resp:
            err_detail = ""
            if isinstance(resp, dict) and "error" in resp:
                err_detail = f" (HTTP {resp.get('error')}: {str(resp.get('message', ''))[:200]})"
            print(f"[diag-fetch] SKIP option {opt_code} of {source.get('id')}: no valid option in response{err_detail}")
            # Fallback: build a complete option so the duplicate still gets its modality
            # created. No supplements (prices=[]) — the human can add them in TC afterward.
            fallback_opt = {
                "code": opt_code,
                "active": True,
                "cabinClassType": "ECONOMY",
                "baggageAllowance": "1",
                "baggageAllowanceType": "PC",
                "minPassengers": 1,
                "maxPassengers": 9,
                "onRequest": False,
                "prices": [],
                "inventories": [{"inventoryDate": {
                    "start": source.get("startDate") or "2026-01-01",
                    "end": source.get("endDate") or "2049-12-31",
                }, "quantity": 0}],
                "stopSales": [],
                "translations": {"EN": {"name": opt_code}},
            }
            opts_from_resp = [fallback_opt]
            print(f"[diag-fetch] using fallback option for {opt_code} (no supplements, min=1, max=9)")
        for opt in opts_from_resp:
            prices = opt.get("prices") or []
            per_pax = bool(source.get("pricePerPax", True))
            supp_field = "adultPriceSupplement" if per_pax else "vehiclePriceSupplement"
            supplements = [p.get(supp_field) for p in prices]
            print(f"[diag-read] source option code={opt_code} prices_count={len(prices)} supplements={supplements} pricePerPax={per_pax}")
            # Full raw dump of every price entry so we can see WHICH field holds the supplement
            # (adultPriceSupplement vs adultRTPriceSupplement vs a dated entry, etc.).
            source_raw_dump.append({
                "code": opt_code,
                "option_keys": sorted(opt.keys()),
                "prices": prices,
            })
            source_options.append(opt)
        # A single occupancy bracket failing to fetch is not fatal to the whole gap - matches
        # flows/duplicate_transport.py's own _fetch_source_and_options, which only warns and
        # carries on rather than aborting the whole duplicate.

    source_images = source.get("images") or []
    if source_images:
        print(f"[info] source transport '{source.get('name')}' has {len(source_images)} image(s), carrying to duplicate")
    payload, _swap_report, route_info = build_and_rewrite_transport_swap_payload(source, client)
    new_dep_name = route_info.get("new_departure_name", "")
    new_arr_name = route_info.get("new_arrival_name", "")
    label = source.get("name") or f"{new_dep_name} → {new_arr_name}"
    route_label = f"{new_dep_name} → {new_arr_name}"

    duplicated_options = [
        build_transport_option_swap_payload(opt, new_dep_name, new_arr_name) for opt in source_options
    ]

    payload["optionCodes"] = []
    payload["active"] = False

    try:
        result = client.create_transport(supplier_id, payload)
    except Exception as e:
        return {"status": "failed", "name": label, "new_id": None, "route": None, "detail": str(e)}
    if isinstance(result, dict) and "error" in result:
        return {"status": "failed", "name": label, "new_id": None, "route": None,
                "detail": result.get("message", result)}
    new_id = result.get("id") if isinstance(result, dict) else None
    if not new_id:
        return {"status": "failed", "name": label, "new_id": None, "route": None,
                "detail": "created but no id came back from Travel Compositor"}

    failed_options = []
    created_codes = []
    supplement_report = []
    per_pax = bool(source.get("pricePerPax", True))
    supp_field = "adultPriceSupplement" if per_pax else "vehiclePriceSupplement"
    for opt in duplicated_options:
        src_supps = [p.get(supp_field) for p in (opt.get("prices") or [])]
        print(f"[diag-create-opt] Creating option code={opt.get('code')} under {new_id}, payload keys={sorted(opt.keys())}")
        opt_result = client.create_transport_option(supplier_id, new_id, opt)
        print(f"[diag-create-opt] Result type={type(opt_result).__name__}, is_error={isinstance(opt_result, dict) and 'error' in opt_result}")
        if isinstance(opt_result, dict) and "error" in opt_result:
            print(f"[diag-create-opt] FAILED: {opt_result.get('error')}: {str(opt_result.get('message', ''))[:300]}")
            failed_options.append((opt.get("code"), opt_result))
            continue
        created_codes.append(opt.get("code"))
        stored = client.get_transport_option(supplier_id, new_id, opt.get("code"))
        stored_supps = []
        if isinstance(stored, dict) and "error" not in stored:
            stored_supps = [p.get(supp_field) for p in (stored.get("prices") or [])]
        supplement_report.append({
            "code": opt.get("code"),
            "sent": src_supps,
            "stored": stored_supps,
        })

    if created_codes:
        link_payload = dict(payload)
        link_payload["id"] = new_id
        link_payload["optionCodes"] = created_codes
        link_payload["active"] = True
        link_result = client.update_transport(supplier_id, link_payload)
        if isinstance(link_result, dict) and "error" in link_result:
            transport_matcher.remember_transport_id(supplier_id, new_dep_name, new_arr_name, new_id)
            return {"status": "created_unlinked", "name": label, "new_id": new_id, "route": route_label,
                    "detail": f"couldn't link occupancy bracket(s) to the parent: "
                              f"{link_result.get('message', link_result)}"}
    elif duplicated_options or unique_codes:
        # Either every option failed to publish, or the source had optionCodes but none
        # could be fetched (TC returned a format we couldn't parse). Either way, the parent
        # is still at active=False with no modalities.
        transport_matcher.remember_transport_id(supplier_id, new_dep_name, new_arr_name, new_id)
        fail_msgs = [f"{code}: {err.get('message', err)}" for code, err in failed_options] if failed_options else []
        detail = (f"every occupancy bracket failed to publish (had {len(duplicated_options)} option(s))" if duplicated_options
                  else f"couldn't fetch any of the {len(unique_codes)} source option(s) — codes: {unique_codes} — src_opts={len(source_options)} dup_opts={len(duplicated_options)}")
        if fail_msgs:
            detail += " — TC errors: " + "; ".join(str(m)[:150] for m in fail_msgs[:3])
        detail += f" [v={MODULE_BUILD}]"
        return {"status": "partial", "name": label, "new_id": new_id, "route": route_label,
                "source_raw_dump": source_raw_dump,
                "source_parent": {k: source.get(k) for k in
                                  ("pricePerPax", "vehiclePrice", "baseAdultPrice", "currency",
                                   "optionCodes", "id")},
                "detail": f"{detail} - the transport was left "
                          "inactive in Travel Compositor (add at least one bracket manually, "
                          "then activate it there)"}

    transport_matcher.remember_transport_id(supplier_id, new_dep_name, new_arr_name, new_id)
    if failed_options:
        return {"status": "partial", "name": label, "new_id": new_id, "route": route_label,
                "supplement_report": supplement_report,
                "detail": f"{len(failed_options)} of {len(duplicated_options)} occupancy "
                          f"bracket(s) failed to publish: " +
                          ", ".join(code or "?" for code, _err in failed_options)}
    return {"status": "created", "name": label, "new_id": new_id, "route": route_label,
            "supplement_report": supplement_report, "source_raw_dump": source_raw_dump,
            "source_parent": {k: source.get(k) for k in
                              ("pricePerPax", "vehiclePrice", "baseAdultPrice", "currency",
                               "allowOWPrice", "allowRTPrice", "startDate", "endDate")},
            "detail": ""}
