import http.client
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import cloner  # noqa: E402
import payload_gen  # noqa: E402
from tests import offline_robots  # noqa: E402


class Client:
    """A tiny browser: keeps the workspace cookie between requests."""

    def __init__(self, port):
        self.port, self.cookie = port, None

    def request(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        c.request(method, path, data, headers)
        r = c.getresponse()
        raw = r.read()
        set_cookie = r.getheader("Set-Cookie")
        if set_cookie:
            self.set_cookie_header = set_cookie
            self.cookie = set_cookie.split(";")[0]
        c.close()
        return r.status, r, raw

    def json(self, method, path, body=None):
        status, _r, raw = self.request(method, path, body)
        return status, json.loads(raw or b"{}")

    @property
    def folder(self):
        return cloner.ws_folder(self.cookie.split("=", 1)[1])


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.realpath(self.tmp.name)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cloner.Handler)
        self.port = srv.server_address[1]
        host = f"127.0.0.1:{self.port}"
        for p in (offline_robots(), mock.patch.object(cloner, "OUT_DIR", self.data),
                  mock.patch.object(cloner, "ALLOWED_HOSTS", {host}),
                  mock.patch.object(cloner, "ALLOWED_ORIGINS", {f"http://{host}"}),
                  mock.patch.dict(cloner.JOBS, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def client(self):
        c = Client(self.port)
        c.json("GET", "/sites")   # first request issues the cookie
        return c

    def make_site(self, folder, name, files=None):
        files = files or {"index.html": "<p>hi</p>"}
        for rel, content in files.items():
            path = os.path.join(self.data, folder, name, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(content if isinstance(content, bytes) else content.encode())
        return os.path.join(self.data, folder, name)


class Isolation(ServerCase):
    def test_cookie_is_http_only_strict_and_issued_once(self):
        c = Client(self.port)
        _s, r, _b = c.request("GET", "/")
        header = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=Strict", header)
        self.assertRegex(header, r"^cloner_ws=[0-9a-f]{32};")
        _s, r2, _b = c.request("GET", "/sites")
        self.assertIsNone(r2.getheader("Set-Cookie"))

    def test_sites_status_download_and_delete_are_per_workspace(self):
        a, b = self.client(), self.client()
        self.assertNotEqual(a.folder, b.folder)
        self.make_site(a.folder, "a.com")
        self.assertEqual([s["site"] for s in a.json("GET", "/sites")[1]["sites"]], ["a.com"])
        self.assertEqual(b.json("GET", "/sites")[1]["sites"], [])
        self.assertEqual(b.request("GET", "/download/a.com.zip")[0], 404)
        self.assertEqual(b.json("POST", "/sites/delete", {"site": "a.com"})[0], 404)
        self.assertTrue(os.path.isdir(os.path.join(self.data, a.folder, "a.com")))

        job = cloner.Cloner("https://a.com", render=False, root=os.path.join(self.data, a.folder), owner=a.folder)
        job_id = cloner.register_job(job)
        self.assertEqual(a.json("GET", f"/status?id={job_id}")[0], 200)
        self.assertEqual(b.json("GET", f"/status?id={job_id}")[0], 404)

    def test_same_domain_can_be_cloned_by_two_workspaces(self):
        a, b = self.client(), self.client()
        ja = cloner.Cloner("https://same.com", render=False, root=os.path.join(self.data, a.folder), owner=a.folder)
        jb = cloner.Cloner("https://same.com", render=False, root=os.path.join(self.data, b.folder), owner=b.folder)
        self.assertNotEqual(ja.site_dir, jb.site_dir)
        self.assertTrue(cloner.register_job(ja, lambda j: j.site_dir == ja.site_dir))
        self.assertTrue(cloner.register_job(jb, lambda j: j.site_dir == jb.site_dir))
        self.assertIsNone(cloner.register_job(ja, lambda j: j.site_dir == ja.site_dir))   # same workspace: blocked

    def test_view_uses_an_unguessable_link_and_hides_the_cms_project(self):
        a, b = self.client(), self.client()
        self.make_site(a.folder, "a.com", {"index.html": "<p>hi</p>", "assets/x.css": "a{}",
                                           "payload/.env": "SECRET=1", "payload/package.json": "{}"})
        s, r, body = b.request("GET", f"/view/{a.folder}/a.com/")     # a preview link works for whoever holds it
        self.assertEqual((s, body), (200, b"<p>hi</p>"))
        self.assertIn("script-src", r.getheader("Content-Security-Policy"))
        self.assertIn("connect-src", r.getheader("Content-Security-Policy"))
        self.assertNotIn("sandbox", r.getheader("Content-Security-Policy"))
        self.assertNotIn("allow-top-navigation-by-user-action", r.getheader("Content-Security-Policy"))
        self.assertEqual(b.request("GET", f"/view/{a.folder}/a.com/assets/x.css")[0], 200)
        self.assertEqual(b.request("GET", f"/view/{b.folder}/a.com/")[0], 404)            # not in B's workspace
        self.assertEqual(b.request("GET", f"/view/{a.folder}/a.com/payload/.env")[0], 404)
        self.assertEqual(b.request("GET", "/view/a.com/")[0], 404)                         # old URL shape is gone
        self.assertEqual(b.request("GET", f"/view/{a.folder}/a.com")[0], 301)              # slash is added

    def test_view_resolves_hashed_asset_suffix_aliases(self):
        a, _ = self.client(), self.client()
        self.make_site(a.folder, "a.com", {
            "index.html": "<p>hi</p>",
            "assets/cf207e8d_91734.9bbf6125639bd4364e9f.js": "window.ready=true",
            "assets/ab12cd34_36273.bdeb179e4357f943b043.js": "window.chunk=true",
        })
        s, r, body = a.request("GET",
            "/view/" + a.folder + "/a.com/assets/91734.9bbf6125639bd4364e9f.js")
        self.assertEqual(s, 200)
        self.assertIn(b"window.ready=true", body)
        s, r, body = a.request("GET",
            "/view/" + a.folder + "/a.com/36273.bdeb179e4357f943b043.js")
        self.assertEqual(s, 200)
        self.assertIn(b"window.chunk=true", body)

    def test_path_traversal_is_rejected(self):
        a = self.client()
        self.make_site(a.folder, "a.com")
        with open(os.path.join(self.data, "outside.txt"), "w") as f:
            f.write("nope")
        for path in (f"/view/{a.folder}/a.com/..%2f..%2foutside.txt",
                     f"/view/{a.folder}/a.com/%2e%2e/%2e%2e/outside.txt",
                     f"/view/{a.folder}/..%2f{a.folder}/a.com/index.html",
                     "/download/..%2f..%2fx.zip", "/download/%2e%2e.zip", "/download/a.com/../x.zip"):
            self.assertEqual(a.request("GET", path)[0], 404, path)
        for site in ("../a.com", "..", ".", "a.com/..", 5, None, ""):
            self.assertEqual(a.json("POST", "/sites/delete", {"site": site})[0], 404, repr(site))
        self.assertTrue(os.path.isdir(os.path.join(self.data, a.folder, "a.com")))

    def test_legacy_sites_move_into_the_first_workspace_only(self):
        legacy = os.path.join(self.data, "old.com")
        os.makedirs(legacy)
        with open(os.path.join(legacy, "index.html"), "w") as f:
            f.write("old")
        first = Client(self.port)
        self.assertEqual([s["site"] for s in first.json("GET", "/sites")[1]["sites"]], ["old.com"])
        second = Client(self.port)
        self.assertEqual(second.json("GET", "/sites")[1]["sites"], [])
        self.assertFalse(os.path.exists(legacy))


class ZipExport(ServerCase):
    def names(self, client, path):
        status, r, body = client.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "application/zip")
        zf = zipfile.ZipFile(io.BytesIO(body))
        self.assertIsNone(zf.testzip())
        return zf, r

    def test_site_zip_excludes_the_cms_project(self):
        a = self.client()
        self.make_site(a.folder, "a.com", {"index.html": "<p>hi</p>", "assets/x.png": b"png",
                                           "about.html": "x", "payload/package.json": "{}"})
        zf, r = self.names(a, "/download/a.com.zip")
        self.assertEqual(sorted(zf.namelist()), ["about.html", "assets/x.png", "index.html"])
        self.assertIn('filename="a.com.zip"', r.getheader("Content-Disposition"))
        self.assertEqual(zf.read("index.html"), b"<p>hi</p>")

    def test_cms_zip_leaves_out_dependencies_secrets_and_databases(self):
        a = self.client()
        self.make_site(a.folder, "a.com", {
            "index.html": "x",
            "payload/package.json": "{}",
            "payload/src/app.ts": "export {}",
            "payload/public/assets/a.png": b"png",
            "payload/node_modules/dep/index.js": "x",
            "payload/.next/cache/c": "x",
            "payload/.env": "DATABASE_URL=\"postgres://u:hunter2@h/db\"\nPAYLOAD_SECRET=topsecret\n",
            "payload/.env.local": "A=b",
            "payload/.env.example": "ORIGINAL=1",
            "payload/payload.db": b"sqlite",
        })
        zf, r = self.names(a, "/download/a.com-cms.zip")
        self.assertEqual(sorted(zf.namelist()), [".env.example", "package.json", "public/assets/a.png", "src/app.ts"])
        example = zf.read(".env.example").decode()
        self.assertEqual(example, cloner.ENV_EXAMPLE)
        self.assertIn("\nDATABASE_URL=\n", example)
        self.assertIn("\nPAYLOAD_SECRET=\n", example)
        self.assertNotIn("hunter2", example + "".join(zf.read(n).decode("latin-1") for n in zf.namelist()))
        self.assertIn('filename="a.com-cms.zip"', r.getheader("Content-Disposition"))

    def test_cms_zip_needs_a_cms_project(self):
        a = self.client()
        self.make_site(a.folder, "a.com")
        self.assertEqual(a.request("GET", "/download/a.com-cms.zip")[0], 404)
        self.assertEqual(a.request("GET", "/download/a.com.txt")[0], 404)

    def test_zip_writes_to_a_stream_that_cannot_seek(self):
        class NoSeek:
            def __init__(self):
                self.buf = io.BytesIO()

            def write(self, b):
                return self.buf.write(b)

            def flush(self):
                pass
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, "f.txt"), "w") as f:
            f.write("data")
        stream = NoSeek()
        cloner.write_zip(stream, [(os.path.join(tmp, "f.txt"), "f.txt")], [("e", b"1")])
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(stream.buf.getvalue())).namelist()), ["e", "f.txt"])


