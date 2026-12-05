"""
Transport: Rewrite per-vehicle modalities → per-pax (per-person) modalities.

PRODUCT-OWNER REQUEST (2026-12-05): Per-vehicle transports cannot have their supplements
updated via the TC API (confirmed bug — TC admin shows a supplement value but GET always
returns 0.0). The clean fix is to convert the pricing structure to per-pax, where each
modality covers exactly one passenger count (minPax=maxPax=N) and supplements work correctly.

CONVERSION LOGIC:
- Scan supplier → list all transports where pricePerPax=false
- For each, read all options (code, minPax, maxPax) + parent vehiclePrice
- Because option-level supplements return 0 from the API (the TC bug), show each option's
  vehicle price as editable → human confirms/corrects the actual vehicle price per option
- Build new per-pax modalities: one per passenger count from 1 to global_max_pax
  - Base adult price = ceil(vehicle_price_at_max_pax / max_pax)  [cheapest per-person]
  - Supplement for N pax = ceil(vehicle_price_for_N / N) − base_adult_price
  - Child supplement = same as adult supplement (child pays adult rate above age 2)
- After confirmation: POST new options, then PUT parent with pricePerPax=true +
  baseAdultPrice + optionCodes pointing only to the new options (old ones are orphaned/hidden)

PREVIEW-AND-CONFIRM: Nothing is written until the human selects transports and clicks Confirm.
"""
import math
import streamlit as st
from typing import Dict, List, Any, Optional, Tuple

from app_helpers import _ur_pick_momira_supplier

TOOL_VERSION = "2026-12-05-v1"

_PAGE_SIZE = 15
_RESET_KEYS = (
    "vtop_transports", "vtop_supplier_id", "vtop_previews",
    "vtop_result", "vtop_page",
)

_CABIN_DEFAULT = "ECONOMY"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ceil_price(price: float) -> float:
    return float(math.ceil(price))


def _option_key(transport_id: str, opt_code: str) -> str:
    """Session-state key for the user-editable vehicle price of one option."""
    return f"vtop_vp_{transport_id}_{opt_code}"


def _minp_key(transport_id: str, opt_code: str) -> str:
    return f"vtop_minp_{transport_id}_{opt_code}"


def _maxp_key(transport_id: str, opt_code: str) -> str:
    return f"vtop_maxp_{transport_id}_{opt_code}"


def _selected_key(transport_id: str) -> str:
    return f"vtop_sel_{transport_id}"


def _extmax_key(transport_id: str) -> str:
    """Session-state key for user-chosen extended global max pax (beyond current modalities)."""
    return f"vtop_ext_{transport_id}"


def _child_disc_key(transport_id: str) -> str:
    """Session-state key for child discount % (0 = child pays adult price)."""
    return f"vtop_cdisc_{transport_id}"


