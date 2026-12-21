"""Crawler hardening: limits, encodings, odd names, retries, crashes and runaway jobs."""
import errno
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
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from tests import offline_robots  # noqa: E402
from tests.test_crawl import CrawlCase, serve  # noqa: E402


class Sized(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/big":
            body = b"x" * 300_000
        elif self.path == "/bomb":
            body = gzip.compress(b"\0" * 5_000_000)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        elif self.path == "/chunked-big":   # no Content-Length: only the running total can stop it
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for _ in range(10):
                self.wfile.write(b"%x\r\n" % 100_000 + b"y" * 100_000 + b"\r\n")
            return self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/limited":
            self.server.hits = getattr(self.server, "hits", 0) + 1
            if self.server.hits == 1:
                self.send_response(429)
                self.send_header("Retry-After", "1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"ok"
        else:
            body = b"small"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Limits(unittest.TestCase):
    def setUp(self):
        self.addCleanup(cloner.close_connections)
        self.srv = serve(Sized)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_a_declared_oversize_response_is_refused_before_it_is_read(self):
        with self.assertRaises(cloner.TooLarge):
            cloner.http_get(f"{self.base}/big", {}, 5, max_bytes=100_000)
        self.assertEqual(cloner.http_get(f"{self.base}/small", {}, 5, max_bytes=100_000)[0], b"small")   # connection recovered

    def test_an_undeclared_oversize_response_is_stopped_while_reading(self):
        with self.assertRaises(cloner.TooLarge):
            cloner.http_get(f"{self.base}/chunked-big", {}, 5, max_bytes=300_000)

    def test_a_gzip_bomb_is_stopped(self):
        with self.assertRaises(cloner.TooLarge):
            cloner.http_get(f"{self.base}/bomb", {}, 5, max_bytes=1_000_000)

    def test_too_large_is_not_retried(self):
        with mock.patch.object(cloner.time, "sleep") as sleep:
            with self.assertRaises(cloner.TooLarge):
                cloner.fetch(f"{self.base}/big", max_bytes=1000)
        sleep.assert_not_called()

    def test_retry_after_is_honoured(self):
        slept = []
        with mock.patch.object(cloner.time, "sleep", side_effect=slept.append):
            body = cloner.fetch(f"{self.base}/limited")[0]
        self.assertEqual(body, b"ok")
        self.assertEqual(slept, [1.0])

    def test_retry_after_is_capped_and_ignored_when_not_a_number(self):
        def err(value):
            e = urllib.error.HTTPError("u", 429, "x", {"Retry-After": value}, io.BytesIO())
            self.addCleanup(e.close)
            return e
        self.assertEqual(cloner._retry_after(err("9999")), 30.0)
        self.assertIsNone(cloner._retry_after(err("Wed, 21 Oct 2026 07:28:00 GMT")))
        e500 = urllib.error.HTTPError("u", 500, "x", {"Retry-After": "5"}, io.BytesIO())
        self.addCleanup(e500.close)
        self.assertIsNone(cloner._retry_after(e500))

    def test_backoff_has_jitter(self):
        slept = []
        err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO())
        self.addCleanup(err.close)
        with mock.patch.object(cloner, "http_get", side_effect=err), mock.patch.object(cloner.time, "sleep", side_effect=slept.append):
            with self.assertRaises(urllib.error.HTTPError):
                cloner.fetch("http://x.test/", retries=4)
        self.assertEqual(len(slept), 3)
        for i, s in enumerate(slept):
            self.assertTrue(1.5 * (i + 1) * 0.8 <= s <= 1.5 * (i + 1) * 1.2, (i, s))


class Encoding(unittest.TestCase):
    def test_declared_charsets(self):
        latin = "café".encode("latin-1")
        self.assertEqual(cloner.decode_body(latin, "text/html; charset=ISO-8859-1"), "café")
        self.assertEqual(cloner.decode_body(b'<meta charset="windows-1252">' + latin, "text/html"), '<meta charset="windows-1252">café')
        self.assertEqual(cloner.decode_body(b'<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">' + latin, "").endswith("café"), True)
        self.assertEqual(cloner.decode_body(b'@charset "iso-8859-1"; a{content:"' + latin + b'"}', "text/css").count("é"), 1)

    def test_bom_and_utf8(self):
        self.assertEqual(cloner.decode_body(b"\xef\xbb\xbfcaf\xc3\xa9", ""), "café")
        self.assertEqual(cloner.decode_body("café".encode("utf-16"), ""), "café")
        self.assertEqual(cloner.decode_body("日本語".encode("utf-8"), "text/html"), "日本語")

    def test_undeclared_latin1_falls_back_instead_of_mojibake(self):
        self.assertEqual(cloner.decode_body("café – “ok”".encode("cp1252"), "text/html"), "café – “ok”")

    def test_an_unknown_charset_name_does_not_crash(self):
        self.assertEqual(cloner.decode_body(b"abc", "text/html; charset=nonsense-9"), "abc")


class FileNames(CrawlCase):
    def name(self, url, c=None):
        c = c or self.make()
        return c.page_name(url)

    def test_long_reserved_and_case_clashing_names(self):
        c = self.make()
        long = self.name("https://example.com/" + "a" * 400, c)
        self.assertLessEqual(len(long), 120)
        self.assertEqual(self.name("https://example.com/" + "a" * 400, c), long)             # stable
        self.assertNotEqual(self.name("https://example.com/" + "a" * 399 + "b", c), long)    # still unique
        self.assertEqual(self.name("https://example.com/con", c), "_con.html")
        self.assertEqual(self.name("https://example.com/NUL", c), "_NUL.html")
        a, b = self.name("https://example.com/About", c), self.name("https://example.com/about", c)
        self.assertNotEqual(a.lower(), b.lower())

    def test_pages_with_hostile_names_are_actually_writable(self):
        c = self.make(page_workers=1, max_pages=10)
        pages = {"https://example.com/": '<a href="/con">c</a><a href="/Aux">a</a><a href="/%s">l</a>' % ("z" * 400),
                 "https://example.com/con": "<p>c</p>", "https://example.com/Aux": "<p>a</p>",
                 "https://example.com/" + "z" * 400: "<p>l</p>"}
        c.get_page = lambda url: (pages[url], url)
        c.run()
        self.assertEqual((c.done_pages, c.page_failed), (4, 0))


class Traps(CrawlCase):
    def test_endless_url_patterns_stay_online(self):
        c = self.make()
        links = []
        for path in ("/a/b/a/b/a/b/a/b", "/x/x/x/x/x", "/" + "/".join("s" * (i + 1) for i in range(20)), "/q?" + "a" * 2100, "/fine/page"):
            out = c._link_value(path, "https://example.com/", None, "https://example.com/", links)
            if "fine" in path:
                self.assertTrue(out.startswith(cloner.PAGE_MARK))
            else:
                self.assertEqual(out, "https://example.com" + path, path)
        self.assertEqual(links, ["https://example.com/fine/page"])

    def test_the_link_set_is_bounded(self):
        c = self.make(page_workers=1, max_pages=3)
        pages = {"https://example.com/": "".join(f'<a href="/p{i}">x</a>' for i in range(50))}
        for i in range(50):
            pages[f"https://example.com/p{i}"] = "<p>x</p>"
        c.get_page = lambda url: (pages[url], url)
        with mock.patch.object(cloner, "MAX_SEEN", 10):
            c.run()
        self.assertEqual(c.done_pages, 3)


class Disk(CrawlCase):
    def test_a_full_disk_ends_the_clone_with_a_clear_message(self):
        c = self.make(page_workers=2, max_pages=5)
        c.get_page = lambda url: ('<img src="/a.png">', url)
        c._get_bytes = lambda url, ref: (b"x", "image/png")
        real_open = open

        def full(path, mode="r", *a, **kw):
            if "wb" in mode:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, mode, *a, **kw)
        with mock.patch("builtins.open", full):
            with self.assertRaises(cloner.DiskFull) as ctx:
                c.run()
        self.assertIn("disk is full", str(ctx.exception))

    def test_one_unwritable_asset_does_not_sink_the_page(self):
        c = self.make(page_workers=1)
        c.get_page = lambda url: ('<img src="/a.png"><img src="/b.png"><p>text</p>', url)
        c._get_bytes = lambda url, ref: (b"x", "image/png")
        real_open = open

        def flaky(path, mode="r", *a, **kw):
            if "wb" in mode and "a.png" in str(path):
                pass
            if "wb" in mode and str(path).endswith("_a.png"):
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_open(path, mode, *a, **kw)
        with mock.patch("builtins.open", flaky):
            c.run()
        self.assertEqual((c.done_pages, c.failed), (1, 1))
        html = self.read(c, "index.html")
        self.assertIn('src="https://example.com/a.png"', html)     # the unwritable file stays online
        self.assertIn('src="assets/', html)                          # the other was saved
        rep = json.loads(self.read(c, "report.json"))
        self.assertIn("could not be saved", rep["failed_assets"][0]["error"])

    def test_the_size_limit_keeps_the_rest_online(self):
        c = self.make(page_workers=1, asset_workers=1)
        c.get_page = lambda url: (''.join(f'<img src="/{i}.png">' for i in range(5)), url)
        c._get_bytes = lambda url, ref: (b"x" * 400, "image/png")
        with mock.patch.object(cloner, "MAX_SITE_BYTES", 1000):
            c.run()
        saved = self.read(c, "index.html").count('src="assets/')
        self.assertTrue(1 <= saved < 5, saved)
        self.assertTrue(any("size limit" in l for l in c.log.lines))
        self.assertEqual(sum(1 for l in c.log.lines if "size limit" in l), 1)    # said once


