#!/usr/bin/env python3
"""
run_historia_stop_sales.py — daily Historia Nile Cruise stop-sale check.

Reads the TravelClick booking calendar for Historia Boutique Hotel Nile Cruise
(property 114108), works out which departure dates inside the agreed 30-day release
window are blocked, and merges those into the matching ClosedTour modalities in
Travel Compositor.

RUN IT DRY FIRST. `--dry-run` does the whole read and reports without touching TC.
Writing requires `--apply`, explicitly.

    python run_historia_stop_sales.py                 # read + report, writes nothing
    python run_historia_stop_sales.py --apply         # read + write to Travel Compositor
    python run_historia_stop_sales.py --tour LUX-8    # just one tour
    python run_historia_stop_sales.py --headful       # watch the browser do it

MERGE, NEVER REPLACE — same contract as the Elephant Hills reader. Every write goes
through stop_sales_tool.apply_to_tour_option: it re-reads live stop sales, appends
the new ranges, and PUTs the whole option back. Dates blocked by earlier sources are
never dropped.

NOTHING IS EVER REMOVED HERE. Inventory releases are deliberate human decisions.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

TOOL_VERSION = "2026-12-02-historia-nile-cruise-stop-sale-reader"

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "historia_stop_sales_config.json")


# ======================================================================
# Config
# ======================================================================
def load_config(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        raise SystemExit(
            f"No config at {path}.\n"
            f"Copy historia_stop_sales_config.json.example to historia_stop_sales_config.json "
            f"and fill in the tour details.")
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    tours = cfg.get("tours") or []
    if not tours:
        raise SystemExit(f"{path} has no 'tours' entries.")
    for i, t in enumerate(tours):
        for required in ("tour_code",):
            if not t.get(required):
                raise SystemExit(f"{path}: tours[{i}] is missing '{required}'.")
    return cfg


def _modalities_for(tour_cfg: Dict[str, Any],
                    options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    wanted = tour_cfg.get("modality_codes")
    if not wanted:
        return options
    wanted_set = {str(c).strip() for c in wanted}
    picked = [o for o in options if str(o.get("code") or "").strip() in wanted_set]
    missing = wanted_set - {str(o.get("code") or "").strip() for o in picked}
    if missing:
        print(f"    WARNING: configured modality code(s) {sorted(missing)} not found on "
              f"{tour_cfg['tour_code']} — skipped")
    return picked


# ======================================================================
# The run
# ======================================================================
def check_tour(page, tour_cfg: Dict[str, Any], today: Optional[_dt.date]) -> Dict[str, Any]:
    """Read one tour's TravelClick calendar. No TC contact at all."""
    import historia_availability as ha

    merged_cfg = {**tour_cfg}
    for key, default in [("depart_weekday", None), ("nights", None),
                         ("release_days", ha.RELEASE_DAYS)]:
        if merged_cfg.get(key) is None and default is not None:
            merged_cfg[key] = default

    reading = ha.stop_sales_for_tour(page, merged_cfg, today=today)
    return reading


def apply_tour(client, supplier_id: str, tour_cfg: Dict[str, Any],
               ranges: List[Dict[str, str]], dry_run: bool) -> List[Dict[str, Any]]:
    """Merge one tour's new ranges onto its modalities."""
    import stop_sales_tool as sst

    tour_code = tour_cfg["tour_code"]
    fetched = sst.fetch_closed_tour_options(client, supplier_id, tour_code)
    if "error" in fetched:
        return [{"status": "failed", "code": "(tour)",
                 "detail": f"could not fetch {tour_code}: {fetched['error']}"}]
    options = _modalities_for(tour_cfg, fetched.get("options") or [])
    if not options:
        return [{"status": "failed", "code": "(tour)",
                 "detail": f"{tour_code} has no matching modalities to write to"}]

    results = []
    for option in options:
        if option.get("_fetch_error"):
            results.append({"status": "failed", "code": option.get("code"),
                            "detail": "modality could not be read from TC — merge skipped"})
            continue
        if dry_run:
            live = sst.existing_tour_stop_sales(option)
            import stop_sales_parser as ssp
            preview = ssp.merge_stop_sales(live, ranges)
            results.append({"status": "would-add" if preview["added"] else "unchanged",
                            "code": option.get("code"), "changed": preview["added"]})
        else:
            results.append(sst.apply_to_tour_option(client, supplier_id, tour_code, option, ranges))
    return results


