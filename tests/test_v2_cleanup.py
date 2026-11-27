"""U27 copy-first cleanup/recovery proofs on synthetic source-backed SQLite."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from opencode_db import cleanup, install
from opencode_db.artifacts import (
    CaptureError, capture_source_set, load_accepted_snapshot, prune_backup, select_candidate,
)
from sqlite_fixtures import create_legacy_database, create_v2_database


def rows(path):
    """Read all synthetic rows from a closed standalone fixture, never a WAL source."""
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        return {name: sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
                for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def wal_fixture(path, family="v2"):
    """Return expected complete rows after a real WAL-only commit and abrupt exit.

    Writes only caller-owned synthetic files, using the existing source-backed
    schema fixture. The subprocess exits without SQLite close/checkpoint; its
    bounded stdout is an oracle for all rows, not a production recovery receipt.
    """
    (create_v2_database if family == "v2" else create_legacy_database)(path)
    script = r"""
import json, os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
table = 'session_v2' if sys.argv[2] == 'v2' else 'session'
db.execute('CREATE TABLE unrelated(value BLOB)')
db.execute("INSERT INTO unrelated VALUES (X'00FF01')")
db.commit()
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("UPDATE " + table + " SET title='WAL Current' WHERE id='s'")
if sys.argv[2] == 'v2':
    db.execute("INSERT INTO session_message VALUES('wal-message','s','user',12,12,12,'{\"text\":\"private WAL prompt\"}')")
    db.execute("INSERT INTO instruction_entry VALUES('s','inline','private inline instruction',0,1,1)")
    db.execute("INSERT INTO worktree VALUES('new','/new','worktree',1)")
    db.execute("INSERT INTO kv VALUES('mkchad.directory:[\"/new\",null]','{\"projectID\":\"new\",\"root\":\"/new\"}',1,1)")
    db.execute("INSERT INTO kv VALUES('mkchad.instructions-reset:s','10',1,1)")
    db.execute("INSERT INTO kv VALUES('global-config','private global configuration',1,1)")
db.commit()
result = {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
          for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
# Encode the synthetic binary cell without losing the oracle's SQLite type.
result['unrelated'] = []
print(json.dumps(result), flush=True)
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-B", "-c", script, str(path), family],
                            check=True, capture_output=True, text=True, timeout=15)
    expected = {name: [tuple(row) for row in data] for name, data in json.loads(result.stdout).items()}
    expected["unrelated"] = [(b"\x00\xff\x01",)]
    return expected


def source_bytes(path):
    """Read every standard source name, recording absence as well as exact bytes."""
    return {suffix: Path(f"{path}{suffix}").read_bytes() if Path(f"{path}{suffix}").exists() else None
            for suffix in ("", "-wal", "-shm", "-journal")}


