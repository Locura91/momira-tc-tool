"""
Transfer create-from-document flow — wraps render_multi_transfer_flow with its own
Step 2 (supplier + currency + release days) and Step 3 (document upload), mirroring
the Ticket flow's self-contained pattern.

Previously, Transfer was excluded from the "Create a new product" menu (product owner
decision 2026-08-12: "Transfer and Transport are not possible to automatically
Import/upload"). Re-enabled because bulk transfer rate sheets (20–30+ routes) are a
real and common use case the tool must handle.
"""
import streamlit as st

from ai_extractor import friendly_error_message
from app_helpers import CURRENCY_OPTIONS
from ui_components import momira_active_suppliers
from flows.multi_transfer import render_multi_transfer_flow
import cancellation_links


def render_transfer_flow(client):
    """Full Transfer wizard: Step 2 (supplier) → Step 3 (document) → multi-transfer batch flow."""
    if "tf_step1_confirmed" not in st.session_state:
        st.session_state.tf_step1_confirmed = False
    if "tf_step2_confirmed" not in st.session_state:
        st.session_state.tf_step2_confirmed = False

    # ------------------------------------------------------------------
    # TRANSFER STEP 2: Supplier + Currency + Release Days
    # ------------------------------------------------------------------
    from auth import is_supplier, get_supplier_id, get_supplier_name
    if is_supplier() and not st.session_state.tf_step1_confirmed:
        st.session_state.tf_cfg_supplier_id = str(get_supplier_id())
        st.session_state.tf_cfg_currency = "EUR"
        st.session_state.tf_cfg_release_days = 30
        st.session_state.tf_step1_confirmed = True

    st.header("Transfer — Step 2: Supplier" if not is_supplier() else "Transfer — Create")

    if st.session_state.tf_step1_confirmed:
        supplier_id = st.session_state.tf_cfg_supplier_id
        currency = st.session_state.tf_cfg_currency
        release_days = st.session_state.tf_cfg_release_days
        if is_supplier():
            st.success(f"Creating transfers for **{get_supplier_name()}**")
        else:
            st.success(f"✅ Supplier ID: **{supplier_id}** | Currency: **{currency}** | "
                       f"Release days: **{release_days}**")
        if not is_supplier() and st.button("🔄 Change supplier / currency", key="tf_change_supplier"):
            st.session_state.tf_step1_confirmed = False
            st.session_state.tf_step2_confirmed = False
            st.rerun()
    else:
        if st.session_state.suppliers_cache is None:
            with st.spinner("Loading supplier list from Travel Compositor..."):
                try:
                    st.session_state.suppliers_cache = client.get_all_suppliers()
                except Exception as e:
                    st.error(f"❌ Couldn't load the supplier list: {friendly_error_message(e)}")
                    st.session_state.suppliers_cache = []

        supplier_id_choice = None
        if st.session_state.suppliers_cache:
            momira_suppliers = momira_active_suppliers(st.session_state.suppliers_cache)
            if not momira_suppliers:
                st.error("🚫 No suppliers starting with 'Momira_' were found.")
            else:
                supplier_options = {
                    f"{s.get('commercialName') or s.get('legalName')} — ID {s.get('id')}": s.get("id")
                    for s in momira_suppliers
                }
                selected_label = st.selectbox("Select Supplier", list(supplier_options.keys()),
                                              key="tf_supplier_select")
                supplier_id_choice = str(supplier_options[selected_label])
            if st.button("🔄 Refresh supplier list", key="tf_refresh_suppliers"):
                st.session_state.suppliers_cache = None
                st.rerun()
        else:
            st.error("Could not load the supplier list from Travel Compositor.")
            with st.expander("⚠️ Emergency manual entry"):
                supplier_id_choice = st.text_input("Supplier ID (numeric)", value="",
                                                   key="tf_supplier_manual")

        currency_choice = st.selectbox("Currency", CURRENCY_OPTIONS, key="tf_currency")
        release_days_choice = st.number_input(
            "Release Day (days before departure this transfer becomes bookable)",
            min_value=0, value=30, key="tf_release_days"
        )

        if st.button("➡️ Continue", type="primary", disabled=not supplier_id_choice,
                     key="tf_continue_step2"):
            st.session_state.tf_cfg_supplier_id = supplier_id_choice
            st.session_state.tf_cfg_currency = currency_choice
            st.session_state.tf_cfg_release_days = release_days_choice
            st.session_state.tf_step1_confirmed = True
            st.rerun()
        return

    # ------------------------------------------------------------------
    # TRANSFER STEP 3: Document upload + human hint
    # ------------------------------------------------------------------
    supplier_id = st.session_state.tf_cfg_supplier_id
    currency = st.session_state.tf_cfg_currency
    release_days = st.session_state.tf_cfg_release_days

    cancellation_links.render_cancellation_link_editor(supplier_id, "Transfer", key_suffix="_tf_setup")

    st.header("Transfer — Step 3: Upload rate sheet")
    st.caption("Upload the supplier's transfer rate sheet (PDF, XLSX, CSV, DOCX). "
               "The tool will detect every distinct route and let you review each one.")

    tf_url = st.text_input("Product page URL (optional)", value="", key="tf_url_input",
                           placeholder="https://...")
    tf_files = st.file_uploader(
        "Upload document(s)", type=["pdf", "xlsx", "csv", "docx", "pptx", "xml", "png", "jpg", "jpeg"],
        accept_multiple_files=True, key="tf_file_upload"
    )
    tf_hint = st.text_area(
        "Human hint / instructions (optional)",
        value="", key="tf_hint_input", height=80,
        placeholder="e.g. 'Only the private transfers' or 'All routes including local ones'",
        help="Tell the AI what to look for — e.g. which routes to include, which to skip, "
             "or any context the document alone doesn't make clear."
    )

    # Hand off to the multi-transfer batch flow
    render_multi_transfer_flow(client, supplier_id, currency, release_days,
                               tf_url, tf_files, tf_hint)
