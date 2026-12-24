"""The environment provides the OCP and PySide6 modules the app relies on."""

import importlib

import pytest

OCP_MODULES = [
    "OCP.STEPCAFControl",
    "OCP.STEPControl",
    "OCP.XCAFDoc",
    "OCP.XCAFApp",
    "OCP.TDocStd",
    "OCP.TDataStd",
    "OCP.V3d",
    "OCP.AIS",
    "OCP.WNT",
    "OCP.OpenGl",
    "OCP.Aspect",
    "OCP.Graphic3d",
    "OCP.BRepMesh",
    "OCP.GProp",
    "OCP.BRepGProp",
]


@pytest.mark.parametrize("module", OCP_MODULES)
def test_ocp_module_imports(module):
    importlib.import_module(module)


def test_key_ocp_classes():
    from OCP.OpenGl import OpenGl_GraphicDriver  # noqa: F401
    from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer  # noqa: F401
    from OCP.WNT import WNT_Window  # noqa: F401


def test_pyside6_imports():
    import PySide6
    from PySide6.QtWidgets import QApplication  # noqa: F401

    assert PySide6.__version__.startswith("6.")


def test_package_version():
    import pdm_viewer

    from pdm_viewer.update.client import parse_version

    assert parse_version(pdm_viewer.__version__) >= (0, 4, 0)


def test_interfaces_importable():
    from pdm_viewer.cad_editor.base import CadEditor  # noqa: F401
    from pdm_viewer.model import AssemblyNode, FileEntry  # noqa: F401
    from pdm_viewer.printing.base import PrintService  # noqa: F401
    from pdm_viewer.repository.base import Repository  # noqa: F401
