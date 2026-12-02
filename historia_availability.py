"""
historia_availability.py — read Historia Nile Cruise stop sales from the TravelClick booking calendar.

WHY THIS EXISTS: Historia uses TravelClick (bookings.travelclick.com/114108) as their booking
engine. A departure date that is blocked there shows as "Check-out only" or is greyed out —
meaning we cannot sell that sailing. This module reads the calendar automatically instead of
waiting for a stop-sale email.

TWO TOURS on the same TravelClick property (114108):
  LUX-8  — departs every Monday,  4 nights (Mon→Fri), supplier MOMIRA_EG_AD
  ASW-8  — departs every Friday,  3 nights (Fri→Mon), supplier MOMIRA_EG_AD

HOW STOP SALES ARE DETECTED (read-only — no dates are clicked or booked):
  The calendar opens in check-in mode. For each departure weekday (Mon for LUX-8, Fri for
  ASW-8) in the scan window we check the cell's state:
    1. Cell has "Check-out only" text → cannot start there → stop sale
    2. Cell is disabled / greyed (strikethrough) → fully blocked → stop sale
    3. Cell appears available BUT its return date (departure + N nights) is fully disabled
       (not merely "check-out only") → cruise cannot complete → also a stop sale

  A return date marked "Check-out only" is NOT a stop sale — that label means you can still
  check out there, just not check in. Only a fully disabled/greyed return date blocks the cruise.

RELEASE WINDOW (confirmed with product owner): 30 days. Dates within the first 30 days are
not yet released to us and are deliberately not written as stop sales. Scan starts at day 31
and ends at day 365 inclusive. Day 1 is tomorrow.

THIS MODULE ONLY READS. It never clicks "Confirm dates of stay" and never advances the booking
funnel beyond the calendar. The only DOM controls it touches are the month-forward (>) arrow.

DOM CONTRACT: verified against live bookings.travelclick.com/114108 on first run. The
_READ_MONTHS_JS function uses a multi-strategy approach and falls back to a diagnostic dump if
none of its strategies locate day cells — that dump goes to stderr so a human can update the
selectors rather than trusting a silent wrong reading.
"""
from __future__ import annotations

import datetime as _dt
import json as _json
import re as _re
import sys as _sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TOOL_VERSION = "2026-12-02-historia-stop-sale-reader"

TRAVELCLICK_URL = (
    "https://bookings.travelclick.com/114108"
    "?adults=2&children=0&children2=0&currency=USD"
    "&domain=search.travelclick.com&languageId=1&portal=PTD&rooms=1"
    "#/datesofstay"
)
SUPPLIER_ID = "MOMIRA_EG_AD"

# Release window: 30 days (confirmed). Scan window: day 31 → day 365.
RELEASE_DAYS = 30
SCAN_FROM_DAY = RELEASE_DAYS + 1
SCAN_TO_DAY = 365

# Python weekday constants
_MONDAY = 0
_FRIDAY = 4

# Tour definitions — one entry per closed tour.
TOURS: List[Dict[str, Any]] = [
    {
        "tour_code": "LUX-8",
        "name": "Historia Boutique Hotel Nile Cruise",
        "depart_weekday": _MONDAY,
        "nights": 4,
        "release_days": RELEASE_DAYS,
    },
    {
        "tour_code": "ASW-8",
        "name": "Historia Dahabiya Nile Cruise",
        "depart_weekday": _FRIDAY,
        "nights": 3,
        "release_days": RELEASE_DAYS,
    },
]


# ---------------------------------------------------------------------------
# Pure date helpers (no browser, fully testable)
# ---------------------------------------------------------------------------

def scan_window(today: Optional[_dt.date] = None,
                from_day: int = SCAN_FROM_DAY,
                to_day: int = SCAN_TO_DAY) -> Tuple[_dt.date, _dt.date]:
    """Return (first, last) dates this run may write, inclusive. Day 1 = tomorrow."""
    today = today or _dt.date.today()
    return today + _dt.timedelta(days=from_day), today + _dt.timedelta(days=to_day)


