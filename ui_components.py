"""
ui_components.py — the Streamlit building blocks every product-type flow shares.

WHY THIS FILE EXISTS (product-owner request): app.py used to define these directly, and while
they were already single functions called from all five flows (ClosedTour, Ticket, Transfer,
Transport, Hotel), living inside one 10,000-line file made that easy to lose track of. Moving
them here is a pure reorganisation - same functions, same behaviour, same call signatures -
so "where do the shared widgets live" has one obvious answer instead of "somewhere in app.py".

ALSO FIXED WHILE MOVING (real duplication, not just organisation): Transfer, Transport and Hotel
each had their OWN inline cancellation-fee-tiers table - a plain pd.DataFrame with raw "days"/
"fee_percentage" columns, no expander, no caption, no sort-by-days, no clamping of the fee
percentage to 0-100 - instead of calling render_cancellation_policy_editor() below, which
ClosedTour and Ticket already used. That is exactly the failure mode the product owner flagged
("the cancellation policy editor was fixed for ClosedTour but not for Ticket"): a fix made to
the shared editor silently could not reach three of the five flows because they weren't
actually sharing it. All five flows now call the same function.
"""

# Stamped on every delivery. app.py compares this against its own build string and says
# so on screen when they differ - a partial push (one file committed, another not) used to
# surface only as a traceback whose line numbers pointed at unrelated code.
MODULE_BUILD = "2026-12-02-deploy"

import re
import math
import html as _html_module
from datetime import datetime

import streamlit as st
import pandas as pd

from numeric_helpers import _safe_float, _safe_int, round_up_currency
from builder import (
    coerce_price_list_shape, _MAX_OCCUPANCY_PAX as _TICKET_MAX_OCCUPANCY_PAX,
    resolve_ticket_child_price_ratio, sanitize_supplement_name, format_what_to_bring_line,
    adjust_price_list_occupancy,
)
# HOUSE RULE (product owner): "always for Date: DD/MM/YYYY". That is what a human reads and
# types; Travel Compositor only accepts the ISO wire format, so every screen converts at the
# boundary and the payload stays ISO throughout. Both helpers accept both forms - see date_format.py.
from date_format import to_iso_date as _iso, to_display_date as _disp
from web_extractor import get_page_image_bytes
# CONFIRMED (product owner, 2026-08-22): switched from freeimage_client (a free third-party
# public image host, no access control) to r2_client (a private Cloudflare R2 bucket you own) -
# these document images are licensed "for the website only" and a third-party public host is a
# second, independent distribution channel outside your control. Same interface, drop-in swap -
# see r2_client.py's module docstring for the one-time Cloudflare setup this requires.
from r2_client import upload_images_with_errors as upload_images_r2_with_errors
from ai_extractor import friendly_error_message

SUPPLEMENT_COLUMNS = ["Name", "Price (per person)", "Single", "Double", "Triple", "Quadruple",
                      "Per Pax", "Mandatory", "On Request",
                      "Special Travel Start Date", "Special Travel End Date"]


def is_active_supplier(supplier: dict) -> bool:
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-02): "For the select supplier, please only display
    active suppliers. All supplier who are inactive do not show in the dropdown menu." Every
    "Select Supplier" dropdown across the app (Ticket, ClosedTour, Transfer, Transport, Hotel,
    Stop Sale) shares this one check via GET /suppliers' own 'active' field, instead of each of
    the ~10 call sites re-deciding on its own what "inactive" means - the same
    one-implementation-many-callers pattern this file already uses for
    render_cancellation_policy_editor (see this module's own docstring above).

    Travel Compositor's ContractSupplierVO uses the same 'active' boolean every other entity VO
    in this codebase already carries (ClosedTour/Ticket/Transfer/Transport/Hotel all have their
    own 'active: bool' field - see schemas.py). Defaults to True (shown) when the field is
    missing from a supplier record entirely, rather than hiding every supplier the moment an
    account's API response happens to omit it - a wrong default here should fail toward "an
    inactive supplier is still visible" (same behavior as before this fix), never toward "the
    dropdown is empty and nobody can publish anything"."""
    return supplier.get("active") is not False


def momira_active_suppliers(suppliers_cache):
    """The active "Momira_"-prefixed suppliers from a loaded suppliers cache.

    CONSOLIDATION (2026-10-07): the exact same comprehension - keep a supplier only if its
    commercial-or-legal name starts with "momira_" (case-insensitive, stripped) AND it passes
    is_active_supplier - was hand-copied ~10 times (app.py twice, app_helpers._ur_pick_momira_
    supplier, stop_sales_tool, flows/hotel, flows/manual_information, flows/price_refresh twice,
    flows/ticket, flows/transfer_image_bulk). It encodes two confirmed product-owner rules at once
    - the LOCKED "only Momira_ suppliers may be picked" rule and the 2026-09-02 "only active
    suppliers in the dropdown" rule - so every copy had to be edited in lockstep whenever either
    rule changed. Centralised here, next to is_active_supplier, so both rules live in one place.

    This returns the filtered list only; each call site keeps its own widget (its selectbox label,
    key, any prefill default, refresh button, or - for the two background scans - no widget at
    all), so nothing about the UI changes. A None/empty cache yields an empty list.
    """
    return [
        s for s in (suppliers_cache or [])
        if (s.get("commercialName") or s.get("legalName") or "").strip().lower().startswith("momira_")
        and is_active_supplier(s)
    ]


def _safe_cell_str(value):
    """
    Safely converts a single st.data_editor/DataFrame cell value to a plain
    stripped string. CONFIRMED FIX (real production bug): a blank/new row
    added via the data_editor's "+" button holds None for every cell, but
    once that row sits in the SAME DataFrame column as other rows holding
    real strings, pandas silently promotes the blank cell's None to NaN (its
    own missing-value marker) to keep the column's dtype consistent. NaN is
    NOT falsy in Python (`nan or ""` evaluates to `nan`, not ""), so the
    previous guard pattern `str(row.get(col, "") or "")` still let a blank
    row's NaN through as the literal 4-character text "nan" - the exact
    same class of bug as the earlier "None"-string crash, just with pandas'
    own missing-value marker instead of Python's. This treats BOTH None and
    NaN as genuinely empty. Returns "" for either; str(value) unchanged
    otherwise.
    """
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    return str(value)


def render_readonly_source(text, height):
    """
    Read-only display for the raw extracted source text. Uses st.code()
    instead of a disabled st.text_area - disabled form elements can't
    receive real browser focus, so selecting/copying text from one can leak
    keystrokes to Streamlit's global keyboard shortcuts (e.g. "c" = Clear
    Cache), popping up an unwanted dialog while copying. st.code() isn't a
    form control and has its own built-in copy button, so it isn't affected.
    Wrapped in try/except: st.code()'s `height` argument needs a fairly
    recent Streamlit version, and if that (or anything else here) isn't
    supported in this deployment, silently crashing this block would abort
    the ENTIRE page render below it - including Step 6's geolocation UI,
    blocking ticket/tour creation entirely. A working (if imperfect) display
    beats a hard-blocked page.
    """
    try:
        st.code(text, language=None, height=height)
    except Exception:
        st.text_area("Raw content (read-only reference)", text, height=height, disabled=True)


def editable_table(label, df, edit_key, on_save, num_rows="dynamic", column_config=None):
    """
    Shows a table in READ-ONLY display mode by default (clean st.dataframe),
    with a pencil button to switch into an editable st.data_editor.
    on_save(edited_df) is called with the final edited DataFrame BEFORE the
    rerun happens (rerun halts execution immediately, so applying the data
    inside this function - not after it returns - is required for the save
    to actually persist).
    """
    edit_flag_key = f"_editing_table_{edit_key}"
    if edit_flag_key not in st.session_state:
        st.session_state[edit_flag_key] = False

    if not st.session_state[edit_flag_key]:
        tcol, bcol = st.columns([12, 1])
        with tcol:
            st.markdown(f"**{label}**")
            # Format datetime.date objects as DD/MM/YYYY for the read-only view
            from datetime import date as _date_type
            display_df = df.copy()
            for col in display_df.columns:
                if display_df[col].dtype == object:
                    display_df[col] = display_df[col].apply(
                        lambda v: f"{v.day:02d}/{v.month:02d}/{v.year:04d}" if isinstance(v, _date_type) else v
                    )
            st.dataframe(display_df, use_container_width=True, hide_index=True)
        with bcol:
            st.write("")
            if st.button("✏️", key=f"pencil_table_{edit_key}", help=f"Edit {label}"):
                st.session_state[edit_flag_key] = True
                st.rerun()
    else:
        st.markdown(f"**{label}** (editing)")
        edited = st.data_editor(
            df, num_rows=num_rows, use_container_width=True,
            key=f"editor_{edit_key}", column_config=column_config or {}
        )
        if st.button("✅ Save", key=f"save_table_{edit_key}", type="primary"):
            on_save(edited)
            st.session_state[edit_flag_key] = False
            st.rerun()


def voice_input_widget(label: str, key: str) -> str:
    """
    Renders a mic button that captures audio and transcribes it via Claude.
    Returns the transcribed text (or "" if nothing recorded yet).
    The result is stored in session_state under `key + "_voice_text"` and
    can be prepopulated into a downstream st.text_input via its `value` param.
    """
    import base64, anthropic as _anthropic

    result_key = f"{key}_voice_text"

    with st.expander("🎤 Use voice input", expanded=False):
        audio = st.audio_input("Record your message", key=f"{key}_audio")
        if audio is not None:
            audio_bytes = audio.read()
            if audio_bytes:
                with st.spinner("Transcribing…"):
                    try:
                        b64 = base64.standard_b64encode(audio_bytes).decode()
                        _client = _anthropic.Anthropic()
                        resp = _client.messages.create(
                            model="claude-haiku-4-5",
                            max_tokens=512,
                            messages=[{
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "Transcribe this audio exactly as spoken. Output only the transcribed text, nothing else."},
                                    {"type": "document", "source": {"type": "base64", "media_type": audio.type or "audio/wav", "data": b64}},
                                ],
                            }],
                        )
                        st.session_state[result_key] = resp.content[0].text.strip()
                    except Exception as e:
                        st.warning(f"Transcription failed: {e}")

        if st.session_state.get(result_key):
            st.caption(f"Transcribed: *{st.session_state[result_key]}*")
            if st.button("Clear transcription", key=f"{key}_voice_clear"):
                st.session_state[result_key] = ""
                st.rerun()

    return st.session_state.get(result_key, "")


def render_currency_check(currency, currency_options, state_key, widget_key):
    """
    A read-only Currency display shown right next to a Modality's own pricing - confirms
    which currency this Modality's numbers are in, without any way to change it here.

    CONFIRMED PRODUCT-OWNER RULE (2026-09-01, supersedes the 2026-08-19 rule this function
    used to implement): "Once a currency has been set, it can never be changed and all
    Modalities are using the same Currency." This function used to be an editable selectbox
    that wrote back to the SAME session_state key the earlier Currency step reads from
    (`state_key`) and reran the whole screen - full-app audit HIGH finding #1, 2026-09-01:
    changing currency from a later Modality's widget correctly updated the shared `currency`
    variable going forward, but every EARLIER Modality's `price_list` rows had already been
    saved with that OLD currency baked into each price entry (see builder.py's
    `coerce_price_list_shape`, where an already-stored row's own embedded currency wins over
    whatever currency is passed in later) - so the record silently published part-EUR/
    part-USD. Verified real example: changing currency on Modality 2 left Modality 1's
    already-entered prices denominated in the old currency.

    The only correct fix per the confirmed rule is to make currency genuinely immutable once
    set, not just try to propagate a change everywhere - so this is now display-only. See
    also the matching lock on the currency widget itself, at the ClosedTour/Ticket "Step 3"
    config screens in app.py (`currency_in` disabled once `cfg_currency`/`tk_cfg_currency` is
    already set, even after "Change details") - both places had to be closed for the rule to
    actually hold, since "Change details" was the OTHER way to re-set currency after Modality
    data already existed.

    `currency_options`/`widget_key` are still accepted (unused) so existing call sites don't
    need to change their own code.
    """
    st.caption(f"💰 Currency: **{currency}** — locked once set; every Modality of this record shares it.")
    return currency


