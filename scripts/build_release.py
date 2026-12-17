#!/usr/bin/env python3
"""Build the AstrBot-installable release zip for one nekowhale-stickers tag.

Run from anywhere with:
    python scripts/build_release.py --tag v2.3.5 --out-dir dist

The GitHub Actions release-package workflow calls this for every published
Release and for manual backfills. This script never changes version numbers:
the zip name, metadata version and tag must already agree.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import io
import re
import subprocess
import sys
import tokenize
import zipfile
from pathlib import Path, PurePosixPath

PLUGIN = "astrbot_plugin_nekowhale_stickers"
ROOT = Path(__file__).resolve().parents[1]
REQUIRED_FILES = ("main.py", "metadata.yaml", "_conf_schema.json", "README.md")


class BuildError(RuntimeError):
    pass


def _git(*args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise BuildError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def _read_metadata(tag: str) -> tuple[str, str]:
    raw = _git("show", f"{tag}:metadata.yaml").decode("utf-8-sig")
    name_match = re.search(r"^name:\s*(\S+)\s*$", raw, re.MULTILINE)
    version_match = re.search(r"^version:\s*(\S+)\s*$", raw, re.MULTILINE)
    if not name_match or not version_match:
        raise BuildError("metadata.yaml at tag is missing name/version")
    name = name_match.group(1).strip("\"'")
    version = version_match.group(1).strip("\"'")
    return name, version


def _read_main_version(tag: str) -> str:
    raw = _git("show", f"{tag}:main.py").decode("utf-8-sig")
    try:
        tree = ast.parse(raw, filename="main.py")
    except SyntaxError as exc:
        raise BuildError(f"cannot parse main.py at tag: {exc}") from exc
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "PLUGIN_VERSION" for t in node.targets):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    raise BuildError("main.py at tag is missing a string PLUGIN_VERSION")


def _check_python_syntax(zf: zipfile.ZipFile, names: list[str]) -> int:
    checked = 0
    for name in names:
        if not name.endswith(".py"):
            continue
        data = zf.read(name)
        try:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            source = data.decode(encoding)
        except (SyntaxError, UnicodeDecodeError) as exc:
            raise BuildError(f"cannot decode {name}: {exc}") from exc
        try:
            ast.parse(source, filename=name)
        except SyntaxError as exc:
            raise BuildError(f"Python syntax error in {name}: {exc}") from exc
        checked += 1
    return checked


def build(tag: str, out_dir: Path) -> None:
    # Fail early with a clear message when the tag does not exist locally.
    _git("rev-parse", "--verify", f"{tag}^{{commit}}")
    name, version = _read_metadata(tag)
    if name != PLUGIN:
        raise BuildError(f"metadata name={name!r}, expected {PLUGIN!r}")
    if tag != f"v{version}":
        raise BuildError(f"tag {tag!r} does not match metadata version {version!r}")
    main_version = _read_main_version(tag)
    if main_version != version:
        raise BuildError(
            f"main.py PLUGIN_VERSION={main_version!r} does not match metadata version {version!r}"
        )

    tracked = [
        p for p in _git("ls-tree", "-r", "--name-only", "-z", tag).decode("utf-8").split("\0")
        if p
    ]
    if not tracked:
        raise BuildError(f"tag {tag!r} contains no tracked files")

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{PLUGIN}-{version}.zip"
    zip_path.unlink(missing_ok=True)
    # Keep the archive byte-identical to the tag's git blobs on every platform:
    # Windows' core.autocrlf=true would otherwise rewrite text line endings in
    # the zip and make the package differ from what Linux CI builds.
    _git(
        "-c",
        "core.autocrlf=false",
        "archive",
        "--format=zip",
        f"--prefix={PLUGIN}/",
        "-o",
        str(zip_path),
        tag,
    )

    expected = {f"{PLUGIN}/{p}" for p in tracked}
    required = {f"{PLUGIN}/{p}" for p in REQUIRED_FILES}
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        entries = [info.filename for info in infos]
        if len(entries) != len(set(entries)):
            raise BuildError("release zip contains duplicate entries")
        for info in infos:
            pure = PurePosixPath(info.filename)
            if pure.is_absolute() or ".." in pure.parts:
                raise BuildError(f"unsafe zip path: {info.filename!r}")
            if pure.parts[0] != PLUGIN:
                raise BuildError(f"unexpected top-level directory: {info.filename!r}")
        files = {info.filename for info in infos if not info.is_dir()}
        missing = sorted(expected - files)
        extra = sorted(files - expected)
        if missing or extra:
            raise BuildError(f"zip/tree mismatch: missing={missing[:5]} extra={extra[:5]}")
        absent_required = sorted(required - files)
        if absent_required:
            raise BuildError(f"release zip lacks required files: {absent_required}")
        bad_member = zf.testzip()
        if bad_member is not None:
            raise BuildError(f"zip CRC check failed for {bad_member}")
        py_checked = _check_python_syntax(zf, sorted(files))

    digest = hashlib.sha256()
    with zip_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    with (out_dir / "SHA256SUMS.txt").open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{sha256}  {zip_path.name}\n")

    print(f"built {zip_path}")
    print(f"  tag={tag} files={len(files)} py_files={py_checked}")
    print(f"  sha256={sha256}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="git tag to archive, e.g. v2.3.5")
    parser.add_argument("--out-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    try:
        build(args.tag, args.out_dir)
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
