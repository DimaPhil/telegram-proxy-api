from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path
from types import ModuleType

import pytest


def load_script(name: str) -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_script("release.py")
installer = load_script("install-tg.py")


def release_assets(directory: Path, version: str = "1.2.0") -> Path:
    wheel = directory / f"telegram_proxy_cli-{version}-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    (directory / "requirements.lock").write_text("httpx==0.28.1\n")
    release.checksums(directory)
    return wheel


def test_version_selection() -> None:
    assert release.next_version([], None, "0.1.0") == "0.2.0"
    assert release.next_version(["v1.9.2", "v1.10.4", "junk", "v2.0.0-rc1"], None, "0.1.0") == "1.11.0"
    assert release.next_version(["v1.10.4"], "2.0.0", "0.1.0") == "2.0.0"
    for version in ("1.10.4", "0.9.0", "v2.0.0", "02.0.0", "2.0.0-rc1", "2.0.0\n"):
        with pytest.raises(ValueError):
            release.next_version(["v1.10.4"], version, "0.1.0")


def test_release_versions_both_packages_and_hashes(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname = "test"\nversion = "0.1.0"\n')
    release.set_version(project, "1.2.0")
    assert 'version = "1.2.0"' in project.read_text()
    release.checksums(tmp_path)
    assert (
        tmp_path / "SHA256SUMS"
    ).read_text() == f"{hashlib.sha256(project.read_bytes()).hexdigest()}  pyproject.toml\n"


def test_installer_verifies_wheel_before_mutating(tmp_path: Path) -> None:
    wheel = release_assets(tmp_path)
    assert installer.verify(tmp_path, "1.2.0") == (wheel, tmp_path / "requirements.lock")
    wheel.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="CLI wheel checksum"):
        installer.install(tmp_path, "1.2.0", tmp_path / "prefix", tmp_path / "bin")
    assert not (tmp_path / "prefix").exists()


def test_installer_verifies_dependency_lock(tmp_path: Path) -> None:
    release_assets(tmp_path)
    (tmp_path / "requirements.lock").write_text("httpx==9.9.9\n")
    with pytest.raises(ValueError, match="Dependency lock checksum"):
        installer.install(tmp_path, "1.2.0", tmp_path / "prefix", tmp_path / "bin")
    # A release whose SHA256SUMS omits the lock is rejected too.
    (tmp_path / "requirements.lock").unlink()
    release.checksums(tmp_path)
    (tmp_path / "requirements.lock").write_text("httpx==0.28.1\n")
    with pytest.raises(ValueError, match="Dependency lock checksum"):
        installer.verify(tmp_path, "1.2.0")
    assert not (tmp_path / "prefix").exists()


def test_installer_preserves_unmanaged_command(tmp_path: Path) -> None:
    release_assets(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "tg").write_text("user executable")
    with pytest.raises(ValueError, match="unmanaged"):
        installer.install(tmp_path, "1.2.0", tmp_path / "prefix", bin_dir)
    assert (bin_dir / "tg").read_text() == "user executable"


def test_install_switches_only_after_success_and_retains_previous_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_assets(tmp_path)
    prefix, bin_dir = tmp_path / "prefix", tmp_path / "bin"
    previous = prefix / "releases" / "old" / "bin" / "tg"
    previous.parent.mkdir(parents=True)
    previous.touch()
    bin_dir.mkdir()
    (bin_dir / "tg").symlink_to(previous)

    def create_environment(path: Path) -> None:
        (path / "bin").mkdir(parents=True)
        (path / "bin/tg").touch()

    class Builder:
        def __init__(self, **kwargs: object) -> None:
            pass

        def create(self, path: Path) -> None:
            create_environment(path)

    monkeypatch.setattr(installer.venv, "EnvBuilder", Builder)
    calls: list[list[str]] = []

    def fail_skill(command: list[str], **kwargs: object) -> None:
        calls.append(command)
        if "skill" in command:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(installer.subprocess, "run", fail_skill)
    with pytest.raises(subprocess.CalledProcessError):
        installer.install(tmp_path, "1.2.0", prefix, bin_dir)
    assert (bin_dir / "tg").resolve() == previous
    assert list((prefix / "releases").iterdir()) == [previous.parent.parent]
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **kwargs: calls.append(command))
    installer.install(tmp_path, "1.2.0", prefix, bin_dir)
    assert (bin_dir / "tg").resolve() != previous
    assert previous.exists()
    assert calls[-2][-3:] == ["skill", "install", "--if-safe"]
    assert calls[-1][-3:] == ["completion", "install", "--if-safe"]
    pip = next(command for command in calls[-4:] if "pip" in command)
    assert pip[-3:] == [
        "-c",
        str(tmp_path / "requirements.lock"),
        str(tmp_path / "telegram_proxy_cli-1.2.0-py3-none-any.whl"),
    ]


