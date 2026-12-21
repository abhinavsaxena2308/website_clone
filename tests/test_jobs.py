import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
import io
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
import payload_gen  # noqa: E402
from tests import offline_robots  # noqa: E402
from tests.test_workspaces import ServerCase  # noqa: E402

SHELL = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
STATIC = "<html><body><h1>Welcome</h1><p>" + "Real server-rendered words. " * 20 + "</p></body></html>"


class CloneCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(cloner, "OUT_DIR", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)
        r = offline_robots()
        r.start()
        self.addCleanup(r.stop)

    def make(self, render="never", **kw):
        return cloner.Cloner("https://example.com", render=render, **kw)

    def read(self, c, name):
        with open(os.path.join(c.site_dir, name), encoding="utf-8") as f:
            return f.read()


class RenderMode(unittest.TestCase):
    def test_any_page_that_runs_a_script_needs_the_browser(self):
        self.assertTrue(cloner.needs_rendering(SHELL))
        self.assertTrue(cloner.needs_rendering('<body><noscript>Please enable JavaScript</noscript><script>x()</script></body>'))
        # a page with plenty of text can still have empty containers that a script fills in afterwards
        self.assertTrue(cloner.needs_rendering(STATIC + "<script>analytics()</script>"))
        self.assertTrue(cloner.needs_rendering('<head><script src="/app.js" defer></script></head><body>' + "text " * 200 + "</body>"))
        self.assertTrue(cloner.needs_rendering('<script type="module">import "/x.js"</script>'))

    def test_pages_without_scripts_and_pages_with_only_data_do_not(self):
        self.assertFalse(cloner.needs_rendering(STATIC))
        self.assertFalse(cloner.needs_rendering("<html><body><p>tiny page, no scripts</p></body></html>"))
        self.assertFalse(cloner.needs_rendering('<script type="application/ld+json">{"@type":"Thing"}</script><p>x</p>'))
        self.assertFalse(cloner.needs_rendering('<script type="importmap">{}</script><script type="application/json">{}</script>'))
        self.assertFalse(cloner.needs_rendering("<p>mentions &lt;script&gt; in text</p>"))

    def test_normalize_render(self):
        self.assertEqual([cloner.normalize_render(v) for v in (None, "", "AUTO", True, False, "never", "Always")],
                         ["always", "always", "auto", "always", "never", "never", "always"])   # exact (browser) is the default
        with self.assertRaises(ValueError):
            cloner.normalize_render("sometimes")


class AutoMode(CloneCase):
    def test_server_rendered_site_never_starts_the_browser(self):
        c = self.make("auto")
        c._plain_page = lambda url: (STATIC, url)
        c._ensure_browser = mock.Mock(side_effect=AssertionError("browser must not start"))
        c._browser_page = mock.Mock()
        self.assertEqual(c.get_page("https://example.com/")[0], STATIC)
        c.get_page("https://example.com/b")
        self.assertIs(c.use_browser, False)
        c._browser_page.assert_not_called()

    def test_javascript_site_switches_to_the_browser_for_every_page(self):
        c = self.make("auto")
        c._plain_page = lambda url: (SHELL, url)
        c._ensure_browser = mock.Mock(return_value=True)
        c._browser_page = mock.Mock(side_effect=lambda url: ("<p>rendered</p>", url))
        self.assertEqual(c.get_page("https://example.com/")[0], "<p>rendered</p>")
        self.assertEqual(c.get_page("https://example.com/b")[0], "<p>rendered</p>")
        self.assertEqual(c._browser_page.call_count, 2)
        self.assertIs(c.use_browser, True)

    def test_javascript_site_without_a_browser_is_saved_as_served(self):
        c = self.make("auto")
        c._plain_page = lambda url: (SHELL, url)
        c._ensure_browser = mock.Mock(return_value=False)
        self.assertEqual(c.get_page("https://example.com/")[0], SHELL)
        self.assertTrue(any("no browser" in l for l in c.log.lines))

    def test_always_and_never(self):
        c = self.make("never")
        c._plain_page = lambda url: ("plain", url)
        c._ensure_browser = mock.Mock(side_effect=AssertionError)
        self.assertEqual(c.get_page("https://example.com/")[0], "plain")
        c = self.make("always")
        c._ensure_browser = mock.Mock(return_value=True)
        c._browser_page = lambda url: ("browser", url)
        self.assertEqual(c.get_page("https://example.com/")[0], "browser")


