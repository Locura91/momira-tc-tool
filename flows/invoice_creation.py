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
        "enjoy": "Mit freundlichen Grüßen,",
        "your_team": "Dein Momira Travel Team",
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
        "enjoy": "Enjoy your holiday,",
        "your_team": "Your Momira Travel Team",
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
            self.set_y(-43)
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
            self.cell(30, 3.5, f"{_t('account_holder', lang)}:")
            self.cell(0, 3.5, COMPANY["name"])
            self.ln(3.5)
            self.cell(30, 3.5, "IBAN:")
            self.cell(0, 3.5, COMPANY["iban"])
            self.ln(3.5)
            self.cell(30, 3.5, "BIC:")
            self.cell(0, 3.5, COMPANY["bic"])
            # Page number
            self.set_y(-8)
            self.set_font("Helvetica", "", 7)
            self.cell(0, 4, f"Page {self.page_no()}/{{nb}}", align="C")

    pdf = InvoicePDF()
    pdf.alias_nb_pages()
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
    pdf.ln(7)
    # underline — below the text with spacing
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(6)

    # --- Line items table ---
    pdf.set_font("Helvetica", "B", 9)
    col_pos = 12
    col_service = 110
    col_total = 40
    # Header row
    pdf.cell(col_pos, 6, _t("pos", lang), border=0)
    pdf.cell(col_service + col_total, 6, _t("service", lang), border=0)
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

        # Separator line between positions (not before the first)
        if i > 1:
            pdf.set_draw_color(220, 220, 220)
            pdf.line(15 + col_pos, pdf.get_y(), 195, pdf.get_y())
            pdf.ln(4)

        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(col_pos, 5.5, str(i), border=0)
        pdf.cell(col_service + col_total, 5.5, desc, border=0)
        pdf.set_font("Helvetica", "", 9)
        pdf.ln(5.5)
        if sub:
            pdf.set_font("Helvetica", "", 8)
            pdf.set_x(15 + col_pos)
            pdf.cell(col_service, 4.5, sub, border=0)
            pdf.ln(5)
            pdf.set_font("Helvetica", "", 9)
        # Package Tour itinerary — multi-line block
        itinerary = item.get("itinerary", "").strip()
        if itinerary:
            pdf.set_font("Helvetica", "", 8)
            pdf.ln(2)
            for line in itinerary.split("\n"):
                line = line.rstrip()
                x_indent = 15 + col_pos
                if not line:
                    pdf.ln(2)
                    continue
                # Day headers (lines with | or all-caps date) get bold
                if "|" in line or (line == line.upper() and len(line) > 5):
                    pdf.set_font("Helvetica", "B", 8)
                    pdf.set_x(x_indent)
                    pdf.multi_cell(col_service + col_total - 2, 4.5, line, border=0)
                    pdf.set_font("Helvetica", "", 8)
                else:
                    pdf.set_x(x_indent)
                    pdf.multi_cell(col_service + col_total - 2, 4, line, border=0)
            pdf.ln(3)
            pdf.set_font("Helvetica", "", 9)
        pdf.ln(4)
    pdf.ln(4)

    # --- Total ---
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(6)
    pdf.set_font("Helvetica", "B", 12)
    total_label = f"{_t('invoice_total', lang)}:"
    total_str = _fmt_eur(grand_total, lang)
    pdf.cell(col_pos + col_service, 8, total_label, border=0)
    pdf.cell(col_total, 8, total_str, border=0, align="R")
    pdf.ln(10)
    pdf.set_draw_color(0, 0, 0)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(10)

    # --- Remarks ---
    if remarks.strip():
        pdf.set_font("Helvetica", "I", 9)
        pdf.multi_cell(0, 5, f"{_t('remarks', lang)}: {remarks.strip()}")
        pdf.ln(5)

    # --- Closing ---
    pdf.set_font("Helvetica", "", 10)
    pdf.ln(3)
    pdf.cell(0, 5, _t("enjoy", lang))
    pdf.ln(7)
    pdf.cell(0, 5, _t("your_team", lang))

    return bytes(pdf.output())