def render_price_adjustment_control(target_data, edit_key, currency):
    """Bulk re-pricing control shown above a ClosedTour modality's seasonal price table.

    CONFIRMED PRODUCT-OWNER REQUEST (2026-10-07): when updating an existing ClosedTour the human
    needs to re-price a whole modality at once ("make all seasons 20% cheaper") rather than retype
    every occupancy cell in every season row. This renders a small form - by percentage or by a
    fixed amount, cheaper or more expensive - and on Apply rewrites every season's occupancy
    prices in target_data["price_list"] via builder.adjust_price_list_occupancy (occupancy prices
    only; child discounts follow automatically; supplements untouched; round-up house rule), then
    reruns so the table below shows the new numbers.

    Because each modality on screen has its own control keyed off its own edit_key, the human
    "chooses which modality" simply by using the control attached to that modality's table - no
    separate modality picker is needed, and a tour with several modalities gets one control each.
    """
    price_list = target_data.get("price_list") or []
    if not price_list:
        return  # nothing to adjust yet - the control would have no effect until prices exist

    with st.expander("💶 Adjust all season prices at once", expanded=False):
        st.caption(
            "Re-price every season in this modality in one step - e.g. make them all 20% cheaper. "
            "Only the Single/Double/Triple/Quadruple prices change; child prices follow "
            "automatically and supplements are left as they are. You can still fine-tune any row "
            "in the table afterwards."
        )
        c1, c2, c3 = st.columns([1.2, 1, 1])
        with c1:
            how = st.radio("Change by", ["Percentage", "Fixed amount"],
                           key=f"{edit_key}_adj_mode", horizontal=True)
        with c2:
            direction = st.radio("Direction", ["Cheaper (−)", "More expensive (+)"],
                                 key=f"{edit_key}_adj_dir")
        with c3:
            if how == "Percentage":
                amount = st.number_input("Percent", min_value=0.0, max_value=100.0, value=0.0,
                                         step=1.0, key=f"{edit_key}_adj_val")
            else:
                amount = st.number_input(f"Amount ({currency or '?'})", min_value=0.0, value=0.0,
                                         step=1.0, key=f"{edit_key}_adj_val")

        sign = -1 if direction.startswith("Cheaper") else 1
        mode = "percent" if how == "Percentage" else "absolute"
        preview = ("−" if sign < 0 else "+") + (f"{amount:g}%" if mode == "percent"
                                                 else f"{amount:g} {currency or ''}".strip())
        if st.button(f"Apply {preview} to all {len(price_list)} season(s)",
                     key=f"{edit_key}_adj_apply", disabled=amount <= 0):
            target_data["price_list"] = adjust_price_list_occupancy(
                price_list, mode=mode, sign=sign, value=amount, round_up=True)
            # Force the table below to re-seed from the new prices: leave edit mode and drop the
            # data_editor's cached frame so it can't mask the change.
            st.session_state.pop(f"_editing_table_{edit_key}", None)
            st.session_state.pop(f"editor_{edit_key}", None)
            st.success(f"Applied {preview} to every season. Review the updated prices below.")
            st.rerun()


def render_seasonal_price_editor(label, target_data, edit_key, currency):
    """
    Renders an editable seasonal price list table (Name/Start/End/Single/
    Double/Triple/Quadruple) bound to target_data["price_list"], matching
    the exact ClosedTour pricing shape. Reusable for the main modality and
    for any additional modalities being created in the same batch.

    CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): this used to write the DISPLAY list -
    including the fabricated "Example row - edit or delete" placeholder shown when there's
    nothing real yet - straight into `target_data["price_list"]`, unconditionally, on every
    single render, before the operator had touched anything. Any "add at least one price row"
    guard elsewhere that just checked `target_data.get("price_list")` for truthiness saw that
    fake, $0-priced placeholder as a perfectly real row the moment this widget first rendered -
    silently defeating the guard. Confirmed real path: the "Add another Modality" extra-modality
    flow (app.py) never separately validated price rows before publish at all, relying entirely
    on `mod.get("data")` being present - which it always was, complete with a placeholder price
    row nobody had actually entered. A ClosedTour could publish bookable for all of 2027 at
    the currency's 0.00.

    Fix: the placeholder is now ONLY ever shown in the on-screen table (`price_df`, below) so the
    operator always sees something to edit - it is never written back into `target_data`.
    `target_data["price_list"]` is only ever changed by `_save` (wired as editable_table's
    on_save), i.e. only from what the operator actually has on screen at the moment they save -
    exactly the same pattern app.py's own inline copies of this table already use for the base
    modality. Until a real save happens, `target_data["price_list"]` stays exactly what it
    already was (empty, if nothing was ever entered), so a caller checking it for "is there a
    real price row yet" gets a truthful answer.
    """
    real_price_list = coerce_price_list_shape(target_data.get("price_list"), currency)[0] or []
    display_price_list = sorted(
        real_price_list or [{
            "name": "Example row - edit or delete", "startDate": "2027-01-01", "endDate": "2027-12-31",
            "price": {"singlePrice": {"amount": 0, "currency": currency}, "doublePrice": {"amount": 0, "currency": currency}}
        }],
        key=lambda entry: entry.get("startDate", "")   # SORT ON ISO, never the display form: "03/12" would sort before "28/01"
    )

    price_df_rows = []
    for entry in display_price_list:
        price = entry.get("price") if isinstance(entry.get("price"), dict) else {}
        def _amt(key, price=price):
            block = price.get(key)
            if isinstance(block, dict):
                block = block.get("amount")
            try:
                return float(block) if block not in (None, "") else None
            except (TypeError, ValueError):
                return None
        price_df_rows.append({"Name": entry.get("name", ""), "Start Date": _disp(entry.get("startDate", "")),
                              "End Date": _disp(entry.get("endDate", "")), "Single": _amt("singlePrice"),
                              "Double": _amt("doublePrice"), "Triple": _amt("triplePrice"), "Quadruple": _amt("quadruplePrice")})
    price_df = pd.DataFrame(price_df_rows)

    render_price_adjustment_control(target_data, edit_key, currency)

    def _save(edited_df, target_data=target_data, currency=currency):
        def _row_to_entry(row):
            price = {}
            for col, key in [("Single", "singlePrice"), ("Double", "doublePrice"), ("Triple", "triplePrice"), ("Quadruple", "quadruplePrice")]:
                val = row.get(col)
                if val is not None and not pd.isna(val):
                    price[key] = {"amount": float(val), "currency": currency}
            entry = {"startDate": _iso(_safe_cell_str(row.get("Start Date"))), "endDate": _iso(_safe_cell_str(row.get("End Date"))), "price": price}
            name = _safe_cell_str(row.get("Name")).strip()
            if name:
                entry["name"] = name
            return entry
        target_data["price_list"] = sorted(
            [_row_to_entry(r) for _, r in edited_df.iterrows() if _iso(_safe_cell_str(r.get("Start Date"))) and _iso(_safe_cell_str(r.get("End Date")))],
            key=lambda e: e.get("startDate", "")
        )

    editable_table(label, price_df, edit_key, on_save=_save)


def render_stop_sales_editor(data, key_prefix, help_text=None):
    """
    Friendly Start/End Date table for a ClosedTour Modality's stop_sales
    (blocked date ranges - ContractClosedTourOptionVO.stopSales). Replaces a
    raw JSON array text box: a typo there silently produced a JSON error
    that was easy to miss inside a collapsed expander, and it wasn't obvious
    that MULTIPLE separate blocked periods are fully supported (this is a
    list, not a single range - a tour can have several unrelated closures,
    e.g. two different maintenance windows plus a holiday blackout). Mirrors
    the same editable_table pattern already used for price_list/itinerary/
    supplements elsewhere, so adding/removing rows works the same way.
    """
    with st.expander(f"Stop Sales ({len(data.get('stop_sales') or [])} blocked date range(s))"):
        if help_text:
            st.caption(help_text)
        st.caption("Each row blocks bookings for that date range. There's no limit to how many rows you can "
                  "add - use a separate row for each distinct blocked period (e.g. a maintenance closure AND "
                  "a holiday blackout are two rows, not one).")
        stop_rows = [{"Start Date": _disp(s.get("start", "")), "End Date": _disp(s.get("end", ""))} for s in (data.get("stop_sales") or []) if isinstance(s, dict)]
        stop_df = pd.DataFrame(stop_rows) if stop_rows else pd.DataFrame(columns=["Start Date", "End Date"])

        def _save_stop_sales(edited_df, data=data):
            new_stops = []
            for _, row in edited_df.iterrows():
                start = _iso(_safe_cell_str(row.get("Start Date")))
                end = _iso(_safe_cell_str(row.get("End Date")))
                if start and end:
                    new_stops.append({"start": start, "end": end})
            data["stop_sales"] = new_stops

        editable_table("Blocked date ranges", stop_df, f"{key_prefix}_stop_sales", on_save=_save_stop_sales)


