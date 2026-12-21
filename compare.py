"""Helpers that need a browser: cookie handling shared with the crawler, and the screenshots behind the
"Compare with original" view. Playwright is optional (see requirements.txt); without it these raise
BrowserUnavailable with a message the user can act on."""
import os
import re
from urllib.parse import urlparse

# Analytics, ads and chat widgets: skipped while rendering, they only slow pages down.
BLOCKED_HOSTS = re.compile(
    r"(?:^|\.)(?:google-analytics\.com|googletagmanager\.com|doubleclick\.net|googlesyndication\.com|"
    r"googleadservices\.com|adservice\.google\.com|facebook\.net|hotjar\.com|clarity\.ms|segment\.(?:com|io)|"
    r"mixpanel\.com|fullstory\.com|newrelic\.com|nr-data\.net|sentry\.io|intercom\.io|crisp\.chat|tawk\.to|"
    r"scorecardresearch\.com|taboola\.com|outbrain\.com|criteo\.(?:com|net)|amazon-adsystem\.com)$", re.I)

SCROLL_JS = """async () => {
    const h = () => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
    if (h() <= window.innerHeight * 1.3) return false;
    for (let y = 0, n = 0; y < h() && n < 40; y += 800, n++) {
        window.scrollTo(0, y); await new Promise(r => setTimeout(r, 80));
    }
    window.scrollTo(0, 0);
    return true;
}"""
HEIGHT_JS = "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"


class BrowserUnavailable(RuntimeError):
    pass


def no_sandbox():
    """CLONER_BROWSER_NO_SANDBOX=1 starts the browser without Chromium's own sandbox. A Linux server that does not
    allow unprivileged user namespaces (the default on recent Ubuntu) cannot start it otherwise for a service
    user. The trade-off: the pages being copied then run without that extra layer of isolation."""
    return os.environ.get("CLONER_BROWSER_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes", "on")


def launch_browser(pw, chrome_path=None):
    """Start Chromium and return it. With CLONER_CHROME_PATH set, only that browser is tried. Otherwise: the
    Chromium Playwright downloads, then Google Chrome, then Microsoft Edge installed on this computer, so a
    machine without the Playwright download still works as long as it has Chrome or Edge."""
    if chrome_path:
        attempts = [("the browser at CLONER_CHROME_PATH", {"executable_path": chrome_path})]
    else:
        attempts = [("Playwright's Chromium", {}), ("Google Chrome", {"channel": "chrome"}),
                    ("Microsoft Edge", {"channel": "msedge"})]
    errors = []
    for label, options in attempts:
        if no_sandbox():
            options = {**options, "args": ["--no-sandbox"]}
        try:
            return pw.chromium.launch(**options)
        except Exception as e:
            errors.append(f"{label}: {str(e).splitlines()[0][:120]}")
    raise BrowserUnavailable(
        "The headless browser could not start. Install Chrome or Edge, run 'playwright install chromium', or set "
        "CLONER_CHROME_PATH to a browser. Tried: " + "; ".join(errors))


def cookie_objects(cookie, url):
    """'a=1; b=2' -> Playwright cookie dicts scoped to the site's origin (so they are not sent elsewhere)."""
    p = urlparse(url)
    origin = f"{p.scheme}://{p.netloc}"
    out = []
    for part in cookie.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip():
            out.append({"name": name.strip(), "value": value.strip(), "url": origin})
    return out


def _bare(host):
    host = (host or "").lower()
    return host[4:] if host.startswith("www.") else host


def _handler(job):
    own = _bare(urlparse(job["url"]).hostname)
    extra = {k.lower(): v for k, v in (job.get("headers") or {}).items()}

    def handle(route):
        try:
            req = route.request
            host = urlparse(req.url).hostname or ""
            if req.resource_type == "media" or BLOCKED_HOSTS.search(host):
                return route.abort()
            if extra and _bare(host) == own:   # credentials only go to the page's own site
                return route.continue_(headers={**req.headers, **extra})
            return route.continue_()
        except Exception:
            pass
    return handle


def capture_pair(jobs, width, *, ua, chrome_path=None, max_height=12000, timeout=45, progress=None):
    """Screenshot each job's page at full height. A job is {url, out, cookie?, headers?}.
    Returns [(width, height)] in the same order."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BrowserUnavailable("Comparing needs the headless browser. Install Playwright (see the README).")
    sizes = []
    with sync_playwright() as pw:
        browser = launch_browser(pw, chrome_path)
        try:
            for index, job in enumerate(jobs):
                target = "original" if index == 0 else "clone"
                if progress:
                    progress(f"Opening {target} page")
                ctx = browser.new_context(user_agent=job.get("ua") or ua, viewport={"width": width, "height": 900})
                try:
                    if job.get("cookie"):
                        ctx.add_cookies(cookie_objects(job["cookie"], job["url"]))
                    page = ctx.new_page()
                    page.route("**/*", _handler(job))
                    try:
                        page.goto(job["url"], wait_until="load", timeout=timeout * 1000)
                    except Exception as e:
                        if type(e).__name__ != "TimeoutError" and "Timeout" not in str(e):
                            raise
                    try:
                        page.wait_for_load_state("networkidle", timeout=3000)
                    except Exception:
                        pass
                    if progress:
                        progress(f"Scrolling {target} page to load content")
                    page.evaluate(SCROLL_JS)
                    page.wait_for_timeout(400)
                    height = int(page.evaluate(HEIGHT_JS))
                    os.makedirs(os.path.dirname(job["out"]), exist_ok=True)
                    opts = {"clip": {"x": 0, "y": 0, "width": width, "height": max_height}} if height > max_height else {}
                    if progress:
                        progress(f"Capturing {target} screenshot")
                    page.screenshot(path=job["out"], full_page=True, **opts)
                    sizes.append((width, min(height, max_height)))
                finally:
                    ctx.close()
        finally:
            browser.close()
    return sizes