# ---------------------------------------------------------------------------
# Streamlit UI — all labels in English (tool language), PDF content in chosen lang
# ---------------------------------------------------------------------------
def render_invoice_creation_flow(client=None):
    """Main entry point called from app.py."""
    st.header("🧾 Invoice Creation")

    # --- Step 1: TC booking or manual? ---
    st.subheader("Step 1 — Do you have a TC booking number?")
    col_bnr, col_load = st.columns([3, 1])
    with col_bnr:
        bnr = st.text_input("TC Booking number", key="inv_bnr",
                             placeholder="BNR-123456 (leave empty for manual invoice)")
    with col_load:
        st.write("")  # spacer for alignment
        load_clicked = st.button("🔍 Load booking", key="inv_load_bnr")

    if load_clicked and bnr.strip():
        _load_tc_booking(bnr.strip(), client)

    has_tc_data = st.session_state.get("inv_tc_loaded", False)
    is_manual = not bnr.strip() and not has_tc_data

    if is_manual:
        st.info("No booking number entered — manual invoice mode.")

    st.divider()

    # --- PDF language (content language, not UI) ---
    lang = st.radio("Invoice language (PDF content)", ["English", "Deutsch"],
                    horizontal=True, key="inv_lang")
    lang_code = "en" if lang == "English" else "de"

    st.divider()

    # --- Recipient ---
    st.subheader("Step 2 — Invoice recipient")
    col1, col2 = st.columns(2)
    with col1:
        rec_name = st.text_input("Name", key="inv_rec_name",
                                 placeholder="Familie Max Mustermann")
        rec_street = st.text_input("Street", key="inv_rec_street",
                                   placeholder="Musterstr. 1")
    with col2:
        rec_zip_city = st.text_input("ZIP / City", key="inv_rec_zip",
                                     placeholder="12345 Musterstadt")
        rec_country = st.text_input("Country", key="inv_rec_country",
                                    placeholder="Deutschland")

    st.divider()

    # --- Invoice meta ---
    st.subheader("Step 3 — Invoice details")
    col1, col2, col3 = st.columns(3)
    with col1:
        inv_number = st.text_input("Invoice number", key="inv_number",
                                   placeholder=f"{date.today().strftime('%Y-%m-%d')}/001")
    with col2:
        inv_date = st.date_input("Invoice date", value=date.today(), key="inv_date")
    with col3:
        cust_number = st.text_input("Customer number", key="inv_cust_num",
                                    placeholder="optional")

    svc_title = st.text_input("Service description (title on invoice)", key="inv_svc_title",
                              placeholder="Package tour to Thailand")

    st.divider()

    # --- Line items ---
    if "inv_items" not in st.session_state:
        st.session_state.inv_items = [_empty_item()]

    st.subheader("Step 4 — Line items")
    if has_tc_data:
        st.caption("Loaded from TC booking — you can still edit all fields below.")
    _render_manual_items()

    st.divider()

    # --- Remarks ---
    remarks = st.text_area("Remarks (optional)", key="inv_remarks",
                           placeholder="Special luggage included on all flights & transfers")

    # --- Preview total ---
    items = st.session_state.inv_items
    grand_total = sum(float(it.get("total", 0)) for it in items if it.get("description"))
    st.metric("Invoice total", _fmt_eur(grand_total, lang_code))

    # --- Generate button ---
    st.divider()
    can_generate = (rec_name.strip() and inv_number.strip() and svc_title.strip()
                    and any(it.get("description") for it in items))

    if st.button("👁️ Preview PDF", type="primary", disabled=not can_generate):
        recipient_lines = [l for l in [rec_name, rec_street, rec_zip_city, rec_country] if l.strip()]
        valid_items = [it for it in items if it.get("description")]

        with st.spinner("Generating PDF..."):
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

        st.session_state.inv_pdf_bytes = pdf_bytes
        st.session_state.inv_pdf_lang = lang_code
        st.session_state.inv_pdf_number = inv_number.strip()
        st.rerun()

    # --- PDF preview + download ---
    if "inv_pdf_bytes" in st.session_state:
        pdf_bytes = st.session_state.inv_pdf_bytes
        lang_pdf = st.session_state.get("inv_pdf_lang", "en")
        inv_num = st.session_state.get("inv_pdf_number", "invoice")
        safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', inv_num)
        filename = f"Invoice_{safe_name}.pdf" if lang_pdf == "en" else f"Rechnung_{safe_name}.pdf"

        import base64
        b64 = base64.b64encode(pdf_bytes).decode()
        pdf_display = (
            f'<iframe src="data:application/pdf;base64,{b64}" '
            f'width="100%" height="800" type="application/pdf"></iframe>'
        )
        st.markdown("### PDF Preview")
        st.markdown(pdf_display, unsafe_allow_html=True)

        st.download_button(
            label=f"⬇️ Download {filename}",
            data=pdf_bytes,
            file_name=filename,
            mime="application/pdf",
        )

        # --- Send to Midoco ---
        st.divider()
        st.subheader("📤 Send to Midoco")
        st.caption("Transfer this invoice to Midoco mid-office for accounting.")

        if st.button("📤 Send to Midoco", type="secondary", key="inv_send_midoco"):
            from midoco_bridge import build_invoice_payload, send_to_midoco
            items = st.session_state.inv_items
            payload = build_invoice_payload(
                booking_ref=st.session_state.get("inv_bnr", "").strip(),
                invoice_number=st.session_state.get("inv_number", "").strip(),
                invoice_date=str(st.session_state.get("inv_date", date.today())),
                recipient_name=st.session_state.get("inv_rec_name", "").strip(),
                recipient_street=st.session_state.get("inv_rec_street", "").strip(),
                recipient_zip_city=st.session_state.get("inv_rec_zip", "").strip(),
                recipient_country=st.session_state.get("inv_rec_country", "").strip(),
                service_title=st.session_state.get("inv_svc_title", "").strip(),
                items=[it for it in items if it.get("description")],
                remarks=st.session_state.get("inv_remarks", "").strip(),
                grand_total=sum(float(it.get("total", 0)) for it in items if it.get("description")),
            )
            with st.spinner("Sending to Midoco..."):
                result = send_to_midoco(payload)
            if result["success"]:
                st.success(f"✅ Sent to Midoco! Order: **{result.get('order_no', 'n/a')}**")
            else:
                st.error(f"❌ Failed: {result.get('error', 'Unknown error')}")


