"""
Bulk child & infant tool for transfers — two modes:

1. SET PRICES: Set a fixed child and/or infant price across transfers.
   Adult prices are NEVER changed.
2. SET AGE RANGES: Change childAgeMin / childAgeMax across transfers.
   ALL prices stay exactly as they are — only age fields change.
"""
import streamlit as st

from app_helpers import _ur_pick_momira_supplier

MODULE_BUILD = "2026-12-25-child-infant-bulk-v2"


def _load_transfers(client, supplier_id):
    try:
        resp = client.get_transfers(supplier_id)
    except Exception as e:
        st.error(f"Failed to fetch transfers: {e}")
        return None
    transfers = resp.get("transfer") or []
    if not transfers:
        st.warning("No transfers found for this supplier.")
        return None
    full_transfers = []
    progress = st.progress(0, text="Loading full transfer details…")
    for i, t in enumerate(transfers):
        tid = t.get("id", "")
        try:
            full = client.get_transfer(supplier_id, tid)
            full_transfers.append(full)
        except Exception:
            full_transfers.append(t)
        progress.progress((i + 1) / len(transfers))
    progress.empty()
    return full_transfers


def _extract_occupancy_info(transfer):
    rows = []
    for entry in transfer.get("pricesByOccupancy") or []:
        occ = entry.get("occupancy", "?")
        base = entry.get("basePrice", {})
        child = entry.get("childPrice", {})
        infant = entry.get("infantPrice", {})
        rows.append({
            "occupancy": occ,
            "adult": round(float(base.get("amount", 0)), 2),
            "child": round(float(child.get("amount", 0)), 2),
            "infant": round(float(infant.get("amount", 0)), 2),
            "currency": base.get("currency", "EUR"),
        })
    if not rows:
        base = transfer.get("basePrice", {})
        child = transfer.get("childPrice", {})
        infant = transfer.get("infantPrice", {})
        rows.append({
            "occupancy": "default",
            "adult": round(float(base.get("amount", 0)), 2),
            "child": round(float(child.get("amount", 0)), 2),
            "infant": round(float(infant.get("amount", 0)), 2),
            "currency": base.get("currency", "EUR"),
        })
    return rows


def _apply_prices(client, supplier_id, transfer, child_price, infant_price):
    """Set childPrice and/or infantPrice on every pricesByOccupancy entry.
    Adult prices are never touched."""
    occ_entries = transfer.get("pricesByOccupancy") or []
    if occ_entries:
        for entry in occ_entries:
            ccy = (entry.get("basePrice") or {}).get("currency", "EUR")
            if child_price is not None:
                entry["childPrice"] = {"amount": child_price, "currency": ccy}
            if infant_price is not None:
                entry["infantPrice"] = {"amount": infant_price, "currency": ccy}
    else:
        ccy = (transfer.get("basePrice") or {}).get("currency", "EUR")
        if child_price is not None:
            transfer["childPrice"] = {"amount": child_price, "currency": ccy}
        if infant_price is not None:
            transfer["infantPrice"] = {"amount": infant_price, "currency": ccy}
    return client.update_transfer(supplier_id, transfer)


def _apply_age_range(client, supplier_id, transfer, child_age_min, child_age_max):
    """Change ONLY minChildAge / maxChildAge on the transfer.
    The full transfer payload is sent via PUT but prices are untouched —
    we re-send exactly what was loaded."""
    if child_age_min is not None:
        transfer["minChildAge"] = child_age_min
    if child_age_max is not None:
        transfer["maxChildAge"] = child_age_max
    return client.update_transfer(supplier_id, transfer)


# ── UI ────────────────────────────────────────────────────────────────

