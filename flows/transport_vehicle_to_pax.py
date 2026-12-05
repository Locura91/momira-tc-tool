"""
Transport: Rewrite per-vehicle modalities → per-pax (per-person) modalities.

PRODUCT-OWNER REQUEST (2026-12-05): Per-vehicle transports cannot have their supplements
updated via the TC API (confirmed bug — TC admin shows a supplement value but GET always
returns 0.0). The clean fix is to convert the pricing structure to per-pax, where each
modality covers exactly one passenger count (minPax=maxPax=N) and supplements work correctly.

CONVERSION SEQUENCE (confirmed 2026-12-05 from live test):
1. POST new PAX{N} options (active=True, with translations.EN.name, baggageAllowance=1)
2. PUT each OLD option with active=False (deactivates without deleting)
3. PUT parent: pricePerPax=True, baseAdultPrice, baseChildrenPrice, vehiclePrice=0,
   optionCodes=[new codes only]

PREVIEW-AND-CONFIRM: Nothing is written until the human selects transports and clicks Confirm.
"""
import math
import streamlit as st
from typing import Dict, List, Any, Optional, Tuple

from app_helpers import _ur_pick_momira_supplier

TOOL_VERSION = "2026-12-05-v3"

_PAGE_SIZE = 15
_RESET_KEYS = (
    "vtop_transports", "vtop_supplier_id", "vtop_previews",
    "vtop_result", "vtop_page",
)

_CABIN_DEFAULT = "ECONOMY"
_DEFAULT_NAME_TEMPLATE = "Private Transfer - {N} Pax - Door to Door (no Guide)"


# ---------------------------------------------------------------------------
# Session-state key helpers
# ---------------------------------------------------------------------------

def _vp_key(tid: str, code: str) -> str:
    return f"vtop_vp_{tid}_{code}"

def _minp_key(tid: str, code: str) -> str:
    return f"vtop_minp_{tid}_{code}"

def _maxp_key(tid: str, code: str) -> str:
    return f"vtop_maxp_{tid}_{code}"

def _selected_key(tid: str) -> str:
    return f"vtop_sel_{tid}"

def _extmax_key(tid: str) -> str:
    return f"vtop_ext_{tid}"

def _child_disc_key(tid: str) -> str:
    return f"vtop_cdisc_{tid}"

def _name_tmpl_key(tid: str) -> str:
    return f"vtop_nmtmpl_{tid}"


# ---------------------------------------------------------------------------
# Price helpers
# ---------------------------------------------------------------------------

def _ceil_price(price: float) -> float:
    return float(math.ceil(price))


def _modality_name(template: str, n: int) -> str:
    return template.replace("{n}", str(n)).replace("{N}", str(n))


