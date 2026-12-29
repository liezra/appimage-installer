#!/usr/bin/env bash
# 安装 AppImage 安装器到当前用户目录，并注册 .AppImage 文件关联。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

: "${HOME:?HOME 未设置，无法安装}"

APP_ID="io.github.appimageinstaller.Installer"
DESKTOP_ID="${APP_ID}.desktop"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
BIN_DIR="${XDG_BIN_HOME:-${HOME}/.local/bin}"
SELF_DIR="${DATA_HOME}/appimage-installer"
ICON_DIR="${SELF_DIR}/icons"
ICON_PATH="${ICON_DIR}/${APP_ID}.svg"
DESKTOP_FILE="${DATA_HOME}/applications/${DESKTOP_ID}"
MIME_FILE="${DATA_HOME}/mime/packages/appimage-installer.xml"

say() { printf '%s\n' "$*"; }
warn() { printf '提示：%s\n' "$*" >&2; }

if ! command -v python3 >/dev/null 2>&1; then
    printf '错误：未找到 python3。请先安装 Python 3。\n' >&2
    exit 1
fi

if ! python3 - <<'PY'
import sys

try:
    import gi
except Exception as exc:
    print(f"缺少 PyGObject：{exc}", file=sys.stderr)
    raise SystemExit(1)

for namespace, version in (("Gtk", "4.0"), ("Adw", "1"), ("GdkPixbuf", "2.0")):
    try:
        gi.require_version(namespace, version)
        __import__(f"gi.repository.{namespace}")
    except Exception as exc:
        print(f"缺少 {namespace} {version}：{exc}", file=sys.stderr)
        raise SystemExit(1)
PY
then
    cat >&2 <<'EOF'

错误：图形界面依赖不完整。
  Fedora：      sudo dnf install python3-gobject gtk4 libadwaita
  Ubuntu/Debian：sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
EOF
    exit 1
fi

if ! command -v 7z >/dev/null 2>&1 \
    && ! command -v 7zz >/dev/null 2>&1 \
    && ! command -v 7za >/dev/null 2>&1; then
    warn "未检测到 7z。仍可安装，但无法读取 AppImage 内嵌名称和图标。"
    warn "建议安装 p7zip（Fedora：sudo dnf install p7zip；Debian/Ubuntu：sudo apt install p7zip-full）。"
fi

say "正在安装 AppImage 安装器..."
install -d -m 0755 "$BIN_DIR" "$SELF_DIR" "$ICON_DIR" \
    "${DATA_HOME}/applications" "${CONFIG_HOME}"
install -d -m 0755 "${HOME}/Appimage"

STAGE="$(mktemp -d)"
trap 'rm -rf -- "${STAGE:?}"' EXIT
cp -R "${SCRIPT_DIR}/appimage_installer" "${STAGE}/appimage_installer"
find "${STAGE}/appimage_installer" -type d -name __pycache__ -prune -exec rm -rf -- {} +

rm -rf -- "${SELF_DIR:?}/appimage_installer"
cp -R "${STAGE}/appimage_installer" "${SELF_DIR}/appimage_installer"
install -m 0644 "${SCRIPT_DIR}/appimage_installer/assets/appimage-installer.svg" "$ICON_PATH"

python3 - "$BIN_DIR/appimage-installer" "$SELF_DIR" <<'PY'
import sys
from pathlib import Path

bin_path = Path(sys.argv[1])
lib_path = sys.argv[2]
content = (
    "#!/usr/bin/python3\n"
    "import sys\n"
    f"sys.path.insert(0, {lib_path!r})\n"
    "from appimage_installer.gui import main\n"
    "raise SystemExit(main())\n"
)
bin_path.write_text(content, encoding="utf-8")
bin_path.chmod(0o755)
PY

python3 - \
    "${SCRIPT_DIR}/data/appimage-installer.desktop.in" \
    "$DESKTOP_FILE" \
    "${BIN_DIR}/appimage-installer" \
    "$ICON_PATH" \
    "$SCRIPT_DIR" <<'PY'
import sys
from pathlib import Path

template_path, desktop_path, executable, icon, source_dir = sys.argv[1:6]
sys.path.insert(0, source_dir)

from appimage_installer.core import _escape_desktop_string, quote_exec_argument

