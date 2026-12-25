"""
Bulk child & infant tool for Transfers, Transports and Tickets.

Two modes:
1. SET PRICES: Set a fixed child and/or infant price. Adult prices NEVER change.
2. SET AGE RANGES: Change child/infant age range. ALL prices stay exactly as they are.
"""
import streamlit as st

from app_helpers import _ur_pick_momira_supplier

MODULE_BUILD = "2026-12-25-child-infant-bulk-v3"

# Product type configs: field names, loaders, updaters
PRODUCT_TYPES = {
    "Transfer": {
        "age_min_field": "minChildAge",
        "age_max_field": "maxChildAge",
        "infant_age_min_field": "minInfantAge",
        "infant_age_max_field": "maxInfantAge",
    },
    "Transport": {
        "age_min_field": "minChildAge",
        "age_max_field": "maxChildAge",
        "infant_age_min_field": "minInfantAge",
        "infant_age_max_field": "maxInfantAge",
    },
    "Ticket": {
        "age_min_field": "childAgeMin",
        "age_max_field": "childAgeMax",
        "infant_age_min_field": None,
        "infant_age_max_field": None,
    },
}


# ── Loaders ───────────────────────────────────────────────────────────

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
    full = []
    progress = st.progress(0, text="Loading full transfer details…")
    for i, t in enumerate(transfers):
        try:
            full.append(client.get_transfer(supplier_id, t.get("id", "")))
        except Exception:
            full.append(t)
        progress.progress((i + 1) / len(transfers))
    progress.empty()
    return full


def _load_transports(client, supplier_id):
    try:
        resp = client.get_transports(supplier_id)
    except Exception as e:
        st.error(f"Failed to fetch transports: {e}")
        return None
    transports = resp.get("transport") or []
    if not transports:
        st.warning("No transports found for this supplier.")
        return None
    full = []
    progress = st.progress(0, text="Loading full transport details…")
    for i, t in enumerate(transports):
        try:
            full.append(client.get_transport(supplier_id, t.get("id", "")))
        except Exception:
            full.append(t)
        progress.progress((i + 1) / len(transports))
    progress.empty()
    return full


def _load_tickets(client, supplier_id):
    try:
        all_tickets = []
        first = 0
        while True:
            resp = client.get_tickets(supplier_id, first=first, limit=50)
            batch = resp.get("ticketList") or resp.get("ticket") or []
            if not batch:
                break
            all_tickets.extend(batch)
            if len(batch) < 50:
                break
            first += 50
    except Exception as e:
        st.error(f"Failed to fetch tickets: {e}")
        return None
    if not all_tickets:
        st.warning("No tickets found for this supplier.")
        return None
    # For tickets we need to load each ticket + its options
    full = []
    progress = st.progress(0, text="Loading full ticket details…")
    for i, t in enumerate(all_tickets):
        code = t.get("code", "")
        try:
            detail = client.get_ticket(supplier_id, code)
            # Attach options with full details
            options = []
            for opt in detail.get("options") or []:
                opt_code = opt.get("code", "")
                try:
                    opt_full = client.get_ticket_option(supplier_id, code, opt_code)
                    options.append(opt_full)
                except Exception:
                    options.append(opt)
            detail["_loaded_options"] = options
            full.append(detail)
        except Exception:
            full.append(t)
        progress.progress((i + 1) / len(all_tickets))
    progress.empty()
    return full


def _load_products(client, supplier_id, product_type):
    if product_type == "Transfer":
        return _load_transfers(client, supplier_id)
    elif product_type == "Transport":
        return _load_transports(client, supplier_id)
    elif product_type == "Ticket":
        return _load_tickets(client, supplier_id)
    return None


# ── Price extraction ──────────────────────────────────────────────────

