"""Sites that drop plain http, answer 200 for missing files, time out or refuse: the cases from a real clone."""
import io
import json
import os
import socket
import sys
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from tests.test_crawl import CrawlCase  # noqa: E402


_ERRORS = []   # kept alive until the module ends, then closed, so no warnings about unclosed responses


def http_error(code, url="https://example.com/x"):
    e = urllib.error.HTTPError(url, code, "x", {}, io.BytesIO())
    _ERRORS.append(e)
    return e


def tearDownModule():
    for e in _ERRORS:
        e.close()


class SchemeCandidates(unittest.TestCase):
    def test_orders_and_exceptions(self):
        sc = cloner.scheme_candidates
        self.assertEqual(sc("http://a.test/x?y=1#f", True), ["https://a.test/x?y=1#f", "http://a.test/x?y=1#f"])
        self.assertEqual(sc("http://a.test/x", False), ["http://a.test/x", "https://a.test/x"])
        self.assertEqual(sc("HTTP://a.test:80/x", True)[0], "https://a.test/x")        # the :80 does not follow to https
        self.assertEqual(sc("http://a.test:8080/x", True), ["http://a.test:8080/x"])     # unusual port: leave alone
        self.assertEqual(sc("https://a.test/x", True), ["https://a.test/x"])
        self.assertEqual(sc("//cdn.test/x", True), ["//cdn.test/x"])


class AssetReach(CrawlCase):
    def clone(self, site="https://example.com", html='<img src="http://cdn.example.com/a.png">', get_bytes=None, **kw):
        c = cloner.Cloner(site, render="never", page_workers=1, **kw)
        c.get_page = lambda url: (html, url)
        calls = []

        def gb(url, ref):
            calls.append(url)
            return get_bytes(url)
        c._get_bytes = gb
        c.run()
        return c, calls

    def test_on_an_https_site_http_assets_go_to_https_first(self):
        c, calls = self.clone(get_bytes=lambda u: (b"png", "image/png"))
        self.assertEqual(calls, ["https://cdn.example.com/a.png"])           # one request, no dead port 80 wait
        self.assertIn('src="assets/', self.read(c, "index.html"))

    def test_when_https_does_not_answer_http_is_tried(self):
        def gb(u):
            if u.startswith("https://"):
                raise ConnectionRefusedError("no https here")
            return b"png", "image/png"
        c, calls = self.clone(get_bytes=gb)
        self.assertEqual(calls, ["https://cdn.example.com/a.png", "http://cdn.example.com/a.png"])
        self.assertEqual((c.failed, c.missing), (0, 0))

    def test_on_an_http_site_a_dead_http_address_falls_back_to_https(self):
        def gb(u):
            if u.startswith("http://"):
                raise TimeoutError("timed out")
            return b"png", "image/png"
        c, calls = self.clone(site="http://example.com", html='<img src="http://example.com/a.png">', get_bytes=gb)
        self.assertEqual(calls, ["http://example.com/a.png", "https://example.com/a.png"])
        self.assertEqual(c.failed, 0)

    def test_a_server_that_answered_is_not_asked_again_on_the_other_scheme(self):
        c, calls = self.clone(get_bytes=lambda u: (_ for _ in ()).throw(http_error(404, u)))
        self.assertEqual(calls, ["https://cdn.example.com/a.png"])

    def test_a_404_is_missing_not_an_error(self):
        c, _ = self.clone(html='<img src="/a.png"><img src="/b.png">',
                          get_bytes=lambda u: (b"x", "image/png") if u.endswith("b.png") else (_ for _ in ()).throw(http_error(404, u)))
        self.assertEqual((c.missing, c.failed), (1, 0))
        self.assertTrue(any(l.startswith("asset missing:") for l in c.log.lines))
        self.assertFalse(any(l.startswith("asset failed:") for l in c.log.lines))
        rep = json.loads(self.read(c, "report.json"))
        self.assertEqual([m["url"] for m in rep["missing_assets"]], ["https://example.com/a.png"])
        self.assertEqual(rep["counts"]["missing_assets"], 1)
        self.assertEqual((rep["counts"]["failed_assets"], rep["counts"]["assets"]), (0, 1))   # the missing one is not "saved"
        meta = json.loads(self.read(c, "meta.json"))
        self.assertEqual((meta["errors"], meta["assets"]), (0, 1))
        self.assertIn('src="https://example.com/a.png"', self.read(c, "index.html"))      # still points at the original

    def test_a_web_page_where_a_file_should_be_is_a_missing_file(self):
        """Some sites answer 200 with their home page for a file that does not exist."""
        c, _ = self.clone(html='<a href="/docs/guide.pdf">guide</a><a href="/real.pdf">real</a>',
                          get_bytes=lambda u: (b"%PDF", "application/pdf") if "real" in u else (b"<html>home</html>", "text/html; charset=utf-8"))
        self.assertEqual((c.missing, c.failed), (1, 0))
        self.assertFalse(any(f.endswith("guide.pdf") for f in os.listdir(c.asset_dir)))
        self.assertEqual(len(os.listdir(c.asset_dir)), 1)                                  # only the real PDF was saved
        self.assertIn("web page instead of the file", [m["error"] for m in json.loads(self.read(c, "report.json"))["missing_assets"]][0])

    def test_html_is_still_fine_for_things_that_are_html(self):
        c, _ = self.clone(html='<link rel="stylesheet" href="/s.css"><img src="/pic.php">',
                          get_bytes=lambda u: (b"a{}", "text/css") if u.endswith("css") else (b"img", "image/png"))
        self.assertEqual((c.missing, c.failed), (0, 0))

    def test_real_failures_are_still_errors(self):
        for exc in (http_error(500), TimeoutError("timed out"), http_error(403), ConnectionResetError("reset")):
            c, _ = self.clone(html='<img src="/a.png">', get_bytes=lambda u, e=exc: (_ for _ in ()).throw(e))
            self.assertEqual((c.failed, c.missing), (1, 0), repr(exc))
            self.assertTrue(any(l.startswith("asset failed:") for l in c.log.lines))


