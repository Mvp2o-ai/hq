"""`hq mcp --http`: the MCP spec's authorization end to end, against a fake OpenID Connect issuer.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import HQTest  # noqa: E402

from hq import address, cli, core, remote, state, tasks  # noqa: E402

META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
REDIRECT = "https://kazi.example/callback"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Issuer:
    """An OpenID Connect issuer that signs in whoever `email` says."""

    def __init__(self):
        self.email, self.verified, self.nonce, self.registered = "ken@mvp2o.com", True, None, []
        issuer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._json({"issuer": issuer.url, "authorization_endpoint": f"{issuer.url}/authorize",
                            "token_endpoint": f"{issuer.url}/token", "registration_endpoint": f"{issuer.url}/register"})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/register":
                    issuer.registered.append(json.loads(body))
                    return self._json({"client_id": "hq-at-issuer"})
                claims = {"iss": issuer.url, "aud": "hq-at-issuer", "exp": 9e9, "nonce": issuer.nonce,
                          "email": issuer.email, "email_verified": issuer.verified}
                self._json({"id_token": f"e30.{b64(json.dumps(claims).encode())}.sig", "access_token": "x"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Remote(HQTest):
    def setUp(self):
        super().setUp()
        self.issuer = Issuer()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), remote.handler(None))
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.remote = remote.Remote(self.base, self.issuer.url, cli.build_parser())
        self.server.RequestHandlerClass = remote.handler(self.remote)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.verifier = secrets.token_urlsafe(48)

    def tearDown(self):
        for server in (self.server, self.issuer.server):
            server.shutdown()
            server.server_close()
        super().tearDown()

    def http(self, method, path, body=None, headers=None, form=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = dict(headers or {})
        if form is not None:
            body, headers["Content-Type"] = urllib.parse.urlencode(form), "application/x-www-form-urlencoded"
        elif body is not None and not isinstance(body, (str, bytes)):
            body, headers["Content-Type"] = json.dumps(body), "application/json"
        conn.request(method, path, body, headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def register(self):
        status, _, data = self.http("POST", "/register", {"redirect_uris": [REDIRECT], "client_name": "Kazi",
                                                          "token_endpoint_auth_method": "none"})
        self.assertEqual(status, 201)
        return json.loads(data)["client_id"]

    def authorize(self, client_id, **extra):
        q = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "s1",
             "code_challenge": b64(hashlib.sha256(self.verifier.encode()).digest()), "code_challenge_method": "S256",
             "resource": f"{self.base}/mcp", "scope": "hq", **extra}
        return self.http("GET", "/authorize?" + urllib.parse.urlencode(q))

    def consent(self, client_id):
        """Consent and sign in; returns the redirect back to the client, parsed."""
        status, headers, page = self.authorize(client_id)
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        # form-action would also bind the redirect after Allow, and browsers would block the hop to the issuer
        self.assertNotIn("form-action", headers["Content-Security-Policy"])
        cookie = headers["Set-Cookie"].split(";")[0]
        ask = page.decode().split('name="ask" value="')[1].split('"')[0]
        status, headers, _ = self.http("POST", "/authorize", form={"ask": ask, "decision": "allow"},
                                       headers={"Cookie": cookie})
        self.assertEqual(status, 302)
        up = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(headers["Location"]).query))
        self.assertTrue(headers["Location"].startswith(f"{self.issuer.url}/authorize"))
        self.assertEqual(up["code_challenge_method"], "S256")
        self.issuer.nonce = up["nonce"]
        status, headers, _ = self.http("GET", "/callback?" + urllib.parse.urlencode({"code": "c", "state": up["state"]}))
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith(REDIRECT))
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(headers["Location"]).query))

    def tokens(self, client_id):
        back = self.consent(client_id)
        self.assertEqual((back["state"], back["iss"]), ("s1", self.base))
        status, _, data = self.http("POST", "/token", form={
            "grant_type": "authorization_code", "code": back["code"], "redirect_uri": REDIRECT,
            "client_id": client_id, "code_verifier": self.verifier, "resource": f"{self.base}/mcp"})
        self.assertEqual(status, 200, data)
        return json.loads(data)

    def mcp(self, token, method="tools/list", **params):
        return self.http("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": {**params, "_meta": META}},
                         {"Authorization": f"Bearer {token}"} if token else {})

    def test_an_unauthenticated_call_gets_the_spec_challenge(self):
        status, headers, _ = self.mcp(None)
        self.assertEqual(status, 401)
        self.assertEqual(headers["WWW-Authenticate"], f'Bearer resource_metadata="{self.base}/.well-known/'
                                                      f'oauth-protected-resource/mcp", scope="hq"')
        _, _, prm = self.http("GET", "/.well-known/oauth-protected-resource/mcp")
        prm = json.loads(prm)
        self.assertEqual((prm["resource"], prm["authorization_servers"]), (f"{self.base}/mcp", [self.base]))
        _, _, asm = self.http("GET", "/.well-known/oauth-authorization-server")
        asm = json.loads(asm)
        self.assertEqual(asm["issuer"], self.base)
        self.assertEqual(asm["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(asm["client_id_metadata_document_supported"])

    def test_the_owner_connects_and_calls_tools(self):
        client_id = self.register()
        tok = self.tokens(client_id)
        status, _, data = self.mcp(tok["access_token"])
        self.assertEqual(status, 200)
        names = {t["name"] for t in json.loads(data)["result"]["tools"]}
        self.assertIn("msg_send", names)
        self.assertNotIn("mcp", names)
        self.assertEqual(self.issuer.registered[0]["redirect_uris"], [f"{self.base}/callback"])
        # refreshing turns the token over; the old one presented again ends the whole session
        self.assertEqual(tok["expires_in"], 900)
        refresh = lambda t: self.http("POST", "/token", form={"grant_type": "refresh_token", "client_id": client_id,
                                                              "refresh_token": t})
        status, _, data = refresh(tok["refresh_token"])
        self.assertEqual(status, 200)
        new = json.loads(data)
        self.assertEqual(self.mcp(new["access_token"])[0], 200)
        self.assertEqual(refresh(tok["refresh_token"])[0], 400)
        self.assertEqual(self.mcp(new["access_token"])[0], 401)
        self.assertEqual(refresh(new["refresh_token"])[0], 400)

    def test_the_owners_ask_is_a_task_over_http(self):
        os.environ["HQ_ADDRESS"] = address.HUMAN               # as serve() runs every call
        token = self.tokens(self.register())["access_token"]
        tasks_meta = {**META, "io.modelcontextprotocol/clientCapabilities": {"extensions": {tasks.EXTENSION: {}}}}
        post = lambda method, **params: json.loads(self.http("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": tasks_meta}},
            {"Authorization": f"Bearer {token}"})[2])
        self.assertIn(tasks.EXTENSION, post("server/discover")["result"]["capabilities"]["extensions"])
        created = post("tools/call", name="ask", arguments={"question": "Ship it?"})["result"]
        self.assertEqual((created["resultType"], created["status"]), ("task", "working"))
        ask = state.open_asks(core.events())[-1]["seq"]
        self.hq("answer", str(ask), "yes")
        done = post("tasks/get", taskId=created["taskId"])["result"]
        self.assertEqual((done["status"], done["result"]["structuredContent"]["body"]), ("completed", "yes"))

    def test_a_session_ends_at_its_cap_however_often_it_refreshes(self):
        client_id = self.register()
        tok = self.tokens(client_id)
        key = "r:" + remote._hash(tok["refresh_token"])
        rec = self.remote.store.get("tokens", key)
        self.assertAlmostEqual(rec["ends"], rec["exp"])
        self.remote.store.put("tokens", key, {**rec, "ends": time.time() + 60, "exp": time.time() + 60})
        status, _, data = self.http("POST", "/token", form={"grant_type": "refresh_token", "client_id": client_id,
                                                            "refresh_token": tok["refresh_token"]})
        new = json.loads(data)
        self.assertLessEqual(new["expires_in"], 60)            # never past the session's end
        self.remote.store.put("tokens", "r:" + remote._hash(new["refresh_token"]),
                              {**self.remote.store.get("tokens", "r:" + remote._hash(new["refresh_token"])), "exp": 1})
        status, _, _ = self.http("POST", "/token", form={"grant_type": "refresh_token", "client_id": client_id,
                                                         "refresh_token": new["refresh_token"]})
        self.assertEqual(status, 400)

    def test_anyone_else_is_refused(self):
        client_id = self.register()
        for email, verified in (("someone@mvp2o.com", True), ("ken@mvp2o.com", False)):
            self.issuer.email, self.issuer.verified = email, verified
            back = self.consent(client_id)
            self.assertEqual(back["error"], "access_denied")
            self.assertNotIn("code", back)

    def test_consent_only_from_the_browser_it_was_shown_in(self):
        client_id = self.register()
        _, _, page = self.authorize(client_id)
        ask = page.decode().split('name="ask" value="')[1].split('"')[0]
        status, _, _ = self.http("POST", "/authorize", form={"ask": ask, "decision": "allow"},
                                 headers={"Cookie": "hq_consent=forged"})
        self.assertEqual(status, 400)

    def test_a_code_needs_its_verifier_and_works_once(self):
        client_id = self.register()
        back = self.consent(client_id)
        form = {"grant_type": "authorization_code", "code": back["code"], "redirect_uri": REDIRECT,
                "client_id": client_id, "code_verifier": "wrong"}
        self.assertEqual(self.http("POST", "/token", form=form)[0], 400)
        form["code_verifier"] = self.verifier
        self.assertEqual(self.http("POST", "/token", form=form)[0], 400)      # the failed try used it up

    def test_bad_requests_never_redirect_to_an_unknown_place(self):
        client_id = self.register()
        status, headers, _ = self.authorize(client_id, redirect_uri="https://evil.example/cb")
        self.assertEqual(status, 400)
        self.assertNotIn("Location", headers)
        status, headers, _ = self.authorize(client_id, code_challenge_method="plain")
        self.assertEqual(status, 302)
        self.assertIn("error=invalid_request", headers["Location"])
        status, headers, _ = self.authorize(client_id, resource="https://other.example/mcp")
        self.assertIn("error=invalid_target", headers["Location"])

    def test_a_token_from_elsewhere_or_a_browser_origin_is_refused(self):
        self.assertEqual(self.mcp("hqa_made_up")[0], 401)
        tok = self.tokens(self.register())["access_token"]
        status, _, _ = self.http("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                                  "params": {"_meta": META}},
                                 {"Authorization": f"Bearer {tok}", "Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_a_client_id_metadata_document_is_a_client(self):
        doc = {"client_id": "https://kazi.example/meta", "client_name": "Kazi", "redirect_uris": [REDIRECT]}
        saved = remote._fetch
        remote._fetch = lambda url, **kw: doc if url == doc["client_id"] else saved(url, **kw)
        try:
            back = self.consent(doc["client_id"])
        finally:
            remote._fetch = saved
        self.assertIn("code", back)