def _get_child_infant_prices(product, product_type):
    """Return (child_price, infant_price) for display."""
    if product_type == "Transfer":
        rows = []
        for entry in product.get("pricesByOccupancy") or []:
            cp = (entry.get("childPrice") or {}).get("amount", 0)
            ip = (entry.get("infantPrice") or {}).get("amount", 0)
            rows.append((float(cp), float(ip)))
        if rows:
            return max(r[0] for r in rows), max(r[1] for r in rows)
        return 0.0, 0.0
    elif product_type == "Transport":
        return float(product.get("baseChildrenPrice", 0)), float(product.get("baseInfantPrice", 0))
    elif product_type == "Ticket":
        # Aggregate across options
        max_child = 0.0
        max_infant = 0.0
        for opt in product.get("_loaded_options") or []:
            max_child = max(max_child, float(opt.get("baseChildrenPrice", 0)))
            max_infant = max(max_infant, float(opt.get("baseInfantPrice", 0)))
        return max_child, max_infant
    return 0.0, 0.0


def _get_product_id(product, product_type):
    if product_type == "Ticket":
        return product.get("code", "")
    return product.get("id", "")


def _get_product_name(product, product_type):
    pid = _get_product_id(product, product_type)
    if product_type == "Ticket":
        ds = product.get("datasheets") or product.get("datasheet") or {}
        en = ds.get("EN") or {}
        name = en.get("name") or pid
    else:
        name = product.get("name", pid)
    return f"{name} ({pid})"


# ── Apply functions ───────────────────────────────────────────────────

def _apply_prices(client, supplier_id, product, product_type, child_price, infant_price):
    """Set child/infant prices. Adult prices are never touched."""
    if product_type == "Transfer":
        occ_entries = product.get("pricesByOccupancy") or []
        if occ_entries:
            for entry in occ_entries:
                ccy = (entry.get("basePrice") or {}).get("currency", "EUR")
                if child_price is not None:
                    entry["childPrice"] = {"amount": child_price, "currency": ccy}
                if infant_price is not None:
                    entry["infantPrice"] = {"amount": infant_price, "currency": ccy}
        else:
            ccy = product.get("currency", "EUR")
            if child_price is not None:
                product["childPrice"] = {"amount": child_price, "currency": ccy}
            if infant_price is not None:
                product["infantPrice"] = {"amount": infant_price, "currency": ccy}
        return client.update_transfer(supplier_id, product)

    elif product_type == "Transport":
        if child_price is not None:
            product["baseChildrenPrice"] = child_price
        if infant_price is not None:
            product["baseInfantPrice"] = infant_price
        return client.update_transport(supplier_id, product)

    elif product_type == "Ticket":
        results = []
        code = product.get("code", "")
        for opt in product.get("_loaded_options") or []:
            if child_price is not None:
                opt["baseChildrenPrice"] = child_price
            if infant_price is not None:
                opt["baseInfantPrice"] = infant_price
            opt.pop("_loaded_options", None)
            results.append(client.update_ticket_option(supplier_id, code, opt))
        return results


def _apply_age_range(client, supplier_id, product, product_type,
                     child_age_min, child_age_max,
                     infant_age_min=None, infant_age_max=None):
    """Change ONLY age fields. All prices stay exactly as loaded."""
    cfg = PRODUCT_TYPES[product_type]
    if child_age_min is not None:
        product[cfg["age_min_field"]] = child_age_min
    if child_age_max is not None:
        product[cfg["age_max_field"]] = child_age_max
    if infant_age_min is not None and cfg["infant_age_min_field"]:
        product[cfg["infant_age_min_field"]] = infant_age_min
    if infant_age_max is not None and cfg["infant_age_max_field"]:
        product[cfg["infant_age_max_field"]] = infant_age_max

    if product_type == "Transfer":
        return client.update_transfer(supplier_id, product)
    elif product_type == "Transport":
        return client.update_transport(supplier_id, product)
    elif product_type == "Ticket":
        code = product.get("code", "")
        for opt in product.get("_loaded_options") or []:
            if child_age_min is not None:
                opt[cfg["age_min_field"]] = child_age_min
            if child_age_max is not None:
                opt[cfg["age_max_field"]] = child_age_max
            opt.pop("_loaded_options", None)
            client.update_ticket_option(supplier_id, code, opt)
        return True