def _build_pax_modalities(
    vehicle_prices_by_n: Dict[int, float],
    original_max_pax: int,
    date_start: str,
    date_end: str,
    cabin_class: str = _CABIN_DEFAULT,
    extended_max_pax: int = 0,
    child_discount_pct: float = 0.0,
) -> Tuple[List[Dict[str, Any]], float, float]:
    """
    Returns (list_of_option_payloads, base_adult_price, base_child_price).

    original_max_pax: highest pax count covered by existing modalities (single-vehicle).
    extended_max_pax: if > original_max_pax, generates extra modalities using wrap-around
      (second-vehicle) pricing. E.g. original=4, extended=8:
        PAX5 cost = vehicle_price_for_4 + vehicle_price_for_1  (4 in car1, 1 in car2)
        PAX6 cost = vehicle_price_for_4 + vehicle_price_for_2
        ... and so on. Prices "wrap around" with the same vehicle price table.

    child_discount_pct: 0–100. child price = adult price × (1 − discount/100).
      0 means child pays the same as adult (default).

    supplement = per_person_N − base_adult_price (always ≥ 0).
    base_adult_price = cheapest per-person rate = ceil(vehicle_price_at_max / max).
    """
    max_pax = max(original_max_pax, extended_max_pax) if extended_max_pax > 0 else original_max_pax
    if max_pax <= 0:
        return [], 0.0, 0.0

    child_factor = max(0.0, 1.0 - child_discount_pct / 100.0)

    def _total_cost_for_n(n: int) -> float:
        """Vehicle cost to transport exactly n passengers (may need 2 cars)."""
        if n <= original_max_pax:
            return vehicle_prices_by_n.get(n, vehicle_prices_by_n.get(original_max_pax, 0.0))
        # Need a second car. Fill first car to original_max_pax, second carries remainder.
        remainder = n - original_max_pax
        car1 = vehicle_prices_by_n.get(original_max_pax, 0.0)
        car2 = vehicle_prices_by_n.get(remainder, vehicle_prices_by_n.get(1, 0.0))
        return car1 + car2

    # Base = cheapest per-person = at max_pax (most people sharing cost).
    base_total = _total_cost_for_n(max_pax)
    base_per_person = _ceil_price(base_total / max_pax) if max_pax > 0 else 0.0
    base_child_price = _ceil_price(base_per_person * child_factor)

    options = []
    for n in range(1, max_pax + 1):
        total_cost = _total_cost_for_n(n)
        per_person_n = _ceil_price(total_cost / n) if n > 0 else total_cost
        adult_supp = max(0.0, per_person_n - base_per_person)
        child_per_person = _ceil_price(per_person_n * child_factor)
        child_supp = max(0.0, child_per_person - base_child_price)
        entry: Dict[str, Any] = {
            "code": f"PAX{n}",
            "cabinClassType": cabin_class,
            "minPassengers": n,
            "maxPassengers": n,
            "prices": [{
                "adultPriceSupplement": adult_supp,
                "childrenPriceSupplement": child_supp,
                "startDate": date_start,
                "endDate": date_end,
            }],
        }
        if n > original_max_pax:
            entry["_second_vehicle"] = True  # UI hint only, stripped before POST
        options.append(entry)
    return options, base_per_person, base_child_price


def _resolve_dates(option: Dict, parent: Dict) -> Tuple[str, str]:
    """Pick start/end dates for new price entries: prefer option prices, fall back to parent."""
    prices = option.get("prices") or []
    if prices:
        return (
            prices[0].get("startDate") or parent.get("startDate") or "2025-01-01",
            prices[0].get("endDate") or parent.get("endDate") or "2049-12-31",
        )
    return (
        parent.get("startDate") or "2025-01-01",
        parent.get("endDate") or "2049-12-31",
    )


def _fetch_full_transport(client, supplier_id: str, t: Dict) -> Optional[Dict]:
    """Get parent + all options for one transport. Returns None on error."""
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

def _compute_preview(
    transport_id: str,
    parent: Dict,
    options: List[Dict],
) -> Dict[str, Any]:
    """
    Build a preview dict for one transport.  Uses whatever vehicle prices are
    currently in session_state (editable inputs) for each option.
    """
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
        key = _option_key(transport_id, opt.get("code", ""))
        vp = st.session_state.get(key, parent.get("vehiclePrice") or 0.0)
        opt_meta.append({
            "code": opt.get("code"),
            "min_pax": min_p,
            "max_pax": max_p,
            "vehicle_price": float(vp),
            "cabin_class": opt.get("cabinClassType") or _CABIN_DEFAULT,
            "option": opt,
        })

    # Map pax count → vehicle price (using the option that covers it)
    vehicle_prices_by_n: Dict[int, float] = {}
    for om in opt_meta:
        for n in range(om["min_pax"], om["max_pax"] + 1):
            if n not in vehicle_prices_by_n:
                vehicle_prices_by_n[n] = om["vehicle_price"]

    # Fill any gaps between 1 and global_max_pax using nearest option
    if global_max_pax > 0:
        last = vehicle_prices_by_n.get(1, parent.get("vehiclePrice") or 0.0)
        for n in range(1, global_max_pax + 1):
            if n not in vehicle_prices_by_n:
                vehicle_prices_by_n[n] = last
            else:
                last = vehicle_prices_by_n[n]

    # Use dates from the first option (or parent)
    date_start, date_end = "2025-01-01", "2049-12-31"
    if opt_meta:
        date_start, date_end = _resolve_dates(opt_meta[0]["option"], parent)

    cabin = opt_meta[0]["cabin_class"] if opt_meta else _CABIN_DEFAULT

    extended_max = int(st.session_state.get(_extmax_key(transport_id), global_max_pax))
    extended_max = max(extended_max, global_max_pax)
    child_disc = float(st.session_state.get(_child_disc_key(transport_id), 0.0))

    new_options, base_adult_price, base_child_price = _build_pax_modalities(
        vehicle_prices_by_n, global_max_pax, date_start, date_end, cabin,
        extended_max_pax=extended_max,
        child_discount_pct=child_disc,
    )

    return {
        "transport_id": transport_id,
        "parent": parent,
        "old_options": options,
        "opt_meta": opt_meta,
        "new_options": new_options,
        "base_adult_price": base_adult_price,
        "base_child_price": base_child_price,
        "global_max_pax": global_max_pax,
        "extended_max_pax": extended_max,
        "currency": parent.get("currency") or "",
    }


