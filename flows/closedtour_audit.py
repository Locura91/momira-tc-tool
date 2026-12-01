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


def _fmt_price(val):
    return f"€{val:,.0f}" if val is not None else "—"


def _get_live_price(entry, occ):
    mv = (entry.get("price") or {}).get(occ)
    return mv.get("amount") if isinstance(mv, dict) else mv


def _render_full_audit(client, supplier_id, tour_code, fetched_tour):
    """Full audit: basic info review + modality price review, one document upload."""
    from document_reader import extract_raw_text
    from ai_extractor import extract_closed_tour_main_info, extract_modality_data
    from builder import normalize_price_list, fix_touching_season_boundaries
    from schemas import ContractClosedTourOptionVO, OptionTranslation, WEEKDAY_NAMES
    from app_helpers import _fetch_url_text_safe, _map_fetched_option_to_data
    from flows.ct_modality_price_review import (
        _OCC_KEYS, _OCC_LABELS, _price_from_row,
    )
    import re as _re
    import datetime as _dt

    _FA = "cta_fa_"

    def _fs(key, default=None):
        return st.session_state.get(f"{_FA}{key}", default)

    fa_step = _fs("step", 1)
    mcodes = fetched_tour.get("modalityCodes") or []
    currency = fetched_tour.get("currency") or "EUR"
    min_pax = fetched_tour.get("minPax") or 1
    max_pax = fetched_tour.get("maxPax") or 4
    nights = fetched_tour.get("nights")
    provider_code = fetched_tour.get("providerCode") or tour_code

    _active_occ = _OCC_KEYS[:min(max(max_pax, 1), 4)]
    _PAX_TO_OCC = {2: "doublePrice", 3: "triplePrice", 4: "quadruplePrice"}
    _CHILD_PRICE_KEYS = {
        "singlePrice": "singleChildPrice", "doublePrice": "doubleChildPrice",
        "triplePrice": "tripleChildPrice", "quadruplePrice": "quadrupleChildPrice",
    }
    _CHILD_DISC_KEYS = {
        "singlePrice": "singleChildPercentageDiscount",
        "doublePrice": "doubleChildPercentageDiscount",
        "triplePrice": "tripleChildPercentageDiscount",
        "quadruplePrice": "quadrupleChildPercentageDiscount",
    }

    # ── FA Step 1: Choose scope ────────────────────────────────────────────────
    if fa_step == 1:
        st.subheader("Full Audit — What to Update")
        st.caption("Choose what the document should update, then upload the document.")

        do_basic = st.checkbox("📋 Update basic info (name, description, included/excluded, meeting point, times, cancellation)",
                               value=True, key=f"{_FA}do_basic_cb")
        do_prices = st.checkbox("💶 Update modality prices", value=bool(mcodes),
                                key=f"{_FA}do_prices_cb")

        selected_mcodes = []
        if do_prices:
            if mcodes:
                st.markdown("**Which modalities to update?** (all checked by default)")
                for mc in mcodes:
                    if st.checkbox(f"`{mc}`", value=True, key=f"{_FA}mc_{mc}"):
                        selected_mcodes.append(mc)
            else:
                st.warning("No existing modalities found — only basic info can be updated.")
                do_prices = False

        if not do_basic and not do_prices:
            st.info("Select at least one scope to continue.")
            return

        if st.button("➡️ Continue to document upload", type="primary", key=f"{_FA}scope_cont"):
            st.session_state[f"{_FA}step"] = 2
            st.session_state[f"{_FA}do_basic"] = do_basic
            st.session_state[f"{_FA}do_prices"] = do_prices
            st.session_state[f"{_FA}selected_mcodes"] = selected_mcodes
            st.rerun()
        return

    # ── FA Step 2: Document upload ─────────────────────────────────────────────
    if fa_step == 2:
        do_basic = _fs("do_basic", True)
        do_prices = _fs("do_prices", True)
        selected_mcodes = _fs("selected_mcodes", mcodes)
        st.subheader("Full Audit — Upload Document")
        scope_parts = []
        if do_basic:
            scope_parts.append("basic info")
        if do_prices:
            scope_parts.append(f"prices for: {', '.join(selected_mcodes)}")
        st.caption(f"Updating: {' + '.join(scope_parts)}")

        url = st.text_input("Document URL (optional)", value="", key=f"{_FA}doc_url",
                             placeholder="https://…")
        uploaded = st.file_uploader("Or upload a file (PDF, Word, Excel…)",
                                     key=f"{_FA}doc_upload", accept_multiple_files=False)

        if st.button("🔎 Extract text & continue", type="primary",
                     disabled=not (url.strip() or uploaded), key=f"{_FA}extract"):
            combined = []
            with st.spinner("Reading document…"):
                if url.strip():
                    text, err = _fetch_url_text_safe(url.strip())
                    if text:
                        combined.append(text)
                    else:
                        st.warning(f"Could not fetch URL: {err}")
                if uploaded:
                    suffix = os.path.splitext(uploaded.name)[1]
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp.write(uploaded.getbuffer())
                        tmp_path = tmp.name
                    combined.append(extract_raw_text(tmp_path))
            if not combined:
                st.error("No text could be extracted. Try a different document or URL.")
                return
            st.session_state[f"{_FA}raw_text"] = "\n\n".join(combined)
            st.session_state[f"{_FA}step"] = 3
            st.rerun()
        return

    # ── FA Step 3: AI extraction ───────────────────────────────────────────────
    if fa_step == 3:
        do_basic = _fs("do_basic", True)
        do_prices = _fs("do_prices", True)
        selected_mcodes = _fs("selected_mcodes", mcodes)
        raw_text = _fs("raw_text", "")

        if not _fs("ai_done"):
            if do_basic:
                with st.spinner("AI extracting basic tour info…"):
                    try:
                        bi = extract_closed_tour_main_info(raw_text)
                    except Exception as e:
                        bi = {}
                        st.warning(f"Basic info extraction failed: {e}")
                st.session_state[f"{_FA}basic_ai"] = bi

            if do_prices:
                mod_ai = {}
                for mcode in selected_mcodes:
                    with st.spinner(f"AI extracting prices for modality **{mcode}**…"):
                        try:
                            result = extract_modality_data(raw_text, tour_nights=nights)
                            mod_ai[mcode] = {"data": result, "error": None}
                        except Exception as e:
                            mod_ai[mcode] = {"data": {}, "error": str(e)}
                st.session_state[f"{_FA}mod_ai"] = mod_ai

            st.session_state[f"{_FA}ai_done"] = True
            st.session_state[f"{_FA}step"] = 4
            st.rerun()
        else:
            st.session_state[f"{_FA}step"] = 4
            st.rerun()
        return

    # ── FA Step 4: Review ──────────────────────────────────────────────────────
    if fa_step == 4:
        do_basic = _fs("do_basic", True)
        do_prices = _fs("do_prices", True)
        selected_mcodes = _fs("selected_mcodes", mcodes)
        basic_ai = _fs("basic_ai") or {}
        mod_ai = _fs("mod_ai") or {}

        # ── Section A: Basic info ──────────────────────────────────────────────
        if do_basic:
            st.subheader("📋 Basic Info Review")
            st.caption("Left = current TC value. Right = AI suggestion (edit as needed).")

            live_ds = (fetched_tour.get("datasheets") or {}).get("EN") or {}

            def _bi_field(label, live_val, ai_val, key, multiline=False, height=100):
                col1, col2 = st.columns(2)
                with col1:
                    st.markdown(f"**Current TC — {label}**")
                    st.caption(live_val or "_(empty)_")
                with col2:
                    st.markdown(f"**AI suggested — {label}**")
                    if multiline:
                        return st.text_area(label, value=ai_val if ai_val else (live_val or ""),
                                            key=f"{_FA}bi_{key}", label_visibility="collapsed",
                                            height=height)
                    else:
                        return st.text_input(label, value=ai_val if ai_val else (live_val or ""),
                                             key=f"{_FA}bi_{key}", label_visibility="collapsed")

            st.markdown("---")
            _bi_field("Tour name", fetched_tour.get("name"), basic_ai.get("tour_name"), "name")
            st.markdown("---")
            _bi_field("Description", live_ds.get("description"), basic_ai.get("description"),
                      "desc", multiline=True, height=150)
            st.markdown("---")
            _bi_field("Included", live_ds.get("included"), basic_ai.get("included"),
                      "included", multiline=True)
            st.markdown("---")
            _bi_field("Excluded", live_ds.get("excluded"), basic_ai.get("excluded"),
                      "excluded", multiline=True)
            st.markdown("---")
            _bi_field("Meeting Point", live_ds.get("meetingPoint"), basic_ai.get("meeting_point"),
                      "meeting_point")
            st.markdown("---")
            _bi_field("Voucher Remarks", live_ds.get("voucherRemarks"),
                      basic_ai.get("what_to_bring") or basic_ai.get("policy_remarks"),
                      "voucher_remarks", multiline=True)
            st.markdown("---")
            col_st, col_en = st.columns(2)
            with col_st:
                st.markdown("**Start Time (airport arrival + 2h)**")
                st.number_input("Start Time — hidden", label_visibility="collapsed",
                                min_value=0.0, key="_dummy_st", value=0.0)
                st.text_input("Start Time", value=basic_ai.get("start_time") or fetched_tour.get("startTime") or "",
                              key=f"{_FA}bi_start_time", placeholder="HH:MM", label_visibility="collapsed")
                st.caption(f"Current TC: {fetched_tour.get('startTime') or '(not set)'}")
            with col_en:
                st.markdown("**End Time (flight departure − 2h)**")
                st.number_input("End Time — hidden", label_visibility="collapsed",
                                min_value=0.0, key="_dummy_en", value=0.0)
                st.text_input("End Time", value=basic_ai.get("end_time") or fetched_tour.get("endTime") or "",
                              key=f"{_FA}bi_end_time", placeholder="HH:MM", label_visibility="collapsed")
                st.caption(f"Current TC: {fetched_tour.get('endTime') or '(not set)'}")
            st.markdown("---")

            # Cancellation
            st.markdown("**Cancellation Policy**")
            live_cancel = fetched_tour.get("cancellationRanges") or []
            ai_cancel = basic_ai.get("cancellation_policy_tiers") or []
            col1, col2 = st.columns(2)
            with col1:
                st.caption("Current TC:")
                for c in live_cancel:
                    st.caption(f"  {c.get('days')} days → {c.get('percentage')}% refund")
            with col2:
                if ai_cancel:
                    st.caption("AI suggested (edit below):")
                    for ci, tier in enumerate(ai_cancel):
                        cc1, cc2 = st.columns(2)
                        with cc1:
                            st.number_input(f"Days (row {ci+1})", value=int(tier.get("days") or 30),
                                            min_value=0, key=f"{_FA}bi_cancel_days_{ci}")
                        with cc2:
                            st.number_input(f"Refund % (row {ci+1})", value=float(tier.get("percentage") or 100.0),
                                            min_value=0.0, max_value=100.0,
                                            key=f"{_FA}bi_cancel_pct_{ci}")
                else:
                    st.caption("_(No cancellation policy found in document — current TC kept)_")

        # ── Section B: Modality prices ─────────────────────────────────────────
        if do_prices:
            st.markdown("---")
            st.subheader("💶 Modality Price Review")
            st.caption(f"Showing {len(_active_occ)} occupancy slot(s) based on maxPax={max_pax}.")

            # Fetch live modalities (cached)
            if not _fs("live_mods_done"):
                live_mods_data = {}
                for mcode in selected_mcodes:
                    with st.spinner(f"Fetching {mcode} from TC…"):
                        try:
                            opt = client.get_closed_tour_option(supplier_id, provider_code, mcode)
                            if opt and isinstance(opt, dict) and "error" not in opt:
                                live_mods_data[mcode] = {
                                    "raw": opt, "data": _map_fetched_option_to_data(opt)
                                }
                            else:
                                live_mods_data[mcode] = {"raw": {}, "data": {}, "error": str(opt)}
                        except Exception as e:
                            live_mods_data[mcode] = {"raw": {}, "data": {}, "error": str(e)}
                st.session_state[f"{_FA}live_mods"] = live_mods_data
                st.session_state[f"{_FA}live_mods_done"] = True
                st.rerun()

            live_mods_data = _fs("live_mods") or {}

            def _pax_count_from_name(name):
                if not name:
                    return None
                m = _re.match(r'^\s*(\d+)\s*(?:pax|packs?|person|people|guests?)?',
                              name.strip(), _re.IGNORECASE)
                return int(m.group(1)) if m else None

            _today_str = _dt.date.today().isoformat()

            for mi, mcode in enumerate(selected_mcodes):
                mod = live_mods_data.get(mcode, {})
                merr = mod.get("error")
                ai = (mod_ai.get(mcode) or {})
                ai_data = ai.get("data") or {}
                ai_err = ai.get("error")

                with st.expander(f"Modality: **{mcode}**" + (" ⚠️" if merr or ai_err else ""),
                                 expanded=(mi == 0)):
                    if merr:
                        st.error(f"Could not load from TC: {merr}")
                        continue
                    if ai_err:
                        st.warning(f"AI error: {ai_err}")

                    live_pl = (mod.get("data") or {}).get("price_list") or []
                    if live_pl:
                        st.caption(f"Current TC: {len(live_pl)} season(s)")

                    # AI proposed price list with pax-tier collapse
                    ai_pl_raw = fix_touching_season_boundaries(ai_data.get("price_list") or [])
                    ai_pl_norm = normalize_price_list(ai_pl_raw, currency)

                    _range_groups = {}
                    for _row in ai_pl_norm:
                        _k = (_row.get("startDate"), _row.get("endDate"))
                        _range_groups.setdefault(_k, []).append(_row)

                    ai_pl = []
                    _collapsed = False
                    for (_sd, _ed), _rows in _range_groups.items():
                        _pax_counts = [_pax_count_from_name(r.get("name")) for r in _rows]
                        _has_pax = any(p is not None for p in _pax_counts)
                        if _has_pax:
                            _collapsed = True
                            _merged = {}
                            for _row, _pc in zip(_rows, _pax_counts):
                                _p = _row.get("price") or {}
                                if _pc and _pc in _PAX_TO_OCC:
                                    _occ = _PAX_TO_OCC[_pc]
                                    _v = _p.get(_occ)
                                    _amt = (_v.get("amount") if isinstance(_v, dict) else _v) or 0.0
                                    if _amt == 0.0:
                                        for _ok in _OCC_KEYS:
                                            _vv = _p.get(_ok)
                                            _aa = (_vv.get("amount") if isinstance(_vv, dict) else _vv) or 0.0
                                            if _aa > 0:
                                                _amt = _aa
                                                break
                                    _merged[_occ] = {"amount": round(_amt, 2), "currencyCode": currency}
                            _dp = (_merged.get("doublePrice") or {}).get("amount") or 0.0
                            _merged["singlePrice"] = {"amount": round(_dp * max(min_pax, 1), 2),
                                                       "currencyCode": currency}
                            if not (_merged.get("triplePrice") or {}).get("amount"):
                                _merged["triplePrice"] = {"amount": _dp, "currencyCode": currency}
                            if not (_merged.get("quadruplePrice") or {}).get("amount"):
                                _merged["quadruplePrice"] = {"amount": _dp, "currencyCode": currency}
                            ai_pl.append({"startDate": _sd, "endDate": _ed,
                                          "name": f"{_sd}–{_ed}", "price": _merged})
                        else:
                            ai_pl.append(_rows[0] if len(_rows) == 1 else _rows[0])

                    if _collapsed:
                        st.info(f"ℹ️ Pax-tier mapping applied. Single = Double × {min_pax} (minPax={min_pax}).")

                    # Clamp past start dates + enforce singlePrice = doublePrice × minPax
                    _past_clamped = False
                    for _row in ai_pl:
                        _p = _row.get("price") or {}
                        _dp_obj = _p.get("doublePrice")
                        _dp_amt = (_dp_obj.get("amount") if isinstance(_dp_obj, dict) else _dp_obj) or 0.0
                        _p["singlePrice"] = {"amount": round(_dp_amt * max(min_pax, 1), 2),
                                              "currencyCode": currency}
                        _row["price"] = _p
                        if _row.get("startDate") and _row["startDate"] < _today_str:
                            _row["startDate"] = _today_str
                            _past_clamped = True
                    if _past_clamped:
                        st.warning(f"📅 Start date(s) adjusted to today ({_today_str}).")

                    if not ai_pl:
                        st.warning("No prices found in document for this modality.")
                        st.session_state[f"{_FA}final_pl_{mi}"] = []
                        continue

                    # Header
                    _hcols = st.columns([1.2] + [1, 1] * len(_active_occ))
                    _hcols[0].markdown("**Season**")
                    for _hi, _ok in enumerate(_active_occ):
                        _hcols[1 + _hi * 2].markdown(f"**{_OCC_LABELS[_ok]} — Adult**")
                        _hcols[2 + _hi * 2].markdown(f"**{_OCC_LABELS[_ok]} — Child**")

                    edited_pl = []
                    for si, row in enumerate(ai_pl):
                        s = row.get("startDate", "")
                        e = row.get("endDate", "")
                        edited_row = dict(row)
                        new_prices = {}
                        _raw_price = row.get("price") or {}
                        _rcols = st.columns([1.2] + [1, 1] * len(_active_occ))
                        _rcols[0].markdown(f"{s}<br><small>→ {e}</small>", unsafe_allow_html=True)
                        for _ri, occ_key in enumerate(_active_occ):
                            adult_val = _price_from_row(row, occ_key)
                            _child_raw = _raw_price.get(_CHILD_PRICE_KEYS[occ_key])
                            if _child_raw is not None:
                                child_val = float(_child_raw.get("amount")
                                                  if isinstance(_child_raw, dict) else _child_raw)
                            else:
                                child_val = float(adult_val) if adult_val is not None else 0.0
                            with _rcols[1 + _ri * 2]:
                                new_adult = st.number_input(
                                    "Adult",
                                    value=float(adult_val) if adult_val is not None else 0.0,
                                    min_value=0.0, step=1.0, format="%.2f",
                                    key=f"{_FA}adult_{mi}_{si}_{occ_key}",
                                    label_visibility="collapsed",
                                )
                            with _rcols[2 + _ri * 2]:
                                new_child = st.number_input(
                                    "Child",
                                    value=child_val,
                                    min_value=0.0, step=1.0, format="%.2f",
                                    key=f"{_FA}child_{mi}_{si}_{occ_key}",
                                    label_visibility="collapsed",
                                )
                            new_prices[occ_key] = (new_adult, new_child)

                        price_obj = {}
                        for occ_key, (adult_amt, child_amt) in new_prices.items():
                            price_obj[occ_key] = {"amount": adult_amt, "currencyCode": currency}
                            if adult_amt > 0:
                                disc = max(0.0, round((1.0 - child_amt / adult_amt) * 100.0, 1))
                            else:
                                disc = 0.0
                            if disc > 0:
                                price_obj[_CHILD_DISC_KEYS[occ_key]] = disc
                        for _inactive in _OCC_KEYS:
                            if _inactive not in _active_occ:
                                price_obj[_inactive] = {"amount": 0.0, "currencyCode": currency}
                        edited_row["price"] = price_obj
                        edited_pl.append(edited_row)

                    st.session_state[f"{_FA}final_pl_{mi}"] = edited_pl

        st.markdown("---")
        if st.button("✅ Apply all to TC", type="primary", key=f"{_FA}apply"):
            st.session_state[f"{_FA}step"] = 5
            st.rerun()
        return

    # ── FA Step 5: Apply ───────────────────────────────────────────────────────
    if fa_step == 5:
        do_basic = _fs("do_basic")
        do_prices = _fs("do_prices")
        selected_mcodes = _fs("selected_mcodes", mcodes)
        any_error = False

        if do_basic:
            st.markdown("### Applying basic info…")
            live_ds = (fetched_tour.get("datasheets") or {}).get("EN") or {}
            en_updated = dict(live_ds)
            en_updated["name"] = st.session_state.get(f"{_FA}bi_name", fetched_tour.get("name") or "")
            en_updated["description"] = st.session_state.get(f"{_FA}bi_desc", live_ds.get("description") or "")
            en_updated["included"] = st.session_state.get(f"{_FA}bi_included", live_ds.get("included") or "")
            en_updated["excluded"] = st.session_state.get(f"{_FA}bi_excluded", live_ds.get("excluded") or "")
            en_updated["meetingPoint"] = st.session_state.get(f"{_FA}bi_meeting_point", live_ds.get("meetingPoint") or "")
            en_updated["voucherRemarks"] = st.session_state.get(f"{_FA}bi_voucher_remarks", live_ds.get("voucherRemarks") or "")

            update_payload = dict(fetched_tour)
            update_payload["name"] = en_updated["name"]
            updated_ds = dict(fetched_tour.get("datasheets") or {})
            updated_ds["EN"] = en_updated
            update_payload["datasheets"] = updated_ds
            update_payload["startTime"] = st.session_state.get(f"{_FA}bi_start_time", fetched_tour.get("startTime") or "")
            update_payload["endTime"] = st.session_state.get(f"{_FA}bi_end_time", fetched_tour.get("endTime") or "")

            # Cancellation: apply edited tiers if AI found any
            ai_cancel = (_fs("basic_ai") or {}).get("cancellation_policy_tiers") or []
            if ai_cancel:
                new_cancel = []
                for ci, tier in enumerate(ai_cancel):
                    days = st.session_state.get(f"{_FA}bi_cancel_days_{ci}", int(tier.get("days") or 30))
                    pct = st.session_state.get(f"{_FA}bi_cancel_pct_{ci}", float(tier.get("percentage") or 100.0))
                    new_cancel.append({"days": int(days), "percentage": float(pct)})
                update_payload["cancellationRanges"] = new_cancel

            with st.spinner("Updating basic tour info…"):
                try:
                    resp = client.update_closed_tour(supplier_id, update_payload)
                    if isinstance(resp, dict) and "error" in resp:
                        st.error(f"❌ Basic info update failed: {resp.get('message') or resp}")
                        any_error = True
                    else:
                        st.success("✅ Basic tour info updated successfully")
                except Exception as e:
                    st.error(f"❌ Basic info update failed: {e}")
                    any_error = True

        if do_prices:
            st.markdown("### Applying modality prices…")
            live_mods_data = _fs("live_mods") or {}
            for mi, mcode in enumerate(selected_mcodes):
                mod = live_mods_data.get(mcode, {})
                if mod.get("error"):
                    st.warning(f"⏭️ {mcode} skipped (live fetch failed)")
                    continue
                edited_pl = st.session_state.get(f"{_FA}final_pl_{mi}", [])
                if not edited_pl:
                    st.warning(f"⏭️ {mcode} skipped (no prices to apply)")
                    continue
                raw = mod.get("raw") or {}
                translations = raw.get("translations") or {"EN": {"name": mcode}}
                op_days = raw.get("operationalDays") or list(WEEKDAY_NAMES)
                try:
                    opt = ContractClosedTourOptionVO(
                        code=mcode,
                        operationalDays=op_days,
                        stopSales=raw.get("stopSales") or [],
                        priceList=edited_pl,
                        translations={
                            lang: OptionTranslation(
                                name=(v.get("name") if isinstance(v, dict) else mcode) or mcode,
                                remarks=(v.get("remarks") if isinstance(v, dict) else None),
                            )
                            for lang, v in translations.items()
                        },
                        onRequest=raw.get("onRequest", True),
                        quantityPerDay=raw.get("quantityPerDay") or 99,
                        useAdditionalOnRequestQuota=raw.get("useAdditionalOnRequestQuota") or False,
                    )
                    payload = opt.dict()
                except Exception as e:
                    st.error(f"❌ {mcode}: payload error — {e}")
                    any_error = True
                    continue

                with st.spinner(f"Updating {mcode}…"):
                    try:
                        resp = client.update_closed_tour_option(supplier_id, provider_code, payload)
                        if isinstance(resp, dict) and "error" in resp:
                            st.error(f"❌ {mcode}: {resp.get('message') or resp}")
                            any_error = True
                        else:
                            st.success(f"✅ {mcode} updated")
                    except Exception as e:
                        st.error(f"❌ {mcode}: {e}")
                        any_error = True

        if not any_error:
            st.balloons()
            st.success("✅ Full audit complete — all changes saved to Travel Compositor.")
        else:
            st.error("Some updates failed. Check the errors above.")

        if st.button("🔁 Audit another tour", key=f"{_FA}restart"):
            for k in list(st.session_state.keys()):
                if k.startswith("cta_"):
                    del st.session_state[k]
            st.rerun()


