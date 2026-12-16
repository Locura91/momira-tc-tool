"""
flows/invoice_creation.py — Invoice (Rechnung) creation for Momira Travel.

Two modes:
1. Manual: user enters line items (service description + total price)
2. TC Booking: user enters a BNR, services are loaded from TC API

Generates a downloadable PDF matching the Momira invoice style.
"""
import io
import os
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import streamlit as st

MODULE_BUILD = "2026-12-16-invoice-v1"

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static")
_LOGO_PATH = os.path.join(_STATIC_DIR, "momira-logo-new.png")

# --- Momira company constants (never change without legal review) -----------
COMPANY = {
    "name": "Momira Travel GmbH",
    "street": "Edisonstr. 23",
    "zip_city": "74076 Heilbronn",
    "country_de": "Deutschland",
    "country_en": "Germany",
    "register": "HRB806164",
    "court_de": "Amtsgericht Heilbronn",
    "court_en": "District Court Heilbronn",
    "ceo": "Marcel Appolt",
    "tax_number": "65204/26053",
    "iban": "DE56 6205 0000 0000 7324 40",
    "bic": "HEISDE66XXX / Kreissparkasse Heilbronn",
}

# --- Translations -----------------------------------------------------------
_T = {
    "de": {
        "invoice": "Rechnung",
        "recipient": "Rechnungsempfänger",
        "invoice_number": "Rechnungsnummer",
        "invoice_date": "Rechnungsdatum",
        "customer_number": "Kundennummer",
        "service_description": "Leistungsbeschreibung",
        "pos": "Pos.",
        "service": "Leistung",
        "quantity": "Menge",
        "unit_price": "Einzelpreis",
        "total_price": "Gesamtpreis",
        "invoice_total": "Rechnungsbetrag",
        "thanks": "Vielen Dank für Ihr Vertrauen.",
        "regards": "Mit freundlichen Grüßen",
        "payment_terms": "Zahlungsbedingungen",
        "payment_text": "Bitte überweisen Sie den Rechnungsbetrag innerhalb von 30 Tagen ohne Abzug auf folgendes Konto:",
        "account_holder": "Kontoinhaber",
        "register_label": "Handelsregister",
        "court_label": "Registergericht",
        "ceo_label": "Geschäftsführer",
        "tax_label": "Steuernummer",
        "country": COMPANY["country_de"],
        "court": COMPANY["court_de"],
        "booking_ref": "Buchungsreferenz",
        "remarks": "Bemerkung",
    },
    "en": {
        "invoice": "Invoice",
        "recipient": "Invoice recipient",
        "invoice_number": "Invoice number",
        "invoice_date": "Invoice date",
        "customer_number": "Customer number",
        "service_description": "Service description",
        "pos": "Pos.",
        "service": "Service",
        "quantity": "Qty",
        "unit_price": "Unit price",
        "total_price": "Total",
        "invoice_total": "Invoice total",
        "thanks": "Thank you for your trust.",
        "regards": "Kind regards",
        "payment_terms": "Payment terms",
        "payment_text": "Please transfer the invoice amount within 30 days without deduction to the following account:",
        "account_holder": "Account holder",
        "register_label": "Commercial Register",
        "court_label": "Registration Court",
        "ceo_label": "Managing Director",
        "tax_label": "Tax number",
        "country": COMPANY["country_en"],
        "court": COMPANY["court_en"],
        "booking_ref": "Booking reference",
        "remarks": "Remarks",
    },
}


def _t(key: str, lang: str = "de") -> str:
    return _T.get(lang, _T["de"]).get(key, key)


def _fmt_eur(amount: float, lang: str = "de") -> str:
    if lang == "de":
        s = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{s} EUR"
    return f"EUR {amount:,.2f}"


def _fmt_date(d: date, lang: str = "de") -> str:
    if lang == "de":
        return d.strftime("%d.%m.%Y")
    return d.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# PDF generation with fpdf2
