#!/usr/bin/env python3
"""Desktop GUI for extracting archives and running their install scripts."""

from __future__ import annotations

import argparse
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import tkinter as tk
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox, ttk
from typing import Any


SCRIPT_PRIORITY = {"install.sh": 0, "run.sh": 1, "setup.sh": 2}
APP_NAME = "AppInstaller"
DESKTOP_ID = "app-installer.desktop"
LEGACY_DESKTOP_ID = "local-archive-installer.desktop"
ARCHIVE_MIME_TYPE = "application/x-compressed-tar"


def _safe_archive_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members = archive.getmembers()
    for member in members:
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or "\\" in member.name
            or any(part == ".." for part in path.parts)
        ):
            raise ValueError(f"Archive contains an unsafe path: {member.name!r}")
        if not (member.isdir() or member.isfile()):
            raise ValueError(f"Archive contains an unsupported file type: {member.name!r}")
    return members


def find_install_scripts(extracted_dir: Path) -> list[str]:
    scripts = [
        path.relative_to(extracted_dir).as_posix()
        for path in extracted_dir.rglob("*")
        if path.is_file() and path.name in SCRIPT_PRIORITY
    ]
    return sorted(
        scripts,
        key=lambda script: (
            SCRIPT_PRIORITY[PurePosixPath(script).name],
            script.casefold(),
        ),
    )


def _package_directory_name(filename: str) -> str:
    base = Path(filename).name
    if base.lower().endswith(".tar.gz"):
        base = base[:-7]
    else:
        raise ValueError("Choose a .tar.gz archive.")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    if not safe:
        raise ValueError("The archive filename must contain letters or numbers.")
    return safe


def extract_archive(
    archive_path: Path, destination_parent: Path, filename: str
) -> tuple[Path, list[str]]:
    target_name = _package_directory_name(filename)
    parent = destination_parent.expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / target_name

    target.mkdir()
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            members = _safe_archive_members(archive)
            filter_options = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            archive.extractall(path=target, members=members, **filter_options)
        return target, find_install_scripts(target)
    except (OSError, tarfile.TarError, ValueError):
        shutil.rmtree(target)
        raise


def _desktop_exec_argument(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def desktop_entry_contents(interpreter: Path, app_path: Path) -> str:
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            f"Name={APP_NAME}",
            "Comment=Extract a tar.gz archive and run its installer",
            f"Exec={_desktop_exec_argument(str(interpreter))} "
            f"{_desktop_exec_argument(str(app_path))} %f",
            f"TryExec={interpreter}",
            "Icon=app-installer",
            "Terminal=false",
            "Categories=Utility;",
            "MimeType=application/x-compressed-tar;",
            "",
        ]
    )


def desktop_entry_path() -> Path:
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    if not data_home.is_absolute():
        data_home = Path.home() / ".local/share"
    return data_home / "applications" / DESKTOP_ID


def mimeapps_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "mimeapps.list"


def desktop_icon_path() -> Path:
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    if not data_home.is_absolute():
        data_home = Path.home() / ".local/share"
    return data_home / "icons" / "hicolor" / "scalable" / "apps" / "app-installer.svg"