# ---------------------------------------------------------------------------
# Execution (API calls)
# ---------------------------------------------------------------------------

def _execute_conversion(
    client,
    supplier_id: str,
    preview: Dict,
) -> Dict[str, Any]:
    """
    Convert one transport from per-vehicle to per-pax:
      1. POST each new PAX{N} option
      2. PUT parent with pricePerPax=true, baseAdultPrice, new optionCodes
    Old option codes are dropped from optionCodes (TC has no DELETE endpoint for options).
    Returns {"status": "ok"|"partial"|"failed", "detail": str, "new_codes": [...]}
    """
    parent = preview["parent"]
    tid = parent.get("id")
    new_options = preview["new_options"]
    base_adult_price = preview["base_adult_price"]

    created_codes = []
    failed = []
    for opt in new_options:
        # Strip UI-only hint before POSTing
        post_opt = {k: v for k, v in opt.items() if not k.startswith("_")}
        res = client.create_transport_option(supplier_id, tid, post_opt)
        if isinstance(res, dict) and "error" in res:
            failed.append((opt["code"], res.get("message", str(res))))
        else:
            created_codes.append(opt["code"])

    if not created_codes:
        return {
            "status": "failed",
            "detail": f"All {len(new_options)} new options failed to create. "
                      f"First error: {failed[0][1] if failed else 'unknown'}",
            "new_codes": [],
        }

    # Update parent: switch to pricePerPax, set baseAdultPrice, update optionCodes.
    # We carry ALL other parent fields to avoid accidentally blanking them.
    parent_payload = {k: v for k, v in parent.items() if k not in ("optionCodes",)}
    parent_payload["pricePerPax"] = True
    parent_payload["baseAdultPrice"] = base_adult_price
    parent_payload["baseChildrenPrice"] = preview.get("base_child_price", base_adult_price)
    parent_payload["vehiclePrice"] = 0.0  # clear the vehicle price — now per-pax
    parent_payload["optionCodes"] = created_codes

    put_res = client.update_transport(supplier_id, parent_payload)
    if isinstance(put_res, dict) and "error" in put_res:
        # Options created but parent update failed — partial state.
        return {
            "status": "partial",
            "detail": f"Created {len(created_codes)} options but parent update failed: "
                      f"{put_res.get('message', put_res)}",
            "new_codes": created_codes,
        }

    if failed:
        return {
            "status": "partial",
            "detail": f"{len(created_codes)} of {len(new_options)} options created; "
                      f"{len(failed)} failed: {', '.join(c for c, _ in failed)}",
            "new_codes": created_codes,
        }

    return {"status": "ok", "detail": "", "new_codes": created_codes}


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

