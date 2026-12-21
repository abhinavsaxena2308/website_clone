"""Turn a cloned site (website_cloned/<domain>) into a Payload CMS (Next.js) project.

Version 1: every page becomes a document in the `pages` collection. The body is split into
top-level sections, each stored as an editable "HTML Section" block. Header and footer that
repeat across pages go to the "Header & Footer" collection. Images go to the Media collection,
and all original assets are served from /public/assets so the design stays the same.
"""
import difflib
import html as htmlmod
import json
import os
import re
import secrets
import shutil
import subprocess
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.abspath(os.environ.get("CLONER_DATA_DIR") or os.path.join(ROOT, "website_cloned"))
TEMPLATE = os.path.join(ROOT, "templates", "payload-blank")

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}
NON_CONTENT = {"script", "style", "link", "meta", "noscript", "template", "title"}
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".avif")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# PostgreSQL is the only database the generated CMS supports.
DB = {
    "postgres": ("@payloadcms/db-postgres", "postgresAdapter",
                 "postgresAdapter({\n    pool: {\n      connectionString: process.env.DATABASE_URL || '',\n    },\n  })"),
}


# ---------------------------------------------------------------- HTML tree with source offsets
class Node:
    def __init__(self, tag, attrs, start, open_end, parent=None):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.start, self.open_end = start, open_end
        self.close_start = self.end = None
        self.children = []


class TreeBuilder(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=False)
        self.src = src
        self.line_starts = [0]
        for i, ch in enumerate(src):
            if ch == "\n":
                self.line_starts.append(i + 1)
        self.root = Node("#root", {}, 0, 0)
        self.stack = [self.root]

    def _off(self):
        line, col = self.getpos()
        return self.line_starts[line - 1] + col

    def _add(self, tag, attrs, closed):
        start = self._off()
        text = self.get_starttag_text() or ""
        n = Node(tag, dict(attrs), start, start + len(text), self.stack[-1])
        self.stack[-1].children.append(n)
        if closed or tag in VOID:
            n.close_start = n.end = n.open_end
        else:
            self.stack.append(n)

    def handle_starttag(self, tag, attrs):
        self._add(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs, True)

    def handle_endtag(self, tag):
        off = self._off()
        end = self.src.find(">", off) + 1 or len(self.src)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                while len(self.stack) > i:
                    n = self.stack.pop()
                    n.close_start, n.end = (off, end) if n.tag == tag else (off, off)
                return

    def finish(self):
        self.close()
        n_len = len(self.src)
        while len(self.stack) > 1:
            n = self.stack.pop()
            n.close_start = n.end = n_len
        self.root.close_start = self.root.end = n_len
        return self.root


def find_first(node, tag):
    for c in node.children:
        if c.tag == tag:
            return c
        r = find_first(c, tag)
        if r:
            return r
    return None


def label_of(n):
    if n.attrs.get("id"):
        return f"{n.tag}#{n.attrs['id']}"
    cls = (n.attrs.get("class") or "").split()
    return f"{n.tag}.{cls[0]}" if cls else n.tag


def looks_like(n, kind):
    if kind == "header" and n.tag in ("header", "nav"):
        return True
    if kind == "footer" and n.tag == "footer":
        return True
    ident = ((n.attrs.get("id") or "") + " " + (n.attrs.get("class") or "")).lower()
    words = ("header", "navbar", "topbar") if kind == "header" else ("footer",)
    return any(w in ident for w in words)


VISIBLE_TAG = re.compile(r"<(img|svg|video|iframe|picture|canvas|input|button|select|textarea)\b", re.I)


