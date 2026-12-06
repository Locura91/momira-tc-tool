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
               "dptime_pair_times", "dptime_result", "dptime_page", "dptime_tt_filter",
               "dptime_modality_defs")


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


def _detect_duplicate_codes(raw_codes: List[str]) -> Dict[str, int]:
    """Return {code: count} for codes that appear more than once."""
    from collections import Counter
    counts = Counter(raw_codes)
    return {c: n for c, n in counts.items() if n > 1}


def _build_options_from_modality_defs(
    template_option: Dict[str, Any],
    modality_defs: List[Dict[str, Any]],
    id_tail: str,
) -> List[Dict[str, Any]]:
    """Build target option payloads from user-defined modality definitions.
    Each def has: name, min_pax, max_pax. The template_option provides
    the base prices/translations/structure."""
    options = []
    for idx, mdef in enumerate(modality_defs):
        opt = copy.deepcopy(template_option)
        new_code = f"OPT{idx + 1}X{id_tail}"
        opt["code"] = new_code
        opt["minPassengers"] = mdef.get("min_pax", 1)
        opt["maxPassengers"] = mdef.get("max_pax", 1)
        name = mdef.get("name", f"Modality {idx + 1}")
        translations = opt.get("translations") or {}
        for lang in translations:
            translations[lang]["name"] = name
        if not translations:
            translations["EN"] = {"name": name}
        opt["translations"] = translations
        options.append(opt)
    return options


