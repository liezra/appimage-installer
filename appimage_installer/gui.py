"""GTK 4 / libadwaita front end for AppImage Installer."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

from .core import (  # noqa: E402
    APP_ID,
    APP_NAME,
    VERSION,
    AppImageInfo,
    DestinationExistsError,
    InstallerError,
    InstallOptions,
    InstallResult,
    appimage_dir,
    applications_dir,
    desktop_dir,
    destination_conflict,
    display_path,
    human_size,
    inspect_appimage,
    install_appimage,
    is_in_library,
    launcher_id_for,
    migrate_legacy_launchers,
    validate_appimage,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
APP_ICON = ASSETS_DIR / "appimage-installer.svg"
GENERIC_ICON = ASSETS_DIR / "generic-appimage.svg"

CSS = b"""
.hero-title {
  font-size: 30px;
  font-weight: 700;
  letter-spacing: -0.6px;
}
.hero-subtitle {
  font-size: 15px;
  color: alpha(@window_fg_color, 0.68);
}
button.drop-zone {
  background-color: alpha(@accent_bg_color, 0.08);
  border: 2px dashed alpha(@accent_bg_color, 0.55);
  border-radius: 20px;
  padding: 22px;
  min-height: 0;
  box-shadow: none;
}
button.drop-zone:hover {
  background-color: alpha(@accent_bg_color, 0.14);
  border-color: @accent_bg_color;
}
button.drop-zone:active {
  background-color: alpha(@accent_bg_color, 0.20);
}
.drop-title {
  font-size: 17px;
  font-weight: 700;
}
.drop-icon {
  color: @accent_color;
}
.feature-chip {
  background-color: alpha(@accent_bg_color, 0.10);
  color: @accent_color;
  border-radius: 999px;
  padding: 6px 12px;
  font-size: 12px;
  font-weight: 600;
}
.app-card {
  background-color: @card_bg_color;
  border-radius: 20px;
  padding: 20px;
  border: 1px solid alpha(@window_fg_color, 0.08);
}
.app-title {
  font-size: 23px;
  font-weight: 700;
}
.app-comment {
  font-size: 14px;
  color: alpha(@window_fg_color, 0.70);
}
.meta-label {
  font-size: 12px;
  color: alpha(@window_fg_color, 0.52);
}
.summary-card {
  background-color: alpha(@accent_bg_color, 0.075);
  border-radius: 16px;
  padding: 16px;
  border: 1px solid alpha(@accent_bg_color, 0.16);
}
.summary-title {
  font-size: 12px;
  font-weight: 600;
  color: alpha(@window_fg_color, 0.58);
}
.summary-value {
  font-size: 13px;
}
.warning-box {
  background-color: alpha(#E5A50A, 0.13);
  border-radius: 12px;
  padding: 10px 12px;
  color: alpha(@window_fg_color, 0.85);
  font-size: 13px;
}
.success-ring {
  background-color: alpha(#2EC27E, 0.16);
  border-radius: 999px;
  padding: 18px;
}
.success-ring image {
  color: #26A269;
}
.check-icon {
  color: #26A269;
}
.success-title {
  font-size: 28px;
  font-weight: 700;
}
.success-subtitle {
  font-size: 15px;
  color: alpha(@window_fg_color, 0.68);
}
.detail-label {
  font-size: 13px;
}
.warning-label {
  font-size: 13px;
  color: @warning_color;
}
.progress-title {
  font-size: 22px;
  font-weight: 700;
}
.progress-status {
  color: alpha(@window_fg_color, 0.65);
}
"""


def _asset(path: Path | None, fallback: Path | None = None) -> Path | None:
    if path is not None and Path(path).is_file():
        return Path(path)
    return fallback if fallback is not None and fallback.is_file() else None


def _load_pixbuf(path: Path | None, fallback: Path | None, size: int):
    for candidate in (_asset(path, fallback), fallback):
        if candidate is None:
            continue
        try:
            return GdkPixbuf.Pixbuf.new_from_file_at_scale(
                str(candidate), size, size, True
            )
        except GLib.Error:
            continue
    return None


def _set_image(
    image: Gtk.Image,
    path: Path | None,
    fallback: Path | None,
    size: int,
) -> None:
    pixbuf = _load_pixbuf(path, fallback, size)
    if pixbuf is not None:
        image.set_from_pixbuf(pixbuf)
        image.set_pixel_size(size)
        return
    image.set_from_icon_name("application-x-executable")
    image.set_pixel_size(size)


def _icon_image(
    path: Path | None,
    fallback: Path | None,
    size: int,
) -> Gtk.Image:
    image = Gtk.Image()
    image.set_halign(Gtk.Align.CENTER)
    image.set_valign(Gtk.Align.CENTER)
    _set_image(image, path, fallback, size)
    return image


def _label(
    text: str = "",
    *,
    css_class: str | None = None,
    xalign: float = 0.0,
    wrap: bool = False,
    selectable: bool = False,
    ellipsize: Pango.EllipsizeMode | None = None,
) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.set_xalign(xalign)
    label.set_hexpand(True)
    label.set_wrap(wrap)
    if wrap:
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_selectable(selectable)
    if ellipsize is not None:
        label.set_ellipsize(ellipsize)
    if css_class:
        label.add_css_class(css_class)
    return label


class InstallerWindow(Adw.ApplicationWindow):
    def __init__(self, application: Adw.Application):
        super().__init__(application=application)
        self.set_default_size(820, 760)
        self.set_size_request(430, 570)
        self.set_title(APP_NAME)

        self._info: AppImageInfo | None = None
        self._result: InstallResult | None = None
        self._generation = 0
        self._installing = False
        self._file_dialog: Gtk.FileDialog | None = None

        self._build_ui()
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        self._add_action("open", self.choose_file)
        self._add_action("about", self._show_about)

        self.toolbar = Adw.ToolbarView()
        self.header = Adw.HeaderBar()
        self.title_widget = Adw.WindowTitle(title=APP_NAME)
        self.header.set_title_widget(self.title_widget)

        self.back_button = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self.back_button.set_tooltip_text("返回")
        self.back_button.set_visible(False)
        self.back_button.connect("clicked", self._on_back)
        self.header.pack_start(self.back_button)

        self.menu_button = Gtk.MenuButton()
        self.menu_button.set_icon_name("open-menu-symbolic")
        self.menu_button.set_tooltip_text("主菜单")
        self.menu_button.set_menu_model(self._build_menu())
        self.header.pack_end(self.menu_button)
        self.toolbar.add_top_bar(self.header)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(180)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.stack.add_named(self._build_home_page(), "home")
        self.stack.add_named(self._build_loading_page(), "loading")
        self.stack.add_named(self._build_review_page(), "review")
        self.stack.add_named(self._build_progress_page(), "progress")
        self.stack.add_named(self._build_success_page(), "success")
        self.toolbar.set_content(self.stack)
        self.set_content(self.toolbar)

        self._drop_target = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        self._drop_target.connect("drop", self._on_drop)
        self.add_controller(self._drop_target)

    def _add_action(self, name: str, callback) -> None:
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda *_: callback())
        self.add_action(action)

    def _build_menu(self) -> Gio.Menu:
        menu = Gio.Menu()
        open_section = Gio.Menu()
        open_section.append("选择 AppImage…", "win.open")
        menu.append_section(None, open_section)
        about_section = Gio.Menu()
        about_section.append("关于 AppImage 安装器", "win.about")
        menu.append_section(None, about_section)
        return menu

    def _build_home_page(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content.set_valign(Gtk.Align.CENTER)
        content.set_halign(Gtk.Align.FILL)
        content.set_margin_top(24)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        brand = _icon_image(APP_ICON, None, 112)
        content.append(brand)

        title = _label(
            "安装 AppImage，一步到位",
            css_class="hero-title",
            xalign=0.5,
            wrap=True,
        )
        title.set_justify(Gtk.Justification.CENTER)
        title.set_margin_top(16)
        content.append(title)

        subtitle = _label(
            "选择或拖入一个 .AppImage 文件。自动移动到 ~/Appimage、"
            "添加执行权限，并在桌面创建启动图标。",
            css_class="hero-subtitle",
            xalign=0.5,
            wrap=True,
        )
        subtitle.set_justify(Gtk.Justification.CENTER)
        subtitle.set_margin_top(8)
        subtitle.set_max_width_chars(58)
        content.append(subtitle)

        self.drop_button = Gtk.Button()
        self.drop_button.add_css_class("drop-zone")
        self.drop_button.set_halign(Gtk.Align.FILL)
        self.drop_button.set_hexpand(True)
        self.drop_button.set_margin_top(28)
        self.drop_button.set_tooltip_text("选择或拖入 AppImage 文件")
        self.drop_button.connect("clicked", lambda *_: self.choose_file())

        drop_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        drop_content.set_halign(Gtk.Align.CENTER)
        drop_content.set_valign(Gtk.Align.CENTER)
        drop_icon = Gtk.Image.new_from_icon_name("folder-download-symbolic")
        drop_icon.set_pixel_size(44)
        drop_icon.add_css_class("drop-icon")
        drop_content.append(drop_icon)
        drop_title = _label("拖放 AppImage 到这里", css_class="drop-title", xalign=0.5)
        drop_content.append(drop_title)
        drop_hint = _label(
            "或点击选择文件",
            css_class="dim-label",
            xalign=0.5,
        )
        drop_content.append(drop_hint)
        self.drop_button.set_child(drop_content)
        content.append(self.drop_button)

        chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        chips.set_halign(Gtk.Align.CENTER)
        chips.set_margin_top(18)
        for text in ("移动到 ~/Appimage", "chmod +x", "创建桌面图标"):
            chip = Gtk.Label(label=text)
            chip.add_css_class("feature-chip")
            chips.append(chip)
        content.append(chips)

        footer = _label(
            "支持 .AppImage 与 .appimage，安装前只读取文件，不会运行它。",
            css_class="meta-label",
            xalign=0.5,
            wrap=True,
        )
        footer.set_justify(Gtk.Justification.CENTER)
        footer.set_margin_top(22)
        content.append(footer)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(620)
        clamp.set_tightening_threshold(500)
        clamp.set_vexpand(True)
        clamp.set_child(content)
        return self._scrolled(clamp)

    def _build_loading_page(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_valign(Gtk.Align.CENTER)
        content.set_halign(Gtk.Align.CENTER)
        content.set_margin_top(24)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        self.loading_spinner = Gtk.Spinner()
        self.loading_spinner.set_size_request(48, 48)
        content.append(self.loading_spinner)

        title = _label(
            "正在读取应用信息…",
            css_class="title-2",
            xalign=0.5,
        )
        content.append(title)
        self.loading_file_label = _label(
            "",
            css_class="dim-label",
            xalign=0.5,
            wrap=True,
        )
        self.loading_file_label.set_justify(Gtk.Justification.CENTER)
        self.loading_file_label.set_max_width_chars(54)
        content.append(self.loading_file_label)
        return content

    def _build_review_page(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_top(22)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        card.add_css_class("app-card")
        self.review_icon = Gtk.Image()
        self.review_icon.set_halign(Gtk.Align.CENTER)
        self.review_icon.set_valign(Gtk.Align.CENTER)
        card.append(self.review_icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        text_box.set_hexpand(True)
        self.review_name = _label(
            css_class="app-title",
            wrap=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.review_name.set_lines(2)
        text_box.append(self.review_name)
        self.review_comment = _label(
            css_class="app-comment",
            wrap=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.review_comment.set_lines(2)
        text_box.append(self.review_comment)
        self.review_meta = _label(
            css_class="meta-label",
            wrap=True,
            ellipsize=Pango.EllipsizeMode.MIDDLE,
        )
        self.review_meta.set_margin_top(3)
        text_box.append(self.review_meta)
        card.append(text_box)
        content.append(card)

        self.review_warning_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8
        )
        self.review_warning_box.add_css_class("warning-box")
        warning_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        warning_icon.set_pixel_size(16)
        warning_icon.set_valign(Gtk.Align.START)
        self.review_warning_box.append(warning_icon)
        self.review_warning = _label(wrap=True)
        self.review_warning_box.append(self.review_warning)
        self.review_warning_box.set_visible(False)
        content.append(self.review_warning_box)

        options = Adw.PreferencesGroup()
        options.set_title("安装选项")

        self.move_row = Adw.SwitchRow()
        self.move_row.connect("notify::active", self._on_option_changed)
        options.add(self.move_row)

        self.desktop_row = Adw.SwitchRow(
            title="创建桌面图标",
            subtitle="在桌面生成可双击启动的应用图标",
            active=True,
        )
        self.desktop_row.connect("notify::active", self._on_option_changed)
        options.add(self.desktop_row)

        self.menu_row = Adw.SwitchRow(
            title="添加到应用菜单",
            subtitle="在系统应用列表中也显示这个应用",
            active=True,
        )
        self.menu_row.connect("notify::active", self._on_option_changed)
        options.add(self.menu_row)
        content.append(options)

        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=11)
        summary.add_css_class("summary-card")
        self.dest_label = self._add_summary_row(summary, "安装位置")
        self.desktop_label = self._add_summary_row(summary, "桌面图标")
        self.menu_label = self._add_summary_row(summary, "应用菜单")
        content.append(summary)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        actions.set_halign(Gtk.Align.END)
        actions.set_margin_top(2)
        cancel_button = Gtk.Button(label="取消")
        cancel_button.connect("clicked", lambda *_: self._reset_to_home())
        actions.append(cancel_button)
        self.install_button = Gtk.Button(label="安装")
        self.install_button.add_css_class("suggested-action")
        self.install_button.add_css_class("pill")
        self.install_button.set_size_request(110, -1)
        self.install_button.connect("clicked", self._on_install_clicked)
        actions.append(self.install_button)
        content.append(actions)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(660)
        clamp.set_tightening_threshold(540)
        clamp.set_child(content)
        return self._scrolled(clamp)

    def _add_summary_row(self, parent: Gtk.Box, title: str) -> Gtk.Label:
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_label = _label(title, css_class="summary-title")
        value_label = _label(css_class="summary-value", ellipsize=Pango.EllipsizeMode.MIDDLE)
        row.append(title_label)
        row.append(value_label)
        parent.append(row)
        return value_label

    def _build_progress_page(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_valign(Gtk.Align.CENTER)
        content.set_halign(Gtk.Align.CENTER)
        content.set_margin_top(24)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        self.progress_icon = _icon_image(APP_ICON, None, 88)
        content.append(self.progress_icon)
        self.progress_title = _label(
            "正在安装",
            css_class="progress-title",
            xalign=0.5,
            wrap=True,
        )
        self.progress_title.set_justify(Gtk.Justification.CENTER)
        self.progress_title.set_max_width_chars(48)
        content.append(self.progress_title)
        self.progress_status = _label(
            "准备安装…",
            css_class="progress-status",
            xalign=0.5,
        )
        content.append(self.progress_status)
        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(True)
        self.progress_bar.set_size_request(420, -1)
        self.progress_bar.set_margin_top(8)
        content.append(self.progress_bar)
        return content

    def _build_success_page(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(22)
        content.set_margin_bottom(24)
        content.set_margin_start(24)
        content.set_margin_end(24)

        ring = Gtk.Box()
        ring.add_css_class("success-ring")
        ring.set_halign(Gtk.Align.CENTER)
        check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check.set_pixel_size(48)
        ring.append(check)
        content.append(ring)

        title = _label(
            "安装完成",
            css_class="success-title",
            xalign=0.5,
        )
        content.append(title)
        self.success_subtitle = _label(
            "",
            css_class="success-subtitle",
            xalign=0.5,
            wrap=True,
        )
        self.success_subtitle.set_justify(Gtk.Justification.CENTER)
        self.success_subtitle.set_max_width_chars(58)
        content.append(self.success_subtitle)

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        card.add_css_class("app-card")
        card.set_margin_top(4)
        self.success_icon = Gtk.Image()
        self.success_icon.set_halign(Gtk.Align.CENTER)
        self.success_icon.set_valign(Gtk.Align.CENTER)
        card.append(self.success_icon)
        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        text_box.set_hexpand(True)
        self.success_name = _label(css_class="app-title", wrap=True)
        self.success_name.set_lines(2)
        text_box.append(self.success_name)
        self.success_path = _label(
            css_class="meta-label",
            wrap=True,
            ellipsize=Pango.EllipsizeMode.MIDDLE,
        )
        text_box.append(self.success_path)
        card.append(text_box)
        content.append(card)

        self.success_details = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8
        )
        self.success_details.set_margin_top(2)
        content.append(self.success_details)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        actions.set_halign(Gtk.Align.CENTER)
        actions.set_margin_top(6)
        self.launch_button = Gtk.Button(label="启动应用")
        self.launch_button.add_css_class("suggested-action")
        self.launch_button.add_css_class("pill")
        self.launch_button.connect("clicked", self._on_launch_clicked)
        actions.append(self.launch_button)
        folder_button = Gtk.Button(label="打开文件夹")
        folder_button.add_css_class("pill")
        folder_button.connect("clicked", self._on_open_folder_clicked)
        actions.append(folder_button)
        again_button = Gtk.Button(label="再安装一个")
        again_button.add_css_class("flat")
        again_button.connect("clicked", lambda *_: self._reset_to_home())
        actions.append(again_button)
        content.append(actions)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(640)
        clamp.set_tightening_threshold(520)
        clamp.set_child(content)
        return self._scrolled(clamp)

    def _scrolled(self, child: Gtk.Widget) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)
        scrolled.set_child(child)
        return scrolled

    # ------------------------------------------------------------- navigation

    def _set_page(self, name: str, subtitle: str = "") -> None:
        self.stack.set_visible_child_name(name)
        self.title_widget.set_title(APP_NAME)
        self.title_widget.set_subtitle(subtitle)
        self.back_button.set_visible(name == "review" and not self._installing)

    def _reset_to_home(self) -> None:
        if self._installing:
            return
        self._generation += 1
        self._clear_current()
        self.loading_spinner.stop()
        self._set_page("home")

    def _on_back(self, *_args) -> None:
        if not self._installing:
            self._reset_to_home()

    def _clear_current(self) -> None:
        if self._info is not None:
            self._info.cleanup()
        self._info = None
        self._result = None

    def _on_destroy(self, *_args) -> None:
        if self._info is not None:
            self._info.cleanup()
            self._info = None

    def _on_close_request(self, *_args) -> bool:
        if self._installing:
            self._show_error("正在安装", "请等待安装完成后再关闭窗口。")
            return True
        return False

    # ----------------------------------------------------------- file loading

    def choose_file(self) -> None:
        if self._installing:
            return
        dialog = Gtk.FileDialog()
        dialog.set_title("选择 AppImage 文件")
        dialog.set_modal(True)

        appimage_filter = Gtk.FileFilter()
        appimage_filter.set_name("AppImage 文件 (*.AppImage, *.appimage)")
        appimage_filter.add_pattern("*.AppImage")
        appimage_filter.add_pattern("*.appimage")
        appimage_filter.add_mime_type("application/vnd.appimage")

        all_filter = Gtk.FileFilter()
        all_filter.set_name("所有文件")
        all_filter.add_pattern("*")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(appimage_filter)
        filters.append(all_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(appimage_filter)
        self._file_dialog = dialog
        dialog.open(self, None, self._on_file_chosen)

    def _on_file_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        self._file_dialog = None
        try:
            chosen = dialog.open_finish(result)
        except GLib.Error:
            return
        if chosen is not None and chosen.get_path():
            self.load_path(chosen.get_path())

    def _on_drop(self, _target, value, _x: float, _y: float) -> bool:
        if self._installing:
            return True
        if isinstance(value, Gio.File):
            path = value.get_path()
            if path:
                self.load_path(path)
            else:
                self._show_error("无法读取文件", "请拖入本机上的 AppImage 文件。")
        return True

    def load_path(self, path: str) -> None:
        if self._installing:
            return
        try:
            source = validate_appimage(path)
        except InstallerError as exc:
            self._show_error("无法安装这个文件", str(exc))
            return

        self._clear_current()
        self._generation += 1
        generation = self._generation
        self.loading_file_label.set_text(source.name)
        self.loading_spinner.start()
        self._set_page("loading", source.name)
        threading.Thread(
            target=self._inspect_worker,
            args=(source, generation),
            daemon=True,
        ).start()

    def _inspect_worker(self, source: Path, generation: int) -> None:
        try:
            info = inspect_appimage(source)
        except Exception as exc:
            GLib.idle_add(self._inspect_failed, generation, str(exc))
        else:
            GLib.idle_add(self._inspect_finished, generation, info)

    def _inspect_finished(self, generation: int, info: AppImageInfo) -> bool:
        if generation != self._generation:
            info.cleanup()
            return False
        self.loading_spinner.stop()
        self._info = info
        self._populate_review(info)
        self._set_page("review", info.name)
        return False

    def _inspect_failed(self, generation: int, message: str) -> bool:
        if generation != self._generation:
            return False
        self.loading_spinner.stop()
        self._set_page("home")
        self._show_error("无法读取 AppImage", message)
        return False

    # ---------------------------------------------------------------- review

    def _populate_review(self, info: AppImageInfo) -> None:
        _set_image(self.review_icon, info.icon_path, GENERIC_ICON, 92)
        self.review_name.set_text(info.name)
        self.review_comment.set_text(info.comment or "没有提供应用说明")
        self.review_meta.set_text(f"{info.path.name}  ·  {human_size(info.size)}")
        self.review_meta.set_tooltip_text(display_path(info.path))

        issues: list[str] = []
        if not info.metadata_loaded:
            issues.append("未能读取内嵌信息，将使用文件名和通用图标。")
        elif info.icon_path is None:
            issues.append("未能提取应用图标，将使用通用图标。")
        if destination_conflict(info) is not None and issues:
            issues.append("目标文件夹中已有同名文件，安装时会询问是否替换。")
        if issues:
            self.review_warning.set_text(" ".join(issues))
            self.review_warning_box.set_visible(True)
        else:
            self.review_warning_box.set_visible(False)

        if is_in_library(info.path):
            self.move_row.set_title("文件已在 Appimage 文件夹内")
            self.move_row.set_subtitle("不会移动文件，只设置执行权限并创建启动图标")
            self.move_row.set_sensitive(False)
            self.move_row.set_active(False)
        else:
            self.move_row.set_title("移动源文件")
            self.move_row.set_subtitle(
                f"把文件移动到 {display_path(appimage_dir())}，"
                "不保留下载目录中的副本"
            )
            self.move_row.set_sensitive(True)
            self.move_row.set_active(True)
        self.desktop_row.set_active(True)
        self.menu_row.set_active(True)
        self._update_review_paths()

    def _on_option_changed(self, *_args) -> None:
        self._update_review_paths()

    def _update_review_paths(self) -> None:
        info = self._info
        if info is None:
            return
        destination = appimage_dir() / info.path.name
        launcher_id = launcher_id_for(info)

        self.dest_label.set_text(display_path(destination))
        self.dest_label.set_tooltip_text(str(destination))

        if self.desktop_row.get_active():
            desktop_file = desktop_dir() / f"{launcher_id}.desktop"
            self.desktop_label.set_text(display_path(desktop_file))
            self.desktop_label.set_tooltip_text(str(desktop_file))
        else:
            self.desktop_label.set_text("不创建")
            self.desktop_label.set_tooltip_text(None)

        if self.menu_row.get_active():
            menu_file = applications_dir() / f"{launcher_id}.desktop"
            self.menu_label.set_text(display_path(menu_file))
            self.menu_label.set_tooltip_text(str(menu_file))
        else:
            self.menu_label.set_text("不添加")
            self.menu_label.set_tooltip_text(None)

    def _on_install_clicked(self, *_args) -> None:
        info = self._info
        if info is None or self._installing:
            return
        conflict = destination_conflict(info)
        if conflict is None:
            self._begin_install()
            return

        dialog = Adw.AlertDialog(
            heading="目标位置已有同名文件",
            body=(
                f"{display_path(conflict)} 已存在。\n\n"
                "可以替换现有文件，或者保留两者并自动重命名新文件。"
            ),
        )
        dialog.add_response("cancel", "取消")
        dialog.add_response("keep-both", "保留两者")
        dialog.add_response("replace", "替换")
        dialog.set_response_appearance(
            "replace", Adw.ResponseAppearance.DESTRUCTIVE
        )
        dialog.set_response_appearance(
            "keep-both", Adw.ResponseAppearance.SUGGESTED
        )
        dialog.set_default_response("keep-both")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_conflict_response)
        dialog.present(self)

    def _on_conflict_response(self, _dialog, response: str) -> None:
        if response == "replace":
            self._begin_install(replace=True)
        elif response == "keep-both":
            self._begin_install(keep_both=True)

    # -------------------------------------------------------------- installing

    def _begin_install(self, *, replace: bool = False, keep_both: bool = False) -> None:
        info = self._info
        if info is None or self._installing:
            return
        options = InstallOptions(
            move_source=self.move_row.get_active() and not is_in_library(info.path),
            create_desktop=self.desktop_row.get_active(),
            add_to_menu=self.menu_row.get_active(),
            replace=replace,
            keep_both=keep_both,
        )
        self._installing = True
        self.back_button.set_visible(False)
        self.install_button.set_sensitive(False)
        _set_image(self.progress_icon, info.icon_path, GENERIC_ICON, 88)
        self.progress_title.set_text(f"正在安装「{info.name}」")
        self.progress_status.set_text("准备安装…")
        self.progress_bar.set_fraction(0.03)
        self._set_page("progress", info.name)

        threading.Thread(
            target=self._install_worker,
            args=(info, options),
            daemon=True,
        ).start()

    def _install_worker(self, info: AppImageInfo, options: InstallOptions) -> None:
        try:
            result = install_appimage(
                info,
                options,
                progress=lambda stage, fraction: GLib.idle_add(
                    self._on_progress, stage, fraction
                ),
            )
        except Exception as exc:
            traceback.print_exc()
            GLib.idle_add(self._install_failed, str(exc))
        else:
            GLib.idle_add(self._install_finished, result)

    _STAGE_MESSAGES = {
        "preparing": "正在准备安装位置…",
        "copying": "正在复制 AppImage…",
        "permissions": "正在设置执行权限…",
        "integrating": "正在创建启动图标…",
        "finishing": "正在完成安装…",
    }

    def _on_progress(self, stage: str, fraction: float) -> bool:
        if not self._installing:
            return False
        self.progress_status.set_text(self._STAGE_MESSAGES.get(stage, "正在安装…"))
        self.progress_bar.set_fraction(fraction)
        return False

    def _install_finished(self, result: InstallResult) -> bool:
        self._installing = False
        self._result = result
        self.install_button.set_sensitive(True)
        self._populate_success(result)
        self._set_page("success", "安装完成")
        return False

    def _install_failed(self, message: str) -> bool:
        self._installing = False
        self.install_button.set_sensitive(True)
        self._set_page("review", self._info.name if self._info else "")
        self._show_error("安装未完成", message)
        return False

    # --------------------------------------------------------------- success

    def _populate_success(self, result: InstallResult) -> None:
        info = self._info
        if info is None:
            return
        _set_image(
            self.success_icon,
            info.icon_path or result.icon_file,
            GENERIC_ICON,
            82,
        )
        self.success_name.set_text(info.name)
        self.success_path.set_text(display_path(result.path))
        self.success_path.set_tooltip_text(str(result.path))

        while True:
            child = self.success_details.get_first_child()
            if child is None:
                break
            self.success_details.remove(child)

        if result.warnings:
            self.success_subtitle.set_text(
                f"「{info.name}」已安装，但有 {len(result.warnings)} 项需要注意。"
            )
        elif result.desktop_file is not None:
            self.success_subtitle.set_text(
                f"「{info.name}」已就绪，可以直接从桌面图标启动。"
            )
        else:
            self.success_subtitle.set_text(f"「{info.name}」已安装到 Appimage 文件夹。")

        self._add_detail_row(
            "object-select-symbolic",
            "已设置可执行权限（chmod 755）",
        )
        if result.desktop_file is not None:
            self._add_detail_row(
                "object-select-symbolic",
                f"桌面图标：{display_path(result.desktop_file)}",
            )
        if result.menu_file is not None:
            self._add_detail_row("object-select-symbolic", "已添加到应用菜单")
        for warning in result.warnings:
            self._add_detail_row("dialog-warning-symbolic", warning, warning=True)

    def _add_detail_row(self, icon_name: str, text: str, warning: bool = False) -> None:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.set_pixel_size(16)
        icon.set_valign(Gtk.Align.START)
        if warning:
            icon.add_css_class("warning-label")
        else:
            icon.add_css_class("check-icon")
        row.append(icon)
        label = _label(
            text,
            css_class="warning-label" if warning else "detail-label",
            wrap=True,
            selectable=False,
        )
        label.set_size_request(0, -1)
        row.append(label)
        self.success_details.append(row)

    def _on_launch_clicked(self, *_args) -> None:
        result = self._result
        if result is None:
            return
        if not result.path.is_file():
            self._show_error("无法启动", "找不到已安装的 AppImage 文件。")
            return
        try:
            subprocess.Popen(
                [str(result.path)],
                cwd=str(Path.home()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._show_error("无法启动应用", str(exc))

    def _on_open_folder_clicked(self, *_args) -> None:
        directory = appimage_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            Gio.AppInfo.launch_default_for_uri(directory.as_uri(), None)
        except (OSError, GLib.Error) as exc:
            self._show_error("无法打开文件夹", str(exc))

    # ---------------------------------------------------------------- dialogs

    def _show_error(self, heading: str, body: str) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "好")
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        dialog.present(self)

    def _show_about(self) -> None:
        body = (
            f"版本 {VERSION}\n\n"
            "把 AppImage 安装到 ~/Appimage，自动设置执行权限，"
            "并创建桌面启动图标。\n\n"
            "安装前只读取 AppImage 内的名称和图标，不会运行文件。"
        )
        dialog = Adw.AlertDialog(heading=APP_NAME, body=body)
        dialog.add_response("close", "关闭")
        dialog.set_close_response("close")
        dialog.present(self)


class InstallerApplication(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self.window: InstallerWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        self.set_accels_for_action("win.open", ["<Primary>o"])
        try:
            for message in migrate_legacy_launchers():
                if "失败" in message or "跳过" in message:
                    print(message, file=sys.stderr)
        except Exception:
            traceback.print_exc()

    def do_activate(self) -> None:
        window = self._ensure_window()
        window.present()

    def do_open(self, files, _n_files, _hint) -> None:
        window = self._ensure_window()
        window.present()
        if files:
            path = files[0].get_path()
            if path:
                GLib.idle_add(window.load_path, path)

    def _ensure_window(self) -> InstallerWindow:
        if self.window is None:
            window = InstallerWindow(self)
            window.connect("destroy", self._on_window_destroyed)
            self.window = window
        return self.window

    def _on_window_destroyed(self, _window) -> None:
        self.window = None


def main(argv: list[str] | None = None) -> int:
    GLib.set_application_name(APP_NAME)
    GLib.set_prgname("appimage-installer")
    application = InstallerApplication()
    return application.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
