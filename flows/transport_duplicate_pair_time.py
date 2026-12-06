"""
Duplicate Transport Pair with New Time — select existing A→B / B→A pairs and create
copies at one or more new departure times.

PRODUCT-OWNER REQUEST (2026-12-02): "find the combinations, say Bangkok to Pattaya and
Pattaya to Bangkok... then the human can set a new starting time... the duration will be
just copied from the original source, and the arrival time will be calculated from the
source."

CLARIFICATION (same day): human must be able to select MULTIPLE pairs (Select all / Clear
all / individual checkboxes — same pattern as missing_transports.py), add the same new
time(s) to all selected pairs, and batch-create everything at once.

Flow:
  1. Supplier picker (shared from transport_duplicate_and_create.py)
  2. Transport type selector (CAR/COMBINED/etc.)
  3. Scan and display matched pairs with checkboxes + Select all / Clear all
  4. Human adds one or more departure times
  5. Preview: for each selected pair x each time, show both directions with calculated arrivals
  6. Publish: batch-create all transports using the existing two-phase create pattern
"""
import copy
import streamlit as st
from typing import Any, Dict, List, Optional, Tuple

import transfer_gap_finder
from ui_components import _html_to_plain_for_editing

TOOL_VERSION = "2026-12-02-deploy"

_PAGE_SIZE = 25
_RESET_KEYS = ("dptime_pairs", "dptime_supplier_id", "dptime_added_times",
               "dptime_pair_times", "dptime_result", "dptime_page", "dptime_tt_filter")


def _parse_time(text: str) -> Optional[str]:
    """Parse a time string into HH:MM:SS format. Accepts HH:MM, HH:MM:SS, H:MM."""
    text = text.strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) < 2:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1])
        s = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        return None
    return f"{h:02d}:{m:02d}:{s:02d}"


def _time_to_minutes(hms: str) -> int:
    parts = hms.split(":")
    return int(parts[0]) * 60 + int(parts[1])


def _minutes_to_hms(total_minutes: int) -> Tuple[str, int]:
    plus_days = 0
    while total_minutes < 0:
        total_minutes += 1440
        plus_days -= 1
    plus_days += total_minutes // 1440
    total_minutes = total_minutes % 1440
    h = total_minutes // 60
    m = total_minutes % 60
    return f"{h:02d}:{m:02d}:00", plus_days


def _calc_arrival(new_dep_hms: str, orig_dep_hms: str, orig_arr_hms: str,
                  orig_plus_days: int) -> Tuple[str, int]:
    orig_dep_min = _time_to_minutes(orig_dep_hms)
    orig_arr_min = _time_to_minutes(orig_arr_hms) + orig_plus_days * 1440
    duration_min = orig_arr_min - orig_dep_min
    new_dep_min = _time_to_minutes(new_dep_hms)
    new_arr_total = new_dep_min + duration_min
    return _minutes_to_hms(new_arr_total)


def _get_segment_times(transport: Dict[str, Any]) -> Dict[str, Any]:
    segments = transport.get("segments") or []
    if not segments:
        return {"departureTime": "00:00:00", "arrivalTime": "00:00:00", "plusDays": 0,
                "durationTime": None}
    seg = segments[0]
    return {
        "departureTime": seg.get("departureTime") or "00:00:00",
        "arrivalTime": seg.get("arrivalTime") or "00:00:00",
        "plusDays": seg.get("plusDays") or 0,
        "durationTime": seg.get("durationTime"),
    }


def _sanitize_transport_payload(payload: Dict[str, Any]) -> None:
    """Apply TC field sanitization rules in-place."""
    if not payload.get("airlineCode"):
        payload["airlineCode"] = ""
    if "companyName" not in payload or payload.get("companyName") is None:
        payload["companyName"] = ""
    min_child = payload.get("minChildAge")
    max_child = payload.get("maxChildAge")
    min_infant = payload.get("minInfantAge")
    max_infant = payload.get("maxInfantAge")
    if not isinstance(min_child, int) or min_child < 2:
        payload["minChildAge"] = 2
    if not isinstance(max_child, int) or max_child <= payload.get("minChildAge", 2):
        payload["maxChildAge"] = 11
    if not isinstance(min_infant, int) or min_infant < 0:
        payload["minInfantAge"] = 0
    if not isinstance(max_infant, int) or max_infant < payload.get("minInfantAge", 0):
        payload["maxInfantAge"] = 2


