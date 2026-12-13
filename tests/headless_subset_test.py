"""Regression test for the heavy-dep-free import subset.

The Blender add-on ships mmgpy without bundling pyvista/vtk/scipy/matplotlib
wheels. This test pins the contract that ``import mmgpy`` plus access to the
headless public API does not pull any of those heavy deps into
``sys.modules``. The heavy deps load only on first access to the lazy names
exposed via the module's ``__getattr__``.

The import probes run in subprocesses because ``tests/conftest.py`` imports pyvista at
collection time, so any in-process check would observe it already loaded.
"""

from __future__ import annotations

import builtins
import subprocess
import sys
import textwrap
from importlib import import_module

import pytest

HEADLESS_PROBE = textwrap.dedent(
    """
    import sys

    import mmgpy

    # Touch the headless public API surface. Any name that should remain
    # available in the slim Blender subset (no pyvista, no scipy) goes here.
    _ = mmgpy.MMG_VERSION
    _ = mmgpy.__version__
    _ = mmgpy.mmg2d
    _ = mmgpy.mmg3d
    _ = mmgpy.mmgs
    _ = mmgpy.SolPaths
    _ = mmgpy.Mmg2DOptions
    _ = mmgpy.Mmg3DOptions
    _ = mmgpy.MmgSOptions
    _ = mmgpy.MmgMesh2D
    _ = mmgpy.MmgMesh3D
    _ = mmgpy.MmgMeshS
    _ = mmgpy.RemeshResult
    _ = mmgpy.CancellationError
    _ = mmgpy.ProgressEvent
    _ = mmgpy.rich_progress
    _ = mmgpy.progress
    _ = mmgpy.sizing
    _ = mmgpy.apply_sizing_constraints
    _ = mmgpy.BoxSize
    _ = mmgpy.CylinderSize
    _ = mmgpy.PointSize
    _ = mmgpy.SphereSize
    _ = mmgpy.SizingConstraint
    _ = mmgpy.configure_logging
    _ = mmgpy.enable_debug
    metric = mmgpy.metrics.create_isotropic_metric(2.0, n_vertices=1, dim=2)
    if metric.tolist() != [[0.25, 0.0, 0.25]]:
        raise SystemExit("Incorrect isotropic metric")

    heavy_deps = ("pyvista", "vtk", "vtkmodules", "scipy", "rich", "matplotlib")
    leaked = sorted(
        m for m in sys.modules
        if any(m == d or m.startswith(d + ".") for d in heavy_deps)
    )
    if leaked:
        print("LEAKED:" + ",".join(leaked))
        raise SystemExit(1)

    # Scipy-coupled lazy access. None loaded yet.
    _ = mmgpy.move_mesh
    _ = mmgpy.propagate_displacement
    _ = mmgpy.propagate_displacement_elasticity
    _ = mmgpy.detect_boundary_vertices
    _ = mmgpy.transfer_fields
    _ = mmgpy.interpolate_field
    _ = mmgpy.lagrangian
    _ = mmgpy.repair
    _ = mmgpy.IssueSeverity
    _ = mmgpy.QualityStats
    _ = mmgpy.ValidationError
    _ = mmgpy.ValidationIssue
    _ = mmgpy.ValidationReport
    if "scipy" not in sys.modules:
        print("LAZY FAILED: scipy not loaded after move_mesh access")
        raise SystemExit(2)
    if "pyvista" in sys.modules:
        print("LEAKED: pyvista loaded via scipy-only path")
        raise SystemExit(3)

    # PyVista-coupled lazy access.
    _ = mmgpy.read
    _ = mmgpy.MeshKind
    _ = mmgpy.from_pyvista
    _ = mmgpy.to_pyvista
    _ = mmgpy.polydata_from_2d_triangles
    _ = mmgpy.reorder_cuthill_mckee
    _ = mmgpy.interactive
    if "pyvista" not in sys.modules:
        print("LAZY FAILED: pyvista not loaded after read access")
        raise SystemExit(4)

    print("OK")
    """
)


def test_headless_subset_does_not_import_heavy_deps() -> None:
    """``import mmgpy`` + headless attr access must not load heavy deps."""
    result = subprocess.run(
        [sys.executable, "-c", HEADLESS_PROBE],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"headless probe failed (rc={result.returncode})\n"
        f"--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
    assert result.stdout.strip().endswith("OK"), result.stdout


def test_missing_scipy_before_remeshing() -> None:
    """Advanced operations explain the extra before changing the mesh."""
    probe = textwrap.dedent(
        """
        import sys
        import numpy as np
        import pytest

        sys.modules["scipy"] = None
        import mmgpy
        from mmgpy._mesh import Mesh

        vertices = np.array([[0., 0.], [1., 0.], [1., 1.], [0., 1.]])
        triangles = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int32)
        field = np.arange(4, dtype=np.float64)
        mesh = Mesh(vertices, triangles)
        mesh["temperature"] = field
        for name in ("move_mesh", "transfer_fields", "ValidationReport",
                     "repair", "reorder_cuthill_mckee"):
            with pytest.raises(ModuleNotFoundError) as caught:
                getattr(mmgpy, name)
            assert caught.value.name == "scipy"
            assert "mmgpy[scipy]" in str(caught.value)
        with pytest.raises(ModuleNotFoundError) as caught:
            mmgpy.metrics.compute_hessian(vertices, triangles, field)
        assert "mmgpy[scipy]" in str(caught.value)
        for options in ({"transfer_fields": True}, {"renum": 1}):
            with pytest.raises(ModuleNotFoundError) as caught:
                mesh.remesh(hmax=0.1, **options)
            assert "mmgpy[scipy]" in str(caught.value)
            np.testing.assert_array_equal(mesh.get_vertices(), vertices)
            np.testing.assert_array_equal(mesh["temperature"], field)
        """
    )
    subprocess.run([sys.executable, "-c", probe], check=True)


@pytest.mark.parametrize(
    ("module", "dependency", "extra"),
    [
        ("mmgpy._scipy", "scipy", "mmgpy[scipy]"),
        ("mmgpy._reorder", "pyvista", "mmgpy[pyvista,scipy]"),
    ],
)
@pytest.mark.parametrize("transitive", [False, True])
def test_optional_import_diagnostics(
    monkeypatch, module, dependency, extra, transitive
):
    """Only recommend an extra when the optional dependency itself is missing."""
    original_import = builtins.__import__
    missing = "missing_backend" if transitive else dependency
    error = ModuleNotFoundError(f"No module named {missing!r}", name=missing)

    def simulate_missing(name, *args, **kwargs):
        if name == dependency:
            raise error
        return original_import(name, *args, **kwargs)

    # Collection may already have imported these modules. Exercise a fresh import
    # without changing the objects used by the rest of the test suite.
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setattr(builtins, "__import__", simulate_missing)
    with pytest.raises(ModuleNotFoundError) as caught:
        import_module(module)
    if transitive:
        assert caught.value is error
    else:
        assert caught.value.name == dependency
        assert extra in str(caught.value)
        assert caught.value.__cause__ is error
