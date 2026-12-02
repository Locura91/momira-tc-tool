"""
package_staleness_tool.py — "Packages Needing Update" list view.

Shows ALL holiday packages fetched from Travel Compositor, sorted by departure date ascending
(soonest/most-overdue first), so the human can see at a glance which packages need their
departure date updated. Mirrors the competitor's travelc_ideas_list.php?sortby=original_traveldate
view — same concept, adapted for Momira.

Status colours (confirmed departure-date rules from package_rollover_rules.py):
  🔴 OVERDUE   — departure date is in the past
  🟠 URGENT    — departure is within CLOSED_WITHIN_DAYS (14 days) — "closing soon"
  🟡 DUE SOON  — departure is within 60 days (needs attention)
  🟢 OK        — departure is 60+ days out

Packages with no recognisable departure date are listed separately at the bottom.

This screen is READ-ONLY (no PUT calls — same guardrail as package_rollover_tool.py).
It uses the same TravelCompositorAPI client as the rollover tool (shared @st.cache_resource
below) and reuses package_rollover_rules.find_departure_date() so date-field detection stays
in one place and stays in sync with the rollover tool.
"""
from datetime import date, timedelta
from typing import List, Dict, Any, Optional, Tuple

import json as _json
import streamlit as st
import streamlit.components.v1 as _components

import package_rollover_rules as prr
import platform_store as _ps
from travelcompositor_api import TravelCompositorAPI
from package_rollover_tool import (
    _momira_url,
    _five_months_ahead,
    _current_price_from,
    _extract_pax,
)

MODULE_BUILD = "2026-12-02b-deploy"

_PS_NAMESPACE = "package_staleness"
_PS_KEY_PINNED = "pinned_overdue_ids"


def _load_pinned_ids() -> List[str]:
    return _ps.get(_PS_NAMESPACE, _PS_KEY_PINNED) or []


def _save_pinned_ids(ids: List[str]) -> None:
    _ps.set(_PS_NAMESPACE, _PS_KEY_PINNED, ids)

_DUE_SOON_DAYS = 60   # yellow zone: not yet urgent but worth keeping an eye on

# Status constants (text only — emoji added at render time so sorting stays numeric)
_STATUS_OVERDUE = "OVERDUE"
_STATUS_URGENT = "URGENT"
_STATUS_DUE_SOON = "DUE SOON"
_STATUS_OK = "OK"

# Sort weight — lower = higher urgency = appears first
_STATUS_SORT = {
    _STATUS_OVERDUE: 0,
    _STATUS_URGENT: 1,
    _STATUS_DUE_SOON: 2,
    _STATUS_OK: 3,
}

_STATUS_EMOJI = {
    _STATUS_OVERDUE: "🔴",
    _STATUS_URGENT: "🟠",
    _STATUS_DUE_SOON: "🟡",
    _STATUS_OK: "🟢",
}

_STATUS_COLOUR = {
    _STATUS_OVERDUE: "#ffd6d6",
    _STATUS_URGENT: "#ffe5cc",
    _STATUS_DUE_SOON: "#fffacc",
    _STATUS_OK: "#d6f5d6",
}


@st.dialog("🔁 Package Rollover")
def _inline_rollover_dialog(pkg_id: str, title: str, current_price, pax: str | None,
                            current_departure=None, info=None):
    from package_rollover_tool import _render_rollover_body
    _render_rollover_body(pkg_id, title, current_price, pax, key_prefix="pst",
                          current_departure=current_departure, info=info)


@st.cache_resource
def _get_api_client() -> TravelCompositorAPI:
    """Shared with package_rollover_tool.py — both use travelcompositor_api.TravelCompositorAPI
    for the Packages GET endpoints. Cached so re-runs don't re-authenticate on every click."""
    return TravelCompositorAPI()


def _classify(dep_date: Optional[date], today: date) -> str:
    if dep_date is None:
        return _STATUS_OVERDUE  # shouldn't happen in TC, treat as urgent
    delta = (dep_date - today).days
    if delta < 0:
        return _STATUS_OVERDUE
    if delta < prr.CLOSED_WITHIN_DAYS:
        return _STATUS_URGENT
    if delta < _DUE_SOON_DAYS:
        return _STATUS_DUE_SOON
    return _STATUS_OK


