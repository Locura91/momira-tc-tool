"""
flows/closedtour_audit.py — ClosedTour audit with two modes.

Mode A — Audit all:
  Checks every tour for a supplier: basic info, prices, modalities.

Mode B — Audit existing modalities (document comparison):
  Enter tour code + upload document. AI extracts prices and compares
  against TC. Matching fields shown with green background.
"""

import math
import os
import tempfile
from datetime import date, timedelta

import streamlit as st

from flows.flow_ui_helpers import load_momira_suppliers as _load_momira_suppliers
from list_response_utils import normalize_list_response

MODULE_BUILD = "2026-12-01-clean-ui"

_KEY = "cta_"
_WRAPPER_KEYS = ("closedTour", "closedTours", "items", "data", "results", "content")
_OCC = ["singlePrice", "doublePrice", "triplePrice", "quadruplePrice"]
_OCC_LABEL = {"singlePrice": "Single", "doublePrice": "Double",
              "triplePrice": "Triple", "quadruplePrice": "Quadruple"}

_CANCEL_KEYWORDS = ("cancell", "cancel", "refund", "no-show", "no show",
                    "stornierung", "annulation", "annulering", "reembolso")


# ── Shared HTML helpers ────────────────────────────────────────────────────────

def _cell(value, match=None):
    """Return an HTML table cell. match=True→green, False→amber, None→neutral."""
    bg = ""
    if match is True:
        bg = "background:#e8f5e9;"
    elif match is False:
        bg = "background:#fff8e1;"
    return f'<td style="padding:6px 12px;{bg}">{value}</td>'


def _price_table(live_pl, ai_pl):
    """
    Build an HTML comparison table: one row per (season × occupancy).
    Returns (html_string, has_mismatch).
    """
    # Index by season name
    def _pl_index(pl):
        idx = {}
        for entry in pl:
            sname = (entry.get("name") or
                     f"{entry.get('startDate', '')}–{entry.get('endDate', '')}").strip()
            pb = entry.get("price") or {}
            idx[sname] = {}
            for occ in _OCC:
                mv = pb.get(occ)
                amt = mv.get("amount") if isinstance(mv, dict) else mv
                idx[sname][occ] = amt
        return idx

    live_idx = _pl_index(live_pl)
    ai_idx = _pl_index(ai_pl)

    # Union of season names, live first
    seasons = list(live_idx.keys())
    for s in ai_idx:
        if s not in seasons:
            seasons.append(s)

    if not seasons:
        return "<p><em>No pricing data.</em></p>", False

    has_mismatch = False
    rows = []
    for season in seasons:
        live_row = live_idx.get(season, {})
        ai_row = ai_idx.get(season, {})
        any_data = any(live_row.get(o) is not None or ai_row.get(o) is not None
                       for o in _OCC)
        if not any_data:
            continue

        occ_rows = ""
        first = True
        for occ in _OCC:
            lv = live_row.get(occ)
            av = ai_row.get(occ)
            if lv is None and av is None:
                continue
            lv_str = f"€{lv:,.0f}" if lv is not None else "—"
            av_str = f"€{av:,.0f}" if av is not None else "—"
            match = None
            if lv is not None and av is not None:
                match = (round(lv) == round(av))
                if not match:
                    has_mismatch = True
            season_cell = (f'<td style="padding:6px 12px;font-weight:600;'
                           f'vertical-align:top" rowspan="99">{season}</td>'
                           if first else "")
            occ_rows += (
                f"<tr>{season_cell}"
                f"{_cell(_OCC_LABEL[occ])}"
                f"{_cell(lv_str, match if lv is not None and av is not None else None)}"
                f"{_cell(av_str, match if lv is not None and av is not None else None)}"
                f"</tr>"
            )
            first = False

        rows.append(occ_rows)

    header = (
        "<table style='border-collapse:collapse;width:100%;font-size:14px'>"
        "<thead><tr style='border-bottom:2px solid #ddd'>"
        "<th style='padding:6px 12px;text-align:left'>Season</th>"
        "<th style='padding:6px 12px;text-align:left'>Occupancy</th>"
        "<th style='padding:6px 12px;text-align:left'>TC (live)</th>"
        "<th style='padding:6px 12px;text-align:left'>Document (AI)</th>"
        "</tr></thead><tbody>"
    )
    return header + "".join(rows) + "</tbody></table>", has_mismatch


