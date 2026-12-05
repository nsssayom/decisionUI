#!/usr/bin/env python3
"""decisionUI server — serves the web app and (optionally) proxies System One requests to configured endpoints.

    python3 server.py [--host 127.0.0.1] [--port 8890]
                      [--endpoint NAME=URL ...] [--key NAME=SECRET | NAME=@/path/to/keyfile ...]

Standard library only. The browser never sees proxied endpoints' API keys; endpoints given here are the only
ones the proxy will talk to (no open relay). The app can also call any CORS-enabled endpoint directly from the
browser (added in its Endpoints dialog); then this server only hosts the static files.

  GET  /                       the app
  GET  /api/endpoints          [{name, url, key: bool, ext: bool}] configured for proxying (ext: starts with Extensions on)
  *    /proxy/<name>/<path>    forwarded to <url>/<path> with the endpoint's key (GET /v1/models, POST /v1/systemone, ...)
  GET  /api/tools              {convert, search, read}: which context tools are available
  POST /tools/convert          raw file bytes (X-Filename, Content-Type) → {text, parts}; --docs converter, or built-in for text
  GET  /tools/search?q=&n=     web search through --search (a SearXNG base URL) → [{title, url, snippet}]
  GET  /tools/read?url=        fetch a public web page / file and convert it to text (private addresses are refused)
  GET  /health                 liveness
  GET/POST/DELETE /api/history[/<id>]   past questions and answers, kept in SQLite (--db)

--docs URL [--docs-key KEY|@FILE]   a document converter speaking `PUT /process` (raw bytes + X-Filename → [{page_content}])
--search URL                        a SearXNG instance with the JSON format enabled
--db FILE                           history database (default ~/.local/share/decisionui/history.db; `--db ''` turns history off)
"""
import argparse, html, html.parser, http.client, http.cookies, ipaddress, json, mimetypes, os, socket, sqlite3, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))      # python -I (isolated) does not add the script's folder
import auth as accounts
import oidc as oidc_mod
import urllib.parse
from urllib.parse import quote, unquote, urljoin, urlsplit

WEB = Path(os.environ.get("DECISIONUI_DIST") or Path(__file__).resolve().parent.parent / "dist")
MAX_BODY = 256 * 2**20                  # videos arrive as base64 data URLs
ALLOWED_PATHS = ("v1/systemone", "v1/models", "health")
CSP = ("default-src 'self'; img-src 'self' data: blob: https: http:; media-src 'self' blob: data: https: http:; "
       "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self' http: https:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'")
ENDPOINTS = {}                           # name -> {"url": str, "key": str|None}
TOOLS = {"docs": None, "docs_key": None, "search": None}
LOCKS = {}
HISTORY = {"db": None}                   # path of the SQLite file, or None when history is off
HISTORY_KEEP = 500                       # newest rows kept
MAX_ROW = 64 * 2**20
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/x-yaml", "application/toml",
              "application/javascript", "application/x-sh")
TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ".log", ".ini",
            ".py", ".js", ".ts", ".tsx", ".jsx", ".c", ".h", ".cpp", ".go", ".rs", ".java", ".sh", ".sql", ".html", ".css", ".rst"}
MAX_FILE = 64 * 2**20


class _Text(html.parser.HTMLParser):
    """Minimal readable-text extractor for the no-converter fallback."""
    SKIP = {"script", "style", "noscript", "svg", "head", "template"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(raw):
    p = _Text(); p.feed(raw)
    lines = [" ".join(l.split()) for l in "".join(p.out).splitlines()]
    out, blank = [], 0
    for l in lines:
        blank = 0 if l else blank + 1
        if l or blank == 1:
            out.append(l)
    return "\n".join(out).strip()


def _unwrap(ip):
    """The IPv4 address hidden inside an IPv4-mapped (::ffff:a.b.c.d) or NAT64 (64:ff9b::/96) address, else ip itself."""
    if ip.version == 6:
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def public_ips(host, port=None):
    """Every address the host resolves to, or [] when any of them is not globally routable. is_global also rejects
    carrier-grade NAT (100.64/10, which Tailscale uses), where is_private does not."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    ips = [ipaddress.ip_address(sa[0].split("%")[0]) for *_, sa in infos]
    if not ips or not all(_unwrap(ip).is_global and not ip.is_multicast for ip in ips):
        return []
    return [str(ip) for ip in ips]


def public_host(host):
    return bool(public_ips(host))


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to an address that was already checked, so a second DNS lookup can't swap in a private one."""
    ip = None

    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    ip = None

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)     # SNI and certificate check use the name


