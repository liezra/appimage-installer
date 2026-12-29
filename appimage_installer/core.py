"""Core installation logic for AppImage Installer.

The module deliberately does not import GTK so that the installation logic can
be tested headlessly and reused from other front ends.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable

from .launcher_runtime import versionless_stem

APP_ID = "io.github.appimageinstaller.Installer"
APP_NAME = "AppImage 安装器"
VERSION = "1.1.0"

APPIMAGE_DIR_NAME = "Appimage"
ICON_EXTENSIONS = {".png", ".svg", ".xpm"}
_ICON_RE = re.compile(r"(?i)^(.*)\.(png|svg|xpm)$")
_SIZE_DIR_RE = re.compile(r"/(\d+)x(\d+)/")

ProgressCallback = Callable[[str, float], None]


class InstallerError(Exception):
    """An error that can be shown directly to the user."""


class InvalidAppImageError(InstallerError):
    """The selected file is not a usable AppImage."""


class DestinationExistsError(InstallerError):
    """A different file already occupies the destination."""

    def __init__(self, path: Path):
        super().__init__(f"目标位置已有同名文件：{path}")
        self.path = path


@dataclass
class EmbeddedMetadata:
    name: str | None = None
    comment: str | None = None
    icon: str | None = None
    categories: str | None = None
    startup_wm_class: str | None = None
    terminal: bool = False
    desktop_file: str | None = None


@dataclass
class AppImageInfo:
    path: Path
    name: str
    comment: str
    categories: str
    startup_wm_class: str | None
    terminal: bool
    icon_path: Path | None
    metadata_loaded: bool
    metadata_error: str | None
    size: int
    source_icon: str | None = None
    temp_dir: Path | None = field(default=None, repr=False)
    desktop_stem: str | None = None
    identity: str = ""
    identity_source: str = ""

    def cleanup(self) -> None:
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None


@dataclass
class InstallOptions:
    move_source: bool = True
    create_desktop: bool = True
    add_to_menu: bool = True
    replace: bool = False
    keep_both: bool = False


@dataclass
class InstallResult:
    path: Path
    copied: bool
    moved: bool
    desktop_file: Path | None
    menu_file: Path | None
    icon_file: Path | None
    launcher_id: str
    launcher_script: Path | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _ArchiveEntry:
    path: str
    size: int
    mode: str
    folder: bool

    @property
    def is_dir(self) -> bool:
        return self.folder

    @property
    def is_symlink(self) -> bool:
        return self.mode.startswith("l")


# ---------------------------------------------------------------------------
# Paths


def home_dir() -> Path:
    return Path.home()


def appimage_dir() -> Path:
    return home_dir() / APPIMAGE_DIR_NAME


def data_home() -> Path:
    configured = os.environ.get("XDG_DATA_HOME", "").strip()
    if configured:
        return Path(configured).expanduser()
    return home_dir() / ".local" / "share"


def config_home() -> Path:
    configured = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if configured:
        return Path(configured).expanduser()
    return home_dir() / ".config"


def applications_dir() -> Path:
    return data_home() / "applications"


def icons_dir() -> Path:
    return data_home() / "appimage-installed" / "icons"


def launchers_dir() -> Path:
    return data_home() / "appimage-installed" / "launchers"


def _desktop_dir_from_config() -> Path | None:
    config = config_home() / "user-dirs.dirs"
    try:
        lines = config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() != "XDG_DESKTOP_DIR":
            continue
        value = value.strip().strip('"').replace("$HOME", str(home_dir()))
        candidate = Path(value)
        if candidate.is_absolute():
            return candidate
    return None


def desktop_dir() -> Path:
    """Return the user's desktop directory using the XDG user-dirs config."""
    configured = os.environ.get("XDG_DESKTOP_DIR", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_absolute():
            return candidate

    from_config = _desktop_dir_from_config()
    if from_config is not None:
        return from_config

    for candidate in (home_dir() / "桌面", home_dir() / "Desktop"):
        if candidate.exists():
            return candidate
    return home_dir() / "Desktop"


def display_path(path: Path) -> str:
    """Abbreviate a path with ``~`` when it lies below the home directory."""
    try:
        relative = path.relative_to(home_dir())
    except ValueError:
        return str(path)
    if str(relative) == ".":
        return "~"
    return f"~/{relative}"


def human_size(size: int) -> str:
    value = float(size)
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def is_in_library(path: Path) -> bool:
    try:
        return path.resolve().parent == appimage_dir().resolve()
    except OSError:
        return False


def slugify(value: str, max_length: int = 44) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_value).strip("-").lower()
    if not slug:
        slug = "app"
    return slug[:max_length].rstrip("-") or "app"