def _option_name(opt: Dict[str, Any], fallback: str = "") -> str:
    """Extract the first non-empty name from an option's translations dict."""
    for lang_data in (opt.get("translations") or {}).values():
        name = (lang_data.get("name") or "").strip()
        if name:
            return name
    return fallback


def _fix_duplicate_codes_via_delete_cycle(client, supplier_id: str, transport_id: str,
                                          raw_codes: List[str]) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """Fix duplicate option codes by cycling through: GET → save data → DELETE → repeat.
    Returns (list_of_recreated_options, log_text) or (None, log_text) on failure."""
    import json as _json
    log_lines: List[str] = []

    unique_codes = list(dict.fromkeys(raw_codes))

    # Clean up any RENAME_TEST options left over from previous diagnostic runs
    for code in list(unique_codes):
        if code.startswith("RENAME_TEST_"):
            del_resp = client.delete_transport_option(supplier_id, transport_id, code)
            log_lines.append(f"Cleanup RENAME_TEST '{code}': {str(del_resp)[:200]}")
    # Re-fetch parent after cleanup
    parent_check = client.get_transport(supplier_id, transport_id)
    if isinstance(parent_check, dict) and "error" not in parent_check:
        raw_codes = parent_check.get("optionCodes") or []
        unique_codes = list(dict.fromkeys(raw_codes))
    log_lines.append(f"After cleanup: {len(raw_codes)} codes, {len(unique_codes)} unique")

    # Find the duplicate code (there might be only non-duplicates left after cleanup)
    dup_code = None
    for c in unique_codes:
        if raw_codes.count(c) > 1:
            dup_code = c
            break
    if dup_code is None:
        log_lines.append("No duplicates found after cleanup — codes are already unique")
        return ([], "\n".join(log_lines))

    dup_count = raw_codes.count(dup_code)
    log_lines.append(f"Duplicate code: '{dup_code}' x{dup_count}")

    # Phase 1: Cycle through — GET, save, DELETE for each duplicate
    captured_options: List[Dict[str, Any]] = []
    for i in range(dup_count):
        resp = client.get_transport_option(supplier_id, transport_id, dup_code)
        if isinstance(resp, dict) and "error" not in resp:
            name = _option_name(resp, "?")
            log_lines.append(f"  GET #{i+1}: '{name}' minPax={resp.get('minPassengers')} "
                           f"maxPax={resp.get('maxPassengers')} prices={len(resp.get('prices') or [])}")
            captured_options.append(copy.deepcopy(resp))
            # DELETE this option so the next GET returns a different one
            del_result = client.delete_transport_option(supplier_id, transport_id, dup_code)
            del_ok = not (isinstance(del_result, dict) and "error" in del_result)
            log_lines.append(f"  DELETE #{i+1}: {'ok' if del_ok else 'FAILED'} — {str(del_result)[:200]}")
            if not del_ok:
                log_lines.append("  Restoring previously deleted options...")
                for saved in captured_options[:-1]:
                    client.create_transport_option(supplier_id, transport_id, saved)
                return (None, "\n".join(log_lines))
        else:
            log_lines.append(f"  GET #{i+1}: FAILED — {str(resp)[:200]}")
            break

    log_lines.append(f"Captured {len(captured_options)} options total")
    if not captured_options:
        return (None, "\n".join(log_lines))

    # Phase 2: Recreate all options with unique codes (name as code)
    used_codes: set = set()
    recreated: List[Dict[str, Any]] = []
    for idx, opt in enumerate(captured_options):
        name = _option_name(opt, f"OPT{idx + 1}")
        base = name[:50].strip()
        new_code = base
        suffix = 1
        while new_code in used_codes:
            new_code = f"{base}_{suffix}"
            suffix += 1
        used_codes.add(new_code)

        opt_payload = copy.deepcopy(opt)
        opt_payload["code"] = new_code
        result = client.create_transport_option(supplier_id, transport_id, opt_payload)
        post_ok = isinstance(result, dict) and "error" not in result
        log_lines.append(f"  POST '{new_code}': {'ok' if post_ok else 'FAILED'} — {str(result)[:200]}")
        if post_ok:
            recreated.append(result)
        else:
            log_lines.append("  Restoring all original options...")
            for saved in captured_options:
                client.create_transport_option(supplier_id, transport_id, saved)
            return (None, "\n".join(log_lines))

    # Phase 3: Collect final optionCodes
    new_option_codes = [r.get("code") for r in recreated]
    for code in raw_codes:
        if code != dup_code and code not in new_option_codes:
            new_option_codes.append(code)
    log_lines.append(f"New optionCodes: {new_option_codes}")

    # Phase 4: Update parent's optionCodes
    parent = client.get_transport(supplier_id, transport_id)
    if isinstance(parent, dict) and "error" not in parent:
        parent_payload = copy.deepcopy(parent)
        parent_payload["optionCodes"] = new_option_codes
        _sanitize_transport_payload(parent_payload)
        put_result = client.update_transport(supplier_id, parent_payload)
        put_ok = isinstance(put_result, dict) and "error" not in put_result
        log_lines.append(f"PUT parent: {'ok' if put_ok else 'FAILED'} — {str(put_result)[:200]}")

    return (recreated, "\n".join(log_lines))


