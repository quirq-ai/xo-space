"""Replay the portion of a project's native log observed by the visualizer."""
import os
import logging
from pathlib import Path

from services.telemetry.project_events import retain, retained
from ..visualizer_source import Source, _OPENCLAW_AGENTS_DIR, jsonl_tail


def provider_for_model(model: str) -> str:
    if not model:
        return ""
    if model.startswith("claude"):
        return "anthropic"
    if model.startswith("gpt") or model.startswith("o1") or model.startswith("o3"):
        return "openai"
    if model.startswith("gemini"):
        return "google"
    return ""


def seed(project, path, saved):
    """Adopt a pre-upgrade watcher cursor once while its prefix still exists."""
    row = {"nativeSessionId": path.stem, "_project_id": project}
    if retained(Source.name, {path.stem: row}):
        return
    end, inode = saved

    def candidates():
        yield path
        for suffix in ("reset", "deleted"):
            yield from path.parent.glob(f"{path.name}.{suffix}.*")

    for candidate in candidates():
        try:
            with candidate.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if inode != stat.st_ino or end > stat.st_size:
                    continue
                groups = Source().groups_from_lines(project, path, stream, end)
                retain(Source.name, project, path.stem, groups)
                return
        except FileNotFoundError:
            continue


def observed(rows, *, headline=False):
    found = retained(Source.name, rows, headline=headline)
    missing = {key: row for key, row in rows.items() if row["nativeSessionId"] not in found}
    if missing:
        offsets = jsonl_tail.OffsetStore()
        for key, row in missing.items():
            native = row["nativeSessionId"]
            parts = key.split(":")
            agent = parts[1] if len(parts) > 1 and parts[1] else "main"
            if any(Path(s).name != s or s in (".", "..") for s in (native, agent)):
                continue
            path = _OPENCLAW_AGENTS_DIR / agent / "sessions" / f"{native}.jsonl"
            saved = offsets.get(path)
            if saved:
                try:
                    seed(row["_project_id"], path, saved)
                except OSError as exc:
                    logging.getLogger(__name__).warning("Project usage could not read %s: %s", path, exc)
        found.update(retained(Source.name, missing, headline=headline))
    return found.items()
