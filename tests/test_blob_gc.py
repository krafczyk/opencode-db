"""Synthetic shared-blob reachability, transactional pruning and staged recovery."""

from contextlib import closing, redirect_stdout, redirect_stderr
import io
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from opencode_db import blob_gc, cli, prune, staged_prune as stage
from schema_fixtures import create_native_database, insert_native_session


class BlobGCTests(unittest.TestCase):
    """Exercise only generated SQLite data beneath the declared disposable root."""

    def setUp(self):
        root = Path("/tmp/opencode-db-v1")
        root.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "fixture.db"
        self.work = self.root / "work"
        self.work.mkdir(mode=0o700)
        create_native_database(self.database, parts=True)
        for identifier, project, stamp in (("old", "a", 1), ("keep", "a", 2), ("other", "b", 3)):
            insert_native_session(self.database, identifier, project, stamp, legacy=identifier == "old")

    def sql(self, statement, parameters=()):
        """Commit a test-only fixture mutation, returning fetched rows when present."""
        with closing(sqlite3.connect(self.database)) as db:
            result = db.execute(statement, parameters).fetchall()
            db.commit()
            return result

    def hashes(self, table):
        """Read synthetic fixture identities for exact set assertions."""
        return {row[0] for row in self.sql(f"SELECT hash FROM {table}")}

    def test_final_owner_releases_payload_but_shared_payload_survives(self):
        """Deletion counts both physical families without double-freeing shared media."""
        self.sql("INSERT INTO blob VALUES ('old-only',X'0102')")
        self.sql("INSERT INTO blob_ref VALUES ('old','msg-old','old-only')")
        self.sql("INSERT INTO instruction_blob VALUES ('old-value','\"old baseline\"')")
        self.sql("UPDATE instruction_state SET current_values=? WHERE session_id='old'", ('{"old":"old-value"}',))
        result = prune.prune_sessions(self.database, oldest="1", estimate_size=True)
        self.assertEqual(result.deleted_sessions, 1)
        self.assertEqual(self.hashes("blob"), {"attachment"})
        self.assertEqual(self.hashes("instruction_blob"), {"shared"})
        summaries = {value.table: value for value in result.blobs}
        self.assertEqual(summaries["blob"].blobs_to_delete, 1)
        self.assertEqual(summaries["instruction_blob"].blobs_to_delete, 1)
        self.assertGreater(result.deleted_logical_bytes, 0)
        self.assertTrue(summaries["blob_v2"].external)
        self.assertEqual(summaries["blob_v2"].blobs_to_delete, 0)
        self.assertEqual(self.sql("SELECT id FROM blob_v2 WHERE session_id='old'"), [("old",)])

    def test_retained_projections_queue_history_and_global_roots_protect_blobs(self):
        """Current blob_ref rows alone are not the complete reference graph."""
        cases = (
            ("session_message", "data", "id='msg-keep'", '{"content":[{"uri":"media:kept"}]}'),
            ("session_part", "data", "session_id='keep'", '{"uri":"media:kept"}'),
            ("session_inbox", "payload", "session_id='keep'", '{"uri":"media:kept"}'),
            ("event", "data", "id='event-keep'", '{"uri":"media:kept"}'),
            ("event", "data", "id='global'", '{"uri":"media:kept"}'),
            ("automation", "action", "id='old'", '{"uri":"media:kept"}'),
            ("instruction_entry", "value", "session_id='keep'", '{"uri":"media:kept"}'),
        )
        for table, column, predicate, value in cases:
            with self.subTest(table=table, predicate=predicate):
                self.sql("INSERT OR IGNORE INTO blob VALUES ('kept',X'01')")
                self.sql(f"UPDATE {table} SET {column}=? WHERE {predicate}", (value,))
                reviewed = prune.plan_prune(prune.PruneRequest(str(self.database), oldest="1"))
                self.assertNotIn(("blob", "kept"), reviewed.evidence.selected_blobs)
                self.sql(f"UPDATE {table} SET {column}='{{}}' WHERE {predicate}")
        result = prune.prune_sessions(self.database, oldest="1")
        self.assertEqual(result.deleted_sessions, 1)
        self.assertNotIn("kept", self.hashes("blob"))

    def test_instruction_history_and_indirect_media_reachability(self):
        """An old instruction value survives historical deltas after baseline changes."""
        self.sql("INSERT INTO blob VALUES ('indirect',X'0102')")
        self.sql("INSERT INTO instruction_blob VALUES (?,?)", ("historical", '{"uri":"media:indirect"}'))
        self.sql("INSERT INTO instruction_blob VALUES (?,?)", ("orphan-value", '{"uri":"media:orphan-media"}'))
        self.sql("INSERT INTO blob VALUES ('orphan-media',X'0304')")
        self.sql("UPDATE event SET data=? WHERE id='event-keep'", ('{"delta":{"fixture":"historical"}}',))
        prune.prune_sessions(self.database, oldest="1")
        self.assertIn("historical", self.hashes("instruction_blob"))
        self.assertIn("indirect", self.hashes("blob"))
        self.assertNotIn("orphan-value", self.hashes("instruction_blob"))
        self.assertNotIn("orphan-media", self.hashes("blob"))

    def test_preview_binds_reference_owners_even_when_counts_do_not_change(self):
        """A changed private reference graph invalidates an otherwise identical preview."""
        reviewed = prune.plan_prune(prune.PruneRequest(str(self.database), oldest="1"))
        self.sql("UPDATE instruction_state SET initial_values='{}',current_values='{}' WHERE session_id='keep'")
        with self.assertRaisesRegex(prune.PruneError, "preview is stale"):
            prune.apply_prune_plan(reviewed)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM session_v2"), [(3,)])

    def test_blob_and_session_deletion_roll_back_together(self):
        """Failure after blob unlink SQL still rolls back all SQLite changes."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        reviewed = prune.plan_prune(prune.PruneRequest(str(self.database), oldest="1"))
        real = prune.delete_scheduled
        def fail_after_delete(*args):
            real(*args)
            raise prune.PruneError("synthetic post-delete failure")
        with patch.object(prune, "delete_scheduled", side_effect=fail_after_delete):
            with self.assertRaisesRegex(prune.PruneError, "synthetic"):
                prune.apply_prune_plan(reviewed)
        self.assertIn("orphan", self.hashes("blob"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM session_v2"), [(3,)])

    def test_size_target_counts_shared_storage_once_and_reclaims_orphans_first(self):
        """Do not delete extra sessions just because a shared payload has many refs."""
        self.sql("INSERT INTO blob VALUES ('orphan',?)", (b"x" * 10000,))
        with closing(sqlite3.connect(self.database)) as db:
            retained = sum(prune.session_logical_sizes(db).values()) + prune.blob_inventory(db).state().remaining_bytes
        reviewed = prune.plan_prune(prune.PruneRequest(str(self.database), target_size=f"{retained}B"))
        self.assertEqual(reviewed.preview.sessions_to_prune, 0)
        self.assertIn(("blob", "orphan"), reviewed.evidence.selected_blobs)
        self.assertTrue(reviewed.preview.target_size_reached)
        self.assertEqual(prune.apply_prune_plan(reviewed).deleted_sessions, 0)

    def test_scoped_prune_keeps_other_projects_references(self):
        """Project scope does not scope global deletion authority or cross-project refs."""
        self.sql("UPDATE instruction_state SET initial_values='{}',current_values='{}' WHERE session_id IN ('old','keep')")
        result = prune.prune_sessions(self.database, project_id="a", target_size="1B")
        self.assertEqual(result.deleted_sessions, 2)
        self.assertIn("shared", self.hashes("instruction_blob"))
        self.assertIn("attachment", self.hashes("blob"))

    def test_blob_only_prune_still_requires_cli_authorization(self):
        """Zero selected sessions must not silently authorize orphan blob deletion."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()), patch.object(cli.sys, "stdin", io.StringIO()):
            code = cli.main(["prune", "--db", str(self.database), "--keep-newest", "99"])
        self.assertEqual(code, 4)
        self.assertIn("blob_hashes_to_delete: 1", output.getvalue())
        self.assertIn("orphan", self.hashes("blob"))

    def test_vacuum_only_never_collects_orphans(self):
        """Physical compaction retry must not make a new logical deletion decision."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        outcome = prune.prune_sessions(self.database, vacuum_only=True)
        self.assertEqual(outcome.blobs, ())
        self.assertIn("orphan", self.hashes("blob"))

    def test_malformed_metadata_and_bounded_graph_refuse_before_mutation(self):
        """Fail closed on unreadable references or a graph beyond supported bounds."""
        self.sql("UPDATE session_inbox SET payload='invalid json' WHERE session_id='keep'")
        with self.assertRaisesRegex(prune.PruneError, "malformed JSON"):
            prune.prune_sessions(self.database, oldest="1")
        self.sql("UPDATE session_inbox SET payload='{}'")
        with patch.object(blob_gc, "_MAX_REFERENCES", 1), self.assertRaisesRegex(prune.PruneError, "bounds"):
            prune.prune_sessions(self.database, oldest="1")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM session_v2"), [(3,)])

    def job(self, **policy):
        """Create a new native staged job using only this fixture and its work root."""
        return stage.create_job(prune.PruneRequest(str(self.database), staged=True, work_dir=str(self.work), **policy))

    def test_staged_blob_only_completion_is_recognized_after_interruption(self):
        """Frozen hash selection disambiguates a committed prune with no session IDs."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        job = self.job(keep_newest="99")
        real = stage.apply_prune_plan
        def interrupt_after_commit(reviewed):
            real(reviewed)
            raise KeyboardInterrupt()
        with stage.job_lock(job), patch.object(stage, "apply_prune_plan", side_effect=interrupt_after_commit):
            with self.assertRaises(KeyboardInterrupt):
                stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        with stage.job_lock(job), patch.object(stage, "apply_prune_plan", side_effect=AssertionError("prune repeated")):
            result = stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        self.assertEqual(result["phase"], "ready")
        self.assertEqual(result["result"]["database_blobs_deleted"], 1)
        self.assertIn("orphan", self.hashes("blob"))

    def test_staged_pending_selection_does_not_claim_blob_deletion_before_commit(self):
        """Saved selection is authority for future work, not an already-committed count."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        job = self.job(keep_newest="99")
        with stage.job_lock(job), patch.object(stage, "apply_prune_plan", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        self.assertNotIn("database_blobs_deleted", stage.read_meta(job)["result"])
        with stage.job_lock(job):
            result = stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        self.assertEqual(result["result"]["database_blobs_deleted"], 1)

    def test_staged_update_only_copies_reachable_blobs_and_collects_released_values(self):
        """Catch-up resolves roots in the candidate, not in sessions still pruned there."""
        job = self.job(oldest="1")
        with stage.job_lock(job):
            stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        self.sql("INSERT INTO blob VALUES ('new-used',X'01')")
        self.sql("INSERT INTO blob VALUES ('new-orphan',X'01')")
        self.sql("UPDATE session_message SET data=? WHERE id='msg-old'", ('{"uri":"media:new-used"}',))
        self.sql("UPDATE session_v2 SET time_updated=10 WHERE id='old'")
        with stage.job_lock(job):
            stage.update_job(job, 30, progress=lambda _: None)
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM blob WHERE hash='new-used'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM blob WHERE hash='new-orphan'").fetchone())
        self.sql("UPDATE session_message SET data='{}' WHERE id='msg-old'")
        self.sql("UPDATE session_v2 SET time_updated=11 WHERE id='old'")
        with stage.job_lock(job):
            result = stage.update_job(job, 30, progress=lambda _: None)
        self.assertEqual(result["result"]["database_blobs_deleted"], 1)

    def test_older_v1_staged_job_preserves_original_no_gc_policy(self):
        """An upgrade must not expand deletion authority for an existing staged job."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        job = self.job(oldest="1")
        manifest = json.loads((job.directory / "job.json").read_text())
        manifest["schema_version"] = 1
        del manifest["policy"]["gc_blobs"]
        stage._write_json(job.directory / "job.json", manifest)
        with stage._state_connection(job.state) as state:
            meta = json.loads(state.execute("SELECT value FROM meta").fetchone()[0])
            state.execute("DROP TABLE selected_blobs")
            meta["job_sha256"] = hashlib.sha256((job.directory / "job.json").read_bytes()).hexdigest()
            stage._write_meta(state, meta)
            state.commit()
        loaded = stage.load_job(str(self.database), str(self.work), job.operation_id)
        self.assertNotIn("gc_blobs", loaded.policy)
        with stage.job_lock(loaded):
            stage.prepare_job(loaded, 30, authorize=lambda _: None, progress=lambda _: None)
        with closing(sqlite3.connect(loaded.candidate)) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM blob WHERE hash='orphan'").fetchone())

    def test_global_schedule_and_retained_legacy_json_are_reference_roots(self):
        """Nullable schedules and same-ID legacy storage retain their media edges."""
        self.sql("CREATE TABLE schedule(session_id TEXT,payload TEXT)")
        self.sql("INSERT INTO schedule VALUES (NULL,?)", ('{"uri":"media:global-media"}',))
        self.sql("INSERT INTO blob VALUES ('global-media',X'01')")
        self.sql("INSERT INTO blob VALUES ('legacy-media',X'02')")
        self.sql("INSERT INTO session SELECT id,project_id,directory,title,time_created,time_updated,parent_id FROM session_v2 WHERE id='keep'")
        self.sql("INSERT INTO message VALUES ('legacy-keep','keep',0,?)", ('{"uri":"media:legacy-media"}',))
        prune.prune_sessions(self.database, oldest="1")
        self.assertTrue({"global-media", "legacy-media"} <= self.hashes("blob"))

    def test_staged_gc_rolls_back_with_candidate_rows_and_cursor(self):
        """A released payload cannot disappear while the failed update keeps an old cursor."""
        self.sql("INSERT INTO blob VALUES ('released',X'01')")
        self.sql("UPDATE session_message SET data=? WHERE id='msg-keep'", ('{"uri":"media:released"}',))
        job = self.job(oldest="1")
        with stage.job_lock(job):
            stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        before = job.candidate.read_bytes()
        before_meta = stage.read_meta(job)
        self.sql("UPDATE session_message SET data='{}' WHERE id='msg-keep'")
        self.sql("UPDATE session_v2 SET time_updated=12 WHERE id='keep'")
        with stage.job_lock(job), patch.object(stage, "_validate_image", side_effect=RuntimeError("synthetic validation failure")):
            with self.assertRaises(RuntimeError):
                stage.update_job(job, 30, progress=lambda _: None)
        self.assertEqual(before, job.candidate.read_bytes())
        self.assertEqual(before_meta, stage.read_meta(job))
        with stage.job_lock(job):
            result = stage.update_job(job, 30, progress=lambda _: None)
        self.assertEqual(result["result"]["database_blobs_deleted"], 1)

    def test_staged_vacuum_only_preserves_orphans_during_prepare_and_update(self):
        """Neither version-2 preparation nor catch-up turns compaction into logical GC."""
        self.sql("INSERT INTO blob VALUES ('orphan',X'01')")
        job = self.job(vacuum_only=True)
        with stage.job_lock(job):
            stage.prepare_job(job, 30, authorize=lambda _: None, progress=lambda _: None)
        self.sql("INSERT INTO blob VALUES ('new-orphan',X'01')")
        self.sql("UPDATE session_v2 SET time_updated=13 WHERE id='keep'")
        with stage.job_lock(job):
            stage.update_job(job, 30, progress=lambda _: None)
        with closing(sqlite3.connect(job.candidate)) as db:
            self.assertTrue({"orphan", "new-orphan"} <= {row[0] for row in db.execute("SELECT hash FROM blob")})

    def test_unknown_shared_foreign_keys_on_known_tables_refuse_before_cascading(self):
        """A new direct hash column must not make GC cascade into retained messages."""
        self.sql("INSERT INTO blob VALUES ('extra-link',X'01')")
        self.sql("ALTER TABLE session_message ADD COLUMN blob_key TEXT REFERENCES blob(hash) ON DELETE CASCADE")
        self.sql("UPDATE session_message SET blob_key='extra-link' WHERE session_id='keep'")
        with self.assertRaisesRegex(prune.PruneError, "unsupported shared-blob foreign key"):
            prune.prune_sessions(self.database, oldest="1")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM session_v2"), [(3,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM session_message WHERE session_id='keep'"), [(2,)])
        self.assertIn("extra-link", self.hashes("blob"))


if __name__ == "__main__":
    unittest.main()
