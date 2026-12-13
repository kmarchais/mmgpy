# Installation

## Requirements

- Python 3.11–3.14
- A supported operating system: Windows, macOS, or Linux

Python 3.15 support is pending compatible VTK wheels for PyVista and
HDF5/Simcoon wheels for the optional FEM integration.

## Installing from PyPI

The fastest way to install mmgpy:

=== "uv (recommended)"

    ```bash
    uv pip install mmgpy
    ```

=== "pip"

    ```bash
    pip install mmgpy
    ```

=== "pipx (CLI only)"

    ```bash
    pipx install mmgpy
    ```

Pre-built wheels are available for:

| Platform | Architectures   |
| -------- | --------------- |
| Windows  | x86_64          |
| macOS    | arm64, x86_64   |
| Linux    | x86_64, aarch64 |

PyPI wheels bundle MMG. Core remeshing and NumPy metric construction work without SciPy or PyVista.

## Optional SciPy features

Install `mmgpy[scipy]` for mesh motion, field transfer, validation, repair and Hessian recovery. To use these operations or Cuthill–McKee reordering on PyVista datasets, install both extras.

```bash
uv pip install "mmgpy[pyvista,scipy]"
```

The `ui` and `fem` extras already include SciPy. In a conda environment, use `conda install scipy`.

## Installing from conda-forge

If you use conda or mamba for scientific computing:

```bash
conda install -c conda-forge mmgpy
```

or with [pixi](https://pixi.sh/):

```bash
pixi add mmgpy
```

### PyPI vs conda-forge

|                   | PyPI (pip/uv)                 | conda-forge (Linux/macOS)           |
| ----------------- | ----------------------------- | ----------------------------------- |
| **Install speed** | Fast (pre-built wheels)       | Slower (solver + download)          |
| **Dependencies**  | Bundled (self-contained)      | Shared across packages              |
| **Disk usage**    | Larger (duplicate VTK/libs)   | Smaller in conda environments       |
| **Best for**      | Quick setup, isolated use, CI | Scientific stacks sharing VTK/NumPy |

Use **PyPI** for the fastest, most portable setup. Use **conda-forge** when you already have a conda environment with VTK, PyVista, or other scientific packages.

The default Laplacian propagator uses SciPy. For elasticity propagation, install the FEM extra, which also includes [fedoo](https://github.com/3MAH/fedoo).

```bash
uv pip install "mmgpy[fem]"
```

## Installing from Source

To install the latest development version:

```bash
pip install git+https://github.com/kmarchais/mmgpy.git
```

### Build Requirements

Building from source requires:

- CMake >= 3.25
- C++ compiler with C++17 support
- pybind11 >= 3.0.4
- scikit-build-core >= 1.0.0

## Verifying Installation

After installation, verify that mmgpy is working correctly:

<!-- codeblock-name: test_page -->

```python
import mmgpy

print(f"mmgpy version: {mmgpy.__version__}")
print(f"MMG version: {mmgpy.MMG_VERSION}")
```

Test basic functionality:

<!-- codeblock-name: test_page -->

```python
import numpy as np
import pyvista as pv
import mmgpy  # noqa: F401  -- registers the .mmg accessor

# Create a simple tetrahedral mesh
vertices = np.array(
    [
        [0, 0, 0],
        [1, 0, 0],
        [0, 1, 0],
        [0, 0, 1],
    ],
    dtype=np.float64,
)

tetrahedra = np.array([[0, 1, 2, 3]], dtype=np.int32)

mesh = pv.UnstructuredGrid({pv.CellType.TETRA: tetrahedra}, vertices)
print(f"Created mesh with {mesh.n_points} vertices ({mesh.mmg.kind.name})")
```

## Optional Dependencies

mmgpy works with several visualization and mesh I/O libraries:

| Package     | Purpose                                                        |
| ----------- | -------------------------------------------------------------- |
| pyvista     | 3D visualization and mesh conversion (installed with mmgpy)    |
| pyvista[io] | Pulls in meshio for extended file format support (`.msh`, ...) |
| rich        | Progress bars and formatted output                             |

## Troubleshooting

### Import Errors on Windows

If you encounter DLL loading errors on Windows:

1. Ensure Visual C++ Redistributable is installed
2. Try enabling debug mode to see DLL search paths:

<!-- codeblock-name: test_page -->

```python
import mmgpy

mmgpy.enable_debug()
```

### Debug Logging

Enable detailed logging to diagnose issues:

<!-- codeblock-name: test_page -->

```python
import mmgpy

mmgpy.enable_debug()  # Show all debug messages
# or
mmgpy.set_log_level("DEBUG")  # Equivalent
```