def render_ticket_pricing_editor(data, key_prefix, currency, max_passengers):
    """
    CONFIRMED PRODUCT-OWNER REQUEST (2026-08-13): "Can we only add occupancy or per Service for
    the ticket. Always Occupancy first ... and 9 rows and in each row one pax with one price. If
    the price is always same (like Distribution, then it would just 9 times the same price added
    in each row)." Tickets used to offer 3 pricing modes (Distribution/Occupancy/Service) -
    Distribution (a flat per-person Adult/Child/Infant rate) is retired from this editor entirely:
    only Occupancy (always exactly `cap` rows, 1 through this Ticket's own Max Passengers, capped
    at the platform-wide 9) and Service (one flat total) remain, so there's only ever one pricing
    shape a human has to think about. A legacy Distribution-priced modality (from before this
    change, or fetched live from Travel Compositor for editing) is transparently converted here
    into an Occupancy table with its old flat Adult price repeated across every row - exactly what
    the product owner described as "9 times the same price added in each row".

    Mutates `data` in place (same convention as the rest of this file): sets/normalizes
    data["price_type"] and data["occupancy_prices"]/data["base_service_price"]. Call this ONCE per
    modality per render, before reading data["price_type"] elsewhere in the same flow.
    """
    cap = min(_TICKET_MAX_OCCUPANCY_PAX, _safe_int(max_passengers, fallback=_TICKET_MAX_OCCUPANCY_PAX))

    if (data.get("price_type") or "OCCUPANCY") == "DISTRIBUTION":
        flat_price = _safe_float(data.get("base_adult_price", 0))
        child_price = _safe_float(data.get("base_children_price", 0))
        infant_price = _safe_float(data.get("base_infant_price", 0))
        existing_occ = {_safe_int(o.get("occupancy", 1), fallback=1): _safe_float(o.get("amount", 0))
                       for o in (data.get("occupancy_prices") or []) if isinstance(o, dict)}
        data["occupancy_prices"] = [
            {"occupancy": n, "amount": existing_occ.get(n, flat_price)} for n in range(1, cap + 1)
        ]
        data["price_type"] = "OCCUPANCY"
        if child_price != flat_price or infant_price:
            note = (f"Converted from a flat per-person price - Adult was {flat_price}, Child was "
                   f"{child_price}, Infant was {infant_price} {currency}. The Occupancy table now "
                   f"repeats the Adult price on every row; double-check this still matches what "
                   f"the source intended if Child/Infant pricing genuinely differed.")
            existing_notes = (data.get("pricing_notes") or "").strip()
            if note not in existing_notes:
                data["pricing_notes"] = (existing_notes + " " + note).strip() if existing_notes else note

    st.caption("A Ticket Modality holds ONE price setup + ONE validity date range (not a seasonal table). "
              "For holiday/seasonal price differences, use dated Supplements below instead.")

    price_type = st.radio(
        "Pricing Mode", ["OCCUPANCY", "SERVICE"],
        index=["OCCUPANCY", "SERVICE"].index(data.get("price_type") or "OCCUPANCY"),
        format_func=lambda x: {
            "OCCUPANCY": "Occupancy - price varies by group size (infants free, not counted)",
            "SERVICE": "Service - one flat total price regardless of headcount",
        }[x],
        key=f"{key_prefix}_price_type"
    )
    data["price_type"] = price_type

    if price_type == "SERVICE":
        data["base_service_price"] = st.number_input(
            "Total Service Price (flat, regardless of group size)", min_value=0.0,
            value=float(data.get("base_service_price", 0) or 0), key=f"{key_prefix}_service_price"
        )
        return

    # OCCUPANCY - always exactly `cap` rows, 1 through cap, Pax column locked.
    st.caption(f"Always exactly {cap} row(s) - 1 through this Ticket's Max Passengers ({max_passengers}, "
              f"capped at the platform-wide 9-pax limit). Infants are always free and excluded "
              f"automatically. If your source gives one flat price regardless of group size, use the "
              f"quick-fill below to repeat it across every row.")

    # CONFIRMED PRODUCT-OWNER REQUEST (2026-08-13): "when child age is between 2 and 12, we must
    # add a child price column next to adult price in pricing table. If not other stated, the
    # child price = adult price. If Document says child between 2 to 11.99 50% off, the child
    # price = adult price/2." Shown whenever this Ticket allows children at all - reuses the
    # already-extracted base_adult_price/base_children_price (see resolve_ticket_child_price_ratio
    # docstring for why those are reliable even for an Occupancy-priced Ticket) to derive the
    # default ratio, so a document that stated a distinct child rate doesn't need re-typing here.
    children_allowed = not bool(data.get("disallow_children", False))
    child_age_min = _safe_int(data.get("child_age_min", 2), fallback=2)
    child_age_max = _safe_int(data.get("child_age_max", 12), fallback=12)
    child_ratio = resolve_ticket_child_price_ratio(
        data.get("base_adult_price", 0), data.get("base_children_price", 0)
    )

    existing_occ = {_safe_int(o.get("occupancy", 1), fallback=1): _safe_float(o.get("amount", 0))
                   for o in (data.get("occupancy_prices") or []) if isinstance(o, dict)
                   and _safe_int(o.get("occupancy", 1), fallback=1) <= cap}
    existing_child = {_safe_int(o.get("occupancy", 1), fallback=1): o.get("child_amount")
                      for o in (data.get("occupancy_prices") or []) if isinstance(o, dict)
                      and _safe_int(o.get("occupancy", 1), fallback=1) <= cap
                      and o.get("child_amount") not in (None, "")}
    # Detect flat child rate: if all extracted child_amounts are the same value, the document
    # states one flat child price for all occupancies — use it as the default for missing rows
    # instead of ratio-based calculation (which wrongly scales the flat rate down for cheaper
    # adult tiers).
    _child_vals = [_safe_float(v) for v in existing_child.values() if v not in (None, "")]
    _flat_child = _child_vals[0] if _child_vals and len(set(_child_vals)) == 1 else None
    _base_child = _safe_float(data.get("base_children_price", 0))
    data["occupancy_prices"] = []
    for n in range(1, cap + 1):
        amount = existing_occ.get(n, 0)
        row = {"occupancy": n, "amount": amount}
        if children_allowed:
            if n in existing_child:
                row["child_amount"] = _safe_float(existing_child[n])
            elif _flat_child is not None:
                row["child_amount"] = min(_flat_child, amount) if amount > 0 else _flat_child
            elif _base_child > 0 and child_ratio == 1.0:
                row["child_amount"] = min(_base_child, amount) if amount > 0 else _base_child
            else:
                row["child_amount"] = round_up_currency(amount * child_ratio)
        data["occupancy_prices"] = data["occupancy_prices"] + [row]

    with st.expander("💨 Quick-fill: same price for every row"):
        st.caption("Use this when the source gives one flat price regardless of group size - fills all "
                  "rows below with the same amount.")
        qcol1, qcol2 = st.columns([3, 1])
        with qcol1:
            quick_price = st.number_input("Price for all rows", min_value=0.0, value=0.0, key=f"{key_prefix}_occ_quickfill_price")
        with qcol2:
            st.write("")
            if st.button("Apply to all rows", key=f"{key_prefix}_occ_quickfill_apply"):
                def _qf_child(qp):
                    if _flat_child is not None:
                        return min(_flat_child, qp) if qp > 0 else _flat_child
                    if _base_child > 0 and child_ratio == 1.0:
                        return min(_base_child, qp) if qp > 0 else _base_child
                    return round_up_currency(qp * child_ratio)
                data["occupancy_prices"] = [
                    {"occupancy": n, "amount": quick_price,
                     **({"child_amount": _qf_child(quick_price)} if children_allowed else {})}

                    for n in range(1, cap + 1)
                ]
                st.rerun()
        if children_allowed:
            st.caption(f"Child price default: {child_ratio:.0%} of the adult price on each row "
                      f"(age {child_age_min}-{child_age_max}) - edit any row's Child Price directly "
                      f"below to override.")
            if st.button("Reset all Child Price cells to that default", key=f"{key_prefix}_occ_child_reset"):
                def _reset_child(amt):
                    if _flat_child is not None:
                        return min(_flat_child, amt) if amt > 0 else _flat_child
                    if _base_child > 0 and child_ratio == 1.0:
                        return min(_base_child, amt) if amt > 0 else _base_child
                    return round_up_currency(amt * child_ratio)
                data["occupancy_prices"] = [
                    {"occupancy": o["occupancy"], "amount": o["amount"],
                     "child_amount": _reset_child(o["amount"])}
                    for o in data["occupancy_prices"]
                ]
                st.rerun()

    # CONFIRMED PRODUCT-OWNER REQUEST (2026-11-09): occupancy rows must be deletable.
    # When min_pax > 1 (e.g. "minimum 2 pax") or the document says N/A for 1 pax,
    # the human must be able to remove the 1-pax row. Deleted rows are simply not
    # published to TC — no occupancy price means that pax count isn't offered.
    if children_allowed:
        occ_df = pd.DataFrame([
            {"Pax": o["occupancy"], "Price": o["amount"], "Child Price": o.get("child_amount", o["amount"])}
            for o in data["occupancy_prices"]
        ])

        def _save_occupancy(edf, data=data):
            data["occupancy_prices"] = [
                {"occupancy": _safe_int(r.get("Pax"), 1),
                 "amount": _safe_float(r.get("Price")),
                 "child_amount": _safe_float(r.get("Child Price"))}
                for _, r in edf.iterrows()
                if _safe_int(r.get("Pax"), 0) > 0
            ]

        _occ_count = len(data["occupancy_prices"])
        editable_table(
            f"Occupancy Price ({_occ_count} row(s), 1-{cap} pax) - Child Price covers age {child_age_min}-{child_age_max}",
            occ_df, f"{key_prefix}_occupancy",
            on_save=_save_occupancy, num_rows="dynamic",
            column_config={"Pax": st.column_config.NumberColumn(disabled=True)}
        )
    else:
        occ_df = pd.DataFrame([{"Pax": o["occupancy"], "Price": o["amount"]} for o in data["occupancy_prices"]])

        def _save_occupancy(edf, data=data):
            data["occupancy_prices"] = [
                {"occupancy": _safe_int(r.get("Pax"), 1), "amount": _safe_float(r.get("Price"))}
                for _, r in edf.iterrows()
                if _safe_int(r.get("Pax"), 0) > 0
            ]

        _occ_count = len(data["occupancy_prices"])
        editable_table(
            f"Occupancy Price ({_occ_count} row(s), 1-{cap} pax)", occ_df, f"{key_prefix}_occupancy",
            on_save=_save_occupancy, num_rows="dynamic",
            column_config={"Pax": st.column_config.NumberColumn(disabled=True)}
        )


def render_ticket_modality_supplements_editor(data, key_prefix, help_text=None):
    """
    Friendly Name/Start/End/Adult/Child/Infant table for a Ticket Modality's
    modality_supplements (ContractTicketModalityVO.supplements).

    CORRECTED 2026-08-12 (product owner): "Main Ticket information has no
    supplement, Modality of a Ticket has their own supplement." An earlier
    version of this app treated Tickets as having no supplements at all -
    that was too broad.

    CONFIRMED REAL CORRECTION (product owner, 2026-08-24): "extra costs within tickets are
    supplement by dates. No need to distinguish that at the app. All Extra costs are Supplement
    by dates and can also be named all in one like this." Reverses the 2026-08-12/13 split that
    sent a priced CHOICE (a foreign-language guide, a Seat-in-Coach option) to its own separate
    Modality (the old "Extra Costs" section, now retired) while only a genuinely dated change
    came here - Travel Compositor's own Modality screen has exactly ONE box for any of this
    ("Supplements by dates"), so this is now the ONE place for every priced extra on a Modality,
    whatever kind it is.

    CONFIRMED REAL RULE, same message: "Make sure, that supplements can be adjusted by dates
    within the modality time." A row left with no Start/End no longer vanishes silently - it's
    filled in with THIS Modality's own validity window (so an always-on extra like a guide
    surcharge still publishes, just as "on for the Modality's whole life" rather than undated).
    A row whose own dates reach outside that window gets clipped into it, since a supplement
    can't be live when its own Modality isn't - see build_ticket_supplement_vos in builder.py,
    which applies the exact same default-and-clip as a second safety net at build time.

    RETIRED (product owner, 2026-09-15): "When Ticket creation and Supplement says: Needs own
    Modality, we can ignore that information - we want to make the app simple and handy for
    humans in the future." The old own-Modality checkbox (and the 2026-08-25 exclude-from-publish
    behaviour it drove - see git history for that reasoning) is gone: every row entered here is
    now a plain dated supplement, published as-is, no exceptions and nothing excluded.
    """
    modality_start = (data.get("start_date") or "").strip()
    modality_end = (data.get("end_date") or "").strip()
    with st.expander(f"Supplements by dates ({len(data.get('modality_supplements') or [])} priced extra(s))"):
        if help_text:
            st.caption(help_text)
        st.caption("Every price change on THIS Modality goes here (a High Season row, a holiday "
                  "surcharge, a language/vehicle upgrade) - matching Travel Compositor's own "
                  "\"Supplements by dates\" box. Leave Start/End blank to apply a row for this "
                  "Modality's WHOLE validity window (its own Valid From/Until above) - only fill "
                  "them in when the extra genuinely applies for a narrower date range, like a "
                  "single holiday period.")
        supp_rows = [
            {"Name": s.get("name", ""), "Start Date": _disp(s.get("start_date", "")), "End Date": _disp(s.get("end_date", "")),
             "Adult Extra": s.get("adult_price_supplement", 0), "Child Extra": s.get("children_price_supplement", 0),
             "Infant Extra": s.get("infant_price_supplement", 0)}
            for s in (data.get("modality_supplements") or []) if isinstance(s, dict)
        ]
        supp_df = pd.DataFrame(supp_rows) if supp_rows else pd.DataFrame(
            columns=["Name", "Start Date", "End Date", "Adult Extra", "Child Extra", "Infant Extra"])

        def _save_modality_supplements(edited_df, data=data, modality_start=modality_start, modality_end=modality_end):
            new_supplements = []
            for _, row in edited_df.iterrows():
                start = _iso(_safe_cell_str(row.get("Start Date"))) or modality_start
                end = _iso(_safe_cell_str(row.get("End Date"))) or modality_end
                # Clip into the Modality's own window - a supplement can never outlive (or
                # pre-date) the Modality it's attached to.
                if modality_start and start and start < modality_start:
                    start = modality_start
                if modality_end and end and end > modality_end:
                    end = modality_end
                if not start or not end:
                    # Only reachable when the Modality's OWN dates aren't set yet either -
                    # nothing to default to, so this row genuinely can't be saved yet.
                    continue
                new_supplements.append({
                    "name": sanitize_supplement_name(_safe_cell_str(row.get("Name"))),
                    "start_date": start, "end_date": end,
                    "adult_price_supplement": _safe_float(row.get("Adult Extra")),
                    "children_price_supplement": _safe_float(row.get("Child Extra")),
                    "infant_price_supplement": _safe_float(row.get("Infant Extra")),
                })
            data["modality_supplements"] = new_supplements

        editable_table("Supplements by dates", supp_df, f"{key_prefix}_modality_supplements", on_save=_save_modality_supplements)

        # CONFIRMED REAL RULE (product owner, 2026-08-25): "A Peak Season surcharge can never
        # have an End date earlier than today's date." Shown right here, at edit time, as the
        # first safety net - build_ticket_payloads' expired_dated_supplements (builder.py) BLOCKS
        # PUBLISH on the same check as a second, unconditional safety net. A blank End Date
        # defaults to this Modality's own End Date at publish time (see this function's own
        # docstring), so that's the effective date checked here too, rather than flagging every
        # blank row as if it were already past.
        _today_iso = datetime.now().strftime("%Y-%m-%d")
        expired_names = []
        for s in (data.get("modality_supplements") or []):
            if not isinstance(s, dict):
                continue
            effective_end = (s.get("end_date") or "").strip() or modality_end
            if effective_end and effective_end < _today_iso:
                expired_names.append(f"{(s.get('name') or '').strip() or 'Unnamed supplement'} (ends {effective_end})")
        if expired_names:
            st.error(
                f"🚫 These dated supplements already ended, before today: **{', '.join(expired_names)}**. "
                f"A supplement whose End Date is in the past can never apply to a future booking - "
                f"correct the date (e.g. move it to next year's window) or remove the row. Publishing "
                f"will be blocked until this is fixed."
            )