def fake_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    class Builder:
        def __init__(self, **kwargs: object) -> None:
            pass

        def create(self, path: Path) -> None:
            (path / "bin").mkdir(parents=True)
            (path / "bin/tg").touch()

    monkeypatch.setattr(installer.venv, "EnvBuilder", Builder)
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **kwargs: None)


def test_install_prunes_only_old_installer_environments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release_assets(tmp_path)
    fake_environment(monkeypatch)
    prefix, bin_dir = tmp_path / "prefix", tmp_path / "bin"
    releases = prefix / "releases"
    old = [releases / f"1.{index}.0-{index:012x}" for index in range(4)]
    for age, directory in enumerate(reversed(old)):
        directory.mkdir(parents=True)
        os.utime(directory, (1_000_000 + age, 1_000_000 + age))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (releases / "1.9.0-ffffffffffff").symlink_to(outside, target_is_directory=True)
    (releases / "custom").mkdir()
    (releases / "1.8.0-000000000000.txt").touch()
    installer.install(tmp_path, "1.2.0", prefix, bin_dir)
    active = (bin_dir / "tg").resolve().parent.parent
    remaining = {path.name for path in releases.iterdir()}
    # Active plus the two most recent previous environments; unrelated entries untouched.
    assert remaining == {
        active.name,
        old[0].name,
        old[1].name,
        "1.9.0-ffffffffffff",
        "custom",
        "1.8.0-000000000000.txt",
    }
    assert (outside / "keep").exists()


def test_prune_failure_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    releases = tmp_path / "releases"
    for index in range(4):
        (releases / f"1.{index}.0-{index:012x}").mkdir(parents=True)

    def refuse(path: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(installer.shutil, "rmtree", refuse)
    installer.prune_releases(releases, releases / "1.3.0-000000000003")
    assert "could not remove old tg release" in capsys.readouterr().err
    installer.prune_releases(tmp_path / "missing", tmp_path / "missing" / "x")
    assert "could not list old tg releases" in capsys.readouterr().err
    assert len(list(releases.iterdir())) == 4


def test_release_ships_checksummed_dependency_lock(tmp_path: Path) -> None:
    root, output = tmp_path / "root", tmp_path / "dist"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "install-tg.py").write_text("installer")
    (root / "requirements.lock").write_text("httpx==0.28.1\n")
    output.mkdir()
    (output / "telegram_proxy_cli-1.2.0-py3-none-any.whl").write_bytes(b"wheel")
    release.stage_release_files(root, output, "1.2.0", "abc123")
    assert (output / "requirements.lock").read_text() == "httpx==0.28.1\n"
    sums = (output / "SHA256SUMS").read_text()
    for name in ("requirements.lock", "install-tg.py", "release.json", "telegram_proxy_cli-1.2.0-py3-none-any.whl"):
        assert f"  {name}\n" in sums
    assert installer.verify(output, "1.2.0")[1] == output / "requirements.lock"


def test_smoke_check_compares_installed_packages_with_lock(tmp_path: Path) -> None:
    lock = tmp_path / "requirements.lock"
    lock.write_text(
        "# header\nhttpx==0.28.1\n    # via telegram-proxy-cli\ncffi==2.1.1 ; platform_python_implementation != 'PyPy'\n"
        "typing-extensions==4.16.0\n"
    )
    locked = release.locked_versions(lock)
    assert locked == {"httpx": "0.28.1", "cffi": "2.1.1", "typing-extensions": "4.16.0"}
    installed = [
        {"name": "httpx", "version": "0.28.1"},
        {"name": "typing_extensions", "version": "4.16.0"},
        {"name": "pip", "version": "26.0"},
    ]
    release.check_locked(installed, locked)
    with pytest.raises(ValueError, match="typing-extensions"):
        release.check_locked([*installed[:1], {"name": "typing_extensions", "version": "4.17.0"}], locked)
    with pytest.raises(ValueError, match="HTTPX"):
        release.check_locked(installed[1:], locked)


def test_existing_release_does_not_treat_network_errors_as_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 1, "", "release not found"),
    )
    assert release.existing_release("v1.2.0") is None
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 1, "", "network unavailable"),
    )
    with pytest.raises(RuntimeError):
        release.existing_release("v1.2.0")


def test_installer_points_old_releases_without_a_lock_to_their_own_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import urllib.error

    def download(url: str, destination: Path) -> None:
        if url.endswith("/requirements.lock"):
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
        destination.write_bytes(b"")

    monkeypatch.setattr(installer, "download", download)
    monkeypatch.setattr(sys, "argv", ["install-tg.py", "--version", "1.2.0", "--prefix", str(tmp_path)])
    with pytest.raises(ValueError, match=r"v1\.2\.0 has no requirements\.lock.*v1\.2\.0/install-tg\.py"):
        installer.main()
