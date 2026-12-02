"""The pre-warmed worker (zygote): one disposable child per job, started from a helper that imported the libraries once.

These tests check that this keeps every property of "a new process per job" (own process that exits, killed on timeout, no secrets,
limits) and that the service keeps working when the helper dies or cannot start. Linux only (/proc)."""
import asyncio
import os
import signal
import socket
import struct
import threading
import time
import zipfile

import pytest

import isolation

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")

CT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
      '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')


def make_docx(path, text):
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CT)
        z.writestr("_rels/.rels", RELS)
        z.writestr("word/document.xml", doc)


def render_job(tmp_path, text, data, name="t.docx"):
    f = tmp_path / name
    make_docx(f, text)
    return {"kind": "render", "file_path": str(f), "filename": name, "data": data}


def doc_text(job):
    import re

    with zipfile.ZipFile(job["file_path"]) as z:
        return re.sub(r"<[^>]+>", "", z.read("word/document.xml").decode())


def children_of(pid):
    out = []
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                with open(f"/proc/{p}/stat") as f:
                    if int(f.read().rsplit(")", 1)[1].split()[1]) == pid:
                        out.append(int(p))
            except (OSError, ValueError, IndexError):
                pass
    return out


@pytest.fixture(autouse=True)
def fresh_helper(monkeypatch):
    monkeypatch.setattr(isolation, "MODE", "zygote")
    isolation.shutdown()
    yield
    isolation.shutdown()


def run(job, **kw):
    return asyncio.run(isolation.run_isolated(job, **kw))


def test_a_job_runs_in_the_prewarmed_worker_and_returns_the_result(tmp_path):
    job = render_job(tmp_path, "Hello {{ name }}", {"name": "World"})
    assert run(job) == {"ok": True}
    assert "Hello World" in doc_text(job)
    assert isolation._zy.alive()


def test_every_job_is_its_own_process_that_exits_afterwards():
    run({"kind": "bad_job"})  # starts the helper
    zpid = isolation._zy.proc.pid
    pids = []
    for _ in range(3):
        s = socket.socket(socket.AF_UNIX)
        s.connect(isolation._zy.sock_path)
        greeting = s.makefile("rb").readline()
        pids.append(int(greeting.split()[1]))
        payload = b'{"kind": "bad_job"}'
        s.sendall(struct.pack(">I", len(payload)) + payload)
        (n,) = struct.unpack(">I", s.recv(4))
        assert b"bad_job" in s.recv(n)
        s.close()
    assert len(set(pids)) == 3 and zpid not in pids          # a new process every time, never the helper itself
    time.sleep(0.5)
    assert not any(os.path.exists(f"/proc/{p}") for p in pids)  # and each one is gone after its job
    assert children_of(zpid) == []


def test_a_job_sees_nothing_of_the_previous_one(tmp_path):
    first = render_job(tmp_path, "secret is {{ secret }}", {"secret": "AAA-CUSTOMER-DATA"}, "a.docx")
    assert run(first) == {"ok": True} and "AAA-CUSTOMER-DATA" in doc_text(first)
    second = render_job(tmp_path, "secret is {{ secret }}", {}, "b.docx")
    assert run(second) == {"ok": True}
    assert "AAA-CUSTOMER-DATA" not in doc_text(second)


