"""XO Cowork API tests."""

# Snapshot the missing-tools flags and PATH before any test imports server.py
# (see tests/required_tools.py).
from tests import required_tools as _required_tools  # noqa: F401

# Saved probe answers (kept_check ``persist``) go to a throwaway folder: tests never touch the live cache.
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
import tempfile as _tempfile  # noqa: E402

from services.cowork_agent.adapters import kept_check as _kept_check  # noqa: E402

_kept_check.SAVED_DIR = _tempfile.mkdtemp(prefix="xo-test-kept-probes-")
_atexit.register(_shutil.rmtree, _kept_check.SAVED_DIR, ignore_errors=True)
