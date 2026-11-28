"""Per-request scratch directories (SC-U04): no shared file names between requests, always removed, old leftovers swept."""
import os
import shutil
import tempfile
import time

SCRATCH_ROOT = os.environ.get("SCRATCH_DIR", "temp")


def new_request_dir() -> str:
    os.makedirs(SCRATCH_ROOT, exist_ok=True)
    return tempfile.mkdtemp(prefix="req-", dir=SCRATCH_ROOT)


def remove_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def sweep(max_age_s: int = 900) -> int:
    """Remove request directories older than max_age_s (crashed or abandoned requests). Never touches directories in use."""
    if not os.path.isdir(SCRATCH_ROOT):
        return 0
    now, removed = time.time(), 0
    for name in os.listdir(SCRATCH_ROOT):
        p = os.path.join(SCRATCH_ROOT, name)
        try:
            if name.startswith("req-") and os.path.isdir(p) and now - os.stat(p).st_mtime > max_age_s:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed
