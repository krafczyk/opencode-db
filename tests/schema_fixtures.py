"""Synthetic mixed legacy/native V2 storage, based on released OpenCode DDL.

The pre-part variant mirrors the 2.0.26 session_v2/inbox/instruction layout; the
part variant adds 2.4.5 projected parts and shared blobs. No operator database or
private transcript is read, and credentials/row contents are fixed test values.
"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


def create_native_database(path: Path, *, parts: bool = False) -> None:
    """Create an empty WAL fixture with both legacy and native session catalogs.

    ``path`` belongs to the test's temporary directory. ``parts`` selects later
    projected-part/shared-blob tables rather than session_pending. Returns None;
    SQLite/OS errors propagate. Writes only this disposable database and sidecars.
    """
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE project(id TEXT PRIMARY KEY, name TEXT, worktree TEXT);
            INSERT INTO project VALUES ('a','Alpha','/fixture/a'), ('b','Beta','/fixture/b');
            CREATE TABLE session(id TEXT PRIMARY KEY, project_id TEXT REFERENCES project(id), directory TEXT,
                title TEXT, time_created INTEGER, time_updated INTEGER, parent_id TEXT);
            CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE,
                time_created INTEGER, data TEXT);
            CREATE TABLE part(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE,
                message_id TEXT REFERENCES message(id) ON DELETE CASCADE, time_created INTEGER, data TEXT);
            CREATE TABLE todo(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE, content TEXT);
            CREATE TABLE session_share(session_id TEXT PRIMARY KEY REFERENCES session(id) ON DELETE CASCADE, url TEXT);
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, project_id TEXT REFERENCES project(id), directory TEXT,
                title TEXT, time_created INTEGER, time_updated INTEGER, parent_id TEXT, fork_session_id TEXT);
            CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE,
                type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_inbox(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE,
                type TEXT, payload TEXT, delivery TEXT, enqueued_seq INTEGER, time_created INTEGER);
            CREATE TABLE instruction_entry(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE,
                key TEXT, value TEXT, PRIMARY KEY(session_id,key));
            CREATE TABLE instruction_state(session_id TEXT PRIMARY KEY REFERENCES session_v2(id) ON DELETE CASCADE,
                initial_values TEXT, current_values TEXT);
            CREATE TABLE instruction_blob(hash TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY, seq INTEGER);
            CREATE TABLE event(id TEXT PRIMARY KEY, aggregate_id TEXT REFERENCES event_sequence(aggregate_id) ON DELETE CASCADE,
                seq INTEGER, type TEXT, data TEXT);
            CREATE TABLE credential(id TEXT PRIMARY KEY, value TEXT);
            INSERT INTO credential VALUES ('fixture','not-a-credential');
            INSERT INTO instruction_blob VALUES ('shared','"retained shared baseline"');
            INSERT INTO event_sequence VALUES ('project:a',1);
            INSERT INTO event VALUES ('global','project:a',1,'project.updated','{}');
        """)
        if parts:
            db.executescript("""
                CREATE TABLE session_part(message_id TEXT REFERENCES session_message(id) ON DELETE CASCADE,
                    session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE, ordinal INTEGER,
                    type TEXT, data TEXT, PRIMARY KEY(message_id,ordinal));
                CREATE TABLE blob(hash TEXT PRIMARY KEY, data BLOB);
                CREATE TABLE blob_ref(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE,
                    message_id TEXT, hash TEXT REFERENCES blob(hash), PRIMARY KEY(session_id,message_id,hash));
                INSERT INTO blob VALUES ('attachment',X'01020304');
                CREATE TABLE job(notification_id TEXT PRIMARY KEY, session_id TEXT, child_session_id TEXT, output TEXT);
                CREATE TABLE automation(id TEXT PRIMARY KEY, session_id TEXT, action TEXT);
                CREATE TABLE blob_v2(id TEXT PRIMARY KEY, session_id TEXT, hash TEXT);
                INSERT INTO automation VALUES ('global',NULL,'{"type":"fixture"}');
                INSERT INTO blob_v2 VALUES ('global',NULL,'global blob metadata');
            """)
        else:
            db.execute("CREATE TABLE session_pending(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE, type TEXT, data TEXT, admitted_seq INTEGER)")
        db.commit()


def insert_native_session(path: Path, identifier: str, project: str, updated: int, *, legacy: bool = False) -> None:
    """Populate a synthetic native row and every present owned family for that ID.

    ``legacy`` also adds a same-ID legacy row with deliberately stale metadata;
    native metadata must remain authoritative. Returns None, propagating fixture
    SQLite errors. Touches only caller-selected test files, never external state.
    """
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,NULL,NULL)", (identifier,project,f"/fixture/{project}",identifier,0,updated))
        text = json.dumps({"text": f"fixture {identifier}"})
        db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", (f"msg-{identifier}",identifier,"user",1,0,updated,text))
        db.execute("INSERT INTO session_inbox VALUES (?,?,?,?,?,?,?)", (f"input-{identifier}",identifier,"user",text,"queue",2,0))
        db.execute("INSERT INTO instruction_entry VALUES (?,?,?)", (identifier,"fixture",'"value"'))
        db.execute("INSERT INTO instruction_state VALUES (?,?,?)", (identifier,'{"fixture":"shared"}','{"fixture":"shared"}'))
        db.execute("INSERT INTO event_sequence VALUES (?,?)", (identifier,1))
        db.execute("INSERT INTO event VALUES (?,?,?,?,?)", (f"event-{identifier}",identifier,1,"session.created",text))
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "session_part" in tables:
            db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", (f"assistant-{identifier}",identifier,"assistant",2,0,updated,'{}'))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)", (f"assistant-{identifier}",identifier,0,"text",text))
            db.execute("INSERT INTO blob_ref VALUES (?,?,?)", (identifier,f"msg-{identifier}","attachment"))
            db.execute("INSERT INTO job VALUES (?,?,NULL,?)", (identifier,identifier,"fixture result"))
            db.execute("INSERT INTO automation VALUES (?,?,?)", (identifier,identifier,'{"type":"fixture"}'))
            db.execute("INSERT INTO blob_v2 VALUES (?,?,?)", (identifier,identifier,"attachment"))
        else:
            db.execute("INSERT INTO session_pending VALUES (?,?,?,?,?)", (f"pending-{identifier}",identifier,"user",text,3))
        if legacy:
            db.execute("INSERT INTO session VALUES (?,?,?,?,?,?,NULL)", (identifier,project,f"/fixture/{project}","stale legacy title",0,updated+9999))
            db.execute("INSERT INTO message VALUES (?,?,?,?)", (f"old-{identifier}",identifier,0,'{"role":"user"}'))
            db.execute("INSERT INTO part VALUES (?,?,?,?,?)", (identifier,identifier,f"old-{identifier}",0,'{"type":"text","text":"legacy text"}'))
            db.execute("INSERT INTO todo VALUES (?,?,?)", (identifier,identifier,"legacy todo"))
            db.execute("INSERT INTO session_share VALUES (?,?)", (identifier,"fixture.invalid"))
        db.commit()
