"""Waiting until a rendered page is really finished before it is saved.

A fixed pause is a guess: a slow server, a busy computer or a page that fills its text in after the first paint
makes the guess wrong, and the clone then misses content. SETTLE_JS waits for what actually matters instead:
web fonts, the images near the top of the page, no changes to the page for a quiet moment, and the visible
text no longer growing. It gives up after a limit, so a page that never stops moving (a live clock) still ends.
"""

SETTLE_JS = r"""async ({ maxMs, quietMs, minMs }) => {
  const t0 = performance.now()
  const left = () => maxMs - (performance.now() - t0)
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
  const textLength = () => (document.body ? document.body.innerText : '').length
  let mutations = 0
  let last = performance.now()
  const mo = new MutationObserver((m) => { mutations += m.length; last = performance.now() })
  mo.observe(document.documentElement, { subtree: true, childList: true, attributes: true, characterData: true })
  try { await Promise.race([document.fonts.ready, sleep(Math.max(0, Math.min(6000, left())))]) } catch (e) { /* no font API */ }
  // images that are in or near the first screens (lazy ones further down are loaded by scrolling)
  const loading = () => [...document.images].filter((i) => !i.complete && i.currentSrc && i.getBoundingClientRect().top < innerHeight * 2).length
  while (loading() && left() > 0) await sleep(150)
  // nothing may change for a quiet moment, and a script that fills in content without any network request
  // (a timer, an animation frame chain) gets a minimum time to do it
  while (left() > 0 && (performance.now() - last < quietMs || performance.now() - t0 < minMs)) await sleep(100)
  // and the text must have stopped growing (content filled in by a script after the first paint)
  for (let i = 0; i < 4 && left() > 0; i++) {
    const before = textLength()
    await sleep(600)
    if (textLength() === before) break
  }
  mo.disconnect()
  return { waited: Math.round(performance.now() - t0), mutations, limit: left() <= 0, text: textLength() }
}"""


def settle(page, max_ms=15000, quiet_ms=1000, min_ms=2500):
    """Run SETTLE_JS. Returns its statistics, or None if the page could not be asked (it navigated away).
    `min_ms` is a floor: even a page that looks quiet is given this long to finish."""
    try:
        return page.evaluate(SETTLE_JS, {"maxMs": int(max(max_ms, min_ms)), "quietMs": int(quiet_ms), "minMs": int(min_ms)})
    except Exception:
        return None
