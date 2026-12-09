"""Schema-aware pruning contracts on generated native and mixed SQLite layouts."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from opencode_db import cleanup, inspect, prune, staged_install, staged_prune as stage
from opencode_db.transfer import TransferError, export_sessions
from opencode_db.session_schema import resolve_layout, session_relation
from schema_fixtures import create_native_database, insert_native_session

_ROOT = Path("/tmp/opencode-db-v1")


class SessionSchemaTests(unittest.TestCase):
    """Use synthetic schema families only, with no live or operator DB access."""

    def setUp(self):
        _ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def fixture(self, *, parts=False):
        """Create a distinct populated native fixture and its private work root."""
        directory = self.root / ("parts" if parts else "inbox")
        directory.mkdir()
        database = directory / "opencode.db"
        create_native_database(database, parts=parts)
        for identifier, project, stamp in (("old","a",1),("latest","a",3),("sole","b",0)):
            insert_native_session(database, identifier, project, stamp, legacy=identifier == "old")
        work = directory / "work"
        work.mkdir(mode=0o700)
        return database, work

    def test_modern_layouts_deduplicate_catalog_ids_with_native_activity(self):
        """Read native metadata despite newer stale legacy activity for the same ID."""
        for parts in (False, True):
            with self.subTest(parts=parts):
                database, _ = self.fixture(parts=parts)
                before = database.read_bytes()
                with closing(sqlite3.connect(database)) as db:
                    layout = resolve_layout(db)
                    self.assertEqual(layout.name, "event-v2")
                    self.assertEqual(db.execute(f"SELECT id,time_updated FROM {session_relation(db)} ORDER BY id").fetchall(), [("latest",3),("old",1),("sole",0)])
                self.assertEqual(database.read_bytes(), before)

    def test_size_prune_preserves_latest_native_sessions_and_shared_data(self):
        """Delete all selected physical families, but preserve global events/blobs."""
        for parts in (False, True):
            with self.subTest(parts=parts):
                database, _ = self.fixture(parts=parts)
                outcome = prune.prune_sessions(database, target_size="1B", keep_latest_per_project=True, vacuum=True)
                self.assertEqual(outcome.deleted_sessions, 1)
                self.assertFalse(outcome.target_size_reached)
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(db.execute("SELECT id FROM session_v2 ORDER BY id").fetchall(), [("latest",),("sole",)])
                    self.assertEqual(db.execute("SELECT id FROM session").fetchall(), [])
                    for table, column in resolve_layout(db).children:
                        self.assertIsNone(db.execute(f'SELECT 1 FROM "{table}" WHERE "{column}"=?', ("old",)).fetchone(), table)
                    self.assertEqual(db.execute("SELECT id FROM credential").fetchall(), [("fixture",)])
                    self.assertEqual(db.execute("SELECT hash FROM instruction_blob").fetchall(), [("shared",)])
                    self.assertEqual(db.execute("SELECT id FROM event WHERE aggregate_id='project:a'").fetchall(), [("global",)])
                    if parts:
                        self.assertEqual(db.execute("SELECT hash FROM blob").fetchall(), [("attachment",)])
                        self.assertEqual(db.execute("SELECT id FROM automation WHERE session_id IS NULL").fetchall(), [("global",)])
                        self.assertIsNotNone(db.execute("SELECT 1 FROM automation WHERE session_id='old'").fetchone())
                        self.assertIsNotNone(db.execute("SELECT 1 FROM blob_v2 WHERE session_id='old'").fetchone())
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_missing_schema_refuses_before_scanning_integrity(self):
        """Explain missing schema metadata immediately rather than after a long scan."""
        database, _ = self.fixture()
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TABLE session_inbox")
        with patch.object(prune, "_validate_prune_database_health", side_effect=AssertionError("expensive scan")):
            with self.assertRaisesRegex(prune.PruneError, "missing table session_inbox"):
                prune.plan_prune(prune.PruneRequest(str(database), oldest="1"))

    def test_sizes_account_for_both_physical_families_without_shared_blobs(self):
        """Logical estimates include every deletable row exactly once per logical ID."""
        database, _ = self.fixture(parts=True)
        with closing(sqlite3.connect(database)) as db:
            layout = resolve_layout(db)
            sizes = prune.session_logical_sizes(db)
            expected = 0
            for table, owner in layout.owned:
                for row in db.execute(f'SELECT * FROM "{table}" WHERE "{owner}"=?', ("old",)):
                    expected += sum(len(value) if isinstance(value, bytes) else len(str(value).encode()) for value in row if value is not None)
            self.assertEqual(sizes["old"], expected)
            self.assertEqual(prune.project_logical_sizes(db), {"a": sizes["old"]+sizes["latest"], "b": sizes["sole"]})

    def test_staged_prune_and_catchup_use_native_catalog_and_do_not_resurrect_unchanged_rows(self):
        """Snapshot, prune, restore changed IDs and retain global/shared metadata safely."""
        database, work = self.fixture(parts=True)
        job = stage.create_job(prune.PruneRequest(str(database), target_size="1B", keep_latest_per_project=True, staged=True, work_dir=str(work)))
        with stage.job_lock(job):
            stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM session_v2").fetchone(), (3,))
            db.execute("UPDATE session_v2 SET time_updated=20 WHERE id='old'")
            db.commit()
        insert_native_session(database, "new", "b", 30)
        with stage.job_lock(job):
            result = stage.update_job(job, 30, progress=lambda _: None)
        self.assertEqual(result["result"]["restored_pruned_sessions"], 1)
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertEqual(db.execute("SELECT id FROM session_v2 ORDER BY id").fetchall(), [("latest",),("new",),("old",),("sole",)])
            self.assertEqual(db.execute("SELECT id FROM session").fetchall(), [("old",)])
            self.assertEqual(db.execute("SELECT id FROM automation WHERE session_id IS NULL").fetchall(), [("global",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_native_only_and_unimported_legacy_sessions_share_one_retention_budget(self):
        """Include legacy-only sessions without letting legacy mirrors win ranking."""
        database, _ = self.fixture()
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO session VALUES ('legacy','b','/fixture/b','unimported',0,4,NULL)")
            db.commit()
        outcome = prune.prune_sessions(database, target_size="1B", keep_latest_per_project=True)
        self.assertEqual(outcome.deleted_sessions, 2)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute(f"SELECT id FROM {session_relation(db)} ORDER BY id").fetchall(), [("latest",),("legacy",)])
            self.assertEqual(db.execute("SELECT id FROM session").fetchall(), [("legacy",)])
            db.executescript("DROP TABLE part; DROP TABLE message; DROP TABLE todo; DROP TABLE session_share; DROP TABLE session;")
        self.assertEqual(prune.prune_sessions(database, target_size="1B", keep_latest_per_project=True).deleted_sessions, 0)

    def test_native_inspection_uses_current_metadata_inboxes_and_projected_parts(self):
        """List each ID once and retain normal transcript privacy/content filters."""
        database, _ = self.fixture(parts=True)
        listing = inspect.inspect_database(database, "list-sessions", estimate_session_size=True)
        self.assertEqual(listing.count("session_id:"), 3)
        self.assertNotIn("stale legacy title", listing)
        self.assertNotIn("not-a-credential", listing)
        transcript = inspect.inspect_database(database, "show-session", session_id="latest")
        self.assertIn("assistant: fixture latest", transcript)
        self.assertIn("pending_inputs: 1", transcript)
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE workspace(id TEXT PRIMARY KEY, provider TEXT, binding TEXT)")
            db.execute("INSERT INTO workspace VALUES ('workspace','fixture','{}')")
            db.commit()
            summary = cleanup._recent_sessions(db)
            self.assertEqual([row["id"] for row in summary], ["latest", "old", "sole"])
            db.execute("DELETE FROM session_part WHERE message_id='assistant-latest'")
            db.execute("UPDATE session_message SET data=? WHERE id='assistant-latest'", ('{"content":[{"type":"text","text":"inline fallback"}]}',))
            db.commit()
        self.assertIn("assistant: inline fallback", inspect.inspect_database(database, "show-session", session_id="latest"))
        self.assertIn("project_id: a", inspect.inspect_database(database, "list-projects", estimate_project_size=True))

    def test_unreferenced_shared_blobs_are_garbage_collected(self):
        """Delete orphan shared payloads but preserve values referenced by retained state."""
        database, _ = self.fixture(parts=True)
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO blob VALUES ('unreferenced',X'0102')")
            db.execute("INSERT INTO instruction_blob VALUES ('unreferenced','\"retained\"')")
            db.commit()
        prune.prune_sessions(database, target_size="1B", keep_latest_per_project=True, vacuum=True)
        with closing(sqlite3.connect(database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM blob WHERE hash='unreferenced'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM instruction_blob WHERE hash='unreferenced'").fetchone())

    def test_unknown_tables_partial_layouts_and_migrated_missing_tables_refuse(self):
        """Known layouts are explicit, not an allow-any-existing-table deletion rule."""
        mutations = (
            "CREATE TABLE unknown_owned(SESSION_ID TEXT)",
            "CREATE TABLE unknown_link(ref TEXT REFERENCES session_v2(id))",
            "ALTER TABLE instruction_state RENAME COLUMN current_values TO unknown_values",
            "CREATE TABLE migration(id TEXT PRIMARY KEY,time_completed INTEGER); INSERT INTO migration VALUES ('20261029002625_session_part',0)",
            "DROP TABLE session_inbox; CREATE TABLE session_inbox(id TEXT,session_id TEXT REFERENCES session(id),type TEXT,payload TEXT,enqueued_seq INTEGER)",
        )
        for index, mutation in enumerate(mutations):
            with self.subTest(mutation=index):
                database = self.root / f"bad-{index}.db"
                create_native_database(database)
                insert_native_session(database,"preserve","a",1)
                with closing(sqlite3.connect(database)) as db:
                    db.executescript(mutation)
                with self.assertRaises(prune.PruneError), patch.object(prune, "_validate_prune_database_health", side_effect=AssertionError("expensive scan")):
                    prune.plan_prune(prune.PruneRequest(str(database), oldest="1"))
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(db.execute("SELECT id FROM session_v2").fetchall(), [("preserve",)])

    def test_schema_change_invalidates_review_even_when_count_and_selection_match(self):
        """Never apply a selection reviewed against a different physical storage layout."""
        database, _ = self.fixture()
        reviewed = prune.plan_prune(prune.PruneRequest(str(database), oldest="1"))
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE INDEX added_after_review ON session_v2(time_updated)")
        with self.assertRaisesRegex(prune.PruneError, "preview is stale"):
            prune.apply_prune_plan(reviewed)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM session_v2").fetchone(), (3,))

    def test_native_parent_fork_and_projected_part_boundaries_refuse_without_deletion(self):
        """Protect retained dependencies and cross-session cascades in native storage."""
        for field in ("parent_id", "fork_session_id", "projected_part", "job_child"):
            with self.subTest(field=field):
                database = self.root / f"boundary-{field}.db"
                create_native_database(database, parts=True)
                insert_native_session(database,"old","a",1)
                insert_native_session(database,"latest","a",2)
                with closing(sqlite3.connect(database)) as db:
                    if field == "projected_part":
                        db.execute("UPDATE session_part SET message_id='assistant-latest',ordinal=7 WHERE session_id='old'")
                    elif field == "job_child":
                        db.execute("UPDATE job SET child_session_id='old' WHERE session_id='latest'")
                    else:
                        db.execute(f"UPDATE session_v2 SET {field}='old' WHERE id='latest'")
                    db.commit()
                with self.assertRaises(prune.PruneError):
                    prune.prune_sessions(database, target_size="1B", keep_latest_per_project=True)
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM session_v2").fetchone(), (2,))

    def test_staged_resume_after_committed_prune_does_not_select_another_batch(self):
        """Schema-aware retry retains the exact selection across interrupted vacuum."""
        database, work = self.fixture()
        job = stage.create_job(prune.PruneRequest(str(database), target_size="1B", keep_latest_per_project=True, vacuum=True, staged=True, work_dir=str(work)))
        with stage.job_lock(job), patch.object(stage, "_vacuum", side_effect=RuntimeError("interrupted vacuum")):
            with self.assertRaisesRegex(RuntimeError, "interrupted vacuum"):
                stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)
        with stage.job_lock(job), patch.object(stage, "apply_prune_plan", side_effect=AssertionError("pruning repeated")):
            self.assertEqual(stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)["phase"], "ready")
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertEqual(db.execute("SELECT id FROM session_v2 ORDER BY id").fetchall(), [("latest",),("sole",)])

    def test_staged_updates_roll_back_owned_and_shared_changes_together(self):
        """Bound shared-blob metadata without buffering payloads or losing retry safety."""
        database, work = self.fixture(parts=True)
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE blob SET data=?", (b"x" * 8192,))
            db.commit()
        job = stage.create_job(prune.PruneRequest(str(database), oldest="1", staged=True, work_dir=str(work)))
        with stage.job_lock(job), patch.object(stage, "_MAX_GLOBAL", 1024):
            stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)
        before = job.candidate.read_bytes()
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO blob VALUES ('new-shared',?)", (b"n" * 8192,))
            db.execute("INSERT INTO instruction_blob VALUES ('new-baseline',?)", ('"' + 'x'*8192 + '"',))
            db.execute("UPDATE session_v2 SET time_updated=20 WHERE id='old'")
            db.execute("UPDATE instruction_state SET current_values=? WHERE session_id='old'", ('{"fixture":"new-baseline"}',))
            db.execute("UPDATE session_message SET data=? WHERE id='msg-old'", ('{"uri":"media:new-shared"}',))
            db.commit()
        with stage.job_lock(job), patch.object(stage,"_validate_image",side_effect=RuntimeError("reject update")):
            with self.assertRaisesRegex(RuntimeError,"reject update"):
                stage.update_job(job,30,progress=lambda _:None)
        self.assertEqual(job.candidate.read_bytes(), before)
        with stage.job_lock(job), patch.object(stage,"_MAX_GLOBAL",1024):
            stage.update_job(job,30,progress=lambda _:None)
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertEqual(db.execute("SELECT length(data) FROM blob WHERE hash='new-shared'").fetchone(), (8192,))
            self.assertIsNotNone(db.execute("SELECT 1 FROM instruction_blob WHERE hash='new-baseline'").fetchone())
            self.assertEqual(db.execute("SELECT time_updated FROM session_v2 WHERE id='old'").fetchone(), (20,))

    def test_staged_source_deletions_do_not_restore_unchanged_pruned_sessions(self):
        """Respect explicit source deletion, retaining shared blobs and unrelated globals."""
        database, work = self.fixture()
        job = stage.create_job(prune.PruneRequest(str(database), target_size="1B", keep_latest_per_project=True, staged=True, work_dir=str(work)))
        with stage.job_lock(job):
            stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)
        with closing(sqlite3.connect(database)) as db:
            for table, column in resolve_layout(db).owned:
                db.execute(f'DELETE FROM "{table}" WHERE "{column}"=?', ("latest",))
            db.commit()
        with stage.job_lock(job):
            stage.update_job(job,30,progress=lambda _:None)
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertEqual(db.execute("SELECT id FROM session_v2").fetchall(), [("sole",)])
            self.assertEqual(db.execute("SELECT id FROM session").fetchall(), [])

    def test_native_migration_marker_changes_require_restarting_the_staged_job(self):
        """Do not treat native schema-generation changes as ordinary metadata catch-up."""
        database, work = self.fixture()
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE migration(id TEXT PRIMARY KEY,time_completed INTEGER)")
            db.execute("INSERT INTO migration VALUES ('fixture-native-generation',1)")
            db.commit()
        job = stage.create_job(prune.PruneRequest(str(database), oldest="1", staged=True, work_dir=str(work)))
        with stage.job_lock(job):
            stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE migration SET time_completed=2")
            db.commit()
        with stage.job_lock(job), self.assertRaisesRegex(prune.PruneError,"schema changed"):
            stage.update_job(job,30,progress=lambda _:None)

    def test_native_cutover_and_rollback_preserve_the_original_storage_families(self):
        """Install only on an explicit synthetic source, then restore its original set."""
        database, work = self.fixture(parts=True)
        job = stage.create_job(prune.PruneRequest(str(database), target_size="1B", keep_latest_per_project=True, staged=True, work_dir=str(work)))
        with stage.job_lock(job):
            stage.prepare_job(job,30,authorize=lambda _:None,progress=lambda _:None)
            staged_install.install_job(job,30,progress=lambda _:None)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM session_v2").fetchone(), (2,))
        with stage.job_lock(job):
            staged_install.rollback_job(job,30,progress=lambda _:None)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM session_v2").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT id FROM session").fetchall(), [("old",)])

    def test_transfer_refuses_native_layout_instead_of_exporting_legacy_only(self):
        """The older transfer archive format must not silently omit native session data."""
        database, _ = self.fixture()
        with self.assertRaisesRegex(TransferError,"native V2 session transfer is unsupported"):
            export_sessions(database,self.root,self.root / "exports")


if __name__ == "__main__":
    unittest.main()
