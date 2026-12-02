"""Entry point of the isolated worker: `python -m isolated_worker` reads one job (JSON) on stdin, writes one result (JSON) on stdout."""
import asyncio
import json
import logging
import sys


def _main() -> int:
    logging.basicConfig(level=logging.INFO)  # as `import main` did before: the worker's INFO lines go to the service log
    job = json.loads(sys.stdin.read())
    import core as app  # light import: the web application (`main`) is not needed here and cost ~2 s per request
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
