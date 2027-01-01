"""`hq mcp --http`: hq's MCP over Streamable HTTP, behind OAuth, for one person. Standard library only.

The same tools as stdio (hq/mcp.py `handle`), at POST /mcp, on protocol 2026-07-28, plus MCP Tasks for ask and
msg_send's await_reply (hq/tasks.py). ngrok (or any tunnel) puts
it on the internet at `mcp.url`; it listens on 127.0.0.1 only. As a part (hq/parts.py) it brings the job
`mcp`: `hq service start mcp` keeps it running. Callers act as the person: their address is
the person's handle, as in the cockpit.

Authorization is the MCP spec's (modelcontextprotocol.io/specification/2026-07-28/basic/authorization):
- a call without a valid token gets 401 with `WWW-Authenticate: Bearer resource_metadata=…` (RFC 9728);
- hq is its own authorization server (RFC 8414 metadata, OAuth 2.1 code flow, PKCE S256 only), and takes
  clients by Client ID Metadata Document (an https client_id) or by registration (RFC 7591), public only;
- tokens are bound to this resource (RFC 8707), opaque, kept hashed in ~/.hq/oauth.json. Access tokens last
  15 minutes; refresh tokens turn over on every use, and a used one presented again ends its whole session
  (OAuth 2.1 §4.3.1, for public clients). A session ends 12 hours after its sign-in, however often it was
  refreshed (NIST SP 800-63B's limit for re-authentication at AAL2): then the client runs the flow again
  (the consent page, then the sign-in). Long enough for an agent working while its person is away.
Who signs in: OpenID Connect at `mcp.signin` (an issuer with registration, e.g. the person's own app). hq
lets in only a verified email in ALLOWED. Because hq holds one client at that issuer for every client of its
own, it asks the person's consent for each authorization before sending them on (the spec's rule for
proxies with a static client id). The consent page cannot be framed, and only the browser it was shown in
can answer it (a SameSite=Strict cookie), so no other site can post an Allow.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, core, mcp, service
from .core import HQError

# Who may sign in. This server runs agents on the person's Mac, so it is one person, by design.
ALLOWED = {"ken@mvp2o.com"}
SCOPE = "hq"
STORE = "oauth.json"
# A session ends this long after its sign-in, never later: this server runs agents on the person's Mac
SESSION_TTL, ACCESS_TTL, CODE_TTL = 12 * 3600, 900, 600
CONSENT_COOKIE = "hq_consent"
MAX_BODY = 4 * 1024 * 1024
LOOPBACK = ("localhost", "127.0.0.1", "[::1]")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _challenge(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def _log(line: str) -> None:
    # sys.__stderr__: a tool call redirects sys.stderr into its result while it runs
    print(f"{time.strftime('%H:%M:%S')} {line}", file=sys.__stderr__, flush=True)


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error, self.status = error, status


# ----- Store ----------------------------------------------------------------------


class Store:
    """~/.hq/oauth.json: clients, pending sign-ins, codes and tokens (secrets by their hash only)."""

    KINDS = ("clients", "pending", "codes", "tokens")

    def __init__(self):
        self.path = core.home() / STORE
        self.lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        for kind in self.KINDS:
            data.setdefault(kind, {})
        return data

    def _save(self, data: dict) -> None:
        now = time.time()
        for kind in ("pending", "codes", "tokens"):
            data[kind] = {k: v for k, v in data[kind].items() if v.get("exp", now + 1) > now}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def get(self, kind: str, key: str) -> dict | None:
        with self.lock:
            rec = self._load()[kind].get(key)
        return rec if rec and rec.get("exp", time.time() + 1) > time.time() else None

    def put(self, kind: str, key: str, rec: dict) -> None:
        with self.lock:
            data = self._load()
            data[kind][key] = rec
            self._save(data)

    def pop(self, kind: str, key: str) -> dict | None:
        """Take a record once (a code, a pending sign-in, a refresh token)."""
        with self.lock:
            data = self._load()
            rec = data[kind].pop(key, None)
            self._save(data)
        return rec if rec and rec.get("exp", time.time() + 1) > time.time() else None

    def used(self, kind: str, key: str) -> dict | None:
        """A record as it was, marked used from now on (it stays until it expires, so a second use shows)."""
        with self.lock:
            data = self._load()
            rec = data[kind].get(key)
            if rec and rec.get("exp", 0) > time.time():
                data[kind][key] = {**rec, "used": True}
                self._save(data)
                return rec
        return None

    def revoke(self, sid: str) -> None:
        """End a session: every token it holds."""
        with self.lock:
            data = self._load()
            data["tokens"] = {k: v for k, v in data["tokens"].items() if v.get("sid") != sid}
            self._save(data)

    def setting(self, key: str, value=None):
        with self.lock:
            data = self._load()
            if value is not None:
                data[key] = value
                self._save(data)
            return data.get(key)


# ----- HTTP helpers -------------------------------------------------------------------


def _fetch(url: str, form: dict | None = None, body: dict | None = None) -> dict:
    """GET (or POST a form or JSON) and parse JSON; OAuthError on failure."""
    data, headers = None, {"Accept": "application/json", "User-Agent": "hq"}
    if form is not None:
        data, headers["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    elif body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=10) as resp:
            return json.loads(resp.read(256 * 1024))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode(errors="replace")
        raise OAuthError("server_error", f"{url} answered {exc.code}: {detail}", 502) from exc
    except (OSError, ValueError) as exc:
        raise OAuthError("server_error", f"{url}: {exc}", 502) from exc


def _valid_redirect(uri) -> bool:
    if not isinstance(uri, str):
        return False
    parts = urllib.parse.urlsplit(uri)
    if parts.fragment or not parts.scheme:
        return False
    if parts.scheme == "https":
        return bool(parts.netloc)
    if parts.scheme == "http":
        return parts.hostname in ("localhost", "127.0.0.1", "::1")
    return parts.scheme not in ("javascript", "data", "file")


def _redirect_matches(registered: list[str], uri: str) -> bool:
    if uri in registered:
        return True
    # A loopback redirect may use any port (RFC 8252 §7.3)
    parts = urllib.parse.urlsplit(uri)
    if parts.scheme != "http" or parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        return False
    return any((r := urllib.parse.urlsplit(want)).scheme == "http" and r.hostname == parts.hostname
               and r.path == parts.path and r.query == parts.query for want in registered)


def _with_params(uri: str, params: dict) -> str:
    parts = urllib.parse.urlsplit(uri)
    query = urllib.parse.parse_qsl(parts.query) + [(k, v) for k, v in params.items() if v is not None]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _page(title: str, body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html.escape(title)}</title><style>
:root {{ color-scheme: light dark; --bg:#f6f6f4; --fg:#1c1c1a; --muted:#6b6b66; --card:#fff; --line:#deded8; --go:#1f5fbf }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#161615; --fg:#ececea; --muted:#9a9a94; --card:#20201e;
  --line:#33332f; --go:#5b9bff }} }}
body {{ background:var(--bg); color:var(--fg); font:16px/1.5 -apple-system, system-ui, sans-serif; margin:0;
  display:grid; place-items:center; min-height:100vh; padding:16px; box-sizing:border-box }}
main {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:28px; max-width:420px }}
h1 {{ font-size:20px; margin:0 0 12px }} p {{ margin:0 0 12px }} .muted {{ color:var(--muted); font-size:14px }}
code {{ font-size:14px }} form {{ display:flex; gap:10px; margin-top:20px }}
button {{ font:inherit; padding:8px 18px; border-radius:8px; border:1px solid var(--line); background:transparent;
  color:var(--fg); cursor:pointer }} button.go {{ background:var(--go); border-color:var(--go); color:#fff }}
</style></head><body><main>{body}</main></body></html>"""


