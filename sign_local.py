"""Our own signing: stamp the customer's drawn signature and the date onto the filled forms,
add a signature record page, and email the signed packet from B&C's Microsoft 365.

No e-sign service is involved. The page sends the signature as a PNG; the server places it in
the same signature and date boxes that fill.py and account_sheet.py already mark.

Email settings come from environment variables set in Render (never from the page):
  M365_TENANT_ID, M365_CLIENT_ID, M365_CLIENT_SECRET  an Entra app with Graph Mail.Send (application)
  MAIL_FROM                                           the B&C mailbox the email is sent from
  SP_DRIVE_ID   the SharePoint document library that keeps signed copies (same app, Graph Sites.Selected
                or Files.ReadWrite.All application permission)
  SP_FOLDER     folder in that library, default "New account forms"
"""
import base64, datetime, hashlib, io, json, os, urllib.parse, urllib.request, urllib.error
from zoneinfo import ZoneInfo
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import stringWidth

FONT, BOLD = "Helvetica", "Helvetica-Bold"
ET = ZoneInfo("America/New_York")
MAIL = {k: os.environ.get(k, "").strip() for k in ("M365_TENANT_ID", "M365_CLIENT_ID", "M365_CLIENT_SECRET", "MAIL_FROM")}
CONSENT = ("I agree to sign these documents electronically. My drawn signature placed on them "
           "has the same effect as my handwritten signature.")


SP_DRIVE_ID = os.environ.get("SP_DRIVE_ID", "").strip()
SP_FOLDER = os.environ.get("SP_FOLDER", "New account forms").strip().strip("/")


def email_ready():
    return all(MAIL.values())


def storage_ready():
    return bool(SP_DRIVE_ID and MAIL["M365_TENANT_ID"] and MAIL["M365_CLIENT_ID"] and MAIL["M365_CLIENT_SECRET"])


def decode_png(data_url):
    """The page sends 'data:image/png;base64,...'. Returns PNG bytes, or None if it isn't one."""
    if not isinstance(data_url, str) or not data_url.startswith("data:image/png;base64,"):
        return None
    raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    return raw if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) < 1_500_000 else None


