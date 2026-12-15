"""PDF invoice for a completed booking (BRD: invoice download for each booking)."""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.core.config_defaults import get_setting

from .services import booking_visit_due


def rs(v):
    return f"Rs. {Decimal(v):,.2f}"


def invoice_number(booking):
    return f"INV-{booking.booking_no}"


def invoice_rows(b):
    """(label, qty, rate, amount) lines + totals, all from the stored price snapshot."""
    lines = []
    for i in b.items.all():
        if i.is_addon and i.addon_status != "approved":
            continue
        label = i.name + (" (extra, approved)" if i.is_addon else "")
        lines.append((label, i.quantity, i.unit_price, i.total))
    visit_due = booking_visit_due(b)
    totals = []
    if visit_due > 0:
        totals.append(("Visit charge", visit_due))
    if b.supplies_charge > 0:
        totals.append(("Supplies kit", b.supplies_charge))
    if b.discount > 0:
        totals.append((f"Discount{f' ({b.coupon_code})' if b.coupon_code else ''}", -b.discount))
    if b.convenience_fee > 0:
        totals.append(("Convenience fee (Homigo)", b.convenience_fee))
    if b.tax > 0:
        totals.append(("Taxes", b.tax))
    if b.previous_dues > 0:
        totals.append(("Earlier cancellation fee", b.previous_dues))
    return lines, totals


def render_invoice_pdf(b):
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm,
                            bottomMargin=16 * mm, title=f"Invoice {b.booking_no}")
    st = getSampleStyleSheet()
    small = st["Normal"].clone("small", fontSize=9, leading=12)
    muted = small.clone("muted", textColor=colors.HexColor("#64748b"))
    brand = colors.HexColor("#4f46e5")
    p = b.partner
    company = get_setting("company_legal_name") or "Homigo"
    company_addr = get_setting("company_address") or ""
    company_gstin = get_setting("company_gstin") or ""
    completed = timezone.localtime(b.completed_at or b.updated_at)
    addr = b.address or {}

    story = [
        Table([[Paragraph('<font size="18" color="#4f46e5"><b>Homigo</b></font>', st["Normal"]),
                Paragraph(f'<para align="right"><b>INVOICE</b><br/>{invoice_number(b)}<br/>'
                          f'Date: {completed:%d %b %Y}<br/>Booking: {b.booking_no}</para>', small)]],
              colWidths=[90 * mm, 84 * mm]),
        Spacer(1, 6 * mm),
    ]
    seller = (f"<b>Service provided by</b><br/>{p.legal_name or p.display_name}<br/>"
              f"{p.city}{', ' + p.state if p.state else ''}"
              + (f"<br/>GSTIN: {p.gstin}" if p.gstin else ""))
    buyer = (f"<b>Billed to</b><br/>{b.customer.full_name}<br/>"
             f"{addr.get('line1', '')}{', ' + addr['line2'] if addr.get('line2') else ''}<br/>"
             f"{addr.get('city', '')} {addr.get('pincode', '')}")
    story += [Table([[Paragraph(seller, small), Paragraph(buyer, small)]], colWidths=[87 * mm, 87 * mm],
                    style=[("VALIGN", (0, 0), (-1, -1), "TOP")]),
              Spacer(1, 4 * mm),
              Paragraph(f"Service: <b>{b.service.name}</b> &nbsp;·&nbsp; Done on {completed:%d %b %Y, %I:%M %p}"
                        + (f" &nbsp;·&nbsp; Professional: {', '.join(c.name for c in b.active_coworkers)}"
                           if b.active_coworkers else ""), small),
              Spacer(1, 4 * mm)]

    lines, totals = invoice_rows(b)
    data = [["Item", "Qty", "Rate", "Amount"]] + [[Paragraph(name, small), q, rs(r), rs(a)] for name, q, r, a in lines]
    if not lines:
        data.append([Paragraph("Service visit", small), "1", "-", "-"])
    for label, amt in totals:
        data.append(["", "", label, rs(amt)])
    data.append(["", "", "Total", rs(b.total)])
    total_row = len(data) - 1
    paid = b.amount_paid
    if paid > 0:
        data.append(["", "", "Paid online" if b.payment_mode == "online" else "Paid after service (cash / UPI)", rs(paid)])
    balance = b.total - paid
    if balance > 0:
        data.append(["", "", "Balance due", rs(balance)])
    n_items = 1 + max(len(lines), 1)
    t = Table(data, colWidths=[92 * mm, 14 * mm, 40 * mm, 28 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ff")),
        ("TEXTCOLOR", (0, 0), (-1, 0), brand),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, brand),
        ("LINEBELOW", (0, n_items - 1), (-1, n_items - 1), 0.4, colors.HexColor("#cbd5e1")),
        ("LINEABOVE", (2, total_row), (-1, total_row), 0.4, colors.HexColor("#cbd5e1")),
        ("FONT", (2, total_row), (-1, total_row), "Helvetica-Bold", 10),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story += [t, Spacer(1, 6 * mm)]
    warranty = b.service.warranty_days
    if warranty and b.completed_at:
        until = timezone.localtime(b.completed_at) + timedelta(days=warranty)
        story.append(Paragraph(f"Warranty: {warranty} days, till {until:%d %b %Y}. Request a free rework from "
                               f"the booking in the Homigo app.", small))
    story += [Spacer(1, 3 * mm),
              Paragraph(f"Convenience fee is charged by {company}"
                        + (f", {company_addr}" if company_addr else "")
                        + (f", GSTIN {company_gstin}" if company_gstin else "") + ".", muted),
              Paragraph("This is a computer-generated invoice and does not need a signature.", muted)]
    doc.build(story)
    return buf.getvalue()
