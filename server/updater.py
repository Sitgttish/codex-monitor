"""Lightweight, zero-intrusion GitHub update checker and safe installer for Codex Monitor.

Checks `plugin.json` on GitHub at most once per 12 hours (unless forced), caches
the result locally, and installs updates by downloading and validating the
repository tarball into a temporary directory before syncing allowlisted plugin
runtime files. Never modifies Antigravity's host app or user dispatch data.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_REPO = "Sitgttish/codex-monitor"
DEFAULT_BRANCH = "main"
CHECK_INTERVAL_SECONDS = 12 * 3600
CHECK_TIMEOUT_SECONDS = 6
DOWNLOAD_TIMEOUT_SECONDS = 25
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 15 * 1024 * 1024

SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")

ALLOWLIST_FILES = ("plugin.json", "mcp_config.json", "hooks.json")
ALLOWLIST_DIRS = ("assets", "bin", "rules", "server", "ui")


def parse_semver(version: str | None) -> tuple[int, int, int]:
    if not isinstance(version, str):
        return (0, 0, 0)
    m = SEMVER_RE.match(version.strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def is_newer_version(remote: str | None, local: str | None) -> bool:
    r = parse_semver(remote)
    l = parse_semver(local)
    return r != (0, 0, 0) and r > l


def read_local_version(plugin_root: Path) -> str:
    manifest = plugin_root / "plugin.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("version"), str) and data["version"].strip():
            return data["version"].strip()
    except (OSError, ValueError):
        pass
    return "0.0.0"


def _repo_slug(plugin_root: Path) -> str:
    manifest = plugin_root / "plugin.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        repo = str(data.get("repository") or data.get("homepage") or "").strip()
        m = re.match(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git|/)?$", repo)
        if m:
            return m.group(1)
    except (OSError, ValueError):
        pass
    return DEFAULT_REPO


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_fetch_bytes(url: str, timeout: int, max_bytes: int) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("Only HTTPS URLs are permitted for update checks")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "codex-monitor-updater/1.0", "Accept": "*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Remote update payload exceeded size limit")
    return data


def _read_cache(cache_path: Path) -> dict[str, Any] | None:
    try:
        if cache_path.is_symlink() or not cache_path.is_file():
            return None
        raw = cache_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if cache_path.parent.is_symlink() or cache_path.is_symlink():
            return
        fd, tmp = tempfile.mkstemp(prefix=".upd-", dir=cache_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, cache_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


def check_for_update(
    plugin_root: Path,
    data_dir: Path,
    *,
    force: bool = False,
    fetcher: Callable[[str, int, int], bytes] | None = None,
) -> dict[str, Any]:
    """Return update availability metadata, using a 12-hour local cache unless forced."""
    plugin_root = Path(plugin_root).resolve()
    data_dir = Path(data_dir)
    current = read_local_version(plugin_root)
    repo = _repo_slug(plugin_root)
    repo_url = f"https://github.com/{repo}"
    cache_path = data_dir / "update_check.json"
    now = time.time()

    if not force:
        cached = _read_cache(cache_path)
        if cached and cached.get("repo") == repo and cached.get("current_version") == current:
            ts = cached.get("checked_ts")
            if isinstance(ts, (int, float)) and 0 <= now - ts < CHECK_INTERVAL_SECONDS:
                latest = str(cached.get("latest_version") or current)
                return dict(
                    current_version=current,
                    latest_version=latest,
                    update_available=is_newer_version(latest, current),
                    checked_at=cached.get("checked_at") or _iso_now(),
                    repo_url=repo_url,
                    cached=True,
                    error=cached.get("error"),
                )

    raw_url = f"https://raw.githubusercontent.com/{repo}/{DEFAULT_BRANCH}/plugin.json"
    fetch = fetcher or _default_fetch_bytes
    try:
        raw_bytes = fetch(raw_url, CHECK_TIMEOUT_SECONDS, MAX_MANIFEST_BYTES)
        remote_manifest = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(remote_manifest, dict) or remote_manifest.get("name") != "codex-monitor":
            raise ValueError("Remote plugin.json failed identity verification")
        latest = str(remote_manifest.get("version") or "").strip()
        if parse_semver(latest) == (0, 0, 0):
            raise ValueError("Remote plugin.json contained no valid version")
        checked_at = _iso_now()
        result = dict(
            current_version=current,
            latest_version=latest,
            update_available=is_newer_version(latest, current),
            checked_at=checked_at,
            checked_ts=now,
            repo=repo,
            repo_url=repo_url,
            cached=False,
            error=None,
        )
        _write_cache(cache_path, result)
        return {k: v for k, v in result.items() if k not in ("checked_ts", "repo")}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return dict(
            current_version=current,
            latest_version=current,
            update_available=False,
            checked_at=_iso_now(),
            repo_url=repo_url,
            cached=False,
            error=str(exc)[:200],
        )


def _safe_extract_tarball(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract a GitHub tarball rejecting symlinks, device nodes, and path traversal."""
    dest_resolved = dest_dir.resolve()
    top_dirs: set[str] = set()
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        if not members or len(members) > 2000:
            raise ValueError("Unexpected archive member count")
        for m in members:
            name = m.name
            if not name or name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"Unsafe absolute path in archive: {name!r}")
            parts = Path(name).parts
            if any(p in ("..", "") for p in parts):
                raise ValueError(f"Unsafe path traversal in archive: {name!r}")
            if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                raise ValueError(f"Unsupported link/special file in archive: {name!r}")
            if not (m.isdir() or m.isreg()):
                continue
            target = (dest_resolved / name).resolve()
            if target != dest_resolved and not str(target).startswith(str(dest_resolved) + os.sep):
                raise ValueError(f"Archive member escapes extraction root: {name!r}")
            top_dirs.add(parts[0])
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    continue
                with src, open(target, "wb") as out_f:
                    shutil.copyfileobj(src, out_f)
    if len(top_dirs) != 1:
        raise ValueError("Archive must contain a single top-level directory")
    return dest_resolved / next(iter(top_dirs))