EGRESS = {"proxy": None}                 # (host, port) of a forward proxy that does the address checks (--egress-proxy)


def fetch_public(url, limit=MAX_FILE, timeout=25, hops=5):
    """GET a public http(s) URL. Every hop (the first request and each redirect) resolves the name once, checks the
    addresses, and connects to the one it checked. With --egress-proxy the proxy does exactly that (this process may not
    even have a network of its own), and only the syntax is checked here."""
    for _ in range(hops + 1):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("only public http(s) URLs can be read")
        port = u.port or (443 if u.scheme == "https" else 80)
        target = (u.path or "/") + (f"?{u.query}" if u.query else "")
        if EGRESS["proxy"]:
            ph, pp = EGRESS["proxy"]
            if u.scheme == "https":
                conn = http.client.HTTPSConnection(ph, pp, timeout=timeout)
                conn.set_tunnel(u.hostname, port)                  # CONNECT through the proxy, then TLS to the real name
            else:
                conn, target = http.client.HTTPConnection(ph, pp, timeout=timeout), url
        else:
            ips = public_ips(u.hostname, port)
            if not ips:
                raise ValueError("only public http(s) URLs can be read")
            conn = (_PinnedHTTPS if u.scheme == "https" else _PinnedHTTP)(u.hostname, port, timeout=timeout)
            conn.ip = ips[0]
        try:
            try:
                conn.request("GET", target,
                             headers={"User-Agent": "Mozilla/5.0 (decisionUI)", "Accept": "*/*", "Accept-Encoding": "identity"})
            except OSError as e:
                if EGRESS["proxy"] and "Tunnel connection failed: 403" in str(e):
                    raise ValueError("only public http(s) URLs can be read")           # the proxy refused the address
                raise
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
                url = urljoin(url, r.getheader("Location"))
                continue
            if EGRESS["proxy"] and r.status == 403 and not r.getheader("Content-Type"):
                raise ValueError("only public http(s) URLs can be read")          # the proxy refused the address
            if r.status >= 400:
                raise ValueError(f"the page answered HTTP {r.status}")
            data = r.read(limit + 1)
            if len(data) > limit:
                raise ValueError("file too large")
            return data, (r.headers.get_content_type() or "application/octet-stream"), (r.headers.get_content_charset() or "utf-8")
        finally:
            conn.close()
    raise ValueError("too many redirects")


def convert_bytes(data, name, mime):
    """bytes → {"text", "parts"} via the --docs converter; text-like files and HTML are handled without it."""
    ext = os.path.splitext(name)[1].lower()
    texty = mime.startswith(TEXT_TYPES) or ext in TEXT_EXT
    if TOOLS["docs"] and not (texty and ext != ".html" and mime != "text/html"):
        req = urllib.request.Request(TOOLS["docs"].rstrip("/") + "/process", data=data, method="PUT",
                                     headers={"Content-Type": mime or "application/octet-stream", "X-Filename": quote(name)})
        if TOOLS["docs_key"]:
            req.add_header("Authorization", f"Bearer {TOOLS['docs_key']}")
        with urllib.request.urlopen(req, timeout=900) as r:
            parts = json.loads(r.read())
        return {"text": "\n\n".join(p.get("page_content", "") for p in parts).strip(), "parts": len(parts)}
    if mime == "text/html" or ext in (".html", ".htm"):
        return {"text": html_to_text(data.decode("utf-8", "replace")), "parts": 1}
    if texty:
        return {"text": data.decode("utf-8", "replace"), "parts": 1}
    raise ValueError(f"no document converter is configured for {mime or ext or 'this file type'} (start the server with --docs URL)")


def load_key(spec):
    if spec and spec.startswith("@"):
        return Path(spec[1:]).expanduser().read_text().strip()
    return spec


