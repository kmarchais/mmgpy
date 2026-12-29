"""Measure public mmgpy operations on the active installation.

Use the same script and thread settings for both builds. Set --save to keep
the output arrays from the warmups for a separate numerical comparison.
"""

from __future__ import annotations

import argparse
import gc
import tracemalloc
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from statistics import median
from timeit import repeat

import numpy as np
import pyvista as pv
from scipy.spatial import Delaunay

import mmgpy
from mmgpy import metrics

Case = tuple[str, Callable[[], object]]


def _cube_cases(*, stress: bool) -> Iterator[Case]:
    points = np.array(
        [
            [0, 0, 0],
            [1, 0, 0],
            [1, 1, 0],
            [0, 1, 0],
            [0, 0, 1],
            [1, 0, 1],
            [1, 1, 1],
            [0, 1, 1],
        ],
        dtype=np.float64,
    )
    cells = np.array(
        [[0, 1, 3, 4], [1, 2, 3, 6], [1, 4, 5, 6], [3, 4, 6, 7], [1, 3, 4, 6]],
        dtype=np.int32,
    )
    cube = pv.UnstructuredGrid({pv.CellType.TETRA: cells}, points)
    run = partial(cube.mmg.remesh, verbose=-1, progress=False)
    if stress:
        yield "cube_h003", partial(run, hmax=0.03)
        return
    yield "cube_constructor", partial(mmgpy.MmgMesh3D, points, cells)
    yield "cube_kind", lambda: cube.mmg.kind
    yield "cube_default", run
    yield "cube_h03", partial(run, hmax=0.3)
    yield "cube_h008", partial(run, hmax=0.08)


def _transfer_cases() -> Iterator[Case]:
    rng = np.random.default_rng(42)
    corners = np.indices((2, 2, 2), dtype=np.float64).reshape(3, -1).T
    source = np.vstack((corners, rng.random((1016, 3))))
    connectivity = Delaunay(source).simplices
    targets = rng.random((2048, 3))
    targets[::8, 0] += 1
    fields: dict[str, np.ndarray] = {
        "temperature": source.sum(axis=1),
        "pressure": source[:, 0] - source[:, 1],
        "velocity": 2 * source,
        "flux": source - 0.5,
    }
    for method in ("nearest", "linear"):
        for batch in ({"temperature": fields["temperature"]}, fields):
            yield (
                f"{method}_{len(batch)}",
                partial(
                    mmgpy.transfer_fields,
                    source,
                    connectivity,
                    targets,
                    batch,
                    method=method,
                ),
            )


def _metric_cases() -> Iterator[Case]:
    rng = np.random.default_rng(42)
    for dim in (2, 3):
        q, _ = np.linalg.qr(rng.standard_normal((2, 10_000, dim, dim)))
        sizes = rng.uniform(0.05, 1, (10_000, dim))
        a = metrics.create_anisotropic_metric(sizes, q[0])
        b = metrics.create_anisotropic_metric(sizes, q[1])
        yield (
            f"intersection_{dim}d_single",
            partial(metrics.intersect_metrics, a[0], b[0]),
        )
        yield f"intersection_{dim}d", partial(metrics.intersect_metrics, a, b)
        yield (
            f"hessian_metric_{dim}d",
            partial(metrics.create_metric_from_hessian, a - b, hmin=0.01, hmax=1),
        )