def launcher_identity(info: AppImageInfo) -> tuple[str, str]:
    """Return ``(identity, source)`` that stays stable across versions.

    Preference order is the embedded .desktop filename, the window class, the
    application name, and finally a versionless form of the AppImage filename.
    """
    candidates = (
        (info.identity, info.identity_source),
        (info.desktop_stem, "desktop"),
        (info.startup_wm_class, "wmclass"),
        (info.name, "name"),
    )
    for value, source in candidates:
        if value and str(value).strip():
            return str(value).strip(), source or "name"
    return versionless_stem(info.path.stem) or info.path.stem, "filename"


def launcher_id_for(info: AppImageInfo) -> str:
    """Return a stable launcher ID and icon name derived from app identity."""
    identity, _source = launcher_identity(info)
    stable = versionless_stem(identity) or identity
    digest = hashlib.sha1(stable.casefold().encode("utf-8")).hexdigest()[:6]
    return f"appimage-{slugify(stable)}-{digest}"


def legacy_launcher_id_for(destination: Path) -> str:
    """Return the old filename-based ID, used only for migration/removal."""
    digest = hashlib.sha1(destination.stem.encode("utf-8")).hexdigest()[:6]
    return f"appimage-{slugify(destination.stem)}-{digest}"


# ---------------------------------------------------------------------------
# Validation and inspection


def validate_appimage(path: Path | str) -> Path:
    candidate = Path(path).expanduser()
    try:
        candidate = candidate.resolve(strict=True)
    except OSError as exc:
        raise InvalidAppImageError(f"找不到文件：{path}") from exc

    if not candidate.is_file():
        raise InvalidAppImageError(f"这不是一个文件：{candidate}")
    if candidate.suffix.lower() != ".appimage":
        raise InvalidAppImageError("请选择扩展名为 .AppImage 或 .appimage 的文件。")
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate.name):
        raise InvalidAppImageError("文件名不能包含控制字符，请重命名后再试。")
    if not os.access(candidate, os.R_OK):
        raise InvalidAppImageError("没有读取该文件的权限。")

    try:
        with candidate.open("rb") as handle:
            magic = handle.read(4)
    except OSError as exc:
        raise InvalidAppImageError(f"无法读取文件：{exc}") from exc
    if magic != b"\x7fELF":
        raise InvalidAppImageError("这不是有效的 AppImage：文件缺少 ELF 可执行头。")
    return candidate


def fallback_app_name(path: Path) -> str:
    return path.stem.strip() or "未命名应用"


def inspect_appimage(path: Path | str) -> AppImageInfo:
    """Read metadata from an AppImage without executing it.

    Metadata is best-effort: when no supported archive reader is available the
    image can still be installed using its filename and a generic icon.
    """
    source = validate_appimage(path)
    size = source.stat().st_size
    temp_dir = Path(tempfile.mkdtemp(prefix="appimage-installer-"))
    metadata = EmbeddedMetadata()
    icon_path: Path | None = None
    metadata_loaded = False
    metadata_error: str | None = None

    try:
        metadata, icon_path = _read_embedded_metadata(source, temp_dir)
        metadata_loaded = True
    except InstallerError as exc:
        metadata_error = str(exc)
    except Exception as exc:  # keep the installer usable with odd images
        metadata_error = f"读取内嵌信息失败：{exc}"

    name = _clean_metadata_text(metadata.name or "", 120) or fallback_app_name(source)
    comment = _clean_metadata_text(metadata.comment or "", 300)
    categories = _clean_categories(metadata.categories)
    startup_wm_class = _clean_wm_class(metadata.startup_wm_class)
    desktop_stem = (
        PurePosixPath(metadata.desktop_file).stem
        if metadata.desktop_file
        else None
    )

    if desktop_stem:
        identity, identity_source = desktop_stem, "desktop"
    elif startup_wm_class:
        identity, identity_source = startup_wm_class, "wmclass"
    elif metadata_loaded and metadata.name and name != fallback_app_name(source):
        identity, identity_source = name, "name"
    else:
        identity, identity_source = versionless_stem(source.stem), "filename"

    return AppImageInfo(
        path=source,
        name=name,
        comment=comment,
        categories=categories,
        startup_wm_class=startup_wm_class,
        terminal=metadata.terminal,
        icon_path=icon_path,
        metadata_loaded=metadata_loaded,
        metadata_error=metadata_error,
        size=size,
        source_icon=metadata.icon,
        temp_dir=temp_dir,
        desktop_stem=desktop_stem,
        identity=identity,
        identity_source=identity_source,
    )


def _find_7z() -> str | None:
    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