def test_runaway_template_is_killed_at_the_timeout_and_nothing_is_left(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMPLATE_POLICY", "off")  # these tests need a template the policy would refuse; the helper inherits this setting
    job = render_job(tmp_path, "{% for a in big %}{% for b in big %}{% endfor %}{% endfor %}", {"big": list(range(100000))})  # runs "forever" without needing range()
    run({"kind": "bad_job"})
    zpid = isolation._zy.proc.pid
    t0 = time.time()
    out = run(job, timeout_s=2.0)
    assert out["ok"] is False and out["kind"] == "timeout"
    assert time.time() - t0 < 8
    time.sleep(0.5)
    assert children_of(zpid) == []                                # the job process (its whole group) is gone
    assert run(render_job(tmp_path, "ok {{ a }}", {"a": 1}, "c.docx")) == {"ok": True}  # and the service keeps working


def test_a_job_process_killed_from_outside_is_reported_as_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMPLATE_POLICY", "off")
    job = render_job(tmp_path, "{% for a in big %}{% for b in big %}{% endfor %}{% endfor %}", {"big": list(range(100000))})  # runs "forever" without needing range()
    run({"kind": "bad_job"})
    zpid = isolation._zy.proc.pid

    time.sleep(0.5)                         # let the priming job's process finish and be reaped
    before = set(children_of(zpid))

    def killer():
        for _ in range(100):
            kids = [k for k in children_of(zpid) if k not in before]   # only a process that started for THIS job
            if kids:
                time.sleep(0.3)
                try:
                    os.kill(kids[0], signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return
            time.sleep(0.1)

    threading.Thread(target=killer, daemon=True).start()
    out = run(job, timeout_s=20.0)
    assert out["ok"] is False and out["kind"] == "crash"
    assert run(render_job(tmp_path, "ok {{ a }}", {"a": 1}, "d.docx")) == {"ok": True}


def test_memory_limit_stops_a_job_that_allocates_too_much(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMPLATE_POLICY", "off")
    job = render_job(tmp_path, "{{ 'x' * 3000000000 }}", {})
    out = run(job, timeout_s=30.0)
    assert out.get("ok") is False                                  # MemoryError inside the child, reported as an error or a crash
    assert run(render_job(tmp_path, "ok {{ a }}", {"a": 1}, "e.docx")) == {"ok": True}


def test_the_helper_is_restarted_when_it_dies(tmp_path):
    assert run(render_job(tmp_path, "a {{ x }}", {"x": 1}, "f.docx")) == {"ok": True}
    old = isolation._zy.proc
    os.killpg(old.pid, signal.SIGKILL)
    old.wait()
    assert run(render_job(tmp_path, "a {{ x }}", {"x": 2}, "g.docx")) == {"ok": True}
    assert isolation._zy.proc is not old and isolation._zy.alive()


def test_falls_back_to_a_new_process_when_the_helper_cannot_start(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "_start_zygote_blocking", lambda: False)
    job = render_job(tmp_path, "Hello {{ name }}", {"name": "Fallback"})
    assert run(job) == {"ok": True}
    assert "Hello Fallback" in doc_text(job)


def test_spawn_mode_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "MODE", "spawn")
    job = render_job(tmp_path, "Hello {{ name }}", {"name": "Spawn"})
    assert run(job) == {"ok": True} and "Hello Spawn" in doc_text(job)
    assert isolation._zy.proc is None


def test_helper_and_jobs_have_no_service_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "super-secret")
    monkeypatch.setenv("DOCUMENT_PROCESSOR_TOKEN", "super-secret-2")
    run({"kind": "bad_job"})
    with open(f"/proc/{isolation._zy.proc.pid}/environ", "rb") as f:
        env = f.read().decode(errors="replace")
    assert "super-secret" not in env and "SOME_API_KEY" not in env and "TOKEN" not in env


def test_the_socket_directory_is_private():
    run({"kind": "bad_job"})
    assert (os.stat(isolation._zy.sock_dir).st_mode & 0o777) == 0o700
    assert (os.stat(isolation._zy.sock_path).st_mode & 0o777) == 0o600


def test_many_jobs_at_once_all_finish_with_a_concurrency_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "MAX_CONCURRENT", 2)
    jobs = [render_job(tmp_path, "n {{ n }}", {"n": i}, f"p{i}.docx") for i in range(8)]

    async def go():
        return await asyncio.gather(*(isolation.run_isolated(j) for j in jobs))

    results = asyncio.run(go())
    assert all(r == {"ok": True} for r in results)
    for i, j in enumerate(jobs):
        assert f"n {i}" in doc_text(j)


def test_the_prewarmed_worker_is_faster_than_a_new_process_per_job(tmp_path, monkeypatch):
    def timed(mode, name):
        monkeypatch.setattr(isolation, "MODE", mode)
        ts = []
        for i in range(4):
            t = time.perf_counter()
            assert run(render_job(tmp_path, "x {{ a }}", {"a": i}, f"{name}{i}.docx")) == {"ok": True}
            ts.append(time.perf_counter() - t)
        return sorted(ts[1:])[1]  # median of the last three (the first one may start the helper)

    spawn = timed("spawn", "s")
    zygote = timed("zygote", "z")
    assert zygote < spawn, f"zygote {zygote:.2f}s was not faster than spawn {spawn:.2f}s"
