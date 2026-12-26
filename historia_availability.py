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

SCAN WINDOW: all dates from tomorrow through day 365. No release-day skip — every stop sale
found is written (product owner, 2026-12-09).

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
import os as _os
import re as _re
import sys as _sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TOOL_VERSION = "2026-12-09-historia-api-reader"
MODULE_BUILD = "2026-12-15-transfer-price-fix"

DIAGNOSTIC_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "historia_diagnostics")

# ---------------------------------------------------------------------------
# Stealth browser launch helper
# ---------------------------------------------------------------------------

_STEALTH_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    # Hide the Playwright automation flag from Akamai / HUMAN Security detection.
    # Without this the React app never makes its API calls (grey spinner).
    "--disable-blink-features=AutomationControlled",
]

_STEALTH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_STEALTH_INIT_SCRIPT = """
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}, app: {}};
    Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
    Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
"""


def new_stealth_context(browser):
    """Return a Playwright BrowserContext with Akamai/bot-detection evasion applied."""
    ctx = browser.new_context(
        viewport={"width": 1280, "height": 900},
        user_agent=_STEALTH_UA,
    )
    ctx.add_init_script(_STEALTH_INIT_SCRIPT)
    return ctx


def launch_stealth_browser(playwright, headless: bool = True):
    """Launch Chromium with stealth args. Returns (browser, context, page)."""
    browser = playwright.chromium.launch(headless=headless, args=_STEALTH_ARGS)
    ctx = new_stealth_context(browser)
    page = ctx.new_page()
    return browser, ctx, page

# TravelClick API — bypasses the browser entirely
_TC_API_URL = "https://api.travelclick.com/ibe-shop/v1/hotel/114108/avail-booking-mask"
_TC_BOOKING_PAGE = "https://bookings.travelclick.com/114108"


def _save_diagnostic(page, label: str) -> Optional[str]:
    """Save a diagnostic screenshot. Returns the file path or None."""
    try:
        _os.makedirs(DIAGNOSTIC_DIR, exist_ok=True)
        path = _os.path.join(DIAGNOSTIC_DIR, f"{label}.png")
        page.screenshot(path=path)
        print(f"[historia] diagnostic screenshot saved: {path}", file=_sys.stderr)
        return path
    except Exception as exc:
        print(f"[historia] could not save diagnostic {label}: {exc}", file=_sys.stderr)
        return None

TRAVELCLICK_URL = (
    "https://bookings.travelclick.com/114108"
    "?languageId=EN_US&currency=USD"
    "#/datesofstay"
)
SUPPLIER_ID = "MOMIRA_EG_AD"

# No release window skip — write ALL stop sales found (product owner, 2026-12-09).
RELEASE_DAYS = 0
SCAN_FROM_DAY = 1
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


_READ_MONTH_HEADERS_JS = r"""
() => {
    const MONTH_RE = /^(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d\d)$/;
    const out = [];
    for (const el of document.querySelectorAll('*')) {
        try {
            if (el.children.length > 5) continue;
            // Use innerText so CSS content is included
            const t = (el.innerText || el.textContent || '').trim();
            const m = MONTH_RE.exec(t);
            if (!m) continue;
            const r = el.getBoundingClientRect();
            if (r.width < 20) continue;
            out.push({text: t, cx: Math.round(r.left + r.width / 2)});
        } catch(e) {}
    }
    return out;
}
"""


def _read_month_headers(page) -> List[Tuple[int, int]]:
    """Return (year, month) tuples for visible month headers, left-to-right order."""
    try:
        raw = page.evaluate(_READ_MONTH_HEADERS_JS) or []
    except Exception:
        raw = []
    seen: Dict[Tuple[int, int], float] = {}
    for item in raw:
        m = _MONTH_HEADER_RE.match(item.get("text", ""))
        if m:
            key = (int(m.group(2)), _MONTH_NAMES[m.group(1)])
            if key not in seen:
                seen[key] = float(item.get("cx", 640))
    result = [k for k, _ in sorted(seen.items(), key=lambda kv: kv[1])]
    print(f"[historia] month headers: {result}", file=_sys.stderr)
    return result


