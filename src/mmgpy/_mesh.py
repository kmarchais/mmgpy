"""Internal Mesh helper used by mmgpy's accessor and high-level helpers.

The ``Mesh`` class in this module is **private** as of 0.13. The public
``mmgpy.Mesh`` API was deprecated in 0.12 and removed in 0.13; what
remains here is an internal wrapper that the ``.mmg`` PyVista accessor,
``mmgpy.repair``, and ``mmgpy.ui`` use to bundle a C++ ``MmgMesh*`` impl
with extra Python-side state (sizing constraints, user fields, lazy
point_data). External code must use the ``.mmg`` accessor on a PyVista
dataset instead.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from enum import Enum
from functools import cache
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast

import numpy as np
import pyvista as pv

from mmgpy._mmgpy import MMG_VERSION, MmgMesh2D, MmgMesh3D, MmgMeshS

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence
    from types import TracebackType
    from typing import Self

    from numpy.typing import NDArray

    from mmgpy._options import Mmg2DOptions, Mmg3DOptions, MmgSOptions
    from mmgpy._progress import (
        ProgressCallback,
        ProgressEvent,
        RichProgressReporter,
    )
    from mmgpy._result import RemeshResult
    from mmgpy._validation import ValidationReport
    from mmgpy.sizing import SizingConstraint

    # Progress can be True (default rich), False (disabled), or a callback
    ProgressParam = bool | Callable[[ProgressEvent], bool] | None

    # Field transfer can be True (all fields), False (no transfer), or list of names
    FieldTransferParam = bool | Sequence[str] | None

_DIMS_2D = 2
_DIMS_3D = 3
_TETRA_VERTS = 4
_TRI_VERTS = 3
_EDGE_VERTS = 2
_2D_DETECTION_TOLERANCE = 1e-8
_SOLB_MULTISOL_UPSTREAM_ISSUE = "https://github.com/MmgTools/mmg/issues/326"

ValidationCheck = Literal["geometry", "topology", "quality"]
_ALL_CHECKS: frozenset[ValidationCheck] = frozenset(
    ("geometry", "topology", "quality"),
)


def _reject_unreliable_solb_multisol(path: str | Path) -> None:
    """Reject binary multi-solution I/O for the bundled, affected MMG."""
    if Path(path).suffix.lower() != ".solb":
        return
    msg = (
        f"Binary .solb multi-solution I/O is disabled for MMG {MMG_VERSION} "
        "because its writer corrupts binary records. Track the upstream fix at "
        f"{_SOLB_MULTISOL_UPSTREAM_ISSUE} and use .sol (text) until a fixed MMG "
        "release is bundled."
    )
    raise NotImplementedError(msg)


@cache
def _emit_renum_future_warning() -> None:
    """Emit the ``renum`` migration ``FutureWarning`` exactly once per process."""
    warnings.warn(
        "renum=1 no longer invokes SCOTCH renumbering (the bundled "
        "MMG is built without it); mmgpy now applies reverse "
        "Cuthill-McKee instead. Call "
        "mmgpy.reorder_cuthill_mckee() directly for explicit "
        "control over the reordering.",
        FutureWarning,
        stacklevel=4,
    )


def _pop_renum_redirect(kwargs: dict[str, Any]) -> bool:
    """Pop the ``renum`` kwarg and return whether to reorder the result.

    MMG's own ``renum`` flag invokes SCOTCH renumbering, but the bundled
    MMG is built without SCOTCH, so the kwarg would otherwise be a silent
    no-op. mmgpy keeps the option name for compatibility and routes it to
    a Python-side reverse Cuthill-McKee. Every entry point that consumes
    this helper applies the reordering when the return is ``True``: the
    PyVista accessor, the file-based ``mmgpy.mmg{2d,3d,s}.remesh``
    wrappers, and ``Mesh.remesh`` / ``Mesh.remesh_levelset``.

    A one-time :class:`FutureWarning` is emitted on first truthy use so
    callers migrating from the old SCOTCH semantics can notice the change.

    Returns
    -------
    bool
        ``True`` when the caller should apply a reverse Cuthill-McKee
        reordering to its result, ``False`` otherwise.

    Raises
    ------
    ValueError
        If the kwarg is a non-numeric string.

    """
    if "renum" not in kwargs:
        return False
    raw = kwargs.pop("renum")
    if isinstance(raw, str):
        try:
            do_rcm = int(raw) != 0
        except ValueError as err:
            msg = (
                f"renum must be 0/1 or a numeric string, got {raw!r}; pass "
                "an int or call mmgpy.reorder_cuthill_mckee() explicitly."
            )
            raise ValueError(msg) from err
    else:
        do_rcm = bool(raw)
    if do_rcm:
        # Reordering runs after remeshing. Fail before mutating the input.
        import_module("mmgpy._reorder")
        _emit_renum_future_warning()
    return do_rcm


def _is_interactive_terminal() -> bool:  # pragma: no cover
    """Check if we're running in an interactive terminal.

    Returns
    -------
    bool
        ``False`` in CI environments, under pytest, or when stdout is not
        a TTY; ``True`` otherwise.

    """
    import os  # ruff: ignore[import-outside-top-level]
    import sys  # ruff: ignore[import-outside-top-level]

    # Check for common CI environment variables
    ci_vars = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TRAVIS", "CIRCLECI", "JENKINS_URL")
    if any(os.environ.get(var) for var in ci_vars):
        return False

    # Check if running under pytest
    if "pytest" in sys.modules:
        return False

    # Check if stdout is a TTY
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def _resolve_progress_callback(
    progress: ProgressParam,
) -> tuple[ProgressCallback | None, RichProgressReporter | None]:
    """Resolve progress parameter to callback and optional context manager.

    Parameters
    ----------
    progress : bool | Callable | None
        The progress parameter from remesh methods.

    Returns
    -------
    tuple[ProgressCallback | None, RichProgressReporter | None]
        A tuple of (callback, reporter_ctx). If reporter_ctx is not None,
        it must be used as a context manager to manage the Rich display.

    """
    from mmgpy._progress import RichProgressReporter  # ruff: ignore[import-outside-top-level]

    if progress is True:
        # Only show progress bar in interactive terminals
        if _is_interactive_terminal():  # pragma: no cover
            reporter = RichProgressReporter(transient=True)
            return reporter, reporter
        return None, None
    if callable(progress):
        return progress, None
    return None, None


def _dict_to_remesh_result(stats: dict[str, Any]) -> RemeshResult:
    """Convert C++ remesh statistics dict to RemeshResult dataclass.

    Returns
    -------
    RemeshResult
        Dataclass populated from the C++ stats dict.

    """
    from mmgpy._result import RemeshResult as _RemeshResult  # ruff: ignore[import-outside-top-level]

    return _RemeshResult(
        vertices_before=stats["vertices_before"],
        vertices_after=stats["vertices_after"],
        elements_before=stats["elements_before"],
        elements_after=stats["elements_after"],
        triangles_before=stats["triangles_before"],
        triangles_after=stats["triangles_after"],
        edges_before=stats["edges_before"],
        edges_after=stats["edges_after"],
        quality_min_before=stats["quality_min_before"],
        quality_min_after=stats["quality_min_after"],
        quality_mean_before=stats["quality_mean_before"],
        quality_mean_after=stats["quality_mean_after"],
        duration_seconds=stats["duration_seconds"],
        warnings=tuple(stats["warnings"]),
        return_code=stats["return_code"],
    )


class _LazyFieldSource:
    """Deferred point_data from a PyVista read.

    Fields remain in the original numpy arrays until explicitly accessed,
    at which point they are validated and moved into ``Mesh._user_fields``.
    """

    __slots__ = ("_point_data",)

    def __init__(self, point_data: dict[str, NDArray[np.float64]]) -> None:
        self._point_data: dict[str, NDArray[np.float64]] = dict(point_data)

    def field_names(self) -> frozenset[str]:
        """Return names of available lazy fields.

        Returns
        -------
        frozenset of str
            Snapshot of the lazy-field names currently held.

        """
        return frozenset(self._point_data)

    def has_field(self, name: str) -> bool:
        """Check whether *name* is available for lazy materialization.

        Returns
        -------
        bool
            ``True`` if *name* is a lazy field, ``False`` otherwise.

        """
        return name in self._point_data

    def pop_field(self, name: str) -> NDArray[np.float64]:
        """Remove and return a single field, converting to float64.

        Returns
        -------
        ndarray of float64
            The materialized field array.

        """
        return np.asarray(self._point_data.pop(name), dtype=np.float64)

    def pop_all(self) -> dict[str, NDArray[np.float64]]:
        """Materialize and return all remaining lazy fields.

        Returns
        -------
        dict[str, ndarray]
            Mapping from field name to its float64 array; the source is
            cleared on return.

        """
        result = {
            k: np.asarray(v, dtype=np.float64) for k, v in self._point_data.items()
        }
        self._point_data.clear()
        return result

    def invalidate(self) -> None:
        """Discard all lazy fields (e.g. after remesh changes vertex count)."""
        self._point_data.clear()

    def is_empty(self) -> bool:
        """Return True when no lazy fields remain.

        Returns
        -------
        bool
            ``True`` once every field has been popped or invalidated.

        """
        return len(self._point_data) == 0


class MeshKind(Enum):
    """Enumeration of mesh types.

    Attributes
    ----------
    TETRAHEDRAL
        3D volumetric mesh with tetrahedral elements.
    TRIANGULAR_2D
        2D planar mesh with triangular elements.
    TRIANGULAR_SURFACE
        3D surface mesh with triangular elements.

    """

    TETRAHEDRAL = "tetrahedral"
    TRIANGULAR_2D = "triangular_2d"
    TRIANGULAR_SURFACE = "triangular_surface"


def _is_2d_points(points: NDArray[np.floating]) -> bool:
    """Check if points are essentially 2D (z coordinates are zero or near-zero).

    Returns
    -------
    bool
        ``True`` if the array is Nx2 or its z column is within
        ``_2D_DETECTION_TOLERANCE`` of zero.

    """
    if points.shape[1] == _DIMS_2D:
        return True
    if points.shape[1] == _DIMS_3D:
        z_coords = points[:, 2]
        return bool(np.allclose(z_coords, 0, atol=_2D_DETECTION_TOLERANCE))
    return False


def _detect_mesh_kind(
    vertices: NDArray[np.floating],
    cells: NDArray[np.integer],
) -> MeshKind:
    """Detect mesh kind from vertices and cells arrays.

    Parameters
    ----------
    vertices : ndarray
        Vertex coordinates (Nx2 or Nx3).
    cells : ndarray
        Cell connectivity (NxM where M is vertices per cell).

    Returns
    -------
    MeshKind
        Detected mesh kind.

    Raises
    ------
    ValueError
        If mesh type cannot be determined.

    """
    n_cell_verts = cells.shape[1]

    if n_cell_verts == _TETRA_VERTS:
        return MeshKind.TETRAHEDRAL

    if n_cell_verts == _TRI_VERTS:
        if _is_2d_points(vertices):
            return MeshKind.TRIANGULAR_2D
        return MeshKind.TRIANGULAR_SURFACE

    msg = f"Cannot determine mesh type from cells with {n_cell_verts} vertices per cell"
    raise ValueError(msg)


def _validate_refs(
    refs: NDArray[np.integer] | None,
    cells: NDArray[np.int32],
) -> NDArray[np.int64] | None:
    """Coerce and validate cell reference markers.

    Returns
    -------
    ndarray of int64, or None
        Reference markers as a contiguous int64 array, or ``None`` when
        no refs were supplied.

    Raises
    ------
    ValueError
        If ``len(refs) != len(cells)``.

    """
    if refs is None:
        return None
    refs_arr = np.ascontiguousarray(refs, dtype=np.int64)
    if len(refs_arr) != len(cells):
        msg = f"refs length ({len(refs_arr)}) must match cells length ({len(cells)})"
        raise ValueError(msg)
    return refs_arr


class _EdgeData(NamedTuple):
    """Edge connectivity paired with optional reference markers.

    Used to keep ``_create_impl`` and ``Mesh.__init__`` under
    ``PLR0913``'s arg budget by bundling the always-paired ``edges`` and
    ``edge_refs`` arrays into a single parameter.
    """

    edges: NDArray[np.int32]
    refs: NDArray[np.int64] | None = None


def _build_edge_data(
    edges: NDArray[np.int32] | None,
    edge_refs: NDArray[np.int64] | None,
) -> _EdgeData | None:
    """Bundle ``edges`` and ``edge_refs`` into ``_EdgeData`` or ``None``.

    Returns
    -------
    _EdgeData or None
        ``_EdgeData(edges, edge_refs)`` when ``edges`` is provided,
        otherwise ``None``.

    Raises
    ------
    ValueError
        If ``edge_refs`` is supplied without ``edges``.

    """
    if edges is None:
        if edge_refs is not None:
            msg = "edge_refs provided without edges"
            raise ValueError(msg)
        return None
    return _EdgeData(edges, edge_refs)


def _validate_edges(edges: _EdgeData | None) -> _EdgeData | None:
    """Coerce and validate edge connectivity and reference markers.

    Returns
    -------
    _EdgeData or None
        Edge data with arrays pinned to the MMG-side dtypes, or ``None``
        when no edges were supplied.

    Raises
    ------
    ValueError
        If ``edges`` is not shape ``(n_edges, 2)`` or if the lengths of
        ``edges.edges`` and ``edges.refs`` differ.

    """
    if edges is None:
        return None
    edges_arr = np.ascontiguousarray(edges.edges, dtype=np.int32)
    if edges_arr.ndim != _DIMS_2D or edges_arr.shape[1] != _EDGE_VERTS:
        msg = f"edges must have shape (n_edges, 2), got {edges_arr.shape}"
        raise ValueError(msg)
    if edges.refs is None:
        return _EdgeData(edges_arr, None)
    e_refs = np.ascontiguousarray(edges.refs, dtype=np.int64)
    if len(e_refs) != len(edges_arr):
        msg = (
            f"edge_refs length ({len(e_refs)}) must match "
            f"edges length ({len(edges_arr)})"
        )
        raise ValueError(msg)
    return _EdgeData(edges_arr, e_refs)


_KIND_CONFIG: dict[
    MeshKind,
    tuple[type[MmgMesh3D | MmgMesh2D | MmgMeshS], str, str],
] = {
    MeshKind.TETRAHEDRAL: (MmgMesh3D, "tetrahedra", "set_tetrahedra"),
    MeshKind.TRIANGULAR_2D: (MmgMesh2D, "triangles", "set_triangles"),
    MeshKind.TRIANGULAR_SURFACE: (MmgMeshS, "triangles", "set_triangles"),
}


def _create_impl(
    vertices: NDArray[np.floating],
    cells: NDArray[np.integer],
    kind: MeshKind,
    *,
    refs: NDArray[np.int64] | None = None,
    edges: _EdgeData | None = None,
) -> MmgMesh3D | MmgMesh2D | MmgMeshS:
    """Create the appropriate mesh implementation.

    Parameters
    ----------
    vertices : ndarray
        Vertex coordinates.
    cells : ndarray
        Cell connectivity.
    kind : MeshKind
        Mesh kind to create.
    refs : ndarray, optional
        Reference markers for each cell.
    edges : _EdgeData, optional
        Edge connectivity ``(n_edges, 2)`` paired with optional reference
        markers.

    Returns
    -------
    MmgMesh3D | MmgMesh2D | MmgMeshS
        The mesh implementation.

    Raises
    ------
    ValueError
        If ``kind`` is not a recognized :class:`MeshKind`.

    """
    if kind not in _KIND_CONFIG:
        msg = f"Unknown mesh kind: {kind}"
        raise ValueError(msg)

    vertices = np.ascontiguousarray(vertices, dtype=np.float64)
    cells = np.ascontiguousarray(cells, dtype=np.int32)
    cell_refs = _validate_refs(refs, cells)
    edge_data = _validate_edges(edges)

    if kind == MeshKind.TRIANGULAR_2D and vertices.shape[1] == _DIMS_3D:
        vertices = np.ascontiguousarray(vertices[:, :2])

    impl_cls, cell_kw, setter_name = _KIND_CONFIG[kind]
    impl = impl_cls()

    size_kwargs: dict[str, int] = {"vertices": len(vertices), cell_kw: len(cells)}
    if edge_data is not None:
        size_kwargs["edges"] = len(edge_data.edges)
    impl.set_mesh_size(**size_kwargs)

    impl.set_vertices(vertices)
    getattr(impl, setter_name)(cells, cell_refs)
    if edge_data is not None:
        impl.set_edges(edge_data.edges, edge_data.refs)
    return impl


_LOCAL_PARAM_KEYS = ("type", "ref", "hmin", "hmax", "hausd")
_VALID_ENTITY_TYPES_3D = frozenset({"vertex", "edge", "triangle", "tetrahedron"})
_VALID_ENTITY_TYPES_2D_S = frozenset({"vertex", "edge", "triangle"})
_MULTI_MATERIAL_KEYS = ("ref", "split", "ref_minus", "ref_plus")


def _normalize_local_parameters(
    parameters: Sequence[Mapping[str, Any]],
    kind: MeshKind,
) -> list[dict[str, Any]]:
    """Validate local-parameter specs at the Python boundary.

    The binding raises a generic ``RuntimeError`` deep in MMG for malformed
    input; routing through this helper turns shape errors into a clear
    ``ValueError``/``TypeError`` before the C call.

    Returns
    -------
    list of dict
        The normalized parameter specs with coerced types.

    Raises
    ------
    TypeError
        If an entry is not a mapping.
    ValueError
        If an entry is missing required keys or has an unsupported ``type``
        for the mesh kind.

    """
    valid_types = (
        _VALID_ENTITY_TYPES_3D
        if kind == MeshKind.TETRAHEDRAL
        else _VALID_ENTITY_TYPES_2D_S
    )
    normalized: list[dict[str, Any]] = []
    for i, raw in enumerate(parameters):
        if not isinstance(raw, Mapping):
            msg = f"parameters[{i}] must be a mapping, got {type(raw).__name__}"
            raise TypeError(msg)
        missing = [k for k in _LOCAL_PARAM_KEYS if k not in raw]
        if missing:
            msg = f"parameters[{i}] missing keys: {missing}"
            raise ValueError(msg)
        type_str = str(raw["type"])
        if type_str not in valid_types:
            msg = (
                f"parameters[{i}]['type'] must be one of "
                f"{sorted(valid_types)}, got {type_str!r}"
            )
            raise ValueError(msg)
        normalized.append(
            {
                "type": type_str,
                "ref": int(raw["ref"]),
                "hmin": float(raw["hmin"]),
                "hmax": float(raw["hmax"]),
                "hausd": float(raw["hausd"]),
            },
        )
    return normalized


def _normalize_multi_materials(
    materials: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Validate multi-material specs at the Python boundary.

    Returns
    -------
    list of dict
        The normalized material specs with coerced types.

    Raises
    ------
    TypeError
        If an entry is not a mapping, or if ``split`` is not a bool or int.
    ValueError
        If an entry is missing required keys, or if ``split`` is not 0/1.

    """
    normalized: list[dict[str, Any]] = []
    for i, raw in enumerate(materials):
        if not isinstance(raw, Mapping):
            msg = f"materials[{i}] must be a mapping, got {type(raw).__name__}"
            raise TypeError(msg)
        missing = [k for k in _MULTI_MATERIAL_KEYS if k not in raw]
        if missing:
            msg = f"materials[{i}] missing keys: {missing}"
            raise ValueError(msg)
        split_raw = raw["split"]
        if not isinstance(split_raw, (bool, int)) or isinstance(split_raw, float):
            msg = (
                f"materials[{i}]['split'] must be bool or int (0/1), "
                f"got {type(split_raw).__name__}"
            )
            raise TypeError(msg)
        split = int(split_raw)
        if split not in {0, 1}:
            msg = f"materials[{i}]['split'] must be 0 or 1, got {split}"
            raise ValueError(msg)
        normalized.append(
            {
                "ref": int(raw["ref"]),
                "split": split,
                "ref_minus": int(raw["ref_minus"]),
                "ref_plus": int(raw["ref_plus"]),
            },
        )
    return normalized