def stamp(pdf_bytes, fields, sig_png, date_text):
    """Draw the signature image and the date into each box. Boxes use top-left y in points, as fill.py gives them."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()
    img = ImageReader(io.BytesIO(sig_png))
    iw, ih = img.getSize()
    for pno, page in enumerate(reader.pages, start=1):
        W, H = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO(); c = canvas.Canvas(buf, pagesize=(W, H))
        for f in (f for f in fields if f.get("page") == pno):
            x, w, h = float(f["x"]), float(f["width"]), float(f["height"])
            bottom = H - float(f["y"]) - h
            if f.get("type") == "signature":
                bh = max(h, 24.0)  # small boxes: let the signature rise a little above the line
                scale = min(w / iw, bh / ih)
                dw, dh = iw * scale, ih * scale
                c.drawImage(img, x + 2, bottom + 1, width=dw, height=dh, mask="auto")
            else:
                size = min(10.0, max(7.0, h - 4))
                c.setFont(FONT, size)
                c.drawString(x + 2, bottom + (h - size) / 2 + 1, date_text)
        c.showPage(); c.save(); buf.seek(0)
        page = writer.add_page(page)
        page.merge_page(PdfReader(buf).pages[0])
    out = io.BytesIO(); writer.write(out)
    return out.getvalue()


def _wrap(text, font, size, width):
    words, lines, cur = str(text).split(), [], ""
    for wd in words:
        t = (cur + " " + wd).strip()
        if stringWidth(t, font, size) <= width or not cur:
            cur = t
        else:
            lines.append(cur); cur = wd
    return lines + ([cur] if cur else [])


def record_page(info, sig_png):
    """One page that records who signed, when, from where, and the fingerprint of the signed forms."""
    buf = io.BytesIO(); W, H = letter
    c = canvas.Canvas(buf, pagesize=letter)
    m, y = 54, H - 64
    c.setFont(BOLD, 16); c.drawString(m, y, "Signature record"); y -= 18
    c.setFont(FONT, 9); c.setFillColorRGB(0.42, 0.45, 0.47)
    c.drawString(m, y, "B&C Industries new-account forms, signed on bc-new-account-forms.onrender.com"); y -= 28
    c.setFillColorRGB(0, 0, 0)
    for label, value in info["rows"]:
        c.setFont(FONT, 9); c.setFillColorRGB(0.42, 0.45, 0.47); c.drawString(m, y, label)
        c.setFillColorRGB(0, 0, 0); c.setFont(FONT, 10)
        for i, ln in enumerate(_wrap(value or "-", FONT, 10, W - 2 * m - 150) or ["-"]):
            c.drawString(m + 150, y - 13 * i, ln)
        y -= 13 * max(1, len(_wrap(value or "-", FONT, 10, W - 2 * m - 150))) + 8
    y -= 6
    c.setFont(FONT, 9); c.setFillColorRGB(0.42, 0.45, 0.47); c.drawString(m, y, "Signature"); c.setFillColorRGB(0, 0, 0)
    img = ImageReader(io.BytesIO(sig_png)); iw, ih = img.getSize()
    s = min(220 / iw, 60 / ih)
    c.drawImage(img, m + 150, y - 50, width=iw * s, height=ih * s, mask="auto")
    c.setFont(FONT, 7.5); c.setFillColorRGB(0.42, 0.45, 0.47)
    c.drawString(m, 40, "The fingerprint (SHA-256) above is of the signed forms before this page was added. "
                        "Any change to those pages changes the fingerprint.")
    c.showPage(); c.save()
    return buf.getvalue()


def packet(docs, record):
    w = PdfWriter()
    for pdf in docs + [record]:
        for p in PdfReader(io.BytesIO(pdf)).pages:
            w.add_page(p)
    out = io.BytesIO(); w.write(out)
    return out.getvalue()


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def now_texts():
    t = datetime.datetime.now(ET)
    return t.strftime("%m/%d/%Y"), t.strftime("%B %d, %Y at %I:%M:%S %p ET"), datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _post(url, data, headers):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Microsoft 365 {e.code}: {e.read().decode(errors='replace')[:400]}")


def _token():
    return _post(f"https://login.microsoftonline.com/{MAIL['M365_TENANT_ID']}/oauth2/v2.0/token",
                urllib.parse.urlencode({"client_id": MAIL["M365_CLIENT_ID"], "client_secret": MAIL["M365_CLIENT_SECRET"],
                                        "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"}).encode(),
                {"Content-Type": "application/x-www-form-urlencoded"})["access_token"]


def send_mail(to, cc, subject, text, filename, pdf):
    """Send through Microsoft Graph as MAIL_FROM. Attachments up to about 3 MB go inline."""
    tok = _token()
    if len(pdf) > 3_000_000:
        raise RuntimeError("signed packet is over 3 MB")
    msg = {"message": {
        "subject": subject, "body": {"contentType": "Text", "content": text},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
        "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": filename,
                         "contentType": "application/pdf", "contentBytes": base64.b64encode(pdf).decode()}]},
        "saveToSentItems": True}
    _post(f"https://graph.microsoft.com/v1.0/users/{urllib.parse.quote(MAIL['MAIL_FROM'])}/sendMail",
          json.dumps(msg).encode(), {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})


def save_copy(filename, pdf, test=False):
    """Upload the signed packet to SharePoint: <SP_FOLDER>/<year>/<file>, or <SP_FOLDER>/Test/<file> in test mode."""
    sub = "Test" if test else filename[:4]
    path = "/".join(urllib.parse.quote(x) for x in [SP_FOLDER, sub, filename])
    url = f"https://graph.microsoft.com/v1.0/drives/{urllib.parse.quote(SP_DRIVE_ID)}/root:/{path}:/content?@microsoft.graph.conflictBehavior=rename"
    req = urllib.request.Request(url, data=pdf, method="PUT",
                                 headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/pdf"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}").get("webUrl", "")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"SharePoint {e.code}: {e.read().decode(errors='replace')[:400]}")