def _fix_duplicate_option_codes(client, supplier_id: str, transport_id: str,
                                raw_codes: List[str]) -> Optional[List[str]]:
    """When a source transport has multiple options sharing the same code, rename each
    one's code to its own name (the user confirmed this is acceptable). Strategy:
      1. GET by the duplicate code — TC returns one option (the first remaining one).
      2. PUT that option with code = its name (unique-ified with an index suffix).
      3. After renaming, the next GET of the same code returns a different option.
      4. Repeat until all duplicates are renamed.
      5. PUT the parent to update its optionCodes list.
    Returns the new ordered list of codes, or None if any step fails.
    NOTE: option PUT is used only to change the code field — prices[] is included in
    the payload exactly as fetched so TC preserves them."""
    unique_codes = list(dict.fromkeys(raw_codes))
    new_codes: List[str] = []
    used_codes: set = set()

    for idx, old_code in enumerate(raw_codes):
        resp = client.get_transport_option(supplier_id, transport_id, old_code)
        if isinstance(resp, list) and resp:
            opt = resp[0]
        elif isinstance(resp, dict) and "error" not in resp:
            opt = resp
        else:
            return None

        # Build new code from option name; fall back to index-based if name is empty.
        base = _option_name(opt, f"OPT{idx + 1}")
        # Sanitize: TC codes must not be too long; strip unsafe chars
        base = base[:40].strip()
        new_code = base
        # Ensure uniqueness in case names are also duplicated
        suffix = 1
        while new_code in used_codes:
            new_code = f"{base}_{suffix}"
            suffix += 1
        used_codes.add(new_code)

        opt_payload = copy.deepcopy(opt)
        opt_payload["code"] = new_code
        result = client.update_transport_option(supplier_id, transport_id, opt_payload)
        if isinstance(result, dict) and "error" in result:
            return None
        new_codes.append(new_code)

    # Update parent's optionCodes list so it references the new codes.
    parent = client.get_transport(supplier_id, transport_id)
    if isinstance(parent, dict) and "error" not in parent:
        parent_payload = copy.deepcopy(parent)
        parent_payload["optionCodes"] = new_codes
        client.update_transport(supplier_id, parent_payload)

    return new_codes


