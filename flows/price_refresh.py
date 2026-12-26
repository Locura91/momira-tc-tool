"""
Price-refresh flows, split out of app.py (Phase 1 restructure, zero behaviour change).

render_price_refresh_flow (Transfer/Transport rate-sheet refresh) and
render_ticket_price_refresh_flow (Ticket occupancy-price refresh) moved here verbatim, together,
matching the plan's module grouping - they sat contiguously in app.py's own source, no helpers
interleaved between them. Everything they reference that is defined at app.py's own top level is
imported back from app via the same late-binding pattern used by the earlier flows modules:
app.py imports this module only after all of those names are already defined in its own
namespace, so `from app import ...` resolves correctly despite the circular import shape. Every
needed internal name here is defined earlier in app.py's file order than these functions' own
original position, so the import-back line stays at that original position.
"""
import csv
import io
import os
import tempfile
from contextlib import nullcontext as _nullcontext
import streamlit as st

from fts_transfer_matrix import classify_fts_matrix_file, classify_fts_consolidated_xlsx
from document_reader import extract_raw_text
from ai_extractor import friendly_error_message, _call_claude
import price_refresh
from ui_components import is_active_supplier, momira_active_suppliers

from app_helpers import (
    _fetch_url_text_safe, _stamp_proposal_widget_tokens,
    render_transport_manual_adjustment_flow, render_transport_price_consistency_flow,
)

# Safety threshold: a price drop beyond this fraction is likely an AI misread.
# These are excluded from bulk-accept buttons and need individual confirmation.
CRITICAL_DROP_PCT = 0.20

_TRANSPORT_TYPE_OPTIONS = [
    ("CAR", "Car"), ("VAN", "Van"), ("BUS", "Bus"), ("FERRY", "Ferry"),
    ("TRAIN", "Train"), ("PLANE", "Plane"), ("COMBINED", "Combined"),
]
_TRANSPORT_TYPE_LABEL_TO_KEY = {label: key for key, label in _TRANSPORT_TYPE_OPTIONS}


def _transfer_occupancy_rows(route, changes_by_code):
    """One display row per occupancy (1, 2, 3 … maxOccupancy) for a Transfer.

    CONFIRMED REAL REQUEST (operator, 2026-11-23): "the order shall be always 1 packs,
    2 packs, and then 1 to 6 packs if you do it like this way. But it will be better […]
    3 packs, 4 packs, 5 packs, 6 packs, 7 packs, and 9 packs, 8 packs also to add it in
    one line."

    The old table sorted the raw brackets by (min_pax, max_pax), which interleaved the
    catch-all default range with the single-occupancy overrides and produced the order the
    operator photographed: 1–1 pax, then 1–6 pax, then 2–2 pax. Unreadable, and it hid the
    fact that occupancies 3–6 are priced at all.

    Listing one row per occupancy also makes the table match what Apply actually writes:
    _rebuild_transfer_prices runs with force_explicit_all once any child price is present,
    so every occupancy ends up with its own pricesByOccupancy entry in TC. An occupancy with
    no override of its own inherits the default rate, and the row says so in its Modality
    cell rather than leaving the operator to infer it.
    """
    opts = [o for o in (route.get("options") or []) if not o.get("fetch_failed")]
    if not opts:
        return []
    raw = route.get("raw") or {}
    try:
        max_occ = int(raw.get("maxOccupancy") or 0)
    except (TypeError, ValueError):
        max_occ = 0
    if max_occ <= 0:
        max_occ = max((int(o.get("max_pax") or 0) for o in opts), default=1)
    max_occ = max(1, min(max_occ, 9))  # TC tops out at 9 passengers per booking

    explicit = {int(o["min_pax"]): o for o in opts
                if o.get("min_pax") == o.get("max_pax") and o.get("min_pax")}
    default = next((o for o in opts if o.get("code") == price_refresh.DEFAULT_BRACKET_CODE), None)
    if default is None:
        default = max(opts, key=lambda o: (int(o.get("max_pax") or 0) - int(o.get("min_pax") or 0)))

    rows = []
    for occ in range(1, max_occ + 1):
        bracket = explicit.get(occ) or default
        if bracket is None:
            continue
        code = bracket.get("code")
        change = changes_by_code.get(code)
        adult = change["new"] if change else round(float(bracket.get("unit_price", 0)), 2)
        if change and change.get("child_new") is not None:
            child = round(float(change["child_new"]), 2)
        else:
            child = round(float(bracket.get("unit_price_child", 0.0)), 2)
        if change and change.get("infant_new") is not None:
            infant = round(float(change["infant_new"]), 2)
        else:
            infant = round(float(bracket.get("unit_price_infant", 0.0)), 2)
        inherited = occ not in explicit
        rows.append({
            "occ": occ,
            "adult": adult,
            "child": child,
            "infant": infant,
            "modality": (bracket.get("name") or code or "?") + (" *(default)*" if inherited else ""),
            "changed": bool(change) and abs(adult - float(change["old"])) >= 0.005,
        })
    return rows