# ── Main UI ───────────────────────────────────────────────────────────

def render_transfer_infant_bulk_flow(client):
    st.header("👶 Bulk child & infant settings")
    if st.button("🔙 Back", key="tib_back"):
        st.session_state.product_type = None
        st.rerun()

    product_type = st.radio("Product type",
                            ["Transfer", "Transport", "Ticket"],
                            horizontal=True, key="tib_product_type")

    mode = st.radio("What do you want to change?",
                    ["Set child / infant prices", "Set child / infant age ranges"],
                    horizontal=True, key="tib_mode")

    if mode == "Set child / infant prices":
        st.caption(f"Set a fixed **child price** and/or **infant price** across all {product_type}s "
                   "for a supplier. Adult prices are **never changed**.")
    else:
        if product_type == "Transport":
            st.error("⚠️ The TC API does not support changing age ranges for Transports. "
                     "Age ranges for Transports can only be changed manually in the TC admin UI.")
            return
        st.caption(f"Change the **child and/or infant age range** across all {product_type}s for a supplier. "
                   "**All prices stay exactly as they are** — only the age definitions change.")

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

    cache_key = f"tib_products_{product_type}_{supplier_id}"
    if cache_key not in st.session_state:
        st.session_state[cache_key] = None
    if st.button(f"🔄 Load {product_type}s", key="tib_load"):
        st.session_state[cache_key] = _load_products(client, supplier_id, product_type)
    products = st.session_state[cache_key]
    if not products:
        return

    st.subheader(f"{len(products)} {product_type}(s) loaded")

    show_all = st.checkbox("Show inactive too", key="tib_show_inactive")
    visible = products if show_all else [p for p in products if p.get("active", True)]

    # Select all / none
    col_sel1, col_sel2 = st.columns(2)
    with col_sel1:
        if st.button("Select all", key="tib_btn_all"):
            for p in visible:
                st.session_state[f"tib_sel_{_get_product_id(p, product_type)}"] = True
            st.rerun()
    with col_sel2:
        if st.button("Select none", key="tib_btn_none"):
            for p in visible:
                st.session_state[f"tib_sel_{_get_product_id(p, product_type)}"] = False
            st.rerun()

    selected_ids = set()
    cfg = PRODUCT_TYPES[product_type]

    for p in visible:
        pid = _get_product_id(p, product_type)
        name = _get_product_name(p, product_type)

        if mode == "Set child / infant prices":
            cur_child, cur_infant = _get_child_infant_prices(p, product_type)
            parts = [name]
            if cur_child > 0:
                parts.append(f"child: {cur_child:.2f}")
            if cur_infant > 0:
                parts.append(f"infant: {cur_infant:.2f}")
            if cur_child == 0 and cur_infant == 0:
                parts.append("no child/infant price")
            label = " — ".join(parts)
        else:
            age_min = p.get(cfg["age_min_field"], "?")
            age_max = p.get(cfg["age_max_field"], "?")
            if age_min == "?" and product_type == "Ticket":
                opts = p.get("_loaded_options") or []
                if opts:
                    age_min = opts[0].get(cfg["age_min_field"], "?")
                    age_max = opts[0].get(cfg["age_max_field"], "?")
            age_parts = [f"child: {age_min}–{age_max}"]
            if cfg["infant_age_min_field"]:
                iamin = p.get(cfg["infant_age_min_field"], "?")
                iamax = p.get(cfg["infant_age_max_field"], "?")
                age_parts.append(f"infant: {iamin}–{iamax}")
            label = f"{name} — " + ", ".join(age_parts)

        checked = st.checkbox(label, value=False, key=f"tib_sel_{pid}")
        if checked:
            selected_ids.add(pid)

    if not selected_ids:
        st.info(f"Select at least one {product_type}.")
        return

    st.divider()

    if mode == "Set child / infant prices":
        _render_price_mode(client, supplier_id, product_type, products, visible, selected_ids)
    elif mode == "Set child / infant age ranges":
        _render_age_mode(client, supplier_id, product_type, products, visible, selected_ids)


