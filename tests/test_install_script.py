from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_ID = "io.github.appimageinstaller.Installer"
DESKTOP_ID = f"{APP_ID}.desktop"


class InstallScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="appimage-installer-script-")
        self.home = Path(self.temporary.name)
        (self.home / ".config").mkdir()
        self.bin_dir = self.home / ".local" / "bin"
        self.data_home = self.home / ".local" / "share"
        self.config_home = self.home / ".config"
        self.environment = os.environ.copy()
        self.environment.update(
            {
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.data_home),
                "XDG_CONFIG_HOME": str(self.config_home),
                "XDG_BIN_HOME": str(self.bin_dir),
            }
        )
        self.environment.pop("XDG_DESKTOP_DIR", None)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_script(self, name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / name)],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def query_handler(self) -> str:
        xdg_mime = shutil.which("xdg-mime")
        if xdg_mime is None:
            self.skipTest("xdg-mime is not installed")
        completed = subprocess.run(
            [xdg_mime, "query", "default", "application/vnd.appimage"],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.stdout.strip()

    def test_install_and_uninstall_register_file_association(self) -> None:
        completed = self.run_script("install.sh")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("安装完成", completed.stdout)

        wrapper = self.bin_dir / "appimage-installer"
        self.assertTrue(wrapper.is_file())
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertIn("from appimage_installer.gui import main", wrapper.read_text())

        desktop_file = self.data_home / "applications" / DESKTOP_ID
        self.assertTrue(desktop_file.is_file())
        desktop_text = desktop_file.read_text(encoding="utf-8")
        self.assertIn(f'Exec="{wrapper}" %F', desktop_text)
        self.assertIn("MimeType=application/vnd.appimage;", desktop_text)
        self.assertIn("Name=AppImage 安装器", desktop_text)

        validator = shutil.which("desktop-file-validate")
        if validator is not None:
            validation = subprocess.run(
                [validator, str(desktop_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                validation.returncode,
                0,
                validation.stdout + validation.stderr,
            )

        self.assertEqual(self.query_handler(), DESKTOP_ID)

        # Artifacts belonging to already installed AppImages must survive an
        # uninstall of the installer itself.
        keep_file = self.home / "Appimage" / "keep.AppImage"
        keep_file.parent.mkdir(parents=True, exist_ok=True)
        keep_file.write_bytes(b"\x7fELFkeep")
        launcher_data = self.data_home / "appimage-installed" / "launchers" / "keep.sh"
        launcher_data.parent.mkdir(parents=True)
        launcher_data.write_text("#!/bin/sh\n", encoding="utf-8")

        completed = self.run_script("uninstall.sh")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(wrapper.exists())
        self.assertFalse(desktop_file.exists())
        self.assertFalse((self.data_home / "appimage-installer").exists())
        self.assertNotEqual(self.query_handler(), DESKTOP_ID)
        self.assertTrue(keep_file.is_file())
        self.assertTrue(launcher_data.is_file())

    def test_install_is_idempotent(self) -> None:
        first = self.run_script("install.sh")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_script("install.sh")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.query_handler(), DESKTOP_ID)
        self.assertTrue((self.data_home / "appimage-installer" / "appimage_installer" / "gui.py").is_file())


if __name__ == "__main__":
    unittest.main()