def _build_pax_modalities(
    vehicle_prices_by_n: Dict[int, float],
    original_max_pax: int,
    date_start: str,
    date_end: str,
    cabin_class: str = _CABIN_DEFAULT,
    extended_max_pax: int = 0,
    child_discount_pct: float = 0.0,
    name_template: str = _DEFAULT_NAME_TEMPLATE,
) -> Tuple[List[Dict[str, Any]], float, float]:
    """
    Returns (list_of_option_payloads, base_adult_price, base_child_price).

    Extended pax (beyond original_max_pax) use two-vehicle wrap-around pricing:
      PAX5 cost = vehicle_price_for_4 + vehicle_price_for_1  (car1=4 pax, car2=1 pax)
      PAX6 cost = vehicle_price_for_4 + vehicle_price_for_2  etc.

    child_discount_pct=0 → child pays adult price. 50 → child pays 50%.

    Each option payload includes:
    - translations.EN.name (required by TC for display)
    - active: True
    - baggageAllowance: "1", baggageAllowanceType: "PC"
    - prices[0] with adultPriceSupplement + childrenPriceSupplement
    """
    max_pax = max(original_max_pax, extended_max_pax) if extended_max_pax > 0 else original_max_pax
    if max_pax <= 0:
        return [], 0.0, 0.0

    child_factor = max(0.0, 1.0 - child_discount_pct / 100.0)

    def _total_cost(n: int) -> float:
        if n <= original_max_pax:
            return vehicle_prices_by_n.get(n, vehicle_prices_by_n.get(original_max_pax, 0.0))
        # Second vehicle always costs the full vehicle price — the company charges per vehicle,
        # not per person in car2. Example: vehicle=1200, PAX6 = (1200+1200)/6 = 400.
        car1 = vehicle_prices_by_n.get(original_max_pax, 0.0)
        return car1 + car1

    base_per_person = _ceil_price(_total_cost(max_pax) / max_pax) if max_pax > 0 else 0.0
    base_child = _ceil_price(base_per_person * child_factor)

    options = []
    for n in range(1, max_pax + 1):
        per_person_n = _ceil_price(_total_cost(n) / n) if n > 0 else 0.0
        adult_supp = max(0.0, per_person_n - base_per_person)
        child_per_person = _ceil_price(per_person_n * child_factor)
        child_supp = max(0.0, child_per_person - base_child)
        entry: Dict[str, Any] = {
            "code": f"PAX{n}",
            "active": True,
            "cabinClassType": cabin_class,
            "baggageAllowance": "1",
            "baggageAllowanceType": "PC",
            "minPassengers": n,
            "maxPassengers": n,
            "translations": {
                "EN": {"name": _modality_name(name_template, n)}
            },
            "prices": [{
                "adultPriceSupplement": adult_supp,
                "childrenPriceSupplement": child_supp,
                "startDate": date_start,
                "endDate": date_end,
            }],
        }
        if n > original_max_pax:
            entry["_second_vehicle"] = True  # UI hint only — stripped before POST
        options.append(entry)
    return options, base_per_person, base_child


def _resolve_dates(option: Dict, parent: Dict) -> Tuple[str, str]:
    prices = option.get("prices") or []
    if prices:
        return (
            prices[0].get("startDate") or parent.get("startDate") or "2026-01-01",
            prices[0].get("endDate") or parent.get("endDate") or "2049-12-31",
        )
    return (
        parent.get("startDate") or "2026-01-01",
        parent.get("endDate") or "2049-12-31",
    )


def _fetch_full_transport(client, supplier_id: str, t: Dict) -> Optional[Dict]:
    tid = t.get("id")
    if not tid:
        return None
    parent = client.get_transport(supplier_id, tid)
    if isinstance(parent, dict) and "error" in parent:
        return None
    options = []
    for code in (parent.get("optionCodes") or []):
        opt = client.get_transport_option(supplier_id, tid, code)
        if isinstance(opt, dict) and "error" not in opt:
            options.append(opt)
    return {"parent": parent, "options": options}


# ---------------------------------------------------------------------------
# Preview computation (pure — no API calls)
# ---------------------------------------------------------------------------

