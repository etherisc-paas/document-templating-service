"""Runs one job on an untrusted document. Two ways to get here:

* `python -m isolated_worker` (ISOLATION_MODE=spawn, and the fallback): a fresh process reads one job (JSON) on stdin and writes
  one result (JSON) on stdout.
* the pre-warmed worker (zygote.py): a forked child of a process that already imported `core` calls `run_job` directly.
"""
import asyncio
import json
import logging
import sys
from typing import Any, Dict


def run_job(job: Dict[str, Any]) -> Dict[str, Any]:
    import core as app  # light import: the web application (`main`) is not needed here and cost ~2 s per request
    kind = job.get("kind")
    if kind == "render":
        return app.render_document(job)
    if kind == "lint":
        return asyncio.run(app.lint_document_job(job))
    return {"ok": False, "kind": "bad_job"}


def _main() -> int:
    logging.basicConfig(level=logging.INFO)  # as `import main` did before: the worker's INFO lines go to the service log
    job = json.loads(sys.stdin.read())
    result = run_job(job)
    sys.stdout.write(json.dumps(result, default=str) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_main())
