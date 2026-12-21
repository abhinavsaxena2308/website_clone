"""Scroll-animation rebuilding. The browser side (reveal.SCAN_JS) is exercised against a real page in the
end-to-end run; these tests cover the Python side and the injected runtime."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
import payload_gen  # noqa: E402
import reveal  # noqa: E402
from tests.test_crawl import CrawlCase  # noqa: E402

TAGGED = ('<html><head><title>t</title></head><body><section data-cm-reveal="fade-up" '
          'style="--cm-dur:600ms;--cm-delay:100ms;--cm-hid:translate(0px, 40px) scale(1)">hi</section></body></html>')
STATIC = "<html><body><h1>Welcome</h1><p>" + "Plenty of real server-rendered text. " * 12 + "</p>{extra}</body></html>"


class Inject(unittest.TestCase):
    def test_runtime_is_added_once_and_only_when_something_is_tagged(self):
        out = reveal.inject(TAGGED)
        self.assertEqual(out.count('id="cm-reveal-css"'), 1)
        self.assertEqual(out.count('id="cm-reveal-head"'), 1)
        self.assertEqual(out.count('id="cm-reveal-body"'), 1)
        self.assertLess(out.index("cm-reveal-css"), out.index("</head>"))
        self.assertLess(out.index("cm-reveal-body"), out.index("</body>"))
        self.assertEqual(reveal.inject(out), out)                                # idempotent
        plain = "<html><head></head><body><p>x</p></body></html>"
        self.assertEqual(reveal.inject(plain), plain)

    def test_pages_without_head_or_body_tags_still_get_the_runtime(self):
        out = reveal.inject('<div data-cm-reveal="fade-in">x</div>')
        self.assertIn("cm-reveal-css", out)
        self.assertTrue(out.rstrip().endswith("</script>"))

    def test_everything_is_visible_unless_the_runtime_armed_itself(self):
        css = reveal.CSS
        base, armed = css.split("\n", 2)[1], css
        self.assertTrue(base.startswith("[data-cm-reveal]{opacity:1!important"))       # no class on <html> = visible
        for rule in ("html.cm-js [data-cm-reveal]:not(.cm-in)", "html.cm-js [data-cm-reveal].cm-in"):
            self.assertIn(rule, armed)
        self.assertIn("prefers-reduced-motion", reveal.HEAD_JS)                          # opts out of arming
        self.assertIn("IntersectionObserver", reveal.HEAD_JS)

    def test_scroll_hints(self):
        for html in ('<div data-aos="fade-up">', '<link href="/vendor/aos.min.css">', '<div class="a wow fadeIn">',
                     '<script src="gsap.min.js">', '<h2 class="animate__animated">', "ScrollTrigger.create({})"):
            self.assertTrue(reveal.SCROLL_HINTS.search(html), html)
        for html in ("<p>wow, what a page</p>", '<div class="shadow">', "<p>please reveal the answer</p>"):
            self.assertFalse(reveal.SCROLL_HINTS.search(html), html)


class CloneIntegration(CrawlCase):
    def test_tagged_pages_get_the_runtime_and_untagged_pages_do_not(self):
        c = self.make()
        out, _ = c.process_html(TAGGED, "https://example.com/")
        self.assertIn("cm-reveal-css", out)
        out, _ = c.process_html("<p>nothing animated</p>", "https://example.com/")
        self.assertNotIn("cm-reveal", out)

    def test_dry_run_and_animations_off_do_not_inject(self):
        c = self.make()
        c._tls.collect = []
        try:
            out, _ = c.process_html(TAGGED, "https://example.com/")
        finally:
            c._tls.collect = None
        self.assertNotIn("cm-reveal-css", out)
        off = self.make(animations=False)
        self.assertNotIn("cm-reveal-css", off.process_html(TAGGED, "https://example.com/")[0])

    def test_keeping_the_pages_own_scripts_turns_the_rebuild_off(self):
        self.assertFalse(self.make(keep_scripts=True).animations)
        self.assertTrue(self.make().animations)

    def test_auto_mode_renders_server_pages_that_use_an_animation_library(self):
        c = self.make(render="auto")
        c._plain_page = lambda url: (STATIC.format(extra='<div data-aos="fade-up">x</div>'), url)
        c._ensure_browser = mock.Mock(return_value=True)
        c._browser_page = mock.Mock(return_value=("<p>rendered</p>", "https://example.com/"))
        self.assertEqual(c.get_page("https://example.com/")[0], "<p>rendered</p>")
        self.assertIs(c.use_browser, True)
        self.assertTrue(any("animates on scroll" in l for l in c.log.lines))

    def test_without_a_browser_the_page_is_saved_as_served_and_the_user_is_told(self):
        c = self.make(render="auto")
        html = STATIC.format(extra='<div data-aos="fade-up">x</div>')
        c._plain_page = lambda url: (html, url)
        c._ensure_browser = mock.Mock(return_value=False)
        self.assertEqual(c.get_page("https://example.com/")[0], html)
        self.assertTrue(any("animations are not copied" in l for l in c.log.lines))

    def test_plain_pages_and_the_off_switch_keep_the_fast_path(self):
        for kw, extra in (({}, "<p>nothing special</p>"), ({"animations": False}, '<div data-aos="fade-up">x</div>')):
            c = self.make(render="auto", **kw)
            c._plain_page = lambda url, e=extra: (STATIC.format(extra=e), url)
            c._ensure_browser = mock.Mock(side_effect=AssertionError("browser must not start"))
            c.get_page("https://example.com/")
            self.assertIs(c.use_browser, False)

    def test_the_rebuild_is_counted_for_the_report_and_remembered_in_meta(self):
        c = self.make(render="always")
        c.page = mock.Mock()
        c.page.evaluate.return_value = {"marked": 7, "scanned": 90}
        c.page.content.return_value = "<p>x</p>"
        c.page.url = "https://example.com/"
        c._tls.responses = []
        c._ensure_browser = mock.Mock(return_value=True)
        c.carousels = False                           # sliders have their own tests
        c._browser_page_once("https://example.com/")
        c.page.evaluate.assert_any_call(reveal.SCAN_JS, 400)
        self.assertEqual(c.report_counts["scroll_animations"], 7)
        self.assertTrue(c._options()["animations"])


class CmsCarriesTheRuntime(unittest.TestCase):
    def test_the_head_script_and_style_reach_the_generated_project(self):
        page = reveal.inject(TAGGED.replace("<section", "<header>h</header><section", 1) + "")
        a = payload_gen.analyze_page(page)
        self.assertIn('id="cm-reveal-css"', a["headHtml"])
        self.assertIn('id="cm-reveal-head"', a["headHtml"])
        joined = a["beforeHtml"] + a["afterHtml"] + "".join(s["html"] for s in a["sections"])
        self.assertIn('id="cm-reveal-body"', joined)
        self.assertIn('data-cm-reveal="fade-up"', joined)

    def test_inline_css_variables_survive_content_extraction(self):
        c = payload_gen.extract_content('<section data-cm-reveal="fade-up" style="--cm-hid:translate(0px, 40px) scale(1)">Hi</section>')
        self.assertIn("--cm-hid:translate(0px, 40px) scale(1)", c["template"])
        self.assertEqual([t["value"] for t in c["texts"]], ["Hi"])


if __name__ == "__main__":
    unittest.main()
