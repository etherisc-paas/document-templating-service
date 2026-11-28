"""Tests for the container-hardening features: caller authentication, request limits, isolation, scratch directories (SC-B09, SC-U04)."""
import hashlib
import io
import os
import time

import pytest
from docx import Document
from fastapi import FastAPI
from starlette.testclient import TestClient

import security
from isolation import run_isolated
from scratch import new_request_dir, remove_dir, sweep

TOKEN = "unit-test-token"


def tokens_file(tmp_path, token=TOKEN, caller="unit"):
    f = tmp_path / "caller-tokens"
    f.write_text(f"{caller}:{hashlib.sha256(token.encode()).hexdigest()}\n")
    return str(f)


def mini_app(tmp_path, max_bytes=1024):
    app = FastAPI()

    @app.get("/health-check")
    def health():
        return {"ok": True}

    @app.get("/secret")
    def secret():
        return {"ok": True}

    @app.post("/echo")
    async def echo(request_body: dict | None = None):
        return {"ok": True}

    app.add_middleware(security.AuthAndLimitsMiddleware, tokens=security.CallerTokens(tokens_file(tmp_path)), max_bytes=max_bytes)
    return TestClient(app, headers={})


def test_health_is_open_everything_else_needs_a_token(tmp_path):
    c = mini_app(tmp_path)
    assert c.get("/health-check").status_code == 200
    assert c.get("/secret").status_code == 401
    assert c.get("/secret", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/secret", headers={"Authorization": "Basic abc"}).status_code == 401
    assert c.get("/secret", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert c.post("/health-check").status_code == 401  # only GET/HEAD on the health path is exempt


def test_missing_or_empty_token_file_fails_closed(tmp_path):
    app = FastAPI()
    app.add_middleware(security.AuthAndLimitsMiddleware, tokens=security.CallerTokens(str(tmp_path / "nothing")))
    c = TestClient(app, headers={})
    assert c.get("/anything").status_code == 401
    (tmp_path / "empty").write_text("# no tokens\n")
    app2 = FastAPI()
    app2.add_middleware(security.AuthAndLimitsMiddleware, tokens=security.CallerTokens(str(tmp_path / "empty")))
    assert TestClient(app2, headers={}).get("/x", headers={"Authorization": "Bearer x"}).status_code == 401


def test_token_rotation_without_restart(tmp_path):
    f = tokens_file(tmp_path, "old-token")
    tok = security.CallerTokens(f)
    assert tok.verify("old-token") == "unit" and tok.verify("new-token") is None
    time.sleep(0.01)
    open(f, "w").write(f"unit:{hashlib.sha256(b'new-token').hexdigest()}\n")
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert tok.verify("new-token") == "unit" and tok.verify("old-token") is None


def test_oversized_body_is_rejected(tmp_path):
    c = mini_app(tmp_path, max_bytes=1000)
    h = {"Authorization": f"Bearer {TOKEN}"}
    assert c.post("/echo", content=b"x" * 500, headers=h).status_code != 413
    assert c.post("/echo", content=b"x" * 5000, headers=h).status_code == 413


def test_service_app_has_no_anonymous_docs_and_rejects_anonymous():
    import main
    anon = TestClient(main.app, headers={})
    for path in ("/docs", "/redoc", "/openapi.json", "/", "/version"):
        assert anon.get(path).status_code == 401, path
    assert anon.post("/api/v1/process-template-document").status_code == 401
    assert anon.get("/health-check").status_code == 200
    ok = TestClient(main.app)  # conftest adds the test token
    assert ok.get("/version").status_code == 200
    assert ok.get("/docs").status_code in (404, 401)


def make_docx(text):
    d = Document()
    d.add_paragraph(text)
    b = io.BytesIO()
    d.save(b)
    return b.getvalue()


def post_render(client, template_bytes, data="{}", name="t.docx"):
    return client.post("/api/v1/process-template-document", files={"file": (name, template_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}, data={"data": data})


@pytest.fixture
def fake_gotenberg(monkeypatch):
    class R:
        status_code = 200
        content = b"%PDF-1.4 fake"
        headers = {"content-type": "application/pdf"}
        text = ""
    monkeypatch.setenv("GOTENBERG_API_URL", "http://gotenberg.invalid")
    import main
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: R())


def test_render_end_to_end_with_fake_converter(fake_gotenberg):
    import main
    c = TestClient(main.app)
    r = post_render(c, make_docx("Hello {{ name }}"), '{"name": "World"}')
    assert r.status_code == 200 and r.content.startswith(b"%PDF")


def test_sandbox_blocks_code_execution_in_templates(fake_gotenberg, tmp_path):
    import main
    c = TestClient(main.app)
    marker = tmp_path / "pwned"
    evil = "{{ cycler.__init__.__globals__.os.system('touch " + str(marker) + "') }}"
    r = post_render(c, make_docx(evil))
    assert r.status_code in (400, 422)
    assert not marker.exists()


def test_runaway_template_is_killed_and_service_stays_responsive(fake_gotenberg, monkeypatch):
    import isolation
    import main
    monkeypatch.setattr(isolation, "TIMEOUT_S", 3.0)
    c = TestClient(main.app)
    loop = "{% for a in range(99999) %}{% for b in range(99999) %}{{ a }}{% endfor %}{% endfor %}"
    t0 = time.time()
    r = post_render(c, make_docx(loop))
    assert time.time() - t0 < 15
    assert r.status_code == 422 and r.json()["error_type"] in ("render_timeout", "render_worker_failed", "template_syntax_error", "template_runtime_error") or r.status_code == 400
    assert c.get("/health-check").status_code == 200


def test_scratch_directories_are_per_request_and_cleaned(fake_gotenberg):
    import main
    import scratch
    c = TestClient(main.app)
    before = set(os.listdir(scratch.SCRATCH_ROOT)) if os.path.isdir(scratch.SCRATCH_ROOT) else set()
    for _ in range(3):
        assert post_render(c, make_docx("x {{ a }}"), '{"a": 1}', name="same-name.docx").status_code == 200
    after = set(os.listdir(scratch.SCRATCH_ROOT)) if os.path.isdir(scratch.SCRATCH_ROOT) else set()
    assert after - before == set()


def test_sweep_removes_only_old_request_dirs():
    import scratch
    old, new = new_request_dir(), new_request_dir()
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    keep = os.path.join(scratch.SCRATCH_ROOT, "not-a-request-dir")
    os.makedirs(keep, exist_ok=True)
    assert sweep(900) >= 1
    assert not os.path.exists(old) and os.path.exists(new) and os.path.exists(keep)
    remove_dir(new)
    remove_dir(keep)


def test_worker_gets_no_service_secrets(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "super-secret")
    import isolation
    env = isolation._worker_env()
    assert "SOME_API_KEY" not in env and env["HOME"] == "/tmp"
