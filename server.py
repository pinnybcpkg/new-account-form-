"""Small web service behind the new-account tax form page.

The customer page posts the customer's answers and drawn signature here. This service picks the
right state form(s), prints the answers onto them, stamps the signature and date in the signature
boxes, adds a signature record page, then emails the signed packet from B&C's Microsoft 365 and
saves a copy in a SharePoint folder. No e-sign service is involved.

Settings come from environment variables, never from the page:
  TEST_MODE               "1" (default): emails go to the salesperson only, marked TEST, and the
                          page offers the signed copy for download
  ALLOWED_REP_DOMAIN      default "bcpkg.com"
  BC_NJ_TAX_ID            B&C's NJ registration number, printed on the ST-3NR
  M365_TENANT_ID, M365_CLIENT_ID, M365_CLIENT_SECRET, MAIL_FROM   see sign_local.py
  PORT                    default 8080
Run: python3 server.py
"""
import sys, traceback
import base64, datetime, io, json, os, re, uuid, urllib.request, urllib.error, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from fill import fill, pick_form, CONFIG
import account_sheet
import sign_local
import ai_pick
from zoneinfo import ZoneInfo

TEST_MODE = os.environ.get("TEST_MODE", "1") != "0"
REP_DOMAIN = os.environ.get("ALLOWED_REP_DOMAIN", "bcpkg.com").lower()
REQUIRED = ["rep_email", "company", "street", "city", "state", "zip"]


RECENT = {}  # ip -> list of sign times, to keep the email from being misused


def _too_many(ip):
    now = datetime.datetime.now().timestamp()
    hits = [t for t in RECENT.get(ip, []) if now - t < 3600]
    RECENT[ip] = hits + [now]
    return len(hits) >= 10