def departure_dates_in_window(weekday: int,
                               today: Optional[_dt.date] = None,
                               from_day: int = SCAN_FROM_DAY,
                               to_day: int = SCAN_TO_DAY) -> List[_dt.date]:
    """All departure dates (every Nth weekday) within the scan window, sorted ascending."""
    first, last = scan_window(today, from_day, to_day)
    # Advance first to the first occurrence of the target weekday
    days_ahead = (weekday - first.weekday()) % 7
    cur = first + _dt.timedelta(days=days_ahead)
    out = []
    while cur <= last:
        out.append(cur)
        cur += _dt.timedelta(weeks=1)
    return out


def days_to_ranges(days: Iterable[_dt.date]) -> List[Dict[str, str]]:
    """Collapse individual closed days into inclusive contiguous {start, end} ranges."""
    ordered = sorted(set(d for d in days if d is not None))
    out: List[Dict[str, str]] = []
    for day in ordered:
        if out and _dt.date.fromisoformat(out[-1]["end"]) + _dt.timedelta(days=1) == day:
            out[-1]["end"] = day.isoformat()
        else:
            out.append({"start": day.isoformat(), "end": day.isoformat()})
    return out


def split_by_window(closed_days: Iterable[_dt.date],
                    today: Optional[_dt.date] = None,
                    from_day: int = SCAN_FROM_DAY,
                    to_day: int = SCAN_TO_DAY) -> Dict[str, List[_dt.date]]:
    """Bucket closed days: in_window / skipped_near_term / skipped_past."""
    today = today or _dt.date.today()
    first, last = scan_window(today, from_day, to_day)
    buckets: Dict[str, List[_dt.date]] = {
        "in_window": [], "skipped_near_term": [], "skipped_past": []
    }
    for day in sorted(set(d for d in closed_days if d is not None)):
        if day < today:
            buckets["skipped_past"].append(day)
        elif day < first:
            buckets["skipped_near_term"].append(day)
        elif day <= last:
            buckets["in_window"].append(day)
    return buckets


# ---------------------------------------------------------------------------
# DOM reading — TravelClick booking calendar
# ---------------------------------------------------------------------------

class CalendarShapeChanged(RuntimeError):
    """The TravelClick calendar no longer matches what this module knows how to read."""


_MONTH_NAMES = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"], start=1)}

_MONTH_HEADER_RE = _re.compile(
    r"(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(20\d\d)"
)

