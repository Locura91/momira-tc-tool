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
import streamlit as st
from datetime import datetime
from typing import Any, Dict, List

MODULE_BUILD = "2026-12-10-voucher-v2"

# ---------------------------------------------------------------------------
# Momira logo as base64 data URI (embedded so voucher HTML is self-contained)
# ---------------------------------------------------------------------------
_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static", "momira-logo.png")

def _logo_data_uri() -> str:
    try:
        with open(_LOGO_PATH, "rb") as f:
            return "data:image/png;base64," + base64.b64encode(f.read()).decode()
    except Exception:
        return ""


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
            pickup_time = ""
            direction = "outbound"
        elif is_inbound:
            flight_time = time_part
            pickup_time = ""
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
            "description": svc.get("providerDescription") or "",
            "transfer_type": transfer_type,
            "service_type": svc.get("serviceType") or "",
            "status": svc.get("status") or "",
            "supplier_id": svc.get("supplierId") or "",
            "is_marketplace": "MARKETPLACE" in (svc.get("provider") or "").upper(),
            "_raw": svc,
        })
    manual = booking.get("manualServices") or {}
    for svc in manual.get("transfer") or []:
        results.append({
            "type": "Transfer",
            "name": svc.get("name") or svc.get("description") or "",
            "date": svc.get("date") or svc.get("serviceDate") or "",
            "pickup_location": svc.get("origin") or svc.get("pickupLocation") or "",
            "dropoff_location": svc.get("destination") or svc.get("dropoffLocation") or "",
            "pickup_time": svc.get("pickupTime") or svc.get("time") or "",
            "vehicle_type": svc.get("vehicleType") or "",
            "supplier": svc.get("supplierName") or "",
            "supplier_ref": svc.get("bookingReference") or "",
            "remarks": str(svc.get("remarks") or ""),
            "flight_number": svc.get("flightNumber") or "",
            "airline": svc.get("airline") or "",
            "flight_arrival_time": "",
            "accommodation": "",
            "accommodation_address": "",
            "description": svc.get("description") or "",
            "is_marketplace": False,
            "_raw": svc,
        })
    return results