# ---------------------------------------------------------------------------
def _generate_invoice_pdf(
    lang: str,
    recipient_lines: List[str],
    invoice_number: str,
    invoice_date: date,
    customer_number: str,
    service_title: str,
    line_items: List[Dict[str, Any]],
    remarks: str = "",
    currency: str = "EUR",
) -> bytes:
    """Build a PDF matching the Momira invoice style. Returns PDF bytes."""
    from fpdf import FPDF

    class InvoicePDF(FPDF):
        def __init__(self):
            super().__init__()
            self.set_auto_page_break(auto=True, margin=45)

        def header(self):
            # Logo top right
            if os.path.exists(_LOGO_PATH):
                self.image(_LOGO_PATH, x=150, y=10, w=45)
            # Company info top left
            self.set_font("Helvetica", "", 10)
            self.set_xy(15, 12)
            self.cell(0, 4.5, COMPANY["name"])
            self.ln(4.5)
            self.set_x(15)
            self.cell(0, 4.5, COMPANY["street"])
            self.ln(4.5)
            self.set_x(15)
            self.cell(0, 4.5, COMPANY["zip_city"])
            self.ln(4.5)
            self.set_x(15)
            self.cell(0, 4.5, _t("country", lang))
            self.ln(7)
            # Register info (smaller)
            self.set_font("Helvetica", "", 7.5)
            self.set_x(15)
            self.cell(0, 3.5, f"{_t('register_label', lang)}: {COMPANY['register']}")
            self.ln(3.5)
            self.set_x(15)
            self.cell(0, 3.5, f"{_t('court_label', lang)}: {_t('court', lang)}")
            self.ln(3.5)
            self.set_x(15)
            self.cell(0, 3.5, f"{_t('ceo_label', lang)}: {COMPANY['ceo']}")
            self.ln(3.5)
            self.set_x(15)
            self.cell(0, 3.5, f"{_t('tax_label', lang)}: {COMPANY['tax_number']}")
            self.ln(10)

        def footer(self):
            self.set_y(-40)
            self.set_draw_color(0, 0, 0)
            self.line(15, self.get_y(), 195, self.get_y())
            self.ln(3)
            self.set_font("Helvetica", "B", 8)
            self.cell(0, 4, _t("payment_terms", lang))
            self.ln(4)
            self.set_font("Helvetica", "", 7.5)
            self.multi_cell(0, 3.5, _t("payment_text", lang))
            self.ln(2)
            self.set_font("Helvetica", "", 7.5)
            x = self.get_x()
            self.cell(30, 3.5, f"{_t('account_holder', lang)}:")
            self.cell(0, 3.5, COMPANY["name"])
            self.ln(3.5)
            self.cell(30, 3.5, "IBAN:")
            self.cell(0, 3.5, COMPANY["iban"])
            self.ln(3.5)
            self.cell(30, 3.5, "BIC:")
            self.cell(0, 3.5, COMPANY["bic"])

    pdf = InvoicePDF()
    pdf.add_page()

    y_start = pdf.get_y()

    # --- Recipient block ---
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5, _t("recipient", lang))
    pdf.ln(7)
    pdf.set_font("Helvetica", "", 10)
    for line in recipient_lines:
        line = line.strip()
        if line:
            pdf.cell(0, 5, line)
            pdf.ln(5)
    pdf.ln(5)

    # --- Invoice meta ---
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(0, 5, f"{_t('invoice_number', lang)}: {invoice_number}")
    pdf.ln(5)
    pdf.cell(0, 5, f"{_t('invoice_date', lang)}: {_fmt_date(invoice_date, lang)}")
    pdf.ln(5)
    if customer_number:
        pdf.cell(0, 5, f"{_t('customer_number', lang)}: {customer_number}")
        pdf.ln(5)
    pdf.ln(5)

    # --- Service title ---
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5, f"{_t('service_description', lang)}: {service_title}")
    pdf.ln(3)
    # underline
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(5)

    # --- Line items table ---
    pdf.set_font("Helvetica", "B", 9)
    col_pos = 12
    col_service = 110
    col_total = 40
    # Header row
    pdf.cell(col_pos, 6, _t("pos", lang), border=0)
    pdf.cell(col_service, 6, _t("service", lang), border=0)
    pdf.cell(col_total, 6, _t("total_price", lang), border=0, align="R")
    pdf.ln(7)
    pdf.set_draw_color(180, 180, 180)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(3)

    # Rows
    pdf.set_font("Helvetica", "", 9)
    grand_total = 0.0
    for i, item in enumerate(line_items, 1):
        desc = item.get("description", "")
        sub = item.get("subtitle", "")
        total = float(item.get("total", 0))
        grand_total += total

        pdf.cell(col_pos, 5.5, str(i), border=0)
        pdf.cell(col_service, 5.5, desc, border=0)
        pdf.cell(col_total, 5.5, _fmt_eur(total, lang), border=0, align="R")
        pdf.ln(5.5)
        if sub:
            pdf.set_font("Helvetica", "", 8)
            pdf.set_x(15 + col_pos)
            pdf.cell(col_service, 4.5, sub, border=0)
            pdf.ln(5)
            pdf.set_font("Helvetica", "", 9)
    pdf.ln(6)

    # --- Total ---
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 11)
    total_label = f"{_t('invoice_total', lang)}:"
    total_str = _fmt_eur(grand_total, lang)
    pdf.cell(col_pos + col_service, 7, total_label, border=0)
    pdf.cell(col_total, 7, total_str, border=0, align="R")
    pdf.ln(3)
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y() + 1, 195, pdf.get_y() + 1)
    pdf.ln(10)

    # --- Remarks ---
    if remarks.strip():
        pdf.set_font("Helvetica", "I", 9)
        pdf.multi_cell(0, 5, f"{_t('remarks', lang)}: {remarks.strip()}")
        pdf.ln(5)

    # --- Closing ---
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 5, _t("thanks", lang))
    pdf.ln(7)
    pdf.cell(0, 5, _t("regards", lang))
    pdf.ln(7)
    pdf.cell(0, 5, COMPANY["name"])

    return pdf.output()


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------
def render_invoice_creation_flow(client=None):
    """Main entry point called from app.py."""
    st.header("🧾 Invoice Creation")

    lang = st.radio("Language / Sprache", ["Deutsch", "English"],
                    horizontal=True, key="inv_lang")
    lang_code = "de" if lang == "Deutsch" else "en"

    st.divider()

    # --- Recipient ---
    st.subheader(_t("recipient", lang_code))
    col1, col2 = st.columns(2)
    with col1:
        rec_name = st.text_input("Name", key="inv_rec_name",
                                 placeholder="Familie Max Mustermann")
        rec_street = st.text_input(
            "Street" if lang_code == "en" else "Straße", key="inv_rec_street",
            placeholder="Musterstr. 1")
    with col2:
        rec_zip_city = st.text_input(
            "ZIP / City" if lang_code == "en" else "PLZ / Ort", key="inv_rec_zip",
            placeholder="12345 Musterstadt")
        rec_country = st.text_input(
            "Country" if lang_code == "en" else "Land", key="inv_rec_country",
            placeholder="Deutschland")

    st.divider()

    # --- Invoice meta ---
    st.subheader("Invoice details" if lang_code == "en" else "Rechnungsdetails")
    col1, col2, col3 = st.columns(3)
    with col1:
        inv_number = st.text_input(
            _t("invoice_number", lang_code), key="inv_number",
            placeholder=f"{date.today().strftime('%Y-%m-%d')}/001")
    with col2:
        inv_date = st.date_input(_t("invoice_date", lang_code),
                                 value=date.today(), key="inv_date")
    with col3:
        cust_number = st.text_input(_t("customer_number", lang_code),
                                    key="inv_cust_num", placeholder="optional")

    svc_title = st.text_input(
        _t("service_description", lang_code), key="inv_svc_title",
        placeholder="Pauschalreise nach Thailand" if lang_code == "de"
        else "Package tour to Thailand")

    st.divider()

    # --- Mode selection ---
    mode = st.radio(
        "Input mode" if lang_code == "en" else "Eingabemodus",
        ["Manual" if lang_code == "en" else "Manuell",
         "TC Booking" if lang_code == "en" else "TC Buchung"],
        horizontal=True, key="inv_mode")

    is_manual = "manu" in mode.lower()

    # --- Line items ---
    if "inv_items" not in st.session_state:
        st.session_state.inv_items = [{"description": "", "subtitle": "", "total": 0.0}]

    if is_manual:
        _render_manual_items(lang_code)
    else:
        _render_tc_items(lang_code, client)

    st.divider()

    # --- Remarks ---
    remarks = st.text_area(
        _t("remarks", lang_code), key="inv_remarks",
        placeholder="Kite-Gepäck ist auf allen Flügen & Transfers inklusive!"
        if lang_code == "de" else "Special luggage included on all flights & transfers!")

    # --- Preview total ---
    items = st.session_state.inv_items
    grand_total = sum(float(it.get("total", 0)) for it in items if it.get("description"))
    st.metric(_t("invoice_total", lang_code), _fmt_eur(grand_total, lang_code))

    # --- Generate button ---
    st.divider()
    can_generate = (rec_name.strip() and inv_number.strip() and svc_title.strip()
                    and any(it.get("description") for it in items))

    if st.button("📄 Generate PDF" if lang_code == "en" else "📄 PDF erstellen",
                 type="primary", disabled=not can_generate):
        recipient_lines = [l for l in [rec_name, rec_street, rec_zip_city, rec_country] if l.strip()]
        valid_items = [it for it in items if it.get("description")]

        with st.spinner("Generating PDF..." if lang_code == "en" else "PDF wird erstellt..."):
            pdf_bytes = _generate_invoice_pdf(
                lang=lang_code,
                recipient_lines=recipient_lines,
                invoice_number=inv_number.strip(),
                invoice_date=inv_date,
                customer_number=cust_number.strip(),
                service_title=svc_title.strip(),
                line_items=valid_items,
                remarks=remarks.strip(),
            )

        safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', inv_number.strip())
        filename = f"Rechnung_{safe_name}.pdf" if lang_code == "de" else f"Invoice_{safe_name}.pdf"

        st.success(f"✅ {'PDF created!' if lang_code == 'en' else 'PDF erstellt!'}")
        st.download_button(
            label=f"⬇️ Download {filename}",
            data=pdf_bytes,
            file_name=filename,
            mime="application/pdf",
        )


