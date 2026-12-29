#!/usr/bin/env python3
"""Stable launcher runtime for installed AppImages.

This file is copied to ``~/.local/share/appimage-installed/launcher_runtime.py``
and deliberately uses only the Python standard library. Desktop launchers call
it with a small JSON state file, so the launcher path stays valid when the
AppImage is updated to a new versioned filename.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _normalize_token(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold(), flags=re.UNICODE)


def versionless_stem(stem: str) -> str:
    """Reduce a versioned name such as ``app-1.2.3-linux-x64`` to ``app``."""
    value = stem.strip()
    match = re.search(
        r"(?i)[-_. ]v?\d+(?:\.\d+)+(?:[-_.]?(?:alpha|beta|rc|pre|dev|snapshot)[-_.]?\d*)?",
        value,
    )
    if match:
        value = value[: match.start()]
    else:
        value = re.sub(r"(?i)[-_. ]v?\d+$", "", value)
    value = re.sub(r"[-_. ]+", "-", value).strip("-_ .").casefold()
    return value


def _find_7z() -> str | None:
    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _run_7z(executable: str, arguments: list[str], timeout: int = 90) -> bytes:
    environment = os.environ.copy()
    environment["LC_ALL"] = "C.UTF-8"
    completed = subprocess.run(
        [executable, *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=environment,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.decode("utf-8", "replace").strip())
    return completed.stdout


def _parse_listing(output: str) -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}

    def flush() -> None:
        nonlocal current
        path = current.get("Path")
        if path:
            entries[path] = current
        current = {}

    for line in output.splitlines():
        if not line.strip():
            flush()
            continue
        key, separator, value = line.partition(" = ")
        if not separator:
            continue
        if key == "Path":
            flush()
            current["Path"] = value
        elif current:
            current[key] = value
    flush()
    return entries


def _parse_desktop_entry(content: str) -> dict[str, str]:
    values: dict[str, str] = {}
    in_main = False
    for raw_line in content.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_main = line == "[Desktop Entry]"
            continue
        if not in_main or "=" not in raw_line:
            continue
        key, value = raw_line.split("=", 1)
        key = key.strip()
        if key and key not in values:
            values[key] = value.strip()
    return values


def _resolve_symlink(
    executable: str,
    archive: Path,
    entries: dict[str, dict[str, str]],
    path: str,
) -> str | None:
    current = path
    for _ in range(5):
        entry = entries.get(current)
        if entry is None or entry.get("Folder") == "+":
            return None
        if not entry.get("Mode", "").startswith("l"):
            return current
        try:
            target = _run_7z(
                executable,
                ["e", "-so", "-sccUTF-8", "--", str(archive), current],
                timeout=30,
            )
        except Exception:
            return None
        if len(target) > 4096:
            return None
        target_path = target.decode("utf-8", "replace").strip()
        if not target_path or target_path == "/":
            return None
        if target_path.startswith("/"):
            next_path = target_path.lstrip("/")
        else:
            next_path = posixpath.normpath(
                posixpath.join(posixpath.dirname(current), target_path)
            )
        if next_path in ("", ".", "..") or next_path.startswith("../"):
            return None
        current = next_path
    return None


def _candidate_identity(path: Path) -> dict[str, str] | None:
    """Read stable fields from an AppImage without running it."""
    executable = _find_7z()
    if executable is None:
        return None
    try:
        listing = _run_7z(
            executable,
            ["l", "-slt", "-ba", "-sccUTF-8", "--", str(path)],
            timeout=180,
        ).decode("utf-8", "replace")
        entries = _parse_listing(listing)
        candidates = [
            entry
            for entry in entries.values()
            if entry.get("Folder") != "+"
            and "/" not in entry.get("Path", "")
            and entry.get("Path", "").lower().endswith(".desktop")
        ]
        if not candidates:
            return None
        desktop_path = sorted(
            candidates,
            key=lambda entry: (len(entry["Path"]), entry["Path"]),
        )[0]["Path"]
        resolved = _resolve_symlink(executable, path, entries, desktop_path)
        if resolved is None:
            return None
        content = _run_7z(
            executable,
            ["e", "-so", "-sccUTF-8", "--", str(path), resolved],
            timeout=60,
        )
        if len(content) > 2 * 1024 * 1024:
            return None
        values = _parse_desktop_entry(content.decode("utf-8", "replace"))
        return {
            "desktop_stem": posixpath.basename(resolved)[: -len(".desktop")],
            "name": values.get("Name", "").strip(),
            "wm_class": values.get("StartupWMClass", "").strip(),
        }
    except Exception:
        return None


def _metadata_matches(state: dict, candidate: dict[str, str]) -> bool:
    pairs = (
        ("desktop_stem", "desktop_stem"),
        ("name", "name"),
        ("wm_class", "wm_class"),
    )
    for state_key, candidate_key in pairs:
        left = str(state.get(state_key) or "").strip()
        right = str(candidate.get(candidate_key) or "").strip()
        if not left or not right:
            continue
        if _normalize_token(left) == _normalize_token(right):
            return True
        if versionless_stem(left) == versionless_stem(right):
            return True
    return False


def _filename_matches(state: dict, candidate: Path) -> bool:
    old_stem = versionless_stem(Path(str(state.get("path", ""))).stem)
    new_stem = versionless_stem(candidate.stem)
    if old_stem and new_stem and old_stem == new_stem:
        return True
    name = _normalize_token(str(state.get("name", "")))
    return bool(name) and name in _normalize_token(candidate.stem)


def _candidate_matches(state: dict, candidate: Path) -> bool:
    metadata = _candidate_identity(candidate)
    source = str(state.get("identity_source") or "")
    if metadata is not None and source != "filename":
        return _metadata_matches(state, metadata)
    return _filename_matches(state, candidate)


def _scan_candidates(app_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    try:
        entries = list(os.scandir(app_dir))
    except OSError:
        return candidates
    for entry in entries:
        if not entry.name.lower().endswith(".appimage"):
            continue
        try:
            if not entry.is_file(follow_symlinks=True):
                continue
            path = Path(entry.path)
            path.stat()
        except OSError:
            continue
        candidates.append(path)
    return candidates


def _by_mtime(paths: list[Path]) -> list[Path]:
    def key(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    return sorted(paths, key=key, reverse=True)


def _write_state(state_path: Path, state: dict) -> None:
    temporary = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    try:
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary, 0o644)
        os.replace(temporary, state_path)
    finally:
        temporary.unlink(missing_ok=True)


def _set_target(state_path: Path, state: dict, target: Path) -> None:
    state["path"] = str(target)
    try:
        _write_state(state_path, state)
    except OSError:
        # A read-only state directory must not prevent the application from
        # starting; the resolved target is still used for this launch.
        pass


def resolve_target(state_path: Path, state: dict) -> Path | None:
    app_dir = Path(str(state.get("app_dir") or Path(state["path"]).parent))
    target = Path(str(state["path"]))
    candidates = _scan_candidates(app_dir)
    try:
        target_valid = target.is_file() and os.access(target, os.X_OK)
        target_mtime = target.stat().st_mtime if target_valid else 0.0
    except OSError:
        target_valid = False
        target_mtime = 0.0

    if target_valid:
        newer = [
            candidate
            for candidate in candidates
            if candidate != target
            and _mtime(candidate) > target_mtime + 1.0
        ]
        if not newer:
            return target
        for candidate in _by_mtime(newer):
            if _candidate_matches(state, candidate):
                _set_target(state_path, state, candidate)
                return candidate
        return target

    for candidate in _by_mtime(candidates):
        if _candidate_matches(state, candidate):
            if not os.access(candidate, os.X_OK):
                try:
                    os.chmod(candidate, 0o755)
                except OSError:
                    continue
            _set_target(state_path, state, candidate)
            return candidate
    return None


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def main() -> int:
    if len(sys.argv) < 2:
        print("用法：launcher_runtime.py <state.json> [应用参数…]", file=sys.stderr)
        return 2
    state_path = Path(sys.argv[1])
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"无法读取 AppImage 启动信息：{exc}", file=sys.stderr)
        return 127

    target = resolve_target(state_path, state)
    if target is None:
        name = state.get("name") or "应用"
        print(
            f"无法找到「{name}」的 AppImage 文件。"
            f"请确认它仍在 {state.get('app_dir') or '~/Appimage'} 中。",
            file=sys.stderr,
        )
        return 127

    arguments = [str(target), *sys.argv[2:]]
    try:
        os.execv(str(target), arguments)
    except OSError as exc:
        print(f"无法启动 {target}：{exc}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
