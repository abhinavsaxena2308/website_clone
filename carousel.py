"""Copy carousels (sliders): the slides, the dots and arrows, and the automatic advance.

Scripts are removed from clones, so a slider would freeze on its first slide. While the page is rendered in the
headless browser, this module finds sliders, operates them for real (clicks the dots and arrows, or watches the
automatic advance), and records what changes in the page at each slide: the attributes (class, style, aria-*) of
the elements inside the slider. That works for any slider, whichever library or framework draws it, because it
copies the page's own state instead of understanding the library. The clone gets a small script that replays
those recorded states when a dot or arrow is clicked or the autoplay timer fires.

Sliders that rebuild their slides while moving (infinite "clone" slides) cannot be replayed this way: they are
left on their first slide and reported.
"""
import json
import re
import statistics

MAX_CAROUSELS = 6
MAX_ELEMENTS = 600
MAX_STATE_BYTES = 400_000

# Shared by the snippets below: the state of one slider = the attributes (and leaf text) of every element in it.
HELPERS_JS = r"""
const cmRoot = (k) => document.querySelector(`[data-cm-tmp="r${k}"]`) || document.querySelector(`[data-cm-carousel="${k}"]`)
const cmSnapshot = (k, full) => {
  const root = cmRoot(k)
  if (!root) return full ? null : 0
  const all = [root, ...root.querySelectorAll('*')]
  const els = {}
  let untagged = 0
  for (const el of all) {
    const id = el.getAttribute('data-cm-c')
    if (!id) { untagged++; continue }
    const a = {}
    for (const n of el.getAttributeNames().sort()) if (!n.startsWith('data-cm-')) a[n] = el.getAttribute(n)
    const o = { a }
    if (!el.children.length) { const t = el.textContent; if (t && t.trim() && t.length <= 200) o.t = t }
    els[id] = o
  }
  const str = JSON.stringify(els)
  let h = 5381
  for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0
  return full ? { hash: h, els, untagged, count: all.length } : h
}
// What the slider looks like right now (computed styles), so "translateX(0px)" and "no style" count as the same place.
const cmVisual = (k) => {
  const root = cmRoot(k)
  if (!root) return 0
  let str = ''
  const IDENTITY = new Set(['none', 'matrix(1, 0, 0, 1, 0, 0)', 'matrix3d(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)'])
  for (const el of [root, ...root.querySelectorAll('*')]) {
    const cs = getComputedStyle(el)
    str += (IDENTITY.has(cs.transform) ? 'none' : cs.transform) + '|' + cs.opacity + '|' + cs.display + '|' + cs.visibility + ';'
  }
  let h = 5381
  for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0
  return h
}
const cmApply = (root, state) => {
  for (const id in state) {
    const el = root.getAttribute('data-cm-c') === id ? root : root.querySelector(`[data-cm-c="${id}"]`)
    if (!el) continue
    const a = state[id].a
    for (const n of el.getAttributeNames()) if (!n.startsWith('data-cm-') && !(n in a)) el.removeAttribute(n)
    for (const n in a) if (el.getAttribute(n) !== a[n]) el.setAttribute(n, a[n])
    if (state[id].t !== undefined && !el.children.length && el.textContent !== state[id].t) el.textContent = state[id].t
  }
}
"""