def _render_manual_items(lang_code: str):
    """Render editable line items for manual invoice."""
    st.subheader("Line items" if lang_code == "en" else "Positionen")

    items = st.session_state.inv_items
    to_remove = None

    for i, item in enumerate(items):
        cols = st.columns([5, 3, 2, 1])
        with cols[0]:
            desc = st.text_input(
                f"{_t('service', lang_code)} {i+1}", value=item.get("description", ""),
                key=f"inv_item_desc_{i}",
                placeholder="Old Pike Cottages 12.–13.10.2026")
            items[i]["description"] = desc
        with cols[1]:
            sub = st.text_input(
                "Details" if i == 0 else "Details ",
                value=item.get("subtitle", ""),
                key=f"inv_item_sub_{i}",
                placeholder="optional" if lang_code == "en" else "optional")
            items[i]["subtitle"] = sub
        with cols[2]:
            total = st.number_input(
                _t("total_price", lang_code) if i == 0 else f"{_t('total_price', lang_code)} ",
                value=float(item.get("total", 0)),
                min_value=0.0, step=0.01, format="%.2f",
                key=f"inv_item_total_{i}")
            items[i]["total"] = total
        with cols[3]:
            st.write("")  # spacer
            if len(items) > 1 and st.button("🗑️", key=f"inv_item_del_{i}"):
                to_remove = i

    if to_remove is not None:
        items.pop(to_remove)
        st.rerun()

    if st.button("➕ Add position" if lang_code == "en" else "➕ Position hinzufügen",
                 key="inv_add_item"):
        items.append({"description": "", "subtitle": "", "total": 0.0})
        st.rerun()


