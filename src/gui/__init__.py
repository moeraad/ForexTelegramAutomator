"""Desktop GUI package (PySide6).

Importing this package pins the BLAS thread pool to one thread. numpy
(pulled in by pyqtgraph / qfluentwidgets — the GUI never calls it
directly) loads OpenBLAS, which reserves a buffer per CPU core at import:
~490 MB of committed memory on a 16-core machine, ~10 MB with one thread.
The GUI does no linear algebra, so nothing is lost. Must run before the
first ``import numpy``, which is why it lives here and not in app.py.
``setdefault`` so an operator can still override it from the environment.
"""
import os as _os

for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    _os.environ.setdefault(_var, "1")
