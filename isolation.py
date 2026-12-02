"""Run work on attacker-influenced documents in a separate, resource-limited, killable process (SC-U04, SC-U05).

The web process never parses or renders an uploaded template itself: a template that loops forever, exhausts memory or crashes the
interpreter takes down a disposable worker, not the service and not the requests of other callers.

Two ways to get the disposable worker (ISOLATION_MODE):
* `zygote` (default): a helper process imports the document libraries once (zygote.py) and starts one child per job, which exits after
  the job. Same isolation as below, without paying ~1.2 s of imports for every document.
* `spawn`: a brand new Python process per job (`python -m isolated_worker`). Also the fallback if the helper cannot be started.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import resource
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import weakref
from typing import Any, Dict, Optional

logger = logging.getLogger("isolation")

TIMEOUT_S = float(os.environ.get("ISOLATED_TIMEOUT_S", "60"))
MAX_MEM_MB = int(os.environ.get("ISOLATED_MAX_MEM_MB", "640"))
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MODE = os.environ.get("ISOLATION_MODE", "zygote").strip().lower()          # zygote | spawn
MAX_CONCURRENT = max(1, int(os.environ.get("ISOLATED_MAX_CONCURRENT", "4")))  # jobs at the same time; more wait for a free slot
ZYGOTE_START_TIMEOUT_S = float(os.environ.get("ZYGOTE_START_TIMEOUT_S", "60"))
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


async def _run_spawn(job: Dict[str, Any], timeout_s: float | None = None) -> Dict[str, Any]:
    """Run `isolated_worker` in a new process with `job` on stdin. Returns the worker's JSON result, or {"ok": False, "kind": ...} on timeout/crash."""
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


# ---------------------------------------------------------------------------------------------------------------------------------
# Pre-warmed worker (zygote)
# ---------------------------------------------------------------------------------------------------------------------------------

class _ZygoteHandle:
    """The helper process. Started with plain subprocess + reader threads, so it does not depend on any event loop (the service
    may serve requests from several loops, e.g. in tests); only the per-job connection is asyncio."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.sock_path: Optional[str] = None
        self.sock_dir: Optional[str] = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.sock_path is not None and os.path.exists(self.sock_path)


_zy = _ZygoteHandle()
_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _semaphores.get(loop)
    if sem is None:
        sem = _semaphores[loop] = asyncio.Semaphore(MAX_CONCURRENT)
    return sem


def _pump(stream, prefix: str) -> None:
    """Forward the helper's output (the job processes log to its stderr) to the service log; never let the pipe fill up."""
    try:
        for line in iter(stream.readline, b""):
            logger.info("%s: %s", prefix, line.decode(errors="replace").rstrip())
    except (OSError, ValueError):
        pass


def _start_zygote_blocking() -> bool:
    with _zy.lock:
        if _zy.alive():
            return True
        _stop_zygote_locked()
        sock_dir = tempfile.mkdtemp(prefix="zygote-", dir=os.environ.get("ZYGOTE_DIR") or tempfile.gettempdir())  # mode 0700
        sock_path = os.path.join(sock_dir, "z.sock")
        env = _worker_env()
        env.update(ISOLATED_TIMEOUT_S=str(TIMEOUT_S), ISOLATED_MAX_MEM_MB=str(MAX_MEM_MB))
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "zygote", sock_path], cwd=APP_DIR, env=env, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as e:
            logger.error("zygote could not be started: %s", e)
            return False
        threading.Thread(target=_pump, args=(proc.stderr, "worker"), daemon=True).start()
        ready = threading.Event()

        def _read_stdout() -> None:
            first = True
            for line in iter(proc.stdout.readline, b""):
                text = line.decode(errors="replace").rstrip()
                if first and text.startswith("READY"):
                    first = False
                    logger.info("zygote %s", text)
                    ready.set()
                else:
                    logger.info("worker: %s", text)

        threading.Thread(target=_read_stdout, daemon=True).start()
        if not ready.wait(ZYGOTE_START_TIMEOUT_S) or proc.poll() is not None:
            logger.error("zygote did not become ready within %.0fs", ZYGOTE_START_TIMEOUT_S)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            return False
        _zy.proc, _zy.sock_path, _zy.sock_dir = proc, sock_path, sock_dir
        return True


