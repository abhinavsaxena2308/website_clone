"""Slider copying and page settling: the parts that need no browser (the browser parts are in test_browser_e2e.py)."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import carousel  # noqa: E402
import cloner  # noqa: E402
import fidelity  # noqa: E402
import reveal  # noqa: E402
from tests import offline_robots  # noqa: E402
from tests.test_crawl import CrawlCase  # noqa: E402


class Autoplay(unittest.TestCase):
    def test_interval_from_the_times_slides_changed(self):
        self.assertEqual(carousel.autoplay_interval([]), 0)
        self.assertEqual(carousel.autoplay_interval([4500, 9000, 13500]), 4500)
        self.assertEqual(carousel.autoplay_interval([1200, 6300, 11300]), 5000)          # the median gap, to 100 ms
        self.assertEqual(carousel.autoplay_interval([13500, 4500, 9000]), 4500)          # order does not matter
        self.assertEqual(carousel.autoplay_interval([3000]), 3000)                       # one change: at least this long
        self.assertEqual(carousel.autoplay_interval([400]), 1500)                        # never absurdly fast

    def test_only_what_differs_between_slides_is_kept(self):
        snap = lambda **els: {"els": els, "hash": 0, "untagged": 0, "count": len(els)}
        same = {"a": {"class": "x"}}
        a = snap(**{"1": {"a": {"class": "on"}}, "2": {"a": {"class": "off"}}, "3": same})
        b = snap(**{"1": {"a": {"class": "off"}}, "2": {"a": {"class": "on"}}, "3": same})
        states = carousel._diff_states([a, b])
        self.assertEqual(set(states[0]), {"1", "2"})                                     # element 3 never changes: left out
        self.assertEqual(states[1]["1"], {"a": {"class": "off"}})
        self.assertEqual(carousel._diff_states([a, a]), [{}, {}])


class Inject(unittest.TestCase):
    PAGE = '<html><body><div data-cm-carousel="0"></div><script type="application/json" id="cm-carousel-data">[]</script></body></html>'

    def test_the_runtime_is_added_once_and_only_when_there_is_data(self):
        out = carousel.inject(self.PAGE)
        self.assertEqual(out.count('id="cm-carousel-run"'), 1)
        self.assertLess(out.index("cm-carousel-run"), out.index("</body>"))
        self.assertEqual(carousel.inject(out), out)
        plain = "<html><body><p>x</p></body></html>"
        self.assertEqual(carousel.inject(plain), plain)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_runtime_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.js")
            with open(path, "w", encoding="utf-8") as f:
                f.write(carousel.RUNTIME_JS)
            r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("DISCOVER_JS", "PREPARE_JS", "HASH_JS", "SNAP_JS", "VISUAL_JS", "FINISH_JS", "RESTORE_JS", "CLEAN_JS"):
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "s.js")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("const f = (" + getattr(carousel, name) + ");")
                r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{name}: {r.stderr}")

    def test_the_replay_data_survives_script_stripping_but_page_scripts_do_not(self):
        html = ('<html><head><script src="/app.js"></script></head><body><p>x</p><script>evil()</script>'
                '<script type="application/json" id="cm-carousel-data">[{"id":"0"}]</script>'
                '<script id="other">1</script></body></html>')
        out = cloner.strip_scripts(html)
        self.assertIn('id="cm-carousel-data"', out)
        self.assertNotIn("evil()", out)
        self.assertNotIn("app.js", out)
        self.assertNotIn('id="other"', out)


class FakePage:
    """Plays the part of a Playwright page showing a slider with `slides` slides, to test the orchestration."""

    def __init__(self, slides=3, dots=3, arrows=False, structure_changes=False, nothing_changes=False):
        self.slides, self.dots, self.arrows = slides, dots, arrows
        self.structure_changes, self.nothing_changes = structure_changes, nothing_changes
        self.cur, self.clicks, self.finished, self.cleaned, self.evals = 0, [], None, 0, 0
        self.mouse = mock.Mock()

    def snap(self):
        i = 0 if self.nothing_changes else self.cur
        els = {str(n): {"a": {"class": "on" if n == i else "off"}} for n in range(self.slides)}
        els["9"] = {"a": {"class": "frame"}}
        return {"hash": hash(str(els)) & 0xFFFF, "els": els, "untagged": 3 if self.structure_changes and self.cur else 0, "count": 10}

    def evaluate(self, script, arg=None):
        self.evals += 1
        if script is carousel.DISCOVER_JS:
            return [{"k": 0, "slides": self.slides, "dots": self.dots, "next": self.arrows, "prev": False, "name": "hero", "elements": 12}]
        if script is carousel.PREPARE_JS:
            return 12
        if script is carousel.HASH_JS or script is carousel.VISUAL_JS:
            return self.snap()["hash"]
        if script is carousel.SNAP_JS:
            return self.snap()
        if script is carousel.FINISH_JS:
            self.finished = arg
            return True
        if script is carousel.CLEAN_JS:
            self.cleaned += 1
            return None
        return None

    def click(self, selector, timeout=0):
        self.clicks.append(selector)
        if '"n0"' in selector:
            self.cur = (self.cur + 1) % self.slides
        else:
            self.cur = int(re.search(r'd0-(\d+)', selector).group(1))

    def hover(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass


class Capture(unittest.TestCase):
    def test_dots_are_clicked_one_by_one_and_each_slide_is_recorded(self):
        page, notes = FakePage(), []
        self.assertEqual(carousel.capture(page, notes.append, probe_s=2), 1)
        self.assertEqual([re.search(r'd0-(\d+)', c).group(1) for c in page.clicks], ["0", "1", "2"])
        f = page.finished
        self.assertEqual((f["k"], f["dots"], len(f["states"]), f["interval"]), (0, 3, 3, 0))
        self.assertEqual(set(f["states"][0]), {"0", "1", "2"})                           # the frame never changes: not stored
        self.assertEqual(f["states"][1]["1"], {"a": {"class": "on"}})
        self.assertTrue(any("3 slides (its dots" in n and "no autoplay seen" in n for n in notes), notes)

    def test_arrows_are_pressed_until_the_slider_is_back_where_it_began(self):
        page = FakePage(slides=3, dots=0, arrows=True)
        self.assertEqual(carousel.capture(page, lambda _m: None, probe_s=2), 1)
        self.assertEqual(len(page.finished["states"]), 3)
        self.assertEqual(len(page.clicks), 3)                                            # 1, 2, then 0 again: one full turn

    def test_a_slider_that_rebuilds_its_slides_is_left_alone_and_the_page_cleaned_up(self):
        page, notes = FakePage(structure_changes=True), []
        self.assertEqual(carousel.capture(page, notes.append, probe_s=2), 0)
        self.assertIsNone(page.finished)
        self.assertEqual(page.cleaned, 1)
        self.assertTrue(any("rebuilds its slides" in n for n in notes), notes)

    def test_controls_that_change_nothing_mean_it_was_not_a_slider(self):
        page = FakePage(nothing_changes=True)
        self.assertEqual(carousel.capture(page, lambda _m: None, probe_s=2), 0)
        self.assertEqual(page.cleaned, 1)

    def test_a_failure_in_one_slider_never_stops_the_page(self):
        page = FakePage()
        page.click = mock.Mock(side_effect=RuntimeError("boom"))
        page.evaluate = mock.Mock(side_effect=lambda s, a=None: (_ for _ in ()).throw(RuntimeError("eval")) if s is carousel.SNAP_JS else FakePage.evaluate(page, s, a))
        notes = []
        self.assertEqual(carousel.capture(page, notes.append, probe_s=2), 0)
        self.assertTrue(any("could not be copied" in n for n in notes), notes)

    def test_stop_is_honoured_while_working(self):
        class Stop(Exception):
            pass
        Stop.__name__ = "Cancelled"
        calls = []

        def check():
            calls.append(1)
            if len(calls) > 3:
                raise Stop()
        with self.assertRaises(Stop):
            carousel.capture(FakePage(), lambda _m: None, check=check, probe_s=2)

    def test_the_autoplay_gap_is_measured_once_per_kind_of_slider(self):
        cache = {}
        first = FakePage()
        carousel.capture(first, lambda _m: None, cache=cache, probe_s=2)
        self.assertEqual(len(cache), 1)
        second = FakePage()
        carousel.capture(second, lambda _m: None, cache=cache, probe_s=2)
        self.assertLess(second.evals, first.evals)                                       # no watching the second time

    def test_pages_without_sliders_are_untouched(self):
        page = FakePage()
        page.evaluate = mock.Mock(return_value=[])
        self.assertEqual(carousel.capture(page, lambda _m: None), 0)

    def test_restore_puts_sliders_back_and_never_raises(self):
        page = mock.Mock()
        page.evaluate.return_value = 2
        self.assertEqual(carousel.restore(page), 2)
        page.evaluate.side_effect = RuntimeError("navigated away")
        self.assertEqual(carousel.restore(page), 0)


class Settle(unittest.TestCase):
    def test_arguments_and_the_floor(self):
        page = mock.Mock()
        page.evaluate.return_value = {"waited": 3000, "limit": False}
        self.assertEqual(fidelity.settle(page, max_ms=1000, quiet_ms=500, min_ms=2500)["waited"], 3000)
        _script, args = page.evaluate.call_args.args
        self.assertEqual(args, {"maxMs": 2500, "quietMs": 500, "minMs": 2500})            # the limit can never be below the floor
        fidelity.settle(page)
        self.assertEqual(page.evaluate.call_args.args[1], {"maxMs": 15000, "quietMs": 1000, "minMs": 2500})

    def test_a_page_that_went_away_gives_none(self):
        page = mock.Mock()
        page.evaluate.side_effect = RuntimeError("Execution context was destroyed")
        self.assertIsNone(fidelity.settle(page))

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.js")
            with open(path, "w", encoding="utf-8") as f:
                f.write("const f = (" + fidelity.SETTLE_JS + ");")
            self.assertEqual(subprocess.run(["node", "--check", path], capture_output=True, text=True).returncode, 0)


class Pipeline(CrawlCase):
    """How Cloner uses these in a browser snapshot, with a stand-in page."""

    def page(self):
        page = mock.Mock()
        page.evaluate.return_value = {"marked": 0}
        page.content.return_value = "<p>x</p>"
        page.url = "https://example.com/"
        return page

    def run_snapshot(self, **kw):
        c = self.make(render="always", **kw)
        c.page = self.page()
        c._tls.responses = []
        with mock.patch.object(cloner.fidelity, "settle", return_value={"waited": 1, "limit": False}) as settle, \
                mock.patch.object(cloner.carousel, "capture", return_value=2) as capture, \
                mock.patch.object(cloner.carousel, "restore") as restore:
            c._browser_page_once("https://example.com/")
        return c, settle, capture, restore

    def test_the_page_is_settled_twice_and_sliders_are_copied_then_restored(self):
        c, settle, capture, restore = self.run_snapshot()
        self.assertEqual(settle.call_count, 2)                                           # before and after scrolling
        capture.assert_called_once()
        restore.assert_called_once()
        self.assertEqual(c.report_counts["carousels"], 2)

    def test_sliders_are_skipped_when_switched_off_or_scripts_are_kept(self):
        for kw in ({"carousels": False}, {"animations": False}, {"keep_scripts": True}):
            _c, _s, capture, restore = self.run_snapshot(**kw)
            capture.assert_not_called()
            restore.assert_not_called()

    def test_a_page_that_never_stops_changing_is_saved_anyway_and_says_so(self):
        c = self.make(render="always")
        c.page = self.page()
        c._tls.responses = []
        with mock.patch.object(cloner.fidelity, "settle", return_value={"waited": 15000, "limit": True}), \
                mock.patch.object(cloner.carousel, "capture", return_value=0), mock.patch.object(cloner.carousel, "restore"):
            html, _url = c._browser_page_once("https://example.com/")
        self.assertEqual(html, "<p>x</p>")
        self.assertTrue(any("never stopped changing" in l for l in c.log.lines), c.log.lines)

    def test_the_defaults_favour_fidelity(self):
        c = cloner.Cloner("https://example.com")
        self.assertEqual((c.render, c.animations, c.carousels), ("always", True, True))
        self.assertTrue(c._options()["carousels"])

    def test_the_replay_data_is_kept_and_the_runtime_added_when_the_page_is_processed(self):
        c = self.make()
        html = '<html><body><div data-cm-carousel="0"></div><script src="/a.js"></script><script type="application/json" id="cm-carousel-data">[]</script></body></html>'
        out, _ = c.process_html(html, "https://example.com/")
        self.assertIn('id="cm-carousel-data"', out)
        self.assertIn('id="cm-carousel-run"', out)
        self.assertNotIn("a.js", out)
        off = self.make(carousels=False)
        self.assertNotIn("cm-carousel-run", off.process_html(html, "https://example.com/")[0])

    def test_sliders_are_not_mistaken_for_scroll_animations(self):
        self.assertIn("[data-cm-carousel]", reveal.SCAN_JS)

    def test_reveal_never_hides_what_cannot_scroll_into_view(self):
        self.assertIn("function flush()", reveal.BODY_JS)                               # the end of the page reveals everything left


class Page(unittest.TestCase):
    def test_the_page_offers_exact_mode_first(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "index.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn('<select id="render"><option value="always">Exact (browser)</option>', page)
        self.assertIn("Copy animations and sliders", page)
        self.assertIn("o.v === 2", page)                                                 # an old saved choice cannot override the new default
        self.assertIn('data-m="heatmap"', page)
        self.assertIn("Orange-red areas", page)


if __name__ == "__main__":
    unittest.main()