# Finds sliders. Marks the root of each with data-cm-tmp="r<k>", its dots "d<k>-<i>", its arrows "n<k>" / "p<k>".
DISCOVER_JS = r"""() => {
  const cls = (e) => e.getAttribute('class') || ''
  const rect = (e) => e.getBoundingClientRect()
  const shown = (e) => { const r = rect(e); const cs = getComputedStyle(e); return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' }
  const tokens = (e) => new Set(cls(e).split(/\s+/).filter(Boolean))
  const jaccard = (a, b) => { if (!a.size && !b.size) return 1; let i = 0; for (const t of a) if (b.has(t)) i++; return i / (a.size + b.size - i) }
  const label = (e) => ((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '') + ' ' + cls(e) + ' ' + (e.id || '')).toLowerCase()
  const NAME = /carousel|slider|slide|swiper|slick|splide|glide|flickity|embla|owl|banner|hero|gallery|testimonial/
  const SKIP = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'NOSCRIPT', 'BR'])
  const small = (e) => { const r = rect(e); return r.width <= 80 && r.height <= 80 }
  const isLink = (e) => e.tagName === 'A' && /^(https?:|\/)/.test(e.getAttribute('href') || '') && !(e.getAttribute('href') || '').startsWith('#')

  // 1. slide sets: an element with a group of look-alike children that hold content. A slider often keeps its
  // dots, arrows or overlays among the same children, so the group only has to be most of them.
  const sets = []
  for (const S of document.querySelectorAll('*')) {
    if (SKIP.has(S.tagName)) continue
    const kids = [...S.children].filter((k) => !SKIP.has(k.tagName))
    if (kids.length < 2 || kids.length > 60) continue
    let group = []
    for (const k of kids) { const tk = tokens(k); const g = kids.filter((o) => jaccard(tk, tokens(o)) >= 0.5); if (g.length > group.length) group = g }
    if (group.length < 2 || group.length > 30 || group.length < kids.length / 2) continue
    if (!group.every((k) => k.querySelector('img, picture, video, svg, canvas') || (k.textContent || '').trim().length > 0)) continue
    const big = group.filter((k) => { const r = rect(k); return r.width >= 120 && r.height >= 60 })
    if (!big.length) continue
    const stacked = group.filter((k) => getComputedStyle(k).position === 'absolute').length >= 2
    let named = false
    for (let a = S, i = 0; a && i < 4; a = a.parentElement, i++) if (NAME.test(cls(a).toLowerCase() + ' ' + (a.id || '').toLowerCase())) named = true
    sets.push({ S, kids: group, area: big.reduce((s, k) => s + rect(k).width * rect(k).height, 0), stacked, named })
  }

  // 2. dot groups: all the children of one parent are small buttons (or named like dots)
  const byParent = new Map()
  for (const e of document.querySelectorAll('button, [role=button], [role=tab], a[href^="#"], a:not([href]), li, [tabindex]')) {
    let c = e
    if (e.tagName === 'LI') {
      const inner = e.querySelectorAll('button, [role=button], a')
      if (inner.length !== 1) continue
      c = inner[0]
    }
    if (!shown(c) || !e.parentElement) continue
    if (!byParent.has(e.parentElement)) byParent.set(e.parentElement, [])
    byParent.get(e.parentElement).push(c)
  }
  const dotGroups = []
  for (const [p, els] of byParent) {
    if (els.length < 2 || els.length > 20 || els.length !== p.children.length) continue
    const named = els.filter((c) => /slide|dot|bullet|indicator|pagination|page\s*\d/.test(label(c))).length >= 2
    if (!(els.every(small) || named)) continue
    if (els.some(isLink)) continue
    if (els.every((c) => (c.innerText || '').trim().length > 12)) continue
    dotGroups.push({ parent: p, els })
  }

  // 3. arrows
  const arrows = [...document.querySelectorAll('button, [role=button], a[href^="#"], a:not([href]), [tabindex]')]
    .filter((e) => shown(e) && /(^|[^a-z])(next|prev|previous)([^a-z]|$)|arrow-?(left|right)|chevron-?(left|right)/.test(label(e)) && rect(e).width <= 140 && rect(e).height <= 140 && !isLink(e))
  const stepOf = (e) => (/(prev|previous|left|back)/.test(label(e)) ? -1 : 1)

  // The smallest ancestor of the controls that also holds the slides. Never the whole page, and never an
  // element that would bundle two different sliders together.
  const near = (start, set) => {
    for (let a = start, i = 0; a && i < 6; a = a.parentElement, i++) {
      if (a === document.body || a === document.documentElement) return null
      if (!a.contains(set.S) || start.contains(set.S)) continue
      if (a.querySelectorAll('*').length > 800) return null
      if (sets.some((o) => o !== set && a.contains(o.S) && !set.S.contains(o.S) && !o.S.contains(set.S))) return null
      return a
    }
    return null
  }
  const found = []
  const used = new Set()
  const take = (root, set, dots, next, prev) => {
    if (!root || used.has(root)) return
    for (const u of used) if (u.contains(root) || root.contains(u)) return
    if (root.querySelectorAll('*').length > 800) return
    used.add(root)
    found.push({ root, set, dots, next, prev })
  }
  for (const g of dotGroups) {
    let best = null
    for (const s of sets) { const r = near(g.parent, s); if (r && (!best || s.area > best.s.area)) best = { s, r } }
    if (best) {
      const around = (best.r)
      take(around, best.s, g.els, arrows.find((a) => around.contains(a) && stepOf(a) > 0) || null, arrows.find((a) => around.contains(a) && stepOf(a) < 0) || null)
    }
  }
  const nextArrows = arrows.filter((a) => stepOf(a) > 0)
  for (const n of nextArrows) {
    let best = null
    for (const s of sets) { const r = near(n, s); if (r && (!best || s.area > best.s.area)) best = { s, r } }
    if (best) take(best.r, best.s, [], n, arrows.find((a) => best.r.contains(a) && stepOf(a) < 0) || null)
  }
  // no controls: it moves by itself (or by swiping). The slides' own container is the root; it covers a track
  // whose own style moves as well as slides whose classes change.
  for (const s of sets) if (s.named || s.stacked) take(s.S, s, [], null, null)

  document.querySelectorAll('[data-cm-tmp]').forEach((e) => e.removeAttribute('data-cm-tmp'))
  return found.slice(0, 12).map((f, k) => {
    f.root.setAttribute('data-cm-tmp', `r${k}`)
    f.dots.forEach((d, i) => d.setAttribute('data-cm-tmp', `d${k}-${i}`))
    if (f.next) f.next.setAttribute('data-cm-tmp', `n${k}`)
    if (f.prev) f.prev.setAttribute('data-cm-tmp', `p${k}`)
    const name = (cls(f.set.S) + ' ' + cls(f.root)).toLowerCase().split(/\s+/).filter((t) => NAME.test(t)).slice(0, 3).join(' ')
    return { k, slides: f.set.kids.length, dots: f.dots.length, next: Boolean(f.next), prev: Boolean(f.prev), name, elements: f.root.querySelectorAll('*').length + 1 }
  })
}"""

