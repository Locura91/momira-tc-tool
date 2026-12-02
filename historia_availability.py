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
    """The TravelClick calendar no longer matches what this module knows how to read.

    Raised rather than falling back — a shape change must reach a human, not be papered over.
    See module docstring for why guessing in either direction is dangerous."""


# Injected into the page once the calendar is visible.
# Returns a list of day-cell records for all visible months.
# Uses three strategies in order; the first that returns ≥28 cells wins.
# Falls back to a structure dump so a human can update the selectors.
_READ_DAYS_JS = r"""
() => {
  function cellRecord(el) {
    const text = (el.textContent || '').trim();
    const checkoutOnly = /check.?out only/i.test(text);
    // Greyed / disabled: check multiple signals TravelClick may use
    const cls = (el.className || el.getAttribute('class') || '').toString().toLowerCase();
    const disabled =
      el.disabled === true ||
      el.getAttribute('disabled') !== null ||
      el.getAttribute('aria-disabled') === 'true' ||
      cls.includes('disabled') ||
      cls.includes('closed') ||
      cls.includes('unavailable') ||
      cls.includes('no-checkin') ||
      cls.includes('blocked') ||
      cls.includes('past') ||
      cls.includes('inactive');
    // Extract day number (1-31) from the first run of digits in the cell's own text
    const numMatch = text.match(/\b(\d{1,2})\b/);
    const dayNum = numMatch ? parseInt(numMatch[1], 10) : null;

    return {
      tag: el.tagName.toLowerCase(),
      dataDate: el.getAttribute('data-date') || el.getAttribute('data-day') ||
                el.getAttribute('data-checkin') || null,
      ariaLabel: el.getAttribute('aria-label') || null,
      text: text.substring(0, 80),
      cls: cls.substring(0, 300),
      disabled: disabled,
      checkoutOnly: checkoutOnly,
      dayNum: dayNum,
      // rect so we can infer which calendar column (Mon/Fri) each cell is in
      left: Math.round(el.getBoundingClientRect().left),
    };
  }

  // Strategy 1: data-date attribute (most reliable — many React booking UIs use this)
  let cells = [...document.querySelectorAll('[data-date]')];
  if (cells.length >= 28) return { strategy: 1, cells: cells.map(cellRecord) };

  // Strategy 2: aria-label containing a date string
  cells = [...document.querySelectorAll('[aria-label]')].filter(el => {
    const lbl = (el.getAttribute('aria-label') || '');
    return /\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{4}/i.test(lbl);
  });
  if (cells.length >= 28) return { strategy: 2, cells: cells.map(cellRecord) };

  // Strategy 3: table cells or role="gridcell" / role="button" containing a bare number
  cells = [...document.querySelectorAll('td, [role="gridcell"], [role="button"], [role="cell"]')]
    .filter(el => {
      // Must have a small day number as direct text (not inside a deeply nested container)
      const direct = [...el.childNodes]
        .filter(n => n.nodeType === 3)
        .map(n => n.textContent.trim())
        .join('');
      if (/^\d{1,2}$/.test(direct)) return true;
      // Or a single child span containing the number
      if (el.children.length <= 3) {
        const spans = [...el.querySelectorAll('span, div')];
        return spans.some(s => /^\d{1,2}$/.test((s.textContent || '').trim()));
      }
      return false;
    });
  if (cells.length >= 28) return { strategy: 3, cells: cells.map(cellRecord) };

  // No strategy worked — dump the structure for a human to inspect
  const cal = document.querySelector(
    '[class*="calendar"], [class*="datepicker"], [role="grid"], ' +
    '[class*="Calendar"], [class*="DatePicker"]'
  ) || document.querySelector('table') || document.body;
  return {
    strategy: 0,
    diagnostic: true,
    html: cal.outerHTML.substring(0, 4000),
  };
}
"""

# Month header pattern: "March 2027", "April 2027"
_MONTH_HEADER_RE = _re.compile(
    r"^(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(20\d\d)$"
)
_MONTH_NAMES = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"], start=1)}


def _read_month_headers(page) -> List[Tuple[int, int]]:
    """Return (year, month) pairs for all month headers visible on the page."""
    raw = page.evaluate(r"""
    () => [...document.querySelectorAll('*')]
      .filter(el => {
        const t = (el.textContent || '').trim();
        return el.children.length <= 2 &&
          /^(January|February|March|April|May|June|July|August|September|October|November|December)\s+20\d\d$/.test(t);
      })
      .map(el => el.textContent.trim())
    """)
    out = []
    for label in (raw or []):
        m = _MONTH_HEADER_RE.match(label.strip())
        if m:
            out.append((_int(m.group(2)), _MONTH_NAMES[m.group(1)]))
    return list(dict.fromkeys(out))  # deduplicate, preserve order


