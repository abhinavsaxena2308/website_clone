"""Rebuild scroll-triggered "reveal" animations in a cloned page.

Scripts are removed from clones, so libraries such as AOS, WOW.js or ScrollReveal stop working, and their style
sheets keep the not-yet-revealed state (invisible, shifted) for everything below the fold. While the page is
rendered in the headless browser, SCAN_JS scrolls through it, notices which elements start hidden or offset and
become visible as they enter the viewport, and tags them (data-cm-reveal plus inline CSS variables describing the
hidden state, the resting transform and the timing). inject() then adds a small stylesheet and script that
hides the tagged elements until they scroll into view and animates them in, without the original library.

Safe by default: with scripts off, with prefers-reduced-motion, or without IntersectionObserver, every tagged
element is simply visible in its resting position.
"""
import re

# Markers of the common scroll-animation libraries. Server-rendered pages that contain one of these are rendered
# in the browser (auto mode) so their animations can be detected.
SCROLL_HINTS = re.compile(
    r"data-aos|data-sal\b|data-wow|data-scroll-reveal|aos-init|aos-animate|animate__animated|ScrollTrigger|"
    r"ScrollReveal|scrollreveal|/aos(?:\.min)?\.(?:js|css)|wow(?:\.min)?\.js|gsap(?:\.min)?\.js|"
    r"""class=["'][^"']*\bwow\b""", re.I)

# Runs in the page. Returns {marked, scanned}. Scrolls the whole page (so lazy images load too) and tags elements.
SCAN_JS = r"""async (maxMarks) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const vh = window.innerHeight;
  const H = () => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
  const toMs = v => { v = (v || '').split(',')[0].trim(); return v.endsWith('ms') ? (parseFloat(v) || 0) : (parseFloat(v) || 0) * 1000; };
  const read = el => {
    const cs = getComputedStyle(el);
    let m; try { m = new DOMMatrixReadOnly(cs.transform === 'none' ? '' : cs.transform); } catch (e) { m = new DOMMatrixReadOnly(); }
    return { o: parseFloat(cs.opacity), hid: cs.visibility === 'hidden', x: m.e, y: m.f, s: Math.hypot(m.a, m.b) || 1, tf: cs.transform, cs };
  };
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'LINK', 'META', 'HEAD', 'TEMPLATE', 'BR', 'HR']);
  const cands = [];
  let seen = 0;
  for (const el of document.body.querySelectorAll('*')) {
    if (++seen > 8000 || cands.length > 3000) break;
    if (SKIP.has(el.tagName) || (el.closest('svg') && el.tagName.toLowerCase() !== 'svg') || el.closest('[data-cm-carousel]')) continue   // sliders are replayed by carousel.py;
    const st = read(el);
    if (st.cs.display === 'none') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (st.o < 0.5 || st.hid || Math.abs(st.x) >= 12 || Math.abs(st.y) >= 12 || st.s < 0.96 || st.s > 1.04)
      cands.push({ el, init: st, done: false });
  }
  const found = [];
  const check = () => {
    for (const c of cands) {
      if (c.done || found.length >= maxMarks) continue;
      const r = c.el.getBoundingClientRect();
      if (r.bottom < 0 || r.top > window.innerHeight) continue;
      let s = read(c.el);
      if (s.hid) continue;
      const gained = s.o - c.init.o > 0.05;
      const moved = Math.hypot(c.init.x, c.init.y) - Math.hypot(s.x, s.y) >= 4;
      const scaled = Math.abs(c.init.s - 1) - Math.abs(s.s - 1) >= 0.02;
      if (!(gained || moved || scaled || c.init.hid)) continue;
      c.done = true;
      // timing, read while the transition or animation is running
      const anim = s.cs.animationName !== 'none';
      let dur = Math.max(toMs(s.cs.transitionDuration), anim ? toMs(s.cs.animationDuration) : 0);
      let delay = Math.max(toMs(s.cs.transitionDelay), anim ? toMs(s.cs.animationDelay) : 0);
      dur = Math.min(2000, Math.max(200, dur || 600)); delay = Math.min(1500, Math.max(0, delay));
      // the resting transform: let CSS transitions and animations finish, then read it
      const running = c.el.getAnimations ? c.el.getAnimations() : [];
      running.forEach(a => { try { a.finish(); } catch (e) { /* infinite animation: not a reveal */ } });
      let rest = read(c.el);
      if (!running.length && (Math.hypot(rest.x, rest.y) > 0.5 || Math.abs(rest.s - 1) > 0.01)
          && (Math.hypot(rest.x, rest.y) < Math.hypot(c.init.x, c.init.y) || Math.abs(rest.s - 1) < Math.abs(c.init.s - 1))) {
        rest = { x: 0, y: 0, s: 1, tf: 'none' };   // driven by JavaScript and caught mid-flight: assume it ends at rest
      }
      const dx = Math.max(-200, Math.min(200, Math.round(c.init.x - rest.x)));
      const dy = Math.max(-200, Math.min(200, Math.round(c.init.y - rest.y)));
      const ds = Math.max(0.5, Math.min(1.5, +(c.init.s / (rest.s || 1)).toFixed(3)));
      let type = 'fade-in';
      if (dy >= 12 && Math.abs(dy) >= Math.abs(dx)) type = 'fade-up';
      else if (dy <= -12 && Math.abs(dy) >= Math.abs(dx)) type = 'fade-down';
      else if (dx >= 12) type = 'slide-left';
      else if (dx <= -12) type = 'slide-right';
      else if (ds < 0.97) type = 'zoom-in';
      else if (ds > 1.03) type = 'zoom-out';
      found.push({ el: c.el, type, dx, dy, ds, dur, delay, rest: rest.tf && rest.tf !== 'none' ? rest.tf : '' });
    }
  };
  const step = Math.max(200, Math.round(vh * 0.8));
  for (let y = 0, n = 0; y <= H() && n < 60; y += step, n++) {
    window.scrollTo({ top: y, behavior: 'instant' }); await sleep(120); check();
  }
  window.scrollTo({ top: H(), behavior: 'instant' }); await sleep(300); check();
  window.scrollTo({ top: 0, behavior: 'instant' });
  for (const f of found) {
    f.el.setAttribute('data-cm-reveal', f.type);
    const st = f.el.style;
    st.setProperty('--cm-dur', f.dur + 'ms'); st.setProperty('--cm-delay', f.delay + 'ms');
    st.setProperty('--cm-hid', `translate(${f.dx}px, ${f.dy}px) scale(${f.ds})` + (f.rest ? ' ' + f.rest : ''));
    if (f.rest) st.setProperty('--cm-rest', f.rest);
  }
  await sleep(300);   // let scroll listeners and observers settle on the top of the page before the snapshot
  return { marked: found.length, scanned: cands.length };
}"""

