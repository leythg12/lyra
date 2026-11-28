"""Release bundles: ``lyra-<version>.tar.gz``.

Layout (members in this order)::

    manifest.json     the manifest (UTF-8 JSON)
    manifest.sig      base64 of the raw 64-byte Ed25519 signature over the exact manifest bytes
    payload/...       lyra/, os/, scripts/, installation/ (regular files only)

Manifest::

    {format:1, version, min_compatible_version, created_at, git_commit, channel, requires_reboot,
     required_packages:[...], migrations:[{id, description?, touches:[paths under /var/lib/lyra]}],
     changelog, files:{"payload/...": sha256}, key_rotation?:{new_public_key, signature_by_old}}

Device-side verification (:func:`verify_bundle`) never uses ``tarfile.extract*``: the archive is
read as a stream; the signature is checked before any payload byte is looked at; every member must
be a regular file or directory with a clean relative name, listed in the manifest exactly once,
with a matching SHA-256; no member may be missing; sizes and counts are bounded (gzip bombs).
Files are written by this module itself with fixed modes, only below the destination directory.

Developer side: :func:`build_bundle` (used by ``deployment/release.sh`` through
``python3 -m lyra.update.bundle build``).
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import keys as K
from .layout import PAYLOAD_DIRS, iter_source_files
from .util import (SHA256_RE, UpdateError, cmp_versions, is_version, parse_version, read_source_version,
                   sha256_file, utc_now_iso)

FORMAT = 1
MAX_BUNDLE_BYTES = 200 * 1024 * 1024
MAX_UNPACKED_BYTES = 600 * 1024 * 1024
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_FILES = 20000
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_SIG_BYTES = 1024
MAX_NAME = 512
CHANNELS = ("stable", "beta")
PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]{0,99}$")
MIGRATION_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
REQUIRED_FILES = ("payload/lyra/__init__.py", "payload/lyra/config.py", "payload/lyra/update/__main__.py",
                  "payload/installation/install.sh")
MANIFEST_KEYS = {"format", "version", "min_compatible_version", "created_at", "git_commit", "channel",
                 "requires_reboot", "required_packages", "migrations", "changelog", "files", "key_rotation"}
CHUNK = 256 * 1024


def _bad(msg: str) -> UpdateError:
    return UpdateError(msg, "verify_failed")


def safe_name(name: str) -> bool:
    if not name or len(name) > MAX_NAME or "\\" in name or "\x00" in name or name.startswith("/"):
        return False
    if any(ord(c) < 0x20 for c in name):
        return False
    segs = name.split("/")
    return all(s not in ("", ".", "..") for s in segs)


def _safe_rel(path: Any, what: str) -> str:
    if not isinstance(path, str) or not safe_name(path) or ":" in path:
        raise _bad(f"invalid {what} path {path!r}")
    return path


def validate_manifest(m: Any) -> dict:
    if not isinstance(m, dict):
        raise _bad("manifest must be a JSON object")
    unknown = set(m) - MANIFEST_KEYS
    if unknown:
        raise _bad(f"manifest has unknown field(s): {', '.join(sorted(unknown))}")
    if m.get("format") != FORMAT:
        raise _bad(f"unsupported bundle format {m.get('format')!r}")
    for k in ("version", "min_compatible_version"):
        if not is_version(m.get(k)):
            raise _bad(f"manifest {k} must be MAJOR.MINOR.PATCH")
    if cmp_versions(m["min_compatible_version"], m["version"]) > 0:
        raise _bad("min_compatible_version is newer than version")
    if m.get("channel") not in CHANNELS:
        raise _bad("manifest channel must be stable or beta")
    if not isinstance(m.get("requires_reboot"), bool):
        raise _bad("requires_reboot must be a boolean")
    for k in ("created_at", "git_commit", "changelog"):
        if not isinstance(m.get(k), str) or len(m[k]) > (64 * 1024 if k == "changelog" else 128):
            raise _bad(f"manifest {k} must be a string")
    pk = m.get("required_packages")
    if not isinstance(pk, list) or len(pk) > 100 or not all(isinstance(p, str) and PKG_RE.match(p) for p in pk):
        raise _bad("required_packages must be a list of Debian package names")
    mig = m.get("migrations")
    if not isinstance(mig, list) or len(mig) > 100:
        raise _bad("migrations must be a list")
    for x in mig:
        if not isinstance(x, dict) or set(x) - {"id", "description", "touches"}:
            raise _bad("each migration must be {id, description?, touches}")
        if not isinstance(x.get("id"), str) or not MIGRATION_ID_RE.match(x["id"]):
            raise _bad("migration id must match [A-Za-z0-9_.-]{1,64}")
        if "description" in x and not isinstance(x["description"], str):
            raise _bad("migration description must be a string")
        t = x.get("touches")
        if not isinstance(t, list) or len(t) > 50:
            raise _bad("migration touches must be a list of paths under /var/lib/lyra")
        for p in t:
            _safe_rel(p, "migration")
            if p.split("/")[0] in ("device",):
                raise _bad("migrations may not touch the device identity")
    files = m.get("files")
    if not isinstance(files, dict) or not files or len(files) > MAX_FILES:
        raise _bad("manifest files must be a non-empty object")
    for name, digest in files.items():
        _safe_rel(name, "payload")
        parts = name.split("/")
        if len(parts) < 3 or parts[0] != "payload" or parts[1] not in PAYLOAD_DIRS:
            raise _bad(f"payload file outside payload/{{{','.join(PAYLOAD_DIRS)}}}: {name!r}")
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise _bad(f"invalid sha256 for {name}")
    names = set(files)
    for name in names:  # a file may not also be a directory prefix of another file
        parent = name.rsplit("/", 1)[0]
        while parent != "payload":
            if parent in names:
                raise _bad(f"{parent} is both a file and a directory")
            parent = parent.rsplit("/", 1)[0]
    for req in REQUIRED_FILES:
        if req not in files:
            raise _bad(f"bundle is missing {req}")
    kr = m.get("key_rotation")
    if kr is not None:
        if not isinstance(kr, dict) or set(kr) != {"new_public_key", "signature_by_old"}:
            raise _bad("key_rotation must be {new_public_key, signature_by_old}")
        if not all(isinstance(kr[k], str) for k in kr):
            raise _bad("key_rotation fields must be strings")
    return m


def check_versions(manifest: dict, current: str | None, allow_downgrade: bool = False) -> None:
    """Version policy: ``min_compatible_version <= current``; the bundle must be newer than the
    running release unless an explicit downgrade/reinstall (rollback) was requested."""
    if current is None:
        return
    parse_version(current)
    if cmp_versions(manifest["min_compatible_version"], current) > 0:
        raise UpdateError(f"release {manifest['version']} requires at least {manifest['min_compatible_version']} "
                          f"(installed: {current}); install the intermediate release first", "incompatible")
    if cmp_versions(manifest["version"], current) <= 0 and not allow_downgrade:
        what = "already installed" if manifest["version"] == current else "older than the installed release"
        raise UpdateError(f"release {manifest['version']} is {what} ({current}); a downgrade needs an "
                          "explicit rollback", "downgrade")


@dataclass
class VerifiedBundle:
    manifest: dict
    manifest_bytes: bytes
    signer: str                       # fingerprint of the key that signed the manifest
    path: Path
    size: int
    sha256: str
    files: int = 0
    unpacked_bytes: int = 0
    rotation_key: str | None = None   # PEM of a verified new key (key_rotation)

    @property
    def version(self) -> str:
        return self.manifest["version"]

    def summary(self) -> dict:
        m = self.manifest
        return {"version": m["version"], "channel": m["channel"], "changelog": m["changelog"],
                "requires_reboot": m["requires_reboot"], "min_compatible_version": m["min_compatible_version"],
                "created_at": m["created_at"], "git_commit": m["git_commit"], "size_bytes": self.size,
                "sha256": self.sha256, "signed_by": self.signer, "key_rotation": self.rotation_key is not None}


def _read_member(tf: tarfile.TarFile, member: tarfile.TarInfo, limit: int) -> bytes:
    if member.size > limit:
        raise _bad(f"{member.name} is too large")
    f = tf.extractfile(member)
    if f is None:
        raise _bad(f"cannot read {member.name}")
    data = f.read(limit + 1)
    if len(data) != member.size:
        raise _bad(f"{member.name}: truncated")
    return data


def _check_member(member: tarfile.TarInfo) -> None:
    if not safe_name(member.name.rstrip("/") if member.isdir() else member.name):
        raise _bad(f"unsafe path in bundle: {member.name!r}")
    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
        kind = "symlink" if member.issym() else "hard link" if member.islnk() else "special file"
        raise _bad(f"bundle contains a {kind}: {member.name!r}")


def _hash_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            n += len(b)
            h.update(b)
    return n, h.hexdigest()


def verify_bundle(path: Path | str, trusted: "K.TrustedKeys", current: str | None, *,
                  allow_downgrade: bool = False, extract_to: Path | None = None,
                  on_progress: Callable[[float], None] | None = None,
                  max_bundle_bytes: int = MAX_BUNDLE_BYTES) -> VerifiedBundle:
    """Verify (and optionally extract the payload of) a bundle. ``extract_to`` must not exist
    yet; it receives the payload tree (``lyra/``, ``os/``, ...) plus ``MANIFEST.json``."""
    path = Path(path)
    try:
        st = path.lstat()
    except OSError:
        raise UpdateError(f"bundle not found: {path}", "not_found") from None
    if not path.is_file() or path.is_symlink():
        raise _bad("bundle is not a regular file")
    if st.st_size > max_bundle_bytes:
        raise _bad(f"bundle larger than {max_bundle_bytes // (1024 * 1024)} MB")
    if len(trusted) == 0:
        raise UpdateError("no trusted release keys installed (/etc/lyra/update-keys)", "verify_failed")
    size, digest = _hash_file(path)
    if extract_to is not None:
        extract_to = Path(extract_to)
        if extract_to.exists():
            raise UpdateError(f"{extract_to} already exists", "internal")
    try:
        with open(path, "rb") as raw:
            tf = tarfile.open(fileobj=raw, mode="r|gz")
            try:
                return _verify_stream(tf, raw, path, size, digest, trusted, current, allow_downgrade,
                                      extract_to, on_progress)
            finally:
                tf.close()
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise UpdateError("not enough disk space to unpack the update", "no_space") from None
        raise _bad(f"corrupt bundle: {type(e).__name__}: {e}") from None
    except (tarfile.TarError, EOFError, zlib.error) as e:
        raise _bad(f"corrupt bundle: {type(e).__name__}: {e}") from None


def _verify_stream(tf: tarfile.TarFile, raw: Any, path: Path, size: int, digest: str, trusted: "K.TrustedKeys",
                   current: str | None, allow_downgrade: bool, extract_to: Path | None,
                   on_progress: Callable[[float], None] | None) -> VerifiedBundle:
    # tarfile in stream mode: each member's data must be read before advancing to the next one.
    members = iter(tf)
    head: list[bytes] = []
    for expected_name, limit in (("manifest.json", MAX_MANIFEST_BYTES), ("manifest.sig", MAX_SIG_BYTES)):
        m = next(members, None)
        if m is None or m.name != expected_name:
            raise _bad("bundle must start with manifest.json and manifest.sig")
        _check_member(m)
        if not m.isfile():
            raise _bad(f"{m.name} must be a regular file")
        head.append(_read_member(tf, m, limit))
    manifest_bytes, sig_text = head
    sig = K.decode_signature(sig_text)
    signer = trusted.verify(manifest_bytes, sig)
    if signer is None:
        raise _bad("manifest signature does not match any trusted release key")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _bad("manifest is not valid JSON") from None
    validate_manifest(manifest)
    check_versions(manifest, current, allow_downgrade)
    rotation = None
    kr = manifest.get("key_rotation")
    if kr is not None:
        new_key = K.parse_public_pem(kr["new_public_key"])
        if not K.verify_with(signer.key, kr["new_public_key"].encode("utf-8"),
                             K.decode_signature(kr["signature_by_old"])):
            raise _bad("key_rotation.signature_by_old is not a signature by the manifest signing key")
        rotation = K.public_pem(new_key)

    expected: dict[str, str] = manifest["files"]
    seen: set[str] = set()
    total = 0
    count = 0
    if extract_to is not None:
        extract_to.mkdir(parents=True)
        os.chmod(extract_to, 0o755)
    for member in members:
        _check_member(member)
        name = member.name.rstrip("/")
        count += 1
        if count > MAX_FILES * 2:
            raise _bad("too many members in bundle")
        if name in ("manifest.json", "manifest.sig") or not (name == "payload" or name.startswith("payload/")):
            raise _bad(f"unexpected member outside payload/: {name!r}")
        if member.isdir():
            if name in expected:
                raise _bad(f"{name} is a directory but the manifest lists a file")
            if extract_to is not None and name != "payload":
                _mkdirs(extract_to, name[len("payload/"):])
            continue
        if name not in expected:
            raise _bad(f"file not listed in the manifest: {name}")
        if name in seen:
            raise _bad(f"duplicate file in bundle: {name}")
        seen.add(name)
        if member.size > MAX_FILE_BYTES:
            raise _bad(f"{name} is too large")
        total += member.size
        if total > MAX_UNPACKED_BYTES:
            raise _bad("bundle unpacks to more than the allowed size")
        src = tf.extractfile(member)
        if src is None:
            raise _bad(f"cannot read {name}")
        h = hashlib.sha256()
        out = None
        if extract_to is not None:
            rel = name[len("payload/"):]
            parent = _mkdirs(extract_to, rel.rsplit("/", 1)[0]) if "/" in rel else extract_to
            target = parent / rel.rsplit("/", 1)[-1]
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0), 0o600)
            out = os.fdopen(fd, "wb")
        try:
            got = 0
            while True:
                b = src.read(CHUNK)
                if not b:
                    break
                got += len(b)
                if got > member.size:
                    raise _bad(f"{name}: more data than declared")
                h.update(b)
                if out is not None:
                    out.write(b)
            if got != member.size:
                raise _bad(f"{name}: truncated")
        finally:
            if out is not None:
                out.close()
        if h.hexdigest() != expected[name]:
            raise _bad(f"checksum mismatch for {name}")
        if extract_to is not None:
            os.chmod(target, 0o755 if member.mode & 0o100 else 0o644)
        if on_progress is not None and expected:
            on_progress(len(seen) / len(expected))
    missing = set(expected) - seen
    if missing:
        raise _bad(f"bundle is missing {len(missing)} file(s), e.g. {sorted(missing)[0]}")
    if extract_to is not None:
        (extract_to / "MANIFEST.json").write_bytes(manifest_bytes)
        os.chmod(extract_to / "MANIFEST.json", 0o644)
    return VerifiedBundle(manifest, manifest_bytes, signer.fingerprint, path, size, digest, len(seen), total,
                          rotation)


def _mkdirs(root: Path, rel: str) -> Path:
    """Create ``root/rel`` one segment at a time, refusing to traverse anything that is not a
    directory we created (no symlink can exist below root, but be strict anyway)."""
    p = root
    for seg in rel.split("/"):
        if not seg or seg in (".", ".."):
            raise _bad(f"unsafe directory {rel!r}")
        p = p / seg
        if p.is_symlink():
            raise _bad(f"symlink in extraction path {rel!r}")
        if p.exists():
            if not p.is_dir():
                raise _bad(f"{rel} is both a file and a directory")
        else:
            p.mkdir()
            os.chmod(p, 0o755)
    return p


# ---- build (developer side) -------------------------------------------------------------------
def collect_payload(src: Path) -> list[tuple[str, Path]]:
    """``src`` is either a repository checkout (pi/lyra, ...) or a release-layout tree (lyra/, ...)."""
    src = Path(src)
    if (src / "pi" / "lyra").is_dir():
        files = list(iter_source_files(src))
    else:
        for d in PAYLOAD_DIRS:
            if not (src / d).is_dir():
                raise UpdateError(f"{src} is neither a repository nor a release tree (missing {d}/)",
                                  "validation_failed")
        files = list(iter_source_files(src, [(d, d) for d in PAYLOAD_DIRS]))
    return [("payload/" + rel, p) for rel, p in files]


def _is_exec(p: Path) -> bool:
    if os.name == "posix":
        return bool(p.stat().st_mode & 0o100)
    with open(p, "rb") as f:
        return f.read(2) == b"#!"


def build_bundle(src: Path, out: Path, *, version: str, sign: Callable[[bytes], bytes],
                 channel: str = "stable", min_compatible_version: str | None = None,
                 requires_reboot: bool = False, required_packages: list[str] | None = None,
                 migrations: list[dict] | None = None, changelog: str = "", git_commit: str = "",
                 key_rotation: dict | None = None, created_at: str | None = None,
                 check_source_version: bool = True) -> dict:
    """Build and sign ``out`` (``lyra-<version>.tar.gz``). Returns the manifest."""
    parse_version(version)
    files = collect_payload(src)
    if check_source_version:
        cfg = next((p for n, p in files if n == "payload/lyra/config.py"), None)
        sv = read_source_version(cfg.parent) if cfg else None
        if sv != version:
            raise UpdateError(f"lyra/config.py VERSION is {sv!r}, not {version!r}", "validation_failed")
    digests = {name: sha256_file(p) for name, p in files}
    manifest: dict[str, Any] = {
        "format": FORMAT, "version": version, "min_compatible_version": min_compatible_version or version,
        "created_at": created_at or utc_now_iso(), "git_commit": git_commit, "channel": channel,
        "requires_reboot": bool(requires_reboot), "required_packages": list(required_packages or []),
        "migrations": list(migrations or []), "changelog": changelog, "files": digests,
    }
    if key_rotation is not None:
        manifest["key_rotation"] = key_rotation
    validate_manifest(manifest)
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise UpdateError("manifest too large", "validation_failed")
    sig = sign(manifest_bytes)
    if len(sig) != 64:
        raise UpdateError("signer did not return a 64-byte Ed25519 signature", "validation_failed")
    sig_bytes = (K.encode_signature(sig) + "\n").encode("ascii")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    mtime = int(time.time())

    def info(name: str, size: int, mode: int) -> tarfile.TarInfo:
        ti = tarfile.TarInfo(name)
        ti.size, ti.mode, ti.mtime = size, mode, mtime
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        ti.type = tarfile.REGTYPE
        return ti

    with tarfile.open(tmp, "w:gz", format=tarfile.PAX_FORMAT, compresslevel=9) as tf:
        tf.addfile(info("manifest.json", len(manifest_bytes), 0o644), io.BytesIO(manifest_bytes))
        tf.addfile(info("manifest.sig", len(sig_bytes), 0o644), io.BytesIO(sig_bytes))
        for name, p in files:
            with open(p, "rb") as f:
                tf.addfile(info(name, p.stat().st_size, 0o755 if _is_exec(p) else 0o644), f)
    if tmp.stat().st_size > MAX_BUNDLE_BYTES:
        tmp.unlink()
        raise UpdateError("bundle larger than 200 MB", "validation_failed")
    os.replace(tmp, out)
    return manifest


def rotation_block(old_private: Any, new_public_pem: str) -> dict:
    new_key = K.parse_public_pem(new_public_pem)
    pem = K.public_pem(new_key)
    return {"new_public_key": pem, "signature_by_old": K.encode_signature(old_private.sign(pem.encode("utf-8")))}


# ---- CLI ---------------------------------------------------------------------------------------
def _cli_build(a: argparse.Namespace) -> int:
    priv = K.load_private_key(a.key)
    migrations = []
    if a.migrations:
        migrations = json.loads(Path(a.migrations).read_text(encoding="utf-8"))
    packages: list[str] = []
    for spec in a.package or []:
        packages += [p for p in re.split(r"[\s,]+", spec) if p]
    if a.packages_file:
        for line in Path(a.packages_file).read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                packages.append(line)
    changelog = Path(a.changelog).read_text(encoding="utf-8") if a.changelog else ""
    rotation = rotation_block(priv, Path(a.rotate_to).read_text(encoding="utf-8")) if a.rotate_to else None
    m = build_bundle(a.src, a.out, version=a.version, sign=priv.sign, channel=a.channel,
                     min_compatible_version=a.min_compatible, requires_reboot=a.requires_reboot,
                     required_packages=sorted(set(packages)), migrations=migrations, changelog=changelog,
                     git_commit=a.git_commit or "", key_rotation=rotation)
    print(json.dumps({"out": str(a.out), "version": m["version"], "files": len(m["files"]),
                      "signed_by": K.fingerprint(priv.public_key()), "sha256": sha256_file(Path(a.out)),
                      "size_bytes": Path(a.out).stat().st_size}))
    return 0


def _cli_verify(a: argparse.Namespace) -> int:
    trusted = K.TrustedKeys.load(*a.keys)
    vb = verify_bundle(a.bundle, trusted, a.current, allow_downgrade=a.allow_downgrade,
                       extract_to=a.extract_to)
    print(json.dumps({"verified": True, **vb.summary(), "files": vb.files, "unpacked_bytes": vb.unpacked_bytes}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m lyra.update.bundle")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build and sign a release bundle")
    b.add_argument("--src", required=True, type=Path, help="repository checkout (git archive) or release tree")
    b.add_argument("--version", required=True)
    b.add_argument("--out", required=True, type=Path)
    b.add_argument("--key", required=True, type=Path, help="Ed25519 private key (PEM)")
    b.add_argument("--channel", default="stable", choices=CHANNELS)
    b.add_argument("--min-compatible")
    b.add_argument("--requires-reboot", action="store_true")
    b.add_argument("--package", action="append", help="required Debian package(s)")
    b.add_argument("--packages-file", type=Path)
    b.add_argument("--migrations", type=Path, help="JSON list of {id, description?, touches}")
    b.add_argument("--changelog", type=Path)
    b.add_argument("--git-commit")
    b.add_argument("--rotate-to", type=Path, help="new public key PEM to introduce (key rotation)")
    v = sub.add_parser("verify", help="verify a bundle against trusted public keys")
    v.add_argument("bundle", type=Path)
    v.add_argument("--keys", action="append", required=True, type=Path, help="directory with *.pub")
    v.add_argument("--current", help="installed version for the version policy")
    v.add_argument("--allow-downgrade", action="store_true")
    v.add_argument("--extract-to", type=Path)
    a = ap.parse_args(argv)
    try:
        return _cli_build(a) if a.cmd == "build" else _cli_verify(a)
    except (UpdateError, OSError, ValueError) as e:
        print(f"[lyra-bundle] ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