# ----- The server ---------------------------------------------------------------------


class Remote:
    def __init__(self, base: str, issuer: str, parser):
        self.base = base.rstrip("/")
        self.resource = f"{self.base}/mcp"
        self.issuer = issuer.rstrip("/")
        self.parser = parser
        self.store = Store()
        self.calls = threading.Lock()     # a tool call redirects stdout: one at a time, as over stdio
        self._upstream_meta: tuple[float, dict] | None = None

    # --- metadata

    def resource_metadata(self) -> dict:
        return {"resource": self.resource, "authorization_servers": [self.base], "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"], "resource_name": "hq"}

    def server_metadata(self) -> dict:
        return {"issuer": self.base, "authorization_endpoint": f"{self.base}/authorize",
                "token_endpoint": f"{self.base}/token", "registration_endpoint": f"{self.base}/register",
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [SCOPE], "client_id_metadata_document_supported": True,
                "authorization_response_iss_parameter_supported": True}

    def challenge(self, error: str | None = None) -> str:
        value = (f'Bearer resource_metadata="{self.base}/.well-known/oauth-protected-resource/mcp", '
                 f'scope="{SCOPE}"')
        return value + (f', error="{error}"' if error else "")

    # --- clients

    def register(self, body: dict) -> dict:
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(_valid_redirect(u) for u in uris):
            raise OAuthError("invalid_redirect_uri", "redirect_uris: https, loopback http, or an app's own scheme")
        grants = body.get("grant_types") or ["authorization_code"]
        if any(g not in ("authorization_code", "refresh_token") for g in grants):
            raise OAuthError("invalid_client_metadata", "grant_types: authorization_code and refresh_token only")
        client_id = "hqc_" + secrets.token_urlsafe(16)
        rec = {"client_id": client_id, "client_name": str(body.get("client_name") or "")[:100],
               "redirect_uris": uris, "grant_types": grants, "response_types": ["code"],
               "token_endpoint_auth_method": "none", "client_id_issued_at": int(time.time())}
        self.store.put("clients", client_id, rec)
        return rec

    def client(self, client_id: str) -> dict | None:
        """A registered client, or the Client ID Metadata Document at an https client_id."""
        if not client_id.startswith("https://"):
            return self.store.get("clients", client_id)
        cached = self.store.get("clients", client_id)
        if cached and cached.get("fetched", 0) > time.time() - 3600:
            return cached
        parts = urllib.parse.urlsplit(client_id)
        if not parts.path.strip("/") or parts.hostname in LOOPBACK:
            return None
        try:
            doc = _fetch(client_id)
        except OAuthError:
            return None
        if doc.get("client_id") != client_id or not isinstance(doc.get("redirect_uris"), list) \
                or not all(_valid_redirect(u) for u in doc["redirect_uris"]):
            return None
        rec = {"client_id": client_id, "client_name": str(doc.get("client_name") or "")[:100],
               "redirect_uris": doc["redirect_uris"], "fetched": time.time()}
        self.store.put("clients", client_id, rec)
        return rec

    # --- authorize: consent, then sign-in at the issuer

    def authorize(self, q: dict, browser: str) -> tuple[str, str | None]:
        """GET /authorize: the consent page (html, None), or a redirect back with an error (None, url).
        `browser` is the cookie the page is set with: only that browser can answer it."""
        client_id, redirect_uri = q.get("client_id", ""), q.get("redirect_uri", "")
        client = self.client(client_id) if client_id else None
        if not client:
            raise OAuthError("invalid_client", "unknown client_id")
        if not _redirect_matches(client["redirect_uris"], redirect_uri):
            raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
        state = q.get("state")
        back = lambda error, desc: (None, _with_params(redirect_uri, {"error": error, "error_description": desc,
                                                                       "state": state, "iss": self.base}))
        if q.get("response_type") != "code":
            return back("unsupported_response_type", "response_type must be code")
        if not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
            return back("invalid_request", "PKCE with code_challenge_method S256 is required")
        if q.get("resource") and q["resource"].rstrip("/") != self.resource:
            return back("invalid_target", f"this server's resource is {self.resource}")
        ask = secrets.token_urlsafe(24)
        self.store.put("pending", _hash(ask), {
            "stage": "consent", "browser": _hash(browser), "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
            "code_challenge": q["code_challenge"], "scope": SCOPE, "exp": time.time() + CODE_TTL})
        name = html.escape(client.get("client_name") or "An app")
        where = html.escape(urllib.parse.urlsplit(redirect_uri).netloc or redirect_uri)
        return _page("Allow hq?", f"""<h1>{name} wants to use hq</h1>
<p>It will be able to run hq's commands on this Mac as you: message agents, start and stop orchestrations,
answer their questions.</p>
<p class="muted">After you allow it, you sign in, and you are sent back to <code>{where}</code>. The
connection lasts 12 hours; then it asks again.
Only {html.escape(", ".join(sorted(ALLOWED)))} can sign in.</p>
<form method="post" action="{self.base}/authorize"><input type="hidden" name="ask" value="{ask}">
<button class="go" name="decision" value="allow">Allow</button>
<button name="decision" value="deny">Deny</button></form>"""), None

    def decide(self, form: dict, browser: str) -> str:
        """POST /authorize: the person's answer, from the browser that was shown the page. Returns where to
        send it."""
        pending = self.store.pop("pending", _hash(form.get("ask", "")))
        if not pending or pending.get("stage") != "consent" or pending["browser"] != _hash(browser):
            raise OAuthError("invalid_request", "this request has expired; start the connection again")
        if form.get("decision") != "allow":
            return _with_params(pending["redirect_uri"], {"error": "access_denied", "error_description":
                                                          "the person denied it", "state": pending["state"],
                                                          "iss": self.base})
        meta, client_id = self.upstream()
        flow, verifier, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(16)
        self.store.put("pending", _hash(flow), {**pending, "stage": "signin", "verifier": verifier, "nonce": nonce,
                                                "exp": time.time() + CODE_TTL})
        return _with_params(meta["authorization_endpoint"], {
            "response_type": "code", "client_id": client_id, "redirect_uri": f"{self.base}/callback",
            "scope": "openid email", "state": flow, "nonce": nonce,
            "code_challenge": _challenge(verifier), "code_challenge_method": "S256"})

    def upstream(self) -> tuple[dict, str]:
        """The issuer's OpenID metadata, and hq's client there (registered once, for this callback)."""
        if not self._upstream_meta or self._upstream_meta[0] < time.time() - 3600:
            meta = _fetch(f"{self.issuer}/.well-known/openid-configuration")
            if meta.get("issuer", "").rstrip("/") != self.issuer:
                raise OAuthError("server_error", f"{self.issuer} names a different issuer: {meta.get('issuer')}", 502)
            self._upstream_meta = (time.time(), meta)
        meta = self._upstream_meta[1]
        callback = f"{self.base}/callback"
        mine = self.store.setting("upstream") or {}
        if mine.get("issuer") != self.issuer or mine.get("redirect_uri") != callback:
            if not meta.get("registration_endpoint"):
                raise OAuthError("server_error", f"{self.issuer} takes no client registration", 502)
            reg = _fetch(meta["registration_endpoint"], body={
                "client_name": "hq", "redirect_uris": [callback], "grant_types": ["authorization_code"],
                "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": "openid email"})
            mine = {"issuer": self.issuer, "redirect_uri": callback, "client_id": reg["client_id"]}
            self.store.setting("upstream", mine)
        return meta, mine["client_id"]

    def callback(self, q: dict) -> str:
        """GET /callback, back from the issuer: check who signed in, then hand the client its code."""
        pending = self.store.pop("pending", _hash(q.get("state", "")))
        if not pending or pending.get("stage") != "signin":
            raise OAuthError("invalid_request", "this sign-in has expired; start the connection again")
        back = lambda **p: _with_params(pending["redirect_uri"], {**p, "state": pending["state"], "iss": self.base})
        if q.get("error") or not q.get("code"):
            return back(error="access_denied", error_description=q.get("error_description") or "sign-in failed")
        meta, client_id = self.upstream()
        tokens = _fetch(meta["token_endpoint"], form={
            "grant_type": "authorization_code", "code": q["code"], "redirect_uri": f"{self.base}/callback",
            "client_id": client_id, "code_verifier": pending["verifier"]})
        email = self.signed_in(tokens.get("id_token", ""), client_id, pending["nonce"])
        if email not in ALLOWED:
            _log(f"refused sign-in: {email or 'no verified email'}")
            return back(error="access_denied", error_description=f"{email or 'that account'} may not use this hq")
        code = secrets.token_urlsafe(32)
        self.store.put("codes", _hash(code), {
            "client_id": pending["client_id"], "redirect_uri": pending["redirect_uri"], "email": email,
            "code_challenge": pending["code_challenge"], "scope": pending["scope"], "exp": time.time() + CODE_TTL})
        _log(f"signed in: {email}, client {pending['client_id']}")
        return back(code=code)

    def signed_in(self, id_token: str, client_id: str, nonce: str) -> str | None:
        """The verified email in an ID token. It came straight from the issuer's token endpoint over TLS, so
        its signature need not be checked (OpenID Connect Core 3.1.3.7); its claims are."""
        try:
            claims = json.loads(base64.urlsafe_b64decode(id_token.split(".")[1] + "=="))
        except (IndexError, ValueError):
            return None
        aud = claims.get("aud")
        if str(claims.get("iss", "")).rstrip("/") != self.issuer or client_id not in (aud if isinstance(aud, list)
                                                                                      else [aud]):
            return None
        if claims.get("exp", 0) < time.time() or claims.get("nonce") != nonce or claims.get("email_verified") is not True:
            return None
        return str(claims.get("email", "")).lower() or None

    # --- tokens

    def token(self, form: dict) -> dict:
        grant, client_id = form.get("grant_type"), form.get("client_id", "")
        if form.get("resource") and form["resource"].rstrip("/") != self.resource:
            raise OAuthError("invalid_target", f"this server's resource is {self.resource}")
        if grant == "authorization_code":
            rec = self.store.pop("codes", _hash(form.get("code", "")))
            if not rec or rec["client_id"] != client_id:
                raise OAuthError("invalid_grant", "unknown or used code")
            if rec["redirect_uri"] != form.get("redirect_uri"):
                raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request")
            if _challenge(form.get("code_verifier", "")) != rec["code_challenge"]:
                raise OAuthError("invalid_grant", "code_verifier does not match")
            session = {"sid": secrets.token_urlsafe(16), "ends": time.time() + SESSION_TTL}
        elif grant == "refresh_token":
            rec = self.store.used("tokens", "r:" + _hash(form.get("refresh_token", "")))
            if rec and rec.get("used"):
                self.store.revoke(rec["sid"])            # presented twice: someone else has a copy
                _log(f"refresh token reused: ended session {rec['sid']}")
            if not rec or rec.get("used") or rec["client_id"] != client_id:
                raise OAuthError("invalid_grant", "unknown or used refresh token")
            session = {"sid": rec["sid"], "ends": rec["ends"]}
        else:
            raise OAuthError("unsupported_grant_type", "authorization_code or refresh_token")
        if rec["email"] not in ALLOWED:
            raise OAuthError("invalid_grant", "that account may not use this hq")
        grant_rec = {"client_id": client_id, "email": rec["email"], "scope": rec["scope"], "resource": self.resource,
                     **session}
        access, refresh = "hqa_" + secrets.token_urlsafe(32), "hqr_" + secrets.token_urlsafe(32)
        lasts = int(min(ACCESS_TTL, session["ends"] - time.time()))
        self.store.put("tokens", "a:" + _hash(access), {**grant_rec, "exp": time.time() + lasts})
        self.store.put("tokens", "r:" + _hash(refresh), {**grant_rec, "exp": session["ends"]})
        return {"access_token": access, "token_type": "Bearer", "expires_in": lasts,
                "refresh_token": refresh, "scope": rec["scope"]}

    def bearer(self, header: str) -> dict | None:
        if not header.lower().startswith("bearer "):
            return None
        rec = self.store.get("tokens", "a:" + _hash(header[7:].strip()))
        if not rec or rec.get("resource") != self.resource or rec.get("email") not in ALLOWED:
            return None
        return rec

    # --- MCP

    def rpc(self, message) -> dict | None:
        with self.calls:
            return mcp.handle(self.parser, message, tasks=True)


