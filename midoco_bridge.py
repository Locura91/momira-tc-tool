"""
Bridge between tool.momira.travel and the midoco-sync service.

Sends invoice/booking data as JSON to the midoco-sync REST API
running at MIDOCO_SYNC_URL (default: http://188.245.10.216:8080).
The midoco-sync service handles the SOAP conversion and Midoco delivery.
"""
import logging
import os

import requests

logger = logging.getLogger(__name__)

MIDOCO_SYNC_URL = os.getenv("MIDOCO_SYNC_URL", "http://188.245.10.216:8080")

# Service type mapping: Invoice Tool → Midoco catalog values
_CATALOG_MAP = {
    "Transport (Flight)": "Flug",
    "Hotel": "Accommodation",
    "Transfer": "Transfer",
    "Excursion / Ticket": "Event",
    "Closed Tour": "Package",
    "Package Tour": "Package",
    "Additional Service": "Generic",
}


def build_invoice_payload(
    *,
    booking_ref: str,
    invoice_number: str,
    invoice_date: str,
    recipient_name: str,
    recipient_street: str = "",
    recipient_zip_city: str = "",
    recipient_country: str = "",
    recipient_email: str = "",
    service_title: str = "",
    items: list[dict],
    remarks: str = "",
    grand_total: float = 0.0,
) -> dict:
    """Build the JSON payload for the midoco-sync /api/invoice endpoint."""
    positions = []
    for i, item in enumerate(items, 1):
        svc_type = item.get("service_type", "Additional Service")
        positions.append({
            "position": i,
            "catalog": _CATALOG_MAP.get(svc_type, "Generic"),
            "service_type": svc_type,
            "description": item.get("description", ""),
            "subtitle": item.get("subtitle", ""),
            "date_from": item.get("date_from", ""),
            "date_to": item.get("date_to", ""),
            "total_vk": float(item.get("total", 0)),
            # EK and supplier — to be added when the UI collects them
            "total_ek": float(item.get("ek", 0)),
            "supplier": item.get("supplier", ""),
            # Hotel-specific
            "hotel_name": item.get("hotel_name", ""),
            "hotel_room": item.get("hotel_room", ""),
            "meal_type": item.get("meal_type", ""),
            # Transport-specific
            "airline": item.get("airline", ""),
            "flight_number": item.get("flight_number", ""),
            "departure": item.get("departure", ""),
            "arrival": item.get("arrival", ""),
            # Country for EU/NONEU determination
            "country_code": item.get("country_code", ""),
        })

    return {
        "source": "tool.momira.travel",
        "booking_ref": booking_ref,
        "invoice_number": invoice_number,
        "invoice_date": invoice_date,
        "customer": {
            "name": recipient_name,
            "street": recipient_street,
            "zip_city": recipient_zip_city,
            "country": recipient_country,
            "email": recipient_email,
        },
        "service_title": service_title,
        "positions": positions,
        "remarks": remarks,
        "grand_total_vk": grand_total,
    }


def send_to_midoco(payload: dict, timeout: int = 30) -> dict:
    """
    POST the invoice payload to the midoco-sync service.

    Returns dict with:
      - success: bool
      - order_no: str (Midoco order number, on success)
      - error: str (on failure)
    """
    url = f"{MIDOCO_SYNC_URL}/api/invoice"
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return {
                "success": True,
                "order_no": data.get("order_no", ""),
                "message": data.get("message", "Sent successfully"),
            }
        else:
            error_text = resp.text[:500]
            logger.error("Midoco-sync returned %s: %s", resp.status_code, error_text)
            return {
                "success": False,
                "error": f"HTTP {resp.status_code}: {error_text}",
            }
    except requests.ConnectionError:
        msg = f"Cannot reach midoco-sync at {MIDOCO_SYNC_URL}"
        logger.error(msg)
        return {"success": False, "error": msg}
    except requests.Timeout:
        msg = f"Timeout connecting to midoco-sync at {MIDOCO_SYNC_URL}"
        logger.error(msg)
        return {"success": False, "error": msg}
    except Exception as e:
        logger.exception("Unexpected error sending to midoco-sync")
        return {"success": False, "error": str(e)}
