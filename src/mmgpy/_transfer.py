"""Field transfer utilities for mesh-to-mesh interpolation.

Use ``transfer_fields`` to share a spatial search across scalar, vector and
tensor fields on the same vertices.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from mmgpy._scipy import Delaunay, cKDTree

if TYPE_CHECKING:
    from numpy.typing import NDArray

_TOLERANCE = 1e-15
_TETRA_VERTICES = 4


def _compute_barycentric_tetra(
    points: NDArray[np.float64],
    tetra_vertices: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Compute barycentric coordinates for points in tetrahedra.

    Parameters
    ----------
    points : ndarray
        Query points, shape (n_points, 3).
    tetra_vertices : ndarray
        Tetrahedron vertices, shape (n_points, 4, 3).
        Each row contains the 4 vertices of the tetrahedron containing
        the corresponding point.

    Returns
    -------
    ndarray
        Barycentric coordinates, shape (n_points, 4).
        Each row sums to 1 and represents the weight of each tetrahedron vertex.

    """
    v0 = tetra_vertices[:, 0]
    v1 = tetra_vertices[:, 1]
    v2 = tetra_vertices[:, 2]
    v3 = tetra_vertices[:, 3]

    e1 = v1 - v0
    e2 = v2 - v0
    e3 = v3 - v0
    p = points - v0

    det = np.einsum("ij,ij->i", e1, np.cross(e2, e3))
    det = np.where(np.abs(det) < _TOLERANCE, _TOLERANCE, det)

    b1 = np.einsum("ij,ij->i", p, np.cross(e2, e3)) / det
    b2 = np.einsum("ij,ij->i", e1, np.cross(p, e3)) / det
    b3 = np.einsum("ij,ij->i", e1, np.cross(e2, p)) / det
    b0 = 1.0 - b1 - b2 - b3

    return np.column_stack([b0, b1, b2, b3])


