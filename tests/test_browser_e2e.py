"""Cloning with a real headless browser: content that arrives late, sliders and scroll animations.

These tests start Chrome, so they are skipped when Playwright or a browser is not installed (CI runs without them).
Each test page is written the way real sites build things: a fade slider with dots and autoplay, a sliding track
with arrows, an automatic banner rotator, a slider that rebuilds its slides, and a card grid that must NOT be
mistaken for a slider.
"""
import functools
import http.server
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import cloner  # noqa: E402
import compare  # noqa: E402
from tests import offline_robots  # noqa: E402


def _browser_ok():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as pw:
            compare.launch_browser(pw).close()
        return True
    except Exception:
        return False


BROWSER = _browser_ok()

HOME = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Fixture</title>
<style>
body{margin:0;font:18px sans-serif}
.hero{position:relative;width:600px;height:200px;overflow:hidden;background:#eee}
.absolute{position:absolute}.inset-0{inset:0}.transition-opacity{transition:opacity .3s}
.opacity-100{opacity:1}.opacity-0{opacity:0;pointer-events:none}.flex{display:flex;align-items:center;justify-content:center}
.dots{display:flex;gap:6px;padding:6px}.dot{width:12px;height:12px;border-radius:50%;border:0;background:#999;padding:0}.dot.active{background:#06c}
.vp{width:400px;overflow:hidden}.track{display:flex;transition:transform .3s}.item{flex:0 0 400px;height:120px;display:flex;align-items:center;justify-content:center;background:#dde}
.banner{display:none;height:60px;background:#fed}.banner.current{display:block}
.cards{display:flex;gap:8px}.card{width:120px;height:90px;background:#cfc}
.reveal{opacity:0;transform:translateY(30px);transition:opacity .4s,transform .4s}.reveal.in{opacity:1;transform:none}
.spacer{height:1200px}
</style></head><body>
<div class="hero" id="hero">
  <div class="absolute inset-0 flex transition-opacity opacity-100" aria-hidden="false">Slide A</div>
  <div class="absolute inset-0 flex transition-opacity opacity-0" aria-hidden="true">Slide B</div>
  <div class="absolute inset-0 flex transition-opacity opacity-0" aria-hidden="true">Slide C</div>
  <div class="dots">
    <button class="dot active" aria-label="Go to slide 1"></button>
    <button class="dot" aria-label="Go to slide 2"></button>
    <button class="dot" aria-label="Go to slide 3"></button>
  </div>
</div>

<section class="gallery-wrap"><div class="vp" id="gallery"><div class="track" id="track">
  <div class="item">Item 1</div><div class="item">Item 2</div><div class="item">Item 3</div>
</div></div>
<button aria-label="Previous slide" id="prev">&lsaquo;</button><button aria-label="Next slide" id="next">&rsaquo;</button></section>

<div class="banner-rotator" id="rot">
  <div class="banner current">Offer One</div><div class="banner">Offer Two</div><div class="banner">Offer Three</div>
</div>

<div class="loop-slider" id="loop"><div class="strip" id="strip"><div class="s">L1</div><div class="s">L2</div><div class="s">L3</div></div>
  <button aria-label="Next slide" id="loopnext">next</button></div>

<div class="cards"><div class="card">Card 1</div><div class="card">Card 2</div><div class="card">Card 3</div><div class="card">Card 4</div></div>

<div id="late"></div>
<div class="spacer"></div>
<h2 class="reveal" id="rev">Revealed on scroll</h2>
<script>
(function () {
  // fade slider: classes + aria + dot state, autoplay every 1800ms, paused while the pointer is over it
  var hero = document.getElementById('hero'), slides = hero.querySelectorAll('.absolute'), dots = hero.querySelectorAll('.dot'), cur = 0, hover = false;
  function show(i) { cur = (i + 3) % 3; slides.forEach(function (s, k) { s.className = 'absolute inset-0 flex transition-opacity ' + (k === cur ? 'opacity-100' : 'opacity-0'); s.setAttribute('aria-hidden', k === cur ? 'false' : 'true') });
    dots.forEach(function (d, k) { d.className = 'dot' + (k === cur ? ' active' : '') }) }
  dots.forEach(function (d, k) { d.addEventListener('click', function () { show(k) }) });
  hero.addEventListener('mouseenter', function () { hover = true }); hero.addEventListener('mouseleave', function () { hover = false });
  setInterval(function () { if (!hover) show(cur + 1) }, 1800);
  // sliding track with arrows, no autoplay
  var track = document.getElementById('track'), t = 0;
  function go(i) { t = (i + 3) % 3; track.style.transform = 'translateX(' + (-400 * t) + 'px)' }
  document.getElementById('next').onclick = function () { go(t + 1) }; document.getElementById('prev').onclick = function () { go(t - 1) };
  // automatic banner rotator, no controls
  var banners = document.querySelectorAll('#rot .banner'), b = 0;
  setInterval(function () { b = (b + 1) % 3; banners.forEach(function (e, k) { e.classList.toggle('current', k === b) }) }, 1500);
  // an endless slider: moves the first slide to the end
  document.getElementById('loopnext').onclick = function () { var s = document.getElementById('strip'); s.appendChild(s.firstElementChild) };
  // text that a script fills in a moment after the page has loaded, with no network request
  setTimeout(function () { document.getElementById('late').innerHTML = '<h2>Transforming School Governance</h2><p>Filled in late.</p>' }, 1800);
  // scroll reveal
  new IntersectionObserver(function (es) { es.forEach(function (e) { if (e.isIntersecting) e.target.classList.add('in') }) }, { threshold: 0.2 }).observe(document.getElementById('rev'));
})();
</script></body></html>"""


# where the track is, in pixels, whether it is described as "none", "translateX(0px)" or a matrix
TRACK_POSITION = """(() => { const m = getComputedStyle(document.querySelector('#track')).transform;
  if (m === 'none') return 0; const v = m.match(/matrix\\(([^)]+)\\)/); return v ? Math.round(parseFloat(v[1].split(',')[4])) + 0 : null })()"""


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = HOME.encode() if self.path.split("?")[0] == "/" else b"not found"
        self.send_response(200 if body != b"not found" else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@unittest.skipUnless(BROWSER, "Playwright and a browser are needed for these tests")
class RealBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.tmp = tempfile.TemporaryDirectory()
        cls.site = serve(Site)
        cls.base = f"http://127.0.0.1:{cls.site.server_address[1]}"
        patches = [mock.patch.object(cloner, "OUT_DIR", cls.tmp.name), offline_robots()]
        for p in patches:
            p.start()
        cls.patches = patches
        cls.cloner = cloner.Cloner(cls.base + "/", max_pages=1, render="always", page_workers=1, respect_robots=False)
        cls.cloner.carousel_probe_s = 8
        thread = threading.Thread(target=cls.cloner.run)        # its own thread: Playwright's sync API is per thread
        thread.start()
        thread.join(240)
        cls.log = list(cls.cloner.log.lines)
        with open(os.path.join(cls.cloner.site_dir, "index.html"), encoding="utf-8") as f:
            cls.saved = f.read()
        cls.clone_srv = serve(functools.partial(http.server.SimpleHTTPRequestHandler, directory=cls.cloner.site_dir))
        cls.clone_srv.RequestHandlerClass.log_message = lambda *a: None
        cls.clone_url = f"http://127.0.0.1:{cls.clone_srv.server_address[1]}/index.html"
        cls.pw = sync_playwright().start()
        cls.browser = compare.launch_browser(cls.pw)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        for s in (cls.site, cls.clone_srv):
            s.shutdown()
            s.server_close()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def open(self, url):
        page = self.browser.new_page(viewport={"width": 1000, "height": 800})
        self.addCleanup(page.close)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url)
        page.wait_for_timeout(700)
        return page, errors

    # ---- late content: the reason a clone could miss text
    def test_text_that_a_script_fills_in_late_is_in_the_copy(self):
        self.assertIn("Transforming School Governance", self.saved)
        self.assertIn("Filled in late.", self.saved)

    def test_no_page_script_is_left_only_ours(self):
        scripts = re.findall(r"<script\b([^>]*)>", self.saved)
        self.assertTrue(scripts)
        for attrs in scripts:
            self.assertRegex(attrs, r'id="cm-', attrs)

    # ---- which things were recognised as sliders
    def test_the_three_real_sliders_are_found_and_the_look_alikes_are_not(self):
        self.assertEqual(len(re.findall(r'<[a-z][^>]*\sdata-cm-carousel="', self.saved)), 3, "\n".join(self.log))
        self.assertEqual(self.cloner.report_counts.get("carousels"), 3)
        for what in ("3 slides (its dots", "3 slides (its arrows", "3 slides (its automatic advance"):
            self.assertTrue(any(what in l for l in self.log), (what, self.log))
        self.assertNotIn("Card 1", re.search(r'data-cm-carousel="\d"[^>]*>', self.saved).group(0))
        cards = re.search(r'<div class="cards"[^>]*>', self.saved).group(0)
        self.assertNotIn("data-cm-carousel", cards)                          # the card grid is just a grid
        loop = re.search(r'<div class="loop-slider"[^>]*>', self.saved).group(0)
        self.assertNotIn("data-cm-carousel", loop)                           # an endless slider stays still, no crash

    def test_the_copy_is_saved_on_the_first_slide(self):
        page, _ = self.open(self.clone_url)
        self.assertEqual(page.evaluate("document.querySelectorAll('#hero .absolute')[0].className.includes('opacity-100')"), True)
        self.assertEqual(page.evaluate("document.querySelector('#track').style.transform"), "")
        # an automatic rotator is saved on whatever it showed at that moment
        self.assertIn(page.evaluate("document.querySelector('#rot .current').textContent"), {"Offer One", "Offer Two", "Offer Three"})

    # ---- the fade slider
    def hero_state(self, page):
        return page.evaluate("""[...document.querySelectorAll('#hero .absolute, #hero .dot')].map(e => e.className + '|' + (e.getAttribute('aria-hidden') || ''))""")

    def test_dots_show_the_same_slide_in_the_copy_as_in_the_original(self):
        orig, _ = self.open(self.base + "/")
        copy, errors = self.open(self.clone_url)
        for page in (orig, copy):
            page.hover("#hero")                                   # pause autoplay in both
        for i in range(3):
            # in this page a slide sits on top of the dots, so a real mouse click would hit the slide
            orig.dispatch_event(f"#hero .dot >> nth={i}", "click")
            copy.dispatch_event(f"#hero .dot >> nth={i}", "click")
            orig.wait_for_timeout(500)
            copy.wait_for_timeout(500)
            self.assertEqual(self.hero_state(copy), self.hero_state(orig), f"after clicking dot {i + 1}")
        self.assertEqual(errors, [])

    def test_the_copy_moves_by_itself_and_pauses_under_the_pointer(self):
        copy, _ = self.open(self.clone_url)
        copy.mouse.move(900, 700)
        first = self.hero_state(copy)
        copy.wait_for_timeout(2600)
        self.assertNotEqual(self.hero_state(copy), first, "the slider did not advance by itself")
        copy.hover("#hero")
        held = self.hero_state(copy)
        copy.wait_for_timeout(2600)
        self.assertEqual(self.hero_state(copy), held, "the slider moved while the pointer was over it")

    # ---- the sliding track
    def test_arrows_move_the_track_like_the_original_and_wrap_around(self):
        orig, _ = self.open(self.base + "/")
        copy, _ = self.open(self.clone_url)
        seen = []
        for step in ("#next", "#next", "#next", "#prev"):
            orig.click(step)
            copy.click(step)
            orig.wait_for_timeout(450)
            copy.wait_for_timeout(450)
            o, c = (p.evaluate(TRACK_POSITION) for p in (orig, copy))
            seen.append(c)
            self.assertEqual(c, o, f"after {step}")
        self.assertEqual(seen, [-400, -800, 0, -800])

    # ---- the automatic banner
    def test_the_banner_rotator_cycles_in_the_copy(self):
        copy, _ = self.open(self.clone_url)
        texts = set()
        for _ in range(14):
            texts.add(copy.evaluate("document.querySelector('#rot .current').textContent"))
            copy.wait_for_timeout(500)
        self.assertEqual(texts, {"Offer One", "Offer Two", "Offer Three"})

    # ---- scroll animation still works next to sliders
    def test_scroll_reveal_still_works(self):
        self.assertIn("data-cm-reveal", self.saved)
        page, _ = self.open(self.clone_url)
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('#rev')).opacity"), "0")
        page.evaluate("document.querySelector('#rev').scrollIntoView({block: 'center'})")
        page.wait_for_timeout(1000)
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('#rev')).opacity"), "1")

    def test_sliders_are_not_treated_as_scroll_animations(self):
        reveal_tags = re.findall(r'<[^>]*data-cm-reveal="[^"]*"[^>]*>', self.saved)
        for tag in reveal_tags:
            self.assertNotIn("Slide", tag)
            self.assertNotIn('class="absolute inset-0', tag)


if __name__ == "__main__":
    unittest.main()