def _fn(args, body):
    """One JavaScript function expression (what page.evaluate needs) that can use the shared helpers."""
    return "(" + args + ") => {\n" + HELPERS_JS + "\n" + body + "\n}"


PREPARE_JS = _fn("k", r"""
  const root = cmRoot(k)
  window.__cmc = window.__cmc || 0
  for (const el of [root, ...root.querySelectorAll('*')]) if (!el.getAttribute('data-cm-c')) el.setAttribute('data-cm-c', String(++window.__cmc))
  return root.querySelectorAll('*').length + 1""")

HASH_JS = _fn("k", "return cmSnapshot(k, false)")
SNAP_JS = _fn("k", "return cmSnapshot(k, true)")
VISUAL_JS = _fn("k", "return cmVisual(k)")

# Writes the result into the page: tags the controls, applies the first state, stores the recorded states.
FINISH_JS = _fn("{ k, states, dots, next, prev, interval }", r"""
  const root = cmRoot(k)
  root.setAttribute('data-cm-carousel', String(k))
  for (let i = 0; i < dots; i++) { const d = document.querySelector(`[data-cm-tmp="d${k}-${i}"]`); if (d) d.setAttribute('data-cm-to', String(i)) }
  const n = document.querySelector(`[data-cm-tmp="n${k}"]`); if (n) n.setAttribute('data-cm-step', '1')
  const p = document.querySelector(`[data-cm-tmp="p${k}"]`); if (p) p.setAttribute('data-cm-step', '-1')
  const mine = new RegExp(`^[rdnp]${k}(-|$)`)
  document.querySelectorAll('[data-cm-tmp]').forEach((e) => { if (mine.test(e.getAttribute('data-cm-tmp'))) e.removeAttribute('data-cm-tmp') })
  window.__cmCarousels = (window.__cmCarousels || []).filter((c) => c.id !== String(k))
  window.__cmCarousels.push({ id: String(k), states, interval })
  let node = document.getElementById('cm-carousel-data')
  if (!node) { node = document.createElement('script'); node.type = 'application/json'; node.id = 'cm-carousel-data'; document.body.appendChild(node) }
  node.textContent = JSON.stringify(window.__cmCarousels).replace(/</g, '\\u003c')
  cmApply(root, states[0])
  return true""")

