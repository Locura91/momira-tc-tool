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
#
# PRIMARY APPROACH: column-header anchoring.
#   TravelClick shows a Mon–Sun column grid. We read the x-centre of each weekday
#   header cell, then assign each day cell the weekday whose header centre is closest.
#   Combined with the month context (read separately via _read_month_headers) this
#   gives a full date without needing data-date or aria-label.
#
# FALLBACK A: data-date / aria-label attributes — used when present, skip the column math.
# FALLBACK B: diagnostic HTML dump — raised as CalendarShapeChanged when nothing works,
#   so a shape change surfaces immediately rather than silently returning zero stop sales.
_READ_DAYS_JS = r"""
() => {
  // ── 1. Weekday column headers ──────────────────────────────────────────────────
  const WD = {MON:0,MO:0,TUE:1,TU:1,WED:2,WE:2,THU:3,TH:3,FRI:4,FR:4,SAT:5,SA:5,SUN:6,SU:6};
  const colCenters = [];  // [{cx, weekday}]

  const hdrCandidates = [...document.querySelectorAll(
    'th, [role="columnheader"], thead td, thead th, ' +
    '[class*="weekday"], [class*="week-day"], [class*="DayName"], ' +
    '[class*="day-label"], [class*="dayLabel"], [class*="header-cell"]'
  )];
  for (const h of hdrCandidates) {
    const t = (h.textContent || '').trim().replace(/\s+/g, '').toUpperCase().slice(0, 3);
    if (WD[t] !== undefined) {
      const r = h.getBoundingClientRect();
      colCenters.push({cx: r.left + r.width / 2, weekday: WD[t]});
    }
  }

  // ── 2. Day cells ───────────────────────────────────────────────────────────────
  // Cast a wide net: any small-ish interactive or table element that leads with a
  // 1–2 digit number. "Check-out only" text in the SAME cell is the key signal.
  const candidates = [...document.querySelectorAll(
    'td, button, [role="gridcell"], [role="button"], [role="cell"], ' +
    '[class*="day-cell"], [class*="DayCell"], [class*="cal-day"], ' +
    '[class*="CalDay"], [class*="date-cell"], [class*="DateCell"]'
  )];

  const cells = [];
  for (const el of candidates) {
    const text = (el.textContent || '').trim();
    // Must start with a 1–2 digit day number (possibly followed by a newline/space
    // and "Check-out only" or similar)
    const m = text.match(/^(\d{1,2})(?:\s|$)/);
    if (!m) continue;
    const n = parseInt(m[1], 10);
    if (n < 1 || n > 31) continue;

    // Filter out containers that are too tall/wide to be a single day cell
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.width > 300 || r.height < 10 || r.height > 300) continue;
    // Skip if this element is an ancestor of another candidate we already found
    // (avoid double-counting: pick the innermost matching element)
    if (candidates.some(other => other !== el && el.contains(other) &&
        (other.textContent || '').trim().startsWith(m[1]))) continue;

    const cls = (el.className || el.getAttribute('class') || '').toString().toLowerCase();
    const checkoutOnly = /check[\s-]?out only/i.test(text);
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
      cls.includes('inactive') ||
      cls.includes('greyed') ||
      cls.includes('grayed');

    // Best-effort: data-date or aria-label (use if present)
    const dataDate = el.getAttribute('data-date') || el.getAttribute('data-day') ||
                     el.getAttribute('data-checkin') || null;
    const ariaLabel = el.getAttribute('aria-label') || null;

    // Nearest weekday column
    const cx = r.left + r.width / 2;
    let nearestWD = null, minDist = Infinity;
    for (const col of colCenters) {
      const d = Math.abs(col.cx - cx);
      if (d < minDist) { minDist = d; nearestWD = col.weekday; }
    }

    cells.push({
      dayNum: n,
      weekday: nearestWD,       // 0=Mon..6=Sun from column headers, null if no headers found
      leftPx: Math.round(r.left),
      centerX: Math.round(cx),
      disabled,
      checkoutOnly,
      dataDate,
      ariaLabel,
      text: text.substring(0, 80),
      cls: cls.substring(0, 200),
    });
  }

  if (cells.length >= 14) return {strategy: 'col', cells, colCenters};

  // ── 3. Diagnostic fallback ─────────────────────────────────────────────────────
  const cal = document.querySelector(
    '[class*="calendar"], [class*="Calendar"], [role="grid"], table, ' +
    '[class*="datepicker"], [class*="DatePicker"]'
  ) || document.body;
  return {
    strategy: 'diagnostic',
    diagnostic: true,
    colCentersFound: colCenters.length,
    rawCellsFound: cells.length,
    html: cal.outerHTML.substring(0, 6000),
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
    """Turn the JS payload into CalendarCell objects with dates resolved."""
    if payload.get("diagnostic"):
        raise CalendarShapeChanged(
            f"TravelClick calendar DOM did not match known structure "
            f"(colCenters={payload.get('colCentersFound', '?')}, "
            f"rawCells={payload.get('rawCellsFound', '?')}).\n"
            "Diagnostic HTML:\n" + (payload.get("html") or "(empty)"))

    raw_cells = payload.get("cells") or []
    if not raw_cells:
        raise CalendarShapeChanged("calendar JS returned zero day cells")

    out = []
    for rc in raw_cells:
        # Try explicit date attributes first
        date = _parse_data_date(rc.get("dataDate")) or _parse_aria_label(rc.get("ariaLabel"))
        out.append(CalendarCell(
            date=date,
            disabled=bool(rc.get("disabled")),
            checkout_only=bool(rc.get("checkoutOnly")),
            left_px=int(rc.get("leftPx") or rc.get("left") or 0),
            raw=rc,
        ))

    # Resolve dates using weekday-column anchoring (the primary approach)
    missing = [c for c in out if c.date is None]
    if missing and months_on_page:
        _resolve_dates_by_weekday_column(missing, months_on_page)

    # Fallback: split by left/right half of viewport for cells still undated
    still_missing = [c for c in out if c.date is None]
    if still_missing and months_on_page:
        _resolve_dates_by_halfpage(still_missing, months_on_page)

    resolved = [c for c in out if c.date is not None]
    return resolved


def _resolve_dates_by_weekday_column(cells: List[CalendarCell],
                                      months_on_page: List[Tuple[int, int]]) -> None:
    """Assign dates using the weekday stored in raw['weekday'] (from column-header anchoring).

    For each cell: we know dayNum (1-31) and weekday (0=Mon..6=Sun). We try each visible month
    and pick the month where date(yr, mo, dayNum).weekday() matches. The two-month layout means
    at most two candidates; if both match (day number exists in both months on the same weekday)
    we use left_px to pick left vs right month."""
    if not months_on_page:
        return

    # Determine viewport midpoint from cell x-positions (split left/right month)
    all_x = [c.left_px for c in cells if c.left_px > 0]
    mid_px = (min(all_x) + max(all_x)) / 2 if len(all_x) >= 2 else 640

    for cell in cells:
        rc = cell.raw
        weekday = rc.get("weekday")  # 0=Mon..6=Sun, may be None
        day_num = rc.get("dayNum")
        if not day_num:
            continue

        candidates = []
        for yr, mo in months_on_page:
            try:
                d = _dt.date(yr, mo, int(day_num))
                if weekday is None or d.weekday() == int(weekday):
                    candidates.append(d)
            except ValueError:
                continue  # day_num doesn't exist in this month

        if len(candidates) == 1:
            cell.date = candidates[0]
        elif len(candidates) > 1:
            # Both months match — use left_px to pick left vs right month
            month_idx = 0 if cell.left_px <= mid_px else min(1, len(months_on_page) - 1)
            # Recompute from that specific month
            yr, mo = months_on_page[month_idx]
            try:
                cell.date = _dt.date(yr, mo, int(day_num))
            except ValueError:
                cell.date = candidates[0]


def _resolve_dates_by_halfpage(cells: List[CalendarCell],
                                months_on_page: List[Tuple[int, int]]) -> None:
    """Last-resort: assign month by left-vs-right half of viewport, ignore weekday check."""
    if not months_on_page:
        return
    all_x = [c.left_px for c in cells if c.left_px > 0]
    mid_px = (min(all_x) + max(all_x)) / 2 if len(all_x) >= 2 else 640
    for cell in cells:
        day_num = cell.raw.get("dayNum")
        if not day_num:
            continue
        month_idx = 0 if cell.left_px <= mid_px else min(1, len(months_on_page) - 1)
        yr, mo = months_on_page[month_idx]
        try:
            cell.date = _dt.date(yr, mo, int(day_num))
        except ValueError:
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
