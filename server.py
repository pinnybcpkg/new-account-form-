"""Small web service behind the new-account tax form page.

The customer page posts the customer's answers here. This service picks the right
state form(s), prints the answers onto them, and opens a HelloSign (Dropbox Sign)
signing session with the salesperson on CC, so the signed copy is emailed to the
salesperson and the customer when it's signed.

Settings come from environment variables, never from the page:
  DROPBOX_SIGN_API_KEY    the account's API key (kept on the server only)
  DROPBOX_SIGN_CLIENT_ID  the API app's client ID (needed for signing on the page)
  TEST_MODE               "1" (default) for watermarked, non-binding test requests
  ALLOWED_REP_DOMAIN      default "bcpkg.com"
  BC_NJ_TAX_ID            B&C's NJ registration number, printed on the ST-3NR
  PORT                    default 8080
Run: python3 server.py
"""
import sys, traceback
import base64, datetime, json, os, re, uuid, urllib.request, urllib.error, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from fill import fill, pick_form, CONFIG
import account_sheet
from zoneinfo import ZoneInfo

API = "https://api.hellosign.com/v3"
KEY = os.environ.get("DROPBOX_SIGN_API_KEY", "").strip()
CLIENT_ID = os.environ.get("DROPBOX_SIGN_CLIENT_ID", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "1") != "0"
REP_DOMAIN = os.environ.get("ALLOWED_REP_DOMAIN", "bcpkg.com").lower()
REQUIRED = ["rep_email", "company", "street", "city", "state", "zip", "signer_name"]


def _call(method, path, fields=None, files=None):
    auth = base64.b64encode(f"{KEY}:".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    body = None
    if fields is not None:
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in fields:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        for name, (filename, data) in files or []:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                         f'Content-Type: application/pdf\r\n\r\n'.encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(API + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Dropbox Sign {e.code}: {e.read().decode(errors='replace')[:500]}")


def start(answers):
    missing = [k for k in REQUIRED if not str(answers.get(k, "")).strip()]
    if missing:
        return 400, {"error": "missing", "fields": missing}
    rep = answers["rep_email"].strip().lower()
    if not re.fullmatch(r"[^@\s]+@" + re.escape(REP_DOMAIN), rep):
        return 400, {"error": "rep_email must be a B&C address"}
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

    if not (KEY and CLIENT_ID):
        return 503, {"error": "not_configured"}
    titles = [CONFIG["forms"][k]["title"] for k in keys]
    today = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%m/%d/%Y")
    sheet, sheet_fields = account_sheet.build(answers, titles, pending, answers.get("tax_summary") or [], today)
    files, per_doc = [("files[0]", ("New-account-information.pdf", sheet))], [sheet_fields]
    for i, key in enumerate(keys):
        data = dict(answers, tax_id=tax_ids.get(key_states[i]) or answers.get("tax_id", ""),
                    bc_nj_tax_id=os.environ.get("BC_NJ_TAX_ID", ""))
        pdf, fields = fill(key, data)
        files.append((f"files[{i + 1}]", (f"{key}.pdf", pdf)))
        per_doc.append(fields)
    signer = (answers.get("signer_email") or "").strip()
    if not signer or signer.lower() == rep:
        # fax-only customers, or the salesperson's own email typed in: Dropbox Sign won't CC its own signer,
        # so sign under a tagged copy of the rep's address and keep the rep on CC for the signed copy
        local, dom = rep.split("@", 1)
        signer = f"{local}+customer@{dom}"
    form = [
        ("client_id", CLIENT_ID),
        ("test_mode", "1" if TEST_MODE else "0"),
        ("title", f"{answers['company']} - new account"[:255]),
        ("subject", "B&C Industries new account"),
        ("message", "Thank you for setting up your account with B&C Industries."),
        ("signers[0][email_address]", signer),
        ("signers[0][name]", answers["signer_name"].strip()),
        ("form_fields_per_document", json.dumps(per_doc)),
        ("signing_options[draw]", "1"), ("signing_options[type]", "1"),
        ("signing_options[upload]", "0"), ("signing_options[phone]", "0"),
        ("signing_options[default_type]", "draw"),
    ]
    form.append(("cc_email_addresses[0]", rep))  # the salesperson always gets the signed copy
    sr = _call("POST", "/signature_request/create_embedded", form, files)["signature_request"]
    print(f"started request {sr['signature_request_id']} signer_tagged={'+customer@' in signer} rep_on_cc=True", flush=True)
    sig_id = sr["signatures"][0]["signature_id"]
    url = _call("GET", f"/embedded/sign_url/{sig_id}")["embedded"]["sign_url"]
    return 200, {"sign_url": url, "client_id": CLIENT_ID, "forms": titles, "pending": pending,
                 "request_id": sr["signature_request_id"], "test_mode": TEST_MODE}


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
            self._send(200, {"ok": True, "test_mode": TEST_MODE, "configured": bool(KEY and CLIENT_ID),
                            "api_key_set": bool(KEY.strip()), "api_key_placeholder": KEY.strip().upper().startswith("PASTE"),
                            "client_id_set": bool(CLIENT_ID.strip())})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/api/start":
            return self._send(404, {"error": "not found"})
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 100_000)
            code, obj = start(json.loads(self.rfile.read(n) or b"{}"))
        except Exception as e:  # report, don't crash
            traceback.print_exc(); sys.stderr.flush()
            code, obj = 502, {"error": str(e)}
        self._send(code, obj)


def report_recent():
    """Log the status of the last few signing requests (no emails or secrets), to check copies went out."""
    try:
        reqs = _call("GET", "/signature_request/list?page_size=5")["signature_requests"]
        for r in reqs:
            sig = (r.get("signatures") or [{}])[0]
            ccs = [c.lower() for c in (r.get("cc_email_addresses") or [])]
            signer = (sig.get("signer_email_address") or "").lower()
            created = datetime.datetime.fromtimestamp(r.get("created_at") or 0, ZoneInfo("America/New_York"))
            print(f"recent request {r.get('signature_request_id')} created={created:%m/%d %I:%M %p} ET "
                  f"title={r.get('title')!r} complete={r.get('is_complete')} error={r.get('has_error')} "
                  f"signer_status={sig.get('status_code')} cc_count={len(ccs)} signer_same_as_cc={signer in ccs} "
                  f"signer_domain={signer.split('@')[-1] if signer else ''}", flush=True)
    except Exception as e:
        print(f"recent request check failed: {e}", flush=True)


if __name__ == "__main__":
    if KEY:
        import threading; threading.Thread(target=report_recent, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    print(f"Listening on {port}, test_mode={TEST_MODE}")
    ThreadingHTTPServer(("", port), Handler).serve_forever()
