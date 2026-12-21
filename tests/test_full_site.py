"""'Clone the whole website': links plus sitemap (index, gzip child), no page count."""
import gzip
import http.server
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from tests import offline_robots  # noqa: E402

PAGE = "<!doctype html><html><head><title>{t}</title></head><body><h1>{t}</h1>{links}</body></html>"


class Site(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def make_site():
    srv = Site(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    # index links only to /a; /orphan and /deep/x exist only in the sitemap; /other-host is another site
    pages = {
        "/": PAGE.format(t="home", links='<a href="/a">a</a>'),
        "/a": PAGE.format(t="a", links='<a href="/a/b">b</a>'),
        "/a/b": PAGE.format(t="b", links=""),
        "/orphan": PAGE.format(t="orphan", links=""),
        "/deep/x": PAGE.format(t="deepx", links=""),
    }
    index = ("<sitemapindex><sitemap><loc>%s/sm1.xml</loc></sitemap><sitemap><loc>%s/sm2.xml.gz</loc></sitemap>"
             "</sitemapindex>" % (base, base)).encode()
    sm1 = ("<urlset><url><loc>%s/orphan</loc></url><url><loc>%s/doc.pdf</loc></url>"
           "<url><loc>http://elsewhere.invalid/x</loc></url></urlset>" % (base, base)).encode()
    sm2 = gzip.compress(("<urlset><url><loc>%s/deep/x</loc></url></urlset>" % base).encode())

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            body, ctype = None, "text/html; charset=utf-8"
            if path == "/sitemap.xml":
                body, ctype = index, "application/xml"
            elif path == "/sm1.xml":
                body, ctype = sm1, "application/xml"
            elif path == "/sm2.xml.gz":
                body, ctype = sm2, "application/gzip"
            elif path in pages:
                body = pages[path].encode()
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv.RequestHandlerClass = H
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, base


class FullSite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.srv, self.base = make_site()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = offline_robots()
        p.start()
        self.addCleanup(p.stop)

    def clone(self, **kw):
        c = cloner.Cloner(self.base, render="never", root=self.tmp.name, **kw)
        c.run()
        return c

    def test_whole_site_reaches_pages_only_the_sitemap_knows(self):
        c = self.clone(full_site=True)
        titles = sorted(os.path.basename(u) or "home" for u in c.page_urls.values())
        self.assertEqual(c.done_pages, 5, c.log.since(0)[0][-8:])
        self.assertEqual(titles, ["a", "b", "home", "orphan", "x"])
        self.assertEqual(c.max_pages, cloner.FULL_SITE_MAX)

    def test_normal_mode_does_not_read_the_sitemap(self):
        c = self.clone(max_pages=50)
        self.assertEqual(c.done_pages, 3)   # home, a, b only

    def test_other_hosts_and_documents_in_the_sitemap_are_ignored(self):
        c = self.clone(full_site=True)
        urls = " ".join(c.page_urls.values())
        self.assertNotIn("elsewhere", urls)
        self.assertNotIn("doc.pdf", urls)

    def test_missing_sitemap_falls_back_to_links(self):
        with mock.patch.object(cloner.Cloner, "_sitemap_urls", return_value=[]):
            c = self.clone(full_site=True)
        self.assertEqual(c.done_pages, 3)

    def test_full_site_is_recorded_for_refresh(self):
        c = self.clone(full_site=True)
        self.assertTrue(c._options()["full_site"])


if __name__ == "__main__":
    unittest.main()
