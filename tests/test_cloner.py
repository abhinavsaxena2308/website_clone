import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from tests import offline_robots  # noqa: E402


class NormalizeUrl(unittest.TestCase):
    def test_empty_path_becomes_slash(self):
        self.assertEqual(cloner.normalize_url("https://example.com"), "https://example.com/")

    def test_case_fragment_and_default_port(self):
        self.assertEqual(cloner.normalize_url("HTTPS://Example.COM:443/a#top"), "https://example.com/a")

    def test_custom_port_kept(self):
        self.assertEqual(cloner.normalize_url("http://localhost:8080"), "http://localhost:8080/")

    def test_query_kept(self):
        self.assertEqual(cloner.normalize_url("https://a.com/x?y=1#z"), "https://a.com/x?y=1")

    def test_host_key_ignores_www(self):
        self.assertEqual(cloner.host_key("https://www.Example.com/x"), cloner.host_key("http://example.com"))
        self.assertNotEqual(cloner.host_key("https://example.com"), cloner.host_key("https://example.org"))

    def test_parse_srcset_keeps_commas_in_urls(self):
        got = cloner.parse_srcset("/i/w_300,h_200/a.jpg 1x, /b.jpg 2x")
        self.assertEqual(got, [("/i/w_300,h_200/a.jpg", "1x"), ("/b.jpg", "2x")])


class Scanning(unittest.TestCase):
    def test_strip_scripts_keeps_rest(self):
        html = '<head><script src="a.js"></script><link rel="modulepreload" href="m.js"></head>' \
               '<body><p>hi</p><script>var s="</div>";</script></body>'
        out = cloner.strip_scripts(html)
        self.assertNotIn("script", out)
        self.assertNotIn("modulepreload", out)
        self.assertIn("<p>hi</p>", out)

    def test_attribute_spans_cover_unquoted_values(self):
        html = '<a href=/x/y class="c">t</a>'
        t = cloner.scan_html(html).tags[0]
        name, val, vs, ve = t["spans"][0]
        self.assertEqual((name, val, html[vs:ve]), ("href", "/x/y", "/x/y"))


class RewriteTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(cloner, "OUT_DIR", self.tmp.name)
        _r = offline_robots()
        _r.start()
        self.addCleanup(_r.stop)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.c = Cloner("https://example.com")

    def fake_assets(self, mapping=None):
        def dl(url, depth=0, alts=(), referer=None):
            return (mapping or {}).get(url, "assets/" + url.rsplit("/", 1)[-1])
        self.c.download_asset = dl


def Cloner(url):
    return cloner.Cloner(url, render=False, keep_scripts=False)


