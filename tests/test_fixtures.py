"""The generated STEP fixtures have the structure later phases rely on."""

from __future__ import annotations

from pathlib import Path

import pytest
from OCP.BRepGProp import BRepGProp
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.STEPControl import STEPControl_Reader
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_LabelSequence
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.XCAFApp import XCAFApp_Application
from OCP.XCAFDoc import XCAFDoc_ColorType, XCAFDoc_DocumentTool, XCAFDoc_ShapeTool

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def read_xcaf(path: Path) -> TDocStd_Document:
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    XCAFApp_Application.GetApplication_s().InitDocument(doc)
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetColorMode(True)
    assert reader.ReadFile(str(path)) == IFSelect_RetDone
    assert reader.Transfer(doc)
    return doc


def label_name(label: TDF_Label) -> str:
    attr = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
        return attr.Get().ToExtString()
    return ""


def components(label: TDF_Label) -> list[TDF_Label]:
    seq = TDF_LabelSequence()
    XCAFDoc_ShapeTool.GetComponents_s(label, seq, False)
    return [seq.Value(i) for i in range(1, seq.Length() + 1)]


def referred(component: TDF_Label) -> TDF_Label:
    ref = TDF_Label()
    assert XCAFDoc_ShapeTool.GetReferredShape_s(component, ref)
    return ref


@pytest.fixture(scope="module")
def asm_doc() -> TDocStd_Document:
    return read_xcaf(FIXTURES_DIR / "asm_demo.step")


@pytest.fixture(scope="module")
def free_labels(asm_doc) -> list[TDF_Label]:
    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(asm_doc.Main())
    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)
    return [free.Value(i) for i in range(1, free.Length() + 1)]


@pytest.fixture(scope="module")
def root_label(free_labels) -> TDF_Label:
    return free_labels[0]


def test_fixture_files_exist(fixtures_dir):
    for rel in (
        "box.step",
        "asm_demo.step",
        "parts/GB4-PRT-0001.step",
        "parts/GB4-PRT-0002.step",
        "parts/GB4-PRT-0003.step",
    ):
        assert (fixtures_dir / rel).is_file(), rel


def test_exactly_one_free_shape(free_labels):
    assert len(free_labels) == 1


def test_root_is_named_assembly(root_label):
    assert label_name(root_label) == "GB4-ASM-0001"
    assert XCAFDoc_ShapeTool.IsAssembly_s(root_label)


def test_root_components(root_label):
    comps = components(root_label)
    assert len(comps) == 4
    names = sorted(label_name(referred(c)) for c in comps)
    assert names == ["GB4-PRT-0001", "GB4-PRT-0002", "GB4-PRT-0002", "GB4-SUB-0001"]


def test_sub_assembly(root_label):
    subs = [
        referred(c) for c in components(root_label) if label_name(referred(c)) == "GB4-SUB-0001"
    ]
    assert len(subs) == 1
    sub_comps = components(subs[0])
    assert len(sub_comps) == 1
    assert label_name(referred(sub_comps[0])) == "GB4-PRT-0003"


def test_repeated_instances_have_different_locations(root_label):
    comps = [c for c in components(root_label) if label_name(referred(c)) == "GB4-PRT-0002"]
    assert len(comps) == 2
    xs = sorted(
        XCAFDoc_ShapeTool.GetLocation_s(c).Transformation().TranslationPart().X() for c in comps
    )
    assert xs[0] != xs[1]
    assert xs == pytest.approx([70.0, 100.0])


def test_colors_present(asm_doc, root_label):
    color_tool = XCAFDoc_DocumentTool.ColorTool_s(asm_doc.Main())
    color_types = (
        XCAFDoc_ColorType.XCAFDoc_ColorGen,
        XCAFDoc_ColorType.XCAFDoc_ColorSurf,
        XCAFDoc_ColorType.XCAFDoc_ColorCurv,
    )
    colored = {
        label_name(referred(c))
        for c in components(root_label)
        if any(color_tool.IsSet(referred(c), t) for t in color_types)
    }
    assert len(colored) >= 2


def test_box_volume(fixtures_dir):
    reader = STEPControl_Reader()
    assert reader.ReadFile(str(fixtures_dir / "box.step")) == IFSelect_RetDone
    reader.TransferRoots()
    shape = reader.OneShape()
    solids = []
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        solids.append(explorer.Current())
        explorer.Next()
    assert len(solids) == 1
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(solids[0], props)
    assert props.Mass() == pytest.approx(30000.0, rel=1e-6)