# ── Phase 1 checks ────────────────────────────────────────────────────────────

def _audit_basic_info(tour: dict) -> list[str]:
    issues = []
    code = tour.get("code") or "(no code)"
    ds = tour.get("datasheets") or {}
    en_ds = ds.get("EN") or {}
    name = tour.get("name") or en_ds.get("name", "")
    if not name:
        issues.append("Missing tour name")
    if not tour.get("currency"):
        issues.append("Missing currency")
    nights = tour.get("nights")
    if nights is None or nights == 0:
        issues.append(f"Nights = {nights} (must be ≥ 1)")
    if not tour.get("startTime"):
        issues.append("Start time not set")
    if not tour.get("endTime"):
        issues.append("End time not set")
    if tour.get("active") is False:
        issues.append("Tour is INACTIVE")
    if not (tour.get("modalityCodes") or []):
        issues.append("No modalities defined")

    # Cancellation
    if not (tour.get("cancellationRanges") or tour.get("cancellation") or []):
        issues.append("No cancellation ranges defined")

    # Itinerary meal codes
    itinerary = en_ds.get("itinerary") or []
    for idx, day in enumerate(itinerary, 1):
        day_text = (day.get("description") or day.get("text") or day.get("content") or ""
                    if isinstance(day, dict) else str(day))
        has_meal = any(token in day_text
                       for token in ("(B", "(D", "(L", "B,", "D,", "L,",
                                     "B)", "D)", "L)", "B/", "D/", "L/"))
        if not has_meal:
            issues.append(f"Day {idx}: no meal codes (B/D/L) in itinerary")

    # Remarks containing cancellation text
    for rm in (en_ds.get("remarks") or []):
        rm_text = (rm if isinstance(rm, str) else str(rm)).lower()
        if any(kw in rm_text for kw in _CANCEL_KEYWORDS):
            snippet = (rm if isinstance(rm, str) else str(rm))[:70]
            issues.append(f'Remark has cancellation text → move to fees: "{snippet}…"')

    return issues


# ── Phase 2 checks ────────────────────────────────────────────────────────────

def _get_price_amount(money_vo):
    if isinstance(money_vo, dict):
        return money_vo.get("amount")
    return None


def _audit_option(option: dict, tour_code: str) -> list[str]:
    issues = []
    ocode = option.get("code") or "(no code)"
    label = f"{tour_code}/{ocode}"

    if not (option.get("operationalDays") or []):
        issues.append(f"{label}: no operational days set")

    price_list = option.get("priceList") or []
    if not price_list:
        issues.append(f"{label}: no pricing seasons defined")
        return issues

    today_str = date.today().isoformat()
    soon_str = (date.today() + timedelta(days=60)).isoformat()

    for i, entry in enumerate(price_list):
        start = entry.get("startDate") or ""
        end = entry.get("endDate") or ""
        sname = entry.get("name") or f"Season {i + 1}"
        prefix = f"{label} · {sname} ({start}–{end})"

        if end and end < today_str:
            issues.append(f"{prefix}: EXPIRED")
        elif end and end <= soon_str:
            issues.append(f"{prefix}: expires in < 60 days")

        price_block = entry.get("price") or {}
        amounts = {occ: _get_price_amount(price_block.get(occ)) for occ in _OCC}

        for occ, val in amounts.items():
            if val is None:
                issues.append(f"{prefix}: {_OCC_LABEL[occ]} price missing")
            elif val <= 0:
                issues.append(f"{prefix}: {_OCC_LABEL[occ]} price = {val} (must be > 0)")

        present_vals = [amounts[o] for o in _OCC if amounts[o] is not None and amounts[o] > 0]
        for j in range(len(present_vals) - 1):
            if present_vals[j] < present_vals[j + 1]:
                issues.append(f"{prefix}: price order violated "
                               f"({present_vals[j]} < {present_vals[j + 1]})")

        for occ, val in amounts.items():
            if val is not None and val > 0 and val != math.ceil(val):
                issues.append(f"{prefix}: {_OCC_LABEL[occ]} {val} not rounded up "
                               f"(should be {math.ceil(val)})")

    return issues