class Runaway(CrawlCase):
    def test_a_clone_past_its_time_limit_stops_with_the_work_so_far(self):
        c = self.make(page_workers=2, max_pages=200)
        c.timeout_s = 0.8
        pages = {"https://example.com/": "".join(f'<a href="/p{i}">x</a>' for i in range(100))}
        for i in range(100):
            pages[f"https://example.com/p{i}"] = "<p>x</p>"

        def get_page(url):
            time.sleep(0.15)
            return pages[url], url
        c.get_page = get_page
        started = time.time()
        c.run()
        self.assertLess(time.time() - started, 6)
        self.assertTrue(c.timed_out and c.cancelled)
        self.assertTrue(0 < c.done_pages < 100)
        self.assertTrue(any("time limit" in l for l in c.log.lines))
        self.assertFalse(any("stopped by you" in l for l in c.log.lines))
        self.assertNotIn("__cloner_page__", self.read(c, "index.html"))

    def test_the_limit_can_be_switched_off(self):
        with mock.patch.dict(os.environ, {"CLONER_JOB_TIMEOUT_MIN": "0"}):
            self.assertEqual(self.make().timeout_s, 0)
        with mock.patch.dict(os.environ, {"CLONER_JOB_TIMEOUT_MIN": "5"}):
            self.assertEqual(self.make().timeout_s, 300)
        with mock.patch.dict(os.environ, {"CLONER_JOB_TIMEOUT_MIN": ""}):
            self.assertEqual(self.make().timeout_s, 7200)