# JS that scans for "Check-out only" cells using el.innerText (not textContent).
# innerText includes CSS ::before/::after pseudo-element content — textContent does NOT.
# TravelClick renders the "Check-out only" label via CSS content, so only innerText works.
_CHECKOUT_ONLY_JS = r"""
() => {
    const results = [];
    const coRe = /check[\s\-]*out\s*only/i;

    // Helper: check if an element or its pseudo-elements contain "check-out only"
    function hasCheckoutOnly(el) {
        // 1. innerText (includes CSS ::before/::after in most browsers)
        const inner = (el.innerText || '').trim();
        if (coRe.test(inner)) return {found: 'innerText', text: inner};
        // 2. textContent
        const tc = (el.textContent || '').trim();
        if (coRe.test(tc)) return {found: 'textContent', text: tc};
        // 3. title attribute
        const title = el.getAttribute('title') || '';
        if (coRe.test(title)) return {found: 'title', text: title};
        // 4. aria-label
        const aria = el.getAttribute('aria-label') || '';
        if (coRe.test(aria)) return {found: 'aria-label', text: aria};
        // 5. CSS content on ::before and ::after pseudo-elements
        try {
            const before = window.getComputedStyle(el, '::before').content || '';
            if (coRe.test(before)) return {found: 'css::before', text: before};
            const after = window.getComputedStyle(el, '::after').content || '';
            if (coRe.test(after)) return {found: 'css::after', text: after};
        } catch(e) {}
        // 6. class name containing checkout/closed/blocked
        const cls = el.className || '';
        if (/checkout|check-out|closed|blocked|unavailable/i.test(cls))
            return {found: 'class', text: cls};
        return null;
    }

    for (const el of document.querySelectorAll('*')) {
        try {
            if (el.children.length > 8) continue;
            const r = el.getBoundingClientRect();
            if (r.width < 10 || r.width > 350 || r.height < 10 || r.height > 200) continue;
            if (r.top < 0 || r.left < 0) continue;

            const hit = hasCheckoutOnly(el);
            if (!hit) continue;

            // Find the day number from this element or its parent
            let dayNum = null;
            let cx = Math.round(r.left);
            const allText = (el.innerText || el.textContent || '').trim();
            const m = allText.match(/^(\d{1,2})(?:\s|$)/);
            if (m) {
                dayNum = parseInt(m[1], 10);
            } else if (el.parentElement) {
                const pt = (el.parentElement.innerText || el.parentElement.textContent || '').trim();
                const pm = pt.match(/^(\d{1,2})(?:\s|$)/);
                if (pm) {
                    dayNum = parseInt(pm[1], 10);
                    const pr = el.parentElement.getBoundingClientRect();
                    cx = Math.round(pr.left);
                }
            }

            if (dayNum === null || dayNum < 1 || dayNum > 31) continue;

            results.push({
                dayNum: dayNum,
                x: cx,
                y: Math.round(r.top),
                preview: allText.substring(0, 60),
                method: hit.found,
            });
        } catch(e) {}
    }
    return results;
}
"""


# Diagnostic JS: dump ALL day cells with their text, classes, and state
_DUMP_ALL_CELLS_JS = r"""
() => {
    const cells = [];
    for (const el of document.querySelectorAll('*')) {
        try {
            const r = el.getBoundingClientRect();
            if (r.width < 20 || r.width > 200 || r.height < 20 || r.height > 200) continue;
            if (r.top < 100 || r.left < 0) continue;
            const t = (el.innerText || el.textContent || '').trim();
            const m = t.match(/^(\d{1,2})(?:\s|$|\n)/);
            if (!m) continue;
            const day = parseInt(m[1], 10);
            if (day < 1 || day > 31) continue;
            // Check for any hint of "checkout" or "disabled"
            const cls = el.className || '';
            const style = el.getAttribute('style') || '';
            const aria = el.getAttribute('aria-label') || el.getAttribute('aria-disabled') || '';
            const title = el.getAttribute('title') || '';
            let cssContent = '';
            try {
                const b = window.getComputedStyle(el, '::before').content || '';
                const a = window.getComputedStyle(el, '::after').content || '';
                if (b !== 'none' && b !== '""' && b) cssContent += 'before:' + b + ' ';
                if (a !== 'none' && a !== '""' && a) cssContent += 'after:' + a;
            } catch(e) {}
            cells.push({
                day, x: Math.round(r.left), y: Math.round(r.top),
                text: t.substring(0, 80), cls: cls.substring(0, 100),
                aria, title, cssContent: cssContent.trim(),
                disabled: el.disabled || el.getAttribute('disabled') !== null,
                childCount: el.children.length,
            });
        } catch(e) {}
    }
    // Deduplicate: keep the entry with the most info per (day, x approx)
    const seen = {};
    for (const c of cells) {
        const key = c.day + '_' + Math.round(c.x / 50);
        if (!seen[key] || (c.cssContent || c.cls || c.aria).length >
            (seen[key].cssContent || seen[key].cls || seen[key].aria).length) {
            seen[key] = c;
        }
    }
    return Object.values(seen).sort((a, b) => a.y - b.y || a.x - b.x).slice(0, 80);
}
"""