def _compute_barycentric_tri(
    points: NDArray[np.float64],
    tri_vertices: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Compute barycentric coordinates for points in triangles.

    Parameters
    ----------
    points : ndarray
        Query points, shape (n_points, 2) or (n_points, 3).
    tri_vertices : ndarray
        Triangle vertices, shape (n_points, 3, dim).
        Each row contains the 3 vertices of the triangle containing
        the corresponding point.

    Returns
    -------
    ndarray
        Barycentric coordinates, shape (n_points, 3).

    """
    v0 = tri_vertices[:, 0]
    v1 = tri_vertices[:, 1]
    v2 = tri_vertices[:, 2]

    e0 = v1 - v0
    e1 = v2 - v0
    p = points - v0

    d00 = np.einsum("ij,ij->i", e0, e0)
    d01 = np.einsum("ij,ij->i", e0, e1)
    d11 = np.einsum("ij,ij->i", e1, e1)
    d20 = np.einsum("ij,ij->i", p, e0)
    d21 = np.einsum("ij,ij->i", p, e1)

    denom = d00 * d11 - d01 * d01
    denom = np.where(np.abs(denom) < _TOLERANCE, _TOLERANCE, denom)

    b1 = (d11 * d20 - d01 * d21) / denom
    b2 = (d00 * d21 - d01 * d20) / denom
    b0 = 1.0 - b1 - b2

    return np.column_stack([b0, b1, b2])


def _field_columns(
    fields: dict[str, NDArray[np.float64]],
    n_vertices: int,
) -> dict[str, NDArray[np.float64]]:
    """Put scalar and vector fields in the same layout.

    Returns
    -------
    dict[str, ndarray]
        Each field has one row per vertex and one column per component.

    """
    columns = {}
    for name, field in fields.items():
        values = np.atleast_2d(field)
        columns[name] = values.T if values.shape == (1, n_vertices) else values
    return columns


def interpolate_field(
    source_vertices: NDArray[np.float64],
    source_elements: NDArray[np.int32],
    target_points: NDArray[np.float64],
    field: NDArray[np.float64],
    *,
    method: str = "linear",
) -> NDArray[np.float64]:
    """Interpolate a field from source mesh to target points.

    Parameters
    ----------
    source_vertices : ndarray
        Vertices of the source mesh, shape (n_source_vertices, dim).
    source_elements : ndarray
        Element connectivity of the source mesh.
        Shape (n_elements, 4) for tetrahedra or (n_elements, 3) for triangles.
    target_points : ndarray
        Points where field values are needed, shape (n_target_points, dim).
    field : ndarray
        Field values at source vertices, shape (n_source_vertices,) or
        (n_source_vertices, n_components).
    method : str, default="linear"
        Interpolation method: "linear" for barycentric interpolation,
        "nearest" for nearest vertex interpolation.

    Returns
    -------
    ndarray
        Interpolated field values at target points.
        Singleton dimensions are squeezed.

    """
    return transfer_fields(
        source_vertices,
        source_elements,
        target_points,
        {"field": field},
        method=method,
    )["field"]


def transfer_fields(
    source_vertices: NDArray[np.float64],
    source_elements: NDArray[np.int32],
    target_points: NDArray[np.float64],
    fields: dict[str, NDArray[np.float64]],
    *,
    method: str = "linear",
) -> dict[str, NDArray[np.float64]]:
    """Transfer multiple fields from source mesh to target points.

    Parameters
    ----------
    source_vertices : ndarray
        Vertices of the source mesh.
    source_elements : ndarray
        Element connectivity of the source mesh.
    target_points : ndarray
        Points where field values are needed.
    fields : dict[str, ndarray]
        Dictionary mapping field names to field values at source vertices.
    method : str, default="linear"
        "linear" uses barycentric weights inside the convex hull and nearest
        vertices outside. "nearest" uses the closest vertex for every target
        and does not require a triangulation.

    Returns
    -------
    dict[str, ndarray]
        Interpolated values with singleton axes squeezed. Linear interpolation
        returns float64 arrays. Nearest preserves each field's dtype.

    Raises
    ------
    ValueError
        If fields are supplied without any source vertices.

    Examples
    --------
    >>> result = transfer_fields(
    ...     source_vertices=old_vertices,
    ...     source_elements=old_tetrahedra,
    ...     target_points=new_vertices,
    ...     fields={
    ...         "temperature": temperature,
    ...         "velocity": velocity,
    ...     },
    ... )
    >>> new_temperature = result["temperature"]

    """
    if not fields:
        return {}
    if not len(source_vertices):
        msg = "Field transfer requires at least one source vertex"
        raise ValueError(msg)

    fields = _field_columns(fields, len(source_vertices))
    if method == "nearest":
        _, nearest = cKDTree(source_vertices).query(target_points)
        return {name: field[nearest].squeeze() for name, field in fields.items()}

    delaunay = Delaunay(source_vertices)
    simplex = delaunay.find_simplex(target_points)
    inside = np.flatnonzero(simplex >= 0)
    outside = np.flatnonzero(simplex < 0)
    result = {
        name: np.empty((len(target_points), field.shape[1]), dtype=np.float64)
        for name, field in fields.items()
    }

    if inside.size:
        indices = delaunay.simplices[simplex[inside]]
        bary_fn = (
            _compute_barycentric_tetra
            if source_elements.shape[1] == _TETRA_VERTICES
            else _compute_barycentric_tri
        )
        weights = bary_fn(target_points[inside], source_vertices[indices])
        for name, field in fields.items():
            result[name][inside] = np.einsum("ij,ijk->ik", weights, field[indices])

    if outside.size:
        _, nearest = cKDTree(source_vertices).query(target_points[outside])
        for name, field in fields.items():
            result[name][outside] = field[nearest]

    return {name: values.squeeze() for name, values in result.items()}


__all__ = [
    "interpolate_field",
    "transfer_fields",
]
