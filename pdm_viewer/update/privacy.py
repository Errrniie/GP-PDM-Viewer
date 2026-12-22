"""Stops a release that would make private details public (tools/publish.py). Everything in it is public."""

from __future__ import annotations

import marshal
import re
from pathlib import Path

ADDRESS = re.compile(
    rb"[a-z0-9-]+\.tail[0-9a-f]{4,}\b"  # a machine on a tailnet: name.tail12ab.ts.net
    rb"|[a-z0-9][a-z0-9-]*\.[a-z0-9-]+\.ts\.net"
    rb"|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"  # Tailscale addresses
    rb"|tskey-[a-z0-9-]+",  # Tailscale keys
    re.I,
)
ALLOWED = {b"100.64.0.0", b"100.64.0.1"}
"""The address range in general, and the made-up address of the agent's practice mode."""
BAD_NAMES = re.compile(
    r"(^|/)(\.env.*|.*\.env|.*\.(pem|key|pfx|pdb|log)|settings\.json|agent-settings\.json|log\.txt|hosts\.yml)$", re.I
)
OWN_PARTS = ("addin/", "agent/", "_internal/pdm_viewer/")
"""Our own files: searched whole. Of the libraries only the small text files are."""
TEXT = (".json", ".txt", ".ini", ".cfg", ".toml", ".yml", ".yaml", ".xml", ".config", ".svg", ".bat", ".ps1", ".md")


def addresses_in(data: bytes) -> set[str]:
    # .NET keeps strings as UTF-16: dropping the zero bytes makes them readable too.
    found = {m.group().lower() for text in (data, data.replace(b"\0", b"")) for m in ADDRESS.finditer(text)}
    return {f.decode("ascii") for f in found - ALLOWED}


def check_app(app: Path) -> list[str]:
    """Problems in the app folder, one line each; [] when it may be published."""
    problems = []
    for path in sorted(p for p in app.rglob("*") if p.is_file()):
        name = path.relative_to(app).as_posix()
        if BAD_NAMES.search(name):
            problems.append(f"{name}: private or development file")
        elif name.startswith(OWN_PARTS) or path.suffix.lower() in TEXT:
            problems += [f"{name}: {found}" for found in sorted(addresses_in(path.read_bytes()))]
    for exe in sorted(app.glob("*.exe")):
        problems += _check_python_code(exe)
    return problems


def _check_python_code(exe: Path) -> list[str]:
    """Our Python modules are compressed inside the exe: unpack them first."""
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    modules = archive.open_embedded_archive(next(n for n in archive.toc if n.endswith(".pyz")))
    names = [n for n in modules.toc if n.split(".")[0] == "pdm_viewer"]
    if not names:
        return [f"{exe.name}: its code could not be read"]
    problems = []
    for name in names:
        code = modules.extract(name)
        problems += [f"{exe.name} ({name}): {f}" for f in sorted(addresses_in(marshal.dumps(code) if code else b""))]
    return problems
