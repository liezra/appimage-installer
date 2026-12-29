# AppImage 安装器

GitHub 仓库：<https://github.com/liezra/appimage-installer>

一个面向 Linux 桌面的图形化 AppImage 安装器。选择或拖入 `.AppImage` 后，它会：

- 读取 AppImage 内嵌的应用名称、说明、分类和图标（只读，不会在安装前运行它）；
- 默认**移动**到 `~/Appimage/`，也可以选择复制并保留源文件；
- 把安装后的文件设置为可执行（`chmod 755`）；
- 在桌面创建可双击启动的图标，并添加到应用菜单；
- 安装器自身注册 `.AppImage` 文件关联，之后双击 AppImage 即可打开安装器；
- 遇到同名文件时询问替换、保留两者或取消。
- 桌面和菜单启动器使用**稳定的应用标识**：AppImage 更新后文件名版本号改变，仍然复用同一个桌面图标，不会失效或重复。

界面使用 GTK 4 + libadwaita，已适配系统深色/浅色主题。

## 界面预览

| 首页 | 确认安装 |
| --- | --- |
| ![首页](docs/screenshots/home.png) | ![确认安装](docs/screenshots/review.png) |
| 安装进度 | 安装完成 |
| ![安装进度](docs/screenshots/progress.png) | ![安装完成](docs/screenshots/success.png) |

## 安装

```bash
cd appimage-installer
bash install.sh
```

安装到当前用户目录，不需要 root 权限。脚本会注册 `.AppImage` 文件关联，并在应用菜单中加入「AppImage 安装器」。

之后可以：

- 在应用菜单中搜索 **AppImage 安装器** 启动；
- 运行 `~/.local/bin/appimage-installer`；
- 直接双击任意 `.AppImage` / `.appimage` 文件。

安装脚本也可重复运行，用来更新程序或修复文件关联。

## 使用

1. 启动安装器，点击文件选择框或把一个 AppImage 拖进窗口。
2. 检查应用名称、安装位置和选项：
   - **移动源文件**：默认开启，安装后原位置的文件会消失。
   - **创建桌面图标**：默认开启。
   - **添加到应用菜单**：默认开启。
3. 点击「安装」，等待复制和启动器创建完成。
4. 在完成页可以立即启动应用、打开 `~/Appimage`，或继续安装下一个。

如果选择的文件本来就在 `~/Appimage` 中，安装器不会移动它，只补充执行权限和启动器。

## 更新 AppImage 时保持桌面图标有效

旧版本安装器会把桌面启动器直接绑定到带版本号的文件名，例如 `app-1.0.0.AppImage`。升级到 `app-2.0.0.AppImage` 后，旧启动器就会失效或继续启动旧版本。

从 1.1.0 开始：

1. 启动器 ID、桌面图标文件名、菜单项和启动脚本路径都由 AppImage 内嵌的 `.desktop` 文件名、`StartupWMClass` 或应用名称决定，**不再由下载文件名决定**。
2. 用安装器安装新版本时，会复用同一个稳定启动器，并把启动状态更新到新文件；不会多出一个桌面图标。旧版本的文件仍保留在 `~/Appimage`，可以自行删除。
3. 如果应用自行更新并把文件改成新的版本号文件名，启动脚本会在下次启动时扫描 `~/Appimage`，通过内嵌元数据或文件名找到同一应用的最新版本并自动切换。
4. 如果新旧两个版本文件同时存在，只要新文件更新时间更晚，就会优先选择新版本。
5. 旧版安装器留下的带版本号启动器会在更新/启动安装器时自动迁移并清理，AppImage 文件本身不会被删除。

桌面图标最终指向 `~/.local/share/appimage-installed/launchers/<稳定ID>.sh`。这个脚本再调用同目录下的 `launcher_runtime.py` 和 `<稳定ID>.json` 状态文件来解析当前应启动的 AppImage。

## 生成的文件

| 内容 | 位置 |
| --- | --- |
| AppImage 文件 | `~/Appimage/<原文件名>` |
| 桌面图标 | `~/桌面/appimage-<应用标识>-<稳定哈希>.desktop`（使用 XDG 桌面目录） |
| 应用菜单启动项 | `~/.local/share/applications/appimage-<应用标识>-<稳定哈希>.desktop` |
| 稳定启动脚本与状态 | `~/.local/share/appimage-installed/launchers/<稳定ID>.sh` / `.json` |
| 更新解析器 | `~/.local/share/appimage-installed/launcher_runtime.py` |
| 启动图标 | `~/.local/share/appimage-installed/icons/` |
| 安装器程序 | `~/.local/share/appimage-installer/` |

