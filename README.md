# PDM Viewer

A Windows desktop viewer for STEP parts and assemblies. It opens a part for editing in **SolidWorks** or for printing
in **Bambu Studio** with one click, and keeps itself up to date.

Built with Python 3.13, PySide6 (Qt 6) and OpenCascade.

## Features

- **3D view** with SolidWorks-style mouse navigation, standard views, and perspective or orthographic projection
- **Assembly table** (project, category, ID, name) with search, hide, show, isolate and zoom to part
- **Section view**, reference planes, view cube and view selector (Space)
- **File browser** with thumbnails, for a folder of STEP files or a vault server with projects, parts and versions
- **Edit** in a running SolidWorks and **Print** in Bambu Studio, for one part or several selected parts at once
- **Fast reopening**: converted models are cached on your PC
- **Automatic updates** that download only the files that changed

## Install

1. Download the newest `PDMViewer-<version>.zip` from [Releases](https://github.com/Errrniie/GP-PDM-Viewer/releases).
   If none is listed yet, run it from source (below).
2. Extract it to a folder you own, such as Documents. Do not use Program Files.
3. Start `PDMViewer.exe`.

Windows may show "Windows protected your PC", because the app is not signed: choose *More info > Run anyway*.

The app looks for a new version when it starts and asks before installing it. You can also use
*Help > Check for Updates…*.

### SolidWorks add-in

Downloads that contain an `addin` folder include the Goose PDM add-in for SolidWorks. To switch it on, close
SolidWorks and choose *Help > Set Up SolidWorks Add-in…*. Windows asks for an administrator once. The add-in starts in
practice mode, which contacts no server. *Help > Remove SolidWorks Add-in…* takes it out again.

## Run from source

Needs Windows and Python 3.13. Double-click `launch.bat`; the first start creates `.venv` and installs the
requirements. From a terminal:

```bat
launch.bat [FILE] [--repo PATH | --server URL]
```

| Option | Meaning |
|---|---|
| `FILE` | STEP file to open at start |
| `--repo PATH` | Folder with STEP files, for this session only |
| `--server URL` | Vault server, for this session only, for example `http://127.0.0.1:8000` |

You can also drag a `.step` or `.stp` file onto the window.

## Develop

```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest
build.bat
```

`build.bat` creates `dist\PDMViewer\PDMViewer.exe`. Some tests open real windows; set `PDM_VIEWER_NO_REALWINDOW=1` to
skip them. Tests that need the vault server's code are skipped when it is not on the PC.

| Folder | Contents |
|---|---|
| `pdm_viewer/viewer` | 3D view |
| `pdm_viewer/ui` | Windows, panels and dialogs |
| `pdm_viewer/repository` | STEP folder and vault server access |
| `pdm_viewer/link` | Connection to the SolidWorks add-in |
| `pdm_viewer/update` | Automatic updates |
| `tests` | Tests |

## Privacy

Server addresses, logins and settings are stored only on each PC. Do not put them in code, issues or commits.
