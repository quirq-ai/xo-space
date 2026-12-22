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


# IsolatedAsyncioTestCase runs every test in asyncio debug mode, which takes a
# traceback for each future and callback: about a sixth of a storm test's time.
# Production runs without it, so the suite does too; XO_TEST_ASYNCIO_DEBUG=1
# brings it back for hunting a never-awaited coroutine or a cross-thread call.
import asyncio as _asyncio  # noqa: E402
import os as _os  # noqa: E402
import unittest as _unittest  # noqa: E402


def _runner_without_debug(self) -> None:
    assert self._asyncioRunner is None, "asyncio runner is already initialized"
    self._asyncioRunner = _asyncio.Runner(debug=False, loop_factory=getattr(self, "loop_factory", None))


if _os.environ.get("XO_TEST_ASYNCIO_DEBUG") != "1" and hasattr(_unittest.IsolatedAsyncioTestCase, "_setupAsyncioRunner"):
    _unittest.IsolatedAsyncioTestCase._setupAsyncioRunner = _runner_without_debug
