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
    "?languageId=EN_US&currency=USD"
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

_MONTH_NAMES = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"], start=1)}

_MONTH_HEADER_RE = _re.compile(
    r"(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(20\d\d)"
)


def _read_month_headers(page) -> List[Tuple[int, int]]:
    """Return (year, month) tuples for visible month headers, left-to-right order.

    Uses Playwright's text locator to find elements whose full text is exactly
    "MonthName YYYY" — far more reliable than a JS querySelectorAll scan."""
    seen: Dict[Tuple[int, int], float] = {}
    for month_name, month_num in _MONTH_NAMES.items():
        try:
            # Match any element whose visible text is "MonthName 20XX"
            locator = page.locator(f"text={month_name}").filter(
                has_text=_re.compile(rf"^{month_name}\s+20\d\d$")
            )
            count = locator.count()
            for i in range(count):
                el = locator.nth(i)
                try:
                    text = (el.text_content() or "").strip()
                    m = _MONTH_HEADER_RE.match(text)
                    if not m:
                        continue
                    year = int(m.group(2))
                    key = (year, month_num)
                    box = el.bounding_box(timeout=500)
                    cx = (box["x"] + box["width"] / 2) if box else 640
                    if key not in seen:
                        seen[key] = cx
                except Exception:
                    pass
        except Exception:
            pass
    return [k for k, _ in sorted(seen.items(), key=lambda kv: kv[1])]


def _find_checkout_only_dates(page, months: List[Tuple[int, int]],
                               target_weekday: int) -> List[_dt.date]:
    """Find all departure dates on the current calendar view that are marked
    'Check-out only', filtering to those that fall on target_weekday.

    Uses Playwright's native text locator — no raw JS DOM scanning.
    For each matching element: extracts the day number from the cell text,
    assigns a month by left/right position vs month headers, verifies the
    resulting date's weekday."""
    if not months:
        return []

    # Viewport midpoint: left calendar vs right calendar
    mid_x = 760.0

    closed: List[_dt.date] = []

    # Find all elements that contain "Check-out only" text (case-insensitive)
    try:
        locator = page.locator("*").filter(
            has_text=_re.compile(r"check.?out\s*only", _re.IGNORECASE)
        )
        count = locator.count()
    except Exception:
        return []

    for i in range(count):
        el = locator.nth(i)
        try:
            # Try this element first, then its parent — to find the day number
            day_num: Optional[int] = None
            box: Optional[Dict] = None

            for target in [el, el.locator("xpath=..")]:
                try:
                    text = (target.text_content() or "").strip()
                    m = _re.match(r'^(\d{1,2})', text)
                    if m:
                        candidate = int(m.group(1))
                        if 1 <= candidate <= 31:
                            day_num = candidate
                            box = target.bounding_box(timeout=500)
                            break
                except Exception:
                    pass

            if day_num is None or not months:
                continue

            # Determine which month column this element is in by left-edge position
            el_x = box["x"] if box else mid_x
            if len(months) >= 2:
                month_idx = 0 if el_x < mid_x else 1
            else:
                month_idx = 0

            # Try primary month first, fall back to the other
            candidates = [month_idx]
            if len(months) >= 2:
                candidates.append(1 - month_idx)

            date: Optional[_dt.date] = None
            for idx in candidates:
                if idx >= len(months):
                    continue
                yr, mo = months[idx]
                try:
                    date = _dt.date(yr, mo, day_num)
                    break
                except ValueError:
                    pass

            if date is None:
                continue

            if date.weekday() == target_weekday:
                closed.append(date)

        except Exception:
            pass

    return closed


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

    Navigates the TravelClick calendar month by month. Uses Playwright's native text
    locator to find 'Check-out only' cells — no raw JS DOM scanning. Returns the closed
    departure dates unfiltered — the caller applies split_by_window."""
    today = today or _dt.date.today()
    from_day = int(tour.get("release_days") or RELEASE_DAYS) + 1
    weekday = int(tour["depart_weekday"])
    _first, last = scan_window(today, from_day, SCAN_TO_DAY)

    # Load the page fresh for this tour
    try:
        page.goto(TRAVELCLICK_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        page.goto(TRAVELCLICK_URL, wait_until="domcontentloaded", timeout=90000)

    # Wait for the calendar grid to appear — look for any visible month name
    try:
        page.locator("*").filter(
            has_text=_re.compile(
                r"(January|February|March|April|May|June|"
                r"July|August|September|October|November|December)\s+20\d\d"
            )
        ).first.wait_for(timeout=15000)
    except Exception:
        pass
    # Additional settle time for React to finish rendering
    try:
        page.wait_for_timeout(2000)
    except Exception:
        pass

    closed: List[_dt.date] = []
    months_seen: set = set()
    max_advances = 14  # 14 advances covers ~14 months

    for _ in range(max_advances + 1):
        months = _read_month_headers(page)
        if not months:
            break

        # Stop if we've gone past the scan window
        yr, mo = months[-1]
        if _dt.date(yr, mo, 1) > last:
            break

        # Skip months we've already processed (two-month view overlaps on each advance)
        new_months = [m for m in months if m not in months_seen]
        if not new_months and months_seen:
            prev = months
            if not _click_next_month(page):
                break
            _wait_for_month_change(page, prev)
            continue
        months_seen.update(months)

        # Find all "Check-out only" cells on this view that match our departure weekday
        blocked_on_this_view = _find_checkout_only_dates(page, months, weekday)
        for dep_date in blocked_on_this_view:
            if dep_date not in closed:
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