def render_cancellation_policy_editor(data, key_prefix, help_text=None):
    """
    Friendly Days/Fee% table for the tour's/ticket's/transfer's/transport's/
    hotel's cancellation policy (cancellation_policy_tiers - see
    ai_extractor.py's extraction rule and builder.py's
    _cancellation_ranges_from_tiers for how this gets converted into Travel
    Compositor's cancellationRanges field).

    CONFIRMED REAL RULE (human feedback): this used to be silently hardcoded
    to a flat 30-days/100%-refund default for every tour/ticket regardless
    of what the supplier's own contract said - now the AI extracts the
    supplier's own specific policy when the source states one, but a human
    should always review/adjust it here before publishing since this
    directly affects real money.

    Rows are entered the way a supplier's contract normally states them (a
    cancellation FEE % charged from N days before arrival) - the fee-to-
    refund-percentage conversion for Travel Compositor's own API field
    happens later in builder.py, not here, so what's shown here matches
    what's actually in the source document.

    ONE EDITOR FOR ALL FIVE PRODUCT TYPES. Transfer, Transport and Hotel used to each carry
    their own inline copy of this table (raw "days"/"fee_percentage" columns, no expander, no
    sort, no 0-100 clamp on the fee) instead of calling this function - so a fix made here for
    ClosedTour/Ticket silently never reached those three. There is now exactly one
    implementation, used by every flow.
    """
    with st.expander(f"💰 Cancellation Policy ({len(data.get('cancellation_policy_tiers') or [])} tier(s) - leave empty for the default 30 days / no fee)"):
        if help_text:
            st.caption(help_text)
        st.caption("Each row: from this many days before arrival (or more), this cancellation fee % applies. "
                  "Leave the table empty to use the standard default (free cancellation 30+ days before "
                  "arrival, 100% fee after). Add one row per tier from the supplier's contract, e.g. a row "
                  "with Days=91 and Fee=25 means \"91+ days before arrival: 25% cancellation fee\".")
        tier_rows = [
            {"Days before arrival (or more)": t.get("days"), "Cancellation Fee %": t.get("fee_percentage")}
            for t in (data.get("cancellation_policy_tiers") or []) if isinstance(t, dict)
        ]
        tier_df = pd.DataFrame(tier_rows) if tier_rows else pd.DataFrame(columns=["Days before arrival (or more)", "Cancellation Fee %"])

        def _save_cancellation_tiers(edited_df, data=data):
            new_tiers = []
            for _, row in edited_df.iterrows():
                days_val = row.get("Days before arrival (or more)")
                fee_val = row.get("Cancellation Fee %")
                if days_val is None or (isinstance(days_val, float) and pd.isna(days_val)):
                    continue
                new_tiers.append({
                    "days": _safe_int(days_val, fallback=0),
                    "fee_percentage": max(0.0, min(100.0, _safe_float(fee_val, fallback=0.0))),
                })
            new_tiers.sort(key=lambda t: t["days"], reverse=True)
            data["cancellation_policy_tiers"] = new_tiers

        editable_table("Cancellation fee tiers", tier_df, f"{key_prefix}_cancellation_tiers",
                       on_save=_save_cancellation_tiers,
                       column_config={
                           "Days before arrival (or more)": st.column_config.NumberColumn(min_value=0, step=1),
                           "Cancellation Fee %": st.column_config.NumberColumn(min_value=0, max_value=100, step=1),
                       })


def render_optional_time_input(label, data_dict, field_key, widget_key, default_time_str="08:00:00"):
    """
    Easier way to enter a Start/End Time than typing "HH:MM:SS" by hand
    (which the API requires exactly, seconds included) - shows a native
    clock/time picker instead of a free-text field. The field stays
    genuinely OPTIONAL (Travel Compositor accepts blank), so a checkbox
    gates whether a time is set at all - unchecked means "leave blank",
    checked shows the picker and stores its value as "HH:MM:SS".
    """
    current_value = (data_dict.get(field_key) or "").strip()
    has_time = st.checkbox(f"Set a {label.lower()}", value=bool(current_value), key=f"{widget_key}_has")
    if not has_time:
        data_dict[field_key] = ""
        return
    try:
        parsed_default = datetime.strptime(current_value, "%H:%M:%S").time() if current_value else datetime.strptime(default_time_str, "%H:%M:%S").time()
    except ValueError:
        parsed_default = datetime.strptime(default_time_str, "%H:%M:%S").time()
    picked = st.time_input(label, value=parsed_default, key=widget_key, step=900)
    data_dict[field_key] = picked.strftime("%H:%M:%S")


def _clean_time_table_rows(edf, col="Time (HH:MM)"):
    """
    Extracts clean time strings from a data_editor DataFrame column, guarding
    against pandas NaN/None in a blank row. CONFIRMED real bug: str(None) ==
    "None" - a non-empty, truthy string - so a naive `str(val).strip()` on a
    blank row's None/NaN cell used to sail through and get sent to the API as
    a literal time value, crashing java.time.LocalTime deserialization
    server-side ("Text 'None' could not be parsed"). Check for real None/NaN
    FIRST, before ever converting to str().
    """
    times = []
    for _, r in edf.iterrows():
        val = r.get(col)
        if val is None or (isinstance(val, float) and pd.isna(val)):
            continue
        val = str(val).strip()
        if not val or val.lower() in ("none", "nan"):
            continue
        times.append(val)
    return times


def _html_to_plain_for_editing(html):
    """
    Converts the stored HTML (<p>...</p> paragraphs, <strong>/<em> inline
    formatting, <p><br></p> spacer paragraphs between days, <ul><li> bullet
    lists) into plain, human-friendly text for editing - no raw HTML tags
    shown. Bold/italic become **bold**/*italic* markdown-style markers so the
    human can still see and edit that emphasis without ever looking at a tag.

    CONFIRMED REAL BUG (product owner, 2026-09-22, screenshot comparing an original Train Ticket
    description against its duplicate): "It would be great, if the format of the text is the same
    as in the original one. It always shall be regardless if transfer or transport." The original
    had a real <ul><li> bullet list ("AC First Class Seat" / "Sleeper Double Cabin" / "Sleeper
    Single Cabin" each on their own bulleted line); the duplicate's version had lost the bullets
    entirely and read as plain unbulleted lines. Root cause: this function already flattened a
    <ul><li> list into bare plain-text lines with NO marker distinguishing them from ordinary
    paragraph lines - so _plain_to_html_for_saving (see its own docstring) had no way to tell a
    list apart from a paragraph on the way back, and always rebuilt <p><br> paragraphs, never
    <ul><li>. This is not specific to the duplicate flow - it's the SAME generic html_text_area
    widget (ui_components.editable_field) every description field in this app uses, so it lost the
    bullets on ANY save that passed through it. Fixed by marking each list item with a leading
    "- " in the plain text (the same widely-understood plain-text bullet convention), which
    _plain_to_html_for_saving now detects to rebuild the exact same <ul><li> structure.
    """
    if not html:
        return ""
    text = html
    # Spacer paragraphs (used between day blocks) become a blank line.
    text = re.sub(r"<p>\s*<br\s*/?>\s*</p>", "\n", text, flags=re.I)
    text = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", text, flags=re.I | re.S)
    text = re.sub(r"<(em|i)>(.*?)</\1>", r"*\2*", text, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<p>(.*?)</p>", r"\1\n", text, flags=re.I | re.S)
    # <ul>/<ol> bullet lists - each <li> becomes its own "- " prefixed line, with a blank line
    # before/after the whole list so it stays a separate block from surrounding paragraphs (see
    # _plain_to_html_for_saving for how the "- " prefix is used to rebuild the list on save).
    text = re.sub(r"\s*<[uo]l>\s*", "\n\n", text, flags=re.I)
    text = re.sub(r"\s*</[uo]l>\s*", "\n\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>\s*", "- ", text, flags=re.I)
    text = re.sub(r"\s*</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _plain_to_html_for_saving(text):
    """
    Reverses _html_to_plain_for_editing(): plain paragraphs (separated by a
    blank line) become <p>...</p> blocks with <p><br></p> spacers between
    them (matching the original day-by-day template), single newlines within
    a paragraph become <br>, and **bold**/*italic* markers become
    <strong>/<em> tags - all done automatically in the background so the
    human editing the field never has to type or see raw HTML.

    CONFIRMED FIX (product owner, 2026-09-22 - see _html_to_plain_for_editing's own docstring for
    the full bug report): a paragraph block whose every line starts with "- " (the marker
    _html_to_plain_for_editing now gives each bullet-list item) is rebuilt as a real <ul><li>...
    </li></ul> list instead of a <p> paragraph with <br> line breaks - restoring the exact
    original structure instead of silently downgrading a bulleted list into plain lines. A block
    that mixes "- " lines with ordinary text is treated as an ordinary paragraph (safer than
    guessing at a partial list), same as before this fix.
    """
    if not text or not text.strip():
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    html_parts = []
    for i, para in enumerate(paragraphs):
        lines = [ln.strip() for ln in para.split("\n") if ln.strip()]
        is_list = bool(lines) and all(re.match(r"^[-*]\s+\S", ln) for ln in lines)
        if is_list:
            items = []
            for ln in lines:
                item_text = re.sub(r"^[-*]\s+", "", ln)
                item_text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item_text)
                item_text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", item_text)
                items.append(f"<li>{item_text}</li>")
            html_parts.append("<ul>" + "".join(items) + "</ul>")
        else:
            para_html = para.replace("\n", "<br>")
            para_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", para_html)
            para_html = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", para_html)
            html_parts.append(f"<p>{para_html}</p>")
        if i < len(paragraphs) - 1:
            html_parts.append("<p><br></p>")
    return "".join(html_parts)


def _html_list_to_plain_for_editing(html):
    """
    Bullet-list counterpart to _html_to_plain_for_editing() - converts a
    <ul><li>item</li>...</ul> string (the format Included/Excluded are
    stored in, per ai_extractor.py's EXTRACTION_SYSTEM_PROMPT) into plain
    text, one item per line, no visible tags. CONFIRMED REAL BUG: Included/
    Excluded used to be edited with the generic "text_area" widget, which
    just showed the raw stored value - meaning a human clicking the pencil
    to edit it saw literal "<ul><li>Breakfast</li><li>Lunch</li></ul>" code
    instead of a plain list, exactly the "code language" a non-technical
    human shouldn't have to deal with.
    """
    if not html:
        return ""
    text = html
    text = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", text, flags=re.I | re.S)
    text = re.sub(r"<(em|i)>(.*?)</\1>", r"*\2*", text, flags=re.I | re.S)
    items = re.findall(r"<li[^>]*>(.*?)</li>", text, flags=re.I | re.S)
    if items:
        lines = [re.sub(r"<[^>]+>", "", item).strip() for item in items]
        return "\n".join(line for line in lines if line)
    # No <li> tags found (e.g. older plain-text data, or a stray format) -
    # just strip any tags rather than showing them raw, so this is always
    # safe to call regardless of what shape the stored value happens to be.
    return re.sub(r"<[^>]+>", "", text).strip()


def _plain_list_to_html_for_saving(text):
    """
    Reverses _html_list_to_plain_for_editing(): one item per line (blank
    lines ignored) becomes a <ul><li>...</li></ul> bullet list - the EXACT
    format Travel Compositor's Included/Excluded fields require (confirmed
    against a real published tour, see ai_extractor.py's prompt) - so the
    human only ever types/sees plain lines, never HTML, while the correct
    markup still gets saved underneath automatically.
    """
    if not text or not text.strip():
        return ""
    items = [line.strip() for line in text.strip().split("\n") if line.strip()]
    if not items:
        return ""
    li_parts = []
    for item in items:
        item_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item)
        item_html = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", item_html)
        li_parts.append(f"<li>{item_html}</li>")
    return "<ul>" + "".join(li_parts) + "</ul>"


def merge_what_to_bring_into_voucher_remarks(data):
    """CONFIRMED PRODUCT-OWNER REQUEST (2026-08-25): "Those two fields [Voucher Remarks (shown
    to the customer) / What to bring (added to voucher remarks)]... They can be combined in
    one." They already ended up as one combined block at publish time regardless (see
    builder._with_what_to_bring, which appends a "What to bring:" section onto the voucher text
    for every product) - this does that same merge once, up front in the editor, so the human
    edits a single box instead of two that were always going to be concatenated anyway.

    Folds what_to_bring into voucher_remarks using the exact same single-line "What to bring:
    Example 1, Example 2" format builder.format_what_to_bring_line produces (see its docstring
    for the 2026-09-03 product-owner fix), then CLEARS what_to_bring - so builder's own append
    logic (still shared by the other four products, which keep their two separate fields) finds
    nothing left to add and doesn't double it up. Safe to call on every rerun: once merged,
    what_to_bring is empty, so there's nothing left to fold in on subsequent calls."""
    block = format_what_to_bring_line(data.get("what_to_bring"))
    if not block:
        return
    voucher = (data.get("voucher_remarks") or "").strip()
    data["voucher_remarks"] = f"{voucher}\n\n{block}".strip() if voucher else block
    data["what_to_bring"] = ""