def _fetch_all_packages(api: TravelCompositorAPI) -> Tuple[List[Dict[str, Any]], Optional[str], int]:
    """Fetches ALL active + visible packages via paginated calls.
    Returns (packages_list, error_message, tc_reported_total).

    Uses a large page size first (TC may allow up to 500) to get everything
    in a single call. Falls back to paginated 100-per-page calls if TC caps
    the page size. Passes fromDate=2000-01-01 to include overdue packages
    (TC defaults to future-only departures).
    """
    all_packages: List[Dict[str, Any]] = []
    tc_reported_total = 0

    # Try a large page size first — if TC allows it, one call is enough
    for page_size in (500, 200, 100):
        result = api.get_holiday_packages(
            api.microsite_id,
            lang="EN",
            page=1,
            pageSize=page_size,
            fromDate="2000-01-01",
        )
        if isinstance(result, dict) and "error" in result:
            return [], str(result["error"]), 0

        packages = result.get("package", []) if isinstance(result, dict) else []
        if not isinstance(packages, list):
            packages = []

        pagination = result.get("pagination", {}) if isinstance(result, dict) else {}
        tc_reported_total = int(
            pagination.get("totalResults") or pagination.get("total") or 0
        )
        all_packages.extend(packages)

        if not packages:
            # TC returned nothing — likely page_size rejected; try smaller
            all_packages = []
            continue

        # If TC gave us everything in one page, we're done
        if tc_reported_total and len(all_packages) >= tc_reported_total:
            return all_packages, None, tc_reported_total
        if len(packages) < page_size:
            # Fewer results than requested → definitely the last page
            return all_packages, None, tc_reported_total

        # Need more pages — paginate from page 2 with this page_size
        page = 2
        while True:
            result = api.get_holiday_packages(
                api.microsite_id,
                lang="EN",
                page=page,
                pageSize=page_size,
                fromDate="2000-01-01",
            )
            if isinstance(result, dict) and "error" in result:
                break
            pkgs = result.get("package", []) if isinstance(result, dict) else []
            if not isinstance(pkgs, list) or not pkgs:
                break
            all_packages.extend(pkgs)
            pagination = result.get("pagination", {}) if isinstance(result, dict) else {}
            tc_reported_total = int(
                pagination.get("totalResults") or pagination.get("total") or tc_reported_total
            )
            if tc_reported_total and len(all_packages) >= tc_reported_total:
                break
            if len(pkgs) < page_size:
                break
            page += 1
            if page > 200:
                break

        return all_packages, None, tc_reported_total

    return all_packages, None, tc_reported_total


