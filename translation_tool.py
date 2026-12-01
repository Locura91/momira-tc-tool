"""
translation_tool.py — the Translation Sync tool, as it lives inside the
Momira Travel Platform.

Originally a standalone Streamlit app (momira-translation-sync/
streamlit_app.py). Merged in here as a single render_translation_tool()
function so the platform can offer it alongside the contract Upload & Update
tool. The sync engines themselves (translator.py, state_store.py,
sync_*.py, travelcompositor_api.py) were imported unchanged - only the UI
layer was rewritten, so any fix made to a sync engine upstream can still be
dropped in without touching this file.

WHAT CHANGED vs the standalone app, and why:
  * No st.set_page_config()/st.title() - the platform owns the page shell;
    a second set_page_config() call would raise at runtime.
  * The missing-secrets check no longer calls st.stop() at import time. In a
    standalone app that just ended that app; inside the platform it would
    have killed the WHOLE platform - including the Upload & Update tool,
    which doesn't need the translation keys at all. It's now a scoped error
    shown inside this tool only.
  * Settings moved out of st.sidebar into the main area, matching the
    step-by-step wizard style every other tool in the platform uses.
  * All session-state keys are tr_-prefixed so nothing collides with the
    ClosedTour/Ticket/Transfer/Transport/Hotel flows in app.py.
  * The language-mode label is now generated from the actual list length
    (it said "All 30 target languages" while the list had already been cut
    to 19).

NOTE ON THE TWO API CLIENTS: this tool talks to Travel Compositor through
travelcompositor_api.TravelCompositorAPI, while the Upload & Update tool
uses api_client.TravelCompositorAPI. Two different classes that happen to
share a name - imported here under an explicit alias so that's obvious.
They're kept separate deliberately: the sync engines were written against
their own client and re-pointing them is a refactor with real regression
risk for zero user-visible gain.
"""
import os
import streamlit as st

from travelcompositor_api import TravelCompositorAPI as TranslationTCAPI
from translator import get_translator, required_api_key_env_var
from state_store import StateStore
from ui_components import is_active_supplier
import platform_store as _ps

from sync_holiday_package import sync_holiday_package, sync_all_holiday_packages
from sync_ticket import (
    sync_ticket,
    sync_ticket_from_data,
    sync_all_options_for_ticket_from_data,
    fetch_all_tickets,
)
from sync_transfer import (
    sync_transfer,
    sync_transfer_from_data,
    fetch_all_transfers,
)
from sync_transport import (
    sync_transport,
    sync_transport_from_data,
    sync_all_options_for_transport_from_data,
    fetch_all_transports,
)
from sync_hotel import sync_hotel, fetch_all_hotels
from sync_closed_tour import sync_closed_tour
from api_client import describe_tc_fetch_error
from bulk_notes import label_for as _label_for_closed_tour
from list_response_utils import normalize_list_response
# CONSOLIDATED 2026-10-02 (weekly duplicate-code audit): this list used to be defined here
# independently of run_sync_tickets.py's own byte-identical copy - both applied the same
# product-owner "reduced from 30 to 19 target languages" decision by hand. Re-exported under this
# name (app_helpers.py and others already import DEFAULT_TARGET_LANGUAGES from this module) so no
# other call site had to change.
from sync_shared import DEFAULT_TARGET_LANGUAGES

# Entity types this tool can translate. Note these are the things ALREADY
# LIVE in Travel Compositor - which is why the list differs from the Upload
# & Update tool's product types: Holiday Packages are assembled inside
# Travel Compositor rather than uploaded from a supplier contract, so they
# can be translated but never uploaded by us.
ENTITY_TYPES = ["Holiday Packages", "Tickets", "Transfers", "Transports", "Hotels", "Closed Tours"]


@st.cache_data(ttl=300)
def _fetch_translation_suppliers():
    """Supplier list for the translation tool, cached for 5 minutes.

    Deliberately NOT filtered to 'Momira_' suppliers the way the Upload &
    Update tool filters them: we only ever CREATE products under our own
    supplier accounts, but we may well need to translate content that
    already exists under any supplier.

    CONFIRMED PRODUCT-OWNER RULE (2026-09-02): inactive suppliers are still excluded, same as
    every other 'Select Supplier' dropdown in the app - see is_active_supplier()'s own
    docstring in ui_components.py. Only the Momira_-only restriction is tool-specific; "don't
    show inactive suppliers" is not."""
    try:
        api = TranslationTCAPI()
        suppliers = api.get_all_suppliers()
        if not suppliers:
            return []
        suppliers = [s for s in suppliers if is_active_supplier(s)]
        suppliers_sorted = sorted(suppliers, key=lambda s: (s.get("commercialName") or "").lower())
        return [(s["id"], s.get("commercialName", f"Supplier {s['id']}")) for s in suppliers_sorted]
    except Exception as e:
        st.warning(f"Could not fetch suppliers: {e}")
        return []