# ── Mode B: document comparison ────────────────────────────────────────────────

def _find_tour_across_suppliers(client, tour_code: str):
    """Search all Momira suppliers for a closed tour with the given code."""
    for s in (_load_momira_suppliers(client) or []):
        sid = s["id"]
        try:
            tour = client.get_closed_tour(sid, tour_code)
            if isinstance(tour, dict) and "error" not in tour and tour.get("code"):
                return sid, tour
        except Exception:
            pass
    return None, None


def _render_doc_compare(client):
    from document_reader import extract_raw_text
    from ai_extractor import extract_modality_data

    if f"{_KEY}dc_results" not in st.session_state:
        st.markdown("Enter the tour code and upload the supplier price document.")

        col1, col2 = st.columns([1, 2])
        with col1:
            tour_code_input = st.text_input(
                "ClosedTour code",
                key=f"{_KEY}dc_code",
                placeholder="e.g. PIK-2",
            ).strip().upper()
        with col2:
            uploaded = st.file_uploader(
                "Price document (PDF, Word, Excel…)",
                key=f"{_KEY}dc_upload",
                accept_multiple_files=False,
            )

        if not st.button("Extract & compare", key=f"{_KEY}dc_go",
                         type="primary", disabled=not (tour_code_input and uploaded)):
            return

        suffix = os.path.splitext(uploaded.name)[1]
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(uploaded.getbuffer())
            tmp_path = tmp.name
        with st.spinner("Reading document…"):
            doc_text = extract_raw_text(tmp_path)
        if not doc_text or not doc_text.strip():
            st.error("Could not extract text from the document.")
            return

        with st.spinner(f"Locating **{tour_code_input}** in TC…"):
            sid, tour = _find_tour_across_suppliers(client, tour_code_input)
        if not sid:
            st.error(f"Tour **{tour_code_input}** not found in any Momira supplier.")
            return

        modality_codes = tour.get("modalityCodes") or []
        nights = tour.get("nights")
        results = []
        prog = st.progress(0, text="AI extraction…")
        for idx, mcode in enumerate(modality_codes):
            try:
                live_opt = client.get_closed_tour_option(sid, tour_code_input, mcode)
                if not isinstance(live_opt, dict) or "error" in live_opt:
                    live_opt = {}
            except Exception:
                live_opt = {}
            hint = (f"Extract prices ONLY for modality '{mcode}' (tour: {tour_code_input}). "
                    f"Focus on per-person occupancy prices (single/double/triple/quadruple).")
            try:
                ai_data = extract_modality_data(doc_text, human_hint=hint, tour_nights=nights)
                ai_err = None
            except Exception as e:
                ai_data = {}
                ai_err = str(e)
            results.append({"mcode": mcode, "live_opt": live_opt,
                             "ai_data": ai_data, "ai_err": ai_err})
            prog.progress((idx + 1) / max(len(modality_codes), 1))
        prog.empty()

        st.session_state[f"{_KEY}dc_results"] = results
        st.session_state[f"{_KEY}dc_tour_code"] = tour_code_input
        st.session_state[f"{_KEY}dc_tour"] = tour
        st.rerun()

    results = st.session_state[f"{_KEY}dc_results"]
    shown_code = st.session_state.get(f"{_KEY}dc_tour_code", "")
    tour = st.session_state.get(f"{_KEY}dc_tour", {})

    # Header
    tour_name = (tour.get("name") or
                 (tour.get("datasheets") or {}).get("EN", {}).get("name") or shown_code)
    nights = tour.get("nights") or "?"
    st.markdown(
        f"<div style='background:#f5f5f5;border-radius:8px;padding:12px 16px;margin-bottom:12px'>"
        f"<b style='font-size:16px'>{shown_code} — {tour_name}</b>"
        f"&ensp;<span style='color:#666'>{nights} nights</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    total_diffs = 0
    for r in results:
        mcode = r["mcode"]
        live_pl = (r["live_opt"].get("priceList") or [])
        ai_pl = (r.get("ai_data") or {}).get("price_list") or []
        ai_err = r.get("ai_err")

        table_html, has_mismatch = _price_table(live_pl, ai_pl)
        if has_mismatch:
            total_diffs += 1

        icon = "⚠️" if (has_mismatch or ai_err) else "✅"
        label = f"{icon} Modality: **{mcode}**"
        if has_mismatch:
            label += " — differences found"
        elif not ai_err:
            label += " — matches document"

        with st.expander(label, expanded=bool(has_mismatch or ai_err)):
            if ai_err:
                st.warning(f"AI error: {ai_err}")
            st.markdown(table_html, unsafe_allow_html=True)
            if ai_pl and (r.get("ai_data") or {}).get("pricing_notes"):
                st.caption(f"📝 {r['ai_data']['pricing_notes']}")

    st.markdown("---")
    if total_diffs == 0:
        st.success("All modalities match the document.")
    else:
        st.warning(f"**{total_diffs}** modality/modalities have price differences.")

    if st.button("🔄 Check a different tour", key=f"{_KEY}dc_reset"):
        for k in (f"{_KEY}dc_raw_text", f"{_KEY}dc_results",
                  f"{_KEY}dc_tour_code", f"{_KEY}dc_tour"):
            st.session_state.pop(k, None)
        st.rerun()


# ── Main render ────────────────────────────────────────────────────────────────

def render_closedtour_audit(client):
    if st.session_state.get(f"{_KEY}goto_price_review"):
        from flows.ct_modality_price_review import render_ct_modality_price_review
        render_ct_modality_price_review(client)
        return

    st.subheader("ClosedTour Audit")
    st.caption(f"Build: `{MODULE_BUILD}`")

    mode = st.radio(
        "What would you like to do?",
        ["Compare with document (price audit)", "Audit all tours for a supplier"],
        key=f"{_KEY}mode",
        horizontal=True,
    )

    if mode.startswith("Compare"):
        _render_doc_compare(client)
        return

    # ── Audit all ─────────────────────────────────────────────────────────────
    suppliers = _load_momira_suppliers(client)
    if not suppliers:
        st.warning("No active suppliers found.")
        return

    supplier_options = {f"{s['name']} ({s['id']})": s["id"] for s in suppliers}
    col1, col2 = st.columns([3, 1])
    with col1:
        selected = st.selectbox("Supplier", list(supplier_options.keys()),
                                key=f"{_KEY}supplier")
    with col2:
        st.markdown("<br>", unsafe_allow_html=True)
        run = st.button("Run audit", type="primary", key=f"{_KEY}run",
                        use_container_width=True)
    if not run:
        return

    supplier_id = supplier_options[selected]

    with st.spinner("Loading closed tours…"):
        try:
            raw = client.get_closed_tours(supplier_id, first=0, limit=200)
        except Exception as e:
            st.error(f"Failed to load: {e}")
            return

    tours = normalize_list_response(raw, _WRAPPER_KEYS)
    if not tours:
        st.info("No closed tours for this supplier.")
        return

    st.markdown(f"**{len(tours)} tour(s) found**")
    st.markdown("---")

    phase1_issues = 0
    phase2_issues = 0
    options_checked = 0

    for tour in tours:
        code = tour.get("code") or "(no code)"
        ds = tour.get("datasheets") or {}
        name = (tour.get("name") or (ds.get("EN") or {}).get("name") or code)
        modality_codes = tour.get("modalityCodes") or []
        nights = tour.get("nights") or "?"

        basic_issues = _audit_basic_info(tour)
        phase1_issues += len(basic_issues)

        # Collect modality issues first so we can set the expander icon
        mod_results = []
        for mcode in modality_codes:
            try:
                option = client.get_closed_tour_option(supplier_id, code, mcode)
            except Exception as e:
                mod_results.append({"mcode": mcode, "issues": [f"API error: {e}"],
                                    "price_list": [], "op_days": []})
                continue
            if not option or (isinstance(option, dict) and option.get("error")):
                mod_results.append({"mcode": mcode, "issues": ["Could not load from TC"],
                                    "price_list": [], "op_days": []})
                continue
            issues = _audit_option(option, code)
            options_checked += 1
            phase2_issues += len(issues)
            mod_results.append({
                "mcode": mcode,
                "issues": issues,
                "price_list": option.get("priceList") or [],
                "op_days": option.get("operationalDays") or [],
            })

        all_issues = basic_issues + [i for m in mod_results for i in m["issues"]]
        icon = "✅" if not all_issues else "⚠️"

        with st.expander(
            f"{icon} **{code}** — {name}  ·  {nights} nights  ·  {len(modality_codes)} modalities",
            expanded=bool(all_issues),
        ):
            # Basic info row
            bc1, bc2, bc3, bc4 = st.columns(4)
            bc1.metric("Nights", nights)
            bc2.metric("Start time", tour.get("startTime") or "—")
            bc3.metric("End time", tour.get("endTime") or "—")
            bc4.metric("Currency", tour.get("currency") or "—")

            if basic_issues:
                for iss in basic_issues:
                    st.warning(f"⚠️ {iss}")
            else:
                st.markdown(
                    "<div style='background:#e8f5e9;border-radius:6px;padding:6px 12px;"
                    "font-size:13px;color:#2e7d32'>✅ Basic info OK</div>",
                    unsafe_allow_html=True,
                )

            # Modalities
            if mod_results:
                st.markdown("**Modalities & Prices**")
            for mr in mod_results:
                mcode = mr["mcode"]
                issues = mr["issues"]
                price_list = mr["price_list"]
                op_days = mr["op_days"]
                days_str = ", ".join(d[:3] for d in op_days) if op_days else "—"

                m_ok = not issues
                bg = "#e8f5e9" if m_ok else "#fff8e1"
                border = "#a5d6a7" if m_ok else "#ffe082"
                st.markdown(
                    f"<div style='background:{bg};border-left:3px solid {border};"
                    f"border-radius:4px;padding:8px 12px;margin:6px 0'>"
                    f"<b>{mcode}</b> &nbsp;·&nbsp; {len(price_list)} season(s) &nbsp;·&nbsp; "
                    f"<span style='color:#555'>Operates: {days_str}</span>"
                    f"</div>",
                    unsafe_allow_html=True,
                )
                for iss in issues:
                    st.warning(f"⚠️ {iss}")

            # Jump to price review
            btn_key = f"{_KEY}price_review_{code}"
            if st.button(f"💶 Update prices for {code}", key=btn_key,
                         use_container_width=True):
                st.session_state.ctpr_step = 2
                st.session_state.ctpr_supplier_id = supplier_id
                st.session_state.ctpr_supplier_name = selected
                st.session_state.ctpr_tour_code_input = code
                st.session_state.ctpr_tour_code = code
                st.session_state.ctpr_provider_code = tour.get("providerCode") or code
                st.session_state.ctpr_nights = tour.get("nights")
                st.session_state.ctpr_currency = tour.get("currency") or "EUR"
                st.session_state.ctpr_modality_codes = modality_codes
                st.session_state.ctpr_fetched_tour = tour
                st.session_state[f"{_KEY}goto_price_review"] = True
                st.rerun()

    # Summary
    st.markdown("---")
    total = phase1_issues + phase2_issues
    if total == 0:
        st.success(f"All {len(tours)} tours passed — no issues found.")
    else:
        st.warning(
            f"**{total}** issue(s) across {len(tours)} tours "
            f"({phase1_issues} basic info, {phase2_issues} pricing)."
        )
