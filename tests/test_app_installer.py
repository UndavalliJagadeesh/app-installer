import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from app_installer import (
    desktop_entry_contents,
    extract_archive,
    find_install_scripts,
    update_mime_association,
    LEGACY_DESKTOP_ID,
)


class InstallerArchiveTests(unittest.TestCase):
    def create_archive(self, path: Path, files: dict[str, bytes]) -> None:
        with tarfile.open(path, "w:gz") as archive:
            for name, contents in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(contents)
                archive.addfile(info, io.BytesIO(contents))

    def test_extracts_archive_and_orders_supported_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "example.tar.gz"
            self.create_archive(
                archive_path,
                {
                    "example/setup.sh": b"echo setup",
                    "example/run.sh": b"echo run",
                    "example/install.sh": b"echo install",
                    "example/readme.txt": b"docs",
                },
            )

            destination, scripts = extract_archive(
                archive_path, root / "apps", "example.tar.gz"
            )

            self.assertEqual(destination, root / "apps" / "example")
            self.assertEqual(
                scripts,
                ["example/install.sh", "example/run.sh", "example/setup.sh"],
            )
            self.assertEqual((destination / "example" / "readme.txt").read_bytes(), b"docs")

    def test_rejects_path_traversal_and_removes_partial_install(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "unsafe.tar.gz"
            self.create_archive(archive_path, {"../outside.txt": b"no"})

            with self.assertRaisesRegex(ValueError, "unsafe path"):
                extract_archive(archive_path, root / "apps", "unsafe.tar.gz")

            self.assertFalse((root / "outside.txt").exists())
            self.assertFalse((root / "apps" / "unsafe").exists())

    def test_rejects_symbolic_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "linked.tar.gz"
            with tarfile.open(archive_path, "w:gz") as archive:
                link = tarfile.TarInfo("install.sh")
                link.type = tarfile.SYMTYPE
                link.linkname = "/tmp/outside"
                archive.addfile(link)

            with self.assertRaisesRegex(ValueError, "unsupported file type"):
                extract_archive(archive_path, root / "apps", "linked.tar.gz")

    def test_refuses_to_overwrite_an_existing_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "example.tar.gz"
            self.create_archive(archive_path, {"install.sh": b"echo install"})
            destination = root / "apps" / "example"
            destination.mkdir(parents=True)
            marker = destination / "keep.txt"
            marker.write_text("keep")

            with self.assertRaises(FileExistsError):
                extract_archive(archive_path, root / "apps", "example.tar.gz")

            self.assertEqual(marker.read_text(), "keep")

    def test_finds_scripts_inside_nested_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "nested").mkdir()
            (root / "nested" / "setup.sh").write_text("echo setup")

            self.assertEqual(find_install_scripts(root), ["nested/setup.sh"])

    def test_desktop_entry_passes_selected_archive_and_keeps_default_handler(self) -> None:
        entry = desktop_entry_contents(
            Path("/usr/bin/python3"),
            Path('/home/test/Apps and "Tools"/app_installer.py'),
        )

        self.assertIn(
            'Exec="/usr/bin/python3" "/home/test/Apps and \\"Tools\\"/app_installer.py" %f',
            entry,
        )
        self.assertIn("TryExec=/usr/bin/python3", entry)
        self.assertIn("Name=AppInstaller", entry)
        self.assertIn("Icon=app-installer", entry)
        self.assertIn("MimeType=application/x-compressed-tar;", entry)
        self.assertNotIn("Default", entry)

    def test_mime_association_adds_and_removes_app_without_changing_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            mimeapps = Path(temp_dir) / "mimeapps.list"
            mimeapps.write_text(
                "[Default Applications]\n"
                "application/x-compressed-tar=org.gnome.FileRoller.desktop;\n\n"
                "[Added Associations]\n"
                "application/x-compressed-tar=org.gnome.FileRoller.desktop;\n"
                "text/plain=editor.desktop;\n",
                encoding="utf-8",
            )

            update_mime_association(mimeapps, installed=True)
            installed = mimeapps.read_text(encoding="utf-8")
            self.assertIn(
                "application/x-compressed-tar=org.gnome.FileRoller.desktop;",
                installed,
            )
            self.assertIn(
                "application/x-compressed-tar=app-installer.desktop;"
                "org.gnome.FileRoller.desktop;",
                installed,
            )
            self.assertIn("text/plain=editor.desktop;", installed)

            update_mime_association(mimeapps, installed=False)
            removed = mimeapps.read_text(encoding="utf-8")
            self.assertNotIn("local-archive-installer.desktop", removed)
            self.assertIn(
                "application/x-compressed-tar=org.gnome.FileRoller.desktop;",
                removed,
            )

    def test_mime_association_migrates_legacy_desktop_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            mimeapps = Path(temp_dir) / "mimeapps.list"
            mimeapps.write_text(
                "[Added Associations]\n"
                "application/x-compressed-tar=local-archive-installer.desktop;"
                "org.gnome.FileRoller.desktop;\n",
                encoding="utf-8",
            )

            update_mime_association(mimeapps, installed=False, desktop_id=LEGACY_DESKTOP_ID)
            update_mime_association(mimeapps, installed=True)
            contents = mimeapps.read_text(encoding="utf-8")

            self.assertNotIn(LEGACY_DESKTOP_ID, contents)
            self.assertIn(
                "application/x-compressed-tar=app-installer.desktop;"
                "org.gnome.FileRoller.desktop;",
                contents,
            )


if __name__ == "__main__":
    unittest.main()