# ── Price mode ────────────────────────────────────────────────────────

def _render_price_mode(client, supplier_id, product_type, products, visible, selected_ids):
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
        st.metric(f"{product_type}s to update", len(selected_ids))

    if update_child and (child_price is None or child_price <= 0):
        st.warning("Enter a child price > 0.")
        return
    if update_infant and (infant_price is None or infant_price <= 0):
        st.warning("Enter an infant price > 0.")
        return

    st.subheader("Preview")
    preview_data = []
    for p in visible:
        pid = _get_product_id(p, product_type)
        if pid not in selected_ids:
            continue
        cur_child, cur_infant = _get_child_infant_prices(p, product_type)
        row = {product_type: _get_product_name(p, product_type)}
        changes = []
        if update_child:
            row["Current child"] = f"{cur_child:.2f}"
            row["New child"] = f"{child_price:.2f}"
            if abs(cur_child - child_price) > 0.005:
                changes.append("child")
        if update_infant:
            row["Current infant"] = f"{cur_infant:.2f}"
            row["New infant"] = f"{infant_price:.2f}"
            if abs(cur_infant - infant_price) > 0.005:
                changes.append("infant")
        row["Change"] = f"✅ {'+'.join(changes)}" if changes else "— same"
        preview_data.append(row)
    st.dataframe(preview_data, use_container_width=True, hide_index=True)

    changes_count = sum(1 for p in preview_data if p["Change"].startswith("✅"))
    if changes_count == 0:
        st.success(f"All selected {product_type}s already have these prices.")
        return

    desc_parts = []
    if update_child:
        desc_parts.append(f"child {child_price:.2f}")
    if update_infant:
        desc_parts.append(f"infant {infant_price:.2f}")
    desc = " + ".join(desc_parts)
    st.warning(f"**{changes_count}** {product_type}(s) will be updated: {desc}")

    if st.button(f"✅ Apply to {changes_count} {product_type}(s)", key="tib_apply", type="primary"):
        progress = st.progress(0, text="Updating…")
        ok = 0
        errors = []
        to_update = [p for p in products if _get_product_id(p, product_type) in selected_ids]
        for i, p in enumerate(to_update):
            cur_child, cur_infant = _get_child_infant_prices(p, product_type)
            child_changed = update_child and abs(cur_child - child_price) > 0.005
            infant_changed = update_infant and abs(cur_infant - infant_price) > 0.005
            if not child_changed and not infant_changed:
                ok += 1
                progress.progress((i + 1) / len(to_update))
                continue
            try:
                _apply_prices(client, supplier_id, p, product_type,
                              child_price if update_child else None,
                              infant_price if update_infant else None)
                ok += 1
            except Exception as e:
                errors.append(f"{_get_product_name(p, product_type)}: {e}")
            progress.progress((i + 1) / len(to_update))
        progress.empty()

        if ok:
            st.success(f"✅ {ok} {product_type}(s) updated successfully.")
        if errors:
            st.error(f"❌ {len(errors)} error(s):")
            for err in errors:
                st.write(f"- {err}")
        st.session_state[f"tib_products_{product_type}_{supplier_id}"] = None


# ── Age mode ──────────────────────────────────────────────────────────