class _SevenZipArchive:
    def __init__(self, executable: str, archive: Path):
        self.executable = executable
        self.archive = archive
        self._entries: dict[str, _ArchiveEntry] | None = None

    def _run(
        self,
        arguments: list[str],
        *,
        archive_items: Iterable[str] = (),
        timeout: int = 120,
    ) -> bytes:
        env = os.environ.copy()
        env["LC_ALL"] = "C.UTF-8"
        try:
            completed = subprocess.run(
                [
                    self.executable,
                    *arguments,
                    "--",
                    str(self.archive),
                    *archive_items,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                env=env,
                check=False,
            )
        except FileNotFoundError as exc:
            raise InstallerError("未找到 7z，无法读取 AppImage 内嵌信息。") from exc
        except subprocess.TimeoutExpired as exc:
            raise InstallerError("读取 AppImage 内嵌信息超时。") from exc
        if completed.returncode != 0:
            error = completed.stderr.decode("utf-8", "replace").strip()
            raise InstallerError(error or "7z 无法读取这个 AppImage。")
        return completed.stdout

    def entries(self) -> dict[str, _ArchiveEntry]:
        if self._entries is None:
            output = self._run(
                ["l", "-slt", "-ba", "-sccUTF-8"],
                timeout=180,
            ).decode("utf-8", "replace")
            self._entries = _parse_7z_listing(output)
        return self._entries

    def read(self, entry_path: str, timeout: int = 90) -> bytes:
        return self._run(
            ["e", "-so", "-sccUTF-8"],
            archive_items=(entry_path,),
            timeout=timeout,
        )


def _parse_7z_listing(output: str) -> dict[str, _ArchiveEntry]:
    entries: dict[str, _ArchiveEntry] = {}
    current: dict[str, str] = {}

    def flush() -> None:
        nonlocal current
        path = current.get("Path")
        if path:
            try:
                size = int(current.get("Size", "0") or 0)
            except ValueError:
                size = 0
            entries[path] = _ArchiveEntry(
                path=path,
                size=size,
                mode=current.get("Mode", ""),
                folder=current.get("Folder") == "+",
            )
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


def _resolve_symlink(
    archive: _SevenZipArchive,
    entries: dict[str, _ArchiveEntry],
    entry_path: str,
    max_depth: int = 5,
) -> _ArchiveEntry | None:
    """Resolve 7z symlink entries by reading their target path."""
    current_path = entry_path
    for _ in range(max_depth):
        entry = entries.get(current_path)
        if entry is None or entry.is_dir:
            return None
        if not entry.is_symlink:
            return entry
        try:
            raw_target = archive.read(current_path, timeout=30)
        except InstallerError:
            return None
        if len(raw_target) > 4096:
            return None
        target = raw_target.decode("utf-8", "replace").strip()
        if not target or target == "/":
            return None
        if target.startswith("/"):
            next_path = target.lstrip("/")
        else:
            next_path = posixpath.normpath(
                posixpath.join(posixpath.dirname(current_path), target)
            )
        if next_path in ("", ".", "..") or next_path.startswith("../"):
            return None
        current_path = next_path
    return None


def _read_embedded_metadata(
    archive_path: Path, temp_dir: Path
) -> tuple[EmbeddedMetadata, Path | None]:
    executable = _find_7z()
    if executable is None:
        raise InstallerError(
            "未找到 7z，无法读取应用名称和图标；仍可按文件名安装。"
        )

    archive = _SevenZipArchive(executable, archive_path)
    entries = archive.entries()
    if not entries:
        raise InstallerError("无法解析 AppImage 内的文件系统。")

    desktop_candidates = [
        entry
        for entry in entries.values()
        if not entry.is_dir
        and "/" not in entry.path
        and entry.path.lower().endswith(".desktop")
    ]
    if not desktop_candidates:
        raise InstallerError("AppImage 内没有找到 .desktop 文件。")
    desktop_entry = sorted(
        desktop_candidates, key=lambda item: (len(item.path), item.path)
    )[0]
    resolved_desktop = _resolve_symlink(archive, entries, desktop_entry.path)
    if resolved_desktop is None:
        raise InstallerError("无法读取 AppImage 内的 .desktop 文件。")

    desktop_bytes = archive.read(resolved_desktop.path)
    if len(desktop_bytes) > 2 * 1024 * 1024:
        raise InstallerError("AppImage 内的 .desktop 文件异常过大。")
    values = _parse_desktop_entry(desktop_bytes.decode("utf-8", "replace"))
    if not values:
        raise InstallerError("AppImage 内的 .desktop 文件无效。")

    metadata = EmbeddedMetadata(
        name=_localized_value(values, "Name"),
        comment=_localized_value(values, "Comment"),
        icon=_desktop_unescape(values.get("Icon", "")).strip() or None,
        categories=values.get("Categories"),
        startup_wm_class=_desktop_unescape(values.get("StartupWMClass", "")).strip()
        or None,
        terminal=values.get("Terminal", "").strip().lower() == "true",
        desktop_file=resolved_desktop.path,
    )

    icon_path = _extract_icon(archive, entries, metadata, temp_dir)
    return metadata, icon_path


def _parse_desktop_entry(content: str) -> dict[str, str]:
    values: dict[str, str] = {}
    in_desktop_section = False
    for raw_line in content.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_desktop_section = line == "[Desktop Entry]"
            continue
        if not in_desktop_section or "=" not in raw_line:
            continue
        key, value = raw_line.split("=", 1)
        key = key.strip()
        if key and key not in values:
            values[key] = value.strip()
    return values


def _localized_value(values: dict[str, str], key: str) -> str | None:
    locale = (
        os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or ""
    )
    language = locale.split(".", 1)[0].split("@", 1)[0]
    candidates: list[str] = []
    if language and language not in ("C", "POSIX"):
        candidates.append(language)
        if "_" in language:
            candidates.append(language.split("_", 1)[0])
    else:
        # The interface is Chinese; prefer Chinese metadata on untranslated
        # C/POSIX and unset locales.
        candidates.extend(["zh_CN", "zh"])
    for candidate in candidates:
        localized = values.get(f"{key}[{candidate}]")
        if localized:
            return _desktop_unescape(localized)
    base = values.get(key)
    return _desktop_unescape(base) if base is not None else None


def _desktop_unescape(value: str) -> str:
    mapping = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}

    def replace(match: re.Match[str]) -> str:
        char = match.group(1)
        return mapping.get(char, char)

    return re.sub(r"\\(.)", replace, value)


