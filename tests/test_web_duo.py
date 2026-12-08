"""The iPhone Duo's two screens, measured: folded 466x678pt, unfolded 890x626pt landscape.

Unfolded is regular width under a finger, where the herd stays up as a sidebar beside an open
session (the HIG's split view). Folded is a phone and must keep the one-column session. Both are
asserted on rendered boxes, with a touch context so `pointer: coarse` is what the page sees.

Skipped, not failed, when playwright or a chromium build is missing.
"""
import os
from pathlib import Path
import unittest

PAGE = (Path(__file__).resolve().parents[1] / "web" / "index.html").as_uri()
FOLDED = {"width": 466, "height": 678}
UNFOLDED = {"width": 890, "height": 626}

CHROME_CANDIDATES = [
    os.environ.get("HERDR_TEST_CHROME", ""),
    os.path.expanduser("~/.cache/ms-playwright/chromium-1223/chrome-linux64/chrome"),
    "/usr/bin/chromium",
    "/usr/bin/google-chrome",
]


def _chrome():
    return next((p for p in CHROME_CANDIDATES if p and os.path.exists(p)), None)


try:  # pragma: no cover - environment probe
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

_shared = {}


def setUpModule():  # noqa: N802
    if sync_playwright is None or _chrome() is None:
        return
    _shared["playwright"] = sync_playwright().start()
    _shared["browser"] = _shared["playwright"].chromium.launch(executable_path=_chrome())


def tearDownModule():  # noqa: N802
    if "browser" in _shared:
        _shared["browser"].close()
        _shared["playwright"].stop()
    _shared.clear()


def _agent(pane_id, ws, status="idle"):
    return {"pane_id": pane_id, "agent": "claude", "label": "", "status": status,
            "cwd": "/work/api", "project": "api", "host": "local", "remote": None,
            "workspace_id": ws, "tab_id": f"{ws}:t1", "title": "", "focused": False,
            "scrollback": 0, "viewport_rows": 40, "has_session": True}


SNAPSHOT = {"type": "agents", "panes": [],
            "agents": [_agent("wA:p1", "wA", "working"), _agent("wB:p1", "wB", "blocked")]}

BOXES = """() => {
  const box = id => { const r = document.getElementById(id).getBoundingClientRect();
                      return {left: r.left, right: r.right, bottom: r.bottom, width: r.width}; };
  const input = document.querySelector('.term-input').getBoundingClientRect();
  return {list: box('agentListView'), term: box('terminalView'), inputBottom: input.bottom,
          current: [...document.querySelectorAll('#agents [aria-current="true"]')]
                     .map(e => e.dataset.paneId)};
}"""


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebDuoTests(unittest.TestCase):

    def _open(self, viewport):
        ctx = _shared["browser"].new_context(viewport=viewport, has_touch=True, is_mobile=True)
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.goto(PAGE)
        page.evaluate("s => { handleMessage(s); openTerminal('wA:p1'); }", SNAPSHOT)
        return page

    def test_unfolded_keeps_the_herd_as_a_sidebar_beside_the_session(self):
        page = self._open(UNFOLDED)
        b = page.evaluate(BOXES)
        self.assertGreater(b["list"]["width"], 250)
        self.assertLessEqual(b["list"]["right"], b["term"]["left"] + 1)
        # 626pt tall: the input row must still be on screen, which the desktop floor broke.
        self.assertLessEqual(b["inputBottom"], UNFOLDED["height"])
        self.assertEqual(b["current"], ["wA:p1"])
        # A tap in the sidebar switches the session and moves the selection with it.
        page.evaluate("openTerminal('wB:p1')")
        self.assertEqual(page.evaluate(BOXES)["current"], ["wB:p1"])

    def test_folded_is_a_phone_and_the_session_covers_the_list(self):
        page = self._open(FOLDED)
        b = page.evaluate(BOXES)
        self.assertEqual(b["list"]["width"], 0)
        self.assertEqual(b["term"]["width"], FOLDED["width"])
        self.assertLessEqual(b["inputBottom"], FOLDED["height"])


if __name__ == "__main__":
    unittest.main()