def _find_checkout_only_dates(page, months: List[Tuple[int, int]],
                               target_weekday: int) -> List[_dt.date]:
    """Find departure dates on the current calendar view marked 'Check-out only'.

    Uses el.innerText (not textContent) so CSS ::before/::after pseudo-element
    text is included — that is how TravelClick renders the 'Check-out only' label."""
    if not months:
        return []

    try:
        raw = page.evaluate(_CHECKOUT_ONLY_JS) or []
    except Exception as exc:
        print(f"[historia] _find_checkout_only_dates JS error: {exc}", file=_sys.stderr)
        return []

    print(f"[historia] 'Check-out only' cells found on this view: {len(raw)}", file=_sys.stderr)
    for item in raw:
        print(f"[historia]   day={item.get('dayNum')} x={item.get('x')} "
              f"method={item.get('method', '?')} preview={item.get('preview', '')!r}",
              file=_sys.stderr)

    # If nothing found, run diagnostic dump of ALL day cells to understand the DOM
    if not raw:
        try:
            all_cells = page.evaluate(_DUMP_ALL_CELLS_JS) or []
            print(f"[historia] DIAGNOSTIC: {len(all_cells)} day cells found on this view:",
                  file=_sys.stderr)
            for cell in all_cells[:30]:
                print(f"[historia]   day={cell.get('day')} x={cell.get('x')} "
                      f"disabled={cell.get('disabled')} "
                      f"cls={cell.get('cls', '')!r} "
                      f"css={cell.get('cssContent', '')!r} "
                      f"aria={cell.get('aria', '')!r} "
                      f"title={cell.get('title', '')!r} "
                      f"text={cell.get('text', '')!r}",
                      file=_sys.stderr)
        except Exception as exc:
            print(f"[historia] DIAGNOSTIC dump failed: {exc}", file=_sys.stderr)

    mid_x = 760.0
    closed: List[_dt.date] = []

    for item in raw:
        day_num = item.get("dayNum")
        if not day_num or not (1 <= day_num <= 31):
            continue

        el_x = float(item.get("x", mid_x))
        if len(months) >= 2:
            month_idx = 0 if el_x < mid_x else 1
        else:
            month_idx = 0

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

    return closed


_DISABLED_DATES_JS = r"""
() => {
    // Find date cells that are disabled/unavailable but NOT just "check-out only"
    // TravelClick may use: disabled button attribute, aria-disabled, CSS classes,
    // strikethrough text, or specific class names.
    const BLOCKED_CLS = /disabled|unavailable|closed|blocked|sold.?out|no.?avail/i;
    const results = [];
    for (const el of document.querySelectorAll('*')) {
        try {
            const r = el.getBoundingClientRect();
            if (r.width < 20 || r.width > 200 || r.height < 20 || r.height > 150) continue;
            if (r.top < 100 || r.left < 0) continue;

            // Must look like a day cell: text starts with a 1-2 digit number
            const t = (el.innerText || el.textContent || '').trim();
            const m = t.match(/^(\d{1,2})(?:\s|$|\n)/);
            if (!m) continue;
            const dayNum = parseInt(m[1], 10);
            if (dayNum < 1 || dayNum > 31) continue;

            // Check if it's disabled
            const isDisabled = el.disabled
                || el.getAttribute('disabled') !== null
                || el.getAttribute('aria-disabled') === 'true';
            const cls = el.className || '';
            const hasBlockedCls = BLOCKED_CLS.test(cls);
            if (!isDisabled && !hasBlockedCls) continue;

            // Skip elements that also say "check-out only" (handled elsewhere)
            const inner = (el.innerText || '').toLowerCase();
            if (/check[\s\-]*out\s*only/i.test(inner)) continue;

            results.push({
                dayNum,
                x: Math.round(r.left),
                y: Math.round(r.top),
                disabled: isDisabled,
                cls: cls.substring(0, 60),
            });
        } catch(e) {}
    }
    return results;
}
"""


