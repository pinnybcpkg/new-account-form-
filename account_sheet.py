"""One-page "New account information" sheet that goes first in every signing packet.

It carries the customer's account details (addresses, delivery hours, lift gate,
contacts) so the salesperson gets them with the signed copy, even when no tax
form is needed. Returns (pdf_bytes, hellosign_fields).
"""
import io
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import stringWidth

W, H = letter
ORANGE = (0.89, 0.42, 0.13)
INK = (0.12, 0.16, 0.2)
GREY = (0.42, 0.45, 0.48)
LINE = (0.85, 0.83, 0.8)
FONT, BOLD = "Helvetica", "Helvetica-Bold"


def _fit(text, font, size, width):
    text = str(text or "")
    while text and stringWidth(text, font, size) > width:
        text = text[:-1]
    return text


def _wrap(text, font, size, width):
    lines, line = [], ""
    for word in str(text or "").split():
        trial = (line + " " + word).strip()
        if stringWidth(trial, font, size) <= width:
            line = trial
        else:
            if line:
                lines.append(line)
            line = _fit(word, font, size, width)
    if line:
        lines.append(line)
    return lines or [""]


def _addr(street, city, state, zipc):
    tail = " ".join(x for x in [state, zipc] if x)
    return ", ".join(x for x in [street, city, tail] if x)


def build(d, forms_attached, pending_states, tax_lines, today, signed=True):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    m = 54
    y = H - m

    c.setFillColorRGB(*ORANGE); c.rect(m, y - 6, 36, 6, stroke=0, fill=1)
    c.setFillColorRGB(*INK); c.setFont(BOLD, 18); c.drawString(m, y - 30, "New Location Information" if d.get("flow") == "location" else "New Account Information")
    c.setFont(FONT, 10); c.setFillColorRGB(*GREY)
    c.drawString(m, y - 46, "B&C Industries · 738 Schuyler Ave, Lyndhurst, NJ 07071")
    c.drawRightString(W - m, y - 46, f"Submitted {today}")
    y -= 70

    def section(title):
        nonlocal y
        y -= 8
        c.setFillColorRGB(*ORANGE); c.setFont(BOLD, 10); c.drawString(m, y, title.upper())
        y -= 6
        c.setStrokeColorRGB(*LINE); c.setLineWidth(0.8); c.line(m, y, W - m, y)
        y -= 16

    def row(label, value):
        nonlocal y
        c.setFillColorRGB(*GREY); c.setFont(FONT, 9); c.drawString(m, y, label)
        c.setFillColorRGB(*INK); c.setFont(FONT, 11)
        lines = _wrap(value or "-", FONT, 11, W - 2 * m - 170)
        for i, ln in enumerate(lines[:3]):
            c.drawString(m + 170, y - i * 14, ln)
        y -= 14 * min(len(lines), 3) + 6

    section("Company")
    row("Company name", d.get("company"))
    if d.get("flow") == "location":
        row("Existing account", ("Account " + d["account_number"] + ", " if d.get("account_number") else "") + "adding a new location")
    else:
        row("Billing address", _addr(d.get("billing_street"), d.get("billing_city"), d.get("billing_state"), d.get("billing_zip")))
    row("Phone", d.get("phone"))
    row("Email", d.get("signer_email") or "None given")
    if d.get("fax"):
        row("Fax", d.get("fax"))
    if d.get("cc_emails"):
        row("Also send invoices to", d.get("cc_emails"))
    if d.get("pay_method"):
        row("Payment", d.get("pay_method"))

    section("Shipping and delivery")
    row("New location address" if d.get("flow") == "location" else "Ship-to address", _addr(d.get("street"), d.get("city"), d.get("state"), d.get("zip")))
    row("Delivery hours, Mon to Thu", d.get("delivery_mon_thu"))
    row("Delivery hours, Friday", d.get("delivery_fri"))
    row("Lift gate needed", d.get("lift_gate"))
    if d.get("pickup"):
        row("Picks up at warehouse", d.get("pickup"))

    section("Sales tax")
    if d.get("taxable"):
        row("Tax status", "Taxable account. Charge sales tax. No exemption form.")
    else:
        if d.get("business_type"):
            row("Type of business", d.get("business_type"))
        row("Forms in this packet", ", ".join(forms_attached) or "None")
        if pending_states:
            row("Forms to follow", "Salesperson to send the form for: " + ", ".join(pending_states))
        for ln in (tax_lines or [])[:5]:
            row("Note", str(ln)[:200])

    if not signed:  # no tax form to sign, so the customer isn't asked to sign the details either
        y = max(y - 20, 150)
        c.setFillColorRGB(*GREY); c.setFont(FONT, 9)
        c.drawString(m, y, "Submitted online. No tax form was needed, so no signature was asked for.")
        c.save()
        return buf.getvalue(), []

    # signature block: the customer confirms these details
    y = max(y - 20, 150)
    c.setFillColorRGB(*INK); c.setFont(FONT, 10)
    c.drawString(m, y, "I confirm the account details above are correct.")
    y -= 44
    sig_x, sig_w, date_x, date_w = m, 300, m + 330, W - 2 * m - 330
    c.setStrokeColorRGB(*INK); c.setLineWidth(0.8)
    c.line(sig_x, y, sig_x + sig_w, y); c.line(date_x, y, date_x + date_w, y)
    c.setFont(FONT, 8); c.setFillColorRGB(*GREY)
    c.drawString(sig_x, y - 11, "Signature"); c.drawString(date_x, y - 11, "Date")
    c.setFont(FONT, 10); c.setFillColorRGB(*INK)
    who = ", ".join(x for x in [d.get("signer_name"), d.get("signer_title")] if x)
    c.drawString(sig_x, y - 26, _fit(who, FONT, 10, sig_w))
    c.setFont(FONT, 8); c.setFillColorRGB(*GREY); c.drawString(sig_x, y - 37, "Name and title")
    c.save()

    fields = [
        {"api_id": "acct_sig", "name": "", "type": "signature", "x": sig_x, "y": round(H - y - 28),
         "width": sig_w, "height": 26, "required": True, "signer": 0, "page": 1},
        {"api_id": "acct_date", "name": "", "type": "date_signed", "x": date_x, "y": round(H - y - 20),
         "width": round(date_w), "height": 18, "required": True, "signer": 0, "page": 1},
    ]
    return buf.getvalue(), fields