HEAD_JS = ("<script id=\"cm-reveal-head\">(function(){var d=document.documentElement;try{if(!window.IntersectionObserver||"
           "matchMedia('(prefers-reduced-motion: reduce)').matches)return}catch(e){return}d.classList.add('cm-js')})();</script>")

CSS = """<style id="cm-reveal-css">
[data-cm-reveal]{opacity:1!important;visibility:visible!important;transform:var(--cm-rest,none)!important}
html.cm-js [data-cm-reveal]{transition:opacity var(--cm-dur,700ms) cubic-bezier(.2,.7,.2,1) var(--cm-delay,0ms),transform var(--cm-dur,700ms) cubic-bezier(.2,.7,.2,1) var(--cm-delay,0ms)!important;will-change:opacity,transform}
html.cm-js [data-cm-reveal]:not(.cm-in){opacity:0!important;transform:var(--cm-hid,var(--cm-rest,none))!important}
html.cm-js [data-cm-reveal].cm-in{opacity:1!important;visibility:visible!important;transform:var(--cm-rest,none)!important}
</style>"""

BODY_JS = ("<script id=\"cm-reveal-body\">(function(){var d=document,els=d.querySelectorAll('[data-cm-reveal]');"
           "if(!els.length||!d.documentElement.classList.contains('cm-js'))return;"
           "var io=new IntersectionObserver(function(es){es.forEach(function(e){var t=e.target;"
           "if(e.isIntersecting||e.boundingClientRect.top<0){io.unobserve(t);"
           "if(!e.isIntersecting)t.style.setProperty('transition','none','important');"
           "requestAnimationFrame(function(){requestAnimationFrame(function(){t.classList.add('cm-in')})})}})},"
           "{rootMargin:'0px 0px -6% 0px',threshold:0.01});"
           "[].forEach.call(els,function(el){io.observe(el)});"
           # Elements in the last screenful can never get past the bottom margin (the page cannot scroll further),
           # and a page that fits on one screen cannot scroll at all: once the bottom is reached, show the rest.
           "function flush(){if((window.innerHeight||0)+(window.pageYOffset||0)<d.documentElement.scrollHeight-4)return;"
           "[].forEach.call(els,function(el){if(!el.classList.contains('cm-in')){io.unobserve(el);el.classList.add('cm-in')}})}"
           "window.addEventListener('scroll',flush,{passive:true});window.addEventListener('resize',flush);flush()})();</script>")


def inject(html):
    """Add the reveal runtime to a page that has tagged elements. Pages without any are returned unchanged."""
    if "data-cm-reveal" not in html or 'id="cm-reveal-css"' in html:
        return html
    head = CSS + HEAD_JS
    m = list(re.finditer(r"</head\s*>", html, re.I))
    html = html[:m[-1].start()] + head + html[m[-1].start():] if m else head + html
    m = list(re.finditer(r"</body\s*>", html, re.I))
    return html[:m[-1].start()] + BODY_JS + html[m[-1].start():] if m else html + BODY_JS
