"""U25/R18-R19: source-backed read-only families, closure and refusals."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from opencode_db.inspect import InspectionError, inspect_database
from opencode_db.prune import PruneError, PruneRequest, plan_prune
from opencode_db.transfer import TransferError, _validate_session_schema
from opencode_db import move_schema
from opencode_db.artifacts import capture_source_set
from opencode_db.cleanup import clean_snapshot
from opencode_db.target import StorageSpace, TargetEnvironment
from sqlite_fixtures import create_v2_database, create_legacy_database


class V2SchemaTests(unittest.TestCase):
    """Use real SQLite with synthetic complete dependencies and no live defaults."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "fixture.db"
        create_v2_database(self.path)

    def test_migrated_identity_counts_privacy_and_selected_transcript(self):
        before = self.path.read_bytes()
        summary = inspect_database(self.path, "show-project", project_id="new")
        self.assertIn("session_id: s", summary)
        self.assertIn("directory: /new", summary)
        self.assertIn("visible_user_messages: 1", summary)
        self.assertIn("completed_assistant_messages: 1", summary)
        self.assertIn("pending_inputs: 1", summary)
        for private in ("visible question", "pending question", "private-session-metadata", "private-credential", "history-only blob"):
            self.assertNotIn(private, summary)
        detail = inspect_database(self.path, "show-session", session_id="s")
        self.assertIn("project_id: new", detail)
        self.assertNotIn("directory: /old", detail)
        self.assertNotIn("legacy duplicate", detail)
        self.assertEqual(detail.count("visible question"), 1)
        self.assertIn("pending_input: pending question", detail)
        self.assertEqual(self.path.read_bytes(), before)

    def test_schema_family_and_history_only_blob_estimates(self):
        from opencode_db.schema import detect_schema, session_logical_sizes, project_logical_sizes
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(detect_schema(db).family, "v2")
            first = session_logical_sizes(db)["s"]
            db.execute("UPDATE instruction_blob SET value=? WHERE hash='history'", ('"' + 'x' * 1000 + '"',))
            second = session_logical_sizes(db)["s"]
            self.assertEqual(second - first, 1000 - len("history-only blob"))
            self.assertEqual(project_logical_sizes(db)["new"], second)
            self.assertEqual(project_logical_sizes(db)["old"], 0)
            db.execute("DELETE FROM event")
            self.assertEqual(detect_schema(db).family, "v2")
            self.assertGreater(session_logical_sizes(db)["s"], 0)

    def test_session_estimate_callback_preserves_results_errors_and_readonly_behavior(self):
        """The additive callback keeps selection and validation order unless it raises."""
        from opencode_db import schema, prune

        before = self.path.read_bytes()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            calls = []
            for filters in ({}, {'project_id': 'new'}, {'project_id': 'old'},
                            {'session_id': 's'}, {'session_id': 'missing'}):
                with self.subTest(filters=filters):
                    expected = schema.session_logical_sizes(db, **filters)
                    actual = schema.session_logical_sizes(db, check_deadline=lambda: calls.append(None), **filters)
                    self.assertEqual(list(actual.items()), list(expected.items()))
                    self.assertEqual(schema.session_logical_sizes(db, check_deadline=None, **filters), expected)
                    self.assertEqual(prune.session_logical_sizes(db, **filters), expected)
                    with patch.object(prune.time, 'monotonic', return_value=0.0):
                        self.assertEqual(prune.session_logical_sizes(db, deadline=1.0, **filters), expected)
            self.assertTrue(calls)
            failure = RuntimeError('caller-owned cancellation')
            def cancel():
                raise failure
            with self.assertRaises(RuntimeError) as raised:
                schema.session_logical_sizes(db, check_deadline=cancel)
            self.assertIs(raised.exception, failure)
            # Two distinct invalid dependencies must retain the first refusal.
            db.execute("UPDATE session_v2 SET parent_id='missing'")
            db.execute("DELETE FROM instruction_blob WHERE hash='history'")
            for callback in (None, lambda: None):
                with self.assertRaisesRegex(schema.SchemaError, '^database parent or fork dependency is missing$'):
                    schema.session_logical_sizes(db, check_deadline=callback)
            with self.assertRaisesRegex(prune.PruneError, '^database parent or fork dependency is missing$') as raised:
                prune.session_logical_sizes(db)
            self.assertNotIsInstance(raised.exception, prune.PruneOperationalError)
            db.rollback()
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_versions_mixed_and_linked_state_refuse(self):
        changes = [
            "INSERT INTO migration VALUES('20990101000000_future',1)",
            "UPDATE event SET type='session.instructions.updated.99'",
            "CREATE TABLE session_input(session_id TEXT)",
            "CREATE TABLE unknown_link(session_id TEXT)",
            "CREATE TABLE unknown_link(message TEXT REFERENCES session_message(id))",
            "CREATE TRIGGER unknown_trigger AFTER INSERT ON session_message BEGIN SELECT 1; END",
            "DELETE FROM instruction_blob WHERE hash='history'",
            "DELETE FROM kv WHERE key='migration.v1-v2'",
            "UPDATE kv SET value='{\"phase\":\"sessions\"}' WHERE key='migration.v1-v2'",
            "ALTER TABLE session_message ADD COLUMN future_reference TEXT",
            "UPDATE session_v2 SET workspace_id='missing'",
        ]
        for index, sql in enumerate(changes):
            with self.subTest(sql=sql):
                path = Path(self.temp.name) / f"bad{index}.db"
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(sql)
                with self.assertRaises(InspectionError):
                    inspect_database(path, "show-project", project_id="new", estimate_project_size=True)

    def test_v2_move_and_prune_admission_keep_legacy_transfer_guard(self):
        """U36/U37 admit their own operations without widening legacy admission."""
        before = self.path.read_bytes()
        self.assertEqual(plan_prune(PruneRequest(str(self.path), oldest="1")).preview.sessions_to_prune, 1)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as db, db:
            with self.assertRaisesRegex(TransferError, "v2.*not supported"):
                _validate_session_schema(db, archive=False)
            fingerprint = move_schema.validate_schema(db, move_error=RuntimeError, quote=lambda s: '"'+s+'"', max_schema_objects=1000, max_fingerprint_bytes=1000000, max_scalar_bytes=100000, check_deadline=lambda: None)
            self.assertTrue(any(row[1] == 'session_v2' for row in fingerprint))

    def test_shared_history_and_fork_ancestors_are_counted_once_per_project(self):
        from opencode_db.schema import session_logical_sizes, project_logical_sizes, SchemaError
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated,fork_session_id,fork_boundary) VALUES('child','new','c','/new','2',1,1,'s',?)", (json.dumps({"type": "through", "messageID": "msg_a"}),))
            db.execute("INSERT INTO event_sequence VALUES('child',0,NULL)")
            db.execute("INSERT INTO event VALUES('evt_fork','child',0,1,'session.forked.2',?)", (json.dumps({"sessionID": "child", "parentID": "s", "boundary": {"type": "through", "messageID": "msg_a"}, "instructions": {"old": "history"}}),))
            sizes = session_logical_sizes(db)
            self.assertGreater(sizes["child"], sizes["s"])
            self.assertEqual(project_logical_sizes(db)["new"], sizes["child"])
            db.execute("UPDATE session_v2 SET project_id='old' WHERE id='s'")
            self.assertEqual(project_logical_sizes(db)["new"], sizes["child"])
            db.execute("DELETE FROM instruction_blob WHERE hash='history'")
            with self.assertRaisesRegex(SchemaError, "blob dependency"):
                session_logical_sizes(db)

    def test_baseline_watermark_and_event_tail_are_distinct(self):
        from opencode_db.schema import session_logical_sizes, SchemaError
        with closing(sqlite3.connect(self.path)) as db, db:
            # Reserved sequence gaps and no archived events are normal, not loss.
            db.execute("DELETE FROM event")
            db.execute("UPDATE event_sequence SET seq=100")
            self.assertGreater(session_logical_sizes(db)["s"], 0)
            db.execute("UPDATE event_sequence SET seq=0")
            with self.assertRaisesRegex(SchemaError, "watermark dependency"):
                session_logical_sizes(db)

    def test_missing_parent_boundary_and_initial_blob_refuse_estimates(self):
        from opencode_db.schema import session_logical_sizes, SchemaError
        for sql in (
            "UPDATE session_v2 SET parent_id='missing'",
            "UPDATE session_v2 SET fork_session_id='s', fork_boundary='{\"type\":\"through\",\"messageID\":\"missing\"}'",
            "UPDATE instruction_state SET initial_values='{\"old\":\"missing\"}'",
        ):
            with self.subTest(sql=sql), closing(sqlite3.connect(self.path)) as db:
                db.execute("BEGIN")
                db.execute(sql)
                with self.assertRaises(SchemaError):
                    session_logical_sizes(db)
                db.rollback()

    def test_current_pending_rows_and_private_workspace_are_not_omitted(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO workspace VALUES('ws','provider',?,1,1)", (json.dumps({"secret": "workspace-private"}),))
            db.execute("UPDATE session_v2 SET workspace_id='ws'")
            db.execute("INSERT INTO session_pending VALUES('older','s','user',?,'queue',7,7)", (json.dumps({"text": "old pending"}),))
            db.execute("INSERT INTO worktree VALUES('new','/new/worktree','git',1)")
        text = inspect_database(self.path, "show-project", project_id="new")
        self.assertIn("pending_inputs: 2", text)
        self.assertIn("pending_controls: 1", text)
        self.assertIn("worktree_directory: /new/worktree", text)
        self.assertNotIn("workspace-private", text)
        self.assertNotIn("old pending", text)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO session_pending VALUES('msg_pending','s','user','{}','queue',6,6)")
        with self.assertRaisesRegex(InspectionError, "ambiguous"):
            inspect_database(self.path, "show-session", session_id="s")

    def test_selected_transcript_never_reads_another_session_body(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES('other','new','o','/new','2',1,1)")
            db.execute("INSERT INTO session_message VALUES('other-msg','other','user',0,1,1,'malformed-private-body')")
        text = inspect_database(self.path, "show-session", session_id="s")
        self.assertIn("user: visible question", text)
        self.assertNotIn("malformed-private-body", text)

    def test_read_snapshot_remains_consistent_during_normal_wal_write(self):
        connect = sqlite3.connect
        with closing(connect(self.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            changed = []
            def open_reader(*args, **kwargs):
                db = connect(*args, **kwargs)
                def interleave(sql):
                    if sql == "SELECT id FROM migration" and not changed:
                        writer.execute("UPDATE session_v2 SET directory='/after'")
                        writer.commit()
                        changed.append(True)
                db.set_trace_callback(interleave)
                return db
            with patch("opencode_db.inspect.sqlite3.connect", side_effect=open_reader):
                text = inspect_database(self.path, "show-session", session_id="s", estimate_session_size=True)
            self.assertTrue(changed)
            self.assertIn("directory: /new", text)
            self.assertNotIn("directory: /after", text)
            self.assertEqual(writer.execute("SELECT directory FROM session_v2").fetchone(), ("/after",))

    def test_cleanup_admits_known_v2_candidate_and_preserves_source(self):
        root = self.path.parent
        before = self.path.read_bytes()
        environment = TargetEnvironment(
            mountinfo_reader=lambda: f"36 25 0:32 / {root} rw - ext4 /dev/test rw\n",
            storage_probe=lambda _: StorageSpace(1 << 30, 10000),
        )
        captured = capture_source_set(str(self.path), scratch_dir=str(root / "scratch"), environment=environment)
        self.assertTrue(captured.accepted)
        outcome = clean_snapshot(captured.snapshot_dir, scratch_dir=str(root / "scratch"), environment=environment)
        self.assertTrue(outcome.installable, outcome)
        self.assertEqual(outcome.preview["recent_sessions"][0]["title"], "Current")
        self.assertEqual(outcome.preview["recent_sessions"][0]["project_id"], "new")
        self.assertEqual(self.path.read_bytes(), before)

    def test_preexisting_v2_candidate_with_missing_references_cannot_be_installed(self):
        from opencode_db.artifacts import select_candidate
        from opencode_db.install import install_candidate
        root = self.path.parent
        environment = TargetEnvironment(
            mountinfo_reader=lambda: f"36 25 0:32 / {root} rw - ext4 /dev/test rw\n",
            storage_probe=lambda _: StorageSpace(1 << 30, 10000),
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM instruction_blob WHERE hash='history'")
        captured = capture_source_set(str(self.path), scratch_dir=str(root / "scratch"), environment=environment)
        # Simulate a pre-U25 generic cleanup receipt; install must independently
        # require complete v2 references even when SQL integrity and FKs pass.
        with patch("opencode_db.cleanup._require_cleanup_schema", return_value="session_v2"):
            previous = clean_snapshot(captured.snapshot_dir, scratch_dir=str(root / "scratch"), environment=environment)
        self.assertTrue(previous.installable)
        selected = select_candidate(str(self.path), previous.candidate_id)
        before = self.path.read_bytes()
        installed = install_candidate(str(self.path), selected, scratch_dir=str(root / "scratch"), environment=environment)
        self.assertEqual(installed.code, "cleanup_schema_unsupported")
        self.assertEqual(self.path.read_bytes(), before)

    def test_source_backed_v1_and_transitional_families_keep_legacy_views(self):
        from opencode_db.schema import detect_schema, session_logical_sizes
        for transitional in (False, True):
            with self.subTest(transitional=transitional):
                path = self.path.parent / f"legacy-{transitional}.db"
                create_legacy_database(path, transitional=transitional)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(detect_schema(db).family, "transitional" if transitional else "v1")
                    self.assertGreater(session_logical_sizes(db)["s"], 0)
                text = inspect_database(path, "show-session", session_id="s", estimate_session_size=True)
                self.assertIn("legacy body", text)
                if transitional:
                    self.assertEqual(text.count("projected body"), 1)
                    self.assertIn("pending_inputs: 1", text)

    def test_source_backed_v1_events_keep_family_and_session_owned_bytes(self):
        """Keep pre-projection v1 identity and charge both historical event rows."""
        from opencode_db.schema import detect_schema, session_logical_sizes, project_logical_sizes
        plain = self.path.parent / "legacy-plain.db"
        historical = self.path.parent / "legacy-events.db"
        create_legacy_database(plain)
        create_legacy_database(historical, events=True)
        with closing(sqlite3.connect(plain)) as db:
            baseline = session_logical_sizes(db)["s"]
        with closing(sqlite3.connect(historical)) as db:
            schema = detect_schema(db)
            self.assertEqual(schema.family, "v1")
            self.assertTrue({"session_message", "session_input", "session_context_epoch"}.isdisjoint(schema.tables))
            self.assertIn(("event_sequence", "aggregate_id"), schema.owned)
            self.assertIn(("event", "aggregate_id"), schema.owned)
            # SQLite logical bytes include each integer's textual representation.
            event_bytes = sum(len(value.encode()) for value in (
                "s", "0", "evt_legacy", "s", "0", "session.created.1", '{"sessionID":"s"}',
            ))
            self.assertEqual(session_logical_sizes(db)["s"], baseline + event_bytes)
            self.assertEqual(project_logical_sizes(db)["p"], baseline + event_bytes)
        before = historical.read_bytes()
        text = inspect_database(historical, "show-session", session_id="s", estimate_session_size=True)
        self.assertIn("legacy body", text)
        self.assertEqual(historical.read_bytes(), before)

    def test_shared_placement_and_project_events_are_readonly_dependencies(self):
        from opencode_db.schema import session_logical_sizes, project_logical_sizes
        with closing(sqlite3.connect(self.path)) as db, db:
            first = session_logical_sizes(db)["s"]
            db.execute("INSERT INTO kv VALUES('mkchad.directory:[\"/new\",null]',?,1,1)", (json.dumps({"projectID": "new", "root": "/new"}),))
            db.execute("INSERT INTO worktree VALUES('new','/new',NULL,1)")
            db.execute("INSERT INTO kv VALUES('mkchad.instructions-reset:s','10',1,1)")
            db.execute("INSERT INTO event_sequence VALUES('new',0,NULL)")
            db.execute("INSERT INTO event VALUES('evt_project','new',0,1,'worktree.resolved.1',?)", (json.dumps({"projectID": "new", "directory": "/new", "previous": "old"}),))
            second = session_logical_sizes(db)["s"]
            self.assertGreater(second, first)
            self.assertEqual(project_logical_sizes(db)["new"], second)
            # Global private metadata is never session payload.
            db.execute("UPDATE credential SET value=?", ('x' * 1000,))
            db.execute("INSERT INTO kv VALUES('global.private','\"secret\"',1,1)")
            self.assertEqual(session_logical_sizes(db)["s"], second)

    def test_unknown_event_aggregate_cannot_claim_complete_estimates(self):
        from opencode_db.schema import session_logical_sizes, SchemaError
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO event_sequence VALUES('missing',0,NULL)")
            db.execute("INSERT INTO event VALUES('evt_missing','missing',0,1,'session.instructions.updated.2',?)", (json.dumps({"sessionID": "missing", "delta": {}}),))
            with self.assertRaisesRegex(SchemaError, "ownership is unknown"):
                session_logical_sizes(db)
            db.execute("UPDATE event_sequence SET seq=1 WHERE aggregate_id='missing'")
            db.execute("INSERT INTO event VALUES('evt_deleted','missing',1,1,'session.deleted.2',?)", (json.dumps({"sessionID": "missing"}),))
            self.assertGreater(session_logical_sizes(db)["s"], 0)

    def test_native_idle_projection_is_a_nontext_label(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO session_message VALUES('msg_idle','s','idle',3,1,1,?)", (json.dumps({"outcome": "succeeded", "time": {"created": 1}}),))
        text = inspect_database(self.path, "show-session", session_id="s")
        self.assertIn("v2_idle: present", text)
        self.assertIn("completed_assistant_messages: 1", text)

    def test_native_shell_terminal_states_hide_structured_output(self):
        for status in ("running", "exited", "timeout", "killed"):
            with self.subTest(status=status):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("DELETE FROM session_message WHERE id='msg_shell'")
                    db.execute("INSERT INTO session_message VALUES('msg_shell','s','shell',3,1,1,?)", (json.dumps({"shellID": "sh_fixture", "command": "private-command", "status": status, "output": {"output": "private-output", "cursor": 14, "size": 14, "truncated": False}, "time": {"created": 1}}),))
                text = inspect_database(self.path, "show-session", session_id="s")
                self.assertIn("shell: present", text)
                self.assertNotIn("private-command", text)
                self.assertNotIn("private-output", text)


if __name__ == "__main__":
    unittest.main()
