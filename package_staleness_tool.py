"""
package_staleness_tool.py — "Packages Needing Update" list view.

Shows ALL holiday packages fetched from Travel Compositor, sorted by departure date ascending
(soonest/most-overdue first), so the human can see at a glance which packages need their
departure date updated. Mirrors the competitor's travelc_ideas_list.php?sortby=original_traveldate
view — same concept, adapted for Momira.

Status colours (confirmed departure-date rules from package_rollover_rules.py):
  🔴 OVERDUE   — departure date is in the past
  🟠 URGENT    — departure is within URGENT_DAYS (28 days) — "closing soon"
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

import re as _re
import json as _json
import streamlit as st
import streamlit.components.v1 as _components
import requests as _requests

import package_rollover_rules as prr
import platform_store as _ps
from travelcompositor_api import TravelCompositorAPI
from package_rollover_tool import (
    _momira_url,
    _five_months_ahead,
    _current_price_from,
    _extract_pax,
)

MODULE_BUILD = "2026-12-02e-deploy"

_PS_NAMESPACE = "package_staleness"
_PS_KEY_SEEN = "all_seen_package_ids"   # accumulates every ID ever seen
_PS_KEY_PINNED = "pinned_overdue_ids"   # manual seed for already-overdue packages

_MOMIRA_DOMAIN = "momira.travel"
_SITEMAP_URLS = [
    f"https://{_MOMIRA_DOMAIN}/sitemap.xml",
    f"https://{_MOMIRA_DOMAIN}/sitemap_index.xml",
    f"https://{_MOMIRA_DOMAIN}/en/sitemap.xml",
]
# Pattern: /idea/{numeric_id}/  or  /idea/{numeric_id}?...
_IDEA_ID_RE = _re.compile(r"/idea/(\d+)[/?]")


def _load_pinned_ids() -> List[str]:
    return _ps.get(_PS_NAMESPACE, _PS_KEY_PINNED) or []


def _save_pinned_ids(ids: List[str]) -> None:
    _ps.set(_PS_NAMESPACE, _PS_KEY_PINNED, ids)


def _load_seen_ids() -> set:
    return set(_ps.get(_PS_NAMESPACE, _PS_KEY_SEEN) or [])


def _accumulate_seen_ids(new_ids: List[str]) -> None:
    """Add newly-found IDs to the persistent seen-IDs set in Supabase."""
    existing = _load_seen_ids()
    combined = existing | set(new_ids)
    if combined != existing:
        _ps.set(_PS_NAMESPACE, _PS_KEY_SEEN, list(combined))


def _ids_from_sitemap() -> List[str]:
    """Fetch momira.travel sitemap(s) and extract all /idea/{id} package IDs.
    The sitemap has no TC date filter so it lists overdue packages too."""
    found: set = set()
    for url in _SITEMAP_URLS:
        try:
            resp = _requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            text = resp.text
            # Collect sub-sitemap URLs if this is a sitemap index
            sub_urls = _re.findall(r"<loc>(https?://[^<]+sitemap[^<]+)</loc>", text)
            # Extract idea IDs from this document
            found.update(_IDEA_ID_RE.findall(text))
            # Also fetch each sub-sitemap
            for sub in sub_urls[:20]:  # safety cap
                try:
                    r2 = _requests.get(sub, timeout=15)
                    if r2.status_code == 200:
                        found.update(_IDEA_ID_RE.findall(r2.text))
                except Exception:
                    pass
            if found:
                break  # got IDs from the first working URL
        except Exception:
            continue
    return list(found)

_URGENT_DAYS = 28     # orange zone: departure within 28 days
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
    if delta < _URGENT_DAYS:
        return _STATUS_URGENT
    if delta < _DUE_SOON_DAYS:
        return _STATUS_DUE_SOON
    return _STATUS_OK


def _tc_list(api: TravelCompositorAPI) -> List[Dict[str, Any]]:
    """Fetch all future packages from TC's list API (paginated)."""
    collected: List[Dict[str, Any]] = []
    for page_size in (200, 100):
        result = api.get_holiday_packages(
            api.microsite_id, lang="EN", page=1, pageSize=page_size
        )
        if isinstance(result, dict) and "error" in result:
            return []
        pkgs = result.get("package", []) if isinstance(result, dict) else []
        if not isinstance(pkgs, list) or not pkgs:
            continue
        collected.extend(pkgs)
        pagination = result.get("pagination", {}) if isinstance(result, dict) else {}
        total = int(pagination.get("totalResults") or pagination.get("total") or 0)
        if (total and len(collected) >= total) or len(pkgs) < page_size:
            return collected
        page = 2
        while page <= 200:
            r2 = api.get_holiday_packages(
                api.microsite_id, lang="EN", page=page, pageSize=page_size
            )
            if isinstance(r2, dict) and "error" in r2:
                break
            p2 = r2.get("package", []) if isinstance(r2, dict) else []
            if not isinstance(p2, list) or not p2:
                break
            collected.extend(p2)
            pag2 = r2.get("pagination", {}) if isinstance(r2, dict) else {}
            tot2 = int(pag2.get("totalResults") or pag2.get("total") or total)
            if (tot2 and len(collected) >= tot2) or len(p2) < page_size:
                break
            page += 1
        return collected
    return []