# ── DEPRECATED: replaced by render_ct_modality_price_review ───────────────────
def _render_doc_compare(client):
    """
    Two-phase ClosedTour audit with accept/reject per price field.

    Phase A: enter tour code + document → AI extracts prices per modality.
    Phase B: for each modality, show TC vs document side by side.
             Each differing price row has two buttons:
             [Keep TC value]  [Use document value (€X)]
    After all modalities reviewed → Apply accepted changes to TC.
    """
    from document_reader import extract_raw_text
    from ai_extractor import extract_modality_data
    from builder import normalize_price_list, fix_touching_season_boundaries

    # ── Phase A: input ─────────────────────────────────────────────────────────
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

            raw_name = (live_opt.get("translations") or {}).get("EN") or {}
            mname = (raw_name.get("name") if isinstance(raw_name, dict) else None) or mcode
            _nights_str = str(nights) if nights else "unknown"
            hint = (
                f"Extract prices ONLY for modality '{mname}' (code: {mcode}, tour: {tour_code_input}). "
                f"Focus on per-person occupancy prices (single/double/triple/quadruple).\n\n"
                f"CRITICAL — MULTIPLE DURATION COLUMNS: If the document has columns for different "
                f"durations (e.g. '4 nights' and '3 nights'), use ONLY the {_nights_str}-night column. "
                f"Each date range must appear EXACTLY ONCE in the price_list.\n\n"
                f"CRITICAL — PER-NIGHT PRICING: This tour is {_nights_str} nights. "
                f"If document states 'per night', multiply every price by {_nights_str}.\n\n"
                f"CRITICAL — CABIN PRICING: Single cabin rate → singlePrice. "
                f"Double cabin rate ÷ 2 → doublePrice. "
                f"If no triple/quadruple cabin, set those to 0."
            )
            try:
                ai_raw = extract_modality_data(doc_text, human_hint=hint, tour_nights=nights)
                ai_pl = normalize_price_list(
                    fix_touching_season_boundaries(ai_raw.get("price_list") or []),
                    tour.get("currency") or "EUR"
                )
                ai_err = None
            except Exception as e:
                ai_pl = []
                ai_err = str(e)
            results.append({
                "mcode": mcode, "mname": mname,
                "live_opt": live_opt, "ai_pl": ai_pl, "ai_err": ai_err,
            })
            prog.progress((idx + 1) / max(len(modality_codes), 1))
        prog.empty()

        st.session_state[f"{_KEY}dc_results"] = results
        st.session_state[f"{_KEY}dc_tour_code"] = tour_code_input
        st.session_state[f"{_KEY}dc_tour"] = tour
        st.session_state[f"{_KEY}dc_sid"] = sid
        st.session_state[f"{_KEY}dc_decisions"] = {}
        st.rerun()

    # ── Phase B: review ────────────────────────────────────────────────────────
    results = st.session_state[f"{_KEY}dc_results"]
    shown_code = st.session_state.get(f"{_KEY}dc_tour_code", "")
    tour = st.session_state.get(f"{_KEY}dc_tour", {})
    sid = st.session_state.get(f"{_KEY}dc_sid")
    decisions = st.session_state.setdefault(f"{_KEY}dc_decisions", {})

    tour_name = (tour.get("name") or
                 (tour.get("datasheets") or {}).get("EN", {}).get("name") or shown_code)
    nights = tour.get("nights") or "?"
    currency = tour.get("currency") or "EUR"

    st.markdown(
        f"<div style='background:#f5f5f5;border-radius:8px;padding:12px 16px;margin-bottom:4px'>"
        f"<b style='font-size:16px'>{shown_code} — {tour_name}</b>"
        f"&ensp;<span style='color:#666'>{nights} nights · {currency}</span>"
        f"</div>",
        unsafe_allow_html=True,
    )
    st.caption("🟢 Green = matches TC.  🟡 Amber = differs — accept or reject each change below.")

    any_pending = False
    any_changes = False

    for r in results:
        mcode = r["mcode"]
        mname = r.get("mname") or mcode
        live_pl = r["live_opt"].get("priceList") or []
        ai_pl = r.get("ai_pl") or []
        ai_err = r.get("ai_err")

        # Build a lookup: live prices by (startDate, occ)
        live_by_date = {}
        for entry in live_pl:
            sd = entry.get("startDate") or ""
            ed = entry.get("endDate") or ""
            live_by_date[(sd, ed)] = entry

        # Collect findings: match / mismatch / new
        findings = []
        for ai_entry in ai_pl:
            sd = ai_entry.get("startDate") or ""
            ed = ai_entry.get("endDate") or ""
            sname = ai_entry.get("name") or f"{sd}–{ed}"
            live_entry = live_by_date.get((sd, ed))
            for occ in _OCC:
                ai_val = _get_live_price(ai_entry, occ)
                tc_val = _get_live_price(live_entry, occ) if live_entry else None
                if ai_val is None:
                    continue
                if tc_val is None:
                    status = "new"
                elif round(tc_val) == round(ai_val):
                    status = "match"
                else:
                    status = "mismatch"
                findings.append({
                    "sd": sd, "ed": ed, "sname": sname, "occ": occ,
                    "tc_val": tc_val, "ai_val": ai_val, "status": status,
                })

        n_match = sum(1 for f in findings if f["status"] == "match")
        n_diff = sum(1 for f in findings if f["status"] in ("mismatch", "new"))
        icon = "✅" if not n_diff and not ai_err else ("⚠️" if n_diff else "❌")

        with st.expander(
            f"{icon} **{mcode}** — {mname}  "
            f"({'no differences' if not n_diff else f'{n_diff} difference(s), {n_match} match(es)'})",
            expanded=bool(n_diff or ai_err),
        ):
            if ai_err:
                st.warning(f"AI error: {ai_err}")

            if not findings and not ai_err:
                st.info("No prices extracted from document for this modality.")
                continue

            # Group by season
            seasons_seen = []
            by_season = {}
            for f in findings:
                key = (f["sd"], f["ed"], f["sname"])
                if key not in by_season:
                    by_season[key] = []
                    seasons_seen.append(key)
                by_season[key].append(f)

            for (sd, ed, sname) in seasons_seen:
                st.markdown(
                    f"<div style='margin:10px 0 4px;font-weight:600;color:#333'>"
                    f"{sname} &nbsp;<span style='font-weight:400;color:#888;font-size:13px'>"
                    f"({sd} → {ed})</span></div>",
                    unsafe_allow_html=True,
                )

                for f in by_season[(sd, ed, sname)]:
                    occ = f["occ"]
                    tc_val = f["tc_val"]
                    ai_val = f["ai_val"]
                    status = f["status"]
                    dkey = f"{mcode}|{sd}|{occ}"

                    if status == "match":
                        st.markdown(
                            f"<div style='background:#e8f5e9;border-radius:4px;"
                            f"padding:5px 12px;margin:2px 0;font-size:14px'>"
                            f"✅ <b>{_OCC_LABEL[occ]}</b>: {_fmt_price(tc_val)}</div>",
                            unsafe_allow_html=True,
                        )
                    else:
                        decision = decisions.get(dkey)
                        if decision == "tc":
                            st.markdown(
                                f"<div style='background:#e8f5e9;border-radius:4px;"
                                f"padding:5px 12px;margin:2px 0;font-size:14px'>"
                                f"✓ <b>{_OCC_LABEL[occ]}</b>: keeping TC {_fmt_price(tc_val)}"
                                f"&nbsp;<span style='color:#888'>(document: {_fmt_price(ai_val)})</span>"
                                f"</div>",
                                unsafe_allow_html=True,
                            )
                        elif decision == "doc":
                            st.markdown(
                                f"<div style='background:#e3f2fd;border-radius:4px;"
                                f"padding:5px 12px;margin:2px 0;font-size:14px'>"
                                f"↩ <b>{_OCC_LABEL[occ]}</b>: will update "
                                f"TC {_fmt_price(tc_val)} → {_fmt_price(ai_val)}"
                                f"</div>",
                                unsafe_allow_html=True,
                            )
                            any_changes = True
                        else:
                            any_pending = True
                            new_lbl = "(new — not in TC)" if status == "new" else ""
                            st.markdown(
                                f"<div style='background:#fff8e1;border-left:3px solid #ffc107;"
                                f"border-radius:4px;padding:5px 12px;margin:2px 0;font-size:14px'>"
                                f"⚠️ <b>{_OCC_LABEL[occ]}</b>: "
                                f"TC&nbsp;{_fmt_price(tc_val)} &nbsp;→&nbsp; "
                                f"Doc&nbsp;{_fmt_price(ai_val)}&nbsp;{new_lbl}"
                                f"</div>",
                                unsafe_allow_html=True,
                            )
                            c1, c2 = st.columns(2)
                            with c1:
                                if st.button(f"Keep TC ({_fmt_price(tc_val)})",
                                             key=f"dc_keep_{dkey}"):
                                    decisions[dkey] = "tc"
                                    st.rerun()
                            with c2:
                                if st.button(f"Use document ({_fmt_price(ai_val)})",
                                             key=f"dc_use_{dkey}"):
                                    decisions[dkey] = "doc"
                                    st.rerun()

    st.markdown("---")

    if any_pending:
        st.warning("Review all differences above before applying.")
    elif any_changes:
        st.info("Ready to apply accepted changes to TC.")
        if st.button("✅ Apply accepted changes to TC", type="primary",
                     key=f"{_KEY}dc_apply"):
            _apply_doc_compare_changes(client, results, decisions, sid, shown_code,
                                       tour.get("providerCode") or shown_code, currency)
    else:
        st.success("All prices reviewed — no changes to apply.")

    if st.button("🔄 Check a different tour", key=f"{_KEY}dc_reset"):
        for k in list(st.session_state.keys()):
            if k.startswith(f"{_KEY}dc_"):
                del st.session_state[k]
        st.rerun()


