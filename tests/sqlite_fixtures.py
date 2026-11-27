"""Generate disposable SQLite WAL states for cleanup tests.

The helpers create database state only beneath caller-provided temporary
directories. They never access an operator database or retained artifact.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import json
import sqlite3
from contextlib import closing


def create_v2_database(path: Path) -> None:
    """Create pinned-layout synthetic migrated state at ``path`` and close it.

    DDL provenance is recorded in ``v2_schema.sql``. Includes conflicting legacy
    placement, baseline projections with no event prefix, an optional event tail,
    shared/current/history-only blobs and pending user/control inputs. No real
    credentials or operator state are read. SQLite setup errors propagate.
    """
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(Path(__file__).with_name("v2_schema.sql").read_text())
        db.executemany(
            "INSERT INTO project(id,worktree,name,time_created,time_updated,sandboxes) VALUES(?,?,?,1,1,'[]')",
            [("old", "/old", "Old"), ("new", "/new", "New")],
        )
        db.execute("INSERT INTO migration VALUES('20261007190000_azure_cli_external_credential',1)")
        db.execute("INSERT INTO kv VALUES('migration.v1-v2',?,1,1)", (json.dumps({"phase": "completed"}),))
        db.execute("INSERT INTO session(id,project_id,slug,directory,title,version,time_created,time_updated) VALUES('s','old','s','/old','Legacy','1',1,1)")
        db.execute("INSERT INTO message VALUES('legacy','s',1,1,?)", (json.dumps({"role": "user"}),))
        db.execute("INSERT INTO part VALUES('p','legacy','s',1,1,?)", (json.dumps({"type": "text", "text": "legacy duplicate"}),))
        db.execute("INSERT INTO session_v2(id,project_id,slug,directory,title,version,time_created,time_updated,metadata) VALUES('s','new','s','/new','Current','2',1,10,?)", (json.dumps({"private": "private-session-metadata"}),))
        messages = [
            ("msg_u", "user", 0, {"text": "visible question", "time": {"created": 1}}),
            ("msg_a", "assistant", 1, {"content": [{"type": "text", "text": "visible answer"}], "time": {"created": 2, "completed": 3}}),
            ("msg_running", "assistant", 2, {"content": [], "time": {"created": 4}}),
        ]
        db.executemany("INSERT INTO session_message VALUES(?,'s',?, ?,1,1,?)", [(i,t,s,json.dumps(d)) for i,t,s,d in messages])
        db.execute("INSERT INTO session_inbox VALUES('msg_pending','s','user',?,'queue',8,8)", (json.dumps({"text": "pending question"}),))
        db.execute("INSERT INTO session_inbox VALUES('msg_control','s','compaction','{}','steer',9,9)")
        db.execute("INSERT INTO event_sequence VALUES('s',12,NULL)")
        db.execute("INSERT INTO instruction_state VALUES('s',10,10,?,?)", (json.dumps({"a": "current"}), json.dumps({"a": "current"})))
        db.executemany("INSERT INTO instruction_blob VALUES(?,?)", [("current", '"current blob"'), ("history", '"history-only blob"')])
        db.execute("INSERT INTO event VALUES('evt_old','s',11,11,'session.instructions.updated.2',?)", (json.dumps({"sessionID": "s", "delta": {"old": "history"}}),))
        db.execute("INSERT INTO credential(id,label,value,time_created,time_updated) VALUES('secret','private-credential-label','private-credential-value',1,1)")


def create_legacy_database(path: Path, *, transitional: bool = False, events: bool = False) -> None:
    """Create synthetic legacy or pre-split input/projection SQLite state.

    Uses the retained v1 DDL in v2_schema.sql and optional tables from native
    migrations 20260603040000, 20260604172448 and 20260622142730. The latter
    fixture intentionally has both transcript systems and a promoted input.
    ``events=True`` adds the original 20260323234822 event tables and synthetic
    session-owned rows to non-transitional state, before projections existed.
    Writes only ``path``; returns None; SQLite setup failures propagate.
    """
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(Path(__file__).with_name("v2_schema.sql").read_text())
        for table in ("session_message", "session_inbox", "session_pending", "instruction_state", "instruction_entry", "instruction_blob", "session_v2", "workspace", "worktree", "migration", "kv"):
            db.execute(f'DROP TABLE "{table}"')
        if transitional:
            db.executescript("""
                CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, type TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL, seq INTEGER NOT NULL);
                CREATE TABLE session_input(id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, prompt TEXT NOT NULL, delivery TEXT NOT NULL, admitted_seq INTEGER NOT NULL, promoted_seq INTEGER, time_created INTEGER NOT NULL);
                CREATE TABLE session_context_epoch(session_id TEXT PRIMARY KEY REFERENCES session(id) ON DELETE CASCADE, baseline TEXT NOT NULL, snapshot TEXT NOT NULL, baseline_seq INTEGER NOT NULL);
            """)
        else:
            db.execute("DROP TABLE event")
            db.execute("DROP TABLE event_sequence")
            if events:
                db.executescript("""
                    CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);
                    CREATE TABLE event(id TEXT PRIMARY KEY, aggregate_id TEXT NOT NULL, seq INTEGER NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL,
                        CONSTRAINT fk_event_aggregate_id_event_sequence_aggregate_id_fk FOREIGN KEY(aggregate_id) REFERENCES event_sequence(aggregate_id) ON DELETE CASCADE);
                """)
        db.execute("INSERT INTO project(id,worktree,time_created,time_updated,sandboxes) VALUES('p','/work',1,1,'[]')")
        db.execute("INSERT INTO session(id,project_id,slug,directory,title,version,time_created,time_updated) VALUES('s','p','s','/work','Legacy','1',1,1)")
        db.execute("INSERT INTO message VALUES('legacy','s',1,1,?)", (json.dumps({"role": "user"}),))
        db.execute("INSERT INTO part VALUES('part','legacy','s',1,1,?)", (json.dumps({"type": "text", "text": "legacy body"}),))
        if events and not transitional:
            db.execute("INSERT INTO event_sequence VALUES('s',0)")
            db.execute("INSERT INTO event VALUES('evt_legacy','s',0,'session.created.1','{\"sessionID\":\"s\"}')")
        if transitional:
            db.execute("INSERT INTO session_message VALUES('current','s','user',1,1,?,2)", (json.dumps({"text": "projected body"}),))
            db.execute("INSERT INTO session_input VALUES('current','s',?,'queue',1,2,1)", (json.dumps({"text": "projected body"}),))
            db.execute("INSERT INTO session_input VALUES('pending','s',?,'queue',3,NULL,1)", (json.dumps({"text": "pending body"}),))


def create_generated_wal_fixtures(directory: Path) -> dict[str, Path]:
    """Create deterministic committed and uncommitted abrupt-WAL fixtures.

    Parameters: ``directory`` is a caller-owned disposable directory. Returns
    paths keyed by ``committed`` and ``uncommitted`` after writers have exited
    without closing SQLite. Raises :class:`subprocess.CalledProcessError` when
    fixture creation fails. The helper never reads an operator database.
    """
    committed = directory / "committed.db"
    uncommitted = directory / "uncommitted.db"
    create_abrupt_wal_database(committed, committed=True)
    create_abrupt_wal_database(uncommitted, committed=False)
    return {"committed": committed, "uncommitted": uncommitted}


def create_abrupt_wal_database(path: Path, *, committed: bool) -> None:
    """Create a WAL database whose writer exits without closing.

    Parameters: ``path`` is a database path in a private temporary directory
    and ``committed`` selects whether the inserted marker transaction commits.
    Returns ``None`` after the writer process exits. Raises
    :class:`subprocess.CalledProcessError` if SQLite fixture setup fails. The
    helper writes only the requested disposable fixture files.
    """
    script = """
import os
import sqlite3
import sys

database = sys.argv[1]
committed = sys.argv[2] == '1'
connection = sqlite3.connect(database)
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('PRAGMA wal_autocheckpoint=0')
connection.execute('CREATE TABLE entries (value TEXT)')
connection.commit()
connection.execute('BEGIN IMMEDIATE')
connection.execute('INSERT INTO entries VALUES (?)', ('committed-value',))
if committed:
    connection.commit()
os._exit(0)
"""
    subprocess.run(
        [sys.executable, "-c", script, str(path), "1" if committed else "0"],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