def _render_age_mode(client, supplier_id, product_type, products, visible, selected_ids):
    st.subheader("Set age ranges")
    st.info("⚠️ Only the age ranges change. **All prices (adult, child, infant) stay exactly as they are.**")

    cfg = PRODUCT_TYPES[product_type]
    has_infant_age = cfg["infant_age_min_field"] is not None

    update_child_age = st.checkbox("Set child age range", value=True, key="tib_do_child_age")
    update_infant_age = False
    if has_infant_age:
        update_infant_age = st.checkbox("Set infant age range", value=True, key="tib_do_infant_age")

    if not update_child_age and not update_infant_age:
        st.warning("Select at least one age range to update.")
        return

    new_child_min = new_child_max = new_infant_min = new_infant_max = None

    if update_child_age and update_infant_age:
        c1, c2, c3, c4, c5 = st.columns(5)
        with c1:
            new_infant_min = st.number_input("Infant age MIN", min_value=0, max_value=17, value=0, key="tib_iage_min")
        with c2:
            new_infant_max = st.number_input("Infant age MAX", min_value=0, max_value=17, value=2, key="tib_iage_max")
        with c3:
            new_child_min = st.number_input("Child age MIN", min_value=0, max_value=17, value=2, key="tib_age_min")
        with c4:
            new_child_max = st.number_input("Child age MAX", min_value=1, max_value=17, value=12, key="tib_age_max")
        with c5:
            st.metric(f"{product_type}s to update", len(selected_ids))
    elif update_child_age:
        c1, c2, c3 = st.columns(3)
        with c1:
            new_child_min = st.number_input("Child age MIN", min_value=0, max_value=17, value=2, key="tib_age_min")
        with c2:
            new_child_max = st.number_input("Child age MAX", min_value=1, max_value=17, value=12, key="tib_age_max")
        with c3:
            st.metric(f"{product_type}s to update", len(selected_ids))
    elif update_infant_age:
        c1, c2, c3 = st.columns(3)
        with c1:
            new_infant_min = st.number_input("Infant age MIN", min_value=0, max_value=17, value=0, key="tib_iage_min")
        with c2:
            new_infant_max = st.number_input("Infant age MAX", min_value=0, max_value=17, value=2, key="tib_iage_max")
        with c3:
            st.metric(f"{product_type}s to update", len(selected_ids))

    if update_child_age and new_child_min > new_child_max:
        st.error("Child min age cannot be greater than child max age.")
        return
    if update_infant_age and new_infant_min > new_infant_max:
        st.error("Infant min age cannot be greater than infant max age.")
        return

    # Summary caption
    parts = []
    if update_infant_age:
        parts.append(f"**Infant** = {new_infant_min} to {new_infant_max} years")
    if update_child_age:
        parts.append(f"**Child** = {new_child_min} to {new_child_max} years")
    st.caption(" · ".join(parts))

    st.subheader("Preview")
    preview_data = []
    for p in visible:
        pid = _get_product_id(p, product_type)
        if pid not in selected_ids:
            continue
        cur_cmin = p.get(cfg["age_min_field"], "?")
        cur_cmax = p.get(cfg["age_max_field"], "?")
        if cur_cmin == "?" and product_type == "Ticket":
            opts = p.get("_loaded_options") or []
            if opts:
                cur_cmin = opts[0].get(cfg["age_min_field"], "?")
                cur_cmax = opts[0].get(cfg["age_max_field"], "?")

        row = {product_type: _get_product_name(p, product_type)}
        changes = []

        if update_child_age:
            row["Child now"] = f"{cur_cmin}–{cur_cmax}"
            row["Child new"] = f"{new_child_min}–{new_child_max}"
            if cur_cmin != new_child_min or cur_cmax != new_child_max:
                changes.append("child")

        if update_infant_age and has_infant_age:
            cur_imin = p.get(cfg["infant_age_min_field"], "?")
            cur_imax = p.get(cfg["infant_age_max_field"], "?")
            row["Infant now"] = f"{cur_imin}–{cur_imax}"
            row["Infant new"] = f"{new_infant_min}–{new_infant_max}"
            if cur_imin != new_infant_min or cur_imax != new_infant_max:
                changes.append("infant")

        row["Change"] = f"✅ {'+'.join(changes)}" if changes else "— same"
        preview_data.append(row)
    st.dataframe(preview_data, use_container_width=True, hide_index=True)

    changes_count = sum(1 for p in preview_data if p["Change"].startswith("✅"))
    if changes_count == 0:
        st.success(f"All selected {product_type}s already have these age ranges.")
        return

    desc_parts = []
    if update_child_age:
        desc_parts.append(f"child {new_child_min}–{new_child_max}")
    if update_infant_age:
        desc_parts.append(f"infant {new_infant_min}–{new_infant_max}")
    st.warning(f"**{changes_count}** {product_type}(s) will be updated: {' + '.join(desc_parts)}. "
               "Prices will NOT be changed.")

    if st.button(f"✅ Apply age ranges to {changes_count} {product_type}(s)", key="tib_apply_age", type="primary"):
        progress = st.progress(0, text="Updating age ranges…")
        ok = 0
        errors = []
        to_update = [p for p in products if _get_product_id(p, product_type) in selected_ids]
        for i, p in enumerate(to_update):
            # Check if anything actually changed
            cur_cmin = p.get(cfg["age_min_field"])
            cur_cmax = p.get(cfg["age_max_field"])
            if product_type == "Ticket" and cur_cmin is None:
                opts = p.get("_loaded_options") or []
                if opts:
                    cur_cmin = opts[0].get(cfg["age_min_field"])
                    cur_cmax = opts[0].get(cfg["age_max_field"])
            child_changed = update_child_age and (cur_cmin != new_child_min or cur_cmax != new_child_max)
            infant_changed = False
            if update_infant_age and has_infant_age:
                cur_imin = p.get(cfg["infant_age_min_field"])
                cur_imax = p.get(cfg["infant_age_max_field"])
                infant_changed = (cur_imin != new_infant_min or cur_imax != new_infant_max)

            if not child_changed and not infant_changed:
                ok += 1
                progress.progress((i + 1) / len(to_update))
                continue
            try:
                _apply_age_range(
                    client, supplier_id, p, product_type,
                    new_child_min if update_child_age else None,
                    new_child_max if update_child_age else None,
                    new_infant_min if update_infant_age else None,
                    new_infant_max if update_infant_age else None,
                )
                # Verify by re-reading
                pid = _get_product_id(p, product_type)
                if product_type == "Transfer":
                    verify = client.get_transfer(supplier_id, pid)
                elif product_type == "Transport":
                    verify = client.get_transport(supplier_id, pid)
                else:
                    verify = None
                if verify:
                    v_cmin = verify.get(cfg["age_min_field"])
                    v_cmax = verify.get(cfg["age_max_field"])
                    mismatch = []
                    if update_child_age and (v_cmin != new_child_min or v_cmax != new_child_max):
                        mismatch.append(f"child: expected {new_child_min}-{new_child_max}, got {v_cmin}-{v_cmax}")
                    if update_infant_age and has_infant_age:
                        v_imin = verify.get(cfg["infant_age_min_field"])
                        v_imax = verify.get(cfg["infant_age_max_field"])
                        if v_imin != new_infant_min or v_imax != new_infant_max:
                            mismatch.append(f"infant: expected {new_infant_min}-{new_infant_max}, got {v_imin}-{v_imax}")
                    if mismatch:
                        errors.append(f"{_get_product_name(p, product_type)}: API accepted but values not saved — {', '.join(mismatch)}")
                    else:
                        ok += 1
                else:
                    ok += 1
            except Exception as e:
                errors.append(f"{_get_product_name(p, product_type)}: {e}")
            progress.progress((i + 1) / len(to_update))
        progress.empty()

        if ok:
            st.success(f"✅ {ok} {product_type}(s) updated successfully.")
        if errors:
            st.error(f"❌ {len(errors)} error(s):")
            for err in errors:
                st.write(f"- {err}")
        st.session_state[f"tib_products_{product_type}_{supplier_id}"] = None
