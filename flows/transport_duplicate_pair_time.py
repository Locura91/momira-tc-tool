"""
Duplicate Transport Pair with New Time — select an existing A→B / B→A pair and create
copies at one or more new departure times.

PRODUCT-OWNER REQUEST (2026-12-02): "find the combinations, say Bangkok to Pattaya and
Pattaya to Bangkok... then the human can set a new starting time... the duration will be
just copied from the original source, and the arrival time will be calculated from the
source."

Flow:
  1. Supplier picker (shared from transport_duplicate_and_create.py)
  2. Transport type selector (CAR/COMBINED/etc.)
  3. Scan and display matched pairs
  4. Human selects a pair
  5. Human enters one or more departure times
  6. Preview: for each time, show both directions with calculated arrival times
  7. Publish: create transports using the existing two-phase create pattern
"""
import copy
import datetime as _dt
import streamlit as st
from typing import Any, Dict, List, Optional, Tuple

import transfer_gap_finder
import transport_matcher
from app_helpers import show_publish_error

TOOL_VERSION = "2026-12-02-deploy"

_PAGE_SIZE = 25
_RESET_KEYS = ("dptime_pairs", "dptime_supplier_id", "dptime_selected_pair",
               "dptime_times", "dptime_added_times", "dptime_result", "dptime_page",
               "dptime_tt_filter")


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
    """Convert HH:MM:SS to total minutes since midnight."""
    parts = hms.split(":")
    return int(parts[0]) * 60 + int(parts[1])


def _minutes_to_hms(total_minutes: int) -> Tuple[str, int]:
    """Convert total minutes to (HH:MM:SS, plus_days)."""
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
    """Calculate new arrival time keeping the same journey duration as the original."""
    orig_dep_min = _time_to_minutes(orig_dep_hms)
    orig_arr_min = _time_to_minutes(orig_arr_hms) + orig_plus_days * 1440
    duration_min = orig_arr_min - orig_dep_min
    new_dep_min = _time_to_minutes(new_dep_hms)
    new_arr_total = new_dep_min + duration_min
    return _minutes_to_hms(new_arr_total)


def _get_segment_times(transport: Dict[str, Any]) -> Dict[str, Any]:
    """Extract departure/arrival times from the first segment."""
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


def _build_time_shifted_transport(client, supplier_id: str, source: Dict[str, Any],
                                   new_dep_hms: str) -> Dict[str, Any]:
    """Build a full transport payload from source but with a new departure time and
    calculated arrival time. Does NOT swap direction — copies as-is with new times."""
    transport_id = source.get("id")
    if transport_id:
        full = client.get_transport(supplier_id, transport_id)
        if isinstance(full, dict) and "error" not in full:
            source = full

    payload = copy.deepcopy(source)
    payload.pop("id", None)
    payload["active"] = False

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

    segments = payload.get("segments") or []
    for seg in segments:
        orig_dep = seg.get("departureTime") or "00:00:00"
        orig_arr = seg.get("arrivalTime") or "00:00:00"
        orig_plus = seg.get("plusDays") or 0
        new_arr, new_plus = _calc_arrival(new_dep_hms, orig_dep, orig_arr, orig_plus)
        seg["departureTime"] = new_dep_hms
        seg["arrivalTime"] = new_arr
        seg["plusDays"] = new_plus
    payload["segments"] = segments

    source_options = []
    for opt_code in (source.get("optionCodes") or []):
        opt = client.get_transport_option(supplier_id, source.get("id"), opt_code)
        if isinstance(opt, dict) and "error" not in opt:
            source_options.append(copy.deepcopy(opt))

    payload["optionCodes"] = [o.get("code") for o in source_options if o.get("code")]

    return {"payload": payload, "options": source_options}