class Deletion(ServerCase):
    def test_delete_stops_the_dev_server_and_removes_the_folder(self):
        a = self.client()
        d = self.make_site(a.folder, "a.com", {"index.html": "x", "payload/node_modules/m/i.js": "x"})
        os.chmod(os.path.join(d, "payload", "node_modules", "m", "i.js"), 0o444)   # read-only, like real packages
        with mock.patch.object(cloner, "stop_dev") as stop:
            self.assertEqual(a.json("POST", "/sites/delete", {"site": "a.com"}), (200, {"deleted": True}))
        stop.assert_called_once_with((a.folder, "a.com"))
        self.assertFalse(os.path.exists(d))
        self.assertEqual(a.json("GET", "/sites")[1]["sites"], [])

    def test_delete_is_refused_while_the_site_is_being_cloned(self):
        a = self.client()
        d = self.make_site(a.folder, "a.com")
        job = cloner.Cloner("https://a.com", render=False, root=os.path.join(self.data, a.folder), owner=a.folder)
        cloner.register_job(job)
        status, body = a.json("POST", "/sites/delete", {"site": "a.com"})
        self.assertEqual(status, 409)
        self.assertTrue(os.path.isdir(d))
        job.finished = True
        self.assertEqual(a.json("POST", "/sites/delete", {"site": "a.com"})[0], 200)


