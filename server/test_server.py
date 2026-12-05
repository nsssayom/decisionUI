"""Server tests: static files, proxy, key isolation, SSRF guard, converters, origin checks.
Run: python3 -m unittest discover -s server"""
import json, os, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path
from http.server import ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.dirname(__file__))
import server, mock_systemone


def serve(handler, **attrs):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    for k, v in attrs.items():
        setattr(s, k, v)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def call(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dist = Path(tempfile.mkdtemp())
        (dist / "assets").mkdir()
        (dist / "index.html").write_text("<!doctype html><title>decisionUI</title>")
        (dist / "assets" / "app.js").write_text("console.log(1)")
        server.WEB = dist.resolve()
        cls.mock = serve(mock_systemone.H, key="sekret", cors=False)
        server.ENDPOINTS["m"] = {"url": f"http://127.0.0.1:{cls.mock.server_port}", "key": "sekret"}
        server.TOOLS.update(docs=None, docs_key=None, search=None)
        cls.srv = serve(server.Handler, allow_any_host=False)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    def test_static_and_headers(self):
        st, body, h = call(self.base + "/")
        self.assertEqual(st, 200); self.assertIn(b"decisionUI", body)
        self.assertIn("default-src 'self'", h["Content-Security-Policy"])
        self.assertEqual(call(self.base + "/assets/app.js")[0], 200)
        self.assertEqual(call(self.base + "/../server.py")[0], 404)       # no path traversal
        self.assertEqual(call(self.base + "/%2e%2e/server.py")[0], 404)

    def test_proxy_adds_key_and_hides_it(self):
        st, body, _ = call(self.base + "/proxy/m/v1/models")
        self.assertEqual(st, 200); self.assertIn(b"mock-d3", body)
        st, body, _ = call(self.base + "/api/endpoints")
        self.assertNotIn(b"sekret", body)
        self.assertEqual(json.loads(body), [{"name": "m", "url": f"http://127.0.0.1:{self.mock.server_port}", "key": True, "ext": False}])
        req = {"model": "x", "state": "hello", "questions": {"q": {"type": "choice", "instructions": "?", "criteria": {"a": None, "b": None}}}}
        st, body, _ = call(self.base + "/proxy/m/v1/systemone", json.dumps(req).encode(), {"Content-Type": "application/json"})
        self.assertEqual(st, 200); self.assertIn("choice", json.loads(body)["answers"]["q"])

    def test_proxy_is_not_an_open_relay(self):
        self.assertEqual(call(self.base + "/proxy/nope/v1/models")[0], 404)
        self.assertEqual(call(self.base + "/proxy/m/admin/api/models")[0], 404)         # only whitelisted paths

    def test_origin_checks(self):
        self.assertEqual(call(self.base + "/api/endpoints", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(call(self.base + "/api/endpoints", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(call(self.base + "/proxy/m/v1/systemone", b"{}", {"Origin": "http://evil.example"})[0], 403)

    def test_ssrf_guard(self):
        for u in ("http://127.0.0.1:1/", "http://localhost/", "http://169.254.169.254/latest/meta-data", "http://10.0.0.1/", "file:///etc/passwd", "http://[::1]/"):
            st, body, _ = call(self.base + "/tools/read?url=" + urllib.request.quote(u, safe=""))
            self.assertEqual(st, 400, u)

    def test_convert_text_and_html_without_docs(self):
        st, body, _ = call(self.base + "/tools/convert", b"a,b\n1,2\n", {"X-Filename": "t.csv", "Content-Type": "text/csv"})
        self.assertEqual(json.loads(body)["text"], "a,b\n1,2\n")
        html = b"<html><head><style>x{}</style></head><body><h1>Title</h1><p>Hello <b>world</b></p><script>bad()</script></body></html>"
        st, body, _ = call(self.base + "/tools/convert", html, {"X-Filename": "p.html", "Content-Type": "text/html"})
        t = json.loads(body)["text"]
        self.assertIn("Title", t); self.assertIn("Hello world", t); self.assertNotIn("bad()", t)
        st, body, _ = call(self.base + "/tools/convert", b"%PDF-1.4", {"X-Filename": "a.pdf", "Content-Type": "application/pdf"})
        self.assertEqual(st, 415); self.assertIn("converter", json.loads(body)["error"]["message"])

    def test_search_not_configured(self):
        self.assertEqual(call(self.base + "/tools/search?q=x")[0], 501)

    def test_tools_with_fake_docs_and_search(self):
        class Docs(mock_systemone.H):
            def do_PUT(s):
                n = int(s.headers["Content-Length"]); s.rfile.read(n)
                assert s.headers["X-Filename"] == "r.pdf" and s.headers["Authorization"] == "Bearer dk"
                s._s(200, [{"page_content": "page one"}, {"page_content": "page two"}])
        class Search(mock_systemone.H):
            def do_GET(s):
                s._s(200, {"results": [{"title": "T", "url": "https://a.example/x", "content": "snip"}, {"title": "dup", "url": "https://a.example/x"}]})
        d, sr = serve(Docs, key=None, cors=False), serve(Search, key=None, cors=False)
        server.TOOLS.update(docs=f"http://127.0.0.1:{d.server_port}", docs_key="dk", search=f"http://127.0.0.1:{sr.server_port}")
        try:
            st, body, _ = call(self.base + "/tools/convert", b"%PDF", {"X-Filename": "r.pdf", "Content-Type": "application/pdf"})
            self.assertEqual(json.loads(body), {"text": "page one\n\npage two", "parts": 2})
            st, body, _ = call(self.base + "/tools/search?q=hello")
            self.assertEqual(json.loads(body), [{"title": "T", "url": "https://a.example/x", "snippet": "snip", "engine": None}])
        finally:
            server.TOOLS.update(docs=None, docs_key=None, search=None)

    def test_history_roundtrip(self):
        server.HISTORY["db"] = os.path.join(tempfile.mkdtemp(), "sub", "h.db")           # created on first use
        try:
            self.assertEqual(json.loads(call(self.base + "/api/tools")[1])["history"], True)
            self.assertEqual(json.loads(call(self.base + "/api/history")[1]), [])
            row = {"t": 1000, "endpoint": "m", "model": "d3", "ms": 12, "title": "Refund please", "brief": "team: returns",
                   "request": {"state": "x", "questions": {}}, "response": {"answers": {"team": {"type": "choice"}}}}
            st, body, _ = call(self.base + "/api/history", json.dumps(row).encode(), {"Content-Type": "application/json"})
            rid = json.loads(body)["id"]
            call(self.base + "/api/history", json.dumps({**row, "t": 2000, "title": "Second"}).encode(), {"Content-Type": "application/json"})
            rows = json.loads(call(self.base + "/api/history")[1])
            self.assertEqual([r["title"] for r in rows], ["Second", "Refund please"])               # newest first
            self.assertNotIn("request", rows[0])                                                      # the list is light
            self.assertEqual([r["title"] for r in json.loads(call(self.base + "/api/history?q=refund")[1])], ["Refund please"])
            full = json.loads(call(f"{self.base}/api/history/{rid}")[1])
            self.assertEqual(full["request"]["state"], "x"); self.assertEqual(full["response"]["answers"]["team"]["type"], "choice")
            untitled = {**row, "t": 3000, "title": "Untitled", "brief": "q1: yes",
                        "request": {"state": "", "images": ["data:x"], "questions": {"q1": {"type": "noul", "instructions": "Is there a ship?"}}}}
            call(self.base + "/api/history", json.dumps(untitled).encode(), {"Content-Type": "application/json"})
            self.assertEqual(json.loads(call(self.base + "/api/history")[1])[0]["title"], "Is there a ship?")   # old untitled rows are retitled
            self.assertEqual(call(self.base + "/api/history", b"{}", {"Content-Type": "application/json"})[0], 400)
            self.assertEqual(call(self.base + "/api/history/abc")[0], 404)
            self.assertEqual(call(f"{self.base}/api/history/{rid}", method="DELETE")[0], 200)
            self.assertEqual(call(f"{self.base}/api/history/{rid}")[0], 404)
            self.assertEqual(call(self.base + "/api/history", headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(call(self.base + "/api/history", method="DELETE", headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(call(self.base + "/api/history", method="DELETE")[0], 200)
            self.assertEqual(json.loads(call(self.base + "/api/history")[1]), [])
        finally:
            server.HISTORY["db"] = None

    def test_history_off(self):
        self.assertEqual(call(self.base + "/api/history")[0], 501)
        self.assertEqual(json.loads(call(self.base + "/api/tools")[1])["history"], False)


class SSRF(unittest.TestCase):
    def test_non_global_addresses_refused(self):
        for h in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "100.100.100.100",
                  "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1", "0.0.0.0", "224.0.0.1"):
            self.assertEqual(server.public_ips(h), [], h)

    def test_global_address_allowed(self):
        self.assertEqual(server.public_ips("8.8.8.8"), ["8.8.8.8"])

    def test_fetch_refuses_private_and_odd_schemes(self):
        for u in ("http://100.100.100.100/", "http://127.0.0.1:1/", "http://[::ffff:7f00:1]/", "file:///etc/passwd", "ftp://8.8.8.8/"):
            with self.assertRaises(ValueError, msg=u):
                server.fetch_public(u)

    def test_redirect_to_private_refused(self):
        class R(server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302); self.send_header("Location", "http://100.100.100.100/"); self.end_headers()
            def log_message(self, *a): pass
        srv = serve(R)
        orig = server.public_ips
        # the test redirector itself is on loopback: allow only it, to prove the *next* hop is checked
        server.public_ips = lambda h, port=None: ["127.0.0.1"] if port == srv.server_port else orig(h, port)
        try:
            with self.assertRaises(ValueError):
                server.fetch_public(f"http://localhost:{srv.server_port}/")
        finally:
            server.public_ips = orig
            srv.shutdown()


class Accounts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        server.HISTORY["db"] = os.path.join(cls.tmp, "h.db")
        server.db().close()
        cls.a = server.accounts.Auth(server.HISTORY["db"])
        cls.srv = serve(server.Handler, allow_any_host=False, auth=cls.a, public_origin=None, client_ip_header=None)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        server.ENDPOINTS.clear(); server.TOOLS.update(docs=None, docs_key=None, search=None)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        server.HISTORY["db"] = None

    def req(self, path, body=None, cookie=None, method=None, x=True):
        h = {"Content-Type": "application/json"}
        if x: h["X-DUI"] = "1"
        if cookie: h["Cookie"] = cookie
        return call(self.base + path, json.dumps(body).encode() if body is not None else None, h, method)

    def test_flow(self):
        self.assertEqual(self.req("/api/history")[0], 200)                       # accounts off until a user exists
        server.db().execute("INSERT INTO runs (user_id,t,title,request,response) VALUES (0,1,'old','{}','{}')").connection.commit()
        self.a.add("Ann", "correct horse battery", "admin")                      # adopts the old row
        self.a.add("bob", "another long password")
        self.assertEqual(self.req("/api/history")[0], 401)
        self.assertEqual(self.req("/api/tools")[0], 401)
        self.assertEqual(self.req("/tools/read?url=http://127.0.0.1/")[0], 401)
        self.assertEqual(self.req("/health")[0], 200)
        self.assertEqual(self.req("/")[0], 200)                                  # the app itself loads so it can show the login
        self.assertEqual(self.req("/api/auth/login", {"name": "ann", "password": "nope-nope-nope"})[0], 401)
        self.assertEqual(self.req("/api/auth/login", {"name": "ann", "password": "correct horse battery"}, x=False)[0], 403)
        st, _, hd = self.req("/api/auth/login", {"name": "ANN", "password": "correct horse battery"})
        self.assertEqual(st, 200)
        sc = hd["Set-Cookie"]
        self.assertIn("HttpOnly", sc); self.assertIn("SameSite=Strict", sc)
        ann = sc.split(";")[0]
        self.assertEqual(len(json.loads(self.req("/api/history", cookie=ann)[1])), 1)       # the adopted row
        rid = json.loads(self.req("/api/history", {"request": {"state": "x"}, "response": {}}, ann)[1])["id"]
        self.assertEqual(self.req("/api/history", {"request": {"state": "y"}, "response": {}}, ann, x=False)[0], 403)   # no CSRF header
        bob = self.req("/api/auth/login", {"name": "bob", "password": "another long password"})[2]["Set-Cookie"].split(";")[0]
        self.assertEqual(json.loads(self.req("/api/history", cookie=bob)[1]), [])            # bob sees none of ann's
        self.assertEqual(self.req(f"/api/history/{rid}", cookie=bob)[0], 404)
        self.assertEqual(self.req(f"/api/history/{rid}", cookie=bob, method="DELETE")[0], 200)
        self.assertEqual(self.req(f"/api/history/{rid}", cookie=ann)[0], 200)                # bob's delete did nothing
        self.assertEqual(self.req("/api/history", cookie=bob, method="DELETE")[0], 200)
        self.assertEqual(len(json.loads(self.req("/api/history", cookie=ann)[1])), 2)        # nor did clearing his own
        self.assertEqual(json.loads(self.req("/api/auth/me", cookie=ann)[1])["user"]["name"], "ann")
        self.assertEqual(self.req("/api/auth/password", {"old": "wrong wrong wrong", "new": "brand new long pass"}, ann)[0], 403)
        self.assertEqual(self.req("/api/auth/password", {"old": "correct horse battery", "new": "short"}, ann)[0], 400)
        self.assertEqual(self.req("/api/auth/password", {"old": "correct horse battery", "new": "brand new long pass"}, ann)[0], 200)
        self.assertEqual(self.req("/api/history", cookie=ann)[0], 200)                       # this session survives
        self.a.set_password("ann", "yet another long pass")                                   # a reset signs everything out
        self.assertEqual(self.req("/api/history", cookie=ann)[0], 401)
        self.req("/api/auth/logout", {}, bob)
        self.assertEqual(self.req("/api/history", cookie=bob)[0], 401)

    def test_forged_cookie_and_backoff(self):
        self.a.add("carl", "carl has a long password") if "carl" not in [u["name"] for u in self.a.users()] else None
        self.assertEqual(self.req("/api/history", cookie="dui=" + "a" * 43)[0], 401)
        for _ in range(server.accounts.FREE_FAILS + 1):
            self.req("/api/auth/login", {"name": "carl", "password": "wrong wrong wrong"})
        st, _, hd = self.req("/api/auth/login", {"name": "carl", "password": "carl has a long password"})
        self.assertEqual(st, 429)                                                            # even the right password waits
        self.assertIn("Retry-After", hd)

    def test_sso_mode_has_no_password_login_and_legacy_history_is_not_inherited(self):
        a = server.accounts.Auth(server.HISTORY["db"])
        a.sso = True
        srv = serve(server.Handler, allow_any_host=False, auth=a, public_origin=None, client_ip_header=None, oidc=object(), oidc_admin_group=None)
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            self.assertEqual(call(base + "/api/auth/login", json.dumps({"name": "ann", "password": "correct horse battery"}).encode(),
                                  {"X-DUI": "1", "Content-Type": "application/json"})[0], 404)
            self.assertEqual(call(base + "/api/auth/password", b"{}", {"X-DUI": "1", "Content-Type": "application/json"})[0], 404)
        finally:
            srv.shutdown()
        con = server.db()
        con.execute("DELETE FROM users WHERE sub IS NOT NULL"); con.execute("INSERT INTO runs (user_id,t,title,request,response) VALUES (0,2,'legacy','{}','{}')"); con.commit(); con.close()
        u = a.upsert_sso("sub-new", "newcomer", "New", False)
        con = server.db()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM runs WHERE user_id=?", (u["id"],)).fetchone()[0], 0)       # not inherited
        con.close()
        self.assertGreaterEqual(a.adopt_legacy("newcomer"), 1)                                                        # only on purpose

    def test_password_rules(self):
        with self.assertRaises(ValueError):
            self.a.add("dave", "short")
        with self.assertRaises(ValueError):
            self.a.add("Bad Name!", "long enough password")


if __name__ == "__main__":
    unittest.main()
