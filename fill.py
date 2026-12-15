"""Fill a state tax form with the customer's answers and flatten it.

Returns the finished PDF (no fillable boxes left) and where HelloSign should put
the signature and date boxes. Customer answers are printed onto the page, so the
customer only signs in HelloSign.
"""
import io, json, os, re
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, ArrayObject
from reportlab.pdfgen import canvas
from reportlab.pdfbase.pdfmetrics import stringWidth

HERE = os.path.dirname(os.path.abspath(__file__))
FORMS_DIR = os.environ.get("FORMS_DIR", os.path.join(HERE, "forms"))
CONFIG = json.load(open(os.path.join(HERE, "forms.json")))
FONT = "Helvetica"


def pick_form(state, use, registered):
    """Return the form key for a ship-to state, product use and in-state registration."""
    by_state = CONFIG["pick"].get(state)
    if not by_state or use not in by_state:
        return None
    return by_state[use]["in" if registered else "out"]


def _fmt(template, data):
    return re.sub(r"\{(\w+)\}", lambda m: str(data.get(m.group(1), "") or ""), template)


def _draw(c, text, rect, multiline):
    x0, y0, x1, y1 = rect
    w, h = x1 - x0 - 4, y1 - y0
    if not text:
        return
    if not multiline:
        size = 10
        while size > 6 and stringWidth(text, FONT, size) > w:
            size -= 0.5
        c.setFont(FONT, size)
        c.drawString(x0 + 2, y0 + (h - size) / 2 + 1.5, text)
        return
    size, lines = 10, []
    while True:
        lines, line = [], ""
        for word in text.split():
            trial = (line + " " + word).strip()
            if stringWidth(trial, FONT, size) <= w:
                line = trial
            else:
                lines.append(line); line = word
        lines.append(line)
        if len(lines) * size * 1.2 <= h - 4 or size <= 6:
            break
        size -= 0.5
    c.setFont(FONT, size)
    y = y1 - size - 3
    for ln in lines:
        c.drawString(x0 + 2, y, ln); y -= size * 1.2


def _tick(c, rect):
    """Draw a check mark with lines, so it shows in every viewer (no font needed)."""
    x0, y0, x1, y1 = rect
    w, h = x1 - x0, y1 - y0
    c.saveState(); c.setLineWidth(max(1.0, min(w, h) * 0.12)); c.setLineCap(1); c.setLineJoin(1)
    p = c.beginPath()
    p.moveTo(x0 + w * 0.2, y0 + h * 0.5); p.lineTo(x0 + w * 0.42, y0 + h * 0.25); p.lineTo(x0 + w * 0.82, y0 + h * 0.8)
    c.drawPath(p, stroke=1, fill=0); c.restoreState()


def _widgets(page):
    for ref in page.get("/Annots") or []:
        a = ref.get_object()
        if a.get("/Subtype") != "/Widget":
            continue
        par = a.get("/Parent")
        par = par.get_object() if par else None
        get = lambda k: a.get(k) if a.get(k) is not None else (par.get(k) if par else None)
        yield ref, a, get("/T"), get("/FT"), get("/V"), get("/Ff") or 0, a.get("/AS")


def fill(form_key, data):
    """data: customer answers (company, street, city, state, zip, tax_id, business_type,
    sells, signer_name, signer_title, home_state, bc_nj_tax_id). Returns (pdf_bytes, fields)."""
    form = CONFIG["forms"][form_key]
    layout = {_fmt(k, form): v for k, v in CONFIG["layouts"][form["fields"]].items()}
    values = {k: v for k, v in form.items() if isinstance(v, str)}  # per-form text like purpose
    values.update({k: v for k, v in data.items() if v not in (None, "")})
    reader = PdfReader(os.path.join(FORMS_DIR, form["pdf"]))
    writer = PdfWriter()
    hs_fields = []
    for pno, page in enumerate(reader.pages):
        W, H = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO(); c = canvas.Canvas(buf, pagesize=(W, H))
        keep = ArrayObject()
        for ref, a, name, ft, v, ff, ap_state in _widgets(page):
            r = [float(x) for x in a["/Rect"]]
            rect = [min(r[0], r[2]), min(r[1], r[3]), max(r[0], r[2]), max(r[1], r[3])]  # some PDFs store boxes upside down
            if ft == "/Btn":
                mk = a.get("/MK")
                if mk is not None and mk.get_object().get("/BC"):  # the square was drawn by the box itself; keep it after flattening
                    c.setLineWidth(0.6); c.rect(rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1])
                if layout.get(str(name)) == "check" or (ap_state or v) not in (None, "/Off", "") and str(ap_state or v) != "/Off":  # keep ticks already in the PDF, plus boxes the layout ticks
                    _tick(c, rect)
                continue
            rule = layout.get(str(name))
            if rule in ("sig", "date"):
                hs_fields.append({
                    "api_id": f"{rule}_{pno}_{len(hs_fields)}", "name": "", "type": "signature" if rule == "sig" else "date_signed",
                    "x": round(rect[0]), "y": round(H - rect[3]), "width": round(rect[2] - rect[0]),
                    "height": max(round(rect[3] - rect[1]), 16), "required": True, "signer": 0, "page": pno + 1,
                })
                continue
            if rule is not None:
                text = _fmt(rule, values)
            elif v and ft == "/Tx":
                text = str(v)  # values already in the PDF, like B&C's name and address
            else:
                text = ""
            _draw(c, text, rect, bool(int(ff) & 4096))
        for ex in form.get("extra", []):  # text or sign boxes placed by position, for forms without a box there
            if ex.get("page", 1) != pno + 1:
                continue
            rect = ex["rect"]
            if ex["rule"] in ("sig", "date"):
                hs_fields.append({
                    "api_id": f"{ex['rule']}_{pno}_{len(hs_fields)}", "name": "",
                    "type": "signature" if ex["rule"] == "sig" else "date_signed",
                    "x": round(rect[0]), "y": round(H - rect[3]), "width": round(rect[2] - rect[0]),
                    "height": max(round(rect[3] - rect[1]), 16), "required": True, "signer": 0, "page": pno + 1,
                })
            elif ex["rule"] == "check":
                _tick(c, rect)
            else:
                _draw(c, _fmt(ex["rule"], values), rect, bool(ex.get("multiline")))
        c.showPage(); c.save(); buf.seek(0)  # showPage writes the page even when nothing was drawn
        page = writer.add_page(page)  # newer pypdf needs the page attached before merging
        page.merge_page(PdfReader(buf).pages[0])
        if "/Annots" in page:
            page[NameObject("/Annots")] = keep
    if "/AcroForm" in writer._root_object:
        del writer._root_object["/AcroForm"]
    out = io.BytesIO(); writer.write(out)
    return out.getvalue(), hs_fields


if __name__ == "__main__":
    import sys
    key = sys.argv[1]
    sample = json.loads(sys.argv[2])
    pdf, fields = fill(key, sample)
    open(sys.argv[3], "wb").write(pdf)
    print(json.dumps(fields))