class BrowserCrash(CrawlCase):
    def test_a_dead_browser_is_restarted_once(self):
        c = self.make()
        calls = []

        def once(url):
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError("Page.goto: Target page, context or browser has been closed")
            return "<p>ok</p>", url
        c._browser_page_once = once
        c._close_browser = mock.Mock()
        c._ensure_browser = mock.Mock(return_value=True)
        self.assertEqual(c._browser_page("https://example.com/")[0], "<p>ok</p>")
        self.assertEqual(len(calls), 2)
        c._close_browser.assert_called_once()

    def test_other_errors_and_cancels_are_not_retried(self):
        c = self.make()
        for exc in (RuntimeError("net::ERR_NAME_NOT_RESOLVED"), cloner.Cancelled()):
            c._browser_page_once = mock.Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                c._browser_page("https://example.com/")
            self.assertEqual(c._browser_page_once.call_count, 1)

    def test_a_second_crash_is_reported(self):
        c = self.make()
        c._browser_page_once = mock.Mock(side_effect=RuntimeError("Page crashed"))
        c._close_browser = mock.Mock()
        c._ensure_browser = mock.Mock(return_value=True)
        with self.assertRaises(RuntimeError):
            c._browser_page("https://example.com/")
        self.assertEqual(c._browser_page_once.call_count, 2)


if __name__ == "__main__":
    unittest.main()
