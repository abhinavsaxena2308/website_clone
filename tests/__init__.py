"""Shared test setup. Importing this package keeps the tests offline and fast."""
import os
import urllib.robotparser
from unittest import mock

os.environ.setdefault("CLONER_DELAY_MS", "0")   # no politeness delay between pages in tests


def offline_robots(rules=()):
    """Patch Robots so tests never fetch a real robots.txt. `rules` are robots.txt lines (empty = allow all)."""
    import cloner
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(list(rules))
    rp.modified()
    return mock.patch.object(cloner.Robots, "_load", lambda self, url: rp)