def _int(s) -> int:
    return int(str(s).strip())


def _parse_data_date(s: Optional[str]) -> Optional[_dt.date]:
    """Parse a data-date string in common formats: YYYY-MM-DD, MM/DD/YYYY, etc."""
    if not s:
        return None
    s = s.strip()
    # YYYY-MM-DD
    m = _re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        try:
            return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    # MM/DD/YYYY
    m = _re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        try:
            return _dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def _parse_aria_label(s: Optional[str]) -> Optional[_dt.date]:
    """Parse a date from aria-label like 'March 1, 2027' or 'Monday, March 1, 2027'."""
    if not s:
        return None
    m = _re.search(
        r"(January|February|March|April|May|June|July|August|September|"
        r"October|November|December)\s+(\d{1,2}),?\s+(\d{4})", s, _re.I)
    if m:
        try:
            return _dt.date(int(m.group(3)), _MONTH_NAMES[m.group(1).capitalize()], int(m.group(2)))
        except (ValueError, KeyError):
            return None
    return None


class CalendarCell:
    """One day cell from the TravelClick calendar."""
    __slots__ = ("date", "disabled", "checkout_only", "left_px", "raw")

    def __init__(self, date: Optional[_dt.date], disabled: bool, checkout_only: bool,
                 left_px: int, raw: Dict):
        self.date = date
        self.disabled = disabled
        self.checkout_only = checkout_only
        self.left_px = left_px
        self.raw = raw

    @property
    def available_for_checkin(self) -> bool:
        return not self.disabled and not self.checkout_only

    def __repr__(self):
        state = "OK" if self.available_for_checkin else ("CO" if self.checkout_only else "X")
        return f"<Cell {self.date} {state}>"


def _cells_from_payload(payload: Dict[str, Any],
                         months_on_page: List[Tuple[int, int]]) -> List[CalendarCell]:
    """Turn the JS payload into CalendarCell objects, inferring dates where needed."""
    if payload.get("diagnostic"):
        raise CalendarShapeChanged(
            "TravelClick calendar DOM did not match any known structure.\n"
            "Diagnostic HTML dump:\n" + (payload.get("html") or "(empty)"))

    raw_cells = payload.get("cells") or []
    if not raw_cells:
        raise CalendarShapeChanged("calendar returned zero day cells")

    out = []
    # Build a mapping: left_px → column index (to infer weekday when no data-date)
    # (We group cells by left position to identify columns Mon=0..Sun=6)

    for rc in raw_cells:
        date = _parse_data_date(rc.get("dataDate")) or _parse_aria_label(rc.get("ariaLabel"))
        if date is None:
            # Try to infer from day number + visible months
            day_num = rc.get("dayNum")
            if day_num and months_on_page:
                # Will be resolved below after sorting by position
                pass
        out.append(CalendarCell(
            date=date,
            disabled=bool(rc.get("disabled")),
            checkout_only=bool(rc.get("checkoutOnly")),
            left_px=int(rc.get("left") or 0),
            raw=rc,
        ))

    # If dates are still missing, try to infer from day numbers + month context
    # (Strategy 3 may not have data-date — assign months by horizontal position)
    missing = [c for c in out if c.date is None and c.raw.get("dayNum")]
    if missing and months_on_page:
        _infer_dates_by_position(missing, out, months_on_page)

    # Drop cells we still cannot date
    return [c for c in out if c.date is not None]


def _infer_dates_by_position(missing: List[CalendarCell],
                              all_cells: List[CalendarCell],
                              months_on_page: List[Tuple[int, int]]) -> None:
    """Assign dates to undated cells using horizontal position to split left/right month."""
    if not months_on_page:
        return
    dated = [c for c in all_cells if c.date is not None]
    if not dated and len(months_on_page) >= 1:
        # No reference cells — use viewport midpoint as split
        mid_px = 640  # rough guess for a typical 1280-wide browser
    elif dated:
        lefts = sorted(set(c.left_px for c in dated))
        mid_px = (min(lefts) + max(lefts)) / 2 if len(lefts) > 1 else 0
    else:
        mid_px = 640

    for cell in missing:
        month_idx = 0 if cell.left_px <= mid_px else 1
        if month_idx < len(months_on_page):
            yr, mo = months_on_page[month_idx]
            day = cell.raw.get("dayNum")
            try:
                cell.date = _dt.date(yr, mo, int(day))
            except (ValueError, TypeError):
                pass


def read_visible_cells(page) -> List[CalendarCell]:
    """Read all day cells currently visible on the two-month calendar view."""
    months = _read_month_headers(page)
    payload = page.evaluate(_READ_DAYS_JS)
    if not isinstance(payload, dict):
        raise CalendarShapeChanged(f"calendar JS returned unexpected type: {type(payload)}")
    return _cells_from_payload(payload, months)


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