def update_mime_association(
    path: Path, installed: bool, desktop_id: str = DESKTOP_ID
) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    section_start = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        if line.strip() == "[Added Associations]":
            section_start = index + 1
            for next_index in range(section_start, len(lines)):
                if lines[next_index].strip().startswith("["):
                    section_end = next_index
                    break
            break

    if section_start is None:
        if not installed:
            return
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(["[Added Associations]", f"{ARCHIVE_MIME_TYPE}={desktop_id};"])
    else:
        association_line = None
        associations: list[str] = []
        duplicate_lines: list[int] = []
        for index in range(section_start, section_end):
            match = re.match(rf"^\s*{re.escape(ARCHIVE_MIME_TYPE)}\s*=(.*)$", lines[index])
            if match:
                if association_line is None:
                    association_line = index
                else:
                    duplicate_lines.append(index)
                associations.extend(
                    item.strip() for item in match.group(1).split(";") if item.strip()
                )

        associations = [item for item in associations if item != desktop_id]
        if installed:
            associations.insert(0, desktop_id)
        if association_line is not None:
            replacement = (
                f"{ARCHIVE_MIME_TYPE}={';'.join(associations)};" if associations else None
            )
            lines[association_line] = replacement or ""
            for index in reversed(duplicate_lines):
                del lines[index]
            if replacement is None:
                del lines[association_line]
        elif installed:
            lines.insert(section_end, f"{ARCHIVE_MIME_TYPE}={desktop_id};")
        else:
            return

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def _refresh_desktop_database(applications_dir: Path) -> None:
    subprocess.run(
        ["update-desktop-database", str(applications_dir)],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def install_desktop_integration() -> Path:
    entry_path = desktop_entry_path()
    legacy_entry_path = entry_path.parent / LEGACY_DESKTOP_ID
    icon_path = desktop_icon_path()
    source_icon = Path(__file__).resolve().parent / "assets" / "app-installer.svg"
    entry_path.parent.mkdir(parents=True, exist_ok=True)
    icon_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_icon, icon_path)
    legacy_entry_path.unlink(missing_ok=True)
    entry_path.write_text(
        desktop_entry_contents(Path(sys.executable).resolve(), Path(__file__).resolve()),
        encoding="utf-8",
    )
    _refresh_desktop_database(entry_path.parent)
    update_mime_association(mimeapps_path(), installed=False, desktop_id=LEGACY_DESKTOP_ID)
    update_mime_association(mimeapps_path(), installed=True)
    return entry_path


def uninstall_desktop_integration() -> Path:
    entry_path = desktop_entry_path()
    legacy_entry_path = entry_path.parent / LEGACY_DESKTOP_ID
    update_mime_association(mimeapps_path(), installed=False)
    update_mime_association(
        mimeapps_path(), installed=False, desktop_id=LEGACY_DESKTOP_ID
    )
    entry_path.unlink(missing_ok=True)
    legacy_entry_path.unlink(missing_ok=True)
    desktop_icon_path().unlink(missing_ok=True)
    if entry_path.parent.is_dir():
        _refresh_desktop_database(entry_path.parent)
    return entry_path