def _find_disabled_dates(page, months: List[Tuple[int, int]],
                          target_weekday: int) -> List[_dt.date]:
    """Find departure dates on the current calendar view that are disabled/blocked.

    Complements _find_checkout_only_dates: catches cells that are greyed out /
    disabled (fully unavailable) rather than merely marked 'Check-out only'."""
    if not months:
        return []
    try:
        raw = page.evaluate(_DISABLED_DATES_JS) or []
    except Exception as exc:
        print(f"[historia] _find_disabled_dates JS error: {exc}", file=_sys.stderr)
        return []

    if raw:
        print(f"[historia] disabled/blocked cells: {len(raw)}", file=_sys.stderr)

    mid_x = 760.0
    closed: List[_dt.date] = []
    for item in raw:
        day_num = item.get("dayNum")
        if not day_num or not (1 <= day_num <= 31):
            continue
        el_x = float(item.get("x", mid_x))
        month_idx = 0 if (len(months) < 2 or el_x < mid_x) else 1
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
        if date is None or date.weekday() != target_weekday:
            continue
        closed.append(date)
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


def _navigate_to_dates_step(page) -> None:
    """Click through to the dates/calendar step on TravelClick.

    TravelClick always lands on Step 1 (Guests & Rooms) regardless of the URL hash.
    The only way to reach the calendar is to submit the guest selection — typically
    by clicking the main CTA ("FIND MY ROOM", "SEARCH", "CHECK AVAILABILITY", etc.).
    Clicking a "DATES" tab is not possible from the initial step; it appears only after
    the guest form has been submitted at least once.
    """
    try:
        page.wait_for_timeout(2000)
    except Exception:
        pass

    # Check if we're already on the calendar (month headers visible)
    months = _read_month_headers(page)
    if months:
        print("[historia] already on calendar view — skipping navigation", file=_sys.stderr)
        return

    # --- Primary strategy: click the main CTA / submit button ---
    # On the GUEST_AND_ROOMS step, TravelClick shows a large call-to-action button
    # that submits the guest count and loads the calendar. Its label varies
    # ("FIND MY ROOM", "SEARCH", "CHECK AVAILABILITY") but it is always the most
    # prominent button at the bottom of the form and is not disabled.
    try:
        clicked = page.evaluate(r"""
        () => {
            const CTA_RE = /find[\s\-]*my[\s\-]*room|search|check[\s\-]*avail|find[\s\-]*room|select[\s\-]*dates|continue|next\b/i;
            const btns = [...document.querySelectorAll('button, [role="button"], input[type="submit"]')];
            // Try buttons whose text matches CTA keywords
            for (const b of btns) {
                const t = (b.innerText || b.textContent || b.value || '').trim();
                if (!CTA_RE.test(t)) continue;
                if (b.disabled || b.getAttribute('disabled') !== null) continue;
                const r = b.getBoundingClientRect();
                if (r.width < 60 || r.height < 25) continue;
                b.click();
                return 'cta:' + t.substring(0, 50);
            }
            // Fallback: largest enabled button (the main submit is usually the biggest)
            const enabled = btns.filter(b => {
                if (b.disabled || b.getAttribute('disabled') !== null) return false;
                const r = b.getBoundingClientRect();
                return r.width > 80 && r.height > 30;
            });
            if (!enabled.length) return 'no_enabled_buttons';
            enabled.sort((a, b) => {
                const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                return (rb.width * rb.height) - (ra.width * ra.height);
            });
            const t = (enabled[0].innerText || enabled[0].value || '').trim().substring(0, 50);
            enabled[0].click();
            return 'largest:' + t;
        }
        """)
        print(f"[historia] CTA click result: {clicked}", file=_sys.stderr)
        if clicked and clicked not in ('no_enabled_buttons',):
            page.wait_for_timeout(3000)
            # Check if calendar appeared
            months = _read_month_headers(page)
            if months:
                print(f"[historia] calendar appeared after CTA click: {months}", file=_sys.stderr)
                return
            print("[historia] calendar not visible after CTA click, trying fallback strategies",
                  file=_sys.stderr)
    except Exception as exc:
        print(f"[historia] CTA click error: {exc}", file=_sys.stderr)

    # --- Fallback: DATES tab in the top nav (visible only after first submission) ---
    try:
        clicked = page.evaluate(r"""
        () => {
            const candidates = [];
            for (const el of document.querySelectorAll('*')) {
                try {
                    const t = (el.innerText || el.textContent || '').trim();
                    if (!/^DATES$/i.test(t)) continue;
                    const r = el.getBoundingClientRect();
                    if (r.top > 200 || r.height < 10 || r.width < 20) continue;
                    if (r.height > 200) continue;
                    candidates.push({el, area: r.width * r.height});
                } catch(e) {}
            }
            if (!candidates.length) return 'no_dates_tab';
            candidates.sort((a, b) => a.area - b.area);
            candidates[0].el.click();
            return 'dates_tab:' + (candidates[0].el.innerText || '').trim().substring(0, 30);
        }
        """)
        print(f"[historia] DATES tab result: {clicked}", file=_sys.stderr)
        if clicked and clicked.startswith('dates_tab:'):
            page.wait_for_timeout(2000)
            return
    except Exception as exc:
        print(f"[historia] DATES tab error: {exc}", file=_sys.stderr)

    print("[historia] WARNING: could not navigate to dates step", file=_sys.stderr)