def has_content(fragment):
    # hidden inputs don't count as visible content
    fragment = re.sub(r"<input\b[^>]*(type=[\"']?hidden|display:\s*none|\shidden[\s>=])[^>]*>", "", fragment, flags=re.I)
    if VISIBLE_TAG.search(fragment):
        return True
    text = re.sub(r"<(script|style)\b.*?</\1>", "", fragment, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>|&nbsp;|\s", "", text)
    return bool(text)


def is_content(n):
    return n.tag not in NON_CONTENT and not n.tag.startswith("next-")


def descend(node):
    """Walk down single-child wrappers (e.g. <app-root><div class="layout">) to reach real sections."""
    while True:
        kids = [c for c in node.children if is_content(c)]
        if len(kids) == 1 and any(is_content(k) for k in kids[0].children):
            node = kids[0]
        else:
            return node


def split(html, container):
    """Split container content into sections that together cover it exactly."""
    sections = []
    pos = container.open_end
    for c in container.children:
        if not is_content(c):
            continue
        sections.append({"node": c, "start": pos, "end": c.end})
        pos = c.end
    if not sections:
        return [{"node": container, "start": container.open_end, "end": container.close_start}]
    sections[-1]["end"] = container.close_start
    # merge empty/invisible bits (hidden divs, announcers) into a neighbour
    merged = []
    for s in sections:
        if merged and not has_content(html[merged[-1]["start"]:merged[-1]["end"]]):
            s["start"] = merged.pop()["start"]
        merged.append(s)
    if len(merged) > 1 and not has_content(html[merged[-1]["start"]:merged[-1]["end"]]):
        last = merged.pop()
        merged[-1]["end"] = last["end"]
    return merged


# ---------------------------------------------------------------- page analysis
def analyze_page(html):
    tb = TreeBuilder(html)
    tb.feed(html)
    root = tb.finish()

    title_n = find_first(root, "title")
    title = re.sub(r"\s+", " ", html[title_n.open_end:title_n.close_start]).strip() if title_n else ""

    head = find_first(root, "head")
    head_parts, meta_parts = [], []
    if head:
        for c in head.children:
            rel = (c.attrs.get("rel") or "").lower()
            if c.tag == "style" or (c.tag == "link" and ("stylesheet" in rel or "icon" in rel)) \
                    or (c.tag == "script" and c.attrs.get("id") == "cm-reveal-head"):   # scroll-reveal runtime
                head_parts.append(html[c.start:c.end])
            elif c.tag == "meta" and "charset" not in c.attrs \
                    and (c.attrs.get("http-equiv") or "").lower() != "content-type":
                meta_parts.append(html[c.start:c.end])
    html_el = find_first(root, "html")
    body = find_first(root, "body") or root

    container = descend(body)
    sections = split(html, container)
    # whole page inside one big wrapper (e.g. <div class="app">header..content..footer</div>) -> go inside it
    for _ in range(6):
        if len(sections) != 1:
            break
        inner_c = descend(sections[0]["node"])
        inner = split(html, inner_c) if inner_c is not sections[0]["node"] or inner_c.children else []
        if len(inner) < 2:
            break
        inner[0]["start"] = sections[0]["start"]
        inner[-1]["end"] = sections[0]["end"]
        sections = inner
    # big <main> wrapper -> split into its own sections (its open/close tags stay in first/last block)
    expanded = []
    for s in sections:
        n = s["node"]
        if n.tag == "main" or n.attrs.get("role") == "main":
            inner_c = descend(n)
            inner = split(html, inner_c)
            if len(inner) >= 2:
                inner[0]["start"] = s["start"]
                inner[-1]["end"] = s["end"]
                expanded.extend(inner)
                continue
        expanded.append(s)
    for s in expanded:
        n = s["node"]
        if s["start"] <= n.start < n.open_end <= s["end"]:
            # mark the section's own root tag; animations are attached to it at render time
            tag = html[n.start:n.open_end]
            m = re.match(r"<[\w:-]+", tag)
            s["html"] = (html[s["start"]:n.start] + tag[:m.end()] + " data-cms-root" + tag[m.end():]
                         + html[n.open_end:s["end"]])
        else:
            s["html"] = html[s["start"]:s["end"]]
    sections = expanded

    return {
        "title": title,
        "headHtml": "\n".join(head_parts),
        "metaHtml": "\n".join(meta_parts),
        "htmlAttrs": raw_attrs(html, html_el) if html_el else "",
        "bodyAttrs": raw_attrs(html, body) if body is not root else "",
        "beforeHtml": html[body.open_end:container.open_end] if container is not body else "",
        "afterHtml": html[container.close_start:body.close_start] if container is not body else "",
        "sections": sections,
    }


RESERVED_SLUGS = {"admin", "api", "_next", "next", "assets"}


def assign_slugs(page_files):
    """file -> slug. index.html is 'home'; slugs never collide with each other or with /admin, /api, /_next, /assets."""
    slugs, used = {}, set()
    for f in page_files:
        base = "home" if f == "index.html" else f[:-5]
        s = base
        if f != "index.html" and (s.lower() in RESERVED_SLUGS or s in used):
            s, i = base + "-page", 2
            while s in used:
                s, i = f"{base}-page-{i}", i + 1
        used.add(s)
        slugs[f] = s
    return slugs


URL_ATTRS = {"src", "href", "srcset", "poster", "data-src", "data-srcset", "action"}
ATTR_VAL = re.compile(r"""(\s)([^\s"'<>/=]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s"'=<>`]+)""")


def make_rewriter(routes):
    """Point assets to /assets/... and local page links to CMS routes.

    `routes` maps a cloned file name to its CMS route. Only URL attributes, inline styles and <style> blocks
    are touched, so prose that happens to contain "assets/" stays as written.
    """
    def css(s):
        s = re.sub(r"""(url\(\s*['"]?)assets/""", r"\1/assets/", s, flags=re.I)
        return re.sub(r"""(@import\s+['"])assets/""", r"\1/assets/", s, flags=re.I)

    def value(name, v):
        if name == "style":
            return css(v)
        if name in ("srcset", "data-srcset"):
            return re.sub(r"(^|,)(\s*)assets/", r"\1\2/assets/", v)
        if v.startswith("assets/"):
            return "/" + v
        if name == "href":
            m = re.match(r"^([^#?]*)(.*)$", v, re.S)
            if m.group(1) in routes:
                return routes[m.group(1)] + m.group(2)
        return v

    def attr(m):
        name, raw = m.group(2).lower(), m.group(4)
        if name not in URL_ATTRS and name != "style":
            return m.group(0)
        q = raw[0] if raw[:1] in "\"'" else ""
        inner = raw[1:-1] if q else raw
        return m.group(1) + m.group(2) + m.group(3) + q + value(name, inner) + q

    def rw(s):
        if not s:
            return s
        out = []
        for kind, tok in tokens(s):
            if kind in ("tag", "svg"):
                tok = ATTR_VAL.sub(attr, tok)
            elif kind == "raw" and re.match(r"<style\b", tok, re.I):
                tok = css(tok)
            out.append(tok)
        return "".join(out)
    return rw


def raw_attrs(html, node):
    """The attribute text of a start tag, with a leading space ('' when there are none)."""
    text = html[node.start:node.open_end]
    m = re.match(r"<[^\s/>]+", text)
    inner = (text[m.end():-1] if m else "").strip()
    if inner.endswith("/"):
        inner = inner[:-1].strip()
    return " " + inner if inner else ""


# ---------------------------------------------------------------- content extraction
# A section's markup becomes a hidden template with placeholders; the editor only sees the content:
#   {{cms:tN}} text   {{cms:iN}} image src   {{cms:altN}} image alt   {{cms:aN}} link url
_Q = r"""(?:"[^"]*"|'[^']*'|[^'">])*"""   # tag body: a '>' inside a quoted attribute does not end the tag
TOKEN = re.compile(
    r"<!--.*?-->"
    r"|<(?P<raw>script|style|noscript|textarea|title|template)(?=[\s/>])" + _Q + r">.*?</(?P=raw)\s*>"
    r"|<(?P<svg>svg)(?=[\s/>])" + _Q + r">"
    r"|<[a-zA-Z/!?]" + _Q + r">"
    r"|<[a-zA-Z/!?][^>]*>"
    r"|[^<]+|<", re.S | re.I)
SVG_PART = re.compile(r"</svg\s*>|<svg(?=[\s/>])" + _Q + r">", re.I)
TAG_NAME = re.compile(r"<\s*/?\s*([a-zA-Z][\w:-]*)")
BG_URL = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", re.I)


def tokens(fragment):
    """Split markup into (kind, text): comment, raw (script/style/...), svg (nested svg kept whole), tag, text."""
    pos, n = 0, len(fragment)
    while pos < n:
        m = TOKEN.match(fragment, pos)
        tok, pos = m.group(0), m.end()
        if tok.startswith("<!--"):
            yield "comment", tok
        elif m.group("raw"):
            yield "raw", tok
        elif m.group("svg"):
            depth = 0 if tok.endswith("/>") else 1
            parts = [tok]
            while depth and pos < n:
                m2 = SVG_PART.search(fragment, pos)
                if not m2:
                    parts.append(fragment[pos:])
                    pos = n
                    break
                parts.append(fragment[pos:m2.end()])
                pos = m2.end()
                if m2.group(0)[1] == "/":
                    depth -= 1
                elif not m2.group(0).endswith("/>"):
                    depth += 1
            yield "svg", "".join(parts)
        elif tok.startswith("<") and len(tok) > 1:
            yield "tag", tok
        else:
            yield "text", tok


def tag_name(tok):
    nm = TAG_NAME.match(tok)
    return nm.group(1).lower() if nm else ""


def _attr_re(name):
    return re.compile(r"(\s" + name + r"\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I)


def get_attr(tag, name):
    m = _attr_re(name).search(tag)
    if not m:
        return None
    v = m.group(2)
    if v[:1] in "\"'":
        v = v[1:-1]
    return htmlmod.unescape(v)


def set_attr(tag, name, value):
    rx = _attr_re(name)
    if rx.search(tag):
        return rx.sub(lambda m: f'{m.group(1)}"{value}"', tag, count=1)
    return re.sub(r"\s*(/?)>$", lambda m: f' {name}="{value}"{m.group(1)}>', tag, count=1)


def drop_attr(tag, name):
    return re.sub(r"\s" + name + r"\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", tag, flags=re.I)


def extract_content(fragment):
    toks = list(tokens(fragment))
    out, texts, images, links = [], [], [], []
    stack, link_idx = [], None
    in_picture, pic_idx = False, None

    def add_image(src, alt=""):
        images.append({"src": src, "alt": alt})
        return len(images) - 1

    def ph(kind, i):
        return f"{{{{cms:{kind}{i}}}}}"

    for ti, (kind, tok) in enumerate(toks):
        if kind in ("comment", "raw", "svg"):
            out.append(tok)
            continue
        if kind == "tag":
            name = tag_name(tok)
            if tok.startswith("</"):
                if name in stack:
                    while stack and stack.pop() != name:
                        pass
                if name == "a":
                    link_idx = None
                if name == "picture":
                    in_picture, pic_idx = False, None
                out.append(tok)
                continue
            if name == "picture":
                in_picture, pic_idx = True, None
                for k2, t2 in toks[ti + 1:]:  # the <img> inside decides which Media item the <source>s share
                    if k2 != "tag":
                        continue
                    n2 = tag_name(t2)
                    if t2.startswith("</") and n2 == "picture":
                        break
                    if n2 == "img":
                        s2 = get_attr(t2, "src") or get_attr(t2, "data-src")
                        if s2 and not s2.startswith("data:"):
                            pic_idx = add_image(s2, get_attr(t2, "alt") or "")
                        break
            elif name == "img":
                src, lazy = get_attr(tok, "src"), get_attr(tok, "data-src")
                real = lazy if (not src or src.startswith("data:")) and lazy and not lazy.startswith("data:") else src
                if real and not real.startswith("data:"):
                    i = pic_idx if in_picture and pic_idx is not None else add_image(real, get_attr(tok, "alt") or "")
                    tok = set_attr(tok, "src", ph("i", i))
                    tok = set_attr(tok, "alt", ph("alt", i))
                    if lazy is not None:
                        tok = set_attr(tok, "data-src", ph("i", i))
                    for a in ("srcset", "data-srcset", "sizes"):
                        tok = drop_attr(tok, a)
            elif name == "source" and in_picture:
                ss = get_attr(tok, "srcset") or get_attr(tok, "data-srcset")
                first = re.split(r"\s+", ss.strip(), maxsplit=1)[0].rstrip(",") if ss else ""
                if first and not first.startswith("data:"):
                    i = pic_idx if pic_idx is not None else add_image(first)
                    tok = set_attr(tok, "srcset", ph("i", i))
                    for a in ("data-srcset", "sizes", "type"):
                        tok = drop_attr(tok, a)
            elif name == "a":
                href = get_attr(tok, "href")
                if href is not None and not href.startswith(("javascript:", "#")):
                    link_idx = len(links)
                    links.append({"text": "", "url": href})
                    tok = set_attr(tok, "href", ph("a", link_idx))
            style = get_attr(tok, "style")
            if style and "url(" in style.lower():
                def bg(m):
                    u = m.group(2).strip()
                    if u.startswith("data:") or not u.lower().split("?")[0].endswith(IMAGE_EXT):
                        return m.group(0)
                    return f"url({ph('i', add_image(u))})"
                new_style = BG_URL.sub(bg, style)
                if new_style != style:
                    tok = set_attr(tok, "style", htmlmod.escape(new_style, quote=True))
            if name and name not in VOID and not tok.endswith("/>"):
                stack.append(name)
            out.append(tok)
            continue
        # text node
        stripped = tok.strip()
        if not stripped:
            out.append(tok)
            continue
        value = htmlmod.unescape(stripped)
        pre = "pre" in stack
        if not pre:
            value = re.sub(r"\s+", " ", value)
        lead = tok[:len(tok) - len(tok.lstrip())]
        trail = tok[len(tok.rstrip()):]
        i = len(texts)
        texts.append({"tag": stack[-1] if stack else "", "value": value})
        if link_idx is not None and not links[link_idx]["text"]:
            links[link_idx]["text"] = value[:80]
        out.append(f"{lead}{ph('p' if pre else 't', i)}{trail}")
    for l in links:
        if not l["text"]:
            l["text"] = "(icon / image link)"
    return {"template": "".join(out), "texts": texts, "images": images, "links": links}


def make_section(label, html):
    c = extract_content(html)
    first = next((t["value"] for t in c["texts"] if len(t["value"]) > 3), "")
    c["label"] = label
    c["blockName"] = (first[:50] + ("…" if len(first) > 50 else "")) if first else label
    return c


def similar(a, b, threshold=0.9):
    a, b = a.strip(), b.strip()
    if a == b:
        return True
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return sm.real_quick_ratio() >= threshold and sm.quick_ratio() >= threshold and sm.ratio() >= threshold


def build_seed_data(site_dir):
    page_files = sorted(f for f in os.listdir(site_dir) if f.endswith(".html"))
    if "index.html" in page_files:  # main page first
        page_files.remove("index.html")
        page_files.insert(0, "index.html")
    slugs = assign_slugs(page_files)
    routes = {f: ("/" if f == "index.html" else "/" + s) for f, s in slugs.items()}
    rw = make_rewriter(routes)

    def rw_attrs(attrs):  # attribute text of <html>/<body>, run through the same URL rewriting
        return rw("<x" + attrs + ">")[2:-1] if attrs else ""

    analyzed = []
    for f in page_files:
        with open(os.path.join(site_dir, f), encoding="utf-8", errors="replace") as fh:
            analyzed.append((f, analyze_page(fh.read())))

    # header/footer from the main page become shared "site-sections"
    header_html = footer_html = ""
    if analyzed:
        secs = analyzed[0][1]["sections"]
        if len(secs) >= 2 and looks_like(secs[0]["node"], "header"):
            header_html = rw(secs[0]["html"])
        if len(secs) >= 2 and looks_like(secs[-1]["node"], "footer"):
            footer_html = rw(secs[-1]["html"])

    pages = []
    for f, a in analyzed:
        secs = [{"label": label_of(s["node"]), "html": rw(s["html"])} for s in a["sections"]]
        show_header = show_footer = False
        # same (or nearly same, e.g. only the active menu link differs) header/footer -> use the global
        if header_html and secs and a["sections"] and looks_like(a["sections"][0]["node"], "header") \
                and similar(secs[0]["html"], header_html):
            secs.pop(0)
            show_header = True
        if footer_html and secs and a["sections"] and looks_like(a["sections"][-1]["node"], "footer") \
                and similar(secs[-1]["html"], footer_html):
            secs.pop()
            show_footer = True
        pages.append({
            "title": a["title"] or f[:-5],
            "slug": slugs[f],
            "showHeader": show_header,
            "showFooter": show_footer,
            "layout": [dict(make_section(s["label"], s["html"]), blockType="section") for s in secs],
            "headHtml": rw(a["headHtml"]),
            "metaHtml": a["metaHtml"],
            "htmlAttrs": rw_attrs(a["htmlAttrs"]),
            "bodyAttrs": rw_attrs(a["bodyAttrs"]),
            "beforeHtml": rw(a["beforeHtml"]),
            "afterHtml": rw(a["afterHtml"]),
        })

    asset_dir = os.path.join(site_dir, "assets")
    images = sorted(f for f in os.listdir(asset_dir) if f.lower().endswith(IMAGE_EXT)) \
        if os.path.isdir(asset_dir) else []
    empty = {"label": "", "template": "", "texts": [], "images": [], "links": []}
    return {
        "pages": pages,
        "header": make_section("header", header_html) if header_html else empty,
        "footer": make_section("footer", footer_html) if footer_html else empty,
        "images": images,
    }


# ---------------------------------------------------------------- project files
PAYLOAD_CONFIG = """import { %(adapter)s } from '%(pkg)s'
import { lexicalEditor } from '@payloadcms/richtext-lexical'
import path from 'path'
import { buildConfig } from 'payload'
import { fileURLToPath } from 'url'
import sharp from 'sharp'

import { Users } from './collections/Users'
import { Media } from './collections/Media'
import { Pages } from './collections/Pages'
import { SiteSections } from './collections/SiteSections'

const filename = fileURLToPath(import.meta.url)
const dirname = path.dirname(filename)

export default buildConfig({
  admin: {
    user: Users.slug,
    importMap: {
      baseDir: path.resolve(dirname),
    },
  },
  collections: [Pages, SiteSections, Media, Users],
  editor: lexicalEditor(),
  // The hidden `template` fields hold a whole page section as HTML. A long section is 40 to 100 thousand characters,
  // and Payload's own default limit for text fields is 40000, which would reject the seed with "Template is invalid".
  defaultMaxTextLength: 5_000_000,
  secret: process.env.PAYLOAD_SECRET || '',
  typescript: {
    outputFile: path.resolve(dirname, 'payload-types.ts'),
  },
  db: %(expr)s,
  sharp,
  plugins: [],
})
"""

SECTION_FIELDS_TS = """import type { Field } from 'payload'

// Content-only fields (a function: each collection/global needs its own copy).
// The section's design lives in the hidden `template`; editors change only content.
export const sectionFields = (): Field[] => [
  {
    name: 'texts',
    type: 'array',
    labels: { singular: 'Text', plural: 'Texts' },
    admin: { isSortable: false, description: 'All text in this section. Edit the values only.' },
    fields: [
      {
        type: 'row',
        fields: [
          { name: 'tag', type: 'text', label: 'Type', admin: { readOnly: true, width: '15%' } },
          { name: 'value', type: 'textarea', label: 'Text', admin: { width: '85%', rows: 2 } },
        ],
      },
    ],
  },
  {
    name: 'images',
    type: 'array',
    labels: { singular: 'Image', plural: 'Images' },
    admin: { isSortable: false, description: 'To replace an image, pick a new one from Media' },
    fields: [
      {
        type: 'row',
        fields: [
          // named 'photo' (not 'image'): 'image' inside an 'images' array breaks Payload's SQL relations
          { name: 'photo', type: 'upload', label: 'Image', relationTo: 'media', admin: { width: '50%' } },
          { name: 'alt', type: 'text', label: 'Alt text', admin: { width: '50%' } },
        ],
      },
      { name: 'src', type: 'text', label: 'Original path', admin: { readOnly: true } },
    ],
  },
  {
    name: 'links',
    type: 'array',
    labels: { singular: 'Link', plural: 'Links' },
    admin: { isSortable: false, description: 'Where each button or link goes' },
    fields: [
      {
        type: 'row',
        fields: [
          { name: 'text', type: 'text', label: 'Link', admin: { readOnly: true, width: '40%' } },
          { name: 'url', type: 'text', label: 'URL', admin: { width: '60%' } },
        ],
      },
    ],
  },
  {
    type: 'collapsible',
    label: 'Animation',
    admin: { initCollapsed: true, description: 'The section animates when it scrolls into view' },
    fields: [
      {
        type: 'row',
        fields: [
          {
            name: 'animation',
            type: 'select',
            defaultValue: 'none',
            admin: { width: '40%' },
            options: [
              { label: 'None', value: 'none' },
              { label: 'Fade up', value: 'fade-up' },
              { label: 'Fade down', value: 'fade-down' },
              { label: 'Fade in', value: 'fade-in' },
              { label: 'Slide from right', value: 'slide-left' },
              { label: 'Slide from left', value: 'slide-right' },
              { label: 'Zoom in', value: 'zoom-in' },
              { label: 'Flip up', value: 'flip-up' },
            ],
          },
          { name: 'duration', type: 'number', label: 'Duration (ms)', defaultValue: 700, min: 100, max: 5000, admin: { width: '30%' } },
          { name: 'delay', type: 'number', label: 'Delay (ms)', defaultValue: 0, min: 0, max: 5000, admin: { width: '30%' } },
        ],
      },
    ],
  },
  { name: 'label', type: 'text', admin: { hidden: true } },
  { name: 'template', type: 'textarea', admin: { hidden: true } },
]
"""

PAGES_TS = """import type { CollectionConfig } from 'payload'

import { revalidateCms } from '../hooks/revalidate'
import { sectionFields } from '../fields/section'

export const Pages: CollectionConfig = {
  slug: 'pages',
  admin: {
    useAsTitle: 'title',
    defaultColumns: ['title', 'slug', 'updatedAt'],
  },
  access: {
    read: () => true,
  },
  hooks: {
    afterChange: [revalidateCms],
    afterDelete: [revalidateCms],
  },
  fields: [
    { name: 'title', type: 'text', required: true },
    {
      name: 'slug',
      type: 'text',
      required: true,
      unique: true,
      index: true,
      admin: { position: 'sidebar', description: '"home" is the main page (/). "admin", "api" and "assets" are reserved.' },
      validate: (v: unknown) =>
        typeof v === 'string' && ['admin', 'api', '_next', 'next', 'assets'].includes(v.split('/')[0].toLowerCase())
          ? 'This slug is reserved by the site'
          : true,
    },
    { name: 'showHeader', type: 'checkbox', defaultValue: true, admin: { position: 'sidebar' } },
    { name: 'showFooter', type: 'checkbox', defaultValue: true, admin: { position: 'sidebar' } },
    {
      name: 'layout',
      label: 'Sections',
      type: 'blocks',
      blocks: [
        {
          slug: 'section',
          labels: { singular: 'Section', plural: 'Sections' },
          fields: sectionFields(),
        },
      ],
    },
    // original page wrapper & styles (design only, hidden from editors)
    { name: 'headHtml', type: 'textarea', admin: { hidden: true } },
    { name: 'metaHtml', type: 'textarea', admin: { hidden: true } },
    { name: 'htmlAttrs', type: 'text', admin: { hidden: true } },
    { name: 'bodyAttrs', type: 'text', admin: { hidden: true } },
    { name: 'beforeHtml', type: 'textarea', admin: { hidden: true } },
    { name: 'afterHtml', type: 'textarea', admin: { hidden: true } },
  ],
}
"""

# Header/footer live in a small collection, content inside a blocks field (see note in the TS below)
SITE_SECTIONS_TS = """import type { CollectionConfig } from 'payload'

import { revalidateCms } from '../hooks/revalidate'
import { sectionFields } from '../fields/section'

export const SiteSections: CollectionConfig = {
  slug: 'site-sections',
  labels: { singular: 'Header / Footer', plural: 'Header & Footer' },
  admin: {
    useAsTitle: 'name',
    description: 'The header and footer shared by every page. Change them here and every page updates.',
  },
  access: {
    read: () => true,
  },
  hooks: {
    afterChange: [revalidateCms],
    afterDelete: [revalidateCms],
  },
  fields: [
    { name: 'name', type: 'text', required: true, unique: true, admin: { readOnly: true } },
    {
      // a single block (an upload inside a plain array breaks Payload 3.94 SQL adapters; inside blocks it works)
      name: 'content',
      type: 'blocks',
      minRows: 1,
      maxRows: 1,
      blocks: [{ slug: 'section', labels: { singular: 'Section', plural: 'Sections' }, fields: sectionFields() }],
    },
  ],
}
"""

REVALIDATE_TS = r"""import { revalidateTag } from 'next/cache'

export const CMS_TAG = 'cms-content'

// Runs after an editor saves or deletes content, so the cached public pages refresh straight away.
// Scripts such as `npm run seed` pass context.disableRevalidate because they run outside Next.js.
export const revalidateCms = ({ doc, req }: { doc?: any; req?: any }) => {
  if (req?.context?.disableRevalidate) return doc
  try {
    ;(revalidateTag as any)(CMS_TAG, { expire: 0 })
  } catch {
    // not inside a Next.js request: the short cache window in the route still applies
  }
  return doc
}
"""

# Pages are served as plain HTML documents (no React hydration), so the cloned markup stays exactly as-is.
ROUTE_TS = r"""import config from '@payload-config'
import { unstable_cache } from 'next/cache'
import { getPayload } from 'payload'

import { CMS_TAG } from '../../../hooks/revalidate'

const escText = (s: any) =>
  String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
const esc = (s: any) => escText(s).replace(/"/g, '&quot;')
const attrs = (a?: string) => (a && a.trim() ? ' ' + a.trim() : '')
const HTML = { 'content-type': 'text/html; charset=utf-8' }

// Reads are cached and refreshed by revalidateTag when an editor saves (see hooks/revalidate.ts).
// The 60 second window also picks up changes made outside the admin, such as `npm run seed`.
const loadPage = unstable_cache(
  async (slug: string) => {
    const payload = await getPayload({ config })
    const found = await payload.find({
      collection: 'pages',
      where: { slug: { equals: slug } },
      limit: 1,
      depth: 1,
    })
    const shared = await payload.find({ collection: 'site-sections', depth: 1, limit: 10 })
    return { page: (found.docs[0] as any) ?? null, shared: shared.docs as any[] }
  },
  ['cms-page'],
  { tags: [CMS_TAG], revalidate: 60 },
)

// Scroll animations: a section stays hidden until it reaches the viewport (or was scrolled past), then animates in
const ANIM_CSS = `<style id="cms-anim">
[data-cms-anim]{opacity:0;transition-property:opacity,transform;transition-timing-function:cubic-bezier(.2,.7,.2,1);will-change:opacity,transform}
[data-cms-anim="fade-up"]{transform:translateY(48px)}
[data-cms-anim="fade-down"]{transform:translateY(-48px)}
[data-cms-anim="slide-left"]{transform:translateX(80px)}
[data-cms-anim="slide-right"]{transform:translateX(-80px)}
[data-cms-anim="zoom-in"]{transform:scale(.9)}
[data-cms-anim="flip-up"]{transform:perspective(1200px) rotateX(18deg) translateY(30px);transform-origin:50% 100%}
[data-cms-anim].cms-in{opacity:1;transform:none}
@media (prefers-reduced-motion: reduce){[data-cms-anim]{opacity:1!important;transform:none!important;transition:none!important}}
</style><noscript><style>[data-cms-anim]{opacity:1!important;transform:none!important}</style></noscript>`
const ANIM_JS = `<script>(function(){var els=[].slice.call(document.querySelectorAll('[data-cms-anim]'));
els.forEach(function(e){e.style.transitionDuration=(e.getAttribute('data-cms-dur')||700)+'ms';e.style.transitionDelay=(e.getAttribute('data-cms-delay')||0)+'ms'});
var ticking=false;
function check(){ticking=false;var h=window.innerHeight||document.documentElement.clientHeight;
els=els.filter(function(e){if(e.getBoundingClientRect().top<h*0.9){e.classList.add('cms-in');return false}return true});
if(!els.length){window.removeEventListener('scroll',on,true);window.removeEventListener('resize',on)}}
function on(){if(!ticking){ticking=true;setTimeout(check,60)}}
window.addEventListener('scroll',on,{passive:true,capture:true});window.addEventListener('resize',on);
check();setTimeout(check,300)})();</script>`

// fill the section's design template with the editable content
function renderSection(s: any): string {
  if (!s?.template) return ''
  const anim = s.animation && s.animation !== 'none'
    ? ` data-cms-anim="${esc(s.animation)}" data-cms-dur="${Number(s.duration) || 700}" data-cms-delay="${Number(s.delay) || 0}"`
    : ''
  return s.template.replace(' data-cms-root', anim).replace(/\{\{cms:(t|p|i|alt|a)(\d+)\}\}/g, (_m: string, kind: string, n: string) => {
    const i = Number(n)
    // t = text (line breaks typed in the admin become <br>), p = preformatted text (kept as written)
    if (kind === 't') return escText(s.texts?.[i]?.value).replace(/\n/g, '<br>')
    if (kind === 'p') return escText(s.texts?.[i]?.value)
    if (kind === 'a') return esc(s.links?.[i]?.url)
    const img = s.images?.[i]
    if (kind === 'alt') return esc(img?.alt)
    const media = img?.photo
    return esc((media && typeof media === 'object' && media.url) || img?.src || '')
  })
}

const notFound = () =>
  new Response('<!DOCTYPE html><title>404</title><h1>404 - Page not found</h1>', { status: 404, headers: HTML })

export async function GET(_req: Request, { params }: { params: Promise<{ slug?: string[] }> }) {
  const parts = (await params).slug
  let slug = 'home'
  try {
    if (parts && parts.length) slug = parts.map(decodeURIComponent).join('/')
  } catch {
    return notFound()
  }
  const { page, shared } = await loadPage(slug)
  if (!page) return notFound()
  const part = (name: string) => shared.find((d: any) => d.name === name) as any
  const header: any = page.showHeader ? part('header')?.content?.[0] : null
  const footer: any = page.showFooter ? part('footer')?.content?.[0] : null

  const body = [
    page.beforeHtml,
    renderSection(header),
    ...(page.layout || []).map(renderSection),
    renderSection(footer),
    page.afterHtml,
  ]
    .filter(Boolean)
    .join('\n')
  const animated = body.includes('data-cms-anim=')
  const meta = page.metaHtml || ''
  const hasLang = /\slang\s*=/i.test(' ' + (page.htmlAttrs || ''))
  const hasViewport = /name\s*=\s*["']?viewport/i.test(meta)

  const html = `<!DOCTYPE html>
<html${hasLang ? '' : ' lang="en"'}${attrs(page.htmlAttrs)}>
<head>
<meta charset="utf-8">
${hasViewport ? '' : '<meta name="viewport" content="width=device-width, initial-scale=1">'}
${meta}
<title>${esc(page.title)}</title>
${page.headHtml || ''}
${animated ? ANIM_CSS : ''}
</head>
<body${attrs(page.bodyAttrs)}>
${body}
${animated ? ANIM_JS : ''}
</body>
</html>`
  return new Response(html, { headers: HTML })
}
"""

SEED_TS = r"""import 'dotenv/config'
import config from '@payload-config'
import fs from 'fs'
import path from 'path'
import { getPayload } from 'payload'
import { fileURLToPath } from 'url'

const dirname = path.dirname(fileURLToPath(import.meta.url))
const data = JSON.parse(fs.readFileSync(path.join(dirname, 'seed-data.json'), 'utf-8'))
const assetsDir = path.resolve(dirname, '../../public/assets')
// the seed runs outside Next.js, so the revalidation hooks must not try to call it
const context = { disableRevalidate: true }

const payload = await getPayload({ config })

const altFromFile = (file: string) =>
  file.replace(/\.[^.]+$/, '').replace(/^[0-9a-f]{8}_/, '').replace(/[_-]+/g, ' ').trim() || file

// 1) images -> Media collection (matched by `sourceFilename`, so running the seed again adds nothing)
let added = 0
for (const file of data.images) {
  const filePath = path.join(assetsDir, file)
  if (!fs.existsSync(filePath)) continue
  const found = await payload.find({
    collection: 'media',
    where: { sourceFilename: { equals: file } },
    limit: 1,
    depth: 0,
  })
  if (found.docs.length) continue
  // earlier versions stored the file name in `alt`: adopt those documents instead of uploading twice
  const legacy = await payload.find({ collection: 'media', where: { alt: { equals: file } }, limit: 5, depth: 0 })
  const old: any = legacy.docs.find((d: any) => !d.sourceFilename)
  if (old) {
    await payload.update({ collection: 'media', id: old.id, data: { sourceFilename: file, alt: altFromFile(file) }, context })
    continue
  }
  try {
    await payload.create({
      collection: 'media',
      data: { alt: altFromFile(file), sourceFilename: file },
      filePath,
      context,
    })
    added++
  } catch (e: any) {
    console.log(`media skip: ${file} (${e?.message || e})`)
  }
}
console.log(`media uploaded: ${added}`)

// 2) link every section image to its Media doc, so editors can swap it from the admin
const allMedia = await payload.find({ collection: 'media', pagination: false, depth: 0 })
const mediaByFile = new Map<string, any>(allMedia.docs.map((m: any) => [m.sourceFilename || m.alt, m.id]))
const linkImages = (section: any) => {
  for (const img of section.images || []) {
    const file = decodeURIComponent(String(img.src || '').split('?')[0].split('/').pop() || '')
    if (String(img.src || '').startsWith('/assets/') && mediaByFile.has(file)) img.photo = mediaByFile.get(file)
  }
  return section
}

// keep animation settings an editor already chose when the seed runs again
const keepAnim = (oldBlocks: any[] = [], newBlocks: any[] = []) =>
  newBlocks.forEach((b, i) => {
    const o = oldBlocks[i]
    if (o && o.label === b.label) {
      for (const k of ['animation', 'duration', 'delay']) if (o[k] != null) b[k] = o[k]
    }
  })

// 3) header / footer
for (const name of ['header', 'footer']) {
  const part = { name, content: [{ ...linkImages(data[name]), blockType: 'section', blockName: name }] }
  const found = await payload.find({
    collection: 'site-sections',
    where: { name: { equals: name } },
    limit: 1,
    depth: 0,
  })
  if (found.docs.length) {
    keepAnim((found.docs[0] as any).content, part.content)
    await payload.update({ collection: 'site-sections', id: found.docs[0].id, data: part, context })
  } else await payload.create({ collection: 'site-sections', data: part, context })
}
console.log('saved: header, footer')

// 4) pages
for (const page of data.pages) {
  page.layout.forEach(linkImages)
  const existing = await payload.find({
    collection: 'pages',
    where: { slug: { equals: page.slug } },
    limit: 1,
    depth: 0,
  })
  if (existing.docs.length) {
    keepAnim((existing.docs[0] as any).layout, page.layout)
    await payload.update({ collection: 'pages', id: existing.docs[0].id, data: page, context })
    console.log(`page updated: ${page.slug}`)
  } else {
    await payload.create({ collection: 'pages', data: page, context })
    console.log(`page created: ${page.slug}`)
  }
}
console.log('SEED DONE')
process.exit(0)
"""

README = """# %(host)s — Payload CMS

Generated by Cloner from `%(host)s`.

## Quick start

You need **Node.js 22 or newer** (https://nodejs.org) and a **PostgreSQL** server you can reach: installed on
this computer, or a hosted one such as Neon or Supabase.

```
node setup.mjs
```

It asks for your PostgreSQL details (a connection URL, or host, user, password and database name), creates the
database if it does not exist, writes `.env`, installs the packages, creates the tables, loads the content and
starts the CMS at http://localhost:3000 (admin: http://localhost:3000/admin). The first time you open `/admin`
you create an admin user.

Run `node setup.mjs` again at any time. It keeps your `.env` and nothing is added twice. Useful options:
`--database-url postgres://user:password@host:5432/dbname` (ask nothing), `--no-start`, `--port 3100`.

Doing it by hand instead: copy `.env.example` to `.env`, fill in `DATABASE_URL` and `PAYLOAD_SECRET`, then run
`npm install`, `npm run generate:importmap`, `npm run seed` and `npm run dev`. Write special characters in the
database password as %%-codes (`@` is `%%40`, `#` is `%%23`, `/` is `%%2F`, `$` is `%%24`).

## What is in it

- **Pages**: one document per cloned page. Each section is an editable block (texts, images, links).
- **Header & Footer**: the header and footer shared by every page.
- **Media**: every image from the clone. Swap an image in a section by picking another Media item.
- The original CSS, JavaScript and fonts live in `public/assets`, so the design stays the same.
- Public pages are cached and refreshed when you save in the admin. Run `npm run seed` again at any time;
  changes it makes show up within a minute.
- This download holds the content as it was when the site was cloned, not changes made in another CMS.
"""


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def env_quote(value):
    """Quote a .env value so characters like # or spaces in passwords survive dotenv parsing."""
    for q in ('"', "'", "`"):
        if q not in value:
            return q + value + q
    return value


def generate_project(site, db, db_url, log, root=None):
    """`root` is the folder that holds the site (a workspace folder); it defaults to OUT_DIR."""
    root = os.path.realpath(root or OUT_DIR)
    site_dir = os.path.join(root, site)
    if not re.match(r"^\w[\w.-]*$", site or "") or os.path.commonpath([root, os.path.realpath(site_dir)]) != root:
        raise RuntimeError("Invalid site name")
    if not os.path.isfile(os.path.join(site_dir, "index.html")):
        raise RuntimeError(f"{site} has no index.html. Clone the site first.")
    if not os.path.isdir(TEMPLATE):
        raise RuntimeError("templates/payload-blank is missing")
    if db not in DB:
        raise RuntimeError("Only PostgreSQL is supported for the CMS")
    proj = os.path.join(site_dir, "payload")
    log(f"project folder: {proj}")

    shutil.copytree(TEMPLATE, proj, dirs_exist_ok=True)
    for old in ("src/app/(frontend)/page.tsx", "src/app/(frontend)/styles.css", "src/app/(frontend)/layout.tsx",
                "src/app/(frontend)/[[...slug]]/page.tsx"):
        p = os.path.join(proj, old)
        if os.path.exists(p):
            os.remove(p)

    pkg_name, adapter, expr = DB[db]
    with open(os.path.join(TEMPLATE, "package.json"), encoding="utf-8") as f:
        pkg = json.load(f)
    version = pkg["dependencies"]["payload"]
    pkg["name"] = re.sub(r"[^a-z0-9-]", "-", site.lower()).strip("-") + "-cms"
    pkg["description"] = f"Payload CMS generated from clone of {site}"
    for d in list(pkg["dependencies"]):
        if d.startswith("@payloadcms/db-"):
            del pkg["dependencies"][d]
    pkg["dependencies"][pkg_name] = version
    for d in ("@playwright/test", "@testing-library/react", "@vitejs/plugin-react", "eslint",
              "eslint-config-next", "jsdom", "vite-tsconfig-paths", "vitest", "prettier"):
        pkg["devDependencies"].pop(d, None)
    for s in ("test", "test:e2e", "test:int", "lint"):
        pkg["scripts"].pop(s, None)
    pkg["scripts"]["seed"] = "cross-env NODE_OPTIONS=--no-deprecation payload run src/seed/seed.ts"
    pkg["scripts"]["setup"] = "node setup.mjs"
    pkg.pop("pnpm", None)
    write(os.path.join(proj, "package.json"), json.dumps(pkg, indent=2) + "\n")
    log(f"package.json: payload {version}, database adapter {pkg_name}")

    env_path = os.path.join(proj, ".env")
    if db_url:   # only when the server itself will run the CMS; otherwise `node setup.mjs` writes .env on the user's computer
        secret = None
        if os.path.exists(env_path):  # keep the old secret so existing logins keep working
            with open(env_path, encoding="utf-8") as fh:
                m = re.search(r"^PAYLOAD_SECRET=\"?([^\"\r\n]+)", fh.read(), re.M)
            secret = m.group(1).strip() if m else None
        write(env_path, f"DATABASE_URL={env_quote(db_url)}\nPAYLOAD_SECRET={secret or secrets.token_hex(24)}\n")
        log("wrote .env (DATABASE_URL, PAYLOAD_SECRET)")
    else:
        log("no database URL given: the CMS gets its database on the computer that runs it (node setup.mjs)")

    write(os.path.join(proj, "src/payload.config.ts"), PAYLOAD_CONFIG % {"adapter": adapter, "pkg": pkg_name, "expr": expr})
    write(os.path.join(proj, "src/fields/section.ts"), SECTION_FIELDS_TS)
    write(os.path.join(proj, "src/hooks/revalidate.ts"), REVALIDATE_TS)
    write(os.path.join(proj, "src/collections/Pages.ts"), PAGES_TS)
    write(os.path.join(proj, "src/collections/SiteSections.ts"), SITE_SECTIONS_TS)
    shutil.rmtree(os.path.join(proj, "src", "globals"), ignore_errors=True)  # from older versions
    write(os.path.join(proj, "src/app/(frontend)/[[...slug]]/route.ts"), ROUTE_TS)
    write(os.path.join(proj, "src/seed/seed.ts"), SEED_TS)
    write(os.path.join(proj, "README.md"), README % {"host": site})
    log("collections: Pages, Header & Footer, Media, Users; frontend route: /[[...slug]]")

    src_assets = os.path.join(site_dir, "assets")
    if os.path.isdir(src_assets):
        shutil.copytree(src_assets, os.path.join(proj, "public", "assets"), dirs_exist_ok=True)
        log(f"copied {len(os.listdir(src_assets))} asset files to public/assets")

    data = build_seed_data(site_dir)
    write(os.path.join(proj, "src/seed/seed-data.json"), json.dumps(data, ensure_ascii=False, indent=1))
    for p in data["pages"]:
        log(f"page: /{'' if p['slug'] == 'home' else p['slug']}  ({len(p['layout'])} sections"
            f"{', header' if p['showHeader'] else ''}{', footer' if p['showFooter'] else ''})")
    log(f"shared header: {'found' if data['header']['template'] else 'none'} | "
        f"shared footer: {'found' if data['footer']['template'] else 'none'} | images: {len(data['images'])}")
    n_txt = sum(len(b["texts"]) for p in data["pages"] for b in p["layout"])
    log(f"editable content: {n_txt} texts (editors never see HTML)")
    return proj


def run_cmd(cmd, cwd, log, env_extra=None, on_start=None):
    """Run a shell command and stream its output to `log`. `on_start(process)` lets the caller cancel it."""
    log(f"$ {cmd}")
    env = dict(os.environ, **(env_extra or {}))
    extra = {"start_new_session": True} if os.name != "nt" else {}   # own process group, so a cancel kills only it
    p = subprocess.Popen(cmd, cwd=cwd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", env=env, **extra)
    if on_start:
        on_start(p)
    for line in p.stdout:
        line = ANSI.sub("", line).rstrip()
        if line.strip():
            log(line)
    p.stdout.close()
    p.wait()
    if p.returncode:
        raise RuntimeError(f"command failed (exit {p.returncode}): {cmd}")