def _fmt(ranges: List[Dict[str, str]]) -> str:
    if not ranges:
        return "none"
    return ", ".join(
        r["start"] if r["start"] == r["end"] else f"{r['start']}..{r['end']}"
        for r in ranges)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Daily Historia Nile Cruise stop-sale check.")
    ap.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    ap.add_argument("--apply", action="store_true",
                    help="actually write to Travel Compositor (default is dry run)")
    ap.add_argument("--tour", action="append", default=None,
                    help="only this tour_code (repeatable)")
    ap.add_argument("--headful", action="store_true", help="show the browser window")
    ap.add_argument("--today", default=None,
                    help="override today's date (YYYY-MM-DD), for testing the window")
    # GitHub Actions split-mode: read on runner, apply on Hetzner via SSH
    ap.add_argument("--save-ranges", metavar="FILE",
                    help="read calendar, save ranges as JSON to FILE, do not apply")
    ap.add_argument("--apply-ranges", metavar="FILE",
                    help="skip browser, load ranges from JSON FILE and apply to TC")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    supplier_id = cfg.get("supplier_id") or "MOMIRA_EG_AD"
    tours = cfg["tours"]
    if args.tour:
        wanted = {t.strip() for t in args.tour}
        tours = [t for t in tours if t["tour_code"] in wanted]
        if not tours:
            raise SystemExit(f"No configured tour matches {sorted(wanted)}.")

    today = _dt.date.fromisoformat(args.today) if args.today else _dt.date.today()
    dry_run = not args.apply

    import historia_availability as ha

    # ------------------------------------------------------------------
    # Mode: --apply-ranges FILE  (Hetzner side: skip browser, apply JSON)
    # ------------------------------------------------------------------
    if args.apply_ranges:
        with open(args.apply_ranges, "r", encoding="utf-8") as fh:
            readings = json.load(fh)
        print(f"Historia Nile Cruise stop-sale applicator  [{TOOL_VERSION}]")
        print(f"  ranges file: {args.apply_ranges}  ({len(readings)} tour(s))")
        print(f"  mode:  {'DRY RUN' if dry_run else 'APPLY — writing to Travel Compositor'}")
        print()
        if not dry_run:
            from api_client import TravelCompositorAPI
            client = TravelCompositorAPI()
        else:
            client = None
        all_ok = True
        for reading in readings:
            tour_code = reading.get("tour_code", "?")
            if "error" in reading:
                print(f"  {tour_code}: SKIPPED (read error from runner: {reading['error']})")
                all_ok = False
                continue
            ranges = reading.get("ranges") or []
            if not ranges:
                print(f"  {tour_code}: no stop sales in window — nothing to write")
                continue
            tour_cfg_match = next((t for t in cfg["tours"] if t["tour_code"] == tour_code), None)
            if tour_cfg_match is None:
                print(f"  {tour_code}: not in config — skipped")
                continue
            results = apply_tour(client, supplier_id, tour_cfg_match, ranges, dry_run)
            for r in results:
                status = r.get("status", "?")
                code = r.get("code", "?")
                if status in ("ok", "would-add"):
                    changed = r.get("changed") or ranges
                    print(f"  {tour_code}/{code}: {status} — {_fmt(changed)}")
                elif status == "unchanged":
                    print(f"  {tour_code}/{code}: already up to date")
                else:
                    detail = r.get("detail") or r.get("error") or "(no detail)"
                    print(f"  {tour_code}/{code}: FAILED — {detail}")
                    all_ok = False
        print()
        if dry_run:
            print("Dry run complete. No changes were written. Pass --apply to write.")
        else:
            print(f"Done. {'All ok.' if all_ok else 'Some tours had errors — see above.'}")
        return 0 if all_ok else 1

    # ------------------------------------------------------------------
    # Normal mode: browser reading
    # ------------------------------------------------------------------
    print(f"Historia Nile Cruise stop-sale check  [{TOOL_VERSION}]")
    print(f"  today: {today}   scan window: day {ha.SCAN_FROM_DAY}..{ha.SCAN_TO_DAY}")
    if args.save_ranges:
        print(f"  mode:  SAVE RANGES → {args.save_ranges}  (no TC write)")
    else:
        print(f"  mode:  {'DRY RUN — nothing will be written' if dry_run else 'APPLY — will write to Travel Compositor'}")
    print()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit(
            f"Could not import Playwright: {type(exc).__name__}: {exc}\n\n"
            f"If it genuinely is not installed:\n"
            f"    pip install playwright\n"
            f"    python -m playwright install chromium\n"
            f"Interpreter: {sys.executable}")

    if dry_run or args.save_ranges:
        client = None
    else:
        from api_client import TravelCompositorAPI
        client = TravelCompositorAPI()

    readings: List[Dict[str, Any]] = []
    with sync_playwright() as pw:
        browser, context, page = ha.launch_stealth_browser(pw, headless=not args.headful)
        try:
            for tour_cfg in tours:
                print(f"  {tour_cfg['tour_code']}  ({tour_cfg.get('name', '')})")
                try:
                    reading = check_tour(page, tour_cfg, today)
                except Exception as exc:
                    import traceback
                    print(f"    ERROR reading calendar: {exc}")
                    traceback.print_exc()
                    readings.append({"tour_code": tour_cfg["tour_code"],
                                     "error": str(exc), "ranges": []})
                    continue

                in_window = reading.get("ranges") or []
                skipped_near = reading.get("skipped_near_term") or []
                print(f"    closed in window : {_fmt(in_window)}")
                if skipped_near:
                    print(f"    skipped (< {reading.get('release_days', ha.RELEASE_DAYS)}d): "
                          f"{_fmt(skipped_near)}")
                readings.append(reading)
        finally:
            try:
                context.close()
            except Exception:
                pass
            browser.close()

    # ------------------------------------------------------------------
    # Mode: --save-ranges FILE  (GitHub runner side: write JSON and exit)
    # ------------------------------------------------------------------
    if args.save_ranges:
        with open(args.save_ranges, "w", encoding="utf-8") as fh:
            json.dump(readings, fh, indent=2, default=str)
        print(f"\nRanges saved to {args.save_ranges}. No TC changes made.")
        return 0

    # Apply / report
    print()
    all_ok = True
    for reading in readings:
        tour_code = reading.get("tour_code", "?")
        if "error" in reading:
            print(f"  {tour_code}: SKIPPED (read error)")
            all_ok = False
            continue
        ranges = reading.get("ranges") or []
        if not ranges:
            print(f"  {tour_code}: no stop sales in window — nothing to write")
            continue

        tour_cfg_match = next((t for t in cfg["tours"] if t["tour_code"] == tour_code), None)
        if tour_cfg_match is None:
            continue

        results = apply_tour(client, supplier_id, tour_cfg_match, ranges, dry_run)
        for r in results:
            status = r.get("status", "?")
            code = r.get("code", "?")
            if status in ("ok", "would-add"):
                changed = r.get("changed") or ranges
                print(f"  {tour_code}/{code}: {status} — {_fmt(changed)}")
            elif status == "unchanged":
                print(f"  {tour_code}/{code}: already up to date")
            else:
                detail = r.get("detail") or r.get("error") or "(no detail)"
                print(f"  {tour_code}/{code}: FAILED — {detail}")
                all_ok = False

    print()
    if dry_run:
        print("Dry run complete. No changes were written. Pass --apply to write.")
    else:
        print(f"Done. {'All ok.' if all_ok else 'Some tours had errors — see above.'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