def _polydata_cases() -> Iterator[Case]:
    for size in (1, 250):
        grid = pv.Plane(i_resolution=size, j_resolution=size).triangulate()
        yield f"import_{size}", partial(mmgpy.from_pyvista, grid)
        yield f"validate_{size}", grid.mmg.validate
    sphere = pv.Icosphere(nsub=6)
    yield "import_sphere", partial(mmgpy.from_pyvista, sphere)
    yield "validate_sphere", sphere.mmg.validate

    # One collapsed edge and a duplicate point that no face references.
    small = pv.Icosphere(nsub=5)
    faces = small.regular_faces.copy()
    faces[0, 0] = faces[0, 1]
    broken = pv.PolyData.from_regular_faces(
        np.vstack((small.points, small.points[0])), faces
    )
    yield "validate_broken_sphere", partial(broken.mmg.validate, detailed=True)

    points = np.mgrid[0:1:33j, 0:1:33j].reshape(2, -1).T.copy()
    mesh = mmgpy.polydata_from_2d_triangles(points, Delaunay(points).simplices)
    for i in range(4):
        mesh.point_data[f"f{i}"] = points[:, 0] + i * points[:, 1]
    run = partial(mesh.mmg.remesh, transfer_fields=True, progress=False, verbose=-1)
    yield "remesh_2d_linear_4", partial(run, hmax=0.05)
    yield "refine_2d_linear_4", partial(run, hmax=0.0125)

    # Discrete region labels on a structured grid require nearest interpolation.
    points = np.mgrid[0:1:97j, 0:1:97j].reshape(2, -1).T.copy()
    mesh = mmgpy.polydata_from_2d_triangles(points, Delaunay(points).simplices)
    run = partial(mesh.mmg.remesh, hmax=0.015, progress=False, verbose=-1)
    yield "remesh_2d_no_fields", run
    for i in range(8):
        mesh.point_data[f"region{i}"] = np.floor((i + 2) * points[:, i % 2])
        if i + 1 in {1, 4, 8}:
            yield (
                f"remesh_2d_nearest_{i + 1}",
                partial(run, transfer_fields=True, interpolation="nearest"),
            )


def _save(path: Path, result: object) -> None:
    if isinstance(result, pv.UnstructuredGrid | pv.PolyData):
        cells = (
            result.cells if isinstance(result, pv.UnstructuredGrid) else result.faces
        )
        arrays = {"points": result.points, "cells": cells}
        for key, data in result.point_data.items():
            arrays[f"point_{key}"] = data
        for key, data in result.cell_data.items():
            arrays[f"cell_{key}"] = data
        if isinstance(result, pv.PolyData):
            arrays["lines"] = result.lines
    elif isinstance(result, mmgpy.MmgMesh3D | mmgpy.MmgMesh2D | mmgpy.MmgMeshS):
        points, point_refs = result.get_vertices_with_refs()
        cells, cell_refs = (
            result.get_tetrahedra_with_refs()
            if isinstance(result, mmgpy.MmgMesh3D)
            else result.get_triangles_with_refs()
        )
        arrays = {
            "points": points,
            "cells": cells,
            "point_refs": point_refs,
            "cell_refs": cell_refs,
        }
    elif isinstance(result, mmgpy.MeshKind):
        arrays = {"kind": np.asarray(result.value)}
    elif isinstance(result, mmgpy.ValidationReport):
        arrays = {"report": np.asarray(repr(result))}
    elif isinstance(result, dict):
        arrays = result
    else:
        arrays = {"value": np.asarray(result)}
    np.savez(path, allow_pickle=False, **arrays)


def main() -> None:
    """Report warm-call medians, including object teardown."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", type=Path)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument(
        "--memory",
        action="store_true",
        help="Trace peak allocation on a separate untimed call for each case",
    )
    parser.add_argument(
        "--stress", action="store_true", help="Only run deep refinement"
    )
    args = parser.parse_args()
    if args.save:
        args.save.mkdir(exist_ok=True, parents=True)
    print(f"mmgpy {mmgpy.__file__}, MMG {mmgpy.MMG_VERSION}, NumPy {np.__version__}")
    groups = [_cube_cases(stress=args.stress)]
    if not args.stress:
        groups.extend((_transfer_cases(), _metric_cases(), _polydata_cases()))
    for group in groups:
        for name, run in group:
            result = run()
            if args.save:
                _save(args.save / name, result)
            del result
            count = 100 if name.endswith("_single") else 1
            samples = repeat(run, setup=gc.enable, number=count, repeat=args.repeat)
            print(f"{name:28} {median(samples) * 1000 / count:12.5f} ms", flush=True)
            if args.memory:
                gc.collect()
                tracemalloc.start()
                try:
                    run()
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                print(f"{name:28} {peak / 2**20:12.3f} MiB traced", flush=True)


if __name__ == "__main__":
    main()