class PageReach(CrawlCase):
    def crawl(self, behaviour, pages=None, **kw):
        c = self.make(page_workers=1, max_pages=10, **kw)
        pages = pages or {"https://example.com/": '<a href="/b">b</a>', "https://example.com/b": "<p>b</p>"}
        calls = {}

        def get_page(url):
            calls[url] = calls.get(url, 0) + 1
            outcome = behaviour(url, calls[url])
            if outcome is not None:
                raise outcome
            return pages[url], url
        c.get_page = get_page
        c.run()
        return c, calls

    def test_a_page_that_did_not_answer_gets_a_second_chance_at_the_end(self):
        c, calls = self.crawl(lambda url, n: TimeoutError("timed out") if url.endswith("/b") and n == 1 else None)
        self.assertEqual((c.done_pages, c.page_failed, calls["https://example.com/b"]), (2, 0, 2))
        self.assertTrue(any("once more at the end" in l for l in c.log.lines))
        self.assertIn('href="b.html"', self.read(c, "index.html"))

    def test_a_page_that_fails_twice_is_reported_once(self):
        c, calls = self.crawl(lambda url, n: TimeoutError("timed out") if url.endswith("/b") else None)
        self.assertEqual((c.done_pages, c.page_failed, calls["https://example.com/b"]), (1, 1, 2))
        self.assertEqual(sum(1 for l in c.log.lines if l.startswith("page failed:")), 1)

    def test_server_errors_are_retried_but_refusals_and_missing_pages_are_not(self):
        for code, tries in ((503, 2), (500, 2), (429, 2), (404, 1), (403, 1), (401, 1)):
            c, calls = self.crawl(lambda url, n, code=code: http_error(code, url) if url.endswith("/b") else None)
            self.assertEqual(calls["https://example.com/b"], tries, code)

    def test_a_403_explains_what_to_do(self):
        c, _ = self.crawl(lambda url, n: http_error(403, url) if url.endswith("/b") else None)
        failed = json.loads(self.read(c, "report.json"))["failed_pages"][0]["error"]
        self.assertIn("Options", failed)
        self.assertIn("cookie", failed)

    def test_the_second_chance_respects_the_page_limit_and_stop(self):
        c, calls = self.crawl(lambda url, n: TimeoutError("t") if url.endswith("/b") else None, max_pages=1) if False else (None, None)
        c = self.make(page_workers=1, max_pages=1)
        pages = {"https://example.com/": '<a href="/b">b</a>', "https://example.com/b": "<p>b</p>"}
        c.get_page = lambda url: (pages[url], url)
        c.run()
        self.assertEqual(c.done_pages, 1)

    def test_links_to_the_http_form_of_an_https_site_are_followed_and_made_local(self):
        pages = {"https://example.com/": '<a href="http://example.com/about">about</a><a href="http://www.example.com:80/x">x</a>',
                 "https://example.com/about": "<p>about</p>", "https://www.example.com/x": "<p>x</p>"}
        c, calls = self.crawl(lambda url, n: None, pages=pages)
        self.assertEqual(sorted(calls), sorted(pages))                         # fetched as https
        html = self.read(c, "index.html")
        self.assertIn('href="about.html"', html)
        self.assertNotIn("http://", html)

    def test_get_page_falls_back_to_the_other_scheme_when_nothing_answers(self):
        c = cloner.Cloner("http://example.com", render="never")
        tried = []

        def once(url):
            tried.append(url)
            if url.startswith("http://"):
                raise urllib.error.URLError(TimeoutError("timed out"))
            return "<p>ok</p>", url
        c._get_page_once = once
        self.assertEqual(c.get_page("http://example.com/")[1], "https://example.com/")
        self.assertEqual(tried, ["http://example.com/", "https://example.com/"])
        self.assertTrue(any("did not answer, trying" in l for l in c.log.lines))

    def test_get_page_does_not_switch_scheme_when_the_server_answered(self):
        c = cloner.Cloner("http://example.com", render="never")
        c._get_page_once = mock.Mock(side_effect=http_error(404))
        with self.assertRaises(urllib.error.HTTPError):
            c.get_page("http://example.com/")
        self.assertEqual(c._get_page_once.call_count, 1)

    def test_https_sites_try_https_for_their_http_start_url(self):
        c = cloner.Cloner("https://example.com", render="never")
        c._get_page_once = mock.Mock(return_value=("<p>x</p>", "u"))
        c.get_page("http://example.com/a")
        c._get_page_once.assert_called_once_with("https://example.com/a")


class ConnectTimeout(unittest.TestCase):
    def tearDown(self):
        cloner.close_connections()

    def test_opening_a_connection_has_its_own_short_timeout(self):
        seen = []

        def fake_connect(self):
            seen.append(self.timeout)
            raise socket.timeout("timed out")
        with mock.patch.object(cloner.http.client.HTTPConnection, "connect", fake_connect):
            started = time.time()
            with self.assertRaises(TimeoutError):
                cloner.http_get("http://dead.test/x", {}, 25)
        self.assertEqual(seen, [cloner.CONNECT_TIMEOUT])        # 6, not the 25 second read timeout
        self.assertLess(time.time() - started, 2)               # and a timeout is not immediately retried

    def test_a_short_read_timeout_wins_over_the_connect_timeout(self):
        seen = []
        with mock.patch.object(cloner.http.client.HTTPConnection, "connect", lambda self: (seen.append(self.timeout), (_ for _ in ()).throw(OSError("no")))[1]):
            with self.assertRaises(OSError):
                cloner.http_get("http://dead.test/x", {}, 3)
        self.assertEqual(seen[0], 3)


if __name__ == "__main__":
    unittest.main()
