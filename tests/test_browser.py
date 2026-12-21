"""Starting the headless browser: Playwright's own download first, then Chrome or Edge on the computer."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
import compare  # noqa: E402

MISSING = "BrowserType.launch: Executable doesn't exist at C:\\x\\ms-playwright\\chromium-1259\\chrome.exe\nlong help text"


class FakePlaywright:
    """A stand-in for sync_playwright(): `works` lists the launch options that succeed."""

    def __init__(self, works):
        self.calls = []
        self.chromium = self
        self.works = works

    def launch(self, **options):
        self.calls.append(options)
        if options in self.works:
            return f"browser{options}"
        raise RuntimeError(MISSING)


class Launch(unittest.TestCase):
    def test_playwrights_own_chromium_is_tried_first_and_nothing_else_when_it_works(self):
        pw = FakePlaywright([{}])
        self.assertEqual(compare.launch_browser(pw), "browser{}")
        self.assertEqual(pw.calls, [{}])

    def test_a_missing_download_falls_back_to_chrome_then_edge(self):
        pw = FakePlaywright([{"channel": "chrome"}])
        self.assertEqual(compare.launch_browser(pw), "browser{'channel': 'chrome'}")
        self.assertEqual(pw.calls, [{}, {"channel": "chrome"}])
        pw = FakePlaywright([{"channel": "msedge"}])
        self.assertEqual(compare.launch_browser(pw), "browser{'channel': 'msedge'}")
        self.assertEqual(pw.calls, [{}, {"channel": "chrome"}, {"channel": "msedge"}])

    def test_an_explicit_path_is_the_only_thing_tried(self):
        pw = FakePlaywright([{"channel": "chrome"}])
        with self.assertRaises(compare.BrowserUnavailable) as ctx:
            compare.launch_browser(pw, "C:/chrome.exe")
        self.assertEqual(pw.calls, [{"executable_path": "C:/chrome.exe"}])           # no silent fallback
        self.assertIn("CLONER_CHROME_PATH", str(ctx.exception))
        pw = FakePlaywright([{"executable_path": "C:/chrome.exe"}])
        self.assertIn("executable_path", compare.launch_browser(pw, "C:/chrome.exe"))

    def test_when_nothing_starts_the_message_says_what_to_do_and_what_was_tried(self):
        with self.assertRaises(compare.BrowserUnavailable) as ctx:
            compare.launch_browser(FakePlaywright([]))
        text = str(ctx.exception)
        for needle in ("Install Chrome or Edge", "playwright install chromium", "CLONER_CHROME_PATH",
                       "Playwright's Chromium", "Google Chrome", "Microsoft Edge", "Executable doesn't exist"):
            self.assertIn(needle, text)
        self.assertNotIn("long help text", text)                                      # only the first line of each error


class Wiring(unittest.TestCase):
    def test_both_the_crawler_and_compare_use_the_fallback(self):
        self.assertIs(cloner.launch_browser, compare.launch_browser)
        import inspect
        self.assertIn("launch_browser(pw, chrome_path)", inspect.getsource(compare.capture_pair))
        self.assertIn("launch_browser(pw, exe)", inspect.getsource(cloner.Cloner._ensure_browser))
        self.assertNotIn("chromium.launch", inspect.getsource(cloner.Cloner._ensure_browser))


if __name__ == "__main__":
    unittest.main()