class ArchiveInstaller:
    def __init__(self, root: tk.Tk, archive_path: Path | None = None) -> None:
        self.root = root
        self.root.title(APP_NAME)
        self.root.configure(bg="#1d1d1d")
        self.root.geometry("1120x760")
        self.root.minsize(860, 620)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.archive_path = tk.StringVar()
        self.destination = tk.StringVar(value="~/Applications")
        self.status = tk.StringVar(value="Choose a .tar.gz archive to begin.")
        self.scripts: list[str] = []
        self.extracted_dir: Path | None = None
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.busy = False
        self.run_active = False

        self._build_ui()
        if archive_path is not None:
            self.archive_path.set(str(archive_path))
            self._draw_archive_area()
            self.root.after_idle(self._extract)
        self.root.after(100, self._process_events)

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "AppInstaller.TCombobox",
            fieldbackground="#26252d",
            background="#34313f",
            foreground="#f2f0f7",
            arrowcolor="#a99aff",
            bordercolor="#44404e",
            lightcolor="#44404e",
            darkcolor="#44404e",
            padding=7,
        )
        style.map(
            "AppInstaller.TCombobox",
            fieldbackground=[("readonly", "#26252d")],
            foreground=[("readonly", "#f2f0f7")],
        )
        style.configure(
            "AppInstaller.Horizontal.TProgressbar",
            troughcolor="#292730",
            background="#8d7ce8",
            bordercolor="#292730",
            lightcolor="#8d7ce8",
            darkcolor="#8d7ce8",
        )
        style.configure(
            "AppInstaller.Vertical.TScrollbar",
            troughcolor="#202026",
            background="#494653",
            bordercolor="#202026",
            lightcolor="#494653",
            darkcolor="#494653",
            arrowcolor="#aaa5b7",
        )

        self.root.configure(bg="#1d1d1d")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        shell = tk.Frame(self.root, bg="#1d1d1d")
        shell.grid(row=0, column=0, sticky="nsew")
        shell.columnconfigure(1, weight=1)
        shell.rowconfigure(0, weight=1)

        sidebar = tk.Frame(shell, bg="#252525", width=210, padx=20, pady=24)
        sidebar.grid(row=0, column=0, sticky="ns")
        sidebar.grid_propagate(False)
        sidebar.columnconfigure(1, weight=1)
        sidebar.rowconfigure(5, weight=1)
        brand_icon = tk.Canvas(
            sidebar, width=34, height=34, bg="#252525", highlightthickness=0
        )
        brand_icon.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 10))
        self._draw_brand_icon(brand_icon)
        tk.Label(
            sidebar, text="AppInstaller", bg="#252525", fg="#f2f0f7",
            font=("TkDefaultFont", 14, "bold"),
        ).grid(row=0, column=1, sticky="sw")
        tk.Label(
            sidebar, text="Local package installer", bg="#252525", fg="#a6a4ac",
            font=("TkDefaultFont", 9),
        ).grid(row=1, column=1, sticky="nw", pady=(3, 0))

        tk.Frame(sidebar, bg="#3a393c", height=1).grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(28, 16)
        )
        self._make_button(sidebar, "⌂   Home", lambda: None, primary=True).grid(
            row=3, column=0, columnspan=2, sticky="ew"
        )
        tk.Label(
            sidebar,
            text="INSTALL SCRIPTS\ninstall.sh\nrun.sh\nsetup.sh",
            justify="left",
            bg="#252525",
            fg="#a6a4ac",
            font=("TkDefaultFont", 9),
            padx=10,
            pady=16,
        ).grid(row=4, column=0, columnspan=2, sticky="nw")
        tk.Label(
            sidebar,
            text="Only run software you trust.",
            wraplength=160,
            justify="left",
            bg="#252525",
            fg="#85838a",
            font=("TkDefaultFont", 9),
        ).grid(row=6, column=0, columnspan=2, sticky="sw", pady=(0, 4))

        content = tk.Frame(shell, bg="#1d1d1d", padx=56, pady=36)
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(6, weight=1)
        tk.Label(
            content, text="Home", bg="#1d1d1d", fg="#f3f1f6",
            font=("TkDefaultFont", 22, "bold"),
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            content, text="Extract and install a local application",
            bg="#1d1d1d", fg="#aaa7b0", font=("TkDefaultFont", 10),
        ).grid(row=1, column=0, sticky="w", pady=(3, 18))

        self.archive_area = tk.Canvas(
            content,
            height=230,
            bg="#1d1d1d",
            highlightthickness=0,
            cursor="hand2",
        )
        self.archive_area.grid(row=2, column=0, sticky="ew")
        self.archive_area.bind("<Configure>", self._draw_archive_area)
        self.archive_area.bind("<Button-1>", lambda _event: self._browse_archive())

        tk.Label(
            content, text="Extract location", bg="#1d1d1d", fg="#e9e7ed",
            font=("TkDefaultFont", 10, "bold"),
        ).grid(row=3, column=0, sticky="w", pady=(20, 7))
        location_row = tk.Frame(content, bg="#1d1d1d")
        location_row.grid(row=4, column=0, sticky="ew")
        location_row.columnconfigure(0, weight=1)
        self.destination_entry = tk.Entry(
            location_row,
            textvariable=self.destination,
            bg="#26252d",
            fg="#e6e3eb",
            insertbackground="#c6baff",
            relief="flat",
            highlightthickness=1,
            highlightbackground="#393740",
            highlightcolor="#7166a8",
            font=("TkDefaultFont", 10),
        )
        self.destination_entry.grid(row=0, column=0, sticky="ew", ipady=9)
        self._make_button(
            location_row, "Choose folder", self._browse_destination
        ).grid(row=0, column=1, padx=(8, 0))
        self.extract_button = self._make_button(
            location_row, "Extract archive", self._extract, primary=True
        )
        self.extract_button.grid(row=0, column=2, padx=(8, 0))

        script_row = tk.Frame(content, bg="#1d1d1d")
        script_row.grid(row=5, column=0, sticky="ew", pady=(20, 18))
        script_row.columnconfigure(1, weight=1)
        tk.Label(
            script_row, text="INSTALL SCRIPT", bg="#1d1d1d", fg="#aaa7b0",
            font=("TkDefaultFont", 9, "bold"),
        ).grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.script_select = ttk.Combobox(
            script_row,
            state="disabled",
            values=(),
            style="AppInstaller.TCombobox",
            font=("TkDefaultFont", 10),
        )
        self.script_select.grid(row=0, column=1, sticky="ew")
        self.run_button = self._make_button(
            script_row, "Run script", self._run_script, primary=True
        )
        self._set_run_enabled(False)
        self.run_button.grid(row=0, column=2, padx=(8, 0))

        output_frame = tk.Frame(content, bg="#1d1d1d")
        output_frame.grid(row=6, column=0, sticky="nsew", pady=(4, 0))
        output_frame.rowconfigure(2, weight=1)
        output_frame.columnconfigure(0, weight=1)
        status_row = tk.Frame(output_frame, bg="#1d1d1d")
        status_row.grid(row=0, column=0, sticky="ew")
        tk.Label(
            status_row, text="Activity", bg="#1d1d1d", fg="#e9e7ed",
            font=("TkDefaultFont", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            status_row, textvariable=self.status, bg="#1d1d1d", fg="#aaa7b0",
            font=("TkDefaultFont", 10), anchor="w",
        ).pack(side="left", padx=(12, 0), fill="x", expand=True)
        self.progress = ttk.Progressbar(
            output_frame, mode="indeterminate",
            style="AppInstaller.Horizontal.TProgressbar",
        )
        self.progress.grid(row=1, column=0, sticky="ew", pady=(8, 8))
        self.progress.grid_remove()
        self.output_scrollbar = ttk.Scrollbar(
            output_frame, orient="vertical", style="AppInstaller.Vertical.TScrollbar"
        )
        self.output = tk.Text(
            output_frame,
            wrap=tk.WORD,
            height=5,
            state="disabled",
            bg="#1d1d1d",
            fg="#c8c5ce",
            insertbackground="#b7aaff",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=("TkFixedFont", 9),
            padx=8,
            pady=7,
            yscrollcommand=self._update_output_scrollbar,
        )
        self.output_scrollbar.configure(command=self.output.yview)
        self.output.grid(row=2, column=0, sticky="nsew")
        self.output_scrollbar.grid(row=2, column=1, sticky="ns")
        self.output_scrollbar.grid_remove()

        tk.Label(
            content,
            text="Installer scripts run as your current user.",
            bg="#1d1d1d",
            fg="#77747c",
            font=("TkDefaultFont", 9),
        ).grid(row=7, column=0, sticky="w", pady=(16, 0))

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        command: Any,
        primary: bool = False,
    ) -> tk.Button:
        background, foreground = (
            ("#7869dc", "#ffffff") if primary else ("#34313f", "#e7e4ed")
        )
        active = "#8c7dea" if primary else "#41404a"
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=background,
            fg=foreground,
            activebackground=active,
            activeforeground=foreground,
            disabledforeground="#8b8791",
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=14,
            pady=8,
            font=("TkDefaultFont", 9, "bold"),
            cursor="hand2",
        )

    def _update_output_scrollbar(self, first: str, last: str) -> None:
        self.output_scrollbar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            self.output_scrollbar.grid_remove()
        else:
            self.output_scrollbar.grid()

    def _set_run_enabled(self, enabled: bool) -> None:
        self.run_button.configure(
            state="normal" if enabled else "disabled",
            bg="#7869dc" if enabled else "#3b3747",
            activebackground="#8c7dea" if enabled else "#3b3747",
        )

    def _draw_brand_icon(self, canvas: tk.Canvas) -> None:
        canvas.create_oval(2, 2, 32, 32, fill="#453e69", outline="")
        canvas.create_oval(7, 7, 27, 27, fill="#8979e3", outline="")
        canvas.create_polygon(
            12, 17, 17, 11, 23, 17, 17, 23,
            fill="#f4f0ff", outline="",
        )

    def _draw_archive_area(self, _event: tk.Event | None = None) -> None:
        if not hasattr(self, "archive_area"):
            return
        canvas = self.archive_area
        canvas.delete("all")
        width = max(canvas.winfo_width(), 2)
        height = max(canvas.winfo_height(), 2)
        radius = 20
        canvas.create_polygon(
            radius, 1, width - radius, 1, width - 1, 1, width - 1, radius,
            width - 1, height - radius, width - 1, height - 1,
            width - radius, height - 1, radius, height - 1, 1, height - 1,
            1, height - radius, 1, radius, 1, 1,
            smooth=True,
            splinesteps=16,
            fill="#292730",
            outline="#3d3948",
            width=1,
        )
        center = width // 2
        icon_y = height // 2 - 36
        canvas.create_oval(
            center - 30, icon_y - 30, center + 30, icon_y + 30,
            fill="#3a354e", outline="",
        )
        canvas.create_polygon(
            center, icon_y - 14, center - 11, icon_y - 2, center - 4, icon_y - 2,
            center - 4, icon_y + 8, center + 4, icon_y + 8, center + 4, icon_y - 2,
            center + 11, icon_y - 2, fill="#9b8beb", outline="",
        )
        canvas.create_rectangle(
            center - 11, icon_y + 12, center + 11, icon_y + 16,
            fill="#9b8beb", outline="",
        )
        selected = self.archive_path.get()
        title = Path(selected).name if selected else "Choose a .tar.gz archive"
        subtitle = (
            "Click to choose a different archive"
            if selected
            else "Select an archive from your computer to get started"
        )
        canvas.create_text(
            center, icon_y + 58, text=title, fill="#f1eff5",
            font=("TkDefaultFont", 12, "bold"), width=width - 72,
        )
        canvas.create_text(
            center, icon_y + 84, text=subtitle, fill="#aaa6b4",
            font=("TkDefaultFont", 10), width=width - 72,
        )

    def _browse_archive(self) -> None:
        selected = filedialog.askopenfilename(
            title="Choose a .tar.gz archive",
            filetypes=[("Tar GZip archives", "*.tar.gz"), ("All files", "*")],
        )
        if selected:
            self.archive_path.set(selected)
            self._draw_archive_area()
            self.scripts = []
            self.script_select.configure(values=(), state="disabled")
            self._set_run_enabled(False)

    def _browse_destination(self) -> None:
        selected = filedialog.askdirectory(
            title="Choose the parent folder for extraction",
            initialdir=str(Path(self.destination.get()).expanduser()),
            mustexist=False,
        )
        if selected:
            self.destination.set(selected)

    def _extract(self) -> None:
        archive = Path(self.archive_path.get()).expanduser()
        destination = Path(self.destination.get()).expanduser()
        if not archive.is_file():
            messagebox.showerror("Archive not found", "Choose an existing archive file.")
            return
        if not archive.name.lower().endswith(".tar.gz"):
            messagebox.showerror("Unsupported archive", "Choose a .tar.gz archive.")
            return
        if not destination.is_absolute():
            messagebox.showerror("Invalid destination", "Choose an absolute folder path.")
            return
        self._set_busy(True)
        self._clear_output()
        self.status.set("Extracting archive…")
        self.scripts = []
        self.extracted_dir = None
        self.script_select.configure(values=(), state="disabled")
        self._set_run_enabled(False)
        thread = threading.Thread(
            target=self._extract_worker,
            args=(archive, destination),
            daemon=True,
        )
        thread.start()

    def _extract_worker(self, archive: Path, destination: Path) -> None:
        try:
            extracted_dir, scripts = extract_archive(archive, destination, archive.name)
        except (OSError, tarfile.TarError, ValueError) as error:
            self.events.put(("extract_error", str(error)))
        else:
            self.events.put(("extract_done", (extracted_dir, scripts)))

    def _run_script(self) -> None:
        if self.extracted_dir is None or self.run_active:
            return
        script = self.script_select.get()
        if script not in self.scripts:
            messagebox.showerror("No script selected", "Choose an install script first.")
            return
        if not messagebox.askyesno(
            "Run installer script?",
            f"Run {script} from the extracted archive?\n\n"
            "This executes the script as your current user. Only continue if you trust it.",
        ):
            return

        script_path = self.extracted_dir.joinpath(*PurePosixPath(script).parts)
        if not script_path.is_file():
            messagebox.showerror("Script unavailable", "The selected script no longer exists.")
            return
        try:
            process = subprocess.Popen(
                ["/bin/bash", str(script_path)],
                cwd=script_path.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as error:
            messagebox.showerror("Unable to run script", str(error))
            return

        self.run_active = True
        self._set_run_enabled(False)
        self.progress.grid()
        self.progress.start(12)
        self.status.set(f"Running {script}…")
        self._clear_output()
        threading.Thread(
            target=self._run_worker, args=(process,), daemon=True
        ).start()

    def _run_worker(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is not None:
            for line in process.stdout:
                self.events.put(("output", line))
            process.stdout.close()
        self.events.put(("run_done", process.wait()))

    def _process_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "extract_done":
                    self.extracted_dir, self.scripts = payload
                    self._set_busy(False)
                    if self.scripts:
                        self.script_select.configure(
                            values=self.scripts, state="readonly"
                        )
                        self.script_select.current(0)
                        self._set_run_enabled(True)
                        self.status.set(
                            f"Extracted to {self.extracted_dir}. Select a script to continue."
                        )
                    else:
                        self.status.set(
                            f"Extracted to {self.extracted_dir}, but no install.sh, "
                            "run.sh, or setup.sh was found."
                        )
                elif event == "extract_error":
                    self._set_busy(False)
                    self.status.set("Extraction failed.")
                    messagebox.showerror("Extraction failed", payload)
                elif event == "output":
                    self._append_output(payload)
                elif event == "run_done":
                    self.run_active = False
                    self._set_run_enabled(True)
                    self.progress.stop()
                    self.progress.grid_remove()
                    if payload == 0:
                        self.status.set("Script completed successfully.")
                    else:
                        self.status.set(f"Script exited with status {payload}.")
        except queue.Empty:
            pass
        self.root.after(100, self._process_events)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.extract_button.configure(state="disabled" if busy else "normal")
        if busy:
            self.progress.grid()
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.grid_remove()

    def _clear_output(self) -> None:
        self.output.configure(state="normal")
        self.output.delete("1.0", tk.END)
        self.output.configure(state="disabled")

    def _append_output(self, text: str) -> None:
        self.output.configure(state="normal")
        self.output.insert(tk.END, text)
        self.output.see(tk.END)
        self.output.configure(state="disabled")

    def _on_close(self) -> None:
        if self.run_active:
            messagebox.showinfo(
                "Installer is running",
                "Wait for the installer script to finish before closing this window.",
            )
            return
        self.root.destroy()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} for .tar.gz archives")
    integration = parser.add_mutually_exclusive_group()
    integration.add_argument(
        "--install-desktop-integration",
        action="store_true",
        help="add this app to your desktop's Open With menu for .tar.gz files",
    )
    integration.add_argument(
        "--uninstall-desktop-integration",
        action="store_true",
        help="remove this app from your desktop's Open With menu",
    )
    parser.add_argument("archive", nargs="?", type=Path, help="archive to open")
    args = parser.parse_args(argv)

    if args.install_desktop_integration:
        print(f"Installed desktop integration: {install_desktop_integration()}")
        return
    if args.uninstall_desktop_integration:
        print(f"Removed desktop integration: {uninstall_desktop_integration()}")
        return

    root = tk.Tk()
    ArchiveInstaller(root, args.archive.expanduser().resolve() if args.archive else None)
    root.mainloop()


if __name__ == "__main__":
    main()
