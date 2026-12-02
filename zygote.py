"""Pre-warmed worker ("zygote"): imports the document libraries ONCE, then starts one disposable child per job.

Why: the isolated worker used to be a fresh Python process for every document and spent about 1.2 s importing docxtpl, python-docx,
lxml and pydantic before it touched the template. Gotenberg keeps LibreOffice running for the same reason.

What stays the same as with one new process per job (see isolation.py):
* every job runs in its OWN process, which exits after the job: nothing of one job (its data, its template, its memory) is visible to
  the next one, a template that loops forever, exhausts memory or crashes the interpreter only takes down that child
* the child has its own session (so the whole group can be killed), memory / CPU / file-size limits and no core dumps
* the zygote itself never reads a job: it only accepts a connection and forks. The child reads the job from the connection.
* the zygote has the same filtered environment as the old worker: no service secrets, no caller tokens

What is different: the child is forked from a process that already holds the imported libraries (copy-on-write). Those libraries are
the service's own code, not job data. The address-space limit of the child therefore counts them: limit = max(ISOLATED_MAX_MEM_MB,
size of the zygote + ISOLATED_JOB_MEM_MB).

Protocol on the unix socket (a private 0700 directory, same user only): the child sends `PID <n>\\n` (so the service can kill the
process group on a timeout), the service sends the job as a 4-byte big-endian length + JSON, the child answers the same way.
"""
from __future__ import annotations

import json
import logging
import os
import resource
import signal
import socket
import struct
import sys
import time
import traceback

logger = logging.getLogger("zygote")

TIMEOUT_S = float(os.environ.get("ISOLATED_TIMEOUT_S", "60"))
MAX_MEM_MB = int(os.environ.get("ISOLATED_MAX_MEM_MB", "640"))
JOB_MEM_MB = int(os.environ.get("ISOLATED_JOB_MEM_MB", "450"))
MAX_JOB_BYTES = int(os.environ.get("ISOLATED_MAX_JOB_MB", "64")) * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024


def _vm_size_mb() -> int:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmSize:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def _read_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(min(1 << 20, n - len(buf)))
        if not chunk:
            raise EOFError("connection closed")
        buf += chunk
    return bytes(buf)


def send_frame(conn: socket.socket, payload: bytes) -> None:
    conn.sendall(struct.pack(">I", len(payload)) + payload)


def read_frame(conn: socket.socket, limit: int) -> bytes:
    (n,) = struct.unpack(">I", _read_exact(conn, 4))
    if n > limit:
        raise ValueError(f"frame of {n} bytes exceeds the limit")
    return _read_exact(conn, n)


def _apply_limits(timeout_s: float, mem_bytes: int) -> None:
    os.setsid()
    resource.setrlimit(resource.RLIMIT_CPU, (int(timeout_s) + 5, int(timeout_s) + 10))
    resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (200 * 1024 * 1024, 200 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _child(conn: socket.socket, mem_bytes: int) -> None:
    """Runs in the forked child. Never returns: exits after the job."""
    code = 1
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # the handlers of the zygote are not the child's
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        _apply_limits(TIMEOUT_S, mem_bytes)  # the wall-clock timeout is enforced by the service, which kills this process group
        conn.sendall(f"PID {os.getpid()}\n".encode())
        job = json.loads(read_frame(conn, MAX_JOB_BYTES).decode())
        import isolated_worker

        result = isolated_worker.run_job(job)
        out = json.dumps(result, default=str).encode()
        if len(out) > MAX_OUTPUT_BYTES:
            raise ValueError("result too large")
        send_frame(conn, out)
        code = 0
    except BaseException:  # noqa: BLE001 - the child must always exit; the service sees EOF and reports a crash
        traceback.print_exc(file=sys.stderr)
    finally:
        try:
            conn.close()
        except OSError:
            pass
        os._exit(code)


def _warm_up() -> None:
    """Import everything a job needs and run one tiny render so that lazily imported modules are loaded too."""
    import tempfile
    import zipfile

    import jinja2

    import core

    # render_document replaces jinja2.Template for the duration of a render (the old worker lived for one document only).
    # Put the originals back so that no state of the warm-up render is inherited by the job processes.
    original_template = jinja2.Template
    try:
        import docxtpl.template as dt_template
        original_dt_template = getattr(dt_template, "Template", None)
    except Exception:  # noqa: BLE001
        dt_template, original_dt_template = None, None

    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:body><w:p><w:r><w:t>{{ warm.up }}</w:t></w:r></w:p></w:body></w:document>')
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "warmup.docx")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", ct)
            z.writestr("_rels/.rels", rels)
            z.writestr("word/document.xml", doc)
        try:
            core.render_document({"file_path": path, "filename": "warmup.docx", "data": {"warm": {"up": "x"}}})
        finally:
            jinja2.Template = original_template
            if dt_template is not None and original_dt_template is not None:
                dt_template.Template = original_dt_template


def serve(sock_path: str) -> int:
    logging.basicConfig(level=logging.INFO)
    started = time.perf_counter()
    try:
        _warm_up()
    except Exception:  # noqa: BLE001 - a failed warm-up only costs time on the first job
        logger.warning("warm-up failed (the first job will be slower): %s", traceback.format_exc().splitlines()[-1])
    mem_bytes = max(MAX_MEM_MB, _vm_size_mb() + JOB_MEM_MB) * 1024 * 1024

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o600)
    srv.listen(16)
    srv.settimeout(2.0)

    def _on_child_exit(signum, frame):  # reap children; report the ones that did not end normally
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return
            if os.WIFSIGNALED(status):
                logger.warning("job process %s ended by signal %s", pid, os.WTERMSIG(status))

    signal.signal(signal.SIGCHLD, _on_child_exit)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    parent = os.getppid()
    print(f"READY {time.perf_counter() - started:.2f}s vm={_vm_size_mb()}MB", flush=True)

    while True:
        if os.getppid() != parent:  # the service is gone: do not linger
            return 0
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except InterruptedError:
            continue
        except OSError:
            continue
        pid = os.fork()
        if pid == 0:
            srv.close()
            _child(conn, mem_bytes)  # never returns
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python -m zygote SOCKET_PATH", file=sys.stderr)
        sys.exit(2)
    sys.exit(serve(sys.argv[1]))