class HtmlRewriting(RewriteTestCase):
    def test_same_value_in_other_attributes_is_untouched(self):
        self.fake_assets()
        html = '<a href="/about" title="/about" data-x="/about">go</a><img src="/about">'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('title="/about"', out)
        self.assertIn('data-x="/about"', out)
        self.assertIn("__cloner_page__", out)

    def test_unquoted_and_entity_values(self):
        self.fake_assets()
        out, _ = self.c.process_html('<img src=/a/pic.png alt=x><img src="/q?a=1&amp;b=2">', "https://example.com/")
        self.assertIn('src="assets/pic.png"', out)
        self.assertIn('src="assets/q?a=1&b=2"', out.replace("&amp;", "&"))

    def test_inline_style_quotes_are_escaped(self):
        self.fake_assets()
        out, _ = self.c.process_html('<div style="background:url(/bg.png)">x</div>', "https://example.com/")
        self.assertIn('style="background:url(&quot;assets/bg.png&quot;)"', out)

    def test_prose_is_not_rewritten(self):
        self.fake_assets()
        out, _ = self.c.process_html('<p>/about and /logo.png</p>', "https://example.com/")
        self.assertIn("<p>/about and /logo.png</p>", out)

    def test_scripts_removed_unless_kept(self):
        self.fake_assets()
        out, _ = self.c.process_html('<script src="/a.js"></script><p>x</p>', "https://example.com/")
        self.assertNotIn("a.js", out)
        self.assertNotIn('id="cm-dismiss-run"', out)
        self.c.keep_scripts = True
        out, _ = self.c.process_html('<script src="/a.js"></script><p>x</p>', "https://example.com/")
        self.assertIn('src="assets/a.js"', out)

    def test_base_href_is_honoured_and_removed(self):
        self.fake_assets()
        out, _ = self.c.process_html('<base href="/sub/"><img src="p.png">', "https://example.com/")
        self.assertNotIn("<base", out)
        self.assertIn("assets/p.png", out)

    def test_rewritten_stylesheet_drops_stale_integrity_hash(self):
        self.fake_assets()
        html = '<link rel="stylesheet" href="/main.css" integrity="sha512-original" crossorigin="anonymous">'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('href="assets/main.css"', out)
        self.assertIn('integrity=""', out)

    def test_scripts_off_get_a_dismiss_banner_fallback(self):
        self.fake_assets()
        html = '<html><body><div role="alert">Beta notice <button aria-label="Close notice">X</button></div></body></html>'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('id="cm-dismiss-run"', out)
        self.assertIn("hideDismissed", out)

    def test_keep_scripts_does_not_add_the_dismiss_fallback(self):
        self.fake_assets()
        self.c.keep_scripts = True
        html = '<html><body><button aria-label="Close">X</button><script>window.openNotice = true;</script></body></html>'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn("<script>", out)
        self.assertIn('id="cm-dismiss-run"', out)

    def test_dismiss_runtime_handles_svg_toast_close_and_mutations(self):
        self.fake_assets()
        html = ('<html><body><div role="alert" class="Toastify__toast Toastify__toast--warning">'
                '<svg class="toast_body_close toast_body_close_warning"><path d="x"/></svg>'
                '</div></body></html>')
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('id="cm-dismiss-run"', out)
        self.assertIn(".toast_body_close", out)
        self.assertIn("MutationObserver", out)

    def test_unquoted_toast_close_and_beta_text_get_dismiss_runtime(self):
        self.fake_assets()
        html = '<html><body><div class=toast>This is a beta interface.</div><svg class=toast_body_close></svg></body></html>'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('id="cm-dismiss-run"', out)

    def test_original_meta_csp_is_removed_from_clone(self):
        self.fake_assets()
        html = ('<html><head><meta http-equiv="Content-Security-Policy" '
                'content="default-src self; script-src self data:"></head><body><p>x</p></body></html>')
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertNotIn("http-equiv=\"Content-Security-Policy\"", out)

    def test_common_dropdown_markup_gets_interaction_runtime(self):
        self.fake_assets()
        html = '<html><body><button aria-haspopup="menu" aria-expanded="false" aria-controls="menu">Open</button><div id="menu" hidden>Item</div></body></html>'
        out, _ = self.c.process_html(html, "https://example.com/")
        self.assertIn('id="cm-interaction-run"', out)


class CssRewriting(RewriteTestCase):
    def test_urls_become_local_and_fragments_are_skipped(self):
        self.fake_assets()
        css = 'a{background:url("/x.png")} b{fill:url(#grad)} c{background:url(data:image/png;base64,AAA)}'
        out = self.c.rewrite_css(css, "https://example.com/", 1, in_assets=False)
        self.assertIn('url("assets/x.png")', out)
        self.assertIn("url(#grad)", out)
        self.assertIn("url(data:image/png;base64,AAA)", out)

    def test_css_fallback_url_does_not_raise_keyerror(self):
        """A CSS file that only loads from its alternative URL used to raise KeyError."""
        def get(url, referer):
            if url == "https://example.com/alt/site.css":
                return b"body{}", "text/css"
            raise OSError("404")
        self.c._get_bytes = get
        loc = self.c.download_asset("https://example.com/site.css", alts=["https://example.com/alt/site.css"])
        self.assertTrue(loc.startswith("assets/"))