class Cleanup(ServerCase):
    def aged(self, folder, name, hours_old, now):
        d = self.make_site(folder, name)
        t = now - hours_old * 3600
        for p in (os.path.join(d, "index.html"), d):
            os.utime(p, (t, t))
        return d

    def test_ttl_removes_only_expired_sites(self):
        now = time.time()
        f = "a" * 32
        old, fresh = self.aged(f, "old.com", 30, now), self.aged(f, "fresh.com", 1, now)
        removed = cloner.cleanup_sites(ttl_hours=24, max_sites=0, now=now)
        self.assertEqual(removed, [(f, "old.com")])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))

    def test_max_sites_evicts_the_oldest_across_workspaces(self):
        now = time.time()
        a, b = "a" * 32, "b" * 32
        self.aged(a, "one.com", 5, now)
        self.aged(b, "two.com", 4, now)
        self.aged(a, "three.com", 3, now)
        self.aged(b, "four.com", 2, now)
        removed = cloner.cleanup_sites(ttl_hours=0, max_sites=2, now=now)
        self.assertEqual(removed, [(a, "one.com"), (b, "two.com")])
        left = sorted(s for f in (a, b) for s in os.listdir(os.path.join(self.data, f)))
        self.assertEqual(left, ["four.com", "three.com"])

    def test_sites_in_use_are_never_removed(self):
        now = time.time()
        f = "c" * 32
        d = self.aged(f, "busy.com", 100, now)
        job = cloner.Cloner("https://busy.com", render=False, root=os.path.join(self.data, f), owner=f)
        cloner.register_job(job)    # still running
        self.assertEqual(cloner.cleanup_sites(ttl_hours=1, max_sites=1, now=now), [])
        self.assertTrue(os.path.isdir(d))
        job.finished = True
        self.aged(f, "busy.com", 100, now)   # the running job touched the folder: age it again
        self.assertEqual(cloner.cleanup_sites(ttl_hours=1, max_sites=0, now=now), [(f, "busy.com")])

    def test_disabled_by_default_and_read_from_the_environment(self):
        now = time.time()
        self.aged("d" * 32, "x.com", 1000, now)
        with mock.patch.dict(os.environ, {"CLONER_TTL_HOURS": "", "CLONER_MAX_SITES": ""}):
            self.assertEqual(cloner.cleanup_sites(now=now), [])
        with mock.patch.dict(os.environ, {"CLONER_TTL_HOURS": "1"}):
            self.assertEqual(cloner.cleanup_sites(now=now), [("d" * 32, "x.com")])
        with mock.patch.dict(os.environ, {"CLONER_TTL_HOURS": "nonsense"}):
            self.assertEqual(cloner.cleanup_sites(now=now), [])


class Storage(unittest.TestCase):
    def test_data_dir_comes_from_the_environment_in_both_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = ("import sys; sys.path.insert(0, sys.argv[1]); import cloner, payload_gen; "
                    "print(cloner.OUT_DIR); print(payload_gen.OUT_DIR)")
            out = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True,
                                 env=dict(os.environ, CLONER_DATA_DIR=tmp)).stdout.split("\n")
            self.assertEqual(out[0], os.path.abspath(tmp))
            self.assertEqual(out[1], os.path.abspath(tmp))
            default = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True,
                                     env={k: v for k, v in os.environ.items() if k != "CLONER_DATA_DIR"}).stdout.split("\n")
            self.assertEqual(default[0], os.path.join(ROOT, "website_cloned"))

    def test_generate_project_stays_inside_the_given_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("../x", "..", "a/b", ""):
                with self.assertRaises(RuntimeError):
                    payload_gen.generate_project(bad, "postgres", "postgres://u:p@h/db", lambda *_: None, root=tmp)
            with self.assertRaises(RuntimeError) as ctx:   # a valid name, but no clone in this root
                payload_gen.generate_project("a.com", "postgres", "postgres://u:p@h/db", lambda *_: None, root=tmp)
            self.assertIn("index.html", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
