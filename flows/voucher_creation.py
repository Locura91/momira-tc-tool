"""
flows/voucher_creation.py — Voucher creation for transfers, transports, and excursions/tickets.

The user enters a booking number (BNR-xxxx), the tool fetches the booking from TC API,
extracts services, and lets the user generate a clean, modern, printable voucher
(no prices displayed). Per-product-type fields, emergency phone, Momira logo.
"""
import base64
import io
import json
import os
import re
import uuid
import streamlit as st
from datetime import datetime, time as dt_time
from typing import Any, Dict, List

MODULE_BUILD = "2026-12-16-flight-voucher"

# ---------------------------------------------------------------------------
# Momira logo as base64 data URI (embedded so voucher HTML is self-contained)
# ---------------------------------------------------------------------------
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static")
_LOGO_PATH = os.path.join(_STATIC_DIR, "momira-logo-new.png")
_DERTOUR_LOGO_PATH = os.path.join(_STATIC_DIR, "dertour-logo.jpg")
_AIRLINES_PATH = os.path.join(_STATIC_DIR, "airlines.json")

_AIRLINES_CACHE: dict = {}

def _get_airlines() -> dict:
    """Load airlines.json into a dict keyed by IATA code (lazy, cached)."""
    if not _AIRLINES_CACHE:
        try:
            with open(_AIRLINES_PATH, "r", encoding="utf-8") as f:
                for entry in json.load(f):
                    code = (entry.get("iata") or "").upper().strip()
                    if code:
                        _AIRLINES_CACHE[code] = entry
        except Exception:
            pass
    return _AIRLINES_CACHE

def _lookup_airline(iata_or_name: str) -> dict:
    """Find airline by IATA code or partial name match. Returns dict with urls or empty."""
    airlines = _get_airlines()
    code = (iata_or_name or "").upper().strip()
    if code in airlines:
        return airlines[code]
    # Try extracting IATA from flight number like "DE2135" or "DE 2135"
    m = re.match(r'^([A-Z]{2})\s*\d', code)
    if m and m.group(1) in airlines:
        return airlines[m.group(1)]
    # Partial name match
    needle = (iata_or_name or "").lower().strip()
    if needle:
        for a in airlines.values():
            if needle in (a.get("name") or "").lower():
                return a
    return {}

def _logo_data_uri() -> str:
    for path, mime in [(_LOGO_PATH, "image/png"),
                       (os.path.join(_STATIC_DIR, "momira-logo-new.jpg"), "image/jpeg")]:
        try:
            with open(path, "rb") as f:
                return f"data:{mime};base64," + base64.b64encode(f.read()).decode()
        except Exception:
            continue
    return ""

def _dertour_logo_data_uri() -> str:
    for path, mime in [(_DERTOUR_LOGO_PATH, "image/jpeg"),
                       (os.path.join(_STATIC_DIR, "dertour-logo.svg"), "image/svg+xml")]:
        try:
            with open(path, "rb") as f:
                return f"data:{mime};base64," + base64.b64encode(f.read()).decode()
        except Exception:
            continue
    return ""

def _is_dertour_reseller(reseller: str) -> bool:
    r = reseller.lower()
    return "dertour" in r or "der tour" in r or "der touristik" in r


def _shorten_reseller_name(reseller: str) -> str:
    if not reseller:
        return reseller
    r = reseller.strip()
    r = re.sub(r'\s+Deutschland\s+GmbH\b', '', r, flags=re.IGNORECASE).strip()
    r = re.sub(r'\s+GmbH\b', '', r, flags=re.IGNORECASE).strip()
    return r


# ---------------------------------------------------------------------------
# Booking data extraction
# ---------------------------------------------------------------------------

