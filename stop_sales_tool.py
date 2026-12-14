"""
stop_sales_tool.py — the supervised Stop Sales Email Reader.

WHAT IT IS FOR: suppliers announce closures by email, in prose, at short notice. Someone
has to read each one, work out which product it means, and block the dates in Travel
Compositor. Until that happens a customer can book something that cannot be delivered.

WHY IT IS SUPERVISED, AND STAYS SUPERVISED: the two ways this goes wrong are both silent
and they point in opposite directions. Missing a stop sale sells something undeliverable.
Applying one wrongly — the wrong month from an ambiguous 01/02, a rate season misread as a
closure, a RELEASE applied as a block — quietly destroys sellable inventory, and nobody
notices, because a product that stops appearing looks exactly like a product nobody
searched for. So the AI only ever proposes. Every date is editable, every date is shown
against the wording it came from, and nothing reaches Travel Compositor until a person
presses Apply.

FIVE STEPS, mirroring the Upload & Update wizard:

    1. Paste the email, or upload a .eml
    2. Parse            - AI reads it; warnings surfaced, nothing written
    3. Match            - confirm supplier and product (auto-matched where possible)
    4. Review & edit    - live stop sales shown alongside the proposed additions
    5. Apply            - merge and write

MERGE, NEVER REPLACE. A product's live stop sales were put there by earlier emails and by
people working in Travel Compositor directly. Sending only the new ones would silently
unblock dates that are still closed, and the product would start selling again with nobody
having asked for it. Every write here reads the live record first and appends to it.

WHERE STOP SALES ACTUALLY LIVE (different for the two product types, and neither is on the
product's own top-level record):
  * ClosedTour -> on each OPTION/modality (ContractClosedTourOptionVO.stopSales), so a tour
    with three modalities needs the block written to each one the email affects.
  * Hotel      -> inside a RATE, grouped per room name
    (ContractHotelRateVO.stopSales -> ContractHotelRoomStopSalesVO), so the rate is fetched,
    merged and PUT back whole.

KNOWN UNVERIFIED ASSUMPTION, deliberately surfaced on screen rather than buried here:
ContractHotelRoomStopSalesVO.roomId is a numeric id Travel Compositor never returns
anywhere, so hotel stop sales are submitted with roomName only. schemas.py documents this
and flags that it needs a live validation test. Until that test exists the hotel path shows
a warning before Apply.
"""

# Stamped on every delivery. app.py compares this against its own build string and says
# so on screen when they differ - a partial push (one file committed, another not) used to
# surface only as a traceback whose line numbers pointed at unrelated code.
MODULE_BUILD = "2026-12-09-vehicle-supplement-fix"

import json
import os
import tempfile
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st

import extraction_memory
import platform_store
import stop_sales_parser as ssp
from ai_extractor import friendly_error_message
from document_reader import extract_raw_text
from ui_components import is_active_supplier, momira_active_suppliers

_NS_PROCESSED = "processed_stop_sales"
_NS_SENDER_SUPPLIER = "stop_sale_sender_supplier"
_PREFIX = "ss_"


# ======================================================================
# Sender -> supplier memory
# ======================================================================
# CONFIRMED RULE (product owner, 2026-08-16): "Stop sale will come from a specific mail, which
# must be the first time matched to an existing supplier from our system." The FIRST email from a
# given sender is matched to a supplier by a human, same as always. What's new is that the match
# is then remembered - every later email from that same sender auto-selects the right supplier
# instead of the operator picking it from the dropdown again on every single stop-sale email.
#
# Keyed by DOMAIN rather than the exact address: the same DMC routinely emails stop sales from
# more than one address at the same company (reservations@, ops@, a named person), and matching
# only the exact address would mean re-confirming the same supplier for every new colleague who
# happens to send one.
def _sender_key(sender: str) -> str:
    return (sender or "").strip().lower()


def remembered_supplier_for(domain_or_email: str) -> Optional[Dict[str, Any]]:
    """The supplier this sender (by domain) was already matched to, or None if this is genuinely
    the first time this sender has been seen."""
    key = _sender_key(domain_or_email)
    if not key:
        return None
    return platform_store.get(_NS_SENDER_SUPPLIER, key)


def remember_supplier_for(domain_or_email: str, supplier_id: str, supplier_label: str) -> bool:
    key = _sender_key(domain_or_email)
    if not (key and supplier_id):
        return False
    # Never overwrite an existing match with a different supplier without a human explicitly
    # re-picking it - the whole point is "the FIRST time", not "whichever was picked most
    # recently" flapping back and forth if two different suppliers ever shared a domain by
    # mistake. Re-saving the SAME supplier is a harmless no-op.
    existing = platform_store.get(_NS_SENDER_SUPPLIER, key)
    if existing and str(existing.get("supplier_id")) != str(supplier_id):
        return False
    return platform_store.set(_NS_SENDER_SUPPLIER, key, {
        "supplier_id": str(supplier_id),
        "supplier_label": supplier_label,
        "first_matched_at": (existing or {}).get("first_matched_at") or pd.Timestamp.now("UTC").isoformat(),
    })


def _reset_run(keep: tuple = ()) -> None:
    for key in list(st.session_state.keys()):
        if key.startswith(_PREFIX) and key not in keep:
            del st.session_state[key]


def _get(key: str, default=None):
    return st.session_state[key] if key in st.session_state else default


# ======================================================================
# Processed-email log
# ======================================================================
def already_processed(fingerprint: str) -> Optional[Dict[str, Any]]:
    """The record of a previous run for this email, or None.

    Duplicates are the ordinary case, not an edge case: supplier stop-sale mails get
    forwarded between colleagues and pasted twice. Applying the same block twice is
    harmless to the DATES (merge de-duplicates) but it wastes an operator's time and, worse,
    makes them doubt whether the first one worked."""
    if not fingerprint:
        return None
    return platform_store.get(_NS_PROCESSED, fingerprint)


def mark_processed(fingerprint: str, record: Dict[str, Any]) -> bool:
    if not fingerprint:
        return False
    return platform_store.set(_NS_PROCESSED, fingerprint, record)


# ======================================================================
# Reading and writing the live stop sales
# ======================================================================
def fetch_closed_tour_options(client, supplier_id: str, tour_code: str) -> Dict[str, Any]:
    """The tour plus each of its options, since stop sales live on the OPTIONS."""
    tour = client.get_closed_tour(supplier_id, tour_code)
    if not isinstance(tour, dict) or "error" in tour:
        return {"error": tour if isinstance(tour, dict) else {"message": str(tour)}}
    options = []
    for code in (tour.get("modalityCodes") or []):
        opt = client.get_closed_tour_option(supplier_id, tour_code, code)
        if isinstance(opt, dict) and "error" not in opt:
            options.append(opt)
        else:
            options.append({"code": code, "_fetch_error": True, "stopSales": []})
    return {"tour": tour, "options": options}