def _supplier_picker(key_prefix):
    """Shared supplier chooser - dropdown when the list loads, manual entry as a fallback."""
    suppliers = _fetch_translation_suppliers()
    if suppliers:
        supplier_options = {name: sid for sid, name in suppliers}
        selected_name = st.selectbox("Select Supplier", options=list(supplier_options.keys()),
                                      key=f"{key_prefix}_supplier_select")
        supplier_id = str(supplier_options[selected_name])
        st.caption(f"Using supplier ID: {supplier_id}")
        return supplier_id
    supplier_id = st.text_input("Supplier ID (numeric)", value=os.getenv("TRAVELC_SUPPLIER_ID", ""),
                                 key=f"{key_prefix}_supplier_manual")
    if not supplier_id:
        st.warning("Please enter a supplier ID.")
    return supplier_id


def _scope_picker(entity_label, specific_label, example, key_prefix):
    """Shared 'all of them vs one specific one' chooser + optional limit.
    Returns (scope_is_all, specific_value, limit).

    `example` is shown as the field's PLACEHOLDER (greyed text inside the empty box) rather
    than as a help tooltip: Streamlit renders help= as a small "?" icon that has to be hovered
    to reveal, so the one piece of information a human actually needs here - what the code is
    supposed to look like - was hidden behind an extra interaction."""
    scope = st.radio(f"Which {entity_label}?", [f"All {entity_label}", specific_label], key=f"{key_prefix}_scope")
    is_all = scope.startswith("All")
    specific_value = None
    limit = None
    if is_all:
        limit_input = st.number_input(f"Limit to first N {entity_label} (0 = no limit)", min_value=0, value=5,
                                       key=f"{key_prefix}_limit")
        limit = limit_input or None
    else:
        specific_value = st.text_input(specific_label, placeholder=example, key=f"{key_prefix}_specific")
    return is_all, specific_value, limit


_CT_CODES_NS = "known_closed_tour_codes"


def remember_closed_tour_code(supplier_id: str, code: str, name: str = ""):
    """Store a closed tour code so the translation picker can suggest it later."""
    existing = _ps.get(_CT_CODES_NS, supplier_id) or {}
    existing[code] = name or existing.get(code, "")
    _ps.set(_CT_CODES_NS, supplier_id, existing)


def get_known_closed_tour_codes(supplier_id: str) -> dict:
    """Returns {code: name} of all closed tour codes ever seen for this supplier."""
    return _ps.get(_CT_CODES_NS, supplier_id) or {}


def _closed_tour_manual_picker(supplier_id):
    """Fallback for _closed_tour_bulk_picker below, used only when the real listing call
    (TranslationTCAPI.get_closed_tours) fails - paste the known codes and fetch each one by
    hand, the way this whole picker originally worked before the 2026-09-22 follow-up. Kept
    around so a listing-endpoint outage doesn't block bulk translation entirely, just makes it
    manual again for that one session.

    Returns the list of currently-checked Closed Tour codes.
    """
    known = get_known_closed_tour_codes(supplier_id)
    if known:
        st.caption(f"📋 **{len(known)} previously used code(s)** for this supplier:")
        _kc_col1, _kc_col2 = st.columns([4, 1])
        with _kc_col1:
            for _kc, _kn in sorted(known.items()):
                st.write(f"`{_kc}`{' — ' + _kn if _kn else ''}")
        with _kc_col2:
            if st.button("Fill all ↓", key="tr_ct_fill_known"):
                st.session_state["tr_ct_codes_raw"] = "\n".join(sorted(known.keys()))
                st.rerun()

    raw_codes = st.text_area("Closed Tour codes", key="tr_ct_codes_raw", height=100,
                             placeholder="TNR-03\nASW-CT1\nCAI-CT2")
    pasted_codes = [c.strip() for c in (raw_codes or "").splitlines() if c.strip()]

    if st.button("🔍 Fetch list", key="tr_ct_fetch", disabled=not (supplier_id and pasted_codes)):
        api = TranslationTCAPI()
        candidates = []
        for code in pasted_codes:
            entry = api.get_closed_tour(supplier_id, code)
            if isinstance(entry, dict) and "error" in entry:
                candidates.append({"code": code, "name": None, "found": False,
                                   "detail": describe_tc_fetch_error(entry, f"closed tour {code!r}")})
            else:
                _ct_name = _label_for_closed_tour(entry, "ClosedTour")
                candidates.append({"code": code, "name": _ct_name,
                                   "found": True, "detail": None})
                remember_closed_tour_code(supplier_id, code, _ct_name)
        st.session_state.tr_ct_candidates = candidates
        st.session_state.tr_ct_candidates_supplier = supplier_id
        for c in candidates:
            st.session_state[f"tr_ct_pick_{c['code']}"] = True  # on default all are marked - a
            # pasted code is, by definition, one you already wanted, unlike the full auto-loaded
            # list above which defaults everything OFF.

    candidates = st.session_state.get("tr_ct_candidates") or []
    if st.session_state.get("tr_ct_candidates_supplier") != supplier_id:
        candidates = []

    if not candidates:
        return []

    found = [c for c in candidates if c["found"]]
    not_found = [c for c in candidates if not c["found"]]
    if not_found:
        st.warning("Couldn't fetch " + ", ".join(f"**{c['code']}**" for c in not_found) + " - "
                  "double-check the code(s). " + "; ".join(c["detail"] for c in not_found if c["detail"]))

    if found:
        st.write(f"**{len(found)}** closed tour(s) found:")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("Select all", key="tr_ct_select_all"):
                for c in found:
                    st.session_state[f"tr_ct_pick_{c['code']}"] = True
        with c2:
            if st.button("Select none", key="tr_ct_select_none"):
                for c in found:
                    st.session_state[f"tr_ct_pick_{c['code']}"] = False

        selected = []
        for c in found:
            picked = st.checkbox(f"{c['code']} — {c['name']}", key=f"tr_ct_pick_{c['code']}")
            if picked:
                selected.append(c["code"])
        st.caption(f"**{len(selected)}** of {len(found)} selected.")
        return selected

    return []


