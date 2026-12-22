r"""Generate the STEP test fixtures used across the test suite.

Run from the project root:
    .venv\Scripts\python.exe tests\fixtures\make_fixtures.py

Writes (into this directory):
    box.step                     single 50x30x20 mm box, product "GB4-PRT-0001"
    parts/GB4-PRT-0001.step      same box
    parts/GB4-PRT-0002.step      cylinder r=8 h=40, product "GB4-PRT-0002"
    parts/GB4-PRT-0003.step      20x20x5 plate with r=4 through-hole, product "GB4-PRT-0003"
    asm_demo.step                assembly "GB4-ASM-0001":
                                   GB4-PRT-0001 x1 at origin           (red)
                                   GB4-PRT-0002 x2 at x=70 and x=100   (blue)
                                   GB4-SUB-0001 at y=60, containing
                                     GB4-PRT-0003 x1 at origin        (green)

The generated .step files are tracked in git; re-run only if the fixtures
need to change, and update tests/test_fixtures.py accordingly.
"""

from __future__ import annotations

from pathlib import Path

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
from OCP.IFSelect import IFSelect_RetDone
from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor
from OCP.STEPCAFControl import STEPCAFControl_Writer
from OCP.STEPControl import STEPControl_StepModelType
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label
from OCP.TDocStd import TDocStd_Document
from OCP.TopLoc import TopLoc_Location
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Shape
from OCP.XCAFApp import XCAFApp_Application
from OCP.XCAFDoc import XCAFDoc_ColorType, XCAFDoc_DocumentTool

FIXTURES_DIR = Path(__file__).resolve().parent
PARTS_DIR = FIXTURES_DIR / "parts"

RED = (0.85, 0.15, 0.15)
BLUE = (0.15, 0.35, 0.85)
GREEN = (0.20, 0.70, 0.30)


# ---------------------------------------------------------------- geometry
def make_box_part() -> TopoDS_Shape:
    """GB4-PRT-0001: 50 x 30 x 20 mm box with a corner at the origin."""
    return BRepPrimAPI_MakeBox(50.0, 30.0, 20.0).Shape()


def make_cylinder_part() -> TopoDS_Shape:
    """GB4-PRT-0002: cylinder r=8 h=40 along +Z, axis through the origin."""
    return BRepPrimAPI_MakeCylinder(8.0, 40.0).Shape()


def make_plate_part() -> TopoDS_Shape:
    """GB4-PRT-0003: 20 x 20 x 5 mm plate with a centred r=4 through-hole."""
    plate = BRepPrimAPI_MakeBox(20.0, 20.0, 5.0).Shape()
    axis = gp_Ax2(gp_Pnt(10.0, 10.0, -1.0), gp_Dir(0.0, 0.0, 1.0))
    hole = BRepPrimAPI_MakeCylinder(axis, 4.0, 7.0).Shape()
    cut = BRepAlgoAPI_Cut(plate, hole)
    cut.Build()
    if not cut.IsDone():
        raise RuntimeError("boolean cut failed for GB4-PRT-0003")
    # The cut returns a compound; store the single solid so the part is a SOLID.
    explorer = TopExp_Explorer(cut.Shape(), TopAbs_SOLID)
    if not explorer.More():
        raise RuntimeError("boolean cut produced no solid for GB4-PRT-0003")
    return TopoDS.Solid_s(explorer.Current())


# ---------------------------------------------------------------- XCAF helpers
def new_xcaf_document() -> TDocStd_Document:
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    XCAFApp_Application.GetApplication_s().InitDocument(doc)
    return doc


def set_name(label: TDF_Label, name: str) -> None:
    TDataStd_Name.Set_s(label, TCollection_ExtendedString(name))


def translation(x: float = 0.0, y: float = 0.0, z: float = 0.0) -> TopLoc_Location:
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(x, y, z))
    return TopLoc_Location(trsf)


def set_color(doc: TDocStd_Document, label: TDF_Label, rgb: tuple[float, float, float]) -> None:
    color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
    color = Quantity_Color(rgb[0], rgb[1], rgb[2], Quantity_TypeOfColor.Quantity_TOC_RGB)
    color_tool.SetColor(label, color, XCAFDoc_ColorType.XCAFDoc_ColorGen)
    color_tool.SetColor(label, color, XCAFDoc_ColorType.XCAFDoc_ColorSurf)


def write_step(doc: TDocStd_Document, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = STEPCAFControl_Writer()
    writer.SetNameMode(True)
    writer.SetColorMode(True)
    if not writer.Transfer(doc, STEPControl_StepModelType.STEPControl_AsIs):
        raise RuntimeError(f"STEP transfer failed for {path}")
    status = writer.Write(str(path))
    if status != IFSelect_RetDone:
        raise RuntimeError(f"STEP write failed for {path}: {status}")
    try:
        shown: Path | str = path.relative_to(FIXTURES_DIR.parent.parent)
    except ValueError:  # written outside the project (tools/seed_server.py)
        shown = path
    print(f"wrote {shown}")


# ---------------------------------------------------------------- fixture files
def write_single_part(shape: TopoDS_Shape, product_name: str, path: Path,
                      rgb: tuple[float, float, float] | None = None) -> None:
    doc = new_xcaf_document()
    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    label = shape_tool.AddShape(shape, False)
    set_name(label, product_name)
    if rgb is not None:
        set_color(doc, label, rgb)
    write_step(doc, path)


def write_assembly(path: Path) -> None:
    doc = new_xcaf_document()
    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

    # Part (prototype) labels.
    prt1 = shape_tool.AddShape(make_box_part(), False)
    set_name(prt1, "GB4-PRT-0001")
    set_color(doc, prt1, RED)

    prt2 = shape_tool.AddShape(make_cylinder_part(), False)
    set_name(prt2, "GB4-PRT-0002")
    set_color(doc, prt2, BLUE)

    prt3 = shape_tool.AddShape(make_plate_part(), False)
    set_name(prt3, "GB4-PRT-0003")
    set_color(doc, prt3, GREEN)

    # Sub-assembly GB4-SUB-0001 containing one GB4-PRT-0003.
    sub = shape_tool.NewShape()
    set_name(sub, "GB4-SUB-0001")
    c = shape_tool.AddComponent(sub, prt3, translation())
    set_name(c, "GB4-PRT-0003-1")

    # Root assembly GB4-ASM-0001.
    asm = shape_tool.NewShape()
    set_name(asm, "GB4-ASM-0001")
    for ref, loc, inst in (
        (prt1, translation(), "GB4-PRT-0001-1"),
        (prt2, translation(x=70.0), "GB4-PRT-0002-1"),
        (prt2, translation(x=100.0), "GB4-PRT-0002-2"),
        (sub, translation(y=60.0), "GB4-SUB-0001-1"),
    ):
        comp = shape_tool.AddComponent(asm, ref, loc)
        set_name(comp, inst)

    shape_tool.UpdateAssemblies()
    write_step(doc, path)


def main() -> None:
    write_single_part(make_box_part(), "GB4-PRT-0001", FIXTURES_DIR / "box.step")
    write_single_part(make_box_part(), "GB4-PRT-0001", PARTS_DIR / "GB4-PRT-0001.step", RED)
    write_single_part(make_cylinder_part(), "GB4-PRT-0002", PARTS_DIR / "GB4-PRT-0002.step", BLUE)
    write_single_part(make_plate_part(), "GB4-PRT-0003", PARTS_DIR / "GB4-PRT-0003.step", GREEN)
    write_assembly(FIXTURES_DIR / "asm_demo.step")


if __name__ == "__main__":
    main()
