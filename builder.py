# Stamped on every delivery. app.py compares this against its own build string and says
# so on screen when they differ - a partial push (one file committed, another not) used to
# surface only as a traceback whose line numbers pointed at unrelated code.
MODULE_BUILD = "2026-12-15-transfer-price-fix"

import copy
import math
import datetime
import re
import html as _html_module
from typing import Dict, Any, List, Optional, Tuple
from pydantic import ValidationError
from numeric_helpers import _safe_float, _safe_int, round_up_currency
from schemas import HumanPreConfig, ContractClosedTourVO, build_datasheets, DatasheetEN, ItineraryItem, ContractClosedTourOptionVO, WEEKDAY_NAMES, SupplementVO, SupplementPriceVO, SupplementTranslation, OptionTranslation, CancellationRange
from schemas import TicketHumanPreConfig, ApiStaticContentTicketVO, ContractTicketModalityVO, GeolocationVO, MeetingPointVO, TicketDatasheetEN, TicketCancellationRange, TicketSupplementVO, TicketSupplementTranslation, TicketRemark
from schemas import TransferHumanPreConfig, ContractTransferVO, TransferLocationVO, TransferDescriptorVO, TransferAdditionalServiceVO, TransferAdditionalServiceTranslation, TransferMoneyVO, TransferOccupancyPriceVO, TransferSupplementVO, TransferPropertyVO, TransferPropertyTranslation
from schemas import TransportHumanPreConfig, ContractTransportVO, TransportSegmentVO, TransportDataSheetVO, ContractTransportCancellationRangeVO, ContractTransportOptionVO, ContractTransportOptionPriceVO, ContractTransportOptionInventoryVO, LocalDateRangeVO
from schemas import HotelAddressVO, TranslationVO, ContractRoomDistributionVO, ContractRoomVO, ContractMealPlanVO, ContractRoomDistributionPriceVO, ContractHotelSeasonPricesVO, ContractHotelSeasonVO, ContractHotelRoomStopSalesVO, ContractHotelRateVO, ContractHotelOffersVO, ContractHotelSupplementVO, ContractHotelVO
from api_client import TravelCompositorAPI
from geocoding_client import geocode, build_place_query
from image_dimensions import ensure_images_meet_minimum_size
from date_format import to_iso_date

# LAST LINE OF DEFENCE for the DD/MM/YYYY house rule. Screens convert on the way in and out
# (see date_format.py), but this module is what actually builds the payload, and Travel
# Compositor's LocalDate fields accept ONLY YYYY-MM-DD. Normalising here means a date that
# somehow reached the builder still displayed - a screen added later that forgot to convert,
# an older saved draft, a value pasted straight in - cannot become a rejected publish or, far
# worse, a season silently shifted by a month.
import transport_matcher
import hotel_matcher
from price_validity import with_price_validity_code, strip_price_validity_code

DEFAULT_MEETING_POINT = ("Meet your guide in the airport arrival hall or, if you are already in the "
                          "tour's starting city, in your hotel lobby.")

# CONFIRMED REAL SYSTEM LIMIT (product owner): "we have the max of 9 People available, so when
# a price is seen for 10 or more pax, we can ignore that - for all services." Originally
# confirmed for Transfer only, now confirmed to apply universally - any occupancy/passenger
# bracket above this is genuinely unbookable in Travel Compositor regardless of product type,
# so it's dropped rather than sent. Shared by every product builder that deals in per-occupancy
# pricing tiers (Transfer today, Transport once built).
_MAX_OCCUPANCY_PAX = 9

# CONFIRMED STANDING RULE (product owner, 2026-08-24): "if no specific [cancellation policy is]
# mentioned, leave the standardized Cancellation policy to 30 days or prior for 100% refund. It
# cannot be better than this." Still the live rule for a HUMAN deliberately typing/editing a
# policy by hand (bulk-cancellation screens, cancellation_links.py saved defaults) - see
# _cancellation_ranges_from_tiers's own docstring: a floor there, not a full override, for that
# case only.
#
# DOCUMENT/AI-EXTRACTION EXTENDED THIS to a full override, not a floor (product owner, 2026-09-04,
# given this exact example: "More than 48 hours before the tour: no fee. Within 48 hours: 50%
# fee. No show: no refund. --> Do not show as remark, as our internal cancellation with 30 days
# or prior is better for our Momira company."). The floor alone still let a supplier's own extra
# or stricter tiers through unmodified in the customer-facing text/structured field whenever they
# weren't a too-generous 100%-refund tier - now every one of builder.py's 5 product builders
# stops reading the document's own extracted cancellation_policy_tiers/cancellation_policy_text
# at all (see each builder's own "CANCELLATION POLICY" comment at its call site), so a document's
# stated terms - generous, strict, or anything in between - never reach cancellationRanges or the
# voucher text. Only Momira's own flat 30-day/100%-refund standard is ever published from a
# document upload; a human explicitly using the bulk-cancellation tools can still set something
# else on purpose.
_MIN_FULL_REFUND_NOTICE_DAYS = 30

# Geolocation source label for a hotel seeded from a human-confirmed Travel Compositor
# master-data record (see build_hotel_contract_payload's own "MASTER-DATA COORDINATES" comment,
# 2026-09-16). Shared with flows/hotel.py, which auto-confirms the geolocation checkbox when it
# sees this exact source string - keep the two in sync rather than duplicating the literal.
GEOLOCATION_SOURCE_CONFIRMED_MASTER = "confirmed master data"


def _extend_tiers_for_multi_vehicle_pricing(tiers_sorted, price_by_pax, vehicle_capacity=None,
                                             max_cap=_MAX_OCCUPANCY_PAX):
    """
    CONFIRMED REAL RULE (product owner): "as 7-8 pax will be needed all the time in the
    Transport, we must check the prices for that transfer too. For example a Transport for 4
    Pax costs 100 Euro, so 8 People would pay 200 Euro, as in the worst case we must book 2
    transports." - confirmed this applies generally to Transfer too, not just Transport.

    Only applies to per-SERVICE/per-VEHICLE pricing (price_by_pax=False) - a flat price for the
    whole vehicle up to its stated capacity. Per-pax pricing doesn't need this: every person
    already pays the same rate regardless of group size, so the existing basePrice-as-default
    mechanism already covers any occupancy the source document doesn't explicitly list.

    When the source's largest documented vehicle bracket doesn't reach the 9-pax system cap,
    synthesizes the missing brackets as booking multiple copies of that same vehicle: price for
    N pax = ceil(N / largest_documented_capacity) * largest_documented_bracket's price. Ensures
    every per-vehicle transfer/transport always has full pricing coverage up to 9 pax, even when
    the supplier's rate sheet only ever describes a single (smaller) vehicle. Child/infant
    prices are scaled by the same vehicle-count multiplier, only when the source bracket itself
    priced them (never invents a child/infant price the source never gave).

    CONFIRMED BUG FIX (audit CRITICAL #1, 2026-09-01): the vehicle's real capacity must come
    from `vehicle_capacity` (the document's own separately-extracted max_occupancy field - "the
    largest passenger count this specific service/class covers"), NOT from tiers_sorted[-1]'s
    own "occupancy" value. ai_extractor.py's extraction rule stores a bracket's LOWER bound as
    "occupancy" (a flat "1-7 pax: EUR 80" rate becomes one tier with occupancy=1) - correct for
    per-pax defaulting, but wrong as a vehicle capacity. Using it as the divisor here made
    vehicles_needed = ceil(N / 1) = N, so a 7-pax booking in one EUR-80 minivan synthesized 7
    separate EUR-80 vehicles and published at EUR 560. When vehicle_capacity is given and is at
    least as large as the tier's own occupancy value, it wins.
    """
    if price_by_pax or not tiers_sorted:
        return tiers_sorted
    largest = tiers_sorted[-1]
    largest_occ = _safe_int(largest.get("occupancy", 1), fallback=1)
    capacity = _safe_int(vehicle_capacity, fallback=0) if vehicle_capacity is not None else 0
    if capacity > largest_occ:
        largest_occ = capacity
    largest_price = _safe_float(largest.get("price", 0))
    if largest_occ <= 0 or largest_occ >= max_cap:
        return tiers_sorted
    extended = list(tiers_sorted)
    for occ in range(largest_occ + 1, max_cap + 1):
        vehicles_needed = math.ceil(occ / largest_occ)
        synthesized = {"occupancy": occ, "price": round_up_currency(vehicles_needed * largest_price)}
        if largest.get("child_price") is not None:
            synthesized["child_price"] = round_up_currency(vehicles_needed * _safe_float(largest.get("child_price")))
        if largest.get("infant_price") is not None:
            synthesized["infant_price"] = round_up_currency(vehicles_needed * _safe_float(largest.get("infant_price")))
        extended.append(synthesized)
    return extended


def _extend_tiers_for_per_pax_pricing(tiers_sorted, price_by_pax, max_cap=_MAX_OCCUPANCY_PAX):
    """
    CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, `builder.py:2639-2708`): per-pax rate
    sheets often price real group discounts (e.g. 1 pax pays EUR 20 per person, 2-3 pax pay
    EUR 14 per person) but only ever explicitly list the occupancies the SOURCE DOCUMENT states.
    Any occupancy above the document's largest documented tier - unlisted, but still genuinely
    bookable up to the 9-pax system cap - had no explicit pricesByOccupancy entry, so Travel
    Compositor fell back to the transfer's top-level basePrice, which this module sets from the
    SMALLEST occupancy's price (the most expensive per-person SOLO rate - see build_transfer_
    payload's `base_price`, "use the smallest occupancy's rate as the top-level basePrice").
    A 4-pax booking with no explicit 4-pax tier therefore got charged 4x the 1-pax solo
    per-person rate instead of 4x the correct, cheaper group rate: verified real example, 50%
    overcharge at 4 pax, 100% overcharge at 8 pax.

    This was previously assumed to be a non-issue for per-pax pricing - see
    _extend_tiers_for_multi_vehicle_pricing's own docstring, "every person already pays the same
    rate regardless of group size" - which is exactly the wrong assumption this fix corrects.

    Only applies to per-pax pricing (price_by_pax=True) - per-vehicle pricing has its own
    equivalent, _extend_tiers_for_multi_vehicle_pricing (mutually exclusive with this one, same
    call-site pattern). Fills in every occupancy from the largest documented tier's occupancy+1
    up to max_cap, at the SAME per-person rate as that largest tier - the cheapest real, stated
    rate - never inventing a new discount level, just carrying the best-known real per-person
    price forward instead of letting it fall back to the worst one.
    """
    if not price_by_pax or not tiers_sorted:
        return tiers_sorted
    largest = tiers_sorted[-1]
    largest_occ = _safe_int(largest.get("occupancy", 1), fallback=1)
    if largest_occ <= 0 or largest_occ >= max_cap:
        return tiers_sorted
    extended = list(tiers_sorted)
    for occ in range(largest_occ + 1, max_cap + 1):
        synthesized = {"occupancy": occ, "price": largest.get("price", 0),
                       "synthesized_per_pax_gap_fill": True}
        if largest.get("child_price") is not None:
            synthesized["child_price"] = largest.get("child_price")
        if largest.get("infant_price") is not None:
            synthesized["infant_price"] = largest.get("infant_price")
        extended.append(synthesized)
    return extended


def transfer_tier_child_price(tier: Dict[str, Any]) -> float:
    """
    CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, was builder.py:2705): the resolved
    child price for one Transfer occupancy tier - the piece build_transfer_payload's
    TransferOccupancyPriceVO loop needs, factored out so it's independently testable without
    the geolocation resolution the rest of build_transfer_payload requires.

    The extraction layer correctly uses child_price=None to mean "the document didn't state a
    separate child rate for this occupancy" (as opposed to 0, which means "the document says
    children are free here") - see ai_extractor.py's own confirmed rule for base_children_price,
    "not mentioning a separate child price is NOT the same as children being free - it means
    they pay the standard rate," already implemented for Tickets. This used to collapse straight
    into TransferMoneyVO's own amount=0.0 default, publishing every undocumented Transfer child
    rate as free (EUR 0.00) instead of the adult rate for that same occupancy - the same house
    rule Tickets already honor. Infant pricing is deliberately NOT covered by this rule: "base_
    infant_price commonly IS genuinely 0 by convention" per the same confirmed rule, so an
    unstated infant price staying free is correct, not a bug - only childPrice gets this
    fallback.
    """
    child_price = tier.get("child_price")
    if child_price is not None:
        return child_price
    return tier.get("price", 0)


def transport_base_child_price(base_bracket: Optional[Dict[str, Any]], base_price: float) -> float:
    """
    CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, was builder.py:3442-3443): Transport's
    own counterpart to transfer_tier_child_price above - same house rule ("not mentioning a
    separate child price is NOT the same as children being free - it means they pay the standard
    rate"), factored out so it's independently testable without the geolocation resolution the
    rest of build_transport_payloads requires.

    child_price is None (not 0) when the document simply didn't state a separate child rate for
    the base bracket - the extraction layer already distinguishes that from a genuine "children
    are free" 0. This used to default straight to 0.0, publishing every undocumented Transport
    child rate as free. infant pricing is deliberately NOT covered - infants being free by
    convention when unstated is the confirmed, correct behavior, unlike children (see
    transport_base_infant_price / the base_infant_price computation at the call site).

    CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
    prices from a document, we round up ... 35 and 10 cents ... would say 36") - the explicit
    child_price branch is rounded here; the `base_price` fallback branch is already rounded by
    the caller before being passed in, so round_up_currency there is idempotent, not redundant
    risk.
    """
    if base_bracket and base_bracket.get("child_price") is not None:
        return round_up_currency(_safe_float(base_bracket.get("child_price")))
    return base_price


def _safe_supplement_price(value, fallback=0.0):
    """
    CONFIRMED FIX (real production crash, SUB-1): "float() argument must be
    a string or a real number, not 'dict'" - a supplement's price fields are
    supposed to be flat numbers, but AI extraction has occasionally produced
    a nested {"amount": ..., "currency": ...} object instead (the shape
    price_list rows use, and the two schemas sit right next to each other in
    the same prompt, so the AI confusing them is a real, observed failure
    mode) - or a merge/carry-forward step could copy one through unchanged.
    Rather than crashing the whole publish on one bad field, unwrap the
    common dict shape if present, then run it through _safe_float() (which
    also catches the separate NaN class of bug above) instead of ever
    calling float() on a raw, unchecked value.

    CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
    prices from a document, we round up. So if there's a price of 35 and 10 cents, we would
    say 36"). This is the one choke point every ClosedTour Supplement price field passes
    through (single/double/triple/quadruple), so rounding here - via round_up_currency,
    numeric_helpers.py - is a code-enforced safety net independent of whether the AI
    extraction prompt itself already rounded. round_up_currency is idempotent on an already-
    whole number, so this is safe even for a price the AI (or build_room_package_transfer_
    occupancy_prices, builder.py) already rounded upstream.
    """
    if isinstance(value, dict):
        value = value.get("amount", fallback)
    return round_up_currency(_safe_float(value, fallback))


_MONEY_KEYS = ("singlePrice", "doublePrice", "triplePrice", "quadruplePrice")

# How many people physically occupy the room/cabin for each price key - used by
# normalize_price_list's max_occupancy guard (product owner, 2026-09-18: "if Occupancy is max 2,
# there can never be triple or quadruple prices"). singlePrice/doublePrice have no entry here
# because they're never dropped by that guard - even a 2-person max occupancy still sells single
# and double.
_MONEY_KEY_REQUIRED_OCCUPANCY = {"triplePrice": 3, "quadruplePrice": 4}


def _money_or_none(value, currency):
    """A MoneyVO-shaped dict, or None when the occupancy simply isn't sold.

    CONFIRMED REAL CRASH (product owner, ASW-6): "12 validation errors ...
    priceList.0.price.triplePrice.amount Field required [input_value={}]". The schema types
    these as Optional[MoneyVO], which permits None but NOT an empty object - and an empty
    object is exactly what a blank Triple/Quadruple column produces. So a perfectly ordinary
    two-occupancy tour could not be published at all, and the error named a pydantic path
    rather than the empty column that caused it.

    ABSENT AND ZERO ARE DIFFERENT and must stay that way: {} means this tour does not sell
    triple occupancy, and None is how the API says so. {"amount": 0} means it IS sold, at no
    extra charge, and dropping that to None would silently stop it being sellable.

    CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
    prices from a document, we round up. So if there's a price of 35 and 10 cents, we would
    say 36"). This is the one choke point every ClosedTour price_list occupancy amount
    (single/double/triple/quadruplePrice) passes through, so round_up_currency
    (numeric_helpers.py) is applied here as a code-enforced safety net - idempotent on an
    already-whole number, so safe even when the AI extraction already rounded upstream.
    round_up_currency(0) == 0, so the "sold at no extra charge" case above is unaffected."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"amount": round_up_currency(value), "currency": currency}
    if not isinstance(value, dict):
        return None
    if not value:
        return None
    amount = value.get("amount")
    if amount in (None, ""):
        return None
    # FOUND WHILE WRITING TESTS (2026-08-12): this used a bare float(amount) with no NaN/
    # Infinity guard, unlike every other numeric coercion in this file - the exact same bug
    # class as _safe_float's own docstring describes (NaN is truthy, so nothing here would
    # have caught it; requests' json= serialization rejects NaN outright at publish time,
    # producing "Out of range float values are not JSON compliant: nan" far from this
    # function). Routed through _safe_float so a NaN/Infinity amount is treated as absent
    # (the occupancy is dropped) rather than reaching the payload.
    amount = _safe_float(amount, fallback=None)
    if amount is None:
        return None
    return {"amount": round_up_currency(amount), "currency": (value.get("currency") or currency or "EUR")}


# CONFIRMED SAFETY RULE (product owner, 2026-08-31): "we must make sure, that the app never
# allows more than 100% discount - because in travel compositor people could enter 100000%
# discount and the price will be absolutely wrong." Travel Compositor's own admin screen enforces
# no upper (or lower) bound on tripleChildPercentageDiscount/quadrupleChildPercentageDiscount - a
# typo or a bad AI extraction could otherwise reach the live API completely unchecked. 100% means
# "the child travels free", which is already the most generous a discount can mean; 0% is the
# floor because a negative number would mean a child pays MORE than an adult, never this field's
# real-world meaning. Applied here, at the single choke point every child-discount value passes
# through before publish, so the cap holds regardless of source: a document-wide percentage typed
# into ui_components.render_child_discount_editor, OR a row's own value straight from AI
# extraction (which - unlike the document-wide field - has never been shown to a human at all,
# so it gets exactly the same protection rather than relying on someone having reviewed it).
_MAX_CHILD_DISCOUNT_PERCENTAGE = 100.0
_MIN_CHILD_DISCOUNT_PERCENTAGE = 0.0


def _clamp_child_discount_percentage(value):
    """(clamped_float, was_clamped) for one child-discount percentage, or (None, False) when
    `value` isn't a usable number at all (mirrors the existing "silently skip, don't crash"
    handling every other field in this function already uses for bad extraction data)."""
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None, False
    if pct != pct:  # NaN - float('nan') raises nothing, but is never a usable percentage
        return None, False
    clamped = max(_MIN_CHILD_DISCOUNT_PERCENTAGE, min(pct, _MAX_CHILD_DISCOUNT_PERCENTAGE))
    return clamped, clamped != pct


def normalize_price_list(rows, currency, fallback_child_discount_percentage=None, notes=None, max_occupancy=None):
    """Make a price list safe to validate, without changing what it says.

    Every occupancy that is priced keeps its number; every one that is blank becomes None
    rather than {}. Rows with no usable price at all are dropped, since a season row that
    prices nothing cannot be published and would only produce the same error later.

    max_occupancy: CONFIRMED HOUSE RULE (product owner, 2026-09-18, verbatim: "if Occupancy is
    max 2, there can never be triple or quadruple prices") - when this Modality's own stated
    physical capacity is known (extracted from the source document, e.g. "Twin cabin, max 2
    guests"), a 3rd/4th occupant is not merely unpriced, it's IMPOSSIBLE - the room/cabin cannot
    physically hold them. This is a harder rule than the ordinary "blank becomes None" case above:
    triplePrice/quadruplePrice (and their tripleChildPercentageDiscount/
    quadrupleChildPercentageDiscount) are dropped from every row whenever max_occupancy rules
    that occupancy out, EVEN IF the extraction (or a human) put a real number there - a
    contradiction between a document's own stated capacity and a stray table value is exactly the
    kind of AI misread this guards against, and Travel Compositor has no way to reject "this cabin
    sleeps 2 but you're selling it to 3 people" on its own. max_occupancy=2 drops triplePrice AND
    quadruplePrice; max_occupancy=3 drops only quadruplePrice; max_occupancy>=4 or None (not
    stated - the common case) changes nothing, same as before this rule existed. Every drop is
    recorded in `notes` (when given), same "flag it, don't silently change it" convention as the
    child-discount clamp below.

    fallback_child_discount_percentage: ORIGINALLY a CONFIRMED HOUSE RULE (product owner,
    2026-08-24) that Travel Compositor's ONLY child-price mechanism on a Closed Tour price list
    entry was tripleChildPercentageDiscount/quadrupleChildPercentageDiscount (a child as the
    3rd/4th person sharing a room), with no equivalent field for single/double occupancy.
    REVERSED (product owner, 2026-09-27, verbatim: "a single and a double price can have a child
    discount. It would be adjusted when someone is travelling 1 adult and one child, therefore it
    must be included to the upload") - singleChildPercentageDiscount/doubleChildPercentageDiscount
    now exist on PriceListPriceVO (see its own comment in schemas.py) and are handled identically
    to Triple/Quadruple below. When the extraction (or a human) states a document-wide child
    discount percentage but a given row's own singleChildPercentageDiscount/
    doubleChildPercentageDiscount/tripleChildPercentageDiscount/quadrupleChildPercentageDiscount is
    missing, apply this fallback to that row instead of silently leaving the discount off - but
    ONLY on rows that actually sell that occupancy's price (an occupancy this tour doesn't sell
    can't carry a discount either, same rule as supplements - see
    strip_unsold_supplement_occupancies). A row's own explicit value (including 0, meaning
    "confirmed no discount") always wins over this fallback.

    Every child-discount value (a row's own, or the fallback) is clamped to 0-100% - see
    _clamp_child_discount_percentage's own comment for why. notes: an optional list to append a
    human-readable message to whenever a value actually had to be clamped, so a caller with a
    review screen (see ui_components.render_child_discount_editor) can surface the correction
    instead of it happening invisibly. Left as an opt-in output parameter, not a return-value
    change, so every existing direct call/test keeps working unchanged."""
    max_occupancy_int = _safe_int(max_occupancy, fallback=None) if max_occupancy not in (None, "") else None
    out = []
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        row = dict(row)
        # Dates leave ISO whatever came in - see the to_iso_date import note at the top.
        for date_key in ("startDate", "endDate"):
            if row.get(date_key):
                row[date_key] = to_iso_date(row[date_key])
        price = row.get("price")
        price = dict(price) if isinstance(price, dict) else {}
        cleaned = {}
        for key in _MONEY_KEYS:
            required_occupancy = _MONEY_KEY_REQUIRED_OCCUPANCY.get(key)
            if (max_occupancy_int is not None and required_occupancy is not None
                    and max_occupancy_int < required_occupancy):
                if price.get(key) not in (None, "", {}) and notes is not None:
                    notes.append(
                        f"{key} was dropped - this Modality's own stated max occupancy is "
                        f"{max_occupancy_int}, which cannot sell a {required_occupancy}-person "
                        f"occupancy at all.")
                continue
            money = _money_or_none(price.get(key), currency)
            if money is not None:
                cleaned[key] = money
        for extra, occupancy_key in (
            # CONFIRMED PRODUCT-OWNER REQUEST (2026-09-27, verbatim: "a single and a double price
            # can have a child discount. It would be adjusted when someone is travelling 1 adult
            # and one child, therefore it must be included to the upload") - REVERSES the earlier
            # 2026-08-24 house rule (see this function's own docstring) that Single/Double had no
            # child-discount mechanism at all. Same shape, same fallback/clamp/notes handling as
            # Triple/Quadruple below - see PriceListPriceVO's own comment in schemas.py.
            ("singleChildPercentageDiscount", "singlePrice"),
            ("doubleChildPercentageDiscount", "doublePrice"),
            ("tripleChildPercentageDiscount", "triplePrice"),
            ("quadrupleChildPercentageDiscount", "quadruplePrice"),
        ):
            # NEW, 2026-09-18: when max_occupancy has ruled this occupancy out entirely (a
            # physical impossibility, not merely "unpriced"), a discount for it can never apply
            # either - checked first so a row's own stray discount value can't resurrect an
            # occupancy this room/cabin genuinely cannot sell. Deliberately narrower than "any
            # occupancy that isn't sold" (which would also exclude a row's own explicit discount
            # whenever the price itself was simply left blank) - that broader question is
            # unchanged from before this rule existed.
            required_occupancy = _MONEY_KEY_REQUIRED_OCCUPANCY.get(occupancy_key)
            if (max_occupancy_int is not None and required_occupancy is not None
                    and max_occupancy_int < required_occupancy):
                continue
            source_value = None
            if price.get(extra) not in (None, ""):
                source_value = price[extra]
            elif fallback_child_discount_percentage not in (None, "") and occupancy_key in cleaned:
                source_value = fallback_child_discount_percentage
            if source_value is None:
                continue
            pct, was_clamped = _clamp_child_discount_percentage(source_value)
            if pct is None:
                continue
            cleaned[extra] = pct
            if was_clamped and notes is not None:
                notes.append(
                    f"{extra} was {source_value} - capped to {pct:g}% (Travel Compositor has no "
                    f"upper limit of its own here, so an uncapped value could make the child's "
                    f"price wildly wrong, e.g. free-plus-refund on a >100% discount).")
        if not any(k in cleaned for k in _MONEY_KEYS):
            continue

        # PRICE ORDERING GUARD (product owner, 2026-11-07): singlePrice >= doublePrice >=
        # triplePrice >= quadruplePrice ALWAYS, because fewer people sharing a room = each person
        # pays more. A violation means the AI misread the document (e.g. treating a per-room total
        # as a per-person price for single occupancy). Flag it loudly so the human catches it
        # before publishing — a singlePrice lower than doublePrice means one person could book the
        # room at less than half the cost, causing real financial loss.
        if notes is not None:
            amounts = []
            for key in _MONEY_KEYS:
                m = cleaned.get(key)
                if m is not None and isinstance(m, dict):
                    try:
                        amt = float(m.get("amount", 0))
                    except (TypeError, ValueError):
                        amt = 0.0
                    amounts.append((key, amt))
            for i in range(len(amounts) - 1):
                higher_key, higher_amt = amounts[i]
                lower_key, lower_amt = amounts[i + 1]
                if higher_amt < lower_amt:
                    label = row.get("name") or f"{row.get('startDate', '?')} - {row.get('endDate', '?')}"
                    notes.append(
                        f"⚠️ PRICE ORDER WARNING in '{label}': {higher_key} ({higher_amt}) is LOWER "
                        f"than {lower_key} ({lower_amt}). This is almost certainly wrong — fewer "
                        f"people sharing a room should mean a HIGHER per-person price, not lower. "
                        f"Please check the source document.")

        # QUADRUPLE PRICE DEFAULT (product owner, 2026-11-07): if quadruplePrice is absent
        # but doublePrice exists, default quadruplePrice = doublePrice (a quad booking is
        # typically two double rooms, so each person pays the double-room rate).
        if "quadruplePrice" not in cleaned and "doublePrice" in cleaned:
            if max_occupancy_int is None or max_occupancy_int >= 4:
                cleaned["quadruplePrice"] = dict(cleaned["doublePrice"])
                if notes is not None:
                    notes.append(
                        "quadruplePrice defaulted to doublePrice (house rule: quad = two double rooms).")

        row["price"] = cleaned
        out.append(row)
    return out


def adjust_price_list_occupancy(price_list, *, mode, sign, value, round_up=True):
    """Bulk-adjust every occupancy price in a price_list in one step.

    Called by ui_components.render_price_adjust_control when a human wants to re-price a whole
    modality at once (e.g. "make all seasons 20% cheaper") rather than retype every occupancy cell.
    Adjusts only the four occupancy money keys (singlePrice / doublePrice / triplePrice /
    quadruplePrice); child-discount percentages are untouched (they follow the adult price
    automatically at booking time); supplements are not in price_list and are also untouched.

    mode:   "percent"  — multiply each amount by (1 + sign * value / 100)
            "absolute" — add sign * value to each amount
    sign:   -1 (cheaper) or +1 (more expensive)
    value:  non-negative number (the percent or currency amount the human typed)
    round_up: when True (always True from ui_components) the result passes through
              round_up_currency so the "no decimal prices" house rule is enforced.

    Returns a new list; the input list and its row dicts are not mutated.
    """
    out = []
    for row in (price_list or []):
        if not isinstance(row, dict):
            out.append(row)
            continue
        row = dict(row)
        price = dict(row.get("price") or {})
        for key in _MONEY_KEYS:
            money = price.get(key)
            if not isinstance(money, dict):
                continue
            amount = money.get("amount")
            if amount is None:
                continue
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                continue
            if amount != amount:  # NaN guard
                continue
            if mode == "percent":
                new_amount = amount * (1.0 + sign * value / 100.0)
            else:
                new_amount = amount + sign * value
            new_amount = max(0.0, new_amount)
            if round_up:
                new_amount = round_up_currency(new_amount)
            price[key] = dict(money, amount=new_amount)
        row["price"] = price
        out.append(row)
    return out


def _parse_price_list_date(row, key):
    """datetime.date, or None if the row is missing/unparseable at `key` ('startDate'/'endDate') -
    the shared guard fix_touching_season_boundaries and split_nested_price_list_seasons both use
    before doing any date arithmetic on a price_list row."""
    if not isinstance(row, dict):
        return None
    try:
        return datetime.date.fromisoformat(str(row.get(key) or ""))
    except ValueError:
        return None


def fix_touching_season_boundaries(price_list):
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-18, verbatim, with a real live Travel Compositor
    screenshot showing consecutive seasons on a published Modality sharing a boundary date - e.g.
    one row ending "21/12/2026" immediately followed by the next starting "21/12/2026"): "End
    date must be one day before next season start date." When two price_list entries for the SAME
    Modality are sorted by date and one row's endDate lands on the exact SAME calendar day as the
    next row's startDate, that single day is ambiguously claimed by both seasons at once - Travel
    Compositor's real behavior on this is exactly the kind of silent data corruption this app
    exists to prevent. Confirmed via follow-up (AskUserQuestion) to auto-fix this SILENTLY, with
    no note: shifting the earlier row's endDate back one calendar day is pure date housekeeping,
    not a content correction the human needs to be told about (unlike normalize_price_list's
    clamps/drops, which change what gets published and are always flagged via `notes`).

    Deliberately narrow: only fixes an EXACT boundary match between two rows that are otherwise
    consecutive in sorted-by-startDate order. A deeper/partial overlap - one season's dates
    genuinely CONTAINED WITHIN or crossing another's, not just touching at a shared edge - is a
    different, harder problem with no single correct date to shift; see
    split_nested_price_list_seasons for that case, which this function does not attempt and
    leaves completely untouched (its own containment check only ever look at rows that are
    strictly adjacent once sorted, and two rows where one contains the other are not "adjacent"
    in any useful sense - the container's start is normally far earlier than the nested row's).

    Rows with no parseable startDate/endDate are left exactly as given, appended at the end (same
    "never crash on bad data, just don't touch what can't be understood" convention as the rest
    of this module)."""
    parseable, unparseable = [], []
    for row in (price_list or []):
        if isinstance(row, dict) and _parse_price_list_date(row, "startDate") and _parse_price_list_date(row, "endDate"):
            parseable.append(dict(row))
        else:
            unparseable.append(row)
    parseable.sort(key=lambda r: r["startDate"])
    for i in range(len(parseable) - 1):
        if parseable[i]["endDate"] == parseable[i + 1]["startDate"]:
            fixed_end = _parse_price_list_date(parseable[i], "endDate") - datetime.timedelta(days=1)
            parseable[i]["endDate"] = fixed_end.isoformat()
    return parseable + unparseable


def split_nested_price_list_seasons(price_list):
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-18, verbatim, same real Travel Compositor screenshot
    as fix_touching_season_boundaries above): a "Peak Season (Excluding period within High
    Season)" row, 19/03/2027-29/03/2027, sat entirely INSIDE a separate "High Season" row,
    04/01/2027-30/04/2027, on the same Modality. His exact words: "If are two modalities in the
    same time, travel c gives an error, an extra modality has to be build." Two price_list rows
    on ONE Modality can never legitimately cover overlapping dates at different prices - Travel
    Compositor has no way to express "this window, nested inside a longer season, costs more" as
    a single option's price list (see normalize_price_list's own note on same-date-range rows
    being ADDED together, not chosen between) - so a genuinely nested sub-period has to become an
    entirely separate Modality/option of its own, with the containing season's price_list cut to
    leave a gap where the nested dates sit. Confirmed via follow-up (AskUserQuestion) to
    auto-split this rather than just flag it - the caller (flows/multi_tour.py) is the one that
    actually builds the new Modality object, since a price_list-only function like this one has
    no concept of Modality codes/hints/other Modality-level settings.

    Containment (not mere overlap) is the trigger: row B is "nested" inside row A when
    A.startDate <= B.startDate and B.endDate <= A.endDate and the two rows are not the identical
    range. A genuine partial overlap that ISN'T full containment (e.g. one season's dates run
    past the end of another without either fully containing the other) has no single obviously
    correct way to carve either side and is deliberately left alone here - not detected, not
    split, not even flagged by this function (the caller's own price_list still contains both
    rows unchanged, exactly as extracted, so nothing is silently lost; a human reviewing the
    Prices tab would still see the overlap and can fix it manually, same as before this feature).

    Multi-level nesting (a nested row that is ITSELF a container for a deeper-nested row) is also
    deliberately declined here - carving a hole out of a row that is itself about to be carved
    out and turned into a whole new Modality is a real, if rare, case, but getting the two cuts
    consistent with each other adds a lot of risk for a shape that hasn't actually been seen in a
    real document yet. Any row caught up in a multi-level chain like this is left in `remaining`
    completely untouched (as if it had never been examined at all) and reported by name/dates in
    the third return value, `unhandled_notes`, so the caller can warn a human instead of silently
    mishandling it.

    Returns (remaining, removed_nested, unhandled_notes):
      - remaining: the price_list with every genuinely-nested row's dates cut out of its
        container (a container can end up as 0, 1, or 2 rows depending on whether the nested
        window sits in the middle, or against one edge, of the container), sorted by startDate,
        with rows this function couldn't parse a startDate/endDate from passed through untouched
        at the end.
      - removed_nested: the nested rows themselves, completely unmodified (same startDate/
        endDate/price/name as extracted) - these are what the caller turns into a new Modality's
        own price_list.
      - unhandled_notes: human-readable strings describing any multi-level nesting chain this
        function declined to touch, empty in the overwhelming common case.
    """
    rows = list(price_list or [])
    parsed = []
    for idx, row in enumerate(rows):
        s, e = _parse_price_list_date(row, "startDate"), _parse_price_list_date(row, "endDate")
        if s is not None and e is not None:
            parsed.append((idx, row, s, e))
    by_idx = {idx: (row, s, e) for idx, row, s, e in parsed}

    # For every row, find the SMALLEST other row that fully contains it (smallest = most
    # specific container, in case of odd multi-container overlaps in the source data).
    container_of = {}
    for idx, row, s, e in parsed:
        best_idx, best_span = None, None
        for jdx, jrow, js, je in parsed:
            if jdx == idx or not (js <= s and e <= je and (js, je) != (s, e)):
                continue
            span = (je - js).days
            if best_span is None or span < best_span:
                best_idx, best_span = jdx, span
        if best_idx is not None:
            container_of[idx] = best_idx

    nested_by_container = {}
    for nested_idx, container_idx in container_of.items():
        nested_by_container.setdefault(container_idx, []).append(nested_idx)

    # Multi-level chains (a nested row that is also itself a container) are declined entirely -
    # every row in the chain (the deepest nested row, every intermediate container-that-is-also-
    # nested, and the outermost container) is pulled out of consideration and reported instead.
    declined_idx = set()
    unhandled_notes = []
    for idx in list(container_of.keys()):
        if idx in nested_by_container:  # idx is nested AND itself contains something -> a chain
            chain = {idx, container_of[idx]} | set(nested_by_container[idx])
            if not chain & declined_idx:  # report each chain once
                names = ", ".join(
                    f"'{by_idx[c][0].get('name') or (by_idx[c][1].isoformat() + ' to ' + by_idx[c][2].isoformat())}'"
                    for c in sorted(chain)
                )
                unhandled_notes.append(
                    f"Seasons {names} are nested more than one level deep - this needs a human "
                    f"to split manually, the app only auto-splits a single level of nesting.")
            declined_idx |= chain

    remaining, removed_nested = [], []
    for idx, row, s, e in parsed:
        if idx in declined_idx:
            remaining.append(row)
            continue
        if idx in container_of:
            removed_nested.append(row)
            continue
        nested_here = sorted(
            (n for n in nested_by_container.get(idx, []) if n not in declined_idx),
            key=lambda n: by_idx[n][1]
        )
        if not nested_here:
            remaining.append(row)
            continue
        cursor = s
        for n in nested_here:
            _, ns, ne = by_idx[n][0], by_idx[n][1], by_idx[n][2]
            if cursor < ns:
                piece_end = ns - datetime.timedelta(days=1)
                if cursor <= piece_end:
                    piece = dict(row)
                    piece["startDate"], piece["endDate"] = cursor.isoformat(), piece_end.isoformat()
                    remaining.append(piece)
            cursor = max(cursor, ne + datetime.timedelta(days=1))
        if cursor <= e:
            piece = dict(row)
            piece["startDate"], piece["endDate"] = cursor.isoformat(), e.isoformat()
            remaining.append(piece)

    unparseable = [row for i, row in enumerate(rows) if i not in by_idx]
    remaining = sorted(remaining, key=lambda r: r.get("startDate", "")) + unparseable
    return remaining, removed_nested, unhandled_notes


_TRANSFER_MAX_END_DATE = "2049-12-31"   # the house "runs indefinitely" date, as used for inventory


def normalize_supplement_time(value):
    """HH:MM for a supplement's time window, or None. Accepts '10pm', '22', '22:00', '22:00:00'."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm)?$", text)
    if not m:
        return None
    hour, minute, meridiem = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if hour == 24:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def build_transfer_supplement_vos(supplements, transfer_start_date="", transfer_end_date="",
                                   notes: Optional[List[str]] = None):
    """Mandatory transfer surcharges, as PERCENT or ABSOLUTE, scoped to a time window.

    CONFIRMED PRODUCT-OWNER RULES:
      - A transfer supplement is never optional. Optional extras (a child seat) are
        additionalServices, and this function is not where they go.
      - A percentage is sent AS a percentage. Travel Compositor applies "50%" to the base price
        itself, so the app sends amount=50 with type=PERCENT. Pre-calculating 50% into a currency
        figure would freeze the surcharge at whichever occupancy happened to be used for the
        arithmetic and mis-charge every other group size - that is the whole reason this is a
        percentage in the source document.
      - When the document states no dates for the surcharge, it inherits the TRANSFER's own
        validity window (falling back to today -> 2049-12-31), because a night surcharge is a
        property of the route for as long as the route is sold, not a separate season.
      - The time window may legitimately wrap past midnight (22:00 -> 08:00). That is stored as
        given; it is Travel Compositor's job to interpret it, and "fixing" it by splitting it into
        two windows would double the surcharge for anyone travelling across midnight.
      - CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be 0
        Euro." A 0-amount supplement was already dropped here (the `amount == 0` check below
        predates this rule), but silently - see build_supplement_vos' own docstring for the full
        rule and its "drop with a visible note" handling, now matched here too via `notes`."""
    out = []
    for s in (supplements or []):
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        amount = _safe_float(s.get("amount", 0))
        raw_type = str(s.get("type") or "").strip().upper()
        is_percent = raw_type in ("PERCENT", "PERCENTAGE", "%") or bool(s.get("is_percentage"))
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36"). Only when
        # this is a real currency amount (type=ABSOLUTE) - a PERCENT amount (e.g. 12.5%) is a
        # rate, not a document price, and must never be ceiling-rounded like money (see this
        # function's own docstring on why a percentage is sent as-is, never pre-calculated).
        if not is_percent:
            amount = round_up_currency(amount)
        if not name or amount == 0:
            if amount == 0 and name and notes is not None:
                notes.append(f"'{name}' had no price (0 Euro) - a supplement can never be 0 Euro, "
                             f"so it was dropped, not published. If this was meant to have a real "
                             f"charge, add the price and re-add it.")
            continue
        out.append(TransferSupplementVO(
            name=name,
            type="PERCENT" if is_percent else "ABSOLUTE",
            amount=amount,
            # CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): a supplement's own
            # start_date/end_date used to pass straight through unnormalized - only the
            # start_date_or_today(None) fallback (when nothing was stated at all) got ISO
            # defense. Both now go through to_iso_date first, same as every other date in this
            # module, so a non-ISO/ambiguous stated date is normalized before publish rather
            # than reaching the API as whatever raw string the extractor produced.
            startDate=(to_iso_date(s.get("start_date")) or transfer_start_date
                       or start_date_or_today(None)) or None,
            endDate=(to_iso_date(s.get("end_date")) or transfer_end_date or _TRANSFER_MAX_END_DATE) or None,
            startTime=normalize_supplement_time(s.get("start_time")),
            endTime=normalize_supplement_time(s.get("end_time")),
        ))
    return out


def build_transfer_additional_service_vos(items, default_currency: str = "EUR") -> List[TransferAdditionalServiceVO]:
    """OPTIONAL/on-request extras only (child seat, non-default guide language, etc) - see
    TransferAdditionalServiceVO's docstring for the confirmed shape. Factored out of
    build_transfer_payload so bulk_notes' "add this to every one of a supplier's transfers"
    flow can build the exact same VO a single-transfer upload would, rather than a
    hand-rolled approximation that could quietly drift from the real create/update path."""
    out = []
    for a in (items or []):
        if not isinstance(a, dict):
            continue
        svc_name = a.get("name") or ""
        if a.get("on_request") and "request" not in svc_name.lower():
            svc_name = f"{svc_name} (on request)".strip()
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36") -
        # round_up_currency applied as a code-enforced safety net on this document price.
        out.append(TransferAdditionalServiceVO(
            currency=a.get("currency") or default_currency,
            maximum=_safe_int(a.get("max_quantity", 1), fallback=1) or 1,
            price=round_up_currency(_safe_float(a.get("price", 0))),
            translations={"EN": TransferAdditionalServiceTranslation(name=svc_name)},
        ))
    return out


def _cancellation_ranges_from_tiers(tiers):
    """
    Converts AI-extracted cancellation_policy_tiers (the SOURCE's own stated
    fee tiers, e.g. [{"days": 91, "fee_percentage": 25}, ...] - already
    sanitized upstream by ai_extractor.py's _sanitize_cancellation_tiers)
    into (days, refund_percentage) pairs matching Travel Compositor's
    CancellationRange/TicketCancellationRange shape.

    CONFIRMED (schemas.py's CancellationRange.percentage docstring, checked
    against real data): TC's "percentage" field is the REFUND percentage,
    the INVERSE of how suppliers normally state their policy ("25% fee" ->
    75% refund) - converted here via refund% = 100 - fee%.

    ASSUMPTION (not independently confirmed against a real multi-tier
    example - only the single flat 30-days/100%-refund case is confirmed):
    each entry means "cancel at least `days` days before arrival -> refund
    `percentage`%", i.e. Travel Compositor applies the entry with the
    largest `days` threshold that is <= the actual number of days before
    arrival at cancellation time. Sorted descending by days to match that
    reading - review this against a real multi-tier tour/ticket on Travel
    Compositor once one is live, and adjust here if the actual behavior
    turns out to be different.

    STILL USED FOR: a human deliberately typing/editing tiers by hand (the bulk-cancellation
    screens' review tables, cancellation_links.py's saved company-wide/per-supplier defaults) -
    that is real, intentional input a person is choosing right now, not a supplier's document
    being auto-applied, so the FLOOR behavior below (protect against an accidentally-too-generous
    typed value, but otherwise honor what was typed) is exactly right there.

    NO LONGER FED FROM DOCUMENT EXTRACTION (product owner, 2026-09-04 - see this module's own
    _MIN_FULL_REFUND_NOTICE_DAYS comment for the full history): every one of builder.py's 5
    product builders (ClosedTour/Ticket/Transfer/Transport/Hotel) now passes None here instead of
    the document's own extracted cancellation_policy_tiers, regardless of what the supplier's
    contract states - see each builder's own "CANCELLATION POLICY" comment at its call site. This
    function itself is unchanged; only what auto-extraction feeds into it changed.

    CONFIRMED REAL RULE (human feedback): this used to be hardcoded to a
    flat 30-days/100%-refund default regardless of what the source document
    actually said. Returns None (not an empty list) when `tiers` is falsy,
    so callers can tell "use the existing flat default" apart from "the
    source genuinely wants a 0-day/0%-refund policy".
    """
    if not tiers:
        return None
    cleaned = []
    for t in tiers:
        if not isinstance(t, dict):
            continue
        days = t.get("days")
        fee_pct = t.get("fee_percentage")
        if not isinstance(days, (int, float)) or not isinstance(fee_pct, (int, float)):
            continue
        refund_pct = max(0.0, min(100.0, 100.0 - _safe_float(fee_pct)))
        cleaned.append((int(days), refund_pct))
    if not cleaned:
        return None

    # CONFIRMED STANDING RULE (product owner, 2026-08-24, updated 2026-12-01, 2026-12-06):
    # Full-refund (100%) tiers with days < 30 are pushed up to day 30 (no full
    # refund within 30 days). Partial-refund tiers below 30 are kept as stated.
    # Tiers at day 30 or above are kept as stated.
    # Exception: days=365 (Immediate) is always kept as-is — it is TC's wire
    # representation of "fee applies from the moment of booking" (365 = max advance
    # booking window) and is well above the 30-day floor so never needs adjusting.
    merged_by_day = {}
    for days, refund_pct in cleaned:
        if days < _MIN_FULL_REFUND_NOTICE_DAYS and refund_pct >= 100.0:
            effective_days = _MIN_FULL_REFUND_NOTICE_DAYS
        else:
            effective_days = days
        merged_by_day[effective_days] = max(refund_pct, merged_by_day.get(effective_days, -1.0))

    cleaned = sorted(merged_by_day.items(), key=lambda pair: pair[0], reverse=True)
    return cleaned


def cancellation_refund_at(ranges, days_before_arrival):
    """The refund% a customer would get cancelling with exactly `days_before_arrival` days'
    notice, under a policy expressed as `ranges` - a list of (days, refund_pct) tuples in the
    same shape _cancellation_ranges_from_tiers returns. Same reading as that function's own
    docstring: the tier with the largest days threshold that is <= the actual notice given
    wins. An empty/no-match result is 0.0 - matches Travel Compositor's own Cancellation tab
    caption on a record with no ranges set at all: "If empty, contract will be considered 100%
    non-refundable"."""
    applicable = [refund for days, refund in (ranges or []) if days <= days_before_arrival]
    return max(applicable) if applicable else 0.0


def existing_cancellation_at_least_as_strict(current_ranges, new_ranges):
    """True when `current_ranges` (a LIVE record's existing structured cancellation policy)
    already protects Momira at least as well as `new_ranges` would at every possible notice
    window - i.e. applying `new_ranges` on top could only ever make the policy MORE generous to
    the customer, never stricter, so the live record should be left untouched rather than
    overwritten.

    CONFIRMED REAL RULE (product owner, 2026-09-11): "the app shall not overwrite any
    cancellation, if there is an existing cancellation included, which is more strict: example:
    100 percent refund if cancelled 60 days or prior --> no cancellation [change]. BUT: if
    existing cancellation states 100% refund if cancelled 5 days or prior --> then we have to
    change it within Cancellation and also if mentioned in the voucher remarks. On default for
    Momira Travel is 100% refund if cancelled 30 days or prior." A 60-day threshold demands MORE
    advance notice than the 30-day default for the same full refund - stricter, protects Momira
    better, left alone. A 5-day threshold demands LESS notice - more generous to the customer
    than the house standard - must be brought back in line.

    Both inputs are lists of (days, refund_pct) tuples - a policy is a step function of notice-
    days (cancellation_refund_at, above), so this compares the two functions POINTWISE at every
    "days" breakpoint present in either list (sufficient - between breakpoints both functions
    are locally constant, so a violation can only start exactly at a breakpoint). Current is
    "at least as strict" only if it never grants MORE refund than new would, at any breakpoint.

    SPECIAL CASE - EMPTY current_ranges is NEVER treated as "already maximally strict", even
    though Travel Compositor's own UI treats an empty policy as 100% non-refundable (see this
    function's own docstring above) - in practice an empty policy overwhelmingly means "never
    configured" rather than a deliberate no-refund choice, and the entire point of the bulk
    cancellation tools (and cancellation_links.py) is to GIVE every live service a real policy.
    So an empty `current_ranges` always returns False (the new policy should be applied)."""
    if not current_ranges:
        return False
    breakpoints = sorted({d for d, _ in current_ranges} | {d for d, _ in (new_ranges or [])})
    for b in breakpoints:
        if cancellation_refund_at(current_ranges, b) > cancellation_refund_at(new_ranges, b):
            return False
    return True


_DEFAULT_CANCELLATION_VOUCHER_TEXT = ""  # Cancellation terms go in TC's structured fields, not remarks.


def _cancellation_voucher_text(cancellation_policy_text, cancellation_tiers, default_text=_DEFAULT_CANCELLATION_VOUCHER_TEXT):
    """
    CONFIRMED REAL RULE (product owner): "For all services, we have to check the document
    or the URL, if the paper on the policy states something different, we have to include
    that to ALL services in the cancellation and in the Voucher remarks." - whatever
    cancellation policy actually applies (the source's own stated terms, OR our standing
    30-day/100%-refund default when the source states nothing) must ALWAYS be visible as
    plain text on the customer/staff-facing voucher, for every product type - not just
    reflected in the structured cancellationRanges/cancellation field.

    This used to be inconsistent across products (found while implementing this rule):
      - ClosedTour: voucherRemarks was hardcoded to "" always - the document's own stated
        cancellation policy was silently dropped from the voucher entirely, every time.
      - Ticket: voucherRemarks fell back to "" whenever nothing was extracted - the
        structured field correctly got the 30-day/100% default, but the voucher itself
        stayed blank about it, showing no cancellation info at all in the default case.
      - Transfer: went blank whenever the source HAD stated real tiers but the AI hadn't
        also produced a separate natural-language summary alongside them - so a genuinely
        different, document-stated policy could still silently vanish from the voucher.
    Single shared helper now used by every product builder (ClosedTour/Ticket/Transfer,
    and Transport once built) so this can't drift out of sync again.

    CONFIRMED BUG FIX (product owner, 2026-09-03): "We can't write this information on the
    Conditions shown to the customer: More than 24 hours before the excursion: no cancellation
    fee. Less than 24 hours before the excursion: 100% of the excursion price charged. --> We
    have our own condition which is 30 days or prior for 100% and we use tour condition because
    we could make money out of it." `cancellation_tiers` here is already the FLOORED structured
    policy (see _cancellation_ranges_from_tiers's own docstring - a supplier tier more lenient
    than Momira's 30-day/100%-refund house standard gets pushed out to 30 days there). This
    function used to return the SOURCE's raw natural-language cancellation_policy_text verbatim
    FIRST, before ever looking at the (correctly floored) tiers - so the customer-facing voucher
    text could still describe the supplier's real, more lenient wording (e.g. "24 hours' notice")
    even though the structured policy Travel Compositor actually enforces had already been
    floored to 30 days. That handed the customer a MORE GENEROUS cancellation window than the one
    genuinely in effect - exactly the revenue the house floor exists to protect, and the opposite
    of what "Condition" is supposed to communicate.

    CONFIRMED FINAL RULE (product owner, 2026-09-04 - see _cancellation_ranges_from_tiers's own
    docstring and _MIN_FULL_REFUND_NOTICE_DAYS's module-level comment for the full history):
    `cancellation_tiers` is now always None at every real call site (all 5 callers get it from
    _cancellation_ranges_from_tiers, which now always returns None), so the tier-formatting
    branch below is unreachable in practice today - kept, not deleted, since it's still directly
    testable and becomes live again with a one-line reversal of that other function, same
    reasoning as leaving this function's own parameters in place. The `cancellation_policy_text`
    raw-source-text fallback that used to sit here as priority (2) is REMOVED outright (not just
    deprioritized) - the exact same "hand the customer a more generous window than the one
    genuinely in effect" problem the 2026-09-03 fix closed for the tiers branch was still open
    for this one: a supplier's own stated wording (e.g. "48 hours' notice, 50% fee") could still
    reach the voucher verbatim whenever no structured tiers existed to prioritize over it. Now:
    (1) synthesize from cancellation_tiers if ever passed (dead path today, see above); (2)
    otherwise, always the standing 30-day/100%-refund default text - never the source's own
    words, so the voucher can never describe a policy Momira doesn't actually enforce.
    """
    if cancellation_tiers:
        # CONFIRMED PRODUCT-OWNER RULE (2026-09-11): "please change also the writting
        # structure... as in the remarks are no bullet points allowed, we just need to write a
        # text without '-'." Same underlying request as the 2026-08-25 Ticket-modality-Remarks
        # rule (_strip_bullet_points's own docstring), now extended to every Voucher Remarks
        # write this shared synthesizer produces (Transport, Transfer, ClosedTour, Ticket, and
        # anywhere else cancellation_tiers is a real tier list - see this module's own docstring
        # for the current call sites). Each tier is its own line under the "Cancellation
        # Policy:" header, same as before - only the leading "- " marker is gone.
        # parse_cancellation_tiers_from_voucher_text (below) already tolerates a leading "-"/"•"
        # or none at all on each line, so this is a safe one-way change: old bulleted text
        # already live on a record still parses correctly, and this function simply stops
        # writing new bullets from now on.
        lines = ["Cancellation Policy:"]
        for days, refund_pct in cancellation_tiers:
            fee_pct = round(100.0 - refund_pct, 2)
            if fee_pct <= 0:
                lines.append(f"Free cancellation if cancelled at least {days} days before arrival.")
            elif days >= 365:
                # days=365 means "Immediate" in TC — the max advance booking window,
                # so this tier covers every booking from the moment it is made.
                if refund_pct <= 0:
                    lines.append("No refund — cancellation fee applies immediately from the moment of booking.")
                else:
                    lines.append(f"{fee_pct:g}% cancellation fee applies immediately from the moment of "
                                  f"booking ({refund_pct:g}% refund).")
            elif refund_pct <= 0:
                # CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): a tier means "cancel
                # AT LEAST `days` days BEFORE arrival -> this refund" (see
                # _cancellation_ranges_from_tiers's own confirmed semantics) - the exact same
                # window the free-cancellation branch above phrases correctly. This branch used
                # to say "within {days} days OF arrival" instead - the OPPOSITE condition (close
                # to arrival, not far from it) - so the voucher told the customer the reverse of
                # what the structured refund tier actually grants.
                lines.append(f"No refund if cancelled less than {days} days before arrival.")
            else:
                lines.append(f"{fee_pct:g}% cancellation fee if cancelled less than {days} days before "
                              f"arrival ({refund_pct:g}% refund).")
        return "\n".join(lines)
    # cancellation_policy_text (the source's own raw wording) is deliberately never returned -
    # see this function's own docstring, CONFIRMED FINAL RULE 2026-09-04.
    return default_text


# Mirror EXACTLY the sentence shapes _cancellation_voucher_text (above) can produce, so a piece
# of text this same synthesizer wrote earlier can be read back into (days, refund_pct) tiers.
# Order matters: more specific patterns (day-of-arrival / partial-fee) must be tried before the
# generic full-refund/no-refund ones only where a match could otherwise be ambiguous - in
# practice every pattern here has a distinct fixed phrase, so order doesn't actually matter, but
# kept in the same order as the branches that emit them for easy comparison.
_VOUCHER_FREE_RE = re.compile(
    r"^Free cancellation if cancelled at least (\d+) days? before arrival\.$", re.IGNORECASE)
_VOUCHER_NO_REFUND_DAY_OF_RE = re.compile(
    r"^No refund for cancellations on the day of arrival or no-shows\.$", re.IGNORECASE)
_VOUCHER_PARTIAL_DAY_OF_RE = re.compile(
    r"^([\d.]+)%\s*cancellation fee on the day of arrival or for no-shows \(([\d.]+)%\s*refund\)\.$",
    re.IGNORECASE)
# "Immediate" phrasing (days=365 in TC wire format) written by _cancellation_voucher_text.
_VOUCHER_NO_REFUND_IMMEDIATE_RE = re.compile(
    r"^No refund — cancellation fee applies immediately from the moment of booking\.$", re.IGNORECASE)
_VOUCHER_PARTIAL_IMMEDIATE_RE = re.compile(
    r"^([\d.]+)%\s*cancellation fee applies immediately from the moment of booking \(([\d.]+)%\s*refund\)\.$",
    re.IGNORECASE)
_VOUCHER_NO_REFUND_RE = re.compile(
    r"^No refund if cancelled less than (\d+) days? before arrival\.$", re.IGNORECASE)
_VOUCHER_PARTIAL_RE = re.compile(
    r"^([\d.]+)%\s*cancellation fee if cancelled less than (\d+) days? before arrival "
    r"\(([\d.]+)%\s*refund\)\.$", re.IGNORECASE)


def parse_cancellation_tiers_from_voucher_text(text):
    """Best-effort reverse of _cancellation_voucher_text - given a piece of customer-facing
    text, returns the (days, refund_pct) tiers it states, or None if the text can't be
    confidently parsed (never guesses).

    WHY THIS EXISTS (product owner, 2026-09-11): "the cancellation policy is required to ALL
    services: Ticket, ClosedTour and Hotels too. But most likely ClosedTours and Hotels have a
    more strict policy" - i.e. existing_cancellation_at_least_as_strict's "don't overwrite an
    already-stricter policy" rule must also protect Hotel (and, for the identical reason,
    Transfer), which have NO structured cancellationRanges field at all (confirmed - Hotel via
    real Swagger, see schemas.ContractHotelVO's own docstring; Transfer via a live before/after
    GET diff, see claude/transfer-cancellation-no-structured-field-2026-09-11.md). Their ONLY
    record of the current policy is the free-text voucher/description snippet, so THIS is what
    makes the strictness check possible there at all.

    ONLY ever recognizes text this exact codebase's OWN _cancellation_voucher_text synthesizer
    could have written (every phrase pattern above matches one of its branches exactly,
    including the flat default sentence for cancellation_tiers=None) - it does NOT attempt to
    parse a supplier's own free-form wording, a hand-edited sentence, or anything that doesn't
    match one of these exact shapes. That is deliberate: a wrong guess here could silently
    conclude "existing is strict enough" when it isn't (letting a bulk run skip a row that
    should have been updated) or the reverse (letting it overwrite a genuinely stricter,
    differently-worded policy) - either is worse than admitting "can't tell" and asking a human
    to look, which is what a None return means to every caller.

    Recognizes MULTIPLE bullet lines (a multi-tier policy) under a "Cancellation Policy:"
    header - if EVEN ONE line fails to match a known shape, the WHOLE result is None (a partial
    parse could hide a tier and understate how generous the real policy is)."""
    if not text:
        return None
    stripped = text.strip()
    if stripped == _DEFAULT_CANCELLATION_VOUCHER_TEXT.strip():
        return [(30, 100.0)]

    lines = [ln.strip() for ln in stripped.split("\n") if ln.strip()]
    if not lines:
        return None
    if lines[0].lower() == "cancellation policy:":
        lines = lines[1:]
    if not lines:
        return None

    tiers = []
    for line in lines:
        line = re.sub(r"^[-•]\s*", "", line).strip()
        m = _VOUCHER_FREE_RE.match(line)
        if m:
            tiers.append((int(m.group(1)), 100.0))
            continue
        m = _VOUCHER_NO_REFUND_DAY_OF_RE.match(line)
        if m:
            tiers.append((0, 0.0))
            continue
        m = _VOUCHER_PARTIAL_DAY_OF_RE.match(line)
        if m:
            tiers.append((0, _safe_float(m.group(2))))
            continue
        m = _VOUCHER_NO_REFUND_IMMEDIATE_RE.match(line)
        if m:
            tiers.append((365, 0.0))
            continue
        m = _VOUCHER_PARTIAL_IMMEDIATE_RE.match(line)
        if m:
            tiers.append((365, _safe_float(m.group(2))))
            continue
        m = _VOUCHER_NO_REFUND_RE.match(line)
        if m:
            tiers.append((int(m.group(1)), 0.0))
            continue
        m = _VOUCHER_PARTIAL_RE.match(line)
        if m:
            tiers.append((int(m.group(2)), _safe_float(m.group(3))))
            continue
        return None  # one unrecognized line makes the whole parse untrustworthy
    return tiers or None


def _locked_on_update(existing_snapshot, field, fallback, label=""):
    """On an UPDATE, the LIVE record wins for fields that are properties of the service
    itself rather than of the document being read.

    CONFIRMED REAL RULE (product owner): "if updating a service it never has to be asked
    for code (it is set already), it never has to be asked for the currency (it also is
    set), it also never has to be asked for the min and max passenger."

    Those values were fixed when the service was created and are already live. A rate sheet
    arriving in July is a statement about PRICES, not about what currency the contract is
    denominated in - so letting the Step-2 dropdown (which defaults to EUR and is asked
    before anyone knows whether this is a create or an update) overwrite a live USD contract
    silently re-denominates every price on it. Same for occupancy limits: shrinking
    maxOccupancy on a live transfer invalidates bookings already taken against it.

    Returns (value, was_inherited) so a caller can say on screen where the value came from -
    an inherited value that looks like a chosen one is its own kind of trap."""
    if not existing_snapshot:
        return fallback, False
    current = existing_snapshot.get(field)
    if current in (None, "", []):
        return fallback, False
    return current, True


_STRAY_HTML_BLOCK_BREAK_RE = re.compile(r"</?\s*(?:p|div|br|li|ul|ol|h[1-6]|tr|table)\s*/?\s*>", re.IGNORECASE)
_STRAY_HTML_TAG_RE = re.compile(r"<[^<>]+>")


def strip_stray_html(text):
    """CONFIRMED REAL RULE (product owner, 2026-08-25): "in no text never shall i see this html
    code styles: </p>. We have to be more careful." Plain-text customer-facing fields (a Ticket's
    Voucher Remarks, description, name, meeting point summary, and the equivalent fields on every
    other product) must never carry raw HTML markup - unlike ClosedTour's included/excluded,
    which genuinely IS meant to be HTML (Travel Compositor's own API expects `<ul><li>` there, see
    that field's own extraction rule) - this is for every field that ISN'T that.

    A stray `<p>`/`</p>`/`<br>` etc. can reach a plain-text field from more than one place: a
    web-sourced document (get_page_text already strips tags via BeautifulSoup, but a copy-pasted
    snippet or a differently-fetched page might not have gone through it), or the model itself
    echoing HTML-formatting habits it was explicitly told to use for a DIFFERENT field (like
    ClosedTour's included/excluded) into this one instead. Rather than relying only on "the
    prompt says plain text" - which the fields already mostly say, and it still got through - this
    is a code-level safety net applied at the point every product's voucher text is finalized.

    Block-level tags become a newline FIRST (so removing "</p><p>" doesn't just weld two
    paragraphs together with no separation left behind), then every remaining tag is stripped
    outright, HTML entities are decoded (&amp; -> &, &nbsp; -> a real space), and the whitespace
    that stripping can leave behind (3+ blank lines, runs of spaces/tabs) is collapsed. Safe to
    call on text that never had any HTML in it - it's a no-op in that case."""
    if not text:
        return text
    text = _STRAY_HTML_BLOCK_BREAK_RE.sub("\n", text)
    text = _STRAY_HTML_TAG_RE.sub("", text)
    text = _html_module.unescape(text)
    # &nbsp; decodes to U+00A0 (a real, but non-breaking, space) - normalize it to an ordinary
    # space so it collapses like any other whitespace below instead of surviving as an
    # invisible-but-different character customer-facing text should never carry.
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _append_if_new(base_text, addition):
    """Appends `addition` to `base_text` unless it's already there (a plain substring check),
    keeping repeated composition idempotent. CONFIRMED PRODUCT-OWNER RULE (2026-09-08): "the old
    Code, and only the old code, must be deleted and the new Code must be added. All other
    informations in the Voucher remarks must stay, as long as the conditions itself has not
    changed." On a Transfer/Transport UPDATE (see build_transfer_payload/build_transport_
    payloads), `base_text` starts as the service's EXISTING LIVE voucher text rather than a
    fresh recomposition - so a piece that's already there (the deterministic cancellation-policy
    text, an unchanged standing note, an unchanged what-to-bring line) must not be bluntly
    re-appended as a duplicate every single time this runs. A genuinely NEW addition (one not
    already present) still lands normally. Blank/whitespace-only additions are always a no-op."""
    addition = (addition or "").strip()
    if not addition:
        return base_text or ""
    if base_text and addition in base_text:
        return base_text
    return f"{base_text}\n\n{addition}".strip() if base_text else addition


def _with_manual_notes(voucher_text, extracted_data):
    """Appends the human's manual notes to whatever voucher text was already built.

    Manual notes are things a person knows that the supplier's document doesn't say -
    "the pickup spot moved to the new terminal", "this supplier's cancellation terms
    changed in March". They arrive on the extracted-data dict under 'manual_notes',
    already composed by service_notes.compose_manual_notes() from the supplier-wide
    standing note plus anything typed for this one service.

    APPENDED, never substituted: a note is extra context, not a correction to what was
    extracted. Dropping the document's own cancellation policy because someone added a
    remark would be a silent, customer-visible data loss - so both always survive, with
    the note last since it's the more recent and more specific information.

    Applied through the extracted-data dict rather than a new function parameter so the
    five builders' signatures (and every caller of them) stay unchanged.

    This is also the LAST step in every one of the five products' voucher-text composition
    (see the docstring on strip_stray_html) - stripping stray HTML here right before returning
    means whatever fed into this (the document's own extracted text, what-to-bring, the
    cancellation policy, this note itself) all get cleaned in one place, for every product,
    rather than needing the same fix repeated five times."""
    note = ((extracted_data or {}).get("manual_notes") or "").strip()
    combined = _append_if_new(voucher_text, note)
    return strip_stray_html(combined)


def format_what_to_bring_line(items_text):
    """Turns the stored what_to_bring text - a newline-separated "- Item" list, per
    ai_extractor.py's own extraction format (e.g. "- Passports\\n- Sun cream\\n- Pocket torch") -
    into the single voucher-text LINE the product owner asked for.

    CONFIRMED PRODUCT-OWNER FIX (2026-09-03): "if mentioned What to bring and we include them in
    the Voucher remark, just write it like this: 'What to bring: Example 1, Example 2 etc'" -
    replacing the previous multi-line "What to bring:\\n- Item\\n- Item\\n- Item" block, which is
    what both _with_what_to_bring (below) and ui_components.merge_what_to_bring_into_voucher_
    remarks used to write. Shared here so both call sites - the four products that keep What to
    bring as its own field, and Ticket's up-front merge - format it identically and can't drift
    apart. Strips each line's leading "- " bullet before joining; a line with no bullet (e.g. a
    human just typed free text) passes through unchanged. Returns "" if there's nothing to say."""
    raw = (items_text or "").strip()
    if not raw:
        return ""
    items = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("- "):
            line = line[2:].strip()
        elif line.startswith("-"):
            line = line[1:].strip()
        if line:
            items.append(line)
    if not items:
        return ""
    result = f"What to bring: {', '.join(items)}"
    return result[:250]


def _with_what_to_bring(voucher_text, extracted_data):
    """Appends the document's own "what to bring"/packing list to whatever voucher text was
    already built.

    CONFIRMED REAL RULE (product owner, 2026-08-24): "If the document or the URL states
    something like: Please remember to bring: Passports, Sun Cream, pocket-torch, Tissue, Hat -
    we should also mention this at the voucher remarks, as this information is great information
    for the customer." Same rollout pattern as _cancellation_voucher_text - a single shared
    helper used by every product builder (ClosedTour/Ticket/Transfer/Transport/Hotel) so it can't
    be added to some products and forgotten on others.

    APPENDED, never substituted: this is additional customer-facing information, not a
    correction to the cancellation text. Placed AFTER the cancellation text but BEFORE manual
    notes (manual notes stay last - see _with_manual_notes' own docstring for why).

    Formatting delegated to format_what_to_bring_line - see its docstring for the 2026-09-03
    single-line-comma-separated fix."""
    block = format_what_to_bring_line((extracted_data or {}).get("what_to_bring"))
    return _append_if_new(voucher_text, block)


_ENTRANCE_FEE_TITLE_SUFFIX = " (Entrance fees not included)"
_ENTRANCE_FEE_VOUCHER_BULLET = "• Entrance fees are NOT included in this price."


# Canonical ISO 639-1 code -> display name for the languages a Ticket Modality can offer at the
# same price. Single source of truth: app.py's Language Options multiselect imports this same
# dict (as LANGUAGE_CODE_NAMES) rather than keeping its own copy, so the codes shown to a human
# while editing and the names written into a published ticket's Includes (see
# same_price_language_includes_line below) can never drift apart.
LANGUAGE_CODE_NAMES = {
    "EN": "English", "FR": "French", "SL": "Slovenian", "PL": "Polish", "DE": "German",
    "SK": "Slovak", "HU": "Hungarian", "NL": "Dutch", "ES": "Spanish", "TR": "Turkish",
    "RU": "Russian", "NO": "Norwegian", "SV": "Swedish", "RO": "Romanian", "CS": "Czech",
    "EL": "Greek", "FI": "Finnish", "PT": "Portuguese", "DA": "Danish", "IT": "Italian",
}


def same_price_language_includes_line(languages):
    """CONFIRMED PRODUCT-OWNER REQUEST (2026-08-25): "whenever there are one or more language[s]
    for the same price (and therefore for the base modality) available, then we just write 'You
    can choose between Language A-speaking Guide or Language B-speaking Guide'." Only meaningful
    with 2+ languages - a single-language Modality has nothing to choose between, so this returns
    None (no line added) when `languages` has fewer than two entries.

    Deliberately built here, deterministically, rather than left to the AI to phrase in the
    source document's own words - this is the one place the exact customer-facing wording is
    guaranteed to match every ticket, regardless of how (or whether) the supplier's own document
    described the language choice."""
    names = [LANGUAGE_CODE_NAMES.get(c, c) for c in (languages or []) if c]
    if len(names) < 2:
        return None
    guides = [f"{n}-speaking Guide" for n in names]
    if len(guides) == 2:
        joined = f"{guides[0]} or {guides[1]}"
    else:
        joined = ", ".join(guides[:-1]) + f" or {guides[-1]}"
    return f"You can choose between {joined}"


def _ticket_name_with_entrance_fee_notice(name, extracted_data):
    """CONFIRMED REAL RULE (product owner, 2026-08-24): "if the Ticket description from the
    supplier says, no Entrance fees included, this information must be stated in the Title
    within (), as this information is very important." Ticket-only (the request named tickets
    specifically) - see extracted_data["entrance_fees_excluded"] (ai_extractor.py) for how the
    fact itself gets detected.

    Never mutates extracted_data["ticket_name"] itself - the title shown back to the human in
    the editable Name field must stay exactly what they typed/what was extracted, or re-running
    this on the same data (e.g. a "rebuild payload" click) would append the suffix again every
    time. This returns a fresh display string computed from the unmodified base name instead,
    used only for what actually gets published."""
    base = strip_stray_html((name or "").strip())
    if not (extracted_data or {}).get("entrance_fees_excluded"):
        return base
    if base.lower().endswith(_ENTRANCE_FEE_TITLE_SUFFIX.strip().lower()):
        # Already there verbatim (e.g. the AI echoed it into the name itself) - don't double up.
        return base
    return f"{base}{_ENTRANCE_FEE_TITLE_SUFFIX}" if base else base


def _strip_bullet_points(text):
    """Removes a leading bullet/list marker ("•", "-", or "*", followed by a space) from the
    start of each line, without touching anything else on the line.

    CONFIRMED PRODUCT-OWNER RULE (2026-08-25): "please in the Remarks of Modality within Ticket,
    no Bullet points." ticket_cancellation_voucher_text (see build_ticket_payloads) is composed
    from several pieces that DO use bullet/list markers on purpose elsewhere - the entrance-fee
    notice is deliberately "displayed as a bullet point" on the customer-facing Voucher Remarks
    (see _with_entrance_fee_notice's own docstring: "this information is very important"), and a
    synthesized cancellation policy lists one "- " line per tier (see _cancellation_voucher_text).
    Those stay exactly as they are on the Voucher Remarks field (TicketDatasheetEN.voucherRemarks)
    - only the Ticket MODALITY's own separate Remarks field (ContractTicketModalityVO.remarks,
    Travel Compositor's per-modality "Condition"/Remarks screen) gets this plain-line version, so
    the same underlying information still reaches both places, just without a marker character on
    the modality screen specifically.

    Only strips a marker that's genuinely a LIST marker - at the very start of the line (after
    any leading whitespace), followed by a space - so "3-5 people" or "2 * 3" are never touched;
    only "- Free cancellation..." or "• Entrance fees..." are."""
    if not text:
        return text
    lines = []
    for line in text.split("\n"):
        stripped = line.lstrip()
        match = re.match(r"^[•\-*]\s+(.*)$", stripped)
        if match:
            leading_ws = line[:len(line) - len(stripped)]
            lines.append(leading_ws + match.group(1))
        else:
            lines.append(line)
    return "\n".join(lines)


def _sentences_from_lines(text):
    """Converts multi-line text into a single line of properly punctuated sentences.
    Each non-empty line becomes a sentence ending with a period, separated by a space."""
    if not text:
        return text
    parts = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line[-1] not in ".!?:":
            line += "."
        parts.append(line)
    return " ".join(parts)


def _with_entrance_fee_notice(voucher_text, extracted_data):
    """Same rule as _ticket_name_with_entrance_fee_notice above, for the Voucher Remarks side:
    "...and it shall be displayed as a bullet point at the Voucher Remark, as this information
    is very important." PREPENDED rather than appended, unlike _with_what_to_bring/
    _with_manual_notes - deliberately the FIRST thing a human or customer reads in the voucher
    text, since a missing entrance fee is exactly the kind of detail that gets missed if it's
    buried under the cancellation policy and packing list."""
    if not (extracted_data or {}).get("entrance_fees_excluded"):
        return voucher_text
    voucher_text = (voucher_text or "").strip()
    if _ENTRANCE_FEE_VOUCHER_BULLET in voucher_text:
        return voucher_text
    return f"{_ENTRANCE_FEE_VOUCHER_BULLET}\n\n{voucher_text}".strip() if voucher_text else _ENTRANCE_FEE_VOUCHER_BULLET


_PRICE_COLUMN_ALIASES = {
    "singleprice": "singlePrice", "single": "singlePrice", "sgl": "singlePrice",
    "doubleprice": "doublePrice", "double": "doublePrice", "dbl": "doublePrice",
    "tripleprice": "triplePrice", "triple": "triplePrice", "tpl": "triplePrice",
    "quadrupleprice": "quadruplePrice", "quadruple": "quadruplePrice",
    "quad": "quadruplePrice", "qdp": "quadruplePrice",
}

# CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): coerce_price_list_shape used to only
# know about the 4 money columns above - a row's tripleChildPercentageDiscount/
# quadrupleChildPercentageDiscount (normalize_price_list's ONLY child-price mechanism for a
# Closed Tour price list, see that function's own docstring) had no alias entry, so it resolved
# to `canon = None` and was silently dropped on every "Tell AI what to fix" merge or table
# re-render - a documented 50%-off 3rd/4th child publishing at full price. These aren't money
# columns (no currency/amount split), so they get their own alias table and their own,
# simpler copy-through in the loop below instead of being forced through _money_or_none.
_CHILD_DISCOUNT_COLUMN_ALIASES = {
    "triplechildpercentagediscount": "tripleChildPercentageDiscount",
    "triplechilddiscount": "tripleChildPercentageDiscount",
    "quadruplechildpercentagediscount": "quadrupleChildPercentageDiscount",
    "quadruplechilddiscount": "quadrupleChildPercentageDiscount",
}


def coerce_price_list_shape(rows, currency="EUR"):
    """Force a price list into the one shape the screens and the payload expect.

    CONFIRMED REAL CRASH (product owner, ClosedTour modality): "Tell AI what to fix" returned a
    price_list whose rows carried `price` as a bare number rather than the nested per-occupancy
    object, and the pricing table died on `price.get(...)` with an AttributeError - taking the
    whole screen down and pointing at a line of display code that was not at fault.

    THE REAL DEFECT WAS UPSTREAM: apply_clarification merges whatever the model returns straight
    into the working data, with nothing checking the shape. Any field can come back malformed;
    price_list is simply the one that gets rendered into a table immediately afterwards. So this
    runs at BOTH ends - when a clarification is merged, and again when the table is built - and
    it never raises, because a screen that cannot draw itself is worse than a row that needs
    fixing by hand.

    Returns (rows, notes). `notes` names anything that could not be read confidently, so the
    human is told rather than left with a quietly emptied row.
    """
    out, notes = [], []
    for index, row in enumerate(rows or []):
        label = f"row {index + 1}"
        if not isinstance(row, dict):
            notes.append(f"{label} was not a price row at all and was dropped")
            continue
        entry = {k: v for k, v in row.items() if k not in ("price",)}
        prices = {}

        raw = row.get("price")
        if isinstance(raw, dict):
            for key, value in raw.items():
                canon = _PRICE_COLUMN_ALIASES.get(str(key).strip().lower())
                if canon:
                    if isinstance(value, dict):
                        amount = value.get("amount")
                        row_currency = value.get("currency") or currency
                    else:
                        amount, row_currency = value, currency
                    if amount in (None, ""):
                        continue
                    try:
                        prices[canon] = {"amount": float(amount), "currency": row_currency}
                    except (TypeError, ValueError):
                        notes.append(f"{label}'s {canon} was not a number and was left blank")
                    continue
                # CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): a row's own
                # tripleChildPercentageDiscount/quadrupleChildPercentageDiscount used to have no
                # alias entry at all, so it silently fell through and was lost - see the comment
                # above _CHILD_DISCOUNT_COLUMN_ALIASES.
                discount_canon = _CHILD_DISCOUNT_COLUMN_ALIASES.get(str(key).strip().lower())
                if discount_canon and value not in (None, ""):
                    try:
                        prices[discount_canon] = float(value)
                    except (TypeError, ValueError):
                        notes.append(f"{label}'s {discount_canon} was not a number and was left blank")
        elif raw not in (None, ""):
            # A bare number. It could mean per person, or the double rate, or a total - and
            # each reading bills a different amount. Refusing to guess: the dates survive so
            # the row stays visible and editable, and the note says exactly what to do.
            notes.append(f"{label} had a single unlabelled price ({raw}) with no occupancy - "
                         f"enter it under the right column")

        # A very common alternative shape: the occupancies (and child discounts) sitting on the
        # row itself, rather than nested inside "price".
        for key, value in row.items():
            key_lower = str(key).strip().lower()
            canon = _PRICE_COLUMN_ALIASES.get(key_lower)
            if canon and canon not in prices and value not in (None, ""):
                if isinstance(value, dict):
                    value = value.get("amount")
                try:
                    prices[canon] = {"amount": float(value), "currency": currency}
                    entry.pop(key, None)
                except (TypeError, ValueError):
                    pass
                continue
            discount_canon = _CHILD_DISCOUNT_COLUMN_ALIASES.get(key_lower)
            if discount_canon and discount_canon not in prices and value not in (None, ""):
                try:
                    prices[discount_canon] = float(value)
                    entry.pop(key, None)
                except (TypeError, ValueError):
                    pass

        entry["price"] = prices
        entry["startDate"] = str(entry.get("startDate") or "")
        entry["endDate"] = str(entry.get("endDate") or "")
        out.append(entry)
    return out, notes


_OCCUPANCY_KEY_ALIASES = ("occupancy", "pax", "headcount", "passengers", "people", "persons", "n")
_AMOUNT_KEY_ALIASES = ("amount", "price", "total", "value")
# CONFIRMED PRODUCT-OWNER REQUEST (2026-08-13): "when child age is between 2 and 12, we must add
# a child price column next to adult price in pricing table" - a per-row child rate alongside
# each Occupancy row's adult amount. Kept as its own optional key (never required, never drops a
# row for lacking it) so existing adult-only rows/tests are unaffected.
_CHILD_AMOUNT_KEY_ALIASES = ("child_amount", "childamount", "child_price", "childprice", "child")


def resolve_ticket_child_price_ratio(base_adult_price, base_children_price):
    """
    The Adult->Child price ratio to apply across an Occupancy table's per-row Child Price column,
    derived from the already-extracted flat base_adult_price/base_children_price fields (these
    are extracted for EVERY Ticket regardless of price_type - see ai_extractor.py's
    "CRITICAL RULE for base_children_price" - so they're reusable here even for an
    Occupancy-priced Ticket that never uses them directly in its own payload).

    CONFIRMED PRODUCT-OWNER RULE (2026-08-13): "If not other stated, the child price = adult
    price. If Document says child between 2 to 11.99 50% off, the child price = adult price/2."
    i.e. default ratio 1.0 (matches the extractor's own "no distinct child rate -> equal to
    adult" default), or whatever discount ratio the source document's stated child price implies.

    Defensive against every "adult price not usefully known" case (0, missing, negative, NaN) by
    always falling back to 1.0 rather than dividing by zero or publishing a nonsensical ratio.
    """
    adult = _safe_float(base_adult_price)
    child = _safe_float(base_children_price)
    if adult <= 0 or child < 0:
        return 1.0
    ratio = child / adult
    if ratio <= 0:
        return 1.0
    return ratio


def coerce_ticket_occupancy_prices_shape(rows, max_cap=_MAX_OCCUPANCY_PAX):
    """Force a Ticket Modality's occupancy_prices into the one shape the pricing screen and the
    payload builder expect: a list of {"occupancy": int, "amount": float} rows, each optionally
    carrying a "child_amount": float too (see _CHILD_AMOUNT_KEY_ALIASES above).

    CONFIRMED REAL RISK (product owner, "the Ask AI tool is almost useless"): "Tell AI what to
    fix" merges whatever the model returns straight into the working data with nothing checking
    the shape (see apply_clarify_changes' docstring - price_list already learned this lesson the
    hard way). occupancy_prices is exactly as exposed: since the Ticket pricing redesign made
    Occupancy the primary/default pricing shape (see render_ticket_pricing_editor), a price
    correction on a Ticket Modality ("the 4-pax price should be 120") almost always needs to
    write occupancy_prices now - and a model that writes the wrong key name (e.g. "pax"/"price"
    instead of "occupancy"/"amount", easy to do since those are natural English words for the
    same thing) would otherwise have every row silently read as occupancy=1 by the pricing
    screen's own fallback-to-1 parsing, collapsing 9 rows into one and losing the rest - a
    correction that looks successful (green checkmark) but quietly wrecks the price table.

    Same pattern as coerce_price_list_shape: never raises, accepts common key aliases, drops
    what it genuinely cannot read (rather than guessing), and always returns (rows, notes) so
    the human is told exactly what happened rather than shown a table that silently lost data.
    """
    if not isinstance(rows, list):
        return [], [f"the AI's occupancy_prices reply wasn't a list of rows (got {type(rows).__name__}) "
                     f"and was ignored - please correct the price(s) directly in the table instead"]

    seen = {}
    seen_child = {}
    notes = []
    for index, row in enumerate(rows):
        label = f"row {index + 1}"
        if not isinstance(row, dict):
            notes.append(f"occupancy_prices {label} was not a price row at all and was dropped")
            continue

        occ_raw = None
        for key in _OCCUPANCY_KEY_ALIASES:
            if row.get(key) not in (None, ""):
                occ_raw = row.get(key)
                break
        amt_raw = None
        for key in _AMOUNT_KEY_ALIASES:
            if row.get(key) not in (None, ""):
                amt_raw = row.get(key)
                break
        child_raw = None
        for key in _CHILD_AMOUNT_KEY_ALIASES:
            if row.get(key) not in (None, ""):
                child_raw = row.get(key)
                break

        if occ_raw is None or amt_raw is None:
            notes.append(f"occupancy_prices {label} was missing a pax count or a price and was dropped")
            continue
        try:
            occ = int(float(occ_raw))
            amt = float(amt_raw)
        except (TypeError, ValueError):
            notes.append(f"occupancy_prices {label} had a non-numeric pax count or price and was dropped")
            continue
        if occ < 1 or occ > max_cap:
            notes.append(f"occupancy_prices {label} named {occ} pax, outside the bookable 1-{max_cap} "
                         f"range, and was dropped")
            continue
        if occ in seen:
            notes.append(f"occupancy_prices had two rows for {occ} pax - kept the later one ({amt})")
        seen[occ] = amt

        if child_raw is not None:
            try:
                seen_child[occ] = float(child_raw)
            except (TypeError, ValueError):
                notes.append(f"occupancy_prices {label} had a non-numeric child price - that row's "
                             f"child price was dropped (adult price kept)")

    out = []
    for n in sorted(seen):
        entry = {"occupancy": n, "amount": seen[n]}
        if n in seen_child:
            entry["child_amount"] = seen_child[n]
        out.append(entry)
    return out, notes


def sold_occupancies(price_list):
    """Which occupancies this tour actually sells, read from its own price list."""
    sold = set()
    for row in (price_list or []):
        price = row.get("price") if isinstance(row, dict) else None
        if not isinstance(price, dict):
            continue
        for key in _MONEY_KEYS:
            block = price.get(key)
            amount = block.get("amount") if isinstance(block, dict) else block
            if amount not in (None, ""):
                sold.add(key)
    return sold


# CONFIRMED HOUSE RULE (product owner, 2026-08-26): "Single is max one child, double is max 2 child
# and triple is max 2 child - only if not different stated." Quadruple has no stated house default -
# left at 0 (matches the one real example seen: RAK-2/StandardPrivate's own Quadruple bracket showed
# "Max quadruple extra child" = 0 in Travel Compositor's screen).
# CONFIRMED (product owner, 2026-12-01): single=1, double=1, triple=0, quadruple=0
_EXTRA_CHILD_HOUSE_DEFAULTS = {"singlePrice": 1, "doublePrice": 1, "triplePrice": 0, "quadruplePrice": 0}
_EXTRA_CHILD_OVERRIDE_KEYS = {"singlePrice": "single", "doublePrice": "double",
                              "triplePrice": "triple", "quadruplePrice": "quadruple"}


def compute_extra_child_plan(extra_child_allowed, price_list, overrides=None):
    """The recommended "Extra child allowed" + per-bracket max-extra-child numbers for a ClosedTour
    Modality, computed for display only.

    CONFIRMED REAL LIMITATION (product owner, 2026-08-26): Travel Compositor's own Modality screen has
    an "Extra child allowed" checkbox plus a "Max [bracket] extra child" number next to each occupancy
    price - but a real GET on a live option that has both set (RAK-2/StandardPrivate) came back with
    NEITHER field in the JSON, only the same singlePrice/doublePrice/triplePrice/quadruplePrice +
    tripleChildPercentageDiscount/quadrupleChildPercentageDiscount already modeled in schemas.py. So
    this is genuinely admin-screen-only today - there is no confirmed API field to write these to. This
    function only computes what a human should go type into that screen after publishing; it is not
    sent to Travel Compositor.

    Only occupancies this tour actually sells (per sold_occupancies) get a number - an occupancy with
    no price can't have an extra child either, same "occupancies must agree" rule used elsewhere
    (strip_unsold_supplement_occupancies).

    overrides: the document's own stated max-extra-child numbers, if any, keyed "single"/"double"/
    "triple"/"quadruple" (see ai_extractor.py's extra_child_max_overrides) - a bracket's own explicit
    value (including 0) always wins over the house default; a missing/None value falls back to it.

    Returns {"allowed": bool, "brackets": [{"label": "Single", "max_extra_child": 1}, ...]} - brackets
    only lists occupancies this tour sells, empty if extra_child_allowed is false."""
    allowed = bool(extra_child_allowed)
    sold = sold_occupancies(price_list)
    overrides = overrides if isinstance(overrides, dict) else {}
    brackets = []
    if allowed:
        for money_key, default_count in _EXTRA_CHILD_HOUSE_DEFAULTS.items():
            if money_key not in sold:
                continue
            override_key = _EXTRA_CHILD_OVERRIDE_KEYS[money_key]
            stated = overrides.get(override_key)
            try:
                count = int(stated) if stated not in (None, "") else default_count
            except (TypeError, ValueError):
                count = default_count
            brackets.append({
                "label": money_key.replace("Price", "").capitalize(),
                "max_extra_child": count,
            })
    return {"allowed": allowed, "brackets": brackets}


_SUPPLEMENT_OCCUPANCY_FIELDS = {
    "singlePrice": "single_price", "doublePrice": "double_price",
    "triplePrice": "triple_price", "quadruplePrice": "quadruple_price",
}


def strip_unsold_supplement_occupancies(supplements, price_list):
    """Zero any supplement occupancy the tour does not actually sell.

    CONFIRMED HOUSE RULE (product owner): "If no price in Triple or in Quadruple, there can't be
    any price for triple or quadruple in the supplement neither - it goes hand in hand."

    Enforced in code rather than left to the extraction prompt, because it is a consistency rule
    BETWEEN two separate parts of the payload, and a model has no reliable way to hold both in
    view at once. The failure it prevents is quiet: a triple supplement on a tour with no triple
    rate is not rejected by the API - it sits there attached to an occupancy that was never sold.

    Returns (supplements, notes). The notes name every amount removed, so nothing disappears
    without the human being told which supplement and which occupancy."""
    sold = sold_occupancies(price_list)
    if not sold:
        # No prices at all yet: there is nothing to be consistent WITH, and stripping here would
        # empty every supplement on a half-filled screen.
        return list(supplements or []), []

    out, notes = [], []
    for supplement in (supplements or []):
        if not isinstance(supplement, dict):
            continue
        row = dict(supplement)
        for money_key, field in _SUPPLEMENT_OCCUPANCY_FIELDS.items():
            if money_key in sold:
                continue
            value = row.get(field)
            try:
                has_value = value not in (None, "") and float(value) != 0
            except (TypeError, ValueError):
                has_value = False
            if has_value:
                occupancy = field.replace("_price", "")
                notes.append(f"'{row.get('name') or 'unnamed supplement'}' had a {occupancy} "
                             f"amount ({value}), but this tour sells no {occupancy} rate — removed")
            row[field] = 0
        out.append(row)
    return out, notes


def per_night_occupancy_prices(nights, per_night_rate):
    """Single and double totals from a per-night rate.

    CONFIRMED HOUSE RULE (product owner): "for ClosedTours Nile Cruises, the prices are generally
    per night. Single price = Number of ClosedTour nights x Cost per night. Double price =
    (Number of ClosedTour nights x Cost per night)/2 (as two people share the costs)."

    The halving is not a discount: the quoted rate buys the cabin, and two people sharing it each
    pay half of it. Triple and quadruple are deliberately NOT derived the same way - an occupancy
    that the document does not price is not sold, and inventing it by dividing by three would
    create a bookable rate nobody agreed to."""
    try:
        nights = int(nights)
        rate = float(per_night_rate)
    except (TypeError, ValueError):
        return None, None
    if nights <= 0 or rate <= 0:
        return None, None
    single = round(nights * rate, 2)
    return single, round(single / 2, 2)


def build_room_package_transfer_occupancy_prices(
        nights, room_rate_per_night, room_max_occupancy, package_price_per_adult,
        transfer_one_way_rate=0, package_price_per_child=None, transfer_one_way_rate_return=None):
    """Per-occupancy ClosedTour Modality prices for a resort/room-category tour where the final
    price is the SUM of several independently-priced components, rather than one single rate.

    CONFIRMED HOUSE RULE (product owner, 2026-09-27), built from a real Our Jungle Resorts /
    Khao Sok contract requiring Room + mandatory Package + Transfer to all be reconciled into one
    ClosedTour price (National Park Fees are deliberately excluded - see the separate
    park-fee-as-voucher-note handling, not a price component):

    "a closedtour must understand: Room costs (land-based accommodation charged separately per
    room type/season) the different seasons of this room prices and add them always to the
    modality. Transfers must be also calculated to the holiday package tours from the beginning...
    It includes room + package + transfer."

    Per-occupancy formula (N = 1/2/3/4 for single/double/triple/quadruple):
        price(N) = (room_rate_per_night x nights / N)
                 + package_price_per_adult (or package_price_per_child for the child column)
                 + ((transfer_one_way_rate + transfer_one_way_rate_return) / N)

    ROOM: same per-night-times-nights-divided-by-occupancy math as per_night_occupancy_prices
    above (the quoted rate buys the WHOLE room; two/three/four people sharing it each pay a
    fraction) - see that function's own docstring for why halving is not a discount.

    TRANSFER: CONFIRMED (product owner, 2026-09-27, real numbers from the same contract): a
    transfer table gives ONE-WAY rates only, so the round trip is the one-way rate used TWICE
    (once for arrival, once for departure) - "the 4090 is one way price and must be used double
    for return price." That total is then divided by the SAME occupancy count as the room -
    "transfer total price must be devided be the total pax price" - so it contributes a
    per-person share exactly like every other component here. Pass a different
    transfer_one_way_rate_return only when the arrival and departure legs genuinely use different
    rates (e.g. two different pickup/drop-off cities); it defaults to the same rate as the
    arrival leg (a same-city round trip, the ordinary case).

    OCCUPANCY CAP: only occupancy tiers the room actually sells are returned.
    room_max_occupancy caps this (e.g. a "Double" room category with max_occupancy=2 returns only
    singlePrice/doublePrice - never an invented triplePrice/quadruplePrice for a room nobody can
    book three or four people into). Also capped at 4 regardless, since Travel Compositor's own
    Modality price schema only has four occupancy slots - a room whose real max_occupancy exceeds
    4 (e.g. a "2 Storey Family" sleeping 6) has that excess flagged in the returned notes rather
    than silently dropped or invented.

    Returns (prices, notes) where prices is {"single_price": ..., "double_price": ..., ...} with
    only the keys the room's occupancy actually supports (adult figures; pass
    package_price_per_child to also get "single_child_price" etc.), and notes lists anything that
    had to be capped or couldn't be computed (e.g. a missing/zero room rate)."""
    notes = []
    try:
        nights = int(nights)
    except (TypeError, ValueError):
        nights = 0
    try:
        room_rate_per_night = float(room_rate_per_night)
    except (TypeError, ValueError):
        room_rate_per_night = 0.0
    try:
        room_max_occupancy = int(room_max_occupancy)
    except (TypeError, ValueError):
        room_max_occupancy = 0
    try:
        package_price_per_adult = float(package_price_per_adult)
    except (TypeError, ValueError):
        package_price_per_adult = 0.0
    try:
        transfer_one_way_rate = float(transfer_one_way_rate or 0)
    except (TypeError, ValueError):
        transfer_one_way_rate = 0.0
    transfer_one_way_rate_return = (
        transfer_one_way_rate if transfer_one_way_rate_return is None else transfer_one_way_rate_return)
    try:
        transfer_one_way_rate_return = float(transfer_one_way_rate_return or 0)
    except (TypeError, ValueError):
        transfer_one_way_rate_return = 0.0
    has_child_price = package_price_per_child is not None
    try:
        package_price_per_child = float(package_price_per_child) if has_child_price else None
    except (TypeError, ValueError):
        package_price_per_child = None
        has_child_price = False

    if nights <= 0 or room_rate_per_night <= 0 or room_max_occupancy <= 0:
        return {}, ["Could not compute room+package+transfer pricing: nights, room rate, and "
                     "room max occupancy must all be positive."]

    transfer_round_trip_total = transfer_one_way_rate + transfer_one_way_rate_return

    effective_max_occupancy = min(room_max_occupancy, 4)
    if room_max_occupancy > 4:
        notes.append(
            f"This room category's stated max occupancy is {room_max_occupancy}, but Travel "
            f"Compositor's Modality price only has 4 occupancy slots (single/double/triple/"
            f"quadruple) - capped at quadruple. Review whether this room needs its own manual "
            f"handling for the extra {room_max_occupancy - 4} guest(s).")

    # CONFIRMED HOUSE RULE (product owner, 2026-09-27): "Overall rule: we round up, we do not
    # write in any price 0,75 it will be 1 or 30,89 will be 31." Every occupancy-tier amount here
    # comes from dividing a total by 1/2/3/4, which routinely produces a fraction - round_up_currency
    # (numeric_helpers.py) always takes the ceiling, never rounds to nearest or floors.
    occupancy_labels = {1: "single", 2: "double", 3: "triple", 4: "quadruple"}
    prices = {}
    for occ in range(1, effective_max_occupancy + 1):
        label = occupancy_labels[occ]
        room_share = (room_rate_per_night * nights) / occ
        transfer_share = transfer_round_trip_total / occ
        prices[f"{label}_price"] = round_up_currency(
            room_share + package_price_per_adult + transfer_share)
        if has_child_price:
            prices[f"{label}_child_price"] = round_up_currency(
                room_share + package_price_per_child + transfer_share)
    return prices, notes


def resolve_child_age_band(stated_min, stated_max, default_min=2, default_max=12):
    """The child age band to publish, given whatever the document stated.

    CONFIRMED HOUSE RULE (product owner): "When the document says minimum child age (e.g. 7),
    then this must be added to the child age allowed. The range for children would be then
    7 to 12." So a stated MINIMUM replaces the house floor; the ceiling stays at the house
    maximum unless the document names a different one.

    A MISSING ceiling never becomes the minimum: "children from 7" with nothing said about an
    upper age gives 7-12, not 7-7. A zero-width band would bill every 7-to-12-year-old as an
    infant, and the payload would validate perfectly while doing it.

    An INVERTED band (min above max) is repaired rather than published, by lifting the ceiling
    to meet the minimum - the only reading of "children from 14" that still sells anything.

    What this deliberately does NOT do is second-guess a ceiling the document actually stated.
    If both ends come back as 7, that is left alone and flagged on the review screen instead:
    it might be a model error, or the source might really say it, and only a human looking at
    the document can tell.

    Note what a raised minimum MEANS downstream: below it, a traveller is an infant, not a
    rejected booking. Travel Compositor has no "under-N not accepted" field on this record, so
    a genuine refusal has to be written into the description - see the extraction prompt."""
    def _age(value, fallback):
        if value is None or value == "":
            return fallback
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return fallback

    low = _age(stated_min, default_min)
    high = _age(stated_max, default_max)
    # A stated minimum must not drag the ceiling down with it (failure mode 1).
    if high < low:
        high = max(low, _age(default_max, 12))
    return low, high


def build_supplement_vos(supplements: List[Dict[str, Any]], notes: Optional[List[str]] = None,
                          voucher_notes: Optional[List[str]] = None) -> List[SupplementVO]:
    """
    Converts the app's internal flat supplement dicts (name/price/single_price/
    double_price/triple_price/quadruple_price/mandatory/on_request/applies_to/
    travel_start_date/travel_end_date) into the real SupplementVO wire shape.

    Factored out of build_closed_tour_payloads() so it can also be used
    standalone - e.g. when adding a brand-new Modality to an ALREADY-LIVE
    tour: that Modality's own supplements need to be folded into the tour's
    existing (already-live) supplements list via a follow-up PUT, entirely
    independent of building a full ContractClosedTourVO payload.

    CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be 0
    Euro. If so, then there is a mistake. In short, a supplement with 0 Euro costs does not
    exist and does not need to be included." Confirmed via follow-up (AskUserQuestion) to apply
    across every product type that has a Supplement concept (Hotel/ClosedTour/Ticket/Transfer),
    to supersede the earlier "free supplement" concept entirely (no more intentional 0-price
    supplements, even ones a document explicitly calls "free"/"complimentary"), and to be
    handled as drop-with-a-visible-note rather than a silent drop or a hard publish block. A
    supplement where EVERY priced field (flat price, single/double/triple/quadruple) comes out
    to 0 is therefore dropped here entirely - never built into a SupplementVO, never published -
    with a human-readable reason appended to `notes` (when the caller passes a list) so nothing
    disappears without the human being told which supplement and why, same "flag it, don't
    silently change it" convention as strip_unsold_supplement_occupancies/pricing_notes/
    child_discount_clamp_notes elsewhere in this file.

    THIS REPLACES the earlier `free` flag on SupplementVO (the "free room upgrade" case is no
    longer a supported outcome - it is now indistinguishable from a mis-extracted missing price,
    per the product owner's own framing of the rule, and is dropped exactly the same way).
    `notes` is optional and defaults to None (silently discarded) so existing callers that
    don't care about the reason keep working unchanged; pass a list to collect them.

    CONFIRMED FOLLOW-UP RULE (product owner, 2026-09-27, verbatim): "The required holiday dinner
    must be added in the voucher remark, as this supplement is with no cost but it is important
    to know for the client. So if supplement has no costs, we must add it to the voucher remark."
    `notes` above is an INTERNAL review note (never shown to the client) - a genuinely free but
    important supplement (e.g. a "Required Holiday Dinner (24/31 December)" the source lists at
    no charge) still needs to reach the CLIENT somehow even though it can never be published as a
    priced Supplement. `voucher_notes` (optional, same default-None/opt-in shape as `notes`)
    collects a customer-facing sentence for each dropped free supplement, meant to be appended
    into the ClosedTour's own voucherRemarks by the caller - same "informational note instead of
    a price" pattern already used for park_fee_notes/Transfer location_notes.
    """
    supplements_list = []
    for s in (supplements or []):
        price_val = _safe_supplement_price(s.get("price", 0))
        single_val = _safe_supplement_price(s.get("single_price", price_val), fallback=price_val)
        double_val = _safe_supplement_price(s.get("double_price", price_val), fallback=price_val)
        triple_val = _safe_supplement_price(s.get("triple_price", 0))
        quadruple_val = _safe_supplement_price(s.get("quadruple_price", 0))

        if price_val == 0 and single_val == 0 and double_val == 0 and triple_val == 0 and quadruple_val == 0:
            _supp_name = s.get("name") or "unnamed supplement"
            if notes is not None:
                notes.append(f"'{_supp_name}' had no price (0 Euro) in any "
                             f"occupancy - a supplement can never be 0 Euro, so it was dropped, not "
                             f"published. If this was meant to have a real charge, add the price and "
                             f"re-add it.")
            if voucher_notes is not None and s.get("name"):
                voucher_notes.append(f"{_supp_name} is included at no extra charge.")
            continue

        # NOTE: the confirmed schema's singlePrice/doublePrice/etc are inherently
        # per-person amounts (that's what "per occupancy" means in this API).
        # "Per Pax" unchecked is tracked for the human's own clarity, but we don't
        # have a confirmed API field for a genuinely flat/non-per-pax supplement
        # charge - if you need that, verify with Travel Compositor directly.
        travel_windows = []
        if s.get("travel_start_date") and s.get("travel_end_date"):
            travel_windows = [{"start": s["travel_start_date"], "end": s["travel_end_date"]}]

        # CONFIRMED PRODUCT-OWNER CORRECTION: "Supplement within ClosedTour is set only once and
        # applies to ALL Modalities to the ClosedTour." An empty modalityCodes is exactly how
        # Travel Compositor spells that, so it is now ALWAYS empty.
        #
        # THIS REVERSES AN EARLIER FIX OF MINE, and the earlier reasoning was wrong. Seeing one
        # supplement listed against three room categories, I read it as triple-charging and
        # scoped each supplement to a single Modality. But a ClosedTour supplement is a property
        # of the TOUR - one optional Abu Simbel excursion, offered whichever cabin you booked -
        # so scoping it to one Modality meant a client in any other cabin could not buy it at
        # all. Nothing would have looked wrong on screen; the excursion would simply never be
        # offered. Any `applies_to` still arriving from an older draft is ignored.
        supplements_list.append(SupplementVO(
            translations={"EN": SupplementTranslation(name=s.get("name", ""))},
            price=SupplementPriceVO(singlePrice=single_val, doublePrice=double_val,
                                   triplePrice=triple_val, quadruplePrice=quadruple_val),
            modalityCodes=[],   # empty = every Modality on this tour
            mandatory=bool(s.get("mandatory", False)),
            onRequest=bool(s.get("on_request", False)),
            # HOUSE RULE (product owner, confirmed): a ClosedTour supplement is NEVER
            # refundable. The schema defaults this to True, so leaving it unset was quietly
            # publishing every optional excursion and upgrade as refundable - the opposite of
            # the commercial terms. Set explicitly rather than relying on any default.
            refundable=False,
            # CONFIRMED HOUSE RULE (product owner, 2026-09-18): "a supplement can never be 0
            # Euro" - a genuinely all-zero supplement is now dropped above before ever reaching
            # here (see this function's own docstring), so whatever survives to this point
            # always carries a real charge in at least one occupancy. free is therefore always
            # False now - kept as an explicit field (not just the schema default) so this isn't
            # mistaken for an oversight.
            free=False,
            travelWindows=travel_windows,
        ))
    return supplements_list


_SUPPLEMENT_NAME_PRICE_PATTERNS = [
    # "(+15%)", "(15%)", "+15 %", "15%" - percentage figures, with or without a leading +/-
    # sign or surrounding parens/spaces.
    re.compile(r"\(?\s*[+-]?\d+(?:[.,]\d+)?\s*%\s*\)?"),
    # A currency symbol glued to a number in either order: "$15", "15$", "€15.50", "15 EUR",
    # "USD 15" - covers the common symbols/codes this app already uses (see CURRENCY_OPTIONS).
    re.compile(r"\(?\s*[$€£]\s*\d+(?:[.,]\d+)?\s*\)?"),
    re.compile(r"\(?\s*\d+(?:[.,]\d+)?\s*[$€£]\s*\)?"),
    re.compile(r"\(?\s*(?:USD|EUR|GBP|CHF)\s*\d+(?:[.,]\d+)?\s*\)?", re.IGNORECASE),
    re.compile(r"\(?\s*\d+(?:[.,]\d+)?\s*(?:USD|EUR|GBP|CHF)\s*\)?", re.IGNORECASE),
]


def sanitize_supplement_name(name):
    """CONFIRMED REAL RULE (product owner, 2026-08-24): "within the supplement name, please do
    not write any% to it and never a price, because the client can see that information and he
    should not see it." A Ticket Modality's Supplements-by-dates entries publish their `name` as
    customer-facing text (TicketSupplementTranslation.name, shown on the voucher/booking) - the
    percentage or currency figure behind a surcharge (e.g. an AI-composed "Tet Holiday Surcharge
    (+15%)", or a human typing "Easter surcharge $15" straight from the supplier's own contract
    wording) is exactly the kind of internal pricing detail that must never reach the customer.

    Strips percentage figures ("15%", "(+15%)") and currency amounts (symbol or 3-letter code,
    either side of the number: "$15", "15 EUR") out of the name, then tidies up whatever
    separator punctuation is left behind (a stray "()", a dangling " - ", double spaces) so the
    result still reads as a clean label rather than leaving visible seams. Falls back to
    "Seasonal surcharge" if stripping leaves nothing usable, matching build_ticket_supplement_vos'
    own existing blank-name fallback.

    Applied in TWO places, same dual-safety-net pattern as the Modality-window date defaulting/
    clipping: render_ticket_modality_supplements_editor (ui_components.py) cleans it the moment a
    human saves the table, so what's shown on screen always matches what will publish; this
    function is called again here as the final, unconditional check right before the wire
    payload is built, so a name that reached this point some other way (straight from AI
    extraction, or a future code path that never goes through the UI editor) still can't leak
    pricing."""
    text = (name or "").strip()
    if not text:
        return text
    for pattern in _SUPPLEMENT_NAME_PRICE_PATTERNS:
        text = pattern.sub(" ", text)
    # Tidy up what stripping can leave behind: an empty "()", a dangling "-"/"," separator that
    # used to connect the label to the now-removed figure, doubled-up whitespace.
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"[-,]\s*$", "", text.strip())
    text = re.sub(r"^\s*[-,]", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" -,")
    return text or "Seasonal surcharge"


def build_ticket_supplement_vos(supplements: List[Dict[str, Any]], modality_start: str = "",
                                 modality_end: str = "", notes: Optional[List[str]] = None) -> List[TicketSupplementVO]:
    """
    Converts the app's internal flat Ticket-Modality supplement dicts (name/
    adult_price_supplement/children_price_supplement/infant_price_supplement/
    start_date/end_date) into the real TicketSupplementVO wire shape.

    CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be 0
    Euro. If so, then there is a mistake... does not need to be included." Applied here exactly
    as in build_supplement_vos (ClosedTour) - see that function's own docstring for the full
    rule and its "drop with a visible note, not a silent drop or a hard block" handling. A
    supplement where adult/children/infant price supplements are ALL 0 is dropped before it
    reaches this function's date-window logic below, with a human-readable reason appended to
    `notes` when the caller passes a list.

    CORRECTED 2026-08-12 (product owner): an earlier version of this codebase
    treated Tickets as having no supplements at all - wrong. The main Ticket
    record has none, but ContractTicketModalityVO DOES carry its own
    `supplements: List[TicketSupplementVO]`, confirmed against the real
    schema.

    CONFIRMED REAL CORRECTION (product owner, 2026-08-24): "extra costs within tickets are
    supplement by dates. No need to distinguish that at the app. All Extra costs are Supplement
    by dates." Reverses the 2026-08-12/13 split that sent a priced CHOICE (a foreign-language
    guide, a Seat-in-Coach option) to its own separate Modality while only a genuinely dated
    change (a seasonal table, a holiday surcharge) came here - Travel Compositor's own Ticket
    Modality screen has exactly ONE mechanism for any of this ("Supplements by dates"), so the
    app no longer invents a second one. Every priced extra is a supplement now.

    CONFIRMED REAL RULE, same message: "Make sure, that supplements can be adjusted by dates
    within the modality time." TicketSupplementVO has no optional-date fallback - every entry
    needs a real startDate/endDate - so rather than silently DROPPING a row that has no dates of
    its own (the common case for something like a guide-language surcharge that simply always
    applies), it now defaults to the Modality's OWN start_date/end_date, and any row's dates that
    reach outside that window get clipped INTO it - a supplement can never be "live" when its own
    Modality isn't. modality_start/modality_end are the resolved values already used to build
    this same Modality's startDate/endDate (see build_ticket_payloads), so the two can never
    silently disagree.
    """
    m_start = (modality_start or "").strip()
    m_end = (modality_end or "").strip()
    supplements_list = []
    for s in (supplements or []):
        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - checked first, before any date-window logic, since a 0-priced row never
        # needs those computed at all.
        if (_safe_float(s.get("adult_price_supplement", 0)) == 0
                and _safe_float(s.get("children_price_supplement", 0)) == 0
                and _safe_float(s.get("infant_price_supplement", 0)) == 0):
            if notes is not None:
                notes.append(f"'{s.get('name') or 'unnamed supplement'}' had no price (0 Euro) for "
                             f"adults, children or infants - a supplement can never be 0 Euro, so it "
                             f"was dropped, not published. If this was meant to have a real charge, "
                             f"add the price and re-add it.")
            continue
        # CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): `(value or "").strip()`
        # crashes with an uncaught AttributeError if `value` is a non-string truthy object (e.g.
        # a datetime.date the extractor or a merge produced instead of a string) - `value or ""`
        # evaluates to the object itself (truthy), and .strip() doesn't exist on it. That
        # propagates straight out of build_ticket_payloads uncaught (the enclosing try/except
        # only catches ValidationError/ValueError/TypeError), crashing the whole ticket build
        # instead of degrading gracefully like every other malformed field in this function.
        # str(...) first matches normalize_supplement_time's own established defensive pattern.
        raw_start = str(s.get("start_date") or "").strip() or m_start
        # CONFIRMED REAL BUG (audit, 2026-08-28): the two clips below only ever move `start`
        # UP and `end` DOWN into the Modality's window - neither checks the other side. A
        # supplement whose own start already falls AFTER the Modality's end (a mistyped year,
        # or a date the source document only implies) used to have its `end` clipped down to
        # m_end while `start` was left untouched, producing startDate > endDate - a range that
        # can never be live. Worse, when the clipped endDate still lands in the FUTURE, nothing
        # caught it: expired_dated_supplements only checks endDate < today, so a not-yet-past
        # end date sailed through as an inverted range, straight to the live API.
        #
        # Caught here instead, BEFORE any clipping, against m_end specifically - m_end is never
        # floored (unlike m_start, which start_date_or_today floors up to today for a Modality
        # whose real historical start has passed - see the caller in build_ticket_payloads).
        # That distinction matters: a genuinely past supplement (e.g. a expired Peak Season
        # window from 2024, on a Modality whose OWN start got floored to today) must NOT be
        # caught here - dropping it would hide it, when the existing expired_dated_supplements
        # check further down is what's supposed to surface it as "expired" instead. Only a
        # supplement whose own start is impossibly after the Modality's real, stable end is
        # dropped here - that combination can never have been valid at any point, floored start
        # or not.
        if m_end and raw_start > m_end:
            continue
        start = raw_start
        end = str(s.get("end_date") or "").strip() or m_end
        # Clip into the Modality's own window rather than publish a supplement that claims to
        # be live before the Modality starts or after it ends.
        if m_start and start < m_start:
            start = m_start
        if m_end and end > m_end:
            end = m_end
        if not start or not end:
            continue
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up. So if there's a price of 35 and 10 cents, we would
        # say 36"). Unlike Transport's same-named adultPriceSupplement/etc (a computed DELTA
        # between two already-rounded prices, see build_transport_payloads), this is a genuine
        # absolute document price - round_up_currency applied as a code-enforced safety net.
        supplements_list.append(TicketSupplementVO(
            adultPriceSupplement=round_up_currency(_safe_float(s.get("adult_price_supplement", 0))),
            childrenPriceSupplement=round_up_currency(_safe_float(s.get("children_price_supplement", 0))),
            infantPriceSupplement=round_up_currency(_safe_float(s.get("infant_price_supplement", 0))),
            startDate=start,
            endDate=end,
            translations={"EN": TicketSupplementTranslation(name=sanitize_supplement_name(s.get("name")))},
        ))
    return supplements_list


def normalize_time_hhmmss(value: str) -> str:
    """
    CONFIRMED via a real API error: Travel Compositor's startTime/endTime
    fields are java.time.LocalTime and require HH:MM:SS - "12:00" alone
    fails with a DateTimeParseException. This guarantees the right format
    regardless of what was extracted or typed in (HH:MM -> HH:MM:SS,
    already-correct HH:MM:SS passes through unchanged, empty stays empty).
    """
    value = (value or "").strip()
    if not value:
        return ""
    parts = value.split(":")
    if len(parts) == 2:
        return f"{value}:00"
    if len(parts) == 3:
        return value
    return value  # malformed input - pass through, let the API's own validation catch it clearly


def normalize_time_hhmm(value: str) -> str:
    """
    CONFIRMED via a real API error (3 real tickets failed on this): unlike
    startTime/endTime above (which need HH:MM:SS), the Ticket Modality's
    timeTables field is deserialized server-side with a LocalTime format
    that ONLY accepts HH:MM - 'Value(HourOfDay,2)':'Value(MinuteOfHour,2)',
    no seconds component at all. Sending "08:00:00" fails with
    "Text '08:00:00' could not be parsed, unparsed text found at index 5"
    (index 5 is exactly where the trailing ":00" seconds starts). This
    strips any seconds instead, guaranteeing bare HH:MM regardless of what
    was extracted or typed in.

    CONFIRMED BUG FIX (product owner, 2026-09-03), real API error: "Cannot deserialize value of
    type `java.time.LocalTime` from String "07:50-08"" - a source describing a pickup WINDOW
    ("07:50-08:30") reached here as one whole string, and the old code just split on ":" without
    ever noticing the dash, mangling it into "07:50-08" (LocalTime's HH:MM parser rejects that
    outright - the exact failure this fixes). Product owner's own rule: "If mentioned a start
    time, just use the earliest time of all mentioned and just one, never like this:
    07:50-08:30" - a window/range is ONE start time, not two, so this now takes only the
    EARLIEST clock time out of it (splitting on "-", an en/em dash, or the word "to") before
    doing the HH:MM extraction. Also zero-pads a single-digit hour ("9:00" -> "09:00") so the
    list this feeds into sorts and compares correctly.
    """
    value = (value or "").strip()
    if not value:
        return ""
    value = re.split(r"\s*(?:-|–|—|\bto\b)\s*", value, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    parts = value.split(":")
    if len(parts) >= 2:
        hour, minute = parts[0].strip(), parts[1].strip()[:2]
        if hour.isdigit() and minute.isdigit():
            return f"{int(hour):02d}:{minute}"
        return value  # still malformed - pass through, let the API's own validation catch it clearly
    return value  # malformed input - pass through, let the API's own validation catch it clearly


# CONFIRMED business rule (human instruction, 2026-07-30): in Indonesia
# specifically, NO excursion or tour may ever start on Vesak Day (Hari Raya
# Waisak) - it must always default to a blocked stop-sale date, regardless
# of what the source document's own schedule says. Vesak Day follows the
# Buddhist lunar calendar so it moves every year and can't be computed with
# a simple formula - these are the real, confirmed government-recognized
# dates for the years currently published. Sourced from publicholidays.co.id
# (checked 2026-07-30). Extend this table as later years become official.
VESAK_DAY_DATES = {
    2026: "2026-05-31",
    2027: "2027-05-20",
    2028: "2028-05-09",
}

# CONFIRMED business rule (product owner, 2026-08-13): "in Indonesia there is a public holiday
# called Nyepi and every year on this day it must automatically add a stop sale to given
# services" - same shape of rule as Vesak Day above (a moving date that must always be blocked
# regardless of what the source document's own schedule says), so it is registered alongside it
# below rather than duplicating the merge/note logic. Nyepi (the Balinese Day of Silence) shuts
# down the ENTIRE island including the airport - if anything, a stronger case for an automatic
# block than Vesak Day. Sourced from publicholidays.co.id and bali.com (checked 2026-08-13).
NYEPI_DAY_DATES = {
    2026: "2026-03-19",
    2027: "2027-03-09",
    2028: "2028-03-26",
}

# Registry of "always block this date, every year, for an Indonesia ClosedTour/Ticket" holidays.
# Add a new one here (name + confirmed dates) rather than writing bespoke merge/note code each
# time a new holiday needs the same treatment - see indonesia_holiday_stop_sales()/
# indonesia_holiday_coverage_note() below, which fold every entry in automatically.
INDONESIA_ALWAYS_BLOCKED_HOLIDAYS: Dict[str, Dict[int, str]] = {
    "Vesak Day (Hari Raya Waisak)": VESAK_DAY_DATES,
    "Nyepi (Day of Silence)": NYEPI_DAY_DATES,
}


# Chinese Golden Week (National Day Holiday): October 1-7 every year. Fixed dates -
# no lunar variation. Confirmed official public holiday block; China closes for the full
# 7-day period and tourism to China is severely disrupted. Sourced from official PRC
# government holiday schedule (checked 2026-10-03).
CHINESE_GOLDEN_WEEK_DATES: Dict[int, Dict[str, str]] = {
    year: {"start": f"{year}-10-01", "end": f"{year}-10-07"} for year in range(2025, 2041)
}

# Chinese Spring Festival (Lunar New Year): 7-day block from New Year's Day.
# The lunar calendar means the date shifts every year - hardcoded through 2040.
# Sourced from chinesenewyear.net and official PRC public holiday calendars (checked 2026-10-03).
# CONFIRMED PRODUCT-OWNER RULE (2026-10-03): "add generally a stop sale for each year of
# chinese new years spring holiday" - treat identically to Golden Week as a hard block.
CHINESE_SPRING_FESTIVAL_DATES: Dict[int, Dict[str, str]] = {
    2025: {"start": "2025-01-29", "end": "2025-02-04"},
    2026: {"start": "2026-02-17", "end": "2026-02-23"},
    2027: {"start": "2027-02-06", "end": "2027-02-12"},
    2028: {"start": "2028-01-26", "end": "2028-02-01"},
    2029: {"start": "2029-02-13", "end": "2029-02-19"},
    2030: {"start": "2030-02-03", "end": "2030-02-09"},
    2031: {"start": "2031-01-23", "end": "2031-01-29"},
    2032: {"start": "2032-02-11", "end": "2032-02-17"},
    2033: {"start": "2033-01-31", "end": "2033-02-06"},
    2034: {"start": "2034-02-19", "end": "2034-02-25"},
    2035: {"start": "2035-02-08", "end": "2035-02-14"},
    2036: {"start": "2036-01-28", "end": "2036-02-03"},
    2037: {"start": "2037-02-15", "end": "2037-02-21"},
    2038: {"start": "2038-02-04", "end": "2038-02-10"},
    2039: {"start": "2039-01-24", "end": "2039-01-30"},
    2040: {"start": "2040-02-12", "end": "2040-02-18"},
}

# Registry of "always block this date range, every year, for a China ClosedTour/Ticket/Transfer"
# holidays. Add a new one here (name + confirmed date ranges by year) rather than writing
# bespoke merge/note code each time - see chinese_holiday_stop_sales()/
# chinese_holiday_coverage_note() below, which fold every entry in automatically.
CHINA_ALWAYS_BLOCKED_HOLIDAYS: Dict[str, Dict[int, Dict[str, str]]] = {
    "Golden Week (National Day)": CHINESE_GOLDEN_WEEK_DATES,
    "Spring Festival (Lunar New Year)": CHINESE_SPRING_FESTIVAL_DATES,
}


def _is_indonesia_country_value(country_value) -> bool:
    """
    Matches Travel Compositor's own 'country' field on a DestinationVO,
    which may hold either an ISO code ("ID") or a full name ("Indonesia")
    depending on account/version - check both rather than betting on one.
    """
    if not country_value:
        return False
    value = str(country_value).strip().lower()
    return value == "id" or "indonesia" in value


def _is_indonesia_place_name(display_name: str) -> bool:
    return bool(display_name) and "indonesia" in display_name.lower()


def _is_indonesia_destination(place_name: str, api_client: TravelCompositorAPI = None) -> bool:
    """
    Determines whether a single place name is in Indonesia. Prefers Travel
    Compositor's OWN destination data (the 'country' field on DestinationVO,
    already cached via the same lookup ClosedTour destination-resolution
    uses) since it's the authoritative, official source - falls back to the
    free OpenStreetMap/Nominatim geocoder (same one used for Ticket
    coordinates, cached) only when Travel Compositor has no record for that
    place, since its own destination list won't cover every small town a
    DMC document might mention.
    """
    if not place_name:
        return False
    if api_client is not None:
        try:
            country = api_client.get_destination_country(place_name)
        except Exception:
            country = None
        if country is not None:
            return _is_indonesia_country_value(country)
    geo_result = geocode(place_name)
    return geo_result.get("valid") and _is_indonesia_place_name(geo_result.get("display_name"))


def _detect_indonesia_tour(raw_locations: List[str], api_client: TravelCompositorAPI = None) -> bool:
    """
    Best-effort check for whether a ClosedTour's itinerary is in Indonesia -
    checks each raw destination name (Travel Compositor's own country data
    first, OpenStreetMap as fallback - see _is_indonesia_destination) and
    stops as soon as one resolves to a place inside Indonesia.
    """
    for loc_name in raw_locations:
        if loc_name and _is_indonesia_destination(loc_name, api_client):
            return True
    return False


# CONFIRMED business rule (product owner, 2026-08-13): "in Vietnam there is every year the 'Tet
# Holiday' and for this Holiday it is always a surcharge needed, regardless if hotel, ticket,
# transfer, transport or closedtour." UNLIKE Vesak Day/Nyepi above, this can never be an
# automatic BLOCK or an automatic PRICE change - the surcharge amount genuinely varies by
# supplier/contract and inventing a number would be worse than missing it. What CAN be automatic
# is the REMINDER: detect when a service's own validity dates overlap the known Tet window and
# say so plainly, the same way the Vesak Day note already does for Indonesia - see
# tet_holiday_overlap() below, called from the Ticket/ClosedTour review screens.
#
# Tet follows the lunar calendar so the date moves every year. The 1st day of the new year
# (New Year's Day) is confirmed for each year below; the surcharge WINDOW is the wider period
# DMCs commonly treat as "Tet pricing" - sourced directly for 2027 (official public holiday
# Feb 3-11, 2027 per indochinavoyages.com, checked 2026-08-13) and applied as the same
# -3/+5-day offset from New Year's Day for 2026 and 2028, since no directly-sourced official
# window was found for those years - narrow this if Momira's suppliers confirm a different
# window.
TET_NEW_YEAR_DAY = {
    2026: "2026-02-17",
    2027: "2027-02-06",
    2028: "2028-01-26",
}
TET_HOLIDAY_WINDOWS = {
    2026: {"start": "2026-02-14", "end": "2026-02-22"},
    2027: {"start": "2027-02-03", "end": "2027-02-11"},
    2028: {"start": "2028-01-23", "end": "2028-01-31"},
}


def _is_vietnam_country_value(country_value) -> bool:
    """Same reasoning as _is_indonesia_country_value - Travel Compositor's 'country' field may
    hold either an ISO code ("VN") or a full name ("Vietnam")."""
    if not country_value:
        return False
    value = str(country_value).strip().lower()
    return value == "vn" or "vietnam" in value


def _is_vietnam_place_name(display_name: str) -> bool:
    return bool(display_name) and "vietnam" in display_name.lower()


def _is_vietnam_destination(place_name: str, api_client: TravelCompositorAPI = None) -> bool:
    """Vietnam counterpart to _is_indonesia_destination - same TC-first, geocoder-fallback
    approach, kept as its own function (rather than a parameterized generic one) so this and the
    Indonesia checks it mirrors can each be read and changed independently."""
    if not place_name:
        return False
    if api_client is not None:
        try:
            country = api_client.get_destination_country(place_name)
        except Exception:
            country = None
        if country is not None:
            return _is_vietnam_country_value(country)
    geo_result = geocode(place_name)
    return geo_result.get("valid") and _is_vietnam_place_name(geo_result.get("display_name"))


def _detect_vietnam_tour(raw_locations: List[str], api_client: TravelCompositorAPI = None) -> bool:
    """Vietnam counterpart to _detect_indonesia_tour."""
    for loc_name in raw_locations:
        if loc_name and _is_vietnam_destination(loc_name, api_client):
            return True
    return False


def _is_china_country_value(country_value) -> bool:
    """Same reasoning as _is_indonesia_country_value - Travel Compositor's 'country' field may
    hold either an ISO code ("CN") or a full name ("China")."""
    if not country_value:
        return False
    value = str(country_value).strip().lower()
    return value == "cn" or "china" in value


def _is_china_place_name(display_name: str) -> bool:
    return bool(display_name) and "china" in display_name.lower()


def _is_china_destination(place_name: str, api_client: TravelCompositorAPI = None) -> bool:
    """China counterpart to _is_indonesia_destination - TC-first, geocoder-fallback approach,
    kept as its own function so each country check can be read and changed independently."""
    if not place_name:
        return False
    if api_client is not None:
        try:
            country = api_client.get_destination_country(place_name)
        except Exception:
            country = None
        if country is not None:
            return _is_china_country_value(country)
    geo_result = geocode(place_name)
    return geo_result.get("valid") and _is_china_place_name(geo_result.get("display_name"))


def _detect_china_tour(raw_locations: List[str], api_client: TravelCompositorAPI = None) -> bool:
    """China counterpart to _detect_indonesia_tour - checks each raw destination name
    and stops as soon as one resolves to a place inside China."""
    for loc_name in raw_locations:
        if loc_name and _is_china_destination(loc_name, api_client):
            return True
    return False


def tet_holiday_overlap(start_date: str, end_date: str) -> Optional[Dict[str, str]]:
    """
    Returns the Tet Holiday window (a {"start", "end", "year"} dict) that overlaps this
    service's own validity date range, or None if it doesn't overlap any known year. Pure date
    math - does not touch the network. A service spanning several years' Tet windows returns the
    first (earliest) match, which is enough to prompt the human to check; every window is still
    listed in tet_holiday_reminder_note() regardless.
    """
    svc_start, svc_end = (start_date or ""), (end_date or "")
    if not svc_start or not svc_end:
        return None
    for year, window in sorted(TET_HOLIDAY_WINDOWS.items()):
        if svc_start <= window["end"] and svc_end >= window["start"]:
            return {"start": window["start"], "end": window["end"], "year": str(year)}
    return None


def tet_holiday_reminder_note() -> str:
    """Plain-language note for the UI listing every known Tet window, so a human can see at a
    glance how far the reminder reaches (mirrors indonesia_holiday_coverage_note() below)."""
    years = sorted(TET_HOLIDAY_WINDOWS.keys())
    windows = ", ".join(f"{y}: {TET_HOLIDAY_WINDOWS[y]['start']} to {TET_HOLIDAY_WINDOWS[y]['end']}" for y in years)
    return (f"Known Tet windows: {windows}. For years beyond {years[-1]}, add a manual note once "
            f"the holiday dates are confirmed.")


def resolve_release_days(default_days: int, mentioned_days: List[Any]) -> int:
    """
    Human instruction (2026-07-30): the release period (how many days before
    departure a tour/ticket becomes bookable) defaults to whatever the human
    set in the pre-config (usually 30) - UNLESS the source document itself
    mentions an explicit booking/reservation deadline, in which case that
    ALWAYS wins over the default. If the document mentions more than one
    (e.g. different components have different notice periods), use the
    HIGHER one, since a longer required-notice period is the safer choice -
    it never turns away a booking too late, only ever asks for it earlier.
    `mentioned_days` is whatever the AI extraction put in
    "release_days_mentions" - defensively coerced/filtered here since it's
    AI-produced and could contain non-numeric junk or non-positive values.
    """
    valid_mentions = []
    for value in (mentioned_days or []):
        try:
            n = int(value)
        except (TypeError, ValueError):
            continue
        if n > 0:
            valid_mentions.append(n)
    if valid_mentions:
        return max(valid_mentions)
    return default_days


def vesak_day_stop_sales() -> List[Dict[str, str]]:
    """
    Every known Vesak Day date as a {"start", "end"} stop-sale entry (same
    single day for both). Safe to always include every known year regardless
    of the product's actual selling window - a stop-sale date outside the
    real range is simply unused, never harmful.

    Kept as its own function (not just folded into indonesia_holiday_stop_sales() below) since
    it's still a meaningful standalone concept and existing callers may reference it directly -
    but every builder call site now uses the combined function so a future third holiday only
    needs adding to INDONESIA_ALWAYS_BLOCKED_HOLIDAYS, not a new merge call at every site.
    """
    return [{"start": d, "end": d} for d in VESAK_DAY_DATES.values()]


def indonesia_holiday_stop_sales() -> List[Dict[str, str]]:
    """Every date from every registered INDONESIA_ALWAYS_BLOCKED_HOLIDAYS entry (currently Vesak
    Day + Nyepi), as {"start", "end"} stop-sale entries. This is what ClosedTour/Ticket builders
    actually call - see INDONESIA_ALWAYS_BLOCKED_HOLIDAYS' docstring for how to add a new one."""
    out = []
    for dates_by_year in INDONESIA_ALWAYS_BLOCKED_HOLIDAYS.values():
        out.extend({"start": d, "end": d} for d in dates_by_year.values())
    return out


def indonesia_holiday_coverage_note() -> str:
    """
    Plain-language note for the UI so a human reviewing an Indonesia product can see at a glance
    which holidays are automatically blocked and how far each reaches.
    """
    parts = []
    for name, dates_by_year in INDONESIA_ALWAYS_BLOCKED_HOLIDAYS.items():
        years = sorted(dates_by_year.keys())
        parts.append(f"{name} ({years[0]}-{years[-1]})")
    return ("Automatically blocked every year: " + "; ".join(parts) + ". For years beyond what's "
            "listed, the date isn't officially confirmed yet - add it manually as a stop-sale "
            "once announced.")


def chinese_holiday_stop_sales() -> List[Dict[str, str]]:
    """Every date range from every registered CHINA_ALWAYS_BLOCKED_HOLIDAYS entry (currently
    Golden Week + Spring Festival), as {"start", "end"} stop-sale entries. Safe to always include
    all known years regardless of the product's selling window - a stop-sale date outside the real
    range is simply unused, never harmful."""
    out = []
    for dates_by_year in CHINA_ALWAYS_BLOCKED_HOLIDAYS.values():
        out.extend({"start": d["start"], "end": d["end"]} for d in dates_by_year.values())
    return out


def chinese_holiday_coverage_note() -> str:
    """Plain-language note for the UI so a human reviewing a China product can see at a glance
    which holidays are automatically blocked and how far each reaches."""
    parts = []
    for name, dates_by_year in CHINA_ALWAYS_BLOCKED_HOLIDAYS.items():
        years = sorted(dates_by_year.keys())
        parts.append(f"{name} ({years[0]}-{years[-1]})")
    return ("Automatically blocked every year: " + "; ".join(parts) + ". For years beyond what's "
            "listed, add the dates manually as a stop-sale once confirmed.")


def _merge_stop_sales(existing: List[Dict[str, str]], additions: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Merges two stop-sale lists, skipping any addition that's already present (same start+end)."""
    existing = list(existing or [])
    existing_keys = {(s.get("start"), s.get("end")) for s in existing if isinstance(s, dict)}
    for item in additions:
        key = (item.get("start"), item.get("end"))
        if key not in existing_keys:
            existing.append(item)
            existing_keys.add(key)
    return existing


def build_closed_tour_payloads(
    pre_config: HumanPreConfig,
    extracted_dmc_data: Dict[str, Any],
    api_client: TravelCompositorAPI
) -> Dict[str, Any]:
    """
    Combines Human Pre-Configuration + AI Extracted DMC data + Destination Lookup
    to create both the Main Tour and Closed Tour Option payloads.
    """

    # 1. Resolve Destination Codes via Travel Compositor API
    validated_itinerary: List[ItineraryItem] = []
    unresolved_destinations: List[str] = []
    itinerary_resolution: List[Dict[str, Any]] = []  # per-item status for clean UI display
    raw_locations = extracted_dmc_data.get("itinerary_destinations", [])

    for loc_name in raw_locations:
        result = api_client.resolve_destination(loc_name)
        if not result["valid"]:
            # Flag it instead of silently uploading a made-up code.
            unresolved_destinations.append(loc_name)
        itinerary_resolution.append({
            "input": loc_name,
            "destination": result["tc_code"],
            "resolved_name": result.get("name"),
            "valid": result["valid"],
        })
        validated_itinerary.append(
            ItineraryItem(
                description={},
                # ItineraryItem.destination is a required non-Optional str - an
                # unresolved destination returns tc_code=None, which used to
                # crash this whole function with an uncaught pydantic
                # ValidationError instead of reaching the friendly
                # "unresolved_destinations" warning UI already built for this
                # case (app.py, Step 6). "" is a safe placeholder: it can never
                # be a real Travel Compositor code, and can_publish already
                # requires unresolved_destinations to be empty before allowing
                # publish, so this can never silently reach the real API.
                destination=result["tc_code"] or "",
                hotelsId=[]
            )
        )

    # CONFIRMED Travel Compositor validation rule: the same destination CANNOT
    # appear more than once CONSECUTIVELY (non-consecutive repeats, e.g. a tour
    # returning to its starting city later, are fine and required to stay).
    # Collapse any back-to-back duplicate stops - e.g. two consecutive
    # overnight days at the same place should be ONE itinerary entry, not two.
    collapsed_itinerary: List[ItineraryItem] = []
    for item in validated_itinerary:
        if collapsed_itinerary and collapsed_itinerary[-1].destination == item.destination:
            continue  # skip - same as the immediately preceding stop
        collapsed_itinerary.append(item)
    validated_itinerary = collapsed_itinerary

    # Indonesia / Vesak Day + Nyepi rule (human instruction): tours in Indonesia can never start
    # on either holiday - automatically block them as stop-sales below.
    is_indonesia = _detect_indonesia_tour(raw_locations, api_client)
    # Vietnam / Tet Holiday rule (human instruction): Vietnam tours can't be auto-blocked or
    # auto-surcharged (the surcharge amount varies by contract), but the human should be
    # reminded when this tour's own dates overlap a known Tet window - see below, once the
    # price list's real date range is known.
    is_vietnam = _detect_vietnam_tour(raw_locations, api_client)
    # China / Golden Week + Spring Festival rule (product owner, 2026-10-03): tours in China
    # must never be bookable during either Chinese public holiday block - automatically add them
    # as stop-sales below (same pattern as Indonesia's Vesak Day + Nyepi above).
    is_china = _detect_china_tour(raw_locations, api_client)

    # Transports = number of destination CHANGES along the itinerary (not total stops)
    transports_count = sum(
        1 for i in range(1, len(validated_itinerary))
        if validated_itinerary[i].destination != validated_itinerary[i - 1].destination
    )

    # Hotels = number of DIFFERENT accommodations the client actually stays in.
    # Prefer the AI's own count (it understands e.g. "same cruise ship the whole
    # way" = 1 hotel, not one per destination). Fall back to counting unique
    # destinations only if that field wasn't provided at all.
    if "hotels_count" in extracted_dmc_data:
        hotels_count = extracted_dmc_data["hotels_count"]
    else:
        hotels_count = len(set(item.destination for item in validated_itinerary if item.destination))

    effective_release_days = resolve_release_days(
        pre_config.days_available_before_release, extracted_dmc_data.get("release_days_mentions")
    )

    # This constant guess is used as the fallback tour code shown in the UI
    # BEFORE a real code is returned by the API, and (unlike main_tour.code)
    # stays available even if the main_tour construction below fails -
    # mirrors build_ticket_payloads' main_ticket_code pattern.
    main_tour_code_guess = extracted_dmc_data.get("tour_code") or f"TOUR-{pre_config.provider_code}"

    # 2. Build Main Tour Payload (ContractClosedTourVO)
    # NOTE: these fields are required `str`/`list`/`int` types on DatasheetEN /
    # ContractClosedTourVO. `.get(key, default)` only falls back to `default`
    # when the key is ABSENT - if the AI extraction explicitly returned
    # `None`, `.get()` still returns None and pydantic raises a
    # ValidationError. `or <fallback>` below guards against that for every
    # field, and the whole construction (including supplements and the
    # datasheet, both of which can also raise - e.g. float() on a non-numeric
    # supplement price) is wrapped in try/except below - this used to be
    # unguarded (unlike the Ticket path, which already had this exact
    # protection) and a single bad field crashed the entire build with an
    # uncaught ValidationError instead of degrading to a friendly per-field
    # error message like Tickets already did.
    main_tour_error = None
    main_tour_payload = None
    try:
        # Convert the simple flat supplement table into the confirmed real
        # SupplementVO structure (per-occupancy amounts are read straight from
        # the extracted/human-edited data - see build_supplement_vos()'s own
        # docstring/BASIS RULE reference for the math).
        # HOUSE RULE, enforced here rather than trusted to the extraction: an occupancy this
        # tour does not sell cannot carry a supplement - see
        # strip_unsold_supplement_occupancies. Applied against the SAME price list that is about
        # to be published, so the two can never disagree.
        _consistent_supplements, _supplement_notes = strip_unsold_supplement_occupancies(
            extracted_dmc_data.get("supplements", []),
            normalize_price_list(extracted_dmc_data.get("price_list", []), pre_config.currency,
                                  fallback_child_discount_percentage=extracted_dmc_data.get("child_discount_percentage"),
                                  max_occupancy=extracted_dmc_data.get("max_occupancy")))
        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - dropped here, with the reason appended to the SAME notes list/review-screen
        # field as the occupancy-stripping notes just above (both are "a supplement was removed
        # before publish, and here's why" - see build_supplement_vos' own docstring for the
        # full rule). `_free_supplement_voucher_notes` collects the CLIENT-facing counterpart
        # (product owner, 2026-09-27): a genuinely free-but-important supplement (e.g. "Required
        # Holiday Dinner") still needs to reach the client, so it becomes a voucherRemarks line
        # instead of a priced Supplement - appended into `_ct_voucher_text` below.
        _free_supplement_voucher_notes = []
        supplements_list = build_supplement_vos(
            _consistent_supplements, notes=_supplement_notes,
            voucher_notes=_free_supplement_voucher_notes)

        # CANCELLATION POLICY (updated 2026-11-30, product owner): use the document's own
        # extracted tiers when the supplier's contract states them. The floor in
        # _cancellation_ranges_from_tiers ensures no 100%-refund tier sits at fewer than 30 days.
        # If the document states nothing (empty list), falls back to the flat 30-day/100% default.
        _doc_tiers = extracted_dmc_data.get("cancellation_policy_tiers") or []
        cancellation_tiers = _cancellation_ranges_from_tiers(_doc_tiers if _doc_tiers else None)
        cancellation_ranges = (
            [CancellationRange(days=d, percentage=p) for d, p in cancellation_tiers]
            if cancellation_tiers else [CancellationRange()]
        )

        # Voucher text: use the document's extracted plain-text summary when tiers were stated,
        # otherwise fall back to Momira's standard wording.
        # strip_stray_html applied to every plain-text field below EXCEPT included/excluded AND
        # description - those are deliberately HTML. included/excluded because Travel
        # Compositor's own API expects `<ul><li>` there (see that field's own extraction rule /
        # strip_stray_html's docstring); description because ai_extractor.py's own ClosedTour
        # prompt explicitly requires day-by-day HTML there
        # (`<p><strong>Day 1: ...</strong><br>...</p><p><br></p>...`, see the "description MUST
        # be formatted as day-by-day HTML" rule - title and its own paragraph text share ONE <p>,
        # joined by <br>, since 2026-08-26's follow-up fix; see that rule's own comment for why).
        #
        # CONFIRMED BUG FIX (2026-08-26, product owner report: "The day by day tour description
        # is a bit wrong. Often one more space than needed and sometimes the text just written as
        # plain text"): description WAS being run through strip_stray_html here, same as the
        # genuinely-plain-text fields below it - stripping every <p>/<strong>/<br> the day-by-day
        # format depends on, collapsing the whole thing into one run-on paragraph with no bold day
        # headers and irregular leftover spacing where the block tags used to be (strip_stray_html
        # turns `</p><p>` into a single newline, which then gets whitespace-collapsed). This is
        # exactly what strip_stray_html's own docstring already carves an exception for -
        # included/excluded - description just wasn't added to that exception when it was written.
        _tour_display_name = strip_stray_html(extracted_dmc_data.get("tour_name") or "")
        # PARK FEE / other pay-on-site costs (product owner, 2026-09-27, verbatim): "It includes
        # room + package + transfer but the park fee must be stated it is paid on field when
        # client is there. This information must be added to the voucher remarks as well." A
        # National Park Fee (or any similar on-site, pay-locally cost) is NEVER folded into the
        # price - it becomes an informational voucher note instead, exactly the same pattern
        # already shipped for Transfer's own `location_notes` ("a location-conditional cost that
        # can't be safely auto-applied to price ... becomes an informational voucher note instead
        # - never a mandatory charge applied to every booking").
        _ct_voucher_text = _append_if_new(
            _with_manual_notes(
                _with_what_to_bring(
                    _cancellation_voucher_text(None, cancellation_tiers),
                    extracted_dmc_data),
                extracted_dmc_data),
            extracted_dmc_data.get("park_fee_notes") or "")
        # FREE SUPPLEMENT -> VOUCHER NOTE (product owner, 2026-09-27, verbatim): "The required
        # holiday dinner must be added in the voucher remark, as this supplement is with no cost
        # but it is important to know for the client. So if supplement has no costs, we must add
        # it to the voucher remark." Each dropped-as-free supplement (see
        # `_free_supplement_voucher_notes`, populated by build_supplement_vos above) gets folded
        # in here too, one sentence per supplement, same _append_if_new dedup as every other note.
        for _free_note in _free_supplement_voucher_notes:
            _ct_voucher_text = _append_if_new(_ct_voucher_text, _free_note)
        # park_fee_notes/free-supplement notes are appended AFTER _with_manual_notes' own
        # strip_stray_html pass, so it needs its own pass here too - same reasoning as Transfer's
        # location_notes.
        _ct_voucher_text = strip_stray_html(_ct_voucher_text)
        datasheet_en = DatasheetEN(
            name=_tour_display_name,
            description=extracted_dmc_data.get("description") or "",
            hotels=strip_stray_html(extracted_dmc_data.get("hotels_text") or ""),
            voucherRemarks=_ct_voucher_text,
            included=extracted_dmc_data.get("included") or "",
            excluded=extracted_dmc_data.get("excluded") or "",
            meetingPoint=strip_stray_html(extracted_dmc_data.get("meeting_point") or DEFAULT_MEETING_POINT),
            remarksTitle="Policy",
            remarksDescription=strip_stray_html(extracted_dmc_data.get("policy_remarks") or "")
        )

        # ---- Images (product owner, 2026-09-06): same real production failure confirmed on
        # Hotel (HRG-T1, "Minimum size of 500x400 required") applies equally here - ClosedTour's
        # own image field goes through the identical Pexels/Pixabay pickers, so drop any
        # confirmed-too-small image before it can reach Travel Compositor. Only falls back to the
        # placeholder when there WAS at least one picked image and every one of them failed the
        # size check - a genuinely empty pick is left alone.
        _dmc_images_raw = extracted_dmc_data.get("image_urls") or []
        _dmc_images = ensure_images_meet_minimum_size(_dmc_images_raw)[0] if _dmc_images_raw else []

        main_tour = ContractClosedTourVO(
            supplier=pre_config.supplier_code or pre_config.supplier_id,
            userId=pre_config.user_id,
            code=main_tour_code_guess,
            providerCode=pre_config.provider_code,
            name=_tour_display_name,
            datasheets=build_datasheets(datasheet_en),
            images=_dmc_images,
            itinerary=validated_itinerary,
            transports=transports_count,
            hotels=hotels_count or 0,
            startTime=normalize_time_hhmmss(extracted_dmc_data.get("start_time", "")),
            endTime=normalize_time_hhmmss(extracted_dmc_data.get("end_time", "")),
            supplements=supplements_list,
            # CONFIRMED HOUSE RULE (product owner): a minimum child age stated in the document
            # replaces the house floor of 2, and the ceiling stays 12 - "children from 7 years"
            # gives a 7-12 band. See resolve_child_age_band for why this is not just a passthrough.
            **dict(zip(("minChildAge", "maxChildAge"), resolve_child_age_band(
                extracted_dmc_data.get("min_child_age"), extracted_dmc_data.get("max_child_age"),
                pre_config.min_child_age, pre_config.max_child_age))),
            currency=pre_config.currency,
            nights=extracted_dmc_data.get("nights") if extracted_dmc_data.get("nights") is not None else 1,
            minPax=pre_config.min_pax,
            maxPax=pre_config.max_pax,
            modalityCodes=[pre_config.modality_code],
            daysAvailableBeforeRelease=effective_release_days,
            cancellationRanges=cancellation_ranges,
            active=False  # LOCKED: Strictly upload as inactive/draft
        )
        main_tour_payload = main_tour.dict()
    except ValidationError as e:
        main_tour_error = str(e)
    except (ValueError, TypeError) as e:
        # Plain Python errors (e.g. a non-numeric string reaching a numeric
        # field before pydantic even sees it) used to propagate uncaught -
        # catch these too, not just ValidationError, same as the defensive
        # net just added to the Ticket path.
        main_tour_error = f"Couldn't build the tour payload - {e}"

    # 3. Build Closed Tour Option Payload (ContractClosedTourOptionVO)
    # NOTE: priceList is required by the API, but we don't want to hard-crash
    # here during a preview/dry-run before pricing has been entered. Catch
    # the validation error and surface it as data instead; the actual
    # publish step (in web_extractor.py) still refuses to upload if this
    # error is present.
    combined_stop_sales = [
        s for s in (extracted_dmc_data.get("stop_sales", []) or [])
        if isinstance(s, dict) and s.get("start") and s.get("end")
    ]
    if is_indonesia:
        combined_stop_sales = _merge_stop_sales(combined_stop_sales, indonesia_holiday_stop_sales())
    if is_china:
        combined_stop_sales = _merge_stop_sales(combined_stop_sales, chinese_holiday_stop_sales())

    # Collects a message whenever a child-discount value (this tour's document-wide field, or a
    # row's own value straight from AI extraction) had to be capped to 0-100% - see
    # normalize_price_list's own docstring/_clamp_child_discount_percentage comment. Surfaced to
    # the review screen below as child_discount_clamp_notes, same "flag it, don't silently
    # change it" convention as pricing_notes/supplement_occupancy_notes.
    _child_discount_clamp_notes = []
    # CONFIRMED PRODUCT-OWNER RULE (2026-09-18) - belt-and-braces safety net. The primary fix
    # for both problems lives in flows/multi_tour.py, right after extraction (touching
    # boundaries silently corrected there, nested seasons auto-split into a new Modality) - but
    # build_closed_tour_payloads is also called from other paths (the legacy add-option flow in
    # app.py, price refreshes, etc) that never go through that wiring, so the same silent
    # touching-boundary fix is re-applied here as a final safety net before every publish,
    # regardless of source. A genuine nested/overlapping season that reaches this point (should
    # be rare - the earlier fix normally already caught it) can't be silently auto-split here,
    # since this function has no access to the tour's other Modalities to append a new one to -
    # it's flagged instead via price_list_overlap_notes, same "flag it, don't silently drop it"
    # convention as every other notes list in this function.
    _price_list_overlap_notes = []
    _, _still_nested, _deep_nesting_notes = split_nested_price_list_seasons(
        fix_touching_season_boundaries(extracted_dmc_data.get("price_list", [])))
    for _nested_row in _still_nested:
        _price_list_overlap_notes.append(
            f"'{_nested_row.get('name') or 'A season'}' ({_nested_row.get('startDate')} - "
            f"{_nested_row.get('endDate')}) overlaps with another season on this Modality - "
            f"Travel Compositor will reject two overlapping price windows on one Modality. This "
            f"should have been auto-split into its own Modality already; if you're seeing this, "
            f"please split it manually before publishing.")
    _price_list_overlap_notes.extend(_deep_nesting_notes)
    _ct_disallow_children = bool(extracted_dmc_data.get("disallow_children", False))
    _ct_price_list_raw = fix_touching_season_boundaries(extracted_dmc_data.get("price_list", []))
    if _ct_disallow_children:
        for _row in _ct_price_list_raw:
            if isinstance(_row, dict) and "price" in _row and isinstance(_row["price"], dict):
                for _dk in ("singleChildPercentageDiscount", "doubleChildPercentageDiscount",
                            "tripleChildPercentageDiscount", "quadrupleChildPercentageDiscount"):
                    _row["price"].pop(_dk, None)
    _tour_price_list_sorted = sorted(
        normalize_price_list(_ct_price_list_raw,
                              pre_config.currency,
                              fallback_child_discount_percentage=(
                                  0 if _ct_disallow_children
                                  else extracted_dmc_data.get("child_discount_percentage")),
                              notes=_child_discount_clamp_notes,
                              max_occupancy=extracted_dmc_data.get("max_occupancy")),
        key=lambda p: p.get("startDate", ""))
    tet_overlap = None
    if is_vietnam and _tour_price_list_sorted:
        _tour_starts = [p.get("startDate", "") for p in _tour_price_list_sorted if p.get("startDate")]
        _tour_ends = [p.get("endDate", "") for p in _tour_price_list_sorted if p.get("endDate")]
        if _tour_starts and _tour_ends:
            tet_overlap = tet_holiday_overlap(min(_tour_starts), max(_tour_ends))

    tour_option_payload = None
    tour_option_error = None
    try:
        tour_option = ContractClosedTourOptionVO(
            code=pre_config.modality_code,
            operationalDays=extracted_dmc_data.get("operational_days", WEEKDAY_NAMES.copy()),
            stopSales=combined_stop_sales,
            priceList=_tour_price_list_sorted,
            # CONFIRMED (product owner, 2026-08-22): code and client-facing name are NOT the same
            # thing - see HumanPreConfig.modality_name's docstring. Falls back to modality_code
            # when no separate name was given (i.e. no supplier reference code was appended).
            translations={"EN": OptionTranslation(name=pre_config.modality_name or pre_config.modality_code, remarks=None)},
            onRequest=pre_config.on_request,
            quantityPerDay=6,
            useAdditionalOnRequestQuota=False
        )
        tour_option_payload = tour_option.dict()
    except ValidationError as e:
        tour_option_error = str(e)
    except (ValueError, TypeError) as e:
        tour_option_error = f"Couldn't build the tour option payload - {e}"

    return {
        "supplier_id": pre_config.supplier_id,
        "main_tour_code": main_tour_code_guess,
        "main_tour_payload": main_tour_payload,
        "main_tour_error": main_tour_error,
        # Occupancies removed for consistency with the price list - named, never silent.
        "supplement_occupancy_notes": _supplement_notes,
        # Any child-discount value that had to be capped to 0-100% before publish - see
        # normalize_price_list's own docstring for why this can never be skipped, whatever the
        # source of the value.
        "child_discount_clamp_notes": _child_discount_clamp_notes,
        # Season date ranges that still overlap after the silent touching-boundary fix and the
        # single-level auto-split have both already run - see the block above for why this can
        # only be flagged here, never auto-split (this function has no access to the tour's
        # other Modalities). Should normally be empty; flows/multi_tour.py's extraction-time
        # wiring is the primary fix and catches this long before publish.
        "price_list_overlap_notes": _price_list_overlap_notes,
        "tour_option_payload": tour_option_payload,
        "tour_option_error": tour_option_error,
        "unresolved_destinations": unresolved_destinations,  # surface these in the Review UI before publishing
        "itinerary_resolution": itinerary_resolution,  # per-item status for clean green/red UI display
        "is_indonesia": is_indonesia,
        "indonesia_holiday_note": indonesia_holiday_coverage_note() if is_indonesia else None,
        "is_vietnam": is_vietnam,
        "tet_overlap": tet_overlap,
        "tet_holiday_note": tet_holiday_reminder_note() if is_vietnam else None,
        "is_china": is_china,
        "china_holiday_note": chinese_holiday_coverage_note() if is_china else None,
        "effective_release_days": effective_release_days,
        "release_days_overridden": effective_release_days != pre_config.days_available_before_release,
        # Manual-only reminder - see compute_extra_child_plan's docstring for why this can't be sent
        # to the API. Computed from the SAME sorted price list about to be published, so it can never
        # recommend a bracket this Modality doesn't actually sell.
        "extra_child_plan": compute_extra_child_plan(
            extracted_dmc_data.get("extra_child_allowed", True),
            _tour_price_list_sorted,
            extracted_dmc_data.get("extra_child_max_overrides"),
        ),
    }

def _resolve_ticket_duration(duration_raw: Any, duration_type_raw: Any) -> tuple:
    """CONFIRMED REAL BUG (product owner, 2026-09-15): "Half day cannot be 0,5 days, travel c
    translates it to 4 days - if half day, just leave estimated duration empty." A fractional
    "DAYS" duration (0.5 = half a day) sent to Travel Compositor gets misinterpreted on their
    side and comes back as 4 whole days - there is no unit TC accepts that means "half a day",
    so per the product owner's own instruction the fix is to send nothing (the schema's own
    duration=0.0/durationType="HOURS" defaults, which the UI/API treat as "not set") rather than
    a fractional day count. Only DAYS is affected - a fractional HOURS value (e.g. 1.5 hours) is
    a real, unambiguous duration and is left untouched.
    """
    duration = _safe_float(duration_raw, fallback=0.0)
    duration_type = duration_type_raw or "HOURS"
    if duration_type == "DAYS" and duration % 1 != 0:
        return 0.0, "HOURS"
    return duration, duration_type


def build_ticket_payloads(
    pre_config: TicketHumanPreConfig,
    extracted_ticket_data: Dict[str, Any],
    api_client: TravelCompositorAPI
) -> Dict[str, Any]:
    """
    Mirrors build_closed_tour_payloads but for Tickets (excursions - single
    destination, no overnight). Key structural differences, confirmed
    against real data:
      - ONE geolocation (lat/long) instead of a resolved itinerary list
      - Pricing is per PASSENGER TYPE (adult/child/infant), not room occupancy
      - Each Modality holds ONE price + ONE date range, not a seasonal array -
        seasonal/holiday pricing goes through dated Supplements instead
      - Supplements use a different shape (adult/child/infant price + dates)
    """
    city = extracted_ticket_data.get("city", "")
    manual_lat = extracted_ticket_data.get("manual_latitude")
    manual_lng = extracted_ticket_data.get("manual_longitude")
    # CONFIRMED PRODUCT-OWNER RULE (2026-09-03): "when searching for Coordinates, use the name of
    # the City and then the Country. Example: Phuket, Thailand." Travel Compositor's own
    # destination list (already queried for the Indonesia/Vietnam holiday rules below) is the
    # authoritative source for a place's country when it has a record for it - reused here rather
    # than a second lookup. A miss (city not in TC's destination list) just means the geocode
    # query falls back to the bare city name, same as before this fix.
    try:
        _tk_geo_country = api_client.get_destination_country(city) if city else None
    except Exception:
        _tk_geo_country = None
    if manual_lat is not None and manual_lng is not None:
        geoloc = {"latitude": float(manual_lat), "longitude": float(manual_lng), "name": city, "valid": True, "source": "manual override"}
    else:
        # CONFIRMED ORDER (team decision): try Travel Compositor's own data
        # first - this supplier's transfer zones, if it has any configured -
        # before falling back to the free OpenStreetMap geocoder. TC's own
        # data is more reliable when it's actually there (no rate limits, no
        # cloud-IP blocking), but only covers suppliers that also do
        # transfers, so a miss here is normal and just means falling through
        # to the geocoder exactly as before.
        tz_result = api_client.resolve_transfer_zone_geolocation(pre_config.supplier_id, city)
        if tz_result.get("valid"):
            geoloc = {
                "latitude": tz_result["latitude"], "longitude": tz_result["longitude"],
                "name": tz_result.get("name") or city, "valid": True,
                "source": "Travel Compositor transfer zone (this supplier's own data)",
            }
        else:
            geo_result = geocode(build_place_query(city, _tk_geo_country))
            # geocode() tries Nominatim first, then falls back to Photon if
            # Nominatim comes back empty (confirmed real issue: Nominatim often
            # returns zero results for cloud-hosted traffic like this app's,
            # even for well-known places) - report whichever provider actually
            # served this result rather than assuming it was always Nominatim.
            provider_labels = {"nominatim": "OpenStreetMap/Nominatim", "photon": "OpenStreetMap/Photon"}
            geoloc = {
                "latitude": geo_result["latitude"], "longitude": geo_result["longitude"],
                "name": geo_result.get("display_name") or city, "valid": geo_result["valid"],
                "source": provider_labels.get(geo_result.get("provider"), "OpenStreetMap") if geo_result["valid"] else "not_found",
            }

    # Indonesia / Vesak Day + Nyepi rule (human instruction): excursions in Indonesia can never
    # start on either holiday - automatically block them as a stop-sale below. Prefers Travel
    # Compositor's own destination country data, falls back to the OpenStreetMap lookup already
    # done above for coordinates.
    is_indonesia = _is_indonesia_destination(city, api_client)
    # Vietnam / Tet Holiday rule (human instruction): can't auto-block or auto-surcharge (the
    # amount varies by contract) - just remind the human when this Ticket's own dates overlap a
    # known Tet window, same reasoning as the ClosedTour builder above.
    is_vietnam = _is_vietnam_destination(city, api_client)
    tet_overlap = tet_holiday_overlap(
        extracted_ticket_data.get("start_date"), extracted_ticket_data.get("end_date")
    ) if is_vietnam else None
    # China / Golden Week + Spring Festival rule (product owner, 2026-10-03): same pattern as
    # Indonesia above - excursions in China must never be bookable during either Chinese public
    # holiday block.
    is_china = _is_china_destination(city, api_client)

    # Resolve each meeting point's own coordinates; fall back to the main
    # city's coordinates if a specific meeting point can't be resolved on
    # its own (e.g. "Tokyo Station" not being a distinct destination record),
    # or if it's explicitly a variable/guest-specific location (e.g. "pick up
    # from your hotel") that was never a real geocodable place to begin with.
    meeting_points_out = []
    for mp in extracted_ticket_data.get("meeting_points", []):
        if isinstance(mp, dict):
            mp_desc = mp.get("description", "")
            is_variable = bool(mp.get("variable_location", False))
        else:
            mp_desc, is_variable = str(mp), False

        if is_variable:
            lat, lng = geoloc.get("latitude"), geoloc.get("longitude")
        else:
            # Same TC-first, OpenStreetMap-fallback order as the main city
            # above - a named meeting point (a station, landmark, terminal)
            # is exactly the kind of thing that can show up as a transfer
            # zone's own POINT/AIRPORT/PORT entry for this supplier.
            mp_tz = api_client.resolve_transfer_zone_geolocation(pre_config.supplier_id, mp_desc)
            if mp_tz.get("valid"):
                lat, lng = mp_tz["latitude"], mp_tz["longitude"]
            else:
                mp_geo = geocode(build_place_query(
                    f"{mp_desc}, {city}" if city else mp_desc, _tk_geo_country))
                lat = mp_geo["latitude"] if mp_geo["valid"] else geoloc.get("latitude")
                lng = mp_geo["longitude"] if mp_geo["valid"] else geoloc.get("longitude")
        if lat is not None and lng is not None:
            meeting_points_out.append(MeetingPointVO(description=mp_desc, latitude=lat, longitude=lng))

    # Filter out any None/blank/literal-"None" garbage BEFORE normalizing -
    # confirmed via a real API error that a stray "None" string (from a blank
    # data_editor row upstream getting str()'d) reaches here and blows up
    # java.time.LocalTime deserialization server-side with a raw
    # DateTimeParseException. Also normalize to bare HH:MM (NOT HH:MM:SS -
    # confirmed via 3 real failed tickets that timeTables' LocalTime parser
    # rejects seconds entirely, see normalize_time_hhmm above).
    time_tables_list = [
        normalize_time_hhmm(t) for t in (extracted_ticket_data.get("time_tables", []) or [])
        if t and str(t).strip() and str(t).strip().lower() not in ("none", "nan")
    ]
    # UPDATED business rule (product owner, 2026-11-16): a ticket can have up to 4 distinct
    # start times per day. Deduplicated and sorted earliest-first.
    time_tables_list = sorted(set(time_tables_list))[:4]

    effective_release_days = resolve_release_days(
        pre_config.days_available_before_release, extracted_ticket_data.get("release_days_mentions")
    )

    # Computed here, BEFORE either try block below, so it's available to both the main-ticket
    # datasheet build (which uses it for the Includes line) and the ticket_option build further
    # down (its own separate try/except) - a NameError from one falling out of scope if the other
    # try raised first would be a worse bug than the one this whole change is fixing.
    _ticket_languages = extracted_ticket_data.get("languages") or ["EN"]

    main_ticket_error = None
    main_ticket_payload = None
    try:
        # NOTE: TicketDatasheetEN.name/description are required `str` fields.
        # `.get(key, default)` only applies the default when the key is ABSENT -
        # if the AI extraction explicitly returned `None` for a field, `.get()`
        # still returns None and pydantic raises ValidationError. That crash
        # used to happen here, outside any try/except, and took down the whole
        # batch/app. It's now caught below (via `or ""`  defensive coercion
        # plus this try block), and reported as a per-item error instead.

        # CORRECTED 2026-08-12 (product owner): "Main Ticket information has no supplement, Modality
        # of a Ticket has their own supplement." An earlier version of this code treated Tickets as
        # having NO supplements at all, which was too broad - the main Ticket record has none, but
        # each Modality (ContractTicketModalityVO) has its own dated supplements list, confirmed
        # against the real schema.
        #
        # CONFIRMED REAL CORRECTION (product owner, 2026-08-24): "All Extra costs are Supplement by
        # dates." - a priced CHOICE (a foreign-language guide, a Seat-in-Coach option) is no longer
        # split off into its own Modality via build_ticket_modality_combinations(); it's a supplement
        # on THIS Modality like everything else, see build_ticket_supplement_vos()'s docstring. The
        # resolved start/end computed here are this Modality's own eventual startDate/endDate (same
        # values used to build ticket_option below) - passed through so an undated supplement
        # defaults to the Modality's own window instead of being dropped, and a supplement whose own
        # dates reach outside that window gets clipped into it.
        #
        # REVERSED (2026-09-15, CONFIRMED PRODUCT-OWNER DECISION): "When Ticket creation and
        # Supplement says: Needs own Modality, we can ignore that information - we want to make
        # the app simple and handy for humans in the future." The "Needs own Modality?"
        # flag/checkbox (is_priced_choice) - and the whole "exclude priced-choice extras from
        # publish" behaviour it drove (2026-08-25 incident fix, see git history for the old
        # reasoning) - is retired: every modality_supplements row is now published as a dated
        # Ticket supplement regardless of is_priced_choice, and nothing excludes or reports rows
        # separately anymore. is_priced_choice may still be present on old saved drafts; it is
        # simply ignored, never read.
        _modality_start = start_date_or_today(extracted_ticket_data.get("start_date"))
        _modality_end = end_date_iso(extracted_ticket_data.get("end_date"))
        _all_modality_supplements = [
            s for s in (extracted_ticket_data.get("modality_supplements") or []) if isinstance(s, dict)
        ]
        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - see build_ticket_supplement_vos' own docstring. Collected here (not just
        # discarded) so the review screen can tell the human which supplement(s) were dropped.
        _ticket_supplement_zero_price_notes = []
        supplements_list = build_ticket_supplement_vos(
            _all_modality_supplements, _modality_start, _modality_end,
            notes=_ticket_supplement_zero_price_notes)

        # CONFIRMED REAL RULE (product owner, 2026-08-25): "A Peak Season surcharge can never have
        # an End date earlier than today's date." A dated supplement (a season, a holiday
        # surcharge - is_priced_choice=false) whose own End Date has already passed can never
        # apply to any future booking - publishing it is dead weight at best and, if a human
        # later reads the date as "this is currently active", actively misleading. Checked against
        # the RESOLVED endDate (after build_ticket_supplement_vos' own default-into-modality-window
        # and clip-into-modality-window logic above), not the raw extracted value, so a blank
        # end_date that correctly defaulted to a future modality window is never flagged - only a
        # genuine explicit-or-clipped past date is. Named out loud (never silently dropped or
        # silently published) and BLOCKS PUBLISH via render_publish_blockers (app.py), same
        # "expired data is a human problem, not a guessing game" precedent as
        # expired_validity_window for the whole ticket's own validity window.
        _today_iso = datetime.date.today().isoformat()
        expired_dated_supplements = [
            f"{(s.translations.get('EN').name if s.translations.get('EN') else '') or 'Unnamed supplement'} "
            f"(ended {s.endDate})"
            for s in supplements_list if s.endDate and s.endDate < _today_iso
        ]

        # The OLD "supplements" key is legacy - anything still sitting there (an older saved draft,
        # or a model that ignored the prompt and used the wrong field) is deliberately DROPPED rather
        # than published, since its shape (no dates, per-passenger amount only) was never real.
        _ignored_ticket_supplements = [
            str((s or {}).get("name") or "").strip()
            for s in (extracted_ticket_data.get("supplements") or []) if isinstance(s, dict)
        ]

        # CANCELLATION POLICY (product owner, 2026-09-04): the document's own extracted
        # cancellation_policy_tiers is deliberately NOT read here anymore - see
        # _MIN_FULL_REFUND_NOTICE_DAYS's module-level comment for the full history. Passing None
        # always yields Momira's own flat 30-day/100%-refund house standard
        # (TicketCancellationRange()'s own default), regardless of what the supplier's contract
        # states.
        ticket_cancellation_tiers = _cancellation_ranges_from_tiers(None)
        ticket_cancellation_ranges = (
            [TicketCancellationRange(cancellationDays=d, cancellationPercentage=p) for d, p in ticket_cancellation_tiers]
            if ticket_cancellation_tiers else [TicketCancellationRange()]
        )
        # CONFIRMED REAL RULE (product owner): the cancellation policy that actually applies
        # must always reach the voucher - see _cancellation_voucher_text()'s docstring.
        # `voucher_remarks` (a broader, human-editable field, not cancellation-specific) still
        # wins as the BASE text if a human set it directly in the review UI - but ai_extractor.py
        # no longer seeds it from the document's own cancellation data (2026-09-04), so in the
        # normal document-extraction case this falls straight to Momira's flat 30-day/100%-refund
        # house standard, never the supplier's stated terms.
        #
        # CONFIRMED REAL BUG (audit, 2026-08-24): the datasheet used to short-circuit the whole
        # composition - `voucher_remarks or <composed text>` - so whenever voucher_remarks was
        # non-empty the packing list and the standing supplier notes were both discarded.
        # Composing from whichever base applies fixes both: the human's text still wins over the
        # cancellation default, and what-to-bring/manual notes are appended either way.
        # CANCELLATION POLICY (product owner, 2026-09-04): the document's own extracted
        # cancellation_policy_text is deliberately NOT read here either (see
        # _cancellation_voucher_text's own docstring) - voucherRemarks always gets Momira's own
        # standing 30-day/100%-refund wording, never the supplier's stated terms, unless a human
        # has directly set voucher_remarks in the review UI.
        _ticket_voucher_base = (
            (extracted_ticket_data.get("voucher_remarks") or "").strip()
            or _cancellation_voucher_text(None, ticket_cancellation_tiers)
        )
        # CONFIRMED REAL RULE (product owner, 2026-08-24): "if the Ticket description from the
        # supplier says, no Entrance fees included, this information must be stated in the Title
        # within (), and it shall be displayed as a bullet point at the Voucher Remark, as this
        # information is very important." Applied to BOTH the composed voucher text (see
        # _with_entrance_fee_notice - prepended, so it's the very first thing a human/customer
        # reads) and the display name below (see _ticket_name_with_entrance_fee_notice - never
        # mutates extracted_ticket_data itself, so the editable Name field never grows a second
        # suffix on a rebuild).
        ticket_cancellation_voucher_text = _with_entrance_fee_notice(
            _with_manual_notes(
                _with_what_to_bring(_ticket_voucher_base, extracted_ticket_data),
                extracted_ticket_data,
            ),
            extracted_ticket_data,
        )
        _ticket_display_name = _ticket_name_with_entrance_fee_notice(
            extracted_ticket_data.get("ticket_name"), extracted_ticket_data)

        # CONFIRMED PRODUCT-OWNER REQUEST (2026-08-25): "whenever there are one or more language
        # for the same price... then we just write 'You can choose between Language A-speaking
        # Guide or Language B-speaking Guide'" in Includes. Built from the SAME `languages` list
        # that publishes on the Modality below, so the sentence can never disagree with what
        # Travel Compositor's own Language Options actually offer. Skipped if an existing Includes
        # line already says as much (a human-written or AI-extracted line already covering it),
        # so this never doubles up on the same information worded two different ways.
        # (_ticket_languages itself is computed above, before this try block - see that comment.)
        _ticket_includes = [strip_stray_html(i) for i in (extracted_ticket_data.get("includes") or [])]
        _language_choice_line = same_price_language_includes_line(_ticket_languages)
        if _language_choice_line and not any(
            "choose between" in (i or "").lower() for i in _ticket_includes
        ):
            _ticket_includes.append(_language_choice_line)

        datasheet_en = TicketDatasheetEN(
            name=_ticket_display_name,
            # strip_stray_html: same 2026-08-25 rule as the voucher text - meeting point and
            # includes/excludes are plain customer-facing text too, and none of them flow through
            # _with_manual_notes (which only wraps the voucher text), so each needs its own pass
            # here.
            #
            # description is deliberately NOT stripped - CONFIRMED BUG FIX (2026-08-26, same
            # report/root cause as ClosedTour's description field above): per TicketDatasheetEN's
            # own schema comment ("HTML, same day-by-day-style rules don't apply (single
            # description block)") and ai_extractor.py's own Ticket prompt ("description: a SINGLE
            # HTML block... Format: <p>paragraph(s)</p>"), a Ticket's description is meant to carry
            # real `<p>` structure, not stray HTML. Stripping it here flattened every paragraph
            # into one run-on block with no formatting, same bug as ClosedTour's description had.
            description=extracted_ticket_data.get("description") or "",
            meetingPoint=strip_stray_html(extracted_ticket_data.get("meeting_point_summary") or "Hotel Lobby"),
            departureTime=time_tables_list[0] if time_tables_list else "",
            # The composed text (see _ticket_voucher_base above) - NOT a bare voucher_remarks
            # short-circuit, which used to drop the packing list and standing notes here while the
            # modality remarks on the same record kept them.
            voucherRemarks=ticket_cancellation_voucher_text,
            includes=_ticket_includes,
            excludes=[strip_stray_html(e) for e in (extracted_ticket_data.get("excludes") or [])],
            activityType=extracted_ticket_data.get("activity_type"),
            # CONFIRMED FIX (2026-08-30 audit, backlog item): TicketDatasheetEN.languageOptions was
            # never populated - it silently fell back to its Pydantic default ([]) on every upload,
            # even though the exact value it needs (_ticket_languages) is already extracted and
            # already used for the Modality's own `languages` field two dozen lines below (see
            # ContractTicketModalityVO(languages=_ticket_languages, ...)). Travel Compositor's
            # "Language Options" tab is meant to read from this field - see ai_extractor.py's own
            # comment on `languages` for that confirmed mapping. list(...) here for the same reason
            # includes/excludes above build fresh lists: never share the same list object as the
            # Modality's own languages= assignment, so editing one later can't silently mutate the
            # other.
            languageOptions=list(_ticket_languages),
        )

        # ---- Images (product owner, 2026-09-06): same real production failure confirmed on
        # Hotel (HRG-T1, "Minimum size of 500x400 required") applies equally here - Ticket's own
        # image field goes through the identical Pexels/Pixabay pickers, so drop any confirmed-
        # too-small image before it can reach Travel Compositor rather than waiting to hit this
        # for real. Only falls back to the placeholder when there WAS at least one picked image
        # and every one of them failed the size check - a genuinely empty pick is left alone.
        _ticket_images_raw = extracted_ticket_data.get("image_urls") or []
        _ticket_images = (
            ensure_images_meet_minimum_size(_ticket_images_raw)[0] if _ticket_images_raw else []
        )

        main_ticket_kwargs = dict(
            code=pre_config.ticket_code,
            name=_ticket_display_name,
            geolocation=GeolocationVO(
                latitude=geoloc.get("latitude") if geoloc.get("latitude") is not None else None,
                longitude=geoloc.get("longitude") if geoloc.get("longitude") is not None else None,
            ),
            city=city,
            datasheets={"EN": datasheet_en},
            currency=pre_config.currency,
            imageUrls=_ticket_images,
            # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers
            # or prices from a document, we round up ... 35 and 10 cents ... would say 36") -
            # round_up_currency applied as a code-enforced safety net on these document taxes.
            adultTaxesAmount=round_up_currency(_safe_float(extracted_ticket_data.get("adult_taxes_amount", 0))),
            childTaxesAmount=round_up_currency(_safe_float(extracted_ticket_data.get("child_taxes_amount", 0))),
            infantTaxesAmount=round_up_currency(_safe_float(extracted_ticket_data.get("infant_taxes_amount", 0))),
            daysAvailableBeforeRelease=effective_release_days,
            **dict(zip(("duration", "durationType"), _resolve_ticket_duration(
                extracted_ticket_data.get("duration", 0), extracted_ticket_data.get("duration_type", "HOURS")))),
            cancellationRanges=ticket_cancellation_ranges,
            meetingPoints=meeting_points_out,
            active=False,  # LOCKED default - same confirmed workflow as ClosedTour applies
        )
        # NOTE: deliberately NOT reading extracted_ticket_data.get("product_types")
        # here anymore - product_types (Engines) always uses the curated safe
        # default list from ApiStaticContentTicketVO/schemas.py (confirmed
        # by the product owner). Letting AI-extracted data override that list
        # was a live footgun: a hallucinated/malformed value could silently
        # replace the known-good defaults with no validation against them.
        main_ticket = ApiStaticContentTicketVO(**main_ticket_kwargs)
        main_ticket_payload = main_ticket.dict()
    except ValidationError as e:
        main_ticket_error = str(e)
    except (ValueError, TypeError) as e:
        # Plain Python errors (e.g. a non-numeric string reaching float())
        # used to propagate uncaught instead of degrading to a friendly
        # per-field error message.
        main_ticket_error = f"Couldn't build the ticket payload - {e}"

    ticket_option_payload = None
    ticket_option_error = None
    try:
        # Pricing is 3 mutually-exclusive modes (DISTRIBUTION/OCCUPANCY/SERVICE).
        # The API doesn't ignore the fields belonging to the two UNSELECTED
        # modes - it validates/stores whatever is sent. Historically all three
        # fields were sent unconditionally, so switching modes in the UI left
        # stale values (e.g. an old Distribution adult price) sitting in the
        # payload alongside the new Occupancy/Service data and caused
        # conflicts. Zero out the two unselected modes' fields here, based on
        # the actually-selected price_type, regardless of what's still
        # sitting in the extracted/session data.
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36") -
        # round_up_currency applied to every genuine document price below as a code-enforced
        # safety net (the base_adult_price=1.0/base_*_price=0.0 PLACEHOLDER overrides further
        # down for the unselected price modes are not document prices and are left as-is).
        selected_price_type = extracted_ticket_data.get("price_type") or "OCCUPANCY"
        base_adult_price = round_up_currency(_safe_float(extracted_ticket_data.get("base_adult_price", 0)))
        base_children_price = round_up_currency(_safe_float(extracted_ticket_data.get("base_children_price", 0)))
        base_infant_price = round_up_currency(_safe_float(extracted_ticket_data.get("base_infant_price", 0)))
        base_service_price = round_up_currency(_safe_float(extracted_ticket_data.get("base_service_price", 0)))
        # Each row can carry the same NaN-from-a-blank-data_editor-cell risk
        # as any other numeric UI field (see _safe_float's docstring) - sanitize
        # every entry rather than trusting the list as passed through.
        #
        # CONFIRMED REAL SYSTEM LIMIT (product owner, same rule as _MAX_OCCUPANCY_PAX above -
        # "we have the max of 9 People available, so when a price is seen for 10 or more pax,
        # we can ignore that - for all services"): app.py already drops occupancy rows above
        # this cap in its own UI, but that only covers the interactive path. Enforcing it again
        # here means a stale saved draft, an "update_option" pre-fill straight from Travel
        # Compositor's live data, or any future caller of this function can never publish an
        # unbookable 10+ pax tier even if the UI-level filter is ever bypassed or forgotten.
        #
        # CONFIRMED REAL BUG (production failure, real API response): "Number of passengers
        # in occupancy is greater than max passengers allowed in the contract" - the real
        # ceiling is THIS TICKET'S OWN maxPassengers (a human-set value that can be as low as
        # 2), not the flat system-wide 9. 9 is only the upper bound of the upper bound. Cap
        # against whichever is actually lower so a ticket configured for e.g. max 6 passengers
        # can never carry a 7-9 pax occupancy row that Travel Compositor would reject outright.
        effective_occupancy_cap = min(_MAX_OCCUPANCY_PAX, _safe_int(pre_config.max_passengers, fallback=_MAX_OCCUPANCY_PAX))
        # CONFIRMED PRODUCT-OWNER REQUEST (2026-08-13): "when child age is between 2 and 12, we
        # must add a child price column next to adult price in pricing table."
        #
        # CONFIRMED REAL SHAPE (2026-08-13, live GET /tickets/{supplierId}/{ticketCode}/{optionCode}
        # response, captured via the app's own debug panel after saving a Children price directly
        # in Travel Compositor's UI): occupancyPrices is ONE FLAT LIST holding both adult and
        # child rows for the same modality - there is no separate array and no "childAmount"
        # field on the adult row (that was an earlier, wrong guess - it silently did nothing).
        # A child row is a completely separate {"occupancy": n, "amount": <child price for that
        # headcount>, "ageRange": {"min": <childAgeMin>, "max": <childAgeMax>}} entry alongside
        # the adult {"occupancy": n, "amount": <adult price>} entry for the SAME occupancy number
        # - the "ageRange" key is what Travel Compositor uses to tell the two apart (real example
        # also included a server-assigned "id" per row, which is never sent on write - same
        # convention as every other list here, e.g. hotel rate seasons only echo an id when
        # matching an existing row, otherwise Travel Compositor assigns one).
        children_allowed_for_pricing = not bool(extracted_ticket_data.get("disallow_children", False))
        occ_child_age_min, occ_child_age_max = resolve_child_age_band(
            extracted_ticket_data.get("child_age_min"), extracted_ticket_data.get("child_age_max"), 2, 12)
        occupancy_prices = []
        for o in (extracted_ticket_data.get("occupancy_prices") or []):
            if not isinstance(o, dict):
                continue
            occ_n = _safe_int(o.get("occupancy", 1), fallback=1)
            if occ_n > effective_occupancy_cap:
                continue
            adult_amount = round_up_currency(_safe_float(o.get("amount", 0)))
            occupancy_prices.append({"occupancy": occ_n, "amount": adult_amount})
            if children_allowed_for_pricing and o.get("child_amount") not in (None, ""):
                child_amount = round_up_currency(_safe_float(o.get("child_amount", 0)))
                if child_amount > adult_amount:
                    child_amount = adult_amount
                occupancy_prices.append({
                    "occupancy": occ_n, "amount": child_amount,
                    "ageRange": {"min": occ_child_age_min, "max": occ_child_age_max},
                })
        if selected_price_type != "DISTRIBUTION":
            # baseAdultPrice is REQUIRED on ContractTicketModalityVO regardless
            # of price mode (schemas.py: Field(...)) - confirmed the real API
            # rejects 0 here even when the actual price lives elsewhere
            # (Occupancy table / Service flat total). Use 1 as a harmless
            # nonzero placeholder rather than a real per-adult charge.
            base_adult_price = 1.0
            base_children_price = 0.0
            base_infant_price = 0.0
        if selected_price_type != "SERVICE":
            base_service_price = 0.0
        if selected_price_type != "OCCUPANCY":
            occupancy_prices = []

        _today_str = datetime.date.today().isoformat()
        combined_ticket_stop_sales = [
            s for s in (extracted_ticket_data.get("stop_sales", []) or [])
            if isinstance(s, dict) and s.get("start") and s.get("end") and s.get("end") >= _today_str
        ]
        if is_indonesia:
            combined_ticket_stop_sales = _merge_stop_sales(combined_ticket_stop_sales, indonesia_holiday_stop_sales())
        if is_china:
            combined_ticket_stop_sales = _merge_stop_sales(combined_ticket_stop_sales, chinese_holiday_stop_sales())

        ticket_option = ContractTicketModalityVO(
            code=pre_config.modality_code,
            operationalDays=extracted_ticket_data.get("operational_days", WEEKDAY_NAMES.copy()),
            # CONFIRMED REAL REQUEST (human feedback): the "Condition" field
            # (Travel Compositor's per-modality remarks) used to always be
            # blank - now always carries the SAME cancellation text shown on
            # the Voucher Remarks field above (via _cancellation_voucher_text -
            # document-stated policy, or the standing default when nothing was
            # stated), so staff see it too and the two fields can't drift apart.
            # CONFIRMED (product owner, 2026-08-22): code and client-facing name are NOT the same
            # thing - see TicketHumanPreConfig.modality_name's docstring. Falls back to
            # modality_code when no separate name was given (no supplier reference code appended).
            #
            # CONFIRMED PRODUCT-OWNER RULE (2026-08-25): "please in the Remarks of Modality
            # within Ticket, no Bullet points." Same underlying text as the Voucher Remarks
            # above, but with any "•"/"-"/"*" list markers stripped - see _strip_bullet_points'
            # docstring for exactly what keeps its bullets (Voucher Remarks) vs. what doesn't
            # (this field).
            remarks={"EN": TicketRemark(name=pre_config.modality_name or pre_config.modality_code,
                                        remarks=_sentences_from_lines(_strip_bullet_points(ticket_cancellation_voucher_text))[:255])},
            supplements=supplements_list,
            stopSales=combined_ticket_stop_sales,
            ticketsPerDay=99,
            disallowChildren=bool(extracted_ticket_data.get("disallow_children", False)),
            onRequest=pre_config.on_request,
            disallowInfant=bool(extracted_ticket_data.get("disallow_infant", False)),
            disallowAdult=bool(extracted_ticket_data.get("disallow_adult", False)),
            startDate=_modality_start,
            endDate=_modality_end,
            baseAdultPrice=base_adult_price,
            baseChildrenPrice=base_children_price,
            baseInfantPrice=base_infant_price,
            baseServicePrice=base_service_price,
            occupancyPrices=occupancy_prices,
            priceType=selected_price_type,
            # CONFIRMED REAL BUG (audit, 2026-08-24): this was the one place the 9-pax platform
            # cap ("applies for all services", see _MAX_OCCUPANCY_PAX at the top of this file)
            # escaped - ClosedTour enforces it in its schema validator, Transfer/Transport/Hotel
            # all clip, and Ticket clips its price ROWS (effective_occupancy_cap) but published
            # maxPassengers straight from the dropdown, which offers up to 20. The result was a
            # ticket advertising maxPassengers=15 with occupancy prices only up to 9 - Travel
            # Compositor offering a group size that has no rate behind it. This is the mirror of
            # the real TC error already quoted above ("Number of passengers in occupancy is
            # greater than max passengers allowed"): the cap was applied to one side only.
            maxPassengers=min(_safe_int(pre_config.max_passengers, fallback=_MAX_OCCUPANCY_PAX),
                              _MAX_OCCUPANCY_PAX),
            minPassengers=pre_config.min_passengers,
            # Confirmed by product owner: infant = 0-2, child = 2-12,
            # internationally standard, same for Tickets and ClosedTours.
            #
            # CONFIRMED REAL BUG: this used to be a bare "if not None else default" passthrough,
            # skipping resolve_child_age_band's inversion repair that ClosedTour already gets
            # (see line ~1060 above). A document saying "children accepted from age 14" with no
            # stated ceiling extracts as child_age_min=14, child_age_max=None - the passthrough
            # published childAgeMin=14, childAgeMax=12, an INVERTED band that (per
            # resolve_child_age_band's own docstring) bills every child as an infant, for the
            # exact same kind of source statement ClosedTour already handles correctly.
            **dict(zip(("childAgeMin", "childAgeMax"), resolve_child_age_band(
                extracted_ticket_data.get("child_age_min"), extracted_ticket_data.get("child_age_max"),
                2, 12))),
            languages=_ticket_languages,
            timeTables=time_tables_list,
            **dict(zip(("duration", "durationType"), _resolve_ticket_duration(
                extracted_ticket_data.get("duration", 0), extracted_ticket_data.get("duration_type", "HOURS")))),
        )
        ticket_option_payload = ticket_option.dict()
    except ValidationError as e:
        ticket_option_error = str(e)
    except (ValueError, TypeError) as e:
        ticket_option_error = f"Couldn't build the ticket option payload - {e}"

    return {
        "supplier_id": pre_config.supplier_id,
        "main_ticket_code": f"TICKET-{pre_config.ticket_code}",  # our own guess, real code comes from the API response
        "main_ticket_payload": main_ticket_payload,
        "main_ticket_error": main_ticket_error,
        "ticket_option_payload": ticket_option_payload,
        "ticket_option_error": ticket_option_error,
        # Named out loud rather than dropped in silence - see the supplements block above.
        "ignored_ticket_supplements": [n for n in _ignored_ticket_supplements if n],
        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - see build_ticket_supplement_vos' own docstring. Shown via
        # render_supplement_zero_price_notes on the review screen.
        "supplement_zero_price_notes": _ticket_supplement_zero_price_notes,
        # RETIRED (2026-09-15): "Needs own Modality?" / is_priced_choice no longer excludes
        # anything from supplements_list (see the comment above supplements_list), so there is
        # nothing left to report here. Kept as an always-empty list rather than removed outright,
        # so any caller still reading this key (none found in this codebase, but a safety margin
        # for anything outside it) degrades to "nothing excluded" instead of a KeyError.
        "excluded_language_choice_extras": [],
        # CONFIRMED REAL RULE (product owner, 2026-08-25): "A Peak Season surcharge can never have
        # an End date earlier than today's date." Blocks publish via render_publish_blockers
        # (app.py) - see the comment above supplements_list for the full rule.
        "expired_dated_supplements": expired_dated_supplements,
        "geolocation_resolved": geoloc.get("valid", False),
        "geolocation_source": geoloc.get("source"),
        "geolocation_name": geoloc.get("name"),
        "geolocation_latitude": geoloc.get("latitude"),
        "geolocation_longitude": geoloc.get("longitude"),
        "is_indonesia": is_indonesia,
        "indonesia_holiday_note": indonesia_holiday_coverage_note() if is_indonesia else None,
        "is_vietnam": is_vietnam,
        "tet_overlap": tet_overlap,
        "tet_holiday_note": tet_holiday_reminder_note() if is_vietnam else None,
        "is_china": is_china,
        "china_holiday_note": chinese_holiday_coverage_note() if is_china else None,
        "effective_release_days": effective_release_days,
        "release_days_overridden": effective_release_days != pre_config.days_available_before_release,
        "has_real_pricing": any([
            extracted_ticket_data.get("base_adult_price", 0),
            extracted_ticket_data.get("base_children_price", 0),
            extracted_ticket_data.get("base_infant_price", 0),
        ]),
        # CONFIRMED RULE (product owner, 2026-08-24): an expired document blocks publish rather
        # than being silently floored/inverted - see expired_validity_window()'s docstring. Takes
        # the document's OWN stated dates, not the floored startDate on the payload above.
        "expired_validity_error": expired_validity_window(
            extracted_ticket_data.get("start_date"), extracted_ticket_data.get("end_date")),
        # CONFIRMED RULE (product owner, 2026-08-24): "block publish, like Hotel does" - a Ticket
        # must never go live with an occupancy row priced at 0.00. The pricing editor materializes
        # rows 1..cap defaulting to 0, so a document that prices only 1-4 pax used to leave 5-9
        # bookable at zero. Named here, blocked at the publish gate in app.py.
        #
        # CONFIRMED REAL BUG (audit, 2026-08-28): occupancy_prices holds TWO row kinds per pax
        # count - the adult row ({"occupancy": n, "amount": ...}) and, only when children are
        # separately priced, a second child row for the SAME occupancy number, distinguished
        # solely by carrying an "ageRange" key (see the comment above occupancy_prices'
        # construction). This check used to flag an occupancy number the moment ANY row at that
        # count was 0 - which false-positived on the entirely normal "children go free"
        # (child_amount=0) case: a ticket correctly priced at, say, 100 for an adult and 0 for a
        # child was hard-blocked from publishing as if it were "sellable for free", the exact
        # opposite of what this gate exists to catch. Only ADULT rows (no "ageRange" key) are
        # checked now - a genuinely free child seat is a real, common pricing choice, not a
        # missing price.
        "zero_priced_occupancies": [
            int(row.get("occupancy"))
            for row in (occupancy_prices or [])
            if isinstance(row, dict) and row.get("occupancy") is not None
            and not row.get("ageRange")
            and not _safe_float((row.get("price") or {}).get("amount"
                ) if isinstance(row.get("price"), dict) else row.get("amount"), fallback=0.0)
        ],
    }


def build_ticket_voucher_remarks_only_update(live_ticket: Dict[str, Any], price_valid_until_date: Any) -> Dict[str, Any]:
    """CONFIRMED PRODUCT-OWNER REQUEST (2026-09-08): "once we receive new prices for the
    services... we must exchange the code with the correct date." The "Price only" ticket-update
    path (see app.py's tk_is_option_only) is deliberately the FAST path - it re-extracts and
    publishes only the Modality's pricing (client.update_ticket_option), never the main ticket's
    own datasheet, so it has no name/description/etc. of its own to safely rebuild a full
    update_ticket payload from (build_ticket_payloads does a lot more than that - geocoding,
    holiday rules, meeting-point resolution - and would need real extracted content this path
    never gathers).

    This is the minimal alternative for that path: takes the ticket's OWN currently-live GET
    response (already fetched into st.session_state.tk_fetched_ticket before this flow ever
    reaches Step 5 - see "Check what's already online for this code" in app.py) UNCHANGED, and
    rewrites ONLY datasheets['EN']['voucherRemarks'] via with_price_validity_code - every other
    field (name, description, meeting points, cancellation terms, etc.) is republished exactly
    as it already is live, so this can never accidentally corrupt content this path never showed
    the human in the first place.

    live_ticket: the raw dict from client.get_ticket() (ApiStaticContentTicketVO shape).
    price_valid_until_date: whatever the human entered in the "Prices confirmed valid until"
    field - a date, an ISO string, or blank (which strips any existing code instead of setting a
    new one - see with_price_validity_code's own docstring for why that's correct, not a no-op)."""
    import copy
    payload = copy.deepcopy(live_ticket or {})
    payload.pop("error", None)
    datasheets = payload.get("datasheets") or {}
    en = dict(datasheets.get("EN") or {})
    en["voucherRemarks"] = with_price_validity_code(
        en.get("voucherRemarks", ""), {"price_valid_until_date": price_valid_until_date})
    datasheets = dict(datasheets)
    datasheets["EN"] = en
    payload["datasheets"] = datasheets
    return payload


# ==========================================
# TRANSFER PAYLOAD BUILDER
# Confirmed against 3 real supplier rate sheets and a series of
# product-owner clarifications - see schemas.py's Transfer section for the
# field-by-field real-data confirmations this maps onto.
# ==========================================

_TRANSFER_PRODUCT_TYPE_KEYWORDS = [
    ("LUXURY", ["luxury"]),
    ("PREMIUM", ["premium", "superior"]),
    ("SPECIAL", ["special"]),
    ("EXPRESS", ["express"]),
    ("STANDARD", ["standard"]),
    ("ECONOMY", ["economy", "budget"]),
]


def _map_transfer_product_type(class_hint: str) -> str:
    """Best-effort mapping of a supplier's free-text tier label to Travel Compositor's
    productType enum - UNCONFIRMED against real data beyond "Standard" (an exact match),
    reviewable/editable per record in the UI rather than blocking on a perfect mapping."""
    text = (class_hint or "").lower()
    for enum_val, keywords in _TRANSFER_PRODUCT_TYPE_KEYWORDS:
        if any(k in text for k in keywords):
            return enum_val
    return "ECONOMY"


_TRANSFER_SERVICE_TYPE_KEYWORDS = [
    ("SHARED", ["seat in coach", "seat-in-coach", "joint", "shared"]),
    ("SHUTTLE", ["shuttle"]),
    ("PRIVATE", ["private", "exclusive"]),
]


def _map_transfer_service_type(service_name: str) -> str:
    """CONFIRMED distinction from real data: a supplier's 'ChargeUnit-Pax' shared/seat-in-coach
    service maps to SHARED/SHUTTLE, while a 'ChargeUnit-Service' flat-per-vehicle service maps to
    PRIVATE - every real live example seen so far was PRIVATE. Order matters: check the more
    specific "seat in coach" phrasing before the generic "shuttle" keyword."""
    text = (service_name or "").lower()
    for enum_val, keywords in _TRANSFER_SERVICE_TYPE_KEYWORDS:
        if any(k in text for k in keywords):
            return enum_val
    return "PRIVATE"


_TRANSFER_VEHICLE_TYPE_KEYWORDS = [
    ("MINIVAN", ["mini-van", "minivan", "mini van", "van"]),
    ("COACH", ["coach", "bus", "micro bus", "minibus"]),
    ("LIMOUSINE", ["limo", "limousine"]),
    ("CAR", ["car", "sedan", "avanza", "innova", "premio"]),
]


def _map_transfer_vehicle_type(vehicle_hint: str, service_name: str) -> str:
    """Best-effort mapping - UNCONFIRMED against the full ~30-value vehicleType enum (only
    the exact text "CAR" is confirmed via real live data), reviewable/editable per record."""
    text = f"{vehicle_hint or ''} {service_name or ''}".lower()
    for enum_val, keywords in _TRANSFER_VEHICLE_TYPE_KEYWORDS:
        if any(k in text for k in keywords):
            return enum_val
    return "CAR"


# CONFIRMED REAL RULE (product owner, ~99% of real contracts): almost every transfer is
# door-to-door regardless of service type/tier - NOT conditional on Private vs Shared as
# originally guessed. Applied as the default property for every transfer; removable per
# record in the review UI for the rare exception.
_DEFAULT_TRANSFER_PROPERTIES = [
    TransferPropertyVO(propertyType="DOORTODOOR", translations={"EN": TransferPropertyTranslation(description="Door to Door")}),
]


def build_transfer_payload(
    pre_config: TransferHumanPreConfig,
    extracted_transfer_data: Dict[str, Any],
    api_client: TravelCompositorAPI,
    existing_transfer_id: str = None,
    existing_transfer_snapshot: Dict[str, Any] = None,
) -> Dict[str, Any]:
    """
    Builds one ContractTransferVO payload from AI-extracted rate-sheet data
    (see ai_extractor.py's extract_transfer_data). Unlike ClosedTour/Ticket,
    there's no human-assigned code to key this off of - `existing_transfer_id`
    (from a confirmed match, see transfer_matcher.py) gets set on the
    payload's own 'id' field when this is an update, and left None for a
    fresh create; api_client.create_transfer/update_transfer decide which
    endpoint to call based on which flow the human is in, not on this value.

    `existing_transfer_snapshot`: the full current GET /transfer/{supplierId}/{id}
    response, if this is an update (the caller fetches it - see app.py). CONFIRMED
    REAL RULE (product owner): a live transfer is typically already bookable far
    into the future (real examples show endDate=2049-12-31) - a seasonal rate-sheet
    refresh should update PRICING, not narrow that validity window back down to
    whatever season text happens to be printed on this year's sheet. When a
    snapshot is given, startDate/endDate/images/properties are preserved from the
    EXISTING live record rather than overwritten by the newly extracted document -
    this is the "merge, don't overwrite" behavior promised for updates. For a
    fresh create (no snapshot), the extracted document's own season dates and
    default door-to-door property are used instead, as before.
    """
    departure_name = extracted_transfer_data.get("departure_name", "") or ""
    arrival_name = extracted_transfer_data.get("arrival_name", "") or ""
    is_zone_based = bool(extracted_transfer_data.get("is_zone_based", False))

    def _resolve_location(place_name):
        """CONFIRMED ORDER: for zone-based (area) routing, resolve against this supplier's
        own Transfer Zones first, using resolve_transfer_zone() (returns a real zone id for
        departureLocationId/arrivalLocationId - appropriate for a broad named area rather
        than one GPS pin, e.g. Bali's "South Bali (Tuban/Kuta/...)"). For point-to-point
        routing, or when no matching zone exists for this supplier, fall back to raw
        geolocation - transfer-zone coordinates first, then the free OpenStreetMap geocoder -
        same confirmed TC-first order used everywhere else in this app."""
        if is_zone_based:
            zr = api_client.resolve_transfer_zone(pre_config.supplier_id, place_name)
            if zr.get("valid"):
                return {
                    "name": zr.get("name") or place_name, "latitude": zr.get("latitude"),
                    "longitude": zr.get("longitude"), "zone_radius": zr.get("zone_radius"),
                    "zone_id": zr.get("zone_id"), "valid": True, "source": "transfer_zone",
                }
        tz_result = api_client.resolve_transfer_zone_geolocation(pre_config.supplier_id, place_name)
        if tz_result.get("valid"):
            return {
                "name": tz_result.get("name") or place_name, "latitude": tz_result["latitude"],
                "longitude": tz_result["longitude"], "zone_radius": None, "zone_id": None,
                "valid": True, "source": "transfer_zone",
            }
        geo_result = geocode(place_name)
        provider_labels = {"nominatim": "OpenStreetMap/Nominatim", "photon": "OpenStreetMap/Photon"}
        return {
            "name": geo_result.get("display_name") or place_name,
            "latitude": geo_result.get("latitude"), "longitude": geo_result.get("longitude"),
            "zone_radius": None, "zone_id": None,
            "valid": geo_result.get("valid", False),
            "source": provider_labels.get(geo_result.get("provider"), "OpenStreetMap") if geo_result.get("valid") else "not_found",
        }

    departure_geo = _resolve_location(departure_name)
    arrival_geo = _resolve_location(arrival_name)

    payload_error = None
    payload = None
    synthesized_solo_tier = False
    try:
        departure_loc = TransferLocationVO(
            name=departure_geo.get("name") or departure_name,
            geolocation=(GeolocationVO(latitude=departure_geo["latitude"], longitude=departure_geo["longitude"])
                         if departure_geo.get("latitude") is not None and departure_geo.get("longitude") is not None else None),
            zoneRadius=departure_geo.get("zone_radius"),
        )
        arrival_loc = TransferLocationVO(
            name=arrival_geo.get("name") or arrival_name,
            geolocation=(GeolocationVO(latitude=arrival_geo["latitude"], longitude=arrival_geo["longitude"])
                         if arrival_geo.get("latitude") is not None and arrival_geo.get("longitude") is not None else None),
            zoneRadius=arrival_geo.get("zone_radius"),
        )

        service_name = extracted_transfer_data.get("service_name") or "Transfer"
        class_hint = extracted_transfer_data.get("class_or_product_type") or ""
        name_prefix = service_name if not class_hint or class_hint.lower() in service_name.lower() \
            else f"{service_name} ({class_hint})"
        generated_transfer_name = f"{name_prefix}: {departure_name} - {arrival_name}".strip(": ")
        # CONFIRMED REAL RULE (product owner): "do not change the name and the description of
        # transfer and transport" on an update/refresh - same _locked_on_update principle
        # already applied to currency/min/max occupancy/dates/images/properties. The name and
        # description are how the listing already reads to a booking agent; a rate-sheet
        # refresh should update pricing, not silently reword the listing because this run's
        # extraction phrased the route slightly differently than the original one did.
        transfer_name, _name_inherited = _locked_on_update(
            existing_transfer_snapshot, "name", generated_transfer_name)
        transfer_name = strip_stray_html(transfer_name)
        existing_datasheet_en = ((existing_transfer_snapshot or {}).get("datasheets") or {}).get("EN") or {}
        effective_description, _description_inherited = _locked_on_update(
            {"description": existing_datasheet_en.get("description")} if existing_datasheet_en else None,
            "description", extracted_transfer_data.get("description") or "")
        effective_description = strip_stray_html(effective_description)

        # CANCELLATION POLICY (product owner, 2026-09-04): the document's own extracted
        # cancellation_policy_tiers/cancellation_policy_text is deliberately NOT read here
        # anymore - see _MIN_FULL_REFUND_NOTICE_DAYS's module-level comment for the full
        # history. Expressed as text here since Transfer has no structured cancellation field,
        # unlike ClosedTour/Ticket - passing None for both always yields Momira's own flat
        # 30-day/100%-refund house standard text, never the supplier's stated terms.
        cancellation_tiers = _cancellation_ranges_from_tiers(None)
        # CONFIRMED PRODUCT-OWNER RULE (2026-09-08): "once we receive new prices... the old
        # Code, and only the old code, must be deleted and the new Code must be added. All
        # other informations in the Voucher remarks must stay, as long as the conditions
        # itself has not changed." Same "LIVE wins on update" principle already applied to
        # name/description above (_locked_on_update) - a price-list-driven update must not
        # silently drop a location note / what-to-bring line / standing note the current
        # document simply doesn't happen to restate. On an UPDATE with real live voucher text,
        # that text (its own old price-validity code stripped, re-added at the very end) is the
        # BASE - every ingredient below is appended only if it isn't ALREADY there (see
        # _append_if_new), so an update that changes nothing about the conditions really does
        # publish byte-for-byte the same text (plus the new code). A genuinely NEW addition -
        # a changed standing note, a new location note in this run's document - still lands,
        # since it won't already be a substring of the old text. A brand-new create (no live
        # text yet) builds the text fresh exactly as before.
        voucher_text = strip_price_validity_code(existing_datasheet_en.get("voucherRemarks") or "") \
            if existing_datasheet_en else ""
        voucher_text = _append_if_new(voucher_text, _cancellation_voucher_text(None, cancellation_tiers))
        voucher_text = _with_what_to_bring(voucher_text, extracted_transfer_data)
        voucher_text = _with_manual_notes(voucher_text, extracted_transfer_data)
        # CONFIRMED RULE (product owner): a location-conditional cost that can't be safely
        # auto-applied to price (e.g. a harbor-only pickup fee on a route that also serves
        # airport pickups) becomes an informational voucher note instead - never a mandatory
        # charge applied to every booking on the route.
        voucher_text = _append_if_new(voucher_text, extracted_transfer_data.get("location_notes") or "")
        # location_note is appended AFTER _with_manual_notes' own strip_stray_html pass, so it
        # needs its own pass here too - otherwise stray markup in that one field would slip
        # through despite every other voucher-text ingredient being covered.
        voucher_text = strip_stray_html(voucher_text)
        # Price-validity code (product owner, 2026-09-08) - see price_validity.py's own
        # docstring. Applied truly last, after every other voucher-text ingredient.
        voucher_text = with_price_validity_code(voucher_text, extracted_transfer_data)

        # Same "LIVE wins unless blank" treatment as name/description above - a genuinely new
        # pickup instruction in this run's document still wins when there was no live value yet
        # (a brand-new create, or an existing record that never had one).
        effective_pickup_info, _pickup_inherited = _locked_on_update(
            existing_datasheet_en, "pickupDescription", extracted_transfer_data.get("pickup_information") or "")

        datasheet_en = TransferDescriptorVO(
            name=transfer_name,
            description=effective_description,
            pickupDescription=strip_stray_html(effective_pickup_info),
            voucherRemarks=voucher_text,
        )

        charge_unit = (extracted_transfer_data.get("charge_unit") or "per_pax").lower()
        price_by_pax = charge_unit != "per_service"
        currency = extracted_transfer_data.get("currency") or pre_config.currency
        # An existing transfer's own currency is authoritative - see _locked_on_update.
        currency, _currency_inherited = _locked_on_update(
            existing_transfer_snapshot, "currency", currency)

        # CONFIRMED REAL SYSTEM LIMIT (product owner): TC caps bookings at 9 passengers - a
        # supplier rate sheet pricing larger vehicles (e.g. a 9-14 pax coach tier) is pricing
        # something TC can never actually book, so those tiers are dropped here rather than
        # sent, and never counted toward max_occupancy below.
        tiers = [
            t for t in (extracted_transfer_data.get("occupancy_price_tiers") or [])
            if isinstance(t, dict) and _safe_int(t.get("occupancy", 1), fallback=1) <= _MAX_OCCUPANCY_PAX
        ]
        tiers_sorted = sorted(tiers, key=lambda t: _safe_int(t.get("occupancy", 1), fallback=1))

        # CONFIRMED SEMANTICS (product owner): basePrice is the DEFAULT per-occupancy rate;
        # pricesByOccupancy only needs entries for occupancies that DIFFER from it (real
        # example: basePrice=11 covering occupancy 2-4, with only occupancy=1 listed at
        # double that as a solo-traveler surcharge). When a document instead gives a fully
        # explicit rate per bracket (e.g. Bali's 1/2/3-5/6-8/9-14 tiers), we don't try to
        # guess which single tier TC would treat as "the" implicit default - safer to list
        # every stated tier explicitly here, and use the smallest occupancy's rate as the
        # top-level basePrice (a visible, editable default).
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36") -
        # round_up_currency applied as a code-enforced safety net on this document price.
        base_price = round_up_currency(_safe_float(tiers_sorted[0].get("price", 0))) if tiers_sorted else 0.0

        # CONFIRMED REAL RULE (product owner, same rule _locked_on_update's docstring already
        # states): "it also never has to be asked for the min and max passenger" on an UPDATE -
        # those were fixed when the service was created. This used to be computed purely from
        # extracted_transfer_data on every call, update included, so a partial/simplified rate
        # sheet (e.g. one that only prices up to 4 pax) could silently SHRINK a live transfer's
        # maxOccupancy below what real bookings already taken against it require - exactly the
        # failure _locked_on_update's own docstring warns about ("shrinking maxOccupancy on a
        # live transfer invalidates bookings already taken against it").
        min_occupancy, _min_occ_inherited = _locked_on_update(
            existing_transfer_snapshot, "minOccupancy",
            _safe_int(extracted_transfer_data.get("min_occupancy", 1), fallback=1) or 1)
        max_occupancy_fallback = min(
            _safe_int(extracted_transfer_data.get("max_occupancy", 4), fallback=4) or 1,
            _MAX_OCCUPANCY_PAX,
        )
        max_occupancy, _max_occ_inherited = _locked_on_update(
            existing_transfer_snapshot, "maxOccupancy", max_occupancy_fallback)

        # CONFIRMED REAL RULE (product owner): a per-vehicle rate sheet that only describes a
        # single (smaller) vehicle must still price every occupancy up to the 9-pax system cap -
        # see _extend_tiers_for_multi_vehicle_pricing()'s docstring. Extends tiers_sorted BEFORE
        # max_occupancy is capped below, since this genuinely extends real bookable coverage up
        # to 9 pax (via multiple vehicles), not just a display default.
        # CONFIRMED BUG FIX (audit CRITICAL #1, 2026-09-01): pass the document's own
        # max_occupancy (the bracket's real upper-bound capacity) so the synthesis divides by
        # the actual vehicle size, not the tier's lower-bound "occupancy" field - see the
        # function's docstring for the full 7x-overcharge failure this fixes.
        tiers_sorted = _extend_tiers_for_multi_vehicle_pricing(
            tiers_sorted, price_by_pax, vehicle_capacity=max_occupancy)
        # CONFIRMED BUG FIX (audit HIGH, 2026-09-01, builder.py:2639-2708): the per-pax
        # counterpart to the multi-vehicle synthesis above - see
        # _extend_tiers_for_per_pax_pricing()'s docstring for the 50%/100% overcharge this
        # fixes. Extends BEFORE the max_occupancy reconciliation below for the same reason: this
        # genuinely extends real bookable coverage, not just a display default.
        tiers_sorted = _extend_tiers_for_per_pax_pricing(tiers_sorted, price_by_pax)
        if tiers_sorted:
            # Multi-vehicle synthesis (per-service) or per-pax gap-fill synthesis means this
            # route is now genuinely bookable up to the full system cap, even though the source
            # document's own generic max_occupancy field understated it - same reconciliation
            # for both pricing modes (CONFIRMED BUG FIX, audit MED builder.py:2666-2683: this
            # used to only run for per-vehicle pricing, so a per-pax rate sheet with real tiers
            # above the document's own stated max_occupancy - e.g. explicit 6-pax pricing under
            # a stated max_occupancy of 4 - could publish tiers TC would reject as exceeding the
            # contract's declared capacity).
            max_occupancy = max(max_occupancy, _safe_int(tiers_sorted[-1].get("occupancy", 1), fallback=1))

        # CONFIRMED REAL GAP (product owner, screenshot of a live TRANSFER-nnnnnn record): a
        # rate sheet priced from 2 pax up (min_billable_pax) must still make 1 pax bookable, at
        # the 2-pax rate charged to one person - see _add_transfer_minimum_charge_tier's
        # docstring. Runs AFTER base_price was already captured above from the document's own
        # tiers, so the synthesized solo tier never becomes the visible default rate.
        tiers_sorted = _add_transfer_minimum_charge_tier(
            tiers_sorted, price_by_pax, extracted_transfer_data.get("min_billable_pax"))
        synthesized_solo_tier = any(t.get("synthesized_minimum_charge") for t in tiers_sorted)

        def _money(amount):
            # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers
            # or prices from a document, we round up ... 35 and 10 cents ... would say 36") -
            # round_up_currency applied as a code-enforced safety net; this is the one choke
            # point every per-occupancy Transfer price (basePrice/childPrice/infantPrice) passes
            # through.
            return TransferMoneyVO(amount=round_up_currency(_safe_float(amount)), currency=currency)

        prices_by_occupancy = []
        for t in tiers_sorted:
            occ = _safe_int(t.get("occupancy", 1), fallback=1)
            infant_price = t.get("infant_price")
            prices_by_occupancy.append(TransferOccupancyPriceVO(
                occupancy=occ,
                basePrice=_money(t.get("price", 0)),
                childPrice=_money(transfer_tier_child_price(t)),
                infantPrice=_money(infant_price) if infant_price is not None else TransferMoneyVO(currency=currency),
                priceByPax=price_by_pax,
            ))

        # OPTIONAL/on-request extras - confirmed rule: child seats, non-default guide
        # languages, and similar all belong here (never in supplements, which is mandatory-
        # only). An "on request" qualifier gets folded into the name text itself since this
        # schema has no structured on-request flag.
        additional_services = build_transfer_additional_service_vos(
            extracted_transfer_data.get("additional_services"), default_currency=currency)
        # CONFIRMED RULE: guide language is never included by default (driver-only is the
        # base) - each other language priced in the source becomes its own optional
        # additionalServices surcharge rather than a separate whole transfer record.
        for g in (extracted_transfer_data.get("guide_language_surcharges") or []):
            if not isinstance(g, dict):
                continue
            language = g.get("language") or ""
            if not language:
                continue
            additional_services.append(TransferAdditionalServiceVO(
                currency=currency,
                maximum=max_occupancy,
                price=_safe_float(g.get("surcharge_estimate", 0)),
                translations={"EN": TransferAdditionalServiceTranslation(name=f"{language}-speaking guide")},
            ))

        # MANDATORY, unconditional surcharges only (confirmed rule) - see location_notes
        # handling above for why a location-conditional fee never ends up here. Built after the
        # effective date window is known, further down, so a supplement with no stated dates can
        # inherit the transfer's own validity rather than being left open-ended.
        raw_transfer_supplements = [
            s for s in (extracted_transfer_data.get("mandatory_supplements") or []) if isinstance(s, dict)
        ]

        # CONFIRMED REAL RULE (product owner decision, refined after real usage): a fresh
        # CREATE writes the document's own stated season dates (different documents can
        # genuinely differ). An UPDATE to an already-live transfer instead PRESERVES that
        # transfer's existing startDate/endDate/images/properties - a live transfer is
        # typically already bookable far into the future, and a seasonal rate refresh should
        # update pricing, not narrow that window back down to this year's printed season text.
        if existing_transfer_snapshot:
            effective_start_date = existing_transfer_snapshot.get("startDate") or extracted_transfer_data.get("start_date") or ""
            effective_end_date = existing_transfer_snapshot.get("endDate") or extracted_transfer_data.get("end_date") or ""
            effective_properties = existing_transfer_snapshot.get("properties") or [p.dict() for p in _DEFAULT_TRANSFER_PROPERTIES]
        else:
            effective_start_date = start_date_or_today(extracted_transfer_data.get("start_date"))
            effective_end_date = end_date_iso(extracted_transfer_data.get("end_date"))
            effective_properties = [p.dict() for p in _DEFAULT_TRANSFER_PROPERTIES]
        # See _effective_images_for_update's docstring - the one field here that's an
        # exception to the preserve-on-update rule the rest of this block follows.
        effective_images = _effective_images_for_update(extracted_transfer_data, existing_transfer_snapshot)

        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - see build_transfer_supplement_vos' own docstring. Collected here so the
        # review screen can tell the human which supplement(s) were dropped.
        _transfer_supplement_zero_price_notes = []
        supplements = build_transfer_supplement_vos(
            raw_transfer_supplements, effective_start_date, effective_end_date,
            notes=_transfer_supplement_zero_price_notes)

        transfer_kwargs = dict(
            active=True,
            id=existing_transfer_id,
            name=transfer_name,
            productType=_map_transfer_product_type(class_hint),
            serviceType=_map_transfer_service_type(service_name),
            vehicleType=_map_transfer_vehicle_type(extracted_transfer_data.get("vehicle_hint"), service_name),
            departure=departure_loc,
            arrival=arrival_loc,
            departureLocationId=departure_geo.get("zone_id"),
            arrivalLocationId=arrival_geo.get("zone_id"),
            pickupInformation=extracted_transfer_data.get("pickup_information") or None,
            datasheets={"EN": datasheet_en},
            images=effective_images,
            properties=effective_properties,
            startDate=effective_start_date,
            endDate=effective_end_date,
            releaseContract=pre_config.days_available_before_release,
            currency=currency,
            basePrice=base_price,
            maxOccupancy=max_occupancy,
            minOccupancy=min_occupancy,
            # Decoupled from max_occupancy (a prior version conflated "how many passengers"
            # with "how many separate vehicles" - unrelated concepts that only coincidentally
            # matched in the one real example seen). 4 matches that confirmed real example;
            # allowMultipleVehicles is what actually lets larger groups span >1 vehicle.
            maxVehicles=4,
            allowMultipleVehicles=True,
            pricesByOccupancy=prices_by_occupancy,
            priceByPax=price_by_pax,
            supplements=supplements,
            stopSales=[],
            additionalServices=additional_services,
        )
        transfer = ContractTransferVO(**transfer_kwargs)
        payload = transfer.dict()
    except ValidationError as e:
        payload_error = str(e)
    except (ValueError, TypeError) as e:
        payload_error = f"Couldn't build the transfer payload - {e}"

    return {
        "supplier_id": pre_config.supplier_id,
        "transfer_payload": payload,
        "transfer_error": payload_error,
        "transfer_name": extracted_transfer_data.get("service_name") or "",
        "departure_name": departure_name,
        "arrival_name": arrival_name,
        "departure_geolocation_resolved": departure_geo.get("valid", False),
        "departure_geolocation_source": departure_geo.get("source"),
        "arrival_geolocation_resolved": arrival_geo.get("valid", False),
        "arrival_geolocation_source": arrival_geo.get("source"),
        "is_zone_based": is_zone_based,
        "existing_transfer_id": existing_transfer_id,
        "synthesized_solo_tier": synthesized_solo_tier,
        # CONFIRMED RULE (product owner, 2026-08-24) - see expired_validity_window().
        "expired_validity_error": expired_validity_window(
            extracted_transfer_data.get("start_date"), extracted_transfer_data.get("end_date")),
        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro" - see build_transfer_supplement_vos' own docstring. Shown via
        # render_supplement_zero_price_notes on the review screen.
        "supplement_zero_price_notes": _transfer_supplement_zero_price_notes,
    }


def _swap_route_text(text, old_departure_name, old_arrival_name, suffix_on_fallback=True):
    """Rewrite a SHORT text (a transfer's name/datasheet name) so it reads in the other
    direction, by swapping every occurrence of the OLD departure/arrival names. When the swap
    can't be done (neither the full name nor an alias was found in the text) and
    suffix_on_fallback is True (the default, used for Transfer), falls back to appending
    "(return)" rather than guessing wrong - a name that states the opposite of what it does is
    worse than one that's merely unpolished and needs a human's edit. Only right for a short
    label - see _swap_route_text_if_found for prose fields (description/pickup info), where
    appending "(return)" to a paragraph would look broken rather than helpful.

    CONFIRMED PRODUCT-OWNER FEEDBACK (2026-09-22): "dont add return to the Name of the Transport
    when duplicate them." - build_transport_swap_payload passes suffix_on_fallback=False.
    Extended to Transfer as well (2026-10-20): same rule, no "(return)" appended when the location
    names aren't found in the transfer name - the name is left as-is for the human to edit.

    Same swap-with-placeholder approach as app_helpers._swapped_label (candidate-list "Add the
    return direction" button) - duplicated here in builder.py rather than imported, since
    app_helpers.py already imports FROM builder.py and importing the other way would be
    circular."""
    text = text or ""
    if old_departure_name and old_arrival_name and old_departure_name in text and old_arrival_name in text:
        placeholder = "\x00"
        return (text.replace(old_departure_name, placeholder)
                    .replace(old_arrival_name, old_departure_name)
                    .replace(placeholder, old_arrival_name))
    if suffix_on_fallback:
        return f"{text} (return)".strip()
    return text


def _swap_route_text_if_found(text, old_departure_name, old_arrival_name):
    """Same swap as _swap_route_text, for PROSE fields (description, pickup information) where
    the "(return)" fallback would look broken rather than helpful glued onto a paragraph.
    Returns (new_text, swapped: bool) - when both old location names aren't found in the text
    (a description that doesn't happen to name the route in words, or phrases it differently),
    the text is returned UNCHANGED and swapped=False, so the caller can flag it for a human to
    check by eye rather than silently leaving stale direction text in a way nobody notices."""
    text = text or ""
    if old_departure_name and old_arrival_name and old_departure_name in text and old_arrival_name in text:
        placeholder = "\x00"
        return (text.replace(old_departure_name, placeholder)
                    .replace(old_arrival_name, old_departure_name)
                    .replace(placeholder, old_arrival_name)), True
    return text, False


# Generic descriptor words that commonly trail a location's bare name in real supplier/Travel
# Compositor text - when swapping a route's wording, these need to travel WITH their location
# (see _expand_alias_to_chunk's own docstring for why).
_LOCATION_TRAILING_DESCRIPTOR_WORDS = [
    "hotel", "resort", "villa", "villas", "apartment", "apartments", "airport", "station",
    "terminal", "port", "harbour", "harbor", "house", "riad", "lodge", "camp", "hostel", "inn",
]


def _expand_alias_to_chunk(text: str, alias: str) -> str:
    """CONFIRMED REAL BUG (product owner, 2026-09-16, live "One-way transfer from Cairo Airport
    (CAI or SPX) to Cairo City Hotel" duplicate, screenshot): even after the alias-matching fix
    (_location_name_aliases), swapping just the bare matched alias ("Cairo Airport") produced
    "One-way transfer from Cairo City to Cairo Airport (CAI or SPX) Hotel" - technically correct
    per-word, but the "(CAI or SPX)"/" Hotel" descriptors got stranded on the WRONG location
    because only the bare alias substring was swapped, not the whole descriptive phrase. Product
    owner's own fix: "the App must build a title and description suitable from the Departure and
    arrival" - each location's own qualifier (the airport's own parenthetical code list, the
    hotel's own "Hotel" suffix) describes THAT location regardless of direction, so it must swap
    together with it as one unit, never get left behind or picked up by the other location.

    Given the text position where `alias` was matched, extends the match forward to also consume
    an immediately-following parenthetical group ("Cairo Airport" + " (CAI or SPX)") OR a single
    immediately-following generic descriptor word ("Cairo City" + " Hotel") - never both (real
    examples only ever show one or the other), and only the FIRST occurrence in text (matching
    _swap_route_text's own convention of swapping every occurrence of the returned chunk)."""
    idx = text.find(alias)
    if idx < 0:
        return alias
    end = idx + len(alias)
    paren_match = re.match(r"\s*\([^)]*\)", text[end:])
    if paren_match:
        return text[idx:end + paren_match.end()]
    word_pattern = "|".join(re.escape(w) for w in _LOCATION_TRAILING_DESCRIPTOR_WORDS)
    word_match = re.match(rf"\s+(?:{word_pattern})\b", text[end:], re.IGNORECASE)
    if word_match:
        return text[idx:end + word_match.end()]
    return alias


def build_transfer_swap_payload(existing_transfer_payload: Dict[str, Any]):
    """Given a full existing ContractTransferVO payload (exactly what GET /transfer/{supplierId}/{id}
    returns), builds a payload for the OPPOSITE direction of the SAME route - same vehicle,
    price, cancellation text, images, properties, everything - with only departure and arrival
    swapped (and the name/description/pickup text rewritten to match - see below). Always a
    CREATE (the 'id' field is dropped) - this never updates the original.

    Returns (payload, swap_report, route_info): swap_report is a dict {"name": bool,
    "datasheet_name": bool, "description": bool or None, "pickupDescription": bool or None}
    recording whether each prose field was confidently auto-swapped (True), left unchanged
    because the old location names weren't both found in the text (False - needs a human to
    check/edit it), or wasn't present in the source at all (None). name/datasheet_name always
    fall back to appending "(return)" rather than reporting False (see _swap_route_text) since a
    short label always needs SOME wording; description/pickupDescription use
    _swap_route_text_if_found instead since a paragraph of prose can't get the same "(return)"
    fallback without looking broken. route_info: {"old_departure_name", "old_arrival_name",
    "new_departure_name", "new_arrival_name"} - same shape as build_transport_swap_payload's own
    route_info, for the calling screen's success banner to state both directions explicitly.

    CONFIRMED PRODUCT-OWNER REQUEST (2026-09-16): "when human create a new transfer or
    transport, could the app simple copy the product and just swap the destinations?" A large
    share of new Transfer/Transport creation really is exactly this - the SAME route sold in
    reverse (Hotel -> Airport once Airport -> Hotel already exists), priced identically. Since
    2026-08-12's redesign removed AI-document creation for Transfer/Transport entirely
    ("Transfer and Transport are not possible to automatically Import/upload" - see
    render_update_refresh_flow's own docstring), this is now the intended way a brand-new
    Transfer gets created in this app at all: clone a real, already-published, human-verified
    record instead of re-inventing one from a document.

    FOLLOW-UP CONFIRMED (2026-09-16, product owner, verifying the feature): "does the App
    currently also correct the Name and the description? ... Also the Description must be
    switched, is that already within the app?" Name/datasheet-name swapping was already correct;
    description/pickupDescription were being copied byte-identical from the source (unswapped) -
    this is the fix for that gap.

    Swapping the departure/arrival OBJECTS wholesale (not re-typing/re-geocoding a name from
    scratch) is deliberate: the existing record's location data is already fully resolved to
    real coordinates/zone ids by Travel Compositor, so reusing it is safer than asking the
    geocoder to resolve a freshly typed name and risking it landing on the wrong spot. The
    calling screen still lets a human edit the route names afterward and re-resolve them if the
    swap default isn't exactly right (e.g. a one-way-only pickup point that genuinely differs
    from the drop-off).

    Duplicate-safety (is a transfer for this new route already live?) is the CALLING screen's
    job, not this function's - same "Check for a matching existing transfer" requirement every
    other create flow in this app already enforces before Publish is enabled."""
    payload = copy.deepcopy(existing_transfer_payload or {})
    payload.pop("id", None)
    payload["active"] = True

    old_departure = payload.get("departure") or {}
    old_arrival = payload.get("arrival") or {}
    payload["departure"] = old_arrival
    payload["arrival"] = old_departure
    payload["departureLocationId"], payload["arrivalLocationId"] = (
        payload.get("arrivalLocationId"), payload.get("departureLocationId"))

    # CONFIRMED REAL FIELD (product owner, 2026-09-16, pasted the real Contract - Transfer
    # Swagger): "transferToHotel" is the admin UI's "Transfer IN" checkbox - true = a transfer TO
    # the accommodation. If the ORIGINAL transfer headed to the accommodation, the swapped
    # (reverse-direction) duplicate necessarily heads AWAY from it, and vice versa - this is a
    # genuine logical inversion, never a value that can just be copied through unchanged the way
    # every other field on this payload is. Defaults to True (schemas.py's own default) when the
    # source record predates this field ever being read/stored, same as any other missing field.
    payload["transferToHotel"] = not bool(payload.get("transferToHotel", True))

    old_departure_name = str(old_departure.get("name") or "").strip()
    old_arrival_name = str(old_arrival.get("name") or "").strip()

    # CONFIRMED REAL BUG (product owner, 2026-09-16, live "One-way transfer from Cairo Airport
    # (CAI or SPX) to Cairo City Hotel" duplicate): departure.name was the shorter "Cairo Airport
    # (CAI)" - NOT a literal substring of the transfer's own name/description text, which said
    # "(CAI or SPX)" - so the swap fell through to the "(return)" fallback and left the
    # description unswapped. Same alias-matching fix already used for Transport (see
    # _location_name_aliases' own docstring) - tries the full location name first, then a
    # generic-suffix-stripped and/or parenthetical-stripped alias, before falling back to the
    # bare old_departure_name/old_arrival_name pair (which still behaves exactly as before for
    # any text that never needed an alias in the first place).
    departure_aliases = _location_name_aliases(old_departure_name)
    arrival_aliases = _location_name_aliases(old_arrival_name)

    def _swap_with_aliases(text: str):
        pair = _find_present_location_aliases(text, departure_aliases, arrival_aliases)
        if pair:
            dep_chunk = _expand_alias_to_chunk(text, pair[0])
            arr_chunk = _expand_alias_to_chunk(text, pair[1])
        else:
            dep_chunk, arr_chunk = old_departure_name, old_arrival_name
        return _swap_route_text(text, dep_chunk, arr_chunk, suffix_on_fallback=False)

    def _swap_with_aliases_if_found(text: str):
        pair = _find_present_location_aliases(text, departure_aliases, arrival_aliases)
        if not pair:
            return text, False
        dep_chunk = _expand_alias_to_chunk(text, pair[0])
        arr_chunk = _expand_alias_to_chunk(text, pair[1])
        return _swap_route_text_if_found(text, dep_chunk, arr_chunk)

    swap_report = {"name": None, "datasheet_name": None, "description": None, "pickupDescription": None}
    if payload.get("name"):
        payload["name"] = _swap_with_aliases(payload["name"])
        swap_report["name"] = True

    datasheets = dict(payload.get("datasheets") or {})
    en = dict(datasheets.get("EN") or {})
    if en.get("name"):
        en["name"] = _swap_with_aliases(en["name"])
        swap_report["datasheet_name"] = True
        payload["name"] = en["name"]  # use human-readable EN name as the TC internal name
    if en.get("description"):
        en["description"], swapped = _swap_with_aliases_if_found(en["description"])
        swap_report["description"] = swapped
    if en.get("pickupDescription"):
        en["pickupDescription"], swapped = _swap_with_aliases_if_found(en["pickupDescription"])
        swap_report["pickupDescription"] = swapped
    datasheets["EN"] = en
    payload["datasheets"] = datasheets

    # CONFIRMED PRODUCT-OWNER FEEDBACK (2026-09-16, same live screenshot): the calling screen's
    # success banner showed the UNCHANGED original route ("Cairo Airport (CAI) → Cairo City"),
    # reading as if nothing had been swapped - the exact same misleading-banner bug already fixed
    # for Transport (build_transport_swap_payload's own route_info). Returned here now too so
    # flows/duplicate_transfer.py can state both directions explicitly the same way.
    route_info = {
        "old_departure_name": old_departure_name, "old_arrival_name": old_arrival_name,
        "new_departure_name": old_arrival_name, "new_arrival_name": old_departure_name,
    }
    return payload, swap_report, route_info


# ==========================================
# TRANSPORT
# Confirmed field-by-field against the real Transport Swagger + real GET
# examples across 2 suppliers/routes (Aswan-Hurghada CAR, Praslin-La Digue
# COMBINED car+ferry+car). See schemas.py's ContractTransportVO/
# ContractTransportOptionVO docstrings for the confirmed shape, and
# transport_matcher.py for how an existing transport/option is recognized
# for an update.
# ==========================================

# CONFIRMED REAL RULE (product owner): "Transport Type would be either: Car (for private),
# Van (for shuttle) or Combined (if Transfer + Train or Transfer and Boat, e.g. island to
# island)." The SERVICE CLASS decides it, not the vehicle words in the text - a shuttle is a
# VAN even when the row also says "car". Ordered most-specific first, and the private/shuttle
# rules sit above the generic vehicle keywords so they cannot be overridden by them.
_TRANSPORT_TYPE_KEYWORDS = [
    ("COMBINED", ["combined", "car and ferry", "car + ferry", "multi-leg", "multi leg",
                  "and ferry", "and boat", "and train", "+ train", "+ boat", "+ ferry",
                  "island to island", "island-to-island"]),
    ("PLANE", ["flight", "plane", "airline", "airplane", "aircraft"]),
    ("VAN", ["shuttle", "seat in coach", "seat-in-coach", "sic ", "shared"]),
    ("CAR", ["private", "limousine", "individual"]),
    ("TRAIN", ["train", "rail"]),
    ("FERRY", ["ferry", "boat"]),
    ("BUS", ["bus", "coach"]),
    ("VAN", ["van", "minivan", "minibus"]),
    ("CAR", ["car", "sedan"]),
]


def start_date_or_today(stated):
    """CONFIRMED REAL RULE (product owner): "start date of the Transfer, Transport, Ticket can
    always be the day on the document, and if not stated, it is today."

    Filled here rather than by the AI so it cannot be invented: a hallucinated start date in
    the future makes a product silently unbookable until it arrives, and one in the past is
    equally invisible in a different way. Today is a fact this code has.

    CONFIRMED REAL BUG (product owner, 2026-08-24): "A starting date of a new created ClosedTour,
    Ticket or Hotel can be earliest the actual day today. Somehow the starting date is always
    shown from 2025... this can't be" - a document's OWN stated start date used to pass straight
    through even when it was in the past (e.g. an old rate sheet literally saying "valid from
    01.01.2025"). This single Valid From field represents when the PRODUCT ITSELF becomes
    bookable, being created fresh today - it can never make sense to publish something as valid
    starting on a date that has already passed, no matter what the document says, so a stated
    past date is now floored to today exactly like a genuinely missing one already was.
    CONFIRMED SCOPE: this floor is for Ticket/Transfer/Transport's single Valid From field only -
    Closed Tour/Hotel's seasonal price_list rows are deliberately NOT touched by this function
    (see ContractHotelSeasonVO's own "real season validity... NOT a fixed far-future default"
    rule) - a document listing several consecutive seasons, some already past, extracts correctly
    that way, and an already-expired season row is harmless since no future booking can ever
    match its date range anyway.

    NOTE (2026-08-24): flooring the START alone was not enough and briefly made things worse - on a
    fully-expired rate sheet ("valid 01.01.2025 - 31.12.2025") it produced startDate=today with the
    document's 2025 endDate, an INVERTED, permanently unbookable window that published with no
    error. See expired_validity_window(), which is the guard for that case: an expired document is
    a real-world problem for a human to resolve (get the new rate sheet), not something this
    function can paper over by inventing dates the supplier never agreed to."""
    stated = to_iso_date((stated or "").strip())
    today = datetime.date.today().isoformat()
    if not stated or stated < today:
        return today
    return stated


def end_date_iso(stated):
    """CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): startDate always goes through
    start_date_or_today, whose own "last line of defence" is a to_iso_date() call before the
    today-floor comparison - endDate had no equivalent anywhere in Ticket/Transfer/Transport,
    so it was passed straight through as whatever raw string the extractor produced (a
    non-ISO/ambiguous format could reach the payload unnormalized). This mirrors that same
    to_iso_date defense WITHOUT the floor - only startDate should ever be floored to today, per
    start_date_or_today's own docstring; an end date genuinely in the past is a real expired-
    document problem for expired_validity_window() to catch and block on, not something this
    function should silently paper over."""
    return to_iso_date((stated or "").strip())


def expired_validity_window(stated_start, stated_end):
    """The reason this document cannot be published, or None if its validity window is usable.

    CONFIRMED RULE (product owner, 2026-08-24): "block publish, tell the operator". An expired
    contract is a real-world problem a human has to resolve - get the new rate sheet, or confirm
    the dates - and every automatic alternative guesses at something the supplier never agreed to:
    keeping the past window publishes a product nobody can book, and flooring both ends invents a
    validity period out of thin air.

    THE BUG THIS CLOSES (confirmed by execution): start_date_or_today floors a past START to
    today, but nothing floored or checked the END, and no builder anywhere compared the two. A
    2025 rate sheet therefore built startDate=2026-08-24 with endDate=2025-12-31 - inverted,
    permanently unbookable, and published with no error at all.

    Deliberately takes the document's OWN stated dates, not the floored start: the question being
    asked is "is this document still valid?", which the floored value can no longer answer (it is
    always today or later by construction).

    Returns a human-readable reason string, or None when the window is fine. An unparseable or
    absent end date is NOT treated as expired - an open-ended validity is normal and is handled
    downstream (the house 2049 convention); only a date that genuinely reads as being in the past
    blocks publish."""
    today = datetime.date.today().isoformat()
    end = to_iso_date((stated_end or "").strip())
    start = to_iso_date((stated_start or "").strip())
    # Only a well-formed ISO date can be compared - to_iso_date passes unrecognised text through
    # unchanged, so anything that isn't YYYY-MM-DD is treated as "not stated" rather than guessed at.
    def _iso_or_none(value):
        try:
            datetime.date.fromisoformat(value)
            return value
        except (TypeError, ValueError):
            return None
    end_iso, start_iso = _iso_or_none(end), _iso_or_none(start)
    if end_iso and end_iso < today:
        return (f"This document's validity ended on {end_iso}, which is in the past"
                f"{f' (it ran from {start_iso})' if start_iso else ''}. Publishing it would create "
                f"a product nobody can book. Get the supplier's current rate sheet, or correct the "
                f"validity dates below, before publishing.")
    if start_iso and end_iso and end_iso < start_iso:
        return (f"This document's validity window ends ({end_iso}) before it starts ({start_iso}). "
                f"Correct the dates below before publishing.")
    return None


def round_duration_up_to_hour(duration_time):
    """Round a journey duration UP to the next whole hour.

    CONFIRMED REAL RULE (product owner): "the time shall be rounded up to full hour." Up, never
    nearest: a transport that claims to arrive earlier than it can is a customer standing at a
    meeting point that is not there yet. An exact whole hour is left alone."""
    normalized = normalize_time_hhmmss(duration_time or "")
    if not normalized:
        return ""
    try:
        hh, mm, ss = (int(x) for x in normalized.split(":"))
    except (ValueError, AttributeError):
        return normalized
    if mm or ss:
        hh += 1
    return f"{hh:02d}:00:00"


def transport_description(service_name, departure_name, arrival_name):
    """The house one-sentence description.

    CONFIRMED REAL TEMPLATE (product owner): "[Transport style like Private, or Shuttle].
    Transfer between [ORIGIN] and your booked accommodation in [DESTINATION]." Built here
    rather than asked of the AI: it is a fixed sentence with two names in it, and a model
    writing it freshly each time produces forty slightly different sentences across one
    rate sheet."""
    style = (service_name or "").strip()
    # "Tranfer" (sic) is how the real rate sheet spells it, so the pattern tolerates the
    # missing s rather than leaving the word in the middle of the sentence.
    style = re.sub(r"(?i)\btra?ns?fers?\b", "", style)
    style = re.sub(r"(?i)\btransports?\b", "", style)
    style = re.sub(r"\s{2,}", " ", style).strip(" -–—,")
    style = style or "Transfer"
    origin = (departure_name or "").strip() or "the pick-up point"
    destination = (arrival_name or "").strip() or "your destination"
    return (f"{style}. Transfer between {origin} and your booked accommodation "
            f"in {destination}.")


def transport_company_name(service_name):
    """CONFIRMED REAL TEMPLATE (product owner): "Company name would be 'Private from Hotel to
    Hotel'." Built from the service class so a shuttle reads "Shuttle from Hotel to Hotel"
    without anyone typing it forty times."""
    style = (service_name or "").strip()
    style = re.sub(r"(?i)\btra?ns?fers?\b", "", style)
    style = re.sub(r"(?i)\btransports?\b", "", style)
    style = re.sub(r"\s{2,}", " ", style).strip(" -–—,") or "Private"
    return f"{style} from Hotel to Hotel"


def transport_display_name(departure_name, arrival_name):
    """CONFIRMED REAL TEMPLATE (product owner): name is "DEPARTURE - ARRIVAL"."""
    dep = (departure_name or "").strip()
    arr = (arrival_name or "").strip()
    if dep and arr:
        return f"{dep} - {arr}"
    return dep or arr or ""


def _map_transport_type(type_hint: str, service_name: str) -> str:
    """Best-effort mapping - only CAR, COMBINED (both real live examples), and PLANE (the
    Swagger's own placeholder example value) are confirmed; the rest of the Swagger's stated
    8-value transportType enum is unconfirmed. Reviewable/editable per record, same convention
    as Transfer's vehicleType mapping (_map_transfer_vehicle_type)."""
    text = f"{type_hint or ''} {service_name or ''}".lower()
    for enum_val, keywords in _TRANSPORT_TYPE_KEYWORDS:
        if any(k in text for k in keywords):
            return enum_val
    return "CAR"


def transport_type_is_confirmed_match(type_hint: str, service_name: str) -> bool:
    """CONFIRMED PRODUCT-OWNER DECISION (2026-08-19 audit): _map_transport_type used to fall
    back to CAR for anything that didn't match a known keyword (boat, train, etc.) with nothing
    surfacing to catch a wrong contract term. This lets the UI show a visible warning whenever
    that silent default is about to be used, so it can be caught and corrected before publish
    rather than shipped unnoticed."""
    text = f"{type_hint or ''} {service_name or ''}".lower()
    return any(any(k in text for k in keywords) for _enum_val, keywords in _TRANSPORT_TYPE_KEYWORDS)


def derive_arrival_from_duration(departure_time, duration_time):
    """(arrival_time, plus_days) from a departure and a journey duration.

    CONFIRMED REAL RULE (product owner): "we must add in Transport a Duration Time... The human
    shall in best case only select Departure time." So duration is the fact about the route,
    departure is the operator's choice, and arrival is arithmetic - the one of the three nobody
    should be typing. A hand-typed arrival is also the one most likely to be wrong: the whole
    reason this came up is that both times defaulted to 09:00, publishing a five-hour drive as
    taking no time at all.

    plus_days is set when the arithmetic crosses midnight, because an overnight journey that
    reports arriving before it departed is worse than one with no time at all."""
    dep = normalize_time_hhmmss(departure_time or "")
    dur = normalize_time_hhmmss(duration_time or "")
    if not dep or not dur:
        return None, 0
    try:
        dh, dm, ds = (int(x) for x in dep.split(":"))
        uh, um, us = (int(x) for x in dur.split(":"))
    except (ValueError, AttributeError):
        return None, 0
    total = (dh * 3600 + dm * 60 + ds) + (uh * 3600 + um * 60 + us)
    plus_days, remainder = divmod(total, 24 * 3600)
    hh, rest = divmod(remainder, 3600)
    mm, ss = divmod(rest, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}", int(plus_days)


def _effective_images_for_update(extracted_data, existing_snapshot):
    """Shared by build_transfer_payload and build_transport_payloads: decides the 'images'
    list for the payload.

    NORMAL RULE (preserve-on-update, same as startDate/endDate/properties): an update to an
    already-live Transfer/Transport keeps its EXISTING images untouched; a fresh create starts
    with none - a rate-sheet refresh shouldn't silently touch a photo nobody asked it to.

    THE ONE EXCEPTION (CONFIRMED RULE, product owner, 2026-08-28): extracted_data['image_urls'],
    when present, REPLACES whatever's already live, on both create and update. This is set by
    app.py from supplier_images.py's direction-classified mass-upload image (or a human's
    manual override) - a deliberate, supplier-wide choice a human just made, not a "the
    document happened to mention a photo" extraction that should defer to what's already live.
    That's why it wins even over an update's normal preserve-what's-live rule."""
    if extracted_data.get("image_urls"):
        return list(extracted_data["image_urls"])
    if existing_snapshot:
        return existing_snapshot.get("images") or []
    return []


def _add_minimum_charge_bracket(brackets_sorted, price_per_pax, min_billable_pax=None,
                                max_cap=_MAX_OCCUPANCY_PAX):
    """Make a solo traveller sellable on a per-person rate that has a minimum party size.

    CONFIRMED REAL RULE (product owner): "Private Transfer p.p. valid for (Min.2 pax) in
    Vehicle" means "1 Pax must get an own Modality for the Transport and gets a surcharge, so
    that one pax pays the price as for 2 pax."

    Why it has to be synthesised rather than left to the document: the rate sheet prices ONE
    thing, a per-person rate valid from two people up. Travel Compositor sells per occupancy
    bracket, so if the lowest bracket starts at 2 the product simply cannot be booked by one
    person - it silently disappears from search for every solo enquiry, which is lost revenue
    nobody sees. Publishing the per-person rate down to 1 instead would be worse: it would
    sell a private vehicle at half what the supplier charges, and the loss is real money.

    So a 1..(minimum-1) bracket is added, priced at the per-person rate TIMES the minimum -
    one person pays the two-person total. This is not a guess: a real Aswan-Hurghada transport
    already in Travel Compositor carries exactly this shape, a narrow 1-pax bracket at 180
    against a 2-9 pax bracket at 90 per person.

    Only ever applies to PER-PERSON pricing. A per-vehicle rate has no such problem - the
    vehicle costs the same whoever is in it - and doubling it there would overcharge."""
    if not price_per_pax or not brackets_sorted:
        return brackets_sorted
    lowest = brackets_sorted[0]
    lowest_min = _safe_int(lowest.get("min_occupancy", 1), fallback=1)
    minimum = _safe_int(min_billable_pax, fallback=0) or lowest_min
    # Nothing to do when one person can already book, and never invent a bracket above the cap.
    if minimum <= 1 or lowest_min <= 1 or minimum > max_cap:
        return brackets_sorted
    unit_price = _safe_float(lowest.get("price", 0))
    if unit_price <= 0:
        return brackets_sorted
    solo = {
        "min_occupancy": 1,
        "max_occupancy": max(1, minimum - 1),
        # Per person, and this bracket holds one person - so the per-person figure IS the
        # minimum-party total.
        "price": round_up_currency(unit_price * minimum),
        "child_price": (round_up_currency(_safe_float(lowest.get("child_price")) * minimum)
                        if lowest.get("child_price") is not None else None),
        "infant_price": (round_up_currency(_safe_float(lowest.get("infant_price")) * minimum)
                         if lowest.get("infant_price") is not None else None),
        "synthesized_minimum_charge": True,
    }
    return [solo] + list(brackets_sorted)


def _add_transfer_minimum_charge_tier(tiers_sorted, price_per_pax, min_billable_pax=None,
                                      max_cap=_MAX_OCCUPANCY_PAX):
    """Transfer-shaped counterpart of _add_minimum_charge_bracket() above - same CONFIRMED
    REAL RULE (product owner): "Private Transfer p.p. valid for (Min.2 pax) in Vehicle" means
    "1 Pax must get an own Modality for the Transport and gets a surcharge, so that one pax
    pays the price as for 2 pax." Needed as a separate function rather than reusing
    _add_minimum_charge_bracket() because Transfer's occupancy_price_tiers are single-occupancy
    rows (schemas.TransferOccupancyPriceVO has no min/max range at all, unlike Transport's
    Option brackets) - same idea, different tier shape.

    CONFIRMED REAL GAP (product owner, screenshot of a live TRANSFER-nnnnnn record): this rule
    was already built and live for Transport, but never wired into Transfer's own builder -
    a Transfer whose document only prices 2+ pax got no 1-pax bracket synthesized at all,
    silently dropping solo travellers from search exactly the way _add_minimum_charge_bracket's
    docstring warns about for Transport.

    Only applies when the document's own tiers don't already state occupancy=1 (nothing to
    synthesize if the supplier already prices it), and only for a genuinely per-person rate -
    a per-vehicle rate has no such gap, the vehicle costs the same regardless of headcount."""
    if not price_per_pax or not tiers_sorted:
        return tiers_sorted
    if any(_safe_int(t.get("occupancy", 0), fallback=0) == 1 for t in tiers_sorted):
        return tiers_sorted
    lowest_occupancy = _safe_int(tiers_sorted[0].get("occupancy", 1), fallback=1)
    minimum = _safe_int(min_billable_pax, fallback=0) or lowest_occupancy
    if minimum <= 1 or minimum > max_cap:
        return tiers_sorted
    base_tier = next((t for t in tiers_sorted
                      if _safe_int(t.get("occupancy", 0), fallback=0) == minimum), tiers_sorted[0])
    unit_price = _safe_float(base_tier.get("price", 0))
    if unit_price <= 0:
        return tiers_sorted
    solo = {
        "occupancy": 1,
        # Per person, and this tier holds one person - so the per-person figure IS the
        # minimum-party total, same "times the minimum" rule as Transport's version.
        "price": round_up_currency(unit_price * minimum),
        "child_price": (round_up_currency(_safe_float(base_tier.get("child_price")) * minimum)
                        if base_tier.get("child_price") is not None else None),
        "infant_price": (round_up_currency(_safe_float(base_tier.get("infant_price")) * minimum)
                         if base_tier.get("infant_price") is not None else None),
        "synthesized_minimum_charge": True,
    }
    return sorted([solo] + list(tiers_sorted),
                  key=lambda t: _safe_int(t.get("occupancy", 1), fallback=1))


def _extend_transport_brackets_for_multi_vehicle_pricing(brackets_sorted, price_per_pax, max_cap=_MAX_OCCUPANCY_PAX):
    """
    Transport-specific counterpart to _extend_tiers_for_multi_vehicle_pricing (see that
    function's docstring for the full confirmed rule, product owner: "as 7-8 pax will be needed
    all the time... we must check the prices for that transfer too... in the worst case we must
    book 2 transports" - confirmed to apply generally, Transport included). Operates on RANGE
    brackets (min_occupancy/max_occupancy), not single-occupancy tiers, since Transport's
    per-occupancy pricing is modelled as separate Option sub-resources. Synthesized coverage is
    grouped into contiguous multi-vehicle brackets (e.g. capacity=4 pax -> one bracket covering
    5-8 pax at 2x the price, not four separate single-pax brackets), matching how real
    per-vehicle-style options are actually structured (every real bracket example seen spans a
    range, never a single pax count).
    """
    if price_per_pax or not brackets_sorted:
        return brackets_sorted
    largest = brackets_sorted[-1]
    capacity = _safe_int(largest.get("max_occupancy", 0), fallback=0)
    price = _safe_float(largest.get("price", 0))
    # CONFIRMED BUG FIX (audit 2026-09-01, MEDIUM/LOW batch 3): Transfer's sibling function
    # above scales child_price/infant_price forward by the same vehicles_needed multiplier when
    # the source bracket priced them - this one used to hardcode both to None unconditionally,
    # regardless of whether the largest documented bracket had a real child/infant price. That
    # made every synthesized per-vehicle bracket's children_delta/infant_delta stay 0.0
    # downstream (see build_transport_payloads), so a synthesized bracket correctly doubled the
    # adult price for the extra vehicle while children were priced identically to the
    # single-vehicle base bracket - free, if the source never separately priced them there
    # either. Mirrors Transfer's exact pattern: only scale a price the source actually gave.
    source_child_price = largest.get("child_price")
    source_infant_price = largest.get("infant_price")
    if capacity <= 0 or capacity >= max_cap:
        return brackets_sorted
    extended = list(brackets_sorted)
    occ = capacity + 1
    while occ <= max_cap:
        vehicles_needed = math.ceil(occ / capacity)
        bracket_max = min(max_cap, vehicles_needed * capacity)
        extended.append({
            "min_occupancy": occ,
            "max_occupancy": bracket_max,
            "price": round_up_currency(vehicles_needed * price),
            "child_price": (round_up_currency(vehicles_needed * _safe_float(source_child_price))
                            if source_child_price is not None else None),
            "infant_price": (round_up_currency(vehicles_needed * _safe_float(source_infant_price))
                             if source_infant_price is not None else None),
        })
        occ = bracket_max + 1
    return extended


# Places whose short code is not simply the first three letters. The generic rule below
# ("first three letters, uppercase") gets Luxor -> LUX and Aswan -> ASW right on its own;
# these are the ones where the operator's own codes use the airport/IATA form instead.
_PLACE_SHORT_CODE = {
    "hurghada": "HRG", "marsa alam": "RMF", "sharm el sheikh": "SSH", "sharm": "SSH",
    "cairo": "CAI", "el gouna": "EGN", "elgouna": "EGN", "makadi bay": "MKD",
    "soma bay": "SOM", "sahl hashish": "SHH", "safaga": "SFG", "el quseir": "QSR",
    "port ghalib": "PTG", "abu simbel": "ABS", "alexandria": "HBE", "taba": "TCP",
    "dahab": "DHB", "nuweiba": "NUW", "ain sokhna": "SOK",
}


_TICKET_MAX_MODALITIES = 24
_TICKET_EXTRA_TOKEN_LEN = 4


def _ticket_extra_token(name):
    """A short uppercase token for a modality code - no '-', '+', '/' or '\\'.

    CONFIRMED API CONSTRAINT: those characters break Travel Compositor's URL lookups and the
    publish is rejected, so option tokens are simply run together (the same convention the live
    transport options LUXHRG1 / LUXHRG29 use)."""
    words = re.findall(r"[A-Za-z0-9]+", str(name or ""))
    if not words:
        return "X"
    if len(words) == 1:
        return words[0][:_TICKET_EXTRA_TOKEN_LEN].upper()
    return "".join(w[0] for w in words)[:_TICKET_EXTRA_TOKEN_LEN].upper()


def build_ticket_modality_combinations(base_prices, extra_options, base_code="", base_name="",
                                        max_modalities=_TICKET_MAX_MODALITIES):
    """Every bookable combination of a ticket's extra costs, as Modalities.

    CONFIRMED PRODUCT-OWNER RULE: **Tickets do not have supplements.** Every extra cost is its own
    Modality, priced at the base price PLUS that extra - so a ticket with a base (English guide)
    rate and a German-guide surcharge becomes two Modalities, at base and base+surcharge, not one
    Modality with a supplement bolted on. Confirmed follow-up: when a ticket has SEVERAL extras,
    generate EVERY combination, with the app doing the addition.

    GROUPS ARE WHAT KEEP THIS SANE. Options sharing a `group` are mutually exclusive alternatives
    (you cannot have an English guide and a German guide on the same booking), so each group
    contributes at most one option to a combination. Options in different groups combine freely.
    Without groups, "every combination" would generate an English+German modality, which is not a
    product anyone can sell.

    The all-base combination is always first and always carries the base code/name unchanged, so
    updating an existing ticket never renames or re-codes the modality already live.

    Returns a list of dicts: code, name, adult_price, children_price, infant_price, extras
    (the option names chosen), is_base, plus a `dropped` count on the result of any cap applied.
    """
    base_adult = _safe_float((base_prices or {}).get("adult", 0))
    base_child = _safe_float((base_prices or {}).get("children", 0))
    base_infant = _safe_float((base_prices or {}).get("infant", 0))

    groups, order = {}, []
    for opt in (extra_options or []):
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or "").strip()
        if not name:
            continue
        # An option with no group is independently choosable, so it gets a group of its own
        # rather than being lumped in with every other ungrouped extra (which would wrongly
        # make a lunch upgrade and a photo package mutually exclusive).
        group = str(opt.get("group") or "").strip() or f"__solo__{name}"
        if group not in groups:
            groups[group] = []
            order.append(group)
        groups[group].append(opt)

    combos = [{"extras": [], "adult": base_adult, "children": base_child, "infant": base_infant}]
    for group in order:
        grown = []
        for combo in combos:
            grown.append(combo)                       # this group not chosen
            for opt in groups[group]:
                grown.append({
                    "extras": combo["extras"] + [str(opt.get("name")).strip()],
                    "adult": combo["adult"] + _safe_float(opt.get("adult_price", 0)),
                    "children": combo["children"] + _safe_float(opt.get("children_price", 0)),
                    "infant": combo["infant"] + _safe_float(opt.get("infant_price", 0)),
                })
        combos = grown

    # Fewest extras first, so the base and the simple single-extra products lead the list and
    # are the ones that survive if the cap bites.
    combos.sort(key=lambda c: (len(c["extras"]), c["extras"]))
    dropped = max(0, len(combos) - max(1, int(max_modalities)))
    combos = combos[:max(1, int(max_modalities))]

    out = []
    for combo in combos:
        is_base = not combo["extras"]
        code = base_code if is_base else (
            (base_code or "TKT") + "".join(_ticket_extra_token(e) for e in combo["extras"]))
        name = base_name if is_base else f"{base_name} ({', '.join(combo['extras'])})".strip()
        out.append({
            "code": code, "name": name, "extras": list(combo["extras"]), "is_base": is_base,
            "adult_price": round(combo["adult"], 2), "children_price": round(combo["children"], 2),
            "infant_price": round(combo["infant"], 2), "dropped": dropped,
        })
    return out


def place_short_code(name: str) -> str:
    """A short, readable code for a place, for building modality codes.

    CONFIRMED REAL CONVENTION (product owner, from live options LUXHRG1 / LUXHRG29): the code
    is the two places' short codes run together with the pax range, e.g. Luxor + Hurghada +
    "1". Known places use the operator's own form - Hurghada is HRG, not HUR - and anything
    else falls back to its first three letters, which is what makes this work for a
    destination nobody has listed yet."""
    clean = re.sub(r"(?i)\b(international|intl\.?|airport|city|port)\b", " ", name or "")
    clean = " ".join(clean.split()).strip()
    mapped = _PLACE_SHORT_CODE.get(clean.lower())
    if mapped:
        return mapped
    letters = re.sub(r"[^A-Za-z]", "", clean).upper()
    return letters[:3] or "XXX"


def _generate_transport_option_code(departure_name: str, arrival_name: str, min_occ: int, max_occ: int) -> str:
    """A modality code in the operator's own style: LUXHRG1, LUXHRG29.

    CONFIRMED against real live options on TRANSPORT-415750. Two different routes could in
    principle abbreviate to the same pair; that is tolerable because matching an existing
    option on UPDATE never relies on this code - see
    transport_matcher.match_bracket_to_existing_option() - so a collision costs readability,
    never correctness."""
    route = f"{place_short_code(departure_name)}{place_short_code(arrival_name)}"
    bracket = f"{min_occ}" if min_occ == max_occ else f"{min_occ}{max_occ}"
    return f"{route}{bracket}"


def build_transport_payloads(
    pre_config: TransportHumanPreConfig,
    extracted_transport_data: Dict[str, Any],
    api_client: TravelCompositorAPI,
    existing_transport_id: str = None,
    existing_transport_snapshot: Dict[str, Any] = None,
    existing_options_snapshot: List[Dict[str, Any]] = None,
    force_base_occupancy: Optional[Tuple[int, int]] = None,
) -> Dict[str, Any]:
    """
    Builds BOTH the main ContractTransportVO payload and one ContractTransportOptionVO payload
    per occupancy bracket, given human pre-config + AI-extracted document data + Travel
    Compositor's Transport Base location lookup (api_client.resolve_transport_base). Mirrors
    build_transfer_payload's structure/error-handling conventions, adapted for Transport's
    two-level (parent + options) shape.

    UNLIKE Transfer, Transport has genuinely separate Option sub-resources for pricing - so this
    returns a LIST of option actions (create new / update existing / deactivate orphaned), not a
    single combined payload. The caller (app.py) calls create_transport/update_transport for the
    parent FIRST, then create_transport_option/update_transport_option/deactivate for each option
    action (a fresh create needs the parent's real 'id', only known after the parent step).

    NOTE: ContractTransportVO has NO supplements/additionalServices field at all in the confirmed
    Swagger - unlike Transfer, there's nothing equivalent to build here for optional/mandatory
    surcharges; Transport's schema simply doesn't have anywhere to put them.

    UNCONFIRMED ASSUMPTION (no real per-vehicle Transport example exists to verify against -
    every real example seen has pricePerPax=true): ContractTransportOptionPriceVO only has
    adult/children/infant supplement fields, no generic "vehicle" field, so a per-vehicle
    bracket's delta is written into adultPriceSupplement the same way a per-pax bracket's is -
    it's the only numeric delta field the schema offers. Flag this if a real per-vehicle
    Transport publish ever gets rejected or behaves unexpectedly.

    CONFIRMED MERGE-ON-UPDATE (product owner, same rule as Transfer): pass
    existing_transport_snapshot (the current live GET /transport/{supplierId}/{transportId})
    when updating, so this preserves the existing startDate/endDate/images instead of
    overwriting them with this rate sheet's own season-specific values. Pass
    existing_options_snapshot (every existing option, fetched via get_transport_option for each
    of the parent's optionCodes) so each bracket can be matched to its corresponding existing
    option (by minPassengers/maxPassengers overlap - see transport_matcher.
    match_bracket_to_existing_option, since real option codes are never predictable) rather than
    creating a duplicate; any existing option no longer covered by this rate sheet is returned in
    options_to_deactivate (CONFIRMED product owner rule: "we cannot sell something, that we have
    no prices" - set active: false rather than leaving a stale price live or deleting it, since
    there is no DELETE endpoint).

    force_base_occupancy (added 2026-09-11, FTS matrix import): overrides the default "widest
    occupancy bracket wins" base-price selection below with an explicit (min_occupancy,
    max_occupancy) pair. Needed because that default is a heuristic tuned for documents where
    the base modality just happens to be the wide/common one (the real Aswan-Hurghada example);
    it is not a universal rule. FTS's matrix format is the opposite shape by explicit product-
    owner confirmation: Sedan (1-3 pax, the NARROWER bracket) is always the base price, and
    Hiace (1-8 pax, the WIDER bracket) is always priced as Sedan + a supplement, regardless of
    which one happens to be wider. When set, this must exactly match one of the brackets in
    extracted_transport_data["occupancy_brackets"] (by min/max_occupancy) - every other bracket
    is then priced as bracket_price - base_price same as always, which for FTS naturally
    produces supplement = hiace_price - sedan_price with no extra logic needed. Falls back to
    the default widest-bracket heuristic (with a note) if no bracket matches, rather than
    silently building against a wrong/empty base.
    """
    departure_name = (extracted_transport_data.get("departure_name") or "").strip()
    arrival_name = (extracted_transport_data.get("arrival_name") or "").strip()

    departure_base = api_client.resolve_transport_base(departure_name) if departure_name else \
        {"code": None, "name": departure_name, "valid": False, "match_type": "empty_query"}
    arrival_base = api_client.resolve_transport_base(arrival_name) if arrival_name else \
        {"code": None, "name": arrival_name, "valid": False, "match_type": "empty_query"}

    currency = extracted_transport_data.get("currency") or pre_config.currency
    currency, _currency_inherited = _locked_on_update(
        existing_transport_snapshot, "currency", currency)
    charge_unit = (extracted_transport_data.get("charge_unit") or "per_pax").lower()
    price_per_pax = charge_unit != "per_service"

    # CANCELLATION POLICY (product owner, 2026-09-04): the document's own extracted
    # cancellation_policy_tiers/cancellation_policy_text is deliberately NOT read here anymore -
    # see _MIN_FULL_REFUND_NOTICE_DAYS's module-level comment for the full history. Transport has
    # a genuine structured field (unlike Transfer), but still reuses the shared cross-product
    # voucher-text rule (_cancellation_voucher_text) for the customer-facing copy. Passing None
    # for both always yields Momira's own flat 30-day/100%-refund house standard
    # (ContractTransportCancellationRangeVO()'s own default), never the supplier's stated terms.
    cancellation_tiers = _cancellation_ranges_from_tiers(None)
    cancellation_ranges = (
        [ContractTransportCancellationRangeVO(days=d, percentage=p) for d, p in cancellation_tiers]
        if cancellation_tiers else [ContractTransportCancellationRangeVO()]
    )
    voucher_text = _with_manual_notes(
        _with_what_to_bring(
            _cancellation_voucher_text(None, cancellation_tiers),
            extracted_transport_data),
        extracted_transport_data)
    # NOTE: the price-validity code is deliberately NOT applied here anymore (moved to just
    # before full_description is finalized below, AFTER the live-vs-fresh decision) - see the
    # "CONFIRMED PRODUCT-OWNER RULE (2026-09-08)" comment further down for why: applying it here
    # used to mean the code silently never actually changed on an update, since the whole
    # description (code included) was then locked back to the OLD live value regardless.

    # Occupancy brackets: drop/clip anything beyond the 9-pax system cap (CONFIRMED product
    # owner rule, applies "for all services"), then apply the multi-vehicle synthesis rule.
    raw_brackets = [
        b for b in (extracted_transport_data.get("occupancy_brackets") or [])
        if isinstance(b, dict) and _safe_int(b.get("min_occupancy", 1), fallback=1) <= _MAX_OCCUPANCY_PAX
    ]
    brackets = []
    for b in raw_brackets:
        b = dict(b)
        b["min_occupancy"] = _safe_int(b.get("min_occupancy", 1), fallback=1)
        b["max_occupancy"] = min(
            _safe_int(b.get("max_occupancy", b["min_occupancy"]), fallback=b["min_occupancy"]),
            _MAX_OCCUPANCY_PAX,
        )
        brackets.append(b)
    brackets_sorted = sorted(brackets, key=lambda x: x["min_occupancy"])
    brackets_sorted = _add_minimum_charge_bracket(
        brackets_sorted, price_per_pax, extracted_transport_data.get("min_billable_pax"))
    synthesized_solo_bracket = any(b.get("synthesized_minimum_charge") for b in brackets_sorted)
    brackets_sorted = _extend_transport_brackets_for_multi_vehicle_pricing(brackets_sorted, price_per_pax)

    # CONFIRMED (via real data): unlike Transfer (which always writes every tier explicitly, so
    # "which one is base" barely matters), Transport's base price only ever shows up combined
    # with a bracket's own supplement - the customer never sees it standalone - and empty
    # `prices` (no supplement at all) is reserved for whichever bracket the source's numbers
    # happen to equal exactly. Picking the WIDEST occupancy bracket as base_price (rather than
    # simply the smallest occupancy) matches this: the real Aswan-Hurghada example had a narrow
    # 1-pax outlier bracket (width 0) and a wide 2-9 pax bracket (width 7) that shared the exact
    # value later used as baseAdultPrice - selecting by width reproduces that exactly (base=90,
    # not the 1-pax bracket's 180), so the common/majority-width bracket ends up with an empty
    # prices array and only the genuine outlier(s) carry an explicit supplement. Ties (e.g. every
    # bracket the same width, as in the real Praslin-La Digue 4-bracket example) break toward the
    # smallest occupancy, deterministically - any tied choice is mathematically equivalent since
    # every bracket's final price is always base+supplement regardless of which one is "base".
    base_bracket = None
    force_base_occupancy_matched = False
    if force_base_occupancy is not None and brackets_sorted:
        for b in brackets_sorted:
            if (b["min_occupancy"], b["max_occupancy"]) == tuple(force_base_occupancy):
                base_bracket = b
                force_base_occupancy_matched = True
                break
    if base_bracket is None:
        # Default heuristic (see docstring) - also the fallback when force_base_occupancy was
        # given but didn't match any actual bracket, so this never silently builds with no base.
        base_bracket = (
            max(brackets_sorted, key=lambda b: (b["max_occupancy"] - b["min_occupancy"], -b["min_occupancy"]))
            if brackets_sorted else None
        )
    # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
    # prices from a document, we round up ... 35 and 10 cents ... would say 36") -
    # round_up_currency applied to the base bracket's document price before any per-bracket
    # delta is computed below (the delta itself must never be independently ceiling-rounded -
    # it can be negative, and ceiling a negative delta toward zero would silently INCREASE that
    # bracket's price relative to what the document states).
    base_price = round_up_currency(_safe_float(base_bracket.get("price", 0))) if base_bracket else 0.0
    # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, was builder.py:3442-3443): child_price
    # is None (not 0) when the document simply didn't state a separate child rate for this
    # bracket - the extraction layer already distinguishes that from a genuine "children are
    # free" 0, same confirmed house rule as Tickets ("not mentioning a separate child price is
    # NOT the same as children being free - it means they pay the standard rate"). Defaulting an
    # unstated base_child_price to 0.0 here published every undocumented Transport child rate as
    # free. base_infant_price is deliberately left defaulting to 0.0 - infants being free by
    # convention when unstated is the confirmed, correct behavior, unlike children.
    base_child_price = transport_base_child_price(base_bracket, base_price)
    base_infant_price = round_up_currency(_safe_float(base_bracket.get("infant_price"))) if base_bracket and base_bracket.get("infant_price") is not None else 0.0

    # House naming: "DEPARTURE - ARRIVAL" (confirmed product-owner template). The service class
    # lives in the description and in the modality codes, not in the product name, so two
    # classes on one route do not produce two products with the same name.
    generated_transport_name = transport_display_name(departure_name, arrival_name) or \
        extracted_transport_data.get("service_name") or ""
    # CONFIRMED REAL RULE (product owner): "do not change the name and the description of
    # transfer and transport" on an update/refresh - same _locked_on_update principle as
    # Transfer's own name/description lock above. A price refresh should update pricing, not
    # silently reword an already-live listing.
    transport_name, _transport_name_inherited = _locked_on_update(
        existing_transport_snapshot, "name", generated_transport_name)
    transport_name = strip_stray_html(transport_name)

    # REVERTED 2026-09-11 (real production evidence, see schemas.py's own note on
    # TransportDataSheetVO): the 2026-09-10 belief that Transport has a genuine, separately-
    # persisted voucherRemarks field was wrong - it was based only on a screenshot of Travel
    # Compositor's admin UI, never confirmed against Swagger. The product owner has since pasted
    # Travel Compositor's real Swagger for PUT /transport/{supplierId}: ContractTransportVO's
    # datasheets.<lang> is ContractTransportDataSheetVO{name, description} - no voucherRemarks
    # anywhere. Both the conditions text AND the price-validity code live in `description`
    # again, same as before 2026-09-10 (see the "just before full_description is finalized"
    # note below for where the code is re-applied).
    # The house one-sentence description, unless a human has edited it on the review screen.
    # `description_is_custom` is set there; without it, re-rendering would silently overwrite
    # an edit with the template again.
    description_text = strip_stray_html((extracted_transport_data.get("description") or "").strip())
    if not extracted_transport_data.get("description_is_custom"):
        description_text = transport_description(
            extracted_transport_data.get("service_name"), departure_name, arrival_name)

    # CONFIRMED REAL RULE (product owner): "do not change the name and the description of
    # transfer and transport" on an update/refresh - the "conditions" (house description +
    # cancellation text) stay locked whole to the EXISTING live value, cancellation text
    # included (product owner's explicit choice, given Transport has no separate cancellation-
    # terms field the way ClosedTour/Ticket/Transfer do - a genuine cancellation-policy change
    # would need a separate, deliberate path rather than riding in on every price refresh).
    #
    # CONFIRMED PRODUCT-OWNER RULE (2026-09-08): "the old Code, and only the old code, must be
    # deleted and the new Code must be added. All other informations in the Voucher remarks
    # must stay, as long as the conditions itself has not changed." REVERTED 2026-09-11: there
    # is no separate voucher-remarks field for Transport (see the docstring note above and
    # schemas.py) - the code lives inside `description`, same as before 2026-09-10. This
    # description-locking logic covers the conditions text (house description + cancellation
    # text) AND the code together, since both live in the same field.
    existing_transport_datasheet_en = ((existing_transport_snapshot or {}).get("datasheets") or {}).get("EN") or {}
    existing_full_description = existing_transport_datasheet_en.get("description") or ""
    if existing_full_description:
        full_description = strip_price_validity_code(existing_full_description)
        full_description = _append_if_new(
            full_description, format_what_to_bring_line(extracted_transport_data.get("what_to_bring")))
        full_description = _append_if_new(
            full_description, (extracted_transport_data.get("manual_notes") or "").strip())
        _description_inherited = True
    else:
        full_description = f"{description_text}\n\n{voucher_text}".strip() if description_text else voucher_text
        _description_inherited = False
    # NOTE: the price-validity code is applied HERE - just before full_description is finalized,
    # AFTER the live-vs-fresh decision above - same spot it lived in before 2026-09-10 (see the
    # module-level "CANCELLATION POLICY" comment earlier in this function for why it's NOT
    # applied any earlier: applying it before the live-vs-fresh lock used to mean the code
    # silently never actually changed on an update, since the whole description, code included,
    # was then locked back to the OLD live value regardless). with_price_validity_code strips any
    # OLD code first and appends the current one on its own line, so a re-publish REPLACES the
    # stated date instead of piling up a second "(YYYYMMDD)" alongside the old one.
    full_description = with_price_validity_code(full_description, extracted_transport_data)
    # CONFIRMED from the real live record: the EN description is HTML ("<p>...</p>"), not plain
    # text. Sent as plain text it renders as one unbroken run wherever Travel Compositor
    # expects markup. description_text/voucher_text are stripped of any STRAY markup above/
    # upstream first, so the "<" check below only ever fires on the deliberate <p> wrap this
    # code itself adds on a second pass (e.g. rebuild) - never on leftover supplier junk. The
    # existing live description (the `if existing_full_description:` branch above) is already
    # in this same wrapped form from its own prior publish, so the check correctly skips
    # re-wrapping it a second time.
    if full_description and "<" not in full_description:
        full_description = "".join(f"<p>{para.strip()}</p>"
                                   for para in full_description.split("\n\n") if para.strip())
    # REVERTED 2026-09-11 (see the docstring note above and schemas.py): Transport has no
    # separate voucherRemarks field in Travel Compositor's real API - only name and description
    # exist on ContractTransportDataSheetVO. The price-validity code was already composed onto
    # full_description above, so datasheet_en just carries name/description, same as before
    # 2026-09-10.
    datasheet_en = TransportDataSheetVO(name=transport_name, description=full_description)

    # Arrival is DERIVED from departure + duration whenever a duration is known, rather than
    # taken from whatever is sitting in arrival_time. Both used to default to 09:00, which
    # published every long-distance route as instantaneous.
    _departure_time = normalize_time_hhmmss(extracted_transport_data.get("departure_time") or "09:00:00")
    # Rounded UP to the full hour before anything is derived from it, so the published arrival
    # and the duration always agree.
    _duration = round_duration_up_to_hour(extracted_transport_data.get("duration_time"))
    extracted_transport_data["duration_time"] = _duration
    _derived_arrival, _derived_plus_days = derive_arrival_from_duration(_departure_time, _duration)
    _arrival_time = _derived_arrival or normalize_time_hhmmss(
        extracted_transport_data.get("arrival_time") or "09:00:00")
    _plus_days = (_derived_plus_days if _derived_arrival is not None
                  else _safe_int(extracted_transport_data.get("plus_days", 0), fallback=0))

    segment = TransportSegmentVO(
        departureLocationCode=departure_base.get("code") or "",
        arrivalLocationCode=arrival_base.get("code") or "",
        departureTime=_departure_time,
        arrivalTime=_arrival_time,
        plusDays=_plus_days,
        durationTime=(normalize_time_hhmmss(extracted_transport_data["duration_time"])
                      if extracted_transport_data.get("duration_time") else None),
        model=extracted_transport_data.get("vehicle_model") or None,
        numService=extracted_transport_data.get("service_number") or None,
    )

    # CONFIRMED MERGE-ON-UPDATE (product owner, same rule as Transfer's build_transfer_payload):
    # preserve the existing live record's dates/images on an update rather than overwriting them
    # with this rate sheet's own season-specific values.
    if existing_transport_snapshot:
        effective_start_date = existing_transport_snapshot.get("startDate") or extracted_transport_data.get("start_date") or ""
        effective_end_date = existing_transport_snapshot.get("endDate") or extracted_transport_data.get("end_date") or ""
    else:
        effective_start_date = start_date_or_today(extracted_transport_data.get("start_date"))
        effective_end_date = end_date_iso(extracted_transport_data.get("end_date"))
    # See _effective_images_for_update's docstring - the one field here that's an
    # exception to the preserve-on-update rule the rest of this block follows.
    effective_images = _effective_images_for_update(extracted_transport_data, existing_transport_snapshot)

    transport_payload = None
    transport_error = None
    try:
        transport_kwargs = dict(
            id=existing_transport_id,
            name=transport_name,
            segments=[segment],
            transportType=_map_transport_type(extracted_transport_data.get("transport_type_hint"), transport_name),
            datasheets={"EN": datasheet_en},
            images=effective_images,
            pricePerPax=price_per_pax,
            currency=currency,
            vehiclePrice=0.0 if price_per_pax else base_price,
            baseAdultPrice=base_price if price_per_pax else 0.0,
            baseChildrenPrice=(base_child_price if price_per_pax else 0.0),
            baseInfantPrice=(base_infant_price if price_per_pax else 0.0),
            startDate=effective_start_date,
            endDate=effective_end_date,
            releaseContract=pre_config.days_available_before_release,
            optionCodes=[],  # populated below once bracket codes are known
            allowOWPrice=True,
            allowRTPrice=False,  # RT deprioritized (product owner) - no real example has RT enabled
            companyName=extracted_transport_data.get("company_name") or "",
            cancellationRanges=cancellation_ranges,
        )
        transport = ContractTransportVO(**transport_kwargs)
        transport_payload = transport.dict()
    except ValidationError as e:
        transport_error = str(e)
    except (ValueError, TypeError) as e:
        transport_error = f"Couldn't build the transport payload - {e}"

    # --- Options: one per occupancy bracket, matched against existing options (if updating) so
    # a price refresh updates in place instead of creating duplicates - see
    # transport_matcher.match_bracket_to_existing_option's docstring for why this matches by
    # minPassengers/maxPassengers overlap rather than by code.
    option_actions = []
    options_to_deactivate = []
    matched_existing_codes = set()
    option_codes = []

    for b in brackets_sorted:
        min_occ, max_occ = b["min_occupancy"], b["max_occupancy"]
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36") - each
        # bracket's own document price is rounded up BEFORE the delta against base_price (itself
        # already rounded above) is computed. The delta is never rounded on its own: it can be
        # negative, and ceiling a negative delta toward zero would silently INCREASE that
        # bracket's effective price versus the document. With both operands whole numbers, the
        # resulting delta is naturally a whole number too.
        bracket_price = round_up_currency(_safe_float(b.get("price", 0)))
        adult_delta = round(bracket_price - base_price, 2)
        children_delta = 0.0
        if b.get("child_price") is not None:
            children_delta = round(round_up_currency(_safe_float(b.get("child_price"))) - base_child_price, 2)
        infant_delta = 0.0
        if b.get("infant_price") is not None:
            infant_delta = round(round_up_currency(_safe_float(b.get("infant_price"))) - base_infant_price, 2)

        # CONFIRMED SEMANTICS (product owner, corrected from an initial wrong guess): a bracket
        # that costs exactly the base rate gets NO price entries at all (matches the real
        # ASWHRG 2-9 pax example, prices=[]) rather than a redundant zero-supplement entry.
        prices = []
        if adult_delta != 0 or children_delta != 0 or infant_delta != 0:
            if price_per_pax:
                prices = [ContractTransportOptionPriceVO(
                    startDate=effective_start_date or extracted_transport_data.get("start_date") or "",
                    adultPriceSupplement=adult_delta,
                    childrenPriceSupplement=children_delta,
                    infantPriceSupplement=infant_delta,
                )]
            else:
                prices = [ContractTransportOptionPriceVO(
                    startDate=effective_start_date or extracted_transport_data.get("start_date") or "",
                    vehiclePriceSupplement=adult_delta,
                )]

        matched_existing = None
        if existing_options_snapshot:
            matched_existing = transport_matcher.match_bracket_to_existing_option(
                min_occ, max_occ, existing_options_snapshot
            )
        if matched_existing:
            code = matched_existing.get("code") or _generate_transport_option_code(departure_name, arrival_name, min_occ, max_occ)
            matched_existing_codes.add(matched_existing.get("code"))
            action = "update"
        else:
            code = _generate_transport_option_code(departure_name, arrival_name, min_occ, max_occ)
            action = "create"

        # CONFIRMED against a real live option (TRANSPORT-415750): the modality name names the
        # SERVICE CLASS and the pax range, not the route - "Private Transfer - 1 Pax - Door to
        # Door (no Guide)". The route is already the product's own name, so repeating it here
        # made every modality read "Luxor - Hurghada - 1 Pax" and pushed the one thing that
        # distinguishes the modalities to the end.
        bracket_label = f"{min_occ} Pax" if min_occ == max_occ else f"{min_occ} to {max_occ} Pax"
        _class = (extracted_transport_data.get("service_name") or "").strip() or "Transfer"
        _guide = "with Guide" if "guide" in _class.lower() else "no Guide"
        option_name = f"{_class} - {bracket_label} - Door to Door ({_guide})"
        # A human can override it per modality on the review screen. CONFIRMED REAL RULE
        # (product owner): "the human shall manually add this field." The generated name is a
        # starting point, not the answer - only a person knows whether this particular run
        # carries a guide, or is door-to-door, or is something the pattern has no word for.
        _override = (extracted_transport_data.get("modality_names") or {}).get(
            f"{min_occ}-{max_occ}")
        if isinstance(_override, str) and _override.strip():
            option_name = _override.strip()

        option_error = None
        option_payload = None
        try:
            option = ContractTransportOptionVO(
                code=code,
                # CONFIRMED from the real live options: one piece per passenger. Previously
                # left unset because no example had ever shown them populated.
                baggageAllowance="1",
                baggageAllowanceType="PC",
                minPassengers=min_occ,
                maxPassengers=max_occ,
                prices=prices,
                # quantity 0 = unlimited (CONFIRMED product owner). One live record had 99 on
                # one modality and 0 on another; that difference was not meaningful, so every
                # modality of a transport gets the same unlimited allocation.
                inventories=[ContractTransportOptionInventoryVO(
                    inventoryDate=LocalDateRangeVO(start=effective_start_date or extracted_transport_data.get("start_date") or ""),
                    quantity=0,
                )],
                translations={"EN": TransportDataSheetVO(name=option_name)},
            )
            option_payload = option.dict()
        except ValidationError as e:
            option_error = str(e)
        except (ValueError, TypeError) as e:
            option_error = f"Couldn't build option for bracket {min_occ}-{max_occ} - {e}"

        option_codes.append(code)
        option_actions.append({
            "action": action,
            "code": code,
            "min_occupancy": min_occ,
            "max_occupancy": max_occ,
            "option_payload": option_payload,
            "option_error": option_error,
            # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): the house-pattern name
            # BEFORE any human override is applied - see the comparison note where this is read
            # in app.py's modality-names editor. Needed because option_payload's own translated
            # name already has the override baked in when one is set, so comparing against IT
            # made a saved override look "unchanged" on the very next build and get dropped.
            "auto_generated_name": f"{_class} - {bracket_label} - Door to Door ({_guide})",
        })

    if transport_payload is not None:
        transport_payload["optionCodes"] = option_codes

    # Any existing option whose bracket is no longer covered by this rate sheet gets deactivated
    # rather than left stale or deleted (no DELETE endpoint exists) - CONFIRMED product owner
    # rule: "we cannot sell something, that we have no prices."
    for existing_opt in (existing_options_snapshot or []):
        if not isinstance(existing_opt, dict):
            continue
        if existing_opt.get("code") not in matched_existing_codes:
            deactivated = dict(existing_opt)
            deactivated["active"] = False
            options_to_deactivate.append(deactivated)

    return {
        "supplier_id": pre_config.supplier_id,
        "transport_payload": transport_payload,
        "transport_error": transport_error,
        # True only when force_base_occupancy was given AND matched a real bracket. False with
        # force_base_occupancy set (but unmatched) means the default widest-bracket heuristic was
        # used as a fallback instead - a review screen should flag that, since it means the
        # caller's assumed base bracket didn't actually exist in this data.
        "force_base_occupancy_matched": force_base_occupancy_matched,
        # CONFIRMED RULE (product owner, 2026-08-24) - see expired_validity_window().
        "expired_validity_error": expired_validity_window(
            extracted_transport_data.get("start_date"), extracted_transport_data.get("end_date")),
        "transport_name": transport_name,
        "departure_name": departure_name,
        "arrival_name": arrival_name,
        "departure_base_resolved": departure_base.get("valid", False),
        "departure_base_match_type": departure_base.get("match_type"),
        # Which name actually matched, when it wasn't the one in the document. An airport
        # resolved via its city ("RMF Airport" -> "Marsa Alam") is a substitution a human
        # should see rather than discover later on a published route.
        "departure_base_resolved_via": departure_base.get("resolved_via"),
        "departure_base_name": departure_base.get("name"),
        "arrival_base_resolved": arrival_base.get("valid", False),
        "arrival_base_match_type": arrival_base.get("match_type"),
        "arrival_base_resolved_via": arrival_base.get("resolved_via"),
        "arrival_base_name": arrival_base.get("name"),
        "existing_transport_id": existing_transport_id,
        "option_actions": option_actions,
        "options_to_deactivate": options_to_deactivate,
        "synthesized_solo_bracket": synthesized_solo_bracket,
    }


# CONFIRMED REAL PRODUCTION BUG (product owner, 2026-09-16, live "Aswan - Alexandria Train
# Ticket" duplicate): the Name became "Aswan - Alexandria Train Ticket (return)" and the
# Description was left completely unswapped ("Train ticket from Aswan to Alexandria..."),
# neither ever actually reading in the new direction. Root cause: api_client.resolve_transport_base
# returns the FORMAL Transport Base name ("Aswan Train Station", "Alexandria Train Station"), but
# real transport names/descriptions almost always use just the bare place ("Aswan", "Alexandria")
# - so the literal-substring check inside _swap_route_text/_swap_route_text_if_found (looking for
# the FULL formal name) never matched, even though the text plainly does name the route. Transfer
# doesn't have this problem (build_transfer_swap_payload's departure/arrival.name IS already
# whatever informal string the source used), so this is scoped to Transport only.
_TRANSPORT_BASE_NAME_SUFFIXES = [
    "international airport", "airport", "railway station", "train station", "bus station",
    "bus terminal", "ferry terminal", "ferry port", "station", "terminal", "harbour", "harbor",
    "port",
]


def _location_name_aliases(name: str) -> List[str]:
    """Candidate names to try when swapping a route's name/description text, longest/most
    specific first. Originally Transport-only (formal Transport Base name -> bare place name
    with a generic location-type suffix like "Train Station"/"Airport" stripped), GENERALIZED
    2026-09-16 to also cover Transfer, after the exact same class of bug showed up there too:
    CONFIRMED REAL BUG (product owner, live "One-way transfer from Cairo Airport (CAI or SPX) to
    Cairo City Hotel" duplicate) - the transfer's departure.name field was the shorter "Cairo
    Airport (CAI)", which is NOT a literal substring of the transfer's own name/description text
    ("Cairo Airport (CAI or SPX)" - the parenthetical diverges after "CAI"), so the swap fell
    through to the "(return)" fallback / left the description unswapped, exactly like the earlier
    Transport "Aswan" vs "Aswan Train Station" bug. Adds a THIRD alias tier for this: stripping a
    trailing parenthetical annotation ("Cairo Airport (CAI)" -> "Cairo Airport") in addition to
    the existing generic-suffix-word stripping. Only one of each is ever stripped, to avoid
    over-shortening a genuinely compound place name."""
    name = (name or "").strip()
    if not name:
        return []
    aliases = [name]
    low = name.lower()
    for suffix in _TRANSPORT_BASE_NAME_SUFFIXES:
        if low.endswith(" " + suffix):
            core = name[: -(len(suffix) + 1)].strip(" -,")
            if core and core not in aliases:
                aliases.append(core)
            break
    if name.endswith(")") and "(" in name:
        paren_core = name[: name.rfind("(")].strip(" -,")
        if paren_core and paren_core not in aliases:
            aliases.append(paren_core)
    return aliases


# Kept as an alias for the old, Transport-only name - nothing outside this module should need
# it, but this avoids a needless rename risk for any external reference.
_transport_location_name_aliases = _location_name_aliases


def _find_present_location_aliases(text: str, departure_aliases: List[str], arrival_aliases: List[str]):
    """Returns the first (departure_alias, arrival_alias) pair that BOTH appear literally in
    text, trying aliases longest/most-formal first so an exact full-name match always wins over
    the shortened fallback. None if no pair is found in this text at all."""
    text = text or ""
    for dep_alias in departure_aliases:
        for arr_alias in arrival_aliases:
            if dep_alias and arr_alias and dep_alias in text and arr_alias in text:
                return dep_alias, arr_alias
    return None


# Kept as an alias for the old, Transport-only name.
_find_present_transport_aliases = _find_present_location_aliases


# Pickup-point / meeting-point code prefixes that are NOT part of the place name itself.
_TRANSPORT_BASE_CODE_PREFIXES = ("meet_",)
# Bare pickup codes with no embedded location suffix (e.g. "meet" alone, without the underscore
# and city that follow in "meet_TamanNegara").  These are raw codes just like the prefixed ones
# and must never be treated as readable city names.
_TRANSPORT_BASE_CODE_BARE = frozenset({"meet"})


def _humanize_transport_base_code(code: str) -> str:
    """Best-effort READABLE place name from a raw transport-base/pickup code, used only when the
    live base lookup (api_client.resolve_transport_base) can't resolve the code.

    CONFIRMED REAL BUG (product owner, 2026-10-14, TRANSPORT-433947 came out named
    "meet_Munduk - meet_candidasa"): a transport's Itinerary segments carry pickup codes like
    "meet_candidasa"/"meet_Munduk", while the readable route lives ONLY in the datasheet
    Name/description ("One-way private transfer from Candidasa hotels to Munduk"). When
    resolve_transport_base returns nothing for such a code, the old fallback pasted the raw code
    back - so _find_present_location_aliases could not find the city inside the datasheet text and
    the name swap rebuilt the name from the raw codes, producing exactly the reported
    "meet_Munduk - meet_candidasa". The city is embedded in the code itself, so strip the "meet_"
    pickup prefix, turn underscores into spaces and Title-Case it ("meet_candidasa" -> "Candidasa")
    so it matches how the city is written in the datasheet (the alias match in
    _find_present_location_aliases is case-sensitive). This makes the Transport name swap work off
    the embedded datasheet name exactly like Transfer already does. Only ever reached on a FAILED
    lookup, so a resolvable real Transport Base name is never touched."""
    raw = (code or "").strip()
    if not raw:
        return ""
    core = raw
    low = core.lower()
    for prefix in _TRANSPORT_BASE_CODE_PREFIXES:
        if low.startswith(prefix):
            core = core[len(prefix):]
            break
    core = " ".join(core.replace("_", " ").split())
    if not core:
        # Bare prefix code with no location embedded (e.g. "meet" alone) - no readable city
        # name can be extracted; returning "" signals callers to skip this as a city name
        # rather than using the unhelpful capitalised code like "Meet".
        return ""
    return core.title()


# "... from <A> hotels to <B>" / "... from <A> to <B>" - the standard readable route wording used
# in every Transport/Transfer Name this app writes. Non-greedy so the FIRST " to " wins, and a
# trailing " hotels"/" hotel" on the from-place is dropped ("Candidasa hotels" -> "Candidasa").
# Primary pattern: "from X to Y" (standard wording this app writes).
# Fallback pattern: "One Way Transfer X to Y" / "One Way X to Y" — TC names that omit "from".
# Second fallback: TC names using an en/em dash separator, e.g. "One-way transfer Siem Reap – Battambang".
_ROUTE_NAME_RE = re.compile(r"\bfrom\s+(.+?)\s+to\s+(.+?)\s*$", re.IGNORECASE)
_GUIDE_QUALIFIER_RE = r"(?:\([^)]*(?:driver|guide|speaking)[^)]*\)\s+)?"
_ROUTE_NAME_NO_FROM_RE = re.compile(
    r"^(?:one[- ]way\s+(?:transfer\s+|transport\s+)?|transfer\s+|transport\s+)" + _GUIDE_QUALIFIER_RE + r"(.+?)\s+to\s+(.+?)\s*$", re.IGNORECASE)
# Separator between the two cities: a plain hyphen "-" is accepted when it has whitespace on
# AT LEAST ONE side ("City - Lumut", "Negara- Cameron", "Negara -Cameron"), so the hyphen
# inside "One-way" (no whitespace on either side) can never be mistaken for the route
# separator; an en-dash "–"/em-dash "—" keeps the original optional-whitespace behaviour.
# CONFIRMED REAL BUG (product owner, 2026-10-24, Malaysia bulk duplicate): most supplier names
# use a plain hyphen ("Kuala Lumpur City - Lumut"), only some an en-dash, and some omit the
# space on one side ("Taman Negara- Cameron Highlands"), so the en-dash-only (and then the
# space-both-sides-only) pattern silently failed on the rest and the scan fell back to the
# opaque "meet_LUMUT-6 → meet_KualaLumpur" itinerary codes instead of the real city names.
_ROUTE_NAME_DASH_RE = re.compile(
    r"^(?:one[- ]way\s+(?:transfer\s+|transport\s+)?|transfer\s+|transport\s+)?" + _GUIDE_QUALIFIER_RE + r"(?:from\s+)?(.+?)(?:\s+-\s*|\s*-\s+|\s*[–—]\s*)(.+?)\s*$",
    re.IGNORECASE)
_TRAILING_HOTELS_RE = re.compile(r"\s+hotels?$", re.IGNORECASE)
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")  # strip trailing "(Hotel to Hotel)", "(Hotel)" etc.


def _parse_route_cities_from_name(name: str):
    """Pull the two readable city names out of a transport's own Name, e.g.
    "One-way private transfer from Candidasa hotels to Kubu" -> ("Candidasa", "Kubu").

    CONFIRMED REAL BUG (product owner, 2026-10-14, missing-transports scan): a transport's
    Itinerary pickup codes are NOT a reliable source of the city name - some are the city
    ("meet_candidasa") but others are opaque master-data codes ("meet_VAI-10" IS Kubu,
    "meet_NBI-002" IS North Bali), and the SAME place can carry different codes on different
    transports. The one place the readable route always lives is the Name/datasheet-name itself.
    This extracts both cities from that wording so the name swap AND the scan's "missing: X -> Y"
    label can show real city names instead of raw codes, for both the city-embedded and the
    opaque-code transports. Returns (None, None) when the name doesn't follow the standard
    "from ... to ..." wording (e.g. a hand-written custom name), so callers fall back to the
    per-code resolution/humanisation."""
    if not name:
        return None, None
    # Strip stray emphasis markers / surrounding punctuation ("**One-way transfer Malacca -
    # Mersing **") before matching, so the leading "**" can't stop the "One-way transfer" prefix
    # from matching and leave the whole prefix stuck inside the first city. The two cities come
    # out clean ("Malacca", "Mersing"); the caller still swaps them in the ORIGINAL text, so the
    # surrounding "**" stay exactly where they were.
    s = str(name).strip().strip("*").strip()
    # Strip trailing parenthetical suffixes like "(Hotel to Hotel)" or "(Hotel)" BEFORE running
    # regexes — otherwise the " to " inside the parens is mistaken for the route separator and
    # the city name ends up as "As Sifah (Hotel" with "Hotel)" as the destination.
    s_clean = _TRAILING_PAREN_RE.sub("", s).strip()
    m = _ROUTE_NAME_RE.search(s_clean)
    if not m:
        m = _ROUTE_NAME_NO_FROM_RE.match(s_clean)
    if not m:
        m = _ROUTE_NAME_DASH_RE.match(s_clean)
    if not m:
        return None, None
    frm = _TRAILING_HOTELS_RE.sub("", m.group(1).strip()).strip().strip("*").strip()
    to = _TRAILING_HOTELS_RE.sub("", m.group(2).strip()).strip().strip("*").strip()
    return (frm or None), (to or None)


def build_transport_swap_payload(existing_transport_payload: Dict[str, Any], api_client: TravelCompositorAPI):
    """Transport counterpart to build_transfer_swap_payload - given a full existing
    ContractTransportVO payload (exactly what GET /transport/{supplierId}/{transportId} returns),
    builds a payload for the OPPOSITE direction of the SAME route: same vehicle/price/cancellation/
    images, only the route (segments) and name/description swapped to read in the new direction.
    Always a CREATE (the 'id' field is dropped) - this never updates the original.

    CONFIRMED PRODUCT-OWNER REQUEST (2026-09-16): "can we do the same for Transport. Changing the
    Destination of the original Transport ID, adopting the Name and adopting the Description."
    Same underlying need as the Transfer version (2026-09-16 duplicate-and-swap feature) -
    Transport has had NO create path in this app since 2026-08-12's redesign either.

    KEY DIFFERENCE FROM TRANSFER: Transfer's departure/arrival are full location OBJECTS with a
    human-readable 'name' right there in the payload. Transport's route lives only as raw
    LOCATION CODES on each segment (schemas.py's TransportSegmentVO docstring: "segments do NOT
    map one-to-one to each physical leg... a real COMBINED route was still represented as a
    SINGLE segment"), so there is no name to read off the payload directly - this function calls
    api_client.resolve_transport_base() on the overall old departure/arrival codes (best-effort;
    falls back to the bare code as its own "name" if the lookup fails, which still lets an exact
    code literally embedded in the name/description text get swapped, and simply doesn't swap
    prose that never named the location at all - never worse than doing nothing) to get back
    real place names, purely so the SAME _swap_route_text/_swap_route_text_if_found logic used
    for Transfer's name/description can be reused unchanged here.

    SEGMENTS: reverses the segment list order and swaps each segment's departureLocationCode/
    arrivalLocationCode. For the common single-segment case (confirmed the overwhelming norm per
    the docstring above) this is just one clean swap. A genuine multi-segment record would also
    have its times/legs reversed in ORDER, which is directionally correct, but the individual
    segments' own departureTime/arrivalTime/durationTime are left exactly as copied (mirrors
    Transfer's approach of keeping the safe default and letting the human's own re-resolve/edit
    step in the review screen fix anything that's route-specific rather than guessing at new
    timings here).

    Returns (payload, swap_report, route_info):
      swap_report: {"name": bool, "datasheet_name": bool, "description": bool or None} - same
        meaning as build_transfer_swap_payload's own swap_report (see its docstring).
      route_info: {"old_departure_name", "old_arrival_name", "new_departure_name",
        "new_arrival_name"} - resolved display names for the review screen's departure/arrival
        fields, since (unlike Transfer) there's nothing to read straight off the swapped payload."""
    payload = copy.deepcopy(existing_transport_payload or {})
    payload.pop("id", None)
    payload["active"] = True
    # CONFIRMED REAL PRODUCTION ERROR (product owner, 2026-09-16, a live "Aswan - Alexandria
    # Train Ticket" duplicate publish): "createTransport.transport.airlineCode: must not be
    # null" - a real GET /transport/{supplierId}/{transportId} response can genuinely omit
    # airlineCode entirely (schemas.py's ContractTransportVO docstring already flagged this as
    # confirmed-absent-from-every-real-GET-example), so deepcopy-ing the source straight through
    # carries that missing/null value into the CREATE payload. Unlike ContractTransportVO's own
    # pydantic default (which only ever applies when this app BUILDS a transport field-by-field
    # via build_transport_payloads), this function works on a raw dict copied from a live GET
    # response, so nothing defaults it automatically - Travel Compositor tolerates it missing on
    # GET but rejects it as null specifically on CREATE. Same "" default schemas.py already uses.
    if not payload.get("airlineCode"):
        payload["airlineCode"] = ""

    # SECOND SUSPECT for the "java.lang.IllegalArgumentException: An instance of a null PK has
    # been incorrectly provided for this find operation" error the product owner kept hitting
    # even AFTER the optionCodes fix below (confirmed still failing on a genuinely redeployed
    # build, 2026-09-16 - diagnosed live by screen-sharing his browser: the actual submitted
    # payload had a correct, matching optionCodes, so that wasn't it this time). The one field
    # missing ENTIRELY from that real payload - not merely empty, not present as null, just
    # absent as a key - was companyName. The admin UI's own "Basic" tab has a "Transport Company"
    # DROPDOWN for this exact field (confirmed via the same screen-share), strongly suggesting
    # it is a genuine entity reference on Travel Compositor's side rather than a plain string -
    # exactly the shape that produces a "null PK" error when completely absent, as opposed to
    # airlineCode's different, explicit "must not be null" message when merely empty. The
    # working, non-duplicate build_transport_payloads path always sends companyName explicitly
    # (defaulting to "" - see ContractTransportVO's own docstring) and has never hit this error,
    # so matching that here (an explicit "" key, not a missing one) is the fix, same pattern as
    # airlineCode just above.
    if "companyName" not in payload or payload.get("companyName") is None:
        payload["companyName"] = ""

    # CONFIRMED REAL BUG (product owner, 2026-11-07): TC rejects CREATE with
    # "Range Age not valid: minChildAge must be from 2 years and max age must be
    # greater than min age" when the source transport has missing/invalid child age
    # fields. A live GET can return 0/0 or omit these entirely; deepcopy carries
    # that through unchanged. Fix: enforce TC's own floor (minChildAge >= 2,
    # maxChildAge > minChildAge, minInfantAge >= 0, maxInfantAge >= minInfantAge).
    min_child = payload.get("minChildAge")
    max_child = payload.get("maxChildAge")
    min_infant = payload.get("minInfantAge")
    max_infant = payload.get("maxInfantAge")
    if not isinstance(min_child, int) or min_child < 2:
        payload["minChildAge"] = 2
    if not isinstance(max_child, int) or max_child <= payload.get("minChildAge", 2):
        payload["maxChildAge"] = 11
    if not isinstance(min_infant, int) or min_infant < 0:
        payload["minInfantAge"] = 0
    if not isinstance(max_infant, int) or max_infant < payload.get("minInfantAge", 0):
        payload["maxInfantAge"] = 2

    segments = payload.get("segments") or []
    old_departure_code = (segments[0].get("departureLocationCode") if segments else "") or ""
    old_arrival_code = (segments[-1].get("arrivalLocationCode") if segments else "") or ""

    new_segments = []
    for seg in reversed(segments):
        seg = dict(seg)
        seg["departureLocationCode"], seg["arrivalLocationCode"] = (
            seg.get("arrivalLocationCode"), seg.get("departureLocationCode"))
        new_segments.append(seg)
    payload["segments"] = new_segments

    def _resolve_name(code: str):
        """Returns (name, resolved_cleanly). resolved_cleanly is True only when the code mapped to
        a real master-data base WITH a usable human-readable name; False when the code is opaque,
        unresolved, or TC returned the raw code itself as the name (no actual human name stored)."""
        if not code:
            return "", False
        try:
            result = api_client.resolve_transport_base(code)
        except Exception:
            result = None
        if isinstance(result, dict) and result.get("valid") and result.get("name"):
            resolved_name = result["name"]
            # CONFIRMED ROOT CAUSE (product owner, 2026-10-24, TRANSPORT-437829 Kuala Lumpur →
            # Lumut bulk duplicate): api_client.resolve_transport_base falls back to data["code"]
            # when TC's /transportbases/{code} returns a 200 with no human-readable name set
            # (data.get("name", data["code"])). The builder then receives valid=True with
            # name="meet_LUMUT-6" (the raw code), treats it as cleanly resolved, skips the
            # reconciliation override, and uses the raw code as the city name — which propagates
            # all the way through to "meet_LUMUT-6 - meet_KualaLumpur" in TC admin.
            # Fix: if TC's "resolved" name is itself a raw pickup-point code (starts with "meet_"
            # etc.), it is not a useful human-readable resolution — fall through to humanise/
            # extract from the transport's own name text exactly as for a failed lookup.
            low_name = resolved_name.lower()
            if not any(low_name.startswith(p) for p in _TRANSPORT_BASE_CODE_PREFIXES):
                return resolved_name, True
        # Lookup failed or TC returned no useful human name: derive a readable city name from the
        # code itself ("meet_candidasa" -> "Candidasa") so the name/datasheet swap below can
        # still find & swap it in the datasheet text, instead of pasting the raw code.
        return _humanize_transport_base_code(code), False

    old_departure_name, _dep_resolved_cleanly = _resolve_name(old_departure_code)
    old_arrival_name, _arr_resolved_cleanly = _resolve_name(old_arrival_code)
    # Reconcile the two possible sources of each city name:
    #  - the itinerary CODE resolved to a real master-data base (authoritative for the city's
    #    identity when it resolves cleanly), and
    #  - the two cities parsed out of the transport's own Name.
    # Some codes are opaque master-data codes ("meet_VAI-10" IS Kubu, not "meet_kubu") that don't
    # resolve at all - there the Name is the only readable source, so we take the parsed city.
    # But when the code DID resolve cleanly, that resolved base name wins, because the Name parse
    # can over-capture a trailing descriptor ("Aswan - Alexandria Train Ticket" must not treat
    # "Alexandria Train Ticket" as the city when the code cleanly resolves to "Alexandria Train
    # Station"). CONFIRMED REAL BUG (product owner, 2026-10-24, Malaysia bulk duplicate): the
    # plain-hyphen names now parse (see _ROUTE_NAME_DASH_RE), but the parsed second city would
    # swallow trailing words unless the clean code resolution is preferred where available.
    # CONFIRMED REAL BUG (product owner, 2026-10-25, Malaysia bulk duplicate): TC stores the
    # datasheets.EN.name as the raw segment code string "meet_TamanNegara - meet_KualaLumpur" even
    # when the top-level name is properly human-readable ("One-way transfer Kuala Lumpur City -
    # Taman Negara ...").  Preferring datasheets.EN.name first means _parse_route_cities_from_name
    # The top-level `name` field is always the human-readable source set by operators.
    # `datasheets.EN.name` is auto-generated by TC from segment codes (e.g. "meet_TamanNegara -
    # meet_KualaLumpur") and must never be used as a city-name parsing source — using it caused
    # city extraction to pull out raw codes and mangle the swap.
    # Rule: parse city names ONLY from the top-level `name` field.
    _name_for_cities = payload.get("name") or ""
    _parsed_from, _parsed_to = _parse_route_cities_from_name(_name_for_cities)
    # CONFIRMED REAL BUG (product owner, 2026-10-24, "Momira Travel Standard Supplier" Malaysia
    # bulk duplicate): transport names like "meet_KualaLumpur - meet_MKZ2" are composed of raw
    # pickup codes, not human-readable city names. _parse_route_cities_from_name extracts those raw
    # codes as "city names". When the code also didn't resolve cleanly (e.g. "meet_MKZ2"), we were
    # overriding old_arrival_name with the raw code "meet_MKZ2", and then _swap_route_text found
    # "meet_MKZ2" literally in the name text and swapped it positionally, producing the reversed-
    # code name "meet_MKZ2 - meet_KualaLumpur" rather than a human-readable result.
    # Fix: only use the parsed value when it isn't itself a raw transport code (i.e. doesn't start
    # with one of the known pickup-point code prefixes like "meet_"). When the parsed value IS a
    # raw code, the humanised fallback from _resolve_name (e.g. "Mkz2") is not found in the text
    # either, so _swap_with_aliases falls through to its rebuild branch which correctly uses the
    # TC-resolved formal names ("Kuala Lumpur City Center") rather than the opaque codes.
    def _is_raw_transport_code(s: str) -> bool:
        low = (s or "").lower().strip()
        # Also catch bare prefix codes like "meet" (without an underscore+location suffix).
        # "meet" appears as the arrival code in names like "meet_TamanNegara - meet" and must
        # not be treated as a readable city name any more than "meet_TamanNegara" would be.
        if low in _TRANSPORT_BASE_CODE_BARE:
            return True
        return any(low.startswith(p) for p in _TRANSPORT_BASE_CODE_PREFIXES)
    if _parsed_from and not _dep_resolved_cleanly and not _is_raw_transport_code(_parsed_from):
        old_departure_name = _parsed_from
    if _parsed_to and not _arr_resolved_cleanly and not _is_raw_transport_code(_parsed_to):
        old_arrival_name = _parsed_to
    departure_aliases = _transport_location_name_aliases(old_departure_name)
    arrival_aliases = _transport_location_name_aliases(old_arrival_name)

    def _swap_with_aliases(text: str):
        """Tries the full formal name pair first, then the shortened alias pair. CONFIRMED
        PRODUCT-OWNER FEEDBACK (2026-09-22): "dont add return to the Name of the Transport when
        duplicate them" - unlike Transfer, an unmatched Transport name/datasheet name never gets
        _swap_route_text's own "(return)" suffix appended (suffix_on_fallback=False) - see
        _transport_location_name_aliases' docstring for why a shortened alias is often what's
        needed in the first place.

        CONFIRMED PRODUCT-OWNER FOLLOW-UP (same day): "never write '(return)' just better rewrite
        the correct name: Always FORM - TO, accodingly to the Itinarary." When neither the formal
        name nor a shortened alias is found anywhere in the text - i.e. the swap genuinely
        couldn't do anything, suffix_on_fallback=False would otherwise just leave the OLD
        (wrong-direction) wording in place - the name is rebuilt from scratch as
        "<new departure> - <new arrival>" (the resolved itinerary's own new direction; matches
        the "X - Y" naming convention Transport names already use elsewhere in this app), rather
        than either leaving stale text or appending a suffix."""
        pair = _find_present_transport_aliases(text, departure_aliases, arrival_aliases)
        dep, arr = pair if pair else (old_departure_name, old_arrival_name)
        swapped = _swap_route_text(text, dep, arr, suffix_on_fallback=False)
        if swapped == text and text:
            # Route wording wasn't found anywhere in the text - rebuild it outright instead of
            # leaving the old direction's wording sitting there unchanged.
            # Guard: if either resolved name is empty (bare pickup code with no embedded city,
            # e.g. "meet" → ""), only use the non-empty side rather than producing " - City".
            new_dep = old_arrival_name or ""
            new_arr = old_departure_name or ""
            rebuilt = f"{new_dep} - {new_arr}".strip(" -")
            # If the rebuild would itself be empty or suspiciously short, keep original text so
            # TC admin at least shows the opaque code rather than a blank/dash-only name.
            return rebuilt if rebuilt else text
        return swapped

    def _swap_with_aliases_if_found(text: str):
        pair = _find_present_transport_aliases(text, departure_aliases, arrival_aliases)
        if not pair:
            return text, False
        return _swap_route_text_if_found(text, pair[0], pair[1])

    swap_report = {"name": None, "datasheet_name": None, "description": None}

    # The source name is human-readable (e.g. "One-way transfer Taman Negara- Cameron Highlands").
    # Swap the two city names inside that string so the prefix and format are preserved exactly.
    # Use the cities parsed from the text itself — not API-resolved names that may differ in
    # spelling — so the swap is guaranteed to find both words and produce the correct result
    # (e.g. "One-way transfer Cameron Highlands- Taman Negara").
    source_name = existing_transport_payload.get("name") or ""
    if (source_name and _parsed_from and _parsed_to
            and not _is_raw_transport_code(_parsed_from)
            and not _is_raw_transport_code(_parsed_to)):
        new_name = _swap_route_text(source_name, _parsed_from, _parsed_to, suffix_on_fallback=False)
    else:
        # Parsing failed or name contains raw codes — fall back to building from resolved names.
        new_name = f"{old_arrival_name} - {old_departure_name}".strip(" -") if (old_arrival_name or old_departure_name) else ""
    if new_name:
        payload["name"] = new_name
        swap_report["name"] = True

    datasheets = dict(payload.get("datasheets") or {})
    en = dict(datasheets.get("EN") or {})
    if new_name:
        en["name"] = new_name
        swap_report["datasheet_name"] = True
    if en.get("description"):
        en["description"], swapped = _swap_with_aliases_if_found(en["description"])
        swap_report["description"] = swapped
    datasheets["EN"] = en
    payload["datasheets"] = datasheets

    route_info = {
        "old_departure_name": old_departure_name, "old_arrival_name": old_arrival_name,
        "new_departure_name": old_arrival_name, "new_arrival_name": old_departure_name,
    }
    return payload, swap_report, route_info


def build_transport_option_swap_payload(existing_option_payload: Dict[str, Any],
                                         new_departure_name: str, new_arrival_name: str) -> Dict[str, Any]:
    """Duplicates ONE existing ContractTransportOptionVO (an occupancy/passenger-bracket
    sub-resource - see schemas.py's own docstring for why Transport's per-occupancy pricing is
    modelled as separate Option records, unlike Transfer's single pricesByOccupancy array) for the
    swapped-direction transport build_transport_swap_payload just built. Every price/inventory
    figure is copied exactly - only the option's own 'code' is regenerated (real codes embed an
    abbreviated route, e.g. "ASWHRG" - see _generate_transport_option_code - so the OLD code would
    read backwards on the new, swapped-direction transport; codes are never used to match/update
    existing options on their own anyway - see transport_matcher.match_bracket_to_existing_option
    - so regenerating one here is purely cosmetic, never a correctness risk) and, best-effort, its
    own translations.EN.name (real option translations "only ever populate name, never
    description" per TransportDataSheetVO's docstring, so description is never touched here).

    CONFIRMED REAL BUG (product owner, 2026-09-16, live "AC First Class Seat" bracket): this used
    to always rewrite the name via _swap_route_text, which - same as the parent's name/datasheet
    name - falls back to appending "(return)" when the route isn't literally in the text. That
    fallback makes sense for a TRANSPORT's own name (which genuinely does describe a route), but
    an option's name describes a SERVICE CLASS and pax range, not a direction - real option names
    generated by this app deliberately never mention the route at all (see
    build_transport_payloads' own option_name assembly: "The route is already the product's own
    name, so repeating it here made every modality read 'Luxor - Hurghada - 1 Pax'"), so almost
    every real option name hits that fallback and gets a nonsensical "AC First Class Seat
    (return)". Uses _swap_route_text_if_found instead: only touches the name when it genuinely
    does spell out the route, leaves it exactly as-is otherwise (the overwhelmingly common case)."""
    option = copy.deepcopy(existing_option_payload or {})
    min_occ = _safe_int(option.get("minPassengers", 1), fallback=1)
    max_occ = _safe_int(option.get("maxPassengers", min_occ), fallback=min_occ)
    # Keep the original modality code (e.g. "VAN", "CAR") — it describes the
    # vehicle/service class, not the route, so regenerating it from the new
    # departure/arrival names would produce a meaningless route abbreviation.
    if not option.get("code"):
        option["code"] = _generate_transport_option_code(new_departure_name, new_arrival_name, min_occ, max_occ)
    option["active"] = True

    translations = dict(option.get("translations") or {})
    en = dict(translations.get("EN") or {})
    if en.get("name"):
        # Reversing the SAME departure/arrival names the parent swap used, so a translation name
        # that happens to spell out the route reads correctly too - never the new/new pair, which
        # would be a no-op swap.
        en["name"], _swapped = _swap_route_text_if_found(en["name"], new_arrival_name, new_departure_name)
        translations["EN"] = en
        option["translations"] = translations

    return option


# ==========================================
# HOTEL BUILDER
# Confirmed against the real Contract Hotel Swagger + 2 real GET pulls for a
# live hotel (CAI-H1, Four Seasons Hotel Cairo at Nile Plaza, supplier
# 48940). See schemas.py's HOTEL SCHEMAS section for the full field-by-field
# confirmation notes and every flagged assumption.
#
# TWO-PHASE BUILD, unlike every other product type built so far - a real
# sequencing constraint, not a design choice: a NEW room's providerCode is
# system-generated (AUTO_...) and only comes back in the hotel create/update
# RESPONSE, so rate payloads (which reference rooms by providerCode in
# seasonRoomPrices) cannot be built until AFTER the hotel contract call has
# actually been submitted and its response inspected. Mirrors the same
# create-parent-then-create-children sequencing already used for Transport
# (transport id -> option payloads), just one level further removed:
#   Phase 1: build_hotel_contract_payload()  -> submit via
#            api_client.create_hotel()/update_hotel() -> inspect the
#            response's rooms[] to resolve {room_name: providerCode}
#   Phase 2: build_hotel_offer_payloads() / build_hotel_supplement_payloads()
#            (submit each via create_hotel_offer()/create_hotel_supplement())
#            then build_hotel_rate_payloads() (needs the offer/supplement
#            provider codes just created, plus the Phase-1 room codes) ->
#            submit via create_hotel_rates()/update_hotel_rates().
# ==========================================

_MEAL_PLAN_TYPES = ["ROOM_ONLY", "BED_AND_BREAKFAST", "HALF_BOARD", "FULL_BOARD", "ALL_INCLUSIVE"]

_MEAL_PLAN_KEYWORDS = {
    "ROOM_ONLY": ["room only", "no meals", "self catering", "self-catering", "european plan", " ep "],
    "BED_AND_BREAKFAST": ["breakfast", "bed and breakfast", "b&b", "bb", "continental breakfast"],
    "HALF_BOARD": ["half board", "half-board", "modified american", "dinner, bed and breakfast", "dbb", " hb", "hb "],
    "FULL_BOARD": ["full board", "full-board", "american plan", "three meals", " fb", "fb "],
    "ALL_INCLUSIVE": ["all inclusive", "all-inclusive", " ai", "ai "],
}


def _map_meal_plan_type(hint):
    """Maps free-text meal-plan wording (e.g. 'Half Board', 'Breakfast included') onto the
    confirmed 5-value MealPlanType enum. Defaults to ROOM_ONLY when nothing matches, since that's
    the confirmed baseline every hotel starts from (product owner: 'if no other stated, the Room
    only is always taken as 0 money')."""
    text = f" {(hint or '').strip().lower()} "
    if text.strip().upper() in _MEAL_PLAN_TYPES:
        return text.strip().upper()
    for plan_type, keywords in _MEAL_PLAN_KEYWORDS.items():
        if any(kw in text for kw in keywords):
            return plan_type
    return "ROOM_ONLY"


_APPLY_TYPE_VALUES = ["LODGING", "MEAL", "LODGING_AND_MEAL", "PER_NIGHT", "PER_NIGHT_PERSON", "PER_STAY", "PER_STAY_PERSON"]


def _map_apply_type(hint, default="LODGING"):
    """Validates/normalizes an Offer/Supplement 'apply' value against the confirmed 7-value enum
    (mixing what-it-applies-to and how-it's-calculated into one flat field - see
    ContractHotelOffersVO's docstring).

    OFFERS default to LODGING (the most common case - a straightforward room-rate discount).
    SUPPLEMENTS pass default=None instead: CONFIRMED PRODUCT-OWNER RULE - the basis of a hotel
    supplement is never guessed. "Per person" alone could mean once per person for the stay or
    once per person per night, and those differ by a factor of the whole stay length; a wrong
    guess overcharges the client on every booking. Unrecognised input returns None so the caller
    can stop and ask a human rather than publishing a plausible-looking number."""
    text = (hint or "").strip().upper().replace(" ", "_").replace("-", "_")
    return text if text in _APPLY_TYPE_VALUES else default


def _map_offer_type(hint):
    """Validates/normalizes against the confirmed 3-value OfferType enum, defaulting to PERCENT."""
    text = (hint or "").strip().upper().replace(" ", "_")
    return text if text in ("PERCENT", "ABSOLUTE", "STAY_TO_PAY") else "PERCENT"


def _map_supplement_type(hint):
    """Validates/normalizes against the confirmed 2-value SupplementType enum (no STAY_TO_PAY -
    that's offer-only), defaulting to ABSOLUTE."""
    text = (hint or "").strip().upper().replace(" ", "_")
    return text if text in ("PERCENT", "ABSOLUTE") else "ABSOLUTE"


def _map_price_type(hint):
    """Validates/normalizes a season's pricing model against the confirmed 2-value enum,
    defaulting to DISTRIBUTION - the model used in every real example seen (product owner
    confirmed the perfectly-arithmetic real example was demo data, but DISTRIBUTION itself, i.e.
    one flat amount per adult+children combo, is the real, live pricing model)."""
    text = (hint or "").strip().upper()
    return text if text in ("PAX", "DISTRIBUTION") else "DISTRIBUTION"


def _translation_list(text, language="EN", max_length=None):
    """Wraps a single text string into Hotel's [TranslationVO] shape ({language, description}
    pairs) - used for descriptions/voucherRemarks/offer&supplement names. Returns [] for blank
    text so an empty field isn't sent as a meaningless single empty-string entry.

    Routed through strip_stray_html here (rather than at each of the many call sites) so every
    Hotel plain-text field that flows through this one shared helper - descriptions,
    voucherRemarks, offer/supplement names - gets the same 2026-08-25 no-raw-HTML guarantee the
    other four products have, in one place. voucherRemarks text arriving here has usually
    already been through strip_stray_html once (via _with_manual_notes) - a second pass on
    already-clean text is a no-op.

    max_length: CONFIRMED REAL BUG (2026-09-16, real hotel publish, three Early Bird offers all
    rejected the same way): "HotelContractOffers18N.name:Size must be between 0 and 100" - the
    AI extractor is deliberately prompted to write offer/supplement names that spell out the
    combinability rule in parentheses (e.g. "Early Bird Discount 20% (book by 31 Jul 2026, not
    combinable with Gala Dinners/Meal Supplements/Club Packages)"), which is exactly the kind of
    name that runs past 100 characters and gets the whole publish rejected. Only
    build_hotel_offer_payloads/build_hotel_supplement_payloads pass this - descriptions and
    voucherRemarks have no such limit and stay uncapped."""
    clean = strip_stray_html((text or "").strip())
    if not clean:
        return []
    if max_length and len(clean) > max_length:
        # Trim on a word boundary where possible so the cut doesn't land mid-word, then use an
        # ellipsis to show the name was shortened rather than silently truncated.
        cut = clean[:max_length - 1].rsplit(" ", 1)[0] or clean[:max_length - 1]
        clean = cut.rstrip(" ,.;:-") + "…"
    return [TranslationVO(language=language, description=clean)]


def _translation_list_or_existing(new_text, existing_translations):
    """Prefers a fresh document's own text; falls back to preserving whatever existing
    descriptions/voucherRemarks were already on the live record, rather than blanking them out
    just because the new document doesn't happen to restate them (same merge-on-update
    philosophy as Transfer/Transport preserving startDate/endDate/images)."""
    fresh = _translation_list(new_text)
    if fresh:
        return fresh
    return [TranslationVO(**t) for t in (existing_translations or []) if isinstance(t, dict)]


def _clip_distributions_to_pax_cap(distributions, max_cap=_MAX_OCCUPANCY_PAX):
    """CONFIRMED REAL RULE (product owner, applies 'for all services'): drops any distribution
    whose total occupancy (adults+children) exceeds the 9-pax system cap - Travel Compositor
    genuinely can't sell it. `distributions` is a list of {"adults": int, "children": int}."""
    kept = []
    for d in distributions or []:
        if not isinstance(d, dict):
            continue
        adults = _safe_int(d.get("adults", 0))
        children = _safe_int(d.get("children", 0))
        if adults < 1 or adults + children > max_cap:
            continue
        kept.append({"adults": adults, "children": children})
    return kept


def _clip_distributions_to_pax_cap_priced(distribution_prices, max_cap=_MAX_OCCUPANCY_PAX):
    """Same 9-pax cap rule as _clip_distributions_to_pax_cap, but for PRICED distribution entries
    (adults/children/amount) used in seasonRoomPrices.distributionPrices."""
    kept = []
    for p in distribution_prices or []:
        if not isinstance(p, dict):
            continue
        adults = _safe_int(p.get("adults", 0))
        children = _safe_int(p.get("children", 0))
        if adults < 1 or adults + children > max_cap:
            continue
        kept.append(p)
    return kept


def _ensure_room_only_meal_plan(meal_plans_data):
    """CONFIRMED REAL RULE (product owner): 'the Room only is always taken as 0 money' - ensures
    a ROOM_ONLY entry is always present at 0 cost, even if the source document never explicitly
    mentions a room-only/no-meals option (most documents only describe the paid add-on plans)."""
    result = list(meal_plans_data or [])
    has_room_only = any(_map_meal_plan_type((mp or {}).get("meal_plan_hint")) == "ROOM_ONLY" for mp in result)
    if not has_room_only:
        result.insert(0, {"meal_plan_hint": "ROOM_ONLY", "base_price": 0.0, "adult_prices": [], "child_prices": []})
    return result


def _ensure_breakfast_included_meal_plan(meal_plans_data, breakfast_included_in_rate):
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-16): 'If meal type with Breakfast is already
    included, the app still must add the B&B as 0 Euro to the Meal plans.' Confirmed trigger:
    the document states the ROOM RATE ITSELF already includes breakfast (not a separately
    priced add-on) - e.g. 'Rate includes breakfast', 'B&B rate', a room-only vs. B&B rate never
    being distinguished because breakfast is simply always there.

    Same shape as _ensure_room_only_meal_plan, and for the same reason: the AI extractor's own
    prompt already asks for a 0-cost BED_AND_BREAKFAST entry in this situation (see the MEAL
    PLANS section of ai_extractor.py's hotel prompt), but that is a best-effort instruction to a
    model, not a guarantee - a document phrasing this in an unusual way, or extraction simply
    missing it, would silently leave B&B unbookable at no charge even though the contract says
    it's already covered. `breakfast_included_in_rate` is the deterministic top-level flag
    (extracted.get("breakfast_included_in_rate")) that makes this an enforced rule rather than a
    hope: when true and no BED_AND_BREAKFAST entry is already present, one is added at 0 cost -
    mirroring ROOM_ONLY's own always-0 guarantee. Does nothing when the flag is false/absent, or
    when a Breakfast/B&B entry is already there (its own price - including a genuinely paid
    upgrade rate - is left exactly as extracted, never overwritten to 0)."""
    if not breakfast_included_in_rate:
        return meal_plans_data
    result = list(meal_plans_data or [])
    has_b_and_b = any(_map_meal_plan_type((mp or {}).get("meal_plan_hint")) == "BED_AND_BREAKFAST" for mp in result)
    if not has_b_and_b:
        result.append({"meal_plan_hint": "BED_AND_BREAKFAST", "base_price": 0.0, "adult_prices": [], "child_prices": []})
    return result


def _build_meal_plan_payload(mp_data):
    plan_type = _map_meal_plan_type((mp_data or {}).get("meal_plan_hint"))
    if plan_type == "ROOM_ONLY":
        # CONFIRMED REAL RULE: always 0-cost, regardless of anything else extracted for it.
        return ContractMealPlanVO(mealPlan="ROOM_ONLY", basePrice=0.0, adultPrices=[], childPrices=[])
    # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
    # prices from a document, we round up ... 35 and 10 cents ... would say 36") -
    # round_up_currency applied as a code-enforced safety net on these document meal-plan
    # prices (the carried-forward existing_mp branch elsewhere in this file is left unchanged -
    # that's already-live Travel Compositor data, not a fresh document extraction).
    return ContractMealPlanVO(
        mealPlan=plan_type,
        basePrice=round_up_currency(_safe_float((mp_data or {}).get("base_price", 0))),
        adultPrices=[round_up_currency(_safe_float(p)) for p in (mp_data or {}).get("adult_prices") or []],
        childPrices=[round_up_currency(_safe_float(p)) for p in (mp_data or {}).get("child_prices") or []],
    )


def _room_pax_cap(room_data):
    """The effective distributions cap for one room: the ordinary 9-pax system cap
    (_MAX_OCCUPANCY_PAX), tightened to this room's OWN stated max_occupancy when the source
    document explicitly gives one and it's smaller. CONFIRMED HOUSE RULE (product owner,
    2026-09-18, verbatim: "if Occupancy is max 2, there can never be triple or quadruple
    prices") - the same "a room can't sell more people than it can physically hold" rule already
    enforced on ClosedTour price_list (see normalize_price_list's max_occupancy parameter),
    applied here to Hotel room distributions. A room's own distributions are already meant to
    come straight from the document's own occupancy table (see the extraction prompt), so this is
    a defense-in-depth safety net against a stray/misread combination, not the primary guard."""
    stated = _safe_int((room_data or {}).get("max_occupancy"), fallback=None) \
        if (room_data or {}).get("max_occupancy") not in (None, "") else None
    if stated is not None and stated > 0:
        return min(_MAX_OCCUPANCY_PAX, stated)
    return _MAX_OCCUPANCY_PAX


def _build_room_payload(room_data, existing_room=None):
    """Builds a ContractRoomVO. If `existing_room` (a matched real room dict from
    hotel_matcher.match_room_by_name) is given, reuses its providerCode so Travel Compositor
    recognizes this as the SAME room rather than creating a duplicate - CONFIRMED (product
    owner): a room's providerCode is system-generated (AUTO_...) and never set by this tool."""
    distributions = _clip_distributions_to_pax_cap(
        (room_data or {}).get("distributions") or [], max_cap=_room_pax_cap(room_data))
    return ContractRoomVO(
        name=(room_data or {}).get("name"),
        typeId=(room_data or {}).get("type_id"),
        providerCode=(existing_room or {}).get("providerCode") if existing_room else None,
        distributions=[ContractRoomDistributionVO(adults=d["adults"], children=d["children"]) for d in distributions],
    )


def build_hotel_contract_payload(pre_config, extracted_hotel_data, existing_hotel_snapshot=None,
                                  rooms_to_delete=None, rooms_with_no_prices=None):
    """
    PHASE 1 of the two-phase Hotel build - see the section docstring above. Builds the hotel-
    level ContractHotelVO payload (hotel fields + rooms[] + mealPlans[] + descriptions +
    voucherRemarks + images), ready for api_client.create_hotel() (existing_hotel_snapshot=None)
    or api_client.update_hotel() (existing_hotel_snapshot = a real GET /hotel/{supplierId}/
    {providerCode} response dict).

    MERGE-ON-UPDATE (same philosophy as Transfer/Transport): PUT replaces the ENTIRE rooms[]/
    mealPlans[] arrays, so any existing room/meal-plan not mentioned in the fresh document would
    otherwise be silently dropped. Existing rooms are matched by name (hotel_matcher.
    match_room_by_name) and merged in - a document's room with a matching name UPDATES that
    room's distributions in place (reusing its existing providerCode); a document's room with no
    match is a brand-new room; any EXISTING room the fresh document doesn't mention at all is
    still carried forward unchanged, never dropped.

    `rooms_to_delete` (CONFIRMED PRODUCT-OWNER REQUEST, 2026-09-19: "we must make it possible to
    delete a complete room and not only occupancy") - an optional list of room names the human
    has explicitly, deliberately chosen to remove entirely. This is DIFFERENT from a room simply
    not being mentioned in a fresh document (which is always carried forward unchanged, by
    design, precisely so an unrelated update - a new price period, a different room's fix -
    can never accidentally drop a room nobody meant to touch). Only a name in this explicit list
    skips the carry-forward step, so an existing room is removed from the PUT's rooms[] array -
    the same "PUT replaces the whole array" mechanism already used to add/update rooms is what
    actually deletes it, there is no separate delete endpoint (see api_client.py - only
    create_hotel_room exists). Matched by the same name normalization as everything else here
    (hotel_matcher.match_room_by_name), so case/whitespace differences still match. Does nothing
    to any EXISTING rate/season pricing on Travel Compositor that already references this room -
    those aren't rebuilt unless the same rate is itself part of this run's extracted_rates, so a
    rate not touched here can still reference the now-deleted room server-side; the caller warns
    about this on the review screen.

    Returns {"hotel_payload": dict|None, "hotel_error": str|None, "is_update": bool,
             "room_name_matches": {room_name: existing_providerCode_or_None}}.
    """
    extracted = extracted_hotel_data or {}
    is_update = existing_hotel_snapshot is not None
    existing_rooms = (existing_hotel_snapshot or {}).get("rooms") or []
    existing_meal_plans = (existing_hotel_snapshot or {}).get("mealPlans") or []
    _rooms_to_delete_ids = set()
    for _del_name in (rooms_to_delete or []):
        _del_match = hotel_matcher.match_room_by_name(_del_name, existing_rooms)
        if _del_match is not None:
            _rooms_to_delete_ids.add(id(_del_match))

    def _basic_info_on_update(existing_val, doc_val):
        """Field priority for hotel IDENTITY info (name/address/category/chain/images -
        geolocation has its own copy of this same rule further down, since it needs the
        lat/lng pair kept together). CONFIRMED PRODUCT-OWNER DECISION (2026-09-16): "the
        information already provided by Travel C is great and no rewrite needed. We shall focus
        only on prices, supplement, room types, meal types and offers." On an UPDATE, the
        existing Travel Compositor record wins outright, so a fresh rate-sheet document that
        happens to also restate the hotel's name/address/category slightly differently can't
        quietly drift it away from data that's already correct. On a brand-new CREATE
        (existing_val is always empty, since there's no existing_hotel_snapshot yet) this always
        falls through to doc_val, so create behaviour is unchanged."""
        if is_update and existing_val not in (None, "", []):
            return existing_val
        return doc_val if doc_val not in (None, "", []) else existing_val

    # ---- Rooms: merge new/updated rooms with any existing rooms the fresh document doesn't mention ----
    document_rooms = extracted.get("rooms") or []
    # CONFIRMED FIX (2026-08-30 audit): track which EXISTING rooms were matched by OBJECT
    # IDENTITY (the exact dict match_room_by_name returned), not by re-deriving a name string
    # and comparing it with a separate, weaker `.strip().lower()`. Before this, hotel_matcher.
    # _norm (used by match_room_by_name to decide the merge above) and this loop's own inline
    # `.strip().lower()` (used to decide whether to carry an existing room forward unchanged
    # below) were two independently-normalized string comparisons that could disagree - fixing
    # `_norm` to also tolerate whitespace/Unicode differences (the "exact room-name string
    # matching" bug from full-app-audit-2026-08-28.md) without also fixing this loop would have
    # meant a room now correctly matched and merged above could ALSO get carried forward again
    # here as an unmatched duplicate, since its raw current name (e.g. with a double space)
    # wouldn't be in `seen_room_names` (built from the document's own, single-spaced name).
    # Keying off the actual returned object sidesteps string comparison here entirely, so this
    # loop can never drift out of sync with whatever match_room_by_name decides, now or later.
    # CONFIRMED PRODUCT-OWNER RULE (2026-10-28): rooms with no prices in ANY rate being published
    # in this run have their distributions cleared to [] in Phase 1. TC requires every room that
    # has distributions to be priced in every rate - a room with distributions but no prices causes
    # TC to reject even rates that don't include that room. Clearing distributions means TC stops
    # requiring prices for it, and the room is still in the hotel (just not bookable until prices
    # are added). `rooms_with_no_prices` is pre-computed by the caller from the extracted rates.
    _rooms_with_no_prices = set(rooms_with_no_prices or [])

    matched_existing_room_ids = set()
    room_payloads = []
    room_name_matches = {}
    for room_data in document_rooms:
        room_name = (room_data or {}).get("name")
        existing_room = hotel_matcher.match_room_by_name(room_name, existing_rooms)
        if room_name in _rooms_with_no_prices:
            room_payloads.append(ContractRoomVO(
                name=room_name,
                typeId=(room_data or {}).get("type_id"),
                providerCode=(existing_room or {}).get("providerCode") if existing_room else None,
                distributions=[],
            ))
        else:
            room_payloads.append(_build_room_payload(room_data, existing_room=existing_room))
        room_name_matches[room_name] = (existing_room or {}).get("providerCode")
        if existing_room is not None:
            matched_existing_room_ids.add(id(existing_room))

    for existing_room in existing_rooms:
        if not isinstance(existing_room, dict):
            continue
        if id(existing_room) in _rooms_to_delete_ids:
            # Explicitly deleted (see rooms_to_delete above) - the one case an existing room is
            # deliberately left OUT of the rebuilt array rather than carried forward.
            continue
        if id(existing_room) not in matched_existing_room_ids:
            # Room exists in TC but not in this document. We MUST still include it in the PUT
            # payload — TC rejects deletion of rooms that have offers linked (FK constraint).
            # Clear distributions so TC doesn't require prices for it in the published rates.
            _cf_name = existing_room.get("name")
            room_payloads.append(ContractRoomVO(
                name=_cf_name,
                typeId=existing_room.get("typeId"),
                providerCode=existing_room.get("providerCode"),
                distributions=[],
            ))

    # ---- Meal plans: same carry-forward merge, keyed by mealPlan type (only one entry per type) ----
    document_meal_plans = _ensure_room_only_meal_plan(extracted.get("meal_plans") or [])
    document_meal_plans = _ensure_breakfast_included_meal_plan(
        document_meal_plans, extracted.get("breakfast_included_in_rate"))
    meal_plan_payloads = []
    seen_plan_types = set()
    for mp_data in document_meal_plans:
        payload = _build_meal_plan_payload(mp_data)
        meal_plan_payloads.append(payload)
        seen_plan_types.add(payload.mealPlan)

    for existing_mp in existing_meal_plans:
        if not isinstance(existing_mp, dict):
            continue
        if existing_mp.get("mealPlan") not in seen_plan_types:
            meal_plan_payloads.append(ContractMealPlanVO(
                mealPlan=existing_mp.get("mealPlan", "ROOM_ONLY"),
                basePrice=_safe_float(existing_mp.get("basePrice", 0)),
                adultPrices=[_safe_float(p) for p in existing_mp.get("adultPrices") or []],
                childPrices=[_safe_float(p) for p in existing_mp.get("childPrices") or []],
            ))

    # ---- Cancellation text + manual notes -> voucherRemarks only (CONFIRMED: no structured
    # cancellation field exists on Hotel) ----
    # CONFIRMED REAL CRASH (audit, 2026-08-24): this used to pass the extractor's RAW tier shape
    # ([{"days": 30, "fee_percentage": 25}]) straight into _cancellation_voucher_text, which
    # expects the CONVERTED (days, refund_pct) pairs that _cancellation_ranges_from_tiers
    # produces - every other builder converts first. Iterating a dict yields its KEYS, so the
    # helper computed 100.0 - "fee_percentage" -> TypeError. Converting here also restored the
    # fee->refund inversion Hotel was silently skipping.
    #
    # CANCELLATION POLICY (product owner, 2026-09-04): the document's own extracted
    # cancellation_policy_tiers/cancellation_policy_text is deliberately NOT read here anymore -
    # see _MIN_FULL_REFUND_NOTICE_DAYS's module-level comment for the full history. Passing None
    # for both always yields Momira's own flat 30-day/100%-refund house standard text, never the
    # supplier's stated terms.
    voucher_text = _with_manual_notes(
        _with_what_to_bring(
            _cancellation_voucher_text(None, _cancellation_ranges_from_tiers(None)),
            extracted,
        ),
        extracted,
    )

    address_data = extracted.get("address") or {}
    existing_address = (existing_hotel_snapshot or {}).get("address") or {}

    # ---- Geolocation (product owner, 2026-09-06): CONFIRMED REAL PUBLISH FAILURE - Travel
    # Compositor rejected the first-ever hotel (HRG-H1) with "The hotel is not located inside any
    # destination, please check the coordinates". Per the explicit instruction "same issue as with
    # tickets, human must select the coordinates", Hotel now gets the same manual-override
    # capability Ticket already has (build_ticket_payloads above): a human-entered
    # manual_latitude/manual_longitude ALWAYS wins, since only a human can judge whether TC's
    # destination boundaries actually contain a given point. Short of a manual override, fall back
    # to the document's own stated coordinates, then a CONFIRMED master-data record's own
    # coordinates (2026-09-16 addition - see below), then an existing live snapshot's, then a free
    # OpenStreetMap geocode of the hotel's own address as a last resort - same provider/fallback
    # chain Ticket uses, just keyed off the hotel's location name + country instead of a "city".
    #
    # MASTER-DATA COORDINATES (product owner, 2026-09-16): "I am not even sure, when creating a
    # new hotel, why humans must confirm the geolocation. this information is coming from the
    # hotel information already." Correct for the specific case of a hotel seeded from a
    # human-CONFIRMED Travel Compositor master-data record (see the destination-confirmed search
    # in app_helpers.py and hotel_automap.py's own docstring on why that confirmation matters) -
    # those coordinates are Travel Compositor's own data about that exact property, not a
    # geocoder's best guess from an address string, so there's nothing left for a human to verify
    # against a map. Kept as its own master_latitude/master_longitude field (never folded into
    # manual_latitude) specifically so an explicit document-stated coordinate still wins over it -
    # the supplier's own contract is still the most authoritative source when it states one.
    manual_lat = extracted.get("manual_latitude")
    manual_lng = extracted.get("manual_longitude")
    doc_lat = extracted.get("latitude")
    doc_lng = extracted.get("longitude")
    master_lat = extracted.get("master_latitude")
    master_lng = extracted.get("master_longitude")
    existing_lat = (existing_hotel_snapshot or {}).get("latitude")
    existing_lng = (existing_hotel_snapshot or {}).get("longitude")
    # UPDATE PRIORITY FLIP (product owner, 2026-09-16, follow-up to the master-data-seeded
    # create-then-update workflow discussed the same day): "the information already provided by
    # Travel C is great and no rewrite needed. We shall focus only on prices, supplement, room
    # types, meal types and offers." Once a hotel already EXISTS (is_update), a fresh rate-sheet
    # document restating a slightly different address/coordinates must not silently drift the
    # hotel away from its already-correct Travel Compositor record - so on an update, the existing
    # snapshot's own coordinates outrank the document's, right under an explicit manual override.
    # On a brand-new create (existing_hotel_snapshot is None) this branch can never match, so the
    # document/master-data/geocode chain below is completely unaffected there.
    if manual_lat is not None and manual_lng is not None:
        resolved_latitude = _safe_float(manual_lat)
        resolved_longitude = _safe_float(manual_lng)
        geolocation_source = "manual override"
        geolocation_valid = True
    elif is_update and existing_lat is not None and existing_lng is not None:
        resolved_latitude = existing_lat
        resolved_longitude = existing_lng
        geolocation_source = "existing hotel record"
        geolocation_valid = True
    elif doc_lat is not None and doc_lng is not None:
        resolved_latitude = doc_lat
        resolved_longitude = doc_lng
        geolocation_source = "document"
        geolocation_valid = True
    elif master_lat is not None and master_lng is not None:
        resolved_latitude = _safe_float(master_lat)
        resolved_longitude = _safe_float(master_lng)
        geolocation_source = GEOLOCATION_SOURCE_CONFIRMED_MASTER
        geolocation_valid = True
    else:
        place_name = address_data.get("location_name") or existing_address.get("locationName") or ""
        country_name = address_data.get("country") or existing_address.get("country") or ""
        if place_name or country_name:
            geo_result = geocode(build_place_query(place_name, country_name))
        else:
            geo_result = {"valid": False, "latitude": None, "longitude": None, "provider": None}
        provider_labels = {"nominatim": "OpenStreetMap/Nominatim", "photon": "OpenStreetMap/Photon"}
        resolved_latitude = geo_result.get("latitude")
        resolved_longitude = geo_result.get("longitude")
        geolocation_valid = bool(geo_result.get("valid"))
        geolocation_source = provider_labels.get(geo_result.get("provider"), "OpenStreetMap") if geolocation_valid else "not_found"

    geolocation = {
        "latitude": resolved_latitude, "longitude": resolved_longitude,
        "valid": geolocation_valid, "source": geolocation_source,
    }

    # ---- Images (product owner, 2026-09-06): CONFIRMED REAL PUBLISH FAILURE - HRG-T1 was
    # rejected outright with "Minimum size of 500x400 required, 433x650 found" for a Pexels pick
    # that came back narrower than requested (a portrait-oriented source photo). Per the
    # instruction "if an image is not big enough, take the default image ... and skip the error -
    # same as tickets and closedtours", every image is now checked in advance and a confirmed-
    # too-small one is dropped rather than ever reaching Travel Compositor; if nothing is left,
    # the shared FALLBACK_IMAGE placeholder is used instead of blocking the publish.
    _hotel_images_raw = _basic_info_on_update((existing_hotel_snapshot or {}).get("images"), extracted.get("images")) or []
    if _hotel_images_raw:
        # Only fall back to the placeholder when there WERE images and every single one failed
        # the size check - a hotel with genuinely zero images picked yet still hits the existing
        # "at least one image required" block below (CONFIRMED BUG FIX, reported 2026-09-02),
        # rather than silently publishing on the placeholder with nobody ever having tried.
        hotel_images, hotel_images_dropped_too_small = ensure_images_meet_minimum_size(_hotel_images_raw)
    else:
        hotel_images, hotel_images_dropped_too_small = [], []

    hotel_kwargs = dict(
        providerCode=pre_config.provider_code,
        hotelname=strip_stray_html(_basic_info_on_update((existing_hotel_snapshot or {}).get("hotelname"), extracted.get("hotelname")) or ""),
        latitude=resolved_latitude,
        longitude=resolved_longitude,
        address=HotelAddressVO(
            address=_basic_info_on_update(existing_address.get("address"), address_data.get("address")),
            locationName=_basic_info_on_update(existing_address.get("locationName"), address_data.get("location_name")),
            postalCode=_basic_info_on_update(existing_address.get("postalCode"), address_data.get("postal_code")),
            country=_basic_info_on_update(existing_address.get("country"), address_data.get("country")),
            phone=_basic_info_on_update(existing_address.get("phone"), address_data.get("phone")),
            fax=_basic_info_on_update(existing_address.get("fax"), address_data.get("fax")),
            email=_basic_info_on_update(existing_address.get("email"), address_data.get("email")),
        ),
        category=_basic_info_on_update((existing_hotel_snapshot or {}).get("category"), extracted.get("category")) or "",
        chain=_basic_info_on_update((existing_hotel_snapshot or {}).get("chain"), extracted.get("chain")),
        # A live hotel contract's currency is already set; the Step-2 dropdown must not
        # re-denominate it. See _locked_on_update.
        currency=_locked_on_update(existing_hotel_snapshot, "currency", pre_config.currency)[0],
        releaseDays=_safe_int(extracted.get("release_days", pre_config.days_available_before_release), fallback=pre_config.days_available_before_release),
        minimumStay=_safe_int(extracted.get("minimum_stay", 1), fallback=1),
        maximumStay=extracted.get("maximum_stay"),
        infantsAllowed=_safe_int(extracted.get("infants_allowed", 2), fallback=2),
        minimumChildrenAge=_safe_int(extracted.get("min_children_age", 0), fallback=0),
        maximumChildrenAge=_safe_int(extracted.get("max_children_age", 12), fallback=12),
        rooms=room_payloads,
        mealPlans=meal_plan_payloads,
        # On update, preserve TC's existing descriptions exactly - same rule as hotelname/
        # address/images (product owner: "the information already provided by Travel C is great
        # and no rewrite needed"). The extracted description only wins on a brand-new create
        # (where existing_hotel_snapshot is None and existing_descriptions is always empty).
        descriptions=([TranslationVO(**t) for t in existing_descriptions
                       if isinstance(t, dict)]
                      if is_update and (existing_descriptions := (existing_hotel_snapshot or {}).get("descriptions"))
                      else _translation_list_or_existing(extracted.get("description"),
                                                         (existing_hotel_snapshot or {}).get("descriptions"))),
        voucherRemarks=_translation_list_or_existing(voucher_text, (existing_hotel_snapshot or {}).get("voucherRemarks")),
        images=hotel_images,
    )

    hotel_error = None
    hotel_payload = None
    try:
        hotel = ContractHotelVO(**hotel_kwargs)
        hotel_payload = hotel.dict()
    except ValidationError as e:
        hotel_error = str(e)
    except (ValueError, TypeError) as e:
        hotel_error = f"Couldn't build hotel contract payload - {e}"

    return {
        "hotel_payload": hotel_payload,
        "hotel_error": hotel_error,
        "is_update": is_update,
        "room_name_matches": room_name_matches,
        "geolocation": geolocation,
        "images_dropped_too_small": hotel_images_dropped_too_small,
    }


def resolve_room_provider_codes(hotel_response_rooms):
    """Call after Phase 1's create_hotel()/update_hotel() response is in hand - builds the
    {room_name: providerCode} map Phase 2 needs (offers/supplements/rates all reference rooms by
    name in the extracted data, but the real API needs the resolved providerCode, which for a
    brand-new room only exists once Travel Compositor has assigned it in this response)."""
    result = {}
    for room in hotel_response_rooms or []:
        if isinstance(room, dict) and room.get("name"):
            result[room["name"]] = room.get("providerCode")
    return result


def _hotel_offer_supplement_placeholder_code(hotel_provider_code, kind_label, name, index):
    """Same reasoning and shape as _hp_placeholder_room_code in app.py (2026-09-11 room fix): a
    deterministic, client-generated providerCode so an offer/supplement can be created inline in
    one call. CONFIRMED REAL BUG (2026-09-11, HRG-H1, second round): a brand-new offer/supplement
    submitted with providerCode left None was rejected -
    "HotelContractOffers.providerCode:must not be null" / "HotelContractSupplement.providerCode:
    must not be null" - exactly the same shape of error the ROOM fix already solved. The
    ContractHotelOffersVO/ContractHotelSupplementVO docstrings' "system-generated, never set by
    this tool" claim was, like the equivalent room-code claim before it, inferred only from GET
    examples showing AUTO_... codes - never actually tested against a client-supplied value.
    Whatever Travel Compositor does with this placeholder (keep it or replace it) doesn't matter -
    callers always read the real code back from the create response, never from what was sent."""
    slug = re.sub(r"[^A-Za-z0-9]+", "", (name or "")).upper()[:16] or kind_label
    return f"{hotel_provider_code or 'HOTEL'}-{kind_label}-{slug}-{index + 1}"


def _build_offer_or_supplement_common_kwargs(item_data, room_codes, meal_plan_types, provider_code=None,
                                              apply_default="LODGING"):
    """Shared field-building for Offers and Supplements - they're structurally identical except
    Offers have an extra type value (STAY_TO_PAY) plus stay/pay fields, added by the caller.

    apply_default=None (used for Supplements) makes an unrecognised basis come back as None
    instead of silently becoming LODGING - see _map_apply_type.

    `room_codes`/`meal_plan_types`: the ALREADY-RESOLVED lists the caller computed (see
    build_hotel_offer_payloads/build_hotel_supplement_payloads) - "applies to every room"/"every
    meal plan" (the document naming none in particular) resolved to the hotel's actual full lists,
    not left as an empty array. CONFIRMED REAL BUG (2026-09-11, HRG-H1): both fields are required
    non-empty by Travel Compositor - "providerRoomCodes: Size must be between 1 and ..." /
    "mealPlans: Size must be between 1 and ..." - so passing through the raw (often empty, meaning
    "no specific restriction") extracted lists always failed once a document's offer/supplement
    didn't name specific rooms or meal plans, which is the common case (e.g. "All room category"
    Early Bird discounts, hotel-wide supplements).

    `provider_code`: the caller's generated placeholder (see _hotel_offer_supplement_placeholder_
    code) - see that function's docstring for why this field must be sent, not left None.

    travelWindows: CONFIRMED REAL BUG (2026-09-11, HRG-H1, second round): Travel Compositor
    rejected a compulsory, year-round supplement ("Club Package Supplement") with
    "java.lang.IllegalArgumentException: Travel window can not be empty!" - unlike
    providerRoomCodes/mealPlans, there is no "applies to everything" convention documented for
    travel_windows in ai_extractor.py, so a document that never states specific dates for an
    always-on charge legitimately extracts an empty list. Same fallback rule as
    build_transfer_supplement_vos uses for an undated transfer supplement: when no window is
    stated, default to today -> the far-future date Travel Compositor's own examples use for
    "runs indefinitely" (2049-12-31), rather than sending an empty (rejected) array."""
    windows_travel = [w for w in (item_data or {}).get("travel_windows") or [] if isinstance(w, dict) and w.get("start") and w.get("end")]
    windows_booking = [w for w in (item_data or {}).get("booking_windows") or [] if isinstance(w, dict) and w.get("start") and w.get("end")]
    travel_window_vos = [LocalDateRangeVO(start=w["start"], end=w["end"]) for w in windows_travel] or \
        [LocalDateRangeVO(start=start_date_or_today(None), end=_TRANSFER_MAX_END_DATE)]
    return dict(
        providerCode=provider_code,
        apply=_map_apply_type((item_data or {}).get("apply"), default=apply_default),
        # CONFIRMED REAL BUG (product owner, 2026-09-16, Four Seasons Resort Seychelles at
        # Desroches Island): "java.lang.NullPointerException: Cannot invoke
        # "java.lang.Integer.intValue()" because the return value of "...getReleaseDays()" is
        # null" - Travel Compositor auto-unboxes releaseDays as a primitive int server-side, so
        # leaving it None (the document never mentions a release-days figure) crashes the WHOLE
        # publish for this item instead of a clean validation message. 0 ("no release delay")
        # is a safe, meaningful default - same fallback already used for the hotel contract's
        # own top-level releaseDays (see effective_release_days above) - never sent as null.
        releaseDays=_safe_int((item_data or {}).get("release_days", 0), fallback=0),
        minimumStay=(item_data or {}).get("minimum_stay"),
        maximumStay=(item_data or {}).get("maximum_stay"),
        minimumAdults=(item_data or {}).get("minimum_adults"),
        maximumAdults=(item_data or {}).get("maximum_adults"),
        minimumChildrens=(item_data or {}).get("minimum_childrens"),
        maximumChildrens=(item_data or {}).get("maximum_childrens"),
        value=_safe_float((item_data or {}).get("value", 0)),
        childValue=_safe_float((item_data or {}).get("child_value", 0)),
        names=_translation_list((item_data or {}).get("name"), max_length=100),
        travelWindows=travel_window_vos,
        bookingWindows=[LocalDateRangeVO(start=w["start"], end=w["end"]) for w in windows_booking],
        providerRoomCodes=list(room_codes or []),
        mealPlans=list(meal_plan_types or []),
        operationalDays=(item_data or {}).get("operational_days") or WEEKDAY_NAMES.copy(),
    )


def _hotel_offer_supplement_value_changed_error(kind_label, name, item_data, existing_match, resolved_type=None):
    """Shared helper for build_hotel_offer_payloads/build_hotel_supplement_payloads - see the
    CONFIRMED BUG FIX note at each call site. Returns a human-readable error string when the
    document's own value/childValue differs from what's already live under the same name, or
    None when they match (a genuine no-op skip, nothing to flag).

    `resolved_type`: CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have
    numbers or prices from a document, we round up ... 35 and 10 cents ... would say 36") - the
    actual create path (build_hotel_offer_payloads/build_hotel_supplement_payloads) now rounds a
    document's ABSOLUTE/STAY_TO_PAY value up before publishing, so this comparison must do the
    same before comparing against what's already live - otherwise a document price that now gets
    published as 36 would still show here as "35.1 differs from 36", a false mismatch this
    function exists specifically to avoid reporting. A PERCENT value is never rounded (it's a
    rate, not a document price), so resolved_type gates this exactly like the real create path."""
    extracted_value = _safe_float((item_data or {}).get("value", 0))
    existing_value = _safe_float((existing_match or {}).get("value", 0))
    extracted_child_value = _safe_float((item_data or {}).get("child_value", 0))
    existing_child_value = _safe_float((existing_match or {}).get("childValue", 0))
    if resolved_type != "PERCENT":
        extracted_value = round_up_currency(extracted_value)
        extracted_child_value = round_up_currency(extracted_child_value)
    if round(extracted_value, 2) == round(existing_value, 2) and \
            round(extracted_child_value, 2) == round(existing_child_value, 2):
        return None
    return (
        f"{kind_label} '{name or '(unnamed)'}' already exists (matched by name) with a DIFFERENT "
        f"value than this document states - live: {existing_value} (child: {existing_child_value}), "
        f"document: {extracted_value} (child: {extracted_child_value}). There's no update endpoint "
        f"for {kind_label.lower()}s, so this was NOT changed - go update it by hand in Travel "
        f"Compositor if the document's new value is correct.")


def _resolve_offer_or_supplement_room_codes(item_data, room_name_to_provider_code, all_room_codes):
    """Resolves an offer/supplement's "room_names" (extraction's convention: empty list means
    "applies to all rooms" - see ai_extractor.py's ROOMS/OFFERS section) into real providerRoomCodes.

    Returns (room_codes, error) - error is set instead of silently applying to every room when
    SPECIFIC rooms were named but NONE of them resolved (a real name mismatch/typo is a data
    problem to surface, not a reason to widen the offer/supplement to rooms it was never meant
    to cover)."""
    room_names = (item_data or {}).get("room_names") or []
    if not room_names:
        return list(all_room_codes), None
    room_codes = [room_name_to_provider_code.get(rn) for rn in room_names if room_name_to_provider_code.get(rn)]
    if not room_codes:
        return [], f"names room(s) {room_names} but none matched a published room - check the room name(s)"
    return room_codes, None


def _resolve_offer_or_supplement_meal_plans(item_data, all_meal_plan_types):
    """Resolves an offer/supplement's "meal_plans" (a list of free-text hints like "Half Board",
    same convention as the top-level meal_plans block - empty means "applies under any meal
    plan") into Travel Compositor's fixed enum values via the shared _map_meal_plan_type mapper,
    de-duplicated in order. Empty resolves to every meal plan type currently on the hotel - see
    _build_offer_or_supplement_common_kwargs's docstring for why an empty list can't be sent as-is."""
    hints = (item_data or {}).get("meal_plans") or []
    if not hints:
        return list(dict.fromkeys(all_meal_plan_types or []))
    return list(dict.fromkeys(_map_meal_plan_type(h) for h in hints))


def _hp_all_windows_entirely_past(windows):
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-16): "please ignore prices, offers and supplements,
    which are already in the past. We only need to sell in the future." Used to skip a hotel
    season/offer/supplement entirely - never even built or sent to Travel Compositor - when
    EVERY date window it carries has already ended. `windows` is a list of {"start","end"}
    dicts (travel_windows for an offer/supplement, date_ranges for a season).

    Deliberately conservative: an EMPTY windows list is NOT "entirely past" - that means no
    dates were stated at all (e.g. a compulsory, undated supplement that runs indefinitely), and
    dropping something with no stated window would be guessing, not reading the document. Only a
    window that DOES state dates, and whose every one of them has already ended, counts."""
    if not windows:
        return False
    today_iso = datetime.date.today().isoformat()
    ends = [w.get("end") for w in windows if isinstance(w, dict) and w.get("end")]
    if not ends:
        return False
    return all(end < today_iso for end in ends)


def build_hotel_offer_payloads(extracted_offers, room_name_to_provider_code, existing_hotel_snapshot=None,
                                hotel_meal_plan_types=None, hotel_provider_code=None):
    """
    PHASE 2 (offers). Builds one ContractHotelOffersVO payload per extracted offer, ready for
    api_client.create_hotel_offer() (CONFIRMED create-only, no update path - see
    ContractHotelOffersVO's docstring in schemas.py). Light dedup against existing offers by
    name (hotel_matcher.match_offer_or_supplement_by_name) to avoid re-creating an identical-
    looking offer already on the live record within the same run.

    `room_name_to_provider_code`: {room_name: providerCode}, from resolve_room_provider_codes()
    against Phase 1's create/update RESPONSE - used to translate a document's room-name
    references into the real providerRoomCodes this offer applies to. `hotel_meal_plan_types`:
    every mealPlan enum value currently on the hotel (from the Phase 1 payload's own mealPlans) -
    both are used to resolve "applies to everything" (an empty room_names/meal_plans list) into
    the hotel's actual full lists, since Travel Compositor requires both fields non-empty
    (CONFIRMED REAL BUG, 2026-09-11, HRG-H1 - see _build_offer_or_supplement_common_kwargs).
    `hotel_provider_code`: the hotel's own human-assigned code (e.g. "HRG-H1") - used to generate
    each new offer's placeholder providerCode (CONFIRMED REAL BUG, 2026-09-11, HRG-H1, second
    round - see _hotel_offer_supplement_placeholder_code).

    Returns a list of {"offer_payload": dict|None, "offer_error": str|None,
                        "action": "create"|"skip_duplicate", "matched_provider_code": str|None}.
    A skip_duplicate result can still carry an offer_error - see the value-changed check below.
    """
    existing_offers = (existing_hotel_snapshot or {}).get("offers") or []
    all_room_codes = list(dict.fromkeys(c for c in (room_name_to_provider_code or {}).values() if c))
    results = []
    for offer_index, offer_data in enumerate(extracted_offers or []):
        offer_name = (offer_data or {}).get("name")
        # CONFIRMED PRODUCT-OWNER RULE (2026-09-16): "please ignore prices, offers and
        # supplements, which are already in the past. We only need to sell in the future." -
        # an offer whose travel_windows have ALL already ended is never even created.
        if _hp_all_windows_entirely_past((offer_data or {}).get("travel_windows")):
            results.append({"offer_payload": None, "offer_error": None, "action": "skipped_past",
                             "matched_provider_code": None})
            continue
        existing_match = hotel_matcher.match_offer_or_supplement_by_name(offer_name, existing_offers)
        if existing_match:
            # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): a name match used to be
            # skipped unconditionally and silently - correct when it's genuinely the same offer,
            # but there's still no update endpoint for offers (see this function's docstring), so
            # if the document's own VALUE actually changed (a renegotiated rate), that change
            # went nowhere and the publish screen reported "published in full" with no hint the
            # new value never made it live. Flagged as an offer_error (not a hard block - the
            # skip itself is still correct, since there's nothing to PUT it to) so the caller's
            # failure list surfaces it instead of staying silent.
            value_changed_error = _hotel_offer_supplement_value_changed_error(
                "Offer", offer_name, offer_data, existing_match,
                resolved_type=_map_offer_type((offer_data or {}).get("type")))
            results.append({"offer_payload": None, "offer_error": value_changed_error, "action": "skip_duplicate",
                             "matched_provider_code": existing_match.get("providerCode")})
            continue

        room_codes, room_error = _resolve_offer_or_supplement_room_codes(offer_data, room_name_to_provider_code, all_room_codes)
        if room_error:
            results.append({"offer_payload": None, "action": "create", "matched_provider_code": None,
                             "offer_error": f"Offer '{offer_name or '(unnamed)'}' {room_error}."})
            continue
        meal_plan_types = _resolve_offer_or_supplement_meal_plans(offer_data, hotel_meal_plan_types)
        placeholder_code = _hotel_offer_supplement_placeholder_code(hotel_provider_code, "OFFER", offer_name, offer_index)
        kwargs = _build_offer_or_supplement_common_kwargs(offer_data, room_codes, meal_plan_types, provider_code=placeholder_code)
        kwargs["type"] = _map_offer_type((offer_data or {}).get("type"))
        kwargs["stay"] = (offer_data or {}).get("stay")
        kwargs["pay"] = (offer_data or {}).get("pay")
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36"). Only when
        # this is a real currency amount (type ABSOLUTE/STAY_TO_PAY) - a PERCENT value (e.g.
        # 12.5%) is a rate, not a document price, and must never be ceiling-rounded like money.
        if kwargs["type"] != "PERCENT":
            kwargs["value"] = round_up_currency(kwargs["value"])
            kwargs["childValue"] = round_up_currency(kwargs["childValue"])

        offer_error = None
        offer_payload = None
        try:
            offer = ContractHotelOffersVO(**kwargs)
            offer_payload = offer.dict()
        except ValidationError as e:
            offer_error = str(e)
        except (ValueError, TypeError) as e:
            offer_error = f"Couldn't build offer '{offer_name}' - {e}"

        results.append({"offer_payload": offer_payload, "offer_error": offer_error, "action": "create",
                         "matched_provider_code": None})
    return results


def build_hotel_supplement_payloads(extracted_supplements, room_name_to_provider_code, existing_hotel_snapshot=None,
                                     hotel_meal_plan_types=None, hotel_provider_code=None):
    """Same as build_hotel_offer_payloads but for Supplements - see that function's docstring;
    identical mechanics, minus the type=STAY_TO_PAY/stay/pay option since supplements only have
    PERCENT/ABSOLUTE."""
    existing_supplements = (existing_hotel_snapshot or {}).get("supplements") or []
    all_room_codes = list(dict.fromkeys(c for c in (room_name_to_provider_code or {}).values() if c))
    results = []
    for supp_index, supp_data in enumerate(extracted_supplements or []):
        supp_name = (supp_data or {}).get("name")
        # CONFIRMED PRODUCT-OWNER RULE (2026-09-16): same "ignore what's already in the past"
        # rule as build_hotel_offer_payloads above - see that function for the full quote.
        if _hp_all_windows_entirely_past((supp_data or {}).get("travel_windows")):
            results.append({"supplement_payload": None, "supplement_error": None, "action": "skipped_past",
                             "matched_provider_code": None})
            continue
        existing_match = hotel_matcher.match_offer_or_supplement_by_name(supp_name, existing_supplements)
        if existing_match:
            # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): see the matching fix in
            # build_hotel_offer_payloads - same silent-skip-on-value-change problem, same lack
            # of an update endpoint, same need to surface it instead of reporting a full success.
            value_changed_error = _hotel_offer_supplement_value_changed_error(
                "Supplement", supp_name, supp_data, existing_match,
                resolved_type=_map_supplement_type((supp_data or {}).get("type")))
            results.append({"supplement_payload": None, "supplement_error": value_changed_error, "action": "skip_duplicate",
                             "matched_provider_code": existing_match.get("providerCode")})
            continue

        room_codes, room_error = _resolve_offer_or_supplement_room_codes(supp_data, room_name_to_provider_code, all_room_codes)
        if room_error:
            results.append({"supplement_payload": None, "action": "create", "matched_provider_code": None,
                             "supplement_error": f"Supplement '{supp_name or '(unnamed)'}' {room_error}."})
            continue
        meal_plan_types = _resolve_offer_or_supplement_meal_plans(supp_data, hotel_meal_plan_types)
        placeholder_code = _hotel_offer_supplement_placeholder_code(hotel_provider_code, "SUPP", supp_name, supp_index)
        kwargs = _build_offer_or_supplement_common_kwargs(supp_data, room_codes, meal_plan_types,
                                                            provider_code=placeholder_code, apply_default=None)
        kwargs["type"] = _map_supplement_type((supp_data or {}).get("type"))
        # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have numbers or
        # prices from a document, we round up ... 35 and 10 cents ... would say 36"). Only when
        # this is a real currency amount (type ABSOLUTE) - a PERCENT value is a rate, not a
        # document price, and must never be ceiling-rounded like money.
        if kwargs["type"] != "PERCENT":
            kwargs["value"] = round_up_currency(kwargs["value"])
            kwargs["childValue"] = round_up_currency(kwargs["childValue"])

        # CONFIRMED ABSOLUTE HOUSE RULE (product owner, 2026-09-18): "a supplement can never be
        # 0 Euro. If so, then there is a mistake... does not need to be included." Confirmed
        # (via AskUserQuestion) to be a drop-with-a-note, not a hard publish block - unlike the
        # "no charging basis" case just below, which really does need a human decision. Uses the
        # same "action" shape as the past-window skip above (skipped_past) so callers can treat
        # both as "quietly not published, but tell the human" the same way.
        if kwargs.get("value", 0) == 0 and kwargs.get("childValue", 0) == 0:
            results.append({
                "supplement_payload": None, "supplement_error": None, "action": "skipped_zero_price",
                "matched_provider_code": None,
                "skip_reason": (f"'{supp_name or '(unnamed)'}' had no price (0 Euro) - a supplement can "
                                f"never be 0 Euro, so it was dropped, not published. If this was meant "
                                f"to have a real charge, add the price and re-add it."),
            })
            continue

        # CONFIRMED PRODUCT-OWNER RULE: never guess a supplement's basis. Stop here with a
        # readable message instead of publishing a charge whose per-night/per-stay meaning
        # nobody actually chose - the two readings differ by the whole length of the stay.
        if not kwargs.get("apply"):
            results.append({
                "supplement_payload": None, "action": "create", "matched_provider_code": None,
                "supplement_error": (
                    f"Supplement '{supp_name or '(unnamed)'}' has no charging basis. Pick one of "
                    f"{', '.join(_APPLY_TYPE_VALUES)} on the review screen - the app will not guess "
                    f"it, because 'per person' can mean once for the whole stay or once per night, "
                    f"and the wrong one overcharges every booking."),
            })
            continue

        supp_error = None
        supp_payload = None
        try:
            supplement = ContractHotelSupplementVO(**kwargs)
            supp_payload = supplement.dict()
        except ValidationError as e:
            supp_error = str(e)
        except (ValueError, TypeError) as e:
            supp_error = f"Couldn't build supplement '{supp_name}' - {e}"

        results.append({"supplement_payload": supp_payload, "supplement_error": supp_error, "action": "create",
                         "matched_provider_code": None})
    return results


def _fill_missing_distribution_prices(distribution_prices_data, allowed_distributions):
    """CONFIRMED REAL BUG (2026-09-11, HRG-H1): Travel Compositor rejects a rate outright if a
    room's own allowed occupancy (its `distributions`, set on the room itself) includes a
    combination this season's seasonRoomPrices has no price for at all - a real production error
    named the exact missing combos: "java.lang.IllegalArgumentException: Room price missing for
    distributions: 1 Ad. + 2 Ch., 2 Ad. + 1 Ch." This is a common shape for extraction to
    slightly under-cover: many contracts price by a Single/Double/Triple/Quad OCCUPANCY-COUNT
    column, while a room's own occupancy note lists SEVERAL different adult+children
    combinations that all share that one column (e.g. "2 AD +1 CH, or 3 AD, or 1 AD+ 2 CH" all
    priced at the same "Triple" figure) - it's easy to capture the price but only enumerate one
    or two of the listed combos.

    Fills any allowed combo missing an explicit price by reusing the price already given for
    another combo with the SAME TOTAL occupancy (adults+children) - a safe inference given how
    these tables are actually structured (priced by total pax, not by the adult/child split),
    not a guess at an unrelated number. Returns (filled_distribution_prices_data, still_missing,
    fill_notes) - a combo that shares no total-pax price with anything already extracted is left
    in `still_missing` rather than invented from nothing, so the caller can surface it as an
    error instead of letting Travel Compositor's own cryptic exception be the first anyone hears
    of it."""
    # Only treat an entry as "priced" when its amount is a real positive number.
    # amount=0 or amount=null means TC will reject it as "missing", so we must
    # fill those just like genuinely absent entries.
    price_by_total_pax = {}
    for p in distribution_prices_data:
        amount = _safe_float(p.get("amount", 0))
        if amount > 0:
            total = _safe_int(p.get("adults", 1), fallback=1) + _safe_int(p.get("children", 0))
            price_by_total_pax.setdefault(total, amount)

    # Pass 1: fix existing entries that have a zero/null amount.
    filled = []
    fill_notes = []
    have = set()
    for p in distribution_prices_data:
        adults = _safe_int(p.get("adults", 1), fallback=1)
        children = _safe_int(p.get("children", 0))
        amount = _safe_float(p.get("amount", 0))
        if amount <= 0:
            fallback = price_by_total_pax.get(adults + children)
            if fallback:
                p = {**p, "amount": fallback}
                fill_notes.append(
                    f"{adults} Ad. + {children} Ch. (filled zero from {adults + children}-pax price)")
                amount = fallback
        filled.append(p)
        if amount > 0:
            have.add((adults, children))

    # Pass 2: add completely absent entries.
    still_missing = []
    for d in allowed_distributions or []:
        if not isinstance(d, dict):
            continue
        adults = _safe_int(d.get("adults", 1), fallback=1)
        children = _safe_int(d.get("children", 0))
        if (adults, children) in have:
            continue
        total = adults + children
        if total in price_by_total_pax:
            filled.append({"adults": adults, "children": children, "amount": price_by_total_pax[total]})
            fill_notes.append(f"{adults} Ad. + {children} Ch. (reused the {total}-pax price)")
        else:
            still_missing.append(f"{adults} Ad. + {children} Ch.")
    return filled, still_missing, fill_notes


def _hotel_rate_payload_unchanged(rate_payload, existing_rate):
    """CONFIRMED PRODUCT-OWNER RULE (2026-09-16): 'when rechecking the current price data, we
    only must upload/change the information that really was detected as change. Not everything
    needs a complete update.' Before this, an existing rate matched by name always got sent as
    an "update" PUT once ANY document mentioning it was republished, even when the freshly built
    payload was byte-for-byte identical to what was already live - the common case for a
    'checking the current period' document that just confirms nothing changed.

    Re-parses the raw existing_rate (a live GET /hotel/{...} response, same shape the carry-
    forward logic above already feeds straight into ContractHotelSeasonVO/ContractHotelRateVO)
    through ContractHotelRateVO itself, so both sides of the comparison go through the exact
    same normalization (field order, defaults, float shapes) before comparing - comparing the
    raw API response dict directly against a freshly-built .dict() would flag every rate as
    'changed' on formatting differences alone, not real ones.

    Deliberately conservative: returns False (i.e. "treat as changed, send the update") whenever
    there's nothing to compare against, or the existing record doesn't even parse against this
    same schema - a skipped write is a real cost (a genuine change silently not reaching Travel
    Compositor) that a redundant write never is, so any doubt resolves toward sending it."""
    if not existing_rate or not rate_payload:
        return False
    try:
        existing_normalized = ContractHotelRateVO(**existing_rate).dict()
    except (ValidationError, ValueError, TypeError):
        return False
    return existing_normalized == rate_payload


def build_hotel_rate_payloads(extracted_rates, room_name_to_provider_code, offer_name_to_provider_code,
                               supplement_name_to_provider_code, existing_hotel_snapshot=None,
                               room_name_to_distributions=None, room_name_to_max_occupancy=None):
    """
    PHASE 2 (rates) - the last step. Builds one ContractHotelRateVO payload per extracted rate-
    group (each with its nested seasons/seasonRoomPrices/stopSales), ready for
    api_client.create_hotel_rates() (new rate) or update_hotel_rates() (existing rate, matched by
    name via hotel_matcher.match_rate_by_name - reuses the existing rate's id, and each matched
    season's existing id via hotel_matcher.match_season_to_existing, so Travel Compositor updates
    in place rather than duplicating).

    `room_name_to_provider_code` / `offer_name_to_provider_code` / `supplement_name_to_provider_
    code`: {name: providerCode} maps - rooms from resolve_room_provider_codes() against Phase 1's
    response, offers/supplements from this run's own build_hotel_offer_payloads()/
    build_hotel_supplement_payloads() results (or matched_provider_code for a skipped duplicate).
    Used to translate the document's own name references into the real provider codes
    seasonRoomPrices/rate.offers/rate.supplements need.

    `room_name_to_distributions`: {room_name: [{"adults", "children"}, ...]} - every room's OWN
    allowed occupancy list (the same data that went into that room's Phase 1 payload). Used to
    fill in a season's missing distribution-price combos (see _fill_missing_distribution_prices) -
    CONFIRMED REAL BUG, 2026-09-11, HRG-H1: Travel Compositor rejects a rate outright if any
    combo a room allows has no price at all for a season it's sold in.

    `room_name_to_max_occupancy`: {room_name: int|None} - each room's own stated max_occupancy
    (see _room_pax_cap), when the source document gives one. CONFIRMED HOUSE RULE (product owner,
    2026-09-18): a room's PRICED distribution combos here are clipped to this same cap, not just
    the 9-pax system cap - the primary guard is at extraction (never invent a combo a room's
    capacity rules out), this is the same defense-in-depth safety net as Phase 1's room payload.

    CONFIRMED REAL RULE (product owner): no deactivation/deletion logic needed for stale
    seasons/rates - "no deleting needed for rates, if the time window is closed, it is done then
    and it cant be sold anymore, so no harm if not deleted."

    STOP SALES: built using roomName ONLY (roomId omitted) - see ContractHotelRoomStopSalesVO's
    docstring in schemas.py for why, and that this is UNCONFIRMED, needing a live validation test
    before being relied on for a real upload.

    A season's room-price entry for a room with no resolvable providerCode is skipped (not sent)
    rather than submitting a rate that references a room Travel Compositor won't recognize.

    Returns a list of {"rate_payload": dict|None, "rate_error": str|None, "rate_name": str,
                        "action": "create"|"update"|"unchanged", "matched_rate_id": int|None,
                        "rate_warnings": [str, ...],
                        "season_actions": [{"season_name", "action", "matched_season_id"}]}.
    "unchanged" (2026-09-16 - see _hotel_rate_payload_unchanged) means an existing rate was
    matched but the freshly built payload is identical to what's already live - the caller
    should skip the update_hotel_rates() call for it entirely rather than send a no-op PUT.
    `rate_warnings` are non-blocking - e.g. a missing distribution price that was safely filled
    by reusing a same-occupancy-count price already given.
    """
    existing_rates = (existing_hotel_snapshot or {}).get("rates") or []
    room_name_to_distributions = room_name_to_distributions or {}
    room_name_to_max_occupancy = room_name_to_max_occupancy or {}
    results = []

    for rate_data in extracted_rates or []:
        rate_name = (rate_data or {}).get("name") or "Rate"
        existing_rate = hotel_matcher.match_rate_by_name(rate_name, existing_rates)
        existing_seasons = (existing_rate or {}).get("seasons") or []

        season_payloads = []
        season_actions = []
        rate_warnings = []
        missing_price_notes = []
        # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, was builder.py:4294-4305): tracks
        # which of this rate's EXISTING seasons got matched (and therefore re-included, with
        # this run's own updated data) by the fresh document below - anything left over gets
        # carried forward unchanged after the loop. See the carry-forward block below for why.
        matched_existing_season_ids = set()
        for season_data in (rate_data or {}).get("seasons") or []:
            season_name = (season_data or {}).get("name") or "Season"
            date_ranges_data = [w for w in (season_data or {}).get("date_ranges") or []
                                 if isinstance(w, dict) and w.get("start") and w.get("end")]
            # CONFIRMED PRODUCT-OWNER RULE (2026-09-16): "please ignore prices, offers and
            # supplements, which are already in the past. We only need to sell in the future." -
            # a season whose date_ranges have ALL already ended is skipped entirely: never built,
            # never matched against an existing season (so an already-live past season, if any,
            # is simply left untouched rather than rebuilt-then-sent), same "no deletion needed,
            # a closed time window can't be sold anymore anyway" reasoning ContractHotelRateVO's
            # own docstring already documents for rates in general.
            if _hp_all_windows_entirely_past(date_ranges_data):
                season_actions.append({"season_name": season_name, "action": "skipped_past",
                                        "matched_season_id": None})
                continue
            existing_season = hotel_matcher.match_season_to_existing(season_name, date_ranges_data, existing_seasons)
            if existing_season and existing_season.get("id") is not None:
                matched_existing_season_ids.add(existing_season["id"])

            # Pass 1: collect per-room intermediate data (prices, caps, units) without
            # building VOs yet - we need all rooms' final distribution sets before we can
            # do the cross-room union fill in pass 2 below.
            _room_intermediates = []
            for rp_data in (season_data or {}).get("room_prices") or []:
                room_name = (rp_data or {}).get("room_name")
                provider_room_code = room_name_to_provider_code.get(room_name)
                if not provider_room_code:
                    continue
                _room_stated_cap = _safe_int(room_name_to_max_occupancy.get(room_name), fallback=None) \
                    if room_name_to_max_occupancy.get(room_name) not in (None, "") else None
                _room_cap = min(_MAX_OCCUPANCY_PAX, _room_stated_cap) \
                    if _room_stated_cap is not None and _room_stated_cap > 0 else _MAX_OCCUPANCY_PAX
                distribution_prices_data = _clip_distributions_to_pax_cap_priced(
                    (rp_data or {}).get("distribution_prices") or [], max_cap=_room_cap)
                # CONFIRMED REAL BUG (2026-09-11, HRG-H1): Travel Compositor rejects the whole
                # rate if this room allows an occupancy combo (its own `distributions`) that has
                # no price at all here - fill any gap safely (same total-pax price) before it
                # ever reaches the API; anything that can't be safely filled blocks this rate
                # with a clear, editable message instead of Travel Compositor's raw exception.
                allowed_distributions = _clip_distributions_to_pax_cap(
                    room_name_to_distributions.get(room_name) or [], max_cap=_room_cap)
                distribution_prices_data, still_missing, fill_notes = _fill_missing_distribution_prices(
                    distribution_prices_data, allowed_distributions)
                if fill_notes:
                    rate_warnings.append(
                        f"Season '{season_name}', room '{room_name}': filled missing price(s) for "
                        f"{', '.join(fill_notes)}.")
                if still_missing:
                    # CONFIRMED PRODUCT-OWNER RULE (2026-10-28): "if there is no price, just
                    # upload it like this" - missing combos are auto-skipped (not included in
                    # distributionPrices) rather than blocking the whole rate. The room is still
                    # sold under the combos it DOES have prices for; it simply won't be bookable
                    # for the skipped combo. A warning is surfaced so the user can see what was
                    # omitted. Note: if TC still rejects because the room's own distributions
                    # include the missing combo, add the price manually on the review screen.
                    rate_warnings.append(
                        f"Season '{season_name}', room '{room_name}': skipped "
                        f"{', '.join(still_missing)} (no price and no same-occupancy-count price "
                        f"to reuse — not included in this rate).")
                # CONFIRMED HOUSE RULE (product owner, 2026-10-02, verbatim: "if we ever have
                # numbers or prices from a document, we round up ... 35 and 10 cents ... would
                # say 36") - rounded once, here, before any of this block's several downstream
                # reads (the real distributionPrices entries below, AND the effective_base_price
                # fallback derivation that reads these same amounts) so every one of them is
                # consistently a whole-currency-unit figure, never just some of them.
                distribution_prices_data = [
                    {**p, "amount": round_up_currency(_safe_float(p.get("amount", 0)))}
                    if isinstance(p, dict) else p
                    for p in distribution_prices_data
                ]
                # CONFIRMED REAL BUG (2026-09-12, HRG-H1): Travel Compositor rejected the WHOLE
                # rate with "java.lang.IllegalArgumentException: The 'base price' of the rooms
                # cannot be zero!" even though this room uses DISTRIBUTION pricing (priced via
                # distributionPrices, not basePrice/adultPrices/childPrices at all) - basePrice
                # was always left at its schema default of 0.0 for a DISTRIBUTION-priced room
                # (see ai_extractor.py's own room_prices schema: "base_price": 0.0 is the fixed,
                # correct value there), but the server apparently validates this field is
                # non-zero regardless of price type. Fall back to a real stated price so this
                # required-but-otherwise-unused field is never literally zero: prefer the room's
                # own single-occupancy (1 adult, 0 children) distribution price if stated,
                # otherwise the lowest positive distribution price available. distributionPrices
                # remains what actually prices the room for every occupancy - this fallback only
                # satisfies the separate basePrice validation.
                stated_base_price = round_up_currency(_safe_float((rp_data or {}).get("base_price", 0)))
                if stated_base_price:
                    effective_base_price = stated_base_price
                else:
                    single_occ_amount = next(
                        (_safe_float(p.get("amount", 0)) for p in distribution_prices_data
                         if _safe_int(p.get("adults", 1), fallback=1) == 1
                         and _safe_int(p.get("children", 0)) == 0
                         and _safe_float(p.get("amount", 0)) > 0), None)
                    if single_occ_amount is not None:
                        effective_base_price = single_occ_amount
                    else:
                        positive_amounts = [_safe_float(p.get("amount", 0)) for p in distribution_prices_data
                                             if _safe_float(p.get("amount", 0)) > 0]
                        effective_base_price = min(positive_amounts) if positive_amounts else 0
                _hp_stated_units_quota = _safe_int((rp_data or {}).get("units_quota", 20), fallback=20)
                _hp_stated_units_on_request = _safe_int((rp_data or {}).get("units_on_request", 0), fallback=0)
                if not existing_hotel_snapshot:
                    # CONFIRMED PRODUCT-OWNER RULE (2026-09-16): "all hotel creation must be
                    # start with on request at the beginning. no hotel room shall be on free
                    # sale" - a brand-new hotel (existing_hotel_snapshot is falsy - this call IS
                    # the creation) starts with every room fully on-request, never any guaranteed
                    # free-sale allotment, no matter what quota the document itself states.
                    # Releasing rooms to free sale is a deliberate later step in Travel
                    # Compositor's back office, not something a first contract upload should do
                    # automatically. The total room count still carries over from the document
                    # (its stated units_quota plus any units_on_request it already listed, or the
                    # 20/0 fallback) - only WHICH bucket (quota vs on-request) it sits in flips.
                    # An UPDATE to an already-existing hotel (existing_hotel_snapshot present)
                    # keeps the document's own quota/on-request split untouched - this rule is
                    # about hotel CREATION specifically, not every later price refresh.
                    _hp_units_quota = 0
                    _hp_units_on_request = _hp_stated_units_quota + _hp_stated_units_on_request
                else:
                    _hp_units_quota = _hp_stated_units_quota
                    _hp_units_on_request = _hp_stated_units_on_request
                _room_intermediates.append({
                    "rp_data": rp_data,
                    "room_name": room_name,
                    "provider_room_code": provider_room_code,
                    "distribution_prices_data": distribution_prices_data,
                    "effective_base_price": effective_base_price,
                    "hp_units_quota": _hp_units_quota,
                    "hp_units_on_request": _hp_units_on_request,
                })

            # Pass 2: cross-room distribution union fill.
            # CONFIRMED REAL BUG (2026-10-28, Six Senses Zil Pasyon): TC validates rates at
            # the SEASON level - if ANY room in a season is priced for combo X (e.g. 2+2,
            # 3+1), TC requires EVERY room in that season to have a price for X, even rooms
            # that physically don't allow that occupancy (e.g. Hideaway Pool Villa max 3 pax).
            # Without this second pass, rooms with a smaller distribution set get TC's
            # cryptic "Room price missing for distributions: 2 Ad. + 2 Ch., 3 Ad. + 1 Ch."
            # The fix: collect the union of all (adults, children) combos that appear across
            # all rooms in this season, then fill any room missing one of those combos using
            # the same total-pax price rule already used above. If no same-total-pax price
            # exists, the combo lands in missing_price_notes and blocks the rate with a clear
            # editable message rather than a raw TC exception.
            _all_season_combos = set()
            for _ri in _room_intermediates:
                for _p in _ri["distribution_prices_data"]:
                    if isinstance(_p, dict) and _safe_float(_p.get("amount", 0)) > 0:
                        _all_season_combos.add((
                            _safe_int(_p.get("adults", 1), fallback=1),
                            _safe_int(_p.get("children", 0)),
                        ))
            for _ri in _room_intermediates:
                _have = {
                    (_safe_int(_p.get("adults", 1), fallback=1), _safe_int(_p.get("children", 0)))
                    for _p in _ri["distribution_prices_data"]
                    if isinstance(_p, dict) and _safe_float(_p.get("amount", 0)) > 0
                }
                _extra = [{"adults": a, "children": c}
                          for a, c in sorted(_all_season_combos - _have)]
                if _extra:
                    _dpd2, _sm2, _fn2 = _fill_missing_distribution_prices(
                        _ri["distribution_prices_data"], _extra)
                    if _fn2:
                        rate_warnings.append(
                            f"Season '{season_name}', room '{_ri['room_name']}': cross-room fill "
                            f"added price(s) required by other rooms in this season: "
                            f"{', '.join(_fn2)}.")
                    if _sm2:
                        # CONFIRMED PRODUCT-OWNER RULE (2026-10-28): auto-skip missing cross-room
                        # combos rather than blocking. The combo won't be in distributionPrices.
                        # If TC rejects because it still requires cross-room parity, add the price
                        # manually on the review screen.
                        rate_warnings.append(
                            f"Season '{season_name}', room '{_ri['room_name']}': cross-room combos "
                            f"{', '.join(_sm2)} auto-skipped (other rooms in this season use "
                            f"{'that combo' if len(_sm2) == 1 else 'those combos'} but no same-"
                            f"occupancy-count price exists for this room — not included in this rate).")
                    _ri["distribution_prices_data"] = _dpd2

            # Pass 3: build ContractHotelSeasonPricesVO objects from the filled intermediates.
            room_prices = []
            for _ri in _room_intermediates:
                room_prices.append(ContractHotelSeasonPricesVO(
                    unitsQuota=_ri["hp_units_quota"],
                    unitsOnRequest=_ri["hp_units_on_request"],
                    providerRoomCode=_ri["provider_room_code"],
                    distributionPrices=[ContractRoomDistributionPriceVO(
                        amount=_safe_float(_p.get("amount", 0)),
                        adults=_safe_int(_p.get("adults", 1), fallback=1),
                        children=_safe_int(_p.get("children", 0)),
                    ) for _p in _ri["distribution_prices_data"]],
                    basePrice=_ri["effective_base_price"],
                    adultPrices=[round_up_currency(_safe_float(p)) for p in (_ri["rp_data"] or {}).get("adult_prices") or []],
                    childPrices=[round_up_currency(_safe_float(p)) for p in (_ri["rp_data"] or {}).get("child_prices") or []],
                ))

            # CONFIRMED PRODUCT-OWNER RULE (2026-10-28): rooms with distributions but no
            # prices in this rate are auto-skipped (not included in room_prices) rather than
            # blocking the rate. TC only validates distributions for rooms that ARE in the
            # rate's room_prices, so omitting the room entirely is safe. A warning surfaces
            # what was skipped so the user can add prices later if needed.
            priced_room_names = {(rp_data or {}).get("room_name")
                                 for rp_data in (season_data or {}).get("room_prices") or []
                                 if isinstance(rp_data, dict)}
            for _rn, _rd in (room_name_to_distributions or {}).items():
                if not _rn or _rn in priced_room_names:
                    continue
                if not room_name_to_provider_code.get(_rn):
                    continue
                _rsc = _safe_int(room_name_to_max_occupancy.get(_rn), fallback=None) \
                    if room_name_to_max_occupancy.get(_rn) not in (None, "") else None
                _rc = min(_MAX_OCCUPANCY_PAX, _rsc) if _rsc and _rsc > 0 else _MAX_OCCUPANCY_PAX
                _cd = _clip_distributions_to_pax_cap(_rd or [], max_cap=_rc)
                if not _cd:
                    continue
                _combos = ", ".join(
                    f"{_safe_int(d.get('adults', 1), fallback=1)} Ad. + "
                    f"{_safe_int(d.get('children', 0))} Ch."
                    for d in _cd if isinstance(d, dict))
                rate_warnings.append(
                    f"Season '{season_name}', room '{_rn}' auto-skipped from this rate "
                    f"(has distributions [{_combos}] but no prices were provided — not "
                    f"included in this rate; add prices on the review screen to sell it here).")

            season_meal_plans = [_build_meal_plan_payload(mp) for mp in (season_data or {}).get("meal_plans") or []]

            season_payloads.append(ContractHotelSeasonVO(
                id=(existing_season or {}).get("id"),
                name=season_name,
                dateRanges=[LocalDateRangeVO(start=w["start"], end=w["end"]) for w in date_ranges_data],
                mealPlans=season_meal_plans,
                seasonRoomPrices=room_prices,
                # Same NullPointerException-on-null fix as the rate/offer/supplement releaseDays
                # below (product owner, 2026-09-16, Four Seasons Resort Seychelles) - default 0
                # rather than None, never send it unset.
                releaseDays=_safe_int((season_data or {}).get("release_days", 0), fallback=0),
                minimumStay=_safe_int((season_data or {}).get("minimum_stay", 1), fallback=1),
                maximumStay=(season_data or {}).get("maximum_stay"),
                priceType=_map_price_type((season_data or {}).get("price_type")),
            ))
            season_actions.append({
                "season_name": season_name,
                "action": "update" if existing_season else "create",
                "matched_season_id": (existing_season or {}).get("id"),
            })

        # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01, was builder.py:4294-4305): a rate
        # UPDATE (PUT) is a full-body replace - any live season/offer/supplement/stop-sale this
        # rate currently has, that the fresh document simply doesn't restate (a Winter-only
        # update naturally says nothing about the already-live Summer season, an unrelated
        # linked offer, an unrelated supplement, an existing Christmas blackout), used to vanish
        # from the published rate entirely. Verified real example: a Winter-only update wiped
        # live Summer pricing, a linked offer, a supplement, and a Christmas blackout. This is
        # a different failure than the "no deletion needed" rule in this function's own
        # docstring - that rule is about not needing to actively purge something that will
        # self-expire by date; it was never meant to justify dropping something still-live and
        # still-valid just because this particular document update didn't mention it. Every
        # existing season not matched above, and every existing offer/supplement/stop-sale not
        # already present in this run's own fresh data, is carried forward unchanged - the same
        # "don't destroy what a partial update didn't restate" pattern this codebase already
        # applies elsewhere (hotel room/meal-plan carry-forward, Transfer/Transport's
        # _locked_on_update).
        for existing_season in existing_seasons:
            if not isinstance(existing_season, dict):
                continue
            existing_id = existing_season.get("id")
            if existing_id is not None and existing_id in matched_existing_season_ids:
                continue
            try:
                season_payloads.append(ContractHotelSeasonVO(**existing_season))
                season_actions.append({
                    "season_name": existing_season.get("name") or "Season",
                    "action": "carried_forward_unchanged",
                    "matched_season_id": existing_id,
                })
            except (ValidationError, ValueError, TypeError):
                # An existing season Travel Compositor itself returned should always parse
                # against its own confirmed shape - but if the live record ever carries a field
                # this schema doesn't expect, skip it rather than crash the whole rate build;
                # the season simply doesn't get carried forward this run, matching the previous
                # (bugged) behavior rather than making anything worse.
                pass

        # Only link offers/supplements the current document explicitly names — do NOT carry
        # forward old codes from the existing rate. Old links accumulate duplicates across
        # re-publishes as offer names drift slightly between document versions.
        offer_codes = list(dict.fromkeys(c for c in (offer_name_to_provider_code.get(n) for n in (rate_data or {}).get("offer_names") or []) if c))
        supplement_codes = list(dict.fromkeys(c for c in (supplement_name_to_provider_code.get(n) for n in (rate_data or {}).get("supplement_names") or []) if c))

        stop_sales_payloads = []
        _fresh_stop_sale_room_names = set()
        for ss_data in (rate_data or {}).get("stop_sales") or []:
            room_name = (ss_data or {}).get("room_name")
            ss_ranges = [w for w in (ss_data or {}).get("date_ranges") or [] if isinstance(w, dict) and w.get("start") and w.get("end")]
            if not room_name or not ss_ranges:
                continue
            _fresh_stop_sale_room_names.add(room_name)
            stop_sales_payloads.append(ContractHotelRoomStopSalesVO(
                roomName=room_name,
                stopSales=[LocalDateRangeVO(start=w["start"], end=w["end"]) for w in ss_ranges],
            ))
        # Carry forward any existing stop-sale this document's own extraction didn't restate for
        # that room - see the carry-forward note above (verified real example: an existing
        # Christmas blackout silently disappeared on an unrelated update before this fix).
        for existing_ss in (existing_rate or {}).get("stopSales") or []:
            if not isinstance(existing_ss, dict):
                continue
            existing_room_name = existing_ss.get("roomName")
            if not existing_room_name or existing_room_name in _fresh_stop_sale_room_names:
                continue
            try:
                stop_sales_payloads.append(ContractHotelRoomStopSalesVO(**existing_ss))
            except (ValidationError, ValueError, TypeError):
                pass

        booking_windows_data = [w for w in (rate_data or {}).get("booking_windows") or [] if isinstance(w, dict) and w.get("start") and w.get("end")]

        rate_kwargs = dict(
            id=(existing_rate or {}).get("id"),
            name=rate_name,
            bookingWindows=[LocalDateRangeVO(start=w["start"], end=w["end"]) for w in booking_windows_data],
            seasons=season_payloads,
            offers=offer_codes,
            supplements=supplement_codes,
            stopSales=stop_sales_payloads,
            # CONFIRMED REAL BUG (product owner, 2026-09-16, Four Seasons Resort Seychelles at
            # Desroches Island - "Standard Rates"): "java.lang.NullPointerException: Cannot
            # invoke "java.lang.Integer.intValue()" because the return value of
            # "...getReleaseDays()" is null" - THIS is the exact field/call site the error names.
            # Travel Compositor auto-unboxes releaseDays as a primitive int server-side, so
            # leaving it None (the common case - most documents never state a rate-level
            # release-days figure) crashed the WHOLE rate publish. Default 0 ("no release
            # delay"), never send it unset.
            releaseDays=_safe_int((rate_data or {}).get("release_days", 0), fallback=0),
            minimumStay=_safe_int((rate_data or {}).get("minimum_stay", 1), fallback=1),
            maximumStay=(rate_data or {}).get("maximum_stay"),
        )

        rate_error = None
        rate_payload = None
        if missing_price_notes:
            # CONFIRMED REAL BUG (2026-09-11, HRG-H1): Travel Compositor rejects the ENTIRE rate
            # if even one room/season combo it allows has no price and none could be safely
            # filled (see _fill_missing_distribution_prices) - block here with a clear, editable
            # message rather than let the same cryptic Java exception be the first anyone sees.
            rate_error = ("Missing room price(s) for " + str(len(missing_price_notes)) +
                          " combo(s): " + " ".join(missing_price_notes))
        else:
            try:
                rate = ContractHotelRateVO(**rate_kwargs)
                rate_payload = rate.dict()
            except ValidationError as e:
                rate_error = str(e)
            except (ValueError, TypeError) as e:
                rate_error = f"Couldn't build rate '{rate_name}' - {e}"

        # CONFIRMED PRODUCT-OWNER RULE (2026-09-16): "when rechecking the current price data, we
        # only must upload/change the information that really was detected as change. Not
        # everything needs a complete update." - see _hotel_rate_payload_unchanged's own
        # docstring. Only reachable for an "update" (existing_rate present, rate_payload built
        # cleanly) - a "create" always has something genuinely new to send, by definition.
        rate_action = "update" if existing_rate else "create"
        if rate_action == "update" and _hotel_rate_payload_unchanged(rate_payload, existing_rate):
            rate_action = "unchanged"

        results.append({
            "rate_payload": rate_payload,
            "rate_error": rate_error,
            "rate_warnings": rate_warnings,
            # CONFIRMED BUG FIX (full-app audit HIGH, 2026-09-01): rate_name is now always
            # present (even when rate_payload is None because the build failed) - the caller
            # used to reach into rate_payload for the name to report a build failure, and
            # rate_payload is None on exactly the failure path that needs a name, raising
            # 'NoneType' object has no attribute 'get' instead of showing which rate broke.
            "rate_name": rate_name,
            "action": rate_action,
            "matched_rate_id": (existing_rate or {}).get("id"),
            "season_actions": season_actions,
        })

    return results