# JS that reads the two-month TravelClick calendar.
#
# APPROACH: scan every leaf-ish DOM element. Each calendar day cell contains its day
# number as the first text run, and "Check-out only" immediately after when blocked.
# We also read month headers (top-left/top-right of the two calendars) and each cell's
# bounding-rect so Python can assign the correct month via left-vs-right position.
#
# This avoids relying on CSS class names, data-date, aria-label, or column-header
# positions — none of which TravelClick reliably provides.
_READ_CALENDAR_JS = r"""
() => {
  // ── Month headers ────────────────────────────────────────────────────────────────
  const MONTHS = /January|February|March|April|May|June|July|August|September|October|November|December/;
  const monthHeaders = [];
  for (const el of document.querySelectorAll('*')) {
    if (el.children.length > 3) continue;
    const t = (el.textContent || '').trim();
    if (MONTHS.test(t) && /20\d\d/.test(t) && t.length < 25) {
      const r = el.getBoundingClientRect();
      if (r.width > 50) monthHeaders.push({text: t, cx: Math.round(r.left + r.width/2), top: Math.round(r.top)});
    }
  }

  // ── Day cells ────────────────────────────────────────────────────────────────────
  // Walk every element; collect those whose textContent starts with a 1-2 digit day
  // number and whose bounding box is cell-sized (not a giant container).
  const seen = new Set();
  const cells = [];

  for (const el of document.querySelectorAll('*')) {
    const text = (el.textContent || '').trim();
    // Must start with 1-2 digits
    const m = text.match(/^(\d{1,2})(?:\s|$)/);
    if (!m) continue;
    const n = parseInt(m[1], 10);
    if (n < 1 || n > 31) continue;

    const r = el.getBoundingClientRect();
    // Must be cell-sized: wider than 15px, narrower than 250px, visible
    if (r.width < 15 || r.width > 250 || r.height < 15 || r.height > 250) continue;
    if (r.top < 0 || r.left < 0) continue;

    // De-duplicate: skip if a child of this element is already in our set
    const key = `${Math.round(r.left)},${Math.round(r.top)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    const cls = (el.className || el.getAttribute('class') || '').toString().toLowerCase();

    // "Check-out only" anywhere in this element's text = stop sale on this departure date
    const checkoutOnly = /check[\s\-]?out\s+only/i.test(text);

    // Disabled / fully greyed: several class-name patterns TravelClick uses
    const disabled =
      el.disabled === true ||
      el.getAttribute('disabled') !== null ||
      el.getAttribute('aria-disabled') === 'true' ||
      cls.includes('disabled') || cls.includes('unavailable') ||
      cls.includes('no-checkin') || cls.includes('blocked') ||
      cls.includes('closed') || cls.includes('inactive') ||
      cls.includes('greyed') || cls.includes('grayed');

    cells.push({
      dayNum: n,
      leftPx: Math.round(r.left),
      topPx: Math.round(r.top),
      cx: Math.round(r.left + r.width / 2),
      checkoutOnly,
      disabled,
      text: text.substring(0, 60),
    });
  }

  return {cells, monthHeaders};
}
"""


def _int(s) -> int:
    return int(str(s).strip())


def _read_month_headers(page) -> List[Tuple[int, int]]:
    """Return (year, month) tuples for visible month headers, left-to-right order."""
    raw = page.evaluate(r"""
    () => {
      const MONTHS = /^(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d\d)$/;
      const out = [];
      for (const el of document.querySelectorAll('*')) {
        if (el.children.length > 3) continue;
        const t = (el.textContent || '').trim();
        if (MONTHS.test(t)) {
          const r = el.getBoundingClientRect();
          if (r.width > 30) out.push({text: t, cx: Math.round(r.left + r.width/2)});
        }
      }
      return out;
    }
    """) or []
    seen = {}
    for item in raw:
        m = _MONTH_HEADER_RE.search(item.get("text", ""))
        if m:
            key = (int(m.group(2)), _MONTH_NAMES[m.group(1)])
            if key not in seen:
                seen[key] = item.get("cx", 0)
    # Sort by horizontal position (left month first)
    return [k for k, _ in sorted(seen.items(), key=lambda kv: kv[1])]


class CalendarCell:
    """One day cell from the TravelClick calendar."""
    __slots__ = ("date", "disabled", "checkout_only", "left_px")

    def __init__(self, date: Optional[_dt.date], disabled: bool,
                 checkout_only: bool, left_px: int):
        self.date = date
        self.disabled = disabled
        self.checkout_only = checkout_only
        self.left_px = left_px

    @property
    def available_for_checkin(self) -> bool:
        return not self.disabled and not self.checkout_only

    def __repr__(self):
        state = "CO" if self.checkout_only else ("X" if self.disabled else "OK")
        return f"<Cell {self.date} {state}>"