def _plain_marked_to_display_html(escaped_text):
    """Renders the **bold**/*italic*/"- " plain-text markers that _html_to_plain_for_editing()/
    _html_list_to_plain_for_editing() produce as real <strong>/<em>/<ul><li> markup for the
    READ-ONLY preview, instead of showing the literal marker characters.

    CONFIRMED REAL BUG (product-owner screenshot, 2026-09-24, ClosedTour creation review screen):
    a Description showed "**Day 1: Cairo to Fayoum Oasis...**" with the asterisks visible right on
    the page instead of bold text, and a Hotels field showed raw "<p><strong>Planned hotels for
    this tour...</strong></p><ul><li>..." HTML tags outright. Two separate root causes, both in
    this same read-only preview path:

    1. The read-only branch below converts stored HTML to plain text with **bold**/*italic*/"- "
       markers (via _html_to_plain_for_editing/_html_list_to_plain_for_editing - correct, and
       needed so the EDIT text_area under the pencil button never shows raw HTML either), then
       escapes it and drops it straight into a raw `<div>...</div>` string. Markdown-style markers
       inside an already-open HTML block are not turned back into <strong>/<em>/<ul><li> by
       anything downstream - st.markdown does not re-parse markdown syntax found inside literal
       HTML you handed it via unsafe_allow_html, so "**word**" just sits there as four asterisk-ish
       characters around a word instead of becoming bold. THIS function is the missing step: it
       turns those markers back into real tags for display, mirroring what _plain_to_html_for_saving
       already does when the human saves an edit - the read-only preview just never did the same
       conversion.
    2. Separately, the Hotels field itself was wired up with widget="text_area" (the generic,
       no-conversion widget) instead of "html_text_area" - see the two call sites this fix also
       corrects - so it was never routed through _html_to_plain_for_editing at all and showed its
       stored raw HTML completely unconverted, edit mode included. Fixed there, not here.

    `escaped_text` MUST already be html.escape()'d (so any literal "<"/">"/"&" that was actually
    part of the supplier's document or a human's typed note is already neutralized) - this
    function only ever ADDS its own <strong>/<em>/<ul><li>/<p>/<br> tags on top of that escaped
    text, so nothing from the original content can smuggle in real markup this way. A no-op on
    text with no markers - safe to call unconditionally.
    """
    if not escaped_text:
        return ""

    def _bold_italic(s):
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s, flags=re.S)
        s = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", s)
        return s

    out_parts = []
    for para in re.split(r"\n\s*\n", escaped_text.strip()):
        lines = [ln for ln in para.split("\n") if ln.strip()]
        is_list = bool(lines) and all(re.match(r"^[-*]\s+\S", ln) for ln in lines)
        if is_list:
            item_bodies = [_bold_italic(re.sub(r"^[-*]\s+", "", ln)) for ln in lines]
            items = "".join(f"<li>{body}</li>" for body in item_bodies)
            out_parts.append(f"<ul>{items}</ul>")
        else:
            para_body = _bold_italic(para.replace(chr(10), "<br>"))
            out_parts.append(f"<p>{para_body}</p>")
    return "".join(out_parts)


def editable_field(label, data_dict, field_key, widget="text_input", height=None, default_value="", key_suffix="",
                   min_value=1):
    """
    Renders a field in READ-ONLY display mode by default, with a small
    pencil button to switch it into an editable widget. Saving switches
    back to display mode. Mutates data_dict[field_key] directly on save.

    `key_suffix` MUST be a unique identifier (e.g. f"_{idx}") whenever this
    is used inside a queue/batch review loop (multiple different items
    reusing the same field_key, like "city" or "tour_name", across several
    tickets/tours one at a time). CONFIRMED REAL BUG: Streamlit widgets with
    a fixed `key` ignore the `value=` argument on every render after the
    first and just keep showing whatever was last typed under that key - so
    without a per-item suffix, opening the editor for ticket #2's City after
    having edited ticket #1's City showed ticket #1's stale typed text
    instead of ticket #2's actual city, making it look like the field
    couldn't be changed at all. Single-item flows (one tour/ticket at a
    time, no loop) can safely omit this.
    """
    edit_flag_key = f"_editing_{field_key}{key_suffix}"
    if edit_flag_key not in st.session_state:
        st.session_state[edit_flag_key] = False

    current_value = data_dict.get(field_key, default_value)
    if current_value in (None, ""):
        current_value = default_value

    # HOUSE RULE (product owner): dates read DD/MM/YYYY on screen. Detected from the field name
    # rather than passed in at each of the ~30 call sites, so a date field added later inherits
    # the format instead of quietly reverting to ISO. The STORED value stays ISO throughout -
    # only what is shown, and what is typed back, is converted.
    _is_date_field = field_key.endswith("_date") or field_key.endswith("_dates")
    if _is_date_field:
        current_value = _disp(current_value)

    if not st.session_state[edit_flag_key]:
        vcol, bcol = st.columns([12, 1])
        with vcol:
            st.markdown(f"**{label}**")
            if current_value:
                # CONFIRMED BUG (was unescaped): current_value is supplier-controlled extracted
                # text, interpolated directly into raw HTML with unsafe_allow_html=True. A pickup
                # note or any field containing "<...>" was silently swallowed as markup instead of
                # shown - and it's a real injection surface for supplier-controlled text. Escaped
                # here so the value always displays as literal text, never as markup.
                #
                # CONFIRMED BUG (product owner screenshot, 2026-09-03): for the two widgets whose
                # STORED value is deliberately real HTML (html_text_area's <p>/<strong> description
                # markup, html_list_area's <ul><li> bullets - see
                # closedtour-description-html-stripped-2026-08-26.md for why that HTML must stay
                # in the data sent to the API), escaping the raw markup made the read-only preview
                # show literal "<p>", "</p>" etc. right on the review screen. The edit widget
                # already converts this same value to human-friendly plain text before showing it
                # (_html_to_plain_for_editing / _html_list_to_plain_for_editing) - the read-only
                # preview above it just wasn't using the same conversion. Reuse it here so the
                # human never sees raw markup in either mode; the escape() call above still runs
                # afterward as the same safety net for genuinely plain fields and for anything the
                # plain-text conversion doesn't strip.
                _display_value = current_value
                if widget in ("html_text_area", "html_list_area"):
                    _display_value = (_html_to_plain_for_editing(current_value) if widget == "html_text_area"
                                      else _html_list_to_plain_for_editing(current_value))
                    # Render the **bold**/*italic*/"- " plain-text markers back into real
                    # <strong>/<em>/<ul><li> markup (see _plain_marked_to_display_html's own
                    # docstring for the bug this fixes) - escape() runs FIRST so nothing from the
                    # original supplier/human text can inject markup, only the markers we know we
                    # produced ourselves above.
                    _body = _plain_marked_to_display_html(_html_module.escape(str(_display_value)))
                    st.markdown(
                        f"<div style='background:#f6f6f6; padding:8px; "
                        f"border-radius:4px;'>{_body}</div>",
                        unsafe_allow_html=True
                    )
                else:
                    st.markdown(
                        f"<div style='white-space: pre-wrap; background:#f6f6f6; padding:8px; "
                        f"border-radius:4px;'>{_html_module.escape(str(_display_value))}</div>",
                        unsafe_allow_html=True
                    )
            else:
                st.caption("(empty)")
        with bcol:
            st.write("")
            if st.button("✏️", key=f"pencil_{field_key}{key_suffix}", help=f"Edit {label}"):
                st.session_state[edit_flag_key] = True
                st.rerun()
    else:
        widget_key = f"_widgetval_{field_key}{key_suffix}"
        if widget == "html_text_area":
            # Show/edit as plain human-friendly text - the underlying HTML
            # (<p>, <strong>, etc.) is converted automatically in the
            # background on the way in and out, so the human never sees or
            # types raw markup.
            st.caption("Formatting (bold, paragraphs, bullet points) is handled automatically - just "
                      "write plain text. Use **word** for bold if you want to keep a day title bold, "
                      "a blank line between paragraphs/days, and a bullet list as a blank line before "
                      "and after it with each item on its own line starting with \"- \".")
            new_plain_value = st.text_area(label, value=_html_to_plain_for_editing(current_value),
                                           height=height or 120, key=widget_key)
        elif widget == "html_list_area":
            # Bullet-list counterpart to html_text_area, for fields stored as
            # <ul><li>...</li></ul> (Included/Excluded) - one plain line per
            # bullet, no HTML ever shown to the human.
            st.caption("One item per line - each line becomes its own bullet point automatically. "
                      "Use **word** for bold if needed.")
            new_plain_value = st.text_area(label, value=_html_list_to_plain_for_editing(current_value),
                                           height=height or 120, key=widget_key)
        elif widget == "text_area":
            new_value = st.text_area(label, value=current_value, height=height or 120, key=widget_key)
        elif widget == "number_input":
            # min_value defaults to 1, unchanged for callers like "Nights" (a tour can never
            # legitimately be 0 nights). CONFIRMED FIX (product owner, 2026-08-19): "if no
            # Duration time is mentioned in the Ticket section, please leave it blank, do not
            # just enter 1" - a caller can now pass min_value=0 (see the Duration call sites)
            # so an unset/0 duration shows honestly as 0 instead of this widget silently
            # substituting a fabricated 1 the instant a human opens the editor. The old
            # `int(current_value or 1)` treated a genuine 0 exactly like a missing value.
            new_value = st.number_input(
                label, min_value=min_value,
                value=int(current_value) if current_value else min_value,
                key=widget_key)
        else:
            new_value = st.text_input(label, value=current_value, key=widget_key)
        if st.button("✅ Save", key=f"save_{field_key}{key_suffix}", type="primary"):
            if widget == "html_text_area":
                data_dict[field_key] = _plain_to_html_for_saving(new_plain_value)
            elif widget == "html_list_area":
                data_dict[field_key] = _plain_list_to_html_for_saving(new_plain_value)
            elif _is_date_field:
                # Typed as DD/MM/YYYY, stored as ISO. to_iso_date also accepts an ISO value,
                # so pasting one straight in still works.
                data_dict[field_key] = _iso(new_value)
            else:
                data_dict[field_key] = new_value
            st.session_state[edit_flag_key] = False
            st.rerun()

    return data_dict.get(field_key, default_value)


def render_closable_image_section(condition, header, closed_key, picker_call):
    """
    Wraps ONE image-picker section (stock photo search, "found in your
    document/page", etc) so that once the human clicks "Add selected"
    inside it, the section visibly collapses into a plain confirmation line
    instead of staying open - which used to leave it ambiguous whether the
    click actually worked. Streamlit's native st.expander(expanded=...) only
    sets the widget's INITIAL open/closed state; once a human has manually
    toggled it open in the browser, the script can't reliably force it shut
    again on a later rerun. This sidesteps that entirely by managing its own
    open/closed flag in session_state and simply not re-rendering the
    interactive picker once something's been added.
    `picker_call` is a zero-arg callable that renders the picker AND applies
    any newly-selected URLs to the caller's data dict itself, returning how
    many it just added (0/None if nothing new this run).
    """
    if not condition:
        return
    if st.session_state.get(closed_key):
        added_n = st.session_state.get(f"{closed_key}_count", 0)
        col_a, col_b = st.columns([5, 1])
        with col_a:
            st.success(f"✅ {header} — {added_n} image(s) added.")
        with col_b:
            if st.button("➕ Add more", key=f"{closed_key}_reopen"):
                st.session_state[closed_key] = False
                st.rerun()
        return
    with st.expander(header, expanded=True):
        added = picker_call()
    if added:
        st.session_state[closed_key] = True
        st.session_state[f"{closed_key}_count"] = st.session_state.get(f"{closed_key}_count", 0) + added
        st.rerun()