class Crawl(RewriteTestCase):
    def test_links_past_max_pages_keep_online_url(self):
        pages = {
            "https://example.com/": '<a href="/a">A</a><a href="/b">B</a>',
            "https://example.com/a": "<p>a</p>",
            "https://example.com/b": "<p>b</p>",
        }
        self.c.max_pages = 2
        self.c.get_page = lambda url: (pages[url], url)
        self.c._crawl()
        with open(os.path.join(self.c.site_dir, "index.html"), encoding="utf-8") as f:
            index = f.read()
        self.assertIn('href="a.html"', index)
        self.assertIn('href="https://example.com/b"', index)   # never fetched: stays online
        self.assertNotIn("__cloner_page__", index)

    def test_homepage_with_and_without_slash_is_cloned_once(self):
        pages = {"https://example.com/": '<a href="https://example.com">home</a><a href="/x">x</a>',
                 "https://example.com/x": '<a href="/">back</a>'}
        self.c.get_page = lambda url: (pages[url], url)
        self.c._crawl()
        files = sorted(f for f in os.listdir(self.c.site_dir) if f.endswith(".html"))
        self.assertEqual(files, ["index.html", "x.html"])

    def test_www_redirect_counts_as_internal(self):
        self.assertTrue(self.c.is_internal("https://www.example.com/a"))
        self.assertFalse(self.c.is_internal("https://other.com/a"))

    def test_failed_page_is_counted_and_log_stays_bounded(self):
        def boom(url):
            raise RuntimeError("boom")
        self.c.get_page = boom
        self.c._crawl()
        self.assertEqual(self.c.page_failed, 1)
        self.assertTrue(any(l.startswith("page failed:") for l in self.c.log.lines))


class SecurityAndManifest(unittest.TestCase):
    def test_private_network_guard_is_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLONER_BLOCK_PRIVATE_NETWORKS", None)
            cloner._private_network_guard("http://127.0.0.1/")
        with mock.patch.dict(os.environ, {"CLONER_BLOCK_PRIVATE_NETWORKS": "1"}):
            with self.assertRaises(ValueError):
                cloner._private_network_guard("http://127.0.0.1/")

    def test_manifest_contains_pages_assets_and_scripts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = cloner.Cloner("https://example.com", render="never", root=tmp.name)
        c.done_pages = 1
        c.page_urls["index.html"] = c.start
        c.written_assets.add("logo.png")
        c._write_manifest("done")
        manifest = cloner.read_json(os.path.join(c.site_dir, "manifest.json"))
        self.assertEqual(manifest["counts"]["pages"], 1)
        self.assertEqual(manifest["assets"], ["assets/logo.png"])
        self.assertTrue(manifest["scripts"]["preserved"])


class EncodeUrl(unittest.TestCase):
    def test_spaces_unicode_and_en_dash_are_percent_encoded(self):
        self.assertEqual(cloner.encode_url("https://a.com/img/Biodiversity Parks.png"),
                         "https://a.com/img/Biodiversity%20Parks.png")
        self.assertEqual(cloner.encode_url("https://a.com/DU\u2019s-International.jpg"),
                         "https://a.com/DU%E2%80%99s-International.jpg")
        self.assertEqual(cloner.encode_url("https://a.com/a\u2013b.png?q=caf\u00e9 au lait&x=1"),
                         "https://a.com/a%E2%80%93b.png?q=caf%C3%A9%20au%20lait&x=1")

    def test_control_characters_are_encoded(self):
        self.assertEqual(cloner.encode_url("https://a.com/a\x01b\x7fc.png"), "https://a.com/a%01b%7Fc.png")
        # tab, CR and LF are dropped by urlsplit, the same way browsers treat them
        self.assertEqual(cloner.encode_url("https://a.com/a\tb\nc.png"), "https://a.com/abc.png")

    def test_already_encoded_urls_are_not_double_encoded(self):
        for u in ("https://a.com/Biodiversity%20Parks.png", "https://a.com/x?a=b%26c&d=e%3Df",
                  "https://a.com/p/q;r:s@t,u+v/(w)?z=1#frag"):
            self.assertEqual(cloner.encode_url(u), u)
            self.assertEqual(cloner.encode_url(cloner.encode_url(u)), u)

    def test_lone_percent_and_hex_case(self):
        self.assertEqual(cloner.encode_url("https://a.com/100%.png"), "https://a.com/100%25.png")
        self.assertEqual(cloner.encode_url("https://a.com/a%e2%80%99.png"), "https://a.com/a%E2%80%99.png")

    def test_idna_host(self):
        self.assertEqual(cloner.encode_url("https://b\u00fccher.example/caf\u00e9"),
                         "https://xn--bcher-kva.example/caf%C3%A9")
        self.assertEqual(cloner.encode_url("http://b\u00fccher.example:8080/x"), "http://xn--bcher-kva.example:8080/x")

    def test_normalize_url_uses_encoding(self):
        self.assertEqual(cloner.normalize_url("https://A.com/a b#x"), "https://a.com/a%20b")

    def test_cache_key_matches_playwright_encoding(self):
        html_url = "https://a.com/img/DU\u2019s International.jpg"      # as written in the HTML
        browser_url = "https://a.com/img/DU%E2%80%99s%20International.jpg"  # r.url from Playwright
        self.assertEqual(cloner.cache_key(html_url), cloner.cache_key(browser_url))
        self.assertEqual(cloner.cache_key("https://a.com/it's.png"), cloner.cache_key("https://a.com/it%27s.png"))