def _normalize_closed_tour_list(result):
    """CONSOLIDATED 2026-10-02 (weekly duplicate-code audit): the shape-sniffing below - "a bare
    list, or a dict wrapping the list under one of a few likely keys depending on account/version"
    - used to be a hand-copied twin of app_helpers.get_existing_tour_names's own identical block
    (this function's docstring said so before this refactor); now both call the same
    list_response_utils.normalize_list_response. Returns a list of {"code", "name"} dicts."""
    items = normalize_list_response(result, ("closedTour", "closedTours", "items", "data", "results", "content"))
    tours = []
    for item in items:
        if isinstance(item, dict) and item.get("code"):
            tours.append({"code": item["code"], "name": _label_for_closed_tour(item, "ClosedTour")})
    return tours


def _closed_tour_bulk_picker(supplier_id):
    """CONFIRMED PRODUCT-OWNER REQUEST (2026-09-21, verbatim): "Translating Closed Tours must
    work in bulk. Human selects an Supplier, the app shows a list with all closedtours, human
    can select all, or select none and then starts the translation."

    FOLLOW-UP (2026-09-22, verbatim): "could we not load all available closedtours from the
    supplier and then the human selects all closedtorus that need an translation" - the first
    version of this picker required pasting known codes by hand, because this tool's own API
    client (TranslationTCAPI = travelcompositor_api.TravelCompositorAPI - see the NOTE at the
    top of this file on the two separate clients) only had a single closed-tour GET-by-code, no
    list endpoint. The Upload & Update tool's client (api_client.py) already had one - GET
    /closedtour/{supplierId} - LABELED "confirmed already working there" (app_helpers'
    get_existing_tour_names uses it for a live duplicate-name check) - so that same endpoint
    (get_closed_tours) was ported into travelcompositor_api.py, and this picker called it
    directly to auto-load the list instead of asking for pasted codes.

    CONFIRMED REAL FINDING (2026-09-30): that "confirmed working" label was never actually
    verified against a real success. Live testing hit HTTP 405 for TWO different suppliers
    (50696, then 51216) - the same failure every time, not a per-supplier quirk. And
    bulk_notes.needs_manual_codes() already documented, BEFORE this picker existed, that
    "ClosedTour only - Travel Compositor exposes no list endpoint for it." app_helpers'
    get_existing_tour_names() - the call this was ported from - silently swallows any failure
    into "couldn't reach Travel Compositor to check existing tours" and lets publishing continue,
    so a permanently-failing call there would never have surfaced as a visible bug. Conclusion:
    Travel Compositor most likely has no working list endpoint for Closed Tours at all, for any
    supplier - this was a false premise from the start, not a bug introduced later.

    SUPERSEDING PRODUCT-OWNER DECISION (2026-09-30, AskUserQuestion): given the above, manual
    code entry is now the PRIMARY path for Closed Tours - shown directly, with no failing
    "load" attempt in front of it. The auto-load call is kept, but demoted to an optional,
    collapsed "try anyway" expander, for the unlikely case some account/environment does support
    it. Entered codes default to selected (opt-out, per the still-standing 2026-09-30 request
    in claude/closedtour-translation-opt-out-default-2026-09-30.md) - see
    _closed_tour_manual_picker, unchanged.

    If the optional auto-load succeeds and produces a real list, THAT checklist's selection is
    returned instead of the manual entry's - a successful load is strictly more informative
    (shows every known code with its name) than what was typed by hand.

    Returns the list of currently-checked Closed Tour codes.
    """
    if not supplier_id:
        return []

    st.info("Travel Compositor has no working endpoint to list a supplier's closed tours "
            "(confirmed 2026-09-30 - the same gap already noted elsewhere in this app, see "
            "bulk_notes.needs_manual_codes()), so enter the code(s) you want translated "
            "directly - one code for a single tour, or several (one per line) for a batch.")
    manual_selected = _closed_tour_manual_picker(supplier_id)

    auto_selected = None
    with st.expander("🔍 Try auto-loading the full list instead (rarely works for Closed Tours)"):
        already_loaded = st.session_state.get("tr_ct_list_supplier") == supplier_id
        label = "🔄 Reload closed tours for this supplier" if already_loaded else "Try loading closed tours for this supplier"
        if st.button(label, key="tr_ct_load"):
            api = TranslationTCAPI()
            try:
                result = api.get_closed_tours(supplier_id, first=0, limit=200)
            except Exception as e:
                result = {"error": "exception", "message": str(e)}

            if isinstance(result, dict) and "error" in result:
                st.session_state.tr_ct_list_error = describe_tc_fetch_error(
                    result, f"closed tours for supplier {supplier_id}")
                # The raw error dict is kept (not just describe_tc_fetch_error's friendly text)
                # so it can be shown right here - describe_tc_fetch_error's generic fallback
                # message points at a "Full result" section that only exists on the run-summary
                # screen, not here.
                st.session_state.tr_ct_list_error_detail = result
                st.session_state.tr_ct_list = []
            else:
                tours = _normalize_closed_tour_list(result)
                st.session_state.tr_ct_list = tours
                st.session_state.tr_ct_list_error = None if tours else (
                    "no closed tours found for this supplier (or the response format wasn't "
                    "recognized)")
                st.session_state.tr_ct_list_error_detail = None
            st.session_state.tr_ct_list_supplier = supplier_id
            # A fresh successful load starts fully CHECKED (opt-out), matching the manual
            # picker's own default.
            for t in st.session_state.tr_ct_list:
                st.session_state[f"tr_ct_pick_{t['code']}"] = True

        if st.session_state.get("tr_ct_list_supplier") == supplier_id:
            if st.session_state.get("tr_ct_list_error"):
                st.warning(f"⚠️ {st.session_state.tr_ct_list_error}")
                error_detail = st.session_state.get("tr_ct_list_error_detail")
                if error_detail is not None:
                    with st.expander("🔍 Full error from Travel Compositor"):
                        st.json(error_detail)
            else:
                tours = st.session_state.get("tr_ct_list") or []
                if tours:
                    st.write(f"**{len(tours)}** closed tour(s) found — all selected by default. "
                             f"Untick any that don't need translating.")
                    c1, c2 = st.columns(2)
                    with c1:
                        if st.button("Select all", key="tr_ct_select_all"):
                            for t in tours:
                                st.session_state[f"tr_ct_pick_{t['code']}"] = True
                    with c2:
                        if st.button("Select none", key="tr_ct_select_none"):
                            for t in tours:
                                st.session_state[f"tr_ct_pick_{t['code']}"] = False

                    auto_selected = []
                    for t in tours:
                        picked = st.checkbox(f"{t['code']} — {t['name']}", key=f"tr_ct_pick_{t['code']}")
                        if picked:
                            auto_selected.append(t["code"])
                    st.caption(f"**{len(auto_selected)}** of {len(tours)} selected.")

    return auto_selected if auto_selected is not None else manual_selected