def _add_page_images_to_doc_pool(url, doc_raw_images, doc_image_urls):
    """
    Downloads any images found on `url` server-side and folds them into the
    SAME doc_raw_images/doc_image_urls pool already used for document-
    embedded images, instead of handing the browser a raw hotlink back to
    the source site.

    CONFIRMED REAL BUG (reported: images "from document and/or URL" showing
    broken in the picker): URL-scraped images used to be kept in their own
    separate list (fed straight from get_page_images()'s raw URLs into
    render_url_image_picker, which renders each via a plain <img src=...>
    that the USER'S BROWSER has to fetch directly from the ORIGINAL source
    site). Two real things break that: (1) mixed content blocking - this
    app is served over HTTPS, and browsers silently drop an http:// image
    if its auto-upgraded https:// version fails, which it does for a site
    with no valid HTTPS setup (confirmed against a real supplier site with
    a certificate hostname mismatch); (2) hotlink protection some sites
    apply against other domains. Routing through get_page_image_bytes()
    (downloads server-side, exactly like document images already do) and
    merging into the same doc_raw_images/doc_image_urls lists fixes this
    for both sources at once, and means the picker only ever needs ONE
    reliable pipeline instead of two - one solid, one fragile.

    Mutates doc_raw_images/doc_image_urls IN PLACE (extends both): every
    downloaded image goes into doc_raw_images (renders via raw bytes -
    st.image() never has the browser fetch anything, so this always works
    regardless of the source site's own HTTPS/hotlink situation) AND gets
    an upload attempt to R2 (your private bucket) so it can also show up pre-hosted,
    one click away, instead of needing a manual "Upload & Add" - matching
    the exact fallback pattern document images already use.

    Returns a list of human-readable "what went wrong" strings covering THREE distinct failure
    points, all previously silent - empty only when nothing went wrong (which includes the page
    genuinely having no images at all; that's not a failure). CONFIRMED FIX (2026-08-30, reported:
    "images found in your document/page... not working at all" - every one of 12 candidates
    unusable, with no error shown anywhere): a failed R2 upload used to be swallowed inside a bare
    `except Exception: pass` (upload_images_r2, the silent-skip variant) - most commonly the
    bucket's PUBLIC ACCESS setting never having been enabled in Cloudflare (a separate manual step
    from the write credentials this app authenticates with - see r2_client.py's own setup docs,
    step 3). Switched to upload_images_r2_with_errors so a real failure reason reaches the screen.

    FURTHER CONFIRMED FIX (2026-08-31, reported: "the App never even shows me available images,
    even though the document and/or the URL has some images included" - no images section
    appeared AT ALL, not even a '0 found' message): two more failure points, ONE STEP EARLIER than
    the R2 upload, were STILL silent even after the fix above - the page fetch itself failing
    (blocked, timed out, bad SSL, 403/404) used to hit a bare `except Exception: page_images_bytes
    = []`, and a page whose candidate <img> tags all failed to download (site-wide hotlink/bot
    protection - see get_page_image_bytes's own docstring) produced the exact same empty result as
    a page that genuinely has zero images. Both now reach `errors` too, via the same mechanism.

    Callers should show `errors` in a warning when non-empty (see app.py's
    _warn_page_image_upload_errors)."""
    if not url:
        return []
    fetch_errors = []
    try:
        page_images_bytes = get_page_image_bytes(url, errors=fetch_errors)
    except Exception as e:
        return [f"Couldn't fetch the page to look for images ({url}) - {e}"]
    if not page_images_bytes:
        return fetch_errors
    doc_raw_images.extend(page_images_bytes)
    try:
        new_urls, upload_errors = upload_images_r2_with_errors(
            [(img_bytes, fname.rsplit(".", 1)[-1] if "." in fname else "jpg") for fname, img_bytes in page_images_bytes]
        )
        doc_image_urls.extend(new_urls)
    except Exception as e:
        upload_errors = [f"R2 upload failed entirely: {e}"]
    return fetch_errors + upload_errors


def render_url_image_picker(image_urls, state_prefix):
    """
    Shows a thumbnail grid + checkboxes for images that are ALREADY hosted
    URLs (e.g. scraped from a web page) - same picker pattern as the stock
    photo search, just without a search step since the URLs are already known.
    Returns the list of newly selected URLs if 'Add selected' was clicked
    this run, otherwise None.
    """
    if not image_urls:
        return None
    st.caption("Select images to add, then click 'Add selected':")
    cols = st.columns(3)
    selected_urls = []
    for i, url in enumerate(image_urls):
        photo_key = abs(hash(url))  # content-based, never collides across different sets of results
        with cols[i % 3]:
            st.image(url)
            if st.checkbox("Use this image", value=False, key=f"{state_prefix}_pick_{photo_key}"):
                selected_urls.append(url)
    if st.button("➕ Add selected to Image URLs", key=f"{state_prefix}_add_btn") and selected_urls:
        return selected_urls
    return None


def render_auto_added_image_review(image_urls, state_prefix):
    """
    Shows the images that were auto-added to image_urls (2026-09-23's fix - every hosted
    candidate URL folds straight into image_urls automatically, no manual pick-in step needed).

    CONFIRMED PRODUCT-OWNER FOLLOW-UP (2026-09-25, verbatim: "3 image(s) found in your
    document/page were added automatically. --> human must verify the images as many images are
    not good or just logos and therefore is human interaction needed"): auto-added is not the
    same as auto-CORRECT - a supplier document/page often mixes real product photos with junk
    (the supplier's own logo, a decorative icon, an unrelated banner), and until now that junk
    silently rode along to the live listing with nothing on screen to catch it - the "images
    found" section was just a plain confirmation caption with no thumbnails at all, so a human
    had no way to actually SEE what got added without decoding raw URLs from the image-URLs text
    box by hand.

    This renders each auto-added image as a thumbnail with a checkbox PRE-CHECKED (value=True) -
    keeping every image needs NO click at all, preserving the 2026-09-23 fix (the whole point of
    that fix was removing the "must manually opt every image in" friction) - so the only action
    a human ever takes here is UNCHECKING a bad one. There is deliberately no "Add selected"
    button, unlike render_url_image_picker above: these images are already in image_urls by the
    time this renders, so there's nothing to "add" - the return value is simply this render's
    live selection, for the caller to diff against the full candidate list and drop whatever got
    unchecked.

    Returns the list of currently-checked URLs (always a list, never None - every one of them
    starts checked, so calling this with no image_urls given just returns []).
    """
    if not image_urls:
        return []
    st.caption(f"🖼️ {len(image_urls)} image(s) found in your document/page were added "
              f"automatically - **please verify them**: uncheck anything that isn't a real "
              f"product photo (a logo, an icon, an unrelated banner, low quality) before "
              f"continuing.")
    cols = st.columns(3)
    selected = []
    for i, url in enumerate(image_urls):
        photo_key = abs(hash(url))  # content-based, never collides across different sets of results
        with cols[i % 3]:
            st.image(url)
            if st.checkbox("Keep this image", value=True, key=f"{state_prefix}_keep_{photo_key}"):
                selected.append(url)
    return selected


def render_doc_image_picker(doc_raw_images, state_prefix):
    """
    Shows a thumbnail grid for images extracted from an uploaded document
    (raw bytes, not yet hosted anywhere). Each has its own 'Upload & Add'
    button (uploads via R2, then adds the resulting URL) plus a
    download button as a guaranteed fallback if upload isn't set up/fails.
    Returns a newly-added URL if an upload just succeeded this run, else None.
    """
    if not doc_raw_images:
        return None
    st.caption("Images found in your document(s). Upload one to host it and add the URL automatically, "
              "or download it to host manually elsewhere.")
    cols = st.columns(3)
    newly_added_url = None
    for i, (fname, img_bytes) in enumerate(doc_raw_images):
        photo_key = abs(hash(fname + str(len(img_bytes))))  # content-based, stable per unique image
        with cols[i % 3]:
            # CONFIRMED REAL BUG (production crash, PIL.UnidentifiedImageError): a document can
            # yield bytes that LOOK like an image to whatever pulled them out of the PDF/doc, but
            # aren't a format PIL can decode (a corrupted extraction, a vector/unsupported format,
            # a stray non-image blob) - st.image() used to call straight into PIL with no guard,
            # and an unreadable single thumbnail crashed the ENTIRE page render (this function is
            # called from deep inside the ClosedTour/Ticket upload flow - one bad image blocked
            # the whole batch, not just its own thumbnail). Same "one bad item must never take
            # down the whole screen" principle already applied elsewhere in this file (see
            # render_readonly_source's try/except around st.code). The Upload/Download buttons
            # still work either way - they don't need PIL to succeed.
            try:
                st.image(img_bytes, caption=fname)
            except Exception:
                st.warning(f"⚠️ '{fname}' couldn't be previewed (not a readable image format), but "
                          f"you can still download or upload it below.")
            if st.button("☁️ Upload & Add", key=f"{state_prefix}_upload_{photo_key}"):
                # CONFIRMED REAL GAP (product owner, "I can't integrate the images from the
                # document, I get an error" - but the generic "Upload returned no URL." gave no
                # way to tell what actually went wrong). upload_images_with_errors (unlike
                # upload_images) preserves the real reason for each failure instead of a bare
                # print() nobody sees on Streamlit Cloud - a human clicking this button IS
                # watching the result, so show them the actual cause (missing/invalid
                # R2 credentials, R2 down, boto3 not installed, etc).
                url, errors = upload_images_r2_with_errors(
                    [(img_bytes, fname.rsplit(".", 1)[-1] if "." in fname else "jpg")])
                if url:
                    newly_added_url = url[0]
                    st.success("Uploaded!")
                elif errors:
                    # NOT friendly_error_message() here - that's written for Anthropic AI-call
                    # errors ("Something went wrong while talking to the AI service...") and
                    # would mislabel an R2 hosting failure as an AI problem. The raw
                    # message from upload_image() is already written for a human to read.
                    st.error(f"Upload failed: {errors[0]}")
                else:
                    st.error("Upload returned no URL, for no reason the hosting service reported - "
                             "try again, or use Download and host it manually.")
            st.download_button("⬇️ Download", data=img_bytes, file_name=fname, key=f"{state_prefix}_dl_{photo_key}")
    return newly_added_url


def render_stock_photo_picker(source_label, search_fn, default_query, state_prefix):
    """
    Renders search input + button + thumbnail grid + selection checkboxes
    for a stock photo source (Pexels, Pixabay, etc). Returns the list of
    newly selected URLs if 'Add selected' was just clicked this run,
    otherwise None - caller decides how to merge/apply (different products
    use slightly different underlying image_urls update patterns).
    """
    query = st.text_input("Search term", value=default_query, key=f"{state_prefix}_query")
    if st.button(f"🔍 Search {source_label}", key=f"{state_prefix}_search_btn"):
        with st.spinner(f"Searching {source_label}..."):
            try:
                # Clear any previous selection checkboxes before showing new
                # results - otherwise a checkbox key reused at the same grid
                # position could inherit a stale "checked" state from an
                # earlier, completely different search result.
                for key in list(st.session_state.keys()):
                    if key.startswith(f"{state_prefix}_pick_"):
                        del st.session_state[key]
                st.session_state[f"{state_prefix}_results"] = search_fn(query)
            except Exception as e:
                st.session_state[f"{state_prefix}_results"] = None
                st.error(str(e))

    if st.session_state.get(f"{state_prefix}_results"):
        st.caption("Select images to add, then click 'Add selected below':")
        cols = st.columns(3)
        selected_urls = []
        for i, photo in enumerate(st.session_state[f"{state_prefix}_results"]):
            photo_key = abs(hash(photo["url"]))  # content-based, not position-based - never collides across different searches
            with cols[i % 3]:
                st.image(photo["thumbnail"])
                if st.checkbox(f"Use (by {photo['photographer']})", value=False, key=f"{state_prefix}_pick_{photo_key}"):
                    selected_urls.append(photo["url"])

        if st.button("➕ Add selected to Image URLs", key=f"{state_prefix}_add_btn") and selected_urls:
            return selected_urls
    return None


