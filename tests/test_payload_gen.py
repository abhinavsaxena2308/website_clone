import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import payload_gen as pg  # noqa: E402


class Tokenizer(unittest.TestCase):
    def test_gt_inside_quoted_attribute_does_not_end_the_tag(self):
        kinds = [k for k, _ in pg.tokens('<a title="a > b" href="/x">go</a>')]
        self.assertEqual(kinds, ["tag", "text", "tag"])

    def test_nested_svg_is_one_token(self):
        svg = '<svg><svg><path d="M0"/></svg><g/></svg>'
        toks = list(pg.tokens("<p>a</p>" + svg + "<p>b</p>"))
        self.assertIn(("svg", svg), toks)
        self.assertEqual(toks[-1], ("tag", "</p>"))

    def test_lone_less_than_is_text(self):
        self.assertEqual([k for k, _ in pg.tokens("a < b")], ["text", "text", "text"])


class ExtractContent(unittest.TestCase):
    def test_texts_images_links(self):
        c = pg.extract_content('<h1>Hello   world</h1><img src="/assets/a.jpg" alt="A"><a href="/about">About</a>')
        self.assertEqual([t["value"] for t in c["texts"]], ["Hello world", "About"])
        self.assertEqual(c["images"][0]["src"], "/assets/a.jpg")
        self.assertEqual(c["links"], [{"text": "About", "url": "/about"}])
        self.assertIn("{{cms:t0}}", c["template"])
        self.assertIn('src="{{cms:i0}}"', c["template"])

    def test_picture_sources_share_the_img_media_item(self):
        c = pg.extract_content('<picture><source srcset="a.webp 1x, b.webp 2x" type="image/webp">'
                               '<img src="a.jpg" alt=""></picture>')
        self.assertEqual(len(c["images"]), 1)
        self.assertEqual(c["template"].count("{{cms:i0}}"), 2)
        self.assertNotIn("type=", c["template"])

    def test_inline_background_image_is_extracted(self):
        c = pg.extract_content('<div style="background-image:url(/assets/bg.png)">x</div>')
        self.assertEqual(c["images"][0]["src"], "/assets/bg.png")
        self.assertIn("url({{cms:i0}})", c["template"])

    def test_pre_text_is_marked_so_newlines_are_not_turned_into_br(self):
        c = pg.extract_content("<pre><code>a\nb</code></pre><p>x</p>")
        self.assertIn("{{cms:p0}}", c["template"])
        self.assertIn("{{cms:t1}}", c["template"])
        self.assertEqual(c["texts"][0]["value"], "a\nb")

    def test_svg_and_script_are_left_alone(self):
        c = pg.extract_content('<svg><text>keep</text></svg><script>var a="<p>";</script><p>edit</p>')
        self.assertEqual([t["value"] for t in c["texts"]], ["edit"])


class Rewriter(unittest.TestCase):
    def setUp(self):
        self.rw = pg.make_rewriter({"index.html": "/", "about.html": "/about"})

    def test_asset_urls_and_page_links(self):
        out = self.rw('<link href="assets/s.css" rel="stylesheet"><a href="about.html#team">x</a>'
                      '<img srcset="assets/a.jpg 1x, assets/b.jpg 2x">')
        self.assertIn('href="/assets/s.css"', out)
        self.assertIn('href="/about#team"', out)
        self.assertIn('srcset="/assets/a.jpg 1x, /assets/b.jpg 2x"', out)

    def test_prose_mentioning_assets_is_not_rewritten(self):
        self.assertEqual(self.rw("<p>copy the assets/ folder</p>"), "<p>copy the assets/ folder</p>")

    def test_style_blocks_and_attributes(self):
        out = self.rw('<style>a{background:url(assets/x.png)}</style><i style="background:url(assets/y.png)"></i>')
        self.assertIn("url(/assets/x.png)", out)
        self.assertIn("url(/assets/y.png)", out)


class Slugs(unittest.TestCase):
    def test_reserved_and_duplicate_slugs(self):
        s = pg.assign_slugs(["index.html", "admin.html", "api.html", "home.html", "about.html"])
        self.assertEqual(s["index.html"], "home")
        self.assertEqual(s["admin.html"], "admin-page")
        self.assertEqual(s["api.html"], "api-page")
        self.assertEqual(s["home.html"], "home-page")
        self.assertEqual(s["about.html"], "about")
        self.assertEqual(len(set(s.values())), len(s))


class TreeBuilderTests(unittest.TestCase):
    def test_offsets_match_source(self):
        html = "<html lang='en'><body class='b'>\n<div id='x'><p>hi</p></div>\n</body></html>"
        tb = pg.TreeBuilder(html)
        tb.feed(html)
        root = tb.finish()
        div = pg.find_first(root, "div")
        self.assertEqual(html[div.start:div.end], "<div id='x'><p>hi</p></div>")
        self.assertEqual(html[div.open_end:div.close_start], "<p>hi</p>")

    def test_analyze_page_keeps_html_and_body_attributes_and_meta(self):
        html = ('<!doctype html><html lang="fr" class="a"><head><meta charset="utf-8">'
                '<meta name="description" content="d"><title>T</title></head>'
                '<body class="b" data-x="1"><header>h</header><main><p>one</p></main></body></html>')
        a = pg.analyze_page(html)
        self.assertEqual(a["title"], "T")
        self.assertIn('lang="fr"', a["htmlAttrs"])
        self.assertIn('data-x="1"', a["bodyAttrs"])
        self.assertIn('name="description"', a["metaHtml"])
        self.assertNotIn("charset", a["metaHtml"])

    def test_sections_split_on_top_level_blocks(self):
        html = "<html><body><header>h</header><section>a</section><footer>f</footer></body></html>"
        a = pg.analyze_page(html)
        self.assertEqual(len(a["sections"]), 3)


class EnvQuote(unittest.TestCase):
    def test_hash_in_password_survives(self):
        self.assertEqual(pg.env_quote("postgres://u:p#1@h/db"), '"postgres://u:p#1@h/db"')
        self.assertEqual(pg.env_quote('a"b'), "'a\"b'")


if __name__ == "__main__":
    unittest.main()