content = Path(template_path).read_text(encoding="utf-8")
content = content.replace("@EXEC@", quote_exec_argument(executable))
content = content.replace("@ICON@", _escape_desktop_string(icon))
target = Path(desktop_path)
temporary = target.with_name(f".{target.name}.tmp")
temporary.write_text(content, encoding="utf-8")
temporary.chmod(0o644)
temporary.replace(target)
PY

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${DATA_HOME}/applications" >/dev/null 2>&1 || true
fi

MIME_READY=0
if command -v xdg-mime >/dev/null 2>&1; then
    PROBE="$(mktemp --suffix=.AppImage)"
    printf 'AppImage probe\n' > "$PROBE"
    DETECTED="$(xdg-mime query filetype "$PROBE" 2>/dev/null || true)"
    rm -f -- "$PROBE"
    if [ "$DETECTED" = "application/vnd.appimage" ]; then
        MIME_READY=1
    fi
fi

if [ "$MIME_READY" -ne 1 ]; then
    install -D -m 0644 "${SCRIPT_DIR}/data/appimage-installer-mime.xml" "$MIME_FILE"
    if command -v update-mime-database >/dev/null 2>&1; then
        update-mime-database "${DATA_HOME}/mime" >/dev/null 2>&1 || true
        MIME_READY=1
    fi
fi

if command -v xdg-mime >/dev/null 2>&1; then
    xdg-mime default "$DESKTOP_ID" application/vnd.appimage >/dev/null 2>&1 || true
fi

REGISTERED=""
if command -v xdg-mime >/dev/null 2>&1; then
    REGISTERED="$(xdg-mime query default application/vnd.appimage 2>/dev/null || true)"
fi

if [ "$REGISTERED" != "$DESKTOP_ID" ] && command -v gio >/dev/null 2>&1; then
    gio mime application/vnd.appimage "$DESKTOP_ID" >/dev/null 2>&1 || true
    REGISTERED="$(xdg-mime query default application/vnd.appimage 2>/dev/null || true)"
fi

if [ "$REGISTERED" != "$DESKTOP_ID" ]; then
    python3 - "$CONFIG_HOME/mimeapps.list" "$DESKTOP_ID" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
desktop_id = sys.argv[2]
path.parent.mkdir(parents=True, exist_ok=True)
try:
    text = path.read_text(encoding="utf-8")
except OSError:
    text = ""

lines = text.splitlines()
output = []
index = 0
found_section = False
while index < len(lines):
    line = lines[index]
    if line.strip() == "[Default Applications]":
        found_section = True
        output.append(line)
        index += 1
        section = []
        while index < len(lines):
            candidate = lines[index]
            stripped = candidate.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                break
            if not stripped.startswith("application/vnd.appimage="):
                section.append(candidate)
            index += 1
        output.append("application/vnd.appimage=" + desktop_id)
        output.extend(section)
        continue
    output.append(line)
    index += 1

if not found_section:
    if output and output[-1] != "":
        output.append("")
    output.append("[Default Applications]")
    output.append("application/vnd.appimage=" + desktop_id)

path.write_text("\n".join(output).rstrip("\n") + "\n", encoding="utf-8")
PY
    if command -v xdg-mime >/dev/null 2>&1; then
        REGISTERED="$(xdg-mime query default application/vnd.appimage 2>/dev/null || true)"
    fi
fi

if ! python3 - "$SELF_DIR" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
from appimage_installer.core import migrate_legacy_launchers

for message in migrate_legacy_launchers():
    if message.startswith("已更新启动器"):
        print(message)
    elif "失败" in message or "跳过" in message:
        print("提示：" + message, file=sys.stderr)
PY
then
    warn "旧版启动器迁移失败；下次启动 AppImage 安装器时会再次尝试。"
fi

say ""
say "✓ 安装完成"
say "  启动方式：在应用菜单中搜索“AppImage 安装器”"
say "  或运行：  ${BIN_DIR}/appimage-installer"
say "  安装目录：${HOME}/Appimage"
if [ "$REGISTERED" = "$DESKTOP_ID" ]; then
    say "✓ 已将 .AppImage 文件关联到 AppImage 安装器"
else
    warn "无法确认 .AppImage 的默认打开方式，请注销后重新登录，或重新运行本脚本。"
    say "  当前处理程序：${REGISTERED:-未设置}"
fi