def _publish_time_shifted_transport(client, supplier_id: str, source: Dict[str, Any],
                                     new_dep_hms: str, label: str) -> Dict[str, Any]:
    """Create a time-shifted duplicate using the 3-step approach:
    1. POST parent (inactive, no options)
    2. POST each option (exact copy from source — prices included)
    3. PUT parent (link options, set new times, activate)

    TC persists prices[] (including adultPriceSupplement) from the POST body for both
    per-pax and per-vehicle transports. POST-only is sufficient — a follow-up PUT to
    the same option URL resets prices to 0 and must NOT be used."""
    transport_id = source.get("id")
    if transport_id:
        full = client.get_transport(supplier_id, transport_id)
        if isinstance(full, dict) and "error" not in full:
            source = full

    # Fetch all source options with their prices.
    raw_codes = source.get("optionCodes") or []
    unique_codes = list(dict.fromkeys(raw_codes))

    # When source options share the same code, fix them: cycle through each one
    # (GET → save data → DELETE), then recreate all with unique codes (name as code).
    if len(unique_codes) < len(raw_codes):
        fixed, fix_log = _fix_duplicate_codes_via_delete_cycle(
            client, supplier_id, transport_id, raw_codes)
        if fixed is None:
            dup_codes = [c for c in unique_codes if raw_codes.count(c) > 1]
            return {
                "status": "failed",
                "label": label,
                "detail": (
                    f"⛔ Auto-fix failed for {transport_id} — could not rename "
                    f"duplicate codes ({', '.join(dup_codes)}).\n\n"
                    f"Log:\n```\n{fix_log}\n```"
                ),
            }
        # Re-fetch parent with updated codes
        full2 = client.get_transport(supplier_id, transport_id)
        if isinstance(full2, dict) and "error" not in full2:
            source = full2
        raw_codes = source.get("optionCodes") or []
        unique_codes = list(dict.fromkeys(raw_codes))

    source_options = []
    for opt_code in unique_codes:
        resp = client.get_transport_option(supplier_id, source.get("id"), opt_code)
        if isinstance(resp, list):
            # TC returned all options sharing this code as an array — use them all
            for item in resp:
                if isinstance(item, dict) and "error" not in item:
                    source_options.append(copy.deepcopy(item))
        elif isinstance(resp, dict) and "error" not in resp:
            source_options.append(copy.deepcopy(resp))

    # --- Step 1: POST parent as exact duplicate (original times, inactive) ---
    create_payload = copy.deepcopy(source)
    create_payload.pop("id", None)
    create_payload["optionCodes"] = []
    create_payload["active"] = False
    _sanitize_transport_payload(create_payload)

    try:
        result = client.create_transport(supplier_id, create_payload)
    except Exception as e:
        return {"status": "failed", "label": label, "new_id": None, "detail": str(e)}
    if isinstance(result, dict) and "error" in result:
        return {"status": "failed", "label": label, "new_id": None,
                "detail": result.get("message", str(result))}
    new_id = result.get("id") if isinstance(result, dict) else None
    if not new_id:
        return {"status": "failed", "label": label, "new_id": None,
                "detail": "created but no id returned"}

    # --- Step 2: POST each option (creates shell) ---
    # CRITICAL (confirmed 2026-12-03): the option 'code' MUST be regenerated to be unique.
    # The source transport is still live with its own option codes, and a pair+time batch
    # creates several new transports that all deepcopy the SAME source codes. POSTing an
    # option whose code already exists (on the source, or on a sibling just created in this
    # batch) makes TC link/upsert against that existing option instead of creating a fresh
    # priced one — so the supplement/prices come through as 0. The missing-reverse flow never
    # hit this because build_transport_option_swap_payload regenerates the code every time.
    # The code is purely cosmetic (matching never relies on it — see
    # transport_matcher.match_bracket_to_existing_option), so a unique suffix is always safe.
    id_tail = "".join(ch for ch in str(new_id) if ch.isdigit())[-6:] or "0"
    created_codes = []
    failed_options = []
    for idx, opt in enumerate(source_options):
        opt_payload = copy.deepcopy(opt)
        opt_payload["active"] = True
        orig_code = opt.get("code") or "OPT"
        # Always index-based: source options can share the same code string (e.g. all named
        # "Vehicle only. No Guide included."), which would produce identical new_codes and
        # cause TC to reject every POST after the first with "already exists".
        new_code = f"OPT{idx + 1}X{id_tail}"
        opt_payload["code"] = new_code
        try:
            opt_result = client.create_transport_option(supplier_id, new_id, opt_payload)
        except Exception as e:
            failed_options.append(f"{orig_code}: POST {e}")
            continue
        if isinstance(opt_result, dict) and "error" in opt_result:
            failed_options.append(f"{orig_code}: POST {opt_result.get('message', opt_result)}")
            continue
        created_codes.append(new_code)

    # --- Step 3: PUT parent with new times + link options + activate ---
    update_payload = copy.deepcopy(source)
    update_payload["id"] = new_id
    update_payload["optionCodes"] = created_codes
    update_payload["active"] = True
    _sanitize_transport_payload(update_payload)

    segments = update_payload.get("segments") or []
    for seg in segments:
        orig_dep = seg.get("departureTime") or "00:00:00"
        orig_arr = seg.get("arrivalTime") or "00:00:00"
        orig_plus = seg.get("plusDays") or 0
        new_arr, new_plus = _calc_arrival(new_dep_hms, orig_dep, orig_arr, orig_plus)
        seg["departureTime"] = new_dep_hms
        seg["arrivalTime"] = new_arr
        seg["plusDays"] = new_plus
    update_payload["segments"] = segments

    detail_parts = []
    if failed_options:
        detail_parts.append(f"Option errors: {'; '.join(failed_options)}")

    try:
        link_result = client.update_transport(supplier_id, update_payload)
        if isinstance(link_result, dict) and "error" in link_result:
            detail_parts.append(f"Time update error: {link_result.get('message', link_result)}")
    except Exception as e:
        detail_parts.append(f"Time update error: {e}")

    status = "created"
    if failed_options and created_codes:
        status = "partial"
    elif failed_options and not created_codes:
        status = "failed"

    return {"status": status, "label": label, "new_id": new_id,
            "detail": "; ".join(detail_parts) if detail_parts else f"{len(created_codes)} options created"}