def _apply_doc_compare_changes(client, results, decisions, sid, tour_code, provider_code, currency):
    from schemas import ContractClosedTourOptionVO, OptionTranslation
    from builder import WEEKDAY_NAMES
    from app_helpers import _map_fetched_option_to_data

    any_error = False
    for r in results:
        mcode = r["mcode"]
        live_opt = r["live_opt"]
        ai_pl = r.get("ai_pl") or []

        # Rebuild price list: apply "doc" decisions
        live_pl = live_opt.get("priceList") or []
        # Index live by (startDate, endDate)
        live_by_date = {(e.get("startDate"), e.get("endDate")): e for e in live_pl}

        # Build updated list: start from live, apply "doc" decisions for mismatches,
        # and add new seasons from document if accepted
        updated_pl = [dict(e) for e in live_pl]
        updated_by_date = {(e.get("startDate"), e.get("endDate")): e for e in updated_pl}

        for ai_entry in ai_pl:
            sd = ai_entry.get("startDate")
            ed = ai_entry.get("endDate")
            for occ in _OCC:
                dkey = f"{mcode}|{sd}|{occ}"
                if decisions.get(dkey) == "doc":
                    ai_val = _get_live_price(ai_entry, occ)
                    if ai_val is None:
                        continue
                    if (sd, ed) in updated_by_date:
                        entry = updated_by_date[(sd, ed)]
                        if "price" not in entry:
                            entry["price"] = {}
                        entry["price"][occ] = {"amount": ai_val, "currencyCode": currency}
                    else:
                        # New season from document
                        new_entry = dict(ai_entry)
                        new_entry["price"] = {occ: {"amount": ai_val, "currencyCode": currency}}
                        updated_pl.append(new_entry)
                        updated_by_date[(sd, ed)] = new_entry

        translations = live_opt.get("translations") or {"EN": {"name": mcode}}
        op_days = live_opt.get("operationalDays") or list(WEEKDAY_NAMES)
        try:
            opt = ContractClosedTourOptionVO(
                code=mcode,
                operationalDays=op_days,
                stopSales=live_opt.get("stopSales") or [],
                priceList=updated_pl,
                translations={
                    lang: OptionTranslation(
                        name=(v.get("name") if isinstance(v, dict) else mcode) or mcode,
                        remarks=(v.get("remarks") if isinstance(v, dict) else None)
                    )
                    for lang, v in translations.items()
                },
                onRequest=live_opt.get("onRequest") or False,
                quantityPerDay=live_opt.get("quantityPerDay") or 99,
                useAdditionalOnRequestQuota=live_opt.get("useAdditionalOnRequestQuota") or False,
            )
            payload = opt.dict()
        except Exception as e:
            st.error(f"❌ {mcode}: payload error — {e}")
            any_error = True
            continue

        with st.spinner(f"Updating {mcode}…"):
            try:
                resp = client.update_closed_tour_option(sid, provider_code, payload)
                if isinstance(resp, dict) and "error" in resp:
                    st.error(f"❌ {mcode}: {resp.get('message') or resp}")
                    any_error = True
                else:
                    st.success(f"✅ {mcode} updated successfully")
            except Exception as e:
                st.error(f"❌ {mcode}: {e}")
                any_error = True

    if not any_error:
        st.balloons()


