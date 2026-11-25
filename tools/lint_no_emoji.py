#!/usr/bin/env python3
"""Fail if an emoji or a symbol stand-in for an icon appears in LYRA UI source files.

Every symbol in a LYRA interface must be a Lucide icon (tools/icons/build_icons.py), never an
emoji or a Unicode pictograph (they render as tofu/blank with SDL on the Pi and inconsistently in
browsers). Scanned: the touchscreen module, the local web UI served by lyra-core, and LYRA Web.
Full-line comments and test files are skipped. Ordinary typography (–, —, …, ·, °, •, curly
quotes) is allowed.

  python tools/lint_no_emoji.py            # exit 1 and list offending lines
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGETS = [
    ("pi/lyra/screen", (".py",)),
    ("pi/lyra/api/static", (".js", ".html", ".css")),
    ("web/src", (".ts", ".tsx", ".css", ".html")),
    ("web/index.html", (".html",)),
]
BANNED_RANGES = [
    (0x2190, 0x21FF, "arrows"),                       # ← ↑ → ↓ ↻ used as icons
    (0x2300, 0x23FF, "misc technical"),               # ⌘ ⏮ ⏭ ⏸ ⏯
    (0x2460, 0x24FF, "enclosed alphanumerics"),
    (0x25A0, 0x25FF, "geometric shapes"),             # ▶ ● ■ ◀
    (0x2600, 0x26FF, "misc symbols"),                 # ♪ ♫ ♥ ♡ ☀
    (0x2700, 0x27BF, "dingbats"),                     # ✓ ✕ ❚ ✎
    (0x2900, 0x297F, "supplemental arrows"),          # ⤮
    (0x2B00, 0x2BFF, "misc symbols and arrows"),
    (0x1F000, 0x1FAFF, "emoji / pictographs"),
    (0xFE0F, 0xFE0F, "emoji variation selector"),
    (0x200D, 0x200D, "zero-width joiner"),
    (0xE000, 0xF8FF, "private use (icon-font glyph in source)"),
]
COMMENT_PREFIXES = ("#", "//", "/*", "*", "{/*", "<!--")


def banned(ch: str) -> str | None:
    cp = ord(ch)
    for lo, hi, name in BANNED_RANGES:
        if lo <= cp <= hi:
            return name
    return None


def files() -> list[Path]:
    out: list[Path] = []
    for rel, exts in TARGETS:
        p = REPO / rel
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out += [f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix in exts
                    and ".test." not in f.name and "node_modules" not in f.parts]
    return out


def scan() -> list[str]:
    problems = []
    for f in files():
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        in_doc = False
        for n, line in enumerate(lines, 1):
            s = line.strip()
            if f.suffix == ".py" and s.count('"""') == 1:
                in_doc = not in_doc
                continue
            if in_doc or s.startswith(COMMENT_PREFIXES):
                continue
            for ch in line:
                why = banned(ch)
                if why:
                    problems.append(f"{f.relative_to(REPO).as_posix()}:{n}: U+{ord(ch):04X} ({why}): {s[:100]}")
                    break
    return problems


def main() -> int:
    problems = scan()
    for p in problems:
        print(p)
    if problems:
        print(f"\n{len(problems)} line(s) use emoji/pictographs - use a Lucide icon instead "
              "(tools/icons/build_icons.py).", file=sys.stderr)
        return 1
    print(f"no emoji in {len(files())} UI source files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
