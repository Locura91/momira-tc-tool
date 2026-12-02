"""Bulk change transport type within one supplier.

PRODUCT-OWNER REQUEST (2026-12-02): "I must change the transport type from van to car
within one supplier, no supplier change, but I need to do it in bulk."
"""
import streamlit as st
from typing import Any, Dict, List

from app_helpers import _ur_pick_momira_supplier

TRANSPORT_TYPES = ["CAR", "BOAT", "COMBINED", "VAN"]

_RESET_KEYS = ("ttbc_transports", "ttbc_supplier_id", "ttbc_result",
               "ttbc_from_type", "ttbc_to_type")


def render_transport_type_bulk_change_flow(client):
    st.header("🔄 Bulk change transport type")
    if st.button("🔙 Back to bulk actions", key="ttbc_back"):
        st.session_state.bulk_action = None
        st.rerun()
    st.caption(
        "Change the transport type (e.g. VAN → CAR) for many transports of one supplier at once. "
        "Pick the supplier, the source and target type, scan, select, and apply."
    )

    supplier_id = _ur_pick_momira_supplier(client, "ttbc")
    if not supplier_id:
        return

    if st.session_state.get("ttbc_supplier_id") != supplier_id:
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.session_state.ttbc_supplier_id = supplier_id

    if st.session_state.get("ttbc_transports") is not None:
        _render_selection_and_apply(client, supplier_id)
        return

    _render_scan(client, supplier_id)


def _render_scan(client, supplier_id):
    col1, col2 = st.columns(2)
    with col1:
        from_type = st.selectbox("Change FROM", TRANSPORT_TYPES, key="ttbc_from_select")
    with col2:
        to_options = [t for t in TRANSPORT_TYPES if t != from_type]
        to_type = st.selectbox("Change TO", to_options, key="ttbc_to_select")

    if st.button("Scan", type="primary", key="ttbc_scan"):
        with st.spinner(f"Reading transports for {supplier_id}..."):
            result = client.get_transports(supplier_id)
        if isinstance(result, dict) and "error" in result:
            st.error(f"Couldn't read transports: {result.get('message', result)}")
            return
        all_transports = result.get("transport", []) if isinstance(result, dict) else (result or [])
        matched = [t for t in all_transports if (t.get("transportType") or "").upper() == from_type]

        st.session_state.ttbc_transports = [
            {"id": t.get("id"), "name": t.get("name", "?"), "accepted": False, "index": i}
            for i, t in enumerate(matched)
        ]
        st.session_state.ttbc_from_type = from_type
        st.session_state.ttbc_to_type = to_type
        st.session_state.pop("ttbc_result", None)
        st.rerun()


def _render_selection_and_apply(client, supplier_id):
    transports = st.session_state.ttbc_transports
    from_type = st.session_state.get("ttbc_from_type", "?")
    to_type = st.session_state.get("ttbc_to_type", "?")

    if not transports:
        st.success(f"No transports with type **{from_type}** found for this supplier.")
        if st.button("Scan again", key="ttbc_rescan"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
        return

    st.info(f"Found **{len(transports)}** transport(s) with type **{from_type}**. "
            f"Select the ones to change to **{to_type}**.")

    acol1, acol2 = st.columns([1, 4])
    with acol1:
        if st.button("Select all", key="ttbc_select_all", use_container_width=True):
            for t in transports:
                t["accepted"] = True
                st.session_state[f"ttbc_ok_{t['index']}"] = True
            st.rerun()
    with acol2:
        if st.button("Clear all", key="ttbc_clear_all"):
            for t in transports:
                t["accepted"] = False
                st.session_state[f"ttbc_ok_{t['index']}"] = False
            st.rerun()

    for t in transports:
        cols = st.columns([1, 6])
        with cols[0]:
            t["accepted"] = st.checkbox("Yes", value=t["accepted"],
                                        key=f"ttbc_ok_{t['index']}")
        with cols[1]:
            st.markdown(f"**{t['id']}** — {t['name']}")

    accepted = [t for t in transports if t["accepted"]]
    st.markdown("---")

    if not accepted:
        st.warning("Select at least one transport above.")

    if st.button(f"Apply — change {len(accepted)} transport(s) from {from_type} to {to_type}",
                 type="primary", key="ttbc_apply", disabled=not accepted):
        bar = st.progress(0.0, text="Changing...")
        results: List[Dict[str, Any]] = []

        for i, t in enumerate(accepted):
            bar.progress(i / max(len(accepted), 1), text=f"Changing {t['id']}...")
            tid = t["id"]
            full = client.get_transport(supplier_id, tid)
            if isinstance(full, dict) and "error" in full:
                results.append({"id": tid, "status": "failed",
                                "detail": full.get("message", str(full))})
                continue
            full["transportType"] = to_type
            if not full.get("airlineCode"):
                full["airlineCode"] = ""
            if "companyName" not in full or full.get("companyName") is None:
                full["companyName"] = ""
            try:
                up_result = client.update_transport(supplier_id, full)
            except Exception as e:
                results.append({"id": tid, "status": "failed", "detail": str(e)})
                continue
            if isinstance(up_result, dict) and "error" in up_result:
                results.append({"id": tid, "status": "failed",
                                "detail": up_result.get("message", str(up_result))})
            else:
                results.append({"id": tid, "status": "ok", "detail": ""})

        bar.progress(1.0, text="Done")
        bar.empty()
        st.session_state.ttbc_result = results
        st.rerun()

    result = st.session_state.get("ttbc_result")
    if result:
        ok = [r for r in result if r["status"] == "ok"]
        failed = [r for r in result if r["status"] == "failed"]
        if ok:
            st.success(f"{len(ok)} transport(s) changed to **{to_type}**:")
            for r in ok:
                st.write(f"- {r['id']}")
        if failed:
            st.error(f"{len(failed)} failed:")
            for r in failed:
                st.write(f"- {r['id']}: {r['detail']}")

        if st.button("Start over", key="ttbc_restart"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()

    if st.button("Scan again", key="ttbc_rescan2"):
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        st.rerun()