def _extract_transports(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    for svc in booking.get("transportservice") or booking.get("transportService") or []:
        segments = svc.get("segment") or []
        for seg in segments:
            results.append({
                "type": "Transport",
                "name": svc.get("name") or svc.get("transportName") or "",
                "description": svc.get("description") or "",
                "date": seg.get("departureDate") or svc.get("date") or "",
                "departure_location": seg.get("departureAirportName") or seg.get("departureAirport") or "",
                "arrival_location": seg.get("arrivalAirportName") or seg.get("arrivalAirport") or "",
                "departure_time": seg.get("departureTime") or seg.get("departureDate") or "",
                "arrival_time": seg.get("arrivalTime") or "",
                "flight_number": seg.get("flightNumber") or seg.get("transportNumber") or "",
                "airline": seg.get("airline") or seg.get("carrier") or svc.get("supplierName") or "",
                "supplier": svc.get("supplierName") or svc.get("supplier") or "",
                "supplier_ref": svc.get("bookingReference") or svc.get("providerBookingReference") or "",
                "remarks": svc.get("remarks") or "",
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
                "supplier": svc.get("supplierName") or "",
                "supplier_ref": svc.get("bookingReference") or "",
                "remarks": svc.get("remarks") or "",
                "_raw": svc,
            })
    return results


def _extract_tickets(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    raw_list = (booking.get("ticketservice") or booking.get("ticketService")
                or booking.get("ticketServices") or booking.get("ticket") or [])
    for svc in raw_list:
        results.append({
            "type": "Excursion / Ticket",
            "name": svc.get("name") or svc.get("ticketName") or "",
            "description": svc.get("description") or "",
            "date": svc.get("date") or svc.get("serviceDate") or "",
            "meeting_point": svc.get("pickupLocation") or svc.get("meetingPoint") or "",
            "start_time": svc.get("pickupTime") or svc.get("time") or svc.get("startTime") or "",
            "duration": svc.get("duration") or "",
            "language": svc.get("language") or "",
            "inclusions": svc.get("inclusions") or svc.get("included") or "",
            "exclusions": svc.get("exclusions") or svc.get("excluded") or "",
            "supplier": svc.get("supplierName") or svc.get("supplier") or "",
            "supplier_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": svc.get("remarks") or svc.get("notes") or "",
            "_raw": svc,
        })
    manual = booking.get("manualServices") or {}
    for svc in manual.get("ticket") or []:
        results.append({
            "type": "Excursion / Ticket",
            "name": svc.get("name") or svc.get("description") or "",
            "description": svc.get("description") or "",
            "date": svc.get("date") or "",
            "meeting_point": svc.get("meetingPoint") or "",
            "start_time": svc.get("time") or "",
            "duration": svc.get("duration") or "",
            "language": svc.get("language") or "",
            "inclusions": svc.get("inclusions") or "",
            "exclusions": svc.get("exclusions") or "",
            "supplier": svc.get("supplierName") or "",
            "supplier_ref": svc.get("providerBookingReference") or "",
            "remarks": svc.get("remarks") or "",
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


def _extract_all_services(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    all_svcs = []
    all_svcs.extend(_extract_transfers(booking))
    all_svcs.extend(_extract_transports(booking))
    all_svcs.extend(_extract_tickets(booking))
    return all_svcs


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
    passengers = []
    dist_list = booking.get("distribution") or []
    for dist in dist_list:
        for p in (dist.get("person") or []):
            name = f"{p.get('name', '')} {p.get('lastName', '')}".strip()
            if name:
                passengers.append(name)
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
                passengers.append(name)
    user_data = booking.get("user") or {}
    reseller = (booking.get("resellerName") or booking.get("reseller")
                or user_data.get("agency") or "")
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
        "passenger_names": passengers,
        "reseller": reseller,
        "booking_date": booking_date,
        "sales_channel": booking.get("salesChannel") or "",
    }


# ---------------------------------------------------------------------------
# HTML escape
# ---------------------------------------------------------------------------

def _esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------------------
# HTML voucher generation — per product type
# ---------------------------------------------------------------------------

_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap');

*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
  background: #f0f2f5;
  color: #1a1a2e;
  padding: 24px;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}

.voucher {
  max-width: 700px;
  margin: 0 auto;
  background: #fff;
  border-radius: 16px;
  box-shadow: 0 2px 20px rgba(0,0,0,0.07);
  overflow: hidden;
}

/* Header */
.v-header {
  background: #fff;
  color: #1a2744;
  padding: 28px 32px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 3px solid #1a2744;
}
.v-header-logo img {
  height: 44px;
}
.v-header-right { text-align: right; }
.v-header-right .label {
  font-size: 10px; text-transform: uppercase; letter-spacing: 1.5px;
  color: #8898aa; margin-bottom: 2px;
}
.v-header-right .value {
  font-size: 18px; font-weight: 700; color: #1a2744;
  font-family: 'SF Mono', 'Consolas', monospace;
}

/* Type badge */
.v-type-badge {
  display: inline-block;
  padding: 6px 16px;
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 1px;
  border-radius: 20px;
  margin: 24px 32px 0;
}
.v-type-badge.transfer { background: #e8f4fd; color: #1565c0; }
.v-type-badge.transport { background: #fff3e0; color: #e65100; }
.v-type-badge.ticket { background: #e8f5e9; color: #2e7d32; }

/* Body */
.v-body { padding: 20px 32px 28px; }

.v-service-name {
  font-size: 20px; font-weight: 700; color: #1a2744;
  margin-bottom: 20px; line-height: 1.3;
}

/* Route bar */
.v-route {
  display: flex; align-items: center; gap: 12px;
  background: linear-gradient(135deg, #f8fafc 0%, #eef2f7 100%);
  border-radius: 12px; padding: 18px 20px;
  margin-bottom: 24px; border: 1px solid #e3e8ef;
}
.v-route-point { flex: 1; }
.v-route-label {
  font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1.2px; color: #8898aa; margin-bottom: 3px;
}
.v-route-value { font-size: 16px; font-weight: 600; color: #1a2744; }
.v-route-arrow {
  font-size: 20px; color: #1565c0; flex-shrink: 0;
  display: flex; align-items: center;
}
.v-route-arrow svg { width: 32px; height: 32px; }

/* Detail rows */
.v-grid {
  display: grid; grid-template-columns: 1fr 1fr;
  gap: 0; margin-bottom: 20px;
  border: 1px solid #e3e8ef; border-radius: 10px;
  overflow: hidden;
}
.v-cell {
  padding: 14px 18px;
  border-bottom: 1px solid #f0f2f5;
}
.v-cell:nth-child(odd) { border-right: 1px solid #f0f2f5; }
.v-cell:last-child, .v-cell:nth-last-child(2):nth-child(odd) { border-bottom: none; }
.v-cell.full { grid-column: 1 / -1; border-right: none; }
.v-cell-label {
  font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1.2px; color: #8898aa; margin-bottom: 3px;
}
.v-cell-value { font-size: 14px; font-weight: 500; color: #1a2744; }

/* Emergency phone highlight */
.v-emergency {
  display: flex; align-items: center; gap: 10px;
  background: #fff8e1; border: 1px solid #ffe082;
  border-radius: 10px; padding: 14px 18px; margin-bottom: 20px;
}
.v-emergency-icon { font-size: 20px; }
.v-emergency-label {
  font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1px; color: #f57f17;
}
.v-emergency-value { font-size: 15px; font-weight: 600; color: #e65100; }

/* Inclusions / exclusions for tickets */
.v-incl-section { margin-bottom: 20px; }
.v-incl-title {
  font-size: 13px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.5px; margin-bottom: 8px; color: #1a2744;
}
.v-incl-list { list-style: none; padding: 0; }
.v-incl-list li {
  padding: 6px 0; font-size: 14px; color: #333;
  display: flex; align-items: flex-start; gap: 8px;
}
.v-incl-list li .icon { flex-shrink: 0; font-size: 14px; }
.v-incl-list.included li .icon { color: #2e7d32; }
.v-incl-list.excluded li .icon { color: #c62828; }

/* Remarks */
.v-remarks {
  background: #f8fafc; border-radius: 8px;
  padding: 14px 18px; margin-bottom: 20px;
  border-left: 3px solid #1565c0;
}
.v-remarks-label {
  font-size: 10px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 1px; color: #8898aa; margin-bottom: 4px;
}
.v-remarks-text { font-size: 13px; color: #444; line-height: 1.5; }

/* Footer */
.v-footer {
  background: #f8fafc; border-top: 1px solid #e3e8ef;
  padding: 16px 32px;
  display: flex; justify-content: space-between; align-items: center;
}
.v-footer-text { font-size: 11px; color: #8898aa; }
.v-footer-brand {
  font-size: 13px; font-weight: 700; color: #1a2744;
  letter-spacing: -0.3px;
}
.v-footer-note {
  font-size: 11px; color: #aaa; text-align: center;
  padding: 8px 32px 16px; background: #f8fafc;
}

@media print {
  body { background: #fff; padding: 0; }
  .voucher { box-shadow: none; border-radius: 0; }
}
"""

_ARROW_SVG = '<svg viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M6 16h20m0 0l-6-6m6 6l-6 6" stroke="#1565c0" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'


def _generate_transfer_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    direction = d.get("direction", "")
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if direction == "outbound":
        if d.get("pickup_time"):
            cells.append(("Pickup Time", d["pickup_time"]))
        if d.get("flight_time"):
            cells.append(("Flight Departure", d["flight_time"]))
    elif direction == "inbound":
        if d.get("flight_time"):
            cells.append(("Flight Arrival", d["flight_time"]))
        if d.get("pickup_time"):
            cells.append(("Pickup Time", d["pickup_time"]))
    else:
        if d.get("pickup_time"):
            cells.append(("Pickup Time", d["pickup_time"]))
        if d.get("flight_time"):
            cells.append(("Flight Time", d["flight_time"]))
    if d.get("flight_number"):
        cells.append(("Flight Number", d["flight_number"]))
    if d.get("airline"):
        cells.append(("Airline", d["airline"]))
    if d.get("accommodation"):
        cells.append(("Accommodation", d["accommodation"]))
    if d.get("hub"):
        hub_label = "Airport / Station" if not direction else ("Airport / Station" if direction else "Hub")
        cells.append((hub_label, d["hub"]))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    if direction == "outbound":
        route_html = _build_route(d.get("accommodation", "") or d.get("pickup_location", ""),
                                  d.get("hub", "") or d.get("dropoff_location", ""),
                                  from_label="PICKUP", to_label="DROP-OFF")
    elif direction == "inbound":
        route_html = _build_route(d.get("hub", "") or d.get("pickup_location", ""),
                                  d.get("accommodation", "") or d.get("dropoff_location", ""),
                                  from_label="ARRIVAL", to_label="DROP-OFF")
    else:
        route_html = _build_route(d.get("pickup_location", ""), d.get("dropoff_location", ""))
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    hint_html = '<div style="margin:10px 0;padding:8px 12px;background:#FFF8E1;border-left:3px solid #FFC107;font-size:13px;color:#795548;border-radius:0 4px 4px 0">&#9201; We advise to be 15 minutes prior at the meeting point.</div>'

    return _wrap_voucher(
        logo_uri=logo_uri,
        booking_ref=d.get("booking_ref", ""),
        booking_date=d.get("booking_date", ""),
        badge_class="transfer",
        badge_text="Transfer Voucher",
        service_name=d.get("service_name", ""),
        route_html=route_html,
        cells_html=cells_html,
        emergency_html=emergency_html,
        remarks_html=hint_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
    )


def _generate_transport_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if d.get("flight_number"):
        cells.append(("Flight / Ferry Number", d["flight_number"]))
    if d.get("airline"):
        cells.append(("Airline / Carrier", d["airline"]))
    if d.get("departure_time"):
        cells.append(("Departure Time", d["departure_time"]))
    if d.get("arrival_time"):
        cells.append(("Arrival Time", d["arrival_time"]))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    route_html = _build_route(d.get("departure_location", ""), d.get("arrival_location", ""), from_label="DEPARTURE", to_label="ARRIVAL")
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))
    desc_html = ""
    if d.get("description"):
        desc_html = f'<div class="v-remarks"><div class="v-remarks-label">Description</div><div class="v-remarks-text">{_esc(d["description"])}</div></div>'
    hint_html = '<div style="margin:10px 0;padding:8px 12px;background:#FFF8E1;border-left:3px solid #FFC107;font-size:13px;color:#795548;border-radius:0 4px 4px 0">&#9201; We advise to be 15 minutes prior at the meeting point.</div>'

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
        remarks_html=hint_html + desc_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
    )


def _generate_ticket_voucher(d: Dict[str, Any]) -> str:
    logo_uri = _logo_data_uri()
    cells = []
    cells.append(("Date", d.get("service_date", "")))
    if d.get("start_time"):
        cells.append(("Start Time", d["start_time"]))
    if d.get("meeting_point"):
        cells.append(("Meeting Point", d["meeting_point"]))
    if d.get("duration"):
        cells.append(("Duration", d["duration"]))
    if d.get("language"):
        cells.append(("Language", d["language"]))
    cells.append(("Passengers", str(d.get("pax_count", ""))))
    cells.append(("Main Guest", d.get("contact_name", "")))
    if d.get("reseller"):
        cells.append(("Reseller", d["reseller"]))
    cells.append(("Supplier", d.get("supplier", "")))
    if d.get("supplier_ref") and not d.get("is_marketplace"):
        cells.append(("Supplier Ref.", d["supplier_ref"]))

    cells_html = _build_grid_cells(cells)
    emergency_html = _build_emergency(d.get("emergency_phone", ""), d.get("emergency_email", ""))
    remarks_html = _build_remarks(d.get("remarks", ""))

    desc_html = ""
    if d.get("description"):
        desc_html = f'<div class="v-remarks"><div class="v-remarks-label">Tour Description</div><div class="v-remarks-text">{_esc(d["description"])}</div></div>'

    # Inclusions / exclusions
    incl_html = ""
    if d.get("inclusions"):
        items = [i.strip() for i in d["inclusions"].split("\n") if i.strip()]
        if items:
            li = "".join(f'<li><span class="icon">&#10003;</span> {_esc(i)}</li>' for i in items)
            incl_html += f'<div class="v-incl-section"><div class="v-incl-title">Included</div><ul class="v-incl-list included">{li}</ul></div>'
    if d.get("exclusions"):
        items = [i.strip() for i in d["exclusions"].split("\n") if i.strip()]
        if items:
            li = "".join(f'<li><span class="icon">&#10007;</span> {_esc(i)}</li>' for i in items)
            incl_html += f'<div class="v-incl-section"><div class="v-incl-title">Not Included</div><ul class="v-incl-list excluded">{li}</ul></div>'

    hint_html = '<div style="margin:10px 0;padding:8px 12px;background:#FFF8E1;border-left:3px solid #FFC107;font-size:13px;color:#795548;border-radius:0 4px 4px 0">&#9201; We advise to be 15 minutes prior at the meeting point.</div>'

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
        remarks_html=hint_html + desc_html + incl_html + remarks_html,
        is_marketplace=d.get("is_marketplace", False),
        supplier_ref=d.get("supplier_ref", ""),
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
        parts.append(f'<div class="v-emergency-value">&#9742; {_esc(phone)}</div>')
    if email:
        parts.append(f'<div class="v-emergency-value">&#9993; {_esc(email)}</div>')
    return f"""<div class="v-emergency">
  <div><div class="v-emergency-label">Emergency Contact (Supplier)</div>{"".join(parts)}</div>
</div>"""


def _build_remarks(text: str) -> str:
    if not text:
        return ""
    return f"""<div class="v-remarks">
  <div class="v-remarks-label">Remarks</div>
  <div class="v-remarks-text">{_esc(text)}</div>
</div>"""


def _wrap_voucher(*, logo_uri, booking_ref, booking_date="", badge_class, badge_text,
                  service_name, route_html, cells_html, emergency_html, remarks_html,
                  is_marketplace=False, supplier_ref="") -> str:
    logo_img = f'<img src="{logo_uri}" alt="momira.travel">' if logo_uri else '<span style="font-size:18px;font-weight:700">momira.travel</span>'

    if is_marketplace and supplier_ref:
        header_ref_label = "Booking Reference"
        header_ref_value = supplier_ref
        footer_internal = f'<div style="font-size:10px;color:#999;margin-top:4px">Internal ref: {_esc(booking_ref)}</div>'
    else:
        header_ref_label = "Booking Reference"
        header_ref_value = booking_ref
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
    <div class="v-header-logo">{logo_img}</div>
    <div class="v-header-right">
      <div class="label">{header_ref_label}</div>
      <div class="value">{_esc(header_ref_value)}</div>
    </div>
  </div>

  <div class="v-type-badge {badge_class}">{_esc(badge_text)}</div>

  <div class="v-body">
    <div class="v-service-name">{_esc(service_name)}</div>
    {route_html}
    <div class="v-grid">
      {cells_html}
    </div>
    {emergency_html}
    {remarks_html}
  </div>

  <div class="v-footer">
    <div class="v-footer-text">Booking date: {_esc(booking_date)}{footer_internal}</div>
    <div class="v-footer-brand">momira.travel</div>
  </div>
  <div class="v-footer-note">Please provide this voucher to your service provider upon arrival.</div>
</div>
</body>
</html>"""


def _generate_voucher_html(data: Dict[str, Any]) -> str:
    svc_type = data.get("service_type", "Transfer")
    if svc_type == "Transfer":
        return _generate_transfer_voucher(data)
    elif svc_type == "Transport":
        return _generate_transport_voucher(data)
    else:
        return _generate_ticket_voucher(data)


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

def _get_booking_client():
    from travelcompositor_api import TravelCompositorAPI
    return TravelCompositorAPI()


def render_voucher_creation_flow(client):
    st.header("Voucher Creation")

    if st.button("Back", key="voucher_back"):
        for k in list(st.session_state.keys()):
            if k.startswith("voucher_") or k.startswith("v_"):
                del st.session_state[k]
        st.session_state.active_tool = None
        st.rerun()

    # ── Step 1: Product type ──
    st.subheader("Step 1 — Select product type")
    svc_type = st.selectbox(
        "What kind of voucher do you need?",
        ["Transfer", "Transport", "Excursion / Ticket"],
        key="voucher_svc_type",
    )

    # ── Step 2: Booking number + fetch ──
    st.subheader("Step 2 — Booking number")
    booking_ref = st.text_input(
        "Booking number (e.g. BNR-1041)",
        key="voucher_bnr",
        placeholder="BNR-1041",
    ).strip()

    fetch_clicked = st.button("Fetch booking", key="voucher_fetch",
                              disabled=not booking_ref, type="primary")

    if fetch_clicked and booking_ref:
        with st.spinner(f"Fetching {booking_ref}..."):
            try:
                booking_client = _get_booking_client()
                result = booking_client.get_booking("momiratravel", booking_ref)
                if isinstance(result, dict) and "error" in result:
                    st.error(f"Could not fetch booking: {result.get('message', result)}")
                    return
                st.session_state["voucher_booking"] = result
                st.session_state["voucher_booking_ref"] = booking_ref
                services = _extract_all_services(result)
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

    if "voucher_booking" not in st.session_state:
        st.info("Enter a booking number and click Fetch to load the booking data.")
        return

    booking = st.session_state.get("voucher_booking")
    services = st.session_state.get("voucher_services") or []
    pax = st.session_state.get("voucher_pax") or {}
    bnr = st.session_state.get("voucher_booking_ref", booking_ref)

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

    # ── Step 3: Editable fields (pre-filled from API) ──
    st.subheader("Step 3 — Voucher details")

    # Pre-fill from found services of matching type
    matching = [s for s in services if s["type"] == svc_type]
    prefill = {}
    if len(matching) == 1:
        prefill = matching[0]
        st.info(f"Pre-filled from: **{prefill.get('name', '')}**")
    elif len(matching) > 1:
        opts = ["(Manual entry)"] + [
            f"{s.get('name', '') or '(unnamed)'} — {s.get('date', '')}" for s in matching
        ]
        pick = st.selectbox("Pre-fill from booking service", opts, key="voucher_pick_svc",
                            index=1)
        if pick != "(Manual entry)":
            idx = opts.index(pick) - 1
            prefill = matching[idx]

    # --- Common fields ---
    service_name = st.text_input("Service name", value=prefill.get("name", ""), key="voucher_svc_name")
    service_date = st.text_input("Date of service", value=prefill.get("date", ""), key="voucher_svc_date")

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

        col_pt1, col_pt2 = st.columns(2)
        with col_pt1:
            pickup_time = st.text_input("Pickup time (HH:MM)", value=prefill.get("pickup_time", ""), key="v_pickup_time")
        with col_pt2:
            flight_lbl = "Flight departure time" if direction == "outbound" else "Flight arrival time" if direction == "inbound" else "Flight time"
            flight_time = st.text_input(flight_lbl, value=prefill.get("flight_time", ""), key="v_flight_time")

        col3, col4 = st.columns(2)
        with col3:
            flight_number = st.text_input("Flight number", value=prefill.get("flight_number", ""), key="v_flight")
        with col4:
            airline = st.text_input("Airline", value=prefill.get("airline", ""), key="v_airline")

    elif svc_type == "Transport":
        col1, col2 = st.columns(2)
        with col1:
            dep_loc = st.text_input("Departure location", value=prefill.get("departure_location", ""), key="v_dep")
        with col2:
            arr_loc = st.text_input("Arrival location", value=prefill.get("arrival_location", ""), key="v_arr")

        col3, col4 = st.columns(2)
        with col3:
            flight_number = st.text_input("Flight / ferry number", value=prefill.get("flight_number", ""), key="v_flight")
        with col4:
            airline = st.text_input("Airline / carrier", value=prefill.get("airline", ""), key="v_airline")

        col5, col6 = st.columns(2)
        with col5:
            dep_time = st.text_input("Departure time", value=prefill.get("departure_time", ""), key="v_dep_time")
        with col6:
            arr_time = st.text_input("Arrival time", value=prefill.get("arrival_time", ""), key="v_arr_time")

        description = st.text_area("Transport description", value=prefill.get("description", ""), key="v_desc")

    else:  # Excursion / Ticket
        description = st.text_area("Tour description", value=prefill.get("description", ""), key="v_desc")

        col1, col2 = st.columns(2)
        with col1:
            start_time = st.text_input("Start time", value=prefill.get("start_time", ""), key="v_start")
        with col2:
            meeting_point = st.text_input("Meeting point / address", value=prefill.get("meeting_point", ""), key="v_meet")

        col3, col4 = st.columns(2)
        with col3:
            duration = st.text_input("Duration", value=prefill.get("duration", ""), key="v_duration")
        with col4:
            language = st.text_input("Language", value=prefill.get("language", ""), key="v_lang")

        inclusions = st.text_area("Inclusions (one per line)", value=prefill.get("inclusions", ""), key="v_incl")
        exclusions = st.text_area("Exclusions (one per line)", value=prefill.get("exclusions", ""), key="v_excl")

    # --- Common bottom fields ---
    st.markdown("---")
    col_p1, col_p2 = st.columns(2)
    with col_p1:
        pax_count = st.number_input("Number of passengers", min_value=0,
                                     value=pax.get("total_pax", 0), key="v_pax")
    with col_p2:
        contact_name = st.text_input("Main guest name",
                                      value=pax.get("contact_name", ""), key="v_lead")

    col_s1, col_s2 = st.columns(2)
    with col_s1:
        supplier = st.text_input("Supplier name", value=prefill.get("supplier", ""), key="v_supplier")
    with col_s2:
        supplier_ref = st.text_input("Supplier reference", value=prefill.get("supplier_ref", ""), key="v_sup_ref")

    reseller = st.text_input("Reseller", value=pax.get("reseller", ""), key="v_reseller",
                              help="Travel agency / reseller if applicable")

    # Pre-fill from supplier data if fetched
    sup_data = st.session_state.get("voucher_supplier_data") or {}
    default_emergency_phone = (sup_data.get("emergencyPhone") or sup_data.get("phone")
                               or sup_data.get("telephone") or sup_data.get("contactPhone")
                               or sup_data.get("emergencyTelephone") or "")
    default_emergency_email = (sup_data.get("email") or sup_data.get("contactEmail")
                               or sup_data.get("emergencyEmail") or "")

    col_e1, col_e2 = st.columns(2)
    with col_e1:
        emergency_phone = st.text_input("Supplier emergency phone", value=default_emergency_phone,
                                         key="v_emergency",
                                         help="Emergency contact number from the supplier contract")
    with col_e2:
        emergency_email = st.text_input("Supplier email", value=default_emergency_email,
                                         key="v_emergency_email",
                                         help="Supplier contact email")

    remarks = st.text_area("Remarks / additional info", value=prefill.get("remarks", ""), key="v_remarks")

    # ── Build voucher data from current field values ──
    is_marketplace = (pax.get("sales_channel") or "").upper() == "MARKETPLACE"
    voucher_data = {
        "service_type": svc_type,
        "booking_ref": bnr,
        "booking_date": pax.get("booking_date", ""),
        "is_marketplace": is_marketplace,
        "service_name": service_name,
        "service_date": service_date,
        "pax_count": pax_count,
        "contact_name": contact_name,
        "reseller": reseller,
        "supplier": supplier,
        "supplier_ref": supplier_ref,
        "emergency_phone": emergency_phone,
        "emergency_email": emergency_email,
        "remarks": remarks,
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
        })
    elif svc_type == "Transport":
        voucher_data.update({
            "departure_location": dep_loc,
            "arrival_location": arr_loc,
            "departure_time": dep_time,
            "arrival_time": arr_time,
            "flight_number": flight_number,
            "airline": airline,
            "description": description,
        })
    else:
        voucher_data.update({
            "description": description,
            "start_time": start_time,
            "meeting_point": meeting_point,
            "duration": duration,
            "language": language,
            "inclusions": inclusions,
            "exclusions": exclusions,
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
    if not emergency_phone:
        missing.append("Supplier emergency phone")
    if not emergency_email:
        missing.append("Supplier email")
    if svc_type == "Transfer":
        if not pickup_loc:
            missing.append("From location")
        if not dropoff_loc:
            missing.append("To location")
        if not pickup_time:
            missing.append("Pickup time")
    elif svc_type == "Transport":
        if not dep_loc:
            missing.append("Departure location")
        if not arr_loc:
            missing.append("Arrival location")
        if not flight_number:
            missing.append("Flight / ferry number")
    else:
        if not start_time:
            missing.append("Start time")
        if not meeting_point:
            missing.append("Meeting point")

    if missing:
        st.warning(f"**Missing fields** (please fill in above): {', '.join(missing)}")

    # ── Step 4: Live preview + download ──
    st.divider()
    st.subheader("Voucher Preview")

    html = _generate_voucher_html(voucher_data)
    st.components.v1.html(html, height=700, scrolling=True)

    col_dl1, col_dl2 = st.columns(2)
    safe_ref = re.sub(r'[^a-zA-Z0-9_-]', '_', bnr or "manual")
    with col_dl1:
        st.download_button(
            "Download voucher (HTML)",
            data=html,
            file_name=f"voucher_{safe_ref}.html",
            mime="text/html",
            key="voucher_download_html",
            use_container_width=True,
        )
    with col_dl2:
        if st.button("Save to server", key="voucher_save", use_container_width=True):
            out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voucher_output")
            os.makedirs(out_dir, exist_ok=True)
            html_path = os.path.join(out_dir, f"voucher_{safe_ref}.html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html)
            st.success(f"Saved to voucher_output/voucher_{safe_ref}.html")