class FailFast(CloneCase):
    def test_timeouts_are_not_retried_for_assets(self):
        with mock.patch.object(cloner, "http_get", side_effect=TimeoutError("slow")) as m, \
                mock.patch.object(cloner.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                cloner.fetch("http://x.test/a.png", retries=2, timeout=10, retry_timeouts=False)
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    def test_urlerror_wrapping_a_timeout_counts_as_a_timeout(self):
        err = urllib.error.URLError(TimeoutError("timed out"))
        with mock.patch.object(cloner, "http_get", side_effect=err) as m, mock.patch.object(cloner.time, "sleep"):
            with self.assertRaises(urllib.error.URLError):
                cloner.fetch("http://x.test/a", retry_timeouts=False)
        self.assertEqual(m.call_count, 1)

    def test_pages_still_retry_and_do_not_sleep_after_the_last_try(self):
        with mock.patch.object(cloner, "http_get", side_effect=TimeoutError("slow")) as m, \
                mock.patch.object(cloner.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                cloner.fetch("http://x.test/")
        self.assertEqual(m.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_asset_fetch_uses_short_timeout_and_few_retries(self):
        c = self.make()
        with mock.patch.object(cloner, "fetch", return_value=(b"x", "image/png", "u")) as f:
            c._get_bytes("https://example.com/a.png", None)
        self.assertEqual(f.call_args.kwargs, {"retries": cloner.ASSET_RETRIES, "timeout": cloner.ASSET_TIMEOUT,
                                              "retry_timeouts": False, "settings": c.http,
                                              "max_bytes": cloner.MAX_ASSET_BYTES})

    def test_a_404_does_not_fall_back_to_the_browser_but_a_403_does(self):
        c = self.make()
        c.page = mock.Mock()
        c.page.request.get.return_value = mock.Mock(ok=True, body=lambda: b"ok", headers={"content-type": "image/png"})
        for code, expect_fallback in ((404, False), (410, False), (403, True)):
            c.page.request.get.reset_mock()
            err = urllib.error.HTTPError("http://x/a", code, "x", {}, io.BytesIO())
            self.addCleanup(err.close)
            with mock.patch.object(cloner, "fetch", side_effect=err):
                if expect_fallback:
                    self.assertEqual(c._get_bytes("https://example.com/a.png", None)[0], b"ok")
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        c._get_bytes("https://example.com/a.png", None)
            self.assertEqual(c.page.request.get.called, expect_fallback, code)


class Cancel(CloneCase):
    def test_cancel_mid_crawl_keeps_finished_pages_and_leaves_no_markers(self):
        c = self.make()
        pages = {"https://example.com/": '<a href="/two">two</a><a href="/three">three</a>',
                 "https://example.com/two": '<img src="/pic.png">'}

        def get_page(url):
            if url.endswith("/two"):
                c.cancel()          # the user presses Stop while page two is being processed
            return pages[url], url
        c.get_page = get_page
        c.download_asset = cloner.Cloner.download_asset.__get__(c)
        c.run()
        self.assertTrue(c.cancelled)
        self.assertEqual(c.status, "cancelled")
        index = self.read(c, "index.html")
        self.assertNotIn("__cloner_page__", index)
        self.assertIn('href="https://example.com/two"', index)     # page two was never saved
        self.assertFalse(os.path.exists(os.path.join(c.site_dir, "two.html")))
        meta = json.loads(self.read(c, "meta.json"))
        self.assertEqual((meta["status"], meta["pages"]), ("cancelled", 1))

    def test_cancel_before_start_saves_nothing(self):
        c = self.make()
        c.get_page = mock.Mock(side_effect=AssertionError("must not fetch"))
        c.cancel()
        c.run()
        self.assertEqual(c.done_pages, 0)
        self.assertEqual(json.loads(self.read(c, "meta.json"))["status"], "cancelled")


class Bookkeeping(CloneCase):
    def test_meta_json_describes_the_clone_and_holds_no_secrets(self):
        c = self.make(max_pages=3)
        c.get_page = lambda url: ("<p>hi</p>", url)
        c.run()
        meta = json.loads(self.read(c, "meta.json"))
        self.assertEqual(meta["url"], "https://example.com/")
        self.assertEqual((meta["status"], meta["pages"], meta["max_pages"], meta["render"]), ("done", 1, 3, "never"))
        self.assertRegex(meta["cloned_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(meta["finished_at"], r"^\d{4}-")
        self.assertFalse({"cookie", "cookies", "headers", "authorization"} & set(meta))
        self.assertFalse(os.path.exists(os.path.join(c.site_dir, "meta.json.tmp")))

    def test_failed_crawl_is_recorded_as_failed(self):
        c = self.make()
        c._crawl = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            c.run()
        self.assertEqual(json.loads(self.read(c, "meta.json"))["status"], "failed")

    def test_report_lists_failed_assets_failed_pages_skips_and_links_left_online(self):
        c = self.make(max_pages=2)
        pages = {"https://example.com/": '<a href="/p2">2</a><a href="/p3">3</a><a href="/doc">d</a><img src="/gone.png">',
                 "https://example.com/p2": "<p>two</p>"}

        def get_page(url):
            if url.endswith("/doc"):
                return None
            return pages[url], url
        c.get_page = get_page
        c._get_bytes = mock.Mock(side_effect=OSError("404"))
        c.run()
        rep = json.loads(self.read(c, "report.json"))
        self.assertEqual([a["url"] for a in rep["failed_assets"]], ["https://example.com/gone.png"])
        self.assertEqual([a["url"] for a in rep["links_left_online"]], ["https://example.com/p3", "https://example.com/doc"])
        self.assertEqual(rep["counts"]["pages"], 2)
        self.assertEqual(rep["counts"]["failed_assets"], 1)

    def test_report_lists_are_capped_but_counts_are_exact(self):
        c = self.make()
        for i in range(cloner.REPORT_CAP + 25):
            c._note("failed_pages", {"url": str(i)})
        self.assertEqual(len(c.report["failed_pages"]), cloner.REPORT_CAP)
        self.assertEqual(c.report_counts["failed_pages"], cloner.REPORT_CAP + 25)


class PayloadCancel(unittest.TestCase):
    def job(self):
        return cloner.PayloadJob("a.com", "postgres", "postgres://u:p@h/db", True, True, True, 3000, root=tempfile.gettempdir(), owner="o")

    def test_cancel_kills_the_running_command_and_is_not_reported_as_an_error(self):
        j = self.job()
        j.proc = mock.Mock()
        with mock.patch.object(cloner, "kill_tree") as kill:
            j.cancel()
            j.cancel()      # twice: only the first counts
        kill.assert_called_once_with(j.proc)
        j.run = mock.Mock(side_effect=RuntimeError("command failed (exit 1)"))   # what a killed npm looks like
        cloner.run_payload_job(j)
        self.assertIsNone(j.error)
        self.assertTrue(j.finished and j.cancelled)
        self.assertIn("Cancelled", j.log.lines)

    def test_a_cancelled_job_does_not_start_the_next_command(self):
        j = self.job()
        j.proj = tempfile.gettempdir()
        j.cancel()
        with mock.patch.object(payload_gen, "run_cmd") as run_cmd:
            with self.assertRaises(cloner.Cancelled):
                j._cmd("npm install")
        run_cmd.assert_not_called()

    def test_run_cmd_can_really_be_killed(self):
        procs, result = [], {}

        def work():
            try:
                payload_gen.run_cmd(f'"{sys.executable}" -c "import time; time.sleep(60)"',
                                    tempfile.gettempdir(), lambda *_: None, on_start=procs.append)
            except RuntimeError as e:
                result["error"] = str(e)
        t = threading.Thread(target=work)
        t.start()
        for _ in range(50):
            if procs:
                break
            time.sleep(0.1)
        started = time.time()
        cloner.kill_tree(procs[0])
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - started, 8)
        self.assertIn("command failed", result["error"])

    def test_run_cmd_streams_output_and_hands_over_the_process(self):
        seen, lines = [], []
        payload_gen.run_cmd(f'"{sys.executable}" -c "print(123)"', tempfile.gettempdir(), lines.append, on_start=seen.append)
        self.assertEqual(len(seen), 1)
        self.assertIn("123", lines)

    def test_cancel_while_waiting_for_the_dev_server_stops_it(self):
        j = self.job()
        j.proj = tempfile.gettempdir()
        fake = mock.Mock()
        fake.poll.return_value = None
        fake.stdout = iter([])
        fake.wait.return_value = 0
        threading.Timer(0.3, j.cancel).start()
        with mock.patch.object(cloner.subprocess, "Popen", return_value=fake), \
                mock.patch.object(cloner, "port_in_use", return_value=False), \
                mock.patch.object(cloner, "stop_dev") as stop:
            with self.assertRaises(cloner.Cancelled):
                j.start_dev()
        stop.assert_called_with(j.key)


class Api(ServerCase):
    def test_jobs_lists_only_my_active_jobs(self):
        a, b = self.client(), self.client()
        root = os.path.join(self.data, a.folder)
        running = cloner.Cloner("https://a.com", render="never", root=root, owner=a.folder)
        done = cloner.Cloner("https://done.com", render="never", root=root, owner=a.folder)
        done.finished = True
        ids = [cloner.register_job(running), cloner.register_job(done)]
        status, body = a.json("GET", "/jobs")
        self.assertEqual(status, 200)
        self.assertEqual([(j["id"], j["kind"], j["site"], j["finished"]) for j in body["jobs"]],
                         [(ids[0], "clone", "a.com", False)])
        self.assertEqual(b.json("GET", "/jobs")[1], {"jobs": []})

    def test_cancel_endpoint_respects_ownership_and_finished_jobs(self):
        a, b = self.client(), self.client()
        job = cloner.Cloner("https://a.com", render="never", root=os.path.join(self.data, a.folder), owner=a.folder)
        jid = cloner.register_job(job)
        self.assertEqual(b.json("POST", "/jobs/cancel", {"id": jid})[0], 404)
        self.assertFalse(job.cancelled)
        self.assertEqual(a.json("POST", "/jobs/cancel", {"id": jid}), (200, {"cancelled": True}))
        self.assertTrue(job.cancelled)
        job.finished = True
        self.assertEqual(a.json("POST", "/jobs/cancel", {"id": jid}), (200, {"cancelled": False}))
        self.assertEqual(a.json("POST", "/jobs/cancel", {"id": "nope"})[0], 404)
        self.assertEqual(a.json("POST", "/jobs/cancel", {})[0], 404)

    def test_status_reports_cancelled_and_elapsed(self):
        a = self.client()
        job = cloner.Cloner("https://a.com", render="never", root=os.path.join(self.data, a.folder), owner=a.folder)
        jid = cloner.register_job(job)
        job.cancel()
        s = a.json("GET", f"/status?id={jid}")[1]
        self.assertTrue(s["cancelled"])
        self.assertGreaterEqual(s["elapsed"], 0)

    def test_clone_accepts_a_render_mode_and_rejects_nonsense(self):
        a = self.client()
        with mock.patch.object(cloner, "run_job"):
            status, body = a.json("POST", "/clone", {"url": "http://a.test", "render": "never"})
            self.assertEqual(status, 200)
            self.assertEqual(cloner.JOBS[body["id"]].render, "never")
            status, body = a.json("POST", "/clone", {"url": "http://b.test"})
            self.assertEqual(cloner.JOBS[body["id"]].render, "always")    # the default is the most faithful mode
        self.assertEqual(a.json("POST", "/clone", {"url": "http://c.test", "render": "sometimes"})[0], 400)

    def test_sites_list_includes_the_source_url_and_clone_time(self):
        a = self.client()
        self.make_site(a.folder, "a.com", {"index.html": "x", "meta.json": json.dumps(
            {"url": "https://a.com/", "cloned_at": "2026-12-12T09:00:00Z"})})
        site = a.json("GET", "/sites")[1]["sites"][0]
        self.assertEqual((site["url"], site["cloned_at"]), ("https://a.com/", "2026-12-12T09:00:00Z"))
        self.make_site(a.folder, "b.com")      # no meta.json (an older clone) still lists fine
        self.assertEqual([s["url"] for s in a.json("GET", "/sites")[1]["sites"]], ["https://a.com/", None])

    def test_bookkeeping_files_are_not_served_or_zipped(self):
        a = self.client()
        self.make_site(a.folder, "a.com", {"index.html": "<p>x</p>", "meta.json": "{}", "report.json": "{}",
                                           "sub/meta.json": "{}"})
        self.assertEqual(a.request("GET", f"/view/{a.folder}/a.com/meta.json")[0], 404)
        self.assertEqual(a.request("GET", f"/view/{a.folder}/a.com/report.json")[0], 404)
        self.assertEqual(a.request("GET", f"/view/{a.folder}/a.com/sub/meta.json")[0], 200)   # only the root ones
        _s, _r, body = a.request("GET", "/download/a.com.zip")
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(body)).namelist()), ["index.html", "sub/meta.json"])


if __name__ == "__main__":
    unittest.main()
