"""No emoji / pictograph stand-ins in any LYRA UI (tools/lint_no_emoji.py) and the icon assets
are present and consistent (one icon set: Lucide)."""
from __future__ import annotations

import importlib.util
import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load_lint():
    spec = importlib.util.spec_from_file_location("lint_no_emoji", REPO / "tools" / "lint_no_emoji.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class NoEmojiTests(unittest.TestCase):
    def test_ui_sources_have_no_emoji(self):
        lint = _load_lint()
        self.assertGreater(len(lint.files()), 20)
        self.assertEqual(lint.scan(), [])

    def test_lint_detects_emoji(self):
        lint = _load_lint()
        for ch in ("▶", "⏸", "✓", "✕", "♪", "🔊", "●", "⌘"):
            self.assertIsNotNone(lint.banned(ch), ch)
        for ch in ("–", "—", "…", "·", "°", "•", "é"):
            self.assertIsNone(lint.banned(ch), ch)


class IconAssetTests(unittest.TestCase):
    def test_one_icon_set_with_license_next_to_assets(self):
        for d in ("pi/lyra/screen/assets", "pi/lyra/api/static", "web/src/components/ui"):
            lic = REPO / d / "LICENSE.lucide.txt"
            self.assertTrue(lic.is_file(), d)
            self.assertIn("ISC License", lic.read_text(encoding="utf-8"))
        self.assertTrue((REPO / "pi/lyra/screen/assets/lucide.ttf").stat().st_size < 200_000)  # subset

    def test_screen_icon_names_used_exist(self):
        from lyra.screen import icons
        src = (REPO / "pi/lyra/screen/ui.py").read_text(encoding="utf-8")
        used = set(re.findall(r'icon\(s, "([a-z0-9-]+)"', src)) | set(re.findall(r'icon\(\w+, "([a-z0-9-]+)"', src))
        used |= set(re.findall(r'"(wifi-(?:zero|low|high|off))"', src))
        self.assertTrue(used)
        self.assertEqual(sorted(used - set(icons.CODEPOINTS)), [])

    def test_local_web_icons_used_exist(self):
        js = (REPO / "pi/lyra/api/static/icons.js").read_text(encoding="utf-8")
        available = set(json.loads(re.search(r"window\.LYRA_ICONS = (\{.*?\});", js, re.S).group(1)))
        app = (REPO / "pi/lyra/api/static/app.js").read_text(encoding="utf-8")
        html = (REPO / "pi/lyra/api/static/index.html").read_text(encoding="utf-8")
        used = set(re.findall(r'\bic\("([a-z0-9-]+)"', app)) | set(re.findall(r'data-icon="([a-z0-9-]+)"', html))
        used |= set(re.findall(r'setIcon\([^,]+, "([a-z0-9-]+)"', app))
        self.assertTrue(used)
        self.assertEqual(sorted(used - available), [])

    def test_local_ui_loads_nothing_from_the_internet(self):
        for f in ("index.html", "app.js", "app.css", "icons.js"):
            text = (REPO / "pi/lyra/api/static" / f).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(src|href)\s*=\s*[\"']https?://", text), f)
            self.assertNotIn("@import", text)
            self.assertNotIn("fonts.googleapis", text)


if __name__ == "__main__":
    unittest.main()
