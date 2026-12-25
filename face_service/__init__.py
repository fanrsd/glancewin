import os

# Must run before numpy loads. OpenBLAS otherwise commits ~30 MB per logical
# core for a thread pool this app never uses (inference runs in OpenCV).
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