def _render_tc_items(lang_code: str, client):
    """Load services from a TC booking and let user edit them."""
    st.subheader("TC Booking" if lang_code == "en" else "TC Buchung")

    bnr = st.text_input(
        "Booking number (BNR)" if lang_code == "en" else "Buchungsnummer (BNR)",
        key="inv_bnr", placeholder="BNR-123456")

    if st.button("🔍 Load booking" if lang_code == "en" else "🔍 Buchung laden",
                 key="inv_load_bnr"):
        if not bnr.strip():
            st.warning("Please enter a booking number." if lang_code == "en"
                       else "Bitte Buchungsnummer eingeben.")
            return
        if client is None:
            st.error("No TC API connection." if lang_code == "en"
                     else "Keine TC API Verbindung.")
            return

        ref = bnr.strip().upper().replace("BNR-", "").replace("BNR", "")
        with st.spinner("Loading..." if lang_code == "en" else "Laden..."):
            try:
                booking = client.get_booking("momiratravel", ref)
            except Exception as e:
                st.error(f"API error: {e}")
                return

        if not booking or (isinstance(booking, dict) and "error" in booking):
            st.error(f"Booking not found: {ref}")
            return

        items = _extract_booking_services(booking, lang_code)
        if items:
            st.session_state.inv_items = items
            st.success(f"{'Loaded' if lang_code == 'en' else 'Geladen'}: {len(items)} "
                       f"{'services' if lang_code == 'en' else 'Leistungen'}")
            st.rerun()
        else:
            st.warning("No services found in booking." if lang_code == "en"
                       else "Keine Leistungen in der Buchung gefunden.")

    # Always show editable items (either loaded or empty)
    if st.session_state.inv_items and any(it.get("description") for it in st.session_state.inv_items):
        _render_manual_items(lang_code)


