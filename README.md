# AppInstaller

AppInstaller is a desktop GUI for extracting `.tar.gz` application archives and
running an included `install.sh`, `run.sh`, or `setup.sh`.

## Run

Requires Python 3.10+, Tkinter, and Bash. It uses only Python's standard library.

```bash
python3 app_installer.py
```

The app opens a desktop window. Choose an archive and destination parent folder
(the default is `~/Applications`). The archive is extracted into a new folder
named after the archive; existing folders are never overwritten. Select a
discovered script and confirm before it runs. The script runs with `/bin/bash` as
your current user, without automatic administrator privileges. Keep the window
open until the install finishes.

## Add to the right-click "Open With" menu

Run this once from the project folder:

```bash
python3 app_installer.py --install-desktop-integration
```

The per-user desktop entry registers the app for `.tar.gz` archives without
changing your default archive handler. In your file manager, right-click an
archive and choose **Open With → AppInstaller**. The app preselects
and extracts that archive, then lets you choose a script and confirm before it
runs. To remove the menu entry, run:

```bash
python3 app_installer.py --uninstall-desktop-integration
```

Only select archives you trust. Install scripts can modify files accessible to
your user. Archive links and special files are rejected, and paths that could
escape the selected destination are blocked.

## Tests

```bash
python3 -m unittest discover -s tests
```
