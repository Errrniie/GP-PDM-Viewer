"""Turn a built app folder into the two release files (see tools/publish.py)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from pdm_viewer.update import APP_EXE, FILE_LIST, MANIFEST_FORMAT, MANIFEST_NAME


def make_release(app: Path, out: Path, version: str, notes: str = "", base_url: str = "") -> tuple[Path, Path]:
    """Write ``PDMViewer-<version>.zip`` and ``manifest.json`` to ``out``; returns both paths.

    ``base_url``: folder URL the zip will be served from ("" = next to the manifest).
    """
    if not (app / APP_EXE).is_file():
        raise FileNotFoundError(app / APP_EXE)
    listing = app / FILE_LIST
    listing.parent.mkdir(parents=True, exist_ok=True)
    listing.touch()
    paths = sorted((p for p in app.rglob("*") if p.is_file()), key=lambda p: p.relative_to(app).as_posix())
    names = [p.relative_to(app).as_posix() for p in paths]
    listing.write_text(json.dumps(names, indent=0), encoding="utf-8")

    out.mkdir(parents=True, exist_ok=True)
    package = out / f"PDMViewer-{version}.zip"
    files = []
    with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, name in zip(paths, names, strict=True):
            zf.write(path, f"PDMViewer/{name}")
    with zipfile.ZipFile(package) as zf, package.open("rb") as raw:
        for path, name in zip(paths, names, strict=True):
            info = zf.getinfo(f"PDMViewer/{name}")
            raw.seek(info.header_offset + 26)  # the local header's own name / extra lengths
            name_len = int.from_bytes(raw.read(2), "little")
            extra_len = int.from_bytes(raw.read(2), "little")
            with path.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            files.append({
                "path": name,
                "size": info.file_size,
                "sha256": digest,
                "offset": info.header_offset + 30 + name_len + extra_len,
                "packed": info.compress_size,
                "deflated": info.compress_type == zipfile.ZIP_DEFLATED,
            })
    manifest = out / MANIFEST_NAME
    data = {
        "format": MANIFEST_FORMAT,
        "version": version,
        "notes": notes,
        "package": f"{base_url.rstrip('/')}/{package.name}" if base_url else package.name,
        "files": files,
    }
    manifest.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return package, manifest
