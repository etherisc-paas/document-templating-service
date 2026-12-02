"""The isolated worker is a fresh Python process for every request. It must not import the web application: importing `main`
(FastAPI, requests, aiofiles, ...) cost about 2 seconds per document."""
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
HEAVY = ("fastapi", "starlette", "requests", "aiofiles", "uvicorn")


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code], cwd=APP_DIR, capture_output=True, text=True, timeout=60)


def test_core_does_not_import_the_web_stack():
    r = _run(f"import sys, core; bad = [m for m in {HEAVY!r} if m in sys.modules]; print(bad); sys.exit(1 if bad else 0)")
    assert r.returncode == 0, f"core imports the web stack: {r.stdout} {r.stderr[-300:]}"


def test_worker_path_does_not_import_the_web_stack():
    # what `python -m isolated_worker` does for a job, without needing a template
    r = _run(
        "import sys, isolated_worker, core;"
        f" bad = [m for m in {HEAVY!r} if m in sys.modules]; print(bad); sys.exit(1 if bad else 0)"
    )
    assert r.returncode == 0, f"worker imports the web stack: {r.stdout} {r.stderr[-300:]}"


def test_worker_uses_core_not_main():
    import ast

    tree = ast.parse((APP_DIR / "isolated_worker.py").read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert "core" in imported and "main" not in imported, imported


def test_main_still_exposes_the_moved_names():
    import core
    import main

    for name in ("render_document", "lint_document_job", "DictToObject", "build_jinja_env", "handle_template_error"):
        assert getattr(main, name) is getattr(core, name), name
