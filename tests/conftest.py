import hashlib
import os
import sys
import tempfile
from pathlib import Path

# Ensure repository root (where `main.py` lives) is importable during pytest collection.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The service rejects every request without a valid bearer token (SC-B09, no switch to disable it). Tests get a token file and
# every TestClient sends the matching header by default. Must run before `main` / `security` are imported.
TEST_TOKEN = "test-token-not-a-secret"
_dir = tempfile.mkdtemp(prefix="doc-proc-tests-")
_tokens = Path(_dir) / "caller-tokens"
_tokens.write_text(f"pytest:{hashlib.sha256(TEST_TOKEN.encode()).hexdigest()}\n")
os.environ["CALLER_TOKENS_FILE"] = str(_tokens)
os.environ.setdefault("SCRATCH_DIR", str(Path(_dir) / "scratch"))

from starlette.testclient import TestClient  # noqa: E402

_orig_init = TestClient.__init__


def _init(self, *args, **kwargs):
    if kwargs.get("headers") is None:  # explicit headers (even empty) mean "send exactly these"
        kwargs["headers"] = {"Authorization": f"Bearer {TEST_TOKEN}"}
    _orig_init(self, *args, **kwargs)


TestClient.__init__ = _init