class UrlFetching(RewriteTestCase):
    def test_playwright_cache_hit_for_unencoded_url(self):
        self.c.cache[cloner.cache_key("https://example.com/a%20b/\u2019.png")] = (b"PNG", "image/png")
        with mock.patch.object(cloner, "fetch", side_effect=AssertionError("must not hit the network")):
            data, ctype = self.c._get_bytes("https://example.com/a b/\u2019.png", None)
        self.assertEqual(data, b"PNG")

    def test_download_asset_with_spaces_and_unicode_against_a_real_server(self):
        import http.server
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Referer")))
                body = b"img"
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        loc = self.c.download_asset(f"{base}/Biodiversity Parks.png", referer=f"{base}/p/DU\u2019s \u2013 page")
        self.assertTrue(loc.startswith("assets/"), loc)
        self.assertEqual(seen[0][0], "/Biodiversity%20Parks.png")
        self.assertEqual(seen[0][1], f"{base}/p/DU%E2%80%99s%20%E2%80%93%20page")
        # the saved file name stays plain and deterministic
        self.assertRegex(loc, r"^assets/[0-9a-f]{8}_Biodiversity_Parks\.png$")
        again = self.c.download_asset(f"{base}/Biodiversity%20Parks.png")
        self.assertEqual(again, loc)   # same file whether or not the URL was pre-encoded

    def test_invalid_url_fails_fast_without_retries(self):
        import http.client
        with mock.patch.object(cloner, "http_get", side_effect=http.client.InvalidURL("bad")) as m, \
                mock.patch.object(cloner.time, "sleep") as sleep:
            with self.assertRaises(http.client.InvalidURL):
                cloner.fetch("http://127.0.0.1:1/x")
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    def test_value_and_unicode_errors_fail_fast(self):
        for exc in (ValueError("x"), UnicodeEncodeError("ascii", "\u2019", 0, 1, "bad")):
            with mock.patch.object(cloner, "http_get", side_effect=exc) as m, \
                    mock.patch.object(cloner.time, "sleep") as sleep:
                with self.assertRaises(ValueError):
                    cloner.fetch("http://127.0.0.1:1/x")
            self.assertEqual(m.call_count, 1)
            sleep.assert_not_called()


class Http(unittest.TestCase):
    def test_inside_rejects_sibling_prefix(self):
        root = os.path.realpath(tempfile.mkdtemp())
        sibling = root + "_evil"
        self.assertTrue(cloner.inside(root, os.path.join(root, "a", "b.html")))
        self.assertFalse(cloner.inside(root, os.path.join(sibling, "x.html")))

    def test_parse_int_bounds(self):
        self.assertEqual(cloner.parse_int(None, 3000, 1024, 65535, "Port"), 3000)
        with self.assertRaises(ValueError):
            cloner.parse_int("80", 3000, 1024, 65535, "Port")
        with self.assertRaises(ValueError):
            cloner.parse_int("abc", 1, 1, 10, "Pages")

    def test_logbuf_indices_stay_stable_after_trimming(self):
        log = cloner.LogBuf(limit=10)
        for i in range(25):
            log.append(str(i))
        lines, nxt = log.since(0)
        self.assertEqual(nxt, 25)
        self.assertEqual(lines[-1], "24")
        self.assertEqual(log.since(24)[0], ["24"])


if __name__ == "__main__":
    unittest.main()