def title_of(req):
    """Mirror of titleOf() in src/lib/history.ts: the input, else the first question, else what was attached."""
    flat = lambda v: " ".join((v if isinstance(v, str) else "" if v is None else json.dumps(v)).split())
    asked = next((t for t in (flat(q.get("instructions")) for q in (req.get("questions") or {}).values() if isinstance(q, dict)) if t), "")
    kind = "Video" if req.get("videos") else "Image" if req.get("images") or req.get("assets") else ""
    return (flat(req.get("state")) or asked or kind or "Untitled")[:120]


def db():
    """One short-lived connection per call: the server is threaded and SQLite connections are not shared."""
    path = Path(HISTORY["db"])
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER NOT NULL, endpoint TEXT, model TEXT, ms INTEGER,
        title TEXT, brief TEXT, media_cut INTEGER DEFAULT 0, request TEXT NOT NULL, response TEXT NOT NULL)""")
    if "user_id" not in {r[1] for r in con.execute("PRAGMA table_info(runs)")}:      # rows made before accounts belong to user 0
        con.execute("ALTER TABLE runs ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
        con.execute("CREATE INDEX IF NOT EXISTS runs_user ON runs (user_id, t)")
    for rid, req in con.execute("SELECT id, request FROM runs WHERE title IN ('', 'Untitled')").fetchall():     # older rows saved without a title
        with con:
            con.execute("UPDATE runs SET title=? WHERE id=?", (title_of(json.loads(req)), rid))
    return con


def history_list(uid, q=""):
    with db() as con:
        like = f"%{q.replace('%', '').replace('_', '')}%"
        rows = con.execute("SELECT id, t, endpoint, model, ms, title, brief, media_cut FROM runs "
                           "WHERE user_id=? AND (?='%%' OR title LIKE ? OR brief LIKE ?) ORDER BY t DESC, id DESC LIMIT 200", (uid, like, like, like)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def history_get(uid, rid):
    with db() as con:
        r = con.execute("SELECT * FROM runs WHERE id=? AND user_id=?", (rid, uid)).fetchone()
    con.close()
    if not r:
        return None
    d = dict(r)
    d["request"], d["response"] = json.loads(d["request"]), json.loads(d["response"])
    return d


def history_add(uid, d):
    req, resp = d.get("request"), d.get("response")
    if not isinstance(req, dict) or not isinstance(resp, dict):
        raise ValueError("request and response must be objects")
    with db() as con:
        cur = con.execute("INSERT INTO runs (user_id, t, endpoint, model, ms, title, brief, media_cut, request, response) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (uid, int(d.get("t") or time.time() * 1000), str(d.get("endpoint") or "")[:200], str(d.get("model") or "")[:200],
                           int(d.get("ms") or 0), str(d.get("title") or "")[:300], str(d.get("brief") or "")[:300], int(bool(d.get("mediaCut"))),
                           json.dumps(req), json.dumps(resp)))
        con.execute("DELETE FROM runs WHERE user_id=? AND id NOT IN (SELECT id FROM runs WHERE user_id=? ORDER BY t DESC, id DESC LIMIT ?)", (uid, uid, HISTORY_KEEP))
        rid = cur.lastrowid
    con.close()
    return rid


def history_delete(uid, rid=None):
    con = db()
    with con:
        con.execute("DELETE FROM runs WHERE id=? AND user_id=?", (rid, uid)) if rid is not None else con.execute("DELETE FROM runs WHERE user_id=?", (uid,))
    if rid is None:
        con.execute("VACUUM")                     # give the space of a cleared history back (it keeps everyone's rows)
    con.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "decisionui"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # -- helpers
    def _send(self, code, body=b"", ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _err(self, code, msg):
        self.close_connection = True            # the request body may be unread
        self._send(code, json.dumps({"error": {"message": msg}}))

    def _same_site(self):
        """Known host + no foreign Origin: blocks DNS rebinding and cross-site requests against proxied keys.
        Known = loopback, or the --public-origin host (whose Origin must then match exactly), or anything with --allow-any-host."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        origin = self.headers.get("Origin")
        po = getattr(self.server, "public_origin", None)
        if po and host == urlsplit(po).hostname:
            return origin is None or origin == po
        ok_host = host in ("127.0.0.1", "localhost", "::1") or self.server.allow_any_host
        return ok_host and (origin is None or urlsplit(origin).hostname == host)

    # -- accounts
    def _cookie_name(self):
        return "__Host-dui" if (getattr(self.server, "public_origin", None) or "").startswith("https://") else "dui"

    def _token(self):
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return None
        m = jar.get(self._cookie_name())
        return m.value if m else None

    def _ip(self):
        ip = self.client_address[0]
        hdr = getattr(self.server, "client_ip_header", None)
        if hdr and ip in ("127.0.0.1", "::1"):                  # only a proxy on this machine may say who the client is
            try:
                return str(ipaddress.ip_address((self.headers.get(hdr) or "").strip()))
            except ValueError:
                pass
        return ip

    def _set_cookie(self, token, max_age):
        secure = "; Secure" if self._cookie_name().startswith("__Host-") else ""
        same = "Lax" if getattr(self.server, "oidc", None) else "Strict"      # Lax: the return from the identity provider is a cross-site navigation
        return {"Set-Cookie": f"{self._cookie_name()}={token}; Path=/; HttpOnly; SameSite={same}; Max-Age={max_age}{secure}"}

    def _who(self):
        """The signed-in user, {'id': 0} when accounts are off, or None (a 401 has been sent)."""
        a = getattr(self.server, "auth", None)
        if not a or not a.enabled():
            return {"id": 0, "name": "", "role": "admin", "token": None}
        if self.command not in ("GET", "HEAD") and self.headers.get("X-DUI") != "1":    # a cross-site page can't add this header
            self._err(403, "forbidden")
            return None
        u = a.session(self._token())
        if not u:
            self._err(401, "sign in required")
        return u

    def _sso_routes(self, path):
        o, a = self.server.oidc, self.server.auth
        q = urllib.parse.parse_qs(urlsplit(self.path).query)
        try:
            if path == "/auth/login":
                return self._send(302, b"", extra={"Location": o.begin((q.get("next") or ["/"])[0], (q.get("step_up") or [""])[0] == "1")})
            if path == "/auth/callback":
                if q.get("error") or not q.get("code"):
                    raise oidc_mod.OIDCError("sign-in was cancelled")
                claims, nxt = o.finish(q["code"][0], (q.get("state") or [""])[0])
                admin = self.server.oidc_admin_group in (claims.get("groups") or []) if self.server.oidc_admin_group else False
                u = a.upsert_sso(claims["sub"], claims.get("preferred_username") or claims.get("name"), claims.get("name"), admin)
                return self._send(302, b"", extra={"Location": nxt, **self._set_cookie(a.create_session(u["id"]), a.absolute)})
        except oidc_mod.OIDCError as e:
            return self._send(403, f"<!doctype html><meta charset=utf-8><title>Sign-in</title><p>{html.escape(str(e))}. <a href='/'>Back</a>", "text/html; charset=utf-8")
        except Exception as e:
            return self._err(502, f"the identity provider could not be reached ({type(e).__name__})")
        return self._err(404, "not found")

    def _auth_routes(self, method, path):
        a = getattr(self.server, "auth", None)
        if not a:
            return self._err(404, "not found")
        on = a.enabled()
        if path == "/api/auth/me" and method == "GET":
            u = a.session(self._token()) if on else None
            return self._send(200, json.dumps({"auth": on, "sso": bool(getattr(self.server, "oidc", None)), "user": {"name": u["name"], "role": u["role"]} if u else None}))
        if self.headers.get("X-DUI") != "1":
            return self._err(403, "forbidden")
        n = int(self.headers.get("Content-Length") or 0)
        if method != "POST" or not 0 < n <= 4096:
            return self._err(400, "bad request")
        try:
            body = json.loads(self.rfile.read(n))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._err(400, "bad request")
        if getattr(self.server, "oidc", None) and path in ("/api/auth/login", "/api/auth/password"):
            return self._err(404, "not found")             # people sign in through the provider; leftover built-in accounts must not
        if path == "/api/auth/login":
            try:
                token, u = a.login(body.get("name"), body.get("password"), self._ip())
            except PermissionError as e:
                return self._err(401, str(e))
            except RuntimeError as e:
                return self._send(429, json.dumps({"error": {"message": f"too many attempts; try again in {e} s"}}), extra={"Retry-After": str(e)})
            return self._send(200, json.dumps({"user": {"name": u["name"], "role": u["role"]}}), extra=self._set_cookie(token, accounts.ABSOLUTE))
        u = a.session(self._token())
        if not u:
            return self._err(401, "sign in required")
        if path == "/api/auth/logout":
            a.logout(self._token())
            return self._send(200, '{"ok":true}', extra=self._set_cookie("", 0))
        if path == "/api/auth/password":
            try:
                a.change_password(u, str(body.get("old") or ""), str(body.get("new") or ""))
            except PermissionError as e:
                return self._err(403, str(e))
            except ValueError as e:
                return self._err(400, str(e))
            return self._send(200, '{"ok":true}')
        return self._err(404, "not found")

    # -- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, '{"ok":true}')
        if not self._same_site():
            return self._err(403, "forbidden")
        path = urlsplit(self.path).path
        if path.startswith("/auth/") and getattr(self.server, "oidc", None):
            return self._sso_routes(path)
        if path.startswith("/api/auth/"):
            return self._auth_routes("GET", path)
        user = None
        if path == "/api/tools" or path in ("/tools/search", "/tools/read", "/api/endpoints") or path.startswith(("/proxy/", "/api/history")):
            user = self._who()
            if not user:
                return
        if path == "/api/tools":
            return self._send(200, json.dumps({"convert": True, "convertAll": bool(TOOLS["docs"]), "search": bool(TOOLS["search"]), "read": True, "history": bool(HISTORY["db"])}))
        if path == "/tools/search":
            return self._search(parts_q=urlsplit(self.path).query)
        if path == "/tools/read":
            return self._read(urlsplit(self.path).query)
        if path == "/api/endpoints":
            return self._send(200, json.dumps([{"name": n, "url": e["url"], "key": bool(e["key"]), "ext": e.get("ext", False)}
                                               for n, e in ENDPOINTS.items()]))
        if path.startswith("/proxy/"):
            return self._proxy("GET")
        if path.startswith("/api/history"):
            return self._history("GET", path, user)
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (WEB / rel).resolve()
        if WEB not in f.parents or not f.is_file():
            return self._err(404, "not found")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if f.suffix == ".js":
            ctype = "text/javascript"
        self._send(200, f.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))

    def do_POST(self):
        if not self._same_site():
            return self._err(403, "forbidden")
        path = urlsplit(self.path).path
        if path.startswith("/api/auth/"):
            return self._auth_routes("POST", path)
        if path in ("/tools/convert", "/api/history") or path.startswith("/proxy/"):
            user = self._who()
            if not user:
                return
            if path == "/tools/convert":
                return self._convert()
            if path == "/api/history":
                return self._history("POST", path, user)
            return self._proxy("POST")
        self._err(404, "not found")

    def do_DELETE(self):
        if not self._same_site():
            return self._err(403, "forbidden")
        path = urlsplit(self.path).path
        if path.startswith("/api/history"):
            user = self._who()
            if not user:
                return
            return self._history("DELETE", path, user)
        self._err(404, "not found")

    def _history(self, method, path, user):
        if not HISTORY["db"]:
            return self._err(501, "history is off (start the server with --db FILE)")
        rid = path[len("/api/history"):].strip("/")
        if rid and not rid.isdigit():
            return self._err(404, "not found")
        try:
            if method == "GET" and not rid:
                from urllib.parse import parse_qs
                return self._send(200, json.dumps(history_list(user["id"], (parse_qs(urlsplit(self.path).query).get("q") or [""])[0].strip())))
            if method == "GET":
                row = history_get(user["id"], int(rid))
                return self._send(200, json.dumps(row)) if row else self._err(404, "not found")
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > MAX_ROW:
                    return self._err(413, "bad body size")
                return self._send(200, json.dumps({"id": history_add(user["id"], json.loads(self.rfile.read(n)))}))
            history_delete(user["id"], int(rid) if rid else None)
            return self._send(200, '{"ok":true}')
        except (ValueError, json.JSONDecodeError) as e:
            return self._err(400, str(e))
        except sqlite3.Error as e:
            return self._err(500, f"history database error: {e}")

    def _convert(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_FILE:
            return self._err(413, "bad file size")
        data = self.rfile.read(n)
        name = unquote(self.headers.get("X-Filename") or "upload")
        mime = (self.headers.get("Content-Type") or "").split(";")[0]
        try:
            return self._send(200, json.dumps(convert_bytes(data, name, mime)))
        except ValueError as e:
            return self._err(415, str(e))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
                msg = body.get("error") if isinstance(body, dict) else None
                msg = msg.get("message") if isinstance(msg, dict) else msg
            except Exception:
                msg = None
            return self._err(422 if e.code == 422 else 502, msg or f"conversion failed (HTTP {e.code})")
        except Exception as e:
            return self._err(502, f"conversion failed: {e}")

    def _search(self, parts_q):
        from urllib.parse import parse_qs
        q = (parse_qs(parts_q).get("q") or [""])[0].strip()
        n = min(int((parse_qs(parts_q).get("n") or ["8"])[0]), 20)
        if not TOOLS["search"]:
            return self._err(501, "web search is not configured (start the server with --search URL)")
        if not q:
            return self._err(400, "empty query")
        try:
            with urllib.request.urlopen(f"{TOOLS['search'].rstrip('/')}/search?format=json&q={quote(q)}", timeout=20) as r:
                res = json.loads(r.read()).get("results", [])
        except Exception as e:
            return self._err(502, f"search failed: {e}")
        seen, out = set(), []
        for it in res:
            u = it.get("url")
            if u and u not in seen:
                seen.add(u); out.append({"title": it.get("title") or u, "url": u, "snippet": it.get("content") or "", "engine": it.get("engine")})
            if len(out) >= n:
                break
        return self._send(200, json.dumps(out))

    def _read(self, query):
        from urllib.parse import parse_qs
        url = (parse_qs(query).get("url") or [""])[0].strip()
        try:
            data, mime, _ = fetch_public(url)
            name = os.path.basename(urlsplit(url).path) or "page.html"
            if mime == "text/html" and "." not in name:
                name += ".html"
            res = convert_bytes(data, name, mime)
            return self._send(200, json.dumps({**res, "title": name, "mime": mime, "url": url}))
        except ValueError as e:
            return self._err(400 if "public" in str(e) or "large" in str(e) else 415, str(e))
        except Exception as e:
            return self._err(502, f"could not read the page: {e}")

    def _proxy(self, method):
        parts = urlsplit(self.path)
        _, _, name, *rest = parts.path.split("/", 3)
        sub = (rest[0] if rest else "").strip("/")
        ep = ENDPOINTS.get(name)
        if not ep:
            return self._err(404, f"unknown endpoint '{name}'")
        if sub not in ALLOWED_PATHS:
            return self._err(404, "path not proxied")
        body = None
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._err(413, "bad body size")
            body = self.rfile.read(n)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if ep["key"]:
            headers["Authorization"] = f"Bearer {ep['key']}"
        req = urllib.request.Request(f"{ep['url']}/{sub}" + (f"?{parts.query}" if parts.query else ""), data=body,
                                     headers=headers, method=method)
        lock = LOCKS.setdefault(name, threading.Lock())      # most local model servers answer one request at a time
        with lock:
            try:
                with urllib.request.urlopen(req, timeout=900) as r:
                    return self._send(r.status, r.read())
            except urllib.error.HTTPError as e:
                return self._send(e.code, e.read() or b"{}")
            except Exception as e:
                return self._err(502, f"endpoint '{name}' unreachable: {e}")


class Server(ThreadingHTTPServer):
    allow_any_host = False
    daemon_threads = True
    auth = None                 # accounts.Auth once a database is configured
    oidc = None                 # oidc.OIDC when an identity provider signs people in
    oidc_admin_group = None
    public_origin = None        # https://host the browser uses, when behind a proxy
    client_ip_header = None


def main(argv=None):
    ap = argparse.ArgumentParser(description="decisionUI — web UI for System One decision models")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8890)
    ap.add_argument("--endpoint", action="append", default=[], metavar="NAME=URL", help="endpoint to proxy (repeatable)")
    ap.add_argument("--key", action="append", default=[], metavar="NAME=KEY|@FILE", help="API key for an endpoint")
    ap.add_argument("--ext", action="append", default=[], metavar="NAME",
                    help="endpoint known to understand the extensions (box, track, tagged images): they start switched on there")
    ap.add_argument("--docs", metavar="URL", help="document converter base URL (PUT /process)")
    ap.add_argument("--docs-key", metavar="KEY|@FILE", help="bearer token for the converter")
    ap.add_argument("--search", metavar="URL", help="SearXNG base URL (JSON format enabled)")
    ap.add_argument("--db", default=os.environ.get("DECISIONUI_DB", str(Path.home() / ".local/share/decisionui/history.db")),
                    metavar="FILE", help="history database ('' turns history off)")
    ap.add_argument("--allow-any-host", action="store_true", help="accept non-loopback Host headers (when you bind a LAN address)")
    ap.add_argument("--public-origin", metavar="URL", help="the https://host users reach this at behind a proxy: its Origin is trusted, session cookies become Secure")
    ap.add_argument("--client-ip-header", metavar="NAME", help="header a proxy on this machine sets to the real client address (used for login throttling)")
    ap.add_argument("--egress-proxy", metavar="HOST:PORT", help="fetch web pages through this forward proxy (it must refuse private addresses)")
    ap.add_argument("--oidc-issuer", metavar="URL", help="sign in through this OpenID Connect provider (needs --public-origin and --db)")
    ap.add_argument("--oidc-internal", metavar="URL", help="where this server reaches the provider, when different from the issuer (same machine)")
    ap.add_argument("--oidc-client-id", metavar="ID")
    ap.add_argument("--oidc-client-secret", metavar="SECRET|@FILE")
    ap.add_argument("--oidc-groups", metavar="A,B", help="groups allowed in (default: any signed-in user)")
    ap.add_argument("--oidc-admin-group", metavar="NAME", help="members get the admin role")
    ap.add_argument("user", nargs="*", help="account management: user add NAME [--admin] | passwd NAME | rm NAME | disable NAME | enable NAME | list | logout-all")
    a, rest = ap.parse_known_args(argv)
    if a.user and a.user[0] == "user":
        if not a.db:
            sys.exit("accounts need a database (--db FILE)")
        HISTORY["db"] = a.db
        db().close()                                       # makes sure the tables exist
        return accounts.cli(accounts.Auth(a.db), a.user[1:] + rest)
    if a.user or rest:
        ap.error(f"unrecognized arguments: {' '.join(a.user + rest)}")
    keys = dict(k.split("=", 1) for k in a.key)
    for e in a.endpoint:
        name, url = e.split("=", 1)
        ENDPOINTS[name] = {"url": url.rstrip("/"), "key": load_key(keys.get(name)), "ext": name in a.ext}
    HISTORY["db"] = a.db or None
    if a.egress_proxy:
        h, _, pt = a.egress_proxy.rpartition(":")
        EGRESS["proxy"] = (h, int(pt))
    TOOLS.update(docs=a.docs, docs_key=load_key(a.docs_key), search=a.search)
    srv = Server((a.host, a.port), Handler)
    srv.allow_any_host = a.allow_any_host
    srv.public_origin = a.public_origin.rstrip("/") if a.public_origin else None
    srv.client_ip_header = a.client_ip_header
    if HISTORY["db"]:
        db().close()
        srv.auth = accounts.Auth(HISTORY["db"])
    if a.oidc_issuer:
        if not (srv.auth and srv.public_origin and a.oidc_client_id and a.oidc_client_secret):
            sys.exit("--oidc-issuer needs --db, --public-origin, --oidc-client-id and --oidc-client-secret")
        srv.auth.sso = True
        srv.auth.idle, srv.auth.absolute = 3600, 2 * 3600
        srv.oidc_admin_group = a.oidc_admin_group
        srv.oidc = oidc_mod.OIDC(a.oidc_issuer, a.oidc_client_id, load_key(a.oidc_client_secret), srv.public_origin + "/auth/callback",
                                 internal=a.oidc_internal, groups=[g for g in (a.oidc_groups or "").split(",") if g])
    print(f"decisionUI on http://{a.host}:{a.port}  endpoints: {', '.join(ENDPOINTS) or 'none (direct mode only)'}"
          f" · convert: {'docs' if TOOLS['docs'] else 'text only'} · search: {'on' if TOOLS['search'] else 'off'}"
          f" · history: {HISTORY['db'] or 'off'} · accounts: {'on' if srv.auth and srv.auth.enabled() else 'off'}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