# Puts every captured slider back on its first slide (the page's own autoplay may have moved it meanwhile).
RESTORE_JS = _fn("", r"""
  for (const c of window.__cmCarousels || []) { const r = cmRoot(c.id); if (r) cmApply(r, c.states[0]) }
  const node = document.getElementById('cm-carousel-data')
  if (node) node.textContent = JSON.stringify(window.__cmCarousels || []).replace(/</g, '\\u003c')
  return (window.__cmCarousels || []).length""")

CLEAN_JS = r"""(k) => {
  const root = document.querySelector(`[data-cm-tmp="r${k}"]`)
  if (root) for (const el of [root, ...root.querySelectorAll('*')]) el.removeAttribute('data-cm-c')
  const mine = new RegExp(`^[rdnp]${k}(-|$)`)
  document.querySelectorAll('[data-cm-tmp]').forEach((e) => { if (mine.test(e.getAttribute('data-cm-tmp'))) e.removeAttribute('data-cm-tmp') })
}"""

# The script that runs in the clone. ES5, no libraries.
RUNTIME_JS = r"""(function(){var node=document.getElementById('cm-carousel-data');if(!node)return;var data;try{data=JSON.parse(node.textContent)}catch(e){return}
var reduce=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
data.forEach(function(c){var root=document.querySelector('[data-cm-carousel="'+c.id+'"]');if(!root||!c.states.length)return;
var n=c.states.length,cur=0,timer=null,paused=false;
function find(id){return root.getAttribute('data-cm-c')==id?root:root.querySelector('[data-cm-c="'+id+'"]')}
function apply(i){cur=((i%n)+n)%n;var st=c.states[cur];for(var id in st){var el=find(id);if(!el)continue;var a=st[id].a,t=st[id].t,have=el.getAttributeNames?el.getAttributeNames():[],j,nm;
for(j=0;j<have.length;j++){nm=have[j];if(nm.indexOf('data-cm-')!==0&&!(nm in a))el.removeAttribute(nm)}
for(nm in a)if(el.getAttribute(nm)!==a[nm])el.setAttribute(nm,a[nm]);
if(t!==undefined&&!el.children.length&&el.textContent!==t)el.textContent=t}}
function restart(){if(timer)clearInterval(timer);timer=null;if(c.interval>0&&!reduce&&n>1)timer=setInterval(function(){if(!paused&&!document.hidden)apply(cur+1)},c.interval)}
root.addEventListener('click',function(e){var t=e.target.closest?e.target.closest('[data-cm-to],[data-cm-step]'):null;if(!t||!root.contains(t))return;e.preventDefault();
if(t.hasAttribute('data-cm-to'))apply(parseInt(t.getAttribute('data-cm-to'),10));else apply(cur+parseInt(t.getAttribute('data-cm-step'),10));restart()});
root.addEventListener('mouseenter',function(){paused=true});root.addEventListener('mouseleave',function(){paused=false});
root.addEventListener('focusin',function(){paused=true});root.addEventListener('focusout',function(){paused=false});
var x0=null,y0=null;root.addEventListener('pointerdown',function(e){x0=e.clientX;y0=e.clientY});
root.addEventListener('pointerup',function(e){if(x0===null)return;var dx=e.clientX-x0,dy=e.clientY-y0;x0=null;if(Math.abs(dx)>50&&Math.abs(dx)>Math.abs(dy)*1.5){apply(cur+(dx<0?1:-1));restart()}});
restart()})})();"""