def handler(remote: Remote):
    class Handler(BaseHTTPRequestHandler):
        server_version = "hq"
        protocol_version = "HTTP/1.1"

        def parse_request(self):
            self.__dict__.pop("_read", None)      # one handler serves every request on a kept-alive connection
            return super().parse_request()

        def log_message(self, fmt, *args):
            pass                          # queries carry codes and states: log_request below leaves them out

        def _send(self, status: int, body: bytes = b"", ctype: str | None = None, headers: dict | None = None):
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            _log(f"{self.command} {self.path.split('?')[0]} {status}")

        def _json(self, status: int, data, headers: dict | None = None):
            self._send(status, json.dumps(data).encode(), "application/json",
                       {"Cache-Control": "no-store", **(headers or {})})

        def _html(self, status: int, page: str, headers: dict | None = None):
            self._send(status, page.encode(), "text/html; charset=utf-8", {
                **(headers or {}), "Cache-Control": "no-store", "X-Frame-Options": "DENY",
                # No form-action: browsers apply it to the redirect after the post too, and Allow redirects
                # to the sign-in issuer (Deny to the client's own redirect_uri, any scheme)
                "Content-Security-Policy": "frame-ancestors 'none'; default-src 'none'; style-src 'unsafe-inline'"})

        def _redirect(self, url: str):
            self._send(302, headers={"Location": url, "Cache-Control": "no-store"})

        def _body(self) -> bytes:
            # Read once, before any answer: a kept-alive connection would take unread bytes for the next request
            if not hasattr(self, "_read"):
                size = int(self.headers.get("Content-Length") or 0)
                if size > MAX_BODY:
                    self.close_connection = True
                    raise OAuthError("invalid_request", "request too large", 413)
                self._read = self.rfile.read(size)
            return self._read

        def _form(self) -> dict:
            return dict(urllib.parse.parse_qsl(self._body().decode(errors="replace")))

        def _cookie(self, name: str) -> str:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except CookieError:
                return ""
            return jar[name].value if name in jar else ""

        def _query(self) -> dict:
            return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))

        def _route(self) -> str:
            return urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"

        def _guard(self, fn):
            try:
                fn()
            except OAuthError as exc:
                if self._route() in ("/authorize", "/callback"):
                    self._html(exc.status, _page("hq", f"<h1>Can't connect</h1><p>{html.escape(str(exc))}</p>"))
                else:
                    self._json(exc.status, {"error": exc.error, "error_description": str(exc)})

        def do_GET(self):
            self._guard(self._get)

        def do_POST(self):
            self._guard(lambda: (self._body(), self._post()))

        def do_DELETE(self):
            self._send(405, headers={"Allow": "POST"})

        def _get(self):
            route = self._route()
            if route in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                self._json(200, remote.resource_metadata())
            elif route in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp"):
                self._json(200, remote.server_metadata())
            elif route == "/authorize":
                browser = secrets.token_urlsafe(24)
                page, url = remote.authorize(self._query(), browser)
                self._redirect(url) if url else self._html(200, page, {"Set-Cookie": (
                    f"{CONSENT_COOKIE}={browser}; Path=/authorize; Max-Age={CODE_TTL}; HttpOnly; Secure; "
                    "SameSite=Strict")})
            elif route == "/callback":
                self._redirect(remote.callback(self._query()))
            elif route == "/mcp":
                self._send(405, headers={"Allow": "POST"})     # no server-to-client stream: every reply is JSON
            else:
                self._json(404, {"error": "not_found"})

        def _post(self):
            route = self._route()
            if route == "/mcp":
                self._mcp()
            elif route == "/register":
                try:
                    body = json.loads(self._body() or b"{}")
                except ValueError:
                    raise OAuthError("invalid_client_metadata", "the body is not JSON")
                self._json(201, remote.register(body if isinstance(body, dict) else {}))
            elif route == "/authorize":
                self._redirect(remote.decide(self._form(), self._cookie(CONSENT_COOKIE)))
            elif route == "/token":
                self._json(200, remote.token(self._form()))
            else:
                self._json(404, {"error": "not_found"})

        def _mcp(self):
            origin = self.headers.get("Origin")
            if origin and origin.rstrip("/") != remote.base:
                return self._json(403, {"error": "forbidden", "error_description": "Origin not allowed"})
            header = self.headers.get("Authorization", "")
            if not remote.bearer(header):
                return self._json(401, {"error": "invalid_token" if header else "unauthorized"},
                                  {"WWW-Authenticate": remote.challenge("invalid_token" if header else None)})
            try:
                message = json.loads(self._body())
            except ValueError:
                return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            reply = remote.rpc(message)
            if reply is None:
                return self._send(202)
            self._json(200, reply)

    return Handler


JOBS = [service.Job("mcp", "hq's MCP over HTTP for its owner (`hq mcp --http`); kept alive, never at login",
                    lambda options: ["mcp", "--http", *(["--port", str(options["port"])] if options.get("port") else [])],
                    keep_alive=True)]


def serve(port: int | None = None) -> None:
    from . import address, cli, harness
    base, issuer = config.get("mcp.url"), config.get("mcp.signin")
    if not base or not issuer:
        raise HQError("set mcp.url (this server's public https address, e.g. your ngrok domain) and mcp.signin "
                      "(the OpenID Connect issuer people sign in with) in ~/.hq/config.toml")
    # Callers act as the person, wherever this was started from
    for var in (*harness.session_envs().values(), "HQ_SESSION_ID"):
        os.environ.pop(var, None)
    os.environ["HQ_ADDRESS"] = address.HUMAN
    remote = Remote(base, issuer, cli.build_parser())
    port = port or int(config.get("mcp.port"))
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(remote))
    _log(f"hq MCP on http://127.0.0.1:{port}/mcp, public at {remote.resource}; sign-in {remote.issuer}; "
         f"allowed: {', '.join(sorted(ALLOWED))}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