def _extract_booking_services(booking: dict, lang_code: str) -> List[Dict[str, Any]]:
    """Extract services from a TC BookedTripVO into invoice line items."""
    items = []
    services = booking.get("services") or []

    for svc in services:
        svc_type = (svc.get("type") or "").lower()
        name = svc.get("name") or svc.get("serviceName") or ""
        booking_ref = svc.get("bookingReference") or ""
        total = 0.0

        # Try to get total price from service
        price_info = svc.get("price") or svc.get("totalPrice") or {}
        if isinstance(price_info, dict):
            total = float(price_info.get("amount", 0))
        elif isinstance(price_info, (int, float)):
            total = float(price_info)

        # Build description based on service type
        start_date = svc.get("startDate") or svc.get("checkIn") or ""
        end_date = svc.get("endDate") or svc.get("checkOut") or ""

        if "hotel" in svc_type or "accommodation" in svc_type:
            room = svc.get("roomType") or svc.get("roomDescription") or ""
            meal = svc.get("mealPlan") or svc.get("board") or ""
            desc = name
            subtitle_parts = []
            if start_date and end_date:
                subtitle_parts.append(f"{start_date} – {end_date}")
            if room:
                subtitle_parts.append(room)
            if meal:
                subtitle_parts.append(meal)
            subtitle = " · ".join(subtitle_parts)

        elif "transfer" in svc_type:
            dep = svc.get("departureName") or svc.get("departure") or ""
            arr = svc.get("arrivalName") or svc.get("arrival") or ""
            if isinstance(dep, dict):
                dep = dep.get("name", "")
            if isinstance(arr, dict):
                arr = arr.get("name", "")
            desc = f"Transfer: {dep} → {arr}" if dep and arr else name
            subtitle = start_date

        elif "transport" in svc_type or "flight" in svc_type:
            segments = svc.get("segments") or []
            if segments:
                seg = segments[0] if isinstance(segments[0], dict) else {}
                dep_code = seg.get("departureAirport") or seg.get("departure") or ""
                arr_code = seg.get("arrivalAirport") or seg.get("arrival") or ""
                airline = seg.get("airline") or seg.get("carrierCode") or ""
                flight_no = seg.get("flightNumber") or ""
                desc = f"Flight: {dep_code} → {arr_code}" if dep_code else name
                subtitle = f"{airline} {flight_no}".strip() if airline else start_date
            else:
                desc = name
                subtitle = start_date

        elif "ticket" in svc_type or "excursion" in svc_type or "closedtour" in svc_type:
            desc = name
            subtitle = start_date

        else:
            desc = name or svc_type.capitalize()
            subtitle = start_date

        if booking_ref:
            subtitle = f"Ref: {booking_ref}" + (f" · {subtitle}" if subtitle else "")

        items.append({
            "description": desc,
            "subtitle": subtitle,
            "total": round(total, 2),
        })

    return items