def inject(html):
    """Add the replay script to a page that has captured sliders. Pages without any are returned unchanged."""
    if 'id="cm-carousel-data"' not in html or 'id="cm-carousel-run"' in html:
        return html
    script = f'<script id="cm-carousel-run">{RUNTIME_JS}</script>'
    m = list(re.finditer(r"</body\s*>", html, re.I))
    return html[:m[-1].start()] + script + html[m[-1].start():] if m else html + script


def autoplay_interval(change_times_ms):
    """Milliseconds between automatic slide changes, from the times (ms) the slides were seen to change.
    Two or more changes give the real gap. A single one only tells us the gap is at least that long."""
    t = sorted(change_times_ms)
    if len(t) >= 2:
        return int(round(statistics.median([b - a for a, b in zip(t, t[1:])]) / 100.0) * 100)
    if len(t) == 1:
        return int(round(max(t[0], 1500) / 100.0) * 100)
    return 0


def _diff_states(snaps):
    """Keep only the elements whose attributes or text differ between slides, and only their values."""
    ids = set()
    base = snaps[0]["els"]
    for s in snaps[1:]:
        for id_, o in s["els"].items():
            if base.get(id_) != o:
                ids.add(id_)
    return [{i: s["els"][i] for i in sorted(ids, key=int) if i in s["els"]} for s in snaps]


def capture(page, log=lambda _m: None, check=lambda: None, cache=None, probe_s=20):
    """Find the sliders on the rendered page, operate them, and tag the page so inject() can replay them.
    Returns the number of sliders replicated. `check()` may raise to stop early (the user pressed Stop)."""
    cache = cache if cache is not None else {}
    try:
        candidates = page.evaluate(DISCOVER_JS)
    except Exception as e:
        log(f"note: could not look for sliders ({str(e).splitlines()[0][:100]})")
        return 0
    done = 0
    for cand in candidates[:MAX_CAROUSELS]:
        check()
        try:
            if _replicate(page, cand, log, check, cache, probe_s):
                done += 1
            else:
                page.evaluate(CLEAN_JS, cand["k"])
        except Exception as e:
            if type(e).__name__ == "Cancelled":
                raise
            log(f"note: a slider could not be copied ({str(e).splitlines()[0][:120]})")
            try:
                page.evaluate(CLEAN_JS, cand["k"])
            except Exception:
                pass
    try:
        page.mouse.move(0, 0)
        page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    return done


def _click(page, selector):
    """A real click; if something covers the control, fall back to clicking it from the page's own script."""
    try:
        page.click(selector, timeout=2500)
    except Exception:
        page.evaluate("(s) => { const e = document.querySelector(s); if (!e) throw new Error('control is gone'); e.click() }", selector)


def _hover(page, selector):
    try:
        page.hover(selector, timeout=2500)
    except Exception:
        pass                                          # a slider that is covered or moving still works, just may not pause


def _wait_visual_stable(page, k, check, max_ms=3000):
    """Wait until what the slider looks like stops changing (a CSS transition has finished)."""
    last = page.evaluate(VISUAL_JS, k)
    waited = 0
    while waited < max_ms:
        check()
        page.wait_for_timeout(200)
        waited += 200
        now = page.evaluate(VISUAL_JS, k)
        if now == last:
            return now
        last = now
    return last


def _wait_stable(page, k, check, max_ms=3000):
    """Wait until the slider's state stops changing (a transition has finished)."""
    last = page.evaluate(HASH_JS, k)
    waited = 0
    while waited < max_ms:
        check()
        page.wait_for_timeout(200)
        waited += 200
        now = page.evaluate(HASH_JS, k)
        if now == last:
            return now
        last = now
    return last