def _render_duplicate_pair_time_body(client, supplier_id):
    """Everything after the supplier is known."""
    if st.session_state.get("dptime_supplier_id") != supplier_id:
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.session_state.dptime_supplier_id = supplier_id

    if st.session_state.get("dptime_pairs") is not None:
        _render_pair_selection_and_times(client, supplier_id)
        return

    _render_scan(client, supplier_id)


def _render_scan(client, supplier_id):
    tt_options = ["All", "CAR", "BOAT", "COMBINED", "VAN"]
    tt_choice = st.selectbox("Transport type", tt_options, key="dptime_tt_select")
    tt_filter = None if tt_choice == "All" else tt_choice

    if st.button("Scan for matched pairs", type="primary", key="dptime_scan"):
        with st.spinner(f"Reading transports for {supplier_id}..."):
            result = client.get_transports(supplier_id)
        if isinstance(result, dict) and "error" in result:
            st.error(f"Couldn't read transports: {result.get('message', result)}")
            return
        existing = result.get("transport", []) if isinstance(result, dict) else (result or [])
        with st.spinner("Finding matched pairs..."):
            pairs = transfer_gap_finder.find_paired_transports(existing, client, tt_filter)
        with st.spinner("Loading descriptions..."):
            for p in pairs:
                for key in ("a", "b"):
                    tid = p[key].get("id")
                    if tid:
                        full = client.get_transport(supplier_id, tid)
                        if isinstance(full, dict) and "error" not in full:
                            desc = ((full.get("datasheets") or {}).get("EN") or {}).get("description", "")
                            p[key]["_description"] = desc
                            name = full.get("name")
                            if name:
                                p[key]["name"] = name
        st.session_state.dptime_pairs = [
            dict(p, accepted=False, index=i, widget_token=f"p{i}")
            for i, p in enumerate(pairs)
        ]
        st.session_state.dptime_tt_filter = tt_filter
        st.session_state.dptime_page = 0
        st.session_state.pop("dptime_added_times", None)
        st.session_state.pop("dptime_result", None)
        st.rerun()


