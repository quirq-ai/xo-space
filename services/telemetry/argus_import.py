"""The switch-over from Argus: its history, imported once.

Argus kept every session it saw, including those whose transcript the CLI has since
deleted. At the first start of the usage service, every Argus session the service
doesn't have is copied in, with the cost Argus recorded for each call, as records of
a file that is never read again (``argus:<path>``), so they stay as they are.

It never breaks a boot: no argus.db (a new workspace never installs Argus) imports
nothing; a broken, locked or differently shaped one is reported and imports nothing,
all or nothing. Once done it is recorded, and later starts don't open the file.
"""
from __future__ import annotations

import gzip
import json
import logging
import tempfile
from dataclasses import asdict
import os
import sqlite3
from pathlib import Path

from .records import Call, Session, Tool
from .runtimes import runtimes
from .store import Store

logger = logging.getLogger(__name__)

DONE = "argus_import"


def argus_path() -> Path:
    return Path(os.getenv("ARGUS_DB", "~/.argus/argus.db")).expanduser()


def _restore(store: Store) -> int:
    types = {kind.__name__: kind for kind in (Call, Session, Tool)}
    served = {r.name: r for r in runtimes() if r.served}
    db = store.db
    db.execute("begin immediate")
    try:
        fid = db.execute("insert into files(path,runtime,stamp) values(?, 'argus','argus')",
                         (f"argus:{store.import_archive}",)).lastrowid
        count = 0
        with gzip.open(store.import_archive, "rt", encoding="utf-8") as src:
            for line in src:
                name, native, rows = json.loads(line)
                rt = served.get(name)
                if rt is None or db.execute(
                        "select 1 from calls c join sessions s on s.id=c.session "
                        "where s.runtime=? and s.native=? limit 1", (name, native)).fetchone():
                    continue
                store.write(name, fid, (types[k](**fields) for k, fields in rows), provider=rt.provider)
                count += 1
        store.set_meta(DONE, f"{count} sessions")
        store.commit()
        return count
    except BaseException:
        store.rollback()
        raise


def import_once(store: Store, path: Path | None = None) -> int:
    """Import Argus's history unless it was imported before. Returns the sessions imported."""
    path = Path(path or argus_path())
    with store.lock:
        if store.get_meta(DONE) is not None:
            return 0
        if store.import_archive.is_file():
            try:
                return _restore(store)
            except (OSError, EOFError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                logger.warning("usage: could not restore Argus history archive: %s", exc)
                if not path.is_file():
                    return 0
        if not path.is_file():
            store.set_meta(DONE, "no argus.db")
            return 0
        served = {r.name: r for r in runtimes() if r.served}
        try:
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            logger.warning("usage: Argus history not imported (%s: %s)", path, exc)
            return 0
        db, imported = store.db, 0
        temp = None
        try:
            db.execute("begin immediate")
            fid = db.execute("insert into files(path,runtime,stamp) values(?,?,'argus') on conflict(path) do update"
                             " set stamp=stamp returning id", (f"argus:{path}", "argus")).fetchone()[0]
            have = {(rt, native) for rt, native in db.execute(
                "select s.runtime,s.native from sessions s where exists(select 1 from calls c where c.session=s.id)")}
            for argus_id, agent, project, version in src.execute(
                    "select id,agent,project_path,agent_version from sessions").fetchall():
                rt = served.get(agent)
                native = argus_id.split(":", 1)[1] if argus_id.startswith(f"{agent}:") else argus_id
                if rt is None or (agent, native) in have:
                    continue
                records: list = [Session(session=native, project=project or None, version=version or None)]
                call_of: dict = {}
                for turn_id, seq, at, model, fresh, output, cr, cw, cw5, cw1, cost in src.execute(
                        "select id,sequence,timestamp,model,fresh_input_tokens,output_tokens,cache_read_tokens,"
                        "cache_write_tokens,cache_write_5m_tokens,cache_write_1h_tokens,cost_usd from turns"
                        " where session_id=?", (argus_id,)):
                    if not (fresh or output or cr or cw):
                        continue    # a placeholder the CLI wrote itself (an API error's message): no call behind it
                    call_of[seq] = turn_id.rsplit(":", 1)[-1]
                    records.append(Call(session=native, at=at, model=model or "unknown", fresh=fresh or 0,
                                        output=output or 0, cache_read=cr or 0, cache_write=cw or 0,
                                        cache_write_5m=cw5, cache_write_1h=cw1, id=call_of[seq], cost=cost))
                for tool_id, turn, name, error, size, subagent, at in src.execute(
                        "select id,turn_index,tool_name,is_error,input_size,subagent_type,timestamp from tool_calls"
                        " where session_id=?", (argus_id,)):
                    records.append(Tool(session=native, id=tool_id.rsplit(":", 1)[-1], at=at, name=name or "?",
                                        call=call_of.get(turn), input_size=size or 0, subagent=subagent,
                                        error=bool(error)))
                store.write(rt.name, fid, records, provider=rt.provider)
                if temp is None:
                    temp = tempfile.NamedTemporaryFile(dir=store.path.parent, delete=False)
                    archive = gzip.GzipFile(fileobj=temp, mode="wb", compresslevel=1)
                rows = [(type(record).__name__, asdict(record)) for record in records]
                archive.write((json.dumps([rt.name, native, rows]) + "\n").encode())
                imported += 1
            if temp is not None:
                archive.close()
                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                os.replace(temp.name, store.import_archive)
            store.set_meta(DONE, f"{imported} sessions")
            store.commit()
        except (sqlite3.Error, OSError) as exc:
            store.rollback()
            logger.warning("usage: Argus history not imported (%s: %s)", path, exc)
            return 0
        except BaseException:
            store.rollback()
            raise
        finally:
            src.close()
            if temp is not None:
                temp.close()
                Path(temp.name).unlink(missing_ok=True)
        if imported:
            logger.info("usage: imported %d sessions from Argus's history", imported)
        return imported