def _fetch_all_packages(api: TravelCompositorAPI) -> Tuple[List[Dict[str, Any]], Optional[str], int]:
    """Fetch all active+visible packages including overdue ones.

    TC's list API only returns future-departure packages. To find overdue ones:
    1. Fetch future packages from TC list API → save their IDs to Supabase
    2. Fetch sitemap from momira.travel → all published idea IDs (no date filter)
    3. Also load any IDs previously seen in Supabase (accumulates over time)
    4. For IDs found in sitemap/seen but missing from TC list → fetch individually
    5. Those with past departure dates appear as OVERDUE in the final list

    _build_rows deduplicates by package ID so overlap is harmless.
    """
    today = date.today()

    # Step 1: TC list (future packages only, confirmed working)
    future_pkgs = _tc_list(api)
    future_ids = {
        str(p.get("id") or p.get("holidayPackageId") or p.get("packageId") or "")
        for p in future_pkgs if isinstance(p, dict)
    } - {""}

    # Accumulate seen IDs in Supabase (builds up the history automatically)
    _accumulate_seen_ids(list(future_ids))

    # Step 2: Sitemap-based discovery (no date filter — lists all published ideas)
    sitemap_ids = set(_ids_from_sitemap())

    # Step 3: Previously seen IDs from Supabase + manually pinned IDs
    seen_ids = _load_seen_ids()
    pinned_ids = set(_load_pinned_ids())

    # All candidate IDs for individual fetch = everything NOT in TC's current list
    candidate_ids = (sitemap_ids | seen_ids | pinned_ids) - future_ids

    # Step 4: Fetch candidates individually and keep only the overdue ones
    extra_pkgs: List[Dict[str, Any]] = []
    for pkg_id in candidate_ids:
        try:
            info = api.get_holiday_package_info(api.microsite_id, str(pkg_id))
        except Exception:
            continue
        if not isinstance(info, dict) or "error" in info:
            continue
        # Skip if no longer active+visible in TC (e.g. manually deactivated)
        if not info.get("active") or not info.get("visible"):
            continue
        # Only include if departure date is confirmed in the past
        _, dep = prr.find_departure_date(info)
        if dep is not None and dep < today:
            if "id" not in info and "holidayPackageId" not in info:
                info = {**info, "id": pkg_id}
            extra_pkgs.append(info)

    return future_pkgs + extra_pkgs, None, len(future_pkgs)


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
    # Overdue packages are auto-discovered via sitemap + seen-ID accumulation.
    # Pinned IDs are a manual override for packages not yet picked up automatically.
    pinned_ids: List[str] = _load_pinned_ids()
    with st.expander(
        f"📌 Manual overrides — {len(pinned_ids)} pinned ID(s)",
        expanded=False,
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
            default=[_STATUS_OVERDUE, _STATUS_URGENT],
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
        (_STATUS_URGENT,   "Urgent (≤28 d)"),
        (_STATUS_DUE_SOON, "Due soon (≤60 d)"),
        (_STATUS_OK,       "OK"),
    ]):
        col.metric(f"{_STATUS_EMOJI[status]} {label}", counts[status])

    if fetched_at:
        st.caption(f"Last fetched: {fetched_at}  ·  {len(rows)} packages total")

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