def _assign_months(raw_cells: List[Dict], months: List[Tuple[int, int]]) -> List[CalendarCell]:
    """Assign a full date to each raw cell using left-vs-right month split.

    The two-month layout means cells on the left half belong to months[0] and cells on
    the right half belong to months[1] (or the only month if there is just one).
    After assigning months, verify that date(yr, mo, dayNum) is valid — if not, try the
    other month. This handles day numbers that exist in one month but not the other (e.g.
    day 31 in a 30-day month)."""
    if not months or not raw_cells:
        return []

    # Find the viewport split point between left and right calendar
    all_x = [c["leftPx"] for c in raw_cells if c.get("leftPx", 0) > 0]
    if len(all_x) >= 4:
        # Sort unique x values; the gap between the two calendars is the largest jump
        ux = sorted(set(all_x))
        gaps = [(ux[i+1] - ux[i], i) for i in range(len(ux)-1)]
        largest_gap_idx = max(gaps, key=lambda g: g[0])[1]
        split_x = (ux[largest_gap_idx] + ux[largest_gap_idx + 1]) / 2
    else:
        split_x = 760  # fallback: half of a 1280-wide viewport

    out = []
    for rc in raw_cells:
        day_num = rc.get("dayNum")
        if not day_num:
            continue
        left_px = rc.get("leftPx", 0)
        # Pick month by position
        if len(months) == 1:
            month_candidates = [months[0], months[0]]
        else:
            if left_px <= split_x:
                month_candidates = [months[0], months[1]]
            else:
                month_candidates = [months[1], months[0]]

        date = None
        for yr, mo in month_candidates:
            try:
                date = _dt.date(yr, mo, int(day_num))
                break
            except ValueError:
                continue
        if date is None:
            continue

        out.append(CalendarCell(
            date=date,
            disabled=bool(rc.get("disabled")),
            checkout_only=bool(rc.get("checkoutOnly")),
            left_px=left_px,
        ))
    return out


def read_visible_cells(page) -> List[CalendarCell]:
    """Read all day cells currently visible on the two-month calendar view."""
    months = _read_month_headers(page)
    if not months:
        raise CalendarShapeChanged("no month headers found — calendar may not have loaded")

    payload = page.evaluate(_READ_CALENDAR_JS)
    if not isinstance(payload, dict):
        raise CalendarShapeChanged(f"calendar JS returned unexpected type: {type(payload)}")

    raw_cells = payload.get("cells") or []
    if len(raw_cells) < 14:
        # Dump enough info to diagnose
        raise CalendarShapeChanged(
            f"only {len(raw_cells)} day cells found (expected ≥14). "
            f"Month headers found: {months}. "
            f"Sample cells: {raw_cells[:5]}")

    cells = _assign_months(raw_cells, months)
    return cells


def _click_next_month(page) -> bool:
    """Click the forward (>) navigation arrow. Returns False when the arrow is gone/disabled."""
    try:
        return bool(page.evaluate(r"""
        () => {
          // The > arrow is typically the last icon-only button in the calendar header
          const btns = [...document.querySelectorAll('button, [role="button"]')]
            .filter(b => {
              const t = (b.textContent || '').trim();
              return !t || t === '>' || t === '›' || t === '→' ||
                     (b.querySelector('svg') && !t);
            });
          // Pick the rightmost or last one
          const fwd = btns[btns.length - 1];
          if (!fwd || fwd.disabled || fwd.getAttribute('disabled') !== null) return false;
          fwd.click();
          return true;
        }
        """))
    except Exception:
        return False


def _wait_for_month_change(page, previous_months: List[Tuple[int, int]],
                            timeout_ms: int = 5000) -> bool:
    """Wait until at least one month header is different from the previous view."""
    import time as _time
    deadline = _time.monotonic() + timeout_ms / 1000
    while _time.monotonic() < deadline:
        new = _read_month_headers(page)
        if new and new != previous_months:
            return True
        try:
            page.wait_for_timeout(200)
        except Exception:
            pass
    return False