def fetch_ticket_options(client, supplier_id: str, ticket_code: str) -> Dict[str, Any]:
    """The ticket plus each of its options, since stop sales live on the OPTIONS — same shape as
    fetch_closed_tour_options, because ContractTicketModalityVO.stopSales mirrors
    ContractClosedTourOptionVO.stopSales exactly (schemas.py)."""
    ticket = client.get_ticket(supplier_id, ticket_code)
    if not isinstance(ticket, dict) or "error" in ticket:
        return {"error": ticket if isinstance(ticket, dict) else {"message": str(ticket)}}
    options = []
    for code in (ticket.get("modalityCodes") or []):
        opt = client.get_ticket_option(supplier_id, ticket_code, code)
        if isinstance(opt, dict) and "error" not in opt:
            options.append(opt)
        else:
            options.append({"code": code, "_fetch_error": True, "stopSales": []})
    return {"tour": ticket, "options": options}


def existing_tour_stop_sales(option: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [s for s in (option.get("stopSales") or []) if isinstance(s, dict)]


def existing_hotel_stop_sales(rate: Dict[str, Any], room_name: str = "") -> List[Dict[str, Any]]:
    """The date ranges already blocked on this rate, for one room or across all of them.

    A hotel's stop sales are grouped per room, so 'what is already blocked' only means
    something once you have said which room - or explicitly said 'all of them', which is
    what an empty room_name means here."""
    out = []
    for group in (rate.get("stopSales") or []):
        if not isinstance(group, dict):
            continue
        if room_name and str(group.get("roomName") or "") != room_name:
            continue
        for r in (group.get("stopSales") or []):
            if isinstance(r, dict) and r.get("start"):
                out.append({"start": r.get("start"), "end": r.get("end"),
                            "room": group.get("roomName") or "(all rooms)"})
    return out


def apply_to_tour_option(client, supplier_id: str, tour_code: str, option: Dict[str, Any],
                         new_ranges: List[Dict[str, Any]], is_release: bool = False) -> Dict[str, Any]:
    """Merge (or, for a release, REMOVE) the given ranges on ONE option and PUT it back.

    The whole option is sent, not a stopSales-only patch: Travel Compositor's PUT replaces
    the resource, so a partial body would blank the option's priceList, operational days and
    translations. The option that was just fetched is used as the base for exactly that
    reason.

    is_release=True means the email announced a REOPENING, not a new block - see
    stop_sales_parser.remove_stop_sales for why removal only ever matches exact ranges."""
    live = existing_tour_stop_sales(option)
    if is_release:
        result = ssp.remove_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["removed"], "none of these dates were found live on this modality - nothing removed"
    else:
        result = ssp.merge_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["added"], "every date was already blocked on this modality"
    if not changed:
        return {"status": "unchanged", "code": option.get("code"), "detail": unchanged_detail,
                "not_found": result.get("not_found", [])}
    payload = dict(option)
    payload.pop("_fetch_error", None)
    payload["stopSales"] = result["merged"]
    try:
        res = client.update_closed_tour_option(supplier_id, tour_code, payload)
    except Exception as e:
        return {"status": "failed", "code": option.get("code"),
                "detail": friendly_error_message(e)}
    if isinstance(res, dict) and "error" in res:
        return {"status": "failed", "code": option.get("code"),
                "detail": str(res.get("message") or res.get("error"))}
    return {"status": "updated", "code": option.get("code"), "changed": changed,
            "not_found": result.get("not_found", [])}


def apply_to_ticket_option(client, supplier_id: str, ticket_code: str, option: Dict[str, Any],
                           new_ranges: List[Dict[str, Any]], is_release: bool = False) -> Dict[str, Any]:
    """Same merge-or-remove-then-PUT-whole-option logic as apply_to_tour_option, against
    update_ticket_option instead of update_closed_tour_option - the two payload shapes are
    identical (schemas.py), only the API endpoint differs."""
    live = existing_tour_stop_sales(option)
    if is_release:
        result = ssp.remove_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["removed"], "none of these dates were found live on this modality - nothing removed"
    else:
        result = ssp.merge_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["added"], "every date was already blocked on this modality"
    if not changed:
        return {"status": "unchanged", "code": option.get("code"), "detail": unchanged_detail,
                "not_found": result.get("not_found", [])}
    payload = dict(option)
    payload.pop("_fetch_error", None)
    payload["stopSales"] = result["merged"]
    try:
        res = client.update_ticket_option(supplier_id, ticket_code, payload)
    except Exception as e:
        return {"status": "failed", "code": option.get("code"),
                "detail": friendly_error_message(e)}
    if isinstance(res, dict) and "error" in res:
        return {"status": "failed", "code": option.get("code"),
                "detail": str(res.get("message") or res.get("error"))}
    return {"status": "updated", "code": option.get("code"), "changed": changed,
            "not_found": result.get("not_found", [])}


def apply_to_transport_option(client, supplier_id: str, transport_id: str, option: Dict[str, Any],
                              new_ranges: List[Dict[str, Any]], is_release: bool = False) -> Dict[str, Any]:
    """Same merge-or-remove-then-PUT-whole-option logic as apply_to_tour_option, against
    update_transport_option instead."""
    live = existing_tour_stop_sales(option)
    if is_release:
        result = ssp.remove_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["removed"], "none of these dates were found live on this option - nothing removed"
    else:
        result = ssp.merge_stop_sales(live, new_ranges)
        changed, unchanged_detail = result["added"], "every date was already blocked on this option"
    if not changed:
        return {"status": "unchanged", "code": option.get("code"), "detail": unchanged_detail,
                "not_found": result.get("not_found", [])}
    payload = dict(option)
    payload.pop("_fetch_error", None)
    payload["stopSales"] = result["merged"]
    try:
        res = client.update_transport_option(supplier_id, transport_id, payload)
    except Exception as e:
        return {"status": "failed", "code": option.get("code"),
                "detail": friendly_error_message(e)}
    if isinstance(res, dict) and "error" in res:
        return {"status": "failed", "code": option.get("code"),
                "detail": str(res.get("message") or res.get("error"))}
    return {"status": "updated", "code": option.get("code"), "changed": changed,
            "not_found": result.get("not_found", [])}


def apply_to_hotel_rate(client, supplier_id: str, provider_code: str, rate: Dict[str, Any],
                        new_ranges: List[Dict[str, Any]], room_names: List[str],
                        is_release: bool = False) -> Dict[str, Any]:
    """Merge (or, for a release, REMOVE) the given ranges into a rate, for each named room, and
    PUT the rate back.

    room_names must be explicit. Blocking 'the hotel' means blocking each of its rooms, and
    inferring that from an empty list would be the difference between one room type being
    closed and the whole property being closed - the caller decides that, on screen."""
    payload = json.loads(json.dumps(rate))          # deep copy; never mutate what was fetched
    groups = payload.get("stopSales")
    if not isinstance(groups, list):
        groups = []
    changed_total, not_found_total = [], []
    for room in room_names:
        group = next((g for g in groups
                      if isinstance(g, dict) and str(g.get("roomName") or "") == room), None)
        if group is None:
            if is_release:
                continue          # nothing live for this room at all - nothing to release
            # roomId is deliberately left unset - Travel Compositor never returns it, so
            # roomName is the only handle this tool has. See the module docstring.
            group = {"roomName": room, "stopSales": []}
            groups.append(group)
        if is_release:
            result = ssp.remove_stop_sales(group.get("stopSales") or [], new_ranges)
            changed_total.extend([dict(r, room=room) for r in result["removed"]])
        else:
            result = ssp.merge_stop_sales(group.get("stopSales") or [], new_ranges)
            changed_total.extend([dict(a, room=room) for a in result["added"]])
        group["stopSales"] = result["merged"]
        not_found_total.extend([dict(r, room=room) for r in result.get("not_found", [])])
    if not changed_total:
        detail = ("none of these dates were found live on any selected room - nothing removed"
                  if is_release else "every date was already blocked on this rate")
        return {"status": "unchanged", "code": rate.get("name") or rate.get("id"),
                "detail": detail, "not_found": not_found_total}
    payload["stopSales"] = groups
    try:
        res = client.update_hotel_rates(supplier_id, provider_code, payload)
    except Exception as e:
        return {"status": "failed", "code": rate.get("name") or rate.get("id"),
                "detail": friendly_error_message(e)}
    if isinstance(res, dict) and "error" in res:
        return {"status": "failed", "code": rate.get("name") or rate.get("id"),
                "detail": str(res.get("message") or res.get("error"))}
    return {"status": "updated", "code": rate.get("name") or rate.get("id"),
            "changed": changed_total, "not_found": not_found_total}


# ======================================================================
# UI
# ======================================================================
def _ranges_editor(parsed: Dict[str, Any], key_suffix: str = "") -> List[Dict[str, Any]]:
    """The editable table of proposed blocks. Returns what is currently on screen.

    The supplier's own wording is carried next to each row on purpose: the single most
    valuable check a human can make is 'does this date match what the email actually
    said', and that is impossible if the quote is somewhere else on the page.

    key_suffix keeps each product's table independent when one email names several products
    (see MULTIPLE PRODUCTS IN ONE EMAIL) - without it, editing one product's dates would bleed
    into the next product's table under the same shared widget key."""
    rows = [{"Start (YYYY-MM-DD)": r["start"], "End (YYYY-MM-DD)": r["end"],
             "From the email": r.get("quote", "")}
            for r in parsed.get("stop_sales", [])]
    df = pd.DataFrame(rows) if rows else pd.DataFrame(
        columns=["Start (YYYY-MM-DD)", "End (YYYY-MM-DD)", "From the email"])
    edited = st.data_editor(df, num_rows="dynamic", use_container_width=True,
                            key=f"ss_ranges_editor{key_suffix}",
                            column_config={"From the email": st.column_config.TextColumn(
                                "From the email", help="The supplier's own words these dates "
                                                       "came from — check each date against it.",
                                disabled=True)})
    out = []
    for _, row in edited.iterrows():
        start = str(row.get("Start (YYYY-MM-DD)") or "").strip()
        end = str(row.get("End (YYYY-MM-DD)") or "").strip()
        if ssp._ISO_DATE.match(start) and ssp._ISO_DATE.match(end):
            out.append({"start": start, "end": end})
    return out


def recent_manual_stop_sales(hours: int = 24, now: Optional["datetime"] = None) -> List[Dict[str, Any]]:
    """Stop sales applied from a supplier email within the last `hours`, newest first.

    Read from the same platform_store record mark_processed writes on every apply (namespace
    processed_stop_sales), so this is durable and shared - the deployed app sees manual entries
    made anywhere. Pure enough to test: pass `now`, and a bad/absent applied_at is skipped rather
    than crashing the view."""
    import datetime as _dt
    now = now or _dt.datetime.now(_dt.timezone.utc)
    cutoff = now - _dt.timedelta(hours=hours)
    out: List[Dict[str, Any]] = []
    try:
        records = platform_store.get_namespace(_NS_PROCESSED) or {}
    except Exception:
        return []
    for rec in records.values():
        if not isinstance(rec, dict):
            continue
        try:
            when = _dt.datetime.fromisoformat(rec.get("applied_at"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=_dt.timezone.utc)
        except (TypeError, ValueError):
            continue
        if when >= cutoff:
            out.append(rec)
    out.sort(key=lambda r: r.get("applied_at", ""), reverse=True)
    return out


def _render_recent_stop_sales() -> None:
    """The "last 24 hours" view: automatic (Elephant Hills reader) + manual (from emails)."""
    st.subheader("🕐 Stop sales added in the last 24 hours")

    st.markdown("##### 🤖 Automatic — Elephant Hills")
    st.caption("The reader checks the supplier's website once a day and writes any new closure "
              "straight onto the tour. This is its last run and what changed since the run before.")
    try:
        import eh_run_status
        eh_run_status.render_today_status(st)
    except Exception:
        st.info("The automatic reader's status isn't available yet.")

    st.markdown("##### 🤖 Automatic — Historia Nile Cruise")
    st.caption("Checks the TravelClick booking calendar once a day for blocked Mondays (LUX-8) "
              "and Fridays (ASW-8). This is its last run and what changed.")
    try:
        import historia_run_status
        historia_run_status.render_today_status(st)
    except Exception:
        st.info("The Historia reader's status isn't available yet.")

    st.markdown("##### ✍️ Entered from a supplier email")
    manual = recent_manual_stop_sales(hours=24)
    if not manual:
        st.caption("Nothing was entered from an email in the last 24 hours.")
    else:
        for rec in manual:
            when = str(rec.get("applied_at", ""))[:16].replace("T", " ")
            code = rec.get("product_code") or rec.get("product_type") or "(product)"
            ranges = rec.get("ranges") or []
            st.markdown(f"- **{code}** — {rec.get('summary', 'updated')}  \n"
                       f"  <small>{when} UTC · {', '.join(ranges) if ranges else 'no dates recorded'}</small>",
                       unsafe_allow_html=True)


def _render_eh_run_now(client) -> None:
    """Run the Elephant Hills scraper in-process, show the plan, and offer an Apply button."""
    import run_eh_stop_sales
    import datetime as _dt

    st.subheader("🔍 Read Elephant Hills Now")
    st.caption(
        "Scrapes ehtms.com right now, shows which dates would be blocked on each tour, "
        "and writes nothing until you press **Apply**."
    )

    config_path = run_eh_stop_sales.DEFAULT_CONFIG_PATH
    try:
        cfg = run_eh_stop_sales.load_config(config_path)
    except SystemExit as exc:
        st.error(f"Config problem: {exc}")
        return

    supplier_id: str = cfg.get("supplier_id") or "MOMIRA_TH_EH"
    tours = cfg["tours"]
    today = _dt.date.today()

    # Run the scrape only if we haven't cached a result for this session view
    if "eh_run_result" not in st.session_state:
        bar = st.progress(0, text="Starting browser…")
        readings: list = []
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                for i, tour_cfg in enumerate(tours):
                    bar.progress(i / len(tours),
                                 text=f"Reading {tour_cfg['tour_code']} ({i + 1}/{len(tours)})…")
                    try:
                        reading = run_eh_stop_sales.check_tour(page, tour_cfg, today)
                    except Exception as exc:
                        reading = {"tour_code": tour_cfg["tour_code"], "error": str(exc),
                                   "new_ranges": [], "now_open_again": []}
                    readings.append(reading)
                browser.close()
        except Exception as exc:
            st.error(f"Browser error: {exc}")
            return
        bar.progress(1.0, text="Done reading — checking what would change…")

        # Dry-run apply to get per-modality would-add counts
        plans: list = []
        for reading, tour_cfg in zip(readings, tours):
            if reading.get("error"):
                plans.append({"tour_code": reading["tour_code"], "error": reading["error"],
                               "modality_results": []})
                continue
            # check_tour returns "ranges" (from eh_availability), not "new_ranges"
            new_ranges = reading.get("ranges") or []
            skipped_near = reading.get("skipped_near_term") or []
            if not new_ranges:
                plans.append({"tour_code": reading["tour_code"], "new_ranges": [],
                               "skipped_near_term": skipped_near, "modality_results": []})
                continue
            mod_results = run_eh_stop_sales.apply_tour(
                client, supplier_id, tour_cfg, new_ranges, dry_run=True
            )
            plans.append({"tour_code": reading["tour_code"], "new_ranges": new_ranges,
                           "skipped_near_term": skipped_near,
                           "modality_results": mod_results, "reading": reading})

        bar.empty()
        st.session_state.eh_run_result = {"plans": plans, "supplier_id": supplier_id,
                                          "tours": tours, "run_at": today.isoformat()}

    result = st.session_state.eh_run_result
    plans = result["plans"]

    st.markdown(f"**Run date:** {result['run_at']}")

    any_to_add = False
    for plan in plans:
        tour_code = plan["tour_code"]
        if plan.get("error"):
            st.error(f"**{tour_code}** — error: {plan['error']}")
            continue
        new_ranges = plan.get("new_ranges") or []
        skipped_near = plan.get("skipped_near_term") or []
        mod_results = plan.get("modality_results") or []
        if not new_ranges:
            msg = f"**{tour_code}** — reader found 0 blocked dates on the calendar"
            if skipped_near:
                def _fmt_r(rs): return ", ".join(
                    r["start"] if r["start"] == r["end"] else f"{r['start']}..{r['end']}"
                    for r in rs)
                msg += f" *(skipped {len(skipped_near)} range(s) inside release window: {_fmt_r(skipped_near)})*"
            st.warning(msg)
            try:
                import historia_availability as _ha
                import os as _os
                diag_dir = _ha.DIAGNOSTIC_DIR
                if _os.path.isdir(diag_dir):
                    with st.expander("Show diagnostic screenshots & network log"):
                        for fname in sorted(_os.listdir(diag_dir)):
                            fpath = _os.path.join(diag_dir, fname)
                            if fname.endswith(".png"):
                                st.image(fpath, caption=fname, use_container_width=True)
                            elif fname == "network_log.json":
                                try:
                                    import json as _json_mod
                                    with open(fpath) as _f:
                                        nlog = _json_mod.load(_f)
                                    st.markdown(f"**Network requests:** {len(nlog)}")
                                    for entry in nlog:
                                        status = entry.get("status", entry.get("failure", "?"))
                                        url = entry.get("url", "")
                                        st.text(f"{entry.get('method','?')} {status} {url}")
                                        if entry.get("body_preview"):
                                            st.code(entry["body_preview"][:300], language="json")
                                except Exception:
                                    pass
            except Exception:
                pass
            continue
        ranges_str = ", ".join(
            r["start"] if r["start"] == r["end"] else f"{r['start']}…{r['end']}"
            for r in new_ranges
        )
        would_add = [r for r in mod_results if r.get("status") == "would-add"]
        unchanged = [r for r in mod_results if r.get("status") == "unchanged"]
        if would_add:
            any_to_add = True
            st.warning(
                f"**{tour_code}** — **{len(new_ranges)} range(s)** to add: {ranges_str}  \n"
                f"Would update {len(would_add)} modality(ies); "
                f"{len(unchanged)} already had these dates."
            )
        else:
            st.info(f"**{tour_code}** — {ranges_str} — already present on all modalities, "
                    "nothing to add")

    if any_to_add:
        st.markdown("---")
        if st.button("✅ Apply — write these closures to Travel Compositor", type="primary",
                     key="eh_run_apply"):
            bar2 = st.progress(0, text="Applying…")
            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    apply_readings = []
                    for i, (plan, tour_cfg) in enumerate(zip(plans, result["tours"])):
                        bar2.progress(i / len(plans),
                                      text=f"Applying {plan['tour_code']}…")
                        new_ranges = plan.get("new_ranges") or []
                        if not new_ranges or plan.get("error"):
                            continue
                        apply_results = run_eh_stop_sales.apply_tour(
                            client, result["supplier_id"], tour_cfg, new_ranges, dry_run=False
                        )
                        apply_readings.append((plan["tour_code"], apply_results))
                    browser.close()
                bar2.progress(1.0, text="Done")
                bar2.empty()
                st.session_state.pop("eh_run_result", None)
                for tour_code, apply_results in apply_readings:
                    added = [r for r in apply_results if r.get("status") == "added"]
                    failed = [r for r in apply_results if r.get("status") == "failed"]
                    if added:
                        st.success(f"**{tour_code}** — written to {len(added)} modality(ies) ✅")
                    if failed:
                        st.error(f"**{tour_code}** — {len(failed)} modality(ies) failed")
            except Exception as exc:
                bar2.empty()
                st.error(f"Apply failed: {exc}")
    elif all(not p.get("error") for p in plans):
        st.info("Nothing to apply — Travel Compositor is already up to date.")

    if st.button("🔄 Re-read Elephant Hills", key="eh_run_reread"):
        st.session_state.pop("eh_run_result", None)
        st.rerun()


def _render_historia_run_now(client) -> None:
    """Run the Historia Nile Cruise TravelClick reader in-process, show plan, offer Apply."""
    import run_historia_stop_sales
    import datetime as _dt

    st.subheader("🔍 Read Nile Cruise Historia Now")
    st.caption(
        "Opens the TravelClick booking calendar right now, checks every Monday (LUX-8) and "
        "Friday (ASW-8) in the scan window, shows which departures are blocked, and writes "
        "nothing until you press **Apply**."
    )

    config_path = run_historia_stop_sales.DEFAULT_CONFIG_PATH
    try:
        cfg = run_historia_stop_sales.load_config(config_path)
    except SystemExit as exc:
        st.error(f"Config problem: {exc}")
        return

    supplier_id: str = cfg.get("supplier_id") or "MOMIRA_EG_AD"
    tours = cfg["tours"]
    today = _dt.date.today()

    if "historia_run_result" not in st.session_state:
        bar = st.progress(0, text="Starting browser…")
        readings: list = []
        try:
            from playwright.sync_api import sync_playwright
            import historia_availability as _ha_mod
            with sync_playwright() as pw:
                _browser, _ctx, page = _ha_mod.launch_stealth_browser(pw)
                for i, tour_cfg in enumerate(tours):
                    bar.progress(i / len(tours),
                                 text=f"Reading {tour_cfg['tour_code']} ({i + 1}/{len(tours)})…")
                    try:
                        reading = run_historia_stop_sales.check_tour(page, tour_cfg, today)
                    except Exception as exc:
                        reading = {"tour_code": tour_cfg["tour_code"], "error": str(exc),
                                   "ranges": []}
                    readings.append(reading)
                _ctx.close()
                _browser.close()
        except Exception as exc:
            bar.empty()
            st.error(f"Browser error: {exc}")
            return
        bar.progress(1.0, text="Done reading — checking what would change…")

        plans: list = []
        for reading, tour_cfg in zip(readings, tours):
            if reading.get("error"):
                plans.append({"tour_code": reading["tour_code"], "error": reading["error"],
                               "modality_results": []})
                continue
            new_ranges = reading.get("ranges") or []
            if not new_ranges:
                plans.append({"tour_code": reading["tour_code"], "new_ranges": [],
                               "modality_results": []})
                continue
            mod_results = run_historia_stop_sales.apply_tour(
                client, supplier_id, tour_cfg, new_ranges, dry_run=True
            )
            plans.append({"tour_code": reading["tour_code"], "new_ranges": new_ranges,
                           "modality_results": mod_results})

        bar.empty()
        st.session_state.historia_run_result = {
            "plans": plans, "supplier_id": supplier_id,
            "tours": tours, "run_at": today.isoformat()
        }

    result = st.session_state.historia_run_result
    plans = result["plans"]

    st.markdown(f"**Run date:** {result['run_at']}")

    any_to_add = False
    for plan in plans:
        tour_code = plan["tour_code"]
        if plan.get("error"):
            st.error(f"**{tour_code}** — error: {plan['error']}")
            continue
        new_ranges = plan.get("new_ranges") or []
        mod_results = plan.get("modality_results") or []
        if not new_ranges:
            _method = plan.get("method", "browser")
            st.warning(f"**{tour_code}** — reader found 0 blocked dates on the calendar "
                       f"*(method: {_method})*")
            try:
                import historia_availability as _ha
                import os as _os
                diag_dir = _ha.DIAGNOSTIC_DIR
                if _os.path.isdir(diag_dir):
                    with st.expander("Show diagnostic screenshots & network log"):
                        for fname in sorted(_os.listdir(diag_dir)):
                            fpath = _os.path.join(diag_dir, fname)
                            if fname.endswith(".png"):
                                st.image(fpath, caption=fname, use_container_width=True)
                            elif fname == "network_log.json":
                                try:
                                    import json as _json_mod
                                    with open(fpath) as _f:
                                        nlog = _json_mod.load(_f)
                                    st.markdown(f"**Network requests:** {len(nlog)}")
                                    for entry in nlog:
                                        status = entry.get("status", entry.get("failure", "?"))
                                        url = entry.get("url", "")
                                        st.text(f"{entry.get('method','?')} {status} {url}")
                                        if entry.get("body_preview"):
                                            st.code(entry["body_preview"][:300], language="json")
                                except Exception:
                                    pass
                            elif fname == "api_response.json":
                                try:
                                    import json as _json_mod
                                    with open(fpath) as _f:
                                        api_data = _json_mod.load(_f) if fpath.endswith(".json") else _f.read()
                                    if isinstance(api_data, dict):
                                        st.markdown(f"**API response keys:** `{sorted(api_data.keys())}`")
                                        if "data" in api_data and isinstance(api_data["data"], dict):
                                            st.markdown(f"**data keys:** `{sorted(api_data['data'].keys())}`")
                                    st.code(str(api_data)[:2000], language="json")
                                except Exception:
                                    pass
            except Exception:
                pass
            continue
        _method = plan.get("method", "browser")
        ranges_str = ", ".join(
            r["start"] if r["start"] == r["end"] else f"{r['start']}…{r['end']}"
            for r in new_ranges
        )
        would_add = [r for r in mod_results if r.get("status") == "would-add"]
        unchanged = [r for r in mod_results if r.get("status") == "unchanged"]
        if would_add:
            any_to_add = True
            st.warning(
                f"**{tour_code}** — **{len(new_ranges)} range(s)** to add: {ranges_str}  \n"
                f"Would update {len(would_add)} modality(ies); "
                f"{len(unchanged)} already had these dates. *(method: {_method})*"
            )
        else:
            st.info(f"**{tour_code}** — {ranges_str} — already present on all modalities "
                    f"*(method: {_method})*")

    if any_to_add:
        st.markdown("---")
        if st.button("✅ Apply — write these closures to Travel Compositor", type="primary",
                     key="historia_run_apply"):
            bar2 = st.progress(0, text="Applying…")
            try:
                from playwright.sync_api import sync_playwright
                import historia_availability as _ha_mod2
                with sync_playwright() as pw:
                    _browser2, _ctx2, page = _ha_mod2.launch_stealth_browser(pw)
                    apply_readings = []
                    for i, (plan, tour_cfg) in enumerate(zip(plans, result["tours"])):
                        bar2.progress(i / len(plans),
                                      text=f"Applying {plan['tour_code']}…")
                        new_ranges = plan.get("new_ranges") or []
                        if not new_ranges or plan.get("error"):
                            continue
                        apply_results = run_historia_stop_sales.apply_tour(
                            client, result["supplier_id"], tour_cfg, new_ranges, dry_run=False
                        )
                        apply_readings.append((plan["tour_code"], apply_results))
                    _ctx2.close()
                    _browser2.close()
                bar2.progress(1.0, text="Done")
                bar2.empty()
                st.session_state.pop("historia_run_result", None)
                for tour_code, apply_results in apply_readings:
                    added = [r for r in apply_results if r.get("status") == "added"]
                    failed = [r for r in apply_results if r.get("status") == "failed"]
                    if added:
                        st.success(f"**{tour_code}** — written to {len(added)} modality(ies) ✅")
                    if failed:
                        st.error(f"**{tour_code}** — {len(failed)} modality(ies) failed")
            except Exception as exc:
                bar2.empty()
                st.error(f"Apply failed: {exc}")
    elif all(not p.get("error") for p in plans):
        st.info("Nothing to apply — Travel Compositor is already up to date.")

    if st.button("🔄 Re-read Historia", key="historia_run_reread"):
        st.session_state.pop("historia_run_result", None)
        st.rerun()


def render_stop_sales_tool(client) -> None:
    st.header("🚫 Stop Sales Reader")

    # CONFIRMED PRODUCT-OWNER REQUEST (2026-10-08): one place for all stop sales, entered with two
    # plain buttons - add one yourself from a supplier email, or see everything the system added in
    # the last 24 hours (the automatic Elephant Hills reader AND manual email entries). The chosen
    # view is remembered in ss_view so a rerun (e.g. after parsing an email) stays on the email side.
    ss_view = st.session_state.get("ss_view")
    _bcol1, _bcol2, _bcol3, _bcol4 = st.columns(4)
    with _bcol1:
        if st.button("➕ Add a new stop sale (from a supplier email)", use_container_width=True,
                     type="primary" if ss_view == "email" else "secondary", key="ss_btn_email"):
            st.session_state.ss_view = "email"
            st.rerun()
    with _bcol2:
        if st.button("🕐 Stop sales added in the last 24 hours", use_container_width=True,
                     type="primary" if ss_view == "recent" else "secondary", key="ss_btn_recent"):
            st.session_state.ss_view = "recent"
            st.rerun()
    with _bcol3:
        if st.button("🔍 Read Elephant Hills now", use_container_width=True,
                     type="primary" if ss_view == "eh_run" else "secondary", key="ss_btn_eh_run"):
            st.session_state.ss_view = "eh_run"
            st.session_state.pop("eh_run_result", None)
            st.rerun()
    with _bcol4:
        if st.button("🔍 Read Nile Cruise Historia now", use_container_width=True,
                     type="primary" if ss_view == "historia_run" else "secondary",
                     key="ss_btn_historia_run"):
            st.session_state.ss_view = "historia_run"
            st.session_state.pop("historia_run_result", None)
            st.rerun()

    if not ss_view:
        st.caption("Pick one above: **add** a stop sale yourself from a supplier email, **see** "
                  "every stop sale the system added in the last 24 hours, **read Elephant Hills "
                  "now**, or **read Nile Cruise Historia now** to check and apply closures on demand.")
        st.stop()

    if ss_view == "recent":
        _render_recent_stop_sales()
        st.stop()

    if ss_view == "eh_run":
        _render_eh_run_now(client)
        st.stop()

    if ss_view == "historia_run":
        _render_historia_run_now(client)
        st.stop()

    # ss_view == "email" — the supervised email flow.
    st.caption("Paste a supplier's stop-sale email. The tool reads the dates, matches the product, "
              "shows you exactly what would change, and writes nothing until you confirm. A new "
              "closure is **added to** what is already blocked; a reopening **removes** the "
              "matching dates instead — either way nothing else already live is touched.")

    if not platform_store.is_durable():
        st.warning("⚠️ No `DATABASE_URL` configured, so the record of which emails have already "
                   "been processed is lost on the next redeploy — the same email could be "
                   "applied twice without warning.")

    # ---------------- Step 1: the file or email ----------------
    # CONFIRMED PRODUCT-OWNER REQUEST (2026-10-13): a stop sale usually arrives as a DOCUMENT
    # (PDF / Word / Excel / PowerPoint / CSV), not only as a pasted email. Accept all of those (and
    # still .eml), read the text out of whichever one is given, and DROP the Subject / Date-sent /
    # Sender fields - they are no longer collected. The product is chosen directly in Step 3 below,
    # so the sender-to-supplier memory is no longer needed; sender_info stays as an empty value so
    # the rest of the flow (which still references it) keeps working unchanged.
    st.subheader("Step 1 — The supplier's stop sale")
    up = st.file_uploader(
        "Upload the supplier's file — PDF, Word, Excel, PowerPoint, CSV, or a .eml email",
        type=["pdf", "docx", "xlsx", "pptx", "csv", "eml"], key="ss_doc")
    if up is not None and _get("ss_doc_name") != up.name:
        try:
            if up.name.lower().endswith(".eml"):
                parsed_eml = ssp.parse_eml(up.getvalue())
                st.session_state.ss_body = parsed_eml["body"]
                st.session_state.ss_body_in = parsed_eml["body"]  # sync text_area widget key
                st.session_state.ss_message_id = parsed_eml["message_id"]
            else:
                suffix = os.path.splitext(up.name)[1]
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(up.getbuffer())
                    tmp_path = tmp.name
                try:
                    extracted = extract_raw_text(tmp_path)
                finally:
                    os.remove(tmp_path)
                if not extracted.strip():
                    st.warning(
                        "⚠️ No text could be extracted from this file — it may be a scanned "
                        "image PDF. Try a text-based PDF, a Word/Excel file, or paste the "
                        "text directly below."
                    )
                    st.session_state.ss_doc_name = up.name
                    st.stop()
                st.session_state.ss_body = extracted
                st.session_state.ss_body_in = extracted  # sync text_area widget key
                st.session_state.ss_message_id = ""
            st.session_state.ss_doc_name = up.name
            st.rerun()
        except Exception as e:
            st.error(f"Couldn't read that file: {friendly_error_message(e)}")

    body = st.text_area("Or paste the supplier's email text here (optional)",
                        value=_get("ss_body", ""), height=220, key="ss_body_in",
                        placeholder="Paste the supplier's stop-sale email here…")

    # Subject / send-date are no longer collected; kept as empty constants so the parser and
    # fingerprint signatures below stay exactly as they were.
    subject = ""
    sent = ""
    sender_info = {"domain": "", "email": ""}

    fingerprint = ssp.email_fingerprint(subject, body, _get("ss_message_id", ""))
    seen = already_processed(fingerprint) if body.strip() else None
    if seen:
        st.warning(f"⚠️ This email was already processed on "
                   f"{str(seen.get('applied_at', ''))[:16].replace('T', ' ')} UTC — "
                   f"{seen.get('summary', 'no details recorded')}. Re-applying it is safe "
                   f"(dates already blocked are skipped), but check it is not a duplicate first.")

    # ---------------- Step 2: parse ----------------
    st.subheader("Step 2 — Read it")
    if st.button("🔍 Parse stop sales", type="primary", disabled=not body.strip(), key="ss_parse"):
        with st.spinner("Reading the email…"):
            try:
                st.session_state.ss_parsed = ssp.extract_stop_sales_from_email(
                    body, subject=subject, sent_date=sent)
                st.session_state.ss_parsed_raw = {"subject": subject, "body": body}
                st.session_state.pop("ss_result", None)
            except Exception as e:
                st.error(f"Couldn't read this email: {friendly_error_message(e)}")
        st.rerun()

    parsed = _get("ss_parsed")
    if not parsed:
        st.stop()

    if not parsed.get("is_stop_sale"):
        st.info("No stop sale found in this email. " + (parsed.get("notes") or ""))
        st.stop()

    # CONFIRMED RULE (product owner, 2026-09-27): one supplier email can name several distinct
    # products (e.g. several ClosedTours), each with its own dates - "one stopsale for
    # closedtour can have multiple stop sales for multiple closedtours from the same supplier."
    # The AI splits these into groups (stop_sales_parser.all_groups); a human works through them
    # ONE AT A TIME, same five-step review each time, rather than everything being merged into a
    # single confusing screen.
    all_groups = ssp.all_groups(parsed)
    group_index = 0
    if len(all_groups) > 1:
        st.info(f"ℹ️ This email looks like it names **{len(all_groups)} different products** — "
                f"go through them one at a time below.")
        group_labels = [
            f"{i + 1}. " + " · ".join(
                b for b in (g.get("product_identifier"), g.get("product_name_hint"),
                            g.get("product_type")) if b
            ) or f"{i + 1}. (unnamed product)"
            for i, g in enumerate(all_groups)
        ]
        group_index = st.radio("Which product are you working on?", list(range(len(all_groups))),
                               format_func=lambda i: group_labels[i], key="ss_group_index",
                               horizontal=False)
    active = all_groups[group_index]
    group_suffix = f":g{group_index}" if group_index else ""

    for warning in ssp.warnings_for(active):
        st.warning(warning)
    if active.get("notes"):
        st.caption(f"AI notes: {active['notes']}")

    # ---------------- Step 3: match the product ----------------
    st.subheader("Step 3 — Which product?")
    hint_bits = [b for b in (active.get("product_identifier"), active.get("product_name_hint"),
                             parsed.get("supplier_name_hint")) if b]
    if hint_bits:
        st.caption("Read from the email: " + " · ".join(f"**{b}**" for b in hint_bits))

    if _get("ss_suppliers") is None:
        with st.spinner("Loading supplier list…"):
            try:
                st.session_state.ss_suppliers = client.get_all_suppliers()
            except Exception as e:
                st.error(f"Couldn't load the supplier list: {friendly_error_message(e)}")
                st.session_state.ss_suppliers = []
    momira = momira_active_suppliers(_get("ss_suppliers"))
    supplier_id = None
    # CONFIRMED RULE (product owner, 2026-08-16): "Stop sale will come from a specific mail,
    # which must be the first time matched to an existing supplier from our system." The FIRST
    # email from a sender still needs a human to pick the supplier below - remembered_supplier_for
    # only ever returns something once that first match already happened (via remember_supplier_for
    # at "Load this product" time, further down).
    sender_key = sender_info["domain"] or sender_info["email"]
    remembered = remembered_supplier_for(sender_key) if sender_key else None
    if momira:
        options = {f"{s.get('commercialName') or s.get('legalName')} — ID {s.get('id')}": str(s.get("id"))
                   for s in momira}
        labels = list(options.keys())
        default_index = 0
        if remembered:
            match = next((i for i, lbl in enumerate(labels)
                         if options[lbl] == remembered.get("supplier_id")), None)
            if match is not None:
                default_index = match
                st.caption(f"✓ **{sender_key}** was already matched to this supplier on "
                          f"{str(remembered.get('first_matched_at', ''))[:10]} — auto-selected. "
                          f"Pick a different one below if this email is actually from someone else.")
        chosen = st.selectbox("Supplier", labels, index=default_index, key="ss_supplier")
        supplier_id = options[chosen]
    else:
        st.error("Could not load the supplier list from Travel Compositor.")
        with st.expander("⚠️ Emergency manual entry"):
            supplier_id = st.text_input("Supplier ID (numeric)", key="ss_supplier_manual").strip()

    _PTYPES = ["ClosedTour", "Hotel", "Ticket"]
    default_type = active.get("product_type") if active.get("product_type") in _PTYPES else "ClosedTour"
    product_type = st.radio("Product type", _PTYPES, horizontal=True,
                            index=_PTYPES.index(default_type), key=f"ss_ptype{group_suffix}")
    code_label = {"ClosedTour": "Tour", "Hotel": "Hotel", "Ticket": "Ticket"}[product_type]
    product_code = st.text_input(
        f"{code_label} code",
        value=active.get("product_identifier", ""), key=f"ss_code{group_suffix}",
        help="The code as it exists in Travel Compositor, e.g. ASW-1 or CAI-H1.").strip()

    if st.button("🔎 Load this product", disabled=not (supplier_id and product_code), key=f"ss_load{group_suffix}"):
        # A human just confirmed this supplier for this sender - remember it if this is a new
        # sender, or if it already matched this exact supplier (see remember_supplier_for's
        # docstring for why a genuinely conflicting re-match is left alone rather than silently
        # overwritten).
        if sender_key and momira:
            chosen_label = next((lbl for lbl, sid in options.items() if sid == supplier_id), "")
            remember_supplier_for(sender_key, supplier_id, chosen_label)
        with st.spinner("Fetching from Travel Compositor…"):
            try:
                if product_type == "ClosedTour":
                    st.session_state[f"ss_product{group_suffix}"] = fetch_closed_tour_options(client, supplier_id, product_code)
                elif product_type == "Ticket":
                    st.session_state[f"ss_product{group_suffix}"] = fetch_ticket_options(client, supplier_id, product_code)
                else:
                    st.session_state[f"ss_product{group_suffix}"] = {"hotel": client.get_hotel(supplier_id, product_code)}
                st.session_state[f"ss_product_key{group_suffix}"] = (supplier_id, product_type, product_code)
            except Exception as e:
                st.session_state[f"ss_product{group_suffix}"] = {"error": {"message": friendly_error_message(e)}}
        st.rerun()

    product = _get(f"ss_product{group_suffix}")
    if product and _get(f"ss_product_key{group_suffix}") != (supplier_id, product_type, product_code):
        st.info("You changed the supplier or code — press **Load this product** again.")
        product = None
    if not product:
        st.stop()
    if product.get("error") or (isinstance(product.get("hotel"), dict) and "error" in product.get("hotel", {})):
        err = product.get("error") or product.get("hotel")
        st.error(f"Couldn't load that product: {err.get('message') or err.get('error')}")
        st.stop()

    # ---------------- Step 4: review ----------------
    st.subheader("Step 4 — Check the dates, then the targets")
    with st.expander("📧 The email as received", expanded=False):
        st.text((_get("ss_parsed_raw") or {}).get("body", ""))

    is_release = bool(active.get("is_release"))
    if is_release:
        st.markdown("**Proposed re-openings** — dates to REMOVE from the live block list. Edit "
                    "any date before applying.")
    else:
        st.markdown("**Proposed blocks** — edit any date before applying.")
    new_ranges = _ranges_editor(active, key_suffix=group_suffix)
    if not new_ranges:
        st.warning("No valid date ranges. Dates must be written as YYYY-MM-DD.")
        st.stop()

    targets: List[Dict[str, Any]] = []
    if product_type in ("ClosedTour", "Ticket"):
        options = product.get("options") or []
        if not options:
            noun = "tour" if product_type == "ClosedTour" else "ticket"
            st.error(f"This {noun} has no modalities, so there is nothing to " +
                     ("release." if is_release else f"block. Stop sales live on a {noun}'s "
                                                     "modalities, not on the record itself."))
            st.stop()
        codes = [o.get("code") for o in options]
        default = [c for c in codes if c and active.get("affected_modality")
                   and c.lower() == active["affected_modality"].lower()] or codes
        picked = st.multiselect("Which modalities does this block?", codes, default=default,
                                key=f"ss_modalities{group_suffix}",
                                help="The email named one if it could be identified; otherwise all "
                                     "modalities are selected, because a closure usually applies to "
                                     "the whole tour.")
        targets = [o for o in options if o.get("code") in picked]
        for opt in targets:
            live = existing_tour_stop_sales(opt)
            with st.expander(f"{opt.get('code')} — {len(live)} block(s) already live"):
                if opt.get("_fetch_error"):
                    st.error("This modality couldn't be fetched, so its existing blocks are "
                             "unknown. Applying to it would risk overwriting them — it is "
                             "excluded from Apply.")
                elif live:
                    st.dataframe(pd.DataFrame(live), use_container_width=True)
                else:
                    st.caption("Nothing blocked yet.")
        targets = [o for o in targets if not o.get("_fetch_error")]
    else:
        hotel = product.get("hotel") or {}
        rates = hotel.get("rates") or []
        rooms = [r.get("name") for r in (hotel.get("rooms") or []) if r.get("name")]
        if not rates:
            st.error("This hotel has no rates, and a hotel's stop sales live inside a rate. "
                     "Add a rate in Travel Compositor first.")
            st.stop()
        rate_labels = {f"{r.get('name') or '(unnamed)'} (id {r.get('id')})": r for r in rates}
        picked_rates = st.multiselect("Which rate(s)?", list(rate_labels.keys()),
                                      default=list(rate_labels.keys()), key=f"ss_rates{group_suffix}",
                                      help="A closure normally applies to every rate on the "
                                           "property; narrow it only if the email says so.")
        default_rooms = ([active["affected_room"]] if active.get("affected_room") in rooms
                         else rooms)
        picked_rooms = st.multiselect("Which room type(s)?", rooms, default=default_rooms,
                                      key=f"ss_rooms{group_suffix}",
                                      help="Blocking the whole property means blocking every room "
                                           "type. The email named one only if it said so.")
        if not picked_rooms:
            st.warning("Choose at least one room type — a hotel stop sale is stored per room.")
            st.stop()
        st.info("ℹ️ Hotel stop sales are submitted using the room NAME. Travel Compositor never "
                "returns the numeric room id, so there is nothing else to match on. This path has "
                "not yet been confirmed against the live API — check the result in Travel "
                "Compositor after the first apply.")
        targets = [rate_labels[k] for k in picked_rates]
        for rate in targets:
            live = existing_hotel_stop_sales(rate)
            with st.expander(f"{rate.get('name') or rate.get('id')} — {len(live)} block(s) already live"):
                st.dataframe(pd.DataFrame(live), use_container_width=True) if live \
                    else st.caption("Nothing blocked yet.")
        st.session_state[f"ss_picked_rooms{group_suffix}"] = picked_rooms

    if not targets:
        st.warning("Nothing selected to apply to.")
        st.stop()

    # ---------------- Step 5: apply ----------------
    st.subheader("Step 5 — Apply")
    unit = 'modality' if product_type in ('ClosedTour', 'Ticket') else 'rate'
    if is_release:
        st.warning(f"This RE-OPENS (removes) **{len(new_ranges)} date range(s)** on "
                   f"**{len(targets)}** {unit}(s), if they match what is currently blocked "
                   f"exactly. Anything already blocked that doesn't match is left untouched.")
    else:
        st.warning(f"This blocks **{len(new_ranges)} date range(s)** on **{len(targets)}** "
                   f"{unit}(s) of live, bookable inventory. Existing blocks are kept; these are "
                   f"added to them.")

    apply_label = "✅ Remove these stop sales" if is_release else "✅ Apply stop sales to Travel Compositor"
    if st.button(apply_label, type="primary", key=f"ss_apply{group_suffix}"):
        results = []
        bar = st.progress(0.0, text="Applying…")
        for i, target in enumerate(targets):
            bar.progress((i + 1) / len(targets), text=f"Updating {i + 1} of {len(targets)}…")
            if product_type == "ClosedTour":
                results.append(apply_to_tour_option(client, supplier_id, product_code,
                                                    target, new_ranges, is_release=is_release))
            elif product_type == "Ticket":
                results.append(apply_to_ticket_option(client, supplier_id, product_code,
                                                       target, new_ranges, is_release=is_release))
            else:
                results.append(apply_to_hotel_rate(client, supplier_id, product_code, target,
                                                   new_ranges, _get(f"ss_picked_rooms{group_suffix}") or [],
                                                   is_release=is_release))
        bar.empty()
        st.session_state[f"ss_result{group_suffix}"] = results

        # Learn from what the human corrected. The AI's dates are compared against the ones
        # actually applied, so a supplier who always writes dates in a way that gets misread
        # is recognised next time. Recorded only on a successful apply, for the same reason
        # the upload flows only learn from what was published.
        if any(r["status"] == "updated" for r in results):
            item = {"data": {"stop_sale_dates": json.dumps(
                [r["start"] + ".." + r["end"] for r in active.get("stop_sales", [])])}}
            extraction_memory.prepare(supplier_id, "StopSale", item)
            item["data"]["stop_sale_dates"] = json.dumps(
                [r["start"] + ".." + r["end"] for r in new_ranges])
            extraction_memory.commit(supplier_id, "StopSale", item, product_code)
            # Group suffix keeps each product's own processed-record distinct - without it,
            # applying the second product in a multi-product email would overwrite the first
            # product's "already processed" record under the same plain fingerprint, and
            # re-opening the email would wrongly warn about (or skip re-checking) the wrong
            # product. Suffix is empty for the ordinary one-product-per-email case, so every
            # already-recorded fingerprint from before this feature still matches exactly.
            mark_processed(fingerprint + group_suffix, {
                "applied_at": pd.Timestamp.now("UTC").isoformat(),
                "supplier_id": supplier_id, "product_type": product_type,
                "product_code": product_code,
                "ranges": [f"{r['start']} → {r['end']}" for r in new_ranges],
                "summary": (f"{len(new_ranges)} range(s) released on {product_code}" if is_release
                           else f"{len(new_ranges)} range(s) blocked on {product_code}"),
            })
        st.rerun()

    results = _get(f"ss_result{group_suffix}")
    if results:
        updated = [r for r in results if r["status"] == "updated"]
        unchanged = [r for r in results if r["status"] == "unchanged"]
        failed = [r for r in results if r["status"] == "failed"]
        not_found = [(r["code"], nf) for r in results for nf in (r.get("not_found") or [])]
        if updated:
            verb = "Released on" if is_release else "Blocked on"
            st.success(f"✅ {verb} {len(updated)} target(s): "
                       + ", ".join(str(r["code"]) for r in updated))
        if unchanged:
            detail = "had none of these dates currently blocked" if is_release \
                else "already had every one of these dates blocked"
            st.info(f"➖ {len(unchanged)} target(s) {detail}.")
        if failed:
            st.error(f"❌ {len(failed)} target(s) failed — nothing was changed on these:")
            for r in failed:
                st.write(f"- **{r['code']}**: {r['detail']}")
            st.caption("Re-running is safe: dates already blocked are detected and skipped.")
        if is_release and not_found:
            st.warning(f"⚠️ {len(not_found)} release date range(s) did not exactly match a "
                       f"currently-blocked range and were left alone - check these by hand, the "
                       f"supplier may be releasing only PART of a wider existing block:")
            for code, nf in not_found:
                st.write(f"- **{code}**: {nf.get('start')} → {nf.get('end')}")
        remaining = [i for i in range(len(all_groups)) if i != group_index]
        if remaining and st.button(f"➡️ Next product ({len(remaining)} left)", key="ss_next_group"):
            st.session_state.ss_group_index = remaining[0]
            st.rerun()
        if st.button("🆕 Read another email", key="ss_new"):
            _reset_run(keep=("ss_suppliers",))
            st.rerun()
