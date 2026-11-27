"""U26/R18-R19: real SQLite transfers of complete current-v2 dependencies."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from opencode_db.transfer import TransferError, export_sessions, import_sessions
from opencode_db import transfer
from sqlite_fixtures import create_v2_database


def state(path):
    """Read all synthetic table rows deterministically, closing the connection."""
    with closing(sqlite3.connect(path)) as db:
        return {t: db.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall()
                for (t,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


class V2TransferTests(unittest.TestCase):
    """Protect scoped snapshot transfer, dependency admission and atomic refusal."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "project"
        self.directory.mkdir()
        self.source = self.root / "source.db"
        self.target = self.root / "target.db"
        for path in (self.source, self.target):
            create_v2_database(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE project SET worktree=? WHERE id='new'", (str(self.directory),))
                db.execute("UPDATE session_v2 SET directory=?", (str(self.directory),))
                db.execute("INSERT INTO project(id,worktree,time_created,time_updated,sandboxes) VALUES('unrelated','/unrelated',1,1,'[]')")
                db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES('unrelated','unrelated','u','/unrelated','2',1,1)")
                db.execute("INSERT INTO instruction_blob VALUES('unused','\"unrelated-blob\"')")
                db.execute("INSERT INTO kv VALUES('global.private','\"global-secret\"',1,1)")
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE credential SET value='destination-secret'")
            db.execute("UPDATE session_v2 SET title='stale' WHERE id='s'")

    def export(self):
        """Create an archive through the public API, using this test's fixture."""
        return export_sessions(self.source, self.directory, self.root / "exports")

    def assert_import_refused_without_writes(self, archive, diagnostic):
        """Require public refusal, unchanged persistent rows/bytes and no main DML."""
        before = self.target.read_bytes()
        rows = state(self.target)
        writes = []
        connect = sqlite3.connect
        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            def authorize(action, table, column, database, trigger):
                if database == "main" and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    writes.append((action, table))
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        error = None
        with patch("sqlite3.connect", side_effect=traced):
            try:
                import_sessions(self.directory, self.target, archive)
            except TransferError as caught:
                error = caught
        self.assertEqual(state(self.target)["part"], rows["part"])
        self.assertEqual(state(self.target), rows)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(writes, [])
        self.assertIsNotNone(error, "public import must refuse")
        self.assertRegex(str(error), diagnostic)

    def test_legacy_cross_session_part_refuses_before_cascading_delete(self):
        archive = self.export().import_file
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT INTO part VALUES('retained','legacy','unrelated',1,1,'{}')")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        # Witness the actual declared cascade, then restore it before import.
        with closing(sqlite3.connect(self.target)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM message WHERE id='legacy'")
            self.assertIsNone(db.execute("SELECT 1 FROM part WHERE id='retained'").fetchone())
            db.rollback()
        self.assert_import_refused_without_writes(archive, "legacy part ownership")

    def test_round_trip_complete_blobs_baseline_tail_privacy_and_idempotence(self):
        before = self.source.read_bytes()
        exported = self.export()
        self.assertEqual(exported.exported_sessions, 1)
        archive_state = state(exported.import_file)
        self.assertEqual(archive_state["instruction_blob"], [('current', '"current blob"'), ('history', '"history-only blob"')])
        self.assertEqual({r[0] for r in archive_state["project"]}, {"old", "new"})
        self.assertNotIn("credential", archive_state)
        self.assertNotIn("global-secret", repr(archive_state))
        self.assertNotIn("unrelated-blob", repr(archive_state))
        self.assertEqual({r[0] for r in archive_state["session_v2"]}, {"s"})
        with closing(sqlite3.connect(exported.import_file)) as db:
            self.assertEqual(db.execute("SELECT schema_version,source_family,state_mode FROM _opencode_db_transfer_metadata").fetchone(), (2, "v2", "projection-watermark-optional-tail"))
        target_before = state(self.target)
        first = import_sessions(self.directory, self.target, exported.import_file)
        self.assertEqual(first.imported_sessions, 1)
        imported = state(self.target)
        import_sessions(self.directory, self.target, exported.import_file)
        self.assertEqual(state(self.target), imported)
        for table in ("session_message", "instruction_state", "event", "event_sequence", "session_inbox", "session", "message", "part"):
            self.assertEqual(imported[table], archive_state[table], table)
        for table in ("credential", "project", "worktree"):
            self.assertEqual(imported[table], target_before[table], table)
        self.assertEqual(self.source.read_bytes(), before)

    def test_cross_project_parent_fork_and_shared_placement_closure(self):
        ancestor_dir = self.root / "ancestor"
        ancestor_dir.mkdir()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated,parent_id,fork_session_id,fork_boundary) VALUES('child','old','c','/old','2',1,1,'s','s',?)", (json.dumps({"type": "through", "messageID": "msg_a"}),))
            db.execute("INSERT INTO event_sequence VALUES('child',3,NULL)")
            db.execute("INSERT INTO event VALUES('fork','child',3,1,'session.forked.2',?)", (json.dumps({"sessionID": "child", "parentID": "s", "boundary": {"type": "through", "messageID": "msg_a"}, "instructions": {"x": "history"}}),))
            db.execute("INSERT INTO workspace VALUES('ws','provider','{\"synthetic\":true}',1,1)")
            db.execute("UPDATE session_v2 SET workspace_id='ws',directory=? WHERE id='s'", (str(ancestor_dir),))
            key = "mkchad.directory:" + json.dumps([str(ancestor_dir), "ws"], separators=(",", ":"))
            db.execute("INSERT INTO kv VALUES(?,?,1,1)", (key, json.dumps({"projectID": "new", "root": str(ancestor_dir)})))
            db.execute("INSERT INTO worktree VALUES('new',?,NULL,1)", (str(ancestor_dir),))
            db.execute("INSERT INTO kv VALUES('mkchad.instructions-reset:s','10',1,1)")
            db.execute("INSERT INTO event_sequence VALUES('new',0,NULL)")
            db.execute("INSERT INTO event VALUES('resolved','new',0,1,'worktree.resolved.1',?)", (json.dumps({"projectID": "new", "directory": str(self.directory), "previous": "old"}),))
            db.execute("UPDATE project SET worktree=? WHERE id='old'", (str(self.directory),))
            db.execute("UPDATE project SET worktree='/elsewhere' WHERE id='new'")
        # Selecting old includes its child and required new ancestor, never new's siblings.
        exported = self.export()
        self.assertEqual(exported.source_project_id, "old")
        self.assertEqual(exported.exported_sessions, 2)
        archived = state(exported.import_file)
        self.assertEqual({r[0] for r in archived["session_v2"]}, {"s", "child"})
        self.assertEqual({r[0] for r in archived["instruction_blob"]}, {"current", "history"})
        self.assertEqual({r[0] for r in archived["kv"]}, {key, "mkchad.instructions-reset:s", "migration.v1-v2"})
        self.assertEqual({r[0] for r in archived["event_sequence"]}, {"s", "child", "new"})
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE project SET worktree=? WHERE id='old'", (str(self.directory),))
            db.execute("UPDATE project SET worktree='/elsewhere' WHERE id='new'")
            db.execute("UPDATE session_v2 SET workspace_id='ws',directory=? WHERE id='s'", (str(ancestor_dir),))
        imported = import_sessions(self.directory, self.target, exported.import_file)
        self.assertEqual(imported.imported_sessions, 2)
        import_sessions(self.directory, self.target, exported.import_file)
        self.assertEqual(state(self.target)["workspace"], archived["workspace"])

    def test_binding_requires_root_registration_in_source_and_archive(self):
        root = self.root / "binding-root"
        root.mkdir()
        key = "mkchad.directory:" + json.dumps([str(self.directory), None], separators=(",", ":"))
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO kv VALUES(?,?,1,1)", (key, json.dumps({"projectID": "new", "root": str(root)})))
            db.execute("INSERT INTO worktree VALUES('new',?,NULL,1)", (str(root),))
            db.execute("INSERT INTO worktree VALUES('new','/dormant',NULL,1)")
        original_target = self.target.read_bytes()
        archive = self.export().import_file
        self.assertEqual(state(archive)["worktree"], [("new", str(root), None, 1)])
        import_sessions(self.directory, self.target, archive)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT w.project_id,w.directory FROM kv k JOIN worktree w ON w.project_id=json_extract(k.value,'$.projectID') AND w.directory=json_extract(k.value,'$.root') WHERE k.key=?", (key,)).fetchall(), [("new", str(root))])
        import_sessions(self.directory, self.target, archive)
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE kv SET time_updated=2 WHERE key=?", (key,))
        self.assert_import_refused_without_writes(archive, "shared dependency key conflict")
        self.target.write_bytes(original_target)
        original_source = self.source.read_bytes()
        with self.subTest(missing="source"):
            with closing(sqlite3.connect(self.source)) as db, db:
                db.execute("DELETE FROM worktree WHERE directory=?", (str(root),))
            before = self.source.read_bytes()
            with self.assertRaisesRegex(TransferError, "worktree dependency"):
                self.export()
            self.assertEqual(self.source.read_bytes(), before)
        self.source.write_bytes(original_source)
        with self.subTest(missing="archive"):
            with closing(sqlite3.connect(archive)) as db, db:
                db.execute("DELETE FROM worktree WHERE directory=?", (str(root),))
            with patch.object(transfer, "_open_rw", wraps=transfer._open_rw) as opened:
                self.assert_import_refused_without_writes(archive, "worktree dependency")
                opened.assert_not_called()

    def test_missing_source_or_archive_dependencies_refuse_before_mutation(self):
        changes = (
            "DELETE FROM instruction_blob WHERE hash='history'",
            "UPDATE session_v2 SET parent_id='missing' WHERE id='s'",
            "UPDATE session_v2 SET fork_session_id='s',fork_boundary='{\"type\":\"before\",\"messageID\":\"missing\"}' WHERE id='s'",
            "UPDATE session_v2 SET workspace_id='missing' WHERE id='s'",
            "UPDATE event_sequence SET seq=0 WHERE aggregate_id='s'",
        )
        for index, sql in enumerate(changes):
            archive = self.export().import_file
            original = self.source.read_bytes()
            with self.subTest(index=index):
                with closing(sqlite3.connect(self.source)) as db, db:
                    db.execute(sql)
                with self.assertRaises(TransferError):
                    self.export()
                self.source.write_bytes(original)
                with closing(sqlite3.connect(archive)) as db, db:
                    db.execute(sql)
                before = self.target.read_bytes()
                with self.assertRaises(TransferError):
                    import_sessions(self.directory, self.target, archive)
                self.assertEqual(self.target.read_bytes(), before)

    def test_conflicting_shared_blob_refuses_before_first_persistent_write(self):
        archive = self.export().import_file
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE instruction_blob SET value='\"different\"' WHERE hash='history'")
        before = self.target.read_bytes()
        statements = []
        connect = sqlite3.connect
        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch("sqlite3.connect", side_effect=traced), self.assertRaisesRegex(TransferError, "conflict"):
            import_sessions(self.directory, self.target, archive)
        self.assertFalse(any(s.lstrip().upper().startswith(("INSERT ", "DELETE ", "UPDATE ")) for s in statements))
        self.assertEqual(self.target.read_bytes(), before)

    def test_destination_only_exact_location_binding_refuses_before_writes(self):
        for path in (self.source, self.target):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO project(id,worktree,time_created,time_updated,sandboxes) VALUES('global','/global',1,1,'[]')")
                db.execute("UPDATE project SET worktree='/elsewhere' WHERE id='new'")
                db.execute("UPDATE session_v2 SET project_id='global' WHERE id='s'")
                db.execute("INSERT INTO workspace VALUES('ws-é','provider',NULL,1,1)")
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("INSERT INTO worktree VALUES('unrelated','/unrelated',NULL,1)")
        for workspace in (None, "ws-é"):
            with self.subTest(workspace=workspace):
                for path in (self.source, self.target):
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("UPDATE session_v2 SET workspace_id=? WHERE id='s'", (workspace,))
                archive = self.export().import_file
                self.assertEqual({r[0] for r in state(archive)["kv"]}, {"migration.v1-v2"})
                key = "mkchad.directory:" + json.dumps([str(self.directory), workspace], ensure_ascii=False, separators=(",", ":"))
                with closing(sqlite3.connect(self.target)) as db, db:
                    db.execute("INSERT INTO kv VALUES(?,?,1,1)", (key, json.dumps({"projectID": "unrelated", "root": "/unrelated"})))
                self.assert_import_refused_without_writes(archive, "directory binding.*conflict")

    def test_v2_relocation_and_other_project_collision_are_atomic_refusals(self):
        archive = self.export().import_file
        other = self.root / "other"
        other.mkdir()
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE project SET worktree=? WHERE id='unrelated'", (str(other),))
        before = self.target.read_bytes()
        with self.assertRaisesRegex(TransferError, "placement"):
            import_sessions(other, self.target, archive)
        self.assertEqual(self.target.read_bytes(), before)
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE session_v2 SET project_id='unrelated',directory='/unrelated' WHERE id='s'")
        before = self.target.read_bytes()
        with self.assertRaisesRegex(TransferError, "another project"):
            import_sessions(self.directory, self.target, archive)
        self.assertEqual(self.target.read_bytes(), before)

    def test_baseline_only_import_into_empty_session_state_keeps_reserved_gap(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("DELETE FROM event")
            db.execute("UPDATE event_sequence SET seq=100 WHERE aggregate_id='s'")
            db.execute("INSERT INTO instruction_blob VALUES('baseline','\"baseline-only blob\"')")
            db.execute("UPDATE instruction_state SET initial_values='{\"before\":\"baseline\"}'")
        archive = self.export().import_file
        with closing(sqlite3.connect(self.target)) as db, db:
            for table in ("event", "event_sequence", "session_inbox", "session_message", "instruction_state", "part", "message", "session", "session_v2", "instruction_blob"):
                db.execute(f'DELETE FROM "{table}"')
        import_sessions(self.directory, self.target, archive)
        imported = state(self.target)
        self.assertEqual(imported["event"], [])
        self.assertEqual(imported["event_sequence"], [("s", 100, None)])
        self.assertEqual({r[0] for r in imported["instruction_blob"]}, {"baseline", "current"})
        self.assertEqual(len(imported["session_message"]), 3)
        import_sessions(self.directory, self.target, archive)
        self.assertEqual(state(self.target), imported)

    def test_archive_family_versions_extra_scope_and_cross_family_refuse(self):
        changes = (
            "UPDATE _opencode_db_transfer_metadata SET schema_version=99",
            "UPDATE _opencode_db_transfer_metadata SET source_family='v1'",
            "UPDATE _opencode_db_transfer_metadata SET state_mode='event-rebuild'",
            "UPDATE _opencode_db_transfer_metadata SET source_versions='[]'",
            "UPDATE event SET type='session.instructions.updated.99'",
            "INSERT INTO instruction_blob VALUES('extra','\"private-extra\"')",
            "INSERT INTO project VALUES('unrelated','/unrelated')",
            "INSERT INTO kv VALUES('global.private','\"private-extra\"',1,1)",
            "CREATE TABLE credential(id TEXT,value TEXT)",
            "CREATE TABLE future_state(session_id TEXT)",
        )
        for sql in changes:
            with self.subTest(sql=sql):
                archive = self.export().import_file
                with closing(sqlite3.connect(archive)) as db, db:
                    db.execute(sql)
                before = self.target.read_bytes()
                with self.assertRaises(TransferError):
                    import_sessions(self.directory, self.target, archive)
                self.assertEqual(self.target.read_bytes(), before)
        archive = self.export().import_file
        from test_transfer import SessionTransferTests
        legacy = self.root / "legacy.db"
        SessionTransferTests._create_database(legacy, self.directory, self.root / "other")
        before = legacy.read_bytes()
        with self.assertRaisesRegex(TransferError, "families"):
            import_sessions(self.directory, legacy, archive)
        self.assertEqual(legacy.read_bytes(), before)
        legacy_archive = export_sessions(legacy, self.directory, self.root / "legacy-exports")
        before = self.target.read_bytes()
        with self.assertRaises(TransferError):
            import_sessions(self.directory, self.target, legacy_archive.import_file)
        self.assertEqual(self.target.read_bytes(), before)

    def test_late_sqlite_conflict_and_interruption_roll_back_all_rows(self):
        archive = self.export().import_file
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE session_message SET session_id='unrelated' WHERE id='msg_u'")
        before = self.target.read_bytes()
        with self.assertRaisesRegex(TransferError, "session import failed"):
            import_sessions(self.directory, self.target, archive)
        self.assertEqual(self.target.read_bytes(), before)
        with patch("opencode_db.transfer._insert_rows", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                import_sessions(self.directory, self.target, archive)
        self.assertEqual(self.target.read_bytes(), before)

    def test_selected_global_rows_and_cyclic_ancestors_remain_bounded(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO project(id,worktree,time_created,time_updated,sandboxes) VALUES('global','/global',1,1,'[]')")
            for sid, directory in (("global-here", str(self.directory)), ("global-away", "/away")):
                db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES(?,'global',?,?,'2',1,1)", (sid, sid, directory))
            db.execute("UPDATE session_v2 SET parent_id='global-here' WHERE id='s'")
            db.execute("UPDATE session_v2 SET parent_id='s' WHERE id='global-here'")
        exported = self.export()
        self.assertEqual(exported.exported_sessions, 2)
        self.assertEqual({r[0] for r in state(exported.import_file)["session_v2"]}, {"s", "global-here"})

    def test_registered_directory_and_empty_project_selections_round_trip(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                directory = self.root / f"registered-{empty}"
                directory.mkdir()
                for path in (self.source, self.target):
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("INSERT INTO project_directory VALUES('new',?,NULL,NULL,1)", (str(directory),))
                        if empty:
                            for table in ("event", "event_sequence", "session_inbox", "session_message", "instruction_state", "part", "message", "session", "session_v2"):
                                db.execute(f'DELETE FROM "{table}"')
                exported = export_sessions(self.source, directory, self.root / "exports")
                self.assertEqual(exported.exported_sessions, 0 if empty else 1)
                self.assertEqual(import_sessions(directory, self.target, exported.import_file).imported_sessions, exported.exported_sessions)

    def test_tail_continues_once_from_imported_watermark_with_or_without_archival(self):
        # SQLite characterization of native Bus.commitDurableEvent's sequence
        # guard (bus.ts:342-434) and additive UsageRecorded projector (61-75,
        # 661). This is transfer evidence, not a replacement native replay API.
        for persist in (False, True):
            with self.subTest(persist=persist):
                archive = self.export().import_file
                import_sessions(self.directory, self.target, archive)
                with closing(sqlite3.connect(self.target)) as db:
                    baseline = db.execute("SELECT * FROM session_message ORDER BY id").fetchall()
                    original_tail = db.execute("SELECT * FROM event ORDER BY id").fetchall()
                    through = db.execute("SELECT seq FROM event_sequence WHERE aggregate_id='s'").fetchone()[0]
                    event = ('after-import', 's', through + 1, 99, 'session.usage.recorded.1', json.dumps({"sessionID": "s", "cost": 2, "tokens": {"input": 3, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}}))
                    projected = 0
                    for _ in range(2):
                        db.execute("BEGIN IMMEDIATE")
                        latest = db.execute("SELECT seq FROM event_sequence WHERE aggregate_id='s'").fetchone()[0]
                        if event[2] <= latest:
                            if persist:
                                self.assertEqual(db.execute("SELECT * FROM event WHERE id=?", (event[0],)).fetchone(), event)
                            db.rollback()
                            continue
                        self.assertEqual(event[2], latest + 1)
                        db.execute("UPDATE session_v2 SET cost=cost+2,tokens_input=tokens_input+3 WHERE id='s'")
                        db.execute("UPDATE event_sequence SET seq=? WHERE aggregate_id='s'", (event[2],))
                        if persist:
                            db.execute("INSERT INTO event VALUES(?,?,?,?,?,?)", event)
                        db.commit()
                        projected += 1
                    self.assertEqual(projected, 1)
                    self.assertEqual(db.execute("SELECT cost,tokens_input FROM session_v2 WHERE id='s'").fetchone(), (2, 3))
                    self.assertEqual(db.execute("SELECT * FROM session_message ORDER BY id").fetchall(), baseline)
                    self.assertEqual(db.execute("SELECT * FROM event WHERE id!='after-import' ORDER BY id").fetchall(), original_tail)
                # Restore the destination to the imported snapshot before the next mode.