def _extract_transfers(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    raw_list = (booking.get("transferservice") or booking.get("transferService") or [])
    for svc in raw_list:
        from_place = svc.get("fromPlace") or {}
        to_place = svc.get("toPlace") or {}
        start_dt = svc.get("startDate") or svc.get("endDate") or ""
        date_part = start_dt[:10] if start_dt else ""
        time_part = start_dt[11:16] if len(start_dt) > 11 else ""
        transfer_type = svc.get("transferType") or ""
        raw_flight = svc.get("flightNumber") or ""
        airline = ""
        flight_num = raw_flight
        if raw_flight and len(raw_flight) >= 3:
            i = 0
            while i < len(raw_flight) and raw_flight[i].isalpha():
                i += 1
            if i >= 2:
                airline = raw_flight[:i]
                flight_num = raw_flight[i:]
        is_outbound = transfer_type.upper() == "OUT"
        is_inbound = transfer_type.upper() == "IN"
        if is_outbound:
            flight_time = time_part
            pickup_time = ""          # unknown — human must fill in
            direction = "outbound"
        elif is_inbound:
            flight_time = time_part   # arrival time = pickup time
            pickup_time = time_part   # same value, pre-filled
            direction = "inbound"
        else:
            flight_time = ""
            pickup_time = time_part
            direction = ""
        raw_remarks = svc.get("remarks") or []
        if isinstance(raw_remarks, list):
            remarks_str = "\n".join(str(r) for r in raw_remarks if r)
        else:
            remarks_str = str(raw_remarks or "")
        accomm = ""
        hub = ""
        from_type = from_place.get("type", "")
        to_type = to_place.get("type", "")
        if from_type == "HOTEL":
            accomm = from_place.get("name", "")
            hub = to_place.get("name", "")
        elif to_type == "HOTEL":
            accomm = to_place.get("name", "")
            hub = from_place.get("name", "")
        else:
            hub = from_place.get("name", "") or to_place.get("name", "")
        _t_prov = svc.get("providerDescription") or svc.get("operatorProvider") or ""
        _t_is_supplier = _is_momira_supplier(svc)
        results.append({
            "type": "Transfer",
            "name": svc.get("name") or "",
            "date": date_part,
            "pickup_location": from_place.get("name", ""),
            "dropoff_location": to_place.get("name", ""),
            "pickup_time": pickup_time,
            "vehicle_type": svc.get("vehicleType") or "",
            "supplier": svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or "",
            "remarks": remarks_str,
            "flight_number": flight_num,
            "airline": airline,
            "flight_time": flight_time,
            "accommodation": accomm,
            "hub": hub,
            "direction": direction,
            "provider": "" if _t_is_supplier else _t_prov,
            "provider_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "description": _t_prov,
            "transfer_type": transfer_type,
            "service_type": svc.get("serviceType") or "",
            "status": svc.get("status") or "",
            "supplier_id": svc.get("supplierId") or "",
            "is_marketplace": "MARKETPLACE" in (svc.get("provider") or "").upper(),
            "_raw": svc,
        })
    manual = booking.get("manualServices") or {}
    for svc in manual.get("transfer") or []:
        start_date = svc.get("startDate") or ""
        date_part = start_date[:10] if start_date else ""
        dep_hour = (svc.get("departureHour") or "")[:5]
        arr_hour = (svc.get("arrivalHour") or "")[:5]
        results.append({
            "type": "Transfer",
            "name": _strip_html(svc.get("voucherDescription") or "") or svc.get("name") or svc.get("description") or "",
            "date": date_part or svc.get("date") or "",
            "pickup_location": svc.get("origin") or svc.get("pickupLocation") or "",
            "dropoff_location": svc.get("destination") or svc.get("dropoffLocation") or "",
            "pickup_time": dep_hour or svc.get("pickupTime") or "",
            "flight_time": arr_hour,
            "vehicle_type": svc.get("vehicleType") or "",
            "service_type": svc.get("serviceType") or svc.get("transferType") or "",
            "supplier": svc.get("providerName") or svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or "",
            "remarks": _strip_html(str(svc.get("remarks") or "")),
            "flight_number": svc.get("flightNumber") or "",
            "airline": svc.get("airline") or "",
            "flight_arrival_time": arr_hour,
            "accommodation": "",
            "accommodation_address": "",
            "description": svc.get("description") or "",
            "voucher_description": _strip_html(svc.get("voucherDescription") or ""),
            "is_marketplace": False,
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    return results


def _extract_transports(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    for svc in booking.get("transportservice") or booking.get("transportService") or []:
        segments = svc.get("segment") or []
        # Baggage/cabin can sit on the segment or on the service level
        svc_baggage = svc.get("baggageAllowance") or ""
        svc_baggage_type = svc.get("baggageAllowanceType") or ""
        svc_cabin = svc.get("cabinClassType") or svc.get("cabinClass") or ""
        svc_option_name = svc.get("optionName") or svc.get("option") or ""
        for seg in segments:
            baggage = seg.get("baggageAllowance") or svc_baggage
            baggage_type = seg.get("baggageAllowanceType") or svc_baggage_type
            cabin = seg.get("cabinClassType") or seg.get("cabinClass") or svc_cabin
            _fn = seg.get("flightNumber") or seg.get("transportNumber") or ""
            _airline_from_fn = ""
            if _fn:
                _m = re.match(r'^([A-Z]{2})', _fn.strip().upper())
                if _m:
                    _airline_from_fn = _m.group(1)
            _dep_code = seg.get("departureAirport") or ""
            _dep_name = seg.get("departureAirportName") or _dep_code
            _arr_code = seg.get("arrivalAirport") or ""
            _arr_name = seg.get("arrivalAirportName") or _arr_code
            if _dep_code and _dep_code.upper() not in _dep_name.upper():
                _dep_name = f"({_dep_code}) {_dep_name}" if _dep_name else _dep_code
            if _arr_code and _arr_code.upper() not in _arr_name.upper():
                _arr_name = f"({_arr_code}) {_arr_name}" if _arr_name else _arr_code
            results.append({
                "type": "Transport",
                "name": svc.get("name") or svc.get("transportName") or "",
                "description": svc.get("description") or "",
                "date": seg.get("departureDate") or svc.get("date") or "",
                "departure_location": _dep_name,
                "arrival_location": _arr_name,
                "departure_time": seg.get("departureTime") or seg.get("departureDate") or "",
                "arrival_time": seg.get("arrivalTime") or "",
                "flight_number": _fn,
                "airline": _airline_from_fn or seg.get("airline") or seg.get("carrier") or "",
                "baggage_allowance": str(baggage),
                "baggage_type": str(baggage_type),
                "cabin_class": str(cabin),
                "option_name": svc_option_name,
                "supplier": svc.get("supplierName") or svc.get("supplier") or "",
                "supplier_ref": svc.get("bookingReference") or svc.get("providerBookingReference") or "",
                "remarks": _strip_html(svc.get("remarks") or ""),
                "supplier_id": svc.get("supplierId") or "",
                "_raw": svc,
            })
        if not segments:
            results.append({
                "type": "Transport",
                "name": svc.get("name") or "",
                "description": svc.get("description") or "",
                "date": svc.get("date") or "",
                "departure_location": "",
                "arrival_location": "",
                "departure_time": "",
                "arrival_time": "",
                "flight_number": "",
                "airline": "",
                "baggage_allowance": str(svc_baggage),
                "baggage_type": str(svc_baggage_type),
                "cabin_class": str(svc_cabin),
                "option_name": svc_option_name,
                "supplier": svc.get("supplierName") or "",
                "supplier_ref": svc.get("bookingReference") or "",
                "remarks": _strip_html(svc.get("remarks") or ""),
                "supplier_id": svc.get("supplierId") or "",
                "_raw": svc,
            })
    manual = booking.get("manualServices") or {}
    for svc in manual.get("transport") or []:
        start_date = svc.get("startDate") or ""
        date_part = start_date[:10] if start_date else ""
        dep_hour = (svc.get("departureHour") or "")[:5]
        arr_hour = (svc.get("arrivalHour") or "")[:5]
        results.append({
            "type": "Transport",
            "name": _strip_html(svc.get("voucherDescription") or "") or svc.get("name") or svc.get("description") or "",
            "description": svc.get("description") or "",
            "date": date_part or svc.get("date") or "",
            "departure_location": svc.get("origin") or "",
            "arrival_location": svc.get("destination") or "",
            "departure_time": dep_hour,
            "arrival_time": arr_hour,
            "flight_number": svc.get("flightNumber") or "",
            "airline": svc.get("company") or svc.get("providerName") or "",
            "baggage_allowance": "",
            "baggage_type": "",
            "cabin_class": "",
            "option_name": "",
            "supplier": svc.get("providerName") or svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or svc.get("pnr") or "",
            "remarks": _strip_html(svc.get("remarks") or ""),
            "voucher_description": _strip_html(svc.get("voucherDescription") or ""),
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    return results


def _extract_tickets(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    raw_list = (booking.get("ticketservice") or booking.get("ticketService")
                or booking.get("ticketServices") or booking.get("ticket") or [])
    for svc in raw_list:
        _tk_prov = svc.get("providerDescription") or svc.get("operatorProvider") or ""
        _tk_is_supplier = _is_momira_supplier(svc)
        _tk_name = (svc.get("name") or svc.get("ticketName")
                    or _strip_html(svc.get("voucherDescription") or "")
                    or svc.get("productName") or "")
        _tk_date = (svc.get("date") or svc.get("serviceDate")
                    or svc.get("startDate") or svc.get("travelDate") or "")
        if _tk_date and len(str(_tk_date)) > 10:
            _tk_date = str(_tk_date)[:10]
        results.append({
            "type": "Excursion / Ticket",
            "name": _tk_name,
            "description": svc.get("description") or svc.get("voucherDescription") or "",
            "date": _tk_date,
            "meeting_point": svc.get("pickupLocation") or svc.get("meetingPoint") or svc.get("pickupDescription") or "",
            "start_time": svc.get("pickupTime") or svc.get("time") or svc.get("startTime") or svc.get("serviceTime") or "",
            "duration": svc.get("duration") or "",
            "language": svc.get("language") or "",
            "inclusions": svc.get("inclusions") or svc.get("included") or "",
            "exclusions": svc.get("exclusions") or svc.get("excluded") or "",
            "supplier": svc.get("supplierName") or svc.get("supplier") or "",
            "supplier_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "provider": "" if _tk_is_supplier else _tk_prov,
            "provider_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": _strip_html(svc.get("remarks") or svc.get("notes") or ""),
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    manual = booking.get("manualServices") or {}
    for svc in manual.get("ticket") or []:
        results.append({
            "type": "Excursion / Ticket",
            "name": _strip_html(svc.get("voucherDescription") or "") or svc.get("name") or svc.get("description") or "",
            "description": svc.get("description") or "",
            "date": svc.get("date") or "",
            "meeting_point": svc.get("meetingPoint") or "",
            "start_time": svc.get("time") or "",
            "duration": svc.get("duration") or "",
            "language": svc.get("language") or "",
            "inclusions": svc.get("inclusions") or "",
            "exclusions": svc.get("exclusions") or "",
            "supplier": svc.get("providerName") or svc.get("supplierName") or "",
            "supplier_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": _strip_html(svc.get("remarks") or ""),
            "voucher_description": _strip_html(svc.get("voucherDescription") or ""),
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    return results


def _find_supplier_id(booking: Dict[str, Any], services: List[Dict[str, Any]]) -> str:
    """Extract the numeric supplier ID from the booking or its services."""
    for svc in services:
        sid = svc.get("supplier_id", "")
        if sid:
            return str(sid)
    for key in ["transferservice", "transportservice", "ticketservice"]:
        for svc in booking.get(key) or []:
            sid = svc.get("supplierId") or ""
            if sid:
                return str(sid)
    return ""


def _extract_hotels(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    for svc in booking.get("hotelservice") or booking.get("hotelService") or []:
        start_date = svc.get("startDate") or ""
        end_date = svc.get("endDate") or ""
        date_part = start_date[:10] if start_date else ""
        end_part = end_date[:10] if end_date else ""
        nights = svc.get("nights") or 0
        if not nights and date_part and end_part:
            try:
                from datetime import datetime as _dt
                d1 = _dt.strptime(date_part, "%Y-%m-%d")
                d2 = _dt.strptime(end_part, "%Y-%m-%d")
                nights = (d2 - d1).days
            except Exception:
                pass
        rooms = svc.get("room") or []
        room_desc = ", ".join(r.get("roomTypeDescription") or r.get("roomDescription") or r.get("roomType") or "" for r in rooms if r.get("roomTypeDescription") or r.get("roomDescription") or r.get("roomType"))
        _prov = svc.get("operatorProvider") or svc.get("providerDescription") or ""
        _is_contract = _is_momira_supplier(svc)
        _hdata = svc.get("hotelData") or {}
        _h_addr = _hdata.get("address") or ""
        _h_phone = _hdata.get("phoneNumber") or ""
        _h_postal = _hdata.get("postalCode") or ""
        results.append({
            "type": "Accommodation",
            "name": svc.get("hotelName") or svc.get("locationName") or "",
            "date": date_part,
            "hotel_name": svc.get("hotelName") or "",
            "destination": svc.get("destinationName") or svc.get("locationName") or "",
            "hotel_address": f"{_h_addr}, {_h_postal}" if _h_addr and _h_postal else _h_addr,
            "hotel_phone": _h_phone,
            "room_type": room_desc,
            "meal_type": svc.get("mealPlan") or "",
            "category": svc.get("category") or "",
            "checkin_date": date_part,
            "checkout_date": end_part,
            "num_nights": nights if nights > 0 else 1,
            "supplier": svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or "",
            "provider": "" if _is_contract else _prov,
            "provider_ref": svc.get("providerBookingReference") or "",
            "accomm_booking_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": _strip_html("; ".join(svc.get("remarks") or []) if isinstance(svc.get("remarks"), list) else (svc.get("remarks") or "")),
            "comments": _strip_html(svc.get("commentsToAccommodation") or ""),
            "voucher_description": "",
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    return results


# ---------------------------------------------------------------------------
# DerTour flight document PDF parser
# ---------------------------------------------------------------------------
def _parse_dertour_flight_pdf(pdf_bytes: bytes) -> Dict[str, Any]:
    """Parse a DerTour flight document PDF (Booklet, Agenturrechnung, or Bestätigung).
    Returns dict with 'flights' (list of unique flight dicts), 'passengers' (list),
    'vorgangsnummer' (str), 'ticket_numbers' (list), 'pnr' (str).
    """
    import pdfplumber
    all_text = ""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            t = page.extract_text() or ""
            all_text += t + "\n"

    # Clean (cid:NNN) noise from embedded fonts before parsing
    all_text = re.sub(r'\(cid:\d+\)', '', all_text)
    # Remove lines that are now empty or only whitespace after cleaning
    all_text = re.sub(r'\n\s*\n', '\n', all_text)

    result: Dict[str, Any] = {
        "flights": [],
        "passengers": [],
        "vorgangsnummer": "",
        "ticket_numbers": [],
        "pnr": "",
    }

    # --- Vorgangsnummer ---
    m = re.search(r'(?:Vorgangsnummer|Reiseunterlagen|Agenturrechnung|Best.tigung)\s*[:.]?\s*(\d{6,12})', all_text)
    if m:
        result["vorgangsnummer"] = m.group(1)

    # --- Passengers (Herr/Frau/Kind Name DOB pattern) ---
    # Matches both "Herr Name 05.11.1996" and "1 Herr Name 30/05.11.1996 1,741.52 EUR"
    pax_pattern = re.compile(
        r'^\s*\d*\s*(Herr|Frau|Kind)\s+'
        r'([A-ZÄÖÜa-zäöüß][\w\s\-]+?)\s+'
        r'(\d{1,2}/)?(\d{2}\.\d{2}\.\d{4})',
        re.MULTILINE
    )
    seen_pax = set()
    for pm in pax_pattern.finditer(all_text):
        title = pm.group(1).strip()
        name = pm.group(2).strip()
        dob = pm.group(4).strip()  # Always DD.MM.YYYY
        key = f"{title}_{name}"
        if key not in seen_pax:
            seen_pax.add(key)
            result["passengers"].append({"title": title, "name": name, "dob": dob})

    # --- Ticket numbers ---
    ticket_matches = re.findall(r'Ticketnummer\(n\):\s*([\d,\s]+)', all_text)
    all_tickets = set()
    for tm in ticket_matches:
        for t in re.findall(r'\d{10,}', tm):
            all_tickets.add(t)
    result["ticket_numbers"] = sorted(all_tickets)

    # --- PNR / Booking code ---
    pnr_match = re.search(r'(?:Flug-?/?Airline[- ]?Buchungscode|Buchungscode):\s*([A-Z0-9]{5,8})', all_text)
    if pnr_match:
        result["pnr"] = pnr_match.group(1)

    # --- Parse flights (two formats) ---
    flights_raw = []

    # Format 1: Booklet style
    # "DD.MM.YYYY Flug: 1x FROM - TO HH:MM-HH:MM (+1)"
    booklet_pattern = re.compile(
        r'(\d{2}\.\d{2}\.\d{4})\s+Flug:\s*\d+x\s+'
        r'(.+?)\s*-\s*(.+?)\s+'
        r'(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})\s*(\(\+\d+\))?',
        re.MULTILINE
    )
    for bm in booklet_pattern.finditer(all_text):
        pos = bm.end()
        block = all_text[pos:pos+500]
        flight_no = ""
        airline = ""
        operated_by = ""
        pnr = ""
        cabin = ""
        baggage = ""
        ticket = ""

        fn_m = re.search(r'Flugnummer/Fluggesellschaft:\s*([A-Z0-9]{2,3}\d+)\s*/\s*(.+?)(?:\n|$)', block)
        if fn_m:
            flight_no = fn_m.group(1).strip()
            airline = fn_m.group(2).strip()
        op_m = re.search(r'durchgef.hrt von:\s*(.+?)(?:\n|$)', block)
        if op_m:
            operated_by = op_m.group(1).strip()
        pnr_m = re.search(r'Buchungscode:\s*([A-Z0-9]{5,8})', block)
        if pnr_m:
            pnr = pnr_m.group(1)
        cls_m = re.search(r'Buchungsklasse:\s*(\w+)', block)
        if cls_m:
            cabin = cls_m.group(1)
        bag_m = re.search(r'Freigep.ck:\s*(?:.*?:\s*)?je\s+(.+?)(?:\n|$)', block)
        if bag_m:
            baggage = bag_m.group(1).strip()
        tk_m = re.search(r'Ticketnummer\(n\):\s*([\d,\s]+)', block)
        if tk_m:
            ticket = tk_m.group(1).strip()

        flights_raw.append({
            "date": bm.group(1),
            "from_city": bm.group(2).strip(),
            "to_city": bm.group(3).strip(),
            "departure_time": bm.group(4),
            "arrival_time": bm.group(5),
            "arrival_offset": (bm.group(6) or "").strip(),
            "flight_number": flight_no,
            "airline": airline,
            "operated_by": operated_by,
            "pnr": pnr,
            "cabin_class": cabin,
            "baggage": baggage,
            "ticket_numbers": ticket,
        })

    # Format 2: AR/KB style
    # "DD.MM.YYYY AAA BBB HH:MM HH:MM (+1)"
    if not flights_raw:
        ar_pattern = re.compile(
            r'(\d{2}\.\d{2}\.\d{4})\s+([A-Z]{3})\s+([A-Z]{3})\s+'
            r'(\d{2}:\d{2})\s+(\d{2}:\d{2})\s*(\(\+\d+\))?',
            re.MULTILINE
        )
        for am in ar_pattern.finditer(all_text):
            pos = am.end()
            block = all_text[pos:pos+800]
            flight_no = ""
            airline = ""
            operated_by = ""
            cabin = ""
            baggage = ""
            pnr = ""
            ticket = ""

            # Flight number line: "OS8734 Economy Austrian" or with "Airlines" on next line
            fn_m = re.search(r'\n\s*([A-Z]{2}\d{1,5})\s+(Economy|Business|First|Premium)\s+(.+?)(?:\n|$)', block)
            if fn_m:
                flight_no = fn_m.group(1).strip()
                cabin = fn_m.group(2).strip()
                airline = fn_m.group(3).strip()
                # Airline name may continue on next line (e.g. "Austrian\nAirlines")
                if airline.lower() in ("austrian", "bangkok", "turkish"):
                    next_line = re.search(re.escape(airline) + r'\s*\n\s*(\w+)', block)
                    if next_line:
                        airline = airline + " " + next_line.group(1)
            # "durchgeführt" or "Eurowings" after "durchgeführt"
            op_m = re.search(r'durchgef.hrt\s*(?:von)?:?\s*(.+?)(?:\n|$)', block)
            if not op_m:
                # In AR format, operated_by sometimes just appears as the airline on the line
                op_m = re.search(r'von\s*\n\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)', block)
            if op_m:
                operated_by = op_m.group(1).strip()
            bag_m = re.search(r'Freigep.ck:\s*(?:.*?:\s*)?je\s+(.+?)(?:\n|$)', block)
            if bag_m:
                baggage = bag_m.group(1).strip()
            pnr_m = re.search(r'Buchungscode:\s*([A-Z0-9]{5,8})', block)
            if pnr_m:
                pnr = pnr_m.group(1)
            tk_m = re.search(r'Ticketnummer\(n\):\s*([\d,\s]+)', block)
            if tk_m:
                ticket = tk_m.group(1).strip()

            flights_raw.append({
                "date": am.group(1),
                "from_city": am.group(2).strip(),
                "to_city": am.group(3).strip(),
                "departure_time": am.group(4),
                "arrival_time": am.group(5),
                "arrival_offset": (am.group(6) or "").strip(),
                "flight_number": flight_no,
                "airline": airline,
                "operated_by": operated_by,
                "pnr": pnr,
                "cabin_class": cabin,
                "baggage": baggage,
                "ticket_numbers": ticket,
            })

    # --- Deduplicate flights (same date + flight_number + departure_time) ---
    # Prefer entries with more data (cabin_class, baggage filled)
    best: Dict[str, Dict] = {}
    for f in flights_raw:
        key = f"{f['date']}_{f['flight_number']}_{f['departure_time']}"
        existing = best.get(key)
        if existing is None:
            best[key] = f
        else:
            # Prefer the one with more filled fields
            new_score = sum(1 for v in f.values() if v)
            old_score = sum(1 for v in existing.values() if v)
            if new_score > old_score:
                best[key] = f

    for f in best.values():
        # Convert date from DD.MM.YYYY to YYYY-MM-DD
        try:
            d = datetime.strptime(f["date"], "%d.%m.%Y")
            f["date_iso"] = d.strftime("%Y-%m-%d")
        except Exception:
            f["date_iso"] = f["date"]
        result["flights"].append(f)

    # Sort by date then departure time
    result["flights"].sort(key=lambda x: (x.get("date_iso", ""), x.get("departure_time", "")))

    return result


def _dertour_flights_to_services(parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert parsed DerTour flight data to Transport-type service dicts."""
    services = []
    pnr = parsed.get("pnr", "")
    vorgangsnummer = parsed.get("vorgangsnummer", "")
    tickets = ", ".join(parsed.get("ticket_numbers", []))

    for f in parsed.get("flights", []):
        airline_code = ""
        fn = f.get("flight_number", "")
        if fn:
            m = re.match(r'^([A-Z]{2})', fn)
            if m:
                airline_code = m.group(1)

        airline_display = airline_code or f.get("airline", "")
        operated = f.get("operated_by", "")
        name_parts = [f.get("from_city", ""), f.get("to_city", "")]
        name = " \u2013 ".join(p for p in name_parts if p)
        if fn:
            name = f"{fn} {name}"

        arrival_str = f.get("arrival_time", "")
        if f.get("arrival_offset"):
            arrival_str += f" {f['arrival_offset']}"

        services.append({
            "type": "Flight",
            "name": name,
            "description": "",
            "date": f.get("date_iso", ""),
            "departure_location": f.get("from_city", ""),
            "arrival_location": f.get("to_city", ""),
            "departure_time": f.get("departure_time", ""),
            "arrival_time": arrival_str,
            "flight_number": fn,
            "airline": airline_display,
            "airline_code": airline_code,
            "operated_by": operated,
            "baggage_allowance": re.sub(r'\s*(online|einchecken|reservieren|Hier).*$', '', f.get("baggage", ""), flags=re.IGNORECASE).strip(),
            "baggage_type": "",
            "cabin_class": f.get("cabin_class", ""),
            "option_name": "",
            "supplier": "",
            "supplier_ref": pnr,
            "ticket_numbers": f.get("ticket_numbers", "") or tickets,
            "remarks": "",
            "supplier_id": "",
            "_raw": {},
            "_from_flight_doc": True,
            "booking_ref": vorgangsnummer,
            "pnr_code": pnr,
        })
    return services


def _clean_text(text: str) -> str:
    """Fix common encoding artifacts in TC API text fields."""
    if not text:
        return text
    import html as _html_mod
    text = _html_mod.unescape(text)
    text = text.replace("\u2192", " \u2013 ")  # → to –
    text = text.replace("\u2794", " \u2013 ")  # ➔ to –
    text = text.replace("\u279c", " \u2013 ")  # ➜ to –
    text = text.replace("  ", " ")
    return text.strip()


def _extract_all_services(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    all_svcs = []
    all_svcs.extend(_extract_transfers(booking))
    all_svcs.extend(_extract_transports(booking))
    all_svcs.extend(_extract_hotels(booking))
    all_svcs.extend(_extract_tickets(booking))
    all_svcs.extend(_extract_manual_hotel(booking))
    all_svcs.extend(_extract_manual_other(booking))
    for svc in all_svcs:
        for k in ("name", "hotel_name", "pickup_location", "dropoff_location",
                   "departure_location", "arrival_location", "airline"):
            if svc.get(k):
                svc[k] = _clean_text(svc[k])
    return all_svcs


def _extract_manual_hotel(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    manual = booking.get("manualServices") or {}
    for svc in manual.get("hotel") or manual.get("accommodation") or []:
        start_date = svc.get("startDate") or ""
        end_date = svc.get("endDate") or ""
        date_part = start_date[:10] if start_date else ""
        end_part = end_date[:10] if end_date else ""
        nights = 0
        if date_part and end_part:
            try:
                from datetime import datetime as _dt
                d1 = _dt.strptime(date_part, "%Y-%m-%d")
                d2 = _dt.strptime(end_part, "%Y-%m-%d")
                nights = (d2 - d1).days
            except Exception:
                pass
        _hdata = svc.get("hotelData") or {}
        _h_addr = _hdata.get("address") or svc.get("address") or ""
        _h_phone = _hdata.get("phoneNumber") or svc.get("phoneNumber") or ""
        _h_postal = _hdata.get("postalCode") or svc.get("postalCode") or ""
        rooms = svc.get("room") or []
        room_desc = ""
        if isinstance(rooms, list):
            room_desc = ", ".join(r.get("roomTypeDescription") or r.get("roomType") or "" for r in rooms if isinstance(r, dict))
        elif isinstance(rooms, str):
            room_desc = rooms
        room_desc = room_desc or svc.get("roomType") or svc.get("roomDescription") or ""
        _is_contract = _is_momira_supplier(svc)
        _prov = svc.get("operatorProvider") or svc.get("providerDescription") or ""
        results.append({
            "type": "Accommodation",
            "name": svc.get("hotelName") or svc.get("locationName") or svc.get("name") or svc.get("description") or "",
            "date": date_part,
            "hotel_name": svc.get("hotelName") or svc.get("locationName") or svc.get("name") or "",
            "destination": svc.get("destination") or svc.get("destinationName") or "",
            "hotel_address": f"{_h_addr}, {_h_postal}" if _h_addr and _h_postal else _h_addr,
            "hotel_phone": _h_phone,
            "room_type": room_desc,
            "meal_type": svc.get("mealPlan") or svc.get("mealType") or svc.get("board") or "",
            "category": svc.get("category") or "",
            "hotel_supplier_ref": svc.get("providerBookingReference") or "",
            "accomm_booking_ref": svc.get("bookingReference") or svc.get("providerBookingReference") or "",
            "checkin_date": date_part,
            "checkout_date": end_part,
            "num_nights": nights if nights > 0 else 1,
            "supplier": svc.get("providerName") or svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or "",
            "provider": "" if _is_contract else _prov,
            "provider_ref": svc.get("providerBookingReference") or "",
            "remarks": _strip_html(svc.get("remarks") or ""),
            "comments": _strip_html(svc.get("commentsToAccommodation") or svc.get("comments") or ""),
            "description": svc.get("description") or "",
            "voucher_description": _strip_html(svc.get("voucherDescription") or ""),
            "hotel_website": svc.get("hotelWebsite") or svc.get("website") or "",
            "supplier_id": svc.get("supplierId") or "",
            "_raw": svc,
        })
    return results


def _extract_manual_other(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract unknown manual service types as generic Excursion/Ticket."""
    results = []
    manual = booking.get("manualServices") or {}
    known_keys = {"transfer", "transport", "ticket", "hotel", "accommodation"}
    for key, svc_list in manual.items():
        if key in known_keys or not isinstance(svc_list, list):
            continue
        for svc in svc_list:
            start_date = svc.get("startDate") or ""
            date_part = start_date[:10] if start_date else ""
            svc_type_raw = svc.get("type") or key
            results.append({
                "type": "Excursion / Ticket",
                "name": _strip_html(svc.get("voucherDescription") or "") or svc.get("name") or svc.get("description") or f"Manual {svc_type_raw}",
                "date": date_part or svc.get("date") or "",
                "description": svc.get("description") or "",
                "meeting_point": "",
                "start_time": (svc.get("departureHour") or "")[:5],
                "duration": "",
                "language": "",
                "inclusions": "",
                "exclusions": "",
                "supplier": svc.get("providerName") or svc.get("supplierName") or "",
                "supplier_ref": svc.get("bookingReference") or "",
                "remarks": _strip_html(svc.get("remarks") or ""),
                "voucher_description": _strip_html(svc.get("voucherDescription") or ""),
                "_manual_type": svc_type_raw,
                "_raw": svc,
            })
    return results


def _pax_info(booking: Dict[str, Any]) -> Dict[str, Any]:
    adults = booking.get("adultCount") or 0
    children = booking.get("childCount") or 0
    infants = booking.get("infantCount") or 0
    cp = booking.get("contactPerson") or {}
    contact = f"{cp.get('name', '')} {cp.get('lastName', '')}".strip() if cp else ""
    if not contact:
        contact = booking.get("contactName") or ""
    phone = cp.get("phone", "") or booking.get("contactPhone") or ""
    if cp.get("phoneCountryCode") and phone and not phone.startswith("+"):
        phone = f"{cp['phoneCountryCode']}{phone}"
    email = cp.get("email", "") or booking.get("contactEmail") or ""
    booking_date = booking.get("creationDate") or booking.get("bookingDate") or ""
    if booking_date and "T" in booking_date:
        booking_date = booking_date[:10]
    passengers = []  # list of dicts with full person data
    passenger_names = []  # backwards-compat list of name strings
    dist_list = booking.get("distribution") or []
    for dist in dist_list:
        for p in (dist.get("person") or []):
            name = f"{p.get('name', '')} {p.get('lastName', '')}".strip()
            if not name:
                continue
            title_raw = p.get("courtesyTitle", "") or ""
            title_map = {"MISTER": "Mr", "MRS": "Mrs", "MS": "Ms"}
            title = title_map.get(title_raw.upper(), title_raw)
            addr = p.get("address") or {}
            phone_p = p.get("phone", "") or ""
            if p.get("phoneCountryCode") and phone_p and not phone_p.startswith("+"):
                phone_p = f"{p['phoneCountryCode']}{phone_p}"
            passengers.append({
                "title": title,
                "first_name": p.get("name", ""),
                "last_name": p.get("lastName", ""),
                "phone": phone_p,
                "nationality": p.get("country", "") or p.get("countryId", ""),
                "street": addr.get("street", ""),
                "postal_code": addr.get("postCode", ""),
                "city": addr.get("city", ""),
                "birth_date": p.get("birthDate", ""),
                "age": p.get("requestedAge", ""),
            })
            passenger_names.append(name)
    if not passengers:
        for p in (booking.get("passengers") or []):
            name = ""
            if isinstance(p, dict):
                name = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
                if not name:
                    name = p.get("name", "")
            elif isinstance(p, str):
                name = p
            if name:
                passenger_names.append(name)
    user_data = booking.get("user") or {}
    agency = user_data.get("agency") or ""
    if isinstance(agency, dict):
        agency = agency.get("name") or agency.get("businessName") or ""
    reseller = booking.get("resellerName") or booking.get("reseller") or ""
    if not reseller and agency and "momira" not in str(agency).lower():
        reseller = str(agency)
    if not reseller:
        oba = booking.get("originalBookingAgency") or ""
        if oba and "momira" not in oba.lower():
            reseller = oba
    return {
        "adults": adults,
        "children": children,
        "infants": infants,
        "total_pax": adults + children + infants,
        "contact_name": contact,
        "contact_phone": phone,
        "contact_email": email,
        "passengers": passengers,
        "passenger_names": passenger_names or [f"{p['first_name']} {p['last_name']}".strip() for p in passengers],
        "reseller": _shorten_reseller_name(reseller),
        "booking_date": booking_date,
        "sales_channel": booking.get("salesChannel") or "",
        "payment": booking.get("payment") or booking.get("paymentType") or "",
    }


# ---------------------------------------------------------------------------
# HTML escape
# ---------------------------------------------------------------------------

def _esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _generate_sicherungsschein_html(is_pauschalreise: bool, lang: str = "de") -> str:
    """Generate the Sicherungsschein (travel guarantee certificate) as a print-ready HTML page."""
    if lang == "de":
        if is_pauschalreise:
            title = "Sicherungsschein f&uuml;r Pauschalreisen"
            subtitle = "gem&auml;&szlig; &sect; 651r des B&uuml;rgerlichen Gesetzbuchs"
            validity = ("Der Sicherungsschein gilt nur f&uuml;r Pauschalreisen, die bis zum "
                        "<strong>01.04.2028</strong> (einschlie&szlig;lich) gebucht wurden; "
                        "Antritt oder Beendigung der Reise haben dagegen keine Bedeutung "
                        "f&uuml;r seine G&uuml;ltigkeit.")
        else:
            title = "Sicherungsschein f&uuml;r verbundene Reiseleistungen"
            subtitle = "gem&auml;&szlig; &sect;&sect; 651r und 651w des B&uuml;rgerlichen Gesetzbuchs"
            validity = ("Der Sicherungsschein gilt nur bei Reiseleistungen, die bis zum "
                        "<strong>01.04.2028</strong> (einschlie&szlig;lich) vermittelt wurden; "
                        "Beginn oder Beendigung der Reiseleistungen haben dagegen keine Bedeutung "
                        "f&uuml;r seine G&uuml;ltigkeit.")
        return f"""<div class="sicherungsschein" style="page-break-before:always;max-width:700px;margin:40px auto;font-family:'Segoe UI',Arial,sans-serif;font-size:12px;color:#222;line-height:1.5">
  <div style="border:2px solid #bbb;padding:24px 28px">
    <div style="font-size:11px;color:#666;margin-bottom:4px">Versicherungsschein-Nr. 050 90 101126170</div>
    <h2 style="font-size:20px;font-weight:700;color:#c8a200;margin:0 0 4px 0;background:#fff8d6;display:inline-block;padding:2px 8px">{title}</h2>
    <p style="font-size:12px;color:#333;margin:4px 0 16px 0">{subtitle}</p>

    <p style="margin:0 0 8px 0">Dieser Sicherungsschein gilt f&uuml;r den Buchenden und alle Reiseteilnehmer.</p>
    <p style="margin:0 0 8px 0">{validity}</p>

    <p style="margin:0 0 4px 0">Dem Reisenden steht im Fall der Insolvenz der / des</p>
    <p style="margin:0 0 4px 0"><strong>Momira Travel GmbH</strong><br>Edisonstr. 23<br>74076 Heilbronn</p>
    <p style="margin:0 0 12px 0">gegen&uuml;ber dem unten angegebenen Absicherer unter den gesetzlichen Voraussetzungen ein unmittelbarer Anspruch im Sinne des &sect; 651r Absatz 4 des B&uuml;rgerlichen Gesetzbuchs zu.</p>

    <p style="margin:0 0 12px 0">Die Einstandspflicht des Absicherers f&uuml;r die zu erbringenden Leistungen ist auf 1 Million Euro f&uuml;r jeden Insolvenzfall begrenzt. Sollte diese Summe nicht f&uuml;r alle Reisenden ausreichen, so verringern sich die einzelnen Leistungsanspr&uuml;che der Reisenden in dem Verh&auml;ltnis, in dem der Gesamtbetrag ihrer Anspr&uuml;che zum H&ouml;chstbetrag steht.</p>

    <div style="display:flex;gap:24px;margin-bottom:12px">
      <div style="flex:1">
        <p style="margin:0 0 4px 0"><strong>Bei R&uuml;ckfragen wenden Sie sich bitte an:</strong></p>
        <p style="margin:0">R+V Allgemeine Versicherung AG<br>Raiffeisenplatz 1<br>65189 Wiesbaden<br>Telefon: +49 611 533-5859</p>
      </div>
      <div style="flex:1">
        <p style="margin:0 0 4px 0"><strong>Absicherer:</strong></p>
        <p style="margin:0">R+V Allgemeine Versicherung AG<br>Raiffeisenplatz 1<br>65189 Wiesbaden</p>
      </div>
    </div>

    <p style="margin:0 0 8px 0"><strong>Was m&uuml;ssen Sie im Schadenfall tun?</strong><br><a href="https://www.reiseschaden.ruv.de" style="color:#1a73e8">www.reiseschaden.ruv.de</a></p>

    <div style="background:#fff3cd;border:1px solid #e0c56a;padding:8px 12px;margin-top:12px;font-size:11px">Bitte beachten Sie: Ein Sicherungsschein ist <strong>keine</strong> Reiser&uuml;cktrittsversicherung!</div>
  </div>
</div>"""
    else:
        if is_pauschalreise:
            title = "Insurance Certificate for Package Travel"
            subtitle = "pursuant to &sect; 651r of the German Civil Code (BGB)"
            validity = ("This insurance certificate is valid only for package travels booked up to and including "
                        "<strong>01.04.2028</strong>; the start or end of the travel is irrelevant for its validity.")
        else:
            title = "Insurance Certificate for Linked Travel Arrangements"
            subtitle = "pursuant to &sect;&sect; 651r and 651w of the German Civil Code (BGB)"
            validity = ("This insurance certificate is valid only for travel services arranged up to and including "
                        "<strong>01.04.2028</strong>; the start or end of the services is irrelevant for its validity.")
        return f"""<div class="sicherungsschein" style="page-break-before:always;max-width:700px;margin:40px auto;font-family:'Segoe UI',Arial,sans-serif;font-size:12px;color:#222;line-height:1.5">
  <div style="border:2px solid #bbb;padding:24px 28px">
    <div style="font-size:11px;color:#666;margin-bottom:4px">Insurance Certificate No. 050 90 101126170</div>
    <h2 style="font-size:20px;font-weight:700;color:#c8a200;margin:0 0 4px 0;background:#fff8d6;display:inline-block;padding:2px 8px">{title}</h2>
    <p style="font-size:12px;color:#333;margin:4px 0 16px 0">{subtitle}</p>

    <p style="margin:0 0 8px 0">This insurance certificate is valid for the person who made the booking and all travellers.</p>
    <p style="margin:0 0 8px 0">{validity}</p>

    <p style="margin:0 0 4px 0">In the event of the insolvency of</p>
    <p style="margin:0 0 4px 0"><strong>Momira Travel GmbH</strong><br>Edisonstr. 23<br>74076 Heilbronn</p>
    <p style="margin:0 0 12px 0">the traveller shall have a direct claim against the insurer named below under the statutory conditions pursuant to &sect; 651r(4) of the German Civil Code (BGB).</p>

    <p style="margin:0 0 12px 0">The liability of the insurer for the services to be provided is limited to 1 million euros per insolvency case. If this sum is not sufficient for all travellers, the individual claims of the travellers shall be reduced in the ratio of the total amount of their claims to the maximum amount.</p>

    <div style="display:flex;gap:24px;margin-bottom:12px">
      <div style="flex:1">
        <p style="margin:0 0 4px 0"><strong>For enquiries please contact:</strong></p>
        <p style="margin:0">R+V Allgemeine Versicherung AG<br>Raiffeisenplatz 1<br>65189 Wiesbaden<br>Phone: +49 611 533-5859</p>
      </div>
      <div style="flex:1">
        <p style="margin:0 0 4px 0"><strong>Insurer:</strong></p>
        <p style="margin:0">R+V Allgemeine Versicherung AG<br>Raiffeisenplatz 1<br>65189 Wiesbaden</p>
      </div>
    </div>

    <p style="margin:0 0 8px 0"><strong>What to do in case of a claim?</strong><br><a href="https://www.reiseschaden.ruv.de" style="color:#1a73e8">www.reiseschaden.ruv.de</a></p>

    <div style="background:#fff3cd;border:1px solid #e0c56a;padding:8px 12px;margin-top:12px;font-size:11px">Please note: An insurance certificate is <strong>not</strong> a travel cancellation insurance!</div>
  </div>
</div>"""


def _is_pauschalreise(services: list) -> bool:
    types = set()
    for s in services:
        t = (s.get("type") or s.get("service_type") or "").strip()
        if t:
            types.add(t)
    return len(types) >= 2


def _fmt_bnr_html(ref: str) -> str:
    parts = [p.strip() for p in ref.replace(";", ",").split(",") if p.strip()]
    if len(parts) <= 1:
        return _esc(ref)
    primary = _esc(parts[0])
    extras = ", ".join(_esc(p) for p in parts[1:])
    return f'{primary} <span style="font-size:12px;font-weight:400;color:#666">({extras})</span>'


def _is_momira_supplier(svc: Dict) -> bool:
    import re
    _fields = [svc.get("providerName"), svc.get("supplierName"), svc.get("supplier")]
    raw = svc.get("_raw") or {}
    _fields.extend([raw.get("providerName"), raw.get("supplierName")])
    for f in _fields:
        if f and re.match(r"MOMIRA_[A-Z]{2}_[A-Z]{2}", str(f).strip().upper()):
            return True
    return False


# providerName → supplierId mapping (from TC contract supplier list)
_PROVIDER_TO_SUPPLIER_ID: Dict[str, int] = {
    "MOMIRA_EG_MT": 48940, "MOMIRA_CN_SC": 49015, "MOMIRA_ZA_SA": 49638,
    "MOMIRA_JP_RP": 49838, "MOMIRA_TH_AT": 49844, "MOMIRA_SG_AT": 50015,
    "MOMIRA_SC_MT": 50048, "MOMIRA_JP_JE": 50075, "MOMIRA_HK_VI": 50211,
    "MOMIRA_MG_LV": 50370, "MOMIRA_MY_AT": 50421, "MOMIRA_ID_AT": 50687,
    "MOMIRA_EG_DS": 50696, "MOMIRA_EG_SA": 50951, "MOMIRA_EG_FN": 50972,
    "MOMIRA_EG_AD": 51216, "MOMIRA_EG_LF": 51230, "MOMIRA_SG_TT": 51239,
    "MOMIRA_VN_AT": 51332, "MOMIRA_EG_AT": 51617, "MOMIRA_EG_MA": 51716,
    "MOMIRA_EG_FT": 51758, "MOMIRA_MA_MD": 51806, "MOMIRA_MA_AV": 51917,
    "MOMIRA_SC_FS": 52003, "MOMIRA_MG_MF": 52045, "MOMIRA_TEST": 52315,
    "MOMIRA_EG_MO": 52948, "MOMIRA_EG_SN": 53053, "MOMIRA_TH_EH": 53911,
    "MOMIRA_TH_KS": 54127, "MOMIRA_GR_SG": 54456, "MOMIRA_KH_AT": 54957,
    "MOMIRA_LA_AT": 55128, "MOMIRA_MY_AO": 55200, "MOMIRA_PH_BT": 56307,
    "MOMIRA_JO_TJ": 56445, "MOMIRA_TH_GV": 56475, "MOMIRA_OM_ET": 57675,
    "MOMIRA_AE_DG": 57726, "MOMIRA_MU_FL": 57744, "MOMIRA_PH_TL": 57855,
    "MOMIRA_MX_CT": 57963, "MOMIRA_LK_GV": 58071, "MOMIRA_ID_GV": 58143,
    "MOMIRA_CO_NE": 58473,
}


def _resolve_supplier_id(svc: Dict) -> str:
    """Resolve supplier ID: first try supplier_id field, then providerName mapping."""
    sid = str(svc.get("supplier_id", "") or "")
    if sid and sid != "0":
        return sid
    raw = svc.get("_raw") or {}
    for field in [raw.get("providerName"), raw.get("supplierName"), svc.get("providerName"), svc.get("supplierName"), svc.get("supplier")]:
        name = (field or "").strip().upper()
        if name in _PROVIDER_TO_SUPPLIER_ID:
            return str(_PROVIDER_TO_SUPPLIER_ID[name])
    return ""


def _enrich_supplier_info(services: List[Dict], client=None) -> None:
    """Fetch contract supplier details (emergencyNumber, remarks) from TC supplier API."""
    # app.py passes a client from api_client which lacks get_supplier;
    # always fall back to travelcompositor_api which has the method
    _client = client if client and hasattr(client, "get_supplier") else None
    if not _client:
        try:
            _client = _get_booking_client()
        except Exception:
            return
    if not _client or not hasattr(_client, "get_supplier"):
        return
    supplier_cache: Dict[str, Dict] = {}
    for svc in services:
        raw = svc.get("_raw") or {}
        if not (_is_momira_supplier(raw) or _is_momira_supplier(svc)):
            continue
        sid = _resolve_supplier_id(svc)
        if not sid:
            continue
        if sid not in supplier_cache:
            try:
                supplier_cache[sid] = _client.get_supplier(sid) or {}
            except Exception:
                supplier_cache[sid] = {}
        info = supplier_cache[sid]
        if info and "error" not in info:
            svc["supplier_legal_name"] = info.get("legalName") or ""
            svc["supplier_emergency_phone"] = (
                info.get("emergencyNumber") or info.get("emergencyPhone")
                or info.get("mobile") or info.get("phoneNumber") or ""
            )
            svc["supplier_remarks_to_show"] = (info.get("remarks") or "").strip()


def _filter_hotel_remarks(text: str) -> str:
    """Remove transfer-related lines from hotel remarks/descriptions."""
    if not text:
        return text
    import re
    _TRANSFER_PATTERNS = [
        re.compile(r'.*\btransfer[s]?\b.*\bairport\b.*', re.IGNORECASE),
        re.compile(r'.*\bairport\b.*\btransfer[s]?\b.*', re.IGNORECASE),
        re.compile(r'.*\bairport\s+shuttle\b.*', re.IGNORECASE),
        re.compile(r'.*\bshuttle\s+(service|fee|bus)\b.*', re.IGNORECASE),
        re.compile(r'.*\btransportation\s+to\s+and\s+from\b.*', re.IGNORECASE),
        re.compile(r'.*\bproperty\s+offers?\s+transfers?\b.*', re.IGNORECASE),
        re.compile(r'.*\btransfer[s]?\s+from\s+the\s+(airport|ferry|harbour|station)\b.*', re.IGNORECASE),
        re.compile(r'.*\bcar\s+is\s+recommended\s+for\s+transportation\b.*', re.IGNORECASE),
        re.compile(r'.*\bGuests\s+must\s+contact\b.*\barrival\s+details\b.*', re.IGNORECASE),
        re.compile(r'.*\bfront\s+desk\s+staff\s+will\s+greet\s+guests\s+on\s+arrival\b.*', re.IGNORECASE),
    ]
    lines = text.split('\n')
    filtered = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if any(p.match(stripped) for p in _TRANSFER_PATTERNS):
            continue
        filtered.append(line)
    return '\n'.join(filtered).strip()


def _strip_html(html: str) -> str:
    """Strip HTML tags and decode common entities to plain text."""
    import re
    text = re.sub(r'<br\s*/?>', '\n', html or "", flags=re.IGNORECASE)
    text = re.sub(r'</p>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<li[^>]*>', '\n- ', text, flags=re.IGNORECASE)
    text = re.sub(r'</li>', '', text, flags=re.IGNORECASE)
    text = re.sub(r'</?[uo]l[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    lines = [l.strip() for l in text.split('\n')]
    return '\n'.join(l for l in lines if l).strip()


def _fmt_date(date_str: str) -> str:
    """Format YYYY-MM-DD (or YYYY/MM/DD) as '04.Jan.2027'. Returns original string on failure."""
    if not date_str:
        return date_str
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(date_str.strip(), fmt).strftime("%d.%b.%Y")
        except ValueError:
            continue
    return date_str


# ---------------------------------------------------------------------------
# HTML voucher generation — per product type
# ---------------------------------------------------------------------------

_CSS = """
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

html { color-scheme: light only; }

body {
  font-family: Arial, 'Liberation Sans', 'DejaVu Sans', Helvetica, sans-serif;
  background: #eef1f5 !important;
  color: #1c2b40 !important;
  padding: 16px 12px;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
  line-height: 1.4;
}

.voucher {
  max-width: 680px;
  margin: 0 auto;
  background: #fff;
  border-radius: 10px;
  box-shadow: 0 1px 10px rgba(0,0,0,0.08);
  overflow: hidden;
}

/* Header */
.v-header {
  background: #fff;
  padding: 14px 22px 12px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 2px solid #1c2b40;
}
.v-header-logos { display: flex; align-items: center; gap: 12px; }
.v-header-logos img { height: 70px; width: auto; object-fit: contain; }
.v-header-right { text-align: right; }
.v-header-right .label {
  font-size: 9px; text-transform: uppercase; letter-spacing: 1.4px;
  color: #9aaabb !important; margin-bottom: 2px;
}
.v-header-right .value {
  font-size: 17px; font-weight: 700; color: #1c2b40 !important;
  font-variant-numeric: tabular-nums; letter-spacing: -0.3px;
}

/* Type badge */
.v-type-badge {
  display: inline-flex; align-items: center;
  padding: 3px 10px;
  font-size: 10px; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.8px;
  border-radius: 20px;
  margin: 10px 22px 0;
}
.v-type-badge.transfer { background: #ebf3ff; color: #1a56aa !important; }
.v-type-badge.transport { background: #fff2e5; color: #c05000 !important; }
.v-type-badge.flight { background: #eef0ff; color: #3730a3 !important; }
.v-type-badge.ticket { background: #eaf6ea; color: #256b25 !important; }
.v-type-badge.accommodation { background: #fef3e2; color: #8b5e14 !important; }
.v-type-badge-marketplace { font-size: 16px; padding: 8px 20px; letter-spacing: 1.2px; }

/* Body */
.v-body { padding: 8px 22px 14px; }

.v-service-name {
  font-size: 15px; font-weight: 700; color: #1c2b40 !important;
  margin: 8px 0 10px; line-height: 1.3;
}

/* Route bar */
.v-route {
  display: flex; align-items: center; gap: 8px;
  background: #f6f8fb;
  border-radius: 7px; padding: 8px 12px;
  margin-bottom: 10px; border: 1px solid #e5eaf0;
}
.v-route-point { flex: 1; min-width: 0; }
.v-route-label {
  font-size: 8px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1px; color: #9aaabb !important; margin-bottom: 1px;
}
.v-route-value {
  font-size: 12.5px; font-weight: 600; color: #1c2b40 !important;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.v-route-arrow { flex-shrink: 0; display: flex; align-items: center; }
.v-route-arrow svg { width: 22px; height: 22px; }

/* Detail grid */
.v-grid {
  display: grid; grid-template-columns: 1fr 1fr;
  margin-bottom: 10px;
  border: 1px solid #e5eaf0; border-radius: 7px;
  overflow: hidden;
}
.v-cell {
  padding: 7px 12px;
  border-bottom: 1px solid #f0f2f5;
  background: #fff;
}
.v-cell:nth-child(odd) { border-right: 1px solid #f0f2f5; }
.v-cell:last-child { border-bottom: none; }
.v-cell:nth-last-child(2):nth-child(odd) { border-bottom: none; }
.v-cell.full { grid-column: 1 / -1; border-right: none; }
.v-cell-label {
  font-size: 8px; font-weight: 600; text-transform: uppercase;
  letter-spacing: 0.8px; color: #9aaabb !important; margin-bottom: 1px;
}
.v-cell-value { font-size: 12px; font-weight: 500; color: #1c2b40 !important; }

/* Emergency / contact */
.v-emergency {
  display: flex; align-items: flex-start; gap: 8px;
  background: #fffbf0; border: 1px solid #fde68a;
  border-radius: 7px; padding: 8px 12px; margin-bottom: 10px;
}
.v-emergency-body { flex: 1; }
.v-emergency-label {
  font-size: 8px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1px; color: #b45309 !important; margin-bottom: 2px;
}
.v-emergency-value { font-size: 12px; font-weight: 600; color: #92400e !important; line-height: 1.5; }

/* Inclusions / exclusions */
.v-incl-section { margin-bottom: 10px; }
.v-incl-title {
  font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.5px; margin-bottom: 4px; color: #1c2b40;
}
.v-incl-list { list-style: none; padding: 0; }
.v-incl-list li {
  padding: 3px 0; font-size: 12px; color: #374151;
  display: flex; align-items: flex-start; gap: 6px;
}
.v-incl-list li .icon { flex-shrink: 0; font-size: 11px; margin-top: 1px; }
.v-incl-list.included li .icon { color: #15803d; }
.v-incl-list.excluded li .icon { color: #b91c1c; }

/* Remarks / info block */
.v-remarks {
  background: #f6f8fb; border-radius: 7px;
  padding: 8px 12px; margin-bottom: 10px;
  border-left: 3px solid #94a3b8;
}
.v-remarks.highlight { border-left-color: #1a56aa; }
.v-remarks-label {
  font-size: 8px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1px; color: #9aaabb !important; margin-bottom: 3px;
}
.v-remarks-text { font-size: 12px; color: #374151 !important; line-height: 1.5; white-space: pre-line; }

/* Footer */
.v-footer {
  background: #f6f8fb; border-top: 1px solid #e5eaf0;
  padding: 9px 22px;
  display: flex; justify-content: space-between; align-items: center;
}
.v-footer-text { font-size: 10px; color: #9aaabb !important; line-height: 1.4; }
.v-footer-brand { font-size: 11px; font-weight: 700; color: #1c2b40 !important; }
.v-footer-note {
  font-size: 10px; color: #bbb !important; text-align: center;
  padding: 5px 22px 10px; background: #f6f8fb;
}

/* Hint — subtle note, not a banner */
.v-hint {
  font-size: 11px; color: #6b7280 !important;
  padding: 4px 0 8px; margin-bottom: 6px;
  font-style: italic;
}

@media print {
  body { background: #fff; padding: 0; }
  .voucher { box-shadow: none; border-radius: 0; }
  @page { margin: 8mm; size: A4; }
}
"""

_ARROW_SVG = '<svg viewBox="0 0 28 28" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M5 14h18m0 0l-5-5m5 5l-5 5" stroke="#1a56aa" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'


def _generate_transfer_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    direction = d.get("direction", "")
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if d.get("transfer_type"):
        cells.append(("Transfer Type", d["transfer_type"]))
    if direction == "outbound":
        cells.append(("Pickup Time", d.get("pickup_time", "") or "—"))
        if d.get("flight_time"):
            cells.append(("Flight Departure", d["flight_time"]))
    elif direction == "inbound":
        # Arrival time = pickup time — show as one combined label
        cells.append(("Flight Arrival / Pickup Time", d.get("flight_time", "") or "—"))
    else:
        cells.append(("Pickup Time", d.get("pickup_time", "") or "—"))
        if d.get("flight_time"):
            cells.append(("Flight Time", d["flight_time"]))
    if d.get("flight_number"):
        cells.append(("Flight Number", d["flight_number"]))
    if d.get("airline"):
        cells.append(("Airline", _expand_airline(d["airline"])))
    if d.get("accommodation"):
        cells.append(("Accommodation", d["accommodation"]))
    if d.get("hub"):
        hub_label = "Airport / Station" if not direction else ("Airport / Station" if direction else "Hub")
        cells.append((hub_label, d["hub"]))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", _shorten_reseller_name(d["reseller"]) if d.get("is_marketplace") else d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    if direction == "outbound":
        badge_text = "Transfer — Hotel to Airport"
        route_html = _build_route(d.get("accommodation", "") or d.get("pickup_location", ""),
                                  d.get("hub", "") or d.get("dropoff_location", ""),
                                  from_label="HOTEL (PICKUP)", to_label="AIRPORT / STATION")
    elif direction == "inbound":
        badge_text = "Transfer — Airport to Hotel"
        route_html = _build_route(d.get("hub", "") or d.get("pickup_location", ""),
                                  d.get("accommodation", "") or d.get("dropoff_location", ""),
                                  from_label="AIRPORT / STATION", to_label="HOTEL (DROP-OFF)")
    else:
        badge_text = "Transfer Voucher"
        route_html = _build_route(d.get("pickup_location", ""), d.get("dropoff_location", ""))
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    hint_html = '<div class="v-hint">We advise to be 15 minutes prior at the meeting point.</div>'
    reseller_logo_uri = _dertour_logo_data_uri() if d.get("include_reseller_logo") else ""

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="transfer",
        badge_text=badge_text,
        service_name=d.get("service_name", ""),
        route_html=route_html,
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=hint_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
        reseller_logo_uri=reseller_logo_uri,
        voucher_description=d.get("voucher_description", ""),
        lang=d.get("lang", "de"),
    )


def _generate_transport_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if d.get("flight_number"):
        cells.append(("Train/Bus/Ferry No.", d["flight_number"]))
    if d.get("airline"):
        cells.append(("Carrier", _expand_airline(d["airline"])))
    if d.get("departure_time"):
        cells.append(("Departure Time", d["departure_time"]))
    if d.get("arrival_time"):
        cells.append(("Arrival Time", d["arrival_time"]))
    if d.get("cabin_class"):
        cells.append(("Class", d["cabin_class"]))
    pnr = d.get("pnr", "") or d.get("supplier_ref", "")
    if pnr:
        cells.append(("Booking Code", pnr))
    if d.get("ticket_numbers"):
        cells.append(("Ticket Number(s)", d["ticket_numbers"]))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", _shorten_reseller_name(d["reseller"]) if d.get("is_marketplace") else d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))

    cells_html = _build_grid_cells(cells)
    route_html = _build_route(d.get("departure_location", ""), d.get("arrival_location", ""), from_label="DEPARTURE", to_label="ARRIVAL")
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    hint_html = '<div class="v-hint">We advise to be 15 minutes prior at the meeting point.</div>'
    reseller_logo_uri = _dertour_logo_data_uri() if d.get("include_reseller_logo") else ""

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="transport",
        badge_text="Transport Voucher",
        service_name=d.get("service_name", ""),
        route_html=route_html,
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=hint_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
        reseller_logo_uri=reseller_logo_uri,
        voucher_description=d.get("voucher_description", ""),
        lang=d.get("lang", "de"),
    )


def _fmt_baggage(allowance: str, baggage_type: str) -> str:
    """Format baggage allowance for display, e.g. '1 piece per person' or '23 kg'."""
    a = (allowance or "").strip()
    t = (baggage_type or "").upper().strip()
    if not a or a == "0":
        return ""
    if t == "PC":
        unit = "piece" if a == "1" else "pieces"
        return f"{a} {unit} per person"
    elif t == "KG":
        return f"{a} kg per person"
    return a


def _build_change_cell(label: str, original: str, new_val: str) -> str:
    """Build a grid cell that shows original value crossed out + new value if changed."""
    if new_val and new_val.strip() and new_val.strip() != original.strip():
        return (f'<div class="v-cell"><div class="v-cell-label">{_esc(label)}</div>'
                f'<div class="v-cell-value">'
                f'<span style="text-decoration:line-through;color:#999">{_esc(original)}</span> '
                f'<span style="color:#c05000;font-weight:700">NEW: {_esc(new_val.strip())}</span>'
                f'</div></div>')
    return f'<div class="v-cell"><div class="v-cell-label">{_esc(label)}</div><div class="v-cell-value">{_esc(original)}</div></div>'


def _build_passenger_table(passengers) -> str:
    """Build an HTML table listing all passengers. Accepts list of strings or list of dicts."""
    if not passengers:
        return ""
    rows = []
    for i, p in enumerate(passengers, 1):
        if isinstance(p, dict):
            title = p.get("title", "")
            name = f"{title} {p.get('first_name', '')} {p.get('last_name', '')}".strip()
        else:
            name = str(p)
        rows.append(f'<tr><td style="padding:4px 10px;font-size:12px;color:#9aaabb;width:30px;text-align:center">{i}</td>'
                     f'<td style="padding:4px 10px;font-size:12px;font-weight:500;color:#1c2b40">{_esc(name)}</td></tr>')
    return f"""<div style="margin-bottom:10px">
  <div style="font-size:8px;font-weight:700;text-transform:uppercase;letter-spacing:1px;color:#9aaabb;margin-bottom:4px;padding-left:2px">Passengers</div>
  <table style="width:100%;border:1px solid #e5eaf0;border-radius:7px;border-collapse:separate;border-spacing:0;overflow:hidden">
    <tbody>{"".join(rows)}</tbody>
  </table>
</div>"""


def _build_manage_booking_button(airline_code: str, pnr: str) -> str:
    """Build a clickable 'Manage My Booking' button linking to the airline's site."""
    info = _lookup_airline(airline_code)
    url = info.get("manage_booking_url", "")
    if not url:
        return ""
    airline_name = info.get("name", "the airline")
    pnr_hint = f" (PNR: {_esc(pnr)})" if pnr else ""
    return f"""<div style="text-align:center;margin:12px 0 8px">
  <a href="{_esc(url)}" target="_blank" rel="noopener" style="
    display:inline-block;padding:10px 28px;
    background:#1a56aa;color:#fff !important;font-size:13px;font-weight:600;
    border-radius:6px;text-decoration:none;letter-spacing:0.3px;
  ">&#9992;&nbsp; Manage My Booking — {_esc(airline_name)}</a>
  <div style="font-size:10px;color:#6b7280;margin-top:4px">
    Use your PNR / File Key{pnr_hint} to log in
  </div>
</div>"""


def _generate_flight_voucher(d: Dict[str, Any]) -> str:
    """Generate a flight-specific voucher with passenger list, baggage, change tracking, manage-booking link."""
    logo_uri = _logo_data_uri()

    cells_parts = []
    cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Date</div><div class="v-cell-value">{_esc(d.get("service_date", ""))}</div></div>')
    cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Airline</div><div class="v-cell-value">{_esc(_expand_airline(d.get("airline", "")))}</div></div>')
    cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Flight Number</div><div class="v-cell-value">{_esc(d.get("flight_number", ""))}</div></div>')

    pnr = d.get("pnr", "") or d.get("supplier_ref", "")
    if pnr:
        cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">PNR / Booking Code</div>'
                           f'<div class="v-cell-value" style="font-weight:700;font-size:14px;letter-spacing:0.5px">{_esc(pnr)}</div></div>')

    cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Departure Time</div><div class="v-cell-value">{_esc(d.get("departure_time", ""))}</div></div>')
    arr_time_label = "Arrival Time"
    arr_date = d.get("arrival_date", "")
    if arr_date:
        arr_time_label = f"Arrival Time ({_esc(arr_date)})"
    elif d.get("arrival_offset", 0):
        arr_time_label = f"Arrival Time (+{d['arrival_offset']}d)"
    cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">{arr_time_label}</div><div class="v-cell-value">{_esc(d.get("arrival_time", ""))}</div></div>')

    cabin = d.get("cabin_class", "")
    if cabin:
        cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Class</div><div class="v-cell-value">{_esc(cabin)}</div></div>')

    baggage = d.get("baggage_allowance", "")
    if baggage:
        cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Baggage</div><div class="v-cell-value">{_esc(baggage)}</div></div>')

    tickets = d.get("ticket_numbers", "")
    if tickets:
        cells_parts.append(f'<div class="v-cell full"><div class="v-cell-label">Ticket Number(s)</div><div class="v-cell-value">{_esc(tickets)}</div></div>')

    if d.get("reseller"):
        cells_parts.append(f'<div class="v-cell"><div class="v-cell-label">Reseller</div><div class="v-cell-value">{_esc(d["reseller"])}</div></div>')

    if len(cells_parts) % 2 == 1:
        cells_parts.append('<div class="v-cell"></div>')
    cells_html = "\n".join(cells_parts)

    route_html = _build_route(d.get("departure_location", ""), d.get("arrival_location", ""), from_label="DEPARTURE", to_label="ARRIVAL")

    passengers = d.get("passengers") or d.get("passenger_names") or []
    passenger_html = _build_passenger_table(passengers)

    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    hint_html = '<div class="v-hint">Please be at the airport at least 2 hours before departure for international flights.</div>'
    _fl_lang = d.get("lang", "de")
    checkin_html = _airline_checkin_html(d.get("airline", ""), _fl_lang)
    reseller_logo_uri = _dertour_logo_data_uri() if d.get("include_reseller_logo") else ""

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="flight",
        badge_text="Flight Voucher",
        service_name=d.get("service_name", ""),
        route_html=route_html,
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=passenger_html + hint_html + checkin_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
        reseller_logo_uri=reseller_logo_uri,
        voucher_description=d.get("voucher_description", ""),
        lang=d.get("lang", "de"),
    )


def _generate_ticket_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if d.get("start_time"):
        cells.append(("Start Time", d["start_time"]))
    if d.get("meeting_point"):
        cells.append(("Meeting Point", d["meeting_point"]))
    # Ticket counts
    t_adults = d.get("ticket_adults", 0)
    t_children = d.get("ticket_children", 0)
    pax_parts = []
    if t_adults:
        pax_parts.append(f"{t_adults} {'Adult' if int(t_adults) == 1 else 'Adults'}")
    if t_children:
        pax_parts.append(f"{t_children} {'Child' if int(t_children) == 1 else 'Children'}")
    if pax_parts:
        cells.append(("Tickets", ", ".join(pax_parts)))
    else:
        cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", _shorten_reseller_name(d["reseller"]) if d.get("is_marketplace") else d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))

    hint_html = '<div class="v-hint">We advise to be 15 minutes prior at the meeting point.</div>'
    reseller_logo_uri = _dertour_logo_data_uri() if d.get("include_reseller_logo") else ""

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="ticket",
        badge_text="Excursion / Ticket Voucher",
        service_name=d.get("service_name", ""),
        route_html="",
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=hint_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
        reseller_logo_uri=reseller_logo_uri,
        voucher_description=d.get("voucher_description", ""),
        lang=d.get("lang", "de"),
    )


# ---------------------------------------------------------------------------
# HTML building helpers
# ---------------------------------------------------------------------------

def _build_grid_cells(cells: list) -> str:
    html_parts = []
    for label, value in cells:
        if not value or value == "0":
            continue
        html_parts.append(f'<div class="v-cell"><div class="v-cell-label">{_esc(label)}</div><div class="v-cell-value">{value}</div></div>')
    # Pad to even number for grid
    if len(html_parts) % 2 == 1:
        html_parts.append('<div class="v-cell"></div>')
    return "\n".join(html_parts)


def _build_route(from_loc: str, to_loc: str, from_label: str = "FROM", to_label: str = "TO") -> str:
    if not from_loc and not to_loc:
        return ""
    if from_loc and to_loc:
        return f"""<div class="v-route">
  <div class="v-route-point"><div class="v-route-label">{_esc(from_label)}</div><div class="v-route-value">{_esc(from_loc)}</div></div>
  <div class="v-route-arrow">{_ARROW_SVG}</div>
  <div class="v-route-point"><div class="v-route-label">{_esc(to_label)}</div><div class="v-route-value">{_esc(to_loc)}</div></div>
</div>"""
    loc = from_loc or to_loc
    lbl = from_label if from_loc else to_label
    return f"""<div class="v-route">
  <div class="v-route-point" style="flex:1"><div class="v-route-label">{_esc(lbl)}</div><div class="v-route-value">{_esc(loc)}</div></div>
</div>"""


def _build_emergency(phone: str, email: str = "") -> str:
    if not phone and not email:
        return ""
    parts = []
    if phone:
        parts.append(f'<div class="v-emergency-value">&#9742;&nbsp; {_esc(phone)}</div>')
    if email:
        parts.append(f'<div class="v-emergency-value">&#9993;&nbsp; {_esc(email)}</div>')
    return f"""<div class="v-emergency">
  <div style="font-size:22px;line-height:1;padding-top:2px">&#128222;</div>
  <div class="v-emergency-body"><div class="v-emergency-label">Emergency Contact</div>{"".join(parts)}</div>
</div>"""


def _build_remarks(text: str) -> str:
    if not text:
        return ""
    return f"""<div class="v-remarks">
  <div class="v-remarks-label">Remarks</div>
  <div class="v-remarks-text">{_esc(text)}</div>
</div>"""


# ---------------------------------------------------------------------------
_AIRLINE_CODES = {
    "2J": "Air Burkina", "3K": "Jetstar Asia", "3U": "Sichuan Airlines", "4U": "Germanwings",
    "5J": "Cebu Pacific", "6E": "IndiGo", "7C": "Jeju Air", "8M": "Myanmar Airways Intl",
    "9C": "Spring Airlines", "9W": "Jet Airways",
    "AA": "American Airlines", "AB": "Air Berlin", "AC": "Air Canada", "AF": "Air France",
    "AI": "Air India", "AK": "AirAsia", "AM": "Aeromexico", "AR": "Aerolineas Argentinas",
    "AS": "Alaska Airlines", "AT": "Royal Air Maroc", "AV": "Avianca", "AY": "Finnair",
    "AZ": "ITA Airways", "B6": "JetBlue", "BA": "British Airways", "BG": "Biman Bangladesh",
    "BI": "Royal Brunei", "BL": "Pacific Airlines", "BR": "EVA Air", "BT": "airBaltic",
    "CA": "Air China", "CI": "China Airlines", "CK": "China Cargo", "CM": "Copa Airlines",
    "CO": "Continental", "CX": "Cathay Pacific", "CZ": "China Southern", "D7": "AirAsia X",
    "DE": "Condor", "DL": "Delta", "DY": "Norwegian", "EI": "Aer Lingus",
    "EK": "Emirates", "EN": "Air Dolomiti", "ET": "Ethiopian Airlines", "EU": "Chengdu Airlines",
    "EW": "Eurowings", "EY": "Etihad", "F9": "Frontier", "FD": "Thai AirAsia",
    "FI": "Icelandair", "FJ": "Fiji Airways", "FM": "Shanghai Airlines", "FR": "Ryanair",
    "FZ": "flydubai", "G3": "Gol", "GA": "Garuda Indonesia", "GF": "Gulf Air",
    "HA": "Hawaiian Airlines", "HG": "NIKI", "HM": "Air Seychelles", "HO": "Juneyao Airlines",
    "HU": "Hainan Airlines", "HX": "Hong Kong Airlines", "HY": "Uzbekistan Airways",
    "IB": "Iberia", "IG": "Air Italy", "IR": "Iran Air", "IX": "Air India Express",
    "J2": "Azerbaijan Airlines", "JL": "Japan Airlines", "JQ": "Jetstar", "JT": "Lion Air",
    "K6": "Cambodia Angkor Air", "KC": "Air Astana", "KE": "Korean Air", "KL": "KLM",
    "KM": "Air Malta", "KQ": "Kenya Airways", "KU": "Kuwait Airways", "LA": "LATAM",
    "LG": "Luxair", "LH": "Lufthansa", "LJ": "Jin Air", "LO": "LOT Polish",
    "LX": "SWISS", "LY": "El Al", "MA": "MALEV", "MF": "Xiamen Airlines",
    "MH": "Malaysia Airlines", "MI": "SilkAir", "MK": "Air Mauritius", "MS": "EgyptAir",
    "MU": "China Eastern", "NH": "ANA", "NK": "Spirit", "NZ": "Air New Zealand",
    "OA": "Olympic Air", "OK": "Czech Airlines", "OM": "MIAT Mongolian", "OR": "TUI fly NL",
    "OS": "Austrian", "OU": "Croatia Airlines", "OZ": "Asiana", "PC": "Pegasus",
    "PG": "Bangkok Airways", "PK": "PIA", "PR": "Philippine Airlines", "PS": "UIA",
    "PX": "Air Niugini", "QF": "Qantas", "QR": "Qatar Airways", "QV": "Lao Airlines",
    "RJ": "Royal Jordanian", "RO": "TAROM", "S7": "S7 Airlines", "SA": "South African Airways",
    "SK": "SAS", "SM": "Air Cairo", "SN": "Brussels Airlines", "SQ": "Singapore Airlines",
    "SU": "Aeroflot", "SV": "Saudia", "SW": "Air Namibia", "TG": "Thai Airways",
    "TK": "Turkish Airlines", "TN": "Air Tahiti Nui", "TP": "TAP Portugal", "TR": "Scoot",
    "TT": "Tigerair", "TW": "T'way Air", "TX": "Air Caraibes", "U2": "easyJet",
    "UA": "United", "UL": "SriLankan", "UM": "Air Zimbabwe", "UP": "Bahamasair",
    "UX": "Air Europa", "VA": "Virgin Australia", "VJ": "VietJet", "VN": "Vietnam Airlines",
    "VS": "Virgin Atlantic", "VT": "Air Tahiti", "VY": "Vueling", "W6": "Wizz Air",
    "WB": "RwandAir", "WN": "Southwest", "WS": "WestJet", "WY": "Oman Air",
    "X3": "TUI fly DE", "XJ": "Thai AirAsia X", "XQ": "SunExpress", "XR": "Corendon",
    "ZI": "Aigle Azur",
}


_AIRLINE_CHECKIN_URLS: Dict[str, str] = {
    "SQ": "https://www.singaporeair.com/en_UK/plan-and-book/your-booking/managebooking/",
    "QR": "https://www.qatarairways.com/en/manage-booking.html",
    "CX": "https://www.cathaypacific.com/mb/",
    "NH": "https://www.ana.co.jp/en/es/help/",
    "TK": "https://www.turkishairlines.com/en-int/flights/manage-booking/",
    "EK": "https://www.emirates.com/es/english/manage-booking/",
    "AF": "https://wwws.airfrance.es/en/trip",
    "HU": "https://www.hainanairlines.com/MY/GB/Bookings",
    "JL": "https://www.jal.co.jp/en-us/my-booking.html",
    "KE": "https://www.koreanair.com/contents/booking/book-and-manage",
    "BR": "https://booking.evaair.com/flyeva/eva/b2c/manage-your-trip/log_in.aspx",
    "QF": "https://www.qantas.com/en-es/manage-booking",
    "JX": "https://www.starlux-airlines.com/en-JP/booking/manage-my-trip/manage-my-trip",
    "LH": "https://www.lufthansa.com/ch/en/book-and-manage/booking-services/manage-my-bookings",
    "SV": "https://www.saudia.com/managing-your-booking",
    "IB": "https://www.iberia.com/es/manage-my-booking/",
    "AC": "https://www.aircanada.com/ca/en/aco/home/book/manage-bookings.html",
    "VS": "https://www.virginatlantic.com/mybooking",
    "LX": "https://www.swiss.com/ch/en/book-and-manage/booking-services/manage-my-bookings",
    "TG": "https://www.thaiairways.com/en_TH/manage/my_booking.page",
    "MH": "https://www.malaysiaairlines.com/hq/en/plan-trip/booking-and-services.html",
    "EY": "https://www.etihad.com/en-es/manage",
    "BA": "https://www.britishairways.com/travel/managebooking/public/en_us",
    "KL": "https://www.klm.com/trip",
    "DL": "https://www.delta.com/my-trips/search",
    "AK": "https://www.airasia.com/account/",
    "OS": "https://www.austrian.com/xx/en/book/overview-manage",
    "TR": "https://www.flyscoot.com/en/manage-my-booking",
    "PG": "https://www.bangkokair.com/manage-booking",
    "CI": "https://booking.china-airlines.com/ManageBookingPortal/Login",
    "CZ": "https://oversea.csair.com/tka/us/en/my/order/",
    "NZ": "https://www.airnewzealand.com/en-nz/my-trip/manage-bookings",
    "AY": "https://www.finnair.com/es-en/manage",
    "PD": "https://www.flyporter.com/en/manage-my-bookings",
    "KC": "https://airastana.com/global-en/mmb/landing-page",
    "ET": "https://www.ethiopianairlines.com/es/en/book/manage/manage-booking",
    "VA": "https://www.virginaustralia.com/au/en/bookings/manage-booking/",
    "FJ": "https://www.fijiairways.com/en-fj/manage",
    "VY": "https://www.vueling.com/en/manage-your-booking",
    "A3": "https://en.aegeanair.com/plan/my-booking/",
    "J2": "https://www.azal.az/en/#booking",
    "LA": "https://www.latamairlines.com/es/en/my-trips",
    "EW": "https://www.eurowings.com/en/my-trip/checkin.html",
    "LO": "https://www.lot.com/pl/en/my-reservation",
    "UA": "https://www.united.com/en/us/manageres/mytrips",
    "MS": "https://www.egyptair.com/en/fly/Pages/my-booking.aspx",
    "I2": "https://www.iberiaexpress.com/en/manage-my-booking",
    "V7": "https://www.volotea.com/en/your-bookings/",
    "AZ": "https://www.ita-airways.com/en_en/fly-ita/check-in-and-manage-booking/manage-booking.html",
    "TO": "https://www.transavia.com/en-EU/my-transavia/booking/login/",
    "AS": "https://www.alaskaair.com/booking/reservation-lookup",
    "MK": "https://www.airmauritius.com/manage/manage-booking",
    "HX": "https://www.hongkongairlines.com/en_HK/booking/manage",
    "B6": "https://www.jetblue.com/manage-trips",
    "VN": "https://www.vietnamairlines.com/en/manage-booking",
    "XY": "https://www.flynas.com/en/manage-my-booking",
    "AI": "https://www.airindia.com/in/en/manage.html",
    "AT": "https://www.royalairmaroc.com/int-en/manage-booking",
    "TS": "https://www.airtransat.com/en-CA/manage-my-booking",
    "WY": "https://www.omanair.com/en/manage-booking",
    "6E": "https://www.goindigo.in/edit-booking.html",
    "WB": "https://www.rwandair.com/manage-booking/",
    "G4": "https://www.allegiantair.com/manage-travel",
    "FR": "https://www.ryanair.com/gb/en/trip/manage",
    "AA": "https://www.aa.com/reservation/view/find-your-reservation",
    "GA": "https://www.garuda-indonesia.com/id/en/manage-my-booking",
    "LS": "https://www.jet2.com/manage-my-booking",
    "U2": "https://www.easyjet.com/en/managebookings",
    "EI": "https://www.aerlingus.com/html/trip-management.html",
    "AD": "https://www.voeazul.com.br/us/en/your-trip/manage-your-booking",
    "UO": "https://www.hkexpress.com/en-hk/manage/manage-my-booking/",
    "SA": "https://www.flysaa.com/manage-booking",
    "TP": "https://www.flytap.com/en-pt/manage-booking",
    "MX": "https://www.flybreeze.com/trips",
    "GF": "https://www.gulfair.com/manage-my-booking",
    "SK": "https://www.flysas.com/en/managemybooking/",
    "MM": "https://www.flypeach.com/en/lm/ai/manage_booking",
    "JA": "https://jetsmart.com/cl/en/minisitios/administra-tu-vuelo",
    "FS": "https://flyarystan.com/en/manage-booking",
    "FZ": "https://www.flydubai.com/en/manage/manage-booking",
    "XQ": "https://www.sunexpress.com/en-gb/manage-booking/",
    "SY": "https://www.suncountry.com/manage-trips",
    "BY": "https://www.tui.co.uk/flight/manage-booking",
    "7G": "https://www.starflyer.jp/en/reservation/",
    "WS": "https://www.westjet.com/en-ca/manage",
    "EN": "https://www.airdolomiti.eu/manage-booking",
    "BT": "https://www.airbaltic.com/en/manage-booking",
    "JQ": "https://www.jetstar.com/au/en/manage-booking",
    "WN": "https://www.southwest.com/air/manage-reservation/",
    "KQ": "https://www.kenya-airways.com/en/book-manage/manage-booking/",
    "H2": "https://www.skyairline.com/en/manage-your-trip",
    "BI": "https://www.flyroyalbrunei.com/brunei/en/manage/manage-booking/",
    "CM": "https://www.copaair.com/en-gs/manage-your-booking/",
    "PC": "https://www.flypgs.com/en/manage-my-booking",
    "LV": "https://www.flylevel.com/en/manage-booking/",
    "4Y": "https://www.discover-airlines.com/en/manage-booking",
    "RJ": "https://www.rj.com/en/plan-and-book/manage-booking",
    "RV": "https://www.aircanada.com/ca/en/aco/home/book/manage-bookings.html",
    "SM": "https://www.flyaircairo.com/",
    "DE": "https://www.condor.com/de/mein-condor/meine-buchung.jsp",
    "W6": "https://wizzair.com/#/booking/manage",
    "NK": "https://www.spirit.com/manage-travel",
    "F9": "https://www.flyfrontier.com/my-trips/manage-trip/",
    "FI": "https://www.icelandair.com/support/manage-booking/",
    "HA": "https://www.hawaiianairlines.com/manage",
    "PR": "https://www.philippineairlines.com/manage-booking",
    "PK": "https://www.piac.com.pk/manage-booking",
    "UL": "https://www.srilankan.com/en/manage-booking",
    "UX": "https://www.aireuropa.com/en/flights/manage-booking",
    "X3": "https://www.tuifly.com/de/service/buchung-verwalten/",
    "DY": "https://www.norwegian.com/en/booking/my-trips/",
}


def _expand_airline(code: str) -> str:
    """Expand 2-letter IATA code to 'CODE - Airline Name', or return as-is."""
    if not code:
        return ""
    key = code.strip().upper()[:2]
    name = _AIRLINE_CODES.get(key)
    if name:
        return f"{key} - {name}"
    return _clean_text(code)


def _airline_checkin_html(code: str, lang: str = "en") -> str:
    """Return HTML link to manage booking / online check-in for given airline code."""
    if not code:
        return ""
    key = code.strip().upper()[:2]
    url = _AIRLINE_CHECKIN_URLS.get(key)
    if not url:
        info = _lookup_airline(key)
        url = info.get("manage_booking_url", "")
    if not url:
        return ""
    label = "Online Check-in / Buchung verwalten" if lang == "de" else "Online Check-in / Manage Booking"
    name = _AIRLINE_CODES.get(key, "")
    if name:
        label = f"{label} \u2014 {name}"
    return (f'<div style="margin-top:4px;font-size:10px">'
            f'<a href="{url}" target="_blank" style="color:#0066cc;text-decoration:none">'
            f'&#9992; {label}</a></div>')


_MEAL_PLAN_LABELS = {
    "en": {
        "RO": "Room Only", "BB": "With Breakfast", "HB": "Half Board",
        "FB": "Full Board", "AI": "All Inclusive", "UAI": "Ultra All Inclusive",
        "WITH BREAKFAST": "With Breakfast", "HALF BOARD": "Half Board",
        "FULL BOARD": "Full Board", "ALL INCLUSIVE": "All Inclusive",
        "ROOM ONLY": "Room Only", "ULTRA ALL INCLUSIVE": "Ultra All Inclusive",
    },
    "de": {
        "RO": "Nur Zimmer", "BB": "Mit Fr\u00fchst\u00fcck", "HB": "Halbpension",
        "FB": "Vollpension", "AI": "All Inclusive", "UAI": "Ultra All Inclusive",
        "WITH BREAKFAST": "Mit Fr\u00fchst\u00fcck", "HALF BOARD": "Halbpension",
        "FULL BOARD": "Vollpension", "ALL INCLUSIVE": "All Inclusive",
        "ROOM ONLY": "Nur Zimmer", "ULTRA ALL INCLUSIVE": "Ultra All Inclusive",
    },
}


def _meal_label(raw: str, lang: str = "en") -> str:
    if not raw:
        return ""
    key = raw.strip().upper().replace("_", " ")
    return _MEAL_PLAN_LABELS.get(lang, _MEAL_PLAN_LABELS["en"]).get(key, raw)


# Combined Travel Document — all services on one page
# ---------------------------------------------------------------------------

_LABELS = {
    "en": {
        "title": "Travel Documents",
        "booking_ref": "Booking Reference",
        "booking_ref_hint": "Please quote in all correspondence",
        "booking_date": "Booking Date",
        "travelers": "Travelers",
        "pos": "Pos.",
        "service": "Service",
        "date": "Date",
        "from": "From",
        "to": "To",
        "departure": "Departure",
        "arrival": "Arrival",
        "flight_no": "Flight / No.",
        "class": "Class",
        "carrier": "Carrier",
        "pnr": "Booking Code",
        "hotel": "Hotel",
        "room": "Room",
        "meal": "Meal Plan",
        "checkin": "Check-in",
        "checkout": "Check-out",
        "nights": "Nights",
        "payable": "Payable at Property",
        "supplier": "Supplier",
        "supplier_ref": "Supplier Ref.",
        "emergency": "Emergency Contact",
        "remarks": "Remarks",
        "description": "Description",
        "pickup_time": "Pickup Time",
        "flight_time": "Flight Time",
        "accommodation": "Accommodation",
        "transfer_hint": "We advise to be 15 minutes prior at the meeting point.",
        "flight_hint": "Please note that flight times are subject to change.",
        "meeting_point": "Meeting Point",
        "start_time": "Start Time",
        "duration": "Duration",
        "language": "Language",
        "included": "Included",
        "not_included": "Not Included",
        "pax": "Passengers",
        "main_guest": "Main Guest",
    },
    "de": {
        "title": "Reiseunterlagen",
        "booking_ref": "Buchungsnummer",
        "booking_ref_hint": "Bitte bei Zahlung und Schriftverkehr angeben",
        "booking_date": "Buchungsdatum",
        "travelers": "Reisende",
        "pos": "Pos.",
        "service": "Leistung",
        "date": "Datum",
        "from": "Von",
        "to": "Nach",
        "departure": "Abflug",
        "arrival": "Ankunft",
        "flight_no": "Flugnummer",
        "class": "Klasse",
        "carrier": "Fluggesellschaft",
        "pnr": "Buchungscode",
        "hotel": "Hotel",
        "room": "Zimmer",
        "meal": "Verpflegung",
        "checkin": "Check-in",
        "checkout": "Check-out",
        "nights": "N\u00e4chte",
        "payable": "Zahlbar vor Ort",
        "supplier": "Anbieter",
        "supplier_ref": "Anbieter-Ref.",
        "emergency": "Notfallkontakt",
        "remarks": "Hinweise",
        "description": "Beschreibung",
        "pickup_time": "Abholzeit",
        "flight_time": "Flugzeit",
        "accommodation": "Unterkunft",
        "transfer_hint": "Wir empfehlen, 15 Minuten vor dem vereinbarten Zeitpunkt am Treffpunkt zu sein.",
        "flight_hint": "Bitte beachten Sie, dass es sich um voraussichtliche Flugzeiten handelt.",
        "meeting_point": "Treffpunkt",
        "start_time": "Startzeit",
        "duration": "Dauer",
        "language": "Sprache",
        "included": "Inklusive",
        "not_included": "Nicht inklusive",
        "pax": "Reisende",
        "main_guest": "Hauptgast",
    },
}

_COMBINED_CSS = """
@page { size: A4; margin: 15mm 15mm 30mm 15mm; }
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; font-size: 11px; color: #222; line-height: 1.45; }
.doc { max-width: 780px; margin: 0 auto; padding: 16px 24px; }
.header { display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 3px solid #e53935; padding-bottom: 10px; margin-bottom: 14px; }
.header img { height: 60px; }
.header-right { text-align: right; }
.header-right .ref { font-size: 18px; font-weight: 700; color: #333; }
.header-right .label { font-size: 9px; color: #888; text-transform: uppercase; }
.travelers { background: #f8f8f8; border-radius: 6px; padding: 8px 12px; margin-bottom: 14px; font-size: 11px; }
.travelers strong { color: #333; }
.svc { border: 1px solid #e0e0e0; border-radius: 6px; margin-bottom: 10px; overflow: hidden; page-break-inside: avoid; }
.svc-header { background: #f5f5f5; padding: 7px 12px; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #e0e0e0; }
.svc-pos { font-weight: 700; color: #e53935; font-size: 12px; }
.svc-type { font-size: 9px; text-transform: uppercase; letter-spacing: 0.5px; color: #888; background: #fff; border: 1px solid #ddd; border-radius: 3px; padding: 1px 6px; }
.svc-body { padding: 8px 12px; }
.svc-name { font-weight: 600; font-size: 12px; color: #333; margin-bottom: 4px; }
.svc-detail { display: inline-block; margin-right: 16px; margin-bottom: 2px; }
.svc-detail .dl { font-size: 9px; color: #888; text-transform: uppercase; }
.svc-detail .dv { font-size: 11px; font-weight: 500; }
table.legs { width: 100%; border-collapse: collapse; margin: 6px 0; font-size: 10px; }
table.legs th { background: #f0f0f0; text-align: left; padding: 3px 6px; font-weight: 600; font-size: 9px; text-transform: uppercase; color: #555; border-bottom: 1px solid #ddd; }
table.legs td { padding: 3px 6px; border-bottom: 1px solid #f0f0f0; }
.pnr { font-size: 10px; color: #555; margin-top: 4px; }
.pnr strong { color: #333; }
.hint { font-size: 9px; color: #888; font-style: italic; margin-top: 3px; }
.payable { background: #fff8e1; border: 1px solid #ffe082; border-radius: 4px; padding: 4px 8px; font-size: 10px; margin-top: 4px; }
.vdesc { font-size: 10px; color: #555; margin-top: 4px; padding: 4px 8px; background: #fafafa; border-radius: 4px; white-space: pre-line; }
.remarks-section { margin-top: 4px; font-size: 10px; color: #555; }
.remarks-section strong { color: #333; }
.emergency { background: #fff3f3; border: 1px solid #ffcdd2; border-radius: 4px; padding: 4px 8px; margin-top: 4px; font-size: 10px; }
.footer { border-top: 2px solid #e53935; margin-top: 16px; padding-top: 8px; display: flex; justify-content: space-between; align-items: flex-end; font-size: 9px; color: #888; }
.footer img { height: 45px; }
.footer-addr { line-height: 1.5; }
.print-footer { display: none; }
@media screen and (max-width: 480px) {
  .doc { padding: 10px 12px; }
  .header { flex-direction: column; align-items: center; text-align: center; }
  .header img { height: 48px; margin-bottom: 8px; }
  .header-right { text-align: center; }
  .svc-detail { display: block; margin-right: 0; margin-bottom: 4px; }
  table.legs { font-size: 9px; }
  table.legs th, table.legs td { padding: 2px 4px; }
  .footer { flex-direction: column; align-items: center; text-align: center; gap: 8px; }
  .sicherungsschein { padding: 10px !important; font-size: 11px !important; }
}
@media print {
  body { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  .doc { padding: 0; padding-bottom: 50px; }
  .footer { display: none; }
  .print-footer { display: flex; position: fixed; bottom: 0; left: 0; right: 0; justify-content: space-between; align-items: flex-end; padding: 6px 24px; border-top: 2px solid #e53935; font-size: 9px; color: #888; background: #fff; }
  .print-footer img { height: 45px; }
  .print-footer .footer-addr { line-height: 1.5; }
}
"""


def _generate_combined_document(services_data: List[Dict], booking_ref: str, booking_date: str,
                                 pax_info: Dict, lang: str = "en",
                                 emergency_phone: str = "", remarks: str = "",
                                 reseller: str = "", include_reseller_logo: bool = False,
                                 is_marketplace: bool = False) -> str:
    L = {**_LABELS.get(lang, _LABELS["en"]), "_lang": lang}
    logo_uri = _logo_data_uri()
    reseller_logo_uri = _dertour_logo_data_uri() if include_reseller_logo else ""

    # Header
    momira_img = f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else '<span style="font-size:18px;font-weight:700">momira.travel</span>'
    reseller_img = f' <img src="{reseller_logo_uri}" alt="Reseller" style="height:30px;margin-left:8px">' if reseller_logo_uri else ""

    # Travelers
    passengers = pax_info.get("passengers") or []
    travelers = pax_info.get("travelers") or []
    pax_names = pax_info.get("passenger_names") or []
    contact = pax_info.get("contact_name", "") or pax_info.get("contact", "")
    total_pax = pax_info.get("total_pax", 0)
    _title_de = {"Mr": "Herr", "Mrs": "Frau", "Ms": "Frau"}
    travelers_lines = []
    if passengers:
        for i, p in enumerate(passengers, 1):
            t = p.get("title", "")
            if lang == "de":
                t = _title_de.get(t, t)
            full = f"{t} {p.get('first_name', '')} {p.get('last_name', '')}".strip()
            line = f"{i}. {_esc(full)}"
            if i == 1:
                addr_parts = [x for x in [p.get("street", ""), f"{p.get('postal_code', '')} {p.get('city', '')}".strip()] if x]
                if addr_parts:
                    line += f' <span style="font-size:10px;color:#666">({_esc(", ".join(addr_parts))})</span>'
            travelers_lines.append(line)
    elif travelers:
        for i, p in enumerate(travelers, 1):
            t = p.get("title", "")
            name = p.get("name", "")
            full = f"{t} {name}".strip()
            travelers_lines.append(f"{i}. {_esc(full)}")
    elif pax_names:
        for i, n in enumerate(pax_names, 1):
            travelers_lines.append(f"{i}. {_esc(n)}")
    elif contact:
        travelers_lines.append(f"1. {_esc(contact)}")
    travelers_html = "<br>".join(travelers_lines) if travelers_lines else f"{total_pax} {L['pax']}"
    reseller_line = f" &middot; {_esc(reseller)}" if reseller else ""

    # Services — sort by date chronologically, then by logical order within same day
    def _svc_sort_key(s):
        d = s.get("date", "") or s.get("checkin_date", "") or ""
        stype = s.get("type", "")
        # On same day: Transport/Flight first (arrival), then Transfer IN, then Accommodation, then Transfer OUT, then other Transport (departure)
        time_str = s.get("departure_time", "") or s.get("pickup_time", "") or ""
        if stype == "Transfer":
            direction = s.get("direction", "")
            ttype = (s.get("transfer_type", "") or "").upper()
            if direction == "inbound" or ttype == "IN":
                order = 1
            elif direction == "outbound" or ttype == "OUT":
                order = 8
            else:
                order = 5
        elif stype == "Accommodation":
            d = s.get("checkin_date", "") or d
            order = 3
        elif stype in ("Flight", "Transport"):
            order = 2
        else:
            order = 5
        return (d, order, time_str)
    svc_blocks = []
    for idx, svc in enumerate(services_data, 1):
        svc_html = _render_combined_service(svc, idx, L, lang, booking_ref=booking_ref)
        svc_blocks.append(svc_html)

    services_html = "\n".join(svc_blocks)

    # Emergency
    emergency_html = ""
    if emergency_phone:
        emergency_html = f'<div class="emergency"><strong>{L["emergency"]}:</strong> {_esc(emergency_phone)} &middot; info@momira.de</div>'

    # Remarks
    remarks_html = ""
    if remarks:
        remarks_html = f'<div class="remarks-section"><strong>{L["remarks"]}:</strong> {_esc(remarks)}</div>'

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{L["title"]} — {_esc(booking_ref)}</title>
<style>{_COMBINED_CSS}</style>
</head>
<body>
<div class="doc">
  <div class="header">
    <div>{momira_img}{reseller_img}</div>
    <div class="header-right">
      <div class="ref">{_fmt_bnr_html(booking_ref)}</div>
      <div class="label">{L["booking_ref"]}</div>
      <div style="font-size:9px;color:#666;margin-top:1px">{L["booking_ref_hint"]}</div>
      {f'<div style="font-size:10px;margin-top:2px">{L["booking_date"]}: {_esc(booking_date)}</div>' if booking_date else ''}
    </div>
  </div>

  <div class="travelers">
    <strong>{L["travelers"]}{reseller_line}:</strong><br>
    {travelers_html}
  </div>

  {services_html}

  {emergency_html}
  {remarks_html}

  <div class="footer">
    <div class="footer-addr">
      <strong>momira.travel</strong><br>
      Momira Travel GmbH &middot; info@momira.de
    </div>
    {f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else ''}
  </div>
</div>

{_generate_sicherungsschein_html(_is_pauschalreise(services_data), lang) if not is_marketplace else ''}

<div class="footer" style="margin-top:40px">
  <div class="footer-addr">
    <strong>momira.travel</strong><br>
    Momira Travel GmbH &middot; info@momira.de
  </div>
  {f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else ''}
</div>

<div class="print-footer">
  <div class="footer-addr">
    <strong>momira.travel</strong><br>
    Momira Travel GmbH &middot; info@momira.de
  </div>
  {f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else ''}
</div>

</body>
</html>"""


def _render_combined_service(svc: Dict, pos: int, L: Dict, lang: str = "en", booking_ref: str = "") -> str:
    svc_type = svc.get("type", "")

    if svc_type in ("Flight", "Transport"):
        html = _render_combined_transport(svc, pos, L)
    elif svc_type == "Transfer":
        html = _render_combined_transfer(svc, pos, L)
    elif svc_type == "Accommodation":
        html = _render_combined_hotel(svc, pos, L, lang)
    else:
        html = _render_combined_ticket(svc, pos, L)

    svc_bnr = svc.get("booking_ref") if "booking_ref" in svc else booking_ref
    svc_pnr = svc.get("pnr_code", "") or svc.get("booking_code", "")
    if svc_bnr or svc_pnr:
        bnr_label = "Buchungsnummer" if lang == "de" else "Booking Ref"
        parts = []
        if svc_bnr:
            parts.append(f"<strong>{bnr_label}:</strong> {_esc(svc_bnr)}")
        if svc_pnr and svc_pnr != svc_bnr:
            pnr_label = "Buchungscode" if lang == "de" else "PNR"
            parts.append(f"<strong>{pnr_label}:</strong> {_esc(svc_pnr)}")
        ref_html = f'<div style="font-size:10px;color:#666;margin-top:4px;text-align:right">{" &middot; ".join(parts)}</div>'
        html = html.rstrip()
        close_div = html.rfind("</div>")
        if close_div >= 0:
            html = html[:close_div] + ref_html + html[close_div:]
    return html


def _render_supplier_contract_info(svc: Dict, lang: str = "en") -> str:
    """Render contract supplier info block: emergency phone and remarks to show only."""
    emergency = svc.get("supplier_emergency_phone", "")
    rts = svc.get("supplier_remarks_to_show", "")
    if not emergency and not rts:
        return ""
    html = ""
    if emergency:
        elabel = "Notfallkontakt" if lang == "de" else "Emergency Contact"
        html += (f'<div style="background:#fff3f3;border:1px solid #ffcdd2;border-radius:4px;'
                 f'padding:6px 10px;margin-top:4px;font-size:11px">'
                 f'<strong>&#128222; {elabel}:</strong> {_esc(emergency)}</div>')
    if rts:
        html += f'<div style="font-size:10px;color:#555;margin-top:2px;font-style:italic">{_esc(rts)}</div>'
    return html


def _render_combined_transport(svc: Dict, pos: int, L: Dict) -> str:
    _raw_name = svc.get("name", "") or "(unnamed)"
    _raw_name = _translate_transfer_name(_raw_name, L.get("_lang", "en"))
    name = _esc(_raw_name)
    date = _fmt_date(svc.get("date", ""))
    pnr = svc.get("supplier_ref", "") or svc.get("pnr", "")

    # Build legs table from raw data or single row
    legs = svc.get("legs") or []
    if not legs:
        arr_time_str = svc.get("arrival_time", "")
        arr_offset = svc.get("arrival_offset", 0)
        if arr_offset:
            arr_time_str = f"{arr_time_str} (+{arr_offset}d)"
        legs = [{
            "date": date,
            "from": svc.get("departure_location", ""),
            "to": svc.get("arrival_location", ""),
            "departure": svc.get("departure_time", ""),
            "arrival": arr_time_str,
            "flight_no": svc.get("flight_number", ""),
            "class": svc.get("cabin_class", ""),
            "carrier": svc.get("airline", ""),
        }]

    rows = ""
    for leg in legs:
        rows += f"""<tr>
            <td>{_esc(str(leg.get('date', '')))}</td>
            <td>{_esc(str(leg.get('from', '')))}</td>
            <td>{_esc(str(leg.get('to', '')))}</td>
            <td>{_esc(str(leg.get('departure', '')))}</td>
            <td>{_esc(str(leg.get('arrival', '')))}</td>
            <td>{_esc(str(leg.get('flight_no', '')))}</td>
            <td>{_esc(str(leg.get('class', '')))}</td>
            <td>{_esc(_expand_airline(str(leg.get('carrier', ''))))}</td>
        </tr>"""

    _type_map_en = {"Flight": "Flight", "Transport": "Transport"}
    _type_map_de = {"Flight": "Flug", "Transport": "Transport"}
    _tmap = _type_map_de if L.get("_lang") == "de" else _type_map_en
    type_label = _tmap.get(svc.get("type", ""), svc.get("type", "Transport"))
    pnr_html = f'<div class="pnr"><strong>{L["pnr"]}:</strong> {_esc(pnr)}</div>' if pnr else ""
    tickets = svc.get("ticket_numbers", "")
    _tickets_lbl = "Ticket(s)" if L.get("_lang") != "de" else "Ticket(s)"
    tickets_html = f'<div class="pnr"><strong>{_tickets_lbl}:</strong> {_esc(tickets)}</div>' if tickets else ""
    baggage = svc.get("baggage_allowance", "")
    baggage_label = "Freigepäck" if L.get("_lang") == "de" else "Baggage"
    baggage_html = f'<div class="pnr"><strong>{baggage_label}:</strong> {_esc(baggage)}</div>' if baggage else ""
    operated = svc.get("operated_by", "")
    operated_label = "Durchgeführt von" if L.get("_lang") == "de" else "Operated by"
    operated_html = f'<div class="pnr"><strong>{operated_label}:</strong> {_esc(operated)}</div>' if operated else ""
    vdesc = _translate_transfer_name(svc.get("voucher_description", ""), L.get("_lang", "en"))
    vdesc_html = f'<div class="vdesc">{_esc(vdesc)}</div>' if vdesc else ""
    hint = L.get("flight_hint", "")
    _carrier_code = svc.get("airline", "")
    if not _carrier_code and legs:
        _carrier_code = str(legs[0].get("carrier", ""))
    # Prefer airline code from flight number (more reliable than TC API carrier field)
    _fn_for_carrier = svc.get("flight_number", "") or (legs[0].get("flight_no", "") if legs else "")
    if _fn_for_carrier:
        _m_fc = re.match(r'^([A-Z]{2})', str(_fn_for_carrier).strip().upper())
        if _m_fc and _m_fc.group(1) in _AIRLINE_CODES:
            _carrier_code = _m_fc.group(1)
    lang_code = L.get("_lang", "en")
    checkin_html = _airline_checkin_html(_carrier_code, lang_code)
    checkin_reminder = ""
    if checkin_html:
        _reminder_text = "Bitte vergessen Sie nicht den Online Check-in vor Ihrem Flug." if lang_code == "de" else "Please do not forget to complete your online check-in before your flight."
        checkin_reminder = f'<div style="font-size:10px;color:#555;font-style:italic;margin-top:2px">{_reminder_text}</div>'

    return f"""<div class="svc">
  <div class="svc-header">
    <span class="svc-pos">{pos}</span>
    <span class="svc-type">{type_label}</span>
  </div>
  <div class="svc-body">
    <div class="svc-name">{name}</div>
    <table class="legs">
      <thead><tr>
        <th>{L["date"]}</th><th>{L["from"]}</th><th>{L["to"]}</th>
        <th>{L["departure"]}</th><th>{L["arrival"]}</th>
        <th>{L["flight_no"]}</th><th>{L["class"]}</th><th>{L["carrier"]}</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>
    {checkin_html}
    {checkin_reminder}
    {pnr_html}
    {tickets_html}
    {baggage_html}
    {operated_html}
    {_render_supplier_contract_info(svc, L.get("_lang", "en"))}
    <div class="hint">{_esc(hint)}</div>
    {vdesc_html}
  </div>
</div>"""


_TRANSFER_NAME_PREFIX_DE = [
    ("One-way transfer", "Einweg-Transfer"),
    ("One way transfer", "Einweg-Transfer"),
    ("Round-trip transfer", "Hin- und Rücktransfer"),
    ("Round trip transfer", "Hin- und Rücktransfer"),
    ("Return transfer", "Rücktransfer"),
    ("Private transfer", "Privater Transfer"),
    ("Shared transfer", "Sammeltransfer"),
    ("Shuttle transfer", "Shuttle-Transfer"),
    ("Transfer from", "Transfer von"),
    ("Transfer to", "Transfer nach"),
    ("Transfer", "Transfer"),
]

_TRANSFER_WORDS_DE = {
    "child seat": "Kindersitz", "baby seat": "Babysitz",
    "one-way": "Einweg", "round-trip": "Hin- und Rückfahrt",
    "year old": "Jahre alt", "years old": "Jahre alt",
    "y old": "Jahre alt",
    "harbour": "Hafen", "harbor": "Hafen", "port": "Hafen",
    "pier": "Pier", "island": "Insel",
    "hotel": "Hotel", "airport": "Flughafen", "station": "Bahnhof",
    "city center": "Stadtzentrum", "city centre": "Stadtzentrum",
    "downtown": "Stadtzentrum",
    "private": "Privat", "shared": "Sammel",
    "with": "mit", "without": "ohne",
    "and": "und", "or": "oder", "for": "für",
    "from": "von", "to": "nach",
}


def _translate_transfer_name(name: str, lang: str) -> str:
    if lang != "de" or not name:
        return name
    result = name
    for en, de in _TRANSFER_NAME_PREFIX_DE:
        if result.lower().startswith(en.lower()):
            result = de + result[len(en):]
            break
    import re
    for en_phrase, de_phrase in sorted(_TRANSFER_WORDS_DE.items(), key=lambda x: -len(x[0])):
        result = re.sub(r'\b' + re.escape(en_phrase) + r'\b', de_phrase, result, flags=re.IGNORECASE)
    return result


def _render_combined_transfer(svc: Dict, pos: int, L: Dict) -> str:
    _raw_name = svc.get("name", "") or "(unnamed)"
    _raw_name = _translate_transfer_name(_raw_name, L.get("_lang", "en"))
    name = _esc(_raw_name)
    date = _fmt_date(svc.get("date", ""))
    pickup = svc.get("pickup_location", "") or svc.get("accommodation", "")
    dropoff = svc.get("dropoff_location", "") or svc.get("hub", "")
    pickup_time = svc.get("pickup_time", "") or svc.get("departure_time", "")
    flight_time = svc.get("flight_time", "")
    flight_number = svc.get("flight_number", "")
    supplier = svc.get("supplier", "")
    vdesc = _translate_transfer_name(svc.get("voucher_description", ""), L.get("_lang", "en"))
    vdesc_html = f'<div class="vdesc">{_esc(vdesc)}</div>' if vdesc else ""

    _svc_type = svc.get("service_type", "") or svc.get("transfer_type", "")
    if _svc_type.upper() in ("IN", "OUT"):
        _svc_type = svc.get("service_type", "")
    _vehicle = svc.get("vehicle_type", "")
    if _vehicle.upper() in ("IN", "OUT"):
        _vehicle = ""
    _svc_type_de = {"PRIVATE": "Privat", "Private": "Privat",
                    "SHARED": "Sammeltransfer", "Shared": "Sammeltransfer",
                    "SHUTTLE": "Shuttle", "Shuttle": "Shuttle"}
    _vehicle_de = {"CAR": "PKW", "MINIVAN": "Minivan", "MINIBUS": "Minibus", "BUS": "Bus",
                   "Car": "PKW", "Minivan": "Minivan", "Minibus": "Minibus", "Bus": "Bus"}
    if L.get("_lang") == "de":
        _svc_type = _svc_type_de.get(_svc_type, _svc_type.capitalize() if _svc_type else "")
        _vehicle = _vehicle_de.get(_vehicle, _vehicle.capitalize() if _vehicle else "")
    else:
        _svc_type = _svc_type.capitalize() if _svc_type else ""
        _vehicle = _vehicle.capitalize() if _vehicle else ""

    details = []
    if date:
        details.append(f'<span class="svc-detail"><span class="dl">{L["date"]}</span><br><span class="dv">{_esc(date)}</span></span>')
    if _svc_type:
        _type_lbl = "Serviceart" if L.get("_lang") == "de" else "Service type"
        details.append(f'<span class="svc-detail"><span class="dl">{_type_lbl}</span><br><span class="dv">{_esc(_svc_type)}</span></span>')
    if _vehicle:
        _veh_lbl = "Fahrzeug" if L.get("_lang") == "de" else "Vehicle"
        details.append(f'<span class="svc-detail"><span class="dl">{_veh_lbl}</span><br><span class="dv">{_esc(_vehicle)}</span></span>')
    if pickup:
        details.append(f'<span class="svc-detail"><span class="dl">{L["from"]}</span><br><span class="dv">{_esc(pickup)}</span></span>')
    if dropoff:
        details.append(f'<span class="svc-detail"><span class="dl">{L["to"]}</span><br><span class="dv">{_esc(dropoff)}</span></span>')
    if pickup_time and flight_time and pickup_time == flight_time:
        _time_lbl = "Abholzeit / Flugzeit" if L.get("_lang") == "de" else "Pickup / Flight time"
        details.append(f'<span class="svc-detail"><span class="dl">{_time_lbl}</span><br><span class="dv">{_esc(pickup_time)}</span></span>')
    else:
        if pickup_time:
            details.append(f'<span class="svc-detail"><span class="dl">{L["pickup_time"]}</span><br><span class="dv">{_esc(pickup_time)}</span></span>')
        else:
            _missing_lbl = "Abholzeit fehlt!" if L.get("_lang") == "de" else "Pickup time missing!"
            details.append(f'<span class="svc-detail"><span class="dl" style="color:#e53935">{L["pickup_time"]}</span><br><span class="dv" style="color:#e53935;font-weight:700">{_missing_lbl}</span></span>')
        if flight_time:
            details.append(f'<span class="svc-detail"><span class="dl">{L["flight_time"]}</span><br><span class="dv">{_esc(flight_time)}</span></span>')

    remarks_raw = svc.get("remarks", "")
    _remarks_label = "Hinweise" if L.get("_lang") == "de" else "Remarks"
    remarks_html = f'<div style="font-size:11px;color:#444;margin-top:6px;white-space:pre-line"><strong>{_remarks_label}:</strong><br>{_esc(remarks_raw)}</div>' if remarks_raw else ""
    provider = svc.get("provider", "")
    provider_html = f'<div class="pnr"><strong>{L["supplier"]}:</strong> {_esc(provider)}</div>' if provider else ""
    sup = svc.get("supplier", "")
    sup_html = f'<div class="pnr"><strong>{L["supplier"]}:</strong> {_esc(sup)}</div>' if sup and sup != provider else ""

    return f"""<div class="svc">
  <div class="svc-header">
    <span class="svc-pos">{pos}</span>
    <span class="svc-type">{"Transfer" if L.get("_lang") != "de" else "Transfer"}</span>
  </div>
  <div class="svc-body">
    <div class="svc-name">{name}</div>
    <div>{"".join(details)}</div>
    {provider_html}
    {sup_html}
    {_render_supplier_contract_info(svc, L.get("_lang", "en"))}
    <div class="hint">{_esc(L["transfer_hint"])}</div>
    {vdesc_html}
    {remarks_html}
  </div>
</div>"""


def _render_combined_hotel(svc: Dict, pos: int, L: Dict, lang: str = "en") -> str:
    name = _esc(svc.get("hotel_name", "") or svc.get("name", "") or "(unnamed)")
    room = svc.get("room_type", "")
    meal = _meal_label(svc.get("meal_type", ""), lang)
    checkin = _fmt_date(svc.get("checkin_date", "") or svc.get("date", ""))
    checkout = _fmt_date(svc.get("checkout_date", ""))
    nights = svc.get("num_nights", "")
    payable = svc.get("payable_at_property", "")
    vdesc = svc.get("voucher_description", "")
    vdesc_html = f'<div class="vdesc">{_esc(vdesc)}</div>' if vdesc else ""

    details = []
    if checkin:
        details.append(f'<span class="svc-detail"><span class="dl">{L["checkin"]}</span><br><span class="dv">{_esc(checkin)}</span></span>')
    if checkout:
        details.append(f'<span class="svc-detail"><span class="dl">{L["checkout"]}</span><br><span class="dv">{_esc(checkout)}</span></span>')
    if nights:
        details.append(f'<span class="svc-detail"><span class="dl">{L["nights"]}</span><br><span class="dv">{nights}</span></span>')
    if meal:
        details.append(f'<span class="svc-detail"><span class="dl">{L["meal"]}</span><br><span class="dv">{_esc(meal)}</span></span>')
    if room:
        details.append(f'<span class="svc-detail"><span class="dl">{L["room"]}</span><br><span class="dv">{_esc(room)}</span></span>')

    provider = svc.get("provider", "")
    booking_ref = svc.get("accomm_booking_ref", "") or svc.get("supplier_ref", "")
    supplier = svc.get("supplier", "")
    provider_html = f'<div class="pnr"><strong>{L["supplier"]}:</strong> {_esc(provider)}</div>' if provider else ""
    sup_html = f'<div class="pnr"><strong>{L["supplier"]}:</strong> {_esc(supplier)}</div>' if supplier and supplier != provider else ""
    ref_html = f'<div class="pnr"><strong>{L["supplier_ref"]}:</strong> {_esc(booking_ref)}</div>' if booking_ref else ""
    payable_html = f'<div class="payable"><strong>{L["payable"]}:</strong> {_esc(payable)}</div>' if payable else ""
    h_addr = svc.get("hotel_address", "")
    h_phone = svc.get("hotel_phone", "")
    h_maps = svc.get("hotel_maps_url", "")
    import urllib.parse as _up
    if not h_maps:
        _q = f"{svc.get('name', '')} {h_addr}".strip() if h_addr else f"{svc.get('name', '')} {svc.get('destination', '')}".strip()
        if _q:
            h_maps = f"https://www.google.com/maps/search/?api=1&query={_up.quote(_q)}"
    h_website = svc.get("hotel_website", "")
    _addr_parts = []
    if h_addr:
        if h_maps:
            _addr_parts.append(f'<a href="{_esc(h_maps)}" target="_blank" style="color:#1a73e8;text-decoration:none">{_esc(h_addr)}</a>')
        else:
            _addr_parts.append(_esc(h_addr))
    if h_phone:
        _addr_parts.append(f"Tel: {_esc(h_phone)}")
    addr_html = f'<div style="font-size:11px;color:#555;margin:2px 0">{" &middot; ".join(_addr_parts)}</div>' if _addr_parts else ""
    _links_parts = []
    if h_maps and not h_addr:
        _links_parts.append(f'<a href="{_esc(h_maps)}" target="_blank" style="color:#1a73e8;text-decoration:none">📍 Google Maps</a>')
    if h_website:
        _web_lbl = "Hotel Website" if lang != "de" else "Hotel-Webseite"
        _w = h_website if h_website.startswith("http") else f"https://{h_website}"
        _links_parts.append(f'<a href="{_esc(_w)}" target="_blank" style="color:#1a73e8;text-decoration:none">🌐 {_web_lbl}</a>')
    links_html = f'<div style="font-size:11px;margin:2px 0">{" &middot; ".join(_links_parts)}</div>' if _links_parts else ""
    remarks_raw = svc.get("remarks", "")
    comments_raw = svc.get("comments", "")
    all_remarks = _filter_hotel_remarks("\n".join(filter(None, [remarks_raw, comments_raw])))
    _h_remarks_lbl = "Hinweise" if lang == "de" else "Remarks"
    remarks_html = f'<div style="font-size:11px;color:#444;margin-top:6px;white-space:pre-line"><strong>{_h_remarks_lbl}:</strong><br>{_esc(all_remarks)}</div>' if all_remarks else ""

    return f"""<div class="svc">
  <div class="svc-header">
    <span class="svc-pos">{pos}</span>
    <span class="svc-type">{L["hotel"]}</span>
  </div>
  <div class="svc-body">
    <div class="svc-name">{name}</div>
    {addr_html}
    {links_html}
    <div>{"".join(details)}</div>
    {provider_html}
    {sup_html}
    {_render_supplier_contract_info(svc, L.get("_lang", "en"))}
    {ref_html}
    {payable_html}
    {vdesc_html}
    {remarks_html}
  </div>
</div>"""


def _render_combined_ticket(svc: Dict, pos: int, L: Dict) -> str:
    name = _esc(svc.get("name", "") or "(unnamed)")
    date = _fmt_date(svc.get("date", ""))
    start_time = svc.get("start_time", "")
    meeting = svc.get("meeting_point", "")
    ticket_adults = svc.get("ticket_adults", 0)
    ticket_children = svc.get("ticket_children", 0)
    vdesc = svc.get("voucher_description", "")
    vdesc_html = f'<div class="vdesc">{_esc(vdesc)}</div>' if vdesc else ""

    details = []
    if date:
        details.append(f'<span class="svc-detail"><span class="dl">{L["date"]}</span><br><span class="dv">{_esc(date)}</span></span>')
    if start_time:
        details.append(f'<span class="svc-detail"><span class="dl">{L["start_time"]}</span><br><span class="dv">{_esc(start_time)}</span></span>')
    if meeting:
        details.append(f'<span class="svc-detail"><span class="dl">{L["meeting_point"]}</span><br><span class="dv">{_esc(meeting)}</span></span>')

    pax_parts = []
    _is_de = L.get("_lang") == "de"
    if ticket_adults:
        _a_lbl = "Erwachsener" if _is_de and int(ticket_adults) == 1 else ("Erwachsene" if _is_de else ("Adult" if int(ticket_adults) == 1 else "Adults"))
        pax_parts.append(f"{ticket_adults} {_a_lbl}")
    if ticket_children:
        _c_lbl = "Kind" if _is_de and int(ticket_children) == 1 else ("Kinder" if _is_de else ("Child" if int(ticket_children) == 1 else "Children"))
        pax_parts.append(f"{ticket_children} {_c_lbl}")
    pax_str = ", ".join(pax_parts)
    if pax_str:
        details.append(f'<span class="svc-detail"><span class="dl">{L["pax"]}</span><br><span class="dv">{_esc(pax_str)}</span></span>')

    remarks_raw = svc.get("remarks", "")
    _t_remarks_lbl = "Hinweise" if _is_de else "Remarks"
    remarks_html = f'<div style="font-size:11px;color:#444;margin-top:6px;white-space:pre-line"><strong>{_t_remarks_lbl}:</strong><br>{_esc(remarks_raw)}</div>' if remarks_raw else ""
    supplier = svc.get("supplier", "")
    sup_html = f'<div class="pnr"><strong>{L["supplier"]}:</strong> {_esc(supplier)}</div>' if supplier else ""

    return f"""<div class="svc">
  <div class="svc-header">
    <span class="svc-pos">{pos}</span>
    <span class="svc-type">{"Ausflug / Ticket" if _is_de else "Excursion / Ticket"}</span>
  </div>
  <div class="svc-body">
    <div class="svc-name">{name}</div>
    <div>{"".join(details)}</div>
    {sup_html}
    {_render_supplier_contract_info(svc, L.get("_lang", "en"))}
    {vdesc_html}
    {remarks_html}
  </div>
</div>"""


def _wrap_voucher(*, logo_uri, booking_ref, booking_date="", badge_class, badge_text,
                  service_name, route_html, cells_html, emergency_html, remarks_html,
                  is_marketplace=False, supplier_ref="", reseller_logo_uri="",
                  voucher_description="", lang="de") -> str:
    momira_img = f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else '<span style="font-size:18px;font-weight:700">momira.travel</span>'
    reseller_img = ""  # never show reseller/tour logo on vouchers

    if is_marketplace and supplier_ref:
        header_ref_label = "Buchungsnummer"
        header_ref_value = supplier_ref
        header_ref_html = _fmt_bnr_html(supplier_ref)
        header_ref_subtitle = "Bitte bei Zahlung und Schriftverkehr angeben"
        footer_internal = f'<div style="font-size:10px;color:#999;margin-top:2px">Booking: {_esc(booking_ref)}</div>'
    else:
        header_ref_label = "Buchungsnummer"
        header_ref_value = booking_ref
        header_ref_html = _fmt_bnr_html(booking_ref)
        header_ref_subtitle = "Bitte bei Zahlung und Schriftverkehr angeben"
        footer_internal = ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Voucher — {_esc(header_ref_value)}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="voucher">
  <div class="v-header">
    <div class="v-header-logos">{momira_img}{reseller_img}</div>
    <div class="v-header-right">
      <div class="value" style="font-size:18px;font-weight:700">{header_ref_html}</div>
      <div class="label">{header_ref_label}</div>
      <div style="font-size:9px;color:#666;margin-top:2px">{header_ref_subtitle}</div>
    </div>
  </div>

  <div class="v-type-badge {badge_class}{' v-type-badge-marketplace' if is_marketplace else ''}">{_esc(badge_text)}</div>

  <div class="v-body">
    <div class="v-service-name">{_esc(service_name)}</div>
    {route_html}
    <div class="v-grid">
      {cells_html}
    </div>
    {emergency_html}
    {f'<div class="v-remarks"><div class="v-remarks-label">Description</div><div class="v-remarks-text">{_esc(voucher_description)}</div></div>' if voucher_description and not is_marketplace else ''}
    {remarks_html}
  </div>

  <div class="v-footer">
    <div class="v-footer-text">Booking date: {_esc(booking_date)}{footer_internal}</div>
    <div class="v-footer-brand">Momira Travel GmbH &middot; info@momira.de</div>
  </div>
  <div class="v-footer-note">Please provide this voucher to your service provider upon arrival.</div>
</div>

{_generate_sicherungsschein_html(False, lang) if not is_marketplace else ''}

</body>
</html>"""


def _make_printable_html(html: str) -> str:
    """Add auto-print script so the page triggers the browser print dialog on load."""
    script = (
        "<script>"
        "window.onload=function(){"
        "  setTimeout(function(){window.print();},400);"
        "  window.onafterprint=function(){window.close();};"
        "};"
        "</script>"
    )
    return html.replace("</body>", script + "</body>")


def _generate_accommodation_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    cells = []
    cells.append(("Hotel", d.get("hotel_name", "")))
    if d.get("room_type"):
        cells.append(("Room Type", d["room_type"]))
    cells.append(("Meal Type", _meal_label(d.get("meal_type", ""), d.get("lang", "en"))))
    if d.get("checkin_date"):
        cells.append(("Check-in", _fmt_date(d["checkin_date"])))
    if d.get("checkout_date"):
        cells.append(("Check-out", _fmt_date(d["checkout_date"])))
    if d.get("num_nights"):
        cells.append(("Nights", str(d["num_nights"])))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", _shorten_reseller_name(d["reseller"]) if d.get("is_marketplace") else d["reseller"]))
    if d.get("provider"):
        cells.append(("Provider", d["provider"]))
    if d.get("accomm_booking_ref"):
        cells.append(("Booking Ref.", d["accomm_booking_ref"]))
    if d.get("payable_at_property"):
        cells.append(("Payable at Property", d["payable_at_property"]))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    reseller_logo_uri = _dertour_logo_data_uri() if d.get("include_reseller_logo") else ""

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="accommodation",
        badge_text="Accommodation Voucher",
        service_name=d.get("service_name", ""),
        route_html="",
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
        reseller_logo_uri=reseller_logo_uri,
        voucher_description=d.get("voucher_description", ""),
        lang=d.get("lang", "de"),
    )


def _generate_voucher_html(data: Dict[str, Any]) -> str:
    svc_type = data.get("service_type", "Transfer")
    if svc_type == "Transfer":
        return _generate_transfer_voucher(data)
    elif svc_type == "Flight":
        return _generate_flight_voucher(data)
    elif svc_type == "Transport":
        return _generate_transport_voucher(data)
    elif svc_type == "Accommodation":
        return _generate_accommodation_voucher(data)
    else:
        return _generate_ticket_voucher(data)


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

def _get_booking_client():
    from travelcompositor_api import TravelCompositorAPI
    return TravelCompositorAPI()


def _service_missing_fields(svc: Dict) -> List[str]:
    """Return list of missing required fields for a service."""
    missing = []
    svc_type = svc.get("type", "")
    name = svc.get("name", "") or svc.get("hotel_name", "")
    if not name:
        missing.append("Name")
    date_val = svc.get("date", "") or svc.get("checkin_date", "")
    if not date_val:
        missing.append("Date")
    if svc_type == "Accommodation":
        if not svc.get("room_type"):
            missing.append("Room")
        if not svc.get("checkout_date"):
            missing.append("Check-out")
    elif svc_type == "Transfer":
        if not svc.get("pickup_location") and not svc.get("dropoff_location"):
            missing.append("Route")
        if not svc.get("pickup_time") and not svc.get("departure_time"):
            missing.append("Pickup time")
    elif svc_type in ("Flight", "Transport"):
        if not svc.get("departure_location") and not svc.get("arrival_location"):
            missing.append("Route")
        if svc_type == "Flight":
            if not svc.get("flight_number") and not svc.get("airline"):
                missing.append("Flight info")
    return missing


def _render_combined_mode(services, pax, bnr, booking, client=None):
    """UI for combined travel document — all services on one page."""
    _vlang = st.session_state.get("voucher_lang_radio", "Deutsch")
    lang_code = "de" if _vlang == "Deutsch" else "en"

    # Sort services chronologically before display
    def _initial_sort_key(s):
        d = s.get("date", "") or s.get("checkin_date", "") or ""
        stype = s.get("type", "")
        time_str = s.get("departure_time", "") or s.get("pickup_time", "") or ""
        if stype == "Transfer":
            ttype = (s.get("transfer_type", "") or "").upper()
            order = 1 if ttype == "IN" else (8 if ttype == "OUT" else 5)
        elif stype == "Accommodation":
            d = s.get("checkin_date", "") or d
            order = 3
        elif stype in ("Flight", "Transport"):
            order = 2
        else:
            order = 5
        return (d, order, time_str)
    sorted_indices = sorted(range(len(services)), key=lambda i: _initial_sort_key(services[i]))
    services = [services[i] for i in sorted_indices]

    # Assign stable IDs to each service (survives reordering)
    for i, svc in enumerate(services):
        if "_sid" not in svc:
            svc["_sid"] = f"{svc.get('type','')[:3]}_{svc.get('date','')[:10]}_{svc.get('name','')[:20]}_{i}"

    # Reorderable service list — store indices into the sorted services list
    if "vcomb_order" not in st.session_state or len(st.session_state.vcomb_order) != len(services):
        st.session_state.vcomb_order = list(range(len(services)))
    order = st.session_state.vcomb_order

    st.markdown("**Select services to include:** *(use ▲ ▼ to reorder)*")
    selected = []
    for pos, orig_i in enumerate(order):
        svc = services[orig_i]
        sid = svc["_sid"]
        missing = _service_missing_fields(svc)
        cols = st.columns([0.6, 0.05, 0.05, 0.3])
        label = f"[{svc['type']}] {svc.get('name', '') or '(unnamed)'} — {_fmt_date(svc.get('date', ''))}"
        if missing:
            label += f" ⚠"
        with cols[0]:
            checked = st.checkbox(label, value=True, key=f"vcomb_{sid}")
        with cols[1]:
            if pos > 0 and st.button("▲", key=f"vcomb_up_{sid}"):
                order[pos], order[pos - 1] = order[pos - 1], order[pos]
                st.session_state.vcomb_order = order
                st.session_state.pop("vcomb_generated", None)
                st.rerun()
        with cols[2]:
            if pos < len(order) - 1 and st.button("▼", key=f"vcomb_dn_{sid}"):
                order[pos], order[pos + 1] = order[pos + 1], order[pos]
                st.session_state.vcomb_order = order
                st.session_state.pop("vcomb_generated", None)
                st.rerun()
        if checked:
            selected.append((sid, svc))
        if missing:
            st.markdown(f'<span style="color:#e53935;font-size:12px">⚠ Service {pos+1}: missing {", ".join(missing)}</span>', unsafe_allow_html=True)

    if not selected:
        st.warning("Select at least one service.")
        return

    # Editable fields per service
    st.markdown("---")
    st.markdown("**Edit service details** *(adjust before generating)*")
    edited_services = []
    for idx, (sid, svc) in enumerate(selected):
        svc_type = svc.get("type", "")
        svc_name = svc.get("name", "") or svc.get("hotel_name", "") or "(unnamed)"
        svc_missing = _service_missing_fields(svc)
        exp_label = f"{idx+1}. [{svc_type}] {svc_name}"
        if svc_missing:
            exp_label += f" ⚠ ({', '.join(svc_missing)})"
        with st.expander(exp_label, expanded=bool(svc_missing)):
            ed = dict(svc)
            if svc_type == "Accommodation":
                ed["hotel_name"] = st.text_input("Hotel name", value=svc.get("hotel_name", "") or svc.get("name", ""), key=f"vce_hn_{sid}")
                c1, c2, c3 = st.columns(3)
                with c1:
                    ed["checkin_date"] = st.text_input("Check-in", value=svc.get("checkin_date", "") or svc.get("date", ""), key=f"vce_ci_{sid}")
                with c2:
                    ed["checkout_date"] = st.text_input("Check-out", value=svc.get("checkout_date", ""), key=f"vce_co_{sid}")
                with c3:
                    ed["num_nights"] = st.text_input("Nights", value=str(svc.get("num_nights", "")), key=f"vce_ni_{sid}")
                ed["room_type"] = st.text_input("Room", value=svc.get("room_type", ""), key=f"vce_rm_{sid}")
                ed["meal_type"] = st.text_input("Meal plan", value=svc.get("meal_type", ""), key=f"vce_ml_{sid}")
                ed["hotel_address"] = st.text_input("Address", value=svc.get("hotel_address", ""), key=f"vce_ha_{sid}")
                ed["hotel_phone"] = st.text_input("Phone", value=svc.get("hotel_phone", ""), key=f"vce_hp_{sid}")
                ed["hotel_website"] = st.text_input("Hotel website", value=svc.get("hotel_website", ""), key=f"vce_hw_{sid}", placeholder="e.g. www.paradisebeachresort.com")
                ed["remarks"] = st.text_area("Remarks", value=svc.get("remarks", ""), key=f"vce_rk_{sid}", height=100)
            elif svc_type == "Transfer":
                ed["name"] = st.text_input("Name", value=svc.get("name", ""), key=f"vce_nm_{sid}")
                c1, c2 = st.columns(2)
                with c1:
                    ed["date"] = st.text_input("Date", value=svc.get("date", ""), key=f"vce_dt_{sid}")
                with c2:
                    ed["transfer_type"] = st.text_input("Type", value=svc.get("transfer_type", "") or svc.get("vehicle_type", ""), key=f"vce_tt_{sid}")
                c3, c4 = st.columns(2)
                with c3:
                    ed["pickup_location"] = st.text_input("From", value=svc.get("pickup_location", ""), key=f"vce_fr_{sid}")
                with c4:
                    ed["dropoff_location"] = st.text_input("To", value=svc.get("dropoff_location", ""), key=f"vce_to_{sid}")
                c5, c6, c7 = st.columns(3)
                with c5:
                    ed["pickup_time"] = st.text_input("Pickup time (HH:MM)", value=svc.get("pickup_time", ""), key=f"vce_pt_{sid}", placeholder="z.B. 14:30")
                    if not ed["pickup_time"]:
                        st.error("⚠️ Abholzeit fehlt! Bitte im Format HH:MM eintragen (z.B. 06:30)")
                with c6:
                    ed["flight_time"] = st.text_input("Flight time", value=svc.get("flight_time", ""), key=f"vce_ft_{sid}")
                with c7:
                    ed["flight_number"] = st.text_input("Flight no.", value=svc.get("flight_number", ""), key=f"vce_fn_{sid}")
                ed["remarks"] = st.text_area("Remarks", value=svc.get("remarks", ""), key=f"vce_rk_{sid}", height=60)
            elif svc_type in ("Flight", "Transport"):
                ed["name"] = st.text_input("Name", value=svc.get("name", ""), key=f"vce_nm_{sid}")
                ed["date"] = st.text_input("Date", value=svc.get("date", ""), key=f"vce_dt_{sid}")
                c1, c2 = st.columns(2)
                with c1:
                    ed["departure_location"] = st.text_input("From", value=svc.get("departure_location", ""), key=f"vce_fr_{sid}")
                with c2:
                    ed["arrival_location"] = st.text_input("To", value=svc.get("arrival_location", ""), key=f"vce_to_{sid}")
                ed["remarks"] = st.text_area("Remarks", value=svc.get("remarks", ""), key=f"vce_rk_{sid}", height=60)
            else:
                ed["name"] = st.text_input("Name", value=svc.get("name", ""), key=f"vce_nm_{sid}")
                ed["date"] = st.text_input("Date", value=svc.get("date", ""), key=f"vce_dt_{sid}")
                ed["remarks"] = st.text_area("Remarks", value=svc.get("remarks", ""), key=f"vce_rk_{sid}", height=60)
            ed["voucher_description"] = st.text_area("Voucher description", value=svc.get("voucher_description", ""), key=f"vce_vd_{sid}", height=60)
            edited_services.append(ed)
    selected = edited_services

    # Common fields
    st.markdown("---")
    reseller = st.text_input("Reseller", value=pax.get("reseller", ""), key="vcomb_reseller")
    _sc = (pax.get("sales_channel") or "").upper()
    _pay_raw = pax.get("payment") or ""
    _pay_str = str(_pay_raw) if not isinstance(_pay_raw, dict) else _pay_raw.get("type", "")
    _res = (reseller or "").upper().replace(" ", "")
    is_marketplace = ("MARKETPLACE" in _sc or "MARKETPLACE" in _pay_str.upper() or "DERTOUR" in _res)
    include_reseller_logo = is_marketplace and "dertour" in reseller.lower().replace(" ", "").replace("ö", "o")

    emergency_phone = st.text_input("Emergency phone", value="", key="vcomb_emergency")
    remarks = st.text_area("General remarks", value="", key="vcomb_remarks", height=80)

    # Enrich services with contract supplier details (legal name, emergency phone, remarks)
    _enrich_supplier_info(selected, client)

    # Generate on button click
    st.divider()
    L = _LABELS.get(lang_code, _LABELS["en"])

    gen_label = "Reisedokument generieren" if lang_code == "de" else "Generate travel document"
    if st.button(gen_label, type="primary", key="vcomb_generate"):
        st.session_state["vcomb_generated"] = True
        st.session_state["vcomb_generated_services"] = selected
        st.session_state["vcomb_generated_params"] = {
            "booking_ref": bnr,
            "booking_date": _fmt_date(pax.get("booking_date", "")),
            "pax_info": pax,
            "lang": lang_code,
            "emergency_phone": emergency_phone,
            "remarks": remarks,
            "reseller": reseller,
            "include_reseller_logo": include_reseller_logo,
            "is_marketplace": is_marketplace,
        }
        st.rerun()

    if not st.session_state.get("vcomb_generated"):
        return

    gen_services = st.session_state.get("vcomb_generated_services", selected)
    gen_params = st.session_state.get("vcomb_generated_params", {})

    # Re-enrich in case session_state serialization lost supplier info
    _enrich_supplier_info(gen_services, client)

    st.subheader(L["title"])

    html = _generate_combined_document(
        services_data=gen_services,
        booking_ref=gen_params.get("booking_ref", bnr),
        booking_date=gen_params.get("booking_date", ""),
        pax_info=gen_params.get("pax_info", pax),
        lang=gen_params.get("lang", lang_code),
        emergency_phone=gen_params.get("emergency_phone", ""),
        remarks=gen_params.get("remarks", ""),
        reseller=gen_params.get("reseller", ""),
        include_reseller_logo=gen_params.get("include_reseller_logo", False),
        is_marketplace=gen_params.get("is_marketplace", False),
    )
    st.components.v1.html(html, height=2000, scrolling=True)

    # Validate: transfers must have pickup time
    _transfer_missing_pickup = [
        s.get("name", "?") for s in gen_services
        if s.get("type") == "Transfer" and not (s.get("pickup_time") or s.get("departure_time"))
    ]
    if _transfer_missing_pickup:
        _tmsg = "Folgende Transfers haben keine Abholzeit:" if _is_de_btn else "The following transfers are missing a pickup time:"
        st.error(f"**{_tmsg}** {', '.join(_transfer_missing_pickup)}")
        st.warning("Bitte Abholzeit eintragen bevor der Voucher heruntergeladen werden kann." if _is_de_btn else "Please enter a pickup time before downloading the voucher.")
        return

    # Validate: passenger last name match
    _booking_pax = gen_params.get("pax_info", pax) or {}
    _booking_last_names = set()
    for _bp in (_booking_pax.get("passengers") or []):
        _ln = (_bp.get("last_name") or "").strip().lower()
        if _ln:
            _booking_last_names.add(_ln)
    if not _booking_last_names:
        _cn = (_booking_pax.get("contact_name") or "").strip()
        if _cn:
            _parts = _cn.rsplit(" ", 1)
            if len(_parts) > 1:
                _booking_last_names.add(_parts[1].lower())
    if _booking_last_names:
        for _svc in gen_services:
            _svc_pax = _svc.get("_raw", {}).get("passengers") or _svc.get("_raw", {}).get("person") or []
            for _sp in (_svc_pax if isinstance(_svc_pax, list) else []):
                _sln = (_sp.get("lastName") or _sp.get("last_name") or "").strip().lower()
                if _sln and _sln not in _booking_last_names:
                    _warn = f"⚠️ Nachname **{_sln.title()}** im Service \"{_svc.get('name', '?')}\" stimmt nicht mit den Buchungs-Passagieren überein ({', '.join(n.title() for n in _booking_last_names)})." if _is_de_btn else f"⚠️ Last name **{_sln.title()}** in service \"{_svc.get('name', '?')}\" does not match booking passengers ({', '.join(n.title() for n in _booking_last_names)})."
                    st.warning(_warn)

    # Print / PDF button
    printable = _make_printable_html(html)
    b64 = base64.b64encode(printable.encode("utf-8")).decode()
    _is_de_btn = gen_params.get("lang", lang_code) == "de"
    _btn_label = "Als PDF herunterladen" if _is_de_btn else "Download as PDF"
    _btn_hint_desktop = "Ein neues Tab öffnet sich — wählen Sie <strong>Als PDF speichern</strong> im Druckdialog." if _is_de_btn else "A new tab opens — select <strong>Save as PDF</strong> in the print dialog."
    _btn_hint_mobile = "Die Datei wird heruntergeladen. Öffnen Sie sie im Browser für die beste Darstellung." if _is_de_btn else "The file will be downloaded. Open it in your browser for the best view."
    print_button = f"""
<script>
var _isMobile = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
function openPrint() {{
  try {{
    var bytes = Uint8Array.from(atob("{b64}"), function(c){{ return c.charCodeAt(0); }});
    var html = new TextDecoder("utf-8").decode(bytes);
    if (_isMobile) {{
      var blob = new Blob([html], {{type: "text/html;charset=utf-8"}});
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "voucher.html";
      document.body.appendChild(a);
      a.click();
      setTimeout(function(){{ URL.revokeObjectURL(url); a.remove(); }}, 500);
    }} else {{
      var w = window.open("about:blank", "_blank");
      if (!w) {{ alert("Pop-up blocked. Please allow pop-ups for this site."); return; }}
      w.document.open();
      w.document.write(html);
      w.document.close();
    }}
  }} catch(e) {{ alert("Error: " + e.message); }}
}}
</script>
<button onclick="openPrint()" style="
  width:100%; padding:14px 0; font-size:16px; font-weight:600;
  background:#e53935; color:#fff; border:none; border-radius:8px;
  cursor:pointer; letter-spacing:0.3px;">
  {_btn_label}
</button>
<p id="pdfHint" style="font-size:11px;color:#888;margin-top:6px;text-align:center"></p>
<script>document.getElementById("pdfHint").innerHTML = _isMobile ? "{_btn_hint_mobile}" : "{_btn_hint_desktop}";</script>
"""
    st.components.v1.html(print_button, height=90)


def render_voucher_creation_flow(client):
    st.header("Voucher Creation")

    # ── nginx debug (always visible, internal use) ──
    with st.expander("🔧 nginx debug (internal)", expanded=False):
        dump_path = "/opt/momira-tc-tool/nginx-config-dump.txt"
        try:
            with open(dump_path) as f:
                st.code(f.read()[:6000], language="nginx")
        except Exception as e:
            st.warning(f"No dump yet ({e}) — deploy may still be running.")

    if st.button("Back", key="voucher_back"):
        for k in list(st.session_state.keys()):
            if k.startswith("voucher_") or k.startswith("v_"):
                del st.session_state[k]
        st.session_state.active_tool = None
        st.rerun()

    # ── Language toggle ──
    lang_opts = ["Deutsch", "English"]
    voucher_lang = st.radio("Voucher language", lang_opts, horizontal=True, key="voucher_lang_radio")
    voucher_lang_code = "de" if voucher_lang == "Deutsch" else "en"

    # ── Step 1: Booking number (optional) ──
    st.subheader("Step 1 — Booking number")
    st.caption("Optional — leave empty for fully manual entry.")
    booking_ref = st.text_input(
        "Booking number (e.g. BNR-1041)",
        key="voucher_bnr",
        value="BNR-",
        placeholder="BNR-1041",
    ).strip()

    col_fetch, col_skip = st.columns(2)
    with col_fetch:
        fetch_clicked = st.button("Fetch booking", key="voucher_fetch",
                                  disabled=not booking_ref, type="primary")
    with col_skip:
        skip_clicked = st.button("Skip — manual entry", key="voucher_skip")

    if skip_clicked and "voucher_booking" not in st.session_state:
        st.session_state["voucher_booking"] = {}
        st.session_state["voucher_booking_ref"] = ""
        st.session_state["voucher_services"] = []
        st.session_state["voucher_pax"] = {}
        st.rerun()

    if fetch_clicked and booking_ref:
        with st.spinner(f"Fetching {booking_ref}..."):
            try:
                booking_client = _get_booking_client()
                _api_lang = "DE" if voucher_lang_code == "de" else "EN"
                result = booking_client.get_booking("momiratravel", booking_ref, lang=_api_lang)
                if isinstance(result, dict) and "error" in result:
                    st.error(f"Could not fetch booking: {result.get('message', result)}")
                    return
                st.session_state["voucher_booking"] = result
                st.session_state["voucher_booking_ref"] = booking_ref
                st.session_state["voucher_fetch_lang"] = voucher_lang_code
                for k in list(st.session_state.keys()):
                    if k.startswith("v_") or k == "voucher_svc_name" or k == "voucher_svc_date":
                        del st.session_state[k]
                st.session_state.pop("_voucher_prev_pick", None)
                services = _extract_all_services(result)
                for svc in services:
                    svc["booking_ref"] = booking_ref
                st.session_state["voucher_services"] = services
                pax = _pax_info(result)
                st.session_state["voucher_pax"] = pax

                # Try to auto-fetch supplier contact info
                supplier_code = _find_supplier_id(result, services)
                if supplier_code:
                    try:
                        supplier_data = booking_client.get_supplier(supplier_code)
                        if isinstance(supplier_data, dict) and "error" not in supplier_data:
                            st.session_state["voucher_supplier_data"] = supplier_data
                            diag_sup = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voucher_diagnostics")
                            os.makedirs(diag_sup, exist_ok=True)
                            with open(os.path.join(diag_sup, f"{booking_ref}_supplier.json"), "w") as f:
                                json.dump(supplier_data, f, indent=2, default=str, ensure_ascii=False)
                    except Exception:
                        pass

                diag_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voucher_diagnostics")
                os.makedirs(diag_dir, exist_ok=True)
                with open(os.path.join(diag_dir, f"{booking_ref}_response.json"), "w") as f:
                    json.dump(result, f, indent=2, default=str, ensure_ascii=False)
                st.rerun()
            except Exception as e:
                st.error(f"Failed to fetch booking: {e}")
                return

    # Always initialize so the add-options work independently
    if "voucher_booking" not in st.session_state:
        st.session_state["voucher_booking"] = {}
        st.session_state["voucher_services"] = []
        st.session_state["voucher_pax"] = {}
    if "voucher_extra_bnrs" not in st.session_state:
        st.session_state["voucher_extra_bnrs"] = []

    # Re-fetch if language changed after initial fetch
    _prev_lang = st.session_state.get("voucher_fetch_lang", "")
    _cur_bnr = st.session_state.get("voucher_booking_ref", "")
    if _prev_lang and _prev_lang != voucher_lang_code and _cur_bnr:
        with st.spinner(f"Re-fetching {_cur_bnr} in {'Deutsch' if voucher_lang_code == 'de' else 'English'}..."):
            try:
                _rc = _get_booking_client()
                _api_lang_r = "DE" if voucher_lang_code == "de" else "EN"
                _rr = _rc.get_booking("momiratravel", _cur_bnr, lang=_api_lang_r)
                if isinstance(_rr, dict) and "error" not in _rr:
                    st.session_state["voucher_booking"] = _rr
                    _new_svcs = _extract_all_services(_rr)
                    for s in _new_svcs:
                        s["booking_ref"] = _cur_bnr
                    # Keep manually added services
                    _manual = [s for s in st.session_state.get("voucher_services", []) if s.get("_manual")]
                    st.session_state["voucher_services"] = _new_svcs + _manual
                    st.session_state["voucher_fetch_lang"] = voucher_lang_code
                    _enrich_supplier_info(_new_svcs, _rc)
                    st.rerun()
            except Exception:
                pass

    booking = st.session_state.get("voucher_booking")
    services = st.session_state.get("voucher_services") or []
    pax = st.session_state.get("voucher_pax") or {}
    bnr = st.session_state.get("voucher_booking_ref", booking_ref)

    add_col1, add_col2 = st.columns(2)
    with add_col1:
        with st.expander("Add another booking number", expanded=False):
            _bnr_counter = st.session_state.get("_bnr_input_counter", 0)
            extra_bnr = st.text_input("Additional booking number", value="BNR-",
                                       key=f"v_extra_bnr_{_bnr_counter}",
                                       placeholder="BNR-1042").strip()
            if st.button("Fetch & add services", key="v_extra_fetch", disabled=not extra_bnr or extra_bnr == "BNR-"):
                if extra_bnr in st.session_state.get("voucher_extra_bnrs", []) or extra_bnr == bnr.split(",")[0].strip():
                    st.warning(f"{extra_bnr} already added.")
                else:
                    with st.spinner(f"Fetching {extra_bnr}..."):
                        try:
                            booking_client = _get_booking_client()
                            _api_lang2 = "DE" if voucher_lang_code == "de" else "EN"
                            extra_result = booking_client.get_booking("momiratravel", extra_bnr, lang=_api_lang2)
                            if isinstance(extra_result, dict) and "error" in extra_result:
                                st.error(f"Could not fetch: {extra_result.get('message', extra_result)}")
                            else:
                                extra_services = _extract_all_services(extra_result)
                                for es in extra_services:
                                    es["_from_bnr"] = extra_bnr
                                    es["booking_ref"] = extra_bnr
                                st.session_state["voucher_services"] = services + extra_services
                                st.session_state["voucher_extra_bnrs"].append(extra_bnr)
                                _base = bnr.split(",")[0].strip()
                                all_bnrs = [_base] + st.session_state["voucher_extra_bnrs"]
                                st.session_state["voucher_booking_ref"] = ", ".join(dict.fromkeys(all_bnrs))
                                st.session_state["_bnr_input_counter"] = _bnr_counter + 1
                                st.rerun()
                        except Exception as e:
                            st.error(f"Failed: {e}")

    with add_col2:
        _MEAL_OPTIONS = [
            "", "With Breakfast", "Half Board", "Full Board",
            "All Inclusive", "Ultra All Inclusive", "Room Only",
        ]
        _SUPPLIER_LIST = [""] + sorted(_PROVIDER_TO_SUPPLIER_ID.keys())

        with st.expander("Add manual service", expanded=False):
            manual_type = st.selectbox("Service type", ["Transfer", "Flight", "Transport",
                                        "Excursion / Ticket", "Accommodation"], key="v_manual_add_type")
            manual_name = st.text_input("Service name", key="v_manual_add_name",
                                        placeholder="e.g. Airport Transfer Bangkok" if manual_type != "Accommodation" else "Hotel name")
            manual_date = st.date_input("Start date", value=None, key="v_manual_add_date")

            _m_supplier = st.selectbox("Supplier", _SUPPLIER_LIST, key="v_manual_add_supplier",
                                        help="Select contract supplier (MOMIRA_XX_YY)")
            _m_supplier_ref = st.text_input("Supplier reference / confirmation number", key="v_manual_add_supref",
                                             placeholder="e.g. 1257726")

            # Extra fields for Accommodation
            _m_end_date = None
            _m_room = ""
            _m_meal = ""
            _m_nights = 0
            _m_hotel_addr = ""
            _m_hotel_phone = ""
            _m_hotel_maps = ""
            _m_hotel_website = ""
            if manual_type == "Accommodation":
                _m_end_date = st.date_input("Check-out date", value=None, key="v_manual_add_end_date")
                _m_room = st.text_input("Rooms", key="v_manual_add_room", placeholder="e.g. Grand Deluxe Double")
                _m_meal = st.selectbox("Meal plan", _MEAL_OPTIONS, key="v_manual_add_meal")
                _m_hotel_addr = st.text_input("Hotel address", key="v_manual_add_addr",
                                              placeholder="e.g. 119 Moo 6, Haad Rin, Baan Tai, 84280")
                _m_hotel_phone = st.text_input("Hotel phone", key="v_manual_add_phone",
                                               placeholder="e.g. 66-77-375170")
                _m_hotel_maps = st.text_input("Google Maps link", key="v_manual_add_maps",
                                              placeholder="Paste Google Maps URL here")
                _m_hotel_website = st.text_input("Hotel website", key="v_manual_add_website",
                                                 placeholder="e.g. www.paradisebeachresort.com")
                if manual_date and _m_end_date and _m_end_date > manual_date:
                    _m_nights = (_m_end_date - manual_date).days

            # Extra fields per type
            _m_pickup = ""
            _m_transfer_type = ""
            _m_pickup_addr = ""
            _m_dropoff_addr = ""
            _m_maps_link = ""
            _m_start_time = ""
            _m_from = ""
            _m_to = ""
            _m_arrival_time = ""
            _m_meeting = ""
            _m_adults = ""
            _m_children = ""
            _m_airline = ""
            _m_flight = ""
            _m_baggage = ""
            _m_operated = ""

            if manual_type == "Transfer":
                _m_transfer_type = st.selectbox("Transfer type", ["Private", "Shared", "Shuttle"], key="v_manual_add_ttype")
                _m_pickup = st.text_input("Pickup time", key="v_manual_add_pickup", placeholder="e.g. 14:50")
                _m_pickup_addr = st.text_input("Pickup address", key="v_manual_add_pickup_addr", placeholder="e.g. Hotel Lobby")
                _m_dropoff_addr = st.text_input("Drop-off address", key="v_manual_add_dropoff_addr", placeholder="e.g. Suvarnabhumi Airport")
                _m_maps_link = st.text_input("Google Maps link (pickup)", key="v_manual_add_transfer_maps", placeholder="Paste Google Maps URL")

            elif manual_type == "Transport":
                _m_from = st.text_input("From", key="v_manual_add_from", placeholder="e.g. Bangkok")
                _m_to = st.text_input("To", key="v_manual_add_to", placeholder="e.g. Chiang Mai")
                _m_start_time = st.text_input("Departure time", key="v_manual_add_dep_time", placeholder="e.g. 08:30")
                _m_arrival_time = st.text_input("Arrival time", key="v_manual_add_arr_time", placeholder="e.g. 17:45")

            elif manual_type == "Flight":
                _m_airline = st.text_input("Airline", key="v_manual_add_airline", placeholder="e.g. PG")
                _m_flight = st.text_input("Flight number", key="v_manual_add_flight", placeholder="e.g. PG217")
                _m_from = st.text_input("From (airport)", key="v_manual_add_fl_from", placeholder="e.g. BKK")
                _m_to = st.text_input("To (airport)", key="v_manual_add_fl_to", placeholder="e.g. USM")
                _m_start_time = st.text_input("Departure time", key="v_manual_add_fl_dep", placeholder="e.g. 08:30")
                _m_arrival_time = st.text_input("Arrival time", key="v_manual_add_fl_arr", placeholder="e.g. 09:45")
                _m_baggage = st.text_input("Baggage allowance", key="v_manual_add_baggage", placeholder="e.g. 20kg")
                _m_operated = st.text_input("Operated by", key="v_manual_add_operated", placeholder="e.g. Bangkok Airways")

            elif manual_type == "Excursion / Ticket":
                _m_start_time = st.text_input("Start time", key="v_manual_add_start_time", placeholder="e.g. 09:00")
                _m_meeting = st.text_input("Meeting point", key="v_manual_add_meeting", placeholder="e.g. Hotel Lobby")
                _m_adults = st.text_input("Adults", key="v_manual_add_adults", placeholder="e.g. 2")
                _m_children = st.text_input("Children", key="v_manual_add_children", placeholder="e.g. 0")

            _m_additional = st.text_area("Additional information", key="v_manual_add_info",
                                          placeholder="Any extra details for this service", height=80)

            if st.button("Add to voucher", key="v_manual_add_btn", disabled=not manual_name):
                new_svc = {
                    "type": manual_type,
                    "name": manual_name,
                    "date": manual_date.strftime("%Y-%m-%d") if manual_date else "",
                    "booking_ref": "",
                    "supplier": _m_supplier,
                    "providerName": _m_supplier,
                    "supplier_ref": _m_supplier_ref,
                    "remarks": _m_additional,
                    "_manual": True,
                }
                if manual_type == "Accommodation":
                    new_svc.update({
                        "hotel_name": manual_name,
                        "room_type": _m_room,
                        "meal_type": _m_meal,
                        "checkin_date": manual_date.strftime("%Y-%m-%d") if manual_date else "",
                        "checkout_date": _m_end_date.strftime("%Y-%m-%d") if _m_end_date else "",
                        "num_nights": _m_nights if _m_nights > 0 else 1,
                        "hotel_address": _m_hotel_addr,
                        "hotel_phone": _m_hotel_phone,
                        "hotel_maps_url": _m_hotel_maps,
                        "hotel_website": _m_hotel_website,
                    })
                elif manual_type == "Transfer":
                    new_svc.update({
                        "vehicle_type": _m_transfer_type,
                        "departure_time": _m_pickup,
                        "pickup_address": _m_pickup_addr,
                        "dropoff_address": _m_dropoff_addr,
                        "hotel_maps_url": _m_maps_link,
                    })
                elif manual_type == "Transport":
                    new_svc.update({
                        "departure_city": _m_from,
                        "arrival_city": _m_to,
                        "departure_time": _m_start_time,
                        "arrival_time": _m_arrival_time,
                    })
                elif manual_type == "Flight":
                    new_svc.update({
                        "airline": _m_airline,
                        "flight_number": _m_flight,
                        "departure_city": _m_from,
                        "arrival_city": _m_to,
                        "departure_time": _m_start_time,
                        "arrival_time": _m_arrival_time,
                        "baggage_allowance": _m_baggage,
                        "operated_by": _m_operated,
                    })
                elif manual_type == "Excursion / Ticket":
                    new_svc.update({
                        "start_time": _m_start_time,
                        "meeting_point": _m_meeting,
                        "ticket_adults": _m_adults,
                        "ticket_children": _m_children,
                    })
                # Enrich with supplier contract info
                if _m_supplier and _m_supplier in _PROVIDER_TO_SUPPLIER_ID:
                    try:
                        booking_client = _get_booking_client()
                        sup_id = str(_PROVIDER_TO_SUPPLIER_ID[_m_supplier])
                        sup_data = booking_client.get_supplier(sup_id)
                        if isinstance(sup_data, dict) and "error" not in sup_data:
                            new_svc["supplier_legal_name"] = sup_data.get("legalName") or ""
                            new_svc["supplier_emergency_phone"] = (
                                sup_data.get("emergencyNumber") or sup_data.get("emergencyPhone")
                                or sup_data.get("mobile") or sup_data.get("phoneNumber") or ""
                            )
                            new_svc["supplier_remarks_to_show"] = sup_data.get("notes") or sup_data.get("remarks") or ""
                    except Exception:
                        pass
                st.session_state["voucher_services"] = services + [new_svc]
                st.session_state.pop("vcomb_generated", None)
                st.rerun()

    with st.expander("✈ Scan flight document (DerTour PDF)", expanded=False):
        uploaded_pdf = st.file_uploader(
            "Upload DerTour flight PDF",
            type=["pdf"],
            key="v_flight_doc_upload",
            help="Booklet, Agenturrechnung, or Bestätigung PDF from DerTour",
        )
        if uploaded_pdf is not None:
            if st.button("Parse & add flights", key="v_flight_doc_parse"):
                with st.spinner("Parsing flight document..."):
                    try:
                        pdf_bytes = uploaded_pdf.read()
                        parsed = _parse_dertour_flight_pdf(pdf_bytes)
                        if not parsed["flights"]:
                            st.error("No flights found in document. Is this a DerTour flight PDF?")
                        else:
                            new_flights = _dertour_flights_to_services(parsed)
                            st.session_state["voucher_services"] = services + new_flights
                            if parsed["passengers"]:
                                adults = sum(1 for p in parsed["passengers"] if p["title"] != "Kind")
                                children = sum(1 for p in parsed["passengers"] if p["title"] == "Kind")
                                existing_pax = st.session_state.get("voucher_pax") or {}
                                existing_pax["adults"] = existing_pax.get("adults") or adults
                                existing_pax["children"] = existing_pax.get("children") or children
                                existing_pax["infants"] = existing_pax.get("infants", 0)
                                if not existing_pax.get("travelers") and not existing_pax.get("passengers"):
                                    existing_pax["travelers"] = parsed["passengers"]
                                if not existing_pax.get("contact") and not existing_pax.get("contact_name"):
                                    existing_pax["contact"] = parsed["passengers"][0]["name"]
                                st.session_state["voucher_pax"] = existing_pax
                            if parsed["vorgangsnummer"] and not st.session_state.get("voucher_booking_ref"):
                                st.session_state["voucher_booking_ref"] = parsed["vorgangsnummer"]
                            st.success(
                                f"Found **{len(parsed['flights'])}** flight(s), "
                                f"**{len(parsed['passengers'])}** passenger(s)"
                                + (f", PNR: **{parsed['pnr']}**" if parsed["pnr"] else "")
                            )
                            st.rerun()
                    except Exception as e:
                        st.error(f"Failed to parse PDF: {e}")

    if st.session_state["voucher_extra_bnrs"]:
        st.info(f"Combined bookings: **{bnr}**")
        bnr = st.session_state.get("voucher_booking_ref", bnr)

    if booking:
        st.success(f"Booking **{booking.get('bookingReference', bnr)}** loaded — "
                   f"{pax.get('adults', 0)} adults, {pax.get('children', 0)} children, "
                   f"{pax.get('infants', 0)} infants")
        if services:
            st.info(f"Found **{len(services)}** service(s): " +
                    ", ".join(f"{s['type']}: {s.get('name', '') or '(unnamed)'}" for s in services))
        else:
            st.warning("No services of the selected type found. Check the diagnostic data below or fill in manually.")

        with st.expander("Raw booking data (diagnostic)", expanded=not services):
            st.markdown(f"**Top-level keys:** `{sorted(booking.keys())}`")
            for key in sorted(booking.keys()):
                val = booking[key]
                if isinstance(val, list) and val:
                    st.markdown(f"**{key}**: list with {len(val)} item(s)")
                    if len(val) > 0 and isinstance(val[0], dict):
                        st.markdown(f"  First item keys: `{sorted(val[0].keys())}`")
                        st.json(val[0])
                elif isinstance(val, dict) and val:
                    st.markdown(f"**{key}**: dict with keys `{sorted(val.keys())}`")
                    for sub_key, sub_val in val.items():
                        if isinstance(sub_val, list) and sub_val:
                            st.markdown(f"  **{key}.{sub_key}**: list with {len(sub_val)} item(s)")
                            if isinstance(sub_val[0], dict):
                                st.markdown(f"    First item keys: `{sorted(sub_val[0].keys())}`")
                                st.json(sub_val[0])
                elif val is not None and val != "" and val != 0:
                    st.markdown(f"**{key}**: `{val}`")

    # ── Step 2: Select service / product type ──
    st.subheader("Step 2 — Select service")

    # Combined document option when multiple services exist
    if services and len(services) >= 2:
        doc_mode = st.radio("Document mode", ["Single voucher", "Combined travel document"],
                            key="voucher_doc_mode", horizontal=True,
                            help="Combined: all services on one page (like DerTour confirmation)")
        if doc_mode == "Combined travel document":
            _render_combined_mode(services, pax, bnr, booking, client=client)
            return

    prefill = {}
    if services:
        svc_opts = []
        for s in services:
            lbl = f"[{s['type']}] {s.get('name', '') or '(unnamed)'} — {_fmt_date(s.get('date', ''))}"
            m = _service_missing_fields(s)
            if m:
                lbl += f" ⚠ ({', '.join(m)})"
            svc_opts.append(lbl)
        pick = st.selectbox("Which service do you want to create a voucher for?",
                            svc_opts, key="voucher_pick_svc")
        # Clear field values when user switches service
        prev_pick = st.session_state.get("_voucher_prev_pick")
        if prev_pick is not None and prev_pick != pick:
            for k in list(st.session_state.keys()):
                if k.startswith("v_") or k == "voucher_svc_name" or k == "voucher_svc_date":
                    del st.session_state[k]
            st.session_state["_voucher_prev_pick"] = pick
            st.rerun()
        st.session_state["_voucher_prev_pick"] = pick

        idx = svc_opts.index(pick)
        prefill = services[idx]
        svc_type = prefill["type"]
        if svc_type == "Transport" and prefill.get("cabin_class"):
            svc_type = "Flight"
    else:
        svc_type = st.selectbox(
            "What kind of voucher do you need?",
            ["Transfer", "Flight", "Transport", "Excursion / Ticket", "Accommodation"],
            key="voucher_svc_type",
        )

    # ── Step 3: Editable fields (pre-filled from API) ──
    st.subheader("Step 3 — Voucher details")

    # --- Passenger list (always at the top) ---
    st.markdown("##### Travelers")

    # Build default passengers from API data
    raw_pax_list = pax.get("passengers") or []
    if not raw_pax_list:
        for pname in (pax.get("passenger_names") or []):
            parts = pname.split(" ", 1)
            raw_pax_list.append({
                "title": "", "first_name": parts[0] if parts else "",
                "last_name": parts[1] if len(parts) > 1 else "",
                "phone": "", "nationality": "", "street": "", "postal_code": "", "city": "",
            })
    if not raw_pax_list and pax.get("contact_name"):
        parts = pax["contact_name"].split(" ", 1)
        raw_pax_list.append({
            "title": "", "first_name": parts[0] if parts else "",
            "last_name": parts[1] if len(parts) > 1 else "",
            "phone": pax.get("contact_phone", ""), "nationality": "", "street": "", "postal_code": "", "city": "",
        })

    if "v_pax_count" not in st.session_state:
        st.session_state["v_pax_count"] = max(len(raw_pax_list), 1)
    num_pax = st.session_state["v_pax_count"]

    title_opts = ["", "Mr", "Mrs"]
    edited_passengers = []
    for i in range(num_pax):
        defaults = raw_pax_list[i] if i < len(raw_pax_list) else {}
        is_main = (i == 0)
        row_label = "Main contact" if is_main else f"Traveler {i+1}"
        pre_title = defaults.get("title", "")
        t_idx = 0
        for ti, t in enumerate(title_opts):
            if t.upper() == pre_title.upper():
                t_idx = ti
                break
        c0, c1, c2, c3 = st.columns([1.5, 1, 3, 3])
        with c0:
            st.markdown(f"**{row_label}**")
        with c1:
            title = st.selectbox("Title", title_opts, index=t_idx, key=f"v_pax_title_{i}", label_visibility="collapsed")
        with c2:
            first_name = st.text_input("First name", value=defaults.get("first_name", ""), key=f"v_pax_fn_{i}", label_visibility="collapsed", placeholder="First name")
        with c3:
            last_name = st.text_input("Last name", value=defaults.get("last_name", ""), key=f"v_pax_ln_{i}", label_visibility="collapsed", placeholder="Last name")
        pax_entry = {"title": title, "first_name": first_name, "last_name": last_name}
        if is_main:
            addr = defaults.get("street", "") or ""
            city_d = defaults.get("city", "") or ""
            country_d = defaults.get("nationality", "") or ""
            c4, c5 = st.columns(2)
            with c4:
                address = st.text_input("Address", value=f"{addr}, {city_d}".strip(", ") if (addr or city_d) else "", key="v_pax_addr", placeholder="Address")
            with c5:
                country = st.text_input("Country", value=country_d, key="v_pax_country", placeholder="Country")
            pax_entry["address"] = address
            pax_entry["country"] = country
        edited_passengers.append(pax_entry)

    col_add, col_rem = st.columns(2)
    with col_add:
        if st.button("+ Add traveler", key="v_add_pax"):
            st.session_state["v_pax_count"] = num_pax + 1
            st.rerun()
    with col_rem:
        if num_pax > 1 and st.button("- Remove last", key="v_rem_pax"):
            st.session_state["v_pax_count"] = num_pax - 1
            st.rerun()

    passenger_names_list = [f"{p['first_name']} {p['last_name']}".strip() for p in edited_passengers if p['first_name'] or p['last_name']]
    pax_count = len(edited_passengers)
    contact_name = passenger_names_list[0] if passenger_names_list else pax.get("contact_name", "")

    st.markdown("---")

    # --- Common fields ---
    service_name = st.text_input("Service name", value=prefill.get("name", ""), key="voucher_svc_name")
    # Date as calendar picker
    _pre_date = prefill.get("date", "")
    _svc_date_val = None
    if _pre_date:
        try:
            _svc_date_val = datetime.strptime(str(_pre_date)[:10], "%Y-%m-%d").date()
        except Exception:
            try:
                _svc_date_val = datetime.strptime(str(_pre_date)[:10], "%d.%m.%Y").date()
            except Exception:
                pass
    service_date_obj = st.date_input("Date of service", value=_svc_date_val, key="voucher_svc_date")
    service_date = service_date_obj.strftime("%Y-%m-%d") if service_date_obj else ""

    # --- Per-type fields ---
    if svc_type == "Transfer":
        direction = prefill.get("direction", "")
        if direction == "outbound":
            st.caption("Outbound transfer: Accommodation → Airport / Station")
        elif direction == "inbound":
            st.caption("Inbound transfer: Airport / Station → Accommodation")

        col1, col2 = st.columns(2)
        with col1:
            accommodation = st.text_input("Accommodation", value=prefill.get("accommodation", ""), key="v_accomm")
        with col2:
            hub = st.text_input("Airport / Station", value=prefill.get("hub", ""), key="v_hub")

        # Transfer type (private/shared)
        transfer_type_opts = ["Private", "Shared", "Shuttle"]
        pre_vtype = prefill.get("vehicle_type", "") or prefill.get("transfer_type", "")
        vt_idx = 0
        for vi, vt in enumerate(transfer_type_opts):
            if vt.upper() == pre_vtype.upper():
                vt_idx = vi
                break
        transfer_type = st.selectbox("Transfer type", transfer_type_opts, index=vt_idx, key="v_transfer_type")

        def _parse_time(t: str):
            if not t:
                return None
            try:
                h, m = t.split(":")
                return dt_time(int(h), int(m))
            except Exception:
                return None

        col_pt1, col_pt2 = st.columns(2)
        with col_pt1:
            _pt_val = _parse_time(prefill.get("pickup_time", ""))
            _pt_obj = st.time_input("Pickup time", value=_pt_val, key="v_pickup_time", step=300)
            pickup_time = _pt_obj.strftime("%H:%M") if _pt_obj else ""
        with col_pt2:
            flight_lbl = "Flight departure time" if direction == "outbound" else "Flight arrival time" if direction == "inbound" else "Flight time"
            _ft_val = _parse_time(prefill.get("flight_time", ""))
            _ft_obj = st.time_input(flight_lbl, value=_ft_val, key="v_flight_time", step=300)
            flight_time = _ft_obj.strftime("%H:%M") if _ft_obj else ""

        col3, col4 = st.columns(2)
        with col3:
            flight_number = st.text_input("Flight number", value=prefill.get("flight_number", ""), key="v_flight")
        with col4:
            airline = st.text_input("Airline", value=prefill.get("airline", ""), key="v_airline")

    elif svc_type == "Flight":
        col1, col2 = st.columns(2)
        with col1:
            dep_loc = st.text_input("From (airport code) *", value=prefill.get("departure_location", ""), key="v_dep")
        with col2:
            arr_loc = st.text_input("To (airport code) *", value=prefill.get("arrival_location", ""), key="v_arr")

        col3, col4, col5 = st.columns([2, 2, 1])
        with col3:
            dep_time = st.text_input("Departure time *", value=prefill.get("departure_time", ""), key="v_dep_time")
        with col4:
            arr_time = st.text_input("Arrival time *", value=prefill.get("arrival_time", ""), key="v_arr_time")
        with col5:
            arrival_offset = st.selectbox("Arrival date", ["+0 (same day)", "+1 (next day)", "+2"],
                                           index=0, key="v_arr_offset",
                                           help="For overnight flights: arrival date = departure + offset")

        col6, col7 = st.columns(2)
        with col6:
            flight_number = st.text_input("Flight number *", value=prefill.get("flight_number", ""), key="v_flight")
        with col7:
            airline = st.text_input("Airline *", value=prefill.get("airline", ""), key="v_airline")

        col7, col8 = st.columns(2)
        with col7:
            pre_cabin = prefill.get("cabin_class", "")
            cabin_opts = ["Economy", "Premium Economy", "Business", "First"]
            cabin_idx = 0
            for i, c in enumerate(cabin_opts):
                if c.upper().replace(" ", "_") == pre_cabin.upper().replace(" ", "_") or c.upper() == pre_cabin.upper():
                    cabin_idx = i
                    break
            cabin_class = st.selectbox("Class *", cabin_opts, index=cabin_idx, key="v_cabin")
        with col8:
            pnr = st.text_input("PNR / Booking code *", value=prefill.get("supplier_ref", ""), key="v_pnr")

        col9, col10 = st.columns(2)
        with col9:
            ticket_numbers = st.text_input("Ticket number(s)", value=prefill.get("ticket_numbers", ""), key="v_tickets",
                                            help="Optional — comma-separated if multiple")
        with col10:
            baggage_allowance = st.text_input("Baggage", value=prefill.get("baggage_allowance", ""), key="v_baggage",
                                               help="Optional — e.g. 1PC or 23KG")

    elif svc_type == "Transport":
        col1, col2 = st.columns(2)
        with col1:
            dep_loc = st.text_input("From (station/city) *", value=prefill.get("departure_location", ""), key="v_dep")
        with col2:
            arr_loc = st.text_input("To (station/city) *", value=prefill.get("arrival_location", ""), key="v_arr")

        col3, col4 = st.columns(2)
        with col3:
            dep_time = st.text_input("Departure time *", value=prefill.get("departure_time", ""), key="v_dep_time")
        with col4:
            arr_time = st.text_input("Arrival time *", value=prefill.get("arrival_time", ""), key="v_arr_time")

        col5, col6 = st.columns(2)
        with col5:
            flight_number = st.text_input("Train/bus/ferry number *", value=prefill.get("flight_number", ""), key="v_flight")
        with col6:
            airline = st.text_input("Carrier *", value=prefill.get("airline", ""), key="v_airline")

        col7, col8 = st.columns(2)
        with col7:
            pre_cabin = prefill.get("cabin_class", "")
            cabin_opts = ["Economy", "Business", "First"]
            cabin_idx = 0
            for i, c in enumerate(cabin_opts):
                if c.upper() == pre_cabin.upper():
                    cabin_idx = i
                    break
            cabin_class = st.selectbox("Class *", cabin_opts, index=cabin_idx, key="v_cabin")
        with col8:
            pnr = st.text_input("Booking code *", value=prefill.get("supplier_ref", ""), key="v_pnr")

        ticket_numbers = st.text_input("Ticket number(s)", value=prefill.get("ticket_numbers", ""), key="v_tickets",
                                        help="Optional — if ticket numbers are provided")

    elif svc_type == "Accommodation":
        hotel_name = st.text_input("Hotel name *", value=prefill.get("hotel_name", ""), key="v_hotel_name")
        ha_col1, ha_col2 = st.columns([3, 1])
        with ha_col1:
            hotel_address = st.text_input("Hotel address", value=prefill.get("hotel_address", ""), key="v_hotel_addr")
        with ha_col2:
            hotel_phone = st.text_input("Hotel phone", value=prefill.get("hotel_phone", ""), key="v_hotel_phone")
        hotel_website = st.text_input("Hotel website", value=prefill.get("hotel_website", ""), key="v_hotel_website",
                                      placeholder="e.g. www.paradisebeachresort.com")

        col1, col2 = st.columns(2)
        with col1:
            room_type = st.text_input("Rooms *",
                                       value=prefill.get("room_type", "") or prefill.get("rooms", ""),
                                       key="v_room_type",
                                       help="e.g. Villa Pool View 1st Floor, Deluxe King Room")
        with col2:
            meal_opts = ["Room Only", "Breakfast", "Half Board", "Full Board", "All Inclusive"]
            pre_meal = (prefill.get("meal_type", "") or "").upper().replace("_", " ")
            meal_idx = 0
            meal_map = {"ROOM ONLY": 0, "RO": 0, "BREAKFAST": 1, "WITH BREAKFAST": 1, "BB": 1,
                        "HALF BOARD": 2, "HB": 2, "FULL BOARD": 3, "FB": 3, "ALL INCLUSIVE": 4, "AI": 4}
            if pre_meal in meal_map:
                meal_idx = meal_map[pre_meal]
            meal_type = st.selectbox("Meal plan *", meal_opts, index=meal_idx, key="v_meal_type")

        col3, col4 = st.columns(2)
        with col3:
            checkin_val = None
            if prefill.get("checkin_date"):
                try:
                    checkin_val = datetime.strptime(prefill["checkin_date"], "%Y-%m-%d").date()
                except Exception:
                    pass
            checkin_date = st.date_input("Check-in date *", value=checkin_val, key="v_checkin")
        with col4:
            num_nights = st.number_input("Number of nights *", min_value=1, value=int(prefill.get("num_nights", 1)),
                                          key="v_nights")

        col5, col6, col7 = st.columns([2, 2, 2])
        with col5:
            hotel_provider = st.text_input("Provider *", value=prefill.get("provider", ""), key="v_hotel_provider")
        with col6:
            accomm_booking_ref = st.text_input("Booking reference *",
                                                value=prefill.get("accomm_booking_ref", "") or bnr,
                                                key="v_accomm_booking_ref")
        with col7:
            payable_at_property = st.text_input("Payable at property",
                                                 value=prefill.get("payable_at_property", ""),
                                                 key="v_payable", placeholder="e.g. City tax")

    else:  # Excursion / Ticket
        col1, col2 = st.columns(2)
        with col1:
            start_time = st.text_input("Start time *", value=prefill.get("start_time", ""), key="v_start")
        with col2:
            meeting_point = st.text_input("Meeting point *", value=prefill.get("meeting_point", ""), key="v_meet")

        col3, col4 = st.columns(2)
        with col3:
            ticket_adults = st.number_input("Tickets — Adults *", min_value=0,
                                             value=int(prefill.get("ticket_adults", pax.get("adults", 0))),
                                             key="v_ticket_adults")
        with col4:
            ticket_children = st.number_input("Tickets — Children", min_value=0,
                                               value=int(prefill.get("ticket_children", pax.get("children", 0))),
                                               key="v_ticket_children")

    # --- Voucher description (from TC voucherDescription, editable) ---
    default_vdesc = _strip_html(prefill.get("voucher_description", "") or prefill.get("description", ""))
    voucher_description = st.text_input(
        "Voucher description",
        value=default_vdesc,
        key="v_voucher_desc",
        help="Pre-filled from TC manual service. Edit freely.",
    )

    # --- Supplier selection (dropdown from TC API) ---
    # Cache supplier list in session
    if "voucher_supplier_list" not in st.session_state:
        try:
            _client = _get_booking_client()
            _all_sup = _client.get_all_suppliers()
            if isinstance(_all_sup, list):
                st.session_state["voucher_supplier_list"] = sorted(
                    [s for s in _all_sup if s.get("commercialName") or s.get("legalName")],
                    key=lambda s: (s.get("commercialName") or s.get("legalName") or "").lower()
                )
            else:
                st.session_state["voucher_supplier_list"] = []
        except Exception:
            st.session_state["voucher_supplier_list"] = []

    supplier_list = st.session_state["voucher_supplier_list"]
    supplier_names = ["(manual entry)"] + [s.get("commercialName") or s.get("legalName") or s.get("id", "") for s in supplier_list]
    pre_supplier = prefill.get("supplier", "")
    sup_idx = 0
    for si, sn in enumerate(supplier_names):
        if sn and pre_supplier and sn.lower() == pre_supplier.lower():
            sup_idx = si
            break

    col_s1, col_s2 = st.columns(2)
    with col_s1:
        supplier_pick = st.selectbox("Supplier", supplier_names, index=sup_idx, key="v_supplier_pick",
                                      help="Select from TC suppliers or choose manual entry")
    with col_s2:
        supplier_ref = st.text_input("Supplier reference", value=prefill.get("supplier_ref", ""), key="v_sup_ref")

    # Load supplier data when selected from dropdown
    sup_data = st.session_state.get("voucher_supplier_data") or {}
    if supplier_pick != "(manual entry)":
        supplier = supplier_pick
        # Find supplier in list and load full data if changed
        prev_sup_pick = st.session_state.get("_voucher_prev_supplier")
        if prev_sup_pick != supplier_pick:
            st.session_state["_voucher_prev_supplier"] = supplier_pick
            for s in supplier_list:
                s_name = s.get("commercialName") or s.get("legalName") or ""
                if s_name == supplier_pick:
                    try:
                        _client = _get_booking_client()
                        _sup_detail = _client.get_supplier(str(s.get("id", "")))
                        if isinstance(_sup_detail, dict) and "error" not in _sup_detail:
                            st.session_state["voucher_supplier_data"] = _sup_detail
                            sup_data = _sup_detail
                    except Exception:
                        pass
                    break
    else:
        supplier = st.text_input("Supplier name (manual)", value=pre_supplier, key="v_supplier_manual")

    # Auto-resolve supplier data from providerName mapping if not loaded yet
    if not sup_data and prefill:
        _auto_sid = _resolve_supplier_id(prefill)
        if not _auto_sid and prefill.get("_raw"):
            _auto_sid = _resolve_supplier_id({"_raw": prefill.get("_raw")})
        if _auto_sid:
            try:
                _client = _get_booking_client()
                _auto_sup = _client.get_supplier(_auto_sid)
                if isinstance(_auto_sup, dict) and "error" not in _auto_sup:
                    st.session_state["voucher_supplier_data"] = _auto_sup
                    sup_data = _auto_sup
            except Exception:
                pass

    _sc = (pax.get("sales_channel") or "").upper()
    _pay_raw = pax.get("payment") or ""
    _pay = (str(_pay_raw) if not isinstance(_pay_raw, dict) else _pay_raw.get("type", "")).upper()
    _res = (pax.get("reseller") or "").upper()
    is_marketplace = ("MARKETPLACE" in _sc or "MARKETPLACE" in _pay or "DERTOUR" in _res.replace(" ", ""))
    default_reseller = pax.get("reseller", "")
    if not default_reseller and is_marketplace:
        default_reseller = "DER Touristik Deutschland GmbH"
    reseller = st.text_input("Reseller", value=default_reseller, key="v_reseller",
                              help="Travel agency / reseller if applicable")
    _is_dertour_marketplace = is_marketplace and "dertour" in reseller.lower().replace(" ", "").replace("ö", "o")
    include_reseller_logo = _is_dertour_marketplace

    # Emergency phone + Remarks from supplier data (auto-filled when supplier selected)
    default_emergency_phone = (
        sup_data.get("emergencyNumber") or sup_data.get("phoneNumber")
        or sup_data.get("mobile") or ""
    )
    _raw_remarks = (
        sup_data.get("notes") or sup_data.get("remarksToShow")
        or sup_data.get("remarks") or prefill.get("remarks", "") or ""
    )
    default_remarks_to_show = _strip_html(_raw_remarks)

    emergency_phone = st.text_input("Supplier emergency phone", value=default_emergency_phone,
                                     key="v_emergency",
                                     help="Auto-filled from supplier contract. Edit if needed.")

    remarks = st.text_area(
        "Remarks (from supplier — hotline numbers, meeting instructions etc.)",
        value=default_remarks_to_show,
        key="v_remarks",
        help="Pre-filled from supplier's 'Remarks to Show' field. Edit as needed.",
    )

    # ── Build voucher data from current field values ──
    voucher_data = {
        "service_type": svc_type,
        "booking_ref": bnr,
        "booking_date": _fmt_date(pax.get("booking_date", "")),
        "is_marketplace": is_marketplace,
        "service_name": service_name,
        "service_date": _fmt_date(service_date),
        "pax_count": pax_count,
        "contact_name": contact_name,
        "reseller": reseller,
        "include_reseller_logo": include_reseller_logo,
        "supplier": supplier,
        "supplier_ref": supplier_ref,
        "emergency_phone": emergency_phone,
        "emergency_email": "info@momira.de",
        "remarks": remarks,
        "voucher_description": voucher_description,
        "passengers": edited_passengers,
        "passenger_names": passenger_names_list,
        "lang": voucher_lang_code,
    }
    if svc_type == "Transfer":
        voucher_data.update({
            "pickup_location": accommodation if direction == "outbound" else hub,
            "dropoff_location": hub if direction == "outbound" else accommodation,
            "pickup_time": pickup_time,
            "flight_time": flight_time,
            "flight_number": flight_number,
            "airline": airline,
            "accommodation": accommodation,
            "hub": hub,
            "direction": direction,
            "transfer_type": transfer_type,
        })
    elif svc_type == "Flight":
        # Compute arrival date from departure date + offset
        arr_offset_days = int(arrival_offset[1]) if arrival_offset and arrival_offset[1].isdigit() else 0
        arrival_date = ""
        if service_date and arr_offset_days > 0:
            try:
                from datetime import timedelta
                dep_dt = datetime.strptime(service_date, "%Y-%m-%d").date()
                arrival_date = (dep_dt + timedelta(days=arr_offset_days)).strftime("%Y-%m-%d")
            except Exception:
                pass
        voucher_data.update({
            "departure_location": dep_loc,
            "arrival_location": arr_loc,
            "departure_time": dep_time,
            "arrival_time": arr_time,
            "arrival_date": arrival_date,
            "arrival_offset": arr_offset_days,
            "flight_number": flight_number,
            "airline": airline,
            "airline_iata": airline,
            "pnr": pnr,
            "cabin_class": cabin_class,
            "baggage_allowance": baggage_allowance,
            "ticket_numbers": ticket_numbers,
        })
    elif svc_type == "Transport":
        voucher_data.update({
            "departure_location": dep_loc,
            "arrival_location": arr_loc,
            "departure_time": dep_time,
            "arrival_time": arr_time,
            "flight_number": flight_number,
            "airline": airline,
            "cabin_class": cabin_class,
            "pnr": pnr,
            "ticket_numbers": ticket_numbers,
        })
    elif svc_type == "Accommodation":
        checkout_date = ""
        if checkin_date:
            from datetime import timedelta
            co = checkin_date + timedelta(days=num_nights)
            checkout_date = co.strftime("%Y-%m-%d")
        voucher_data.update({
            "hotel_name": hotel_name,
            "room_type": room_type,
            "meal_type": meal_type,
            "provider": hotel_provider,
            "accomm_booking_ref": accomm_booking_ref,
            "checkin_date": checkin_date.strftime("%Y-%m-%d") if checkin_date else "",
            "checkout_date": checkout_date,
            "num_nights": num_nights,
            "payable_at_property": payable_at_property,
            "hotel_website": hotel_website,
        })
    else:
        voucher_data.update({
            "start_time": start_time,
            "meeting_point": meeting_point,
            "ticket_adults": ticket_adults,
            "ticket_children": ticket_children,
        })

    # ── Missing fields warning ──
    missing = []
    if not service_name:
        missing.append("Service name")
    if not service_date:
        missing.append("Date of service")
    if not contact_name:
        missing.append("Main guest name")
    if not pax_count:
        missing.append("Number of passengers")
    if svc_type == "Transfer":
        if not accommodation:
            missing.append("Accommodation")
        if not hub:
            missing.append("Airport / Station")
        if not pickup_time:
            missing.append("Pickup time")
    elif svc_type == "Flight":
        if not dep_loc:
            missing.append("From (airport)")
        if not arr_loc:
            missing.append("To (airport)")
        if not airline:
            missing.append("Airline")
        if not flight_number:
            missing.append("Flight number")
        if not pnr:
            missing.append("PNR / Booking code")
        if not passenger_names_list:
            missing.append("At least one passenger")
    elif svc_type == "Transport":
        if not dep_loc:
            missing.append("From (station/city)")
        if not arr_loc:
            missing.append("To (station/city)")
        if not flight_number:
            missing.append("Train/bus/ferry number")
        if not pnr:
            missing.append("Booking code")
    elif svc_type == "Accommodation":
        if not hotel_name:
            missing.append("Hotel name")
        if not room_type:
            missing.append("Room type")
        if not hotel_provider:
            missing.append("Provider")
        if not accomm_booking_ref:
            missing.append("Booking reference")
        if not checkin_date:
            missing.append("Check-in date")
    else:
        if not start_time:
            missing.append("Start time")
        if not meeting_point:
            missing.append("Meeting point")

    if missing:
        st.error(f"**Cannot generate voucher — please fill in:** {', '.join(missing)}")
        return

    # ── Step 4: Live preview + download ──
    st.divider()
    st.subheader("Voucher Preview")

    html = _generate_voucher_html(voucher_data)
    st.components.v1.html(html, height=2000, scrolling=True)

    # Open voucher in new browser tab (desktop) or download (mobile)
    printable = _make_printable_html(html)
    b64 = base64.b64encode(printable.encode("utf-8")).decode()
    print_button = f"""
<script>
var _isMobile2 = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
function openPrint2() {{
  try {{
    var bytes = Uint8Array.from(atob("{b64}"), function(c){{ return c.charCodeAt(0); }});
    var html = new TextDecoder("utf-8").decode(bytes);
    if (_isMobile2) {{
      var blob = new Blob([html], {{type: "text/html;charset=utf-8"}});
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "voucher.html";
      document.body.appendChild(a);
      a.click();
      setTimeout(function(){{ URL.revokeObjectURL(url); a.remove(); }}, 500);
    }} else {{
      var w = window.open("about:blank", "_blank");
      if (!w) {{ alert("Pop-up blocked. Please allow pop-ups for this site."); return; }}
      w.document.open();
      w.document.write(html);
      w.document.close();
    }}
  }} catch(e) {{ alert("Error: " + e.message); }}
}}
</script>
<button onclick="openPrint2()" style="
  width:100%; padding:14px 0; font-size:16px; font-weight:600;
  background:#e53935; color:#fff; border:none; border-radius:8px;
  cursor:pointer; letter-spacing:0.3px;">
  Download Voucher as PDF
</button>
<p id="pdfHint2" style="font-size:11px;color:#888;margin-top:6px;text-align:center"></p>
<script>document.getElementById("pdfHint2").innerHTML = _isMobile2 ? "The file will be downloaded. Open it in your browser for the best view." : "A new tab opens — select <strong>Save as PDF</strong> in the print dialog.";</script>
"""
    st.components.v1.html(print_button, height=90)

    # ── Shareable URL — stored on server, served via tool.momira.travel/v/ ──
    st.divider()
    st.subheader("Share Voucher")
    st.caption("The link stays active until 1 month after the service date, then auto-deletes.")
    if st.button("💾 Save & Get Shareable Link", key="voucher_save_share"):
        try:
            voucher_dir = "/opt/momira-tc-tool/vouchers"
            os.makedirs(voucher_dir, exist_ok=True)
            svc_date_slug = (service_date or "nodate").replace("/", "-")
            vid = str(uuid.uuid4())
            fname = f"{vid}_{svc_date_slug}.html"
            fpath = os.path.join(voucher_dir, fname)
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(html)
            share_url = f"https://tool.momira.travel/v/{fname}"
            expiry_note = ""
            if service_date:
                try:
                    from dateutil.relativedelta import relativedelta
                    svc_dt = datetime.strptime(svc_date_slug, "%Y-%m-%d").date()
                    expiry = svc_dt + relativedelta(months=1)
                    expiry_note = f" · expires {expiry.strftime('%d %b %Y')}"
                except Exception:
                    pass
            st.success(f"Voucher saved{expiry_note}!")
            st.code(share_url, language=None)
            st.caption("Anyone with this link can open and download the voucher — no login required.")
        except Exception as e:
            st.error(f"Could not save voucher: {e}")