SERVICE_TYPES = [
    "Transport (Flight)",
    "Hotel",
    "Transfer",
    "Excursion / Ticket",
    "Closed Tour",
    "Package Tour",
    "Additional Service",
]

_SERVICE_TYPE_ICONS = {
    "Transport (Flight)": "✈️",
    "Hotel": "🏨",
    "Transfer": "🚐",
    "Excursion / Ticket": "🎟️",
    "Closed Tour": "🗺️",
    "Package Tour": "📋",
    "Additional Service": "📦",
}


def _empty_item() -> dict:
    return {
        "service_type": SERVICE_TYPES[0],
        "description": "",
        "subtitle": "",
        "total": 0.0,
        # type-specific fields
        "airline": "",
        "flight_number": "",
        "departure": "",
        "arrival": "",
        "transport_date": None,
        "hotel_name": "",
        "hotel_room": "",
        "check_in": None,
        "check_out": None,
        "meal_type": "Room only",
        "transfer_company": "",
        "transfer_date": None,
        "transfer_route": "",
        "tour_name": "",
        "tour_date_from": None,
        "tour_date_to": None,
        "extra_details": "",
        "itinerary": "",
    }


def _render_manual_items():
    """Render editable line items with service type selector and type-specific fields."""
    items = st.session_state.inv_items
    to_remove = None

    for i, item in enumerate(items):
        icon = _SERVICE_TYPE_ICONS.get(item.get("service_type", ""), "📋")
        with st.expander(f"{icon}  Position {i+1} — {item.get('service_type', 'Select type')}", expanded=True):
            # Row 1: service type + total + delete
            c_type, c_total, c_del = st.columns([4, 2, 1])
            with c_type:
                cur_type = item.get("service_type", SERVICE_TYPES[0])
                idx = SERVICE_TYPES.index(cur_type) if cur_type in SERVICE_TYPES else 0
                stype = st.selectbox(
                    "Service type", SERVICE_TYPES, index=idx,
                    key=f"inv_stype_{i}")
                items[i]["service_type"] = stype
            with c_total:
                total = st.number_input(
                    "Total (EUR)", value=float(item.get("total", 0)),
                    min_value=0.0, step=0.01, format="%.2f",
                    key=f"inv_item_total_{i}")
                items[i]["total"] = total
            with c_del:
                st.write("")
                if len(items) > 1 and st.button("🗑️ Remove", key=f"inv_item_del_{i}"):
                    to_remove = i

            # Type-specific fields
            if stype == "Transport (Flight)":
                c1, c2 = st.columns(2)
                with c1:
                    items[i]["airline"] = st.text_input(
                        "Airline", value=item.get("airline", ""),
                        key=f"inv_airline_{i}", placeholder="e.g. Turkish Airlines")
                    items[i]["departure"] = st.text_input(
                        "From (airport/city)", value=item.get("departure", ""),
                        key=f"inv_dep_{i}", placeholder="e.g. Stuttgart (STR)")
                with c2:
                    items[i]["flight_number"] = st.text_input(
                        "Flight number (optional)", value=item.get("flight_number", ""),
                        key=f"inv_flightno_{i}", placeholder="e.g. TK 1734")
                    items[i]["arrival"] = st.text_input(
                        "To (airport/city)", value=item.get("arrival", ""),
                        key=f"inv_arr_{i}", placeholder="e.g. Bangkok (BKK)")
                items[i]["transport_date"] = st.date_input(
                    "Flight date", value=item.get("transport_date"),
                    key=f"inv_tdate_{i}", format="DD.MM.YYYY")

            elif stype == "Hotel":
                c1, c2 = st.columns(2)
                with c1:
                    items[i]["hotel_name"] = st.text_input(
                        "Hotel name", value=item.get("hotel_name", ""),
                        key=f"inv_hotel_{i}", placeholder="e.g. Safir Hotel Cairo")
                with c2:
                    items[i]["hotel_room"] = st.text_input(
                        "Room type", value=item.get("hotel_room", ""),
                        key=f"inv_room_{i}", placeholder="e.g. 03 Standard Double Rooms")
                _MEAL_OPTIONS = ["Room only", "Breakfast", "Half board", "Full board", "All-inclusive"]
                cur_meal = item.get("meal_type", "Room only")
                meal_idx = _MEAL_OPTIONS.index(cur_meal) if cur_meal in _MEAL_OPTIONS else 0
                c1, c2, c3 = st.columns(3)
                with c1:
                    items[i]["check_in"] = st.date_input(
                        "Check-in", value=item.get("check_in"),
                        key=f"inv_cin_{i}", format="DD.MM.YYYY")
                with c2:
                    items[i]["check_out"] = st.date_input(
                        "Check-out", value=item.get("check_out"),
                        key=f"inv_cout_{i}", format="DD.MM.YYYY")
                with c3:
                    items[i]["meal_type"] = st.selectbox(
                        "Meal plan", _MEAL_OPTIONS, index=meal_idx,
                        key=f"inv_meal_{i}")

            elif stype == "Transfer":
                c1, c2 = st.columns(2)
                with c1:
                    items[i]["transfer_company"] = st.text_input(
                        "Transfer company", value=item.get("transfer_company", ""),
                        key=f"inv_tcomp_{i}", placeholder="e.g. Bangkok Transfers Co.")
                    items[i]["transfer_route"] = st.text_input(
                        "Route", value=item.get("transfer_route", ""),
                        key=f"inv_troute_{i}", placeholder="e.g. Airport → Hotel")
                with c2:
                    items[i]["transfer_date"] = st.date_input(
                        "Transfer date", value=item.get("transfer_date"),
                        key=f"inv_trdate_{i}", format="DD.MM.YYYY")

            elif stype == "Excursion / Ticket":
                items[i]["description"] = st.text_input(
                    "Excursion / Ticket name", value=item.get("description", ""),
                    key=f"inv_item_desc_{i}", placeholder="e.g. Elephant Hills 2D/1N")
                items[i]["transport_date"] = st.date_input(
                    "Date", value=item.get("transport_date"),
                    key=f"inv_exdate_{i}", format="DD.MM.YYYY")
                items[i]["extra_details"] = st.text_input(
                    "Details (optional)", value=item.get("extra_details", ""),
                    key=f"inv_exdetails_{i}", placeholder="e.g. Including lunch & kayaking")

            elif stype == "Closed Tour":
                items[i]["tour_name"] = st.text_input(
                    "Tour name", value=item.get("tour_name", ""),
                    key=f"inv_tour_{i}", placeholder="e.g. Golden Triangle 5D/4N")
                c1, c2 = st.columns(2)
                with c1:
                    items[i]["tour_date_from"] = st.date_input(
                        "From", value=item.get("tour_date_from"),
                        key=f"inv_tfrom_{i}", format="DD.MM.YYYY")
                with c2:
                    items[i]["tour_date_to"] = st.date_input(
                        "To", value=item.get("tour_date_to"),
                        key=f"inv_tto_{i}", format="DD.MM.YYYY")
                items[i]["extra_details"] = st.text_input(
                    "Details (optional)", value=item.get("extra_details", ""),
                    key=f"inv_tourdetails_{i}", placeholder="e.g. English guide, standard hotels")

            elif stype == "Package Tour":
                items[i]["description"] = st.text_input(
                    "Package name", value=item.get("description", ""),
                    key=f"inv_item_desc_{i}", placeholder="e.g. Egypt Classic 7D/6N")
                c1, c2 = st.columns(2)
                with c1:
                    items[i]["tour_date_from"] = st.date_input(
                        "From", value=item.get("tour_date_from"),
                        key=f"inv_pkgfrom_{i}", format="DD.MM.YYYY")
                with c2:
                    items[i]["tour_date_to"] = st.date_input(
                        "To", value=item.get("tour_date_to"),
                        key=f"inv_pkgto_{i}", format="DD.MM.YYYY")
                items[i]["itinerary"] = st.text_area(
                    "Itinerary (paste full text — line breaks preserved)",
                    value=item.get("itinerary", ""),
                    key=f"inv_itinerary_{i}", height=300,
                    placeholder="MONDAY 28 DECEMBER 2026 | ARRIVAL\n17:55 Arrive at Cairo International Airport\n...")

            elif stype == "Additional Service":
                items[i]["description"] = st.text_input(
                    "Service name", value=item.get("description", ""),
                    key=f"inv_item_desc_{i}", placeholder="e.g. Travel insurance")
                items[i]["extra_details"] = st.text_input(
                    "Details (optional)", value=item.get("extra_details", ""),
                    key=f"inv_adddetails_{i}", placeholder="e.g. Valid for entire trip duration")

            # Auto-build description + subtitle from type-specific fields
            _build_item_text(items[i])

    if to_remove is not None:
        items.pop(to_remove)
        st.rerun()

    if st.button("➕ Add position", key="inv_add_item"):
        items.append(_empty_item())
        st.rerun()


