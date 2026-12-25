"""Phase C (parallel and polite crawling, login) and Phase D (refresh, report, compare) behaviour."""
import gzip
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.robotparser
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from compare import BrowserUnavailable  # noqa: E402
from tests import offline_robots  # noqa: E402
from tests.test_workspaces import ServerCase  # noqa: E402


class CrawlCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(cloner, "OUT_DIR", self.tmp.name), offline_robots()):
            p.start()
            self.addCleanup(p.stop)

    def make(self, **kw):
        kw.setdefault("render", "never")
        return cloner.Cloner("https://example.com", **kw)

    def read(self, c, name):
        with open(os.path.join(c.site_dir, name), encoding="utf-8") as f:
            return f.read()


# ---------------------------------------------------------------- connection reuse
class Origin(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):   # tests drop connections on purpose
        pass


def serve(handler):
    srv = Origin(("127.0.0.1", 0), handler)
    srv.connections = 0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class KeepAlive(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.server.connections += 1

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen_headers = dict(self.headers)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if self.path == "/missing":
            body = b"nope"
            self.send_response(404)
        elif self.path == "/gz":
            body = gzip.compress(b"zipped body")
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
        else:
            body = b"hello"
            self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Network(unittest.TestCase):
    def setUp(self):
        self.addCleanup(cloner.close_connections)
        self.srv = serve(KeepAlive)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_one_thread_reuses_one_connection(self):
        for i in range(6):
            self.assertEqual(cloner.http_get(f"{self.base}/a{i}", {}, 5)[0], b"hello")
        self.assertEqual(self.srv.connections, 1)

    def test_each_thread_gets_its_own_connection(self):
        def work():
            for _ in range(3):
                cloner.http_get(f"{self.base}/x", {}, 5)
            cloner.close_connections()
        threads = [threading.Thread(target=work) for _ in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(self.srv.connections, 3)

    def test_a_connection_the_server_closed_is_replaced_transparently(self):
        cloner.http_get(f"{self.base}/a", {}, 5)
        for conn in cloner._POOL.conns.values():
            conn.sock.close()           # the server "hung up" while the connection sat idle
        self.assertEqual(cloner.http_get(f"{self.base}/b", {}, 5)[0], b"hello")

    def test_errors_gzip_and_redirects(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            cloner.http_get(f"{self.base}/missing", {}, 5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()
        self.assertEqual(cloner.http_get(f"{self.base}/gz", {}, 5)[0], b"zipped body")
        self.srv.redirect_to = "/final"
        body, ctype, final = cloner.http_get(f"{self.base}/redirect", {}, 5)
        self.assertEqual((body, final), (b"hello", f"{self.base}/final"))

    def test_credentials_are_dropped_when_a_redirect_leaves_the_host(self):
        other = serve(KeepAlive)
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.srv.redirect_to = f"http://127.0.0.1:{other.server_address[1]}/landing"
        cloner.http_get(f"{self.base}/redirect", {"Cookie": "s=1", "X-Token": "t", "Accept": "*/*"}, 5,
                        sensitive=("Cookie", "X-Token"))
        self.assertEqual(self.srv.seen_headers.get("Cookie"), "s=1")
        got = {k.lower() for k in other.seen_headers}
        self.assertNotIn("cookie", got)
        self.assertNotIn("x-token", got)
        self.assertIn("accept", got)


# ---------------------------------------------------------------- login settings
class Login(unittest.TestCase):
    def test_parse_headers(self):
        self.assertEqual(cloner.parse_headers("Authorization: Bearer abc\n\nX-Key:  v:1 "),
                         {"Authorization": "Bearer abc", "X-Key": "v:1"})
        self.assertEqual(cloner.parse_headers({"A": "b"}), {"A": "b"})
        self.assertEqual(cloner.parse_headers(""), {})
        for bad in ("no colon here", "Bad Name: x", "Host: evil", "X: a\x00b", "\n".join(f"H{i}: v" for i in range(21)), 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                cloner.parse_headers(bad)

    def test_cookie_and_user_agent_validation(self):
        self.assertEqual(cloner.clean_cookie("  a=1; b=2 "), "a=1; b=2")
        for bad in ("a=1\r\nX: y", "x" * 9000):
            with self.assertRaises(ValueError):
                cloner.clean_cookie(bad)
        with self.assertRaises(ValueError):
            cloner.clean_user_agent("ua\nInjected: 1")

    def test_credentials_only_go_to_the_site_being_cloned(self):
        s = cloner.HttpSettings(headers={"Authorization": "Bearer t"}, cookie="sid=1", site_key="example.com")
        mine, cdn = {}, {}
        self.assertEqual(sorted(s.apply("https://www.example.com/a.css", mine)), ["Authorization", "Cookie"])
        self.assertEqual(s.apply("https://cdn.other.net/a.css", cdn), ())
        self.assertEqual((mine["Authorization"], mine["Cookie"]), ("Bearer t", "sid=1"))
        self.assertEqual(sorted(cdn), ["User-Agent"])

    def test_fetch_passes_settings_through(self):
        s = cloner.HttpSettings(ua="MyBot/1", headers={"X-Key": "k"}, cookie="c=1", site_key="a.test")
        with mock.patch.object(cloner, "http_get", return_value=(b"", "text/html", "u")) as g:
            cloner.fetch("https://a.test/x", settings=s)
            cloner.fetch("https://elsewhere.test/x", settings=s)
        mine, other = g.call_args_list[0].args, g.call_args_list[1].args
        self.assertEqual((mine[1]["User-Agent"], mine[1]["X-Key"], mine[1]["Cookie"]), ("MyBot/1", "k", "c=1"))
        self.assertEqual(sorted(mine[3]), ["Cookie", "X-Key"])
        self.assertEqual((other[1]["User-Agent"], "Cookie" in other[1], "X-Key" in other[1]), ("MyBot/1", False, False))

    def test_cookies_become_playwright_cookies_scoped_to_the_site(self):
        from compare import cookie_objects
        self.assertEqual(cookie_objects("a=1; b=x=y; junk", "https://a.test/p?q=1"),
                         [{"name": "a", "value": "1", "url": "https://a.test"},
                          {"name": "b", "value": "x=y", "url": "https://a.test"}])


class Secrets(CrawlCase):
    def test_nothing_secret_reaches_disk_or_the_log(self):
        c = self.make(headers="Authorization: Bearer SECRET-TOKEN", cookie="sid=SECRET-COOKIE")
        c.get_page = lambda url: ("<p>hi</p>", url)
        c.run()
        everything = "".join(self.read(c, f) for f in ("meta.json", "report.json", "index.html")) + "\n".join(c.log.lines)
        self.assertNotIn("SECRET", everything)
        meta = json.loads(self.read(c, "meta.json"))
        self.assertTrue(meta["auth_used"])
        self.assertEqual(meta["options"]["render"], "never")
        self.assertNotIn("headers", meta["options"])
        self.assertEqual(meta["page_urls"], {"index.html": "https://example.com/"})


# ---------------------------------------------------------------- pacing and robots
class Politeness(unittest.TestCase):
    def test_pacer_spaces_requests_across_threads(self):
        """The k-th request to get through can never be earlier than k intervals after the start. (Late is fine:
        a loaded machine delays threads, it can never make the pacer let one through early.)"""
        pacer, ev, stamps = cloner.Pacer(0.08), threading.Event(), []
        lock = threading.Lock()
        t0 = time.monotonic()

        def hit():
            pacer.wait(ev)
            with lock:
                stamps.append(time.monotonic())
        ts = [threading.Thread(target=hit) for _ in range(5)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        stamps.sort()
        for k, stamp in enumerate(stamps):
            self.assertGreaterEqual(stamp, t0 + k * 0.08 - 0.01, (k, stamps))

    def test_pacer_gives_up_waiting_when_cancelled(self):
        pacer, ev = cloner.Pacer(5), threading.Event()
        pacer.wait(ev)                      # the first request goes straight away
        threading.Timer(0.2, ev.set).start()
        started = time.monotonic()
        pacer.wait(ev)                      # would wait 5 seconds
        self.assertLess(time.monotonic() - started, 2)

    def test_robots_rules_missing_file_and_server_errors(self):
        settings = cloner.HttpSettings(site_key="a.test")
        notes = []
        robots = cloner.Robots(settings, notes.append)
        body = b"User-agent: *\nDisallow: /private/\nCrawl-delay: 2\n"
        with mock.patch.object(cloner, "fetch", return_value=(body, "text/plain", "u")):
            self.assertTrue(robots.allowed("https://a.test/public"))
            self.assertFalse(robots.allowed("https://a.test/private/x"))
            self.assertEqual(robots.crawl_delay("https://a.test/"), 2.0)
        for code, expect_note in ((404, False), (503, True)):
            robots = cloner.Robots(settings, notes.append)
            err = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO())
            self.addCleanup(err.close)
            notes.clear()
            with mock.patch.object(cloner, "fetch", side_effect=err):
                self.assertTrue(robots.allowed("https://b.test/anything"))   # no usable robots.txt: no rules
            self.assertEqual(bool(notes), expect_note)
        robots = cloner.Robots(settings, notes.append)
        with mock.patch.object(cloner, "fetch", side_effect=OSError("down")):
            self.assertTrue(robots.allowed("https://c.test/x"))


class RobotsInCrawl(CrawlCase):
    RULES = ("User-agent: *", "Disallow: /secret")

    def pages(self):
        return {"https://example.com/": '<a href="/ok">ok</a><a href="/secret">s</a>',
                "https://example.com/ok": "<p>ok</p>", "https://example.com/secret": "<p>no</p>"}

    def crawl(self, **kw):
        c = self.make(page_workers=1, **kw)
        pages = self.pages()
        c.get_page = lambda url: (pages[url], url)
        with offline_robots(self.RULES):
            c.run()
        return c

    def test_disallowed_pages_are_skipped_and_their_links_stay_online(self):
        c = self.crawl()
        self.assertEqual(sorted(f for f in os.listdir(c.site_dir) if f.endswith(".html")), ["index.html", "ok.html"])
        index = self.read(c, "index.html")
        self.assertIn('href="ok.html"', index)
        self.assertIn('href="https://example.com/secret"', index)
        rep = json.loads(self.read(c, "report.json"))
        self.assertEqual(rep["skipped_pages"], [{"url": "https://example.com/secret", "reason": "blocked by robots.txt"}])

    def test_override_copies_everything(self):
        c = self.crawl(respect_robots=False)
        self.assertEqual(c.done_pages, 3)

    def test_a_blocked_start_page_is_an_explained_error(self):
        c = self.make(page_workers=1)
        c.get_page = lambda url: ("<p>x</p>", url)
        with offline_robots(("User-agent: *", "Disallow: /")):
            with self.assertRaises(RuntimeError) as ctx:
                c.run()
        self.assertIn("Respect robots.txt", str(ctx.exception))


# ---------------------------------------------------------------- parallel pages and assets
class ParallelPages(CrawlCase):
    def graph(self, n=9):
        pages = {"https://example.com/": "".join(f'<a href="/p{i}">{i}</a>' for i in range(n))}
        for i in range(n):
            pages[f"https://example.com/p{i}"] = f'<p>{i}</p><a href="/p{(i + 1) % n}">next</a><a href="/">home</a>'
        return pages

    def test_pages_are_fetched_concurrently_saved_once_and_linked_locally(self):
        c = self.make(page_workers=4, max_pages=30)
        pages = self.graph()
        active, peak, lock = [0], [0], threading.Lock()

        def get_page(url):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.1)
            with lock:
                active[0] -= 1
            return pages[url], url
        c.get_page = get_page
        c.run()
        self.assertEqual(c.done_pages, 10)
        self.assertGreaterEqual(peak[0], 2)
        files = sorted(f for f in os.listdir(c.site_dir) if f.endswith(".html"))
        self.assertEqual(len(files), 10)
        for f in files:
            html = self.read(c, f)
            self.assertNotIn("__cloner_page__", html)
            self.assertNotIn("https://example.com/p", html)    # every link points at a saved page
        self.assertEqual(sorted(c.page_urls.values()), sorted(pages))

    def test_the_start_page_runs_alone_and_max_pages_is_never_exceeded(self):
        c = self.make(page_workers=4, max_pages=4)
        pages = self.graph(8)
        order = []
        c.get_page = lambda url: (order.append(url), (pages[url], url))[1]
        c.run()
        self.assertEqual(order[0], "https://example.com/")
        self.assertEqual(c.done_pages, 4)
        self.assertEqual(len(order), 4)

    def test_failures_do_not_stop_the_other_workers(self):
        c = self.make(page_workers=3, max_pages=10)
        pages = self.graph(5)

        def get_page(url):
            if url.endswith("/p2"):
                raise RuntimeError("boom")
            return pages[url], url
        c.get_page = get_page
        c.run()
        self.assertEqual((c.done_pages, c.page_failed), (5, 1))
        self.assertFalse(os.path.exists(os.path.join(c.site_dir, "p2.html")))
        self.assertIn("https://example.com/p2", self.read(c, "index.html"))   # unsaved page stays online

    def test_cancel_with_workers_stops_promptly_and_leaves_no_markers(self):
        c = self.make(page_workers=3, max_pages=50)
        pages = self.graph(30)
        calls = [0]

        def get_page(url):
            calls[0] += 1
            if calls[0] == 5:
                c.cancel()
            time.sleep(0.05)
            c._check_cancel()
            return pages[url], url
        c.get_page = get_page
        started = time.time()
        c.run()
        self.assertLess(time.time() - started, 5)
        self.assertTrue(c.cancelled)
        self.assertLess(c.done_pages, 30)
        self.assertNotIn("__cloner_page__", self.read(c, "index.html"))
        self.assertEqual(json.loads(self.read(c, "meta.json"))["status"], "cancelled")


class ParallelAssets(CrawlCase):
    def test_a_page_with_many_assets_downloads_them_in_parallel(self):
        c = self.make(asset_workers=8)
        calls = {}

        def get_bytes(url, referer):
            calls[url] = calls.get(url, 0) + 1
            time.sleep(0.2)
            return b"img", "image/png"
        c._get_bytes = get_bytes
        html = "".join(f'<img src="/i{i}.png">' for i in range(16))
        c.get_page = lambda url: (html, url)
        started = time.time()
        c.run()
        elapsed = time.time() - started
        self.assertLess(elapsed, 1.6, f"16 x 0.2s serially would be 3.2s, took {elapsed:.1f}s")
        self.assertEqual(len(calls), 16)
        out = self.read(c, "index.html")
        self.assertEqual(out.count('src="assets/'), 16)

    def test_the_same_asset_is_fetched_once_even_when_workers_race_for_it(self):
        c = self.make(page_workers=3, asset_workers=8)
        count = [0]

        def get_bytes(url, referer):
            count[0] += 1
            time.sleep(0.15)
            return b"x", "image/png"
        c._get_bytes = get_bytes
        pages = {"https://example.com/": '<a href="/a">a</a><a href="/b">b</a><a href="/c">c</a>'}
        for n in "abc":
            pages[f"https://example.com/{n}"] = '<img src="/shared.png">'
        c.get_page = lambda url: (pages[url], url)
        c.run()
        self.assertEqual(count[0], 1)
        for n in "abc":
            self.assertIn('src="assets/', self.read(c, f"{n}.html"))

    def test_circular_css_imports_do_not_deadlock(self):
        c = self.make(asset_workers=4)
        sheets = {"https://example.com/a.css": b'@import "b.css"; a{}', "https://example.com/b.css": b'@import "a.css"; b{}'}
        c._get_bytes = lambda url, ref: (sheets[url], "text/css")
        c.get_page = lambda url: ('<link rel="stylesheet" href="/a.css"><link rel="stylesheet" href="/b.css">', url)
        done = threading.Event()
        threading.Thread(target=lambda: (c.run(), done.set()), daemon=True).start()
        self.assertTrue(done.wait(15), "crawl hung on circular @import")
        self.assertEqual(c.failed, 0)

    def test_only_the_thread_that_owns_a_browser_page_may_use_it(self):
        c = self.make(asset_workers=4)
        page = mock.Mock()
        c.page = page                                  # belongs to the main thread
        seen = []
        err = urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO())
        self.addCleanup(err.close)
        with mock.patch.object(cloner, "fetch", side_effect=err):
            t = threading.Thread(target=lambda: seen.append(self.try_get(c)))
            t.start()
            t.join()
        self.assertEqual(seen, ["error"])
        page.request.get.assert_not_called()

    @staticmethod
    def try_get(c):
        try:
            c._get_bytes("https://example.com/a.png", None)
        except Exception:
            return "error"

    def test_browser_cache_is_bounded(self):
        c = self.make()
        with mock.patch.object(cloner, "CACHE_LIMIT", 100):
            for i in range(5):
                c._cache_put(f"k{i}", (b"x" * 40, "t"))
        self.assertEqual(list(c.cache), ["k3", "k4"])
        self.assertEqual(c._cache_bytes, 80)


# ---------------------------------------------------------------- refresh
class Refresh(CrawlCase):
    def clone(self, pages, **kw):
        c = self.make(page_workers=1, **kw)
        c._get_bytes = lambda url, ref: (b"data", "image/png")
        c.get_page = lambda url: (pages[url], url)
        c.run()
        return c

    def test_refresh_replaces_the_copy_and_removes_what_is_gone(self):
        first = self.clone({"https://example.com/": '<a href="/old">o</a><img src="/old.png">',
                            "https://example.com/old": "<p>old</p>"})
        os.makedirs(os.path.join(first.site_dir, "payload"))
        open(os.path.join(first.site_dir, "payload", "keep.txt"), "w").close()
        old_asset = os.listdir(first.asset_dir)[0]
        second = self.clone({"https://example.com/": '<a href="/new">n</a><img src="/new.png">',
                             "https://example.com/new": "<p>new</p>"}, refresh=True)
        files = sorted(f for f in os.listdir(second.site_dir) if f.endswith(".html"))
        self.assertEqual(files, ["index.html", "new.html"])
        self.assertNotIn(old_asset, os.listdir(second.asset_dir))
        self.assertEqual(len(os.listdir(second.asset_dir)), 1)
        self.assertTrue(os.path.exists(os.path.join(second.site_dir, "payload", "keep.txt")))   # the CMS project stays

    def test_a_clone_without_refresh_keeps_old_files(self):
        self.clone({"https://example.com/": '<a href="/old">o</a>', "https://example.com/old": "<p>old</p>"})
        again = self.clone({"https://example.com/": "<p>just home</p>"})
        self.assertTrue(os.path.exists(os.path.join(again.site_dir, "old.html")))

    def test_a_stopped_refresh_keeps_the_previous_copy(self):
        first = self.clone({"https://example.com/": '<a href="/old">o</a>', "https://example.com/old": "<p>old</p>"})
        c = self.make(page_workers=1, refresh=True)
        c.cancel()
        c.run()
        self.assertTrue(os.path.exists(os.path.join(first.site_dir, "old.html")))

    def test_refresh_restores_a_crawl_checkpoint(self):
        first = self.clone({"https://example.com/": "<p>old</p>"})
        checkpoint = os.path.join(first.site_dir, "crawl_state.json")
        cloner.write_json(checkpoint, {
            "url": "https://example.com/",
            "done": 1,
            "queue": ["https://example.com/resume-me"],
            "seen": ["https://example.com/", "https://example.com/resume-me"],
        })
        c = self.make(page_workers=1, refresh=True)
        c.get_page = lambda url: ("<p>resumed</p>", url)
        c.run()
        self.assertTrue(any("resume: continuing crawl" in line for line in c.log.lines))
        self.assertFalse(os.path.exists(checkpoint))

    def test_a_refresh_that_fails_keeps_the_previous_copy(self):
        first = self.clone({"https://example.com/": '<a href="/old">o</a>', "https://example.com/old": "<p>old</p>"})
        c = self.make(page_workers=1, refresh=True)
        c.get_page = mock.Mock(side_effect=RuntimeError("site is down"))
        c.run()      # the start page fails: no pages saved, so nothing is pruned
        self.assertTrue(os.path.exists(os.path.join(first.site_dir, "old.html")))


# ---------------------------------------------------------------- HTTP: options, info, report, compare
class Api(ServerCase):
    def setUp(self):
        super().setUp()
        self.a = self.client()
        self.root = os.path.join(self.data, self.a.folder)

    def test_clone_options_are_validated_and_applied(self):
        with mock.patch.object(cloner, "run_job"):
            ok = {"url": "http://a.test", "page_workers": 2, "delay_ms": 50, "respect_robots": False,
                  "user_agent": "MyBot/2", "headers": "X-Key: 1", "cookie": "sid=abc", "refresh": True}
            status, body = self.a.json("POST", "/clone", ok)
            self.assertEqual(status, 200)
            job = cloner.JOBS[body["id"]]
            self.assertEqual((job.page_workers, job.delay_ms, job.respect_robots, job.refresh), (2, 50, False, True))
            self.assertEqual((job.http.ua, job.http.headers, job.http.cookie), ("MyBot/2", {"X-Key": "1"}, "sid=abc"))
            for bad in ({"page_workers": 9}, {"page_workers": 0}, {"delay_ms": 99999}, {"headers": "no colon"},
                        {"headers": "Host: x"}, {"cookie": "a=1\r\nB: 2"}, {"user_agent": "x\ny"}):
                status, _ = self.a.json("POST", "/clone", {"url": "http://b.test", **bad})
                self.assertEqual(status, 400, bad)

    def test_credentials_never_appear_in_api_responses(self):
        with mock.patch.object(cloner, "run_job"):
            _s, body = self.a.json("POST", "/clone", {"url": "http://a.test", "cookie": "sid=TOPSECRET",
                                                      "headers": "Authorization: Bearer TOPSECRET"})
        for path in (f"/status?id={body['id']}", "/jobs", "/sites"):
            self.assertNotIn(b"TOPSECRET", self.a.request("GET", path)[2], path)

    def test_sites_list_carries_options_status_and_report_flag(self):
        self.make_site(self.a.folder, "a.com", {"index.html": "x", "report.json": "{}", "meta.json": json.dumps(
            {"url": "https://a.com/", "options": {"render": "never"}, "auth_used": True, "status": "done"})})
        site = self.a.json("GET", "/sites")[1]["sites"][0]
        self.assertEqual((site["options"], site["auth_used"], site["status"], site["has_report"]),
                         ({"render": "never"}, True, "done", True))

    def test_info_and_report_download_respect_the_workspace(self):
        b = self.client()
        report = {"counts": {"pages": 2}, "failed_assets": [{"url": "https://a.com/x.png", "error": "404"}]}
        self.make_site(self.a.folder, "a.com", {"index.html": "x", "meta.json": json.dumps({"url": "https://a.com/"}),
                                                "report.json": json.dumps(report)})
        status, info = self.a.json("GET", "/sites/info?site=a.com")
        self.assertEqual((status, info["meta"]["url"], info["report"]["counts"]["pages"]), (200, "https://a.com/", 2))
        self.assertEqual(b.json("GET", "/sites/info?site=a.com")[0], 404)
        self.assertEqual(self.a.json("GET", "/sites/info?site=..")[0], 404)
        s, r, body = self.a.request("GET", "/download/a.com-report.json")
        self.assertEqual((s, json.loads(body)), (200, report))
        self.assertIn('filename="a.com-report.json"', r.getheader("Content-Disposition"))
        self.assertEqual(b.request("GET", "/download/a.com-report.json")[0], 404)

    def test_compare_screenshots_are_not_served_by_view_or_zipped(self):
        self.make_site(self.a.folder, "a.com", {"index.html": "<p>x</p>", "_compare/original-1366.png": b"png"})
        self.assertEqual(self.a.request("GET", f"/view/{self.a.folder}/a.com/_compare/original-1366.png")[0], 404)
        _s, _r, body = self.a.request("GET", "/download/a.com.zip")
        self.assertEqual(zipfile.ZipFile(io.BytesIO(body)).namelist(), ["index.html"])

    def fake_capture(self, jobs, width, **kw):
        for j in jobs:
            os.makedirs(os.path.dirname(j["out"]), exist_ok=True)
            with open(j["out"], "wb") as f:
                f.write(b"\x89PNG fake " + j["url"].encode())
        return [(width, 1200), (width, 1250)]

    def site_for_compare(self):
        self.make_site(self.a.folder, "a.com", {
            "index.html": "x", "about.html": "y",
            "meta.json": json.dumps({"url": "https://a.com/", "page_urls": {"index.html": "https://a.com/",
                                                                            "about.html": "https://a.com/about"},
                                     "options": {"user_agent": "MyBot/2"}})})

    def test_compare_returns_two_screenshots_and_serves_them(self):
        self.site_for_compare()
        with mock.patch.object(cloner, "capture_pair", side_effect=self.fake_capture) as cap:
            status, out = self.a.json("POST", "/compare", {"site": "a.com", "page": "about.html", "width": 768,
                                                           "cookie": "sid=1", "headers": "X-K: v"})
        self.assertEqual(status, 200)
        jobs = cap.call_args.args[0]
        self.assertEqual(jobs[0]["url"], "https://a.com/about")
        self.assertEqual(jobs[0]["cookie"], "sid=1")
        self.assertEqual(jobs[0]["headers"], {"X-K": "v"})
        self.assertRegex(jobs[1]["url"], rf"^http://127\.0\.0\.1:\d+/view/{self.a.folder}/a\.com/about\.html$")
        self.assertIsNone(jobs[1].get("cookie"))      # the login is never sent to the local copy
        self.assertEqual(cap.call_args.kwargs["ua"], "MyBot/2")
        self.assertEqual((out["width"], out["original_url"], out["sizes"]["clone"]), (768, "https://a.com/about", [768, 1250]))
        s, r, body = self.a.request("GET", out["original"])
        self.assertEqual((s, r.getheader("Content-Type")), (200, "image/png"))
        self.assertIn(b"https://a.com/about", body)
        self.assertEqual(self.client().request("GET", out["original"])[0], 404)      # another workspace

    def test_compare_input_errors(self):
        self.site_for_compare()
        post = lambda **kw: self.a.json("POST", "/compare", {"site": "a.com", **kw})
        with mock.patch.object(cloner, "capture_pair", side_effect=self.fake_capture):
            self.assertEqual(post(width=500)[0], 400)
            self.assertEqual(post(page="../x.html")[0], 400)
            self.assertEqual(post(page="missing.html")[0], 400)
            self.assertEqual(self.a.json("POST", "/compare", {"site": "nope"})[0], 404)
            self.assertEqual(post(headers="bad header")[0], 400)
        self.make_site(self.a.folder, "old.com", {"index.html": "x"})     # a clone made before meta.json existed
        with mock.patch.object(cloner, "capture_pair", side_effect=self.fake_capture):
            status, body = self.a.json("POST", "/compare", {"site": "old.com"})
        self.assertEqual(status, 400)
        self.assertIn("Refresh", body["error"])

    def test_compare_without_a_browser_busy_and_crash(self):
        self.site_for_compare()
        with mock.patch.object(cloner, "capture_pair", side_effect=BrowserUnavailable("Install Playwright")):
            self.assertEqual(self.a.json("POST", "/compare", {"site": "a.com"}), (501, {"error": "Install Playwright"}))
        with mock.patch.object(cloner, "capture_pair", side_effect=RuntimeError("page.goto: net::ERR_X\nlog line")):
            status, body = self.a.json("POST", "/compare", {"site": "a.com"})
        self.assertEqual(status, 500)
        self.assertNotIn("log line", body["error"])
        self.assertTrue(cloner.COMPARE_LOCK.acquire(blocking=False))
        try:
            self.assertEqual(self.a.json("POST", "/compare", {"site": "a.com"})[0], 409)
        finally:
            cloner.COMPARE_LOCK.release()

    def test_compare_image_names_are_strict(self):
        self.site_for_compare()
        for name in ("../meta.json", "original-999.png", "original-1366.png.bak", "x"):
            self.assertEqual(self.a.request("GET", f"/compare/image?site=a.com&name={name}")[0], 404, name)


if __name__ == "__main__":
    unittest.main()