def _compute_preview(transport_id: str, parent: Dict, options: List[Dict]) -> Dict[str, Any]:
    global_max_pax = 0
    opt_meta = []
    for opt in options:
        min_p = int(st.session_state.get(_minp_key(transport_id, opt.get("code", "")),
                                          opt.get("minPassengers") or 1))
        max_p = int(st.session_state.get(_maxp_key(transport_id, opt.get("code", "")),
                                          opt.get("maxPassengers") or 1))
        min_p = max(1, min_p)
        max_p = max(min_p, max_p)
        global_max_pax = max(global_max_pax, max_p)
        vp = float(st.session_state.get(_vp_key(transport_id, opt.get("code", "")),
                                         parent.get("vehiclePrice") or 0.0))
        opt_meta.append({
            "code": opt.get("code"),
            "min_pax": min_p,
            "max_pax": max_p,
            "vehicle_price": vp,
            "cabin_class": opt.get("cabinClassType") or _CABIN_DEFAULT,
            "option": opt,
        })

    vehicle_prices_by_n: Dict[int, float] = {}
    for om in opt_meta:
        for n in range(om["min_pax"], om["max_pax"] + 1):
            if n not in vehicle_prices_by_n:
                vehicle_prices_by_n[n] = om["vehicle_price"]

    if global_max_pax > 0:
        last = vehicle_prices_by_n.get(1, parent.get("vehiclePrice") or 0.0)
        for n in range(1, global_max_pax + 1):
            if n not in vehicle_prices_by_n:
                vehicle_prices_by_n[n] = last
            else:
                last = vehicle_prices_by_n[n]

    date_start, date_end = "2026-01-01", "2049-12-31"
    if opt_meta:
        date_start, date_end = _resolve_dates(opt_meta[0]["option"], parent)

    cabin = opt_meta[0]["cabin_class"] if opt_meta else _CABIN_DEFAULT
    extended_max = int(st.session_state.get(_extmax_key(transport_id), global_max_pax))
    extended_max = max(extended_max, global_max_pax)
    child_disc = float(st.session_state.get(_child_disc_key(transport_id), 0.0))
    name_tmpl = st.session_state.get(_name_tmpl_key(transport_id), _DEFAULT_NAME_TEMPLATE)

    new_options, base_adult, base_child = _build_pax_modalities(
        vehicle_prices_by_n, global_max_pax, date_start, date_end, cabin,
        extended_max_pax=extended_max,
        child_discount_pct=child_disc,
        name_template=name_tmpl,
    )

    return {
        "transport_id": transport_id,
        "parent": parent,
        "old_options": options,
        "opt_meta": opt_meta,
        "new_options": new_options,
        "base_adult_price": base_adult,
        "base_child_price": base_child,
        "global_max_pax": global_max_pax,
        "extended_max_pax": extended_max,
        "currency": parent.get("currency") or "",
    }


# ---------------------------------------------------------------------------
# Execution (API calls)
# ---------------------------------------------------------------------------

def _execute_conversion(client, supplier_id: str, preview: Dict) -> Dict[str, Any]:
    """
    Convert one transport from per-vehicle to per-pax:
      Step 1 — POST each new PAX{N} option (active, with name + baggage)
      Step 2 — PUT each OLD option with active=False (deactivate, don't delete)
      Step 3 — PUT parent: pricePerPax=True, baseAdultPrice, baseChildrenPrice,
                vehiclePrice=0, optionCodes=[new codes only]
    """
    parent = preview["parent"]
    tid = parent.get("id")
    new_options = preview["new_options"]
    old_options = preview["old_options"]
    base_adult = preview["base_adult_price"]
    base_child = preview["base_child_price"]

    # Step 1: create new per-pax options
    created_codes, failed_create = [], []
    for opt in new_options:
        post_opt = {k: v for k, v in opt.items() if not k.startswith("_")}
        res = client.create_transport_option(supplier_id, tid, post_opt)
        if isinstance(res, dict) and "error" in res:
            failed_create.append((opt["code"], res.get("message", str(res))))
        else:
            created_codes.append(opt["code"])

    if not created_codes:
        return {
            "status": "failed",
            "detail": f"All {len(new_options)} new options failed. "
                      f"First error: {failed_create[0][1] if failed_create else 'unknown'}",
            "new_codes": [],
        }

    # Step 2: deactivate old options
    deactivate_errors = []
    for old_opt in old_options:
        old_code = old_opt.get("code")
        if not old_code:
            continue
        deact_payload = {k: v for k, v in old_opt.items()}
        deact_payload["active"] = False
        res = client.update_transport_option(supplier_id, tid, deact_payload)
        if isinstance(res, dict) and "error" in res:
            deactivate_errors.append((old_code, res.get("message", str(res))))

    # Step 3: update parent — switch to pricePerPax, set base prices, new optionCodes
    parent_payload = {k: v for k, v in parent.items()}
    parent_payload["pricePerPax"] = True
    parent_payload["baseAdultPrice"] = base_adult
    parent_payload["baseChildrenPrice"] = base_child
    parent_payload["vehiclePrice"] = 0.0
    parent_payload["optionCodes"] = created_codes

    put_res = client.update_transport(supplier_id, parent_payload)
    if isinstance(put_res, dict) and "error" in put_res:
        return {
            "status": "partial",
            "detail": f"Created {len(created_codes)} options but parent update failed: "
                      f"{put_res.get('message', put_res)}. "
                      "Set pricePerPax=true manually in TC admin.",
            "new_codes": created_codes,
            "deactivate_errors": deactivate_errors,
        }

    issues = []
    if failed_create:
        issues.append(f"{len(failed_create)} option(s) failed to create: "
                      f"{', '.join(c for c, _ in failed_create)}")
    if deactivate_errors:
        issues.append(f"{len(deactivate_errors)} old option(s) could not be deactivated: "
                      f"{', '.join(c for c, _ in deactivate_errors)}")

    return {
        "status": "partial" if issues else "ok",
        "detail": "; ".join(issues),
        "new_codes": created_codes,
        "deactivate_errors": deactivate_errors,
    }


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

