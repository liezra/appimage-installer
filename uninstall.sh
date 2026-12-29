#!/usr/bin/env bash
# 卸载 AppImage 安装器本身；已经安装的 AppImage 及其启动器会保留。
set -euo pipefail

: "${HOME:?HOME 未设置，无法卸载}"

APP_ID="io.github.appimageinstaller.Installer"
DESKTOP_ID="${APP_ID}.desktop"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
BIN_DIR="${XDG_BIN_HOME:-${HOME}/.local/bin}"
SELF_DIR="${DATA_HOME}/appimage-installer"
DESKTOP_FILE="${DATA_HOME}/applications/${DESKTOP_ID}"
MIME_FILE="${DATA_HOME}/mime/packages/appimage-installer.xml"

say() { printf '%s\n' "$*"; }
warn() { printf '提示：%s\n' "$*" >&2; }

say "正在卸载 AppImage 安装器..."

for mimeapps in "${CONFIG_HOME}"/mimeapps.list "${CONFIG_HOME}"/gnome-mimeapps.list; do
    [ -f "$mimeapps" ] || continue
    python3 - "$mimeapps" "$DESKTOP_ID" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
desktop_id = sys.argv[2]
lines = path.read_text(encoding="utf-8").splitlines()
output = []
changed = False

for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]") or not stripped or stripped.startswith("#") or "=" not in line:
        output.append(line)
        continue
    key, value = line.split("=", 1)
    entries = [item.strip() for item in value.split(";") if item.strip()]
    if desktop_id not in entries:
        output.append(line)
        continue
    entries = [item for item in entries if item != desktop_id]
    changed = True
    if entries:
        output.append(f"{key}={';'.join(entries)};")

if changed:
    content = "\n".join(output).rstrip("\n")
    path.write_text(content + "\n" if content else "", encoding="utf-8")
PY
done

if [ -f "${BIN_DIR}/appimage-installer" ] \
    && grep -qF "from appimage_installer.gui import main" "${BIN_DIR}/appimage-installer" 2>/dev/null; then
    rm -f -- "${BIN_DIR}/appimage-installer"
fi

rm -f -- "$DESKTOP_FILE"

if [ -f "$MIME_FILE" ]; then
    rm -f -- "$MIME_FILE"
    if command -v update-mime-database >/dev/null 2>&1; then
        update-mime-database "${DATA_HOME}/mime" >/dev/null 2>&1 || true
    fi
fi

case "$SELF_DIR" in
    "${DATA_HOME}/appimage-installer")
        rm -rf -- "${SELF_DIR:?}"
        ;;
    *)
        warn "内部路径校验失败，未删除 ${SELF_DIR}。"
        ;;
esac

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${DATA_HOME}/applications" >/dev/null 2>&1 || true
fi

say "✓ 已卸载 AppImage 安装器。"
say "  ~/Appimage 中已安装的应用和它们的启动器均已保留。"
