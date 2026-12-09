"""Offline, explicitly scoped external blob sweeps on generated files and databases."""

from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
import hashlib
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from opencode_db import cli, disk_blobs as disk, prune
from schema_fixtures import create_native_database, insert_native_session


class DiskBlobTests(unittest.TestCase):
    """Never inspect operator databases or blob directories; all fixtures are synthetic."""

    def setUp(self):
        root = Path("/tmp/opencode-db-v1")
        root.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "fixture.db"
        self.directory = self.root / "blobs"
        self.directory.mkdir()
        create_native_database(self.database, parts=True)
        insert_native_session(self.database, "old", "a", 1)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DELETE FROM blob_v2")
            db.commit()
        self.kept = self.file(b"accounted-for content")
        self.orphan = self.file(b"orphan content")
        self.catalog("retained", self.kept.name, "nonexistent-session-label")

    def file(self, data):
        """Write one content-addressed test payload under this fixture's blob root."""
        path = self.directory / hashlib.sha256(data).hexdigest()
        path.write_bytes(data)
        return path

    def catalog(self, identifier, key, session=None):
        """Add a synthetic independent catalog reference, including alias hashes."""
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("INSERT INTO blob_v2 VALUES (?,?,?)", (identifier, session, key))
            db.commit()

    def request(self, **options):
        """Build an explicit scoped request, preview-only unless overridden."""
        return disk.DiskBlobRequest(str(self.database), str(self.directory), **options)

    def command(self, *extra):
        """Run the human CLI against synthetic state, capturing both output streams."""
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = cli.main(["prune", "disk-blobs", "--db", str(self.database), "--blob-dir", str(self.directory), *extra])
        return code, out.getvalue(), err.getvalue()

    def test_default_lists_orphans_without_deleting_or_changing_database(self):
        """A referenced-path listing is opt-in; preview always names the orphan set."""
        before = self.database.read_bytes()
        code, output, error = self.command("--list-references")
        self.assertEqual((code, error), (0, ""))
        self.assertIn(f'referenced_blob: "{self.kept}"', output)
        self.assertIn(f'unreferenced_blob: "{self.orphan}"', output)
        self.assertIn("preview_only: yes", output)
        self.assertTrue(self.orphan.is_file())
        self.assertEqual(before, self.database.read_bytes())

    def test_delete_only_orphans_and_keep_every_catalog_alias(self):
        """References survive regardless of session labels, NULL owners or alias count."""
        self.catalog("alias", self.kept.name)
        before = self.database.read_bytes()
        code, output, error = self.command("--delete", "--yes")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("external_catalog_rows: 2", output)
        self.assertIn("deleted_blob_files: 1", output)
        self.assertFalse(self.orphan.exists())
        self.assertTrue(self.kept.exists())
        self.assertEqual(before, self.database.read_bytes())

    def test_regular_prune_does_not_keep_sessions_for_external_catalog_references(self):
        """Stage one removes session rows, never catalog rows or any on-disk file."""
        self.catalog("creator", self.kept.name, "old")
        result = prune.prune_sessions(self.database, oldest="1")
        self.assertEqual(result.deleted_sessions, 1)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM blob_v2").fetchone(), (2,))
        self.assertTrue(self.orphan.exists())
        self.assertTrue(self.kept.exists())
        self.assertEqual(self.command("--delete", "--yes")[0], 0)
        self.assertTrue(self.kept.exists())

    def test_missing_or_malformed_catalog_never_means_empty_references(self):
        """Unsupported/missing storage metadata must not authorize a broad sweep."""
        self.catalog("bad", "../not-a-hash")
        code, _, error = self.command("--delete", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("malformed", error)
        self.assertTrue(self.orphan.exists())
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP TABLE blob_v2")
        code, _, error = self.command("--delete", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("missing", error)
        self.assertTrue(self.orphan.exists())

    def test_empty_supported_catalog_can_sweep_all_recognized_files(self):
        """An explicitly present empty catalog differs from an unknown/missing one."""
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DELETE FROM blob_v2")
            db.commit()
        code, output, _ = self.command("--delete", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("deleted_blob_files: 2", output)
        self.assertFalse(self.kept.exists())

    def test_no_recursive_symlink_unknown_file_or_temporary_file_deletion(self):
        """Only hash-named regular direct children are eligible; no directory traversal."""
        outside = self.root / "outside"
        outside.write_bytes(b"outside payload")
        link = self.directory / ("a" * 64)
        link.symlink_to(outside)
        subdir = self.directory / ("b" * 64)
        subdir.mkdir()
        nested = subdir / hashlib.sha256(b"nested").hexdigest()
        nested.write_bytes(b"nested")
        unknown = self.directory / "notes"
        unknown.write_bytes(b"keep")
        temporary = self.directory / "blb_upload.part"
        temporary.write_bytes(b"partial")
        code, output, _ = self.command("--delete", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("ignored_entries: 4", output)
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())
        self.assertTrue(nested.exists())
        self.assertTrue(unknown.exists())
        self.assertTrue(temporary.exists())

    def test_missing_referenced_files_reported_but_not_synthesized(self):
        """An absent referenced file is diagnostic, not deletion authority or a repair."""
        missing = "f" * 64
        self.catalog("missing", missing)
        code, output, _ = self.command()
        self.assertEqual(code, 0)
        self.assertIn("missing_referenced_files: 1", output)
        self.assertIn(f'missing_referenced_blob: "{self.directory / missing}"', output)
        self.assertFalse((self.directory / missing).exists())

    def test_hash_mismatch_refuses_before_deleting_any_file(self):
        """A hash-shaped filename alone is not proof this is a managed blob payload."""
        (self.directory / ("e" * 64)).write_bytes(b"not this hash")
        code, _, error = self.command("--delete", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("does not match", error)
        self.assertTrue(self.orphan.exists())

    def test_changed_catalog_after_preview_refuses(self):
        """An orphan that becomes accounted for between review and apply is retained."""
        plan = disk.plan_disk_blobs(self.request(delete=True))
        self.catalog("new", self.orphan.name)
        with self.assertRaisesRegex(prune.PruneError, "stale"):
            disk.apply_disk_blob_plan(plan)
        self.assertTrue(self.orphan.exists())

    def test_changed_file_or_database_generation_refuses(self):
        """Both the source file set and candidate bytes bind deletion authority."""
        plan = disk.plan_disk_blobs(self.request(delete=True))
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("UPDATE session_v2 SET time_updated=22")
            db.commit()
        with self.assertRaisesRegex(prune.PruneError, "stale"):
            disk.apply_disk_blob_plan(plan)
        plan = disk.plan_disk_blobs(self.request(delete=True))
        self.orphan.write_bytes(b"modified")
        with self.assertRaises(prune.PruneError):
            disk.apply_disk_blob_plan(plan)
        self.assertTrue(self.orphan.exists())

    def test_failure_after_first_unlink_reports_partial_counts_and_rerun_is_safe(self):
        """No rollback is claimed for filesystem deletion; a fresh sweep resumes safely."""
        self.file(b"second orphan")
        plan = disk.plan_disk_blobs(self.request(delete=True))
        original = Path.unlink
        calls = []
        def fail_second(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("synthetic private failure")
            return original(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail_second):
            with self.assertRaises(disk.DiskBlobPartialError) as raised:
                disk.apply_disk_blob_plan(plan)
        self.assertEqual(raised.exception.deleted_files, 1)
        self.assertTrue(self.kept.exists())
        code, output, _ = self.command("--delete", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("deleted_blob_files: 1", output)

    def test_nonterminal_delete_requires_yes_and_preview_output_failure_prevents_unlink(self):
        """Neither zero sessions nor failed preview delivery grants deletion permission."""
        with patch.object(cli.sys, "stdin", io.StringIO()):
            code, _, error = self.command("--delete")
        self.assertEqual(code, 4)
        self.assertIn("authorization", error)
        self.assertTrue(self.orphan.exists())
        class ShortWriter(io.StringIO):
            def write(self, value):
                return 1
        with patch.object(cli.sys, "stdout", ShortWriter()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["prune", "disk-blobs", "--db", str(self.database), "--blob-dir", str(self.directory), "--delete", "--yes"]), 5)
        self.assertTrue(self.orphan.exists())

    def test_parser_requires_explicit_absolute_scope_and_help_describes_offline_contract(self):
        """Do not infer a blob root from HOME, a copied database, or the OpenCode service."""
        for arguments in (
            [], ["--db", str(self.database)], ["--db", str(self.database), "--blob-dir", "relative"],
            ["--db", str(self.database), "--blob-dir", str(self.directory), "--yes"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(cli.CliUsageError):
                cli.parse_command(["prune", "disk-blobs", *arguments])
        self.assertIn("exclusively", cli._help_text(["prune", "disk-blobs", "--help"]))
        with self.assertRaises(prune.PruneError):
            disk.plan_disk_blobs(replace(self.request(), blob_dir=str(self.root)))

    def test_catalog_and_directory_bounds_and_timeout_do_not_delete(self):
        """Bounded evidence or an expired phase is a refusal/failure, not an empty plan."""
        for name in ("_MAX_ENTRIES", "_MAX_METADATA"):
            with self.subTest(name=name), patch.object(disk, name, 0):
                with self.assertRaisesRegex(prune.PruneError, "bounds"):
                    disk.plan_disk_blobs(self.request(delete=True))
        with patch.object(disk, "_check_prune_deadline", side_effect=prune.PruneOperationalError("synthetic timeout")):
            with self.assertRaisesRegex(prune.PruneOperationalError, "timeout"):
                disk.plan_disk_blobs(self.request(delete=True))
        self.assertTrue(self.orphan.exists())

    def test_new_wal_commit_invalidates_review(self):
        """Committed WAL changes count even when main database bytes stay unchanged."""
        plan = disk.plan_disk_blobs(self.request(delete=True))
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("UPDATE session_v2 SET time_updated=17")
            writer.commit()
            self.assertGreater(Path(str(self.database) + "-wal").stat().st_size, 0)
            with self.assertRaisesRegex(prune.PruneError, "stale"):
                disk.apply_disk_blob_plan(plan)
        self.assertTrue(self.orphan.exists())

    def test_source_change_between_unlinks_stops_with_confirmed_partial_result(self):
        """An accidental writer causes a stop at the next mutation boundary."""
        self.file(b"second orphan")
        plan = disk.plan_disk_blobs(self.request(delete=True))
        original = Path.unlink
        def change_source(path, *args, **kwargs):
            original(path, *args, **kwargs)
            self.catalog("new-reference", plan.selected[1].name)
        with patch.object(Path, "unlink", change_source):
            with self.assertRaises(disk.DiskBlobPartialError) as raised:
                disk.apply_disk_blob_plan(plan)
        self.assertEqual(raised.exception.deleted_files, 1)
        self.assertTrue((self.directory / plan.selected[1].name).exists())

    def test_terminal_confirmation_and_interruption(self):
        """Explicit interactive acceptance is required and interruption reports progress."""
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        arguments = ["prune", "disk-blobs", "--db", str(self.database), "--blob-dir", str(self.directory), "--delete"]
        with patch.object(cli.sys, "stdin", Terminal("n\n")), patch.object(cli.sys, "stdout", Terminal()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(arguments), 4)
        self.assertTrue(self.orphan.exists())
        with patch.object(cli.sys, "stdin", Terminal("y\n")), patch.object(cli.sys, "stdout", Terminal()), redirect_stderr(io.StringIO()), patch.object(Path, "unlink", side_effect=KeyboardInterrupt()):
            self.assertEqual(cli.main(arguments), 5)
        self.assertTrue(self.orphan.exists())
        with patch.object(cli.sys, "stdin", Terminal("y\n")), patch.object(cli.sys, "stdout", Terminal()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(arguments), 0)
        self.assertFalse(self.orphan.exists())

    def test_read_only_wal_inventory_does_not_change_main_or_committed_wal_bytes(self):
        """The sweep reads the committed WAL snapshot without checkpointing or journal changes."""
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("UPDATE session_v2 SET time_updated=15")
            writer.commit()
            wal = Path(str(self.database) + "-wal")
            before = (self.database.read_bytes(), wal.read_bytes())
            disk.plan_disk_blobs(self.request())
            self.assertEqual(before, (self.database.read_bytes(), wal.read_bytes()))
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(), ("wal",))


if __name__ == "__main__":
    unittest.main()