def render_translation_tool():
    """
    Translation Sync tool. Takes products that ALREADY exist in Travel
    Compositor and fills in their other-language content automatically,
    tracking what's been done so re-running is safe and cheap.
    """
    st.header("Translate — Step 2: What do you want to translate?")
    st.caption("This tool works on products that are already live in Travel Compositor. It reads their "
              "English content, translates it, and writes the translations back. To create or update a "
              "product from a supplier contract instead, switch to Upload & Update.")

    # --- Credentials check, scoped to this tool only ---
    missing = [
        k for k in (required_api_key_env_var(), "TRAVELC_USERNAME", "TRAVELC_PASSWORD")
        if not os.getenv(k)
    ]
    if missing:
        st.error(f"🚫 The Translation tool can't run - missing secret(s): **{', '.join(missing)}**. "
                 f"Add them in Streamlit Cloud Secrets or your local .env, then reload. "
                 f"(The Upload & Update tool is unaffected and still works.)")
        return

    entity_type = st.radio("Entity type", ENTITY_TYPES, key="tr_entity_type", horizontal=True)

    st.header("Translate — Step 3: Scope")

    supplier_id = None
    microsite_id = None
    package_id = ticket_code = transfer_id = transport_id = provider_code = None
    closed_tour_codes = []
    is_all = False
    limit = None

    if entity_type == "Holiday Packages":
        microsite_id = st.text_input("Microsite ID", value=os.getenv("TRAVELC_MICROSITE_ID", "momiratravel"),
                                      key="tr_microsite")
        is_all, package_id, limit = _scope_picker("packages", "One specific package ID",
                                                   "e.g. 59984696", "tr_hp")

    elif entity_type == "Tickets":
        supplier_id = _supplier_picker("tr_tk")
        is_all, ticket_code, limit = _scope_picker("tickets", "One specific ticket code",
                                                    "e.g. JAP-T1", "tr_tk")

    elif entity_type == "Transfers":
        supplier_id = _supplier_picker("tr_tf")
        is_all, transfer_id, limit = _scope_picker("transfers", "One specific transfer ID",
                                                    "e.g. TRANSFER-412566", "tr_tf")

    elif entity_type == "Transports":
        supplier_id = _supplier_picker("tr_tp")
        is_all, transport_id, limit = _scope_picker("transports", "One specific transport ID",
                                                     "e.g. TRANSPORT-412579", "tr_tp")

    elif entity_type == "Hotels":
        supplier_id = _supplier_picker("tr_hl")
        is_all, provider_code, limit = _scope_picker("hotels", "One specific provider code",
                                                      "e.g. CAI-H1", "tr_hl")

    else:  # Closed Tours
        supplier_id = _supplier_picker("tr_ct")
        closed_tour_codes = _closed_tour_bulk_picker(supplier_id)

    st.header("Translate — Step 4: Languages & run")

    # The old "Test set (FR, DE) vs all languages" chooser was removed at the product owner's
    # request - a two-language MODE mainly created a way to think a product was done when 17
    # languages were still missing, since picking "test set" looked like a normal, complete
    # choice rather than a deliberately partial one.
    #
    # CONFIRMED PRODUCT-OWNER REQUEST (2026-08-25): "on default all languages are marked, but
    # when translating a service or holiday package, the human [can] still unmark single
    # languages, if he doesn't want to translate it in all languages." This is a different shape
    # from the old toggle - not a second complete "mode" to reach for by mistake, but a defaults-
    # to-everything checklist where leaving something out takes a deliberate uncheck. Every
    # target_language below is pre-ticked; nothing is skipped unless a human consciously removes
    # it, which is the same safety property the old toggle's removal was protecting.
    target_languages = st.multiselect(
        "Target languages", options=DEFAULT_TARGET_LANGUAGES, default=DEFAULT_TARGET_LANGUAGES,
        key="tr_target_languages",
        help="All 19 languages are selected by default. Untick any you don't want translated "
             "for this run - e.g. a supplier only sells in a few markets.",
    )
    force = st.checkbox("Force re-translate", value=False, key="tr_force",
                         help="Ignores the tracker and re-translates everything, even content already "
                              "done. Normally leave this off - the tracker is what makes re-running "
                              "cheap and safe.")

    if len(target_languages) < len(DEFAULT_TARGET_LANGUAGES):
        missing = [l for l in DEFAULT_TARGET_LANGUAGES if l not in target_languages]
        st.caption(f"**{len(target_languages)}** of {len(DEFAULT_TARGET_LANGUAGES)} language(s) "
                   f"selected — skipping: {', '.join(missing)}.")
    else:
        st.write(f"**Target languages ({len(target_languages)}):** {', '.join(target_languages)}")
    st.warning("⚠️ Live mode — translations are written straight into Travel Compositor.")
    if force:
        st.warning("🔁 Force re-translate is ON — the tracker is ignored, so everything is translated again.")
    if entity_type == "Closed Tours":
        st.info("⏳ Closed Tours have long descriptions — a full run across all languages can take **1–3 minutes per tour**. The log updates live as each field group completes. Do not close or refresh the page while running.")

    log_placeholder = st.empty()

    def log_message(msg):
        if "tr_log_lines" not in st.session_state:
            st.session_state.tr_log_lines = []
        st.session_state.tr_log_lines.append(msg)
        log_placeholder.text("\n".join(st.session_state.tr_log_lines[-200:]))

    if not st.button("🚀 Translate now", type="primary", key="tr_run"):
        return

    if not target_languages:
        st.error("Untick fewer languages, or pick at least one — nothing was selected to translate into.")
        return

    if entity_type != "Holiday Packages" and not supplier_id:
        st.error("Supplier ID is required.")
        return

    st.session_state.tr_log_lines = []
    log_placeholder.empty()

    api = TranslationTCAPI()
    translator = get_translator()
    store = StateStore()
    results = []

    with st.spinner("Working..."):
        # ---- Holiday Packages ----
        if entity_type == "Holiday Packages":
            if not is_all:
                if not package_id:
                    st.error("Enter a Holiday Package ID first.")
                    return
                results = [sync_holiday_package(api, translator, store, microsite_id, package_id,
                                                 target_languages, dry_run=False, force=force)]
            else:
                results = sync_all_holiday_packages(api, translator, store, microsite_id, target_languages,
                                                     dry_run=False, limit=limit, force=force)

        # ---- Tickets ----
        elif entity_type == "Tickets":
            if not is_all:
                if not ticket_code:
                    st.error("Enter a Ticket Code first.")
                    return
                main_result = sync_ticket(api, translator, store, supplier_id, ticket_code,
                                           target_languages, dry_run=False, force=force)
                option_results = sync_all_options_for_ticket_from_data(
                    api, translator, store, supplier_id, {"code": ticket_code}, target_languages,
                    dry_run=False, force=force
                ) if isinstance(main_result, dict) and main_result.get("status") != "fetch_failed" else []
                if isinstance(main_result, dict):
                    main_result["options"] = option_results
                    results = [main_result]
                else:
                    results = [main_result] + option_results
            else:
                log_message(f"📋 Fetching tickets for supplier {supplier_id}...")
                tickets = fetch_all_tickets(api, supplier_id, limit=limit)
                log_message(f"📋 Found {len(tickets)} ticket(s).")
                progress_placeholder = st.empty()

                for idx, t in enumerate(tickets):
                    code = t.get("code")
                    if not code:
                        log_message(f"⚠️ Skipping ticket {idx + 1}: no code field")
                        results.append({"status": "skipped", "reason": "no code field", "raw": t})
                        continue

                    progress_placeholder.write(f"🔄 Processing ticket {idx + 1}/{len(tickets)}: **{code}**")
                    log_message(f"🔄 Processing ticket {idx + 1}/{len(tickets)}: {code}")

                    main_result = sync_ticket_from_data(api, translator, store, supplier_id, t,
                                                         target_languages, dry_run=False, force=force)
                    log_message("   ✅ Skipped – already translated." if main_result.get("status") == "up_to_date"
                                else "   → Syncing main ticket...")
                    results.append(main_result)

                    log_message("   → Syncing options...")
                    option_results = sync_all_options_for_ticket_from_data(
                        api, translator, store, supplier_id, t, target_languages, dry_run=False, force=force)
                    if isinstance(main_result, dict):
                        main_result["options"] = option_results
                    else:
                        results.extend(option_results)

                    if option_results:
                        up_to_date = sum(1 for r in option_results if r.get("status") == "up_to_date")
                        updated = sum(1 for r in option_results if r.get("status") == "updated")
                        skipped = sum(1 for r in option_results if r.get("status") == "skipped")
                        log_message(f"      Options: {len(option_results)} total, {up_to_date} up-to-date, "
                                    f"{updated} updated, {skipped} skipped")
                        for opt_res in option_results:
                            log_message(f"         - {opt_res.get('option_code', '?')}: {opt_res.get('status', 'unknown')}")

                    log_message(f"   ✅ Finished ticket {code}")
                progress_placeholder.empty()

        # ---- Transfers ----
        elif entity_type == "Transfers":
            if not is_all:
                if not transfer_id:
                    st.error("Enter a Transfer ID first.")
                    return
                results = [sync_transfer(api, translator, store, supplier_id, transfer_id,
                                          target_languages, dry_run=False, force=force)]
            else:
                log_message(f"📋 Fetching transfers for supplier {supplier_id}...")
                transfers = fetch_all_transfers(api, supplier_id, limit=limit)
                log_message(f"📋 Found {len(transfers)} transfer(s).")
                progress_placeholder = st.empty()

                for idx, t in enumerate(transfers):
                    this_id = t.get("id")
                    if not this_id:
                        log_message(f"⚠️ Skipping transfer {idx + 1}: no 'id' field")
                        results.append({"status": "skipped", "reason": "no id field", "raw": t})
                        continue

                    progress_placeholder.write(f"🔄 Processing transfer {idx + 1}/{len(transfers)}: **{this_id}**")
                    log_message(f"🔄 Processing transfer {idx + 1}/{len(transfers)}: {this_id}")

                    result = sync_transfer_from_data(api, translator, store, supplier_id, t,
                                                      target_languages, dry_run=False, force=force)
                    log_message("   ✅ Skipped – already translated." if result.get("status") == "up_to_date"
                                else "   → Syncing transfer...")
                    results.append(result)
                    log_message(f"   ✅ Finished transfer {this_id}")
                progress_placeholder.empty()

        # ---- Transports ----
        elif entity_type == "Transports":
            if not is_all:
                if not transport_id:
                    st.error("Enter a Transport ID first.")
                    return
                results = [sync_transport(api, translator, store, supplier_id, transport_id,
                                           target_languages, dry_run=False, force=force)]
            else:
                log_message(f"📋 Fetching transports for supplier {supplier_id}...")
                transports = fetch_all_transports(api, supplier_id, limit=limit)
                log_message(f"📋 Found {len(transports)} transport(s).")
                progress_placeholder = st.empty()

                for idx, t in enumerate(transports):
                    this_id = t.get("id")
                    if not this_id:
                        log_message(f"⚠️ Skipping transport {idx + 1}: no 'id' field")
                        results.append({"status": "skipped", "reason": "no id field", "raw": t})
                        continue

                    progress_placeholder.write(f"🔄 Processing transport {idx + 1}/{len(transports)}: **{this_id}**")
                    log_message(f"🔄 Processing transport {idx + 1}/{len(transports)}: {this_id}")

                    result = sync_transport_from_data(api, translator, store, supplier_id, t,
                                                       target_languages, dry_run=False, force=force)
                    log_message("   ✅ Skipped – already translated." if result.get("status") == "up_to_date"
                                else "   → Syncing transport...")
                    results.append(result)

                    if t.get("optionCodes"):
                        log_message(f"   → Syncing options for {this_id}...")
                        option_results = sync_all_options_for_transport_from_data(
                            api, translator, store, supplier_id, t, target_languages, dry_run=False, force=force)
                        if isinstance(result, dict):
                            result["options"] = option_results
                        else:
                            results.extend(option_results)

                        if option_results:
                            up_to_date = sum(1 for r in option_results if r.get("status") == "up_to_date")
                            updated = sum(1 for r in option_results if r.get("status") == "updated")
                            skipped = sum(1 for r in option_results if r.get("status") == "skipped")
                            log_message(f"      Options: {len(option_results)} total, {up_to_date} up-to-date, "
                                        f"{updated} updated, {skipped} skipped")
                            for opt_res in option_results:
                                log_message(f"         - {opt_res.get('option_code', '?')}: {opt_res.get('status', 'unknown')}")
                    else:
                        log_message(f"   → No options for {this_id}")

                    log_message(f"   ✅ Finished transport {this_id}")
                progress_placeholder.empty()

        # ---- Hotels ----
        elif entity_type == "Hotels":
            if not is_all:
                if not provider_code:
                    st.error("Enter a Provider Code first.")
                    return
                log_message(f"📋 Fetching hotel {provider_code} for supplier {supplier_id}...")
                hotel = api.get_hotel(supplier_id, provider_code)
                if isinstance(hotel, dict) and "error" in hotel:
                    results = [{"status": "fetch_failed", "provider_code": provider_code, "detail": hotel}]
                    st.error(f"❌ {describe_tc_fetch_error(hotel, f'hotel {provider_code!r}')}")
                    log_message(f"   ❌ Fetch failed: {provider_code}")
                else:
                    results = [sync_hotel(api, translator, store, supplier_id, hotel, target_languages,
                                           dry_run=False, force=force)]
            else:
                log_message(f"📋 Fetching hotels for supplier {supplier_id}...")
                hotels = fetch_all_hotels(api, supplier_id, limit=limit)
                log_message(f"📋 Found {len(hotels)} hotel(s).")
                progress_placeholder = st.empty()

                for idx, h in enumerate(hotels):
                    this_code = h.get("providerCode")
                    if not this_code:
                        log_message(f"⚠️ Skipping hotel {idx + 1}: no providerCode")
                        results.append({"status": "skipped", "reason": "no providerCode", "raw": h})
                        continue

                    progress_placeholder.write(f"🔄 Processing hotel {idx + 1}/{len(hotels)}: **{this_code}**")
                    log_message(f"🔄 Processing hotel {idx + 1}/{len(hotels)}: {this_code}")

                    full_hotel = api.get_hotel(supplier_id, this_code)
                    if isinstance(full_hotel, dict) and "error" in full_hotel:
                        log_message(f"   ❌ Failed to fetch full details for {this_code}: "
                                    f"{describe_tc_fetch_error(full_hotel, f'hotel {this_code!r}')}")
                        results.append({"status": "fetch_failed", "provider_code": this_code, "detail": full_hotel})
                        continue

                    hotel_result = sync_hotel(api, translator, store, supplier_id, full_hotel,
                                               target_languages, dry_run=False, force=force)
                    main_status = hotel_result.get("main", {}).get("status", "unknown")
                    rooms_updated = sum(1 for r in hotel_result.get("rooms", []) if r.get("status") == "updated")
                    supps_updated = sum(1 for s in hotel_result.get("supplements", []) if s.get("status") == "updated")
                    log_message(f"   Main: {main_status}, Rooms updated: {rooms_updated}, "
                                f"Supplements updated: {supps_updated}")
                    results.append(hotel_result)
                    log_message(f"   ✅ Finished hotel {this_code}")
                progress_placeholder.empty()

        # ---- Closed Tours ----
        else:
            # CONFIRMED PRODUCT-OWNER REQUEST (2026-09-21): bulk, over the checked selection from
            # _closed_tour_bulk_picker - "Keep in mind, the translation might take a while,
            # because the text is long", so this logs per-tour progress exactly like the other
            # bulk entity types above, rather than blocking silently until everything is done.
            if not closed_tour_codes:
                st.error("Fetch the closed tour list and select at least one before translating.")
                return
            log_message(f"📋 Translating {len(closed_tour_codes)} closed tour(s) for supplier {supplier_id}...")
            progress_placeholder = st.empty()

            for idx, code in enumerate(closed_tour_codes):
                progress_placeholder.write(f"🔄 Processing closed tour {idx + 1}/{len(closed_tour_codes)}: **{code}**")
                log_message(f"🔄 Processing closed tour {idx + 1}/{len(closed_tour_codes)}: {code}")
                log_message(f"   ⏳ Translating — this can take 1–3 min for {len(target_languages)} language(s). Please wait…")

                result = sync_closed_tour(api, translator, store, supplier_id, code,
                                           target_languages, dry_run=False, force=force,
                                           progress_callback=log_message)
                if result.get("status") == "not_found":
                    log_message(f"   ❌ Not found: {code}")
                elif result.get("status") == "fetch_failed":
                    # CONFIRMED REAL INCIDENT (2026-08-25): TNR-01/supplier 50370 failed with a raw
                    # Java NullPointerException nested in the error body - see
                    # api_client.describe_tc_fetch_error's own docstring for the full incident and
                    # why this is a bug on Travel Compositor's side, not this tool's or the code
                    # entered.
                    log_message(f"   ❌ Fetch failed: {describe_tc_fetch_error(result.get('detail'), f'closed tour {code!r}')}")
                else:
                    log_message(f"   → {result.get('status', 'unknown')}")
                    if result.get("options"):
                        up_to_date = sum(1 for r in result["options"] if r.get("status") == "up_to_date")
                        updated = sum(1 for r in result["options"] if r.get("status") == "updated")
                        skipped = sum(1 for r in result["options"] if r.get("status") == "skipped")
                        log_message(f"      Options: {len(result['options'])} total, {up_to_date} up-to-date, "
                                    f"{updated} updated, {skipped} skipped")
                    remember_closed_tour_code(supplier_id, code, result.get("name", ""))
                results.append(result)
                log_message(f"   ✅ Finished closed tour {code}")
            progress_placeholder.empty()

    # ---- Summary ----
    by_status = {}
    # CONFIRMED REAL BUG (2026-09-30, real report: a Closed Tour's "hotels"/accommodation blurb
    # stayed in English on an otherwise-translated page) - every sync_*_from_data function now
    # returns a "fields_fallback_to_english" dict (see translator.translate_in_batches) whenever
    # the AI model's response left a field out for some language. By product-owner decision
    # (2026-09-30): that language still counts as translated - not auto-retried - but must be
    # visible here instead of only ever reaching a server log.
    fallback_warnings = []  # list of (entity label, language, [fields])

    def _entity_label(r):
        for key in ("closed_tour_code", "ticket_code", "transfer_id", "transport_id",
                    "contract_id", "room_code", "supplement_code", "offer_code",
                    "package_id", "option_code"):
            if r.get(key):
                return f"{key}={r[key]}"
        return "?"

    def _collect_fallback(r):
        fallback = r.get("fields_fallback_to_english")
        if fallback:
            label = _entity_label(r)
            for lang, fields in fallback.items():
                fallback_warnings.append((label, lang, fields))

    def count(r):
        if isinstance(r, dict):
            if "main" in r:  # a hotel result nests main/rooms/supplements
                main = r["main"]
                if isinstance(main, dict):
                    by_status.setdefault(main.get("status", "unknown"), []).append(main)
                    _collect_fallback(main)
                for room in r.get("rooms", []):
                    count(room)
                for supp in r.get("supplements", []):
                    count(supp)
            else:
                by_status.setdefault(r.get("status", "unknown"), []).append(r)
                _collect_fallback(r)
                if isinstance(r.get("options"), list):
                    for opt in r["options"]:
                        count(opt)
        else:
            by_status.setdefault("unknown", []).append(r)

    for r in results:
        count(r)

    st.subheader("Summary")
    for status, items in by_status.items():
        st.write(f"**{status}**: {len(items)}")

    if fallback_warnings:
        st.warning(
            f"⚠️ {len(fallback_warnings)} field/language combination(s) need a look: either the "
            f"translator's response left the field out entirely (it fell back to the English "
            f"source - common on long fields like a Closed Tour's accommodation blurb), or it "
            f"came back with a different number of bullet-list items than the English source "
            f"(e.g. a bullet point in the source wasn't carried over to that language). These "
            f"still count as translated, so they won't be retried automatically - use "
            f"**Force re-translate** if you want another attempt."
        )
        with st.expander("⚠️ Fields flagged for review (fell back to English, or list formatting didn't match)"):
            for label, lang, fields in fallback_warnings:
                st.write(f"- **{label}**, {lang}: {', '.join(fields)}")

    with st.expander("Full result"):
        st.json(results)
