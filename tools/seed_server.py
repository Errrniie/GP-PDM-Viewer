r"""Fill a LOCAL pdm-backend with demo parts for the PDM Viewer (developer tooling).

Start AJ's backend on 127.0.0.1 with a scratch database and a registered login (the add-in
repo's ``tools\\local_server.ps1`` does this), then seed it:

    .venv\\Scripts\\python.exe tools\\seed_server.py --url http://127.0.0.1:8000

This is the only code in the repository that POSTs. It refuses every address that is not
this PC (127.0.0.1, localhost, ::1), so it can never write to the live vault, and it
refuses to run when project GB4 already has parts.

WARNING: the native files it uploads are PLACEHOLDERS (a few bytes of text, not SolidWorks
files). Never use a seeded server for a SolidWorks / add-in test: SolidWorks cannot open them.

Creates, with OCP-built STEP files whose product names are the part file names
(``GB4-MEC-0001_Base-plate``, the same for every version):

* Pan base: "Base plate" (red box, 2 versions, different geometry) and
  "Pivot pin" (blue cylinder);
* Tilt mechanism: "Tilt plate" (green plate, checked in, then checked out again
  by the user, so it is locked and has a version) and "Tilt sub-assembly" (ASM
  holding the plate);
* Laser mount: "Laser bracket", created but never checked in (locked, no version);
* Pan base: "Pan assembly" (ASM: base plate, two pins, the sub-assembly).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_PY = PROJECT_ROOT / "tests" / "fixtures" / "make_fixtures.py"
PLACEHOLDER_NATIVE = b"placeholder native file (seed_server.py)\n"
PROJECT = "GB4"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _load_fixture_helpers():
    spec = importlib.util.spec_from_file_location("make_fixtures", FIXTURES_PY)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("make_fixtures", module)
    # No __pycache__ in tests/fixtures: that folder is also the tests' sample repository.
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


# ---------------------------------------------------------------- HTTP (local server only)
class LocalClient:
    def __init__(self, base_url: str) -> None:
        if (urllib.parse.urlsplit(base_url).hostname or "") not in LOCAL_HOSTS:
            raise SystemExit(f"Refusing {base_url}: this tool only writes to a server on this PC (127.0.0.1).")
        self._base = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _send(self, method: str, path: str, body: bytes | None = None,
              content_type: str | None = None, params: str = "") -> Any:
        headers = {"Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self._base + path + params, data=body,
                                         method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            raise SystemExit(f"{method} {path} -> {exc.code}: {text}") from None
        except urllib.error.URLError as exc:
            raise SystemExit(f"Cannot reach {self._base}: {exc.reason}") from None

    def get(self, path: str, params: str = "") -> Any:
        return self._send("GET", path, params=params)

    def post_json(self, path: str, payload: dict[str, Any]) -> Any:
        return self._send("POST", path, json.dumps(payload).encode("utf-8"), "application/json")

    def post(self, path: str) -> Any:
        return self._send("POST", path, b"", "application/json")

    def checkin(self, key: str, stem: str, version: int, native: bytes, step: bytes, comment: str,
                children: list[dict[str, Any]] | None = None) -> Any:
        boundary = "----seed" + uuid.uuid4().hex
        parts: list[bytes] = []

        def field(name: str, value: str) -> None:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                         .encode() + value.encode("utf-8") + b"\r\n")

        def file(name: str, filename: str, data: bytes) -> None:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                         f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
                         .encode() + data + b"\r\n")

        file("native", f"{stem}.SLDPRT", native)
        file("step", f"{stem}.step", step)
        field("version", str(version))
        field("comment", comment)
        if children is not None:
            field("children", json.dumps(children))
        parts.append(f"--{boundary}--\r\n".encode())
        return self._send("POST", f"/parts/{key}/checkin", b"".join(parts),
                          f"multipart/form-data; boundary={boundary}")


def file_stem(key: str, description: str) -> str:
    """``GB4-MEC-0001`` + "Base plate" -> ``GB4-MEC-0001_Base-plate`` (the server's file name)."""
    return f"{key}_{re.sub(r'[^A-Za-z0-9]+', '-', description).strip('-')}"


# ---------------------------------------------------------------- STEP building
def _build_steps(mf, work: Path, names: dict[str, str]) -> dict[str, bytes]:
    """Build every STEP once; returns {name: bytes}. Product names are the part file names
    (``names``: base, pin, plate, subasm, top)."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    steps: dict[str, bytes] = {}

    def single(key: str, name_key: str, shape, rgb) -> None:
        path = work / f"{key}.step"
        mf.write_single_part(shape, names[name_key], path, rgb)
        steps[key] = path.read_bytes()

    single("base_v1", "base", mf.make_box_part(), mf.RED)
    # Version 2 of the base plate: a taller, wider box (different geometry and bytes).
    path = work / "base_v2.step"
    mf.write_single_part(BRepPrimAPI_MakeBox(60.0, 30.0, 25.0).Shape(), names["base"], path, mf.RED)
    steps["base_v2"] = path.read_bytes()
    single("pin", "pin", mf.make_cylinder_part(), mf.BLUE)
    single("plate", "plate", mf.make_plate_part(), mf.GREEN)

    def sub_assembly(shape_tool, doc):
        plate = shape_tool.AddShape(mf.make_plate_part(), False)
        mf.set_name(plate, names["plate"])
        mf.set_color(doc, plate, mf.GREEN)
        sub = shape_tool.NewShape()
        mf.set_name(sub, names["subasm"])
        comp = shape_tool.AddComponent(sub, plate, mf.translation())
        mf.set_name(comp, names["plate"] + "-1")
        return sub

    doc = mf.new_xcaf_document()
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    sub_assembly(tool, doc)
    tool.UpdateAssemblies()
    path = work / "subasm.step"
    mf.write_step(doc, path)
    steps["subasm"] = path.read_bytes()

    doc = mf.new_xcaf_document()
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    base = tool.AddShape(mf.make_box_part(), False)
    mf.set_name(base, names["base"])  # the assembly uses base plate version 0001
    mf.set_color(doc, base, mf.RED)
    pin = tool.AddShape(mf.make_cylinder_part(), False)
    mf.set_name(pin, names["pin"])
    mf.set_color(doc, pin, mf.BLUE)
    sub = sub_assembly(tool, doc)
    top = tool.NewShape()
    mf.set_name(top, names["top"])
    for ref, loc, inst in (
        (base, mf.translation(), names["base"] + "-1"),
        (pin, mf.translation(x=70.0), names["pin"] + "-1"),
        (pin, mf.translation(x=100.0), names["pin"] + "-2"),
        (sub, mf.translation(y=60.0), names["subasm"] + "-1"),
    ):
        mf.set_name(tool.AddComponent(top, ref, loc), inst)
    tool.UpdateAssemblies()
    path = work / "top.step"
    mf.write_step(doc, path)
    steps["top"] = path.read_bytes()
    return steps


# ---------------------------------------------------------------- seeding
def seed(url: str, work_dir: Path | None = None) -> dict[str, Any]:
    """Seed the local server at ``url``; returns ``{"keys": {name: key}, "versions": {key: n}, "login": ...}``.

    Names: base, pin, plate, subasm, laser, top. ``work_dir`` receives the STEP
    files while they are built (default: a folder next to this script, removed after).
    """
    client = LocalClient(url)
    me = client.get("/me")
    existing = client.get("/parts", "?project=" + PROJECT)
    if existing:
        raise SystemExit(
            f"Project {PROJECT} already has {len(existing)} part(s). To start over, restart the local "
            "server with an empty database (local_server.ps1 -Reset).")
    mf = _load_fixture_helpers()
    own_dir = work_dir is None
    work = Path(work_dir) if work_dir else Path(__file__).resolve().parent / ".seed_work"
    work.mkdir(parents=True, exist_ok=True)
    try:
        specs = {
            "base": ("Pan base", "MEC", "part", "Base plate"),
            "pin": ("Pan base", "MEC", "part", "Pivot pin"),
            "plate": ("Tilt mechanism", "MEC", "part", "Tilt plate"),
            "subasm": ("Tilt mechanism", "ASM", "assembly", "Tilt sub-assembly"),
            "laser": ("Laser mount", "MEC", "part", "Laser bracket"),
            "top": ("Pan base", "ASM", "assembly", "Pan assembly"),
        }
        keys: dict[str, str] = {}
        for name, (sub, category, kind, description) in specs.items():
            made = client.post_json("/parts", {
                "project": PROJECT, "subassembly": sub, "category": category,
                "kind": kind, "description": description})
            keys[name] = made["key"]  # <PROJECT>-<CAT>-<SERIAL>, issued by the server
        names = {name: file_stem(keys[name], spec[3]) for name, spec in specs.items()}
        steps = _build_steps(mf, work, names)

        def push(name: str, version: int, step_key: str, comment: str,
                 children: list[dict[str, Any]] | None = None) -> None:
            key = keys[name]
            done = client.checkin(key, names[name], version, PLACEHOLDER_NATIVE + comment.encode(), steps[step_key],
                                  comment, children)
            if done["version"] != version or done["file_name"] != names[name]:
                raise SystemExit(f"Unexpected check-in answer for {key}: {done}")

        # The creator holds the lock after POST /parts: no check-out before the first check-in.
        push("base", 1, "base_v1", "First version")
        client.post(f"/parts/{keys['base']}/checkout")
        push("base", 2, "base_v2", "Taller and wider")
        push("pin", 1, "pin", "First version")
        push("plate", 1, "plate", "First version")
        client.post(f"/parts/{keys['plate']}/checkout")  # locked again, with a version
        push("subasm", 1, "subasm", "Sub-assembly with the tilt plate",
             [{"child": keys["plate"], "version": 1, "quantity": 1}])
        push("top", 1, "top", "Pan assembly", [
            {"child": keys["base"], "version": 1, "quantity": 1},  # uses 0001 (latest is 0002)
            {"child": keys["pin"], "version": 1, "quantity": 2},
            {"child": keys["subasm"], "version": 1, "quantity": 1},
        ])
        # "laser" stays created and never checked in.
        versions = {}
        for name, key in keys.items():
            versions[key] = client.get(f"/parts/{key}")["latest_version"]
        return {"keys": keys, "versions": versions, "login": me.get("login")}
    finally:
        if own_dir:
            shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a local pdm-backend with demo parts (developer tooling)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="local server base URL")
    parser.add_argument("--work-dir", type=Path, default=None, help="scratch folder for the STEP files")
    args = parser.parse_args()
    result = seed(args.url, args.work_dir)
    print(f"Seeded {args.url} as {result['login']}:")
    for name, key in result["keys"].items():
        version = result["versions"][key]
        print(f"  {name:7} {key}  " + (f"latest version {version:04d}" if version else "no version"))
    print("The native files are placeholders: do not use this server for a SolidWorks test.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