def render_price_refresh_flow(client, preselected_kind=None):
    """Update the prices of transports that already exist, from a new rate sheet.

    CONFIRMED REAL DESIGN (product owner): "would the app be better if TRANSPORTS are only
    being updated instead of created... the AI can suggest which price for which Transport,
    the only interaction is that the human could click Yes if the new updated price is correct
    or NO if it is incorrect." He was right, and the reason is worth recording: the list of
    products here comes from Travel Compositor, which is a fact, instead of from an AI reading
    a document, which is a judgement - and it was that judgement that kept coming back empty.
    Nothing here resolves a location, estimates a duration, names anything, or creates
    anything. Only numbers move.

    preselected_kind: when the caller (the Update/Refresh dispatcher) already knows which
    product type this is - the human picked "Transfer" or "Transport" one screen up - pass it
    here to skip asking "Which product type?" again. CONFIRMED REAL BUG (reported by product
    owner): setting st.session_state.pr_kind before calling this used to only change the
    radio's default selection, not skip rendering the radio itself - the same question appeared
    twice in a row. Only asked fresh when this is None (no caller currently does that, but kept
    as the honest fallback rather than assuming there's always a preselection)."""
    st.header("\U0001f4b6 Refresh prices from a rate sheet")
    if st.button("\U0001f519 Back", key="pr_back"):
        st.session_state.product_type = None
        st.rerun()
    st.caption("For a rate sheet covering products that already exist. The list of routes comes "
              "from Travel Compositor, not from the document — the document is only asked what "
              "each one now costs. Nothing is created, and **nothing but prices changes** — "
              "validity dates, times, names and modality structure are left exactly as they are.")
    if preselected_kind:
        kind = preselected_kind
        st.caption(f"Product type: **{kind}** (already chosen above).")
    else:
        kind = st.radio("Which product type?", [price_refresh.KIND_TRANSPORT, price_refresh.KIND_TRANSFER],
                        horizontal=True, key="pr_kind")

    if st.session_state.suppliers_cache is None:
        with st.spinner("Loading supplier list…"):
            try:
                st.session_state.suppliers_cache = client.get_all_suppliers()
            except Exception as e:
                st.error(f"Couldn't load the supplier list: {friendly_error_message(e)}")
                st.session_state.suppliers_cache = []
    momira = momira_active_suppliers(st.session_state.suppliers_cache)
    supplier_id = None
    if momira:
        options = {f"{x.get('commercialName') or x.get('legalName')} — ID {x.get('id')}": str(x.get("id"))
                   for x in momira}
        supplier_id = options[st.selectbox("Supplier", list(options.keys()), key="pr_supplier")]
    else:
        st.error("Could not load the supplier list from Travel Compositor.")
        with st.expander("⚠️ Emergency manual entry"):
            st.caption("Only use this if the supplier list above failed to load - type the numeric Travel Compositor supplier ID directly.")
            supplier_id = st.text_input("Supplier ID (numeric)", key="pr_supplier_manual").strip()

    # CONFIRMED REAL PRODUCT DECISION (product owner, 2026-09-11, right after confirming the
    # earlier bulk write into TRANSPORT-423137/423138/423142/423134 had actually persisted
    # correctly): "we must then update in the future in bulk only the pricevehicle or the
    # priceperpax... ignore the modalities... add just for transport an update field so the human
    # Transport type scoping: removed the upfront multiselect filter (product owner, 2026-11-17).
    # Step 2's transport_type_groups picker already asks which type this rate sheet covers when
    # the supplier has mixed types — the upfront filter was redundant and forced an unnecessary
    # extra click. Manual adjustment and consistency check still accept transport_types=None
    # (meaning all types), which is the right default.
    pr_transport_types = None

    # can manually add a absolute or percentage number." A second, simpler mode alongside the
    # existing document-reading flow (kept for when there IS a rate sheet to read) - added only
    # for Transport, which has one shared vehicle/base price field; Transfer has no such single
    # field (pricesByOccupancy is per-bracket with no shared base), so this mode isn't offered
    # for it at all. Chosen BEFORE the rate-sheet uploader so picking it skips that section
    # entirely rather than leaving unused document-upload widgets on screen.
    if kind == price_refresh.KIND_TRANSPORT and supplier_id:
        pr_mode = st.radio(
            "How do you want to set the new price?",
            ["\U0001f4c4 From a rate sheet document", "\U0001f522 Manual %/absolute adjustment",
             "\U0001f50e Yearly price consistency check (read-only)"],
            horizontal=True, key="pr_source_mode")
        if pr_mode == "\U0001f522 Manual %/absolute adjustment":
            render_transport_manual_adjustment_flow(client, supplier_id,
                                                   transport_types=pr_transport_types)
            return
        if pr_mode == "\U0001f50e Yearly price consistency check (read-only)":
            render_transport_price_consistency_flow(client, supplier_id,
                                                   transport_types=pr_transport_types)
            return

    st.subheader("1 — The new rate sheet")
    url = st.text_input("Rate sheet URL (optional)", key="pr_url")
    files = st.file_uploader("Upload the rate sheet", type=["pdf", "docx", "xlsx", "pptx", "csv", "xml", "html", "htm", "png", "jpg", "jpeg", "webp"],
                             accept_multiple_files=True, key="pr_files")

    # CONFIRMED PRODUCT-OWNER REQUEST (2026-12-26, DXB_Standard_Private_Transfers_USD-v6.xlsx):
    # "vielleicht sollten wir erstmal eingeben, auf was sich hier fokussiert werden soll. Private,
    # Shared oder Shuttle. Das sind die 3 Optionen." A rate sheet almost always prices only ONE
    # service class — but the TC supplier usually has routes of every class. Without this filter
    # the matcher is offered the wrong live routes to update, and wastes tokens on routes the
    # document never mentions. Folded into `hint` so it steers BOTH the live-route load and the
    # AI prompt consistently — no new plumbing needed downstream.
    _service_class = st.radio(
        "Service class this rate sheet prices",
        ["Private", "Shared", "Shuttle", "All / not sure"],
        horizontal=True, key="pr_service_class", index=0,
        help="Picks which live Transfers to update AND focuses the AI only on that column of "
             "the rate sheet. Choose 'All' only if the document really prices several classes "
             "together.")

    hint = st.text_input("Instruction (optional)", key="pr_hint",
                         placeholder="e.g. only the Hurghada section, private transfers only")
    # Destination filter: pre-load routes to let the human pick which cities to check,
    # so the AI doesn't overflow on suppliers with 200+ routes.
    _cached_routes_key = f"pr_preloaded_routes_{supplier_id}_{kind}"
    if supplier_id and st.button("Load destinations for filtering", key="pr_load_destinations",
                                  type="secondary"):
        with st.spinner(f"Loading this supplier's {kind.lower()}s…"):
            _pre_routes, _pre_err = price_refresh.load_supplier_products(
                client, supplier_id, kind)
        if _pre_err:
            st.error(f"Couldn't load: {_pre_err}")
        elif _pre_routes:
            st.session_state[_cached_routes_key] = _pre_routes
            st.rerun()

    # Clear stale city/type selections from a different supplier/kind
    for _old_key in [k for k in st.session_state if k.startswith("pr_preloaded_routes_")
                     and k != _cached_routes_key]:
        del st.session_state[_old_key]
        st.session_state.pop("_pr_type_selection", None)
    _preloaded = st.session_state.get(_cached_routes_key)
    name_filter = ""
    if _preloaded:
        import re as _re_dest
        _TRANSPORT_PREFIX = _re_dest.compile(
            r"^(?:one[- ]?way|round[- ]?trip|private|shared|)[\s]*"
            r"(?:transfer|transport|)[\s]*(?:from\s+)?",
            _re_dest.IGNORECASE,
        )
        _cities = set()
        for _r in _preloaded:
            _rname = (_r.get("name") or "")
            _found_sep = False
            for _sep in ["→", " - ", " – ", " — "]:
                if _sep in _rname:
                    for _part in _rname.split(_sep):
                        _city = _re_dest.sub(r"\s*\([^)]*\)", "", _part).strip()
                        _city = _TRANSPORT_PREFIX.sub("", _city).strip()
                        if _city:
                            _cities.add(_city)
                    _found_sep = True
                    break
            if not _found_sep:
                for _loc_field in ("departure_code", "arrival_code"):
                    _loc = (_r.get(_loc_field) or "").replace("meet_", "").strip()
                    if _loc:
                        _cities.add(_loc)
        _sorted_cities = sorted(_cities)
        if _sorted_cities:
            _selected = st.multiselect(
                f"Filter by destination ({len(_preloaded)} routes total — select cities to narrow down)",
                _sorted_cities, key="pr_city_filter",
                placeholder="Leave empty to check all routes")
            if _selected:
                name_filter = ""  # handled via _selected below
                st.session_state["_pr_city_selection"] = _selected
            else:
                st.session_state.pop("_pr_city_selection", None)
        # Transport type filter — only shown for Transport (Transfer has no transportType field)
        if kind == price_refresh.KIND_TRANSPORT:
            _all_types = sorted({
                (r.get("transport_type") or "OTHER").upper().strip() or "OTHER"
                for r in _preloaded
            })
            if len(_all_types) > 1:
                _TYPE_LABELS = {"BOAT": "🚢 Boat", "BUS": "🚌 Bus", "CAR": "🚗 Car",
                                "COMBINED": "🔀 Combined", "TRAIN": "🚆 Train",
                                "VAN": "🚐 Van", "OTHER": "❓ Other"}
                _type_opts = [_TYPE_LABELS.get(t, t) for t in _all_types]
                _type_sel = st.multiselect(
                    "Filter by transport type",
                    _type_opts, default=_type_opts, key="pr_type_filter",
                    help="Deselect types to skip them — e.g. select only Boat when the rate sheet covers ferries only.")
                # Map labels back to raw type strings
                _LABEL_TO_TYPE = {v: k for k, v in _TYPE_LABELS.items()}
                st.session_state["_pr_type_selection"] = [_LABEL_TO_TYPE.get(l, l) for l in _type_sel]
            else:
                st.session_state.pop("_pr_type_selection", None)
        st.caption(f"ℹ️ {len(_preloaded)} route(s) loaded from this supplier. "
                   f"Select cities/types above to narrow down, or leave defaults to check all.")

    # Prepend the service-class choice to `hint` so every downstream call (route load,
    # lookup_prices, FTS matrix) sees it as a normal operator instruction.
    if _service_class and _service_class != "All / not sure":
        _class_instr = (f"Focus only on {_service_class.upper()} transfers — ignore any "
                        f"column, row or section that prices Shared, Shuttle or any other "
                        f"non-{_service_class} class." if _service_class == "Private" else
                        f"Focus only on {_service_class.upper()} transfers — ignore any "
                        f"column, row or section that prices Private, non-{_service_class} class.")
        hint = (_class_instr + ("\n\n" + hint if (hint or "").strip() else "")).strip()

    def _pr_read_and_build(routes, raw_text, fts_csv_tmp_paths, hint, scope, base_bracket=None,
                           category=None):
        """Read the document for these already-loaded routes and put the proposals on screen.

        Factored out 2026-09-11 so the modality confirmation step below can run BETWEEN loading
        the supplier's products and reading the document, without loading anything twice - see
        that step's own comment for the product owner's request it implements. `scope` is the
        human's answer as a list of (min_pax, max_pax) brackets, or None for "every modality",
        which is exactly the behaviour this flow had before the step existed.

        base_bracket is the human's own answer to a second, separate question (product owner,
        2026-09-11, after the scope step above already shipped: "if the selected modality we
        want to update in this exact update process, if this will be the base price or if it has
        to be calculated to the base price on top? Sedan Modality would be base price and if I
        would update the Hiace the price difference must be calculated and the price must then
        be added to the price supplement") - a (min_pax, max_pax) pair naming which modality IS
        the base (vehiclePrice/baseAdultPrice), or None for "auto-detect from the live read"
        (price_refresh._current_base_option's original behaviour, unchanged when this is None).
        Stashed onto every route dict as base_bracket_override so rebuild_prices - called later,
        well after this function returns, from apply_proposals and the review screen's own
        preview - picks it up without any further threading; see rebuild_prices' own comment."""
        for route in routes:
            if base_bracket is not None:
                route["base_bracket_override"] = base_bracket
            else:
                route.pop("base_bracket_override", None)
        findings = None
        read_warnings = []
        read_tables = []
        st.session_state.pop("pr_price_table", None)
        categories = price_refresh.document_categories(raw_text)
        if category is None and not fts_csv_tmp_paths and len(categories) > 1:
            # Several price categories in one document: the human picks by click before the AI reads.
            st.session_state.pr_category_pending = {
                "routes": routes, "raw_text": raw_text, "hint": hint, "scope": scope,
                "base_bracket": base_bracket, "categories": categories}
            st.rerun()
        st.session_state.pr_category_hint = (
            price_refresh.category_instruction(category) if category else "")
        if category:
            hint = "\n".join(x for x in [st.session_state.pr_category_hint, (hint or "").strip()] if x)
        if fts_csv_tmp_paths:
            # Either one file (a one-vehicle round - "One round for Sedan and one round for
            # Hiace", product owner, 2026-09-11) or both together works the same way here - see
            # lookup_prices_from_fts_matrix's own docstring for what a one-vehicle round does to
            # the proposals it builds.
            vehicles = " + ".join(sorted(fts_csv_tmp_paths))
            with st.spinner(f"Reading {len(routes)} route(s) directly from the FTS rate "
                            f"matrix ({vehicles}, no AI needed, so it can't be cut off)…"):
                findings, fts_err = price_refresh.lookup_prices_from_fts_matrix(
                    routes, sedan_csv_path=fts_csv_tmp_paths.get("sedan"),
                    hiace_csv_path=fts_csv_tmp_paths.get("hiace"),
                    consolidated_xlsx_path=fts_csv_tmp_paths.get("consolidated_xlsx"))
            if fts_err:
                st.warning(f"⚠️ This looked like an FTS rate-matrix CSV but couldn't be "
                           f"read ({fts_err}) — falling back to the normal reading.")
                findings = None
        if findings is None and (raw_text or "").strip():
            _n = len(routes)
            _bar = st.progress(0.0, text="Stage 1: Extracting all price tables from document…")

            def _ai_tick(done, total):
                if total > 0:
                    _bar.progress(min(done / max(total, 1), 1.0),
                                  text=f"Stage 1: Reading document… part {done}/{total}")
            with _nullcontext():
                try:
                    findings = price_refresh.lookup_prices_two_stage(
                        routes, raw_text, human_hint=hint, progress=_ai_tick,
                        warnings=read_warnings, tables_out=read_tables)
                    st.session_state.pr_price_table = price_refresh.price_table(
                        read_tables, category or "")
                    _bar.progress(1.0, text=f"✅ Done — matched {sum(1 for f in findings.values() if f.get('found'))}/{_n} route(s)")
                except Exception as e:
                    st.error(f"Couldn't read the document: {friendly_error_message(e)}")
                    findings = None
            if _bar is not None:
                _bar.empty()
        elif findings is None:
            st.error("Couldn't read prices from the FTS matrix, and there's no other "
                     "document to fall back to.")
        for _p in (fts_csv_tmp_paths or {}).values():
            try:
                os.remove(_p)
            except OSError:
                pass
        st.session_state.pr_read_warnings = read_warnings
        if findings is not None:
            with st.expander("🔍 Debug: raw AI findings (click to expand)"):
                for idx, f in sorted(findings.items()):
                    rname = routes[idx].get("name", "?") if idx < len(routes) else "?"
                    st.text(f"[{idx}] {rname}: found={f.get('found')} "
                            f"matched_row={f.get('matched_row')!r} "
                            f"brackets={f.get('brackets')} "
                            f"confidence={f.get('confidence')} "
                            f"note={f.get('note')!r}")
            if any(f.get("ambiguous") for f in findings.values()):
                st.session_state.pr_ambig_pending = {
                    "routes": routes, "findings": findings, "raw_text": raw_text,
                    "scope": scope, "base_bracket": base_bracket}
                st.rerun()
            st.session_state.pr_routes = routes
            st.session_state.pr_proposals = _stamp_proposal_widget_tokens(
                price_refresh.build_proposals(routes, findings, scoped_brackets=scope))
            st.session_state.pr_raw_text = raw_text
            st.session_state.pr_scope = scope
            st.session_state.pr_base_override = base_bracket
            st.session_state.pop("pr_result", None)
            return True
        return False

    if st.session_state.get("pr_read_warnings"):
        st.error("⚠️ Parts of the document could NOT be read. Routes priced there show as not found "
                 "or may be matched to another row:\n\n"
                 + "\n".join(f"- {w}" for w in st.session_state.pr_read_warnings))

    if st.session_state.get("pr_price_table"):
        _table = st.session_state.pr_price_table
        with st.expander(f"📋 Price table read from the document ({len(_table)} rows) — please check",
                         expanded=True):
            st.dataframe(_table, hide_index=True)
            _csv = io.StringIO()
            _writer = csv.DictWriter(_csv, fieldnames=list(_table[0]))
            _writer.writeheader()
            _writer.writerows(_table)
            st.download_button("⬇️ Download as CSV", _csv.getvalue().encode("utf-8-sig"),
                               file_name="price_table.csv", mime="text/csv", key="pr_price_table_csv")

    _cat = st.session_state.get("pr_category_pending")
    if _cat:
        st.subheader("Welche Preiskategorie?")
        st.caption("Das Dokument hat mehrere Kategorien. Standard ist vorausgewählt.")
        _choice = st.radio("Kategorie", _cat["categories"], index=0, key="pr_category")
        if st.button("✅ Weiter", type="primary", key="pr_category_apply"):
            st.session_state.pop("pr_category_pending", None)
            if _pr_read_and_build(_cat["routes"], _cat["raw_text"], {}, _cat["hint"], _cat["scope"],
                                  _cat["base_bracket"], category=_choice):
                st.rerun()
        return False

    _pending = st.session_state.get("pr_ambig_pending")
    if _pending:
        _pf = _pending["findings"]
        _amb = sorted(i for i, f in _pf.items() if f.get("ambiguous"))
        st.subheader("Mehrdeutige Zuordnung – bitte wählen")
        st.caption("Für diese Routen passen mehrere Tabellen im Dokument. Bitte anklicken: "
                   "eine Option oder „Keines von beiden“ (dann wird für diese Route kein Preis geschrieben).")
        for i in _amb:
            _cands = _pf[i]["candidates"]
            _route_name = _pending["routes"][i].get("name", "?") if i < len(_pending["routes"]) else "?"
            _opts = list(range(len(_cands) + 1))
            _labels = [f"{c['label']} — {', '.join(str(p) for p in c['prices'])} {c['currency']}"
                       for c in _cands] + ["Keines von beiden"]
            st.radio(f"Route: {_route_name}", _opts, index=None, horizontal=False,
                     format_func=lambda k, _l=_labels: _l[k], key=f"pr_amb_{i}")
        _all_chosen = all(st.session_state.get(f"pr_amb_{i}") is not None for i in _amb)
        if st.button("✅ Auswahl übernehmen", type="primary", disabled=not _all_chosen,
                     key="pr_amb_apply"):
            _choices = {}
            for i in _amb:
                _v = st.session_state[f"pr_amb_{i}"]
                _choices[i] = -1 if _v == len(_pf[i]["candidates"]) else _v
            _resolved = price_refresh.apply_candidate_choices(_pf, _choices)
            st.session_state.pr_routes = _pending["routes"]
            st.session_state.pr_proposals = _stamp_proposal_widget_tokens(
                price_refresh.build_proposals(_pending["routes"], _resolved,
                                              scoped_brackets=_pending["scope"]))
            st.session_state.pr_raw_text = _pending["raw_text"]
            st.session_state.pr_scope = _pending["scope"]
            st.session_state.pr_base_override = _pending["base_bracket"]
            st.session_state.pop("pr_result", None)
            st.session_state.pop("pr_ambig_pending", None)
            for i in _amb:
                st.session_state.pop(f"pr_amb_{i}", None)
            st.rerun()
        return False

    if st.button(f"\U0001f50d Read prices for this supplier's {kind.lower()}s", type="primary",
                 disabled=not supplier_id, key="pr_read"):
        st.session_state.pop("pr_scope_answered", None)
        st.session_state.pop("pr_read_warnings", None)
        st.session_state.pop("pr_price_table", None)
        st.session_state.pop("pr_category_pending", None)
        raw_parts = []
        # A file that turns out to be one of FTS's own two-file rate-matrix CSVs (see
        # fts_transfer_matrix.py's module docstring) is set aside here rather than text-extracted
        # - CONFIRMED REAL BUG (product owner, 2026-09-11): "again error for bulk price update...
        # Couldn't read the document: The AI's answer was too long and got cut off... This is
        # crucial and we must make it possible, that the document is fully read." This is the same
        # 271-route FTS document that already overflowed the bulk-import flow; below, when both a
        # "sedan" and a "hiace" file are recognized, price_refresh.lookup_prices_from_fts_matrix
        # reads them directly (no AI, so no token limit) instead of going through lookup_prices().
        fts_csv_tmp_paths = {}
        if url:
            page_text, page_err = _fetch_url_text_safe(url)
            if page_text is not None:
                raw_parts.append(page_text)
            else:
                st.warning(f"⚠️ Couldn't fetch that URL: {page_err}.")
        for uploaded in (files or []):
            suffix = os.path.splitext(uploaded.name)[1]
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(uploaded.getbuffer())
                tmp_path = tmp.name
            vehicle = (classify_fts_matrix_file(tmp_path)
                      if kind == price_refresh.KIND_TRANSPORT and suffix.lower() == ".csv" else None)
            is_consolidated = (kind == price_refresh.KIND_TRANSPORT
                               and suffix.lower() == ".xlsx"
                               and classify_fts_consolidated_xlsx(tmp_path))
            if is_consolidated and "consolidated_xlsx" not in fts_csv_tmp_paths:
                fts_csv_tmp_paths["consolidated_xlsx"] = tmp_path
            elif vehicle and vehicle not in fts_csv_tmp_paths:
                fts_csv_tmp_paths[vehicle] = tmp_path
            else:
                raw_parts.append(extract_raw_text(tmp_path))
                os.remove(tmp_path)
        if not raw_parts and not fts_csv_tmp_paths:
            st.error("No document to read — upload a rate sheet or give a URL.")
        else:
            raw_text = "\n\n".join(raw_parts)
            bar = st.progress(0.0, text=f"Reading this supplier's {kind.lower()}s from Travel Compositor…")

            def _tick(done, total, name):
                bar.progress(min(done / max(total, 1), 1.0), text=f"Reading {name} ({done}/{total})")

            if _preloaded:
                routes, err = _preloaded, None
                bar.empty()
            else:
                routes, err = price_refresh.load_supplier_products(client, supplier_id, kind,
                                                                   progress=_tick)
                bar.empty()
            if err:
                st.error(f"Couldn't read this supplier's {kind.lower()}s: {err}")
            elif not routes:
                st.warning(f"This supplier has no {kind.lower()}s yet. Create them with "
                           f"**Create & Update Products → {kind}** first; this flow only updates "
                           f"what already exists.")
            else:
                # Filter routes by selected cities and/or transport types.
                filtered = routes
                _city_sel = st.session_state.get("_pr_city_selection")
                if _city_sel:
                    _before = len(filtered)
                    _city_lower = [c.lower() for c in _city_sel]
                    filtered = [r for r in filtered
                                if any(c in " ".join([
                                    (r.get("name") or ""),
                                    (r.get("departure_code") or "").replace("meet_", ""),
                                    (r.get("arrival_code") or "").replace("meet_", ""),
                                ]).lower() for c in _city_lower)]
                    if filtered:
                        st.info(f"\U0001f3af Filtered to **{len(filtered)}** of {_before} "
                                f"route(s) matching: {', '.join(_city_sel)}")
                    else:
                        st.warning(f"No routes match the selected cities — "
                                   f"checking all {_before} route(s) instead.")
                        filtered = routes
                _type_sel = st.session_state.get("_pr_type_selection")
                if _type_sel is not None:
                    _before_t = len(filtered)
                    filtered = [r for r in filtered
                                if (r.get("transport_type") or "OTHER").upper().strip() in _type_sel]
                    if filtered:
                        st.info(f"🚗 Transport type filter: **{len(filtered)}** of {_before_t} "
                                f"route(s) ({', '.join(_type_sel)})")
                    else:
                        st.warning("No routes match the selected transport type(s) — checking all instead.")
                        filtered = routes
                # When reading from an FTS matrix (CSV or consolidated xlsx), force
                # Sedan (1-3 pax) as the base bracket — confirmed pricing rule.
                # Auto-detection from live TC data gets it wrong when the live
                # option structure is inverted or ambiguous.
                fts_base = None
                if fts_csv_tmp_paths:
                    from fts_transfer_matrix import FTS_SEDAN_BRACKET
                    fts_base = FTS_SEDAN_BRACKET
                if _pr_read_and_build(filtered, raw_text, fts_csv_tmp_paths, hint, None,
                                      base_bracket=fts_base):
                    st.rerun()

    proposals = st.session_state.get("pr_proposals")
    if not proposals:
        return

    changed = [p for p in proposals if p["status"] == "changed"]
    unchanged = [p for p in proposals if p["status"] == "unchanged"]
    absent = [p for p in proposals if p["status"] == "not_in_document"]
    blocked = [p for p in proposals if p["status"] == "blocked_unreadable"]
    # CONFIRMED ABSOLUTE RULES (product owner, 2026-09-11): no auto-detect fallback when a route
    # has two or more live modalities, and a computed supplement that rounds to 0 is always an
    # error, never a legitimate change. Both are HARD blocks - a route in either list can never
    # be accepted until it's resolved (re-run with the base modality designated, or check the
    # document/live data for what's actually wrong), unlike blocked_unreadable which just needs a
    # re-run once the API hiccup clears.
    needs_base = [p for p in proposals if p["status"] == "blocked_needs_base_designation"]
    zero_supplement = [p for p in proposals if p["status"] == "blocked_zero_supplement"]
    all_zero = [p for p in proposals if p["status"] == "blocked_all_zero"]

    st.subheader("2 — Check the new prices")
    _summary_parts = [f"{len(changed)} route(s) would change", f"{len(unchanged)} already match the document"]
    if absent:
        _summary_parts.append(f"{len(absent)} not in this document (ignored — only listed routes are compared)")
    if blocked:
        _summary_parts.append(f"{len(blocked)} could not be read")
    if needs_base:
        _summary_parts.append(f"{len(needs_base)} need a base modality designated")
    if zero_supplement:
        _summary_parts.append(f"{len(zero_supplement)} blocked on a zero supplement")
    if all_zero:
        _summary_parts.append(f"{len(all_zero)} blocked — all prices read as zero")
    st.caption(" · ".join(_summary_parts))
    _scope = st.session_state.get("pr_scope")
    if _scope:
        st.info("\U0001f3af This round is scoped to the "
                + " and ".join(f"**{lo}-{hi} pax**" for lo, hi in _scope)
                + " modality only. Every other modality is left exactly as it is — its price is "
                  "not read, not compared, and not written.")
    _base_override = st.session_state.get("pr_base_override")
    if _base_override:
        lo, hi = _base_override
        st.info(f"\U0001f9ee **{lo}-{hi} pax** is set as the base price modality for this round. Every "
                f"other modality's price is being stored as base + a price difference (a price "
                f"supplement), rather than auto-detected from which one currently reads with no "
                f"supplement.")

    # CONFIRMED REAL BUG (audit, 2026-08-24): routes with an unreadable option used to be filtered
    # out of this screen silently, while their remaining options were repriced around a base
    # computed from whatever happened to load - see build_proposals. They are now named here and
    # can never be accepted, so the operator knows to re-run rather than trusting a partial result.
    def _id_suffix(route):
        # CONFIRMED REAL REQUEST (product owner): show the TRANSFER-xxxxx / TRANSPORT-xxxxx id
        # next to the route so a human can find the exact record in Travel Compositor without
        # having to search by name.
        rid = route.get("id")
        return f"  ·  `{rid}`" if rid else ""

    if blocked:
        st.error(
            f"\U0001f6ab **{len(blocked)} route(s) could not be fully read from Travel Compositor** and have "
            f"been left untouched. This is usually a temporary API hiccup - re-run the price refresh "
            f"for this supplier and they should load. They are not repriced, because the base price "
            f"is shared across a transport's modalities: repricing the ones that did load would "
            f"silently move the price of the one that didn't."
        )
        for p in blocked:
            names = ", ".join(str(c) for c in (p.get("unreadable_options") or []) if c) or "unknown option(s)"
            st.markdown(f"- **{p['route'].get('name') or '(unnamed route)'}** — couldn't read: `{names}`")

    # CONFIRMED FINAL TRANSPORT PRICE-STRUCTURE MODEL (product owner, 2026-09-11): a route with
    # two or more live modalities has no auto-detect fallback any more - the human must have
    # designated one as the vehicle/base price in Step 2 above. This should be rare in practice
    # (Step 2 requires the choice before the document is even read), but a route can still land
    # here if its live modality structure changed between the choice and this screen.
    if needs_base:
        st.error(
            f"\U0001f6ab **{len(needs_base)} route(s) have two or more modalities and no vehicle/base "
            f"price was designated for them** - re-run this refresh and pick the vehicle/base "
            f"modality in Step 2. Nothing here is proposed or writable until that's answered; "
            f"there is no fallback guess."
        )
        for p in needs_base:
            st.markdown(f"- **{p['route'].get('name') or '(unnamed route)'}**{_id_suffix(p['route'])}")

    # CONFIRMED ABSOLUTE RULE (product owner, 2026-09-11): "Supplement cannot be 0, if it is 0
    # there is an error." A hard block, not a warning - two different vehicle classes can never
    # legitimately cost the same, so a computed 0 means the read (or the base designation) is
    # wrong, not that nothing needs to change here.
    if zero_supplement:
        st.error(
            f"\U0001f6ab **{len(zero_supplement)} route(s) would compute a price supplement of exactly 0** "
            f"for a modality that isn't the vehicle/base price - that can never be right, so "
            f"nothing on these routes is writable until it's resolved. Check whether the vehicle/"
            f"base modality was designated correctly, or use the AI text field in Step 2 to "
            f"clarify how this document should be read."
        )
        for p in zero_supplement:
            route = p["route"]
            for err in p.get("zero_supplement_errors") or []:
                period = (f" ({err['start_date']} → {err['end_date']})"
                         if err.get("start_date") or err.get("end_date") else "")
                st.markdown(f"- **{route.get('name') or route.get('id')}**{_id_suffix(route)} · "
                           f"**{err.get('name') or err.get('code')}**{period}: would be "
                           f"{err.get('would_be_price')} {route.get('currency') or ''} — exactly "
                           f"the vehicle/base price")

    if all_zero:
        st.error(
            f"⛔ **{len(all_zero)} route(s) have all prices reading as 0** — the document "
            f"does not contain usable prices for these routes. They cannot be applied. "
            f"Use the per-route AI hint to clarify, or check the document."
        )
        for p in all_zero:
            st.markdown(f"- **{p['route'].get('name') or '(unnamed route)'}**{_id_suffix(p['route'])}")

    # CONFIRMED REAL RULE (product owner, 2026-09-11): "if a transport has 2 or more modalities,
    # there will be always base price and multiple price supplements. It does not make sense to
    # have two modalities with the same price." Shown across EVERY status (changed, unchanged,
    # not found) because it is a statement about this app's CURRENT READ, not about this
    # document - a route reading flat is suspect whether or not this round is touching it. See
    # price_refresh.flat_price_modalities' own docstring for the confirmed mechanism (Travel
    # Compositor's API can return 0.0 for a real, nonzero supplement its own admin panel shows -
    # already caught once on real TRANSPORT-423015).
    _flat = [p for p in proposals if p.get("flat_price_codes")]
    if _flat:
        with st.expander(f"⚠️ {len(_flat)} route(s) show identical prices across modalities — "
                         f"likely a live-data read issue, not a document mismatch", expanded=True):
            st.caption("Two different vehicle classes should never legitimately cost the same. "
                      "When this app sees that, the more likely explanation is that Travel "
                      "Compositor's API returned 0.0 for a real supplement its own admin Prices "
                      "tab shows as nonzero — this app has no other field to read instead, so it "
                      "cannot tell the difference between 'genuinely no supplement' and 'the API "
                      "isn't disclosing one'. Check the Prices tab for these directly before "
                      "trusting this round's numbers for them.")
            for p in _flat:
                route = p["route"]
                price_bits = ", ".join(f"{o['min_pax']}-{o['max_pax']} pax ({o['code']}): {o['unit_price']}"
                                       for o in route.get("options") or []
                                       if o["code"] in p["flat_price_codes"])
                st.markdown(f"- **{route.get('name') or route.get('id')}**{_id_suffix(route)} · "
                           f"{price_bits} {route.get('currency') or ''} · status: *{p['status']}*")

    def _has_cheaper_price(p):
        return any(c["new"] < c["old"] for c in p.get("changes", []))

    # Safety threshold: a price drop >20% is likely an AI misread, not a real
    # price change.  These are excluded from bulk-accept buttons and need
    # individual confirmation.
    def _has_critical_drop(p):
        """True when any change is >CRITICAL_DROP_PCT cheaper than the live price."""
        for c in p.get("changes", []):
            if c["old"] > 0 and c["new"] < c["old"]:
                drop = (c["old"] - c["new"]) / c["old"]
                if drop > CRITICAL_DROP_PCT:
                    return True
        return False

    # Count routes with critical price drops (>20% cheaper)
    _critical_routes = [p for p in changed if _has_critical_drop(p)]

    if changed:
        st.markdown(f"### 🔴 {len(changed)} route(s) — price difference found")

    if _critical_routes:
        _names = ", ".join(f"**{p['route'].get('name') or p['route'].get('id')}**"
                           for p in _critical_routes)
        st.error(
            f"🚨 **{len(_critical_routes)} route(s) with >20% price drop** — "
            f"likely AI misread, please double-check before accepting!\n\n"
            f"Affected: {_names}"
        )

    acol1, acol2, acol3 = st.columns(3)
    with acol1:
        if st.button("✅ Accept all", key="pr_accept_all", use_container_width=True):
            for p in proposals:
                want = p["status"] == "changed"
                p["accepted"] = want
                ck = f"pr_ok_{p['index']}_{p.get('widget_token', 'g0')}"
                st.session_state[ck] = want
            st.rerun()
    with acol2:
        if st.button("✅ Accept higher only", key="pr_accept_higher", use_container_width=True):
            for p in proposals:
                want = p["status"] == "changed" and not _has_cheaper_price(p)
                p["accepted"] = want
                ck = f"pr_ok_{p['index']}_{p.get('widget_token', 'g0')}"
                st.session_state[ck] = want
            st.rerun()
    with acol3:
        if st.button("Clear all", key="pr_clear_all", use_container_width=True):
            for p in proposals:
                p["accepted"] = False
                ck = f"pr_ok_{p['index']}_{p.get('widget_token', 'g0')}"
                st.session_state[ck] = False
            st.rerun()

    for p in changed:
        route = p["route"]
        finding = p["finding"]
        head = f"**{route.get('name') or route.get('id')}**{_id_suffix(route)}"
        cols = st.columns([1, 6])
        with cols[0]:
            # Token, not just the index - see _stamp_proposal_widget_tokens for the confirmed bug
            # (a second run's route #0 arriving already ticked from the previous run's route #0).
            p["accepted"] = st.checkbox("Yes", value=p["accepted"],
                                        key=f"pr_ok_{p['index']}_{p.get('widget_token', 'g0')}")
        with cols[1]:
            st.markdown(head)
            # If this is a per-pax transport where every modality is a single-pax bracket
            # (minPax=maxPax=N — the structure created by the Vehicle→Pax converter), show a
            # small note: the document may only cover PAX1–4; PAX5+ use two-vehicle pricing
            # and must be recalculated with the converter when the base vehicle price changes.
            _route_opts = route.get("options") or []
            _is_converted = (
                route.get("price_per_pax", True)
                and len(_route_opts) >= 2
                and all(o.get("min_pax") == o.get("max_pax") for o in _route_opts)
            )
            if _is_converted:
                _orig_max = max((o.get("max_pax") or 1) for o in _route_opts)
                _doc_opts = p.get("changes") or []
                _missing_high = any(
                    (o.get("max_pax") or 1) > len(_doc_opts) and o.get("min_pax") == o.get("max_pax")
                    for o in _route_opts
                )
                if _missing_high or _orig_max > 4:
                    st.caption(
                        f"ℹ️ Per-pax transport (PAX1–{_orig_max}). "
                        "If the tariff only lists 1–4 pax, re-run the **Vehicle→Pax converter** "
                        "with the new vehicle price to recalculate PAX5+ (second-vehicle pricing)."
                    )
            # CONFIRMED REAL GAP (product owner): the AI's read price used to be take-it-or-
            # leave-it - a low-confidence or wrong read (like a bundled route with two
            # different underlying prices) had no way to be corrected other than rejecting the
            # whole row and fixing it some other way. Each bracket's "new" price is now directly
            # editable, pre-filled with what the AI read - overwrite it by hand and that's what
            # gets applied on Publish.
            for c in p["changes"]:
                pcol1, pcol2 = st.columns([3, 2])
                # CONFIRMED REAL REQUEST (product owner, 2026-09-11): "Hiace had three
                # supplements because of a high season and peak season time, but the app never
                # filled out the actual prices" - a single modality can carry several changes in
                # one round now, one per season the document states, each labelled with its own
                # date range so a human can tell them apart.
                _period_label = (f" ({c['start_date']} → {c['end_date']})"
                                 if c.get("start_date") or c.get("end_date") else "")
                with pcol2:
                    c["new"] = st.number_input(
                        f"New adult price ({c['min_pax']}-{c['max_pax']} pax){_period_label}",
                        min_value=0.0, step=1.0, value=float(c["new"]),
                        key=f"pr_price_{p['index']}_{c['code']}_{c.get('start_date') or ''}"
                            f"_{c.get('end_date') or ''}_{p.get('widget_token', 'g0')}",
                        label_visibility="collapsed")
                    if c.get("child_new") is not None:
                        c["child_new"] = st.number_input(
                            f"New child price ({c['min_pax']}-{c['max_pax']} pax){_period_label}",
                            min_value=0.0, step=1.0, value=float(c["child_new"]),
                            key=f"pr_child_{p['index']}_{c['code']}_{c.get('start_date') or ''}"
                                f"_{c.get('end_date') or ''}_{p.get('widget_token', 'g0')}",
                            label_visibility="collapsed")
                    if c.get("infant_new") is not None:
                        c["infant_new"] = st.number_input(
                            f"New infant price ({c['min_pax']}-{c['max_pax']} pax){_period_label}",
                            min_value=0.0, step=1.0, value=float(c["infant_new"]),
                            key=f"pr_infant_{p['index']}_{c['code']}_{c.get('start_date') or ''}"
                                f"_{c.get('end_date') or ''}_{p.get('widget_token', 'g0')}",
                            label_visibility="collapsed")
                with pcol1:
                    # CONFIRMED REAL REQUEST (product owner): red when the price to apply
                    # differs from what's already live, green when (after any hand-edit above)
                    # it now matches - a quick visual scan instead of reading every number.
                    _ccy = route.get('currency') or ''
                    # CONFIRMED REAL REQUEST (product owner, 2026-09-11): "the App must
                    # understand the difference between BasePrice (per vehicle or per Pax)". The
                    # same number means completely different money depending on this flag - a
                    # per-vehicle 95 is what the whole car costs, a per-person 95 is 95 x the
                    # party - and this screen never said which, so an operator could not tell
                    # whether a rate sheet's number had been applied on the right basis. Stated
                    # on every row now, read from the live record's own pricePerPax.
                    _basis = "per person" if route.get("price_per_pax", True) else "per vehicle"
                    _kind_label = " *(vehicle price)*" if c.get("write_kind") == "vehicle" \
                        else " *(price supplement)*" if c.get("write_kind") == "supplement" and kind != price_refresh.KIND_TRANSFER else ""
                    _new_period_label = "  ·  *new period*" if c.get("is_new_period") else ""
                    if abs(c["new"] - c["old"]) < 0.005:
                        st.markdown(f"{c['min_pax']}–{c['max_pax']} pax{_period_label}: {c['old']} → "
                                   f":green[**{c['new']}**] {_ccy} *{_basis}*{_kind_label}  ·  "
                                   f"*matches the live price*")
                    elif c["new"] < c["old"]:
                        _drop_pct = ((c["old"] - c["new"]) / c["old"] * 100) if c["old"] > 0 else 0
                        _is_critical = _drop_pct > CRITICAL_DROP_PCT * 100
                        if _is_critical:
                            st.markdown(f"{c['min_pax']}–{c['max_pax']} pax{_period_label}: {c['old']} → "
                                       f":red[**{c['new']}**] {_ccy} *{_basis}*{_kind_label}{_new_period_label}  ·  "
                                       f"🚨 **-{_drop_pct:.0f}% — likely AI misread, skipped by bulk accept**")
                        else:
                            st.markdown(f"{c['min_pax']}–{c['max_pax']} pax{_period_label}: {c['old']} → "
                                       f":orange[**{c['new']}**] {_ccy} *{_basis}*{_kind_label}{_new_period_label}  ·  "
                                       f"⚠️ *cheaper — requires individual acceptance*")
                    else:
                        st.markdown(f"{c['min_pax']}–{c['max_pax']} pax{_period_label}: {c['old']} → "
                                   f":red[**{c['new']}**] {_ccy} *{_basis}*{_kind_label}{_new_period_label}")
                    # Per-person breakdown for per-vehicle transports: show ceil(vehiclePrice/N)
                    # for each pax count so the operator can see what each passenger pays.
                    if c.get("per_person_info"):
                        _ppi = c["per_person_info"]
                        _pp_parts = [f"{n} pax→**{v:.0f}**" for n, v in sorted(_ppi.items())]
                        st.caption(
                            f"💡 Per person at new price: {',  '.join(_pp_parts)} {_ccy}  "
                            "*(use the Vehicle→Pax converter to convert pricing structure)*"
                        )
                    # Child price line — shown when present on the change (transport vehicle changes).
                    if c.get("child_old") is not None or c.get("child_new") is not None:
                        _co = c.get("child_old", 0.0)
                        _cn = c.get("child_new", 0.0)
                        _csrc = c.get("child_source", "")
                        _csrc_label = " *(from document)*" if _csrc == "document" \
                            else " *(scaled with adult)*" if _csrc == "scaled" else ""
                        if abs(_cn - _co) < 0.005:
                            st.markdown(f"&nbsp;&nbsp;&nbsp;↳ child: :green[**{_co}**] {_ccy} — *unchanged*")
                        else:
                            st.markdown(f"&nbsp;&nbsp;&nbsp;↳ child: {_co} → :red[**{_cn}**] {_ccy}{_csrc_label}")
                        if c.get("infant_new") is not None or (c.get("infant_old") is not None and c["infant_old"] > 0):
                            _io = c.get("infant_old", 0.0)
                            _in = c.get("infant_new", _io)
                            if abs(_in - _io) < 0.005:
                                st.markdown(f"&nbsp;&nbsp;&nbsp;↳ infant: :green[**{_io}**] {_ccy} — *unchanged*")
                            else:
                                st.markdown(f"&nbsp;&nbsp;&nbsp;↳ infant: {_io} → :red[**{_in}**] {_ccy}")
            bits = []
            if finding.get("matched_row"):
                bits.append(f'from the row *“{finding["matched_row"]}”*')
            if finding.get("confidence") and finding["confidence"] != "high":
                bits.append(f"**{finding['confidence']} confidence**")
            if finding.get("note"):
                bits.append(finding["note"])
            if p.get("currency_changed"):
                bits.append(f"⚠️ the document says **{finding['currency']}** but this transport is "
                            f"**{route.get('currency')}** — the price is applied as-is, not converted")
            if bits:
                st.caption("  ·  ".join(bits))
            # CONFIRMED FINAL TRANSPORT PRICE-STRUCTURE MODEL (product owner, 2026-09-11): "but
            # if we only update the Sedan price whey should the app touches even the Hiace price
            # supplement?" - the untouched-modality preview that used to run here was DELETED
            # entirely, not fixed: a round now reads, shows, computes, and writes exactly one
            # thing (the designated vehicle price, or the touched modality's own supplement) and
            # nothing else on the transport is mentioned, because nothing else is touched.
            #
            # CONFIRMED REAL REQUEST (product owner, 2026-09-11): "if a price is matching to a
            # modality which will be added to the price supplement, the app shall give one
            # example and show the human what the app would calculate and add to the product."
            # Called live (not read from p["supplement_examples"]) so a hand-edit to the "new
            # price" number above is reflected immediately. One line per changed PERIOD, not per
            # modality - see supplement_calculation_examples' own docstring.
            _all_options = [o for o in (route.get("options") or []) if not o.get("fetch_failed")]
            _changed_codes = {c["code"] for c in p["changes"]}
            _is_transfer = kind == price_refresh.KIND_TRANSFER
            _is_per_vehicle = (not route.get("price_per_pax", True)
                               and len(route.get("options") or []) >= 2)
            _examples = price_refresh.supplement_calculation_examples(route, p["changes"]) if not _is_transfer else []
            _base_option = None
            _base_price = None
            if not _is_transfer and len(_all_options) >= 2:
                _base_option = price_refresh._current_base_option(
                    _all_options, forced_bracket=route.get("base_bracket_override"),
                    per_pax=route.get("price_per_pax", True))
                _base_code_in_changes = next((c for c in p["changes"] if c["code"] == _base_option["code"]), None)
                _base_price = round(float(_base_code_in_changes["new"]) if _base_code_in_changes else _base_option["unit_price"], 2)
            _rows = []
            if _is_transfer:
                _by_code = {c["code"]: c for c in p["changes"]}
                for _r in _transfer_occupancy_rows(route, _by_code):
                    _adult = f"**{_r['adult']}**" if _r["changed"] else f"{_r['adult']}"
                    _st = "🔴 changed" if _r["changed"] else "✅ correct"
                    _rows.append(f"| {_r['occ']} pax | {_adult} {_ccy} | {_r['child']} | "
                                 f"{_r['infant']} | {_r['modality']} | {_st} |")
            for o in ([] if _is_transfer else
                      sorted(_all_options, key=lambda x: (x.get("min_pax", 0), x.get("max_pax", 0)))):
                _code = o.get("code") or o.get("name") or "?"
                _name = o.get("name") or _code
                _pax_label = f"{o.get('min_pax', '?')}–{o.get('max_pax', '?')} pax"
                if _code in _changed_codes:
                    _c = next(c for c in p["changes"] if c["code"] == _code)
                    _full = _c["new"]
                    _status = "🔴 changed" if _full != _c["old"] else "✅"
                    if _base_option and _code == _base_option["code"]:
                        _supp = "— *(base)*"
                    elif _base_price is not None:
                        _supp = f"+{round(_full - _base_price, 2)}"
                    else:
                        _supp = "—"
                    _rows.append(f"| {_pax_label} | **{_full}** {_ccy} | "
                                 f"{_base_price or _full} | {_supp} | {_name} | {_status} |")
                else:
                    _full = round(float(o.get("unit_price", 0)), 2)
                    if _is_per_vehicle:
                        _status = "✅"
                        _supp = "—"
                    else:
                        _status = "✅ correct"
                        if _base_option and _code == _base_option["code"]:
                            _supp = "— *(base)*"
                        elif _base_price is not None:
                            _supp = f"+{round(_full - _base_price, 2)}"
                        else:
                            _supp = "—"
                    _rows.append(f"| {_pax_label} | {_full} {_ccy} | "
                                 f"{_base_price or _full} | {_supp} | {_name} | {_status} |")
            if _rows:
                if _is_per_vehicle:
                    st.caption("⚠️ Price per vehicle")
                if _is_transfer:
                    st.markdown(
                        f"\n| Occupancy | Adult | Child | Infant | Modality | Status |\n"
                        f"|-----------|-------|-------|--------|----------|--------|\n"
                        + "\n".join(_rows)
                    )
                else:
                    st.markdown(
                        f"\n| Bracket | Full price/pax | Base price | Supplement | Modality | Status |\n"
                        f"|---------|---------------|------------|------------|----------|--------|\n"
                        + "\n".join(_rows)
                    )
            # CONFIRMED REAL GAP (product owner): no way to redirect the AI when it read the
            # wrong row (e.g. picked Marsa Allam's price for a bundled Port Ghalib/Marsa Allam
            # route) short of fixing the number by hand above. This re-reads ONLY this one
            # route, with the extra instruction folded in, and replaces its proposal in place -
            # every other route in the batch is untouched.
            with st.expander("\U0001f916 Not right? Tell the AI more about this route", expanded=False):
                route_hint = st.text_input(
                    "Extra instruction for this route only",
                    key=f"pr_hint_{p['index']}_{p.get('widget_token', 'g0')}",
                    placeholder="e.g. use the Port Ghalib price, not Marsa Allam")
                if st.button("\U0001f501 Re-read this route", key=f"pr_reread_{p['index']}",
                             disabled=not route_hint.strip()):
                    with st.spinner("Re-reading this route..."):
                        combined_hint = "\n".join(
                            x for x in [st.session_state.get("pr_category_hint", ""),
                                        (hint or "").strip(), route_hint.strip()] if x)
                        try:
                            single_finding = price_refresh.lookup_prices(
                                [route], st.session_state.pr_raw_text, human_hint=combined_hint
                            ).get(0)
                        except Exception as e:
                            st.error(f"Couldn't re-read this route: {friendly_error_message(e)}")
                            single_finding = None
                    if single_finding is not None:
                        rebuilt = _stamp_proposal_widget_tokens(price_refresh.build_proposals(
                            st.session_state.pr_routes, {p["index"]: single_finding}))
                        st.session_state.pr_proposals[p["index"]] = rebuilt[p["index"]]
                        st.rerun()
                    elif single_finding is None and route_hint.strip():
                        st.warning("The AI didn't find this route in the document even with the extra "
                                  "instruction - the current price is left as it was.")

    if unchanged:
        st.markdown(f"### ✅ {len(unchanged)} route(s) — prices correct")
        for p in unchanged:
            route = p["route"]
            _ccy_u = route.get('currency') or ''
            _opts_u = [o for o in (route.get("options") or []) if not o.get("fetch_failed")]
            _is_transfer_u = kind == price_refresh.KIND_TRANSFER
            _base_u = None
            _base_price_u = None
            if not _is_transfer_u and len(_opts_u) >= 2:
                _base_u = price_refresh._current_base_option(
                    _opts_u, forced_bracket=route.get("base_bracket_override"),
                    per_pax=route.get("price_per_pax", True))
                _base_price_u = round(float(_base_u.get("unit_price", 0)), 2)
            _rows_u = []
            if _is_transfer_u:
                for _r in _transfer_occupancy_rows(route, {}):
                    _rows_u.append(f"| {_r['occ']} pax | {_r['adult']} {_ccy_u} | "
                                   f"{_r['child']} | {_r['infant']} | {_r['modality']} |")
            for o in ([] if _is_transfer_u else
                      sorted(_opts_u, key=lambda x: (x.get("min_pax", 0), x.get("max_pax", 0)))):
                _full_u = round(float(o.get("unit_price", 0)), 2)
                _name_u = o.get("name") or o.get("code") or "?"
                _pax_u = f"{o.get('min_pax', '?')}–{o.get('max_pax', '?')} pax"
                if False:
                    pass
                else:
                    if _base_u and o.get("code") == _base_u.get("code"):
                        _supp_u = "— *(base)*"
                    elif _base_price_u is not None:
                        _supp_u = f"+{round(_full_u - _base_price_u, 2)}"
                    else:
                        _supp_u = "—"
                    _rows_u.append(f"| {_pax_u} | {_full_u} {_ccy_u} | "
                                   f"{_base_price_u or _full_u} | {_supp_u} | {_name_u} |")
            _child_u = round(route.get("base_child", 0.0), 2)
            _infant_u = round(route.get("base_infant", 0.0), 2)
            _child_line = ""
            if route.get("price_per_pax", True) and (_child_u > 0 or _infant_u > 0):
                _parts = []
                if _child_u > 0:
                    _parts.append(f"child: :green[**{_child_u}**]")
                if _infant_u > 0:
                    _parts.append(f"infant: {_infant_u}")
                _child_line = f" · {' · '.join(_parts)} {_ccy_u}"
            st.markdown(f":green[**{route.get('name')}**]{_id_suffix(route)}{_child_line}")
            if _rows_u:
                if _is_transfer_u:
                    st.markdown(
                        f"\n| Occupancy | Adult | Child | Infant | Modality |\n"
                        f"|-----------|-------|-------|--------|----------|\n"
                        + "\n".join(_rows_u)
                    )
                else:
                    st.markdown(
                        f"\n| Bracket | Full price/pax | Base price | Supplement | Modality |\n"
                        f"|---------|---------------|------------|------------|----------|\n"
                        + "\n".join(_rows_u)
                    )
    if absent:
        with st.expander(f"ℹ️ {len(absent)} TC route(s) not in this document — ignored unless you match by hand"):
            st.caption("These routes exist in TC but weren't found in the uploaded document. "
                      "This is normal when the document only covers one destination. "
                      "You can still match a price by hand if the document does list them under different wording.")
            for p in absent:
                route = p["route"]
                mcol1, mcol2, mcol3 = st.columns([3, 2, 1])
                with mcol1:
                    st.write(f"**{route.get('name')}**{_id_suffix(route)}")
                    # CONFIRMED REAL BUG (product owner, 2026-09-11): "the App... misses out on
                    # the price errors" - an FTS single-vehicle-round route that WAS matched to a
                    # rate-matrix row and DID have a price there, but couldn't be safely applied
                    # because this route's live option brackets don't exactly match FTS's 1-3/1-8
                    # convention (see lookup_prices_from_fts_matrix's own comment), used to land
                    # in this same "not found" bucket with no trace of why - indistinguishable
                    # from a route the document genuinely never priced. finding["matched_row"] is
                    # only ever set here when that happened (a plain not-found finding's own
                    # matched_row is ""), so its presence is what makes this a visible diagnostic
                    # instead of a silent drop.
                    if p["finding"].get("matched_row"):
                        st.warning(f"⚠️ {p['finding'].get('note') or 'Matched the document but could not be applied.'}")
                    st.caption(", ".join(f"{o['min_pax']}–{o['max_pax']} pax now {o['unit_price']}"
                                         for o in route["options"] if not o.get("fetch_failed")))
                with mcol2:
                    typed = st.number_input(
                        "New price per person/vehicle", min_value=0.0, step=1.0, value=0.0,
                        # Token, same reason as the other pr_ widgets - a hand-typed price from a
                        # previous run must not reappear under a new run's route #0.
                        key=f"pr_manual_{p['index']}_{p.get('widget_token', 'g0')}",
                        help="The base bracket's new price. The solo bracket is recalculated "
                             "from it using the same minimum-party rule.")
                with mcol3:
                    st.write("")
                    if st.button("Use", key=f"pr_use_{p['index']}", disabled=typed <= 0):
                        widest = max((o for o in route["options"] if not o.get("fetch_failed")),
                                     key=lambda o: (o["max_pax"] - o["min_pax"], -o["min_pax"]),
                                     default=None)
                        if widest:
                            manual = {"found": True, "minimum_pax": widest["min_pax"],
                                      "confidence": "high", "note": "price entered by hand",
                                      "matched_row": "entered by hand", "currency": "",
                                      "brackets": [{"min_pax": widest["min_pax"],
                                                    "max_pax": widest["max_pax"],
                                                    "price": float(typed),
                                                    "child_price": None, "infant_price": None}]}
                            rebuilt = _stamp_proposal_widget_tokens(price_refresh.build_proposals(
                                st.session_state.pr_routes, {p["index"]: manual}))
                            st.session_state.pr_proposals[p["index"]] = rebuilt[p["index"]]
                            st.rerun()
                        else:
                            # CONFIRMED REAL BUG (audit, 2026-08-28): every option on this route
                            # failed to fetch (fetch_failed=True), so `widest` is None and the
                            # click used to do nothing at all - no rerun, no message, the operator
                            # just sees the button appear not to work. Named explicitly instead.
                            st.error("Every bracket on this route failed to load from Travel "
                                    "Compositor, so there's nothing to price by hand yet. "
                                    "Re-run the price refresh and try again.")

    # ── Price supplement date range check (Transport only) ─────────────
    _EXPECTED_END = "2049-12-31"
    if kind == price_refresh.KIND_TRANSPORT:
        routes = st.session_state.get("pr_routes") or []
        date_issues = []
        for route in routes:
            for opt in route.get("options", []):
                raw_opt = opt.get("raw")
                if not isinstance(raw_opt, dict):
                    continue
                for pi, price in enumerate(raw_opt.get("prices") or []):
                    p_end = price.get("endDate") or ""
                    if p_end and p_end != _EXPECTED_END:
                        date_issues.append({
                            "transport_id": route["id"],
                            "transport_name": route["name"],
                            "option_code": opt["code"],
                            "option_name": opt.get("name", opt["code"]),
                            "price_index": pi,
                            "price_name": price.get("name", ""),
                            "current_start": price.get("startDate", ""),
                            "current_end": p_end,
                        })

        if date_issues:
            st.markdown("---")
            st.subheader(f"Price supplement date ranges ({len(date_issues)} issue(s))")
            st.info(
                f"These modality price supplements have an end date other than **{_EXPECTED_END}**. "
                f"Select the ones to fix — they will be updated together with the price changes below."
            )
            new_end = st.date_input(
                "New end date for selected supplements",
                value=__import__("datetime").date(2049, 12, 31),
                key="pr_date_fix_end",
            )
            new_end_str = new_end.strftime("%Y-%m-%d") if new_end else _EXPECTED_END

            pr_date_selections = {}
            for i, issue in enumerate(date_issues):
                label = (
                    f"{issue['transport_name']} — {issue['option_name']}: "
                    f"'{issue['price_name']}' "
                    f"({issue['current_start']} -> **{issue['current_end']}**)"
                )
                pr_date_selections[i] = st.checkbox(label, value=True, key=f"pr_datefix_{i}")

            chosen_date_fixes = [date_issues[i] for i, sel in pr_date_selections.items() if sel]
            st.session_state.pr_date_fixes = chosen_date_fixes
            st.session_state.pr_date_fix_end_val = new_end_str
        else:
            st.session_state.pop("pr_date_fixes", None)

    st.markdown("---")
    st.subheader("3 — Apply")
    accepted = [p for p in proposals if p.get("accepted") and p.get("changes")]
    date_fixes = st.session_state.get("pr_date_fixes") or []
    date_fix_end = st.session_state.get("pr_date_fix_end_val", _EXPECTED_END)


    if date_fixes:
        st.warning(f"This changes prices on **{len(accepted)} live {kind.lower()}(s)** and fixes "
                   f"**{len(date_fixes)} price supplement date(s)** for supplier {supplier_id}.")
    else:
        st.warning(f"This changes prices on **{len(accepted)} live {kind.lower()}(s)** for supplier "
                   f"{supplier_id}. Nothing else is touched.")
    has_work = accepted or date_fixes

    # --- Bulk AI instruction tool ---
    _bulk_msg = st.session_state.pop("pr_bulk_ai_msg", None)
    if _bulk_msg:
        if _bulk_msg[0] == "ok":
            st.success(_bulk_msg[1])
        else:
            st.error(_bulk_msg[1])
    if accepted:
        with st.expander("🤖 Bulk AI adjustment (apply one instruction to all proposals)", expanded=False):
            bulk_instr = st.text_input(
                "Instruction for all accepted proposals",
                key="pr_bulk_ai_instruction",
                placeholder="e.g. set all infant prices to 14 USD, or increase all child prices by 5%")
            if st.button("Apply instruction to all proposals", key="pr_bulk_ai_apply",
                         disabled=not (bulk_instr or "").strip()):
                _changes_summary = []
                for p in accepted:
                    route = p["route"]
                    _changes_summary.append({
                        "index": p["index"],
                        "route_name": route.get("name", route.get("route_name", "")),
                        "changes": [
                            {"code": c["code"], "min_pax": c["min_pax"], "max_pax": c["max_pax"],
                             "new": c["new"], "child_new": c.get("child_new", 0),
                             "infant_new": c.get("infant_new", 0)}
                            for c in p.get("changes", [])
                        ]
                    })
                _schema = {
                    "type": "object",
                    "properties": {
                        "proposals": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "index": {"type": "integer"},
                                    "changes": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "code": {"type": "string"},
                                                "new": {"type": "number"},
                                                "child_new": {"type": "number"},
                                                "infant_new": {"type": "number"}
                                            },
                                            "required": ["code", "new", "child_new", "infant_new"]
                                        }
                                    }
                                },
                                "required": ["index", "changes"]
                            }
                        }
                    },
                    "required": ["proposals"]
                }
                with st.spinner("Applying bulk instruction..."):
                    try:
                        import json as _json
                        _sys = (
                            "You are a price-adjustment assistant. You receive a JSON list of travel "
                            "transfer proposals, each containing price brackets with fields:\n"
                            "- 'new': adult price per person\n"
                            "- 'child_new': child price per person\n"
                            "- 'infant_new': infant price per person\n\n"
                            "Apply the human's instruction to EVERY proposal and EVERY bracket. "
                            "When the instruction says 'set X to Y', replace that field with Y in "
                            "every bracket. When it says 'increase by Z%', multiply by (1 + Z/100). "
                            "Return the COMPLETE list with ALL fields — changed and unchanged. "
                            "Round all prices to 2 decimal places."
                        )
                        _user = (
                            f"INSTRUCTION: {bulk_instr.strip()}\n\n"
                            f"PROPOSALS:\n{_json.dumps(_changes_summary, indent=2)}"
                        )
                        result = _call_claude(_sys, _user, "claude-sonnet-5", max_tokens=8192,
                                              input_schema=_schema)
                        raw_proposals = result.get("proposals") or []
                        if isinstance(raw_proposals, str):
                            try:
                                raw_proposals = _json.loads(raw_proposals)
                            except (ValueError, TypeError):
                                raw_proposals = []
                        _updated = {}
                        for r in raw_proposals:
                            changes_list = r.get("changes") or []
                            if isinstance(changes_list, str):
                                try:
                                    changes_list = _json.loads(changes_list)
                                except (ValueError, TypeError):
                                    changes_list = []
                            _updated[r["index"]] = {c["code"]: c for c in changes_list}
                        _count = 0
                        for p in accepted:
                            idx = p["index"]
                            if idx in _updated:
                                for c in p.get("changes", []):
                                    upd = _updated[idx].get(c["code"])
                                    if upd:
                                        if abs(upd["new"] - c["new"]) >= 0.005:
                                            c["new"] = round(upd["new"], 2)
                                            _count += 1
                                        if abs(upd.get("child_new", 0) - c.get("child_new", 0)) >= 0.005:
                                            c["child_new"] = round(upd["child_new"], 2)
                                            _count += 1
                                        if abs(upd.get("infant_new", 0) - c.get("infant_new", 0)) >= 0.005:
                                            c["infant_new"] = round(upd["infant_new"], 2)
                                            _count += 1
                        st.session_state.pr_proposals = _stamp_proposal_widget_tokens(
                            st.session_state.pr_proposals)
                        st.session_state["pr_bulk_ai_msg"] = (
                            "ok", f"✅ Bulk instruction applied — {_count} value(s) changed across "
                                  f"{len(accepted)} proposal(s).")
                        st.rerun()
                    except Exception as e:
                        st.session_state["pr_bulk_ai_msg"] = (
                            "err", f"Couldn't apply bulk instruction: {friendly_error_message(e)}")
                        st.rerun()

    _higher_only_accepted = [p for p in accepted
                             if any(c["new"] > c["old"] for c in p.get("changes", []))]
    _n_higher = len(_higher_only_accepted)
    _has_any_cheaper = any(any(c["new"] < c["old"] for c in p.get("changes", []))
                           for p in accepted)
    bcol1, bcol2 = st.columns(2)
    with bcol1:
        btn_label = f"Update {len(accepted)} {kind.lower()}(s)" if accepted else "Apply date fixes only"
        if date_fixes and accepted:
            btn_label = f"Update {len(accepted)} {kind.lower()}(s) + fix {len(date_fixes)} date(s)"
        _btn_all = st.button(btn_label, type="primary", disabled=not has_work, key="pr_apply")
    with bcol2:
        _btn_higher = st.button(
            f"Update only higher prices ({_n_higher} route(s))",
            disabled=not _higher_only_accepted,
            key="pr_apply_higher") if _has_any_cheaper else False
    _do_apply = _btn_all or _btn_higher
    if _do_apply:
        bar = st.progress(0.0, text="Updating...")

        def _tick2(done, total, name):
            bar.progress(min(done / max(total, 1), 1.0), text=f"Updating {name} ({done}/{total})")

        if accepted:
            _apply_proposals = proposals
            if _btn_higher:
                import copy
                _apply_proposals = copy.deepcopy(proposals)
                for p in _apply_proposals:
                    if p.get("accepted") and p.get("changes"):
                        p["changes"] = [c for c in p["changes"] if c["new"] >= c["old"]]
                        if not p["changes"]:
                            p["accepted"] = False
            st.session_state.pr_result = price_refresh.apply_proposals(
                client, supplier_id, _apply_proposals, progress=_tick2)
        else:
            st.session_state.pr_result = {"updated": [], "failed": [], "skipped": []}

        if date_fixes:
            date_fix_results = []
            by_option = {}
            for fix in date_fixes:
                key = (fix["transport_id"], fix["option_code"])
                by_option.setdefault(key, []).append(fix)
            for (t_id, opt_code), _ in by_option.items():
                try:
                    opt = client.get_transport_option(supplier_id, t_id, opt_code)
                except Exception as e:
                    date_fix_results.append({"option_code": opt_code, "ok": False, "detail": str(e)})
                    continue
                changed = False
                for price in (opt.get("prices") or []):
                    p_end = price.get("endDate") or ""
                    if p_end and p_end != date_fix_end:
                        price["endDate"] = date_fix_end
                        changed = True
                if not changed:
                    date_fix_results.append({"option_code": opt_code, "ok": True, "detail": "already correct"})
                    continue
                try:
                    resp = client.update_transport_option(supplier_id, t_id, opt)
                except Exception as e:
                    date_fix_results.append({"option_code": opt_code, "ok": False, "detail": str(e)})
                    continue
                if isinstance(resp, dict) and "error" in resp:
                    date_fix_results.append({"option_code": opt_code, "ok": False,
                                             "detail": str(resp.get("message") or resp.get("error"))})
                else:
                    date_fix_results.append({"option_code": opt_code, "ok": True,
                                             "detail": f"endDate -> {date_fix_end}"})
            st.session_state.pr_date_fix_results = date_fix_results

        bar.empty()
        st.rerun()

    result = st.session_state.get("pr_result")
    if result:
        if result["updated"]:
            st.success(f"✅ {len(result['updated'])} {kind.lower()}(s) repriced.")
            for u in result["updated"]:
                st.write(f"- {u['name']}: " + ", ".join(
                    f"{c['min_pax']}–{c['max_pax']} pax {c['old']} → {c['new']}" for c in u["changes"]))
                # CONFIRMED REAL DIAGNOSTIC NEED (product owner, 2026-09-11): a "repriced" success
                # here has been reported to NOT show up in Travel Compositor's own admin Prices
                # tab afterwards. Rather than guess again, this shows the EXACT request body we
                # sent and the EXACT body TC handed back for that route, so the next time this
                # happens the raw evidence needed to tell "TC silently dropped our write" apart
                # from "we wrote the wrong option" is right here, no Postman round-trip needed.
                _dbg = u.get("debug")
                if _dbg:
                    with st.expander(f"\U0001f50d Raw request/response for {u['name']} (debug)"):
                        st.write(f"write_kind: `{_dbg.get('write_kind')}`")
                        if _dbg.get("transport_request") is not None:
                            st.caption("Transport (parent) request body:")
                            st.json(_dbg["transport_request"])
                            st.caption("Transport (parent) response:")
                            st.json(_dbg["transport_response"])
                        for req, resp in zip(_dbg.get("option_requests", []),
                                             _dbg.get("option_responses", [])):
                            st.caption(f"Option {req['code']} request body:")
                            st.json(req["payload"])
                            st.caption(f"Option {resp['code']} response:")
                            st.json(resp["response"])
        if result["failed"]:
            st.error(f"❌ {len(result['failed'])} failed:")
            for f in result["failed"]:
                st.write(f"- **{f.get('name')}**: {f.get('detail')}")
                if f.get("debug"):
                    with st.expander(f"\U0001f50d Raw request/response for {f.get('name')} (debug)"):
                        st.json(f["debug"])

        date_fix_results = st.session_state.get("pr_date_fix_results")
        if date_fix_results:
            st.markdown("---")
            st.subheader("Date fix results")
            ok_fixes = [r for r in date_fix_results if r["ok"]]
            failed_fixes = [r for r in date_fix_results if not r["ok"]]
            if ok_fixes:
                st.success(f"{len(ok_fixes)} price supplement date(s) fixed.")
                for r in ok_fixes:
                    st.write(f"- Option `{r['option_code']}`: {r['detail']}")
            if failed_fixes:
                st.error(f"{len(failed_fixes)} date fix(es) failed:")
                for r in failed_fixes:
                    st.write(f"- Option `{r['option_code']}`: {r['detail']}")

        if st.button("\U0001f195 Start again", key="pr_new"):
            for key in ("pr_proposals", "pr_routes", "pr_raw_text", "pr_result", "pr_read_warnings",
                        "pr_price_table", "pr_category_pending", "pr_category_hint",
                         "pr_date_fixes", "pr_date_fix_end", "pr_date_fix_results"):
                st.session_state.pop(key, None)
            st.rerun()