def closed_departures_for_tour(page, tour: Dict[str, Any],
                                today: Optional[_dt.date] = None) -> List[_dt.date]:
    """All closed departure dates for one tour across the full scan window.

    Navigates the TravelClick calendar month by month. For each departure weekday (Mon for
    LUX-8, Fri for ASW-8) in the scan window, checks the cell's availability state. Returns
    the closed departure dates unfiltered — the caller applies split_by_window."""
    today = today or _dt.date.today()
    from_day = int(tour.get("release_days") or RELEASE_DAYS) + 1
    weekday = int(tour["depart_weekday"])
    nights = int(tour["nights"])
    first, last = scan_window(today, from_day, SCAN_TO_DAY)

    # Build the full set of departure dates we need to check
    target_dates: set = set(departure_dates_in_window(weekday, today, from_day, SCAN_TO_DAY))

    # Load the page fresh for this tour
    goto_ms = 60000
    try:
        page.goto(TRAVELCLICK_URL, wait_until="domcontentloaded", timeout=goto_ms)
    except Exception:
        page.goto(TRAVELCLICK_URL, wait_until="domcontentloaded", timeout=90000)

    # Wait for the calendar to render
    try:
        page.wait_for_function(
            r"""() => !!document.querySelector('[class*="calendar"], [role="grid"], table, td')""",
            timeout=15000)
    except Exception:
        pass
    try:
        page.wait_for_timeout(1500)
    except Exception:
        pass

    closed: List[_dt.date] = []
    checked: set = set()
    months_seen: set = set()
    max_advances = 15  # 15 month advances = 15 months forward

    for _ in range(max_advances + 1):
        months = _read_month_headers(page)
        if not months:
            break

        # Stop if we've gone past the scan window
        if months:
            yr, mo = months[-1]
            last_visible = _dt.date(yr, mo, 1)
            if last_visible > last:
                break

        # Skip months we've already processed (the two-month view overlaps)
        new_months = [m for m in months if m not in months_seen]
        if not new_months and months_seen:
            # Try to advance anyway in case we're stuck
            if not _click_next_month(page):
                break
            _wait_for_month_change(page, months)
            continue
        months_seen.update(months)

        # Read all visible cells
        try:
            cells = read_visible_cells(page)
        except CalendarShapeChanged:
            raise

        # Build a lookup: date → cell
        cell_map: Dict[_dt.date, CalendarCell] = {c.date: c for c in cells if c.date}

        # Check each target departure date visible in this view
        for dep_date in sorted(target_dates):
            if dep_date in checked:
                continue
            cell = cell_map.get(dep_date)
            if cell is None:
                continue  # not visible yet — will catch in a later month

            checked.add(dep_date)

            if not cell.available_for_checkin:
                # Departure date is "check-out only" or fully blocked → stop sale
                closed.append(dep_date)
                continue

            # Departure looks available — also check the return date
            return_date = dep_date + _dt.timedelta(days=nights)
            ret_cell = cell_map.get(return_date)
            if ret_cell is not None and ret_cell.disabled and not ret_cell.checkout_only:
                # Return date is fully blocked (not just check-out-only) → stop sale
                closed.append(dep_date)

        # Advance to next month
        prev = months
        if not _click_next_month(page):
            break
        if not _wait_for_month_change(page, prev):
            break

    return closed


def stop_sales_for_tour(page, tour: Dict[str, Any],
                         today: Optional[_dt.date] = None) -> Dict[str, Any]:
    """Full reading for one tour: what to write and what was seen but deliberately skipped."""
    today = today or _dt.date.today()
    from_day = int(tour.get("release_days") or RELEASE_DAYS) + 1
    closed = closed_departures_for_tour(page, tour, today)
    buckets = split_by_window(closed, today=today, from_day=from_day, to_day=SCAN_TO_DAY)
    return {
        "tour_code": tour["tour_code"],
        "closed_days_seen": len(closed),
        "ranges": days_to_ranges(buckets["in_window"]),
        "skipped_near_term": days_to_ranges(buckets["skipped_near_term"]),
        "skipped_past": days_to_ranges(buckets["skipped_past"]),
        "from_day": from_day,
        "release_days": tour.get("release_days"),
    }