启动器路径固定不变，真正要执行的 AppImage 由状态 JSON 记录。状态文件和启动脚本放在稳定的数据目录中，所以文件名中含空格、中文、`$`、百分号等字符时也能正常启动。桌面图标同时设置了可执行权限和 GNOME 的 `metadata::trusted` 标记。

## 文件关联

`install.sh` 会：

1. 写入应用菜单启动项，并在 `MimeType` 中声明 `application/vnd.appimage`；
2. 使用 `xdg-mime default` 把 `.AppImage` 的默认处理程序设为本安装器；
3. 如果系统缺少 AppImage 的 MIME 定义，则安装一份用户级回退定义并刷新 MIME 数据库；
4. 重新建立桌面数据库。

可用下面的命令确认：

```bash
xdg-mime query default application/vnd.appimage
# 应输出：io.github.appimageinstaller.Installer.desktop
```

如果文件管理器仍保留旧的打开方式，可注销一次或重新运行 `bash install.sh`。

## 依赖

已在本机 Fedora 45（GNOME / Wayland）上验证。

必需：

- Python 3
- PyGObject
- GTK 4
- libadwaita 1

Fedora：

```bash
sudo dnf install python3-gobject gtk4 libadwaita
```

Ubuntu / Debian：

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

推荐安装：

- `p7zip`（提供 `7z`）：读取 AppImage 内嵌名称和图标；没有它时仍可安装，但会退回使用文件名和通用图标；
- `xdg-utils`、`desktop-file-utils`、`shared-mime-info`：文件关联和桌面数据库更新。

## 卸载安装器

```bash
bash uninstall.sh
```

这会移除安装器程序、它自己的菜单项和文件关联。已经安装到 `~/Appimage` 的应用及其桌面/菜单启动器、启动运行时和状态文件都会保留，避免已有快捷方式失效。

如果要同时删除某个已安装 AppImage 的启动器，需要自行删除对应的 `appimage-*.desktop` 文件以及 `~/.local/share/appimage-installed/` 下同 ID 的启动脚本和图标。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

使用一个真实 AppImage 额外验证内嵌元数据和图标读取：

```bash
APPIMAGE_INSTALLER_TEST_IMAGE=/path/to/example.AppImage \
  python3 -m unittest discover -s tests -v
```

测试覆盖：文件校验、无元数据回退、移动/复制、执行权限、桌面与菜单启动器、启动脚本与状态、冲突处理、保留两者、已在安装目录内的文件、特殊字符文件名、移除已安装应用、新版本复用同一快捷方式、自更新后自动解析新文件、旧版启动器迁移，以及安装/卸载脚本的文件关联。

## 项目结构

```text
appimage-installer/
├── appimage_installer/
│   ├── core.py          # 校验、元数据读取、安装、启动器生成
│   ├── gui.py           # GTK 4 / libadwaita 图形界面
│   ├── launcher_runtime.py  # 独立运行的稳定启动器与版本解析
│   └── assets/          # 应用图标和通用回退图标
├── data/
│   ├── appimage-installer.desktop.in
│   └── appimage-installer-mime.xml
├── tests/
├── install.sh
├── uninstall.sh
└── README.md
```

## 设计说明

- **先复制、后替换**：安装时先写入目标目录中的临时文件，设置权限后再原子替换，避免复制中断留下半个 AppImage。
- **不执行待安装文件**：元数据通过 `7z` 读取内嵌 SquashFS；只有用户点击「启动应用」或以后点击桌面图标时才会执行 AppImage。
- **启动器与版本解耦**：桌面图标固定指向稳定启动脚本，更新 AppImage 不需要重新创建桌面图标；启动脚本按内嵌元数据和更新时间解析当前版本。
- **同名冲突不静默覆盖**：默认保留两者，也可以明确选择替换。
- **启动器可脱离安装器运行**：卸载安装器不会删除已安装应用的启动脚本和图标。

## 许可证

[MIT](LICENSE) © 2026 liezra
