"""Release directory layout on the device (docs/V04_CONTRACTS.md, "Versions and layout")::

    <root>/releases/<version>/{lyra,os,scripts,installation,MANIFEST.json}
    <root>/current  -> releases/<version>
    <root>/previous -> releases/<old version>

Links are relative (``releases/<v>``) and replaced atomically: a temporary symlink is created next
to the link and renamed over it with ``os.replace`` (``rename(2)`` is atomic on POSIX), then the
directory is fsync'ed. Only ``current`` and ``previous`` are kept; :meth:`Layout.prune` removes
every other release.

Command line (used by install.sh and the image build)::

    python3 -m lyra.update.layout install-source --src <repo> --root /opt/lyra [--version X]
    python3 -m lyra.update.layout show --root /opt/lyra
"""
from __future__ import annotations

import argparse
import compileall
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Iterable

from .util import UpdateError, fsync_dir, is_version, read_source_version, rmtree, utc_now_iso

log = logging.getLogger("lyra.update.layout")

# release subdir -> repository path
SOURCE_MAP = (("lyra", "pi/lyra"), ("os", "pi/os"), ("scripts", "pi/scripts"),
              ("installation", "deployment/installation"))
PAYLOAD_DIRS = tuple(k for k, _ in SOURCE_MAP)
EXCLUDE_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache"})
EXCLUDE_SUFFIXES = (".pyc", ".pyo")


def is_excluded(name: str) -> bool:
    return name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES)


def iter_source_files(src_repo: Path, mapping: Iterable[tuple[str, str]] = SOURCE_MAP
                      ) -> Iterable[tuple[str, Path]]:
    """Yield ``(release relative path, source file)`` for a repository checkout (or, with an
    identity ``mapping``, a release-layout tree). Symlinks and special files are refused: a
    release must be plain files."""
    for dst, rel in mapping:
        base = src_repo / rel
        if not base.is_dir():
            raise UpdateError(f"source tree is missing {rel}/", "validation_failed")
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not is_excluded(d))
            for d in dirnames:
                if (Path(dirpath) / d).is_symlink():
                    raise UpdateError(f"symlink in source tree: {Path(dirpath) / d}", "validation_failed")
            for fn in sorted(filenames):
                if is_excluded(fn):
                    continue
                p = Path(dirpath) / fn
                if p.is_symlink() or not p.is_file():
                    raise UpdateError(f"not a regular file in source tree: {p}", "validation_failed")
                yield dst + "/" + p.relative_to(base).as_posix(), p


