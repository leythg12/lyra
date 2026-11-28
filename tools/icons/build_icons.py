#!/usr/bin/env python3
"""Generate LYRA's icon assets from the Lucide icon set (ISC license) - ONE set everywhere.

  npm pack lucide-static@1.67.0 && tar -xzf lucide-static-1.67.0.tgz      # -> ./package
  pip install fonttools                                                   # build machine only
  python tools/icons/build_icons.py --package ./package

Outputs (all committed; never edited by hand):
  pi/lyra/screen/assets/lucide.ttf     touchscreen icon font, subset to the glyphs below
  pi/lyra/screen/icons.py              name -> codepoint table (block between GENERATED markers)
  pi/lyra/api/static/icons.js          inline-SVG icons for the local web UI (lyra.local)
  web/src/components/ui/lucideIcons.ts inline-SVG icon nodes for LYRA Web (music.leyth.dev)
  LICENSE.lucide.txt next to each of them

Only icons listed here are bundled. Add a name, re-run, commit.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# Touchscreen (pygame icon font). Keys are LYRA names, values Lucide names.
SCREEN = {
    "play": "play", "pause": "pause", "skip-back": "skip-back", "skip-forward": "skip-forward",
    "shuffle": "shuffle", "repeat": "repeat", "repeat-1": "repeat-1",
    "volume-1": "volume-1", "volume-2": "volume-2", "volume-x": "volume-x",
    "speaker": "speaker", "headphones": "headphones",
    "bluetooth": "bluetooth", "bluetooth-off": "bluetooth-off", "bluetooth-connected": "bluetooth-connected",
    "bluetooth-searching": "bluetooth-searching",
    "wifi": "wifi", "wifi-off": "wifi-off", "wifi-zero": "wifi-zero", "wifi-low": "wifi-low",
    "wifi-high": "wifi-high", "radio-tower": "radio-tower",
    "lock": "lock", "check": "check", "x": "x", "chevron-left": "chevron-left", "chevron-right": "chevron-right",
    "library": "library", "list-music": "list-music", "settings": "settings", "refresh-cw": "refresh-cw",
    "power": "power", "rotate-ccw": "rotate-ccw", "qr-code": "qr-code", "info": "info",
    "alert-triangle": "triangle-alert", "cloud": "cloud", "cloud-off": "cloud-off", "search": "search",
    "keyboard": "keyboard", "backspace": "delete", "arrow-up": "arrow-up", "arrow-big-up": "arrow-big-up",
    "music": "music", "disc": "disc-3", "mic-vocal": "mic-vocal", "plus": "plus", "minus": "minus",
    "eye": "eye", "eye-off": "eye-off", "pencil": "pencil", "trash": "trash-2", "loader": "loader-circle",
    "circle-check": "circle-check", "circle-x": "circle-x", "crosshair": "crosshair", "moon": "moon",
    "smartphone": "smartphone", "thermometer": "thermometer", "hard-drive": "hard-drive", "link": "link",
    # videos (stream C)
    "film": "film", "rotate-cw": "rotate-cw",
}

# Local web UI served by lyra-core (vanilla JS).
LOCAL_WEB = sorted({
    "play", "pause", "skip-back", "skip-forward", "shuffle", "repeat", "repeat-1", "volume-1", "volume-2",
    "volume-x", "music", "mic-vocal", "disc-3", "list-music", "heart", "speaker", "headphones", "bluetooth",
    "bluetooth-off", "bluetooth-connected", "wifi", "wifi-off", "wifi-zero", "wifi-low", "wifi-high",
    "radio-tower", "check", "x", "circle-check", "circle-x", "qr-code", "lock", "eye", "eye-off", "refresh-cw",
    "search", "settings", "chevron-left", "chevron-right", "power", "triangle-alert", "info", "cloud",
    "cloud-off", "house", "library", "smartphone", "trash-2", "plus", "circle", "loader-circle", "pencil",
    # videos (stream C)
    "film", "upload", "rotate-ccw", "rotate-cw", "minus", "hard-drive",
})

# LYRA Web (React): Icon.tsx name -> Lucide name.
CLOUD_WEB = {
    "home": "house", "library": "library", "playlist": "list-music", "device": "speaker", "upload": "upload",
    "settings": "settings", "search": "search", "play": "play", "pause": "pause", "stop": "square",
    "next": "skip-forward", "previous": "skip-back", "shuffle": "shuffle", "repeat": "repeat",
    "repeatOne": "repeat-1", "volume": "volume-2", "volumeMute": "volume-x", "plus": "plus", "minus": "minus",
    "trash": "trash-2", "edit": "pencil", "more": "ellipsis", "check": "check", "close": "x",
    "chevronLeft": "chevron-left", "chevronRight": "chevron-right", "chevronDown": "chevron-down",
    "chevronUp": "chevron-up", "music": "music", "disc": "disc-3", "user": "user", "logout": "log-out",
    "image": "image", "download": "download", "wifi": "wifi", "wifiOff": "wifi-off", "refresh": "refresh-cw",
    "grip": "grip-vertical", "bluetooth": "bluetooth", "speaker": "speaker", "headphones": "headphones",
    "alert": "triangle-alert", "info": "info", "copy": "copy", "grid": "layout-grid", "list": "list",
    "sync": "refresh-ccw", "cloud": "cloud", "cloudOff": "cloud-off", "cpu": "cpu", "thermometer": "thermometer",
    "memory": "memory-stick", "clock": "clock", "storage": "hard-drive", "sparkles": "sparkles",
    "filter": "funnel", "sort": "arrow-up-down", "folder": "folder", "file": "file", "link": "link",
    "qr": "qr-code", "pauseCircle": "circle-pause", "playCircle": "circle-play", "history": "history",
    "import": "import", "command": "command", "arrowUp": "arrow-up", "arrowDown": "arrow-down",
    "arrowRight": "arrow-right", "dot": "circle", "hotspot": "radio-tower",
    # v0.4 (stream A): videos section + OTA status
    "film": "film", "lock": "lock", "unlock": "lock-open", "update": "circle-arrow-up",
}

BEGIN, END = "# BEGIN GENERATED (tools/icons/build_icons.py)", "# END GENERATED"


class _SvgNodes(dict):
    """name -> [[tag, attrs], ...] read lazily from icons/<name>.svg (icon-nodes.json in
    lucide-static omits some icons that do exist as SVG files, e.g. music, trash-2)."""

    def __init__(self, icons_dir: Path):
        super().__init__()
        self.dir = icons_dir

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and (self.dir / f"{name}.svg").is_file()

    def __getitem__(self, name: str) -> list:
        import xml.etree.ElementTree as ET
        root = ET.fromstring((self.dir / f"{name}.svg").read_text(encoding="utf-8").split("-->", 1)[-1])
        out = []
        for child in root:
            tag = child.tag.split("}")[-1]
            out.append([tag, dict(child.attrib)])
        if not out:
            raise KeyError(name)
        return out


def load(package: Path) -> tuple[str, dict, dict]:
    meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
    if meta.get("name") != "lucide-static":
        sys.exit(f"{package} is not the lucide-static package")
    codepoints = json.loads((package / "font" / "codepoints.json").read_text(encoding="utf-8"))
    return meta["version"], codepoints, _SvgNodes(package / "icons")


def check(names, codepoints: dict, nodes: dict, need_font: bool) -> None:
    missing = [n for n in names if n not in nodes or (need_font and n not in codepoints)]
    if missing:
        sys.exit(f"unknown Lucide icon(s) in this version: {missing}")


def write_license(package: Path, version: str, dest_dir: Path) -> None:
    text = (package / "LICENSE").read_text(encoding="utf-8")
    (dest_dir / "LICENSE.lucide.txt").write_text(
        f"Icons: Lucide (https://lucide.dev), lucide-static v{version}\n\n{text}", encoding="utf-8", newline="\n")


def build_font(package: Path, codepoints: dict, out: Path) -> str:
    src = package / "font" / "lucide.ttf"
    try:
        from fontTools import subset  # type: ignore[import-not-found]
    except ImportError:
        shutil.copyfile(src, out)
        return "full font copied (pip install fonttools to subset)"
    opts = subset.Options()
    opts.layout_features = []
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    font = subset.load_font(str(src), opts)
    sub = subset.Subsetter(opts)
    sub.populate(unicodes=[codepoints[n] for n in set(SCREEN.values())])
    sub.subset(font)
    subset.save_font(font, str(out), opts)
    return f"subset to {len(set(SCREEN.values()))} glyphs"


def replace_block(path: Path, body: str) -> None:
    text = path.read_text(encoding="utf-8")
    pat = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
    if not pat.search(text):
        sys.exit(f"{path}: generated-block markers not found")
    path.write_text(pat.sub(lambda m: f"{BEGIN}\n{body}{END}", text), encoding="utf-8", newline="\n")


def svg_nodes(nodes: dict, name: str) -> list:
    return [[tag, {k: v for k, v in attrs.items() if k not in ("key", "class")}] for tag, attrs in nodes[name]]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True, type=Path, help="extracted lucide-static package directory")
    args = ap.parse_args()
    version, codepoints, nodes = load(args.package)
    check(SCREEN.values(), codepoints, nodes, True)
    check(LOCAL_WEB, codepoints, nodes, False)
    check(CLOUD_WEB.values(), codepoints, nodes, False)

    # touchscreen
    assets = REPO / "pi/lyra/screen/assets"
    assets.mkdir(parents=True, exist_ok=True)
    print("lucide.ttf:", build_font(args.package, codepoints, assets / "lucide.ttf"))
    write_license(args.package, version, assets)
    rows = "".join(f'    "{k}": 0x{codepoints[v]:04X},  # {v}\n' for k, v in sorted(SCREEN.items()))
    replace_block(REPO / "pi/lyra/screen/icons.py",
                  f'LUCIDE_VERSION = "{version}"\nCODEPOINTS: dict[str, int] = {{\n{rows}}}\n')

    # local web UI
    static = REPO / "pi/lyra/api/static"
    data = {n: svg_nodes(nodes, n) for n in LOCAL_WEB}
    (static / "icons.js").write_text(
        f"/* GENERATED by tools/icons/build_icons.py - Lucide v{version} (ISC, see LICENSE.lucide.txt). */\n"
        "\"use strict\";\n"
        f"window.LYRA_ICONS = {json.dumps(data, separators=(',', ':'))};\n"
        "/** icon(name, label?) -> <svg> inheriting currentColor; aria-hidden unless a label is given. */\n"
        "window.lyraIcon = function (name, label) {\n"
        "  var NS = \"http://www.w3.org/2000/svg\", s = document.createElementNS(NS, \"svg\");\n"
        "  var a = {viewBox: \"0 0 24 24\", fill: \"none\", stroke: \"currentColor\", \"stroke-width\": \"2\",\n"
        "           \"stroke-linecap\": \"round\", \"stroke-linejoin\": \"round\", \"class\": \"ic ic-\" + name, focusable: \"false\"};\n"
        "  for (var k in a) s.setAttribute(k, a[k]);\n"
        "  if (label) { s.setAttribute(\"role\", \"img\"); s.setAttribute(\"aria-label\", label); }\n"
        "  else s.setAttribute(\"aria-hidden\", \"true\");\n"
        "  (window.LYRA_ICONS[name] || []).forEach(function (n) {\n"
        "    var e = document.createElementNS(NS, n[0]);\n"
        "    for (var k in n[1]) e.setAttribute(k, n[1][k]);\n"
        "    s.appendChild(e);\n"
        "  });\n"
        "  return s;\n"
        "};\n", encoding="utf-8", newline="\n")
    write_license(args.package, version, static)

    # LYRA Web
    ui = REPO / "web/src/components/ui"
    used = sorted(set(CLOUD_WEB.values()))
    lines = [f"// GENERATED by tools/icons/build_icons.py - Lucide v{version} (ISC, see LICENSE.lucide.txt).",
             "// Only the icons LYRA Web uses are bundled. Do not edit by hand.",
             "export type IconNode = [string, Record<string, string>][];",
             "export const LUCIDE: Record<string, IconNode> = {"]
    lines += [f"  {json.dumps(n)}: {json.dumps(svg_nodes(nodes, n), separators=(',', ':'))}," for n in used]
    lines += ["};", "", "/** LYRA icon name -> Lucide icon name. */", "export const ICON_MAP = {"]
    lines += [f"  {k}: {json.dumps(v)}," for k, v in CLOUD_WEB.items()]
    lines += ["} as const;", ""]
    (ui / "lucideIcons.ts").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    write_license(args.package, version, ui)
    print(f"Lucide {version}: {len(SCREEN)} screen, {len(LOCAL_WEB)} local web, {len(used)} LYRA Web icons")


if __name__ == "__main__":
    main()