def _normalize_ls_base_references(references: Sequence[int]) -> list[int]:
    """Validate LS base reference list at the Python boundary.

    Returns
    -------
    list of int
        Each input coerced to ``int``.

    Raises
    ------
    ValueError
        If any entry cannot be coerced to ``int``.

    """
    normalized: list[int] = []
    for i, raw in enumerate(references):
        try:
            normalized.append(int(raw))
        except (TypeError, ValueError) as exc:
            msg = f"references[{i}] is not an integer: {raw!r}"
            raise ValueError(msg) from exc
    return normalized


class _MeshState(NamedTuple):
    """Internal state used to construct a mesh around an existing implementation."""

    impl: MmgMesh3D | MmgMesh2D | MmgMeshS
    kind: MeshKind
    lazy_source: _LazyFieldSource | None


def _mesh_from_impl(
    impl: MmgMesh3D | MmgMesh2D | MmgMeshS,
    kind: MeshKind,
    lazy_source: _LazyFieldSource | None = None,
) -> Mesh:
    """Create an internal mesh around an existing implementation.

    Returns
    -------
    Mesh
        A mesh containing the supplied implementation and deferred fields.

    """
    return Mesh(_MeshState(impl, kind, lazy_source))


class Mesh:
    """Unified mesh class with auto-detection of mesh type.

    This class provides a single interface for working with 2D planar,
    3D volumetric, and 3D surface meshes. The mesh type is automatically
    detected from the input data.

    Parameters
    ----------
    source : ndarray | str | Path | pv.UnstructuredGrid | pv.PolyData
        Either:
        - Vertex coordinates array (requires `cells` parameter)
        - File path to load mesh from
        - PyVista mesh object
    cells : ndarray, optional
        Cell connectivity array. Required when `source` is vertices.

    Attributes
    ----------
    kind : MeshKind
        The type of mesh (TETRAHEDRAL, TRIANGULAR_2D, or TRIANGULAR_SURFACE).

    Examples
    --------
    Create a mesh from vertices and cells:

    >>> vertices = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]])
    >>> cells = np.array([[0, 1, 2, 3]])
    >>> mesh = Mesh(vertices, cells)
    >>> mesh.kind
    MeshKind.TETRAHEDRAL

    Load a mesh from file:

    >>> mesh = Mesh("mesh.vtk")

    Create from PyVista:

    >>> pv_mesh = pv.read("mesh.vtk")
    >>> mesh = Mesh(pv_mesh)

    """

    __slots__ = (
        "_impl",
        "_kind",
        "_lazy_source",
        "_metric_is_tensor",
        "_sizing_constraints",
        "_user_fields",
    )

    _impl: MmgMesh3D | MmgMesh2D | MmgMeshS
    _kind: MeshKind
    _lazy_source: _LazyFieldSource | None
    _sizing_constraints: list[SizingConstraint]
    _user_fields: dict[str, NDArray[np.float64]]

    def __init__(
        self,
        source: (
            NDArray[np.floating]
            | str
            | Path
            | pv.UnstructuredGrid
            | pv.PolyData
            | _MeshState
        ),
        cells: NDArray[np.integer] | None = None,
        refs: NDArray[np.integer] | None = None,
        edges: NDArray[np.integer] | None = None,
        edge_refs: NDArray[np.integer] | None = None,
    ) -> None:
        """Initialize a Mesh from various sources.

        Raises
        ------
        ValueError
            If ``refs`` / ``edges`` / ``edge_refs`` are passed alongside a
            file path or PyVista object (they only apply to the
            vertices-plus-cells form), or if ``cells`` is omitted when the
            source is a vertices array.

        """
        # Import here to avoid circular imports
        from mmgpy._io import _read_mesh_internal as _read_mesh  # ruff: ignore[import-outside-top-level]

        self._sizing_constraints = []
        self._user_fields = {}
        self._metric_is_tensor = False
        self._lazy_source = None

        if isinstance(source, _MeshState):
            self._impl = source.impl
            self._kind = source.kind
            self._lazy_source = source.lazy_source
            return

        array_only_kwargs_provided = (
            refs is not None or edges is not None or edge_refs is not None
        )

        # Handle PyVista objects
        if isinstance(source, pv.UnstructuredGrid | pv.PolyData):
            if array_only_kwargs_provided:
                msg = (
                    "refs/edges/edge_refs parameters are only supported "
                    "when source is a vertices array"
                )
                raise ValueError(msg)
            result = _read_mesh(source)
            self._impl = result._impl  # ruff: ignore[private-member-access]
            self._kind = result._kind  # ruff: ignore[private-member-access]
            self._lazy_source = result._lazy_source  # ruff: ignore[private-member-access]
            return

        # Handle file paths
        if isinstance(source, str | Path):
            if array_only_kwargs_provided:
                msg = (
                    "refs/edges/edge_refs parameters are only supported "
                    "when source is a vertices array"
                )
                raise ValueError(msg)
            result = _read_mesh(source)
            self._impl = result._impl  # ruff: ignore[private-member-access]
            self._kind = result._kind  # ruff: ignore[private-member-access]
            self._lazy_source = result._lazy_source  # ruff: ignore[private-member-access]
            return

        # Handle vertices + cells
        if cells is None:
            msg = "cells parameter is required when source is a vertices array"
            raise ValueError(msg)

        vertices = np.asarray(source)
        cells = np.asarray(cells)
        # ``_create_impl`` pins each marker array to a specific MMG-side
        # dtype (refs / edge_refs are int64, edges are int32) — convert
        # here so callers can pass any ``NDArray[np.integer]`` without
        # tripping the type checker on the abstract -> concrete narrowing.
        cell_refs = np.asarray(refs, dtype=np.int64) if refs is not None else None
        edges_arr = np.asarray(edges, dtype=np.int32) if edges is not None else None
        e_refs = (
            np.asarray(edge_refs, dtype=np.int64) if edge_refs is not None else None
        )

        self._kind = _detect_mesh_kind(vertices, cells)
        self._impl = _create_impl(
            vertices,
            cells,
            self._kind,
            refs=cell_refs,
            edges=_build_edge_data(edges_arr, e_refs),
        )

    @classmethod
    def _from_arrays(
        cls,
        vertices: NDArray[np.floating],
        cells: NDArray[np.integer],
        *,
        refs: NDArray[np.integer] | None = None,
        edges: NDArray[np.integer] | None = None,
        edge_refs: NDArray[np.integer] | None = None,
    ) -> Mesh:
        """Build an internal Mesh from raw arrays.

        Returns
        -------
        Mesh
            A new Mesh whose kind is auto-detected from the array shapes.

        """
        verts = np.asarray(vertices)
        cells_arr = np.asarray(cells)
        # See ``__init__`` for the rationale on the explicit dtype pin.
        cell_refs = np.asarray(refs, dtype=np.int64) if refs is not None else None
        edges_arr = np.asarray(edges, dtype=np.int32) if edges is not None else None
        e_refs = (
            np.asarray(edge_refs, dtype=np.int64) if edge_refs is not None else None
        )

        kind = _detect_mesh_kind(verts, cells_arr)
        impl = _create_impl(
            verts,
            cells_arr,
            kind,
            refs=cell_refs,
            edges=_build_edge_data(edges_arr, e_refs),
        )
        return _mesh_from_impl(impl, kind)

    @property
    def _impl_unwrap(self) -> MmgMesh3D | MmgMesh2D | MmgMeshS:
        """The underlying C++ mesh implementation.

        This is intended for internal use by other mmgpy modules
        (e.g., lagrangian) that need the raw binding object.
        """
        return self._impl

    @property
    def kind(self) -> MeshKind:
        """The mesh kind.

        Returns
        -------
        MeshKind
            The type of mesh.

        """
        return self._kind

    # =========================================================================
    # Vertex operations
    # =========================================================================

    def get_vertices(self) -> NDArray[np.float64]:
        """Get vertex coordinates.

        Returns
        -------
        ndarray
            Vertex coordinates (Nx2 for 2D, Nx3 for 3D).

        """
        return self._impl.get_vertices()

    def get_vertices_with_refs(self) -> tuple[NDArray[np.float64], NDArray[np.int64]]:
        """Get vertex coordinates and reference markers.

        Returns
        -------
        vertices : ndarray
            Vertex coordinates.
        refs : ndarray
            Reference markers for each vertex.

        """
        return self._impl.get_vertices_with_refs()

    def set_vertices(
        self,
        vertices: NDArray[np.float64],
        refs: NDArray[np.int64] | None = None,
    ) -> None:
        """Set vertex coordinates.

        Parameters
        ----------
        vertices : ndarray
            Vertex coordinates.
        refs : ndarray, optional
            Reference markers for each vertex.

        """
        self._impl.set_vertices(vertices, refs)

    # =========================================================================
    # Triangle operations (shared by all types)
    # =========================================================================

    def get_triangles(self) -> NDArray[np.int32]:
        """Get triangle connectivity.

        Returns
        -------
        ndarray
            Triangle connectivity (Nx3).

        """
        return self._impl.get_triangles()

    def get_triangles_with_refs(self) -> tuple[NDArray[np.int32], NDArray[np.int64]]:
        """Get triangle connectivity and reference markers.

        Returns
        -------
        triangles : ndarray
            Triangle connectivity.
        refs : ndarray
            Reference markers for each triangle.

        """
        return self._impl.get_triangles_with_refs()

    def set_triangles(
        self,
        triangles: NDArray[np.int32],
        refs: NDArray[np.int64] | None = None,
    ) -> None:
        """Set triangle connectivity.

        Parameters
        ----------
        triangles : ndarray
            Triangle connectivity (Nx3).
        refs : ndarray, optional
            Reference markers for each triangle.

        """
        self._impl.set_triangles(triangles, refs)

    # =========================================================================
    # Edge operations
    # =========================================================================

    def get_edges(self) -> NDArray[np.int32]:
        """Get edge connectivity.

        Returns
        -------
        ndarray
            Edge connectivity (Nx2).

        """
        return self._impl.get_edges()

    def get_edges_with_refs(self) -> tuple[NDArray[np.int32], NDArray[np.int64]]:
        """Get edge connectivity and reference markers.

        Returns
        -------
        edges : ndarray
            Edge connectivity.
        refs : ndarray
            Reference markers for each edge.

        """
        return self._impl.get_edges_with_refs()

    def set_edges(
        self,
        edges: NDArray[np.int32],
        refs: NDArray[np.int64] | None = None,
    ) -> None:
        """Set edge connectivity.

        Parameters
        ----------
        edges : ndarray
            Edge connectivity (Nx2).
        refs : ndarray, optional
            Reference markers for each edge.

        """
        self._impl.set_edges(edges, refs)

    # =========================================================================
    # Tetrahedra operations (TETRAHEDRAL only)
    # =========================================================================

    def get_tetrahedra(self) -> NDArray[np.int32]:
        """Get tetrahedra connectivity.

        Only available for TETRAHEDRAL meshes.

        Returns
        -------
        ndarray
            Tetrahedra connectivity (Nx4).

        Raises
        ------
        TypeError
            If mesh is not TETRAHEDRAL.

        """
        if self._kind != MeshKind.TETRAHEDRAL:
            msg = "get_tetrahedra() is only available for TETRAHEDRAL meshes"
            raise TypeError(msg)
        return cast("MmgMesh3D", self._impl).get_tetrahedra()

    def get_tetrahedra_with_refs(
        self,
    ) -> tuple[NDArray[np.int32], NDArray[np.int64]]:
        """Get tetrahedra connectivity and reference markers.

        Only available for TETRAHEDRAL meshes.

        Returns
        -------
        tetrahedra : ndarray
            Tetrahedra connectivity.
        refs : ndarray
            Reference markers for each tetrahedron.

        Raises
        ------
        TypeError
            If mesh is not TETRAHEDRAL.

        """
        if self._kind != MeshKind.TETRAHEDRAL:
            msg = "get_tetrahedra_with_refs() is only available for TETRAHEDRAL meshes"
            raise TypeError(msg)
        return cast("MmgMesh3D", self._impl).get_tetrahedra_with_refs()

    def get_elements(self) -> NDArray[np.int32]:
        """Get primary element connectivity (alias for get_tetrahedra).

        Only available for TETRAHEDRAL meshes.

        Returns
        -------
        ndarray
            Element connectivity (Nx4 tetrahedra).

        Raises
        ------
        TypeError
            If mesh is not TETRAHEDRAL.

        """
        if self._kind != MeshKind.TETRAHEDRAL:
            msg = "get_elements() is only available for TETRAHEDRAL meshes"
            raise TypeError(msg)
        return cast("MmgMesh3D", self._impl).get_elements()

    def get_elements_with_refs(self) -> tuple[NDArray[np.int32], NDArray[np.int64]]:
        """Get primary element connectivity and reference markers.

        Only available for TETRAHEDRAL meshes.

        Returns
        -------
        elements : ndarray
            Element connectivity.
        refs : ndarray
            Reference markers for each element.

        Raises
        ------
        TypeError
            If mesh is not TETRAHEDRAL.

        """
        if self._kind != MeshKind.TETRAHEDRAL:
            msg = "get_elements_with_refs() is only available for TETRAHEDRAL meshes"
            raise TypeError(msg)
        return cast("MmgMesh3D", self._impl).get_elements_with_refs()

    # =========================================================================
    # Field operations (solution data)
    # =========================================================================

    def set_field(self, key: str, value: NDArray[np.float64]) -> None:
        """Set a solution field.

        .. deprecated:: 0.6.0
            Use dictionary syntax instead: ``mesh[key] = value``.

        Parameters
        ----------
        key : str
            Field name.
        value : ndarray
            Field values (one per vertex).

        """
        warnings.warn(
            "set_field() is deprecated, use mesh[key] = value instead",
            DeprecationWarning,
            stacklevel=2,
        )
        self._impl.set_field(key, value)

    def get_field(self, key: str) -> NDArray[np.float64]:
        """Get a solution field.

        .. deprecated:: 0.6.0
            Use dictionary syntax instead: ``value = mesh[key]``.

        Parameters
        ----------
        key : str
            Field name.

        Returns
        -------
        ndarray
            Field values.

        """
        warnings.warn(
            "get_field() is deprecated, use mesh[key] instead",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._impl.get_field(key)

    def _try_get_field(self, key: str) -> NDArray[np.float64] | None:
        """Try to get a field, returning None if not set or contains garbage.

        The underlying C++ bindings may return uninitialized memory for fields
        that haven't been explicitly set. This method filters out such garbage
        by checking for subnormal (denormalized) floating point values.

        Returns
        -------
        ndarray of float64, or None
            The field array when present and finite; ``None`` if the
            binding rejects it or the values look uninitialized.

        """
        try:
            data = self._impl.get_field(key)
        except RuntimeError:
            return None
        # Check for uninitialized memory: subnormal values indicate garbage
        if np.any(~np.isfinite(data)) or np.any(
            (data != 0) & (np.abs(data) < np.finfo(np.float64).tiny),
        ):
            return None
        return data

    # Known MMG solution field names handled by the C++ bindings
    _MMG_FIELDS = frozenset({"metric", "displacement", "levelset", "tensor"})

    # Valid tensor component counts:
    # 3 for 2D (xx, xy, yy), 6 for 3D (xx, xy, xz, yy, yz, zz)
    _VALID_TENSOR_COMPONENTS = frozenset({3, 6})

    def __setitem__(self, key: str, value: NDArray[np.float64]) -> None:
        """Set a field using dictionary syntax.

        Smart routing based on key and value shape:

        - ``mesh["metric"] = scalar``  → scalar metric (Nx1)
        - ``mesh["metric"] = tensor``  → anisotropic metric (Nx3 for 2D, Nx6 for 3D)
        - ``mesh["displacement"] = v`` → MMG displacement field
        - ``mesh["temperature"] = v``  → user-defined field (for transfer)

        Parameters
        ----------
        key : str
            Field name. Known MMG fields ("metric", "displacement",
            "levelset", "tensor") are routed to the C++ bindings.
            All other names are stored as user fields.
        value : ndarray
            Field values (one per vertex).

        Raises
        ------
        ValueError
            When setting ``"metric"`` with a tensor whose last dimension
            is neither 3 (2D) nor 6 (3D).

        Examples
        --------
        >>> mesh["metric"] = np.ones((n, 1)) * 0.1    # scalar metric
        >>> mesh["metric"] = anisotropic_tensor        # Nx6 tensor metric
        >>> mesh["temperature"] = temp_array           # user field

        """
        value = np.asarray(value, dtype=np.float64)

        if key == "metric":
            if value.ndim == _DIMS_2D and value.shape[1] > 1:
                # Multi-component metric → route to tensor field
                n_cols = value.shape[1]
                if n_cols not in self._VALID_TENSOR_COMPONENTS:
                    msg = (
                        f"Tensor metric must have 3 (2D) or 6 (3D) components, "
                        f"got {n_cols}"
                    )
                    raise ValueError(msg)
                self._impl.set_field("tensor", value)
                self._metric_is_tensor = True
            else:
                self._impl[key] = value
                self._metric_is_tensor = False
        elif key in self._MMG_FIELDS:
            self._impl[key] = value
        else:
            self.set_user_field(key, value)

    def __getitem__(self, key: str) -> NDArray[np.float64]:
        """Get a field using dictionary syntax.

        Parameters
        ----------
        key : str
            Field name. Known MMG fields are retrieved from C++ bindings.
            All other names are retrieved from user fields.

        Returns
        -------
        ndarray
            Field values.

        Raises
        ------
        KeyError
            If the field does not exist or has not been set.

        Examples
        --------
        >>> metric = mesh["metric"]
        >>> temperature = mesh["temperature"]

        """
        if key in self._MMG_FIELDS:
            try:
                if key == "metric" and self._metric_is_tensor:
                    data = self._try_get_field("tensor")
                else:
                    data = self._try_get_field(key)
            except RuntimeError as exc:
                raise KeyError(key) from exc
            if data is None:
                raise KeyError(key)
            return data
        return self.get_user_field(key)

    def __contains__(self, key: str) -> bool:
        """Check if a field exists.

        Parameters
        ----------
        key : str
            Field name.

        Returns
        -------
        bool
            True if the field exists (either as an MMG field or user field).

        Examples
        --------
        >>> "temperature" in mesh  # True if user field was set
        >>> "metric" in mesh       # True if metric field is set

        """
        if key in self._MMG_FIELDS:
            try:
                self[key]
            except KeyError:
                return False
            else:
                return True
        return self.has_user_field(key)

    # =========================================================================
    # User field operations (arbitrary fields for transfer)
    # =========================================================================

    def _materialize_lazy_field(self, name: str) -> bool:
        """Move one field from the lazy source into ``_user_fields``.

        Returns
        -------
        bool
            ``True`` if the field was found and the array length matched
            the current vertex count.

        """
        if self._lazy_source is None or not self._lazy_source.has_field(name):
            return False
        data = self._lazy_source.pop_field(name)
        n_vertices = len(self._impl.get_vertices())
        if data.shape[0] != n_vertices:
            return False
        self._user_fields[name] = data
        if self._lazy_source.is_empty():
            self._lazy_source = None
        return True

    def _materialize_all_lazy_fields(self) -> None:
        """Move all remaining lazy fields into ``_user_fields``."""
        if self._lazy_source is None:
            return
        n_vertices = len(self._impl.get_vertices())
        for name, arr in self._lazy_source.pop_all().items():
            if name not in self._user_fields and arr.shape[0] == n_vertices:
                self._user_fields[name] = arr
        self._lazy_source = None

    def set_user_field(self, name: str, values: NDArray[np.float64]) -> None:
        """Set a user-defined field for transfer during remeshing.

        Unlike MMG's built-in fields (metric, displacement, levelset), user fields
        are arbitrary data arrays that can be transferred to the new mesh after
        remeshing via interpolation.

        Parameters
        ----------
        name : str
            Field name (any string except reserved names like "metric").
        values : ndarray
            Field values, shape (n_vertices,) for scalars or
            (n_vertices, n_components) for vectors/tensors.

        Raises
        ------
        ValueError
            If the array's first dimension does not match the mesh's
            vertex count.

        Examples
        --------
        >>> mesh.set_user_field("temperature", temperature_array)
        >>> mesh.set_user_field("velocity", velocity_array)  # (N, 3) vector
        >>> mesh.remesh(hmax=0.1, transfer_fields=True)
        >>> new_temp = mesh.get_user_field("temperature")

        """
        n_vertices = len(self.get_vertices())
        values = np.asarray(values, dtype=np.float64)
        if values.shape[0] != n_vertices:
            msg = (
                f"Field '{name}' has {values.shape[0]} values but mesh "
                f"has {n_vertices} vertices"
            )
            raise ValueError(msg)
        self._user_fields[name] = values
        # Explicit set overrides any lazy field with the same name
        if self._lazy_source is not None and self._lazy_source.has_field(name):
            self._lazy_source._point_data.pop(name, None)  # ruff: ignore[private-member-access]

    def get_user_field(self, name: str) -> NDArray[np.float64]:
        """Get a user-defined field.

        Parameters
        ----------
        name : str
            Field name.

        Returns
        -------
        ndarray
            Field values at vertices.

        Raises
        ------
        KeyError
            If the field does not exist.

        """
        if name not in self._user_fields and not self._materialize_lazy_field(name):
            available = list(self._user_fields)
            if self._lazy_source is not None:
                available.extend(self._lazy_source.field_names())
            msg = f"User field '{name}' not found. Available: {available}"
            raise KeyError(msg)
        return self._user_fields[name]

    def get_user_fields(self) -> dict[str, NDArray[np.float64]]:
        """Get all user-defined fields.

        Returns
        -------
        dict[str, ndarray]
            Dictionary mapping field names to values.

        """
        self._materialize_all_lazy_fields()
        return dict(self._user_fields)

    def clear_user_fields(self) -> None:
        """Remove all user-defined fields."""
        self._user_fields.clear()
        if self._lazy_source is not None:
            self._lazy_source.invalidate()
            self._lazy_source = None

    def has_user_field(self, name: str) -> bool:
        """Check if a user field exists.

        Parameters
        ----------
        name : str
            Field name.

        Returns
        -------
        bool
            True if the field exists.

        """
        if name in self._user_fields:
            return True
        return self._lazy_source is not None and self._lazy_source.has_field(name)

    # =========================================================================
    # Geometry operations
    # =========================================================================

    @staticmethod
    def _compute_tetrahedra_volumes(
        vertices: NDArray[np.float64],
        tetrahedra: NDArray[np.int32],
    ) -> NDArray[np.float64]:
        """Compute volumes for an array of tetrahedra.

        Parameters
        ----------
        vertices : ndarray
            Vertex coordinates, shape (N, 3).
        tetrahedra : ndarray
            Tetrahedra connectivity, shape (M, 4).

        Returns
        -------
        ndarray
            Volume of each tetrahedron, shape (M,).

        """
        v0 = vertices[tetrahedra[:, 0]]
        v1 = vertices[tetrahedra[:, 1]]
        v2 = vertices[tetrahedra[:, 2]]
        v3 = vertices[tetrahedra[:, 3]]
        return np.abs(np.einsum("ij,ij->i", v1 - v0, np.cross(v2 - v0, v3 - v0))) / 6

    def _compute_triangle_areas(
        self,
        vertices: NDArray[np.float64],
        triangles: NDArray[np.int32],
    ) -> NDArray[np.float64]:
        """Compute areas for an array of triangles.

        Automatically handles 2D (shoelace formula) and 3D (cross product) cases.

        Parameters
        ----------
        vertices : ndarray
            Vertex coordinates, shape (N, 2) or (N, 3).
        triangles : ndarray
            Triangle connectivity, shape (M, 3).

        Returns
        -------
        ndarray
            Area of each triangle, shape (M,).

        """
        v0 = vertices[triangles[:, 0]]
        v1 = vertices[triangles[:, 1]]
        v2 = vertices[triangles[:, 2]]

        if self._kind == MeshKind.TRIANGULAR_2D:
            # 2D: use shoelace formula
            return 0.5 * np.abs(
                (v1[:, 0] - v0[:, 0]) * (v2[:, 1] - v0[:, 1])
                - (v2[:, 0] - v0[:, 0]) * (v1[:, 1] - v0[:, 1]),
            )
        # 3D: use cross product magnitude
        return 0.5 * np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1)

    def get_bounds(self) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
        """Get the bounding box of the mesh.

        Returns
        -------
        tuple[ndarray, ndarray]
            Tuple of (min_coords, max_coords), each shape (3,) for 3D
            or (2,) for 2D meshes.

        Raises
        ------
        ValueError
            If the mesh has no vertices.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> min_pt, max_pt = mesh.get_bounds()
        >>> print(f"Size: {max_pt - min_pt}")

        """
        vertices = self.get_vertices()
        if len(vertices) == 0:
            msg = "Cannot compute bounds for mesh with no vertices"
            raise ValueError(msg)
        return vertices.min(axis=0), vertices.max(axis=0)

    def get_center_of_mass(self) -> NDArray[np.float64]:
        """Get the centroid (center of mass) of the mesh.

        For volume meshes, computes volume-weighted centroid.
        For surface meshes, computes area-weighted centroid.
        For 2D meshes, computes area-weighted centroid.

        Returns
        -------
        ndarray
            Centroid coordinates, shape (3,) for 3D or (2,) for 2D.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> center = mesh.get_center_of_mass()
        >>> print(f"Center: {center}")

        """
        vertices = self.get_vertices()

        if self._kind == MeshKind.TETRAHEDRAL:
            tetrahedra = self.get_tetrahedra()
            if len(tetrahedra) == 0:
                return vertices.mean(axis=0)

            volumes = self._compute_tetrahedra_volumes(vertices, tetrahedra)
            v0 = vertices[tetrahedra[:, 0]]
            v1 = vertices[tetrahedra[:, 1]]
            v2 = vertices[tetrahedra[:, 2]]
            v3 = vertices[tetrahedra[:, 3]]
            centroids = (v0 + v1 + v2 + v3) / 4
            total_volume = volumes.sum()

            if total_volume < np.finfo(np.float64).tiny:
                return vertices.mean(axis=0)

            return (centroids * volumes[:, np.newaxis]).sum(axis=0) / total_volume

        triangles = self.get_triangles()
        if len(triangles) == 0:
            return vertices.mean(axis=0)

        areas = self._compute_triangle_areas(vertices, triangles)
        v0 = vertices[triangles[:, 0]]
        v1 = vertices[triangles[:, 1]]
        v2 = vertices[triangles[:, 2]]
        centroids = (v0 + v1 + v2) / 3
        total_area = areas.sum()

        if total_area < np.finfo(np.float64).tiny:
            return vertices.mean(axis=0)

        return (centroids * areas[:, np.newaxis]).sum(axis=0) / total_area

    def compute_volume(self) -> float:
        """Compute the total volume of the mesh.

        Only available for 3D volume meshes (TETRAHEDRAL).

        Returns
        -------
        float
            Total volume in mesh units cubed.

        Raises
        ------
        TypeError
            If mesh is not a 3D volume mesh.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> volume = mesh.compute_volume()
        >>> print(f"Volume: {volume:.2f} mm^3")

        """
        if self._kind != MeshKind.TETRAHEDRAL:
            msg = "compute_volume() is only available for TETRAHEDRAL meshes"
            raise TypeError(msg)

        vertices = self.get_vertices()
        tetrahedra = self.get_tetrahedra()

        if len(tetrahedra) == 0:
            return 0.0

        volumes = self._compute_tetrahedra_volumes(vertices, tetrahedra)
        return float(volumes.sum())

    def compute_surface_area(self) -> float:
        """Compute the total surface area of the mesh.

        For volume meshes (TETRAHEDRAL), computes boundary surface area
        (triangles stored in the mesh represent boundary faces).
        For surface meshes (TRIANGULAR_SURFACE), computes total area.
        For 2D meshes (TRIANGULAR_2D), computes total area.

        Returns
        -------
        float
            Total surface area in mesh units squared.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> area = mesh.compute_surface_area()
        >>> print(f"Surface area: {area:.2f} mm^2")

        """
        vertices = self.get_vertices()
        triangles = self.get_triangles()

        if len(triangles) == 0:
            return 0.0

        areas = self._compute_triangle_areas(vertices, triangles)
        return float(areas.sum())

    def get_diagonal(self) -> float:
        """Get the diagonal length of the bounding box.

        Returns
        -------
        float
            The diagonal length of the bounding box.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> diagonal = mesh.get_diagonal()
        >>> print(f"Bounding box diagonal: {diagonal:.2f}")

        """
        min_pt, max_pt = self.get_bounds()
        return float(np.linalg.norm(max_pt - min_pt))

    # =========================================================================
    # Topology queries
    # =========================================================================

    def get_adjacent_elements(self, idx: int) -> NDArray[np.int32]:
        """Get indices of elements adjacent to a given element.

        Parameters
        ----------
        idx : int
            Element index (1-based for MMG).

        Returns
        -------
        ndarray
            Indices of adjacent elements.

        """
        return self._impl.get_adjacent_elements(idx)

    def get_vertex_neighbors(self, idx: int) -> NDArray[np.int32]:
        """Get indices of vertices connected to a given vertex.

        Parameters
        ----------
        idx : int
            Vertex index (1-based for MMG).

        Returns
        -------
        ndarray
            Indices of neighboring vertices.

        """
        return self._impl.get_vertex_neighbors(idx)

    def get_element_quality(self, idx: int) -> float:
        """Get quality metric for a single element.

        Parameters
        ----------
        idx : int
            Element index (1-based for MMG).

        Returns
        -------
        float
            Quality metric (0-1, higher is better).

        """
        return self._impl.get_element_quality(idx)

    def get_element_qualities(self) -> NDArray[np.float64]:
        """Get quality metrics for all elements.

        Returns
        -------
        ndarray
            Quality metrics for all elements.

        """
        return self._impl.get_element_qualities()

    # =========================================================================
    # File I/O
    # =========================================================================

    def save(self, filename: str | Path) -> None:
        """Save mesh to file.

        Medit formats (.mesh, .meshb) are written directly by the MMG C
        library.  All other formats (.vtk, .vtu, .vtp, .stl, .obj, ...)
        are converted via PyVista.

        Parameters
        ----------
        filename : str or Path
            Output file path. Format determined by extension.

        """
        from mmgpy._remesh import NATIVE_MESH_EXTENSIONS  # ruff: ignore[import-outside-top-level]

        path = Path(filename)
        if path.suffix.lower() in NATIVE_MESH_EXTENSIONS:
            self._impl.save(str(path))
        else:
            # include_edges=True so MMG edges (ridges, boundaries) survive
            # the file round-trip when reading back via mmgpy.read.
            pv_mesh = self.to_pyvista(include_edges=True)
            # Attach user fields as point data
            self._materialize_all_lazy_fields()
            for name, arr in self._user_fields.items():
                pv_mesh.point_data[name] = arr
            # Cast PolyData → UnstructuredGrid for formats that require it
            if isinstance(pv_mesh, pv.PolyData) and path.suffix.lower() in {
                ".vtu",
                ".vtkhdf",
            }:
                pv_mesh = pv_mesh.cast_to_unstructured_grid()
            pv_mesh.save(str(path))

    def load_sol(self, filename: str | Path, channel: str = "metric") -> None:
        """Load a Medit solution file (.sol/.solb) and set the field on the mesh.

        Both text (.sol) and binary (.solb) formats are supported via the
        MMG C library.

        Parameters
        ----------
        filename : str or Path
            Path to a .sol or .solb file.
        channel : str, default "metric"
            Target sol channel: ``"metric"``, ``"levelset"``,
            ``"displacement"``, or ``"tensor"``. Use ``"levelset"`` when
            preparing the mesh for ``iso=1`` remeshing.

        """
        from mmgpy._remesh import _load_sol  # ruff: ignore[import-outside-top-level]

        _load_sol(self, filename, channel=channel)

    def save_sol(self, filename: str | Path) -> None:
        """Save the solution/metric field to a Medit .sol file.

        Both text (.sol) and binary (.solb) formats are supported via the
        MMG C library.

        Parameters
        ----------
        filename : str or Path
            Output path for the .sol or .solb file.

        """
        from mmgpy._remesh import _save_sol  # ruff: ignore[import-outside-top-level]

        _save_sol(self, filename)

    @property
    def solution_dim(self) -> int:
        """Dimension MMG uses when allocating sol blocks: 2 for 2D, 3 otherwise."""
        return 2 if self.kind == MeshKind.TRIANGULAR_2D else 3

    def load_all_sols(
        self,
        filename: str | Path,
    ) -> dict[str, NDArray[np.float64]]:
        """Read every vertex-located solution block from a Medit .sol file.

        Returns a dict keyed by type-prefixed positional names
        (``solution_0``, ``vector_1``, ``tensor_2``, ...) in file order.
        The Medit format does not carry user-defined names, so positional
        naming is the only round-trip-safe convention.

        For cell-located blocks (``SolAtTriangles`` / ``SolAtTetrahedra``)
        in text ``.sol`` files, use :meth:`mmgpy.MmgAccessor.load_all_sols`
        which routes through the Python parser; MMG's multi-sol C API only
        covers vertex blocks.

        Binary ``.solb`` is not supported: MMG's binary writer interleaves
        stray newlines that desynchronize the reader, so even single-channel
        ``.solb`` round-trips return garbage.

        Parameters
        ----------
        filename : str or Path
            Source path; ``.sol`` text format.

        Returns
        -------
        dict[str, NDArray[np.float64]]
            Mapping from generated name to numpy array. Scalar blocks are
            ``(N,)``; vector blocks are ``(N, dim)``; tensor blocks are
            ``(N, dim*(dim+1)/2)``.

        """
        _reject_unreliable_solb_multisol(filename)
        raw = self._impl.load_all_sols(filename)
        out: dict[str, NDArray[np.float64]] = {}
        type_counts = {1: 0, 2: 0, 3: 0}
        type_prefix = {1: "solution", 2: "vector", 3: "tensor"}
        for type_int, arr in raw:
            prefix = type_prefix[type_int]
            idx = type_counts[type_int]
            type_counts[type_int] += 1
            out[f"{prefix}_{idx}"] = np.asarray(arr, dtype=np.float64)
        return out

    def save_all_sols(
        self,
        filename: str | Path,
        arrays: dict[str, NDArray[np.float64]],
    ) -> None:
        """Write multiple vertex-located solution blocks to a Medit .sol file.

        Block types are inferred from each array's shape: 1D or ``(N, 1)``
        is scalar; ``(N, dim)`` is vector; ``(N, dim*(dim+1)/2)`` is tensor.
        All arrays must share the vertex count ``N``. Names are passed to
        the file order but Medit doesn't record them, so on round-trip the
        reader regenerates positional names.

        For cell-located blocks, use
        :meth:`mmgpy.MmgAccessor.save_all_sols`; MMG's multi-sol C API
        covers vertices only.

        Binary ``.solb`` is not supported: MMG's writer interleaves stray
        newlines into the binary stream that break the reader.

        Parameters
        ----------
        filename : str or Path
            Destination path; ``.sol`` text format.
        arrays : dict[str, NDArray[np.float64]]
            Solution blocks to write. Insertion order determines block
            order in the file.

        Raises
        ------
        ValueError
            If ``arrays`` is empty, or any block's shape does not match
            a scalar / vector / tensor layout for the mesh dimension.

        """
        from mmgpy._sol import infer_sol_type  # ruff: ignore[import-outside-top-level]

        _reject_unreliable_solb_multisol(filename)
        if not arrays:
            msg = "save_all_sols: arrays must contain at least one block"
            raise ValueError(msg)
        dim = self.solution_dim
        sols: list[tuple[int, NDArray[np.float64]]] = []
        for name, raw in arrays.items():
            arr = np.ascontiguousarray(raw, dtype=np.float64)
            try:
                t = infer_sol_type(arr, dim)
            except ValueError as exc:
                msg = f"save_all_sols: field {name!r}: {exc}"
                raise ValueError(msg) from exc
            sols.append((t, arr))
        self._impl.save_all_sols(filename, sols)

    # =========================================================================
    # Remeshing operations
    # =========================================================================

    def _prepare_field_transfer(
        self,
        transfer_fields: FieldTransferParam,
    ) -> tuple[
        dict[str, NDArray[np.float64]],
        NDArray[np.float64] | None,
        NDArray[np.int32] | None,
    ]:
        """Prepare for field transfer before remeshing.

        Returns
        -------
        tuple
            ``(fields_to_transfer, old_vertices, old_elements)``. The two
            array values are ``None`` when no transfer is requested.

        Raises
        ------
        KeyError
            If ``transfer_fields`` is a sequence containing a name that is
            not registered as a user field.

        """
        fields_to_transfer: dict[str, NDArray[np.float64]] = {}
        if not transfer_fields:
            return fields_to_transfer, None, None

        if transfer_fields is True:
            self._materialize_all_lazy_fields()
            fields_to_transfer = dict(self._user_fields)
        else:
            for name in transfer_fields:
                self._materialize_lazy_field(name)
                if name in self._user_fields:
                    fields_to_transfer[name] = self._user_fields[name]
                else:
                    msg = f"User field '{name}' not found for transfer"
                    raise KeyError(msg)

        if not fields_to_transfer:
            return fields_to_transfer, None, None

        # Field interpolation also runs after the in-place native call.
        import_module("mmgpy._transfer")
        old_vertices = self._impl.get_vertices().copy()
        if self._kind == MeshKind.TETRAHEDRAL:
            impl_3d = cast("MmgMesh3D", self._impl)
            old_elements = impl_3d.get_tetrahedra().copy()
        else:
            old_elements = self._impl.get_triangles().copy()

        return fields_to_transfer, old_vertices, old_elements

    def _execute_field_transfer(
        self,
        fields_to_transfer: dict[str, NDArray[np.float64]],
        old_vertices: NDArray[np.float64],
        old_elements: NDArray[np.int32],
        interpolation: str,
    ) -> None:
        """Execute field transfer after remeshing."""
        from mmgpy._transfer import transfer_fields as _transfer  # ruff: ignore[import-outside-top-level]

        new_vertices = self._impl.get_vertices()
        self._user_fields = _transfer(
            source_vertices=old_vertices,
            source_elements=old_elements,
            target_points=new_vertices,
            fields=fields_to_transfer,
            method=interpolation,
        )

    def _load_remesh_input_solution(
        self,
        input_sol: str | Path | NDArray[np.float64] | None,
    ) -> None:
        """Load file-based or array-based solution data before remeshing."""
        if input_sol is None:
            return
        if isinstance(input_sol, str | Path):
            self.load_sol(input_sol)
            return

        metric = np.asarray(input_sol, dtype=np.float64)
        if metric.ndim == 1:
            metric = metric.reshape(-1, 1)
        self["metric"] = metric

    def _update_fields_after_remesh(
        self,
        fields_to_transfer: dict[str, NDArray[np.float64]],
        old_vertices: NDArray[np.float64] | None,
        old_elements: NDArray[np.int32] | None,
        interpolation: str,
    ) -> None:
        """Transfer captured fields or discard fields invalidated by remeshing."""
        if fields_to_transfer and old_vertices is not None and old_elements is not None:
            self._execute_field_transfer(
                fields_to_transfer,
                old_vertices,
                old_elements,
                interpolation,
            )
            return

        self._user_fields.clear()
        if self._lazy_source is not None:
            self._lazy_source.invalidate()
            self._lazy_source = None

    def remesh(
        self,
        options: Mmg3DOptions | Mmg2DOptions | MmgSOptions | None = None,
        *,
        input_sol: str | Path | NDArray[np.float64] | None = None,
        progress: ProgressParam = True,
        transfer_fields: FieldTransferParam = False,
        interpolation: str = "linear",
        **kwargs: Any,  # ruff: ignore[any-type]
    ) -> RemeshResult:
        """Remesh the mesh in-place.

        Parameters
        ----------
        options : Mmg3DOptions | Mmg2DOptions | MmgSOptions, optional
            Options object for remeshing parameters.
        input_sol : str, Path, or ndarray, optional
            Solution data for adaptive remeshing.  Can be a path to a
            Medit .sol file, or a numpy array (scalar metric, Nx3/Nx6
            anisotropic tensor, or Nx2/Nx3 displacement vector).
        parameter_file : str or Path, optional
            Native MMG local-parameter file (``.mmg3d``, ``.mmg2d``, or
            ``.mmgs``). Explicit Python options are applied afterward and
            therefore take precedence.
        progress : bool | Callable[[ProgressEvent], bool] | None, default=True
            Progress reporting option:
            - True: Show Rich progress bar (default)
            - False or None: No progress reporting
            - Callable: Custom callback that receives ProgressEvent and returns
              True to continue or False to cancel
        transfer_fields : bool | Sequence[str] | None, default=False
            Transfer user-defined fields to the new mesh via interpolation:
            - False or None: No field transfer (default), clears existing user fields
            - True: Transfer all user fields
            - List of field names: Transfer only specified fields
        interpolation : str, default="linear"
            Interpolation method for field transfer:
            - "linear": Barycentric interpolation (recommended)
            - "nearest": Nearest vertex value
        **kwargs : float
            Individual remeshing parameters (hmin, hmax, hsiz, hausd, etc.).

        Returns
        -------
        RemeshResult
            Statistics from the remeshing operation.

        Raises
        ------
        CancellationError
            If the progress callback returns False to cancel the operation.
        TypeError
            If both an options object and keyword arguments are passed, or
            the options object's type does not match the mesh kind.
        ValueError
            If ``interpolation`` is not one of ``"linear"`` or ``"nearest"``.

        Notes
        -----
        Memory: When ``transfer_fields`` is enabled, the original mesh vertices
        and elements are copied before remeshing, temporarily doubling memory
        usage for large meshes.

        Surface meshes (TRIANGULAR_SURFACE): Field transfer uses 3D Delaunay
        triangulation for point location, which may not work well for nearly
        planar surface meshes. Consider using volumetric meshes for field transfer.

        Examples
        --------
        >>> mesh.remesh(hmax=0.1)  # Shows progress bar by default

        >>> mesh.remesh(hmax=0.1, progress=False)  # No progress bar

        >>> # Transfer fields during remeshing
        >>> mesh.set_user_field("temperature", temperature_array)
        >>> mesh.remesh(hmax=0.1, transfer_fields=True)
        >>> new_temp = mesh.get_user_field("temperature")

        >>> # Transfer specific fields
        >>> mesh.remesh(hmax=0.1, transfer_fields=["temperature", "velocity"])

        >>> def my_callback(event):
        ...     print(f"{event.phase}: {event.message}")
        ...     return True  # Continue
        >>> mesh.remesh(hmax=0.1, progress=my_callback)

        """
        from mmgpy._options import (  # ruff: ignore[import-outside-top-level]
            Mmg2DOptions,
            Mmg3DOptions,
            MmgSOptions,
        )
        from mmgpy._progress import CancellationError, _emit_event  # ruff: ignore[import-outside-top-level]

        parameter_file = kwargs.pop("parameter_file", None)
        self._load_remesh_input_solution(input_sol)

        # Validate interpolation method
        valid_methods = ("linear", "nearest")
        if interpolation not in valid_methods:
            msg = (
                f"Invalid interpolation method: {interpolation!r}. "
                f"Must be one of {valid_methods}"
            )
            raise ValueError(msg)

        if options is not None:
            if kwargs:
                msg = (
                    "Cannot pass both options object and keyword arguments. "
                    "Use one or the other."
                )
                raise TypeError(msg)

            options_type_map = {
                MeshKind.TETRAHEDRAL: Mmg3DOptions,
                MeshKind.TRIANGULAR_2D: Mmg2DOptions,
                MeshKind.TRIANGULAR_SURFACE: MmgSOptions,
            }
            expected_type = options_type_map[self._kind]
            if not isinstance(options, expected_type):
                msg = (
                    f"Expected {expected_type.__name__} for {self._kind.value} mesh, "
                    f"got {type(options).__name__}"
                )
                raise TypeError(msg)
            kwargs.update(options.to_dict())

        do_rcm = _pop_renum_redirect(kwargs)

        # Apply sizing constraints before remeshing
        if self._sizing_constraints:
            self._apply_sizing_to_metric()

        # Prepare field transfer
        fields_to_transfer, old_vertices, old_elements = self._prepare_field_transfer(
            transfer_fields,
        )

        # Resolve progress callback
        callback, reporter_ctx = _resolve_progress_callback(progress)

        with reporter_ctx if reporter_ctx is not None else nullcontext():
            # Emit progress events
            if not _emit_event(callback, "init", "start", "Initializing", progress=0.0):
                raise CancellationError(phase="init")

            initial_vertices = len(self._impl.get_vertices())

            if not _emit_event(callback, "options", "start", "Options", progress=0.0):
                raise CancellationError(phase="options")

            _emit_event(callback, "options", "complete", "Options set", progress=1.0)

            if not _emit_event(callback, "remesh", "start", "Remeshing", progress=0.0):
                raise CancellationError(phase="remesh")

            # Call raw C++ method and convert result
            stats = self._impl.remesh(
                parameter_file=parameter_file,
                **kwargs,
            )
            final_vertices = len(self._impl.get_vertices())

            self._update_fields_after_remesh(
                fields_to_transfer,
                old_vertices,
                old_elements,
                interpolation,
            )

            if do_rcm:
                from mmgpy._reorder import _apply_rcm_to_mesh  # ruff: ignore[import-outside-top-level]

                _apply_rcm_to_mesh(self)

            _emit_event(
                callback,
                "remesh",
                "complete",
                "Remeshing complete",
                progress=1.0,
                details={
                    "initial_vertices": initial_vertices,
                    "final_vertices": final_vertices,
                    "vertex_change": final_vertices - initial_vertices,
                },
            )
            return _dict_to_remesh_result(stats)

    def remesh_levelset(
        self,
        levelset: NDArray[np.float64],
        *,
        surface_only: bool = False,
        parameter_file: str | Path | None = None,
        progress: ProgressParam = True,
        **kwargs: Any,  # ruff: ignore[any-type]
    ) -> RemeshResult:
        """Remesh with level-set discretization.

        Parameters
        ----------
        levelset : ndarray
            Level-set field for each vertex.
        surface_only : bool, default=False
            If ``True``, split only the mesh boundary at the isovalue,
            corresponding to MMG's ``-lssurf`` / ``*_IPARAM_isosurf`` mode.
            The default ``False`` preserves full-domain level-set splitting.
        parameter_file : str or Path, optional
            Native MMG local-parameter file. Explicit Python options take
            precedence over settings loaded from the file.
        progress : bool | Callable[[ProgressEvent], bool] | None, default=True
            Progress reporting option:
            - True: Show Rich progress bar (default)
            - False or None: No progress reporting
            - Callable: Custom callback that receives ProgressEvent and returns
              True to continue or False to cancel
        **kwargs : float
            Additional remeshing parameters.

        Returns
        -------
        RemeshResult
            Statistics from the remeshing operation.

        Raises
        ------
        CancellationError
            If the progress callback returns False to cancel the operation.

        """
        from mmgpy._progress import CancellationError, _emit_event  # ruff: ignore[import-outside-top-level]

        do_rcm = _pop_renum_redirect(kwargs)

        callback, reporter_ctx = _resolve_progress_callback(progress)

        with reporter_ctx if reporter_ctx is not None else nullcontext():
            if not _emit_event(callback, "init", "start", "Initializing", progress=0.0):
                raise CancellationError(phase="init")

            initial_vertices = len(self._impl.get_vertices())

            if not _emit_event(callback, "options", "start", "Level-set", progress=0.0):
                raise CancellationError(phase="options")

            _emit_event(callback, "options", "complete", "Level-set set", progress=1.0)

            if not _emit_event(
                callback,
                "remesh",
                "start",
                "Level-set remeshing",
                progress=0.0,
            ):
                raise CancellationError(phase="remesh")

            stats = self._impl.remesh_levelset(  # type: ignore[arg-type]
                levelset,
                surface_only=surface_only,
                parameter_file=parameter_file,
                **kwargs,
            )
            final_vertices = len(self._impl.get_vertices())

            if do_rcm:
                from mmgpy._reorder import _apply_rcm_to_mesh  # ruff: ignore[import-outside-top-level]

                _apply_rcm_to_mesh(self)

            _emit_event(
                callback,
                "remesh",
                "complete",
                "Level-set complete",
                progress=1.0,
                details={
                    "initial_vertices": initial_vertices,
                    "final_vertices": final_vertices,
                    "vertex_change": final_vertices - initial_vertices,
                },
            )
            return _dict_to_remesh_result(stats)

    def remesh_optimize(
        self,
        *,
        progress: ProgressParam = True,
        verbose: int | None = None,
    ) -> RemeshResult:
        """Optimize mesh quality without changing topology.

        Only moves vertices to improve element quality.
        No points are inserted or removed.

        Parameters
        ----------
        progress : bool | Callable[[ProgressEvent], bool] | None, default=True
            Progress reporting option:
            - True: Show Rich progress bar (default)
            - False or None: No progress reporting
            - Callable: Custom callback
        verbose : int | None
            Verbosity level (-1=silent, 0=errors, 1=info).

        Returns
        -------
        RemeshResult
            Statistics from the remeshing operation.

        """
        opts: dict[str, Any] = {"optim": 1, "noinsert": 1}
        if verbose is not None:
            opts["verbose"] = verbose
        return self.remesh(progress=progress, **opts)

    def remesh_uniform(
        self,
        size: float,
        *,
        progress: ProgressParam = True,
        verbose: int | None = None,
    ) -> RemeshResult:
        """Remesh with uniform element size.

        Parameters
        ----------
        size : float
            Target edge size for all elements.
        progress : bool | Callable[[ProgressEvent], bool] | None, default=True
            Progress reporting option:
            - True: Show Rich progress bar (default)
            - False or None: No progress reporting
            - Callable: Custom callback
        verbose : int | None
            Verbosity level (-1=silent, 0=errors, 1=info).

        Returns
        -------
        RemeshResult
            Statistics from the remeshing operation.

        """
        opts: dict[str, Any] = {"hsiz": size}
        if verbose is not None:
            opts["verbose"] = verbose
        return self.remesh(progress=progress, **opts)

    def build_size_map(self, *, aniso: bool = False) -> NDArray[np.float64]:
        """Build a size map from the edges incident to each vertex.

        Wraps MMG's ``doSol`` entry point on each mesh kind. The resulting
        size map is stored on the underlying metric channel and also
        returned for direct inspection.

        Parameters
        ----------
        aniso : bool, default False
            If False, build an isotropic size map from the mean incident
            edge length (shape ``(n_vertices, 1)``). If True, build the
            anisotropic mesh-implied metric tensor (shape ``(n_vertices,
            6)`` for 3D / surface meshes, ``(n_vertices, 3)`` for 2D
            meshes). Scaling the returned tensor by a factor ``c``
            rescales target edge lengths by ``1/sqrt(c)``, so ``c > 1``
            refines and ``c < 1`` coarsens.

        Returns
        -------
        ndarray
            Per-vertex size map. See ``aniso`` for shape conventions.

        """
        return self._impl.build_size_map(aniso=aniso)

    def clean_iso_surface(self) -> None:
        """Remove isolated triangles / edges left after a level-set discretization.

        Wraps ``MMG3D_Clean_isoSurf`` / ``MMGS_Clean_isoSurf``. Modifies
        the mesh in place. Not available on 2D meshes, MMG2D has no
        equivalent entry point.

        Raises
        ------
        ValueError
            If called on a ``TRIANGULAR_2D`` mesh.

        """
        if self._kind == MeshKind.TRIANGULAR_2D:
            msg = (
                "clean_iso_surface() is not available for TRIANGULAR_2D meshes; "
                "MMG2D has no Clean_isoSurf entry point"
            )
            raise ValueError(msg)
        cast("MmgMesh3D | MmgMeshS", self._impl).clean_iso_surface()

    # =========================================================================
    # Local sizing constraints
    # =========================================================================

    def set_size_sphere(
        self,
        center: Sequence[float] | NDArray[np.float64],
        radius: float,
        size: float,
    ) -> None:
        """Set target edge size within a spherical region.

        Parameters
        ----------
        center : array-like
            Center point of the sphere.
        radius : float
            Radius of the sphere.
        size : float
            Target edge size within the sphere.

        """
        from mmgpy.sizing import SphereSize  # ruff: ignore[import-outside-top-level]

        center_arr = np.asarray(center, dtype=np.float64)
        self._sizing_constraints.append(SphereSize(center_arr, radius, size))

    def set_size_box(
        self,
        bounds: Sequence[Sequence[float]] | NDArray[np.float64],
        size: float,
    ) -> None:
        """Set target edge size within a box region.

        Parameters
        ----------
        bounds : array-like
            Bounding box as [[xmin, ymin, zmin], [xmax, ymax, zmax]].
        size : float
            Target edge size within the box.

        """
        from mmgpy.sizing import BoxSize  # ruff: ignore[import-outside-top-level]

        bounds_arr = np.asarray(bounds, dtype=np.float64)
        self._sizing_constraints.append(BoxSize(bounds_arr, size))

    def set_size_cylinder(
        self,
        point1: Sequence[float] | NDArray[np.float64],
        point2: Sequence[float] | NDArray[np.float64],
        radius: float,
        size: float,
    ) -> None:
        """Set target edge size within a cylindrical region.

        Only available for TETRAHEDRAL and TRIANGULAR_SURFACE meshes.

        Parameters
        ----------
        point1 : array-like
            First endpoint of the cylinder axis.
        point2 : array-like
            Second endpoint of the cylinder axis.
        radius : float
            Radius of the cylinder.
        size : float
            Target edge size within the cylinder.

        Raises
        ------
        TypeError
            If mesh is TRIANGULAR_2D.

        """
        if self._kind == MeshKind.TRIANGULAR_2D:
            msg = "set_size_cylinder() is not available for TRIANGULAR_2D meshes"
            raise TypeError(msg)

        from mmgpy.sizing import CylinderSize  # ruff: ignore[import-outside-top-level]

        point1_arr = np.asarray(point1, dtype=np.float64)
        point2_arr = np.asarray(point2, dtype=np.float64)
        self._sizing_constraints.append(
            CylinderSize(point1_arr, point2_arr, radius, size),
        )

    def set_size_from_point(
        self,
        point: Sequence[float] | NDArray[np.float64],
        near_size: float,
        far_size: float,
        influence_radius: float,
    ) -> None:
        """Set target edge size based on distance from a point.

        Parameters
        ----------
        point : array-like
            Reference point.
        near_size : float
            Target edge size at the reference point.
        far_size : float
            Target edge size at the influence radius.
        influence_radius : float
            Radius of influence.

        """
        from mmgpy.sizing import PointSize  # ruff: ignore[import-outside-top-level]

        point_arr = np.asarray(point, dtype=np.float64)
        self._sizing_constraints.append(
            PointSize(point_arr, near_size, far_size, influence_radius),
        )

    def clear_local_sizing(self) -> None:
        """Clear all local sizing constraints."""
        self._sizing_constraints.clear()

    def get_local_sizing_count(self) -> int:
        """Get the number of local sizing constraints.

        Returns
        -------
        int
            Number of sizing constraints.

        """
        return len(self._sizing_constraints)

    def apply_local_sizing(self) -> None:
        """Apply local sizing constraints to the metric field.

        This is called automatically before remeshing if sizing
        constraints have been added.
        """
        self._apply_sizing_to_metric()

    def _apply_sizing_to_metric(self) -> None:
        """Apply sizing constraints to the metric field."""
        if not self._sizing_constraints:
            return

        from mmgpy.sizing import apply_sizing_constraints  # ruff: ignore[import-outside-top-level]

        # apply_sizing_constraints expects a mesh object and sets the field directly
        apply_sizing_constraints(self._impl, self._sizing_constraints)

    # =========================================================================
    # Multi-material / local parameters / level-set base references
    # =========================================================================

    def set_local_parameters(
        self,
        parameters: Sequence[Mapping[str, Any]],
    ) -> None:
        """Set region-specific sizing parameters per reference.

        Wraps ``MMG{3D,2D,S}_Set_localParameter``. Each entry overrides the
        global ``hmin`` / ``hmax`` / ``hausd`` for entities carrying the
        matching reference, so the next ``remesh()`` call refines or
        coarsens that region differently from the rest of the mesh.

        Parameters
        ----------
        parameters : sequence of dict
            Each dict must carry:

            - ``"type"``: ``"vertex"``, ``"edge"``, ``"triangle"``, or
              ``"tetrahedron"`` (the latter only valid on 3D meshes).
            - ``"ref"``: reference number to target.
            - ``"hmin"`` / ``"hmax"``: local sizing bounds.
            - ``"hausd"``: local Hausdorff distance.

        Notes
        -----
        Specs are validated by :func:`_normalize_local_parameters`, which
        rejects entries that are missing required keys, have the wrong
        type, or use an entity type incompatible with this mesh's kind.

        """
        normalized = _normalize_local_parameters(parameters, self._kind)
        # The stub types this as list[LocalParameter] (a TypedDict); our
        # normalized dicts satisfy the same shape, only with broader value
        # types. Cast to silence mypy without losing the runtime check.
        self._impl.set_local_parameters(cast("list[Any]", normalized))

    def set_multi_materials(
        self,
        materials: Sequence[Mapping[str, Any]],
    ) -> None:
        """Configure multi-material discretization for level-set remeshing.

        Wraps ``MMG{3D,2D,S}_Set_multiMat``. Used together with
        ``remesh_levelset()`` to discretize an interface that separates more
        than two materials: each material specifies which interior reference
        gets assigned to its negative and positive sides.

        Parameters
        ----------
        materials : sequence of dict
            Each dict must carry:

            - ``"ref"``: material reference number on the input mesh.
            - ``"split"``: ``True`` / ``1`` to split this material along the
              level-set; ``False`` / ``0`` to leave it unsplit.
            - ``"ref_minus"`` / ``"ref_plus"``: output references for the
              negative and positive sides of the level-set inside this
              material. Required keys (use ``0`` as a placeholder when
              ``split`` is false; the values are then ignored by MMG).

        Notes
        -----
        Specs are validated by :func:`_normalize_multi_materials`, which
        rejects entries that are missing required keys or have the wrong
        type.

        """
        normalized = _normalize_multi_materials(materials)
        self._impl.set_multi_materials(normalized)

    def set_ls_base_references(
        self,
        references: Sequence[int],
    ) -> None:
        """Restrict level-set discretization to a subset of references.

        Wraps ``MMG{3D,2D,S}_Set_lsBaseReference``. Only the references in
        the list are eligible for splitting along the level-set during the
        next ``remesh_levelset()`` call; all others are preserved as-is.

        Parameters
        ----------
        references : sequence of int
            Reference numbers eligible for level-set splitting.

        Notes
        -----
        Entries are coerced via :func:`_normalize_ls_base_references`,
        which rejects values that cannot be converted to ``int``.

        """
        normalized = _normalize_ls_base_references(references)
        self._impl.set_ls_base_references(normalized)

    # =========================================================================
    # PyVista conversion
    # =========================================================================

    def to_pyvista(
        self,
        *,
        include_refs: bool = True,
        include_edges: bool = False,
        include_boundary: bool = False,
    ) -> pv.UnstructuredGrid | pv.PolyData:
        """Convert to PyVista mesh.

        Parameters
        ----------
        include_refs : bool
            Include reference markers as cell data.
        include_edges : bool
            Include MMG edges (ridges, boundary edges) as LINE cells in
            the output. Defaults to False so the returned mesh contains
            only the primary cell type (triangles or tetrahedra), which
            matches typical downstream code (matplotlib tripcolor, area
            computations, etc.). Set True for round-trip / file-save
            workflows that need to preserve edge markers.
        include_boundary : bool
            Include MMG3D boundary faces as TRIANGLE cells, with their
            references in ``cell_data["refs"]``. Ignored for MMG2D and MMGS.

        Returns
        -------
        pv.UnstructuredGrid | pv.PolyData
            PyVista mesh object.

        """
        from mmgpy._pyvista import to_pyvista as _to_pyvista  # ruff: ignore[import-outside-top-level]

        return _to_pyvista(
            self._impl,
            include_refs=include_refs,
            include_edges=include_edges,
            include_boundary=include_boundary,
        )

    @property
    def vtk(self) -> pv.UnstructuredGrid | pv.PolyData:
        """The PyVista mesh representation.

        This property provides direct access to the PyVista mesh for use with
        custom plotters or other PyVista operations.

        Returns
        -------
        pv.UnstructuredGrid | pv.PolyData
            PyVista mesh object.

        Examples
        --------
        >>> plotter = pv.Plotter()
        >>> plotter.add_mesh(mesh.vtk, show_edges=True)
        >>> plotter.show()

        """
        return self.to_pyvista()

    def plot(
        self,
        *,
        show_edges: bool = True,
        **kwargs: Any,  # ruff: ignore[any-type]
    ) -> None:
        """Plot the mesh using PyVista.

        Parameters
        ----------
        show_edges : bool
            Show mesh edges (default: True).
        **kwargs : Any
            Additional arguments passed to PyVista's plot() method.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> mesh.plot()  # Simple plot with edges

        >>> mesh.plot(color="blue", opacity=0.8)  # Custom styling

        """
        self.to_pyvista().plot(show_edges=show_edges, **kwargs)

    # =========================================================================
    # Validation
    # =========================================================================

    def validate(
        self,
        *,
        checks: Iterable[ValidationCheck] = _ALL_CHECKS,
        detailed: bool = False,
        strict: bool = False,
        min_quality: float = 0.1,
    ) -> bool | ValidationReport:
        """Validate the mesh and check for issues.

        Parameters
        ----------
        checks : iterable of {"geometry", "topology", "quality"}
            Which check families to run. Defaults to all three. Pass a
            subset (e.g. ``{"geometry"}``) to skip the others.
        detailed : bool
            If True, return a ValidationReport with detailed information.
            If False, return a simple boolean.
        strict : bool
            If True, raise ValidationError on any issue (including warnings).
        min_quality : float
            Minimum acceptable element quality (0-1).

        Returns
        -------
        bool | ValidationReport
            If detailed=False, returns True if valid, False otherwise.
            If detailed=True, returns full ValidationReport.

        Raises
        ------
        ValidationError
            If strict=True and any issues are found.
        ValueError
            If ``checks`` contains a name outside ``{"geometry", "topology",
            "quality"}``.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> if mesh.validate():
        ...     print("Mesh is valid")

        >>> report = mesh.validate(detailed=True)
        >>> print(f"Quality: {report.quality.mean:.3f}")

        >>> mesh.validate(checks={"geometry"})

        """
        from mmgpy._validation import (  # ruff: ignore[import-outside-top-level]
            ValidationError,
            validate_mesh_2d,
            validate_mesh_3d,
            validate_mesh_surface,
        )

        checks_set = frozenset(checks)
        unknown = checks_set - _ALL_CHECKS
        if unknown:
            msg = (
                f"unknown validation checks: {sorted(unknown)}; "
                f"expected a subset of {sorted(_ALL_CHECKS)}"
            )
            raise ValueError(msg)
        check_geometry = "geometry" in checks_set
        check_topology = "topology" in checks_set
        check_quality = "quality" in checks_set

        # Dispatch to the correct validation function based on mesh kind
        if self._kind == MeshKind.TETRAHEDRAL:
            report = validate_mesh_3d(
                cast("MmgMesh3D", self._impl),
                check_geometry=check_geometry,
                check_topology=check_topology,
                check_quality=check_quality,
                min_quality=min_quality,
            )
        elif self._kind == MeshKind.TRIANGULAR_2D:
            report = validate_mesh_2d(
                cast("MmgMesh2D", self._impl),
                check_geometry=check_geometry,
                check_topology=check_topology,
                check_quality=check_quality,
                min_quality=min_quality,
            )
        else:  # TRIANGULAR_SURFACE
            report = validate_mesh_surface(
                cast("MmgMeshS", self._impl),
                check_geometry=check_geometry,
                check_topology=check_topology,
                check_quality=check_quality,
                min_quality=min_quality,
            )

        # Handle strict mode - raise on any issues
        if strict and (report.errors or report.warnings):
            raise ValidationError(report)

        # Return report or boolean based on detailed flag
        if detailed:
            return report
        return report.is_valid

    # =========================================================================
    # Interactive editing
    # =========================================================================

    def edit_sizing(
        self,
        *,
        mode: str = "sphere",
        default_size: float = 0.01,
        default_radius: float = 0.1,
    ) -> None:
        """Launch interactive sizing editor.

        Opens a PyVista window for visually defining local sizing
        constraints by clicking on the mesh.

        Parameters
        ----------
        mode : str
            Initial interaction mode: "sphere", "box", "cylinder", or "point".
        default_size : float
            Default target edge size for constraints.
        default_radius : float
            Default radius for sphere and cylinder constraints.

        Examples
        --------
        >>> mesh = Mesh(vertices, cells)
        >>> mesh.edit_sizing()  # Opens interactive editor
        >>> mesh.remesh()  # Uses interactively defined sizing

        """
        from mmgpy.interactive import SizingEditor  # ruff: ignore[import-outside-top-level]

        editor = SizingEditor(self._impl)
        editor._current_size = default_size  # ruff: ignore[private-member-access]
        editor._current_radius = default_radius  # ruff: ignore[private-member-access]

        mode_map = {
            "sphere": editor.add_sphere_tool,
            "box": editor.add_box_tool,
            "cylinder": editor.add_cylinder_tool,
            "point": editor.add_point_tool,
        }

        if mode in mode_map:
            mode_map[mode]()

        editor.run()
        editor.apply_to_mesh()

    # =========================================================================
    # Context manager support
    # =========================================================================

    def __enter__(self) -> Self:
        """Enter the context manager.

        Returns
        -------
        Mesh
            The mesh instance.

        Examples
        --------
        >>> with Mesh(vertices, cells) as mesh:
        ...     mesh.remesh(hmax=0.1)
        ...     mesh.save("output.vtk")

        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        """Exit the context manager.

        Currently performs no cleanup, but provides a consistent API
        for resource management patterns.

        Returns
        -------
        bool
            False, to not suppress any exceptions.

        """
        return False

    @contextmanager
    def copy(self) -> Generator[Mesh, None, None]:
        """Create a working copy that is discarded on exit.

        Returns a context manager that yields a copy of the mesh.
        The copy can be freely modified without affecting the original.
        Use `update_from()` to apply changes from the copy to the original.

        Yields
        ------
        Mesh
            A copy of this mesh.

        Examples
        --------
        >>> original = Mesh(vertices, cells)
        >>> with original.copy() as working:
        ...     working.remesh(hmax=0.1)
        ...     if len(working.get_vertices()) < len(original.get_vertices()) * 2:
        ...         original.update_from(working)
        >>> # working is discarded on exit

        """
        vertices = self._impl.get_vertices().copy()

        if self._kind == MeshKind.TETRAHEDRAL:
            impl_3d = cast("MmgMesh3D", self._impl)
            cells = impl_3d.get_tetrahedra().copy()
        else:
            cells = self._impl.get_triangles().copy()

        yield Mesh(vertices, cells)

    def update_from(self, other: Mesh) -> None:
        """Update this mesh from another mesh's state.

        Replaces the vertices and elements of this mesh with those from
        the other mesh. Both meshes must be of the same kind.

        Parameters
        ----------
        other : Mesh
            The mesh to copy state from.

        Raises
        ------
        TypeError
            If the meshes are of different kinds.

        Examples
        --------
        >>> original = Mesh(vertices, cells)
        >>> with original.copy() as working:
        ...     working.remesh(hmax=0.1)
        ...     original.update_from(working)

        """
        if self._kind != other._kind:
            msg = f"Cannot update {self._kind.value} mesh from {other._kind.value} mesh"
            raise TypeError(msg)

        vertices, vertex_refs = other._impl.get_vertices_with_refs()
        triangles, triangle_refs = other._impl.get_triangles_with_refs()
        edges, edge_refs = other._impl.get_edges_with_refs()

        if self._kind == MeshKind.TETRAHEDRAL:
            other_impl = cast("MmgMesh3D", other._impl)
            self_impl = cast("MmgMesh3D", self._impl)
            tetrahedra, tetrahedra_refs = other_impl.get_tetrahedra_with_refs()
            self_impl.set_mesh_size(
                vertices=len(vertices),
                tetrahedra=len(tetrahedra),
                triangles=len(triangles),
                edges=len(edges),
            )
            self_impl.set_vertices(vertices, vertex_refs)
            self_impl.set_tetrahedra(tetrahedra, tetrahedra_refs)
            if len(triangles) > 0:
                self_impl.set_triangles(triangles, triangle_refs)
            if len(edges) > 0:
                self_impl.set_edges(edges, edge_refs)
        elif self._kind == MeshKind.TRIANGULAR_2D:
            impl_2d = cast("MmgMesh2D", self._impl)
            impl_2d.set_mesh_size(
                vertices=len(vertices),
                triangles=len(triangles),
                edges=len(edges),
            )
            impl_2d.set_vertices(vertices, vertex_refs)
            impl_2d.set_triangles(triangles, triangle_refs)
            if len(edges) > 0:
                impl_2d.set_edges(edges, edge_refs)
        else:  # TRIANGULAR_SURFACE
            impl_s = cast("MmgMeshS", self._impl)
            impl_s.set_mesh_size(
                vertices=len(vertices),
                triangles=len(triangles),
                edges=len(edges),
            )
            impl_s.set_vertices(vertices, vertex_refs)
            impl_s.set_triangles(triangles, triangle_refs)
            if len(edges) > 0:
                impl_s.set_edges(edges, edge_refs)


__all__ = [
    "Mesh",
    "MeshKind",
]
