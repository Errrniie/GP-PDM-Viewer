"""Build a new version and publish it, so installed copies offer the update (docs/UPDATES.md).

    publish.bat 0.2.0 "What changed"
    publish.bat 0.2.0 "What changed" --local         build and package only; nothing goes online
    publish.bat 0.2.0 "What changed" --viewer-only   without the SolidWorks add-in and agent

Sets ``__version__``, builds and smoke-tests the viewer, builds the add-in and the session agent from
their own repository (set GOOSEPDM_ADDIN_REPO when it is not in the usual place), checks that no private
address or file is inside, writes ``dist\\release-<version>\\`` and creates
the GitHub release with the GitHub CLI (``gh``). The release goes live only after both files are up.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pdm_viewer  # noqa: E402
from pdm_viewer.update import ADDIN_DIR, ADDIN_DLL, AGENT_DIR, AGENT_EXE, MANIFEST_NAME  # noqa: E402
from pdm_viewer.update.client import parse_version  # noqa: E402
from pdm_viewer.update.package import make_release  # noqa: E402
from pdm_viewer.update.privacy import check_app  # noqa: E402

INIT = ROOT / "pdm_viewer" / "__init__.py"
VERSION_INFO = ROOT / "packaging" / "version_info.txt"
APP = ROOT / "dist" / "PDMViewer"
ADDIN_REPO = Path(
    os.environ.get("GOOSEPDM_ADDIN_REPO") or Path.home() / "source" / "repos" / "Errrniie" / "GP-Solidworks-SDM"
)
VSWHERE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"
INTEROP = ("sldworks", "swconst", "swpublished")


def fail(message: str) -> None:
    raise SystemExit(f"\nNOT PUBLISHED: {message}")


def find_gh() -> str:
    found = shutil.which("gh")
    standard = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GitHub CLI" / "gh.exe"
    return found or (str(standard) if standard.is_file() else "")


def check_github(gh: str, repo: str, tag: str) -> None:
    """Everything that can be wrong online is checked before the long build."""
    if not repo:
        fail('set UPDATE_REPO = "owner/name" in pdm_viewer/__init__.py first (docs/UPDATES.md).')
    if not gh:
        fail("the GitHub CLI is not installed. Run: winget install GitHub.cli")
    if subprocess.run([gh, "auth", "status", "--hostname", "github.com"], capture_output=True).returncode:
        fail("you are not signed in to GitHub. Run: gh auth login")
    view = [gh, "repo", "view", repo, "--json", "visibility", "--jq", ".visibility"]
    seen = subprocess.run(view, capture_output=True, text=True)
    if seen.returncode:
        fail(f"cannot open the GitHub repository {repo}: {seen.stderr.strip()}")
    if seen.stdout.strip() != "PUBLIC":
        fail(f"{repo} is not public, so installed copies could not download from it.")
    if not subprocess.run([gh, "release", "view", tag, "--repo", repo], capture_output=True).returncode:
        fail(f"{tag} is already published. Use a higher version number.")


def published_has_addin(repo: str) -> bool:
    """True when the newest release holds the add-in: a viewer-only one would remove it from every copy."""
    try:
        with urllib.request.urlopen(f"https://github.com/{repo}/releases/latest/download/{MANIFEST_NAME}", timeout=20) as r:
            return ADDIN_DLL.encode() in r.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # nothing published yet
            return False
        raise


def find_msbuild() -> str:
    if VSWHERE.is_file():
        query = [str(VSWHERE), "-latest", "-products", "*", "-requires", "Microsoft.Component.MSBuild",
                 "-find", r"MSBuild\**\Bin\MSBuild.exe"]
        found = subprocess.run(query, capture_output=True, text=True).stdout.split("\n")[0].strip()
        if found:
            return found
    fail("MSBuild (Visual Studio) was not found; it is needed for the SolidWorks add-in.")
    return ""


def build_addin(version: str, msbuild: str, app: Path) -> None:
    """Build the add-in and the agent, Release|x64, and copy them into ``app``.

    Works on a temporary copy: the version is stamped there, and the repository, its build output and the
    DLL that this PC's SolidWorks is registered to stay untouched.
    """
    with tempfile.TemporaryDirectory(prefix="goosepdm-") as tmp:
        source = Path(tmp)
        shutil.copy2(ADDIN_REPO / "Directory.Build.props", source)
        for name in (ADDIN_DIR, AGENT_DIR):
            shutil.copytree(ADDIN_REPO / name, source / name, ignore=shutil.ignore_patterns("bin", "obj"))
            info = source / name / "Properties" / "AssemblyInfo.cs"
            text = info.read_bytes().decode("utf-8-sig")
            if '[assembly: AssemblyVersion("1.0.0.0")]' not in text:
                # The registration in Windows names this version; a new one would need a new setup on every PC.
                raise RuntimeError(f"{name}: AssemblyVersion must stay 1.0.0.0")
            text, count = re.subn(r'AssemblyFileVersion\("[^"]*"\)', f'AssemblyFileVersion("{version}.0")', text)
            if count != 1:
                raise RuntimeError(f"{name}: no AssemblyFileVersion in {info.name}")
            info.write_text(text, encoding="utf-8-sig")
        for name, project in ((ADDIN_DIR, "GoosePdm.csproj"), (AGENT_DIR, "GoosePdm.Agent.csproj")):
            subprocess.run(
                [msbuild, str(source / name / project), "-p:Configuration=Release", "-p:Platform=x64",
                 "-p:DebugType=none", "-p:DebugSymbols=false", "-v:minimal", "-nologo"], check=True)
            shutil.rmtree(app / name, ignore_errors=True)
            (app / name).mkdir()
        built = source / ADDIN_DIR / "bin" / "x64" / "Release"
        for dll in ("GoosePdm.dll", *(f"SolidWorks.Interop.{n}.dll" for n in INTEROP)):
            shutil.copy2(built / dll, app / ADDIN_DIR)
        shutil.copy2(source / AGENT_DIR / "bin" / "x64" / "Release" / "GoosePdm.Agent.exe", app / AGENT_EXE)


def set_version(version: str) -> None:
    # bytes, so the file's line endings stay as they are
    text = INIT.read_bytes().decode("utf-8")
    text, count = re.subn(r'^__version__ = "[^"]*"', f'__version__ = "{version}"', text, count=1, flags=re.M)
    if count != 1:
        fail(f"no __version__ line in {INIT}")
    INIT.write_bytes(text.encode("utf-8"))
    info = VERSION_INFO.read_bytes().decode("utf-8")  # what Windows shows in the exe's properties
    info = re.sub(r"(filevers|prodvers)=\([^)]*\)", rf"\1=({', '.join(version.split('.'))}, 0)", info)
    info = re.sub(r"('(?:File|Product)Version', )'[^']*'", rf"\1'{version}'", info)
    VERSION_INFO.write_bytes(info.encode("utf-8"))


def build() -> None:
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "pdm_viewer.spec"], cwd=ROOT, check=True)
    with tempfile.TemporaryDirectory() as tmp:  # the smoke test must not touch the owner's settings
        env = dict(os.environ, PDM_VIEWER_CONFIG=str(Path(tmp) / "settings.json"))
        subprocess.run([str(APP / "PDMViewer-debug.exe"), "--smoke"], cwd=ROOT, env=env, check=True, timeout=180)


def main() -> int:
    parser = argparse.ArgumentParser(prog="publish", description="Build and publish a new version.")
    parser.add_argument("version", help="new version, for example 0.2.0")
    parser.add_argument("notes", help="what changed; shown in the update question")
    parser.add_argument("--local", action="store_true", help="build and package only; nothing goes online")
    parser.add_argument("--viewer-only", action="store_true", help="leave the SolidWorks add-in and the agent out")
    args = parser.parse_args()
    try:
        new, current = parse_version(args.version), parse_version(pdm_viewer.__version__)
    except ValueError as exc:
        fail(str(exc))
    if new < current:
        fail(f"{args.version} is lower than the current version {pdm_viewer.__version__}.")

    repo, tag, gh = pdm_viewer.UPDATE_REPO, f"v{args.version}", find_gh()
    if not args.local:
        check_github(gh, repo, tag)
        if args.viewer_only and published_has_addin(repo):
            fail("the published version has the SolidWorks add-in; --viewer-only would remove it from every copy.")
    msbuild = ""
    if not args.viewer_only:
        if not (ADDIN_REPO / ADDIN_DIR / "GoosePdm.csproj").is_file():
            fail(f"the add-in's repository is not at {ADDIN_REPO}. Set GOOSEPDM_ADDIN_REPO, or use --viewer-only.")
        msbuild = find_msbuild()

    previous = pdm_viewer.__version__
    set_version(args.version)
    try:
        build()
        if not args.viewer_only:
            build_addin(args.version, msbuild, APP)
        private = check_app(APP)
        if private:
            raise RuntimeError("private details in the app:\n  " + "\n  ".join(private))
        base_url = f"https://github.com/{repo}/releases/download/{tag}" if repo else ""
        out = ROOT / "dist" / f"release-{args.version}"
        package, manifest = make_release(APP, out, args.version, args.notes, base_url)
    except BaseException as exc:
        set_version(previous)
        if isinstance(exc, (subprocess.SubprocessError, OSError, RuntimeError)):
            fail(f"the build failed; the version is back at {previous}. {exc}")
        raise
    print(f"\nPackaged {package.name}: {package.stat().st_size / 1e6:.0f} MB in {out}")
    if args.local:
        print("Nothing was put online (--local).")
        return 0

    command = [gh, "release", "create", tag, str(package), str(manifest), "--repo", repo,
               "--title", f"PDM Viewer {args.version}", "--notes", args.notes, "--latest"]
    if subprocess.run(command).returncode:
        fail(f"the upload failed. Run the same command again; if it says {tag} exists, delete that draft on GitHub first.")
    print(f"\nPublished {args.version}. First-time download:")
    print(f"  https://github.com/{repo}/releases/latest")
    print("Remember to commit the new version number.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
