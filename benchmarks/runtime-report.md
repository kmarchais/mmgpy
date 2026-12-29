# Where mmgpy spends time

**A complete 2D remesh with eight nearest-neighbor fields went from 893 ms to 72 ms (12.4×).** The original code built eight Delaunay triangulations and discarded every result. The fix skips triangulation for nearest interpolation and shares one spatial search across all fields. The output mesh, markers and all eight arrays matched exactly.

The gain depends on the work requested. Field transfer is off by default. The same 2D mesh with no fields ran 1.49× faster thanks to faster PyVista import. Default volume remeshing changed little. A [separate experiment](#mmg3d-allocation-experiment) found a 15.2× opportunity in MMG3D for small meshes. That experiment stays out of the bindings.

The measurements combine [field transfer](https://github.com/kmarchais/mmgpy/pull/462), [metric tensors](https://github.com/kmarchais/mmgpy/pull/463), [PyVista import](https://github.com/kmarchais/mmgpy/pull/464) and [validation](https://github.com/kmarchais/mmgpy/pull/465). The [reproduction steps](#how-to-reproduce) pin the revisions used for each change.

## Complete PyVista calls

Each measurement includes conversion from PyVista, the MMG call, any requested field transfer, conversion back to PyVista and object teardown. Speedup is original time divided by changed time. The flag `transfer_fields=True` enables transfer. Use `interpolation="nearest"` for labels when the nearest vertex should determine the value. Keep linear interpolation for continuous fields that need it.

The first four rows use the same 97 × 97 input grid, `hmax=0.015` and 4,840 output vertices. The last two use a 33 × 33 grid. Reducing `hmax` from 0.05 to 0.0125 grows the output from 483 to 7,075 vertices. More of the call then goes to the remesher.

| Public call or workload                               | Original (ms) | Changed (ms) | Speedup |
| ----------------------------------------------------- | ------------: | -----------: | ------: |
| No fields, 9,409 vertices                             |         98.88 |        66.41 |   1.49× |
| Nearest, 1 field, 9,409 vertices                      |        209.83 |        66.42 |   3.16× |
| Nearest, 4 fields, 9,409 vertices                     |        482.32 |        67.89 |   7.10× |
| Nearest, 8 fields, 9,409 vertices                     |        893.30 |        72.03 |  12.40× |
| Linear, 4 fields, 1,089 vertices                      |         45.76 |        16.55 |   2.77× |
| Linear, 4 fields, stronger refinement, 1,089 vertices |        158.33 |       121.86 |   1.30× |

I repeated the six calls with the fixed wheel first. The eight-field call took 68.81 ms versus 905.24 ms on the original (13.16×). The no-field call took 65.72 ms versus 79.59 ms (1.21×). The variation matters most for small gains. A final run after tuning the metric batch size took 73.92 ms with eight fields.

### Why field transfer sped up

[Field transfer](../src/mmgpy/_transfer.py) used to triangulate the same source vertices and locate every target once per field. Nearest-neighbor interpolation threw away both results. It now queries one KD-tree and gathers each field with the same indices. Linear interpolation shares the Delaunay triangulation, simplex lookup and barycentric weights. Only points outside the hull need a nearest-neighbor query. All reuse ends when the call returns, so later mesh edits cannot leave stale indices.

These isolated `mmgpy.transfer_fields` calls use 1,024 three-dimensional source points and 2,048 targets, with 256 targets outside the cube. The four-field case mixes scalars and vectors. A single linear field still needs the triangulation.

| Public call or workload | Original (ms) | Changed (ms) | Speedup |
| ----------------------- | ------------: | -----------: | ------: |
| Nearest, 1 field        |         31.77 |         1.39 |  22.84× |
| Nearest, 4 fields       |        130.92 |         1.46 |  89.84× |
| Linear, 1 field         |         31.42 |        32.66 |   0.96× |
| Linear, 4 fields        |        129.35 |        33.27 |   3.89× |

### Import and validation

[PyVista conversion](../src/mmgpy/_pyvista.py) now reads VTK connectivity arrays in bulk. It checks polygon widths separately from line cells and triangulates mixed polygons when needed. It also keeps the correct markers on two-point edges when a polyline is skipped. The previous implementation could drop those markers.

[Validation](../src/mmgpy/_validation.py) packs each undirected edge into one 64-bit key and counts equal keys after sorting. A boolean mask identifies orphan vertices. Geometry checks reuse the arrays already fetched for validation. Duplicate detection still uses an exact KD-tree query. The `dataset.mmg.validate()` rows include conversion, so their times overlap the `from_pyvista` rows.

| Public call or workload                             | Original (ms) | Changed (ms) | Speedup |
| --------------------------------------------------- | ------------: | -----------: | ------: |
| Import 2 planar triangles                           |        0.9222 |       0.8543 |   1.08× |
| Validate 2 planar triangles                         |          1.29 |         1.23 |   1.04× |
| Import 125,000 planar triangles                     |        125.89 |         3.92 |  32.12× |
| Validate 125,000 planar triangles                   |        532.11 |        50.70 |  10.50× |
| Import 81,920 sphere triangles                      |        110.15 |        31.81 |   3.46× |
| Validate 81,920 sphere triangles                    |        370.91 |        62.19 |   5.96× |
| Detailed validation, damaged 20,480-triangle sphere |        105.12 |        37.81 |   2.78× |

Peak traced allocation for validation fell from 58.33 to 11.22 MiB on the large plane, from 35.58 to 11.26 MiB on the sphere and from 8.86 to 2.82 MiB on the damaged sphere. These are separate `tracemalloc` measurements. They omit native allocations that Python cannot trace.

### Metric tensors

[Metric functions](../src/mmgpy/metrics.py) now pass stacks of matrices to NumPy for intersection, eigenpairs, validation and Hessian conversion. Chunks of 2,048 tensors bound the size of temporary arrays. Near-singular eigenvalues use a floor computed separately for each tensor. The inputs below use seeded rotations. Hessian conversion starts from a supplied Hessian, so these numbers exclude estimating curvature from a mesh.

| Public call or workload    | Original (ms) | Changed (ms) | Speedup |
| -------------------------- | ------------: | -----------: | ------: |
| Intersect one 2D pair      |        0.0742 |       0.0731 |   1.02× |
| Intersect 10,000 2D pairs  |        501.37 |        21.75 |  23.05× |
| Convert 10,000 2D Hessians |        208.22 |         7.04 |  29.59× |
| Intersect one 3D pair      |        0.0846 |       0.0822 |   1.03× |
| Intersect 10,000 3D pairs  |        540.48 |        42.46 |  12.73× |
| Convert 10,000 3D Hessians |        232.95 |        17.76 |  13.12× |

I tested chunks of 1,024, 2,048, 4,096 and 8,192 tensors in rotating order. All produced the same arrays. For 10,000 pairs of 3D tensors, moving from 8,192 to 2,048 cut peak traced allocation from 6.40 to 1.95 MiB, below the original 2.52 MiB. In that sweep, the median changed from 45.42 to 46.00 ms. The table uses the final installed wheel with the smaller batches.

### Default 3D work

The input here is a unit cube made from eight points and five tetrahedra. Field transfer is off, and the tetrahedral input bypasses the polygon conversion changes. The constructors and public PyVista remesh calls still pay MMG3D's allocation cost. These controls matter for anyone whose workload is mainly volume remeshing.

| Public call or workload    | Original (ms) | Changed (ms) | Speedup |
| -------------------------- | ------------: | -----------: | ------: |
| Construct MmgMesh3D        |        125.32 |       122.20 |   1.03× |
| Read PyVista mesh kind     |        124.45 |       123.50 |   1.01× |
| Remesh with default sizing |        511.77 |       469.89 |   1.09× |
| Remesh at hmax 0.30        |        539.16 |       505.09 |   1.07× |
| Remesh at hmax 0.08        |      1,032.58 |     1,018.50 |   1.01× |

### Other leads

- A separate prototype skipped native construction for simple `dataset.mmg.kind` reads. Five tetrahedra took 121.36 ms originally and 0.166 ms in the prototype. At 1,310,720 tetrahedra it took 149.62 vs 59.71 ms. Tagged tetrahedra still needed full conversion. The prototype duplicates MMG's geometry checks and private numerical tolerance, so it remains experimental. This property is separate from remeshing.
- The [UI](../src/mmgpy/ui/remeshing.py) calls the shared linear field transfer. It benefits when several vertex fields are present. I did not time rendering, interaction or the Blender extension.
- The search also covered mesh generation, file I/O, command startup and neighborhood queries. The [neighbor accessor](../src/mmgpy/_pv_plugin.py) reconstructs the native mesh, then [scans elements](../src/bindings/mmg_mesh.cpp) for each vertex. A batch query could amortize that work. I have no measured speedup for those paths.

## MMG3D allocation experiment

An eight-vertex cube with five tetrahedra reserves space for 1,000,000 vertices and 6,000,000 tetrahedra on the test machine. MMG writes links into the spare records. Those writes commit memory even if the mesh never grows. During remeshing, MMG can walk those spare records again.

In MMG 5.8.0, see the [capacity floors](https://github.com/MmgTools/mmg/blob/4d8232c8aebfed877935d75d4d4a67e850962422/src/mmg3d/libmmg3d_private.h#L153-L156), [allocation and free lists](https://github.com/MmgTools/mmg/blob/4d8232c8aebfed877935d75d4d4a67e850962422/src/mmg3d/zaldy_3d.c#L271-L334), [tetrahedron packing](https://github.com/MmgTools/mmg/blob/4d8232c8aebfed877935d75d4d4a67e850962422/src/mmg3d/hash_3d.c#L50-L81) and [final packing](https://github.com/MmgTools/mmg/blob/4d8232c8aebfed877935d75d4d4a67e850962422/src/mmg3d/libmmg3d.c#L606-L616).

I used the [standalone C++ probe](scripts/time_mmg3d_reserve.cpp) against the same unmodified library. On a fresh mesh only, the second variant sets `MMG3D_IPARAM_mem` to 40 MiB **before** `MMG3D_Set_meshSize`. Both variants call `MMG3D_Init_parameters` immediately afterward and verify that the default memory budget is back before adaptation. This isolates initial allocation from the maximum allowed memory. The smaller variant starts with 26,479 vertex slots and 158,874 tetrahedron slots.

| Maximum edge length | Output vertices | Output tetrahedra | Pairs | Default (ms) | Smaller reserve (ms) | Speedup |
| ------------------- | --------------: | ----------------: | ----: | -----------: | -------------------: | ------: |
| 0.30                |             133 |               467 |     5 |       517.03 |                33.97 |  15.22× |
| 0.08                |           4,294 |            21,680 |     3 |     1,022.45 |               603.84 |   1.69× |
| 0.03                |          70,560 |           395,368 |     2 |    10,676.50 |            10,086.20 |   1.06× |

Each sample launched a new process. I alternated the order within successive pairs and timed initialization through return from `MMG3D_mmg3dlib`, excluding file output and cleanup. All ten pairs produced byte-identical binary meshes. For the smallest result, median construction time fell from 104.72 to 2.62 ms and minor page faults during construction fell from 87,899 to 2,336. The remeshing stage itself fell from 412.31 to 31.35 ms. Deep refinement exceeded both smaller capacities and completed successfully. Two pairs give little evidence for a small difference at that size.

I also reproduced the small case after reinstalling the wheel. The 40 MiB initialization succeeded again and produced the same file. MMG rejected 38 MiB at `MMG3D_Set_meshSize`, even with only eight input vertices.

**Scope.** The probe demonstrates the opportunity on a fresh mesh. Selecting defaults would also require testing larger inputs, repeated resets, metric and level-set buffers, boundary updates after growth, and rejected memory limits.

**Why the bindings stay unchanged.** Passing `mem=40` to a later remesh call changes the budget too late to avoid construction. The [memory setter](https://github.com/MmgTools/mmg/blob/4d8232c8aebfed877935d75d4d4a67e850962422/src/mmg3d/API_functions_3d.c#L2121-L2130) recomputes capacities without reallocating the live arrays. A same-count reset can leave an existing metric buffer sized for the old reserve. Boundary reconstruction can also leave the triangle limit behind the new boundary count. Those risks led me to drop the binding workaround after source review. No MMG source was changed and no upstream request was sent.

## Checks and limits

- **Field transfer.** Tests cover interleaved inside and outside targets, scalar and vector fields, dtypes, empty inputs and single targets. Nearest now works with coplanar 3D sources and a single source vertex. Linear interpolation still needs a nondegenerate triangulation.
- **Topology and markers.** Tests cover reversed edges, repeated indices, non-manifold edges, orphan IDs, strict reports, mixed faces, mixed lines, both 32-bit and 64-bit VTK storage and input preservation. The damaged sphere in the benchmark contains a collapsed edge and a duplicate orphan point.
- **Metrics.** Tests cover empty arrays, singletons, rotated tensors, extremely different scales, singular directions and error messages across a chunk boundary.

All 91 saved arrays and scalar results from the 28 public cases matched the original in shape, dtype and value, including the damaged mesh's six-issue report. I also compared 932 validation results or exceptions across check combinations, repeated and out-of-range indices, coordinate scales and values near the geometry threshold. All matched. Mixed polylines have their own regression tests because preserving the edge markers intentionally changes that result.

The clearest limits are the single linear field (4% slower in this run), small inputs, and heavy refinement. There is no evidence for a general 10× gain in the MMG solver or the UI.

### Test suite

The broad run used the project's CI selection, `pytest --ignore=tests/examples_test.py`, with the FEM extra. Of 1,299 tests, 1,289 passed, three skipped and seven failed initially. The MMG coverage check passed after I linked the pinned headers into the directory the check searches. The remaining six failures reproduced on both the original and updated wheels. All three native MMG executables print help and return 2 for `-h`. Two tests per executable expect 0. I left the executables and their tests unchanged.

After the final batch-size change, I reinstalled the wheel, repeated all 28 numerical comparisons and ran the transfer, validation, PyVista, metric, Hessian, size-map and header-coverage tests. All outputs still matched, 200 tests passed and two skipped. Ruff, formatting, Complexipy and type checks on the changed modules passed. Package-wide `ty` reports the same unresolved SciPy `cKDTree` export on both versions.

## How to reproduce

I compared mmgpy `2b1a856c` with the four Python changes using the same release extension and MMG 5.8.0 libraries on Linux, Intel Core i7-10750H. The environment used Python 3.14.8, NumPy 2.5.4, SciPy 1.18.1, PyVista 0.49.3 and VTK 9.7.1. Timed runs had exclusive use of the shared compute queue. Each Python result is the median of five warm measurements, with garbage collection enabled. Each single-tensor measurement averaged 100 calls. Input construction, imports and saving results are outside the timer. The original build ran first for the tables. I repeated the remesh calls in reverse order and reran the metric cases after tuning the batch size. Small differences can reflect machine load or frequency changes.

Use a checkout containing the [timing script](scripts/time_runtime.py) with `origin` pointing at `kmarchais/mmgpy`. Install the project in a clean virtual environment with `uv sync --no-editable --extra pyvista --extra scipy` and activate it. The commands below put the original and changed Python files in separate temporary copies of the package. They share the same build of the extension and the same dependencies. Each change can also be measured alone by replacing just its file.

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
site=$(python -c 'import sysconfig; print(sysconfig.get_path("platlib"))')
run=$(mktemp -d)
git fetch --no-tags origin refs/pull/462/head refs/pull/463/head refs/pull/464/head refs/pull/465/head
mkdir "$run/original" "$run/changed"
cp -R "$site/mmgpy" "$run/original/"
cp -R "$site/mmgpy" "$run/changed/"
while read -r revision file
do
  git show "2b1a856c:src/mmgpy/$file" > "$run/original/mmgpy/$file" || exit 1
  git show "$revision:src/mmgpy/$file" > "$run/changed/mmgpy/$file" || exit 1
done <<'REVISIONS'
0e425a32703a02ca912b9c0bd59aac976e2e7ac9 _transfer.py
7ed4290b1706495bb828c14bf2b9c1c9faa97923 metrics.py
ed9f11c2988e4fd6ca22b519028722113f36ae1c _pyvista.py
44a508f5a8e5d3cee150866c79c9f2941cf4c862 _validation.py
REVISIONS
PYTHONPATH="$run/original" python benchmarks/scripts/time_runtime.py --save "$run/before"
PYTHONPATH="$run/changed" python benchmarks/scripts/time_runtime.py --save "$run/after"
```

The script prints the loaded package path. Check those paths before interpreting the numbers. Use `--memory` to trace a separate call per case or `--stress` for a longer Python run at `hmax=0.03`.

```bash
python - "$run" <<'PY'
from pathlib import Path
import sys
import numpy as np

root = Path(sys.argv[1])
before = {p.name for p in (root / "before").glob("*.npz")}
assert before and before == {p.name for p in (root / "after").glob("*.npz")}
for name in sorted(before):
    with np.load(root / "before" / name) as a, np.load(root / "after" / name) as b:
        assert set(a.files) == set(b.files), name
        for key in a.files:
            np.testing.assert_array_equal(a[key], b[key], strict=True, err_msg=name)
PY
```

For the independent native experiment, use a Linux build that installs the MMG headers and shared libraries. The following runs one pair. Repeat with `0.08` and `0.03` and alternate which variant runs first.

```bash
g++ -std=c++17 -O3 -I"$site/include" benchmarks/scripts/time_mmg3d_reserve.cpp \
  -L"$site/mmgpy/lib" -Wl,-rpath,"$site/mmgpy/lib" -lmmg3d -o "$run/reserve"
"$run/reserve" 0 0.30 "$run/default.meshb"
"$run/reserve" 40 0.30 "$run/small.meshb"
cmp "$run/default.meshb" "$run/small.meshb"
```

The columns give the initial setting in MiB (0 selects the default), maximum edge length, vertex and tetrahedron capacities, minor faults during construction, construction time, remeshing time, combined time in milliseconds, and final vertex and tetrahedron counts.
