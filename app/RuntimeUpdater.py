# FILE: RuntimeUpdater.py
# WHAT: Downloads, verifies and installs official releases (archives, or one standalone exe) into the manager's own folder.
# ROLE: services
# TALKS TO: nothing
# EDIT HERE: install_release for archives, install_single_file for a lone exe (OMP); never overwrites other installs
"""Safe side-by-side Windows runtime updater for Local Inference Manager.

Only official GitHub release assets for supported projects are accepted. Archives
are checksum-verified and extracted into the manager-owned managed-runtimes tree;
existing external engine installations are never modified.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import stat
import tarfile
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from typing import Any, Callable

UA = "LocalInferenceManager/5.6"
ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
MAX_ARCHIVE_BYTES = 50 * 1024**3
MAX_EXTRACTED_BYTES = 100 * 1024**3
STALE_LEFTOVER_SECONDS = 6 * 3600
# Windows opens these names as devices, with or without an extension ("nul.txt").
WINDOWS_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}
# Archive format and the file that proves an extracted archive is the right thing.
PROJECTS = {
    "strata": {"suffix": ".tar.gz", "marker": "strata-q4-lite.exe"},
    "strata-nemochonk": {"suffix": ".tar.gz", "marker": "strata-nemochonk.exe"},
    "magnitude": {"suffix": ".tar.gz", "marker": "magnitude.exe"},
    "basalt": {"suffix": ".zip", "marker": "basalt.exe"},
    # Strata's server component: python/python.exe + serve/server.py (see StrataServer.py).
    "strata-control": {"suffix": ".zip", "marker": "server.py"},
    # OMP ships as one standalone executable: no archive, so install_single_file handles it.
    "omp": {"suffix": ".exe", "marker": "omp-windows-x64.exe", "single": True},
}


class AllowedHostRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect to any host outside ALLOWED_HOSTS before the connection is made."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or (target.hostname or "").lower() not in ALLOWED_HOSTS:
            raise ValueError(f"GitHub redirected the download to an unapproved host: {target.hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(AllowedHostRedirects)


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def _safe_name(name: str) -> pathlib.PurePosixPath:
    normalized = str(name).replace("\\", "/")
    if not normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Unsafe archive path: {name!r}")
    # Common release archives prefix every member with ./; normalize that
    # harmless convention while still rejecting any parent traversal.
    while normalized.startswith("./"):
        normalized = normalized[2:]
    parts = [part for part in normalized.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Unsafe archive path: {name!r}")
    if any(":" in part for part in parts):
        raise ValueError(f"Unsafe Windows archive path: {name!r}")
    # Windows drops a trailing dot or space, so "a." and "a" would be the same file, and device names never open as files.
    if any(part.endswith((".", " ")) or part.split(".")[0].rstrip().upper() in WINDOWS_DEVICE_NAMES for part in parts):
        raise ValueError(f"Unsafe Windows archive path: {name!r}")
    return pathlib.PurePosixPath(*parts)


def _target_inside(root: pathlib.Path, relative: pathlib.PurePosixPath) -> pathlib.Path:
    target = root.joinpath(*relative.parts)
    resolved_root = root.resolve()
    resolved_target = target.resolve(strict=False)
    if resolved_target != resolved_root and resolved_root not in resolved_target.parents:
        raise ValueError(f"Archive entry escapes installation directory: {relative}")
    return target


def _download(url: str, target: pathlib.Path, expected_size: int | None,
              progress: Callable[[dict[str, Any]], None], stage: str) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise ValueError("Release download URL is not an approved HTTPS GitHub asset")
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/octet-stream"})
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    downloaded = 0
    with OPENER.open(request, timeout=90) as response:
        length_header = response.headers.get("Content-Length")
        total = int(length_header) if length_header and length_header.isdigit() else expected_size
        with target.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > MAX_ARCHIVE_BYTES:
                    raise ValueError("Release archive exceeded the 50 GiB safety limit")
                digest.update(chunk)
                output.write(chunk)
                pct = min(100.0, downloaded * 100.0 / total) if total else 0.0
                progress({"stage": stage, "bytes": downloaded, "totalBytes": total or 0, "percent": pct})
    if expected_size and downloaded != expected_size:
        raise ValueError(f"Downloaded file size mismatch: expected {expected_size}, received {downloaded}")
    return digest.hexdigest(), downloaded


def _publisher_digest(release: dict[str, Any], asset: dict[str, Any]) -> str:
    raw = str(asset.get("digest") or "").strip()
    match = re.fullmatch(r"sha256:([a-fA-F0-9]{64})", raw)
    if match:
        return match.group(1).lower()
    # Some GitHub releases still lack API digest metadata. Accept a publisher
    # SHA256SUMS file only when the exact archive name is explicitly listed.
    checksums = next((x for x in release.get("assets", [])
                      if str(x.get("name", "")).lower() in {"sha256sums.txt", "sha256sum.txt", "checksums.txt"}), None)
    if not checksums:
        raise ValueError("The publisher did not provide a verifiable SHA-256 digest for this asset; automatic installation is blocked")
    url = str(checksums.get("url") or "")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "github.com":
        raise ValueError("Publisher checksum manifest is not an approved GitHub asset")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/octet-stream"})
    with OPENER.open(req, timeout=30) as response:
        raw_text = response.read(2 * 1024 * 1024).decode("utf-8", "replace")
    wanted = pathlib.Path(str(asset.get("name", ""))).name
    for line in raw_text.splitlines():
        match = re.match(r"^\s*([a-fA-F0-9]{64})\s+\*?(.+?)\s*$", line)
        if match and pathlib.PurePosixPath(match.group(2).replace("\\", "/")).name == wanted:
            return match.group(1).lower()
    raise ValueError(f"The publisher checksum manifest does not contain {wanted}")


def _extract_zip(archive: pathlib.Path, destination: pathlib.Path) -> int:
    extracted = 0
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if not info.filename or info.filename.replace("\\", "/").strip("/") in {"", "."}:
                continue
            rel = _safe_name(info.filename.rstrip("/"))
            key = str(rel).casefold()
            if key in seen:
                raise ValueError(f"Archive contains duplicate Windows path: {info.filename}")
            seen.add(key)
            # Zip writers differ: some store only permission bits (no file-type bits).
            # Reject only entries whose type is explicitly a link or special file.
            file_type = stat.S_IFMT((info.external_attr >> 16) & 0xFFFF)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Archive contains a link or special file: {info.filename}")
            target = _target_inside(destination, rel)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            extracted += int(info.file_size)
            if extracted > MAX_EXTRACTED_BYTES:
                raise ValueError("Unpacked runtime exceeds the 100 GiB safety limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
    return extracted


def _extract_tar_gz(archive: pathlib.Path, destination: pathlib.Path) -> int:
    extracted = 0
    seen: set[str] = set()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf:  # one pass; getmembers() would read the whole archive twice
            if member.name.replace("\\", "/").strip("/") in {"", "."}:
                continue
            rel = _safe_name(member.name.rstrip("/"))
            key = str(rel).casefold()
            if key in seen:
                raise ValueError(f"Archive contains duplicate Windows path: {member.name}")
            seen.add(key)
            target = _target_inside(destination, rel)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError(f"Archive contains a link or special file: {member.name}")
            extracted += int(member.size)
            if extracted > MAX_EXTRACTED_BYTES:
                raise ValueError("Unpacked runtime exceeds the 100 GiB safety limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tf.extractfile(member)
            if source is None:
                raise ValueError(f"Could not read archive entry: {member.name}")
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
    return extracted


def _control_root(staging: pathlib.Path) -> pathlib.Path:
    """The folder of an extracted Strata control archive that holds python/ and serve/."""
    for server in sorted(staging.rglob("server.py"), key=lambda x: len(x.parts)):
        root = server.parent.parent
        if server.parent.name == "serve" and (root / "python" / "python.exe").is_file():
            return root
    raise ValueError("Strata server archive is incomplete: expected python/python.exe and serve/server.py")


def _runtime_root(project: str, executable: pathlib.Path, install_dir: pathlib.Path) -> pathlib.Path:
    """The folder that holds the engine: beside strata-q4-lite.exe, or above Basalt's bin/."""
    if project in {"strata", "strata-nemochonk"}:
        return executable.parent
    if project == "basalt" and executable.parent.name.lower() == "bin":
        return executable.parent.parent
    return install_dir


