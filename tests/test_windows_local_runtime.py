"""Cross-process locking and durable writes used by the local chat engine."""
import os
import subprocess
import sys
from pathlib import Path

from services.cowork_agent.storm.store.lock import EngineLock
from services.storage.atomic_write import write_text_durable


def test_engine_lock_refuses_second_process_and_releases(tmp_path):
    path = tmp_path / "engine.lock"
    lock = EngineLock.acquire(path)
    script = (
        "from pathlib import Path; import sys; "
        "from services.cowork_agent.storm.store.lock import EngineLock; "
        "lock = EngineLock.acquire(Path(sys.argv[1])); lock.release()"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    try:
        denied = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, env=env)
        assert denied.returncode != 0
        assert b"EngineElsewhere" in denied.stderr
    finally:
        lock.release()
    allowed = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, env=env)
    assert allowed.returncode == 0, allowed.stderr


def test_durable_write_replaces_contents_without_temp_files(tmp_path):
    path = tmp_path / "settings.json"
    write_text_durable(path, '{"first":true}')
    write_text_durable(path, '{"second":true}')
    assert path.read_text() == '{"second":true}'
    assert list(tmp_path.iterdir()) == [path]