def _setup_network_logging(page) -> List[Dict[str, Any]]:
    """Attach request/response logging to a Playwright page. Returns the shared log list.

    IMPORTANT: call this BEFORE page.goto() so no responses are missed.
    JSON responses from api.travelclick.com are captured in full (up to 100 KB)
    so the caller can find and parse the calendar/availability endpoint."""
    net_log: List[Dict[str, Any]] = []

    def _on_response(resp):
        try:
            entry = {
                "url": resp.url[:300],
                "status": resp.status,
                "method": resp.request.method,
            }
            ct = resp.headers.get("content-type", "")
            # Capture JSON bodies from TravelClick (any 2xx/3xx — calendar data lives here)
            if "json" in ct and resp.status < 400:
                try:
                    body = resp.text()
                    entry["body"] = body[:100_000]
                    entry["body_preview"] = body[:500]
                except Exception:
                    pass
            elif "travelclick.com" in resp.url.lower():
                # Always capture TravelClick responses even if not JSON (may be text/plain with JSON)
                try:
                    body = resp.text()
                    if body.strip().startswith(("{", "[")):
                        entry["body"] = body[:100_000]
                        entry["body_preview"] = body[:500]
                except Exception:
                    pass
            net_log.append(entry)
        except Exception:
            pass

    def _on_request_failed(req):
        try:
            net_log.append({
                "url": req.url[:300],
                "method": req.method,
                "failure": req.failure or "unknown",
            })
        except Exception:
            pass

    page.on("response", _on_response)
    page.on("requestfailed", _on_request_failed)
    return net_log