def _render_pair_selection_and_times(client, supplier_id):
    pairs = st.session_state.dptime_pairs
    if not pairs:
        st.success("No matched pairs found for this supplier/type combination.")
        if st.button("Scan again", key="dptime_rescan"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
        return

    tt_filter = st.session_state.get("dptime_tt_filter")
    filter_label = f" ({tt_filter})" if tt_filter else ""
    st.info(f"Found **{len(pairs)}** matched pair(s){filter_label} for {supplier_id}. "
            "Select the pairs to duplicate, add new departure time(s), then publish.")

    # --- Select all / Clear all ---
    acol1, acol2 = st.columns([1, 4])
    with acol1:
        if st.button("Select all", key="dptime_select_all", use_container_width=True):
            for p in pairs:
                p["accepted"] = True
                st.session_state[f"dptime_ok_{p['index']}_{p['widget_token']}"] = True
            st.rerun()
    with acol2:
        if st.button("Clear all", key="dptime_clear_all"):
            for p in pairs:
                p["accepted"] = False
                st.session_state[f"dptime_ok_{p['index']}_{p['widget_token']}"] = False
            st.rerun()

    # --- Paginated pair list with checkboxes ---
    total_pages = max(1, (len(pairs) - 1) // _PAGE_SIZE + 1)
    page = min(st.session_state.get("dptime_page", 0), total_pages - 1)

    if total_pages > 1:
        pcol1, pcol2, pcol3 = st.columns([1, 3, 1])
        with pcol1:
            if st.button("Prev", key="dptime_prev", disabled=page <= 0):
                st.session_state.dptime_page = page - 1
                st.rerun()
        with pcol2:
            st.caption(f"Page {page + 1} of {total_pages} — {len(pairs)} pair(s) total")
        with pcol3:
            if st.button("Next", key="dptime_next", disabled=page >= total_pages - 1):
                st.session_state.dptime_page = page + 1
                st.rerun()

    start = page * _PAGE_SIZE
    for p in pairs[start:start + _PAGE_SIZE]:
        a = p["a"]
        b = p["b"]
        a_times = _get_segment_times(a)
        b_times = _get_segment_times(b)
        a_dep_t = a_times["departureTime"][:5]
        b_dep_t = b_times["departureTime"][:5]

        cols = st.columns([1, 6])
        with cols[0]:
            p["accepted"] = st.checkbox(
                "Yes", value=p["accepted"],
                key=f"dptime_ok_{p['index']}_{p['widget_token']}")
        with cols[1]:
            tt_bit = f" · {p['transport_type']}" if p.get("transport_type") else ""
            st.markdown(
                f"**{p['a_dep_name']} ↔ {p['a_arr_name']}**{tt_bit}\n\n"
                f"  A→B: {a.get('name', '?')} (dep {a_dep_t}) · "
                f"B→A: {b.get('name', '?')} (dep {b_dep_t})"
            )
            with st.expander("Show descriptions"):
                for label, transport in [("A→B", a), ("B→A", b)]:
                    desc_html = transport.get("_description") or ""
                    desc_plain = _html_to_plain_for_editing(desc_html).strip() if desc_html else ""
                    t_name = transport.get("name") or "(unnamed)"
                    if desc_plain:
                        st.markdown(f"**{label}: {t_name}**")
                        st.text(desc_plain)
                    else:
                        st.markdown(f"**{label}: {t_name}** — no description")

    # --- Per-pair time input ---
    accepted = [p for p in pairs if p["accepted"]]
    st.markdown("---")

    if not accepted:
        st.warning("Select at least one pair above to add departure times.")
    else:
        st.markdown("#### Set departure time(s)")
        st.caption("Add a time for ALL selected pairs at once, or set times per pair individually below. "
                   "Arrival is calculated automatically from the original duration.")

        # Per-pair times stored as dict: pair index -> list of HH:MM:SS strings
        pair_times = st.session_state.get("dptime_pair_times") or {}

        # --- Apply one time to ALL selected pairs ---
        st.markdown("**Set time for all selected pairs**")
        gcol1, gcol2 = st.columns([3, 1])
        with gcol1:
            global_t = st.text_input("HH:MM", placeholder="14:00",
                                     key="dptime_global_time", label_visibility="collapsed")
        with gcol2:
            if st.button("Add to all", key="dptime_global_add", disabled=not global_t.strip()):
                parsed = _parse_time(global_t.strip())
                if not parsed:
                    st.error(f"Invalid: {global_t} — use HH:MM")
                else:
                    for p in accepted:
                        pidx = str(p["index"])
                        t_list = pair_times.get(pidx) or []
                        if parsed not in t_list:
                            t_list.append(parsed)
                        pair_times[pidx] = t_list
                    st.session_state.dptime_pair_times = pair_times
                    st.rerun()

        st.markdown("**Or set per pair individually**")

        for p in accepted:
            pidx = str(p["index"])
            a = p["a"]
            b = p["b"]
            a_seg = _get_segment_times(a)
            b_seg = _get_segment_times(b)
            times_for_pair = pair_times.get(pidx) or []

            st.markdown(f"**{p['a_dep_name']} ↔ {p['a_arr_name']}** "
                        f"(current dep: {a_seg['departureTime'][:5]})")

            if times_for_pair:
                for i, t in enumerate(times_for_pair):
                    a_arr, a_plus = _calc_arrival(
                        t, a_seg["departureTime"], a_seg["arrivalTime"], a_seg["plusDays"])
                    b_arr, b_plus = _calc_arrival(
                        t, b_seg["departureTime"], b_seg["arrivalTime"], b_seg["plusDays"])
                    plus_a = f" (+{a_plus}d)" if a_plus else ""
                    plus_b = f" (+{b_plus}d)" if b_plus else ""
                    col1, col2 = st.columns([5, 1])
                    with col1:
                        st.write(f"dep **{t[:5]}** — A→B arr {a_arr[:5]}{plus_a}, "
                                 f"B→A arr {b_arr[:5]}{plus_b}")
                    with col2:
                        if st.button("Remove", key=f"dptime_rm_{pidx}_{i}"):
                            times_for_pair.pop(i)
                            pair_times[pidx] = times_for_pair
                            st.session_state.dptime_pair_times = pair_times
                            st.rerun()

            tcol1, tcol2 = st.columns([3, 1])
            with tcol1:
                new_t = st.text_input("HH:MM", placeholder="14:00",
                                      key=f"dptime_tinput_{pidx}", label_visibility="collapsed")
            with tcol2:
                if st.button("Add time", key=f"dptime_tadd_{pidx}", disabled=not new_t.strip()):
                    parsed = _parse_time(new_t.strip())
                    if not parsed:
                        st.error(f"Invalid: {new_t} — use HH:MM")
                    elif parsed in times_for_pair:
                        st.warning(f"{parsed[:5]} already added for this pair.")
                    else:
                        times_for_pair.append(parsed)
                        pair_times[pidx] = times_for_pair
                        st.session_state.dptime_pair_times = pair_times
                        st.rerun()

            st.markdown("")  # spacing between pairs

    # --- Summary and publish ---
    pair_times = st.session_state.get("dptime_pair_times") or {}
    total_new = 0
    publishable = []
    for p in accepted:
        pidx = str(p["index"])
        t_list = pair_times.get(pidx) or []
        if t_list:
            total_new += len(t_list) * 2
            publishable.append((p, t_list))

    can_publish = total_new > 0

    if publishable:
        st.markdown("---")
        st.markdown("#### Summary")
        st.info(f"Will create **{total_new}** new transport(s) across "
                f"{len(publishable)} pair(s)")

    st.markdown("---")
    if st.button(f"Publish — create {total_new} transport(s)", type="primary",
                 key="dptime_publish", disabled=not can_publish):
        bar = st.progress(0.0, text="Creating...")
        results = []
        step = 0

        for p, t_list in publishable:
            a = p["a"]
            b = p["b"]
            for new_dep in t_list:
                for source, direction_label in [
                    (a, f"{p['a_dep_name']}→{p['a_arr_name']}"),
                    (b, f"{p['a_arr_name']}→{p['a_dep_name']}")
                ]:
                    label = f"{direction_label} dep {new_dep[:5]}"
                    bar.progress(min(step / max(total_new, 1), 1.0),
                                 text=f"Creating {label}...")

                    outcome = _publish_time_shifted_transport(
                        client, supplier_id, source, new_dep, label)
                    results.append(outcome)
                    step += 1

        bar.progress(1.0, text="Done")
        bar.empty()
        st.session_state.dptime_result = results
        st.rerun()

    # --- Results ---
    result = st.session_state.get("dptime_result")
    if result:
        created = [r for r in result if r["status"] == "created"]
        partial = [r for r in result if r["status"] == "partial"]
        failed = [r for r in result if r["status"] == "failed"]
        if created:
            st.success(f"{len(created)} transport(s) created successfully:")
            for c in created:
                st.write(f"- {c['label']} → id: {c['new_id']} ({c['detail']})")
        if partial:
            st.warning(f"{len(partial)} transport(s) created with issues:")
            for p_item in partial:
                st.write(f"- {p_item['label']} → id: {p_item['new_id']}: {p_item['detail']}")
        if failed:
            st.error(f"{len(failed)} failed:")
            for f_item in failed:
                st.write(f"- {f_item['label']}: {f_item['detail']}")

        has_images = any(
            (p["a"].get("images") or []) or (p["b"].get("images") or [])
            for p in accepted
        ) if accepted else False
        if has_images:
            st.info(
                "Images not copied — TC's Transport endpoint ignores the `images` field on "
                "create/update (known TC limitation). Add images manually for the new transports."
            )

        if st.button("Start over", key="dptime_restart"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()

    if st.button("Scan again", key="dptime_rescan2"):
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.rerun()
