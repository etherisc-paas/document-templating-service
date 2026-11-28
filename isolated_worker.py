"""Entry point of the isolated worker: `python -m isolated_worker` reads one job (JSON) on stdin, writes one result (JSON) on stdout."""
import asyncio
import json
import sys


def _main() -> int:
    job = json.loads(sys.stdin.read())
    import main as app  # heavy import (FastAPI app object is created but never served here)
    kind = job.get("kind")
    if kind == "render":
        result = app.render_document(job)
    elif kind == "lint":
        result = asyncio.run(app.lint_document_job(job))
    else:
        result = {"ok": False, "kind": "bad_job"}
    sys.stdout.write(json.dumps(result, default=str) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_main())