def render_ticket_price_refresh_flow(client):
    """Update the occupancy prices of Tickets that already exist, from a new rate sheet - Phase
    1 of the product-owner's request (2026-08-25): "the next developement must be done, when we
    are talking about updating Tickets or ClosedTours for the new Seasons with new prices... The
    logic we have build for transfers and transports are great... Could we plan this the same
    for Tickets and closedtours." Explicitly scoped to base/occupancy price only, per "yes,
    please start with phase 1" - a Peak Season supplement is never added here (Phase 2) and an
    existing language-choice supplement's own price is never touched here (Phase 3).

    Same review pattern as render_price_refresh_flow (Transfer/Transport) above: the list of
    Tickets/Modalities comes from Travel Compositor, the document is only asked what each known
    CODE now costs, and nothing but occupancyPrices ever changes - dates, languages, supplements
    and modality structure are left exactly as they are."""
    st.header("\U0001f39f️ Refresh Ticket prices from a rate sheet")
    st.caption("For a rate sheet covering Tickets that already exist. The list of Tickets/"
              "Modalities comes from Travel Compositor, not from the document — the document is "
              "only asked what each known CODE now costs. Nothing is created, and **only the "
              "occupancy prices change** — dates, languages, supplements and modality structure "
              "are left exactly as they are. Phase 1 only: Peak Season supplements and "
              "language-choice supplement prices are not touched by this screen yet.")

    if st.session_state.suppliers_cache is None:
        with st.spinner("Loading supplier list…"):
            try:
                st.session_state.suppliers_cache = client.get_all_suppliers()
            except Exception as e:
                st.error(f"Couldn't load the supplier list: {friendly_error_message(e)}")
                st.session_state.suppliers_cache = []
    momira = momira_active_suppliers(st.session_state.suppliers_cache)
    supplier_id = None
    if momira:
        options = {f"{x.get('commercialName') or x.get('legalName')} — ID {x.get('id')}": str(x.get("id"))
                   for x in momira}
        supplier_id = options[st.selectbox("Supplier", list(options.keys()), key="tpr_supplier")]
    else:
        st.error("Could not load the supplier list from Travel Compositor.")
        with st.expander("⚠️ Emergency manual entry"):
            st.caption("Only use this if the supplier list above failed to load - type the numeric Travel Compositor supplier ID directly.")
            supplier_id = st.text_input("Supplier ID (numeric)", key="tpr_supplier_manual").strip()

    st.subheader("1 — The new rate sheet")
    url = st.text_input("Rate sheet URL (optional)", key="tpr_url")
    files = st.file_uploader("Upload the rate sheet", type=["pdf", "docx", "xlsx", "pptx", "csv", "xml", "html", "htm", "png", "jpg", "jpeg", "webp"],
                             accept_multiple_files=True, key="tpr_files")
    hint = st.text_input("Instruction (optional)", key="tpr_hint",
                         placeholder="e.g. only the Alexandria tours section")

    if st.button("\U0001f50d Read prices for this supplier's Tickets", type="primary",
                 disabled=not supplier_id, key="tpr_read"):
        raw_parts = []
        if url:
            page_text, page_err = _fetch_url_text_safe(url)
            if page_text is not None:
                raw_parts.append(page_text)
            else:
                st.warning(f"⚠️ Couldn't fetch that URL: {page_err}.")
        for uploaded in (files or []):
            suffix = os.path.splitext(uploaded.name)[1]
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(uploaded.getbuffer())
                tmp_path = tmp.name
            raw_parts.append(extract_raw_text(tmp_path))
            os.remove(tmp_path)
        if not raw_parts:
            st.error("No document to read — upload a rate sheet or give a URL.")
        else:
            raw_text = "\n\n".join(raw_parts)
            bar = st.progress(0.0, text="Reading this supplier's Tickets from Travel Compositor…")

            def _tick(done, total, name):
                bar.progress(min(done / max(total, 1), 1.0), text=f"Reading {name} ({done}/{total})")

            routes, err = price_refresh.load_supplier_tickets(client, supplier_id, progress=_tick)
            bar.empty()
            if err:
                st.error(f"Couldn't read this supplier's Tickets: {err}")
            elif not routes:
                st.warning("This supplier has no Tickets yet. Create them with "
                           "**Create & Update Products → Ticket** first; this flow only updates "
                           "what already exists.")
            else:
                with st.spinner(f"Looking up prices for {len(routes)} Modality(ies) in the document…"):
                    try:
                        findings = price_refresh.lookup_ticket_prices(routes, raw_text, human_hint=hint)
                    except Exception as e:
                        st.error(f"Couldn't read the document: {friendly_error_message(e)}")
                        findings = None
                if findings is not None:
                    # Check for itinerary changes (description/includes/excludes)
                    with st.spinner("Checking for itinerary changes…"):
                        try:
                            itinerary_findings = price_refresh.lookup_ticket_itinerary(routes, raw_text)
                        except Exception:
                            itinerary_findings = {}
                    itinerary_diffs = {}
                    for ri, itin in itinerary_findings.items():
                        if ri < len(routes):
                            diff = price_refresh.compare_ticket_itinerary(routes[ri], itin)
                            if diff.get("has_changes"):
                                itinerary_diffs[ri] = {**diff, "doc": itin}
                    st.session_state.tpr_routes = routes
                    st.session_state.tpr_proposals = _stamp_proposal_widget_tokens(
                        price_refresh.build_ticket_proposals(routes, findings))
                    st.session_state.tpr_raw_text = raw_text
                    st.session_state.tpr_itinerary_diffs = itinerary_diffs
                    st.session_state.pop("tpr_result", None)
                    # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): see the matching fix
                    # in render_price_refresh_flow (Transfer/Transport) - this st.rerun() used to
                    # fire unconditionally after every branch, wiping the "no document"/"couldn't
                    # read"/"no Tickets yet" error or warning before the operator could read it
                    # and leaving the previous rate sheet's proposals on screen looking fresh.
                    # Moved inside the one branch that actually produced a new result.
                    st.rerun()

    proposals = st.session_state.get("tpr_proposals")
    if not proposals:
        return

    changed = [p for p in proposals if p["status"] == "changed"]
    unchanged = [p for p in proposals if p["status"] == "unchanged"]
    absent = [p for p in proposals if p["status"] == "not_in_document"]
    blocked = [p for p in proposals if p["status"] == "blocked_unreadable"]
    unsupported = [p for p in proposals if p["status"] == "unsupported_price_type"]
    all_zero_t = [p for p in proposals if p["status"] == "blocked_all_zero"]

    st.subheader("2 — Check the new prices & operational end date")
    _tsummary = [f"{len(changed)} Modality(ies) would change", f"{len(unchanged)} already match the document"]
    if absent:
        _tsummary.append(f"{len(absent)} not in this document (ignored)")
    if blocked:
        _tsummary.append(f"{len(blocked)} could not be read")
    if unsupported:
        _tsummary.append(f"{len(unsupported)} not supported yet (SERVICE pricing)")
    if all_zero_t:
        _tsummary.append(f"{len(all_zero_t)} blocked — all prices read as zero")
    st.caption(" · ".join(_tsummary))

    # CONFIRMED PRODUCT-OWNER REQUEST (2026-11-09): ticket price refresh must DUPLICATE the
    # modality (POST) instead of updating in-place (PUT).  The original stays untouched; a new
    # modality is created with the new prices and new date range.
    from datetime import date as _date, timedelta as _timedelta
    # Find the latest endDate across all changed modalities — the new season starts the day after
    _cur_end_date = None
    _cur_end_str = None
    for _p in changed:
        _raw = (_p.get("route") or {}).get("raw") or {}
        _end = _raw.get("endDate")
        if _end:
            try:
                _parsed = _date.fromisoformat(str(_end)[:10])
                if _cur_end_date is None or _parsed > _cur_end_date:
                    _cur_end_date = _parsed
                    _cur_end_str = _end
            except (ValueError, TypeError):
                pass
    # New season starts the day after the existing modality ends
    _default_start = (_cur_end_date + _timedelta(days=1)) if _cur_end_date else _date.today()
    _default_end = _default_start.replace(year=_default_start.year + 1)
    if _cur_end_str:
        st.info(f"ℹ️ Current operational end date on the existing Modality: **{_cur_end_str}** "
                f"— new modality will start on **{_default_start.strftime('%d.%m.%Y')}** (next day)")
    col_start, col_end = st.columns(2)
    with col_start:
        tpr_new_start = st.date_input(
            "Start date for the NEW Modality",
            value=_default_start,
            min_value=_default_start,
            format="DD/MM/YYYY",
            key="tpr_new_start_date",
            help="Defaults to the day after the existing modality's end date.",
        )
    with col_end:
        tpr_new_end = st.date_input(
            "End date for the NEW Modality",
            value=_default_end,
            min_value=_default_start,
            format="DD/MM/YYYY",
            key="tpr_new_end_date",
            help="Sets the endDate on each newly created Modality.",
        )
    tpr_update_dates = st.checkbox(
        "Set date range on the new modality (recommended)",
        value=True, key="tpr_update_dates_cb"
    )

    if blocked:
        st.error(f"\U0001f6ab **{len(blocked)} Modality(ies) could not be fully read from Travel "
                f"Compositor** and have been left untouched. Re-run the price refresh and they "
                f"should load.")
        for p in blocked:
            st.markdown(f"- **{p['route'].get('name') or '(unnamed)'}**")

    if all_zero_t:
        st.error(
            f"⛔ **{len(all_zero_t)} Modality(ies) have all prices reading as 0** — the document "
            f"does not contain usable prices for these. They cannot be applied."
        )
        for p in all_zero_t:
            st.markdown(f"- **{p['route'].get('name') or '(unnamed)'}**")

    if unsupported:
        with st.expander(f"⚠️ {len(unsupported)} Modality(ies) not supported yet "
                         f"(SERVICE pricing)"):
            st.caption("SERVICE-priced Modalities (one flat total per booking) are not yet "
                      "supported — update those by hand for now.")
            for p in unsupported:
                route = p["route"]
                st.markdown(f"- **{route.get('name') or '(unnamed)'}** — priceType "
                           f"`{route.get('price_type') or '?'}`")

    def _has_critical_drop_ticket(p):
        for c in p.get("changes", []):
            if c["old"] > 0 and c["new"] < c["old"]:
                if (c["old"] - c["new"]) / c["old"] > CRITICAL_DROP_PCT:
                    return True
        return False

    _critical_tickets = [p for p in changed if _has_critical_drop_ticket(p)]
    if _critical_tickets:
        _tnames = ", ".join(f"**{p['route'].get('name') or '(unnamed)'}**"
                            for p in _critical_tickets)
        st.error(
            f"🚨 **{len(_critical_tickets)} modality(ies) with >20% price drop** — "
            f"likely AI misread, please double-check before accepting!\n\n"
            f"Affected: {_tnames}"
        )

    acol1, acol2 = st.columns([1, 4])
    with acol1:
        if st.button("✅ Accept all", key="tpr_accept_all", use_container_width=True):
            for p in proposals:
                want = p["status"] == "changed"
                p["accepted"] = want
                ck = f"tpr_ok_{p['index']}_{p.get('widget_token', 'g0')}"
                st.session_state[ck] = want
            st.rerun()
    with acol2:
        if st.button("Clear all", key="tpr_clear_all"):
            for p in proposals:
                p["accepted"] = False
                ck = f"tpr_ok_{p['index']}_{p.get('widget_token', 'g0')}"
                st.session_state[ck] = False
            st.rerun()

    for p in changed:
        route = p["route"]
        finding = p["finding"]
        head = f"**{route.get('name')}**  ·  `{route.get('ticket_code')}/{route.get('modality_code')}`"
        cols = st.columns([1, 6])
        with cols[0]:
            p["accepted"] = st.checkbox("Yes", value=p["accepted"],
                                        key=f"tpr_ok_{p['index']}_{p.get('widget_token', 'g0')}")
        with cols[1]:
            st.markdown(head)
            _is_dist = route.get("price_type") == "DISTRIBUTION"
            for c in p["changes"]:
                pcol1, pcol2 = st.columns([3, 2])
                _pax_label = "per person" if _is_dist else f"{c['min_pax']} pax"
                with pcol2:
                    c["new"] = st.number_input(
                        f"New adult price ({_pax_label})", min_value=0.0, step=1.0,
                        value=float(c["new"]),
                        key=f"tpr_price_{p['index']}_{c['code']}_{p.get('widget_token', 'g0')}",
                        label_visibility="collapsed")
                with pcol1:
                    _ccy = route.get('currency') or ''
                    if abs(c["new"] - c["old"]) < 0.005:
                        st.markdown(f"{_pax_label}: {c['old']} → :green[**{c['new']}**] {_ccy}  ·  "
                                   f"*matches the live price*")
                    else:
                        _drop_pct_t = ((c["old"] - c["new"]) / c["old"] * 100) if c["old"] > 0 and c["new"] < c["old"] else 0
                        if _drop_pct_t > CRITICAL_DROP_PCT * 100:
                            st.markdown(f"{_pax_label}: {c['old']} → :red[**{c['new']}**] {_ccy}  ·  "
                                       f"🚨 **-{_drop_pct_t:.0f}% — likely AI misread, skipped by bulk accept**")
                        else:
                            st.markdown(f"{_pax_label}: {c['old']} → :red[**{c['new']}**] {_ccy}")
                    if c.get("child_new") is not None:
                        st.caption(f"child ({_pax_label}): "
                                  f"{c.get('child_old') if c.get('child_old') is not None else '?'} → "
                                  f"{c['child_new']} {_ccy} (from the document)")
                    elif c.get("child_old") is not None:
                        st.caption(f"child ({_pax_label}) moves with the adult price "
                                  f"(document gave no separate child price)")
            bits = []
            if finding.get("matched_row"):
                bits.append(f'from the row *“{finding["matched_row"]}”*')
            if finding.get("confidence") and finding["confidence"] != "high":
                bits.append(f"**{finding['confidence']} confidence**")
            if finding.get("note"):
                bits.append(finding["note"])
            if p.get("currency_changed"):
                bits.append(f"⚠️ the document says **{finding['currency']}** but this Ticket is "
                            f"**{route.get('currency')}** — the price is applied as-is, not converted")
            if bits:
                st.caption("  ·  ".join(bits))
            with st.expander("\U0001f916 Not right? Tell the AI more about this Ticket", expanded=False):
                route_hint = st.text_input(
                    "Extra instruction for this Ticket only",
                    key=f"tpr_hint_{p['index']}_{p.get('widget_token', 'g0')}",
                    placeholder="e.g. use the half-day price, not the full-day one")
                if st.button("\U0001f501 Re-read this Ticket", key=f"tpr_reread_{p['index']}",
                             disabled=not route_hint.strip()):
                    with st.spinner("Re-reading this Ticket..."):
                        combined_hint = "\n".join(
                            x for x in [(hint or "").strip(), route_hint.strip()] if x)
                        try:
                            single_finding = price_refresh.lookup_ticket_prices(
                                [route], st.session_state.tpr_raw_text, human_hint=combined_hint
                            ).get(0)
                        except Exception as e:
                            st.error(f"Couldn't re-read this Ticket: {friendly_error_message(e)}")
                            single_finding = None
                    if single_finding is not None:
                        rebuilt = _stamp_proposal_widget_tokens(price_refresh.build_ticket_proposals(
                            st.session_state.tpr_routes, {p["index"]: single_finding}))
                        st.session_state.tpr_proposals[p["index"]] = rebuilt[p["index"]]
                        st.rerun()
                    elif single_finding is None and route_hint.strip():
                        st.warning("The AI didn't find this code in the document even with the "
                                  "extra instruction - the current price is left as it was.")

    if unchanged:
        with st.expander(f"➖ {len(unchanged)} already at the document's price"):
            for p in unchanged:
                route = p["route"]
                price_bits = ", ".join(f"{o['min_pax']} pax: {o['unit_price']}"
                                       for o in (route.get("options") or []))
                st.markdown(f"- **{route.get('name')}**  ·  :green[{price_bits}] "
                           f"{route.get('currency') or ''}")
    if absent:
        # CONFIRMED PRODUCT-OWNER REQUEST (2026-08-28): "the human shall review if the matched
        # tickets with the new documents are correct. Same as with transfers" - closing the one
        # gap between this screen and render_price_refresh_flow's (Transfer/Transport) own
        # "not found" section: a ticket the AI didn't match still gets a manual price + "Use"
        # button here, exactly like a transfer/transport route does, instead of being a
        # dead-end read-only list.
        with st.expander(f"ℹ️ {len(absent)} TC ticket(s) not in this document — ignored unless you match by hand"):
            st.caption("These tickets exist in TC but weren't found in the uploaded document. "
                      "This is normal when the document only covers some products. "
                      "You can still match a price by hand if the document lists them under different wording.")
            for p in absent:
                route = p["route"]
                mcol1, mcol2, mcol3 = st.columns([3, 2, 1])
                with mcol1:
                    st.write(f"**{route.get('name')}**  ·  `{route.get('ticket_code')}/"
                            f"{route.get('modality_code')}`")
                    st.caption(", ".join(f"{o['min_pax']} pax now {o['unit_price']}"
                                         for o in (route.get("options") or [])))
                with mcol2:
                    typed = st.number_input(
                        "New adult price per person",
                        min_value=0.0, step=1.0, value=0.0,
                        # Token, same reason as the other tpr_ widgets - a hand-typed price from
                        # a previous run must not reappear under a new run's route #0.
                        key=f"tpr_manual_{p['index']}_{p.get('widget_token', 'g0')}",
                        help="The widest occupancy bracket's new price. The solo bracket, if "
                             "any, is recalculated from it using the same minimum-party rule.")
                with mcol3:
                    st.write("")
                    if st.button("Use", key=f"tpr_use_{p['index']}", disabled=typed <= 0):
                        widest = max(route.get("options") or [],
                                     key=lambda o: (o["max_pax"] - o["min_pax"], -o["min_pax"]),
                                     default=None)
                        if widest:
                            manual = {"found": True, "minimum_pax": widest["min_pax"],
                                      "confidence": "high", "note": "price entered by hand",
                                      "matched_row": "entered by hand", "currency": "",
                                      "brackets": [{"min_pax": widest["min_pax"],
                                                    "max_pax": widest["max_pax"],
                                                    "price": float(typed),
                                                    "child_price": None, "infant_price": None}]}
                            rebuilt = _stamp_proposal_widget_tokens(price_refresh.build_ticket_proposals(
                                st.session_state.tpr_routes, {p["index"]: manual}))
                            st.session_state.tpr_proposals[p["index"]] = rebuilt[p["index"]]
                            st.rerun()
                        else:
                            # Same defensive fix as the Transfer/Transport "Use" button above -
                            # this Modality has no readable occupancy bracket to price by hand.
                            st.error("This Modality has no occupancy bracket to price by hand. "
                                    "Re-run the price refresh and try again.")

    # ── Itinerary change detection ────────────────────────────────────
    itinerary_diffs = st.session_state.get("tpr_itinerary_diffs") or {}
    if itinerary_diffs:
        st.subheader(f"2b — Itinerary changes detected ({len(itinerary_diffs)})")
        st.info("The document contains description/includes/excludes text that differs from "
                "what is currently live in Travel Compositor. Review and confirm which changes "
                "to apply alongside the new modality.")
        _itin_accepted = st.session_state.setdefault("tpr_itinerary_accepted", {})
        for ri, diff_data in itinerary_diffs.items():
            route = proposals[ri]["route"] if ri < len(proposals) else {}
            ticket_label = route.get("name") or f"Ticket index {ri}"
            ticket_code = route.get("ticket_code") or ""
            with st.expander(f"📝 {ticket_label}", expanded=True):
                changes = diff_data.get("changes") or {}
                if "description" in changes:
                    st.markdown("**Description changed:**")
                    _old_desc = price_refresh._strip_html(changes["description"]["old"])
                    _new_desc = price_refresh._strip_html(changes["description"]["new"])
                    col_old, col_new = st.columns(2)
                    with col_old:
                        st.caption("Current (TC)")
                        st.text_area("", value=_old_desc, height=150,
                                    disabled=True, key=f"tpr_itin_old_desc_{ri}")
                    with col_new:
                        st.caption("New (document)")
                        st.text_area("", value=_new_desc, height=150,
                                    disabled=True, key=f"tpr_itin_new_desc_{ri}")

                if "includes" in changes:
                    st.markdown("**Includes changed:**")
                    _old_inc = changes["includes"]["old"]
                    _new_inc = changes["includes"]["new"]
                    added = [x for x in _new_inc if x not in _old_inc]
                    removed = [x for x in _old_inc if x not in _new_inc]
                    if added:
                        st.markdown("  ".join(f":green[+ {a}]" for a in added))
                    if removed:
                        st.markdown("  ".join(f":red[- {r}]" for r in removed))

                if "excludes" in changes:
                    st.markdown("**Excludes changed:**")
                    _old_exc = changes["excludes"]["old"]
                    _new_exc = changes["excludes"]["new"]
                    added = [x for x in _new_exc if x not in _old_exc]
                    removed = [x for x in _old_exc if x not in _new_exc]
                    if added:
                        st.markdown("  ".join(f":green[+ {a}]" for a in added))
                    if removed:
                        st.markdown("  ".join(f":red[- {r}]" for r in removed))

                _itin_accepted[ri] = st.checkbox(
                    "Apply these itinerary changes", value=_itin_accepted.get(ri, True),
                    key=f"tpr_itin_accept_{ri}")
    elif itinerary_diffs is not None:
        st.caption("✅ No itinerary changes detected — description, includes & excludes match the document.")

    st.subheader("3 — Apply")
    accepted = [p for p in proposals if p.get("accepted") and p.get("changes")]
    _itin_to_apply = {ri: d for ri, d in itinerary_diffs.items()
                      if st.session_state.get("tpr_itinerary_accepted", {}).get(ri)}
    _date_note = (f" · date range **{tpr_new_start.strftime('%d.%m.%Y')}** – **{tpr_new_end.strftime('%d.%m.%Y')}**"
                  if tpr_update_dates else "")
    _itin_note = f" · **{len(_itin_to_apply)} itinerary update(s)**" if _itin_to_apply else ""
    st.warning(f"This will **create {len(accepted)} NEW Modality(ies)**{_date_note}{_itin_note} with updated prices "
               f"for supplier {supplier_id}. Existing modalities stay untouched.")

    # --- Bulk AI instruction tool (tickets) ---
    _bulk_msg_t = st.session_state.pop("tpr_bulk_ai_msg", None)
    if _bulk_msg_t:
        if _bulk_msg_t[0] == "ok":
            st.success(_bulk_msg_t[1])
        else:
            st.error(_bulk_msg_t[1])
    if accepted:
        with st.expander("🤖 Bulk AI adjustment (apply one instruction to all proposals)", expanded=False):
            bulk_instr_t = st.text_input(
                "Instruction for all accepted proposals",
                key="tpr_bulk_ai_instruction",
                placeholder="e.g. set all single prices to double price + 50 EUR")
            if st.button("Apply instruction to all proposals", key="tpr_bulk_ai_apply",
                         disabled=not (bulk_instr_t or "").strip()):
                _changes_summary_t = []
                for p in accepted:
                    _changes_summary_t.append({
                        "index": p["index"],
                        "name": p.get("route", {}).get("name", ""),
                        "changes": [
                            {"code": c["code"], "min_pax": c["min_pax"], "max_pax": c["max_pax"],
                             "new": c["new"]}
                            for c in p.get("changes", [])
                        ]
                    })
                _schema_t = {
                    "type": "object",
                    "properties": {
                        "proposals": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "index": {"type": "integer"},
                                    "changes": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "code": {"type": "string"},
                                                "new": {"type": "number"}
                                            },
                                            "required": ["code", "new"]
                                        }
                                    }
                                },
                                "required": ["index", "changes"]
                            }
                        }
                    },
                    "required": ["proposals"]
                }
                with st.spinner("Applying bulk instruction..."):
                    try:
                        import json as _json
                        _sys_t = (
                            "You are a price-adjustment assistant. You receive a JSON list of travel "
                            "ticket proposals with price brackets. The 'new' field is the proposed price. "
                            "Apply the human's instruction to EVERY proposal and EVERY bracket. "
                            "Return the COMPLETE list with ALL fields — changed and unchanged. "
                            "Round all prices to 2 decimal places."
                        )
                        _user_t = (
                            f"INSTRUCTION: {bulk_instr_t.strip()}\n\n"
                            f"PROPOSALS:\n{_json.dumps(_changes_summary_t, indent=2)}"
                        )
                        result_t = _call_claude(_sys_t, _user_t, "claude-sonnet-5", max_tokens=8192,
                                                input_schema=_schema_t)
                        raw_proposals_t = result_t.get("proposals") or []
                        if isinstance(raw_proposals_t, str):
                            try:
                                raw_proposals_t = _json.loads(raw_proposals_t)
                            except (ValueError, TypeError):
                                raw_proposals_t = []
                        _updated_t = {}
                        for r in raw_proposals_t:
                            changes_list = r.get("changes") or []
                            if isinstance(changes_list, str):
                                try:
                                    changes_list = _json.loads(changes_list)
                                except (ValueError, TypeError):
                                    changes_list = []
                            _updated_t[r["index"]] = {c["code"]: c for c in changes_list}
                        _count_t = 0
                        for p in accepted:
                            idx = p["index"]
                            if idx in _updated_t:
                                for c in p.get("changes", []):
                                    upd = _updated_t[idx].get(c["code"])
                                    if upd and abs(upd["new"] - c["new"]) >= 0.005:
                                        c["new"] = round(upd["new"], 2)
                                        _count_t += 1
                        st.session_state.tpr_proposals = _stamp_proposal_widget_tokens(
                            st.session_state.tpr_proposals)
                        st.session_state["tpr_bulk_ai_msg"] = (
                            "ok", f"✅ Bulk instruction applied — {_count_t} value(s) changed across "
                                  f"{len(accepted)} proposal(s).")
                        st.rerun()
                    except Exception as e:
                        st.session_state["tpr_bulk_ai_msg"] = (
                            "err", f"Couldn't apply bulk instruction: {friendly_error_message(e)}")
                        st.rerun()

    if st.button(f"\U0001f680 Create {len(accepted)} new Modality(ies)", type="primary",
                 disabled=not accepted, key="tpr_apply"):
        bar = st.progress(0.0, text="Creating…")

        def _tick2(done, total, name):
            bar.progress(min(done / max(total, 1), 1.0), text=f"Creating {name} ({done}/{total})")

        _new_end_iso = tpr_new_end.isoformat() if tpr_update_dates else None
        _new_start_iso = tpr_new_start.isoformat() if tpr_update_dates else None
        st.session_state.tpr_result = price_refresh.apply_ticket_proposals(
            client, supplier_id, proposals, progress=_tick2,
            new_end_date=_new_end_iso, new_start_date=_new_start_iso,
            itinerary_changes=_itin_to_apply or None)
        bar.empty()
        st.rerun()

    result = st.session_state.get("tpr_result")
    if result:
        if result["updated"]:
            st.success(f"✅ {len(result['updated'])} new Modality(ies) created with updated prices.")
            for u in result["updated"]:
                _code_note = f" (new code: `{u['new_code']}`)" if u.get("new_code") else ""
                st.write(f"- {u['name']}{_code_note}: " + ", ".join(
                    f"{c['min_pax']} pax {c['old']} → {c['new']}" for c in u["changes"]))
        if result["failed"]:
            st.error(f"❌ {len(result['failed'])} failed:")
            for f in result["failed"]:
                st.write(f"- **{f.get('name')}**: {f.get('detail')}")
        itin_results = result.get("itinerary_results") or []
        if itin_results:
            ok_itin = [r for r in itin_results if r["ok"]]
            fail_itin = [r for r in itin_results if not r["ok"]]
            if ok_itin:
                st.success(f"📝 {len(ok_itin)} ticket itinerary(ies) updated.")
                for r in ok_itin:
                    st.write(f"- Ticket `{r['ticket_code']}`: {r['detail']}")
            if fail_itin:
                st.error(f"📝 {len(fail_itin)} itinerary update(s) failed:")
                for r in fail_itin:
                    st.write(f"- Ticket `{r['ticket_code']}`: {r['detail']}")
        if st.button("\U0001f195 Start again", key="tpr_new"):
            for key in ("tpr_proposals", "tpr_routes", "tpr_raw_text", "tpr_result",
                         "tpr_itinerary_diffs", "tpr_itinerary_accepted"):
                st.session_state.pop(key, None)
            st.rerun()
