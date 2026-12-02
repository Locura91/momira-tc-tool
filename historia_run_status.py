"""
historia_run_status.py — makes the Historia Nile Cruise automatic stop-sale run visible.

Same contract as eh_run_status.py: every run writes a record (to Supabase + a local JSON
file), and the app reads and shows it. A run that goes quiet is surfaced loudly so a human
can act. The status is stored under a different DB namespace so EH and Historia never
overwrite each other's records.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from typing import Any, Dict, List, Optional

TOOL_VERSION = "2026-12-02-historia-nile-cruise-stop-sale-reader"

STATUS_FILENAME = "historia_stop_sales_status.json"

# How long before a silent scheduler counts as a problem.
STALE_AFTER_HOURS = 36

DB_NAMESPACE = "historia_stop_sales"
DB_KEY = "status"


def status_path(directory: Optional[str] = None) -> str:
    base = directory or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, STATUS_FILENAME)


# ======================================================================
# Reading and writing the record
# ======================================================================
def load(directory: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The previous run's record, or None. Never raises."""
    try:
        with open(status_path(directory), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save(tours: Dict[str, Any], mode: str, errors: List[str], warnings: List[str],
         directory: Optional[str] = None, now: Optional[_dt.datetime] = None,
         previous_finished_utc: Optional[str] = None) -> Dict[str, Any]:
    """Record this run. Written even when the run failed."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    record = {
        "tool_version": TOOL_VERSION,
        "finished_utc": now.replace(microsecond=0).isoformat(),
        "previous_finished_utc": previous_finished_utc,
        "mode": mode,
        "ok": not errors,
        "tours": tours,
        "errors": errors,
        "warnings": warnings,
    }
    try:
        with open(status_path(directory), "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, ensure_ascii=False)
    except Exception:
        pass
    _write_status_to_db(record)
    return record


def _write_status_to_db(record: Dict[str, Any]) -> bool:
    try:
        import platform_store
        return platform_store.set(DB_NAMESPACE, DB_KEY, record)
    except Exception:
        return False


def load_from_db() -> Optional[Dict[str, Any]]:
    try:
        import platform_store
        value = platform_store.get(DB_NAMESPACE, DB_KEY)
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def load_for_display(directory: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """DB-first so the deployed app sees the same record wherever the reader ran."""
    record = load_from_db()
    if record is not None:
        return record
    return load(directory)


# ======================================================================
# What the app should say
# ======================================================================
def _parse_iso(value: Any) -> Optional[_dt.datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


def describe(record: Optional[Dict[str, Any]],
             now: Optional[_dt.datetime] = None) -> List[Dict[str, str]]:
    """Banner messages for a human. Pure — no Streamlit, fully testable."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    out: List[Dict[str, str]] = []

    if record is None:
        return []  # reader not set up on this host — say nothing

    finished = _parse_iso(record.get("finished_utc"))
    if finished is not None:
        age_h = (now - finished).total_seconds() / 3600.0
        if age_h > STALE_AFTER_HOURS:
            out.append({"level": "error",
                        "text": (f"**Historia Nile Cruise stop-sale check has not run for "
                                 f"{int(age_h)} hours.** New closures on TravelClick are not "
                                 f"reaching Travel Compositor.")})

    errors = [e for e in (record.get("errors") or []) if e]
    if errors:
        out.append({"level": "error",
                    "text": ("**The last Historia stop-sale check failed:**\n\n"
                             + "\n".join(f"- {e}" for e in errors))})

    warnings = [w for w in (record.get("warnings") or []) if w]
    if warnings:
        out.append({"level": "warning",
                    "text": ("**The last Historia stop-sale check needs attention:**\n\n"
                             + "\n".join(f"- {w}" for w in warnings))})
    return out


def render_banner(st, directory: Optional[str] = None) -> None:
    try:
        for msg in describe(load_for_display(directory)):
            if msg["level"] == "error":
                st.error("🚨 " + msg["text"])
            elif msg["level"] == "warning":
                st.warning("⚠️ " + msg["text"])
            else:
                st.info(msg["text"])
    except Exception:
        pass


def today_lines(record: Optional[Dict[str, Any]],
                now: Optional[_dt.datetime] = None) -> List[Dict[str, str]]:
    """Per-tour summary for the 'last 24 hours' panel. Pure."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if record is None:
        return [{"level": "info",
                 "text": "No run recorded yet — the reader hasn't reported from this host."}]

    finished = _parse_iso(record.get("finished_utc"))
    finished_str = finished.strftime("%Y-%m-%d %H:%M UTC") if finished else "unknown time"
    prev_str = ""
    if record.get("previous_finished_utc"):
        prev = _parse_iso(record["previous_finished_utc"])
        if prev:
            prev_str = f", compared to run at {prev.strftime('%Y-%m-%d %H:%M UTC')}"

    errors = [e for e in (record.get("errors") or []) if e]
    if errors:
        yield_lines = [{"level": "error",
                        "text": f"Run at {finished_str} had errors:\n\n"
                                + "\n".join(f"- {e}" for e in errors)}]
        return yield_lines

    out: List[Dict[str, str]] = [{"level": "info",
                                   "text": f"Last run: **{finished_str}**{prev_str}"}]

    tours = record.get("tours") or {}
    if isinstance(tours, dict):
        for tour_code, info in sorted(tours.items()):
            if not isinstance(info, dict):
                continue
            blocked = info.get("blocked_days", 0)
            changed = info.get("changed") or []
            if changed:
                ranges_str = ", ".join(
                    r["start"] if r["start"] == r["end"] else f"{r['start']}…{r['end']}"
                    for r in changed if isinstance(r, dict)
                )
                out.append({"level": "success",
                            "text": f"**{tour_code}**: {len(changed)} new range(s) added → {ranges_str}"})
            else:
                out.append({"level": "info",
                            "text": f"**{tour_code}**: {blocked} date(s) blocked — no change since last run"})
    return out


def render_today_status(st, directory: Optional[str] = None) -> None:
    try:
        for msg in today_lines(load_for_display(directory)):
            level = msg["level"]
            if level == "error":
                st.error(msg["text"])
            elif level == "warning":
                st.warning(msg["text"])
            elif level == "success":
                st.success(msg["text"])
            else:
                st.markdown("- " + msg["text"])
    except Exception:
        pass