def _executable(p: Path) -> bool:
    if os.name == "posix":
        return bool(p.stat().st_mode & 0o111)
    # Windows has no exec bit: shell scripts (shebang) are executable in the release.
    try:
        with open(p, "rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def finalize_tree(tree: Path, compile_python: bool = True) -> None:
    """Make a release tree read-only for everyone but root (0755 dirs / 0644 files, scripts keep
    their exec bit), owned by root when running as root, and precompile the Python package."""
    if compile_python and (tree / "lyra").is_dir():
        try:
            compileall.compile_dir(str(tree / "lyra"), quiet=1, workers=1)
        except Exception as e:  # noqa: BLE001 - bytecode is an optimisation only
            log.warning("compileall failed: %s", e)
    is_root = os.name == "posix" and os.geteuid() == 0
    for dirpath, dirnames, filenames in os.walk(tree):
        for d in dirnames:
            p = Path(dirpath) / d
            os.chmod(p, 0o755)
            if is_root:
                os.chown(p, 0, 0, follow_symlinks=False)
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            os.chmod(p, 0o755 if mode & 0o100 else 0o644)
            if is_root:
                os.chown(p, 0, 0, follow_symlinks=False)
    os.chmod(tree, 0o755)
    if is_root:
        os.chown(tree, 0, 0)


class Layout:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def current_link(self) -> Path:
        return self.root / "current"

    @property
    def previous_link(self) -> Path:
        return self.root / "previous"

    def release_dir(self, version: str) -> Path:
        if not is_version(version):
            raise UpdateError(f"invalid release version {version!r}", "validation_failed")
        return self.releases / version

    def partial_dir(self, version: str) -> Path:
        return self.releases / f"{self.release_dir(version).name}.partial"

    # ---- links ---------------------------------------------------------------------------------
    def _link_version(self, link: Path) -> str | None:
        try:
            target = os.readlink(link)
        except OSError:
            return None
        name = target.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if not is_version(name) or not (self.releases / name).is_dir():
            return None
        return name

    def current_version(self) -> str | None:
        return self._link_version(self.current_link)

    def previous_version(self) -> str | None:
        return self._link_version(self.previous_link)

    def _replace_link(self, link: Path, version: str | None) -> None:
        if version is None:
            if link.is_symlink() or link.exists():
                _remove_link(link)
                fsync_dir(link.parent)
            return
        if not self.release_dir(version).is_dir():
            raise UpdateError(f"release {version} is not installed", "not_found")
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = link.with_name(f".{link.name}.tmp-{os.getpid()}")
        if tmp.is_symlink() or tmp.exists():
            _remove_link(tmp)
        os.symlink(os.path.join("releases", version), tmp, target_is_directory=True)
        try:
            os.replace(tmp, link)
        except PermissionError:
            if os.name == "posix":
                raise
            # Windows (development only): a directory symlink cannot be replaced in one step.
            if link.is_symlink() or link.exists():
                _remove_link(link)
            os.rename(tmp, link)
        fsync_dir(link.parent)

    def set_links(self, current: str | None, previous: str | None) -> None:
        """Point ``current``/``previous`` at the given versions (``None`` removes the link).
        ``current`` is switched first: it is the link every service follows."""
        if previous == current:
            previous = None
        self._replace_link(self.current_link, current)
        self._replace_link(self.previous_link, previous)

    def switch(self, version: str) -> str | None:
        """Make ``version`` current; the old current becomes ``previous``. Returns the old current."""
        old = self.current_version()
        if old == version:
            return old
        self.set_links(version, old if old is not None else self.previous_version())
        return old

    # ---- housekeeping --------------------------------------------------------------------------
    def installed_versions(self) -> list[str]:
        if not self.releases.is_dir():
            return []
        return sorted((p.name for p in self.releases.iterdir() if p.is_dir() and is_version(p.name)),
                      key=lambda v: tuple(int(x) for x in v.split(".")))

    def prune(self, protect: Iterable[str] = ()) -> list[str]:
        """Remove every release (and stale ``*.partial``/``*.old`` dir) that is neither current,
        previous nor in ``protect``. Returns the removed names."""
        keep = {v for v in (self.current_version(), self.previous_version(), *protect) if v}
        removed = []
        if not self.releases.is_dir():
            return removed
        for p in sorted(self.releases.iterdir()):
            if p.name in keep or p.name.startswith("."):
                continue
            base = p.name.split(".partial")[0].split(".old")[0]
            if base in keep and p.name != base and p.name.endswith(".partial"):
                continue  # an install in progress owns its .partial dir
            log.info("pruning release %s", p.name)
            rmtree(p)
            removed.append(p.name)
        if removed:
            fsync_dir(self.releases)
        return removed

    def remove_partials(self) -> list[str]:
        removed = []
        if self.releases.is_dir():
            for p in self.releases.iterdir():
                if p.name.endswith((".partial", ".old")):
                    rmtree(p)
                    removed.append(p.name)
        return removed

    # ---- install from a source tree (install.sh / image build) --------------------------------
    def install_source(self, src_repo: Path, version: str | None = None, switch: bool = True) -> str:
        src_repo = Path(src_repo).resolve()
        version = version or read_source_version(src_repo / "pi" / "lyra")
        if not is_version(version):
            raise UpdateError(f"cannot determine a MAJOR.MINOR.PATCH version for {src_repo} "
                              "(use --version)", "validation_failed")
        self.releases.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o755)
        os.chmod(self.releases, 0o755)
        final = self.release_dir(version)
        partial = self.partial_dir(version)
        rmtree(partial)
        partial.mkdir()
        for rel, src in iter_source_files(src_repo):
            dst = partial / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o755 if _executable(src) else 0o644)
        manifest = {"source": str(src_repo), "version": version, "installed_at": utc_now_iso()}
        commit = _git_commit(src_repo)
        if commit:
            manifest["git_commit"] = commit
        (partial / "MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        finalize_tree(partial)
        if final.exists():
            # Re-installing the same version: swap the tree in place. The links point at the
            # name, so they follow the new tree as soon as it is renamed into place.
            old = self.releases / f"{version}.old"
            rmtree(old)
            os.rename(final, old)
            os.rename(partial, final)
            rmtree(old)
        else:
            os.rename(partial, final)
        fsync_dir(self.releases)
        if switch:
            self.switch(version)
            self.prune()
        return version


def _remove_link(link: Path) -> None:
    try:
        os.unlink(link)
    except (IsADirectoryError, PermissionError):
        if os.name == "posix":
            raise
        os.rmdir(link)  # Windows directory symlink


def _git_commit(repo: Path) -> str | None:
    head = repo / ".git" / "HEAD"
    try:
        ref = head.read_text(encoding="utf-8").strip()
        if ref.startswith("ref: "):
            p = repo / ".git" / ref[5:]
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()[:40] or None
            return None
        return ref[:40] or None
    except OSError:
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m lyra.update.layout")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install-source", help="install a repository checkout as releases/<version>")
    p.add_argument("--src", required=True, type=Path)
    p.add_argument("--root", default="/opt/lyra", type=Path)
    p.add_argument("--version")
    p.add_argument("--no-switch", action="store_true", help="do not make it current")
    s = sub.add_parser("show", help="print current/previous/installed releases as JSON")
    s.add_argument("--root", default="/opt/lyra", type=Path)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[lyra-layout] %(message)s")
    lay = Layout(args.root)
    try:
        if args.cmd == "install-source":
            v = lay.install_source(args.src, args.version, switch=not args.no_switch)
            print(f"[lyra-layout] installed release {v} at {lay.release_dir(v)}"
                  + ("" if args.no_switch else f" (current -> releases/{v})"))
        else:
            print(json.dumps({"current": lay.current_version(), "previous": lay.previous_version(),
                              "installed": lay.installed_versions()}))
    except (UpdateError, OSError) as e:
        print(f"[lyra-layout] ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