def render_transfer_infant_bulk_flow(client):
    st.header("👶 Bulk child & infant settings for transfers")
    if st.button("🔙 Back", key="tib_back"):
        st.session_state.product_type = None
        st.rerun()

    mode = st.radio("What do you want to change?",
                    ["Set child / infant prices", "Set child age range"],
                    horizontal=True, key="tib_mode")

    if mode == "Set child / infant prices":
        st.caption("Set a fixed **child price** and/or **infant price** across all transfers "
                   "for a supplier. Adult prices are **never changed**.")
    else:
        st.caption("Change the **child age range** (childAgeMin / childAgeMax) across transfers. "
                   "**All prices stay exactly as they are** — only the age definition changes. "
                   "Everyone below childAgeMin counts as infant.")

    if st.session_state.suppliers_cache is None:
        with st.spinner("Loading supplier list…"):
            try:
                st.session_state.suppliers_cache = client.get_all_suppliers()
            except Exception as e:
                st.error(f"Couldn't load suppliers: {e}")
                st.session_state.suppliers_cache = []

    from app_helpers import momira_active_suppliers
    momira = momira_active_suppliers(st.session_state.suppliers_cache)
    supplier_id = _ur_pick_momira_supplier(momira, key_prefix="tib")
    if not supplier_id:
        return

    cache_key = f"tib_transfers_{supplier_id}"
    if cache_key not in st.session_state:
        st.session_state[cache_key] = None
    if st.button("🔄 Load transfers", key="tib_load"):
        st.session_state[cache_key] = _load_transfers(client, supplier_id)
    transfers = st.session_state[cache_key]
    if not transfers:
        return

    st.subheader(f"{len(transfers)} transfers loaded")

    show_all = st.checkbox("Show inactive transfers too", key="tib_show_inactive")
    visible = transfers if show_all else [t for t in transfers if t.get("active", True)]

    col_sel1, col_sel2 = st.columns(2)
    with col_sel1:
        if st.button("Select all", key="tib_btn_all"):
            for _t in visible:
                st.session_state[f"tib_sel_{_t.get('id', '')}"] = True
            st.rerun()
    with col_sel2:
        if st.button("Select none", key="tib_btn_none"):
            for _t in visible:
                st.session_state[f"tib_sel_{_t.get('id', '')}"] = False
            st.rerun()
    selected_ids = set()

    for t in visible:
        tid = t.get("id", "")
        name = t.get("name", tid)
        if mode == "Set child / infant prices":
            occ_info = _extract_occupancy_info(t)
            cur_child = max((r["child"] for r in occ_info), default=0)
            cur_infant = max((r["infant"] for r in occ_info), default=0)
            parts = [name]
            if cur_child > 0:
                parts.append(f"child: €{cur_child:.2f}")
            if cur_infant > 0:
                parts.append(f"infant: €{cur_infant:.2f}")
            if cur_child == 0 and cur_infant == 0:
                parts.append("no child/infant price")
            label = " — ".join(parts)
        else:
            age_min = t.get("minChildAge", "?")
            age_max = t.get("maxChildAge", "?")
            label = f"{name} — child age: {age_min}–{age_max}"

        checked = st.checkbox(label, value=False, key=f"tib_sel_{tid}")
        if checked:
            selected_ids.add(tid)

    if not selected_ids:
        st.info("Select at least one transfer.")
        return

    st.divider()

    if mode == "Set child / infant prices":
        _render_price_mode(client, supplier_id, transfers, visible, selected_ids)
    else:
        _render_age_mode(client, supplier_id, transfers, visible, selected_ids)


def _render_price_mode(client, supplier_id, transfers, visible, selected_ids):
    st.subheader("Set prices")

    update_child = st.checkbox("Set child price", value=False, key="tib_do_child")
    update_infant = st.checkbox("Set infant price", value=True, key="tib_do_infant")

    if not update_child and not update_infant:
        st.warning("Select at least one price type to update.")
        return

    col1, col2, col3 = st.columns(3)
    child_price = None
    infant_price = None
    with col1:
        if update_child:
            child_price = st.number_input("Child price (per person)", min_value=0.0,
                                           step=0.5, value=0.0, key="tib_child_price")
    with col2:
        if update_infant:
            infant_price = st.number_input("Infant price (per person)", min_value=0.0,
                                            step=0.5, value=0.0, key="tib_infant_price")
    with col3:
        st.metric("Transfers to update", len(selected_ids))

    if update_child and (child_price is None or child_price <= 0):
        st.warning("Enter a child price > 0.")
        return
    if update_infant and (infant_price is None or infant_price <= 0):
        st.warning("Enter an infant price > 0.")
        return

    st.subheader("Preview")
    preview_data = []
    for t in visible:
        if t.get("id") not in selected_ids:
            continue
        occ_info = _extract_occupancy_info(t)
        cur_child = max((r["child"] for r in occ_info), default=0)
        cur_infant = max((r["infant"] for r in occ_info), default=0)
        row = {"Transfer": t.get("name", t.get("id", "?"))}
        changes = []
        if update_child:
            row["Current child"] = f"€{cur_child:.2f}"
            row["New child"] = f"€{child_price:.2f}"
            if abs(cur_child - child_price) > 0.005:
                changes.append("child")
        if update_infant:
            row["Current infant"] = f"€{cur_infant:.2f}"
            row["New infant"] = f"€{infant_price:.2f}"
            if abs(cur_infant - infant_price) > 0.005:
                changes.append("infant")
        row["Change"] = f"✅ {'+'.join(changes)}" if changes else "— same"
        preview_data.append(row)
    st.dataframe(preview_data, use_container_width=True, hide_index=True)

    changes_count = sum(1 for p in preview_data if p["Change"].startswith("✅"))
    if changes_count == 0:
        st.success("All selected transfers already have these prices.")
        return

    desc_parts = []
    if update_child:
        desc_parts.append(f"child €{child_price:.2f}")
    if update_infant:
        desc_parts.append(f"infant €{infant_price:.2f}")
    desc = " + ".join(desc_parts)

    st.warning(f"**{changes_count}** transfer(s) will be updated: {desc}")

    if st.button(f"✅ Apply to {changes_count} transfers", key="tib_apply", type="primary"):
        progress = st.progress(0, text="Updating…")
        ok = 0
        errors = []
        to_update = [t for t in transfers if t.get("id") in selected_ids]
        for i, t in enumerate(to_update):
            occ_info = _extract_occupancy_info(t)
            cur_child = max((r["child"] for r in occ_info), default=0)
            cur_infant = max((r["infant"] for r in occ_info), default=0)
            child_changed = update_child and abs(cur_child - child_price) > 0.005
            infant_changed = update_infant and abs(cur_infant - infant_price) > 0.005
            if not child_changed and not infant_changed:
                ok += 1
                progress.progress((i + 1) / len(to_update))
                continue
            try:
                _apply_prices(client, supplier_id, t,
                              child_price if update_child else None,
                              infant_price if update_infant else None)
                ok += 1
            except Exception as e:
                errors.append(f"{t.get('name', t.get('id', '?'))}: {e}")
            progress.progress((i + 1) / len(to_update))
        progress.empty()

        if ok:
            st.success(f"✅ {ok} transfer(s) updated successfully.")
        if errors:
            st.error(f"❌ {len(errors)} error(s):")
            for err in errors:
                st.write(f"- {err}")
        st.session_state[f"tib_transfers_{supplier_id}"] = None