def render_transport_vehicle_to_pax_flow(client):
    st.subheader("🔄 Rewrite Transport: per-vehicle → per-pax modalities")
    st.caption(
        "Finds all transports priced **per vehicle** for one supplier and converts them to "
        "**per-pax** modalities — one modality per passenger count (1 pax, 2 pax, … N pax). "
        "The highest pax count becomes the base adult price; smaller groups pay a supplement. "
        "Old modalities are **deactivated** (not deleted). Parent is updated to Price Per Pax. "
        "**Preview is shown before anything is written.**"
    )

    supplier_id = _ur_pick_momira_supplier(client, "vtop")
    if not supplier_id:
        return

    if st.button("🔍 Scan for per-vehicle transports", type="primary", key="vtop_scan"):
        for k in _RESET_KEYS:
            st.session_state.pop(k, None)
        with st.spinner(f"Reading all transports for supplier {supplier_id}…"):
            result = client.get_transports(supplier_id)
        if isinstance(result, dict) and "error" in result:
            st.error(f"❌ {result.get('message', result)}")
            return
        all_t = result.get("transport", []) if isinstance(result, dict) else (result or [])
        per_vehicle = [t for t in all_t if not t.get("pricePerPax", True)]
        st.session_state.vtop_transports = per_vehicle
        st.session_state.vtop_supplier_id = supplier_id
        st.session_state.vtop_page = 0
        st.rerun()

    transports = st.session_state.get("vtop_transports")
    if transports is None:
        return

    scanned_supplier = st.session_state.get("vtop_supplier_id", supplier_id)

    if not transports:
        st.success(f"✅ No per-vehicle transports found for supplier {scanned_supplier}.")
        if st.button("🔄 Scan again", key="vtop_rescan_empty"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
        return

    st.info(f"Found **{len(transports)}** per-vehicle transport(s) for supplier {scanned_supplier}.")

    total_pages = max(1, (len(transports) - 1) // _PAGE_SIZE + 1)
    page = min(st.session_state.get("vtop_page", 0), total_pages - 1)

    pcol1, pcol2, pcol3 = st.columns([1, 3, 1])
    with pcol1:
        if st.button("◀ Prev", key="vtop_prev", disabled=page <= 0):
            st.session_state.vtop_page = page - 1
            st.rerun()
    with pcol2:
        st.caption(f"Page {page + 1} of {total_pages}  —  {_PAGE_SIZE} per page")
    with pcol3:
        if st.button("Next ▶", key="vtop_next", disabled=page >= total_pages - 1):
            st.session_state.vtop_page = page + 1
            st.rerun()

    start = page * _PAGE_SIZE
    page_transports = transports[start:start + _PAGE_SIZE]

    acol1, acol2 = st.columns(2)
    with acol1:
        if st.button("✅ Select all on page", key="vtop_sel_all", use_container_width=True):
            for t in page_transports:
                st.session_state[_selected_key(t.get("id", ""))] = True
            st.rerun()
    with acol2:
        if st.button("Clear all on page", key="vtop_clr_all", use_container_width=True):
            for t in page_transports:
                st.session_state[_selected_key(t.get("id", ""))] = False
            st.rerun()

    for t in page_transports:
        tid = t.get("id", "")
        tname = t.get("name") or tid
        parent_vp = t.get("vehiclePrice") or 0.0
        currency = t.get("currency") or ""

        with st.expander(f"**{tname}** `{tid}` — vehiclePrice={currency} {parent_vp}",
                         expanded=False):
            cache_key = f"vtop_opts_{tid}"
            if cache_key not in st.session_state:
                with st.spinner(f"Loading options for {tid}…"):
                    full = _fetch_full_transport(client, scanned_supplier, t)
                st.session_state[cache_key] = full
            full = st.session_state.get(cache_key)

            if full is None:
                st.error("Could not load this transport's options.")
                continue

            parent = full["parent"]
            options = full["options"]

            if not options:
                st.warning("No modality options found — skipping.")
                continue

            # Name template
            st.session_state.setdefault(_name_tmpl_key(tid), _DEFAULT_NAME_TEMPLATE)
            st.text_input(
                "Modality name template (use {N} for pax count)",
                key=_name_tmpl_key(tid),
                help="e.g. 'Private Transfer - {N} Pax - Door to Door (no Guide)'",
            )

            # Per-option price/pax editor
            st.markdown("**Current modalities — edit min/max pax and vehicle price:**")
            st.caption(
                f"⚠️ Supplements return 0 from TC API (known bug). "
                f"Default vehicle price = parent vehiclePrice ({currency} {parent_vp}). "
                "Correct to match your actual tariff."
            )
            cols_h = st.columns([2, 2, 1, 1, 2])
            cols_h[0].markdown("**Code**")
            cols_h[1].markdown("**Type**")
            cols_h[2].markdown("**Min pax**")
            cols_h[3].markdown("**Max pax**")
            cols_h[4].markdown(f"**Vehicle price ({currency})**")

            for opt in options:
                ocode = opt.get("code", "")
                st.session_state.setdefault(_vp_key(tid, ocode), float(parent_vp))
                st.session_state.setdefault(_minp_key(tid, ocode), int(opt.get("minPassengers") or 1))
                st.session_state.setdefault(_maxp_key(tid, ocode), int(opt.get("maxPassengers") or 1))
                ocols = st.columns([2, 2, 1, 1, 2])
                ocols[0].code(ocode)
                ocols[1].caption(opt.get("cabinClassType") or "")
                ocols[2].number_input("min", min_value=1, max_value=9, step=1,
                                      key=_minp_key(tid, ocode), label_visibility="collapsed")
                ocols[3].number_input("max", min_value=1, max_value=9, step=1,
                                      key=_maxp_key(tid, ocode), label_visibility="collapsed")
                ocols[4].number_input("vp", min_value=0.0, step=1.0,
                                      key=_vp_key(tid, ocode), label_visibility="collapsed")

            # Extended max pax + child discount
            orig_max = max((int(opt.get("maxPassengers") or 1)) for opt in options)
            st.session_state.setdefault(_extmax_key(tid), orig_max)
            st.session_state.setdefault(_child_disc_key(tid), 0.0)
            ext_col, disc_col = st.columns(2)
            with ext_col:
                st.number_input(
                    f"Extend max pax to (current: {orig_max}, TC max: 9)",
                    min_value=orig_max, max_value=9, step=1, key=_extmax_key(tid),
                    help=(f"Pax {orig_max+1}–9 get second-vehicle pricing: "
                          f"car1={orig_max} pax + car2=remainder."),
                )
            with disc_col:
                st.number_input(
                    "Child discount % (0 = same price as adult)",
                    min_value=0.0, max_value=100.0, step=5.0, key=_child_disc_key(tid),
                )

            # Live preview table
            preview = _compute_preview(tid, parent, options)
            new_opts = preview["new_options"]
            base_a = preview["base_adult_price"]
            base_c = preview["base_child_price"]
            ext_max = preview["extended_max_pax"]
            ccy = preview["currency"]
            tmpl = st.session_state.get(_name_tmpl_key(tid), _DEFAULT_NAME_TEMPLATE)

            st.markdown(
                f"**Preview — {len(new_opts)} new modalities**  \n"
                f"Base adult: **{ccy} {base_a:.0f}**"
                + (f"  ·  Base child: **{ccy} {base_c:.0f}**"
                   if base_c != base_a else "  ·  Child = adult")
            )
            if new_opts:
                rows = []
                for no in new_opts:
                    n = no["minPassengers"]
                    p = no.get("prices", [{}])[0]
                    a_supp = p.get("adultPriceSupplement", 0)
                    c_supp = p.get("childrenPriceSupplement", 0)
                    rows.append({
                        "Code": no["code"],
                        "Name": _modality_name(tmpl, n),
                        "Pax": n,
                        "2nd car": "✓" if no.get("_second_vehicle") else "",
                        f"Adult total": f"{ccy} {base_a + a_supp:.0f}",
                        f"Adult supp": f"{ccy} {a_supp:.0f}",
                        f"Child total": f"{ccy} {base_c + c_supp:.0f}",
                        f"Child supp": f"{ccy} {c_supp:.0f}",
                    })
                st.dataframe(rows, use_container_width=True, hide_index=True)
                if ext_max > orig_max:
                    st.caption(
                        f"ℹ️ Pax {orig_max + 1}–{ext_max}: car1={orig_max} pax + car2=remainder "
                        "(second vehicle, same rates)."
                    )

            st.caption(
                f"**On confirm:** {len(new_opts)} new PAX options will be posted (active, "
                f"named, baggage=1) → old {len(options)} option(s) deactivated → "
                "parent updated to pricePerPax=true."
            )

            sel_key = _selected_key(tid)
            st.session_state.setdefault(sel_key, False)
            st.checkbox(f"✅ Include **{tname}** in the conversion batch", key=sel_key)

    # Confirm & execute
    st.markdown("---")
    all_selected = [t for t in transports
                    if st.session_state.get(_selected_key(t.get("id", "")))]

    if not all_selected:
        st.info("Select one or more transports above to enable the conversion.")
        return

    st.warning(
        f"**{len(all_selected)} transport(s) selected.**  \n"
        "For each: (1) POST new per-pax modalities (active, named, baggage=1), "
        "(2) deactivate old modalities, (3) update parent to pricePerPax=true."
    )

    if st.button(f"🚀 Convert {len(all_selected)} transport(s)", type="primary",
                 key="vtop_confirm"):
        bar = st.progress(0.0, text="Converting…")
        ok_list, partial_list, fail_list = [], [], []
        total = len(all_selected)
        for i, t in enumerate(all_selected):
            tid = t.get("id", "")
            tname = t.get("name") or tid
            bar.progress(min(i / max(total, 1), 1.0),
                         text=f"Converting {tname} ({i + 1}/{total})…")
            cache_key = f"vtop_opts_{tid}"
            full = st.session_state.get(cache_key) or _fetch_full_transport(
                client, scanned_supplier, t)
            if full is None:
                fail_list.append({"name": tname, "id": tid, "detail": "Could not load options"})
                continue
            preview = _compute_preview(tid, full["parent"], full["options"])
            outcome = _execute_conversion(client, scanned_supplier, preview)
            entry = {"name": tname, "id": tid, **outcome}
            (ok_list if outcome["status"] == "ok"
             else partial_list if outcome["status"] == "partial"
             else fail_list).append(entry)
            st.session_state.pop(cache_key, None)

        bar.progress(1.0, text="Done")
        bar.empty()
        st.session_state.vtop_result = {"ok": ok_list, "partial": partial_list, "fail": fail_list}
        st.rerun()

    result = st.session_state.get("vtop_result")
    if result:
        if result["ok"]:
            st.success(f"✅ {len(result['ok'])} transport(s) converted.")
            for r in result["ok"]:
                st.write(f"- **{r['name']}** (`{r['id']}`): codes {r.get('new_codes', [])}")
        if result["partial"]:
            st.warning(f"⚠️ {len(result['partial'])} transport(s) partially converted:")
            for r in result["partial"]:
                st.write(f"- **{r['name']}**: {r['detail']}")
                if r.get("deactivate_errors"):
                    st.caption(f"  Deactivation errors: "
                               f"{', '.join(c for c, _ in r['deactivate_errors'])}")
        if result["fail"]:
            st.error(f"❌ {len(result['fail'])} failed:")
            for r in result["fail"]:
                st.write(f"- **{r['name']}**: {r['detail']}")
        if st.button("🔄 Scan again", key="vtop_rescan_after"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
