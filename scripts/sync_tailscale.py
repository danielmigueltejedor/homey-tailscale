#!/usr/bin/env python3
"""Synchronize Homey's bundled ARM64 Tailscale binaries with upstream stable."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "bin" / "aarch64"
STABLE_INDEX_URL = "https://pkgs.tailscale.com/stable/?mode=json"
RELEASE_URL = "https://api.github.com/repos/tailscale/tailscale/releases/latest"
PACKAGE_URL = "https://pkgs.tailscale.com/stable/tailscale_{version}_arm64.tgz"
SHA256_URL = "https://pkgs.tailscale.com/stable/tailscale_{version}_arm64.tgz.sha256"
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
APP_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MAX_ARCHIVE_SIZE = 100 * 1024 * 1024
USER_AGENT = "homey-tailscale-sync"


def checked_stable_version(tag: str) -> str:
    """Only accept stable vMAJOR.MINOR.PATCH tags (Tailscale stable minors are even)."""
    match = VERSION_RE.fullmatch(tag)
    if not match or int(match.group(2)) % 2:
        raise ValueError(f"Not a stable Tailscale release tag: {tag!r}")
    return ".".join(match.groups())


def parse_stable_index(payload: dict) -> str:
    """Read the stable ARM64 tarball version from pkgs.tailscale.com/stable/?mode=json."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid Tailscale stable index payload")
    raw_version = payload.get("TarballsVersion") or payload.get("Version")
    if not isinstance(raw_version, str):
        raise ValueError("Missing TarballsVersion in Tailscale stable index")
    version = checked_stable_version(raw_version)
    tarballs = payload.get("Tarballs")
    expected_name = f"tailscale_{version}_arm64.tgz"
    if not isinstance(tarballs, dict) or tarballs.get("arm64") != expected_name:
        raise ValueError(f"Expected ARM64 tarball {expected_name!r} in Tailscale stable index")
    return version