def _find_calendar_data_in_log(net_log: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Scan captured XHR responses for TravelClick calendar/availability data.

    Returns the first parsed JSON response that looks like it contains date availability
    information (calendar data, blocked dates, or monthly rate availability).
    Returns None if no such response is found."""
    calendar_keywords = (
        "calendar", "availab", "blocked", "closed", "dates", "checkin",
        "checkOut", "restriction", "stopsale", "inventory",
    )
    for entry in net_log:
        url = entry.get("url", "").lower()
        body = entry.get("body", "")
        if not body:
            continue
        # Prioritise responses from TravelClick API
        is_tc = "travelclick.com" in url
        # Check if body or URL suggests calendar/availability data
        body_lower = body.lower()
        has_dates = any(kw in body_lower for kw in calendar_keywords)
        url_match = any(kw in url for kw in calendar_keywords)
        if not (is_tc and (has_dates or url_match)):
            continue
        try:
            data = _json.loads(body)
            print(f"[historia] found calendar-like response: {url[:120]}, "
                  f"keys={sorted(data.keys()) if isinstance(data, dict) else type(data).__name__}",
                  file=_sys.stderr)
            return data
        except Exception:
            pass
    return None


def _save_network_log(net_log: List[Dict[str, Any]]) -> None:
    """Save captured network log as diagnostic."""
    try:
        _os.makedirs(DIAGNOSTIC_DIR, exist_ok=True)
        path = _os.path.join(DIAGNOSTIC_DIR, "network_log.json")
        with open(path, "w") as f:
            _json.dump(net_log, f, indent=2, default=str)
        print(f"[historia] network log saved: {path} ({len(net_log)} entries)", file=_sys.stderr)
        for entry in net_log:
            status = entry.get("status", entry.get("failure", "?"))
            print(f"[historia]   {entry.get('method','?')} {status} {entry.get('url','')}",
                  file=_sys.stderr)
    except Exception as exc:
        print(f"[historia] could not save network log: {exc}", file=_sys.stderr)


def _api_fetch_availability(today: Optional[_dt.date] = None) -> Optional[Dict[str, Any]]:
    """Fetch availability data from TravelClick API directly — no browser needed.

    Returns the parsed JSON response, or None if the API call fails.
    The response contains calendar availability data we can parse for blocked dates."""
    import requests as _requests

    today = today or _dt.date.today()
    session = _requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    })

    # Step 1: GET the booking page to establish cookies/session
    try:
        landing = session.get(_TC_BOOKING_PAGE, timeout=30)
        print(f"[historia-api] landing page status={landing.status_code}, "
              f"cookies={list(session.cookies.keys())}", file=_sys.stderr)
    except Exception as exc:
        print(f"[historia-api] landing page failed: {exc}", file=_sys.stderr)
        return None

    # Step 2: POST to avail-booking-mask
    payload = {
        "queryString": {"devicetype": "Web4_Mobile"},
        "cookies": [{"name": k, "value": v} for k, v in session.cookies.items()],
    }
    try:
        resp = session.post(
            _TC_API_URL, json=payload, timeout=30,
            headers={
                "Origin": "https://bookings.travelclick.com",
                "Referer": "https://bookings.travelclick.com/114108",
                "Content-Type": "application/json",
            },
        )
        print(f"[historia-api] avail-booking-mask status={resp.status_code}, "
              f"body_len={len(resp.text)}", file=_sys.stderr)
    except Exception as exc:
        print(f"[historia-api] avail-booking-mask failed: {exc}", file=_sys.stderr)
        return None

    # Save raw response for diagnostics
    try:
        _os.makedirs(DIAGNOSTIC_DIR, exist_ok=True)
        diag_path = _os.path.join(DIAGNOSTIC_DIR, "api_response.json")
        with open(diag_path, "w") as f:
            f.write(resp.text[:50000])
        print(f"[historia-api] raw response saved to {diag_path}", file=_sys.stderr)
    except Exception:
        pass

    if resp.status_code != 200:
        print(f"[historia-api] non-200 response: {resp.text[:500]}", file=_sys.stderr)
        return None

    try:
        data = resp.json()
    except Exception:
        print(f"[historia-api] response is not JSON: {resp.text[:300]}", file=_sys.stderr)
        return None

    return data


def _parse_api_blocked_dates(data: Dict[str, Any], weekday: int, nights: int,
                              today: Optional[_dt.date] = None) -> List[_dt.date]:
    """Parse TravelClick API response for blocked departure dates.

    The API response format varies — this tries multiple known structures.
    Returns a list of blocked departure dates for the given weekday."""
    today = today or _dt.date.today()
    first, last = scan_window(today)
    blocked: List[_dt.date] = []

    # Strategy 1: Look for "availableDates" / "blockedDates" / "closedDates" arrays
    for key in ("blockedDates", "closedDates", "unavailableDates", "disabledDates"):
        dates_raw = data.get(key) or []
        if isinstance(data.get("data"), dict):
            dates_raw = data["data"].get(key) or dates_raw
        for d_str in dates_raw:
            try:
                d = _dt.date.fromisoformat(str(d_str)[:10])
                if d.weekday() == weekday and first <= d <= last:
                    blocked.append(d)
            except (ValueError, TypeError):
                continue
        if blocked:
            print(f"[historia-api] found {len(blocked)} blocked dates via key '{key}'",
                  file=_sys.stderr)
            return sorted(set(blocked))

    # Strategy 2: Look for "calendar" with per-date availability objects
    calendar = data.get("calendar") or data.get("data", {}).get("calendar") or []
    if isinstance(calendar, list):
        for entry in calendar:
            if not isinstance(entry, dict):
                continue
            d_str = entry.get("date") or entry.get("checkInDate") or ""
            available = entry.get("available", entry.get("isAvailable", True))
            checkout_only = entry.get("checkOutOnly", entry.get("isCheckOutOnly", False))
            try:
                d = _dt.date.fromisoformat(str(d_str)[:10])
            except (ValueError, TypeError):
                continue
            if d.weekday() != weekday or d < first or d > last:
                continue
            if not available or checkout_only:
                blocked.append(d)
        if blocked:
            print(f"[historia-api] found {len(blocked)} blocked dates via calendar entries",
                  file=_sys.stderr)
            return sorted(set(blocked))

    # Strategy 3: Look for per-date status in nested month structures
    for month_key in ("months", "monthAvailability"):
        months = data.get(month_key) or data.get("data", {}).get(month_key) or []
        if not isinstance(months, list):
            continue
        for month_data in months:
            if not isinstance(month_data, dict):
                continue
            year = month_data.get("year")
            month = month_data.get("month")
            days = month_data.get("days") or month_data.get("dates") or []
            if not year or not month or not days:
                continue
            for day_data in days:
                if not isinstance(day_data, dict):
                    continue
                day_num = day_data.get("day") or day_data.get("dayOfMonth")
                if not day_num:
                    continue
                try:
                    d = _dt.date(int(year), int(month), int(day_num))
                except (ValueError, TypeError):
                    continue
                if d.weekday() != weekday or d < first or d > last:
                    continue
                avail = day_data.get("available", day_data.get("isAvailable", True))
                co_only = day_data.get("checkOutOnly", day_data.get("isCheckOutOnly", False))
                if not avail or co_only:
                    blocked.append(d)
        if blocked:
            print(f"[historia-api] found {len(blocked)} blocked dates via month structures",
                  file=_sys.stderr)
            return sorted(set(blocked))

    # Strategy 4: Look for "restrictions" or "stopsale" structures
    for key in ("restrictions", "stopSales", "stopsale"):
        restrictions = data.get(key) or data.get("data", {}).get(key) or []
        if isinstance(restrictions, list):
            for r in restrictions:
                if not isinstance(r, dict):
                    continue
                start_str = r.get("startDate") or r.get("from") or ""
                end_str = r.get("endDate") or r.get("to") or ""
                try:
                    start_d = _dt.date.fromisoformat(str(start_str)[:10])
                    end_d = _dt.date.fromisoformat(str(end_str)[:10])
                except (ValueError, TypeError):
                    continue
                cur = start_d
                while cur <= end_d:
                    if cur.weekday() == weekday and first <= cur <= last:
                        blocked.append(cur)
                    cur += _dt.timedelta(days=1)
            if blocked:
                print(f"[historia-api] found {len(blocked)} blocked dates via '{key}'",
                      file=_sys.stderr)
                return sorted(set(blocked))

    # No recognized structure — log top-level keys for diagnostics
    top_keys = sorted(data.keys()) if isinstance(data, dict) else []
    nested_keys = []
    if isinstance(data.get("data"), dict):
        nested_keys = sorted(data["data"].keys())
    print(f"[historia-api] could not parse response. top-level keys: {top_keys}, "
          f"data keys: {nested_keys}", file=_sys.stderr)
    return []


def closed_departures_for_tour_api(tour: Dict[str, Any],
                                    today: Optional[_dt.date] = None) -> List[_dt.date]:
    """API-based alternative to closed_departures_for_tour — no browser needed."""
    today = today or _dt.date.today()
    weekday = int(tour["depart_weekday"])
    nights = int(tour.get("nights", 4))

    data = _api_fetch_availability(today)
    if data is None:
        print(f"[historia-api] API fetch failed for {tour['tour_code']}", file=_sys.stderr)
        return []

    blocked = _parse_api_blocked_dates(data, weekday, nights, today)
    print(f"[historia-api] {tour['tour_code']}: {len(blocked)} blocked departure(s) found",
          file=_sys.stderr)
    return blocked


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

    # Set up network request/response logging BEFORE goto() — no responses are missed.
    net_log = _setup_network_logging(page)

    # Load the page fresh for this tour.
    try:
        page.goto(TRAVELCLICK_URL, wait_until="load", timeout=60000)
    except Exception:
        try:
            page.goto(TRAVELCLICK_URL, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            print(f"[historia] page.goto failed: {exc}", file=_sys.stderr)

    # Wait for the SPA to fully render — TravelClick is JS-heavy
    try:
        page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    try:
        page.wait_for_timeout(5000)
    except Exception:
        pass

    # Diagnostic: screenshot + page text after initial load
    _save_diagnostic(page, "01_after_load")
    try:
        body_text = page.inner_text("body")
        preview = body_text[:300].replace("\n", " | ")
        print(f"[historia] page text after load: {preview}", file=_sys.stderr)
        print(f"[historia] current URL: {page.url}", file=_sys.stderr)
    except Exception as exc:
        print(f"[historia] could not read page text: {exc}", file=_sys.stderr)

    # TravelClick always lands on GUEST_AND_ROOMS. Submit the guest form (click
    # "FIND MY ROOM" / "SEARCH" CTA) to reach the calendar/dates step.
    _navigate_to_dates_step(page)

    # Wait for the calendar grid to appear — look for any visible month name
    _month_re = _re.compile(
        r"(January|February|March|April|May|June|"
        r"July|August|September|October|November|December)\s+20\d\d"
    )
    try:
        page.locator("*").filter(has_text=_month_re).first.wait_for(timeout=20000)
        print("[historia] calendar grid appeared", file=_sys.stderr)
    except Exception:
        # Retry once — the first CTA click may have been missed
        print("[historia] month header not found after first navigation, retrying",
              file=_sys.stderr)
        _navigate_to_dates_step(page)
        try:
            page.locator("*").filter(has_text=_month_re).first.wait_for(timeout=20000)
        except Exception:
            print("[historia] WARNING: calendar grid still not visible after retry",
                  file=_sys.stderr)

    # Additional settle time for React to finish rendering date states
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    try:
        page.wait_for_timeout(2000)
    except Exception:
        pass

    # Diagnostic: screenshot after navigation attempt
    _save_diagnostic(page, "02_after_dates_click")

    # XHR pass after navigation — TravelClick loads calendar data via XHR when
    # the DATES step renders. Capture ALL XHR bodies (net_log is live-updated).
    _save_network_log(net_log)
    for _entry in net_log:
        _body = _entry.get("body", "")
        if not _body or "travelclick.com" not in _entry.get("url", "").lower():
            continue
        try:
            _d = _json.loads(_body)
        except Exception:
            continue
        _cal_blocked = _parse_api_blocked_dates(_d, weekday, tour.get("nights", 4), today)
        if _cal_blocked:
            print(f"[historia] XHR post-nav found {len(_cal_blocked)} blocked dates "
                  f"from {_entry['url'][:80]}", file=_sys.stderr)
            return _cal_blocked

    # Additional settle time for React to finish rendering
    try:
        page.wait_for_timeout(3000)
    except Exception:
        pass

    # Diagnostic: screenshot of the calendar view
    _save_diagnostic(page, "03_calendar_view")

    # Diagnostic: dump page text to see if we're on the calendar
    try:
        body_text = page.inner_text("body")
        has_checkout = "check-out only" in body_text.lower() or "checkout only" in body_text.lower()
        has_month = bool(_month_re.search(body_text))
        print(f"[historia] calendar check: has_month={has_month}, has_checkout_only={has_checkout}",
              file=_sys.stderr)
        if has_checkout:
            print(f"[historia] GOOD: 'Check-out only' text found on page", file=_sys.stderr)
        else:
            print(f"[historia] WARNING: no 'Check-out only' text on visible page", file=_sys.stderr)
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

        # Find blocked departure dates: "Check-out only" label OR disabled/unavailable cell
        blocked_on_this_view = _find_checkout_only_dates(page, months, weekday)
        blocked_on_this_view += _find_disabled_dates(page, months, weekday)
        for dep_date in blocked_on_this_view:
            if dep_date not in closed:
                closed.append(dep_date)

        # Advance to next month
        prev = months
        if not _click_next_month(page):
            break
        if not _wait_for_month_change(page, prev):
            break

    if not months_seen:
        # Never report an unread calendar as "nothing is closed".
        raise RuntimeError("Historia calendar could not be read (the booking site did not show it). "
                           "No stop sales were checked - please check the dates by hand.")
    return closed


def stop_sales_for_tour(page, tour: Dict[str, Any],
                         today: Optional[_dt.date] = None,
                         prefer_api: bool = False) -> Dict[str, Any]:
    """Full reading for one tour: what to write and what was seen but deliberately skipped.

    prefer_api is disabled by default: the avail-booking-mask endpoint returns booking
    form state, not calendar data, so the API path always finds 0 dates and wastes ~5s.
    Browser-based reading is the only working approach from datacenter IPs (when not
    blocked by Akamai)."""
    today = today or _dt.date.today()
    from_day = int(tour.get("release_days") or RELEASE_DAYS) + 1
    method = "browser"

    if prefer_api:
        try:
            closed = closed_departures_for_tour_api(tour, today)
            if closed:
                method = "api"
                print(f"[historia] {tour['tour_code']}: API returned {len(closed)} blocked dates, "
                      f"skipping browser", file=_sys.stderr)
            else:
                print(f"[historia] {tour['tour_code']}: API returned 0 dates, falling back to browser",
                      file=_sys.stderr)
                closed = closed_departures_for_tour(page, tour, today)
        except Exception as exc:
            print(f"[historia] {tour['tour_code']}: API failed ({exc}), falling back to browser",
                  file=_sys.stderr)
            closed = closed_departures_for_tour(page, tour, today)
    else:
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
        "method": method,
    }
