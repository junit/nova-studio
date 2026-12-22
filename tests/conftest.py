"""Explicit local-auth defaults for the test process.

Production code intentionally refuses to infer a deployment environment from
missing variables.  Tests that exercise the local mode opt in here instead of
depending on the application's unsafe historical defaults.
"""

import atexit
import os
import shutil
import sys
import tempfile

import pytest

os.environ.setdefault("NOVA_STUDIO_APP_ENV", "development")
os.environ.setdefault("NOVA_STUDIO_AUTH_ENABLED", "false")

_ISOLATED_WORKER = os.environ.get("PYTEST_XDIST_WORKER") or f"main_{os.getpid()}"
if not os.environ.get("NOVA_STUDIO_SQLITE_PATH") and not os.environ.get("NOVA_STUDIO_DATABASE_URL"):
    _worker_root = tempfile.mkdtemp(prefix=f"nova_studio_{_ISOLATED_WORKER}_")
    _worker_data = os.path.join(_worker_root, "data")
    _worker_storage = os.path.join(_worker_root, "storage")
    os.makedirs(_worker_data, exist_ok=True)
    os.makedirs(_worker_storage, exist_ok=True)
    os.environ.setdefault("NOVA_STUDIO_DATA_DIR", _worker_data)
    os.environ.setdefault("NOVA_STUDIO_STORAGE_DIR", _worker_storage)
    os.environ.setdefault("NOVA_STUDIO_CONFIG_PATH", os.path.join(_worker_root, "config.json"))
    os.environ.setdefault("NOVA_STUDIO_RESULTS_DIR", os.path.join(_worker_storage, "batch_results"))
    os.environ.setdefault("NOVA_STUDIO_SQLITE_PATH", os.path.join(_worker_data, "nova_studio.sqlite3"))
    atexit.register(shutil.rmtree, _worker_root, True)


@pytest.fixture(autouse=True)
def _reset_auth_settings_after_test():
    yield
    if "core.auth" in sys.modules:
        sys.modules["core.auth"].reload_auth_settings()