def _get_latest_from_pkgs() -> str:
    req = urllib.request.Request(
        STABLE_INDEX_URL,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        payload = json.load(response)
    return parse_stable_index(payload)


def _get_latest_from_github() -> str:
    req = urllib.request.Request(
        RELEASE_URL,
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        release = json.load(response)
    if release.get("prerelease") or release.get("draft"):
        raise ValueError("GitHub latest release is not stable")
    return checked_stable_version(release["tag_name"])


def get_latest_stable() -> str:
    """Prefer Tailscale's official stable package index; fall back to GitHub releases."""
    try:
        return _get_latest_from_pkgs()
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as err:
        print(f"pkgs.tailscale.com index unavailable ({err}); falling back to GitHub releases")
        return _get_latest_from_github()


def parse_sha256(text: str) -> str:
    """Validate and normalize a 64-character hex SHA-256 digest."""
    token = (text or "").strip().split()[0] if (text or "").strip() else ""
    if not SHA256_RE.fullmatch(token):
        raise ValueError(f"Invalid SHA-256 checksum: {text!r}")
    return token.lower()


def fetch_sha256(version: str) -> str:
    url = SHA256_URL.format(version=version)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as response:
        payload = response.read(1024).decode("utf-8", errors="strict")
    return parse_sha256(payload)


def verify_sha256(archive: bytes, expected_hex: str) -> str:
    expected = parse_sha256(expected_hex)
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected:
        raise ValueError(f"Tarball SHA-256 mismatch: expected {expected}, got {actual}")
    return actual


def fetch_tarball(version: str) -> bytes:
    url = PACKAGE_URL.format(version=version)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as response:
        payload = response.read(MAX_ARCHIVE_SIZE + 1)
    if len(payload) > MAX_ARCHIVE_SIZE:
        raise ValueError("Upstream archive exceeds size limit")
    return payload


def binaries_from_tarball(archive: bytes, version: str) -> dict[str, bytes]:
    """Read only the two expected files; never extract arbitrary archive entries."""
    prefix = f"tailscale_{version}_arm64/"
    binaries = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for name in ("tailscale", "tailscaled"):
            member = tar.getmember(prefix + name)
            if not member.isfile() or member.size < 1_000_000:
                raise ValueError(f"Missing or unexpectedly small binary: {name}")
            src = tar.extractfile(member)
            if src is None:
                raise ValueError(f"Cannot read {name}")
            data = src.read()
            # ELF 64-bit, little endian, machine 183 (AArch64)
            if not (data[:6] == b"\x7fELF\x02\x01" and data[18:20] == b"\xb7\x00"):
                raise ValueError(f"Upstream {name} is not an AArch64 ELF executable")
            binaries[name] = data
    return binaries


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def bump_homey_release(
    previous_ts: str,
    new_ts: str,
    app_json_path: Path | None = None,
    changelog_path: Path | None = None,
) -> str:
    """Increment patch version in app.json and append bilingual changelog notes."""
    app_path = app_json_path or (ROOT / "app.json")
    log_path = changelog_path or (ROOT / ".homeychangelog.json")

    app_data = json.loads(app_path.read_text(encoding="utf-8"))
    current = app_data.get("version")
    match = APP_VERSION_RE.fullmatch(current or "")
    if not match:
        raise ValueError(f"Invalid Homey app version in {app_path}: {current!r}")
    major, minor, patch = (int(group) for group in match.groups())
    next_version = f"{major}.{minor}.{patch + 1}"
    app_data["version"] = next_version

    changelog = json.loads(log_path.read_text(encoding="utf-8"))
    if not isinstance(changelog, dict):
        raise ValueError(f"Invalid Homey changelog format in {log_path}")
    if previous_ts:
        en_note = (
            f"Update bundled Tailscale from {previous_ts} to {new_ts}, including upstream fixes "
            "and security updates. No changes to existing settings, device capabilities or Flow cards."
        )
        es_note = (
            f"Actualiza Tailscale integrado de {previous_ts} a {new_ts}, con las correcciones y "
            "actualizaciones de seguridad oficiales. Sin cambios en ajustes, capacidades ni tarjetas Flow."
        )
    else:
        en_note = (
            f"Update bundled Tailscale to {new_ts}, including upstream fixes and security updates. "
            "No changes to existing settings, device capabilities or Flow cards."
        )
        es_note = (
            f"Actualiza Tailscale integrado a {new_ts}, con las correcciones y actualizaciones de "
            "seguridad oficiales. Sin cambios en ajustes, capacidades ni tarjetas Flow."
        )
    changelog[next_version] = {"en": en_note, "es": es_note}

    app_text = json.dumps(app_data, separators=(",", ":"), ensure_ascii=False)
    changelog_text = json.dumps(changelog, indent=2, ensure_ascii=False) + "\n"
    atomic_write(app_path, app_text.encode("utf-8"))
    atomic_write(log_path, changelog_text.encode("utf-8"))
    return next_version


def sync(version: str, *, bump_homey: bool = False) -> bool:
    version_file = TARGET / "VERSION"
    previous = version_file.read_text(encoding="utf-8").strip() if version_file.exists() else ""
    if previous == version:
        print(f"Already on Tailscale {version}")
        return False

    expected_sha256 = fetch_sha256(version)
    archive = fetch_tarball(version)
    archive_sha256 = verify_sha256(archive, expected_sha256)
    print(f"tarball: {len(archive):,} bytes SHA256 {archive_sha256} (verified)")
    binaries = binaries_from_tarball(archive, version)
    for name, payload in binaries.items():
        print(f"{name}: {len(payload):,} bytes SHA256 {hashlib.sha256(payload).hexdigest()}")
    # Only replace the bundled executables after checksum and ELF validation pass.
    for name, payload in binaries.items():
        atomic_write(TARGET / name, payload, mode=0o755)
    atomic_write(version_file, (version + "\n").encode())

    readme = ROOT / "README.md"
    if readme.exists():
        text = readme.read_text(encoding="utf-8")
        text = re.sub(
            r"(?m)^(- Binaries: `bin/aarch64/` Tailscale )\S+",
            lambda match: match.group(1) + version,
            text,
        )
        readme.write_text(text, encoding="utf-8")

    if bump_homey:
        next_app = bump_homey_release(previous, version)
        print(f"Bumped Homey app version -> {next_app}")

    print(f"Updated Tailscale {previous or '(not recorded)'} -> {version}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Pin a specific stable version instead of latest")
    parser.add_argument(
        "--bump-homey",
        action="store_true",
        help="Also increment the Homey patch version in app.json and update .homeychangelog.json",
    )
    args = parser.parse_args()
    version = checked_stable_version(args.version) if args.version else get_latest_stable()
    sync(version, bump_homey=args.bump_homey)


if __name__ == "__main__":
    main()