def _observe(page, k, check, base, limit_s, want_cycle, want_changes=2):
    """Watch the slider without touching it. Returns (change_times_ms, distinct_stable_states, cycle_closed)."""
    times, states, last_sample, last_stable = [], [], base["hash"], base["hash"]
    first_diff_at = None
    elapsed = 0
    closed = False
    while elapsed < limit_s * 1000:
        check()
        page.wait_for_timeout(250)
        elapsed += 250
        h = page.evaluate(HASH_JS, k)
        if h != last_sample:
            first_diff_at = first_diff_at if first_diff_at is not None else elapsed
            last_sample = h
            continue
        if h != last_stable:                       # two equal samples in a row: a new stable slide
            times.append(first_diff_at if first_diff_at is not None else elapsed)
            first_diff_at = None
            last_stable = h
            if h == base["hash"]:
                closed = True
            else:
                states.append(page.evaluate(SNAP_JS, k))
            if closed and want_cycle:
                break
            if not want_cycle and len(times) >= want_changes:
                break
        else:
            first_diff_at = None
    return times, states, closed


def _replicate(page, cand, log, check, cache, probe_s):
    k = cand["k"]
    sel = f'[data-cm-tmp="r{k}"]'
    if cand["elements"] > MAX_ELEMENTS:
        log("note: a slider is too large to copy and stays on its first slide")
        return False
    page.evaluate(PREPARE_JS, k)
    page.evaluate("(s) => document.querySelector(s).scrollIntoView({ block: 'center' })", sel)
    page.wait_for_timeout(500)
    _wait_stable(page, k, check)
    base = page.evaluate(SNAP_JS, k)
    signature = f"{cand['name']}|{cand['slides']}|{cand['dots']}|{int(cand['next'])}"

    # 1. does it advance by itself? (nothing is touched while we watch)
    controlled = cand["dots"] >= 2 or cand["next"]
    cached = cache.get(signature)
    if cached is not None and controlled:
        interval, observed, closed = cached, [], False
    else:
        times, observed, closed = _observe(page, k, check, base, probe_s, want_cycle=not controlled)
        interval = autoplay_interval(times)
        if controlled:
            cache[signature] = interval

    # 2. the slides themselves
    snaps = [base]
    if cand["dots"] >= 2:
        _hover(page, sel)                           # hovering pauses most autoplay, so our clicks are not raced
        for i in range(cand["dots"]):
            check()
            _click(page, f'[data-cm-tmp="d{k}-{i}"]')
            _wait_stable(page, k, check)
            snaps.append(page.evaluate(SNAP_JS, k))
        snaps = snaps[1:]                            # slide i = the state after clicking dot i
    elif cand["next"]:
        _hover(page, sel)
        seen = {_wait_visual_stable(page, k, check)}
        for _ in range(max(cand["slides"], 2) * 2):
            check()
            _click(page, f'[data-cm-tmp="n{k}"]')
            _wait_stable(page, k, check)
            looks = _wait_visual_stable(page, k, check)
            if looks in seen:                        # back to a place it has been: one full turn is recorded
                break
            seen.add(looks)
            snaps.append(page.evaluate(SNAP_JS, k))
    else:
        snaps = [base] + observed
        if len(snaps) < 2 or not (closed or len(snaps) >= cand["slides"]):
            log("note: a slider was seen but did not complete a full cycle while watching, so it stays on its first slide")
            return False
    if len(snaps) < 2 or len({s["hash"] for s in snaps}) < 2:
        return False                                 # clicking changed nothing: not a slider
    if any(s["untagged"] or s["count"] != base["count"] for s in snaps):
        log("note: a slider rebuilds its slides while moving (an endless loop slider), so it stays on its first slide")
        return False

    states = _diff_states(snaps)
    if not any(states):
        return False
    if len(json.dumps(states)) > MAX_STATE_BYTES:
        log("note: a slider has too much state to copy and stays on its first slide")
        return False
    page.evaluate(FINISH_JS, {"k": k, "states": states, "dots": cand["dots"], "next": cand["next"], "prev": cand["prev"], "interval": interval})
    how = "its dots" if cand["dots"] >= 2 else "its arrows" if cand["next"] else "its automatic advance"
    log(f"note: copied a slider with {len(states)} slides ({how}{f', moves every {interval / 1000:g}s' if interval else ', no autoplay seen'})")
    return True


def restore(page):
    """Put captured sliders back on their first slide just before the page is saved."""
    try:
        return page.evaluate(RESTORE_JS)
    except Exception:
        return 0