def render_closedtour_supplements(data, key_prefix):
    """The ONE supplement list for a whole ClosedTour.

    CONFIRMED PRODUCT-OWNER CORRECTION: "Supplement within ClosedTour is set only once and
    applies to ALL Modalities of the ClosedTour. The supplements must be added to the main body
    of the closedtour and not to the Modalities."

    THIS REVERSES AN EARLIER DECISION OF MINE, and the earlier reasoning was wrong. Seeing the
    same supplement appear against three room categories, I concluded it was being triple-charged
    and scoped each one to a single Modality via modalityCodes. But a ClosedTour supplement is a
    property of the TOUR - one optional Abu Simbel excursion, offered whoever's cabin you booked -
    so scoping it to one Modality meant a client in any other cabin could not buy it at all.

    So supplements live on the main tour record, edited once here, and modalityCodes is left
    empty, which is how Travel Compositor spells "applies to every Modality"."""
    st.markdown("**Optional Add-ons / Upgrades / Excursions (Supplements) — the whole tour**")
    st.caption("Set **once for the entire tour**: every Modality can be sold with these. TRUE "
              "optional extras the customer only pays for if they choose them — a room upgrade, a "
              "meal upgrade, an optional excursion — or a peak-season surcharge. Leave empty if "
              "this tour has none. Every row needs a clear Name.")
    st.caption("**Per Pax** decides how 'Price (per person)' turns into the four occupancy columns "
              "— they are calculated automatically and can't be typed into directly. **Per Pax ON** "
              "= a true per-traveler charge (e.g. a $50/person add-on): every occupancy column shows "
              "the same amount, since each person who books it pays that amount regardless of room "
              "size. **Per Pax OFF** = a flat per-room/per-travel-group charge (e.g. a Single Room "
              "Surcharge, an Extra Mattress, most surcharges the source doesn't explicitly call "
              "'per person'): the flat amount is split across however many share the room — Single "
              "gets the full amount, Double half, Triple a third, Quadruple a quarter — rounded UP "
              "to the next whole currency unit (never down, never to nearest — a $213 total split 3 "
              "ways is $71 each, but $213 split 2 ways is $107, not $106.50).")
    st.caption("⚠️ **If the AI's Per Pax guess looks wrong** — e.g. every occupancy column shows the "
              "full flat amount, meaning every traveler would be charged in full — just flip the "
              "**Per Pax** checkbox for that row and hit Save; the four occupancy amounts recalculate "
              "immediately from 'Price (per person)' using the new setting. **When the source doesn't "
              "clearly say 'per person'/'per traveler', assume Per Pax OFF (per travel group)** — "
              "that's the more common case and now the default for a new row.")
    st.caption("⚠️ **Check Mandatory and On Request on every row before publishing.** A ClosedTour "
              "supplement is often genuinely optional, so these two boxes are the difference between "
              "an add-on the client chooses and a charge they cannot avoid — the AI's guess is a "
              "starting point, not a decision. House rule: ClosedTour supplements are never "
              "refundable, and the app always publishes them that way.")

    def _derive_occupancy(flat_price, per_pax):
        # CONFIRMED FIX (product owner, 2026-09-27, real screenshot: "Single/Additional Tent
        # Supplement" and both "Private Transfer Surcharge" rows showing the SAME flat number
        # repeated across Single/Double/Triple/Quadruple even though Per Pax was already
        # (correctly) unchecked). The Save callback below has derived these fresh from Price +
        # Per Pax since the same day's earlier fix, but this read-only table - what a human
        # actually sees BEFORE ever opening the editor - was still built straight from whatever
        # the AI wrote into single_price/double_price/triple_price/quadruple_price, so a bad AI
        # division (or none at all) looked wrong on screen until someone thought to open the
        # editor and hit Save with no other change. Deriving it here too means the numbers are
        # right the very first time the page renders, matching _save's own logic exactly.
        if per_pax:
            return flat_price, flat_price, flat_price, flat_price
        return (
            round_up_currency(flat_price / 1),
            round_up_currency(flat_price / 2),
            round_up_currency(flat_price / 3),
            round_up_currency(flat_price / 4),
        )

    rows = []
    for s in (data.get("supplements") or []):
        if not isinstance(s, dict):
            continue
        _flat = _safe_float(s.get("price", 0))
        _per_pax = bool(s.get("per_pax", False))
        _single, _double, _triple, _quad = _derive_occupancy(_flat, _per_pax)
        rows.append({
            "Name": s.get("name", ""),
            "Price (per person)": s.get("price", 0),
            "Single": _single,
            "Double": _double,
            "Triple": _triple,
            "Quadruple": _quad,
            "Per Pax": _per_pax,
            "Mandatory": s.get("mandatory", False),
            "On Request": s.get("on_request", False),
            "Special Travel Start Date": _disp(s.get("travel_start_date", "")),
            "Special Travel End Date": _disp(s.get("travel_end_date", "")),
        })
    df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=SUPPLEMENT_COLUMNS)

    def _save(edited_df, data=data):
        missing_name = False
        out = []
        for _, row in edited_df.iterrows():
            name = _safe_cell_str(row.get("Name")).strip()
            price_given = row.get("Price (per person)", 0)
            blank = price_given is None or (isinstance(price_given, float) and pd.isna(price_given))
            if not name:
                if not blank and price_given not in (0, ""):
                    missing_name = True
                continue
            flat_price = _safe_float(price_given)
            per_pax = bool(row.get("Per Pax", False))

            # CONFIRMED FIX (product owner, 2026-09-27): the four occupancy columns are ALWAYS
            # derived from "Price (per person)" + "Per Pax" here, never read back from whatever
            # the AI (or a previous save) happened to write into those cells - see this
            # function's own module-level caption for the full Per Pax ON/OFF explanation. Before
            # this fix, an AI-mis-set Per Pax=False row that still carried the SAME flat number in
            # all four occupancy columns (the exact real bug reported: "Single Room Surcharge" and
            # "Extra Mattress" both showing 3660/600 across every occupancy tier) had no way to be
            # corrected except by hand-editing all four numbers - flipping the Per Pax checkbox
            # alone did nothing, since the stale flat numbers were simply read back unchanged.
            # Deriving them fresh from Per Pax on every save means toggling that ONE checkbox and
            # hitting Save is now enough to fix a wrong AI guess.
            if per_pax:
                # Per Pax ON: a true per-traveler charge - the same amount applies whatever the
                # room size, since Travel Compositor itself multiplies it by the actual pax who
                # book it.
                single_val = double_val = triple_val = quadruple_val = flat_price
            else:
                # Per Pax OFF: a flat per-room/per-travel-group charge - split across however many
                # share the room. CONFIRMED HOUSE RULE (product owner, 2026-09-27): "Overall rule:
                # we round up" - round_up_currency (numeric_helpers.py) always takes the ceiling.
                single_val = round_up_currency(flat_price / 1)
                double_val = round_up_currency(flat_price / 2)
                triple_val = round_up_currency(flat_price / 3)
                quadruple_val = round_up_currency(flat_price / 4)

            out.append({
                "name": name,
                "price": flat_price,
                "single_price": single_val,
                "double_price": double_val,
                "triple_price": triple_val,
                "quadruple_price": quadruple_val,
                "per_pax": per_pax,
                "mandatory": bool(row.get("Mandatory", False)),
                "on_request": bool(row.get("On Request", False)),
                "travel_start_date": _iso(_safe_cell_str(row.get("Special Travel Start Date"))),
                "travel_end_date": _iso(_safe_cell_str(row.get("Special Travel End Date"))),
            })
        data["supplements"] = out
        st.session_state[f"_{key_prefix}_supplements_missing_name"] = missing_name

    editable_table(
        "Supplements", df, f"{key_prefix}_supplements", on_save=_save,
        column_config={
            # Derived from Price (per person) + Per Pax on Save - see _save above and the
            # module-level caption. Disabled here so a human can't type a value that Save would
            # silently overwrite anyway.
            #
            # CONFIRMED REAL BUG (product owner, 2026-09-27, verbatim: "now i canot add the
            # supplement manually, it is blocked. it worked already fine"): a disabled
            # NumberColumn with no `default` blocks Streamlit's data_editor from letting a human
            # add a new row at all when num_rows="dynamic" (the new row can't get a value into a
            # disabled cell, so the editor refuses to create one) - this table's Single/Double/
            # Triple/Quadruple columns were made disabled the same day, which silently broke
            # adding a brand-new supplement row entirely, not just editing an existing one.
            # `default=0` gives the new row's disabled cells a value to start from - Save (see
            # _save above) recalculates all four from Price + Per Pax immediately anyway, so the
            # placeholder default is never actually published.
            "Single": st.column_config.NumberColumn(disabled=True, default=0, help="Calculated from Price + Per Pax"),
            "Double": st.column_config.NumberColumn(disabled=True, default=0, help="Calculated from Price + Per Pax"),
            "Triple": st.column_config.NumberColumn(disabled=True, default=0, help="Calculated from Price + Per Pax"),
            "Quadruple": st.column_config.NumberColumn(disabled=True, default=0, help="Calculated from Price + Per Pax"),
        },
    )
    if st.session_state.get(f"_{key_prefix}_supplements_missing_name"):
        st.warning("⚠️ A supplement row has a price but no Name - it was skipped. Every supplement "
                   "needs a clear Name.")

    # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be 0
    # Euro." build_supplement_vos already drops a 0-priced row at publish time with a note - but
    # a human staring at THIS review grid deserves to see it right here too, not buried until
    # after clicking Publish. Computed straight from `data["supplements"]` (not from a save
    # callback) so it's visible on the very first render, before anyone has opened the editor at
    # all - exactly the "just-extracted, never touched" state a real 0-Euro AI misread shows up
    # in first.
    zero_price_names = [
        s.get("name") or "(unnamed)" for s in (data.get("supplements") or [])
        if isinstance(s, dict) and s.get("name")
        and _safe_float(s.get("price", 0)) == 0
        and _safe_float(s.get("single_price", s.get("price", 0))) == 0
        and _safe_float(s.get("double_price", s.get("price", 0))) == 0
        and _safe_float(s.get("triple_price", 0)) == 0
        and _safe_float(s.get("quadruple_price", 0)) == 0
    ]
    if zero_price_names:
        st.warning(
            "⚠️ **A supplement can never be 0 Euro** - " + ", ".join(f"'{n}'" for n in zero_price_names)
            + (" has " if len(zero_price_names) == 1 else " have ")
            + "no price in Price/Single/Double/Triple/Quadruple. If this is a real charge, fill "
              "in the price; if it's genuinely free, remove the row - it will otherwise be "
              "dropped automatically at publish, not sent to Travel Compositor.")


DURATION_UNIT_OPTIONS = ["HOURS", "DAYS", "MINUTES"]
DURATION_UNIT_LABELS = {"HOURS": "Hours", "DAYS": "Days", "MINUTES": "Minutes"}


def render_duration_editor(data, key_prefix, duration_key="duration", duration_type_key="duration_type"):
    """The Ticket's estimated duration, shown as a number PLUS the unit it's actually in.

    CONFIRMED PRODUCT-OWNER FIX (2026-09-03): "estimated duration must be seen within the app if
    used days, minutes or hours." Before this, the review screen always showed a plain number
    under a hardcoded "Duration (hours)" label - if the document actually stated a duration in
    days (duration_type "DAYS", already extracted and published, see builder.py's durationType=
    extracted_ticket_data.get("duration_type", "HOURS")), the human had no way to see that on
    screen, or to set/correct a duration in days or minutes themselves. This renders the value
    and a Hours/Days/Minutes selector together, always in sync with whatever duration_type is
    currently stored, and lets a human change either half.

    "If nothing is mentioned, it is not required field": min_value=0.0 and a 0 duration is left
    exactly as extracted, with a caption explaining that's fine - never forced non-zero, never
    flagged as an error, unlike genuinely required fields such as Ticket name/Description."""
    dcol1, dcol2 = st.columns([2, 1])
    with dcol1:
        raw = data.get(duration_key)
        current_value = float(raw) if raw not in (None, "") else 0.0
        data[duration_key] = st.number_input(
            "Estimated Duration (optional)", min_value=0.0, value=current_value, step=0.5,
            key=f"{key_prefix}_duration_value")
    with dcol2:
        current_unit = str(data.get(duration_type_key) or "HOURS").upper()
        if current_unit not in DURATION_UNIT_OPTIONS:
            current_unit = "HOURS"
        data[duration_type_key] = st.selectbox(
            "Unit", DURATION_UNIT_OPTIONS, index=DURATION_UNIT_OPTIONS.index(current_unit),
            format_func=lambda u: DURATION_UNIT_LABELS[u], key=f"{key_prefix}_duration_unit")
    if not data.get(duration_key):
        st.caption("ℹ️ No duration stated in the document - leaving this at 0 is fine, it's not "
                  "a required field.")


