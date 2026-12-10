"""
flows/voucher_creation.py — Voucher creation for transfers, transports, and excursions/tickets.

The user enters a booking number (BNR-xxxx), the tool fetches the booking from TC API,
extracts services, and lets the user generate a clean, modern, printable voucher PDF
(no prices displayed). The user can also manually fill in or override any field.
"""
import copy
import io
import os
import re
import streamlit as st
from datetime import date, datetime
from typing import Any, Dict, List, Optional

MODULE_BUILD = "2026-12-10-voucher-creation"

# ---------------------------------------------------------------------------
# Booking data extraction
# ---------------------------------------------------------------------------

def _extract_transfers(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract transfer services from a booking."""
    results = []
    for svc in booking.get("transferservice") or booking.get("transferService") or []:
        results.append({
            "type": "Transfer",
            "name": svc.get("name") or svc.get("transferName") or "",
            "date": svc.get("date") or svc.get("serviceDate") or "",
            "pickup_location": svc.get("pickupLocation") or svc.get("departure") or "",
            "dropoff_location": svc.get("dropoffLocation") or svc.get("arrival") or "",
            "pickup_time": svc.get("pickupTime") or svc.get("time") or "",
            "vehicle_type": svc.get("vehicleType") or "",
            "supplier": svc.get("supplierName") or svc.get("supplier") or "",
            "supplier_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": svc.get("remarks") or svc.get("notes") or "",
            "_raw": svc,
        })
    # Also check manualServices.transfer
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
            "supplier_ref": svc.get("providerBookingReference") or "",
            "remarks": svc.get("remarks") or "",
            "_raw": svc,
        })
    return results


def _extract_transports(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract transport services from a booking."""
    results = []
    for svc in booking.get("transportservice") or booking.get("transportService") or []:
        segments = svc.get("segment") or []
        for seg in segments:
            results.append({
                "type": "Transport",
                "name": svc.get("name") or svc.get("transportName") or "",
                "date": seg.get("departureDate") or svc.get("date") or "",
                "pickup_location": seg.get("departureAirportName") or seg.get("departureAirport") or "",
                "dropoff_location": seg.get("arrivalAirportName") or seg.get("arrivalAirport") or "",
                "pickup_time": seg.get("departureDate") or "",
                "vehicle_type": seg.get("flightNumber") or "",
                "supplier": svc.get("supplierName") or svc.get("supplier") or "",
                "supplier_ref": svc.get("bookingReference") or svc.get("providerBookingReference") or "",
                "remarks": svc.get("remarks") or "",
                "_raw": svc,
            })
        if not segments:
            results.append({
                "type": "Transport",
                "name": svc.get("name") or "",
                "date": svc.get("date") or "",
                "pickup_location": "",
                "dropoff_location": "",
                "pickup_time": "",
                "vehicle_type": "",
                "supplier": svc.get("supplierName") or "",
                "supplier_ref": svc.get("bookingReference") or "",
                "remarks": svc.get("remarks") or "",
                "_raw": svc,
            })
    return results


def _extract_tickets(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract ticket/excursion services from a booking."""
    results = []
    for svc in booking.get("ticketservice") or booking.get("ticketService") or []:
        results.append({
            "type": "Excursion / Ticket",
            "name": svc.get("name") or svc.get("ticketName") or "",
            "date": svc.get("date") or svc.get("serviceDate") or "",
            "pickup_location": svc.get("pickupLocation") or svc.get("meetingPoint") or "",
            "dropoff_location": "",
            "pickup_time": svc.get("pickupTime") or svc.get("time") or "",
            "vehicle_type": "",
            "supplier": svc.get("supplierName") or svc.get("supplier") or "",
            "supplier_ref": svc.get("providerBookingReference") or svc.get("bookingReference") or "",
            "remarks": svc.get("remarks") or svc.get("notes") or "",
            "_raw": svc,
        })
    # Also check manualServices.ticket
    manual = booking.get("manualServices") or {}
    for svc in manual.get("ticket") or []:
        results.append({
            "type": "Excursion / Ticket",
            "name": svc.get("name") or svc.get("description") or "",
            "date": svc.get("date") or "",
            "pickup_location": svc.get("meetingPoint") or "",
            "dropoff_location": "",
            "pickup_time": svc.get("time") or "",
            "vehicle_type": "",
            "supplier": svc.get("supplierName") or "",
            "supplier_ref": svc.get("providerBookingReference") or "",
            "remarks": svc.get("remarks") or "",
            "_raw": svc,
        })
    return results


def _extract_all_services(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract all voucher-eligible services from a booking."""
    all_svcs = []
    all_svcs.extend(_extract_transfers(booking))
    all_svcs.extend(_extract_transports(booking))
    all_svcs.extend(_extract_tickets(booking))
    return all_svcs


def _pax_info(booking: Dict[str, Any]) -> Dict[str, Any]:
    adults = booking.get("adultCount") or 0
    children = booking.get("childCount") or 0
    infants = booking.get("infantCount") or 0
    contact = booking.get("contactName") or booking.get("mainContact") or ""
    phone = booking.get("contactPhone") or booking.get("phone") or ""
    email = booking.get("contactEmail") or booking.get("email") or ""
    return {
        "adults": adults,
        "children": children,
        "infants": infants,
        "total_pax": adults + children + infants,
        "contact_name": contact,
        "contact_phone": phone,
        "contact_email": email,
    }


# ---------------------------------------------------------------------------
# PDF generation
# ---------------------------------------------------------------------------

def _generate_voucher_html(data: Dict[str, Any]) -> str:
    """Generate a clean, modern HTML voucher."""
    service_type = data.get("service_type", "Transfer")
    booking_ref = data.get("booking_ref", "")
    service_name = data.get("service_name", "")
    service_date = data.get("service_date", "")
    pickup_location = data.get("pickup_location", "")
    dropoff_location = data.get("dropoff_location", "")
    pickup_time = data.get("pickup_time", "")
    pax_count = data.get("pax_count", "")
    contact_name = data.get("contact_name", "")
    contact_phone = data.get("contact_phone", "")
    supplier = data.get("supplier", "")
    supplier_ref = data.get("supplier_ref", "")
    remarks = data.get("remarks", "")

    route_html = ""
    if pickup_location and dropoff_location:
        route_html = f"""
        <div class="route-section">
            <div class="route-point">
                <div class="route-label">FROM</div>
                <div class="route-value">{_esc(pickup_location)}</div>
            </div>
            <div class="route-arrow">→</div>
            <div class="route-point">
                <div class="route-label">TO</div>
                <div class="route-value">{_esc(dropoff_location)}</div>
            </div>
        </div>"""
    elif pickup_location:
        route_html = f"""
        <div class="route-section">
            <div class="route-point" style="flex:1">
                <div class="route-label">MEETING POINT</div>
                <div class="route-value">{_esc(pickup_location)}</div>
            </div>
        </div>"""

    remarks_html = ""
    if remarks:
        remarks_html = f"""
        <div class="detail-row" style="grid-column: 1 / -1;">
            <div class="detail-label">REMARKS</div>
            <div class="detail-value">{_esc(remarks)}</div>
        </div>"""

    type_icon = {"Transfer": "🚐", "Transport": "✈️", "Excursion / Ticket": "🎫"}.get(service_type, "📄")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Travel Voucher — {_esc(booking_ref)}</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap');

  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

  body {{
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    background: #f5f5f5;
    color: #1a1a2e;
    padding: 24px;
  }}

  .voucher {{
    max-width: 720px;
    margin: 0 auto;
    background: #fff;
    border-radius: 16px;
    box-shadow: 0 4px 24px rgba(0,0,0,0.08);
    overflow: hidden;
  }}

  .voucher-header {{
    background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
    color: #fff;
    padding: 32px 36px;
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
  }}

  .voucher-header-left h1 {{
    font-size: 22px;
    font-weight: 700;
    letter-spacing: -0.3px;
    margin-bottom: 4px;
  }}

  .voucher-header-left .subtitle {{
    font-size: 13px;
    font-weight: 400;
    opacity: 0.75;
  }}

  .voucher-header-right {{
    text-align: right;
  }}

  .voucher-header-right .ref-label {{
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 1px;
    opacity: 0.6;
    margin-bottom: 4px;
  }}

  .voucher-header-right .ref-value {{
    font-size: 20px;
    font-weight: 700;
    font-family: 'SF Mono', 'Consolas', monospace;
  }}

  .voucher-body {{
    padding: 32px 36px;
  }}

  .service-name {{
    font-size: 18px;
    font-weight: 600;
    color: #1a1a2e;
    margin-bottom: 24px;
    padding-bottom: 16px;
    border-bottom: 2px solid #f0f0f0;
  }}

  .route-section {{
    display: flex;
    align-items: center;
    gap: 16px;
    background: #f8f9fb;
    border-radius: 12px;
    padding: 20px 24px;
    margin-bottom: 24px;
  }}

  .route-point {{
    flex: 1;
  }}

  .route-label {{
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: #888;
    margin-bottom: 4px;
  }}

  .route-value {{
    font-size: 16px;
    font-weight: 600;
    color: #1a1a2e;
  }}

  .route-arrow {{
    font-size: 24px;
    color: #ccc;
    flex-shrink: 0;
  }}

  .details-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 20px;
    margin-bottom: 24px;
  }}

  .detail-row {{
    padding: 0;
  }}

  .detail-label {{
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: #888;
    margin-bottom: 4px;
  }}

  .detail-value {{
    font-size: 15px;
    font-weight: 500;
    color: #1a1a2e;
  }}

  .voucher-footer {{
    background: #f8f9fb;
    padding: 20px 36px;
    border-top: 1px solid #eee;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}

  .footer-text {{
    font-size: 12px;
    color: #888;
  }}

  .footer-logo {{
    font-size: 14px;
    font-weight: 700;
    color: #1a1a2e;
    letter-spacing: -0.3px;
  }}

  @media print {{
    body {{ background: #fff; padding: 0; }}
    .voucher {{ box-shadow: none; border-radius: 0; }}
  }}
</style>
</head>
<body>
<div class="voucher">
  <div class="voucher-header">
    <div class="voucher-header-left">
      <h1>{type_icon} {_esc(service_type)} Voucher</h1>
      <div class="subtitle">Please present this voucher to your service provider</div>
    </div>
    <div class="voucher-header-right">
      <div class="ref-label">Booking Reference</div>
      <div class="ref-value">{_esc(booking_ref)}</div>
    </div>
  </div>

  <div class="voucher-body">
    <div class="service-name">{_esc(service_name)}</div>

    {route_html}

    <div class="details-grid">
      <div class="detail-row">
        <div class="detail-label">DATE</div>
        <div class="detail-value">{_esc(service_date) or '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">PICKUP TIME</div>
        <div class="detail-value">{_esc(pickup_time) or '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">PASSENGERS</div>
        <div class="detail-value">{_esc(str(pax_count)) if pax_count else '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">MAIN CONTACT</div>
        <div class="detail-value">{_esc(contact_name) or '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">CONTACT PHONE</div>
        <div class="detail-value">{_esc(contact_phone) or '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">SUPPLIER</div>
        <div class="detail-value">{_esc(supplier) or '—'}</div>
      </div>
      <div class="detail-row">
        <div class="detail-label">SUPPLIER REFERENCE</div>
        <div class="detail-value">{_esc(supplier_ref) or '—'}</div>
      </div>
      {remarks_html}
    </div>
  </div>

  <div class="voucher-footer">
    <div class="footer-text">Generated {datetime.now().strftime('%d %b %Y, %H:%M')}</div>
    <div class="footer-logo">momira travel</div>
  </div>
</div>
</body>
</html>"""


def _esc(text: str) -> str:
    """HTML-escape a string."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

def _get_booking_client():
    """Booking GET methods only exist on travelcompositor_api.TravelCompositorAPI,
    not on api_client.TravelCompositorAPI (same pattern as flight_monitor.py)."""
    from travelcompositor_api import TravelCompositorAPI
    return TravelCompositorAPI()


def render_voucher_creation_flow(client):
    st.header("📄 Voucher Creation")

    if st.button("🔙 Back", key="voucher_back"):
        st.session_state.active_tool = None
        st.rerun()

    st.caption("Create a travel voucher for transfers, transports, or excursions. "
               "Enter a booking number to auto-fill from the API, or fill in manually.")

    # Step 1: Booking number
    booking_ref = st.text_input(
        "Booking number (e.g. BNR-1033)",
        key="voucher_bnr",
        placeholder="BNR-1033",
    ).strip()

    col_fetch, col_manual = st.columns(2)
    with col_fetch:
        fetch_clicked = st.button("🔍 Fetch booking", key="voucher_fetch",
                                  disabled=not booking_ref, type="primary")
    with col_manual:
        manual_clicked = st.button("✏️ Create manually", key="voucher_manual")

    # Fetch booking data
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

                # Save raw response for diagnostics
                diag_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voucher_diagnostics")
                os.makedirs(diag_dir, exist_ok=True)
                import json
                with open(os.path.join(diag_dir, f"{booking_ref}_response.json"), "w") as f:
                    json.dump(result, f, indent=2, default=str, ensure_ascii=False)
                st.rerun()
            except Exception as e:
                st.error(f"Failed to fetch booking: {e}")
                return

    if manual_clicked:
        st.session_state["voucher_booking"] = None
        st.session_state["voucher_booking_ref"] = booking_ref or ""
        st.session_state["voucher_services"] = []
        st.session_state["voucher_pax"] = {
            "adults": 0, "children": 0, "infants": 0,
            "total_pax": 0, "contact_name": "", "contact_phone": "", "contact_email": "",
        }
        st.rerun()

    # Only proceed if we have data (fetched or manual)
    if "voucher_booking" not in st.session_state:
        return

    booking = st.session_state.get("voucher_booking")
    services = st.session_state.get("voucher_services") or []
    pax = st.session_state.get("voucher_pax") or {}
    bnr = st.session_state.get("voucher_booking_ref", booking_ref)

    st.divider()

    # Show raw booking keys for diagnostics (collapsed)
    if booking:
        with st.expander("📋 Booking data (diagnostic)"):
            st.markdown(f"**Booking reference:** {booking.get('bookingReference', bnr)}")
            st.markdown(f"**Top-level keys:** `{sorted(booking.keys())}`")
            st.markdown(f"**Passengers:** {pax.get('adults', 0)} adults, "
                        f"{pax.get('children', 0)} children, {pax.get('infants', 0)} infants")
            if services:
                st.markdown(f"**Services found:** {len(services)}")
                for i, svc in enumerate(services):
                    st.markdown(f"  {i+1}. **{svc['type']}**: {svc['name'] or '(unnamed)'} — {svc['date']}")
            else:
                st.warning("No transfer/transport/ticket services found in this booking.")
            # Show all keys at second level
            for key in sorted(booking.keys()):
                val = booking[key]
                if isinstance(val, (list, dict)) and val:
                    st.markdown(f"**{key}**: {type(val).__name__} with "
                                f"{len(val)} item(s)")

    # Step 2: Select or fill service details
    st.subheader("Voucher details")

    # Service type
    svc_type = st.selectbox(
        "Service type",
        ["Transfer", "Transport", "Excursion / Ticket"],
        key="voucher_svc_type",
    )

    # If services were found, let user pick one to pre-fill
    matching = [s for s in services if s["type"] == svc_type]
    prefill = {}
    if matching:
        opts = ["(Manual entry)"] + [
            f"{s['name'] or '(unnamed)'} — {s['date']}" for s in matching
        ]
        pick = st.selectbox("Pre-fill from booking service", opts, key="voucher_pick_svc")
        if pick != "(Manual entry)":
            idx = opts.index(pick) - 1
            prefill = matching[idx]

    service_name = st.text_input(
        "Service name / description",
        value=prefill.get("name", ""),
        key="voucher_svc_name",
    )
    service_date = st.text_input(
        "Date of service",
        value=prefill.get("date", ""),
        key="voucher_svc_date",
    )

    col1, col2 = st.columns(2)
    with col1:
        pickup_loc = st.text_input(
            "Pickup / From location",
            value=prefill.get("pickup_location", ""),
            key="voucher_pickup",
        )
    with col2:
        dropoff_loc = st.text_input(
            "Dropoff / To location",
            value=prefill.get("dropoff_location", ""),
            key="voucher_dropoff",
        )

    pickup_time = st.text_input(
        "Pickup time",
        value=prefill.get("pickup_time", ""),
        key="voucher_pickup_time",
    )

    col3, col4 = st.columns(2)
    with col3:
        pax_count = st.number_input(
            "Number of passengers",
            min_value=0,
            value=pax.get("total_pax", 0),
            key="voucher_pax_count",
        )
    with col4:
        contact_name = st.text_input(
            "Main contact person",
            value=pax.get("contact_name", ""),
            key="voucher_contact_name",
        )

    contact_phone = st.text_input(
        "Contact phone number",
        value=pax.get("contact_phone", ""),
        key="voucher_contact_phone",
    )

    col5, col6 = st.columns(2)
    with col5:
        supplier = st.text_input(
            "Supplier name",
            value=prefill.get("supplier", ""),
            key="voucher_supplier",
        )
    with col6:
        supplier_ref = st.text_input(
            "Supplier reference",
            value=prefill.get("supplier_ref", ""),
            key="voucher_supplier_ref",
        )

    remarks = st.text_area(
        "Remarks / additional info",
        value=prefill.get("remarks", ""),
        key="voucher_remarks",
    )

    # Optional file upload
    uploaded_file = st.file_uploader(
        "Attach supplier document (optional)",
        type=["pdf", "png", "jpg", "jpeg"],
        key="voucher_upload",
    )

    st.divider()

    # Step 3: Generate voucher
    if st.button("📄 Generate Voucher", key="voucher_generate", type="primary",
                 use_container_width=True):
        voucher_data = {
            "service_type": svc_type,
            "booking_ref": bnr,
            "service_name": service_name,
            "service_date": service_date,
            "pickup_location": pickup_loc,
            "dropoff_location": dropoff_loc,
            "pickup_time": pickup_time,
            "pax_count": pax_count,
            "contact_name": contact_name,
            "contact_phone": contact_phone,
            "supplier": supplier,
            "supplier_ref": supplier_ref,
            "remarks": remarks,
        }

        html = _generate_voucher_html(voucher_data)

        # Save HTML
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voucher_output")
        os.makedirs(out_dir, exist_ok=True)
        safe_ref = re.sub(r'[^a-zA-Z0-9_-]', '_', bnr or "manual")
        html_path = os.path.join(out_dir, f"voucher_{safe_ref}.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)

        st.session_state["voucher_html"] = html
        st.session_state["voucher_html_path"] = html_path
        st.success("Voucher generated!")

    # Show preview and download
    if st.session_state.get("voucher_html"):
        st.subheader("Preview")
        st.components.v1.html(st.session_state["voucher_html"], height=700, scrolling=True)

        st.download_button(
            "⬇️ Download voucher (HTML)",
            data=st.session_state["voucher_html"],
            file_name=f"voucher_{re.sub(r'[^a-zA-Z0-9_-]', '_', bnr or 'manual')}.html",
            mime="text/html",
            key="voucher_download_html",
            use_container_width=True,
        )