def render_transport_vehicle_to_pax_flow(client):
    st.subheader("🔄 Rewrite Transport: per-vehicle → per-pax modalities")
    st.caption(
        "Finds all transports priced **per vehicle** for one supplier and converts them to "
        "**per-pax** modalities — one modality per passenger count (1 pax, 2 pax, … N pax). "
        "The highest pax count becomes the base adult price; smaller groups pay a supplement. "
        "Old per-vehicle modalities are removed from the transport after the new ones are created. "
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
        all_transports = result.get("transport", []) if isinstance(result, dict) else (result or [])
        per_vehicle = [t for t in all_transports if not t.get("pricePerPax", True)]
        st.session_state.vtop_transports = per_vehicle
        st.session_state.vtop_supplier_id = supplier_id
        st.session_state.vtop_page = 0
        st.rerun()

    transports = st.session_state.get("vtop_transports")
    if transports is None:
        return

    scanned_supplier = st.session_state.get("vtop_supplier_id", supplier_id)

    if not transports:
        st.success(f"✅ No per-vehicle transports found for supplier {scanned_supplier}. "
                   "All transports already use per-pax pricing.")
        if st.button("🔄 Scan again", key="vtop_rescan_empty"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
        return

    st.info(f"Found **{len(transports)}** per-vehicle transport(s) for supplier {scanned_supplier}.")

    # --- Load full details (parent + options) for the current page only, lazily. ---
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

        with st.expander(f"**{tname}** `{tid}` — vehiclePrice={currency} {parent_vp}", expanded=False):
            # Fetch options (may incur API calls — cached in session_state under vtop_opts_{tid})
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

            # Editable vehicle price per option
            st.markdown("**Current modalities (edit vehicle price to match your tariff):**")
            st.caption(
                "⚠️ Due to a TC API bug, supplements always return 0. "
                f"Default below is the parent's vehiclePrice ({currency} {parent_vp}). "
                "Correct it to the actual vehicle price per vehicle type."
            )
            cols_header = st.columns([2, 2, 1, 1, 2])
            cols_header[0].markdown("**Code**")
            cols_header[1].markdown("**Name / type**")
            cols_header[2].markdown("**Min pax** *(editable)*")
            cols_header[3].markdown("**Max pax** *(editable)*")
            cols_header[4].markdown(f"**Vehicle price ({currency})** *(editable)*")

            for opt in options:
                ocode = opt.get("code", "")
                okey = _option_key(tid, ocode)
                mk = _minp_key(tid, ocode)
                xk = _maxp_key(tid, ocode)
                if okey not in st.session_state:
                    st.session_state[okey] = float(parent_vp)
                if mk not in st.session_state:
                    st.session_state[mk] = int(opt.get("minPassengers") or 1)
                if xk not in st.session_state:
                    st.session_state[xk] = int(opt.get("maxPassengers") or 1)
                ocols = st.columns([2, 2, 1, 1, 2])
                ocols[0].code(ocode)
                ocols[1].caption(opt.get("cabinClassType") or "")
                ocols[2].number_input(
                    "min pax", min_value=1, max_value=9, step=1,
                    key=mk, label_visibility="collapsed",
                )
                ocols[3].number_input(
                    "max pax", min_value=1, max_value=9, step=1,
                    key=xk, label_visibility="collapsed",
                )
                ocols[4].number_input(
                    "vehicle price", min_value=0.0, step=1.0,
                    key=okey, label_visibility="collapsed",
                )

            # Extended max pax + child discount controls
            orig_max = max((opt.get("maxPassengers") or 1) for opt in options) if options else 1
            ek = _extmax_key(tid)
            ck = _child_disc_key(tid)
            st.session_state.setdefault(ek, orig_max)
            st.session_state.setdefault(ck, 0.0)
            ext_col, disc_col = st.columns(2)
            with ext_col:
                st.number_input(
                    f"Extend max pax to (TC max 9; current modalities go to {orig_max})",
                    min_value=orig_max, max_value=9, step=1, key=ek,
                    help=(
                        f"Set above {orig_max} to generate extra modalities for larger groups. "
                        f"Pax {orig_max+1}–9 are priced as 2 vehicles: "
                        f"first car at max ({orig_max} pax) + second car for the remainder."
                    ),
                )
            with disc_col:
                st.number_input(
                    "Child discount % (0 = same price as adult)",
                    min_value=0.0, max_value=100.0, step=5.0, key=ck,
                    help="e.g. 50 means child pays 50% of the adult per-person price.",
                )

            # Live preview
            preview = _compute_preview(tid, parent, options)
            new_opts = preview["new_options"]
            base = preview["base_adult_price"]
            base_child = preview["base_child_price"]
            orig_max_p = preview["global_max_pax"]
            ext_max_p = preview["extended_max_pax"]
            ccy = preview["currency"]

            st.markdown(
                f"**Preview — {len(new_opts)} new per-pax modalities**  \n"
                f"Base adult price: **{ccy} {base:.0f}**"
                + (f"  ·  Base child price: **{ccy} {base_child:.0f}**" if base_child != base else "  ·  Child = adult price")
            )
            if new_opts:
                rows_data = []
                for no in new_opts:
                    supp = no["prices"][0]["adultPriceSupplement"] if no.get("prices") else 0
                    c_supp = no["prices"][0]["childrenPriceSupplement"] if no.get("prices") else 0
                    per_person = base + supp
                    child_pp = base_child + c_supp
                    second_veh = no.get("_second_vehicle", False)
                    rows_data.append({
                        "Code": no["code"],
                        "Pax": no["minPassengers"],
                        "2nd vehicle": "✓" if second_veh else "",
                        f"Adult total ({ccy})": f"{per_person:.0f}",
                        f"Adult supplement ({ccy})": f"{supp:.0f}",
                        f"Child total ({ccy})": f"{child_pp:.0f}",
                        f"Child supplement ({ccy})": f"{c_supp:.0f}",
                    })
                st.dataframe(rows_data, use_container_width=True, hide_index=True)
                if ext_max_p > orig_max_p:
                    st.caption(
                        f"ℹ️ Pax {orig_max_p + 1}–{ext_max_p} use second-vehicle pricing "
                        f"(car 1 = {orig_max_p} pax at full vehicle rate, car 2 = remainder)."
                    )

            sel_key = _selected_key(tid)
            st.session_state.setdefault(sel_key, False)
            selected = st.checkbox(
                f"✅ Include **{tname}** in the conversion batch",
                key=sel_key,
            )

    # --- Confirm & execute ---
    st.markdown("---")
    all_selected = [
        t for t in transports
        if st.session_state.get(_selected_key(t.get("id", "")))
    ]

    if not all_selected:
        st.info("Select one or more transports above to enable the conversion.")
        return

    st.warning(
        f"**{len(all_selected)} transport(s) selected for conversion.**  \n"
        "This will: (1) POST new per-pax modalities, "
        "(2) update the parent to pricePerPax=true with new optionCodes. "
        "Old modality codes are removed from the parent's optionCodes list (they become "
        "inaccessible but are not deleted — TC has no DELETE endpoint for options)."
    )

    if st.button(f"🚀 Convert {len(all_selected)} transport(s) to per-pax", type="primary",
                 key="vtop_confirm"):
        bar = st.progress(0.0, text="Converting…")
        ok_list, partial_list, fail_list = [], [], []
        total = len(all_selected)
        for i, t in enumerate(all_selected):
            tid = t.get("id", "")
            tname = t.get("name") or tid
            bar.progress(min(i / max(total, 1), 1.0), text=f"Converting {tname} ({i + 1}/{total})…")
            cache_key = f"vtop_opts_{tid}"
            full = st.session_state.get(cache_key)
            if full is None:
                full = _fetch_full_transport(client, scanned_supplier, t)
            if full is None:
                fail_list.append({"name": tname, "detail": "Could not load options"})
                continue
            preview = _compute_preview(tid, full["parent"], full["options"])
            outcome = _execute_conversion(client, scanned_supplier, preview)
            entry = {"name": tname, "id": tid, **outcome}
            if outcome["status"] == "ok":
                ok_list.append(entry)
            elif outcome["status"] == "partial":
                partial_list.append(entry)
            else:
                fail_list.append(entry)
        bar.progress(1.0, text="Done")
        bar.empty()
        st.session_state.vtop_result = {"ok": ok_list, "partial": partial_list, "fail": fail_list}
        # Clear option cache so a re-scan shows fresh data
        for t in all_selected:
            st.session_state.pop(f"vtop_opts_{t.get('id', '')}", None)
        st.rerun()

    result = st.session_state.get("vtop_result")
    if result:
        if result["ok"]:
            st.success(f"✅ {len(result['ok'])} transport(s) successfully converted to per-pax.")
            for r in result["ok"]:
                st.write(f"- **{r['name']}** (`{r['id']}`): "
                         f"new codes {r.get('new_codes', [])}")
        if result["partial"]:
            st.warning(f"⚠️ {len(result['partial'])} transport(s) partially converted:")
            for r in result["partial"]:
                st.write(f"- **{r['name']}**: {r['detail']}")
        if result["fail"]:
            st.error(f"❌ {len(result['fail'])} transport(s) failed:")
            for r in result["fail"]:
                st.write(f"- **{r['name']}**: {r['detail']}")
        if st.button("🔄 Scan again", key="vtop_rescan_after"):
            for k in _RESET_KEYS:
                st.session_state.pop(k, None)
            st.rerun()