def _sync_dir(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink directory: {dst_dir}")
    dst_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale files inside allowlisted runtime dir (skip __pycache__)
    for root, dirs, files in os.walk(dst_dir, topdown=False):
        rel = Path(root).relative_to(dst_dir)
        for fn in files:
            p = Path(root) / fn
            if p.suffix == ".pyc" or "__pycache__" in p.parts:
                continue
            if not (src_dir / rel / fn).exists() and not p.is_symlink():
                p.unlink(missing_ok=True)
        for dn in dirs:
            if dn == "__pycache__":
                continue
            d = Path(root) / dn
            if not (src_dir / rel / dn).exists() and not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
    # Copy fresh files atomically
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = Path(root).relative_to(src_dir)
        target_dir = dst_dir / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for fn in files:
            if fn.endswith(".pyc"):
                continue
            src_file = Path(root) / fn
            dst_file = target_dir / fn
            if dst_file.is_symlink():
                raise ValueError(f"Refusing to overwrite symlink file: {dst_file}")
            fd, tmp = tempfile.mkstemp(prefix=".sync-", dir=target_dir)
            try:
                with os.fdopen(fd, "wb") as out_f, open(src_file, "rb") as in_f:
                    shutil.copyfileobj(in_f, out_f)
                os.replace(tmp, dst_file)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise


def install_update(
    plugin_root: Path,
    data_dir: Path,
    *,
    downloader: Callable[[str, int, int], bytes] | None = None,
) -> dict[str, Any]:
    """Download, verify, and install the latest release from GitHub into plugin_root."""
    plugin_root = Path(plugin_root).resolve()
    data_dir = Path(data_dir)
    if plugin_root.is_symlink() or not plugin_root.is_dir():
        raise ValueError("Plugin root directory is unavailable")
    previous = read_local_version(plugin_root)
    repo = _repo_slug(plugin_root)
    tar_url = f"https://codeload.github.com/{repo}/tar.gz/refs/heads/{DEFAULT_BRANCH}"
    fetch = downloader or _default_fetch_bytes

    with tempfile.TemporaryDirectory(prefix="codex-monitor-update-") as tmp_str:
        tmp_dir = Path(tmp_str)
        archive_path = tmp_dir / "release.tar.gz"
        archive_bytes = fetch(tar_url, DOWNLOAD_TIMEOUT_SECONDS, MAX_ARCHIVE_BYTES)
        archive_path.write_bytes(archive_bytes)

        extracted_root = _safe_extract_tarball(archive_path, tmp_dir / "extract")
        manifest_path = extracted_root / "plugin.json"
        if not manifest_path.is_file():
            raise ValueError("Downloaded archive is missing plugin.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("name") != "codex-monitor":
            raise ValueError("Downloaded archive failed plugin identity verification")
        new_version = str(manifest.get("version") or "").strip()
        if parse_semver(new_version) == (0, 0, 0):
            raise ValueError("Downloaded archive has invalid version in plugin.json")
        if not (extracted_root / "server" / "server.py").is_file() or not (extracted_root / "ui" / "app.html").is_file():
            raise ValueError("Downloaded archive is incomplete (missing server/server.py or ui/app.html)")

        for fname in ALLOWLIST_FILES:
            src_f = extracted_root / fname
            if src_f.is_file():
                dst_f = plugin_root / fname
                if dst_f.is_symlink():
                    raise ValueError(f"Refusing to overwrite symlink file: {dst_f}")
                fd, tmp = tempfile.mkstemp(prefix=".sync-", dir=plugin_root)
                try:
                    with os.fdopen(fd, "wb") as out_f, open(src_f, "rb") as in_f:
                        shutil.copyfileobj(in_f, out_f)
                    os.replace(tmp, dst_f)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise

        for dname in ALLOWLIST_DIRS:
            src_d = extracted_root / dname
            if src_d.is_dir():
                _sync_dir(src_d, plugin_root / dname)
        if (plugin_root / "skills").is_dir() and (extracted_root / "skills").is_dir():
            _sync_dir(extracted_root / "skills", plugin_root / "skills")

        bin_dir = plugin_root / "bin"
        if bin_dir.is_dir():
            for entry in bin_dir.iterdir():
                if entry.is_file() and not entry.is_symlink():
                    mode = entry.stat().st_mode
                    entry.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    cache_path = data_dir / "update_check.json"
    if not cache_path.is_symlink():
        cache_path.unlink(missing_ok=True)

    return dict(
        ok=True,
        previous_version=previous,
        new_version=new_version,
        repo_url=f"https://github.com/{repo}",
        message=f"已更新到 v{new_version}，请在 Antigravity 中刷新 Codex Monitor MCP 服务以加载新版。",
    )
