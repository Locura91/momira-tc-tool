"""
ClosedTour Modality Price Review flow.

Supplier → Tour code → Document → AI extracts prices per modality → Review → Apply.

The human selects a supplier, enters the ClosedTour code, uploads a supplier
contract document, and the AI extracts proposed prices for each live modality.
The human reviews the AI proposal (and can correct it) before applying to TC.
"""
import os
import tempfile
import streamlit as st

FLOW_BUILD = "2026-12-01-deploy"

# ── Session-state helpers ──────────────────────────────────────────────────────

def _s(key, default=None):
    return st.session_state.get(key, default)

def _reset():
    for k in list(st.session_state.keys()):
        if k.startswith("ctpr_") or k == "cta_goto_price_review":
            del st.session_state[k]
    st.rerun()


# ── Price display helpers ──────────────────────────────────────────────────────

_OCC_KEYS = ("singlePrice", "doublePrice", "triplePrice", "quadruplePrice")
_OCC_LABELS = {"singlePrice": "Single", "doublePrice": "Double",
                "triplePrice": "Triple", "quadruplePrice": "Quadruple"}


def _price_from_row(row, occ_key):
    """Extract a numeric price from a price_list row for a given occupancy key."""
    p = (row.get("price") or {}).get(occ_key)
    if isinstance(p, dict):
        return p.get("amount")
    if isinstance(p, (int, float)):
        return p
    return None


def _render_price_list_readonly(price_list, label="Current TC prices"):
    """Display a price_list read-only."""
    if not price_list:
        st.caption(f"_{label}: none defined_")
        return
    st.caption(label)
    from datetime import date as _date
    today = _date.today().isoformat()
    for entry in price_list:
        s, e = entry.get("startDate", "?"), entry.get("endDate", "?")
        expired = e != "?" and e < today
        icon = "🔴" if expired else "🟢"
        prices = "  |  ".join(
            f"{_OCC_LABELS[k]}: **{_price_from_row(entry, k) if _price_from_row(entry, k) is not None else 'N/A'}**"
            for k in _OCC_KEYS
        )
        st.markdown(f"{icon} {entry.get('name') or 'Season'} ({s} → {e}):  {prices}")
        if expired:
            st.caption(f"⚠️ Expired {e}")


# ── Main render function ───────────────────────────────────────────────────────

