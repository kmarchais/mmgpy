"""Imports shared by operations that need the optional SciPy extra."""

try:
    from scipy import sparse
    from scipy.sparse import csgraph, csr_matrix
    from scipy.sparse.linalg import spsolve
    from scipy.spatial import Delaunay, cKDTree
except ModuleNotFoundError as exc:
    if exc.name != "scipy":
        raise
    msg = (
        "This operation requires SciPy. Install it with "
        'pip install "mmgpy[scipy]" or conda install scipy.'
    )
    raise ModuleNotFoundError(msg, name="scipy") from exc

__all__ = ["Delaunay", "cKDTree", "csgraph", "csr_matrix", "sparse", "spsolve"]
