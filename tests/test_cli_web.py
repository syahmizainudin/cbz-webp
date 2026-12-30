"""Tests for the `convert` command and the web console's HTTP API."""

import contextlib
import http.client
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from urllib.parse import quote

from helpers import comic_entries, img_bytes, make_zip

from cbzwebp import __version__, cli
from cbzwebp.jobqueue import CANCELLED, DONE, FAILED, JobQueue
from cbzwebp.web import ConvertAPI, FileBody, UI_HTML, current_client, current_user, serve, serve_convert


def run_cli(*argv):
    """Run the CLI in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as e:  # argparse errors and --version
            code = e.code
    return code, out.getvalue(), err.getvalue()


class TmpDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def files(self):
        return sorted(str(p.relative_to(self.dir)) for p in self.dir.rglob("*") if p.is_file())


class CliTests(TmpDir):
    def test_convert_deletes_zip_and_reports(self):
        make_zip(self.dir / "A.zip", comic_entries())
        (self.dir / "sub").mkdir()
        make_zip(self.dir / "sub" / "B.zip", {"1.jpg": img_bytes("JPEG")})
        code, out, _ = run_cli("convert", str(self.dir), "-q", "70", "-t", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.files(), ["A.cbz", "sub/B.cbz"])
        self.assertIn("2 converted, 0 skipped, 0 failed, 0 cancelled", out)
        self.assertIn("deleted", out)

    def test_keep_flag_keeps_original(self):
        make_zip(self.dir / "A.zip", comic_entries())
        code, _, _ = run_cli("convert", str(self.dir), "--keep")
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), ["A.cbz", "A.zip"])

    def test_dry_run_changes_nothing(self):
        make_zip(self.dir / "A.zip", comic_entries())
        before = (self.dir / "A.zip").read_bytes()
        code, out, _ = run_cli("convert", str(self.dir), "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("1 archive(s) would be queued", out)
        self.assertEqual(self.files(), ["A.zip"])
        self.assertEqual((self.dir / "A.zip").read_bytes(), before)

    def test_no_recursive(self):
        (self.dir / "sub").mkdir()
        make_zip(self.dir / "sub" / "B.zip", {"1.jpg": img_bytes("JPEG")})
        code, out, _ = run_cli("convert", str(self.dir), "--no-recursive")
        self.assertEqual(code, 0)
        self.assertIn("No .zip or .cbz files found", out)

    def test_failure_exit_code_and_original_kept(self):
        make_zip(self.dir / "bad.zip", {"1.jpg": b"broken"})
        code, out, _ = run_cli("convert", str(self.dir))
        self.assertEqual(code, 1)
        self.assertIn("[FAIL 1/1]", out)
        self.assertEqual(self.files(), ["bad.zip"])

    def test_overwrite_flag(self):
        make_zip(self.dir / "A.zip", comic_entries())
        make_zip(self.dir / "A.cbz", {"old.webp": img_bytes("WEBP")})
        old = (self.dir / "A.cbz").read_bytes()
        code, out, _ = run_cli("convert", str(self.dir))
        self.assertIn("already exists", out)
        self.assertEqual((self.dir / "A.cbz").read_bytes(), old)
        # -j 2: A.cbz and A.zip share an output file, so the queue must not run them together.
        code, out, _ = run_cli("convert", str(self.dir), "--overwrite", "-j", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.files(), ["A.cbz"])
        with zipfile.ZipFile(self.dir / "A.cbz") as z:
            self.assertIsNone(z.testzip())
            self.assertIn("001.webp", z.namelist())

    def test_method_flag(self):
        make_zip(self.dir / "A.zip", comic_entries())
        self.assertEqual(run_cli("convert", str(self.dir), "-m", "1")[0], 0)
        self.assertEqual(run_cli("convert", str(self.dir), "-m", "7")[0], 2)

    def test_bad_arguments(self):
        self.assertEqual(run_cli("convert", str(self.dir / "missing"))[0], 2)
        self.assertEqual(run_cli("convert", str(self.dir), "-q", "0")[0], 2)
        self.assertEqual(run_cli("convert", str(self.dir), "-q", "101")[0], 2)
        self.assertEqual(run_cli("convert", str(self.dir), "-j", "0")[0], 2)

    def test_version(self):
        code, out, _ = run_cli("--version")
        self.assertEqual(code, 0)
        self.assertIn(__version__, out)


class WebBase(TmpDir):
    """Starts the console server on a free port."""

    def setUp(self):
        super().setUp()
        self.queue = JobQueue(workers=1, image_threads=2).start()
        self.server = serve_convert(0, self.queue, {"quality": 80})
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.queue.shutdown()
        super().tearDown()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Content-Type": "application/json"} if body is not None else {}
        hdrs.update(headers or {})
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            return resp.status, json.loads(raw)
        except ValueError:
            return resp.status, raw

    def post(self, path, body=None, **kw):
        return self.request("POST", path, {} if body is None else body, **kw)


class WebTests(WebBase):
    def test_page_and_state(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>CBZ WebP Queue</title>", page)
        status, st = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["jobs"], [])
        self.assertEqual(st["defaults"]["quality"], 80)
        self.assertEqual(self.request("GET", "/nope")[0], 404)

    def test_add_runs_job_and_dedups(self):
        make_zip(self.dir / "A.zip", comic_entries())
        self.post("/api/pause", {"paused": True})
        status, r = self.post("/api/add", {"paths": [str(self.dir)], "quality": 60, "method": 2})
        self.assertEqual((status, r), (200, {"added": 1, "duplicates": 0}))
        self.assertEqual(self.post("/api/add", {"paths": [str(self.dir)]})[1], {"added": 0, "duplicates": 1})
        self.post("/api/pause", {"paused": False})
        self.queue.wait_idle()
        job = self.request("GET", "/api/state")[1]["jobs"][0]
        self.assertEqual((job["state"], job["quality"], job["method"], job["name"]), (DONE, 60, 2, "A.zip"))
        self.assertGreater(job["bytes_out"], 0)
        self.assertEqual(self.files(), ["A.cbz"])

    def test_add_validation(self):
        self.assertEqual(self.post("/api/add", {"paths": []})[0], 400)
        self.assertEqual(self.post("/api/add", {"paths": [str(self.dir / "missing")]})[0], 400)
        self.assertEqual(self.post("/api/add", {"paths": [str(self.dir)], "quality": 0})[0], 400)
        self.assertEqual(self.post("/api/add", {"paths": [str(self.dir)], "quality": "x"})[0], 400)
        self.assertEqual(self.post("/api/nope")[0], 404)

    def test_cancel_retry_clear(self):
        make_zip(self.dir / "A.zip", comic_entries())
        self.post("/api/pause", {"paused": True})
        self.post("/api/add", {"paths": [str(self.dir)], "delete_original": False})
        job_id = self.request("GET", "/api/state")[1]["jobs"][0]["id"]
        self.assertEqual(self.post("/api/cancel", {"id": job_id})[1], {"ok": True})
        self.assertEqual(self.request("GET", "/api/state")[1]["jobs"][0]["state"], CANCELLED)
        self.assertEqual(self.post("/api/retry", {"id": job_id})[1], {"ok": True})
        self.post("/api/pause", {"paused": False})
        self.queue.wait_idle()
        self.assertEqual(self.post("/api/clear")[1], {"cleared": 1})
        self.assertEqual(self.request("GET", "/api/state")[1]["jobs"], [])
        self.assertEqual(self.files(), ["A.cbz", "A.zip"])

    def test_cancel_all(self):
        make_zip(self.dir / "A.zip", comic_entries())
        make_zip(self.dir / "B.zip", comic_entries())
        self.post("/api/pause", {"paused": True})
        self.post("/api/add", {"paths": [str(self.dir)]})
        self.assertEqual(self.post("/api/cancel-all")[1], {"cancelled": 2})
        self.assertEqual(self.files(), ["A.zip", "B.zip"])

    def test_failed_job_reported(self):
        make_zip(self.dir / "bad.zip", {"1.jpg": b"broken"})
        self.post("/api/add", {"paths": [str(self.dir)]})
        self.queue.wait_idle()
        job = self.request("GET", "/api/state")[1]["jobs"][0]
        self.assertEqual(job["state"], FAILED)
        self.assertIn("original untouched", job["message"])
        self.assertEqual(self.files(), ["bad.zip"])

    # The console can delete files, so these guards matter.
    def test_rejects_non_json_post(self):
        status, _ = self.request(
            "POST", "/api/clear", b"a=1", {"Content-Type": "application/x-www-form-urlencoded"}
        )
        self.assertEqual(status, 415)

    def test_rejects_cross_origin(self):
        self.assertEqual(self.post("/api/clear", headers={"Origin": "http://evil.example"})[0], 403)
        same = {"Origin": f"http://127.0.0.1:{self.port}"}
        self.assertEqual(self.post("/api/clear", headers=same)[0], 200)

    def test_rejects_foreign_host(self):
        self.assertEqual(self.request("GET", "/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.post("/api/clear", headers={"Host": "evil.example"})[0], 403)


class WebFolderTests(WebBase):
    """The folder picker endpoint."""

    def test_dirs_lists_folders_only(self):
        for d in ("B", "a", ".hidden"):
            (self.dir / d).mkdir()
        make_zip(self.dir / "x.zip", {"1.txt": b"x"})
        (self.dir / "y.cbz").write_bytes(b"")
        (self.dir / "note.txt").write_text("x")
        status, r = self.request("GET", "/api/dirs?path=" + quote(str(self.dir)))
        self.assertEqual(status, 200, r)
        self.assertEqual(r["path"], str(self.dir.resolve()))
        self.assertEqual(r["dirs"], ["a", "B"])
        self.assertEqual(r["files"], 2)
        self.assertEqual(r["parent"], str(self.dir.resolve().parent))
        self.assertEqual(r["shortcuts"][0]["label"], "Home")

    def test_dirs_defaults_to_home_and_rejects_bad_paths(self):
        status, r = self.request("GET", "/api/dirs")
        self.assertEqual((status, r["path"]), (200, str(Path.home().resolve())))
        (self.dir / "f.txt").write_text("x")
        self.assertEqual(self.request("GET", "/api/dirs?path=" + quote(str(self.dir / "f.txt")))[0], 400)
        self.assertEqual(self.request("GET", "/api/dirs?path=" + quote(str(self.dir / "nope")))[0], 400)
        self.assertEqual(self.request("GET", "/api/dirs", headers={"Host": "evil.example"})[0], 403)


class ComposedServerTests(TmpDir):
    """Other tools (harbor) mount more APIs next to the convert one; routing must keep them apart."""

    class EchoAPI:
        def __init__(self):
            self.calls = []

        def state(self):
            return {"echo": len(self.calls)}

        def post(self, action, body):
            if action == "boom":
                raise ValueError("bad input")
            self.calls.append((action, body))
            return 200, {"action": action}

        def get(self, action, query):
            if action == "img":
                return (
                    200,
                    {"Content-Type": "image/webp", "Cache-Control": "private, max-age=60"},
                    b"RIFFxxxx",
                )
            if action == "boom":
                raise ValueError("no such thing")
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"action": action, "q": query}).encode(),
            )

    def setUp(self):
        super().setUp()
        self.queue = JobQueue(workers=1, image_threads=1).start()
        self.echo = self.EchoAPI()
        apis = {"/api/": ConvertAPI(self.queue, {"quality": 80}), "/api/extra/": self.echo}
        self.server = serve(
            0,
            UI_HTML,
            apis,
            allowed_origins={"chrome-extension://abcdefghijklmnop"},
            pages={"/other": b"<title>Other</title>"},
        )
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.queue.shutdown()
        super().tearDown()

    def call(self, method, path, body=None, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if origin:
            headers["Origin"] = origin
        conn.request(
            method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return resp.status, data

    def test_state_is_merged(self):
        status, st = self.call("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["echo"], 0)
        self.assertEqual(st["jobs"], [])

    def test_longest_prefix_wins(self):
        self.assertEqual(self.call("POST", "/api/extra/clear", {}), (200, {"action": "clear"}))
        self.assertEqual(self.echo.calls, [("clear", {})])
        self.assertEqual(self.call("POST", "/api/clear", {}), (200, {"cleared": 0}))
        self.assertEqual(len(self.echo.calls), 1)

    def raw_get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        body, headers = resp.read(), dict(resp.getheaders())
        conn.close()
        return resp.status, headers, body

    def test_get_routed_to_api(self):
        status, headers, body = self.raw_get("/api/extra/list?page=2&page=3&q=x")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"action": "list", "q": {"page": "3", "q": "x"}})
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, headers, body = self.raw_get("/api/extra/img")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/webp", b"RIFFxxxx"))
        self.assertEqual(headers["Cache-Control"], "private, max-age=60")
        self.assertEqual(self.raw_get("/api/extra/boom")[0], 400)
        self.assertEqual(self.raw_get("/api/extra/a/b")[0], 404)
        self.assertEqual(self.raw_get("/api/add")[0], 404)  # ConvertAPI has no get()

    def test_extra_pages_and_framing(self):
        status, headers, body = self.raw_get("/other")
        self.assertEqual((status, body), (200, b"<title>Other</title>"))
        self.assertEqual(headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.raw_get("/")[1]["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.raw_get("/nope")[0], 404)

    def test_allowed_origins(self):
        ok = self.call("POST", "/api/extra/x", {}, origin="chrome-extension://abcdefghijklmnop")
        self.assertEqual(ok[0], 200)
        own = self.call("POST", "/api/extra/x", {}, origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(own[0], 200)
        for bad in (
            "chrome-extension://ponmlkjihgfedcba",  # another extension
            "https://evil.example",
            f"https://127.0.0.1:{self.port}",  # right host, wrong scheme
            "null",
        ):
            with self.subTest(origin=bad):
                self.assertEqual(self.call("POST", "/api/extra/x", {}, origin=bad)[0], 403)
        self.assertEqual(len(self.echo.calls), 2)

    def test_api_errors_and_unknown_paths(self):
        self.assertEqual(self.call("POST", "/api/extra/boom", {}), (400, {"error": "bad input"}))
        self.assertEqual(self.call("POST", "/api/extra/a/b", {})[0], 404)
        self.assertEqual(self.call("POST", "/nope", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/clear", [1, 2])[0], 400)


class AuthServerTests(TmpDir):
    """With ``auth``, the server asks it who each request is from and refuses the signed-out."""

    class FakeAuth:
        login_path = "/login"

        def public(self, method, path):
            return (method, path) in {("GET", "/login"), ("POST", "/api/me/login")}

        def user(self, headers):
            return {"t1": "ann", "t2": "bo"}.get(headers.get("X-Token", ""))

        def allows(self, user, method, path):
            return not (user == "bo" and path == "/api/dirs")  # bo may not browse folders

    class MeAPI:
        def __init__(self):
            self.seen = []

        def state(self):
            return {"me": current_user()}

        def post(self, action, body):
            self.seen.append(current_user())
            if action == "login":
                return 200, {"ok": True}, {"Set-Cookie": "s=1; HttpOnly"}
            return 200, {"user": current_user()}

        def get(self, action, query):
            return 200, {"Content-Type": "application/json"}, json.dumps({"user": current_user()}).encode()

    def setUp(self):
        super().setUp()
        self.me = self.MeAPI()
        self.server = serve(
            0, b"<title>Main</title>", {"/api/me/": self.me}, pages={"/login": b"login"}, auth=self.FakeAuth()
        )
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def req(self, method, path, token=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"X-Token": token} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(
            method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers
        )
        resp = conn.getresponse()
        data, h = resp.read(), dict(resp.getheaders())
        conn.close()
        return resp.status, h, data

    def test_signed_out_requests_are_refused(self):
        status, h, _ = self.req("GET", "/")
        self.assertEqual((status, h["Location"]), (303, "/login"))
        for method, path, body in (
            ("GET", "/api/state", None),
            ("GET", "/api/dirs", None),
            ("GET", "/api/me/x", None),
            ("POST", "/api/me/x", {}),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.req(method, path, body=body)[0], 401)
        self.assertEqual(self.me.seen, [])
        self.assertEqual(self.req("GET", "/login")[2], b"login")  # public

    def test_public_post_can_set_headers(self):
        status, h, data = self.req("POST", "/api/me/login", body={})
        self.assertEqual((status, h["Set-Cookie"], json.loads(data)), (200, "s=1; HttpOnly", {"ok": True}))
        self.assertEqual(self.me.seen, [None])  # public, signed out

    def test_each_request_sees_its_own_user(self):
        self.assertEqual(self.req("GET", "/", token="t1")[0], 200)
        self.assertEqual(json.loads(self.req("GET", "/api/state", token="t1")[2]), {"me": "ann"})
        self.assertEqual(json.loads(self.req("GET", "/api/me/x", token="t2")[2]), {"user": "bo"})
        self.assertEqual(json.loads(self.req("POST", "/api/me/x", token="t2", body={})[2]), {"user": "bo"})
        self.assertIsNone(current_user())  # nothing leaks outside a request
        self.assertEqual(self.req("GET", "/api/state", token="nope")[0], 401)

    def test_allows_can_refuse_a_signed_in_user(self):
        self.assertEqual(self.req("GET", "/api/dirs", token="t1")[0], 200)
        status, _, data = self.req("GET", "/api/dirs", token="t2")
        self.assertEqual((status, json.loads(data)["error"]), (403, "you don't have permission for this"))
        self.assertEqual(self.req("GET", "/api/state", token="t2")[0], 200)

    def test_without_auth_there_is_no_user(self):
        self.assertIsNone(current_user())


class Arriving(FileBody):
    """A body with a reader of its own, whose last 100 bytes never come."""

    def open(self):
        return io.BytesIO(self.path.read_bytes()[:-100])


class ReachTests(TmpDir):
    """Allowed host names, HTTPS, a trusted reverse proxy, the client address, and file bodies."""

    class API:
        def __init__(self, path):
            self.path = path

        def state(self):
            return {"client": current_client()}

        def post(self, action, body):
            return 200, {"client": current_client()}

        def get(self, action, query):
            if action == "file":
                return 200, {"Content-Type": "application/octet-stream"}, FileBody(self.path)
            if action == "arriving":
                return 200, {"Content-Type": "application/octet-stream"}, Arriving(self.path)
            return 404, {"Content-Type": "application/json"}, b"{}"

    def start(self, **kw):
        self.blob = self.dir / "blob.bin"
        self.data = os.urandom(700_000)
        self.blob.write_bytes(self.data)
        server = serve(0, b"<title>p</title>", {"/api/x/": self.API(self.blob)}, **kw)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1]

    def req(self, port, method, path, headers=None, body=None, context=None):
        if context is not None:
            conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=10, context=context)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest(method, path, skip_host=True)
        h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        data = json.dumps(body).encode() if body is not None else b""
        if body is not None:
            h["Content-Type"] = "application/json"
            h["Content-Length"] = str(len(data))
        for k, v in h.items():
            conn.putheader(k, v)
        conn.endheaders(data or None)
        resp = conn.getresponse()
        raw, rh = resp.read(), dict(resp.getheaders())
        conn.close()
        return resp.status, rh, raw

    def test_allowed_host_names(self):
        port = self.start(allowed_hosts=["harbor.lan", "192.168.1.5"])
        for host in (
            "harbor.lan",
            f"harbor.lan:{port}",
            "HARBOR.LAN:443",
            f"192.168.1.5:{port}",
            f"localhost:{port}",
        ):
            self.assertEqual(self.req(port, "GET", "/", {"Host": host})[0], 200, host)
        for host in ("evil.example", f"harbor.lan.evil.example:{port}", "", f"127.0.0.1:{port + 1}"):
            self.assertEqual(self.req(port, "GET", "/", {"Host": host})[0], 403, host)
        ok = {"Host": "harbor.lan:8765", "Origin": "http://harbor.lan:8765"}
        self.assertEqual(self.req(port, "POST", "/api/x/a", ok, {})[0], 200)
        bad = {"Host": "harbor.lan:8765", "Origin": "http://evil.example"}
        self.assertEqual(self.req(port, "POST", "/api/x/a", bad, {})[0], 403)
        # without allowed_hosts nothing changes
        port2 = self.start()
        self.assertEqual(self.req(port2, "GET", "/", {"Host": "harbor.lan"})[0], 403)

    def test_https(self):
        if not shutil.which("openssl"):
            self.skipTest("needs openssl to make a certificate")
        cert, key = self.dir / "c.pem", self.dir / "k.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        port = self.start(ssl_context=ctx)
        client = ssl.create_default_context(cafile=str(cert))
        client.check_hostname = False
        self.assertEqual(self.req(port, "GET", "/", context=client)[0], 200)
        same = {"Origin": f"https://127.0.0.1:{port}"}
        self.assertEqual(self.req(port, "POST", "/api/x/a", same, {}, context=client)[0], 200)
        plain = {"Origin": f"http://127.0.0.1:{port}"}  # wrong scheme: not this page
        self.assertEqual(self.req(port, "POST", "/api/x/a", plain, {}, context=client)[0], 403)
        # a plain-HTTP client gets no page; the server carries on
        with self.assertRaises((http.client.HTTPException, ConnectionError, OSError)):
            self.req(port, "GET", "/")
        self.assertEqual(self.req(port, "GET", "/", context=client)[0], 200)

    def test_trusted_proxy(self):
        port = self.start(allowed_hosts=["books.example"], trust_proxy=True)
        fwd = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "books.example",
            "X-Forwarded-For": "203.0.113.9, 10.0.0.1",
        }
        status, _, raw = self.req(port, "POST", "/api/x/a", {**fwd, "Origin": "https://books.example"}, {})
        self.assertEqual((status, json.loads(raw)), (200, {"client": "203.0.113.9"}))
        self.assertEqual(
            self.req(port, "POST", "/api/x/a", {**fwd, "Origin": "http://books.example"}, {})[0], 403
        )
        self.assertEqual(self.req(port, "GET", "/", {**fwd, "X-Forwarded-Host": "evil.example"})[0], 403)
        junk = {**fwd, "X-Forwarded-For": "not an address"}
        self.assertEqual(
            json.loads(
                self.req(port, "POST", "/api/x/a", {**junk, "Origin": "https://books.example"}, {})[2]
            ),
            {"client": "127.0.0.1"},
        )
        # not trusted: the forwarded headers mean nothing
        port2 = self.start(allowed_hosts=["books.example"])
        self.assertEqual(
            self.req(port2, "POST", "/api/x/a", {**fwd, "Origin": "https://books.example"}, {})[0], 403
        )
        status, _, raw = self.req(port2, "POST", "/api/x/a", {"X-Forwarded-For": "203.0.113.9"}, {})
        self.assertEqual(json.loads(raw), {"client": "127.0.0.1"})

    def test_file_body_and_ranges(self):
        port = self.start()
        status, h, raw = self.req(port, "GET", "/api/x/file")
        self.assertEqual(
            (status, raw == self.data, h["Content-Length"], h["Accept-Ranges"]),
            (200, True, str(len(self.data)), "bytes"),
        )
        status, h, raw = self.req(port, "GET", "/api/x/file", {"Range": "bytes=10-19"})
        self.assertEqual(
            (status, raw, h["Content-Range"]), (206, self.data[10:20], f"bytes 10-19/{len(self.data)}")
        )
        status, _, raw = self.req(port, "GET", "/api/x/file", {"Range": "bytes=-5"})
        self.assertEqual((status, raw), (206, self.data[-5:]))
        status, _, raw = self.req(port, "GET", "/api/x/file", {"Range": "bytes=699990-"})
        self.assertEqual((status, raw), (206, self.data[699990:]))
        status, h, _ = self.req(port, "GET", "/api/x/file", {"Range": f"bytes={len(self.data)}-"})
        self.assertEqual((status, h["Content-Range"]), (416, f"bytes */{len(self.data)}"))
        self.assertEqual(
            self.req(port, "GET", "/api/x/file", {"Range": "bytes=0-1,4-5"})[0], 200
        )  # one range only
        for junk in ("bytes=abc-", "bytes=-", "bytes=1-x", "items=0-1"):  # malformed: ignored
            self.assertEqual(self.req(port, "GET", "/api/x/file", {"Range": junk})[0], 200, junk)

    def test_a_body_with_its_own_reader(self):
        port = self.start()
        status, _, raw = self.req(port, "GET", "/api/x/arriving", {"Range": "bytes=10-19"})
        self.assertEqual((status, raw), (206, self.data[10:20]))
        with self.assertRaises(http.client.IncompleteRead) as cut:  # it ends early: never a full answer
            self.req(port, "GET", "/api/x/arriving")
        self.assertEqual(cut.exception.partial, self.data[:-100])


if __name__ == "__main__":
    unittest.main()