def _build_item_text(item: dict):
    """Auto-compose description and subtitle from the type-specific fields."""
    stype = item.get("service_type", "")

    if stype == "Transport (Flight)":
        dep = item.get("departure", "")
        arr = item.get("arrival", "")
        airline = item.get("airline", "")
        fno = item.get("flight_number", "")
        d = item.get("transport_date")
        item["description"] = f"Flight: {dep} - {arr}" if dep and arr else airline or "Flight"
        parts = []
        if airline:
            parts.append(airline)
        if fno:
            parts.append(fno)
        if d:
            parts.append(_fmt_date(d) if isinstance(d, date) else str(d))
        item["subtitle"] = " · ".join(parts)

    elif stype == "Hotel":
        name = item.get("hotel_name", "")
        room = item.get("hotel_room", "")
        ci = item.get("check_in")
        co = item.get("check_out")
        meal = item.get("meal_type", "")
        desc_parts = [p for p in [name, room] if p]
        if meal and meal != "Room only":
            desc_parts.append(meal)
        item["description"] = " - ".join(desc_parts) if desc_parts else "Hotel"
        parts = []
        if ci and co:
            ci_s = _fmt_date(ci) if isinstance(ci, date) else str(ci)
            co_s = _fmt_date(co) if isinstance(co, date) else str(co)
            parts.append(f"{ci_s} - {co_s}")
        if meal and meal != "Room only":
            parts.append(f"with {meal}")
        item["subtitle"] = " · ".join(parts)

    elif stype == "Transfer":
        company = item.get("transfer_company", "")
        route = item.get("transfer_route", "")
        d = item.get("transfer_date")
        item["description"] = f"Transfer: {route}" if route else company or "Transfer"
        parts = []
        if company and route:
            parts.append(company)
        if d:
            parts.append(_fmt_date(d) if isinstance(d, date) else str(d))
        item["subtitle"] = " · ".join(parts)

    elif stype == "Excursion / Ticket":
        d = item.get("transport_date")
        details = item.get("extra_details", "")
        parts = []
        if d:
            parts.append(_fmt_date(d) if isinstance(d, date) else str(d))
        if details:
            parts.append(details)
        item["subtitle"] = " · ".join(parts)

    elif stype == "Closed Tour":
        name = item.get("tour_name", "")
        df = item.get("tour_date_from")
        dt = item.get("tour_date_to")
        details = item.get("extra_details", "")
        item["description"] = name or "Closed Tour"
        parts = []
        if df and dt:
            df_s = _fmt_date(df) if isinstance(df, date) else str(df)
            dt_s = _fmt_date(dt) if isinstance(dt, date) else str(dt)
            parts.append(f"{df_s} - {dt_s}")
        if details:
            parts.append(details)
        item["subtitle"] = " · ".join(parts)

    elif stype == "Package Tour":
        df = item.get("tour_date_from")
        dt = item.get("tour_date_to")
        parts = []
        if df and dt:
            df_s = _fmt_date(df) if isinstance(df, date) else str(df)
            dt_s = _fmt_date(dt) if isinstance(dt, date) else str(dt)
            parts.append(f"{df_s} - {dt_s}")
        item["subtitle"] = " · ".join(parts)

    elif stype == "Additional Service":
        details = item.get("extra_details", "")
        item["subtitle"] = details


def _load_tc_booking(bnr: str, client):
    """Load services from a TC booking into session state."""
    if client is None:
        st.error("No TC API connection.")
        return

    ref = bnr.upper().replace("BNR-", "").replace("BNR", "").strip()
    if not ref:
        return

    with st.spinner("Loading booking from Travel Compositor..."):
        try:
            booking = client.get_booking("momiratravel", ref)
        except Exception as e:
            st.error(f"API error: {e}")
            return

    if not booking or (isinstance(booking, dict) and "error" in booking):
        st.error(f"Booking not found: {ref}")
        return

    items = _extract_booking_services(booking)
    if items:
        st.session_state.inv_items = items
        st.session_state.inv_tc_loaded = True
        st.success(f"Loaded {len(items)} services from booking {ref}")
        st.rerun()
    else:
        st.warning("No services found in this booking.")


def _extract_booking_services(booking: dict) -> List[Dict[str, Any]]:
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