def _build_rows(packages: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Turns raw TC package objects into flat display rows, deduplicating by ID."""
    seen_ids: set = set()
    rows = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue

        pkg_id = (
            pkg.get("id")
            or pkg.get("holidayPackageId")
            or pkg.get("packageId")
            or pkg.get("code")
            or "?"
        )
        if str(pkg_id) in seen_ids:
            continue
        seen_ids.add(str(pkg_id))
        # Title — try common field names
        title = (
            pkg.get("title")
            or pkg.get("name")
            or pkg.get("description")
            or ""
        )
        if isinstance(title, dict):
            # Some TC responses wrap text in {"value": "...", "lang": "EN"}
            title = title.get("value") or title.get("text") or str(title)
        title = str(title).strip() or f"Package {pkg_id}"

        _dep_field, dep_date = prr.find_departure_date(pkg)
        status = _classify(dep_date, today)

        rows.append({
            "pkg_id": str(pkg_id),
            "title": title,
            "dep_date": dep_date,
            "dep_date_display": dep_date.strftime("%d/%m/%Y") if dep_date else "—",
            "status": status,
            "_sort_key": (
                _STATUS_SORT[status],
                dep_date or date.max,   # no-date packages sort after all dated ones within their bucket
            ),
        })

    rows.sort(key=lambda r: r["_sort_key"])
    return rows


def _fetch_pinned_packages(api: TravelCompositorAPI, pinned_ids: List[str]) -> List[Dict[str, Any]]:
    """Fetches individual packages by ID for those TC excludes from the list endpoint.
    TC's list API only returns future-departure packages. Pinned IDs cover overdue ones."""
    out = []
    for pkg_id in pinned_ids:
        try:
            info = api.get_holiday_package_info(api.microsite_id, pkg_id)
        except Exception:
            continue
        if not isinstance(info, dict) or "error" in info:
            continue
        if "id" not in info and "holidayPackageId" not in info:
            info = {**info, "id": pkg_id}
        out.append(info)
    return out


def render_package_staleness_tool():
    st.title("📋 Packages Needing Update")
    st.caption(
        "All active + visible Holiday Packages sorted by departure date — most overdue first. "
        "Identifies which packages need their departure date updated in Travel Compositor. "
        "Read-only — no changes are made here."
    )

    today = date.today()

    # ---- Pinned overdue package IDs (Supabase-persisted) ---------------------
    # TC's list API silently excludes packages where departureDate is in the past.
    # We've confirmed this via the diagnostic: the packages are active+visible in TC
    # but won't appear in GET /package/{micrositeId} once their departure date passes.
    # Pinned IDs are fetched individually every refresh and merged into the list.
    # They are stored in Supabase so they survive redeploys and don't need re-entry.
    pinned_ids: List[str] = _load_pinned_ids()
    with st.expander(
        f"📌 Overdue packages (TC API limitation) — {len(pinned_ids)} pinned",
        expanded=len(pinned_ids) == 0,
    ):
        st.caption(
            "TC's list API only returns packages with a **future** departure date. "
            "Once a package's departure date passes, TC drops it from the list — even if "
            "it's still active and visible. Enter the IDs of such packages here **once**: "
            "they are saved to the database and auto-fetched on every refresh."
        )
        raw = st.text_area(
            "Package IDs (one per line)",
            value="\n".join(pinned_ids),
            key="pst_pinned_input",
            height=90,
            placeholder="56268391\n56269513",
        )
        if st.button("💾 Save pinned IDs", key="pst_pinned_save"):
            new_ids = [i.strip() for i in raw.splitlines() if i.strip()]
            _save_pinned_ids(new_ids)
            pinned_ids = new_ids
            # Clear cached rows so the next render re-fetches with updated IDs
            st.session_state.pop("pst_rows", None)
            st.session_state.pop("pst_fetched_at", None)
            st.success(f"Saved {len(new_ids)} pinned ID(s) to database.")
            st.rerun()

    # ---- Controls row -------------------------------------------------------
    col_refresh, col_filter = st.columns([1, 3])
    with col_refresh:
        do_fetch = st.button("🔄 Load / Refresh list", type="primary", use_container_width=True)
    with col_filter:
        status_filter = st.multiselect(
            "Show statuses",
            options=[_STATUS_OVERDUE, _STATUS_URGENT, _STATUS_DUE_SOON, _STATUS_OK],
            default=[_STATUS_OVERDUE, _STATUS_URGENT, _STATUS_DUE_SOON],
            format_func=lambda s: f"{_STATUS_EMOJI[s]} {s}",
            label_visibility="collapsed",
        )

    # ---- Auto-refresh if data is from a previous day -------------------------
    fetched_at = st.session_state.get("pst_fetched_at", "")
    data_is_stale = fetched_at != today.isoformat()
    if data_is_stale and not do_fetch:
        if fetched_at:
            st.info(f"ℹ️ Data is from {fetched_at} — auto-refreshing now…")
        do_fetch = True

    # ---- Fetch / cache -------------------------------------------------------
    if do_fetch or "pst_rows" not in st.session_state:
        api = _get_api_client()
        with st.spinner("Fetching all packages from Travel Compositor…"):
            packages, err, tc_total = _fetch_all_packages(api)
            if pinned_ids:
                # Fetch pinned overdue packages individually and merge in
                pinned_pkgs = _fetch_pinned_packages(api, pinned_ids)
                packages = packages + pinned_pkgs
        if err and not packages:
            st.error(f"Travel Compositor returned an error: {err}")
            st.stop()
        rows = _build_rows(packages, today)
        st.session_state.pst_rows = rows
        st.session_state.pst_fetched_at = today.isoformat()

    rows: List[Dict[str, Any]] = st.session_state.get("pst_rows", [])
    fetched_at = st.session_state.get("pst_fetched_at", "")

    if not rows:
        st.info("No packages found. Click **Load / Refresh list** to fetch from Travel Compositor.")
        return

    # ---- Summary badges -----------------------------------------------------
    counts = {s: sum(1 for r in rows if r["status"] == s)
              for s in [_STATUS_OVERDUE, _STATUS_URGENT, _STATUS_DUE_SOON, _STATUS_OK]}

    badge_cols = st.columns(4)
    for col, (status, label) in zip(badge_cols, [
        (_STATUS_OVERDUE,  "Overdue"),
        (_STATUS_URGENT,   "Urgent (≤14 d)"),
        (_STATUS_DUE_SOON, "Due soon (≤60 d)"),
        (_STATUS_OK,       "OK"),
    ]):
        col.metric(f"{_STATUS_EMOJI[status]} {label}", counts[status])

    if fetched_at:
        pinned_note = f"  ·  {len(pinned_ids)} pinned overdue ID(s) also fetched" if pinned_ids else ""
        st.caption(f"Last fetched: {fetched_at}  ·  {len(rows)} packages total{pinned_note}")

    st.divider()

    # ---- Filtered list -------------------------------------------------------
    visible = [r for r in rows if not status_filter or r["status"] in status_filter]
    if not visible:
        st.info("No packages match the selected status filters.")
        return

    # Render as a table-like list with per-row actions
    for idx, row in enumerate(visible):
        status = row["status"]
        bg = _STATUS_COLOUR[status]
        emoji = _STATUS_EMOJI[status]
        dep_str = row["dep_date_display"]

        if row["dep_date"]:
            delta_days = (row["dep_date"] - today).days
            if delta_days < 0:
                age_str = f"{abs(delta_days)} days ago"
            elif delta_days == 0:
                age_str = "TODAY"
            else:
                age_str = f"in {delta_days} days"
        else:
            age_str = "unknown departure"

        with st.container():
            st.markdown(
                f"<div style='background:{bg};border-radius:6px;padding:8px 12px;"
                f"margin-bottom:6px;display:flex;align-items:center;gap:12px;'>"
                f"<span style='font-size:1.2em'>{emoji}</span>"
                f"<span style='flex:1'><strong>{row['title']}</strong>"
                f"<span style='color:#555;font-size:0.85em'> — ID {row['pkg_id']}</span></span>"
                f"<span style='color:#333;font-size:0.9em;white-space:nowrap'>"
                f"🗓 {dep_str} <em>({age_str})</em></span>"
                f"</div>",
                unsafe_allow_html=True,
            )
            if st.button(
                "🔁 Start rollover",
                key=f"pst_open_{idx}_{row['pkg_id']}",
                help=f"Roll over package {row['pkg_id']}",
            ):
                api = _get_api_client()
                with st.spinner("Loading package…"):
                    info       = api.get_holiday_package_info(api.microsite_id, row["pkg_id"])
                    day_to_day = api.get_holiday_package_day_to_day(api.microsite_id, row["pkg_id"])
                _, current_price = _current_price_from(info, day_to_day)
                pax = _extract_pax(info)
                # Use the DETAIL response's title, not the list row's. The two responses can
                # carry different title strings for the same package (the list falls back to
                # `description` where the detail has a real `title`), and the rollover URL's
                # slug is derived from whichever one is passed - so the same package opened
                # from this screen vs. the Package Rollover screen could produce two
                # different URLs, one of which lands on the momira.travel homepage.
                from package_rollover_tool import _extract_title
                _detail_title = _extract_title(info) or row["title"]
                _inline_rollover_dialog(
                    pkg_id=row["pkg_id"],
                    title=_detail_title,
                    current_price=current_price,
                    pax=pax,
                    current_departure=row["dep_date"],
                    info=info,
                )