class V2CleanupTests(unittest.TestCase):
    """Protect R18/R19 cleanup admission, full-set preservation and exact recovery."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "opencode.db"
        self.scratch = str(self.root / "scratch")

    def capture(self):
        captured = capture_source_set(str(self.path), scratch_dir=self.scratch)
        self.assertTrue(captured.accepted, captured)
        return captured

    def clean(self, captured, **kwargs):
        return cleanup.clean_snapshot(captured.snapshot_dir, scratch_dir=self.scratch, **kwargs)

    def test_published_legacy_summary_refuses_without_changing_receipt_or_approval(self):
        """Pre-U25 generic receipts cannot return stale v1 identities as current v2."""
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                self.path = self.root / f"old-receipt-{uncertain}.db"
                wal_fixture(self.path)
                if uncertain:
                    wal = Path(f"{self.path}-wal")
                    wal.write_bytes(wal.read_bytes() + b"tail")
                captured = self.capture()
                # Before U25, generic cleanup admitted these exact SQLite bytes
                # and read session rather than session_v2; retain real receipts.
                with patch.object(cleanup, "_require_cleanup_schema", return_value="session"):
                    previous = self.clean(captured)
                self.assertTrue(previous.installable, previous)
                self.assertEqual(previous.preview["recent_sessions"], [
                    {"id": "s", "title": "Legacy", "project_id": "old", "time_updated": 1},
                ])
                original = source_bytes(self.path)
                retained = {p.name: p.read_bytes() for p in captured.snapshot_dir.iterdir()}
                catalog = captured.snapshot_dir.parent.parent / "catalog.json"
                catalog_before = catalog.read_bytes()
                refused = self.clean(captured)
                with self.subTest(check="stale-summary-refusal"):
                    self.assertEqual(refused.diagnostic_code, "preview_checkpoint_invalid", refused)
                    self.assertFalse(refused.installable)
                    self.assertIsNone(refused.preview)
                self.assertEqual(source_bytes(self.path), original)
                self.assertEqual({p.name: p.read_bytes() for p in captured.snapshot_dir.iterdir()}, retained)
                self.assertEqual(catalog.read_bytes(), catalog_before)
                self.assertEqual(hashlib.sha256(previous.report_path.read_bytes()).hexdigest(), previous.report_sha256)
                command = subprocess.run(
                    [sys.executable, "-B", "-m", "opencode_db", "cleanup", "resume",
                     "--operation", captured.operation_id, "--database", str(self.path), "--json"],
                    env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(command.returncode, 4, command.stdout + command.stderr)
                result = json.loads(command.stdout)
                self.assertEqual(result["status"], "precondition_refused")
                self.assertEqual(result["diagnostics"][0]["code"], "preview_checkpoint_invalid")
                self.assertIsNone(result["preview"])
                self.assertEqual(result["next_actions"], [])
                self.assertEqual({p.name: p.read_bytes() for p in captured.snapshot_dir.iterdir()}, retained)
                self.assertEqual(catalog.read_bytes(), catalog_before)
                if uncertain:
                    with self.assertRaisesRegex(CaptureError, "approval_required"):
                        select_candidate(str(self.path), previous.candidate_id)
                    with self.assertRaisesRegex(CaptureError, "approval_required"):
                        select_candidate(str(self.path), previous.candidate_id, "0" * 64)
                selected = select_candidate(str(self.path), previous.candidate_id,
                                            previous.report_sha256 if uncertain else None)
                self.assertEqual(selected.report_sha256, previous.report_sha256)

    def test_validated_legacy_summary_refuses_and_preserves_unpublished_work(self):
        """Stale validated checkpoints, including partial reports, stay exact evidence."""
        for boundary in ("saved validated", "before registration"):
            with self.subTest(boundary=boundary):
                self.path = self.root / f"old-checkpoint-{boundary.replace(' ', '-')}.db"
                create_v2_database(self.path)
                captured = self.capture()
                def stop(stage):
                    if stage == boundary:
                        raise KeyboardInterrupt()
                with patch.object(cleanup, "_require_cleanup_schema", return_value="session"), patch(
                    "opencode_db.artifacts._register_candidate",
                    side_effect=KeyboardInterrupt() if boundary == "before registration" else None,
                ):
                    paused = self.clean(captured, progress=stop)
                self.assertTrue(paused.resumable, paused)
                work = Path(self.scratch) / captured.operation_id
                state = json.loads((work / ".opencode-db-preview.json").read_text())
                self.assertEqual(state["stage"], "validated")
                self.assertEqual(state["preview"]["recent_sessions"][0]["title"], "Legacy")
                self.assertEqual(bool(list(captured.snapshot_dir.glob("*.report.json"))),
                                 boundary == "before registration")
                original = source_bytes(self.path)
                saved = {p.name: p.read_bytes() for p in work.iterdir()}
                retained = {p.name: p.read_bytes() for p in captured.snapshot_dir.iterdir()}
                refused = self.clean(captured)
                with self.subTest(check="stale-summary-refusal"):
                    self.assertEqual(refused.diagnostic_code, "preview_checkpoint_invalid", refused)
                    self.assertFalse(refused.installable)
                    self.assertFalse(refused.resumable)
                    self.assertIsNone(refused.preview)
                self.assertEqual(source_bytes(self.path), original)
                self.assertEqual({p.name: p.read_bytes() for p in work.iterdir()}, saved)
                self.assertEqual({p.name: p.read_bytes() for p in captured.snapshot_dir.iterdir()}, retained)

    def test_nullable_v2_titles_keep_the_newest_four_identities(self):
        """Absent native titles remain string-only previews without losing LIMIT rows."""
        create_v2_database(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany(
                "INSERT INTO session_v2(id,project_id,slug,directory,title,version,time_created,time_updated) "
                "VALUES(?,'new',?,'/new',NULL,'2',1,?)",
                [(name, name, updated) for name, updated in (("u-z", 40), ("u-a", 40), ("u-b", 30), ("u-c", 20))],
            )
        expected_rows = rows(self.path)
        original = source_bytes(self.path)
        captured = self.capture()
        outcome = self.clean(captured)
        self.assertTrue(outcome.installable, outcome)
        expected = [{"id": name, "title": "", "project_id": "new", "time_updated": updated}
                    for name, updated in (("u-a", 40), ("u-z", 40), ("u-b", 30), ("u-c", 20))]
        self.assertEqual(outcome.preview["recent_sessions"], expected)
        self.assertEqual(json.loads(outcome.report_path.read_text())["preview"]["recent_sessions"], expected)
        self.assertEqual(rows(outcome.candidate_path), expected_rows)
        self.assertEqual(source_bytes(self.path), original)
        resumed = self.clean(captured)
        self.assertTrue(resumed.installable, resumed)
        self.assertEqual(resumed.preview, outcome.preview)
        self.assertEqual(resumed.report_sha256, outcome.report_sha256)

    def test_matching_validated_v2_summary_still_resumes_without_revalidation(self):
        """Current summaries reuse hash-bound gates and publish the same candidate ID."""
        create_v2_database(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE session_v2 SET title=NULL")
        captured = self.capture()
        def stop(stage):
            if stage == "saved validated":
                raise KeyboardInterrupt()
        paused = self.clean(captured, progress=stop)
        self.assertTrue(paused.resumable, paused)
        work = Path(self.scratch) / captured.operation_id
        state = json.loads((work / ".opencode-db-preview.json").read_text())
        with patch.object(cleanup, "_validate_candidate", side_effect=AssertionError("revalidated")):
            resumed = self.clean(captured)
        self.assertTrue(resumed.installable, resumed)
        self.assertEqual(resumed.candidate_id, state["candidate_id"])
        self.assertEqual(resumed.preview["recent_sessions"], [
            {"id": "s", "title": "", "project_id": "new", "time_updated": 10},
        ])
        self.assertFalse(work.exists())

    def test_legacy_nullable_and_malformed_titles_keep_existing_omission(self):
        """V2 absent-title normalization does not change generic legacy summaries."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE session(id TEXT, title TEXT, project_id TEXT, time_updated INTEGER);
                INSERT INTO session VALUES('untitled',NULL,'p',30);
                INSERT INTO session VALUES('malformed',X'FF','p',20);
                INSERT INTO session VALUES('titled','Legacy','p',10);
            """)
        outcome = self.clean(self.capture())
        self.assertTrue(outcome.installable, outcome)
        self.assertEqual(outcome.preview["recent_sessions"], [
            {"id": "titled", "title": "Legacy", "project_id": "p", "time_updated": 10},
        ])

    def test_real_wal_preserves_all_tables_and_captured_files(self):
        """WAL-only state, baseline/tail/instructions/globals survive copy/install."""
        expected = wal_fixture(self.path)
        self.assertNotEqual(rows(self.path)["session_v2"], expected["session_v2"])
        original = source_bytes(self.path)
        captured = self.capture()
        snapshot = load_accepted_snapshot(captured.snapshot_dir)
        self.assertEqual([item.name for item in snapshot.manifest.files], ["main", "wal", "shm", "journal"])
        self.assertEqual([item.present for item in snapshot.manifest.files], [True, True, True, False])
        connect = sqlite3.connect
        forbidden = {str(self.path), self.path.as_uri(),
                     str(captured.snapshot_dir / self.path.name), (captured.snapshot_dir / self.path.name).as_uri()}
        def scratch_only(database, *args, **kwargs):
            self.assertNotIn(str(database).split("?", 1)[0], forbidden)
            return connect(database, *args, **kwargs)
        with patch("sqlite3.connect", side_effect=scratch_only):
            outcome = self.clean(captured)
        self.assertTrue(outcome.installable, outcome)
        self.assertEqual(outcome.completeness, "complete")
        self.assertEqual(rows(outcome.candidate_path), expected)
        self.assertEqual(outcome.preview["recent_sessions"], [
            {"id": "s", "title": "WAL Current", "project_id": "new", "time_updated": 10},
        ])
        self.assertEqual(source_bytes(self.path), original)
        self.assertEqual(source_bytes(captured.snapshot_dir / self.path.name), original)
        for name in ("manifest.json", outcome.candidate_path.name, outcome.report_path.name):
            self.assertEqual((captured.snapshot_dir / name).stat().st_mode & 0o777, 0o600)
        report = outcome.report_path.read_text()
        for private in ("private-session", "private-credential", "private WAL prompt", "history-only blob", "private inline", "private global"):
            self.assertNotIn(private, report)
        selected = select_candidate(str(self.path), outcome.candidate_id)
        installed = install.install_candidate(str(self.path), selected, scratch_dir=self.scratch)
        self.assertEqual(installed.state, "installed", installed)
        self.assertEqual(rows(self.path), expected)
        self.assertEqual([source_bytes(self.path)[s] for s in ("-wal", "-shm", "-journal")], [None] * 3)
        self.assertEqual(source_bytes(captured.snapshot_dir / self.path.name), original)
        prune_backup(str(self.path), captured.snapshot_id)
        self.assertFalse(captured.snapshot_dir.exists())

    def test_unknown_schema_or_reference_never_publishes_a_candidate(self):
        """Unknown/incomplete v2, missing historical blobs and owners fail closed."""
        changes = (
            "ALTER TABLE session_v2 ADD COLUMN future_reference TEXT",
            "CREATE TABLE future(session_id TEXT)",
            "DROP TABLE instruction_state",
            "DELETE FROM instruction_blob WHERE hash='history'",
            "UPDATE event SET type='session.instructions.updated.99'",
            "UPDATE event_sequence SET seq=0",
            "INSERT INTO event_sequence VALUES('unknown-owner',1,NULL)",
            "UPDATE instruction_state SET current_values='{\"a\":\"missing\",\"a\":\"current\"}'",
            "UPDATE kv SET value='{\"phase\":\"running\"}' WHERE key='migration.v1-v2'",
        )
        for index, sql in enumerate(changes):
            with self.subTest(sql=sql):
                self.path = self.root / f"refused-{index}.db"
                create_v2_database(self.path)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(sql)
                original = source_bytes(self.path)
                captured = self.capture()
                outcome = self.clean(captured)
                self.assertFalse(outcome.installable, outcome)
                self.assertIsNone(outcome.candidate_path)
                self.assertEqual(source_bytes(self.path), original)
                self.assertFalse(list(captured.snapshot_dir.glob('candidate-*.sqlite')))

    def test_checkpoint_and_validation_failures_cannot_claim_complete(self):
        """Use existing scratch-only hooks for busy/incomplete/error and bad reopen."""
        def checkpoint_error(*_):
            raise sqlite3.OperationalError("private checkpoint failure")
        cases = [cleanup.CleanupHooks(checkpoint=lambda *_, row=row: row)
                 for row in ((1, 3, 2), (0, 3, 2), (0, 1), (0, -1, 0))]
        cases += [cleanup.CleanupHooks(checkpoint=checkpoint_error),
                  cleanup.CleanupHooks(before_reopen=lambda path: path.write_bytes(b"invalid private candidate"))]
        for index, hooks in enumerate(cases):
            with self.subTest(index=index):
                self.path = self.root / f"failed-{index}.db"
                wal_fixture(self.path)
                original = source_bytes(self.path)
                outcome = self.clean(self.capture(), hooks=hooks)
                self.assertFalse(outcome.installable, outcome)
                self.assertNotEqual(outcome.completeness, "complete")
                self.assertIsNone(outcome.candidate_id)
                self.assertNotIn("private", repr(outcome))
                self.assertEqual(source_bytes(self.path), original)

    def test_optional_tail_absence_and_deleted_history_holders(self):
        """No event prefix is invented; deleted history still requires its blobs."""
        for missing in (False, True):
            with self.subTest(missing=missing):
                self.path = self.root / f"deleted-{missing}.db"
                create_v2_database(self.path)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("DELETE FROM event")
                    db.execute("INSERT INTO event_sequence VALUES('deleted',5,NULL)")
                    db.execute("INSERT INTO event VALUES('deleted-update','deleted',3,3,'session.instructions.updated.2',?)",
                               ('{"sessionID":"deleted","delta":{"old":"history"}}',))
                    db.execute("INSERT INTO event VALUES('deleted-fact','deleted',5,5,'session.deleted.2','{\"sessionID\":\"deleted\"}')")
                    if missing:
                        db.execute("DELETE FROM instruction_blob WHERE hash='history'")
                expected = rows(self.path)
                outcome = self.clean(self.capture())
                self.assertEqual(outcome.installable, not missing, outcome)
                if not missing:
                    self.assertEqual(rows(outcome.candidate_path), expected)
                    self.assertEqual(rows(outcome.candidate_path)["session_message"], expected["session_message"])

    def test_current_v2_without_retained_events_preserves_baseline_and_watermark(self):
        """Archival is optional, not a completeness gate or an invitation to replay."""
        create_v2_database(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM event")
        expected = rows(self.path)
        outcome = self.clean(self.capture())
        self.assertTrue(outcome.installable, outcome)
        self.assertEqual(rows(outcome.candidate_path), expected)

    def test_hard_exit_between_moves_reconciles_exact_before_after_in_new_process(self):
        """Resume/rollback survives a rename completed before its receipt advances."""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        script = """