def render_child_age_band(data, key_prefix, min_key="min_child_age", max_key="max_child_age"):
    """The child age band, with the consequence of changing it spelled out.

    CONFIRMED PRODUCT-OWNER RULE: "When the document says minimum child age (e.g. 7), then this
    must be added to the child age allowed. The range for children would be then 7 to 12." So a
    stated minimum replaces the house floor of 2 and the ceiling stays at 12 unless the document
    says otherwise.

    WHY THE CAPTION MATTERS: in Travel Compositor these two numbers do not merely describe the
    child band, they DEFINE where the infant band ends. Raising the minimum to 7 does not make
    under-7s unbookable - it makes them INFANTS, priced at the infant rate. If the supplier meant
    "we do not take under-7s at all", that is a different thing entirely and needs handling as a
    restriction, not an age band. Nobody can be expected to know that from two number boxes."""
    # Streamlit's number_input crashes the whole page with a StreamlitAPIException if `value`
    # falls outside [min_value, max_value] - an extracted age outside the widget's 0-17 range
    # (e.g. a document saying "18 and under") used to take down the ENTIRE review screen (publish,
    # geolocation, everything below it became unreachable). Clamped here so an out-of-range
    # extracted value degrades to the nearest valid age instead of crashing.
    acol1, acol2 = st.columns(2)
    with acol1:
        raw_min = data.get(min_key)
        # NOT `or 2`: a legitimate 0 is falsy, and would have been silently rewritten to 2.
        min_default = int(raw_min if raw_min not in (None, "") else 2)
        clamped_min = max(0, min(min_default, 17))
        if clamped_min != min_default:
            st.warning(f"⚠️ Min Child Age was extracted as {min_default}, outside the allowed "
                       f"0-17 range - clamped to {clamped_min} here. Please check the document.")
        data[min_key] = st.number_input(
            "Min Child Age", min_value=0, max_value=17,
            value=clamped_min, key=f"{key_prefix}_min_child_age")
    with acol2:
        raw_max = data.get(max_key)
        max_default = int(raw_max if raw_max not in (None, "") else 12)
        # House rule: max child age is always 12. TC or a document occasionally returns 13+
        # but our contracts never go above 12, so cap it here unconditionally.
        clamped_max = max(0, min(max_default, 12))
        data[max_key] = st.number_input(
            "Max Child Age", min_value=0, max_value=12,
            value=clamped_max, key=f"{key_prefix}_max_child_age")

    low, high = data[min_key], data[max_key]
    if low > high:
        st.error(f"⚠️ Min Child Age ({low}) is above Max Child Age ({high}) - no age counts as a "
                 f"child, so every young traveller would be priced as an infant.")
    elif low == high and low > 0:
        # Usually the AI mis-reading "children from 7" as a band of exactly 7. Occasionally a
        # document really does say it. Flagged rather than auto-corrected, because only someone
        # looking at the document can tell which.
        st.warning(f"⚠️ Both ages are {low}, so **only {low}-year-olds** count as children - "
                   f"everyone from {low + 1} up pays the adult rate, everyone below pays infant. "
                   f"If the document says \"children from {low}\", the maximum should be **12**.")
    elif low > 2:
        st.caption(f"👶 Children are **{low}–{high}**, so anyone **under {low} is an infant** and pays "
                   f"the infant rate. If the document means under-{low}s cannot join this tour at all, "
                   f"that is a booking restriction rather than an age band - say so in the description, "
                   f"because these two boxes cannot express it.")
    else:
        st.caption(f"👶 Children are **{low}–{high}**; under {low} counts as an infant. Raise the "
                   f"minimum if the document states one (e.g. \"children from 7 years\" → 7).")

    dcol1, dcol2 = st.columns(2)
    with dcol1:
        data["disallow_children"] = st.checkbox(
            "Children not allowed",
            value=bool(data.get("disallow_children", False)),
            key=f"{key_prefix}_disallow_children",
            help="Check if the source says no child pricing / children pay adult rate / not suitable for children.")
    with dcol2:
        data["disallow_infant"] = st.checkbox(
            "Infants not allowed",
            value=bool(data.get("disallow_infant", False)),
            key=f"{key_prefix}_disallow_infant",
            help="Check if the source says infants / very young children are not accepted on this tour.")
    if data.get("disallow_children") and not data.get("disallow_infant"):
        st.caption("ℹ️ Children not allowed → no child pricing column. Under-{low}s still count as infants.".format(low=low))
    elif data.get("disallow_infant") and not data.get("disallow_children"):
        st.caption(f"ℹ️ Infants not allowed → children {low}–{high} are accepted, but under-{low}s cannot join.")
    elif data.get("disallow_children") and data.get("disallow_infant"):
        st.caption("ℹ️ Both children and infants not allowed → adults only.")


def render_extra_child_notice(data, key_prefix):
    """"Extra child allowed" + per-occupancy max-extra-child numbers for ONE ClosedTour Modality -
    detected from the document, editable by hand, shown as a MANUAL reminder rather than a payload
    field.

    CONFIRMED REAL LIMITATION (product owner, 2026-08-26): Travel Compositor's own Modality screen has
    an "Extra child allowed" checkbox plus a "Max [bracket] extra child" number next to each occupancy
    price - screenshots confirmed the exact labels and layout. But a real GET on a live option that has
    both set (RAK-2/StandardPrivate) came back with NEITHER field in the JSON response, only the same
    singlePrice/doublePrice/triplePrice/quadruplePrice + tripleChildPercentageDiscount/
    quadrupleChildPercentageDiscount already modeled in schemas.py - so this is genuinely admin-screen-
    only today, with no confirmed API field to write to. This widget therefore only computes and shows
    the recommended numbers (house default Single=1/Double=2/Triple=2, unless this Modality's own
    document/URL stated different numbers - CONFIRMED house rule, product owner) so a human can type
    them into Travel Compositor by hand after publishing, and lets a human override the detected
    allowed/not-allowed and the numbers directly, same as every other AI-extracted field on this
    screen.

    `data` is the Modality's own extracted-data dict (must have "price_list" and may have
    "extra_child_allowed"/"extra_child_max_overrides" - both get written back here on edit)."""
    from builder import compute_extra_child_plan  # local import - ui_components must not import builder at module load

    raw_allowed = data.get("extra_child_allowed")
    data["extra_child_allowed"] = st.checkbox(
        "👶 Extra child allowed", value=bool(raw_allowed) if raw_allowed is not None else True,
        key=f"{key_prefix}_extra_child_allowed",
        help="Detected from the document/URL - untick if this Modality does not allow adding a child "
             "on top of its normal adult occupancy.")

    overrides = data.get("extra_child_max_overrides")
    if not isinstance(overrides, dict):
        overrides = {}
        data["extra_child_max_overrides"] = overrides

    plan = compute_extra_child_plan(data["extra_child_allowed"], data.get("price_list"), overrides)
    if not data["extra_child_allowed"]:
        st.caption("No extra child on this Modality - nothing to enter in Travel Compositor.")
        return
    if not plan["brackets"]:
        st.caption("👶 Extra child allowed - add at least one occupancy price above to see the "
                   "recommended numbers for each occupancy size.")
        return

    st.caption("Travel Compositor's API doesn't accept this field today (confirmed against a real "
              "example) - after publishing, tick **Extra child allowed** in Travel Compositor's own "
              "Modality screen and enter these numbers by hand:")
    cols = st.columns(len(plan["brackets"]))
    override_key_by_label = {"Single": "single", "Double": "double", "Triple": "triple", "Quadruple": "quadruple"}
    for col, bracket in zip(cols, plan["brackets"]):
        with col:
            override_key = override_key_by_label[bracket["label"]]
            new_value = st.number_input(
                f"Max {bracket['label'].lower()} extra child", min_value=0, max_value=4,
                value=int(bracket["max_extra_child"]), key=f"{key_prefix}_max_{override_key}_extra_child")
            overrides[override_key] = new_value


def render_child_discount_editor(data, key_prefix, currency=None):
    """Document-wide child-discount percentage, applied to every occupancy this Modality sells
    (Single/Double/Triple/Quadruple - see builder.normalize_price_list()'s own docstring).

    CONFIRMED PRODUCT-OWNER REQUEST (2026-09-27, verbatim: "a single and a double price can have
    a child discount. It would be adjusted when someone is travelling 1 adult and one child,
    therefore it must be included to the upload") - REVERSES the earlier 2026-08-24 house rule
    that this discount only existed for Triple/Quadruple occupancy on a ClosedTour price list.
    singleChildPercentageDiscount/doubleChildPercentageDiscount now exist on PriceListPriceVO
    (schemas.py) alongside the original Triple/Quadruple fields, and normalize_price_list()
    applies the same fallback/clamp logic to all four uniformly.

    CONFIRMED REAL GAP (product owner question, 2026-08-31): this value is already extracted from
    the source document into child_discount_percentage, and is already being sent to Travel
    Compositor - normalize_price_list() applies it automatically to every price-list row that
    sells the relevant occupancy, right before publish (see build_closed_tour_payloads). But
    until this widget, it had ZERO visibility on any review screen: not shown, not editable, and
    its effect on the actual price rows invisible - "so far no child discount is seen at all" was
    accurate. This widget closes that gap: shows/edits the document-wide percentage, and previews
    exactly what will be sent on each occupancy's rows. A row's own explicit discount (when the
    source stated one specifically for that row, rather than a document-wide number) always wins
    over this - same override rule normalize_price_list already applies; this widget only sets
    the fallback, never overwrites a row's own value.

    CONFIRMED SAFETY RULE (product owner, 2026-08-31): "we must make sure, that the app never
    allows more than 100% discount - because in travel compositor people could enter 100000%
    discount and the price will be absolutely wrong." The number input below can never go above
    100 or below 0 - min_value/max_value are hard Streamlit limits, not just a suggestion - and
    the actual publish-time cap lives one level deeper, in normalize_price_list() itself (see its
    own docstring/_clamp_child_discount_percentage), so the guarantee holds even for a row's own
    value straight from AI extraction, which this widget never lets a human edit directly. If
    anything still gets capped (e.g. a stale >100 value saved before this safety rule existed, or
    a bad per-row extraction), the preview below surfaces exactly what was capped and why, rather
    than silently sending a different number than what's shown.

    `data` is the extracted-data dict for one ClosedTour/Modality (must have "price_list" and may
    have "child_discount_percentage" - written back here on edit)."""
    from builder import normalize_price_list, sold_occupancies

    sold = sold_occupancies(data.get("price_list"))
    if not ({"singlePrice", "doublePrice", "triplePrice", "quadruplePrice"} & sold):
        st.caption("👶 No occupancy priced yet - add at least one Single/Double/Triple/Quadruple "
                   "price above first to see a child discount option here.")
        return

    raw = data.get("child_discount_percentage")
    try:
        current_value = float(raw) if raw not in (None, "") else 0.0
    except (TypeError, ValueError):
        current_value = 0.0
    # Defensive only - the number_input below would raise a StreamlitAPIException if `value`
    # were ever outside its own min_value/max_value (e.g. a stale value saved before this cap
    # existed). Silent here because it's purely a display correction of an already-invalid stored
    # number; the write-back two lines down immediately replaces it with the clamped value, and
    # any REAL row-level clamp (a value that actually changes what gets sent) is still reported
    # below via clamp_notes.
    current_value = max(0.0, min(current_value, 100.0))
    new_value = st.number_input(
        "👶 Child discount %", min_value=0.0, max_value=100.0,
        value=current_value, step=1.0, key=f"{key_prefix}_child_discount_pct",
        help="Detected from the document when it stated one; leave at 0 if the document doesn't "
             "mention a child discount. Applied to every Single/Double/Triple/Quadruple row below "
             "that doesn't already carry its own row-specific discount (e.g. when 1 adult travels "
             "with 1 child sharing a Double). Capped at 100% (a free child) - Travel Compositor "
             "itself has no such limit, which is exactly what makes an uncapped value dangerous "
             "to send.")
    data["child_discount_percentage"] = new_value

    clamp_notes = []
    preview_rows = normalize_price_list(
        data.get("price_list"), currency, fallback_child_discount_percentage=new_value,
        notes=clamp_notes, max_occupancy=data.get("max_occupancy"))
    if clamp_notes:
        st.warning("⚠️ " + " ".join(clamp_notes))
    lines = []
    for row in preview_rows:
        price = row.get("price") or {}
        for money_key, label in (("singleChildPercentageDiscount", "Single"),
                                  ("doubleChildPercentageDiscount", "Double"),
                                  ("tripleChildPercentageDiscount", "Triple"),
                                  ("quadrupleChildPercentageDiscount", "Quadruple")):
            pct = price.get(money_key)
            if pct is not None:
                when = f"{row.get('startDate', '?')} to {row.get('endDate', '?')}"
                lines.append(f"- **{label}** ({when}): **{pct:g}%** off the child's share")
    if lines:
        st.caption("Will be sent to Travel Compositor on publish:\n\n" + "\n".join(lines))
    elif new_value:
        st.caption("Nothing to send yet - add a price above first.")
    else:
        st.caption("No discount will be sent - set the percentage above if the document states one.")