def sign(answers, ip, agent):
    missing = [k for k in REQUIRED if not str(answers.get(k, "")).strip()]
    if missing:
        return 400, {"error": "missing", "fields": missing}
    rep = answers["rep_email"].strip().lower()
    if not re.fullmatch(r"[^@\s]+@" + re.escape(REP_DOMAIN), rep):
        return 400, {"error": "rep_email must be a B&C address"}
    if not TEST_MODE and not sign_local.email_ready():
        return 503, {"error": "email_not_ready"}  # live signing needs email, since the email is the only copy
    if _too_many(ip):
        return 429, {"error": "too_many"}
    taxable = bool(answers.get("taxable"))
    use = answers.get("use") or ""
    registered = answers.get("registered") or {}
    tax_ids = answers.get("tax_ids") or {}
    # the page decides which states need a signed form; the server finds the PDF for each
    sign_states = [] if taxable or use in ("", "none") else [s for s in (answers.get("sign_states") or []) if s]
    keys, key_states, pending = [], [], []
    for st in sign_states:
        key = pick_form(st, use, bool(registered.get(st, True)))
        if key == "UPLOAD":
            continue  # customer sends a copy of their own certificate
        if key is None:
            pending.append(st)  # form not online yet; the salesperson sends it
            continue
        keys.append(key); key_states.append(st)

    # a signature is asked for only when a state form needs one; otherwise the details go unsigned
    signed = bool(keys)
    sig_png = sign_local.decode_png(answers.get("signature_png")) if signed else None
    if signed:
        missing = [k for k, v in (("signer_name", answers.get("signer_name")), ("signature", sig_png), ("consent", answers.get("consent"))) if not (str(v).strip() if isinstance(v, str) else v)]
        if missing:
            return 400, {"error": "missing", "fields": missing}

    titles = [CONFIG["forms"][k]["title"] for k in keys]
    date_text, signed_et, signed_utc = sign_local.now_texts()
    sheet, sheet_fields = account_sheet.build(answers, titles, pending, answers.get("tax_summary") or [], date_text, signed=signed)
    docs = [sign_local.stamp(sheet, sheet_fields, sig_png, date_text) if signed else sheet]
    for i, key in enumerate(keys):
        data = dict(answers, tax_id=tax_ids.get(key_states[i]) or answers.get("tax_id", ""),
                    bc_nj_tax_id=os.environ.get("BC_NJ_TAX_ID", ""))
        pdf, fields = fill(key, data)
        docs.append(sign_local.stamp(pdf, fields, sig_png, date_text))
    signed_only = sign_local.packet(docs[:-1], docs[-1]) if len(docs) > 1 else docs[0]
    fingerprint = sign_local.sha256(signed_only)
    customer = (answers.get("signer_email") or "").strip()
    who = ", ".join(x for x in [answers.get("signer_name", "").strip(), (answers.get("signer_title") or "").strip()] if x)
    rows = [("Company", answers["company"]), ("Signed by", who), ("Signer email", customer or "None given (fax)"),
            ("Salesperson", rep), ("Signed at", f"{signed_et} ({signed_utc})"), ("IP address", ip),
            ("Browser", (agent or "")[:180]), ("Documents", "; ".join(["New location information" if answers.get("flow") == "location" else "New account information"] + titles)),
            ("Agreement", sign_local.CONSENT), ("Fingerprint (SHA-256)", fingerprint),
            ("Mode", "TEST, not for real use" if TEST_MODE else "Live")]
    final = sign_local.packet([signed_only], sign_local.record_page({"rows": rows}, sig_png)) if signed else signed_only
    name = re.sub(r"[^A-Za-z0-9 &.-]+", "", answers["company"]).strip()[:60] or "Customer"
    loc = answers.get("flow") == "location"
    kind = "new location" if loc else "new account"
    filename = f"{name} - B&C {kind}" + (" - signed.pdf" if signed else ".pdf")
    print(f"{'signed' if signed else 'unsigned'} packet {fingerprint[:12]} docs={len(docs)} test={TEST_MODE} email_ready={sign_local.email_ready()}", flush=True)

    emailed = False
    if sign_local.email_ready():
        subject = ("TEST - " if TEST_MODE else "") + f"{answers['company']} - B&C {kind} " + ("forms, signed" if signed else "details")
        if TEST_MODE:  # tests go to the salesperson only
            to, cc = [rep], []
        else:
            to, cc = ([customer], [rep]) if customer and customer.lower() != rep else ([rep], [])
        text = (("Thank you for adding a new location to your B&C Industries account.\n\n" if loc else
                 "Thank you for setting up your account with B&C Industries.\n\n") +
                (f"The signed forms for {answers['company']} are attached. Signed by {who} on {signed_et}.\n\n" if signed else
                 f"The account details for {answers['company']} are attached, submitted on {signed_et}. No tax form was needed, so nothing needed a signature.\n\n") +
                f"Your salesperson is {rep}.")
        for attempt in (1, 2):  # the email is the only copy, so try twice before giving up
            try:
                sign_local.send_mail(to, cc, subject, text, filename, final)
                emailed = True
                print(f"emailed packet {fingerprint[:12]} to {len(to)} + cc {len(cc)}", flush=True)
                break
            except Exception as e:
                print(f"email attempt {attempt} failed for packet {fingerprint[:12]}: {e}", flush=True)
        if not emailed:  # never lose the signed copy: hand it back so the customer can download it
            return 502, {"error": "email_failed", "filename": filename, "pdf_b64": base64.b64encode(final).decode()}
    out = {"ok": True, "emailed": emailed, "forms": titles, "pending": pending, "test_mode": TEST_MODE}
    if TEST_MODE:  # in test mode the page offers the signed copy for download, so it can be checked
        out.update(filename=filename, pdf_b64=base64.b64encode(final).decode())
    return 200, out


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
        if path in ("/", "/index.html") and os.path.exists(page):
            body = open(page, "rb").read()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif path == "/health":
            self._send(200, {"ok": True, "test_mode": TEST_MODE, "email_ready": sign_local.email_ready(), "ai_ready": ai_pick.ready()})
        elif path == "/api/test-email" and TEST_MODE:
            self._send(*self._test_email())
        else:
            self._send(404, {"error": "not found"})

    SUGGESTS = {}

    def _suggest(self):
        """AI reads the customer's description and suggests which use and business type fit."""
        if not ai_pick.ready():
            return 503, {"error": "ai_not_ready"}
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 20_000:
                return 413, {"error": "too_large"}
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return 400, {"error": "bad_request"}
        desc = str(body.get("description", "")).strip()
        if len(desc) < 8:
            return 400, {"error": "too_short"}
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        now = datetime.datetime.now().timestamp()
        hits = [t for t in Handler.SUGGESTS.get(ip, []) if now - t < 3600]
        if len(hits) >= 20:
            return 429, {"error": "too_many"}
        Handler.SUGGESTS[ip] = hits + [now]
        states = [str(s).upper()[:2] for s in (body.get("states") or [])][:3]
        try:
            out = ai_pick.pick(desc, states)
        except Exception as e:  # the customer just picks by hand
            print(f"ai pick failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
            return 502, {"error": "ai_failed"}
        print(f"ai pick use={out['use']} type={out['business_type']} conf={out['confidence']}", flush=True)
        return 200, out

    TEST_SENDS = []

    def _test_email(self):
        """Test mode only: send one short email with a sample PDF to a B&C rep, to check the Microsoft 365 setup."""
        rep = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("rep") or [""])[0].strip().lower()
        if not rep.endswith("@" + REP_DOMAIN) or rep.count("@") != 1:
            return 400, {"error": "bad_rep"}
        if not sign_local.email_ready():
            return 503, {"error": "email_not_ready"}
        now = datetime.datetime.now().timestamp()
        Handler.TEST_SENDS = [t for t in Handler.TEST_SENDS if now - t < 3600]
        if len(Handler.TEST_SENDS) >= 3:
            return 429, {"error": "too_many"}
        Handler.TEST_SENDS.append(now)
        from reportlab.pdfgen import canvas
        buf = io.BytesIO(); c = canvas.Canvas(buf)
        c.drawString(72, 720, "TEST - B&C new account signing link email check. Nothing to sign.")
        c.save()
        try:
            sign_local.send_mail([rep], [], "TEST - B&C new account link email check",
                                 "This is a test from the new account signing link. It checks that emails go out "
                                 "from B&C's Microsoft 365. Nothing needs to be done.", "email-check.pdf", buf.getvalue())
            print(f"test email sent to rep", flush=True)
            return 200, {"ok": True, "sent": True}
        except Exception as e:
            print(f"test email failed: {e}", flush=True)
            return 502, {"error": "email_failed", "detail": str(e)[:300]}

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/suggest":
            return self._send(*self._suggest())
        if path != "/api/sign":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 2_000_000:
                return self._send(413, {"error": "too_large"})
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            code, obj = sign(json.loads(self.rfile.read(n) or b"{}"), ip, self.headers.get("User-Agent", ""))
        except Exception as e:  # report, don't crash
            traceback.print_exc(); sys.stderr.flush()
            code, obj = 502, {"error": str(e)}
        self._send(code, obj)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"Listening on {port}, test_mode={TEST_MODE}")
    ThreadingHTTPServer(("", port), Handler).serve_forever()