# ── Main render ────────────────────────────────────────────────────────────────

def render_closedtour_audit(client):
    """Hub: find tour → choose action (Add modality / Update prices / Full audit)."""
    from flows.ct_modality_price_review import render_ct_modality_price_review

    st.subheader("ClosedTour — Tour Hub")
    st.caption(f"Build: `{MODULE_BUILD}`")

    _HUB = "cta_hub_"

    def _hs(key, default=None):
        return st.session_state.get(f"{_HUB}{key}", default)

    # Legacy goto_price_review flag (from older code paths)
    if st.session_state.get(f"{_KEY}goto_price_review"):
        render_ct_modality_price_review(client)
        return

    # If ctpr action already pre-loaded by hub, hand off immediately
    if _hs("ctpr_preloaded") and _hs("action") in ("add_option", "update_prices"):
        render_ct_modality_price_review(client)
        return

    # Hub Step 1: find the tour
    hub_step = _hs("step", 1)

    if hub_step == 1:
        st.markdown("Enter a tour code to get started.")
        tc_input = st.text_input("Tour code", value=_hs("tour_code_input", ""),
                                  key=f"{_HUB}tc_input", placeholder="e.g. TOUR123")
        if st.button("🔍 Find tour", type="primary",
                     disabled=not tc_input.strip(), key=f"{_HUB}find"):
            with st.spinner("Searching all suppliers…"):
                result = _find_tour_across_suppliers(client, tc_input.strip().upper())
            if not result:
                st.error(f"Tour code **{tc_input.strip()}** not found in any Momira supplier.")
                return
            st.session_state[f"{_HUB}step"] = 2
            st.session_state[f"{_HUB}tour_code"] = result["code"]
            st.session_state[f"{_HUB}supplier_id"] = result["supplier_id"]
            st.session_state[f"{_HUB}supplier_name"] = result["supplier_name"]
            st.session_state[f"{_HUB}fetched"] = result["tour"]
            st.session_state[f"{_HUB}tour_code_input"] = tc_input.strip().upper()
            st.session_state[f"{_HUB}ctpr_preloaded"] = False
            st.session_state[f"{_HUB}action"] = None
            st.rerun()
        return

    # Hub Step 2: show tour summary + action buttons
    tour_code = _hs("tour_code")
    supplier_id = _hs("supplier_id")
    supplier_name = _hs("supplier_name", "")
    fetched = _hs("fetched") or {}
    mcodes = fetched.get("modalityCodes") or []
    nights = fetched.get("nights") or "?"
    currency = fetched.get("currency") or "EUR"
    min_pax = fetched.get("minPax") or 1
    max_pax = fetched.get("maxPax") or 4
    provider_code = fetched.get("providerCode") or tour_code
    name = fetched.get("name") or tour_code
    start_t = fetched.get("startTime") or "—"
    end_t = fetched.get("endTime") or "—"

    # Tour summary card
    st.markdown(f"### {tour_code} — {name}")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Supplier", supplier_name or supplier_id)
    c2.metric("Nights", nights)
    c3.metric("Start", start_t)
    c4.metric("End", end_t)
    c5.metric("Currency", currency)
    if mcodes:
        st.caption(f"Modalities: {', '.join(f'`{m}`' for m in mcodes)}")
    else:
        st.caption("No modalities yet.")

    basic_issues = _audit_basic_info(fetched)
    if basic_issues:
        with st.expander("⚠️ Basic info issues", expanded=False):
            for iss in basic_issues:
                st.warning(iss)

    st.markdown("---")

    def _clear_ctpr():
        for k in list(st.session_state.keys()):
            if k.startswith("ctpr_"):
                del st.session_state[k]

    def _preload_ctpr(step, force_action=None):
        _clear_ctpr()
        st.session_state.ctpr_step = step
        st.session_state.ctpr_supplier_id = supplier_id
        st.session_state.ctpr_supplier_name = supplier_name
        st.session_state.ctpr_tour_code_input = tour_code
        st.session_state.ctpr_tour_code = tour_code
        st.session_state.ctpr_provider_code = provider_code
        st.session_state.ctpr_nights = nights
        st.session_state.ctpr_currency = currency
        st.session_state.ctpr_modality_codes = mcodes
        st.session_state.ctpr_fetched_tour = fetched
        st.session_state.ctpr_max_pax = max_pax
        st.session_state.ctpr_min_pax = min_pax
        if force_action:
            st.session_state.ctpr_force_action = force_action

    col_a, col_b, col_c, col_d = st.columns(4)

    if col_a.button("➕ Add new modality", use_container_width=True, key=f"{_HUB}add"):
        _preload_ctpr(step=1, force_action="add_option")
        st.session_state[f"{_HUB}ctpr_preloaded"] = True
        st.session_state[f"{_HUB}action"] = "add_option"
        st.rerun()

    if col_b.button("💶 Update modality prices", use_container_width=True,
                    disabled=not mcodes, key=f"{_HUB}update"):
        _preload_ctpr(step=2)
        st.session_state[f"{_HUB}ctpr_preloaded"] = True
        st.session_state[f"{_HUB}action"] = "update_prices"
        st.rerun()

    if col_c.button("🔍 Full audit (info + prices)", use_container_width=True,
                    type="primary", key=f"{_HUB}full"):
        for k in list(st.session_state.keys()):
            if k.startswith("cta_fa_"):
                del st.session_state[k]
        st.session_state[f"{_HUB}action"] = "full_audit"
        st.rerun()

    if col_d.button("🔄 Different tour", use_container_width=True, key=f"{_HUB}reset"):
        for k in list(st.session_state.keys()):
            if k.startswith("cta_"):
                del st.session_state[k]
        st.rerun()

    action = _hs("action")

    if action == "add_option" and _hs("ctpr_preloaded"):
        st.markdown("---")
        render_ct_modality_price_review(client)
        return

    if action == "update_prices" and _hs("ctpr_preloaded"):
        st.markdown("---")
        render_ct_modality_price_review(client)
        return

    if action == "full_audit":
        st.markdown("---")
        _render_full_audit(client, supplier_id, tour_code, fetched)