def render_ct_modality_price_review(client, force_action=None):
    from app_helpers import momira_active_suppliers, _map_fetched_option_to_data, _fetch_url_text_safe
    from document_reader import extract_raw_text
    from ai_extractor import extract_modality_data
    from builder import normalize_price_list, fix_touching_season_boundaries, WEEKDAY_NAMES
    from schemas import ContractClosedTourOptionVO, OptionTranslation

    st.caption(f"Flow build: `{FLOW_BUILD}`")

    # Persist force_action across reruns
    if force_action is not None:
        st.session_state["ctpr_force_action"] = force_action
    _force_add = st.session_state.get("ctpr_force_action") == "add_option"

    # ── Back / reset ───────────────────────────────────────────────────────────
    if st.button("🔙 Start over", key="ctpr_reset"):
        _reset()

    step = _s("ctpr_step", 1)

    # ══════════════════════════════════════════════════════════════════════════
    # STEP 1 — Tour code (supplier auto-resolved)
    # ══════════════════════════════════════════════════════════════════════════
    if step == 1:
        st.subheader("Step 1 — Enter ClosedTour code")

        tour_code = st.text_input("ClosedTour code",
                                   value=_s("ctpr_tour_code_input", ""),
                                   key="ctpr_tour_code_input",
                                   placeholder="e.g. PIK-2")

        if st.button("🔍 Find tour in TC", type="primary", disabled=not tour_code.strip(), key="ctpr_fetch_tour"):
            from flows.closedtour_audit import _find_tour_across_suppliers
            with st.spinner(f"Searching all suppliers for **{tour_code.strip()}**…"):
                sid, fetched = _find_tour_across_suppliers(client, tour_code.strip())

            if not fetched:
                st.error(f"Tour code **{tour_code.strip()}** not found in any Momira supplier.")
            else:
                mcodes = fetched.get("modalityCodes") or []
                if not mcodes and not _force_add:
                    st.warning("Tour found but has no modality codes — nothing to review.")
                else:
                    st.session_state.ctpr_supplier_id = str(sid)
                    st.session_state.ctpr_supplier_name = str(sid)
                    st.session_state.ctpr_fetched_tour = fetched
                    st.session_state.ctpr_tour_code = tour_code.strip()
                    st.session_state.ctpr_provider_code = fetched.get("providerCode") or tour_code.strip()
                    st.session_state.ctpr_nights = fetched.get("nights")
                    st.session_state.ctpr_currency = fetched.get("currency") or "EUR"
                    st.session_state.ctpr_modality_codes = mcodes
                    st.session_state.ctpr_min_pax = fetched.get("minPax") or 1
                    st.session_state.ctpr_max_pax = fetched.get("maxPax") or 4
                    st.rerun()

        if _s("ctpr_fetched_tour"):
            ft = _s("ctpr_fetched_tour")
            mcodes = _s("ctpr_modality_codes", [])
            if _force_add:
                st.success(f"✅ Found: **{ft.get('name') or tour_code}**")
                st.caption(f"Nights: {ft.get('nights') or '?'}  |  Currency: {ft.get('currency') or '?'}  |  Supplier: {_s('ctpr_supplier_id') or '?'}  |  Existing modalities: {', '.join(mcodes) or 'none'}")
                new_mcode = st.text_input(
                    "New modality code",
                    key="ctpr_new_mcode_input",
                    placeholder="e.g. BV-2 Standard 27/28",
                ).strip()
                if st.button("➡️ Continue to document upload", type="primary",
                             key="ctpr_step1_cont", disabled=not new_mcode):
                    st.session_state.ctpr_modality_codes = [new_mcode]
                    st.session_state.ctpr_add_new_mcode = new_mcode
                    st.session_state.ctpr_step = 2
                    st.rerun()
            else:
                st.success(f"✅ Found: **{ft.get('name') or tour_code}**  |  {len(mcodes)} modality/modalities: `{'`, `'.join(mcodes)}`")
                st.caption(f"Nights: {ft.get('nights') or '?'}  |  Currency: {ft.get('currency') or '?'}  |  Supplier: {_s('ctpr_supplier_id') or '?'}")

                if st.button("➡️ Continue to document upload", type="primary", key="ctpr_step1_cont"):
                    st.session_state.ctpr_step = 2
                    st.rerun()
        return

    # ══════════════════════════════════════════════════════════════════════════
    # STEP 2 — Document upload
    # ══════════════════════════════════════════════════════════════════════════
    if step == 2:
        supplier_id = _s("ctpr_supplier_id")
        tour_code = _s("ctpr_tour_code")
        st.subheader("Step 2 — Upload pricing document")
        st.caption(f"Tour: **{tour_code}** · "
                   f"Modalities: `{'`, `'.join(_s('ctpr_modality_codes', []))}`")

        url = st.text_input("Document URL (optional)", value="", key="ctpr_doc_url",
                             placeholder="https://…")
        uploaded = st.file_uploader("Or upload a file (PDF, Word, Excel, …)",
                                     key="ctpr_doc_upload",
                                     accept_multiple_files=False)

        if st.button("🔎 Extract text & continue", type="primary",
                     disabled=not (url.strip() or uploaded), key="ctpr_extract"):
            combined = []
            with st.spinner("Reading document…"):
                if url.strip():
                    text, err = _fetch_url_text_safe(url.strip())
                    if text:
                        combined.append(f"--- SOURCE: WEB PAGE ({url.strip()}) ---\n{text}")
                    else:
                        st.warning(f"Could not fetch URL: {err}")
                if uploaded:
                    suffix = os.path.splitext(uploaded.name)[1]
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp.write(uploaded.getbuffer())
                        tmp_path = tmp.name
                    doc_text = extract_raw_text(tmp_path)
                    combined.append(f"--- SOURCE: UPLOADED DOCUMENT ({uploaded.name}) ---\n{doc_text}")

            if not combined:
                st.error("No text could be extracted. Try a different document or URL.")
                return

            st.session_state.ctpr_raw_text = "\n\n".join(combined)
            st.session_state.ctpr_step = 3
            st.rerun()
        return

    # ══════════════════════════════════════════════════════════════════════════
    # STEP 3 — AI extraction + review
    # ══════════════════════════════════════════════════════════════════════════
    if step == 3:
        supplier_id = _s("ctpr_supplier_id")
        tour_code = _s("ctpr_tour_code")
        provider_code = _s("ctpr_provider_code") or tour_code
        mcodes = _s("ctpr_modality_codes", [])
        nights = _s("ctpr_nights")
        currency = _s("ctpr_currency", "EUR")
        min_pax = _s("ctpr_min_pax", 1)
        max_pax = _s("ctpr_max_pax", 4)
        raw_text = _s("ctpr_raw_text", "")
        # Occupancy slots to show, limited by maxPax (1→single only … 4+→all four)
        _active_occ = _OCC_KEYS[:min(max(max_pax, 1), 4)]

        st.subheader("Step 3 — Review proposed prices")
        st.caption(f"Tour: **{tour_code}** · Currency: **{currency}**")

        # ── Fetch live modalities (cached) ─────────────────────────────────
        _add_new_mcode = _s("ctpr_add_new_mcode")
        if not _s("ctpr_live_mods"):
            live_mods = []
            if _add_new_mcode:
                # Adding a brand-new modality — no live data to fetch
                live_mods.append({"code": _add_new_mcode, "raw": {}, "data": {}, "is_new": True})
            else:
                with st.spinner(f"Fetching {len(mcodes)} live modality/modalities from TC…"):
                    for mcode in mcodes:
                        try:
                            opt = client.get_closed_tour_option(supplier_id, provider_code, mcode)
                            if opt and isinstance(opt, dict) and "error" not in opt:
                                live_mods.append({"code": mcode, "raw": opt,
                                                  "data": _map_fetched_option_to_data(opt)})
                            else:
                                live_mods.append({"code": mcode, "raw": {}, "data": {}, "error": str(opt)})
                        except Exception as e:
                            live_mods.append({"code": mcode, "raw": {}, "data": {}, "error": str(e)})
            st.session_state.ctpr_live_mods = live_mods

        # ── Run AI extraction (cached) ─────────────────────────────────────
        if not _s("ctpr_ai_done"):
            ai_results = []
            for mod in _s("ctpr_live_mods", []):
                mcode = mod["code"]
                raw_name = (mod.get("raw") or {}).get("translations", {}).get("EN", {})
                if isinstance(raw_name, dict):
                    mname = raw_name.get("name") or mcode
                else:
                    mname = mcode
                _nights_str = str(nights) if nights else "unknown"
                hint = (
                    f"Extract prices ONLY for the modality named '{mname}' (code: {mcode}). "
                    f"If the document lists prices for multiple modalities or service types, "
                    f"only return the ones for this specific modality.\n\n"
                    f"CRITICAL — MULTIPLE DURATION COLUMNS: If the document has columns for different "
                    f"durations (e.g. '4 nights' and '3 nights'), you MUST use ONLY the {_nights_str}-night "
                    f"column. Do NOT create separate price_list rows for each duration column. "
                    f"Each date range must appear EXACTLY ONCE in the price_list. "
                    f"If you are unsure which column matches, pick the one closest to {_nights_str} nights.\n\n"
                    f"CRITICAL — PER-NIGHT PRICING: This tour is {_nights_str} nights. "
                    f"If the document states prices as 'per night' or 'per unit per night', "
                    f"you MUST multiply every price by {_nights_str} before entering it. "
                    f"Example: $1500/night × {_nights_str} nights = ${1500 * int(nights) if nights else '?'} total. "
                    f"The final numbers in price_list must be the TOTAL STAY price, never the nightly rate.\n\n"
                    f"CRITICAL — CABIN/ROOM OCCUPANCY MAPPING: If this is a cruise or hotel and the "
                    f"document lists prices by CABIN TYPE (e.g. 'Single Cabin', 'Double Cabin') rather "
                    f"than by group size:\n"
                    f"  - 'Single Cabin' rate → singlePrice (this is already a per-person price for 1 person)\n"
                    f"  - 'Double Cabin' rate → divide by 2 to get the per-person doublePrice "
                    f"(a double cabin price covers 2 people, so per-person = cabin total / 2)\n"
                    f"  - If the document does NOT list a Triple or Quadruple cabin type, set "
                    f"triplePrice=0 and quadruplePrice=0. NEVER copy the double cabin price into "
                    f"triple or quadruple just because those fields exist.\n\n"
                    f"Apply both rules together: multiply by nights AND divide cabin rates by occupancy.\n\n"
                    f"CRITICAL — PAX-TIER MAPPING RULE: Travel Compositor stores ONE price_list entry "
                    f"per season (date range), with 4 occupancy slots (singlePrice/doublePrice/triplePrice/"
                    f"quadruplePrice). The document shows prices by group size — '2 Pax', '3-4 Pax', "
                    f"'5-9 Pax' etc. Map them to occupancy slots as follows:\n"
                    f"  - 2-pax rate → doublePrice ONLY (do NOT put it in singlePrice/triple/quad)\n"
                    f"  - 3-pax rate → triplePrice ONLY\n"
                    f"  - 4-pax rate → quadruplePrice ONLY\n"
                    f"  - 5+ pax tier → informational only, do not create a row for it\n"
                    f"Create ONE entry per date range (not one per pax tier). "
                    f"NEVER copy the same price into all 4 slots — each slot must have its own value.\n\n"
                    f"CRITICAL — SINGLE PRICE RULE (minPax={min_pax}): "
                    + (
                        f"singlePrice = doublePrice × {min_pax}. "
                        f"Example: doublePrice=339 → singlePrice={339*min_pax}. "
                        f"Never set singlePrice equal to doublePrice."
                        if min_pax >= 2 else
                        f"minPax=1: singlePrice from document if stated, else equal to doublePrice."
                    ) +
                    f"\n\nCHILD PRICES: For each occupancy slot extract the child price as an absolute "
                    f"amount (same currency as adult). Store as singleChildPrice, doubleChildPrice, "
                    f"tripleChildPrice, quadrupleChildPrice inside the price object. "
                    f"Rules: (1) document states child price directly → use it; "
                    f"(2) document states child discount % (e.g. '20% off') → childPrice = adultPrice × (1 − discount/100); "
                    f"(3) no child info → childPrice = adultPrice. NEVER leave child prices null."
                )
                with st.spinner(f"AI extracting prices for modality **{mcode}**…"):
                    try:
                        result = extract_modality_data(raw_text, human_hint=hint, tour_nights=nights)
                        ai_results.append({"code": mcode, "data": result, "error": None})
                    except Exception as e:
                        ai_results.append({"code": mcode, "data": {}, "error": str(e)})
            st.session_state.ctpr_ai_results = ai_results
            st.session_state.ctpr_ai_done = True
            st.rerun()

        live_mods = _s("ctpr_live_mods", [])
        ai_results = _s("ctpr_ai_results", [])
        ai_by_code = {r["code"]: r for r in ai_results}

        all_ready = True

        for mi, mod in enumerate(live_mods):
            mcode = mod["code"]
            merr = mod.get("error")
            ai = ai_by_code.get(mcode, {})
            ai_data = ai.get("data") or {}
            ai_err = ai.get("error")

            _mod_is_new = mod.get("is_new", False)
            _expander_label = (
                f"New modality: **{mcode}**" if _mod_is_new
                else f"Modality: **{mcode}**" + (" ⚠️" if merr or ai_err else "")
            )
            with st.expander(_expander_label, expanded=True):
                if merr and not _mod_is_new:
                    st.error(f"Could not load live modality from TC: {merr}")
                    all_ready = False
                    continue
                if ai_err:
                    st.warning(f"AI extraction failed for `{mcode}`: {ai_err}. {'No proposal available.' if not _mod_is_new else ''}")

                # ── Live prices (read-only) — skip for brand-new modalities ──
                live_pl = mod["data"].get("price_list") or []
                if _mod_is_new:
                    st.info("🆕 This is a new modality — no existing prices in TC.")
                else:
                    _render_price_list_readonly(live_pl, label="Current TC prices (read-only)")

                st.markdown("---")

                # ── AI-proposed price_list (editable) ──────────────────────
                # IMPORTANT: collapse pax-tier rows FIRST, then fix season boundaries.
                # fix_touching_season_boundaries must NOT run before collapse because it
                # adjusts end dates on rows with identical date ranges, which breaks grouping.
                import re as _re

                def _pax_count_from_name(name):
                    if not name:
                        return None
                    m = _re.match(r'^\s*(\d+)\s*(?:-\s*\d+\s*)?(?:pax|packs?|person|people|guests?)?',
                                  name.strip(), _re.IGNORECASE)
                    return int(m.group(1)) if m else None

                # Maps pax count → TC occupancy field
                _PAX_TO_OCC = {1: "singlePrice", 2: "doublePrice", 3: "triplePrice", 4: "quadruplePrice"}

                # Step 1: normalize structure (currency, field names) but NOT dates
                ai_pl_normalized = normalize_price_list(ai_data.get("price_list") or [], currency)

                # Service-type keywords → separate modality in TC, skip from pax collapse
                _SERVICE_TYPE_RE = _re.compile(
                    r'seat.?in.?coach|coach|deluxe|standard|private|sharing|group|vip|economy|'
                    r'cabin|suite|class|tier',
                    _re.IGNORECASE,
                )

                def _is_service_type_row(name):
                    """True if row name identifies a service variant (not a pax count)."""
                    if not name:
                        return False
                    return bool(_SERVICE_TYPE_RE.search(name)) and _pax_count_from_name(name) is None

                # Step 2: group by (startDate, endDate) and collapse pax-tier rows → one row per season
                _range_groups = {}
                _service_type_rows_skipped = []
                for _row in ai_pl_normalized:
                    rname = _row.get("name") or ""
                    if _is_service_type_row(rname):
                        _service_type_rows_skipped.append(rname)
                        continue  # service variants = separate modalities, skip entirely
                    _key = (_row.get("startDate"), _row.get("endDate"))
                    _range_groups.setdefault(_key, []).append(_row)

                ai_pl_pre_fix = []
                _collapsed_note = False
                _dup_removed = []
                for (_sd, _ed), _rows in _range_groups.items():
                    _pax_counts_in_group = [_pax_count_from_name(r.get("name")) for r in _rows]
                    _has_pax_tiers = any(p is not None for p in _pax_counts_in_group)

                    if _has_pax_tiers:
                        # Collapse all pax rows into ONE occupancy row
                        _collapsed_note = True
                        _merged_price = {}
                        for _row, _pc in zip(_rows, _pax_counts_in_group):
                            _p = _row.get("price") or {}
                            if _pc and _pc in _PAX_TO_OCC and _pc <= 4:
                                _occ = _PAX_TO_OCC[_pc]
                                # Take first non-zero value across any slot
                                _v = _p.get(_occ)
                                _amt = (_v.get("amount") if isinstance(_v, dict) else _v) or 0.0
                                if _amt == 0.0:
                                    for _ok in _OCC_KEYS:
                                        _vv = _p.get(_ok)
                                        _aa = (_vv.get("amount") if isinstance(_vv, dict) else _vv) or 0.0
                                        if _aa > 0:
                                            _amt = _aa
                                            break
                                if _amt > 0:
                                    _merged_price[_occ] = {"amount": round(_amt, 2), "currencyCode": currency}
                            # pax >= 5 or no pax count: informational only, skip

                        # singlePrice: if minPax >= 2, always = doublePrice × minPax
                        _dp = (_merged_price.get("doublePrice") or {}).get("amount") or 0.0
                        if min_pax >= 2:
                            _merged_price["singlePrice"] = {"amount": round(_dp * min_pax, 2), "currencyCode": currency}
                        elif not (_merged_price.get("singlePrice") or {}).get("amount"):
                            _merged_price["singlePrice"] = {"amount": _dp, "currencyCode": currency}

                        ai_pl_pre_fix.append({
                            "startDate": _sd, "endDate": _ed,
                            "name": f"{_sd} – {_ed}",
                            "price": _merged_price,
                        })
                    else:
                        # No pax tiers: keep rows as-is (normal occupancy or duration duplicate)
                        if len(_rows) > 1:
                            # Duration-column duplicate: prefer row matching tour nights
                            _kept = _rows[0]
                            for _row in _rows[1:]:
                                _rname = (_row.get("name") or "").lower()
                                _kname = (_kept.get("name") or "").lower()
                                _nm = str(nights) if nights else ""
                                if _nm and _nm in _rname and _nm not in _kname:
                                    _dup_removed.append(_kname or str((_sd, _ed)))
                                    _kept = _row
                                else:
                                    _dup_removed.append(_rname or str((_sd, _ed)))
                            ai_pl_pre_fix.append(_kept)
                        else:
                            ai_pl_pre_fix.append(_rows[0])

                # Step 3: NOW fix touching season boundaries (safe — one row per season)
                ai_pl = fix_touching_season_boundaries(ai_pl_pre_fix)

                if _service_type_rows_skipped:
                    st.info(
                        f"ℹ️ Skipped service-type rows (need separate modalities in TC): "
                        f"{', '.join(set(_service_type_rows_skipped))}"
                    )
                if _collapsed_note:
                    st.warning(
                        f"⚠️ **Pax-tier → Occupancy mapping applied**\n\n"
                        f"- 1-pax → **Single**, 2-pax → **Double**, 3-pax → **Triple**, 4-pax → **Quadruple**\n"
                        f"- 5+ pax: informational only, not entered\n"
                        f"- Single = Double × {min_pax} (minPax={min_pax})\n\n"
                        f"**Verify all prices against the document.** Any slot showing 0 needs manual input."
                    )
                if _dup_removed:
                    st.warning(
                        f"⚠️ Duplicate date ranges removed (duration columns): "
                        f"{', '.join(_dup_removed)}. Only the {_nights_str}-night column kept."
                    )

                # ── Enforce singlePrice = doublePrice × minPax (all rows) ──
                import datetime as _dt
                _today_str = _dt.date.today().isoformat()
                _past_dates_clamped = False
                for _row in ai_pl:
                    _p = _row.get("price") or {}
                    _dp_obj = _p.get("doublePrice")
                    _dp_amt = (_dp_obj.get("amount") if isinstance(_dp_obj, dict) else _dp_obj) or 0.0
                    _sp_correct = round(_dp_amt * max(min_pax, 1), 2)
                    _p["singlePrice"] = {"amount": _sp_correct, "currencyCode": currency}
                    _row["price"] = _p
                    # Clamp start date to today — a new modality cannot start in the past
                    if _row.get("startDate") and _row["startDate"] < _today_str:
                        _row["startDate"] = _today_str
                        _past_dates_clamped = True
                if _past_dates_clamped:
                    st.warning(
                        f"📅 **Start date(s) adjusted to today ({_today_str})**: "
                        f"the document had start date(s) in the past. A new modality cannot "
                        f"start before today — adjust the end date below if needed."
                    )

                if not ai_pl:
                    st.warning("⚠️ AI found no prices in the document for this modality. "
                               "Check the document and try again, or enter prices manually below.")
                else:
                    if ai_data.get("pricing_notes"):
                        st.info(f"📝 AI note: {ai_data['pricing_notes']}")

                # ── Date-range overlap detection ───────────────────────────
                # Compare the new document's date ranges against the existing TC price list.
                # If the new dates don't overlap at all with existing dates, overriding
                # the existing modality would destroy valid current prices. Instead, warn
                # the human and suggest creating a new modality for the new period.
                def _dates_overlap(s1, e1, s2, e2):
                    """True if [s1,e1] and [s2,e2] overlap (string YYYY-MM-DD)."""
                    return s1 <= e2 and s2 <= e1

                def _suggest_modality_code(base_code, ai_rows):
                    """Derive a year-coded modality code from the new document's date range.
                    Convention: 'BaseName YY/YY' for cross-year seasons, 'BaseName YY' for same-year."""
                    if not ai_rows:
                        return base_code + " (new)"
                    starts = [r.get("startDate", "") for r in ai_rows if r.get("startDate")]
                    ends   = [r.get("endDate",   "") for r in ai_rows if r.get("endDate")]
                    if not starts:
                        return base_code + " (new)"
                    earliest = min(starts)
                    latest   = max(ends) if ends else earliest
                    y_start  = int(earliest[:4]) if len(earliest) >= 4 else None
                    y_end    = int(latest[:4])   if len(latest)   >= 4 else None
                    if y_start is None:
                        return base_code + " (new)"
                    # Strip any existing year suffix from base_code (trailing 2- or 4-digit numbers)
                    import re as _re
                    clean_base = _re.sub(r'\s+\d{2}(/\d{2})?$', '', base_code).strip()
                    yy_start = str(y_start)[-2:]
                    yy_end   = str(y_end)[-2:]
                    if y_start == y_end:
                        return f"{clean_base} {yy_start}"
                    else:
                        return f"{clean_base} {yy_start}/{yy_end}"

                _any_overlap = False
                if live_pl and ai_pl:
                    for _lr in live_pl:
                        for _ar in ai_pl:
                            if _dates_overlap(
                                _lr.get("startDate","0000"), _lr.get("endDate","0000"),
                                _ar.get("startDate","0000"), _ar.get("endDate","0000"),
                            ):
                                _any_overlap = True
                                break
                        if _any_overlap:
                            break
                else:
                    # No existing prices or no new prices — no conflict
                    _any_overlap = True

                _new_period_key = f"ctpr_new_modality_{mi}"
                _as_new = st.session_state.get(_new_period_key, False)

                if live_pl and ai_pl and not _any_overlap:
                    # New document dates are entirely outside existing modality dates.
                    _suggested_code = _suggest_modality_code(mcode, ai_pl)
                    _ai_start = min(r.get("startDate","?") for r in ai_pl)
                    _ai_end   = max(r.get("endDate","?")   for r in ai_pl)
                    _live_start = min(r.get("startDate","?") for r in live_pl)
                    _live_end   = max(r.get("endDate","?")   for r in live_pl)
                    st.error(
                        f"🚨 **Date mismatch — do not override this modality!**\n\n"
                        f"The existing modality **`{mcode}`** covers **{_live_start} → {_live_end}**. "
                        f"The document covers **{_ai_start} → {_ai_end}**. "
                        f"These periods do not overlap — overriding would delete the existing prices "
                        f"for the {_live_start} → {_live_end} period, which is still active.\n\n"
                        f"**Recommendation**: create a new modality for the new period instead."
                    )
                    st.info(
                        f"💡 Suggested new modality code: **`{_suggested_code}`**\n\n"
                        f"Convention: tour name + 2-digit year(s), e.g. `Bengoh Valley 27/28` "
                        f"for a season running from 2027 into 2028."
                    )
                    _new_code_key = f"ctpr_new_code_{mi}"
                    _new_code_input = st.text_input(
                        "New modality code",
                        value=st.session_state.get(_new_code_key, _suggested_code),
                        key=f"{_new_code_key}_in",
                        help="This will create a NEW modality rather than overriding the existing one.",
                    )
                    st.session_state[_new_code_key] = _new_code_input
                    col_new, col_override = st.columns(2)
                    with col_new:
                        if st.button("✅ Proceed as NEW modality", key=f"ctpr_confirm_new_{mi}",
                                     type="primary"):
                            st.session_state[_new_period_key] = True
                            st.rerun()
                    with col_override:
                        if st.button("⚠️ Override existing anyway (dangerous)", key=f"ctpr_force_override_{mi}"):
                            st.session_state[_new_period_key] = False
                            st.session_state[f"ctpr_force_ov_{mi}"] = True
                            st.rerun()
                    _force_override = st.session_state.get(f"ctpr_force_ov_{mi}", False)
                    if not _as_new and not _force_override:
                        # Block further rendering until human makes a choice
                        st.session_state[f"ctpr_pl_{mi}"] = []
                        all_ready = False
                        continue
                    if _as_new:
                        # Store the chosen new code so the apply step uses it
                        st.session_state[f"ctpr_new_modality_code_{mi}"] = st.session_state.get(_new_code_key, _suggested_code)
                        st.success(f"✅ Will create as new modality: **`{st.session_state.get(_new_code_key, _suggested_code)}`**")
                    else:
                        st.warning("⚠️ Override confirmed — existing prices will be replaced.")
                        st.session_state.pop(f"ctpr_new_modality_code_{mi}", None)
                else:
                    # Dates overlap — standard merge/replace choice
                    st.session_state.pop(f"ctpr_new_modality_code_{mi}", None)
                    st.session_state.pop(_new_period_key, None)

                # Merge vs Replace toggle (only when not flagged as new modality)
                _is_new_modality = bool(st.session_state.get(f"ctpr_new_modality_code_{mi}")) or _mod_is_new
                if not _is_new_modality:
                    merge_key = f"ctpr_merge_{mi}"
                    if merge_key not in st.session_state:
                        st.session_state[merge_key] = True
                    do_merge = st.checkbox(
                        "➕ Merge: keep existing seasons, add only the new ones from document",
                        value=st.session_state[merge_key], key=f"{merge_key}_cb",
                        help="Checked = new seasons from document are ADDED to the existing price list "
                             "(existing seasons untouched). Unchecked = existing seasons are REPLACED "
                             "entirely by the document's seasons."
                    )
                    st.session_state[merge_key] = do_merge
                else:
                    do_merge = False  # new modality always starts fresh

                st.markdown("**Proposed prices from document** _(edit below before applying)_:")
                st.caption(
                    f"Showing {len(_active_occ)} occupancy slot(s) based on maxPax={max_pax}. "
                    f"Adult + child price per person per occupancy type."
                )

                _CHILD_PRICE_KEYS = {
                    "singlePrice":    "singleChildPrice",
                    "doublePrice":    "doubleChildPrice",
                    "triplePrice":    "tripleChildPrice",
                    "quadruplePrice": "quadrupleChildPrice",
                }
                _CHILD_DISC_KEYS = {
                    "singlePrice":    "singleChildPercentageDiscount",
                    "doublePrice":    "doubleChildPercentageDiscount",
                    "triplePrice":    "tripleChildPercentageDiscount",
                    "quadruplePrice": "quadrupleChildPercentageDiscount",
                }

                # Header row
                _hcols = st.columns([1.2] + [1, 1] * len(_active_occ))
                _hcols[0].markdown("**Season**")
                for _hi, _occ_key in enumerate(_active_occ):
                    _hcols[1 + _hi * 2].markdown(f"**{_OCC_LABELS[_occ_key]} — Adult**")
                    _hcols[2 + _hi * 2].markdown(f"**{_OCC_LABELS[_occ_key]} — Child**")

                edited_pl = []
                for si, row in enumerate(ai_pl):
                    s = row.get("startDate", "")
                    e = row.get("endDate", "")
                    sname = row.get("name") or f"Season {si + 1}"
                    edited_row = dict(row)
                    new_prices = {}
                    _raw_price = row.get("price") or {}

                    _rcols = st.columns([1.2] + [1, 1] * len(_active_occ))
                    _rcols[0].markdown(f"{s}<br><small>→ {e}</small>", unsafe_allow_html=True)

                    for _ri, occ_key in enumerate(_active_occ):
                        adult_val = _price_from_row(row, occ_key)
                        # Child price: from AI-extracted absolute child price field first
                        _child_key = _CHILD_PRICE_KEYS[occ_key]
                        _child_raw = _raw_price.get(_child_key)
                        if _child_raw is not None:
                            child_val = float(_child_raw.get("amount") if isinstance(_child_raw, dict) else _child_raw)
                        else:
                            # Fall back to adult price (no discount = same price)
                            child_val = float(adult_val) if adult_val is not None else 0.0

                        with _rcols[1 + _ri * 2]:
                            new_adult = st.number_input(
                                "Adult",
                                value=float(adult_val) if adult_val is not None else 0.0,
                                min_value=0.0, step=1.0, format="%.2f",
                                key=f"ctpr_adult_{mi}_{si}_{occ_key}",
                                label_visibility="collapsed",
                            )
                        with _rcols[2 + _ri * 2]:
                            new_child = st.number_input(
                                "Child",
                                value=child_val,
                                min_value=0.0, step=1.0, format="%.2f",
                                key=f"ctpr_child_{mi}_{si}_{occ_key}",
                                label_visibility="collapsed",
                            )
                        new_prices[occ_key] = (new_adult, new_child)

                    # Reconstruct price entry in TC format
                    # Adult price → MoneyVO; child → ChildPercentageDiscount derived from prices
                    price_obj = {}
                    for occ_key, (adult_amt, child_amt) in new_prices.items():
                        price_obj[occ_key] = {"amount": adult_amt, "currencyCode": currency}
                        disc_key = _CHILD_DISC_KEYS[occ_key]
                        if adult_amt > 0:
                            child_disc_pct = max(0.0, round((1.0 - child_amt / adult_amt) * 100.0, 1))
                        else:
                            child_disc_pct = 0.0
                        if child_disc_pct > 0:
                            price_obj[disc_key] = child_disc_pct
                    # Zero out inactive occupancy slots (above maxPax) so TC doesn't get stale data
                    for _inactive_occ in _OCC_KEYS:
                        if _inactive_occ not in _active_occ:
                            price_obj[_inactive_occ] = {"amount": 0.0, "currencyCode": currency}
                    edited_row["price"] = price_obj
                    edited_pl.append(edited_row)

                # Build the final price list: merge or replace
                if do_merge:
                    existing_pl = live_pl  # already fetched above (read-only display)
                    # Append only new seasons (no overlapping start dates)
                    existing_starts = {r.get("startDate") for r in existing_pl}
                    merged_pl = list(existing_pl)
                    for row in edited_pl:
                        if row.get("startDate") not in existing_starts:
                            merged_pl.append(row)
                    final_pl = merged_pl
                    if len(final_pl) > len(existing_pl):
                        st.caption(f"✅ {len(final_pl) - len(existing_pl)} new season(s) will be added "
                                   f"to the {len(existing_pl)} existing one(s).")
                    else:
                        st.caption("ℹ️ No new seasons to add — all document dates already exist in TC.")
                else:
                    final_pl = edited_pl

                # Operational days (from live, editable)
                live_op_days = mod["data"].get("operational_days") or list(WEEKDAY_NAMES)
                op_key = f"ctpr_op_{mi}"
                if op_key not in st.session_state:
                    st.session_state[op_key] = live_op_days
                st.session_state[op_key] = st.multiselect(
                    "Operational days", list(WEEKDAY_NAMES),
                    default=st.session_state[op_key], key=f"{op_key}_ms"
                )

                # ── AI instruction prompt ──────────────────────────────────
                st.markdown("---")
                st.markdown("**✏️ AI adjustment prompt** _(optional)_")
                st.caption(
                    "Describe what needs to change — e.g. \"Extend all seasons by 3 months\", "
                    "\"Increase all prices by 10%\", \"Change operational days to Mon–Fri only\", "
                    "\"The tour now runs 3 nights instead of 2 — update dates accordingly\"."
                )
                ai_prompt_key = f"ctpr_ai_prompt_{mi}"
                ai_prompt = st.text_area(
                    "Instruction for AI",
                    value=_s(ai_prompt_key, ""),
                    key=f"{ai_prompt_key}_ta",
                    placeholder="e.g. Extend the season end date by 6 months and increase all prices by 8%",
                    label_visibility="collapsed",
                )
                if st.button("🤖 Apply AI instruction", key=f"ctpr_ai_adjust_{mi}",
                             disabled=not ai_prompt.strip()):
                    import json as _json
                    import anthropic as _anthropic
                    _client_ai = _anthropic.Anthropic()
                    # Snapshot current edited adult prices to pass to AI
                    _current_pl_snapshot = []
                    for _si, _row in enumerate(ai_pl):
                        _snap_row = dict(_row)
                        _snap_prices = {}
                        for _occ_key in _active_occ:
                            _adult_key = f"ctpr_adult_{mi}_{_si}_{_occ_key}"
                            _snap_prices[_occ_key] = st.session_state.get(_adult_key,
                                _price_from_row(_row, _occ_key) or 0.0)
                        _snap_row["price"] = {k: {"amount": v, "currencyCode": currency}
                                               for k, v in _snap_prices.items()}
                        _current_pl_snapshot.append(_snap_row)
                    _current_op_days = st.session_state.get(f"{op_key}_ms", live_op_days)
                    _system = (
                        "You are a travel pricing assistant. The user will give you a current "
                        "price list and operational days for a ClosedTour modality, plus an "
                        "instruction for what to change. Return ONLY valid JSON with keys "
                        "\"price_list\" (array of updated season rows, same structure) and "
                        "\"operational_days\" (array of weekday strings like MONDAY, TUESDAY…). "
                        "If the instruction does not affect operational_days, return the original. "
                        "Each price_list row must have startDate, endDate, name, and price with "
                        "keys singlePrice/doublePrice/triplePrice/quadruplePrice each being "
                        "{\"amount\": <number>, \"currencyCode\": \"" + currency + "\"}. "
                        "Prices must satisfy: singlePrice >= doublePrice >= triplePrice >= quadruplePrice. "
                        f"CRITICAL: This tour has minPax={min_pax}. "
                        + (
                            f"singlePrice MUST equal doublePrice × {min_pax} in every season row — "
                            f"a solo traveler pays for {min_pax} seats. Never set singlePrice = doublePrice. "
                            if min_pax >= 2 else ""
                        ) +
                        "Round prices to 2 decimal places. No extra text, only JSON."
                    )
                    _user_msg = (
                        f"Current price list:\n{_json.dumps(_current_pl_snapshot, indent=2)}\n\n"
                        f"Current operational days: {_current_op_days}\n\n"
                        f"Instruction: {ai_prompt.strip()}"
                    )
                    with st.spinner("AI is adjusting prices…"):
                        try:
                            _resp = _client_ai.messages.create(
                                model="claude-sonnet-4-6",
                                max_tokens=4096,
                                messages=[{"role": "user", "content": _user_msg}],
                                system=_system,
                            )
                            _raw_text = _resp.content[0].text.strip()
                            # Strip markdown code fences if present
                            if _raw_text.startswith("```"):
                                _raw_text = "\n".join(
                                    l for l in _raw_text.splitlines()
                                    if not l.startswith("```")
                                ).strip()
                            _adjusted = _json.loads(_raw_text)
                            _new_pl = _adjusted.get("price_list") or []
                            _new_op_days = _adjusted.get("operational_days") or _current_op_days
                            # Store updated price list back into ai_results so the page rerenders
                            _ai_results = st.session_state.get("ctpr_ai_results", [])
                            for _r in _ai_results:
                                if _r["code"] == mcode:
                                    _r["data"] = dict(_r.get("data") or {})
                                    _r["data"]["price_list"] = _new_pl
                                    break
                            st.session_state.ctpr_ai_results = _ai_results
                            # Clear per-cell edits for this modality so they reload from new ai_pl
                            for _si2 in range(len(_current_pl_snapshot) + len(_new_pl) + 5):
                                for _ok in _OCC_KEYS:
                                    st.session_state.pop(f"ctpr_adult_{mi}_{_si2}_{_ok}", None)
                                    st.session_state.pop(f"ctpr_child_{mi}_{_si2}_{_ok}", None)
                            # Update operational days
                            st.session_state[f"{op_key}_ms"] = _new_op_days
                            st.session_state[ai_prompt_key] = ""
                            st.rerun()
                        except Exception as _e:
                            st.error(f"AI adjustment failed: {_e}")

                # On-request (from live, editable)
                or_key = f"ctpr_or_{mi}"
                or_default = bool((mod.get("raw") or {}).get("onRequest", False))
                if or_key not in st.session_state:
                    st.session_state[or_key] = or_default
                st.session_state[or_key] = st.checkbox(
                    "On Request", value=st.session_state[or_key], key=f"{or_key}_cb"
                )

                # Store final price list for apply step
                st.session_state[f"ctpr_pl_{mi}"] = final_pl

                if not final_pl:
                    all_ready = False

        st.markdown("---")

        if not all_ready:
            st.warning("One or more modalities have issues — resolve them before applying.")

        if st.button("✅ Apply prices to TC", type="primary",
                     disabled=not all_ready, key="ctpr_apply"):
            st.session_state.ctpr_step = 4
            st.rerun()
        return

    # ══════════════════════════════════════════════════════════════════════════
    # STEP 4 — Apply
    # ══════════════════════════════════════════════════════════════════════════
    if step == 4:
        supplier_id = _s("ctpr_supplier_id")
        tour_code = _s("ctpr_tour_code")
        provider_code = _s("ctpr_provider_code") or tour_code
        live_mods = _s("ctpr_live_mods", [])

        st.subheader("Step 4 — Applying prices to Travel Compositor")

        results = []
        for mi, mod in enumerate(live_mods):
            mcode = mod["code"]
            if mod.get("error"):
                results.append({"code": mcode, "status": "skipped", "msg": "Live fetch failed — skipped"})
                continue

            edited_pl = _s(f"ctpr_pl_{mi}", [])
            op_days = _s(f"ctpr_op_{mi}_ms", mod["data"].get("operational_days") or list(WEEKDAY_NAMES))
            on_request = _s(f"ctpr_or_{mi}_cb", False)

            # If the human confirmed this as a NEW modality (non-overlapping dates
            # or explicit add_option action), use create rather than update.
            new_modality_code = _s(f"ctpr_new_modality_code_{mi}")
            apply_code = new_modality_code if new_modality_code else mcode
            is_new_modality = bool(new_modality_code) or mod.get("is_new", False)

            raw = mod.get("raw") or {}
            translations = raw.get("translations") or {"EN": {"name": apply_code}}

            try:
                opt = ContractClosedTourOptionVO(
                    code=apply_code,
                    operationalDays=op_days,
                    stopSales=[],  # new modality starts with no stop sales
                    priceList=edited_pl,
                    translations={
                        lang: OptionTranslation(
                            name=(v.get("name") if isinstance(v, dict) else apply_code) or apply_code,
                            remarks=(v.get("remarks") if isinstance(v, dict) else None)
                        )
                        for lang, v in translations.items()
                    } if translations else {"EN": OptionTranslation(name=apply_code, remarks=None)},
                    onRequest=on_request,
                    quantityPerDay=raw.get("quantityPerDay") or 99,
                    useAdditionalOnRequestQuota=raw.get("useAdditionalOnRequestQuota") or False,
                )
                payload = opt.dict()
            except Exception as e:
                results.append({"code": apply_code, "status": "error", "msg": f"Payload build failed: {e}"})
                continue

            if is_new_modality:
                action_label = f"Creating NEW modality **{apply_code}**"
                action_fn = lambda sid, pc, pl: client.create_closed_tour_option(sid, pc, pl)
            else:
                action_label = f"Updating modality **{apply_code}**"
                action_fn = lambda sid, pc, pl: client.update_closed_tour_option(sid, pc, pl)

            with st.spinner(f"{action_label}…"):
                try:
                    resp = action_fn(supplier_id, provider_code, payload)
                    if isinstance(resp, dict) and "error" in resp:
                        results.append({"code": apply_code, "status": "error", "msg": resp.get("message") or str(resp)})
                    else:
                        verb = "Created" if is_new_modality else "Updated"
                        results.append({"code": apply_code, "status": "ok", "msg": f"{verb} successfully"})
                except Exception as e:
                    results.append({"code": apply_code, "status": "error", "msg": str(e)})

        # Show results
        any_error = False
        for r in results:
            if r["status"] == "ok":
                st.success(f"✅ **{r['code']}** — {r['msg']}")
            elif r["status"] == "skipped":
                st.warning(f"⏭️ **{r['code']}** — {r['msg']}")
            else:
                st.error(f"❌ **{r['code']}** — {r['msg']}")
                any_error = True

        if not any_error:
            st.balloons()
            st.success("All modality prices updated in Travel Compositor.")
        else:
            st.error("Some modalities could not be updated. Check the errors above.")

        if st.button("🔁 Review another tour", key="ctpr_restart"):
            _reset()
