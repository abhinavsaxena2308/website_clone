# Cloner

A local tool that copies a website to a folder, then turns the copy into an editable
[Payload CMS](https://payloadcms.com) project.

- **Clone**: saves pages, images, styles, fonts and linked documents so the site opens offline.
- **Build a CMS**: each cloned page becomes a Payload document, each section becomes a block, and editors change
  text, images and links without touching HTML. The header and footer shared by every page live in one place.

Only clone sites you have the right to copy.

## Requirements

- Python 3.10 or newer. Cloning plain server-rendered sites needs nothing else.
- For sites that draw their content with JavaScript (React, Vue, Next.js and similar), install Playwright:

  ```
  pip install -r requirements.txt
  playwright install chromium
  ```

  Without Playwright, Cloner falls back to plain mode and says so in the activity log.
- Node.js 22 or newer and npm, only for **Build a CMS** when the server runs the CMS itself (see `CLONER_CMS_DEV`).

## Run it

```
python cloner.py
```

Open http://localhost:8000. Set `CLONER_PORT` to use another port.

1. **Clone a site**: enter an address and a page limit. Files are saved to `website_cloned/<host>/`, and
   **Open clone** shows the result.
   - **JavaScript** (in Options, under Basics): *Auto* (default) fetches the first page plainly and starts the headless
     browser only if that page is an empty shell that scripts fill in, then keeps that choice for the whole site.
     *Never* is fastest; *Always* renders every page. Analytics, ads, chat widgets and video are skipped while
     rendering.
   - **Stop** ends a running clone after the current download; pages already saved are kept. **Cancel build** does
     the same for a CMS build and kills the running `npm` command.
   - **Options** (button in the top bar; a panel that floats over the page, with a one-line summary of the current
     settings next to the button) holds *Maximum pages*, *JavaScript*, *Keep scripts* and *Rebuild scroll animations*
     under Basics, then Politeness and Login. *Pages at once* (1 to 6, default 3) copies several pages in parallel, and
     each page's files are downloaded 8 at a time. *Delay between pages* (default 200 ms) spaces page requests out
     across all workers. *Respect robots.txt* (default on) skips pages the site asks crawlers to avoid and honours
     its Crawl-delay; turn it off only for sites you are allowed to copy. You can also set a *User agent*.
   - **Rebuild scroll animations** (on by default): scripts are removed from clones, which would leave elements that
     fade or slide in on scroll invisible. While rendering, Cloner scrolls through the page, notices which
     elements start hidden or offset and appear as they enter the screen, and gives them a small built-in effect
     (fade up or down, slide in, zoom) with the original timing and resting position. It works without the original
     library (AOS, WOW.js, ScrollReveal, GSAP and hand-written code alike). With scripts off, with "reduce motion"
     set, or without IntersectionObserver, everything is simply visible. The same effect is carried into a generated
     CMS project. Not copied: pinned sections, parallax and scrubbed (scroll-linked) animations; for those, turn on
     **Keep scripts**. Sites that use a known animation library are rendered in the browser even in *Auto* mode.
   - **Sites behind a login**: paste a *Login cookie* (`name=value; name2=value2`) and/or *Extra headers* (one
     `Name: value` per line) in Options. They are sent only to the site you clone (and dropped if a redirect leaves
     it), kept in memory while the clone runs, and never written to disk, the log or the report. Paste them again
     when you refresh.
   - If you reload the page while a job runs, Cloner reconnects to it.
   - Page scripts are removed by default so the saved HTML does not redraw itself offline. Turn on
     **Keep page scripts** if menus or tabs need them.
   - Links to pages that were not saved (past the page limit, or failed) keep their online address.
   - **Refresh** (on a selected site) copies it again with the same address and settings. Pages and files that no
     longer exist on the site are removed afterwards, and the CMS project is kept. A stopped or failed refresh
     leaves the previous copy untouched.
   - **Clone report** lists files that failed, pages that failed or were skipped, and links left pointing at the
     live site. **Compare with original** takes screenshots of the original page and the clone at phone, tablet or
     desktop width and shows them side by side, with a swipe slider, or as a pixel difference (it needs the headless
     browser, see Requirements).
   - A selected site has tabs: **Preview**, **Compare**, **Report** (badge: how many things need a look) and **CMS**
     (badge: Built or Live). The last tab you used is remembered.
   - The **Logs** panel at the bottom stays closed while a job runs and opens by itself only when something goes
     wrong; it closes again after the next clean job unless you opened it yourself. Drag its top edge (or use the
     arrow keys on it) to resize it; the height is remembered.
2. **Build a CMS**: pick a cloned site and a database (SQLite needs no setup; PostgreSQL and MongoDB need a
   connection string). Cloner writes `website_cloned/<host>/payload/`, installs packages, loads the content and
   can start the dev server. The site is at `/` and the admin panel at `/admin`.

### What the crawler guards against

**Reading the activity log.** *Error* means something went wrong while copying (a timeout, a refusal, a server fault).
*Missing* means the original site itself does not have the file (it answers 404, or sends a web page where a file
should be), so it is broken there too; it stays linked to its original address and is not counted as an error. An
`http://` link that does not answer is retried as `https://`, and on an https site `http://` links are tried as
`https://` first. A page that times out or hits a server error is tried once more at the end. A `403` means the
server refuses access; add a login cookie in Options if the site needs one.

Oversized or endless responses (size caps, a total time per response, gzip bombs), servers that rate-limit
(`Retry-After` is honoured, retries have jitter), pages declared in Latin-1 or other legacy encodings, link
patterns that never end, file names that are too long, reserved on Windows (`con`, `aux`...) or differ only by case,
a full disk (the clone stops with a clear message), a file that cannot be written (it stays online and the page is
still saved), a browser that crashes (restarted once), and a clone that runs past its time limit.

## How it is built

| File | Purpose |
|---|---|
| `cloner.py` | Web UI server, crawler, HTML and CSS rewriting, background jobs, dev-server control |
| `reveal.py` | Rebuilds scroll-triggered reveal animations in cloned pages |
| `compare.py` | Browser helpers: screenshots for Compare with original, cookies |
| `payload_gen.py` | Splits cloned pages into sections, extracts editable content, writes the Payload project |
| `templates/payload-blank/` | Starting point copied into each generated project |
| `index.html` | The single-page UI |
| `tests/` | Unit tests |

### Workspaces, downloads and storage

- **Workspaces**: each browser gets a private workspace through an HTTP-only `cloner_ws` cookie. Its sites are kept in
  `<data>/<workspace>/<site>`, so two people can clone the same domain at the same time and never see each other's
  sites, jobs, downloads or deletes. Sites cloned before this existed are moved into the first workspace that opens
  the app. Clearing cookies starts a new, empty workspace.
- **Download**: every site has **Download ZIP** (the static clone) and, once a CMS is built, **CMS ZIP** (the Payload
  project without `node_modules`, `.next`, `.env` or database files; `.env` is replaced by a blank `.env.example`).
  The same files are at `GET /download/<site>.zip` and `GET /download/<site>-cms.zip`.
- **Delete**: **Delete** stops the site's dev server and removes its folder (`POST /sites/delete`).
- **Bookkeeping files**: every site folder gets `meta.json` (source address, options, clone time, status, which address each page came from) and
  `report.json` (failed files and pages, pages skipped, links left pointing at the live site). They are never
  served by the preview and never included in the site ZIP. Neither holds cookies or credentials (`meta.json` only
  records *that* a login was used). Comparison screenshots live in `_compare/`, which is also never served or zipped.
- **Preview links**: `/view/<workspace-id>/<site>/` is an unguessable link anyone who holds it can open. The CMS
  project is never served there.

| Setting | Default | Meaning |
|---|---|---|
| `CLONER_DATA_DIR` | `./website_cloned` | Where everything is stored. Point it at a persistent volume in production. |
| `CLONER_PORT` / `CLONER_HOST` | `8000` / `127.0.0.1` | Listen address. Use `0.0.0.0` inside a container. |
| `CLONER_ALLOWED_HOSTS` | empty | Extra host names to accept, comma separated, for example `cloner.example.com`. |
| `CLONER_TTL_HOURS` | `0` (off) | Delete sites unused for this long. Downloading or rebuilding counts as use. |
| `CLONER_MAX_SITES` | `0` (off) | Keep at most this many sites across all workspaces; the oldest go first. |
| `CLONER_CHROME_PATH` | unset | Path to an installed Chrome or Chromium to use for rendering, instead of Playwright's own download. |
| `CLONER_PAGE_WORKERS` / `CLONER_ASSET_WORKERS` | `3` / `8` | Default pages and file downloads at once (the Options panel overrides pages at once). |
| `CLONER_DELAY_MS` | `200` | Default delay between page requests. |
| `CLONER_JOB_TIMEOUT_MIN` | `120` | Stop a clone that runs longer than this (`0` = no limit). The pages saved so far are kept. |
| `CLONER_MAX_ASSET_MB` / `CLONER_MAX_SITE_MB` | `150` / `2048` | Largest single file, and the most one clone may save. Anything over stays on the live site. |
| `CLONER_COOKIE_SECURE` | unset | Set to `1` to add `Secure` to the cookie (also added when `X-Forwarded-Proto: https`). |

Cleanup runs every 10 minutes and never touches a site that is being cloned, built or served by a dev server.

### Running it for a team on an internal server

```
CLONER_HOST=0.0.0.0 CLONER_PORT=8000 CLONER_ALLOWED_HOSTS='*' CLONER_SHARED=1 CLONER_CMS_DEV=0 \
CLONER_DATA_DIR=/var/lib/cloner CLONER_TTL_HOURS=168 CLONER_MAX_SITES=200 python cloner.py
```

- `CLONER_SHARED=1`: one library for everyone. Whatever one person clones, everybody sees, can open, download,
  refresh and delete. No cookies are used, so it makes no difference which laptop or browser you open it from.
  (Without it, each browser has its own private library.)
- `CLONER_ALLOWED_HOSTS`: the address(es) people type, for example `10.1.2.3:8000`, comma separated, or `*` for any
  address on a trusted network. Without it, every address except `localhost` gets `403 Forbidden host`.
- `CLONER_CMS_DEV=0`: **Build CMS** only generates the project and offers **CMS ZIP**; nothing runs `npm` or starts a
  dev server on the server. Dev server links would otherwise point at `localhost`, which on someone else's laptop
  is their own machine. With it on, links use the address you opened Cloner by.
- Limits (`0` = none): `CLONER_MAX_CLONES` (4 at once on the server), `CLONER_MAX_PER_USER` (2 per browser, not used
  when shared), `CLONER_MAX_BUILDS` (2), `CLONER_MAX_DEV_SERVERS` (3). Over the limit, the person gets a clear
  message and tries again later.
- `GET /health` answers `{"ok": true, "running": N}` for monitoring (HTTP 503 if the data folder is not writable).
- Logs go to stderr: one line per request (not the constant status polling) and one per clone or build started,
  finished or failed, with no cookies, headers or passwords. `CLONER_LOG_LEVEL` sets the level.
- If the server stops while a clone is running, that site is marked **Interrupted** the next time it starts; use
  **Refresh** to finish it. Run it under a service manager (systemd, a Windows service) so it restarts by itself.
- Put the data folder on a disk that survives restarts, and set the cleanup variables above so it cannot fill up.

### Security notes

By default the server listens on `127.0.0.1` and rejects requests whose `Host` or `Origin` is not Cloner itself, so
other websites you visit cannot drive it. Cloned pages are served with a sandbox policy so their scripts cannot
call the API. Workspaces separate visitors but are not accounts: if you expose Cloner to other people, put it behind
HTTPS and your own authentication, because anyone who can reach it can make the server fetch URLs and run `npm`.

## Tests

```
python -m unittest discover -s tests -t .
```

The tests cover URL normalization, HTML and CSS rewriting, the crawler's link fix-up pass, the Payload
tokenizer, `TreeBuilder`, `extract_content`, workspaces, limits and the server settings. They do not start a
browser or run npm. CI runs them on Linux and Windows, Python 3.10 and 3.12.