def _publish_time_shifted_transport(client, supplier_id: str, source: Dict[str, Any],
                                     new_dep_hms: str, label: str,
                                     modality_defs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Create a time-shifted duplicate using the 3-step approach:
    1. POST parent (inactive, no options)
    2. POST each option (exact copy from source — prices included)
    3. PUT parent (link options, set new times, activate)

    When modality_defs is provided (user-defined modality structure for transports
    with duplicate option codes), we read ONE source option as template and create
    target options with the user's name/pax definitions instead of copying source
    options 1:1."""
    transport_id = source.get("id")
    if transport_id:
        full = client.get_transport(supplier_id, transport_id)
        if isinstance(full, dict) and "error" not in full:
            source = full

    raw_codes = source.get("optionCodes") or []
    unique_codes = list(dict.fromkeys(raw_codes))
    has_dup_codes = len(unique_codes) < len(raw_codes)

    if has_dup_codes and not modality_defs:
        dup_codes = _detect_duplicate_codes(raw_codes)
        return {
            "status": "failed",
            "label": label,
            "detail": (
                f"⛔ {transport_id} has duplicate option codes "
                f"({', '.join(f'{c} x{n}' for c, n in dup_codes.items())}). "
                f"Please define the modality structure first."
            ),
        }

    # Fetch source options
    source_options = []
    for opt_code in unique_codes:
        resp = client.get_transport_option(supplier_id, source.get("id"), opt_code)
        if isinstance(resp, list):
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

    # --- Step 2: POST each option ---
    id_tail = "".join(ch for ch in str(new_id) if ch.isdigit())[-6:] or "0"

    # When modality_defs are provided (source has duplicate codes), build target
    # options from the ONE readable source option + user-defined pax structure.
    if modality_defs and source_options:
        template = source_options[0]
        options_to_post = _build_options_from_modality_defs(template, modality_defs, id_tail)
    else:
        options_to_post = []
        for idx, opt in enumerate(source_options):
            opt_payload = copy.deepcopy(opt)
            new_code = f"OPT{idx + 1}X{id_tail}"
            opt_payload["code"] = new_code
            options_to_post.append(opt_payload)

    created_codes = []
    failed_options = []
    for opt_payload in options_to_post:
        opt_payload["active"] = True
        code = opt_payload.get("code", "?")
        try:
            opt_result = client.create_transport_option(supplier_id, new_id, opt_payload)
        except Exception as e:
            failed_options.append(f"{code}: POST {e}")
            continue
        if isinstance(opt_result, dict) and "error" in opt_result:
            failed_options.append(f"{code}: POST {opt_result.get('message', opt_result)}")
            continue
        created_codes.append(code)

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
        dup_code_transports = {}  # tid -> {code: count}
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
                            raw = full.get("optionCodes") or []
                            dups = _detect_duplicate_codes(raw)
                            if dups:
                                dup_code_transports[tid] = {"dups": dups, "total": len(raw)}
        st.session_state.dptime_dup_transports = dup_code_transports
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

    # --- Modality definitions for transports with duplicate option codes ---
    dup_transports = st.session_state.get("dptime_dup_transports") or {}
    affected_tids = set()
    for p in accepted:
        for key in ("a", "b"):
            tid = p[key].get("id")
            if tid and tid in dup_transports:
                affected_tids.add(tid)

    modality_defs_all = st.session_state.get("dptime_modality_defs") or {}
    if affected_tids:
        st.markdown("---")
        st.markdown("#### Define modalities (duplicate codes detected)")
        st.warning(
            "The following source transports have multiple modalities sharing the same "
            "option code. The TC API can only read one — so we need you to define the "
            "modality structure. The base prices will be copied from the readable modality; "
            "you can adjust supplements in TC afterward."
        )
        for tid in sorted(affected_tids):
            info = dup_transports[tid]
            dup_summary = ", ".join(f"'{c}' x{n}" for c, n in info["dups"].items())
            st.markdown(f"**{tid}** — {info['total']} modalities, duplicates: {dup_summary}")

            existing_defs = modality_defs_all.get(tid) or []
            num_key = f"dptime_num_mod_{tid}"
            default_num = len(existing_defs) if existing_defs else info["total"]
            num_mods = st.number_input(
                f"Number of modalities for {tid}",
                min_value=1, max_value=20, value=default_num,
                key=num_key)

            defs_for_tid = []
            for i in range(int(num_mods)):
                cols = st.columns([3, 1, 1])
                prev = existing_defs[i] if i < len(existing_defs) else {}
                with cols[0]:
                    name = st.text_input(
                        f"Name", value=prev.get("name", ""),
                        placeholder="e.g. No Guide. 1 Pax",
                        key=f"dptime_mod_name_{tid}_{i}")
                with cols[1]:
                    min_p = st.number_input(
                        "Min pax", min_value=1, max_value=99,
                        value=prev.get("min_pax", 1),
                        key=f"dptime_mod_min_{tid}_{i}")
                with cols[2]:
                    max_p = st.number_input(
                        "Max pax", min_value=1, max_value=99,
                        value=prev.get("max_pax", 1),
                        key=f"dptime_mod_max_{tid}_{i}")
                defs_for_tid.append({"name": name, "min_pax": int(min_p), "max_pax": int(max_p)})
            modality_defs_all[tid] = defs_for_tid

        if st.button("Save modality definitions", key="dptime_save_moddefs"):
            st.session_state.dptime_modality_defs = modality_defs_all
            st.rerun()

    # Check if all affected transports have definitions
    moddefs_complete = True
    for tid in affected_tids:
        defs = modality_defs_all.get(tid) or []
        if not defs or any(not d.get("name") for d in defs):
            moddefs_complete = False
            break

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

    can_publish = total_new > 0 and moddefs_complete

    if publishable:
        st.markdown("---")
        st.markdown("#### Summary")
        st.info(f"Will create **{total_new}** new transport(s) across "
                f"{len(publishable)} pair(s)")
        if affected_tids and not moddefs_complete:
            st.error("Please fill in all modality names above before publishing.")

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

                    tid = source.get("id")
                    md = modality_defs_all.get(tid) if tid else None
                    outcome = _publish_time_shifted_transport(
                        client, supplier_id, source, new_dep, label,
                        modality_defs=md)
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
