#!/usr/bin/env python3
"""Install a verified tg release into an isolated environment and install its agent skill."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import venv
from pathlib import Path

REPOSITORY = "DimaPhil/telegram-proxy-api"
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
# Release environments are named <version>-<12 hex>; pruning touches nothing else.
RELEASE_DIRECTORY = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-[0-9a-f]{12}")
LOCKFILE = "requirements.lock"
KEEP_PREVIOUS_RELEASES = 2


def wheel_name(version: str) -> str:
    return f"telegram_proxy_cli-{version}-py3-none-any.whl"


def download(url: str, destination: Path) -> None:
    with (
        urllib.request.urlopen(url, timeout=60) as response,
        destination.open("wb") as target,
    ):
        shutil.copyfileobj(response, target)


def verify(assets: Path, version: str) -> tuple[Path, Path]:
    """Return the CLI wheel and the dependency lock after checking both against SHA256SUMS."""
    entries: dict[str, str] = {}
    for line in (assets / "SHA256SUMS").read_text().splitlines():
        digest, filename = line.split("  ", 1)
        if filename in entries or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Malformed or duplicate release checksum")
        entries[filename] = digest
    verified: list[Path] = []
    for name, label in ((wheel_name(version), "CLI wheel"), (LOCKFILE, "Dependency lock")):
        path = assets / name
        if name not in entries or hashlib.sha256(path.read_bytes()).hexdigest() != entries[name]:
            raise ValueError(f"{label} checksum does not match the release")
        verified.append(path)
    return verified[0], verified[1]


def prune_releases(releases: Path, active: Path, keep: int = KEEP_PREVIOUS_RELEASES) -> None:
    """Remove old installer-made environments, keeping the active one and the `keep` most recent others.

    Only real directories directly under `releases` whose names match the installer's pattern are
    candidates; symlinks are never followed. Failures are warnings because the install succeeded.
    """
    try:
        candidates = [
            (entry.lstat().st_mtime, entry.name, entry)
            for entry in releases.iterdir()
            if entry.name != active.name
            and RELEASE_DIRECTORY.fullmatch(entry.name)
            and not entry.is_symlink()
            and entry.is_dir()
        ]
    except OSError as error:
        print(f"Warning: could not list old tg releases: {error}", file=sys.stderr)
        return
    for _, _, entry in sorted(candidates, reverse=True)[keep:]:
        try:
            shutil.rmtree(entry)
        except OSError as error:
            print(f"Warning: could not remove old tg release {entry}: {error}", file=sys.stderr)


def install(assets: Path, version: str, prefix: Path, bin_dir: Path) -> Path:
    wheel, lockfile = verify(assets, version)
    prefix = prefix.expanduser().resolve()
    bin_dir = bin_dir.expanduser().resolve()
    launcher = bin_dir / "tg"
    if (launcher.exists() or launcher.is_symlink()) and (
        not launcher.is_symlink() or not launcher.resolve().is_relative_to(prefix / "releases")
    ):
        raise ValueError(f"Refusing to replace unmanaged executable {launcher}")
    environment = prefix / "releases" / f"{version}-{uuid.uuid4().hex[:12]}"
    try:
        # Symlinks also preserve relocatable/uv-managed interpreters' library lookup.
        venv.EnvBuilder(with_pip=True, symlinks=True).create(environment)
        python = environment / "bin" / "python"
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-c",
                str(lockfile),
                str(wheel),
            ],
            check=True,
        )
        executable = environment / "bin" / "tg"
        subprocess.run([str(executable), "--version"], check=True)
        subprocess.run([str(executable), "skill", "install", "--if-safe"], check=True)
        subprocess.run([str(executable), "completion", "install", "--if-safe"], check=True)
        bin_dir.mkdir(parents=True, exist_ok=True)
        temporary = bin_dir / f".tg-{uuid.uuid4().hex}"
        try:
            temporary.symlink_to(executable)
            os.replace(temporary, launcher)
        finally:
            temporary.unlink(missing_ok=True)
    except BaseException:
        shutil.rmtree(environment, ignore_errors=True)
        raise
    prune_releases(environment.parent, environment)
    return launcher


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Exact X.Y.Z release (default: latest)")
    parser.add_argument(
        "--assets",
        type=Path,
        help="Use locally downloaded release assets; requires --version",
    )
    parser.add_argument("--prefix", type=Path, default=Path.home() / ".local/share/tg")
    parser.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
    args = parser.parse_args()
    if sys.version_info < (3, 12) or os.name != "posix":
        parser.error("tg release installation requires Python 3.12+ on macOS or Linux")
    if args.version and not VERSION.fullmatch(args.version):
        parser.error("--version must be X.Y.Z")
    if args.assets and not args.version:
        parser.error("--assets requires --version")
    with tempfile.TemporaryDirectory(prefix="tg-install-") as temporary:
        assets = args.assets or Path(temporary)
        version = args.version
        if not args.assets:
            if not version:
                metadata = assets / "github-release.json"
                download(
                    f"https://api.github.com/repos/{REPOSITORY}/releases/latest",
                    metadata,
                )
                tag = json.loads(metadata.read_text())["tag_name"]
                if not isinstance(tag, str) or not tag.startswith("v") or not VERSION.fullmatch(tag[1:]):
                    raise ValueError("Latest release does not have a supported version")
                version = tag[1:]
            base = f"https://github.com/{REPOSITORY}/releases/download/v{version}"
            for name in ("SHA256SUMS", wheel_name(version)):
                download(f"{base}/{name}", assets / name)
            try:
                download(f"{base}/{LOCKFILE}", assets / LOCKFILE)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                raise ValueError(
                    f"Release v{version} has no {LOCKFILE}; install it with that release's own installer: "
                    f"{base}/install-tg.py"
                ) from None
        assert version is not None
        launcher = install(assets, version, args.prefix, args.bin_dir)
    print(f"Installed tg {version}: {launcher}")
    print(f"Ensure {launcher.parent} is on PATH, then run: tg login --help")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Installation failed: {error}", file=sys.stderr)
        sys.exit(1)