def _publish_transport(client, supplier_id: str, payload: Dict[str, Any],
                       options: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
    """Two-phase create: parent (inactive, empty optionCodes) → options → link+activate."""
    create_payload = dict(payload)
    create_payload["optionCodes"] = []
    create_payload["active"] = False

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

    created_codes = []
    for opt in options:
        opt_result = client.create_transport_option(supplier_id, new_id, opt)
        if isinstance(opt_result, dict) and "error" not in opt_result:
            created_codes.append(opt.get("code"))

    if created_codes:
        link_payload = dict(payload)
        link_payload["id"] = new_id
        link_payload["optionCodes"] = created_codes
        link_payload["active"] = True
        client.update_transport(supplier_id, link_payload)

    return {"status": "created", "label": label, "new_id": new_id, "detail": ""}


def _render_duplicate_pair_time_body(client, supplier_id):
    """Everything after the supplier is known."""
    if st.session_state.get("dptime_supplier_id") != supplier_id:
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.session_state.dptime_supplier_id = supplier_id

    if st.session_state.get("dptime_selected_pair") and st.session_state.get("dptime_times"):
        _render_preview_and_publish(client, supplier_id)
        return

    if st.session_state.get("dptime_selected_pair"):
        _render_time_input(client, supplier_id)
        return

    if st.session_state.get("dptime_pairs") is not None:
        _render_pair_selection(client, supplier_id)
        return

    _render_scan(client, supplier_id)


def _render_scan(client, supplier_id):
    tt_options = ["All", "CAR", "COMBINED", "PLANE"]
    tt_choice = st.selectbox("Transport type", tt_options, key="dptime_tt_select")
    tt_filter = None if tt_choice == "All" else tt_choice

    if st.button("Scan for matched pairs", type="primary", key="dptime_scan"):
        with st.spinner(f"Reading transports for {supplier_id}..."):
            result = client.get_transports(supplier_id)
        existing = result.get("transport", []) if isinstance(result, dict) else (result or [])
        if isinstance(result, dict) and "error" in result:
            st.error(f"Couldn't read transports: {result.get('message', result)}")
            return
        with st.spinner("Finding matched pairs..."):
            pairs = transfer_gap_finder.find_paired_transports(existing, client, tt_filter)
        st.session_state.dptime_pairs = pairs
        st.session_state.dptime_tt_filter = tt_filter
        st.session_state.dptime_page = 0
        st.rerun()


def _render_pair_selection(client, supplier_id):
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
            "Select one to duplicate with new departure time(s).")

    total_pages = max(1, (len(pairs) - 1) // _PAGE_SIZE + 1)
    page = min(st.session_state.get("dptime_page", 0), total_pages - 1)

    if total_pages > 1:
        pcol1, pcol2, pcol3 = st.columns([1, 3, 1])
        with pcol1:
            if st.button("Prev", key="dptime_prev", disabled=page <= 0):
                st.session_state.dptime_page = page - 1
                st.rerun()
        with pcol2:
            st.caption(f"Page {page + 1} of {total_pages}")
        with pcol3:
            if st.button("Next", key="dptime_next", disabled=page >= total_pages - 1):
                st.session_state.dptime_page = page + 1
                st.rerun()

    start = page * _PAGE_SIZE
    for i, pair in enumerate(pairs[start:start + _PAGE_SIZE]):
        idx = start + i
        a = pair["a"]
        b = pair["b"]
        a_times = _get_segment_times(a)
        b_times = _get_segment_times(b)
        a_dep_t = a_times["departureTime"][:5]
        b_dep_t = b_times["departureTime"][:5]

        col1, col2 = st.columns([5, 1])
        with col1:
            tt_bit = f" · {pair['transport_type']}" if pair.get("transport_type") else ""
            st.markdown(
                f"**{pair['a_dep_name']} ↔ {pair['a_arr_name']}**{tt_bit}\n\n"
                f"  A→B: {a.get('name', '?')} (dep {a_dep_t}) · "
                f"B→A: {b.get('name', '?')} (dep {b_dep_t})"
            )
        with col2:
            if st.button("Select", key=f"dptime_sel_{idx}"):
                st.session_state.dptime_selected_pair = pair
                st.rerun()

    if st.button("Scan again", key="dptime_rescan2"):
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.rerun()


def _render_time_input(client, supplier_id):
    pair = st.session_state.dptime_selected_pair
    a = pair["a"]
    b = pair["b"]
    a_times = _get_segment_times(a)
    b_times = _get_segment_times(b)

    st.success(
        f"Selected pair: **{pair['a_dep_name']} ↔ {pair['a_arr_name']}**\n\n"
        f"A→B: {a.get('name', '?')} — departure {a_times['departureTime'][:5]}, "
        f"arrival {a_times['arrivalTime'][:5]}"
        f"{' (+' + str(a_times['plusDays']) + 'd)' if a_times['plusDays'] else ''}\n\n"
        f"B→A: {b.get('name', '?')} — departure {b_times['departureTime'][:5]}, "
        f"arrival {b_times['arrivalTime'][:5]}"
        f"{' (+' + str(b_times['plusDays']) + 'd)' if b_times['plusDays'] else ''}"
    )

    if st.button("Pick a different pair", key="dptime_back_pair"):
        st.session_state.pop("dptime_selected_pair", None)
        st.session_state.pop("dptime_times", None)
        st.session_state.pop("dptime_added_times", None)
        st.rerun()

    st.markdown("#### New departure time(s)")
    st.caption("Add one or more new departure times. Both directions will get the same new "
               "departure time. The arrival time is calculated automatically from the original "
               "duration. Click 'Add time' for each one, then 'Preview & publish' when done.")

    added_times = st.session_state.get("dptime_added_times") or []

    if added_times:
        st.markdown("**Times added so far:**")
        for i, t in enumerate(added_times):
            new_arr_a, plus_a = _calc_arrival(
                t, a_times["departureTime"], a_times["arrivalTime"], a_times["plusDays"])
            new_arr_b, plus_b = _calc_arrival(
                t, b_times["departureTime"], b_times["arrivalTime"], b_times["plusDays"])
            col1, col2 = st.columns([5, 1])
            with col1:
                plus_a_str = f" (+{plus_a}d)" if plus_a else ""
                plus_b_str = f" (+{plus_b}d)" if plus_b else ""
                st.write(f"**{t[:5]}** — A→B arr {new_arr_a[:5]}{plus_a_str}, "
                         f"B→A arr {new_arr_b[:5]}{plus_b_str}")
            with col2:
                if st.button("Remove", key=f"dptime_rm_{i}"):
                    added_times.pop(i)
                    st.session_state.dptime_added_times = added_times
                    st.rerun()

    new_time_text = st.text_input(
        "New departure time (HH:MM)",
        placeholder="14:00",
        key="dptime_new_time_input"
    )

    if st.button("Add time", key="dptime_add_time", disabled=not new_time_text.strip()):
        parsed = _parse_time(new_time_text.strip())
        if not parsed:
            st.error(f"Invalid time format: {new_time_text} — use HH:MM (e.g. 14:00)")
        elif parsed in added_times:
            st.warning(f"{parsed[:5]} is already in the list.")
        else:
            added_times.append(parsed)
            st.session_state.dptime_added_times = added_times
            st.rerun()

    total_new = len(added_times) * 2
    if added_times:
        st.info(f"Will create **{total_new}** new transport(s) "
                f"({len(added_times)} time(s) x 2 directions)")

    if st.button("Preview & publish", type="primary", key="dptime_preview",
                 disabled=not added_times):
        st.session_state.dptime_times = list(added_times)
        st.rerun()


def _render_preview_and_publish(client, supplier_id):
    pair = st.session_state.dptime_selected_pair
    times = st.session_state.dptime_times
    a = pair["a"]
    b = pair["b"]
    a_times = _get_segment_times(a)
    b_times = _get_segment_times(b)

    st.markdown("#### Preview — new transports to create")

    preview_rows = []
    for new_dep in times:
        a_new_arr, a_new_plus = _calc_arrival(
            new_dep, a_times["departureTime"], a_times["arrivalTime"], a_times["plusDays"])
        b_new_arr, b_new_plus = _calc_arrival(
            new_dep, b_times["departureTime"], b_times["arrivalTime"], b_times["plusDays"])
        preview_rows.append({
            "time": new_dep,
            "a_arr": a_new_arr, "a_plus": a_new_plus,
            "b_arr": b_new_arr, "b_plus": b_new_plus,
        })

    total_new = len(times) * 2
    st.info(f"Will create **{total_new}** new transport(s) ({len(times)} time(s) x 2 directions)")

    for row in preview_rows:
        plus_a = f" (+{row['a_plus']}d)" if row["a_plus"] else ""
        plus_b = f" (+{row['b_plus']}d)" if row["b_plus"] else ""
        st.markdown(
            f"**Dep {row['time'][:5]}:**\n"
            f"- {pair['a_dep_name']} → {pair['a_arr_name']}: "
            f"dep {row['time'][:5]} → arr {row['a_arr'][:5]}{plus_a}\n"
            f"- {pair['a_arr_name']} → {pair['a_dep_name']}: "
            f"dep {row['time'][:5]} → arr {row['b_arr'][:5]}{plus_b}"
        )

    if st.button("Back to time input", key="dptime_back_times"):
        st.session_state.pop("dptime_times", None)
        st.rerun()

    if st.button("Back to pair selection", key="dptime_back_pairs"):
        st.session_state.pop("dptime_selected_pair", None)
        st.session_state.pop("dptime_times", None)
        st.rerun()

    st.markdown("---")
    if st.button(f"Publish — create {total_new} transport(s)", type="primary",
                 key="dptime_publish"):
        bar = st.progress(0.0, text="Creating...")
        results = []
        total = total_new
        step = 0

        for new_dep in times:
            for source, direction_label in [(a, f"{pair['a_dep_name']}→{pair['a_arr_name']}"),
                                            (b, f"{pair['a_arr_name']}→{pair['a_dep_name']}")]:
                label = f"{direction_label} dep {new_dep[:5]}"
                bar.progress(min(step / max(total, 1), 1.0), text=f"Creating {label}...")

                built = _build_time_shifted_transport(client, supplier_id, source, new_dep)
                outcome = _publish_transport(
                    client, supplier_id, built["payload"], built["options"], label)
                results.append(outcome)
                step += 1

        bar.progress(1.0, text="Done")
        bar.empty()
        st.session_state.dptime_result = results

        created = [r for r in results if r["status"] == "created"]
        failed = [r for r in results if r["status"] == "failed"]
        if created:
            st.success(f"{len(created)} transport(s) created successfully:")
            for c in created:
                st.write(f"- {c['label']} → id: {c['new_id']}")
        if failed:
            st.error(f"{len(failed)} failed:")
            for f_item in failed:
                st.write(f"- {f_item['label']}: {f_item['detail']}")

        source_images = (a.get("images") or []) + (b.get("images") or [])
        if source_images:
            st.info(
                "Images not copied — TC's Transport endpoint ignores the `images` field on "
                "create/update (known TC limitation). Add images manually for the new transports."
            )

        if st.button("Start over", key="dptime_restart"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
