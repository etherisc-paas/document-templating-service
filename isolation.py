"""Run work on attacker-influenced documents in a separate, resource-limited, killable process (SC-U04, SC-U05).

The web process never parses or renders an uploaded template itself: a template that loops forever, exhausts memory or crashes the
interpreter takes down a disposable worker, not the service and not the requests of other callers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import resource
import signal
import sys
from typing import Any, Dict

logger = logging.getLogger("isolation")

TIMEOUT_S = float(os.environ.get("ISOLATED_TIMEOUT_S", "60"))
MAX_MEM_MB = int(os.environ.get("ISOLATED_MAX_MEM_MB", "640"))
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _limits(timeout_s: float):
    def apply():
        os.setsid()
        mem = MAX_MEM_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_CPU, (int(timeout_s) + 5, int(timeout_s) + 10))
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_FSIZE, (200 * 1024 * 1024, 200 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


def _worker_env() -> Dict[str, str]:
    keep = ("PATH", "LANG", "LC_ALL", "SCRATCH_DIR", "UNDEFINED_BEHAVIOR", "LOG_LEVEL", "TZ",
            # settings of the template policy (template_policy.py): the worker reads them when it starts
            "TEMPLATE_POLICY", "TEMPLATE_ALLOWED_FILTERS", "TEMPLATE_ALLOWED_TESTS", "TEMPLATE_MAX_NODES", "TEMPLATE_MAX_DEPTH", "TEMPLATE_MAX_LOOP_DEPTH")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(HOME="/tmp", PYTHONDONTWRITEBYTECODE="1", MALLOC_ARENA_MAX="2", PYTHONPATH=APP_DIR)
    return env


async def run_isolated(job: Dict[str, Any], timeout_s: float | None = None) -> Dict[str, Any]:
    """Run `isolated_worker` with `job` on stdin. Returns the worker's JSON result, or {"ok": False, "kind": ...} on timeout/crash."""
    timeout_s = timeout_s or TIMEOUT_S
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "isolated_worker",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=APP_DIR, env=_worker_env(), preexec_fn=_limits(timeout_s),
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(job, default=str).encode()), timeout=timeout_s)
    except asyncio.TimeoutError:
        _kill(proc)
        await proc.wait()
        logger.warning("isolated %s job killed after %.0fs", job.get("kind"), timeout_s)
        return {"ok": False, "kind": "timeout", "timeout_s": timeout_s}
    except BaseException:
        _kill(proc)
        raise
    if err:
        for line in err.decode(errors="replace").splitlines()[-20:]:
            logger.info("worker: %s", line)
    if proc.returncode != 0 or not out or len(out) > MAX_OUTPUT_BYTES:
        sig = -proc.returncode if proc.returncode and proc.returncode < 0 else None
        logger.error("isolated %s job failed: rc=%s signal=%s", job.get("kind"), proc.returncode, sig)
        return {"ok": False, "kind": "crash", "returncode": proc.returncode, "signal": sig}
    try:
        return json.loads(out.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "kind": "crash", "returncode": proc.returncode}


def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