def _stop_zygote_locked() -> None:
    proc, sock_dir = _zy.proc, _zy.sock_dir
    _zy.proc = _zy.sock_path = _zy.sock_dir = None
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if sock_dir:
        try:
            for name in os.listdir(sock_dir):
                os.unlink(os.path.join(sock_dir, name))
            os.rmdir(sock_dir)
        except OSError:
            pass


def shutdown() -> None:
    """Stop the helper process (service shutdown)."""
    with _zy.lock:
        _stop_zygote_locked()


async def start() -> bool:
    """Start the helper process now (service startup), so that the first document does not wait for it. Failure is not fatal."""
    if MODE != "zygote":
        return False
    return await asyncio.get_running_loop().run_in_executor(None, _start_zygote_blocking)


def _kill_group(pid: Optional[int]) -> None:
    if pid:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


async def _run_zygote(job: Dict[str, Any], timeout_s: float) -> Optional[Dict[str, Any]]:
    """Run the job in a child of the helper. Returns None if the helper is not available (the caller falls back to `spawn`)."""
    if not _zy.alive():
        if not await asyncio.get_running_loop().run_in_executor(None, _start_zygote_blocking):
            return None
    kind = job.get("kind")
    pid: Optional[int] = None
    writer = None
    try:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(_zy.sock_path), timeout=10)
        except (OSError, asyncio.TimeoutError):
            logger.warning("zygote not reachable, falling back to a new process for this job")
            return None
        try:
            greeting = await asyncio.wait_for(reader.readline(), timeout=10)
        except asyncio.TimeoutError:
            greeting = b""
        if not greeting.startswith(b"PID "):
            logger.error("isolated %s job: no pid from the job process", kind)
            return {"ok": False, "kind": "crash", "returncode": None}
        pid = int(greeting.split()[1])
        payload = json.dumps(job, default=str).encode()
        writer.write(struct.pack(">I", len(payload)) + payload)
        await writer.drain()

        async def _result() -> bytes:
            (n,) = struct.unpack(">I", await reader.readexactly(4))
            if n > MAX_OUTPUT_BYTES:
                raise ValueError("result too large")
            return await reader.readexactly(n)

        try:
            out = await asyncio.wait_for(_result(), timeout=timeout_s)
        except asyncio.TimeoutError:
            _kill_group(pid)
            logger.warning("isolated %s job killed after %.0fs", kind, timeout_s)
            return {"ok": False, "kind": "timeout", "timeout_s": timeout_s}
        except (asyncio.IncompleteReadError, ConnectionError, ValueError) as e:
            _kill_group(pid)
            logger.error("isolated %s job failed: %s", kind, type(e).__name__)
            return {"ok": False, "kind": "crash", "returncode": None}
        try:
            return json.loads(out.decode())
        except ValueError:
            return {"ok": False, "kind": "crash", "returncode": None}
    except BaseException:
        _kill_group(pid)  # cancelled (client went away) or any other error: the job process must not outlive the request
        raise
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass


async def run_isolated(job: Dict[str, Any], timeout_s: float | None = None) -> Dict[str, Any]:
    """Run `job` in a disposable, resource-limited worker. Returns the worker's JSON result, or {"ok": False, "kind": "timeout"|"crash"}."""
    timeout_s = timeout_s or TIMEOUT_S
    async with _semaphore():
        if MODE == "zygote":
            outcome = await _run_zygote(job, timeout_s)
            if outcome is not None:
                return outcome
        return await _run_spawn(job, timeout_s)