import os, sys
from opencode_db import install
from opencode_db.artifacts import select_candidate
move = install._move
count = 0
def stopped(source, destination):
    global count
    move(source, destination)
    count += 1
    if count == int(sys.argv[4]): os._exit(75)
install._move = stopped
result = install.install_candidate(sys.argv[1], select_candidate(sys.argv[1], sys.argv[2]), scratch_dir=sys.argv[3])
raise SystemExit(1)
"""
        for recovery in ("resume", "rollback"):
            for boundary in (1, 2, 3, 4):
                with self.subTest(recovery=recovery, boundary=boundary):
                    self.path = self.root / f"hard-{recovery}-{boundary}.db"
                    expected = wal_fixture(self.path)
                    original = source_bytes(self.path)
                    captured = self.capture()
                    outcome = self.clean(captured)
                    self.assertTrue(outcome.installable, outcome)
                    stopped = subprocess.run([sys.executable, "-B", "-c", script, str(self.path), outcome.candidate_id,
                                              self.scratch, str(boundary)], env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(stopped.returncode, 75, stopped.stdout + stopped.stderr)
                    state_path, = captured.snapshot_dir.glob('install-*.install.json')
                    operation = json.loads(state_path.read_text())["operation_id"]
                    done = subprocess.run([sys.executable, "-B", "-m", "opencode_db", "cleanup", recovery,
                                           "--operation", operation, "--database", str(self.path), "--json"],
                                          env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertEqual(json.loads(done.stdout)["status"], "installed" if recovery == "resume" else "rolled_back")
                    if recovery == "resume":
                        self.assertEqual(rows(self.path), expected)
                    else:
                        self.assertEqual(source_bytes(self.path), original)

    def test_v2_sidecar_drift_refuses_capture_and_install(self):
        """Appearance/disappearance/byte changes remain full-set freshness failures."""
        for stage in ("capture", "install"):
            for change in ("appear", "disappear", "change"):
                with self.subTest(stage=stage, change=change):
                    self.path = self.root / f"{stage}-{change}.db"
                    wal_fixture(self.path)
                    sidecar = Path(f"{self.path}-wal")
                    if change == "appear":
                        # Journal appearance is observable without altering the real WAL.
                        sidecar = Path(f"{self.path}-journal")
                    def mutate(_=None):
                        if change == "disappear":
                            sidecar.unlink()
                        else:
                            sidecar.write_bytes(b"changed private bytes")
                    if stage == "capture":
                        captured = capture_source_set(str(self.path), scratch_dir=self.scratch, after_copy=mutate)
                        self.assertFalse(captured.accepted)
                        self.assertEqual(captured.status, "source_changed")
                    else:
                        captured = self.capture()
                        outcome = self.clean(captured)
                        self.assertTrue(outcome.installable, outcome)
                        selected = select_candidate(str(self.path), outcome.candidate_id)
                        mutate()
                        before = source_bytes(self.path)
                        refused = install.install_candidate(str(self.path), selected, scratch_dir=self.scratch)
                        self.assertEqual(refused.code, "source_changed")
                        self.assertEqual(source_bytes(self.path), before)

    def test_uncertain_sidecars_require_exact_report_approval(self):
        """Trailing WAL remains uncertain; approval binds this candidate/report pair."""
        wal_fixture(self.path)
        wal = Path(f"{self.path}-wal")
        wal.write_bytes(wal.read_bytes() + b"tail")
        outcome = self.clean(self.capture())
        self.assertEqual(outcome.completeness, "uncertain", outcome)
        with self.assertRaisesRegex(CaptureError, "approval_required"):
            select_candidate(str(self.path), outcome.candidate_id)
        selected = select_candidate(str(self.path), outcome.candidate_id, outcome.report_sha256)
        refused = install.install_candidate(str(self.path), selected, scratch_dir=self.scratch)
        self.assertEqual(refused.code, "approval_required")
        accepted = install.install_candidate(str(self.path), selected, scratch_dir=self.scratch,
                                             approve_uncertain_report=outcome.report_sha256)
        self.assertEqual(accepted.state, "installed")

    def test_interrupted_restore_is_not_main_only_success_and_changed_bytes_refuse(self):
        """Recorded multi-file rollback resumes exactly; unrelated replacements survive."""
        for recover in ("resume", "rollback", "changed"):
            with self.subTest(recover=recover):
                self.path = self.root / f"recovery-{recover}.db"
                expected = wal_fixture(self.path)
                original = source_bytes(self.path)
                captured = self.capture()
                outcome = self.clean(captured)
                self.assertTrue(outcome.installable, outcome)
                selected = select_candidate(str(self.path), outcome.candidate_id)
                def stop(_):
                    raise InterruptedError()
                interrupted = install.install_candidate(str(self.path), selected, scratch_dir=self.scratch,
                    hooks=install.InstallHooks(after_original_retained=stop))
                self.assertEqual(interrupted.state, "install_incomplete")
                self.assertFalse(self.path.exists())
                with self.assertRaisesRegex(CaptureError, "snapshot_required"):
                    prune_backup(str(self.path), captured.snapshot_id)
                if recover == "resume":
                    result = install.resume_install(str(self.path), interrupted.operation_id)
                    self.assertEqual(result.state, "installed")
                    self.assertEqual(rows(self.path), expected)
                elif recover == "changed":
                    self.path.write_bytes(b"unrelated active replacement")
                    result = install.resume_install(str(self.path), interrupted.operation_id)
                    self.assertEqual(result.state, "manual_recovery_required")
                    self.assertEqual(self.path.read_bytes(), b"unrelated active replacement")
                else:
                    result = install.rollback_install(str(self.path), interrupted.operation_id,
                        hooks=install.InstallHooks(during_rollback=stop))
                    self.assertEqual(result.state, "install_incomplete")
                    # Main is restored, but its sidecars still have pending restore intents.
                    self.assertEqual(self.path.read_bytes(), original[""])
                    result = install.resume_install(str(self.path), result.operation_id)
                    self.assertEqual(result.state, "rolled_back")
                    self.assertEqual(source_bytes(self.path), original)

    def test_fresh_process_preview_resume_and_cli_install_preserve_v1_and_v2(self):
        """Hard exit after candidate save resumes via public CLI and a new process."""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        for family in ("v1", "v2"):
            with self.subTest(family=family):
                self.path = self.root / f"cli-{family}.db"
                expected = wal_fixture(self.path, family)
                captured = self.capture()
                script = """
import os, sys
from pathlib import Path
from opencode_db.cleanup import clean_snapshot
def stop(stage):
    if stage == 'saved candidate': os._exit(71)
result = clean_snapshot(Path(sys.argv[1]), scratch_dir=sys.argv[2], progress=stop)
raise SystemExit(1)
"""
                stopped = subprocess.run([sys.executable, "-B", "-c", script, str(captured.snapshot_dir), self.scratch],
                                         env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(stopped.returncode, 71, stopped.stderr)
                def command(*args):
                    done = subprocess.run([sys.executable, "-B", "-m", "opencode_db", "cleanup", *args,
                                           "--database", str(self.path), "--json"],
                                          env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertNotIn("private-credential", done.stdout + done.stderr)
                    return json.loads(done.stdout)
                preview = command("resume", "--operation", captured.operation_id)
                self.assertEqual(preview["status"], "complete")
                installed = command("install", "--candidate", preview["candidate_id"], "--scratch-dir", self.scratch)
                self.assertEqual(installed["status"], "installed")
                self.assertEqual(rows(self.path), expected)