def _locate_runtime(project: str, staging: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Find the executable in an extracted archive, and the folder that becomes the install."""
    marker = PROJECTS[project]["marker"]
    executables = list(staging.rglob(marker))
    if not executables:
        raise ValueError(f"Archive did not contain {marker}")
    if project == "basalt":
        selected = sorted(executables, key=lambda p: (p.parent.name.lower() != "bin", len(p.parts)))[0]
        runtime_root = _runtime_root(project, selected, staging)
        dependencies = (runtime_root / "requirements.txt").is_file() or ((runtime_root / "pyproject.toml").is_file() and (runtime_root / "uv.lock").is_file())
        if not (runtime_root / "serve").is_dir() or not dependencies:
            raise ValueError("Basalt archive is incomplete: expected bin/, serve/ and the release's dependency manifest")
        return selected, staging
    if project == "strata-control":
        component = _control_root(staging)
        return component / "serve" / "server.py", component
    if project == "magnitude":
        selected = executables[0]
        required = ("magnitude-service.exe", "magnitude-launcher.exe", "desktop-host.node", "update-configuration.json", "update-trust.json")
        if not all((selected.parent / name).is_file() for name in required):
            raise ValueError("Magnitude archive is missing its standalone CLI dependencies")
        return selected, selected.parent
    return executables[0], staging


def _version_tag(release: dict[str, Any]) -> str:
    """The release tag as a safe folder name."""
    raw = str(release.get("tag") or release.get("tag_name") or "latest")
    return re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-_") or "latest"


def _remove_stale_leftovers(managed_root: pathlib.Path) -> None:
    """A crash skips install_release's cleanup; archives and half-extracted folders would fill the disk."""
    cutoff = time.time() - STALE_LEFTOVER_SECONDS
    leftovers = [*(managed_root / ".downloads").glob("*"), *managed_root.glob("*/.staging-*"), *managed_root.glob("*/*/.staging-*")]
    for path in leftovers:
        try:
            if path.stat().st_mtime >= cutoff:
                continue  # a younger one may belong to an install that is running right now
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass


# WHY LONG: one install from checksum to atomic rename; each early exit cleans the same staging folder
def install_release(project: str, release: dict[str, Any], asset: dict[str, Any],
                    managed_root: pathlib.Path,
                    progress: Callable[[dict[str, Any]], None],
                    destination: pathlib.Path | None = None) -> dict[str, Any]:
    """Install one verified archive. `destination` places a companion (Strata's server) inside an engine folder.

    Returns the executable's path and `root`, the folder that holds the engine (Strata's `control` goes beside it).
    """
    if project not in PROJECTS:
        raise ValueError("Unsupported runtime updater project")
    _remove_stale_leftovers(managed_root)
    name = pathlib.Path(str(asset.get("name", ""))).name
    if not name or name != str(asset.get("name", "")):
        raise ValueError("Release asset has an unsafe filename")
    if not name.lower().endswith(PROJECTS[project]["suffix"]):
        raise ValueError("Selected release archive does not match the runtime archive format")
    version_tag = _version_tag(release)
    project_dir = (destination.parent if destination else managed_root / project)
    if project == "magnitude":
        # The publisher CLI recognizes a standalone installation by cli/<version>/magnitude.exe.
        match = re.search(r"(\d+\.\d+\.\d+)$", version_tag)
        if not match:
            raise ValueError("Magnitude archive requires an exact release version")
        version_tag = match.group(1)
        project_dir = project_dir / "cli"
    final_dir = destination or project_dir / version_tag
    if final_dir.is_dir():
        existing = list(final_dir.rglob(PROJECTS[project]["marker"]))
        if existing:
            return {"path": str(existing[0]), "root": str(_runtime_root(project, existing[0], final_dir)),
                    "version": version_tag, "alreadyInstalled": True}
        raise ValueError(f"Managed runtime directory already exists but is incomplete: {final_dir}. It was not overwritten.")

    downloads = managed_root / ".downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    archive_path = downloads / f"{project}-{version_tag}-{uuid.uuid4().hex[:8]}-{name}"
    staging = project_dir / f".staging-{version_tag}-{uuid.uuid4().hex[:8]}"
    project_dir.mkdir(parents=True, exist_ok=True)
    try:
        progress({"stage": "verifying publisher checksum", "percent": 0.0})
        expected_sha = _publisher_digest(release, asset)
        digest, size = _download(str(asset.get("url") or ""), archive_path,
                                 int(asset.get("size") or 0) or None, progress, "downloading release archive")
        if digest.lower() != expected_sha.lower():
            raise ValueError(f"SHA-256 verification failed for {name}")
        progress({"stage": "checksum verified · extracting runtime", "percent": 100.0, "bytes": size, "totalBytes": size})
        staging.mkdir(parents=True, exist_ok=False)
        if PROJECTS[project]["suffix"] == ".tar.gz":
            extracted = _extract_tar_gz(archive_path, staging)
        else:
            extracted = _extract_zip(archive_path, staging)
        selected, moved = _locate_runtime(project, staging)
        progress({"stage": "registering verified runtime", "percent": 100.0, "extractedBytes": extracted})
        # Same-volume atomic directory rename; existing external runtimes are never touched.
        os.replace(moved, final_dir)
        installed_exe = final_dir / selected.relative_to(moved)
        if not installed_exe.is_file():
            raise ValueError("Runtime install completed but the expected executable is missing")
        return {"path": str(installed_exe), "root": str(_runtime_root(project, installed_exe, final_dir)),
                "version": version_tag, "alreadyInstalled": False, "sha256": expected_sha, "size": size}
    finally:
        shutil.rmtree(staging, ignore_errors=True)  # a failed install, or the outer folder a wrapped archive leaves behind
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass  # a scanner may hold it; the next install's stale-leftover sweep removes it

def _download_verified_exe(release: dict[str, Any], asset: dict[str, Any], part: pathlib.Path,
                           progress: Callable[[dict[str, Any]], None]) -> tuple[str, int]:
    """Download one executable to `part`; return its publisher SHA-256 and size once hash and 'MZ' header match."""
    progress({"stage": "verifying publisher checksum", "percent": 0.0})
    expected_sha = _publisher_digest(release, asset)
    digest, size = _download(str(asset.get("url") or ""), part, int(asset.get("size") or 0) or None, progress, "downloading release executable")
    if digest.lower() != expected_sha.lower():
        raise ValueError(f"SHA-256 verification failed for {asset.get('name')}")
    with part.open("rb") as handle:
        if handle.read(2) != b"MZ":
            raise ValueError(f"{asset.get('name')} is not a Windows executable")
    return expected_sha, size


def install_single_file(project: str, release: dict[str, Any], asset: dict[str, Any],
                        managed_root: pathlib.Path,
                        progress: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Install a release that is one standalone executable (OMP) into managed_root/<project>/<tag>/.

    The same rules as install_release: publisher SHA-256 first, download to `<name>.part`, move into
    place only after the size and hash match, and never touch an existing folder.
    """
    spec = PROJECTS.get(project) or {}
    name = pathlib.Path(str(asset.get("name", ""))).name
    if not spec.get("single") or name != str(asset.get("name", "")) or name != spec["marker"]:
        raise ValueError(f"Release asset is not the expected {project} executable")
    version_tag = _version_tag(release)
    project_dir = managed_root / project
    final_dir = project_dir / version_tag
    if (final_dir / name).is_file():
        return {"path": str(final_dir / name), "root": str(final_dir), "version": version_tag, "alreadyInstalled": True}
    if final_dir.exists():
        raise ValueError(f"Managed runtime directory already exists but is incomplete: {final_dir}. It was not overwritten.")
    _remove_stale_leftovers(managed_root)
    staging = project_dir / f".staging-{version_tag}-{uuid.uuid4().hex[:8]}"
    try:
        part = staging / f"{name}.part"
        expected_sha, size = _download_verified_exe(release, asset, part, progress)
        part.replace(staging / name)
        progress({"stage": "checksum verified · registering executable", "percent": 100.0, "bytes": size, "totalBytes": size})
        os.replace(staging, final_dir)  # same-volume atomic rename
        return {"path": str(final_dir / name), "root": str(final_dir), "version": version_tag,
                "alreadyInstalled": False, "sha256": expected_sha, "size": size}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