def _clean_metadata_text(value: str, limit: int) -> str:
    value = value.replace("\t", " ").replace("\r", " ").replace("\n", " ")
    value = "".join(char for char in value if char.isprintable())
    return value.strip()[:limit].strip()


def _clean_categories(value: str | None) -> str:
    categories: list[str] = []
    for item in (value or "").split(";"):
        item = item.strip()
        if re.fullmatch(r"[A-Za-z0-9-]{1,60}", item):
            categories.append(item)
    return ";".join(categories) + ";" if categories else "Utility;"


def _clean_wm_class(value: str | None) -> str | None:
    value = (value or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_.+-]{1,120}", value):
        return value
    return None


def _icon_stem(value: str) -> str:
    base = posixpath.basename(value.strip())
    match = _ICON_RE.match(base)
    return match.group(1) if match else base


def _icon_score(path: str) -> int:
    score = 0
    if "/hicolor/" in path:
        score += 200
    if "/apps/" in path:
        score += 400
    if "/pixmaps/" in path:
        score += 50
    match = _SIZE_DIR_RE.search(path)
    if match:
        score += 2000 + min(int(match.group(1)), 4096)
    elif "/scalable/" in path:
        score += 3200
    else:
        score += 500
    return score


def _entry_extension(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    return suffix if suffix in ICON_EXTENSIONS else ""


def _pick_icon_entry(
    archive: _SevenZipArchive,
    entries: dict[str, _ArchiveEntry],
    icon_value: str,
) -> _ArchiveEntry | None:
    candidates: list[tuple[int, str]] = []
    seen: set[str] = set()
    icon_value = icon_value.strip()

    def add_regular(path: str) -> None:
        entry = entries.get(path)
        if entry is None or entry.is_dir or entry.is_symlink:
            return
        if not _entry_extension(entry.path):
            return
        if entry.path in seen:
            return
        seen.add(entry.path)
        candidates.append((_icon_score(entry.path), entry.path))

    if icon_value:
        direct_values: list[str] = []
        if icon_value.startswith("/"):
            direct_values.append(icon_value.lstrip("/"))
        else:
            direct_values.append(icon_value)
        for value in list(direct_values):
            if not _entry_extension(value):
                direct_values.extend(value + ext for ext in (".png", ".svg", ".xpm"))
        for value in direct_values:
            entry = _resolve_symlink(archive, entries, value)
            if entry is not None and not entry.is_dir:
                add_regular(entry.path)

        wanted_stem = _icon_stem(icon_value).lower()
        for entry in entries.values():
            if entry.is_dir or entry.is_symlink:
                continue
            extension = _entry_extension(entry.path)
            if not extension:
                continue
            base = posixpath.basename(entry.path)
            if base[: -len(extension)].lower() == wanted_stem:
                add_regular(entry.path)

    if not candidates:
        fallback = _resolve_symlink(archive, entries, ".DirIcon")
        if fallback is not None and _entry_extension(fallback.path):
            add_regular(fallback.path)

    if not candidates:
        for entry in entries.values():
            if "/" not in entry.path and not entry.is_symlink and not entry.is_dir:
                if _entry_extension(entry.path) == ".png":
                    add_regular(entry.path)

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return entries[candidates[0][1]]


def _extract_icon(
    archive: _SevenZipArchive,
    entries: dict[str, _ArchiveEntry],
    metadata: EmbeddedMetadata,
    temp_dir: Path,
) -> Path | None:
    entry = _pick_icon_entry(archive, entries, metadata.icon or "")
    if entry is None:
        return None
    extension = _entry_extension(entry.path)
    if not extension:
        return None
    try:
        data = archive.read(entry.path)
    except InstallerError:
        return None
    if not data or len(data) > 32 * 1024 * 1024:
        return None
    destination = temp_dir / f"icon{extension}"
    destination.write_bytes(data)
    return destination


# ---------------------------------------------------------------------------
# Destinations


def _same_file(first: Path, second: Path) -> bool:
    try:
        return first.exists() and second.exists() and os.path.samefile(first, second)
    except OSError:
        return False


def _unique_destination(destination: Path) -> Path:
    if not destination.exists() and not destination.is_symlink():
        return destination
    counter = 2
    while True:
        candidate = destination.with_name(
            f"{destination.stem} ({counter}){destination.suffix}"
        )
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        counter += 1


def proposed_destination(info: AppImageInfo, keep_both: bool = False) -> Path:
    destination = appimage_dir() / info.path.name
    if keep_both and not is_in_library(info.path):
        return _unique_destination(destination)
    return destination


def destination_conflict(info: AppImageInfo) -> Path | None:
    """Return an occupied destination that would block a normal install."""
    if is_in_library(info.path):
        return None
    destination = appimage_dir() / info.path.name
    if destination.is_symlink():
        return destination
    if destination.exists() and not _same_file(info.path, destination):
        return destination
    return None


# ---------------------------------------------------------------------------
# Launcher generation


def _escape_desktop_string(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def quote_exec_argument(value: str) -> str:
    """Quote an Exec argument according to the Desktop Entry specification."""
    escaped = value.replace("%", "%%")
    escaped = escaped.replace("\\", "\\\\\\")
    escaped = re.sub(r'(["`$])', r"\\\\\1", escaped)
    return f'"{escaped}"'


def _launcher_text(
    exec_path: Path,
    info: AppImageInfo,
    icon: str,
    *,
    launcher_id: str,
) -> str:
    identity, identity_source = launcher_identity(info)
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        f"Name={_escape_desktop_string(info.name)}",
    ]
    if info.comment:
        lines.append(f"Comment={_escape_desktop_string(info.comment)}")
    if info.startup_wm_class:
        lines.append(f"StartupWMClass={info.startup_wm_class}")
    lines.extend(
        [
            f"Exec={quote_exec_argument(str(exec_path))} %F",
            f"Icon={_escape_desktop_string(icon)}",
            f"Terminal={'true' if info.terminal else 'false'}",
            f"Categories={info.categories}",
            "StartupNotify=true",
            f"X-AppImage-Installer={APP_ID}",
            f"X-AppImage-Launcher-ID={launcher_id}",
            f"X-AppImage-Identity={_escape_desktop_string(identity)}",
            f"X-AppImage-Identity-Source={identity_source}",
            "",
        ]
    )
    return "\n".join(lines)


def _atomic_write(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _mark_desktop_trusted(path: Path) -> None:
    executable = shutil.which("gio")
    if executable is None:
        return
    try:
        subprocess.run(
            [
                executable,
                "set",
                "-t",
                "string",
                str(path),
                "metadata::trusted",
                "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _refresh_desktop_database() -> None:
    executable = shutil.which("update-desktop-database")
    if executable is None:
        return
    try:
        subprocess.run(
            [executable, str(applications_dir())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _install_target_icon(
    info: AppImageInfo, launcher_id: str
) -> tuple[str, Path | None]:
    """Install the icon into the per-user icon directory.

    Returns ``(Icon value, icon file path)``. An absolute Icon value makes the
    launcher independent of icon theme cache refreshes.
    """
    source = info.icon_path
    destination = None
    if source is not None and source.is_file():
        suffix = source.suffix.lower()
        if suffix in ICON_EXTENSIONS:
            destination = icons_dir() / f"{launcher_id}{suffix}"
            try:
                icons_dir().mkdir(parents=True, exist_ok=True)
                temporary = destination.with_name(
                    f".{destination.name}.{uuid.uuid4().hex}.tmp"
                )
                shutil.copyfile(source, temporary)
                os.replace(temporary, destination)
            except OSError:
                destination.unlink(missing_ok=True)
                destination = None

    if destination is not None:
        for old in icons_dir().glob(f"{launcher_id}.*"):
            if old != destination:
                old.unlink(missing_ok=True)
        return str(destination), destination

    fallback = Path(__file__).resolve().parent / "assets" / "generic-appimage.svg"
    if fallback.is_file():
        try:
            icons_dir().mkdir(parents=True, exist_ok=True)
            fallback_destination = icons_dir() / f"{launcher_id}.svg"
            shutil.copyfile(fallback, fallback_destination)
            return str(fallback_destination), fallback_destination
        except OSError:
            pass
    return "application-x-executable", None


def launcher_state_path(launcher_id: str) -> Path:
    return launchers_dir() / f"{launcher_id}.json"


def _launcher_runtime_path() -> Path:
    return data_home() / "appimage-installed" / "launcher_runtime.py"


def _install_launcher_runtime() -> Path:
    """Install the shared, stdlib-only update resolver used by all launchers."""
    source = Path(__file__).resolve().with_name("launcher_runtime.py")
    target = _launcher_runtime_path()
    content = source.read_text(encoding="utf-8")
    try:
        if target.read_text(encoding="utf-8") == content:
            return target
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, content, 0o644)
    return target


def _install_launcher_state(
    destination: Path,
    info: AppImageInfo,
    launcher_id: str,
) -> Path:
    identity, identity_source = launcher_identity(info)
    state_path = launcher_state_path(launcher_id)
    payload = {
        "version": 1,
        "launcher_id": launcher_id,
        "name": info.name,
        "desktop_stem": info.desktop_stem,
        "wm_class": info.startup_wm_class,
        "identity": identity,
        "identity_source": identity_source,
        "path": str(destination),
        "app_dir": str(appimage_dir()),
    }
    _atomic_write(
        state_path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        0o644,
    )
    return state_path


def _install_launcher_script(state_path: Path, launcher_id: str) -> Path:
    """Create a stable wrapper that resolves the current AppImage version."""
    script_path = launchers_dir() / f"{launcher_id}.sh"
    content = (
        "#!/bin/sh\n"
        "# Generated by AppImage Installer. Stable across AppImage updates.\n"
        f"exec /usr/bin/env python3 {shlex.quote(str(_launcher_runtime_path()))} "
        f"{shlex.quote(str(state_path))} \"$@\"\n"
    )
    _atomic_write(script_path, content, 0o755)
    return script_path


def _legacy_wrapper_target(wrapper: Path) -> Path | None:
    """Extract the AppImage path from a launcher written by older versions."""
    try:
        text = wrapper.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if not line.startswith("exec "):
            continue
        remainder = line[5:].strip()
        if remainder.endswith('"$@"'):
            remainder = remainder[:-4].rstrip()
        try:
            pieces = shlex.split(remainder)
        except ValueError:
            return None
        if pieces:
            return Path(pieces[0]).expanduser()
    return None


def _desktop_values(path: Path) -> dict[str, str]:
    try:
        return _parse_desktop_entry(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _remove_launcher_files(launcher_id: str) -> list[str]:
    problems: list[str] = []
    for directory in (desktop_dir(), applications_dir()):
        target = directory / f"{launcher_id}.desktop"
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"无法移除旧启动器 {target}：{exc}")
    if launchers_dir().is_dir():
        for path in (
            launchers_dir() / f"{launcher_id}.sh",
            launcher_state_path(launcher_id),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                problems.append(f"无法移除旧启动脚本 {path}：{exc}")
    if icons_dir().is_dir():
        for icon in icons_dir().glob(f"{launcher_id}.*"):
            try:
                icon.unlink(missing_ok=True)
            except OSError as exc:
                problems.append(f"无法移除旧图标 {icon}：{exc}")
    return problems


def _find_legacy_launchers() -> dict[str, dict[str, bool]]:
    """Return old filename-based launchers grouped by their launcher ID."""
    found: dict[str, dict[str, bool]] = {}
    locations = (
        (desktop_dir(), "desktop"),
        (applications_dir(), "menu"),
    )
    for directory, kind in locations:
        if not directory.is_dir():
            continue
        for path in directory.glob("appimage-*.desktop"):
            values = _desktop_values(path)
            if values.get("X-AppImage-Installer") != APP_ID:
                continue
            if values.get("X-AppImage-Identity"):
                continue
            launcher_id = values.get("X-AppImage-Launcher-ID") or path.stem
            entry = found.setdefault(
                launcher_id, {"desktop": False, "menu": False}
            )
            entry[kind] = True
    return found


def _cleanup_legacy_launchers(info: AppImageInfo, new_launcher_id: str) -> list[str]:
    """Remove version-specific launchers left by AppImage Installer <= 1.0."""
    warnings: list[str] = []
    removed_any = False
    for launcher_id in _find_legacy_launchers():
        if launcher_id == new_launcher_id:
            continue
        matched = False
        for directory in (desktop_dir(), applications_dir()):
            path = directory / f"{launcher_id}.desktop"
            values = _desktop_values(path)
            if not values:
                continue
            old_name = _desktop_unescape(values.get("Name", "")).strip()
            if old_name != info.name:
                continue
            old_class = _desktop_unescape(
                values.get("StartupWMClass", "")
            ).strip()
            if (
                old_class
                and info.startup_wm_class
                and old_class != info.startup_wm_class
            ):
                continue
            matched = True
            break
        if not matched:
            continue
        warnings.extend(_remove_launcher_files(launcher_id))
        removed_any = True
    if removed_any:
        _refresh_desktop_database()
    return warnings


def migrate_legacy_launchers() -> list[str]:
    """Rebuild launchers created by AppImage Installer 1.0.x.

    The versioned AppImage files themselves are never moved or deleted. Only
    their shortcuts/launchers are replaced with stable, update-safe ones.
    """
    messages: list[str] = []
    legacy_launchers = _find_legacy_launchers()
    for launcher_id, presence in legacy_launchers.items():
        still_present = any(
            (directory / f"{launcher_id}.desktop").is_file()
            for directory in (desktop_dir(), applications_dir())
        )
        if not still_present:
            continue
        wrapper = launchers_dir() / f"{launcher_id}.sh"
        target = _legacy_wrapper_target(wrapper)
        if target is None:
            messages.append(f"跳过 {launcher_id}：无法读取旧启动脚本。")
            continue
        if not target.is_file():
            messages.append(f"跳过 {launcher_id}：找不到 {target}。")
            continue

        info: AppImageInfo | None = None
        try:
            info = inspect_appimage(target)
            options = InstallOptions(
                move_source=False,
                create_desktop=bool(presence.get("desktop")),
                add_to_menu=bool(presence.get("menu")),
            )
            result = _integrate(target, info, options)
            messages.append(
                f"已更新启动器：{info.name} → {launcher_id_for(info)}"
            )
            messages.extend(result[5])
        except Exception as exc:
            messages.append(f"迁移 {launcher_id} 失败：{exc}")
        finally:
            if info is not None:
                info.cleanup()
    return messages


def _integrate(
    destination: Path,
    info: AppImageInfo,
    options: InstallOptions,
) -> tuple[Path | None, Path | None, Path | None, str, list[str]]:
    warnings: list[str] = []
    launcher_id = launcher_id_for(info)
    desktop_file: Path | None = None
    menu_file: Path | None = None
    icon_file: Path | None = None
    launcher_script: Path | None = None

    if not options.create_desktop and not options.add_to_menu:
        return (
            desktop_file,
            menu_file,
            icon_file,
            launcher_id,
            launcher_script,
            warnings,
        )

    icon_value, icon_file = _install_target_icon(info, launcher_id)
    icon_error = icon_file is None
    exec_target = destination
    try:
        _install_launcher_runtime()
        state_path = _install_launcher_state(destination, info, launcher_id)
        launcher_script = _install_launcher_script(state_path, launcher_id)
        exec_target = launcher_script
    except OSError as exc:
        warnings.append(f"无法创建启动脚本，将直接启动 AppImage：{exc}")
    content = _launcher_text(
        exec_target,
        info,
        icon_value,
        launcher_id=launcher_id,
    )

    if options.create_desktop:
        target = desktop_dir() / f"{launcher_id}.desktop"
        try:
            _atomic_write(target, content, 0o755)
            _mark_desktop_trusted(target)
            desktop_file = target
        except OSError as exc:
            warnings.append(f"无法创建桌面图标：{exc}")

    if options.add_to_menu:
        target = applications_dir() / f"{launcher_id}.desktop"
        try:
            _atomic_write(target, content, 0o644)
            menu_file = target
        except OSError as exc:
            warnings.append(f"无法添加到应用菜单：{exc}")
        _refresh_desktop_database()

    if icon_error and (desktop_file or menu_file):
        warnings.append("未能提取应用图标，启动器将使用通用图标。")
    if desktop_file or menu_file:
        warnings.extend(_cleanup_legacy_launchers(info, launcher_id))

    return (
        desktop_file,
        menu_file,
        icon_file,
        launcher_id,
        launcher_script,
        warnings,
    )


# ---------------------------------------------------------------------------
# Installation


def _notify(progress: ProgressCallback | None, stage: str, fraction: float) -> None:
    if progress is None:
        return
    try:
        progress(stage, max(0.0, min(1.0, fraction)))
    except Exception:
        # A broken progress display must never abort an installation.
        pass


def _copy_with_progress(
    source: Path,
    destination: Path,
    progress: ProgressCallback | None,
) -> None:
    total = source.stat().st_size
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.name}.{uuid.uuid4().hex}.part"
    )
    copied = 0
    last_update = 0.0
    try:
        with source.open("rb") as input_file, temporary.open("wb") as output_file:
            while True:
                chunk = input_file.read(4 * 1024 * 1024)
                if not chunk:
                    break
                output_file.write(chunk)
                copied += len(chunk)
                now = time.monotonic()
                if progress is not None and (now - last_update > 0.08 or copied >= total):
                    ratio = copied / total if total else 1.0
                    _notify(progress, "copying", 0.10 + 0.72 * ratio)
                    last_update = now
            output_file.flush()
        os.chmod(temporary, 0o755)
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    _notify(progress, "copying", 0.82)


def install_appimage(
    info: AppImageInfo,
    options: InstallOptions | None = None,
    progress: ProgressCallback | None = None,
) -> InstallResult:
    options = options or InstallOptions()
    source = validate_appimage(info.path)
    target_dir = appimage_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    if not target_dir.is_dir():
        raise InstallerError(f"安装目录不是文件夹：{target_dir}")

    _notify(progress, "preparing", 0.03)
    source_in_library = is_in_library(source)
    warnings: list[str] = []
    need_copy = False
    copied = False

    if source_in_library:
        destination = source
        already_at_destination = True
    else:
        destination = target_dir / source.name
        already_at_destination = destination.exists() and _same_file(source, destination)
        if destination.is_symlink():
            already_at_destination = False
        if already_at_destination:
            pass
        elif destination.exists() or destination.is_symlink():
            if destination.is_dir():
                raise InstallerError(f"目标位置是一个文件夹：{destination}")
            if options.keep_both:
                destination = _unique_destination(destination)
                already_at_destination = False
            elif not options.replace:
                raise DestinationExistsError(destination)
        if not already_at_destination:
            need_copy = True

    if need_copy:
        try:
            _copy_with_progress(source, destination, progress)
            copied = True
        except OSError as exc:
            raise InstallerError(f"复制 AppImage 失败：{exc}") from exc
    else:
        _notify(progress, "preparing", 0.82)

    _notify(progress, "permissions", 0.86)
    try:
        os.chmod(destination, 0o755)
    except OSError as exc:
        if copied:
            destination.unlink(missing_ok=True)
        raise InstallerError(f"无法设置执行权限：{exc}") from exc

    _notify(progress, "integrating", 0.92)
    (
        desktop_file,
        menu_file,
        icon_file,
        launcher_id,
        launcher_script,
        integration_warnings,
    ) = _integrate(destination, info, options)
    warnings.extend(integration_warnings)

    _notify(progress, "finishing", 0.97)
    moved = False
    if options.move_source and not source_in_library:
        try:
            source.unlink()
            moved = True
        except OSError as exc:
            warnings.append(f"文件已安装，但无法移除源文件：{exc}")

    _notify(progress, "finishing", 1.0)
    return InstallResult(
        path=destination,
        copied=copied,
        moved=moved,
        desktop_file=desktop_file,
        menu_file=menu_file,
        icon_file=icon_file,
        launcher_id=launcher_id,
        launcher_script=launcher_script,
        warnings=warnings,
    )


def remove_appimage(path: Path | str) -> None:
    """Uninstall a previously installed AppImage together with its launchers."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = appimage_dir() / candidate
    candidate = candidate.resolve(strict=False)
    launcher_ids: set[str] = set()
    if launchers_dir().is_dir():
        for state_path in launchers_dir().glob("*.json"):
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                target = Path(str(state.get("path", ""))).resolve(strict=False)
            except (OSError, ValueError):
                continue
            if target == candidate:
                launcher_ids.add(str(state.get("launcher_id") or state_path.stem))
        for wrapper in launchers_dir().glob("*.sh"):
            target = _legacy_wrapper_target(wrapper)
            if target is None:
                continue
            try:
                if target.resolve(strict=False) == candidate:
                    launcher_ids.add(wrapper.stem)
            except OSError:
                continue
    if not launcher_ids:
        launcher_ids.add(legacy_launcher_id_for(candidate))
    for launcher_id in launcher_ids:
        _remove_launcher_files(launcher_id)
    if is_in_library(candidate):
        candidate.unlink(missing_ok=True)
    _refresh_desktop_database()