def _render_age_mode(client, supplier_id, transfers, visible, selected_ids):
    st.subheader("Set child age range")
    st.info("⚠️ Only the age range changes. **All prices (adult, child, infant) stay exactly as they are.**")

    col1, col2, col3 = st.columns(3)
    with col1:
        new_min = st.number_input("Child age MIN (infant is below this)",
                                   min_value=0, max_value=17, value=2, key="tib_age_min")
    with col2:
        new_max = st.number_input("Child age MAX",
                                   min_value=1, max_value=17, value=12, key="tib_age_max")
    with col3:
        st.metric("Transfers to update", len(selected_ids))

    if new_min > new_max:
        st.error("Min age cannot be greater than max age.")
        return

    st.caption(f"**Infant** = 0 to {new_min - 1} years · **Child** = {new_min} to {new_max} years · "
               f"**Adult** = {new_max + 1}+ years")

    st.subheader("Preview")
    preview_data = []
    for t in visible:
        if t.get("id") not in selected_ids:
            continue
        cur_min = t.get("minChildAge", "?")
        cur_max = t.get("maxChildAge", "?")
        changed = (cur_min != new_min or cur_max != new_max)
        preview_data.append({
            "Transfer": t.get("name", t.get("id", "?")),
            "Current range": f"{cur_min}–{cur_max}",
            "New range": f"{new_min}–{new_max}",
            "Change": "✅ update" if changed else "— same",
        })
    st.dataframe(preview_data, use_container_width=True, hide_index=True)

    changes_count = sum(1 for p in preview_data if p["Change"].startswith("✅"))
    if changes_count == 0:
        st.success("All selected transfers already have this age range.")
        return

    st.warning(f"**{changes_count}** transfer(s) will get child age range **{new_min}–{new_max}**. "
               "Prices will NOT be changed.")

    if st.button(f"✅ Apply age range to {changes_count} transfers", key="tib_apply_age", type="primary"):
        progress = st.progress(0, text="Updating age ranges…")
        ok = 0
        errors = []
        to_update = [t for t in transfers if t.get("id") in selected_ids]
        for i, t in enumerate(to_update):
            cur_min = t.get("minChildAge")
            cur_max = t.get("maxChildAge")
            if cur_min == new_min and cur_max == new_max:
                ok += 1
                progress.progress((i + 1) / len(to_update))
                continue
            try:
                _apply_age_range(client, supplier_id, t, new_min, new_max)
                ok += 1
            except Exception as e:
                errors.append(f"{t.get('name', t.get('id', '?'))}: {e}")
            progress.progress((i + 1) / len(to_update))
        progress.empty()

        if ok:
            st.success(f"✅ {ok} transfer(s) updated successfully.")
        if errors:
            st.error(f"❌ {len(errors)} error(s):")
            for err in errors:
                st.write(f"- {err}")
        st.session_state[f"tib_transfers_{supplier_id}"] = None
