"""Focused active-database session pruning and logical-size contracts."""

from __future__ import annotations

import io
import os
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from opencode_db import cli
import opencode_db.prune as prune_module
from opencode_db.model import EXIT_OPERATIONAL_FAILURE, EXIT_PRECONDITION_REFUSED
from opencode_db.prune import (
    PruneRequest,
    PruneError,
    PruneOperationalError,
    apply_prune_plan,
    plan_prune,
    prune_sessions,
    session_logical_sizes,
)


_TEST_ROOT = Path("/tmp/opencode-db-v1")
_CHILD_TABLES = (
    "message",
    "part",
    "todo",
    "session_message",
    "session_input",
    "session_context_epoch",
    "session_share",
    "event_sequence",
    "event",
)


@contextmanager
def _connection(database: Path):
    """Yield one disposable SQLite connection and always close it."""
    connection = sqlite3.connect(database)
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


class SessionPruneTests(unittest.TestCase):
    """Prove parse boundaries, selection policies, estimates, and atomic mutation."""

    def test_parse_requires_one_positive_selector_and_bounded_target_size(self) -> None:
        """Reject absent, conflicting, malformed, zero, and negative prune selectors."""
        valid = cli.parse_command(
            [
                "prune",
                "--db",
                "/tmp/opencode.db",
                "--oldest",
                "2",
                "--estimate-size",
                "--yes",
            ]
        )
        self.assertEqual(valid.command, "prune")
        self.assertEqual(valid.oldest, "2")
        self.assertTrue(valid.estimate_size)
        self.assertTrue(valid.yes)
        self.assertEqual(valid.timeout_seconds, 300.0)
        overridden = cli.parse_command(
            [
                "prune",
                "--db",
                "/tmp/opencode.db",
                "--oldest",
                "1",
                "--timeout-seconds",
                "200",
            ]
        )
        self.assertEqual(overridden.timeout_seconds, 200.0)
        vacuum_only = cli.parse_command(
            [
                "prune",
                "--db",
                "/tmp/opencode.db",
                "--vacuum-only",
                "--timeout-seconds",
                "600",
            ]
        )
        self.assertTrue(vacuum_only.vacuum_only)
        self.assertFalse(vacuum_only.vacuum)
        self.assertEqual(vacuum_only.timeout_seconds, 600.0)
        for invalid_timeout in (True, 0, -1, float("inf"), float("nan"), 86_401, "bad"):
            with self.subTest(invalid_timeout=invalid_timeout), self.assertRaisesRegex(
                PruneError, "timeout seconds"
            ):
                plan_prune(
                    PruneRequest(
                        "/tmp/opencode.db",
                        oldest="1",
                        timeout_seconds=invalid_timeout,  # type: ignore[arg-type]
                    )
                )
        for arguments in (
            ["prune", "--db", "/tmp/opencode.db"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--keep-newest", "1"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "0"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "-1"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1h"],
            ["prune", "--db", "/tmp/opencode.db", "--target-size", "0B"],
            ["prune", "--db", "/tmp/opencode.db", "--target-size", "1KB"],
            ["prune", "--db", "/tmp/opencode.db", "--target-size", "1.5MiB"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--timeout-seconds"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--timeout-seconds", "0"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--timeout-seconds", "nan"],
            ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--timeout-seconds", "86401"],
            ["prune", "--db", "/tmp/opencode.db", "--vacuum-only", "--oldest", "1"],
            ["prune", "--db", "/tmp/opencode.db", "--vacuum-only", "--project-id", "a"],
            ["prune", "--db", "/tmp/opencode.db", "--vacuum-only", "--estimate-size"],
            ["prune", "--db", "/tmp/opencode.db", "--vacuum-only", "--vacuum"],
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(cli.CliUsageError):
                    cli.parse_command(arguments)

    def test_cli_refuses_detached_prune_without_mutating(self) -> None:
        """Render review evidence before detached-stream refusal and avoid application."""
        cases = (
            ("detached stdout", _ReadTrackingTty("y\n"), io.StringIO()),
            ("detached stdin", _DetachedStream("y\n"), _TtyStream()),
            ("stdin isatty error", _OSErrorTty("y\n"), _TtyStream()),
        )
        for name, stdin, stdout in cases:
            with self.subTest(name=name), patch.object(
                cli, "plan_prune", return_value=_reviewed_prune_plan()
            ), patch.object(cli, "apply_prune_plan") as apply:
                stderr = io.StringIO()
                with patch.object(sys, "stdin", stdin), patch.object(
                    sys, "stdout", stdout
                ), patch.object(sys, "stderr", stderr):
                    exit_code = cli.main(
                        ["prune", "--db", "/tmp/opencode.db", "--oldest", "1"]
                    )

                self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
                self.assertEqual(stdin.readline_count, 0)
                self.assertIn("terminal", stderr.getvalue())
                self.assertIn("opencode-db: prune preview\n", stdout.getvalue())
                apply.assert_not_called()

    def test_cli_requires_exact_confirmation_and_yes_bypasses_prompt(self) -> None:
        """Preview before exact authorization and let ``--yes`` bypass only input."""
        outcome = prune_module.PruneOutcome(1, None, None)
        for reply in ("n\n", "Y\n", " y\n", "y \n", "y", "", "\n"):
            with self.subTest(reply=reply), patch.object(
                cli, "plan_prune", return_value=_reviewed_prune_plan()
            ), patch.object(cli, "apply_prune_plan", return_value=outcome) as apply:
                stdin = _TtyStream(reply)
                stdout = _TtyStream()
                stderr = _TtyStream()
                with patch.object(sys, "stdin", stdin), patch.object(
                    sys, "stdout", stdout
                ), patch.object(sys, "stderr", stderr):
                    exit_code = cli.main(
                        ["prune", "--db", "/tmp/opencode.db", "--oldest", "1"]
                    )
                self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
                self.assertIn("cancelled", stderr.getvalue())
                self.assertLess(
                    stdout.getvalue().index("opencode-db: prune preview"),
                    stdout.getvalue().index("Prune matching sessions? [y/N] "),
                )
                apply.assert_not_called()

        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan", return_value=outcome) as apply:
            stdin = _InterruptingTty()
            stdout = _TtyStream()
            stderr = _TtyStream()
            with patch.object(sys, "stdin", stdin), patch.object(
                sys, "stdout", stdout
            ), patch.object(sys, "stderr", stderr):
                exit_code = cli.main(
                    ["prune", "--db", "/tmp/opencode.db", "--oldest", "1"]
                )
            self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
            self.assertIn("cancelled", stderr.getvalue())
            self.assertIn("opencode-db: prune preview", stdout.getvalue())
            apply.assert_not_called()

        for reply in ("y\n", "y\r", "y\r\n"):
            with self.subTest(reply=reply), patch.object(
                cli, "plan_prune", return_value=_reviewed_prune_plan()
            ), patch.object(cli, "apply_prune_plan", return_value=outcome) as apply:
                stdin = _TtyStream(reply)
                stdout = _TtyStream()
                stderr = _TtyStream()
                with patch.object(sys, "stdin", stdin), patch.object(
                    sys, "stdout", stdout
                ), patch.object(sys, "stderr", stderr):
                    exit_code = cli.main(
                        ["prune", "--db", "/tmp/opencode.db", "--oldest", "1"]
                    )
                self.assertEqual(exit_code, 0)
                self.assertIn("Prune matching sessions? [y/N] ", stdout.getvalue())
                self.assertLess(
                    stdout.getvalue().index("opencode-db: prune preview"),
                    stdout.getvalue().index("Prune matching sessions? [y/N] "),
                )
                apply.assert_called_once()

        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan", return_value=outcome) as apply:
            code, stdout, stderr = self._run(
                [
                    "prune",
                    "--db",
                    "/tmp/opencode.db",
                    "--oldest",
                    "1",
                    "--yes",
                ]
            )
            self.assertEqual(code, 0)
            self.assertNotIn("[y/N]", stdout)
            self.assertEqual(stderr, "")
            self.assertIn("opencode-db: prune preview", stdout)
            apply.assert_called_once()

    def test_cli_preview_flush_failure_refuses_before_writable_application(self) -> None:
        """Treat a buffered preview flush failure as an operational no-application failure."""
        stdout = _FlushFailingTty()
        stderr = io.StringIO()
        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan") as apply, patch.object(
            sys, "stdout", stdout
        ), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn("could not write prune preview", stderr.getvalue())
        apply.assert_not_called()

    def test_cli_preview_write_failure_refuses_before_writable_application(self) -> None:
        """Treat a preview write failure as an operational no-application failure."""
        stderr = io.StringIO()
        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan") as apply, patch.object(
            sys, "stdout", _WriteFailingTty()
        ), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn("could not write prune preview", stderr.getvalue())
        apply.assert_not_called()

    def test_cli_preview_short_write_refuses_before_writable_application(self) -> None:
        """Require the complete preview to reach stdout before writable application."""
        stderr = io.StringIO()
        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan") as apply, patch.object(
            sys, "stdout", _ShortWriteTty()
        ), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn("could not write prune preview", stderr.getvalue())
        apply.assert_not_called()

    def test_cli_prompt_flush_failure_refuses_before_writable_application(self) -> None:
        """Bound prompt delivery failure after the preview and before authorization."""
        stdout = _PromptFlushFailingTty()
        stderr = io.StringIO()
        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan") as apply, patch.object(
            sys, "stdin", _TtyStream("y\n")
        ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1"]
            )

        self.assertEqual(exit_code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn("could not write prune confirmation prompt", stderr.getvalue())
        apply.assert_not_called()

    def test_cli_flushes_preview_before_yes_application(self) -> None:
        """Flush the complete buffered preview before the noninteractive writer phase."""
        stdout = _FlushTrackingTty()
        outcome = prune_module.PruneOutcome(1, None, None)

        def apply(reviewed: prune_module.ReviewedPrunePlan) -> prune_module.PruneOutcome:
            self.assertGreater(stdout.flush_count, 0)
            self.assertEqual(reviewed, _reviewed_prune_plan())
            return outcome

        with patch.object(
            cli, "plan_prune", return_value=_reviewed_prune_plan()
        ), patch.object(cli, "apply_prune_plan", side_effect=apply), patch.object(
            sys, "stdin", _ReadTrackingTty()
        ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", io.StringIO()):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout.flush_count, 1)

    def test_cli_zero_preview_skips_terminal_probe_unless_vacuum_remains(self) -> None:
        """Return compatible zero output without a terminal check unless vacuum can mutate."""
        no_op = _reviewed_prune_plan(
            sessions_to_prune=0, sessions_to_keep=2, timestamp=None
        )
        stdout = _OSErrorTty()
        stderr = io.StringIO()
        with patch.object(cli, "plan_prune", return_value=no_op), patch.object(
            cli,
            "apply_prune_plan",
            return_value=prune_module.PruneOutcome(0, None, None),
        ) as apply, patch.object(sys, "stdin", _OSErrorTty()), patch.object(
            sys, "stdout", stdout
        ), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(["prune", "--db", "/tmp/opencode.db", "--oldest", "1"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "opencode-db: prune preview",
                "sessions_to_prune: 0",
                "sessions_to_keep: 2",
                "oldest_surviving_session_updated: none",
                "opencode-db: pruned",
                "pruned_sessions: 0",
            ],
        )
        self.assertEqual(stderr.getvalue(), "")
        apply.assert_called_once_with(no_op)

        combined = _reviewed_prune_plan(vacuum=True)
        stdout = _TtyStream()
        with patch.object(cli, "plan_prune", return_value=combined), patch.object(
            cli, "apply_prune_plan"
        ) as apply, patch.object(sys, "stdin", _TtyStream("n\n")), patch.object(
            sys, "stdout", stdout
        ), patch.object(sys, "stderr", io.StringIO()):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--vacuum"]
            )

        self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
        self.assertIn(
            "Prune matching sessions and vacuum database? [y/N] ", stdout.getvalue()
        )
        apply.assert_not_called()

        vacuum = _reviewed_prune_plan(sessions_to_prune=0, sessions_to_keep=2, vacuum=True)
        stdin = _TtyStream("y\n")
        stdout = _TtyStream()
        with patch.object(cli, "plan_prune", return_value=vacuum), patch.object(
            cli, "apply_prune_plan", return_value=prune_module.PruneOutcome(0, None, None, 1)
        ) as apply, patch.object(sys, "stdin", stdin), patch.object(
            sys, "stdout", stdout
        ), patch.object(sys, "stderr", io.StringIO()):
            exit_code = cli.main(["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--vacuum"])

        self.assertEqual(exit_code, 0)
        self.assertIn("Vacuum database? [y/N] ", stdout.getvalue())
        apply.assert_called_once()

    def test_cli_vacuum_only_preserves_sessions_and_uses_its_own_timeout(self) -> None:
        """Compact without a selector or deletion and start a fresh vacuum deadline."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            before = self._session_ids(database)

            with patch.object(
                prune_module.time, "monotonic", return_value=10.0
            ), patch.object(
                prune_module,
                "_install_prune_deadline",
                wraps=prune_module._install_prune_deadline,
            ) as install_deadline:
                code, stdout, stderr = self._run(
                    [
                        "prune",
                        "--db",
                        str(database),
                        "--vacuum-only",
                        "--timeout-seconds",
                        "200",
                        "--yes",
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            self.assertIn("opencode-db: vacuum preview", stdout)
            self.assertIn("session_rows_changed: 0", stdout)
            self.assertIn("opencode-db: vacuumed", stdout)
            self.assertNotIn("opencode-db: pruned", stdout)
            self.assertEqual(self._session_ids(database), before)
            self.assertEqual(
                [call.args[1] for call in install_deadline.call_args_list],
                [210.0, 210.0, 210.0],
            )

    def test_cli_preview_estimates_local_time_and_no_leaks(self) -> None:
        """Render exact aggregate estimates with a local offset and no private evidence."""
        reviewed = _reviewed_prune_plan(
            sessions_to_prune=1,
            sessions_to_keep=2,
            estimate=True,
            timestamp=0,
        )
        stdin = _ReadTrackingTty()
        stdout = _TtyStream()
        stderr = _TtyStream()
        previous_timezone = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            with patch.object(cli, "plan_prune", return_value=reviewed), patch.object(
                cli, "apply_prune_plan", return_value=prune_module.PruneOutcome(1, 17, 31)
            ) as apply, patch.object(sys, "stdin", stdin), patch.object(
                sys, "stdout", stdout
            ), patch.object(sys, "stderr", stderr):
                exit_code = cli.main(
                    [
                        "prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--estimate-size", "--yes",
                    ]
                )
        finally:
            if previous_timezone is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_timezone
            time.tzset()

        self.assertEqual(exit_code, 0)
        self.assertEqual(stdin.readline_count, 0)
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "opencode-db: prune preview",
                "sessions_to_prune: 1",
                "sessions_to_keep: 2",
                "oldest_surviving_session_updated: 1969-12-31T19:00:00-05:00",
                "projected_logical_bytes_deleted: 17",
                "projected_logical_database_bytes_after_prune: 31",
                "opencode-db: pruned",
                "pruned_sessions: 1",
                "estimated_logical_bytes_deleted: 17",
                "estimated_logical_database_bytes_after_prune: 31",
            ],
        )
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn("distinctive-session-id", stdout.getvalue().lower())
        apply.assert_called_once()

    def test_cli_real_nonzero_preview_matches_the_committed_result(self) -> None:
        """Exercise parse, planning, preview, application, and result without mocks."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            previous_timezone = os.environ.get("TZ")
            try:
                os.environ["TZ"] = "UTC"
                time.tzset()
                code, stdout, stderr = self._run(
                    [
                        "prune",
                        "--db",
                        str(database),
                        "--project-id",
                        "a",
                        "--oldest",
                        "1",
                        "--estimate-size",
                        "--yes",
                    ]
                )
            finally:
                if previous_timezone is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = previous_timezone
                time.tzset()

            fields = dict(
                line.split(": ", 1) for line in stdout.splitlines() if ": " in line
            )
            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            self.assertEqual(fields["sessions_to_prune"], "1")
            self.assertEqual(fields["sessions_to_keep"], "2")
            self.assertEqual(
                fields["oldest_surviving_session_updated"],
                "1970-01-03T00:00:00+00:00",
            )
            self.assertEqual(
                fields["projected_logical_bytes_deleted"],
                fields["estimated_logical_bytes_deleted"],
            )
            self.assertEqual(
                fields["projected_logical_database_bytes_after_prune"],
                fields["estimated_logical_database_bytes_after_prune"],
            )
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])
            for private_value in ("a-1", "A", "body"):
                self.assertNotIn(private_value, stdout)

    def test_cli_refuses_malformed_timestamp_and_stale_review_without_success_output(self) -> None:
        """Fail closed for malformed timestamps and report a rerun-needed stale review."""
        malformed = _reviewed_prune_plan(timestamp="malformed")
        stdout = _TtyStream()
        stderr = _TtyStream()
        with patch.object(cli, "plan_prune", return_value=malformed), patch.object(
            cli, "apply_prune_plan"
        ) as apply, patch.object(sys, "stdout", stdout), patch.object(
            sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("timestamp is invalid", stderr.getvalue())
        self.assertNotIn("malformed", stderr.getvalue())
        apply.assert_not_called()

        with self.assertRaisesRegex(PruneError, "timestamp is invalid"):
            cli._render_prune_preview_timestamp(10**100)

        stdout = _TtyStream()
        stderr = _TtyStream()
        with patch.object(cli, "plan_prune", return_value=_reviewed_prune_plan()), patch.object(
            cli, "apply_prune_plan", side_effect=PruneError("prune preview is stale: rerun the command")
        ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            exit_code = cli.main(
                ["prune", "--db", "/tmp/opencode.db", "--oldest", "1", "--yes"]
            )

        self.assertEqual(exit_code, EXIT_PRECONDITION_REFUSED)
        self.assertIn("opencode-db: prune preview", stdout.getvalue())
        self.assertNotIn("opencode-db: pruned", stdout.getvalue())
        self.assertIn("stale: rerun", stderr.getvalue())
        self.assertNotIn("distinctive-session-id", stderr.getvalue().lower())

    def test_count_time_and_target_policies_preserve_unrelated_projects(self) -> None:
        """Delete only selected project rows using deterministic count, time, and size policies."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)

            outcome = prune_sessions(database, oldest="1", project_id="a")
            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertIsNone(outcome.deleted_logical_bytes)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

            outcome = prune_sessions(database, keep_newest="1d", project_id="a", now_ms=3 * 86_400_000 + 1)
            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a-3", "b-1"])

            self._insert_session(database, "a-4", "a", 4 * 86_400_000, b"x" * 80)
            with _connection(database) as connection:
                newest_size = session_logical_sizes(connection, session_id="a-4")["a-4"]
            outcome = prune_sessions(
                database, target_size=f"{newest_size}B", project_id="a"
            )
            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a-4", "b-1"])

    def test_reviewed_plan_is_read_only_and_applies_the_exact_previewed_selection(self) -> None:
        """Plan from a read snapshot, hide IDs in its repr, and apply that exact evidence."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            before = database.read_bytes()
            with _connection(database) as connection:
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()

            reviewed = plan_prune(
                PruneRequest(str(database), project_id="a", oldest="1"), now_ms=4 * 86_400_000
            )

            self.assertEqual(reviewed.preview.sessions_to_prune, 1)
            self.assertEqual(reviewed.preview.sessions_to_keep, 2)
            self.assertEqual(reviewed.preview.oldest_surviving_session_updated, 2 * 86_400_000)
            self.assertEqual(database.read_bytes(), before)
            with _connection(database) as connection:
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone(), journal_mode)
            self.assertNotIn("a-1", repr(reviewed))

            outcome = apply_prune_plan(reviewed)

            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

    def test_stale_reviewed_plan_refuses_before_any_deletion(self) -> None:
        """Refuse a changed selection under the writer lock and retain all rows."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            reviewed = plan_prune(PruneRequest(str(database), project_id="a", oldest="1"))
            self._insert_session(database, "a-0", "a", 0, b"new-after-preview")

            with self.assertRaisesRegex(PruneError, "preview is stale.*rerun"):
                apply_prune_plan(reviewed)

            self.assertEqual(self._session_ids(database), ["a-0", "a-1", "a-2", "a-3", "b-1"])

    def test_revalidation_refuses_each_relevant_evidence_change(self) -> None:
        """Reject deletion, timestamp, scope, and target-size selection drift."""
        for drift in ("deletion", "timestamp", "scope", "target size"):
            with self.subTest(drift=drift), self._temporary_directory() as root:
                database = root / "opencode.db"
                self._create_database(database)
                self._insert_sessions(database)
                if drift == "target size":
                    with _connection(database) as connection:
                        sizes = session_logical_sizes(connection, project_id="a")
                    target = sizes["a-3"] + sizes["a-2"]
                    reviewed = plan_prune(
                        PruneRequest(
                            str(database), project_id="a", target_size=f"{target}B"
                        )
                    )
                else:
                    reviewed = plan_prune(
                        PruneRequest(str(database), project_id="a", oldest="1")
                    )

                with _connection(database) as connection:
                    if drift == "deletion":
                        for table in _CHILD_TABLES:
                            selector = (
                                "aggregate_id"
                                if table in {"event_sequence", "event"}
                                else "session_id"
                            )
                            connection.execute(
                                f"DELETE FROM {table} WHERE {selector} = 'a-1'"
                            )
                        connection.execute("DELETE FROM session WHERE id = 'a-1'")
                    elif drift == "timestamp":
                        connection.execute(
                            "UPDATE session SET time_updated = 0 WHERE id = 'a-2'"
                        )
                    elif drift == "scope":
                        connection.execute(
                            "UPDATE session SET project_id = 'b' WHERE id = 'a-1'"
                        )
                    else:
                        connection.execute(
                            "UPDATE session SET payload = ? WHERE id = 'a-2'",
                            (b"x" * (target + 1),),
                        )
                before_apply = self._session_ids(database)

                with self.assertRaisesRegex(PruneError, "preview is stale.*rerun"):
                    apply_prune_plan(reviewed)

                self.assertEqual(self._session_ids(database), before_apply)

    def test_direct_zero_selection_without_vacuum_does_not_open_writable_sqlite(self) -> None:
        """Return a no-op from reviewed read evidence without entering the writer phase."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            reviewed = plan_prune(
                PruneRequest(str(database), oldest="1", project_id="a")
            )
            with patch("opencode_db.prune._open_prune_connection") as open_writable:
                applied = apply_prune_plan(reviewed)
                outcome = prune_sessions(database, oldest="1", project_id="a")

            self.assertEqual(applied.deleted_sessions, 0)
            self.assertEqual(outcome.deleted_sessions, 0)
            open_writable.assert_not_called()

    def test_now_override_is_validated_only_for_time_based_keep_newest(self) -> None:
        """Ignore an irrelevant clock override while rejecting it for time retention."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "one", "a", 1, b"one")

            reviewed = plan_prune(
                PruneRequest(str(database), oldest="1"),
                now_ms="ignored",  # type: ignore[arg-type]
            )

            self.assertEqual(reviewed.preview.sessions_to_prune, 1)
            with self.assertRaisesRegex(PruneError, "clock is malformed"):
                plan_prune(
                    PruneRequest(str(database), keep_newest="1d"),
                    now_ms="invalid",  # type: ignore[arg-type]
                )

    def test_read_only_plan_observes_committed_wal_rows_without_changing_main_or_wal(self) -> None:
        """Read the committed WAL snapshot without checkpointing or opening SQLite rw."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            writer = sqlite3.connect(database)
            try:
                self.assertEqual(writer.execute("PRAGMA journal_mode = WAL").fetchone(), ("wal",))
                writer.execute(
                    "INSERT INTO session VALUES ('wal-only', 'a', '/work/wal', 9, ?)",
                    (b"wal-only-payload",),
                )
                writer.commit()
                wal = Path(f"{database}-wal")
                main_before = database.read_bytes()
                wal_before = wal.read_bytes()

                reviewed = plan_prune(PruneRequest(str(database), oldest="1"))

                self.assertEqual(reviewed.preview.sessions_to_prune, 1)
                self.assertEqual(reviewed.preview.sessions_to_keep, 0)
                self.assertEqual(database.read_bytes(), main_before)
                self.assertEqual(wal.read_bytes(), wal_before)
            finally:
                writer.close()

    def test_project_scope_ignores_unrelated_drift_without_estimates_but_binds_displayed_total(self) -> None:
        """Avoid false scoped drift unless a requested database-wide projection changed."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            reviewed = plan_prune(PruneRequest(str(database), project_id="a", oldest="1"))
            with _connection(database) as connection:
                connection.execute("UPDATE session SET payload = ? WHERE id = 'b-1'", (b"changed",))

            outcome = apply_prune_plan(reviewed)

            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

            reviewed = plan_prune(
                PruneRequest(str(database), project_id="a", oldest="1", estimate_size=True)
            )
            with _connection(database) as connection:
                connection.execute("UPDATE session SET payload = ? WHERE id = 'b-1'", (b"changed-again",))

            with self.assertRaisesRegex(PruneError, "preview is stale.*rerun"):
                apply_prune_plan(reviewed)

    def test_target_size_binds_selection_without_false_drift_from_undisplayed_sizes(self) -> None:
        """Keep target-size selection authoritative without displaying or comparing its size map."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with _connection(database) as connection:
                newest_size = session_logical_sizes(connection, session_id="a-3")["a-3"]
            reviewed = plan_prune(
                PruneRequest(str(database), project_id="a", target_size=f"{newest_size}B")
            )
            with _connection(database) as connection:
                connection.execute("UPDATE session SET payload = ? WHERE id = 'a-3'", (b"x",))

            outcome = apply_prune_plan(reviewed)

            self.assertEqual(outcome.deleted_sessions, 2)
            self.assertEqual(self._session_ids(database), ["a-3", "b-1"])

    def test_planning_caps_and_deadline_refuse_without_persisted_values(self) -> None:
        """Enforce candidate and identifier bounds plus deadline before any writable phase."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "one", "a", 1, b"one")
            self._insert_session(database, "two", "a", 2, b"two")
            request = PruneRequest(str(database), oldest="1", timeout_seconds=10.0)

            with patch.object(prune_module, "_MAX_PRUNE_CANDIDATES", 1):
                with self.assertRaisesRegex(PruneOperationalError, "candidate evidence") as error:
                    plan_prune(request)
            self.assertNotIn("one", str(error.exception))

            with patch.object(prune_module, "_MAX_PRUNE_CANDIDATES", 2):
                self.assertEqual(plan_prune(request).preview.sessions_to_prune, 1)

            with patch.object(prune_module, "_MAX_PRUNE_SESSION_ID_BYTES", 2):
                with self.assertRaisesRegex(PruneOperationalError, "candidate evidence") as error:
                    plan_prune(request)
            self.assertNotIn("one", str(error.exception))
            with patch.object(prune_module, "_MAX_PRUNE_SESSION_ID_BYTES", 3):
                self.assertEqual(plan_prune(request).preview.sessions_to_prune, 1)

            with patch.object(prune_module, "_MAX_PRUNE_EVIDENCE_BYTES", 21):
                with self.assertRaisesRegex(PruneOperationalError, "candidate evidence"):
                    plan_prune(request)
            with patch.object(prune_module, "_MAX_PRUNE_EVIDENCE_BYTES", 22):
                self.assertEqual(plan_prune(request).preview.sessions_to_prune, 1)

            size_request = PruneRequest(str(database), target_size="1B")
            with patch.object(prune_module, "_MAX_PRUNE_EVIDENCE_BYTES", 37):
                with self.assertRaisesRegex(PruneOperationalError, "candidate evidence"):
                    plan_prune(size_request)
            with patch.object(prune_module, "_MAX_PRUNE_EVIDENCE_BYTES", 38):
                self.assertEqual(plan_prune(size_request).preview.sessions_to_prune, 2)

            with patch.object(
                prune_module.time, "monotonic", side_effect=(0.0, 11.0, 11.0)
            ):
                with self.assertRaisesRegex(PruneOperationalError, "timed out"):
                    plan_prune(request)

    def test_timeout_override_gives_planning_and_application_independent_windows(self) -> None:
        """Start a fresh full caller-selected timeout for each prune phase."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "one", "a", 1, b"one")
            self._insert_session(database, "two", "a", 2, b"two")
            request = PruneRequest(
                str(database), oldest="1", timeout_seconds=200.0
            )

            with patch.object(
                prune_module.time, "monotonic", return_value=10.0
            ), patch.object(
                prune_module,
                "_install_prune_deadline",
                wraps=prune_module._install_prune_deadline,
            ) as install_deadline:
                reviewed = plan_prune(request)
                outcome = apply_prune_plan(reviewed)

            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(
                [call.args[1] for call in install_deadline.call_args_list],
                [210.0, 210.0],
            )

    def test_integrity_interruption_reports_phase_timeout_without_deleting(self) -> None:
        """Classify deadline interruption by prune phase instead of as corruption."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "one", "a", 1, b"one")
            self._insert_session(database, "two", "a", 2, b"two")
            request = PruneRequest(str(database), oldest="1", timeout_seconds=1.0)

            with patch.object(
                prune_module,
                "_validate_prune_database_health",
                side_effect=PruneOperationalError(
                    "database integrity validation failed"
                ),
            ), patch.object(
                prune_module.time, "monotonic", side_effect=(0.0, 0.0, 2.0)
            ):
                with self.assertRaisesRegex(
                    PruneOperationalError, "prune planning timed out"
                ):
                    plan_prune(request)

            reviewed = plan_prune(request)
            with patch.object(
                prune_module,
                "_validate_prune_database_health",
                side_effect=PruneOperationalError(
                    "database integrity validation failed"
                ),
            ), patch.object(
                prune_module.time, "monotonic", side_effect=(0.0, 0.0, 2.0)
            ):
                with self.assertRaisesRegex(
                    PruneOperationalError, "prune application timed out"
                ):
                    apply_prune_plan(reviewed)

            self.assertEqual(self._session_ids(database), ["one", "two"])

    def test_prune_validation_uses_quick_integrity_check(self) -> None:
        """Avoid an unbounded full index scan while retaining database health checks."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            statements: list[str] = []

            with _connection(database) as connection:
                connection.set_trace_callback(statements.append)
                prune_module._validate_for_prune(connection)

            pragmas = [statement.lower() for statement in statements]
            self.assertIn("pragma quick_check", pragmas)
            self.assertNotIn("pragma integrity_check", pragmas)

    def test_prune_health_checks_refuse_integrity_and_foreign_key_failures(self) -> None:
        """Fail closed when either bounded database health check reports a problem."""
        connection = Mock(spec=sqlite3.Connection)
        quick_check = Mock()
        quick_check.fetchall.return_value = [("corrupt",)]
        connection.execute.return_value = quick_check
        with self.assertRaisesRegex(PruneOperationalError, "integrity check failed"):
            prune_module._validate_prune_database_health(connection)

        quick_check.fetchall.return_value = [("ok",)]
        foreign_key_check = Mock()
        foreign_key_check.fetchone.return_value = ("message", 1, "session", 0)
        connection.execute.side_effect = (quick_check, foreign_key_check)
        with self.assertRaisesRegex(PruneOperationalError, "foreign key check failed"):
            prune_module._validate_prune_database_health(connection)

    def test_writer_revalidation_reuses_caps_and_deadline_then_rolls_back(self) -> None:
        """Bound application work after locking and retain rows after a revalidation refusal."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "one", "a", 1, b"one")
            self._insert_session(database, "two", "a", 2, b"two")
            reviewed = plan_prune(
                PruneRequest(str(database), oldest="1", timeout_seconds=10.0)
            )

            with patch.object(prune_module, "_MAX_PRUNE_CANDIDATES", 1):
                with self.assertRaisesRegex(PruneOperationalError, "candidate evidence"):
                    apply_prune_plan(reviewed)
            self.assertEqual(self._session_ids(database), ["one", "two"])

            with patch.object(
                prune_module.time, "monotonic", side_effect=(0.0, 11.0, 11.0)
            ):
                with self.assertRaisesRegex(PruneOperationalError, "timed out"):
                    apply_prune_plan(reviewed)
            self.assertEqual(self._session_ids(database), ["one", "two"])

    def test_sqlite_progress_handler_interrupts_work_after_deadline(self) -> None:
        """Prove the installed phase deadline interrupts active SQLite VM work."""
        connection = sqlite3.connect(":memory:", isolation_level=None)
        try:
            prune_module._install_prune_deadline(connection, time.monotonic() - 1)
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"):
                connection.execute(
                    "WITH RECURSIVE counter(value) AS ("
                    "SELECT 1 UNION ALL SELECT value + 1 FROM counter WHERE value < 1000000"
                    ") SELECT SUM(value) FROM counter"
                ).fetchone()
        finally:
            connection.set_progress_handler(None, 0)
            connection.close()

    def test_keep_newest_count_uses_newest_first_id_tie_break(self) -> None:
        """Retain exactly the requested newest count and deterministically break ties."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            for session_id, updated in (("z", 10), ("a", 10), ("new", 11)):
                self._insert_session(database, session_id, "a", updated, b"x")

            outcome = prune_sessions(database, keep_newest="2", project_id="a")

            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a", "new"])

    def test_oldest_time_uses_the_oldest_matching_window_and_tie_break(self) -> None:
        """Delete the inclusive age window starting at the oldest matching timestamp."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            for session_id, updated in (("z", 10), ("a", 10), ("later", 11), ("new", 86_400_011)):
                self._insert_session(database, session_id, "a", updated, b"x")

            count_outcome = prune_sessions(database, oldest="1")
            self.assertEqual(count_outcome.deleted_sessions, 1)
            self.assertEqual(self._session_ids(database), ["a", "later", "new"])
            outcome = prune_sessions(database, oldest="1d")

            self.assertEqual(outcome.deleted_sessions, 2)
            self.assertEqual(self._session_ids(database), ["new"])

    def test_duplicate_session_ids_are_refused_globally_before_project_selection(self) -> None:
        """Refuse scoped pruning when an unscoped duplicate could share its delete ID."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database, session_id_primary_key=False)
            with _connection(database) as connection:
                connection.executemany(
                    "INSERT INTO session (id, project_id, directory, time_updated, payload) VALUES (?, ?, ?, ?, ?)",
                    (
                        ("shared", "a", "/work/a", 1, b"a"),
                        ("shared", "b", "/work/b", 2, b"b"),
                    ),
                )
            before = database.read_bytes()

            with self.assertRaisesRegex(PruneError, "session IDs are not globally unique"):
                prune_sessions(database, oldest="1", project_id="a")

            self.assertEqual(database.read_bytes(), before)
            with _connection(database) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM session").fetchone(), (2,))

    def test_known_foreign_keys_cannot_cross_the_prune_selection_boundary(self) -> None:
        """Refuse composite known-table links in either ownership direction before cascades run."""
        for child_selected in (True, False):
            with self.subTest(child_selected=child_selected), self._temporary_directory() as root:
                database = root / "opencode.db"
                self._create_database(database, part_message_foreign_key=True)
                with _connection(database) as connection:
                    connection.executemany(
                        "INSERT INTO session (id, project_id, directory, time_updated, payload) VALUES (?, 'a', ?, ?, ?)",
                        (("old", "/work/old", 1, b"old"), ("new", "/work/new", 2, b"new")),
                    )
                    message_session = "new" if child_selected else "old"
                    part_session = "old" if child_selected else "new"
                    connection.execute(
                        "INSERT INTO message (id, session_id, payload) VALUES ('message', ?, ?)",
                        (message_session, b"message"),
                    )
                    connection.execute(
                        "INSERT INTO part (id, session_id, payload, message_id, message_owner) VALUES ('part', ?, ?, 'message', ?)",
                        (part_session, b"part", message_session),
                    )
                before = database.read_bytes()

                with self.assertRaisesRegex(PruneError, "foreign key crosses prune selection"):
                    prune_sessions(database, oldest="1")

                self.assertEqual(database.read_bytes(), before)
                self.assertEqual(self._session_ids(database), ["new", "old"])
                with _connection(database) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM part").fetchone(), (1,))

    def test_estimates_include_all_known_child_rows_and_no_match_is_a_no_op(self) -> None:
        """Report logical byte estimates without printing persisted session payloads."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "old", "a", 1, b"secret-payload")
            with _connection(database) as connection:
                connection.execute("INSERT INTO project VALUES ('empty', 'Empty')")
            before = database.read_bytes()
            no_match = prune_sessions(database, oldest="1", project_id="empty")
            self.assertEqual(no_match.deleted_sessions, 0)
            self.assertEqual(database.read_bytes(), before)
            with patch(
                "opencode_db.prune._open_prune_connection",
                wraps=prune_module._open_prune_connection,
            ) as open_connection:
                vacuumed = prune_sessions(database, oldest="1", project_id="empty", vacuum=True)
            self.assertEqual(vacuumed.deleted_sessions, 0)
            self.assertEqual(vacuumed.physical_database_bytes, database.stat().st_size)
            self.assertEqual(open_connection.call_count, 1)
            with patch.object(
                prune_module,
                "_vacuum",
                side_effect=PruneOperationalError("database vacuum failed"),
            ):
                code, stdout, stderr = self._run(
                    [
                        "prune",
                        "--db",
                        str(database),
                        "--project-id",
                        "empty",
                        "--oldest",
                        "1",
                        "--vacuum",
                        "--yes",
                    ]
                )
            self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
            self.assertIn("sessions_to_prune: 0", stdout)
            self.assertNotIn("opencode-db: pruned", stdout)
            self.assertNotIn("do not repeat", stderr)
            self.assertEqual(self._session_ids(database), ["old"])
            outcome = prune_sessions(database, oldest="1", estimate_size=True)

            self.assertGreater(outcome.deleted_logical_bytes, len("secret-payload"))
            self.assertGreater(outcome.logical_database_bytes, 0)
            code, stdout, stderr = self._run(
                [
                    "prune",
                    "--db",
                    str(database),
                    "--oldest",
                    "1",
                    "--estimate-size",
                    "--yes",
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            self.assertIn("estimated_logical_bytes_deleted: 0", stdout)
            self.assertNotIn("secret-payload", stdout)

    def test_keep_latest_per_project_parses_for_size_pruning_only(self) -> None:
        """Make the retention floor explicit and reject incompatible selectors."""
        arguments = ["prune", "--db", "/tmp/opencode.db", "--target-size", "8GiB", "--keep-latest-per-project"]
        request = cli.parse_command(arguments)
        self.assertTrue(request.keep_latest_per_project)
        self.assertTrue(cli.parse_command(arguments + ["--staged"]).keep_latest_per_project)
        code, help_text, stderr = self._run(["prune", "--help"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("--keep-latest-per-project", help_text)
        self.assertIn("logical session-data target", help_text)
        for options in (
            ["--oldest", "1"], ["--keep-newest", "1"], ["--vacuum-only"], [],
            ["--target-size", "1B", "--keep-latest-per-project"],
        ):
            with self.subTest(options=options), self.assertRaises(cli.CliUsageError):
                cli.parse_command(["prune", "--db", "/tmp/opencode.db", "--keep-latest-per-project", *options])
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(PruneError, "flag must be boolean"):
                plan_prune(PruneRequest("/tmp/unused-opencode.db", target_size="1B", keep_latest_per_project=value))

    def test_keep_latest_per_project_deletes_oldest_eligible_until_target(self) -> None:
        """Protect an old project's sole session before spending the size budget."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with _connection(database) as connection:
                connection.execute("INSERT INTO project VALUES ('empty', 'No sessions')")
                sizes = session_logical_sizes(connection)
            budget = sum(sizes.values()) - sizes["a-1"]
            before = database.read_bytes()
            reviewed = plan_prune(PruneRequest(str(database), target_size=f"{budget}B", keep_latest_per_project=True))
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(reviewed.evidence.selected_session_ids, ("a-1",))
            self.assertTrue(reviewed.preview.target_size_reached)
            outcome = apply_prune_plan(reviewed)
            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertTrue(outcome.target_size_reached)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

    def test_keep_latest_per_project_reports_unreachable_target_and_vacuums(self) -> None:
        """Exhaust eligible sessions without removing the protected floor or hiding it."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            self._insert_session(database, "a-large-old", "a", 0, b"x" * (128 * 1024))
            before = database.stat().st_size
            code, stdout, stderr = self._run([
                "prune", "--db", str(database), "--target-size", "1B",
                "--keep-latest-per-project", "--vacuum", "--yes",
            ])
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stdout.count("target_size_reached: no"), 2)
            self.assertIn("protected latest sessions or retained shared state exceed the logical target", stdout)
            self.assertIn("physical_database_bytes_after_vacuum:", stdout)
            self.assertEqual(self._session_ids(database), ["a-3", "b-1"])
            self.assertLess(database.stat().st_size, before)
            with _connection(database) as connection:
                for table in _CHILD_TABLES:
                    owner = "aggregate_id" if table in {"event", "event_sequence"} else "session_id"
                    self.assertEqual({row[0] for row in connection.execute(f"SELECT {owner} FROM {table}")}, {"a-3", "b-1"})
            self.assertNotIn("a-large-old", stdout)

    def test_keep_latest_per_project_uses_activity_and_deterministic_ties(self) -> None:
        """Recent activity wins over creation; equal activity keeps the ascending ID."""
        for updated in (3 * 86_400_000, 10 * 86_400_000):
            with self.subTest(updated=updated), self._temporary_directory() as root:
                database = root / "opencode.db"
                self._create_database(database)
                self._insert_sessions(database)
                with _connection(database) as connection:
                    connection.execute("ALTER TABLE session ADD COLUMN time_created INTEGER")
                    connection.execute("UPDATE session SET time_created=time_updated")
                    connection.execute("UPDATE session SET time_updated=? WHERE id='a-1'", (updated,))
                prune_sessions(database, target_size="1B", keep_latest_per_project=True)
                self.assertEqual(self._session_ids(database), ["a-1", "b-1"])

    def test_keep_latest_per_project_respects_scope_and_exact_size_boundaries(self) -> None:
        """Allow an exact floor/all-session budget while leaving other projects alone."""
        for retain_all in (False, True):
            with self.subTest(retain_all=retain_all), self._temporary_directory() as root:
                database = root / "opencode.db"
                self._create_database(database)
                self._insert_sessions(database)
                with _connection(database) as connection:
                    sizes = session_logical_sizes(connection, project_id="a")
                budget = sum(sizes.values()) if retain_all else sizes["a-3"]
                outcome = prune_sessions(database, project_id="a", target_size=f"{budget}B", keep_latest_per_project=True)
                self.assertTrue(outcome.target_size_reached)
                self.assertEqual(self._session_ids(database), ["a-1", "a-2", "a-3", "b-1"] if retain_all else ["a-3", "b-1"])

    def test_keep_latest_per_project_refuses_a_stale_protected_selection(self) -> None:
        """Recheck the latest-per-project decision inside the writer transaction."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            reviewed = plan_prune(PruneRequest(str(database), target_size="1B", keep_latest_per_project=True))
            with _connection(database) as connection:
                connection.execute("UPDATE session SET time_updated=999999999 WHERE id='a-1'")
            with self.assertRaisesRegex(PruneError, "preview is stale"):
                apply_prune_plan(reviewed)
            self.assertEqual(self._session_ids(database), ["a-1", "a-2", "a-3", "b-1"])

    def test_keep_latest_per_project_zero_selection_never_opens_a_writer(self) -> None:
        """A floor-only database reports the unmet target without authorization or writes."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "only", "a", 1, b"body")
            with patch.object(prune_module, "_open_prune_connection", side_effect=AssertionError("unexpected writer")):
                code, stdout, stderr = self._run([
                    "prune", "--db", str(database), "--target-size", "1B", "--keep-latest-per-project",
                ])
            self.assertEqual(code, 0, stderr)
            self.assertIn("pruned_sessions: 0", stdout)
            self.assertIn("target_size_reached: no", stdout)
            self.assertEqual(self._session_ids(database), ["only"])

    def test_keep_latest_per_project_preserves_parent_dependency_refusals(self) -> None:
        """Do not cascade-delete a protected child through its selected parent."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database, parent_foreign_key=True)
            self._insert_session(database, "parent", "a", 1, b"p")
            self._insert_session(database, "child", "a", 2, b"c", parent_id="parent")
            with self.assertRaisesRegex(PruneError, "retained session depends"):
                prune_sessions(database, target_size="1B", keep_latest_per_project=True)
            self.assertEqual(self._session_ids(database), ["child", "parent"])

    def test_target_size_retains_all_at_the_exact_limit_and_deletes_all_below_one_session(self) -> None:
        """Keep all sessions at their complete total and select all once the newest cannot fit."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with _connection(database) as connection:
                total = sum(session_logical_sizes(connection).values())

            retained = prune_sessions(database, target_size=f"{total}B")
            self.assertEqual(retained.deleted_sessions, 0)
            deleted = prune_sessions(database, target_size="1B")
            self.assertEqual(deleted.deleted_sessions, 4)
            self.assertEqual(self._session_ids(database), [])

    def test_unknown_session_linkage_and_foreign_key_failure_roll_back(self) -> None:
        """Refuse unknown ownership and retain all rows when post-delete checks fail."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            before = database.read_bytes()
            with _connection(database) as connection:
                connection.execute("CREATE TABLE future_state (session_id TEXT)")
            with self.assertRaisesRegex(PruneError, "unknown session-linked table"):
                prune_sessions(database, oldest="1")
            self.assertEqual(self._session_ids(database), ["a-1", "a-2", "a-3", "b-1"])

            database.unlink()
            self._create_database(database, parent_foreign_key=True)
            self._insert_session(database, "parent", "a", 1, b"p")
            self._insert_session(database, "child", "a", 2, b"c", parent_id="parent")
            before = database.read_bytes()
            with self.assertRaises(PruneError):
                prune_sessions(database, oldest="1")
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(self._session_ids(database), ["child", "parent"])

    def test_case_variant_session_trigger_and_foreign_key_are_refused_before_mutation(self) -> None:
        """Reject SQLite case-variant session dependencies before deleting any rows."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with _connection(database) as connection:
                connection.execute(
                    "CREATE TRIGGER session_audit AFTER DELETE ON Session BEGIN SELECT 1; END"
                )
            before = database.read_bytes()

            with self.assertRaisesRegex(PruneError, "session schema is incompatible"):
                prune_sessions(database, oldest="1")
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(self._session_ids(database), ["a-1", "a-2", "a-3", "b-1"])

            database.unlink()
            self._create_database(database)
            self._insert_sessions(database)
            with _connection(database) as connection:
                connection.execute(
                    "CREATE TABLE future_state (session_id TEXT REFERENCES Session(id))"
                )
            before = database.read_bytes()

            with self.assertRaisesRegex(PruneError, "unknown session-linked table"):
                prune_sessions(database, oldest="1")
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(self._session_ids(database), ["a-1", "a-2", "a-3", "b-1"])

    def test_project_filter_requires_an_exact_existing_project_and_vacuum_is_explicit(self) -> None:
        """Reject missing project IDs and compact only after successful explicit pruning."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with self.assertRaisesRegex(PruneError, "project ID was not found"):
                prune_sessions(database, oldest="1", project_id="missing")

            outcome = prune_sessions(database, oldest="1", project_id="a", vacuum=True)
            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertIsNotNone(outcome.physical_database_bytes)
            self.assertEqual(outcome.physical_database_bytes, database.stat().st_size)

    def test_vacuum_physically_truncates_pages_freed_by_prune(self) -> None:
        """Reduce the database file rather than only making deleted pages reusable."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_session(database, "old", "a", 1, b"x" * (512 * 1024))
            self._insert_session(database, "new", "a", 2, b"new")
            before = database.stat().st_size

            outcome = prune_sessions(database, oldest="1", vacuum=True)

            self.assertEqual(outcome.deleted_sessions, 1)
            self.assertEqual(outcome.physical_database_bytes, database.stat().st_size)
            self.assertLess(database.stat().st_size, before)

    def test_post_commit_vacuum_failure_reports_the_committed_prune(self) -> None:
        """Expose committed deletion and direct recovery to vacuum-only mode."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            with patch(
                "opencode_db.prune._vacuum",
                side_effect=PruneOperationalError("database vacuum failed"),
            ):
                code, stdout, stderr = self._run(
                    [
                        "prune",
                        "--db",
                        str(database),
                        "--project-id",
                        "a",
                        "--oldest",
                        "1",
                        "--vacuum",
                        "--yes",
                    ]
                )

            self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
            self.assertIn("pruned_sessions: 1", stdout)
            self.assertIn("do not repeat the prune request", stderr)
            self.assertIn("rerun with --vacuum-only", stderr)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

    def test_vacuum_only_timeout_is_bounded_and_preserves_sessions(self) -> None:
        """Report a vacuum deadline without deleting or misclassifying application work."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            before = self._session_ids(database)
            reviewed = plan_prune(
                PruneRequest(
                    str(database), vacuum_only=True, timeout_seconds=1.0
                )
            )

            with patch.object(
                prune_module, "_install_prune_deadline"
            ), patch.object(
                prune_module,
                "_vacuum",
                side_effect=PruneOperationalError("database vacuum failed"),
            ), patch.object(
                prune_module.time,
                "monotonic",
                side_effect=(0.0, 0.0, 0.0, 0.0, 2.0),
            ):
                with self.assertRaisesRegex(
                    PruneOperationalError, "database vacuum timed out"
                ):
                    apply_prune_plan(reviewed)

            self.assertEqual(self._session_ids(database), before)

    def test_post_commit_cleanup_failures_report_the_committed_prune(self) -> None:
        """Keep the committed count and retry warning when post-commit cleanup fails."""
        for failure in ("progress clear", "close"):
            with self.subTest(failure=failure), self._temporary_directory() as root:
                database = root / "opencode.db"
                self._create_database(database)
                self._insert_sessions(database)
                open_connection = prune_module._open_prune_connection

                def open_failing_connection(path: Path) -> _CleanupFailingConnection:
                    return _CleanupFailingConnection(open_connection(path), failure)

                with patch.object(
                    prune_module, "_open_prune_connection", side_effect=open_failing_connection
                ):
                    code, stdout, stderr = self._run(
                        [
                            "prune",
                            "--db",
                            str(database),
                            "--project-id",
                            "a",
                            "--oldest",
                            "1",
                            "--yes",
                        ]
                    )

                self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
                self.assertIn("pruned_sessions: 1", stdout)
                self.assertIn("do not repeat the prune request", stderr)
                self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

    def test_post_commit_cleanup_preserves_vacuum_failure_reporting(self) -> None:
        """Do not let cleanup replace the committed vacuum-failure classification."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            open_connection = prune_module._open_prune_connection

            def open_failing_connection(path: Path) -> _CleanupFailingConnection:
                return _CleanupFailingConnection(open_connection(path), "close")

            with patch.object(
                prune_module, "_open_prune_connection", side_effect=open_failing_connection
            ), patch.object(
                prune_module,
                "_vacuum",
                side_effect=PruneOperationalError("database vacuum failed"),
            ):
                code, stdout, stderr = self._run(
                    [
                        "prune",
                        "--db",
                        str(database),
                        "--project-id",
                        "a",
                        "--oldest",
                        "1",
                        "--vacuum",
                        "--yes",
                    ]
                )

            self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
            self.assertIn("pruned_sessions: 1", stdout)
            self.assertIn("do not repeat the prune request", stderr)
            self.assertEqual(self._session_ids(database), ["a-2", "a-3", "b-1"])

    def test_commit_lock_wait_respects_the_transaction_deadline_and_rolls_back(self) -> None:
        """Limit rollback-journal commit lock waits to the writer transaction deadline."""
        with self._temporary_directory() as root:
            database = root / "opencode.db"
            self._create_database(database)
            self._insert_sessions(database)
            reviewed = plan_prune(
                PruneRequest(
                    str(database), project_id="a", oldest="1", timeout_seconds=0.1
                )
            )
            before = self._session_ids(database)
            reader = sqlite3.connect(database, isolation_level=None)
            try:
                self.assertEqual(reader.execute("PRAGMA journal_mode = DELETE").fetchone(), ("delete",))
                reader.execute("BEGIN")
                reader.execute("SELECT id FROM session").fetchall()
                started = time.monotonic()
                with self.assertRaisesRegex(PruneOperationalError, "application timed out"):
                    apply_prune_plan(reviewed)
                elapsed = time.monotonic() - started
            finally:
                reader.rollback()
                reader.close()

            self.assertGreaterEqual(elapsed, 0.04)
            self.assertLessEqual(elapsed, 0.75)
            self.assertEqual(self._session_ids(database), before)

    @staticmethod
    @contextmanager
    def _temporary_directory():
        """Return a private temporary-directory context under the approved root."""
        _TEST_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(_TEST_ROOT, 0o700)
        with tempfile.TemporaryDirectory(dir=_TEST_ROOT) as directory:
            yield Path(directory)

    @staticmethod
    def _create_database(
        database: Path,
        *,
        parent_foreign_key: bool = False,
        session_id_primary_key: bool = True,
        part_message_foreign_key: bool = False,
    ) -> None:
        """Create a complete disposable known-session schema."""
        parent = ", parent_id TEXT REFERENCES session(id)" if parent_foreign_key else ""
        session_id = "id TEXT PRIMARY KEY" if session_id_primary_key else "id TEXT"
        session_reference = " REFERENCES session(id)" if session_id_primary_key else ""
        message_unique = ", UNIQUE(id, session_id)" if part_message_foreign_key else ""
        part_foreign_key = (
            ", message_id TEXT, message_owner TEXT, "
            "FOREIGN KEY (message_id, message_owner) REFERENCES Message(id, session_id) ON DELETE CASCADE"
            if part_message_foreign_key
            else ""
        )
        with _connection(database) as connection:
            connection.executescript(
                f"""
                PRAGMA foreign_keys = ON;
                CREATE TABLE project (id TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE session ({session_id}, project_id TEXT NOT NULL REFERENCES project(id), directory TEXT NOT NULL, time_updated INTEGER NOT NULL, payload BLOB{parent});
                CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB{message_unique});
                CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB{part_foreign_key});
                CREATE TABLE todo (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE session_input (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE session_context_epoch (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE session_share (id TEXT PRIMARY KEY, session_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE event_sequence (id TEXT PRIMARY KEY, aggregate_id TEXT NOT NULL{session_reference}, payload BLOB);
                CREATE TABLE event (id TEXT PRIMARY KEY, aggregate_id TEXT NOT NULL{session_reference}, payload BLOB);
                INSERT INTO project VALUES ('a', 'A');
                INSERT INTO project VALUES ('b', 'B');
                """
            )

    @staticmethod
    def _insert_sessions(database: Path) -> None:
        """Populate two project scopes with deterministically ranked sessions."""
        for session_id, project_id, updated in (
            ("a-1", "a", 86_400_000),
            ("a-2", "a", 2 * 86_400_000),
            ("a-3", "a", 3 * 86_400_000),
            ("b-1", "b", 86_400_000),
        ):
            SessionPruneTests._insert_session(database, session_id, project_id, updated, b"body")

    @staticmethod
    def _insert_session(
        database: Path, session_id: str, project_id: str, updated: int, payload: bytes, *, parent_id: str | None = None
    ) -> None:
        """Insert one session and one payload row into every known child family."""
        connection = sqlite3.connect(database)
        try:
            columns = "id, project_id, directory, time_updated, payload" + (", parent_id" if parent_id is not None else "")
            values: tuple[object, ...] = (session_id, project_id, "/work/project", updated, payload) + ((parent_id,) if parent_id is not None else ())
            connection.execute(f"INSERT INTO session ({columns}) VALUES ({', '.join('?' for _ in values)})", values)
            for table in _CHILD_TABLES:
                connection.execute(f"INSERT INTO {table} VALUES (?, ?, ?)", (f"{table}-{session_id}", session_id, payload))
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _session_ids(database: Path) -> list[str]:
        """Read only fixture IDs in deterministic order for assertions."""
        with _connection(database) as connection:
            return [row[0] for row in connection.execute("SELECT id FROM session ORDER BY id")]

    @staticmethod
    def _run(arguments: list[str]) -> tuple[int, str, str]:
        """Run the public CLI and capture its bounded human output."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(arguments)
        return code, stdout.getvalue(), stderr.getvalue()


def _reviewed_prune_plan(
    *,
    sessions_to_prune: int = 1,
    sessions_to_keep: int = 2,
    vacuum: bool = False,
    estimate: bool = False,
    timestamp: object = 0,
) -> prune_module.ReviewedPrunePlan:
    """Build aggregate-only reviewed evidence for CLI authorization tests."""
    request = PruneRequest(
        "/tmp/opencode.db", oldest="1", vacuum=vacuum, estimate_size=estimate
    )
    preview = prune_module.PrunePreview(
        sessions_to_prune,
        sessions_to_keep,
        timestamp,
        17 if estimate else None,
        31 if estimate else None,
    )
    evidence = prune_module.PruneEvidence(
        None, ("distinctive-session-id",) * sessions_to_prune, preview
    )
    return prune_module.ReviewedPrunePlan(
        request,
        prune_module.PruneSelector("oldest", "count", 1),
        evidence,
    )


class _TtyStream(io.StringIO):
    """Provide an in-memory stream that reports terminal capability."""

    def isatty(self) -> bool:
        """Return true so prune confirmation paths can be exercised."""
        return True


class _ReadTrackingTty(_TtyStream):
    """Record attempts to read confirmation input from one terminal stream."""

    def __init__(self, initial_value: str = "") -> None:
        """Initialize a terminal stream with no recorded reads."""
        super().__init__(initial_value)
        self.readline_count = 0

    def readline(self, *args: object, **kwargs: object) -> str:
        """Count and perform one confirmation read."""
        self.readline_count += 1
        return super().readline(*args, **kwargs)


class _DetachedStream(_ReadTrackingTty):
    """Provide a readable stream that reports no terminal capability."""

    def isatty(self) -> bool:
        """Return false to model redirected stdin."""
        return False


class _OSErrorTty(_ReadTrackingTty):
    """Model a stream whose terminal capability cannot be queried."""

    def isatty(self) -> bool:
        """Raise the supported terminal-probe failure."""
        raise OSError("terminal probe failed")


class _InterruptingTty(_TtyStream):
    """Model an operator interrupt at the prune confirmation prompt."""

    def readline(self) -> str:
        """Interrupt instead of returning authorization input."""
        raise KeyboardInterrupt


class _FlushFailingTty(_TtyStream):
    """Model a buffered preview stream that fails deterministically on flush."""

    def flush(self) -> None:
        """Refuse to flush the preview after accepting its buffered write."""
        raise OSError("output unavailable")


class _WriteFailingTty(_TtyStream):
    """Model a preview stream that fails before buffering any output."""

    def write(self, value: str) -> int:
        """Refuse a complete preview write without exposing the buffered value."""
        raise OSError("output unavailable")


class _ShortWriteTty(_TtyStream):
    """Model a stream that accepts only part of the complete preview."""

    def write(self, value: str) -> int:
        """Report an incomplete write without raising an exception."""
        return max(0, len(value) - 1)


class _PromptFlushFailingTty(_TtyStream):
    """Flush the preview but refuse to deliver the later confirmation prompt."""

    def __init__(self) -> None:
        """Initialize with no completed flush."""
        super().__init__()
        self.flush_count = 0

    def flush(self) -> None:
        """Complete the preview flush and fail the prompt flush."""
        self.flush_count += 1
        if self.flush_count > 1:
            raise OSError("output unavailable")
        super().flush()


class _FlushTrackingTty(_TtyStream):
    """Record successful preview flushes before a mocked writer phase."""

    def __init__(self) -> None:
        """Initialize a terminal stream with an empty successful-flush count."""
        super().__init__()
        self.flush_count = 0

    def flush(self) -> None:
        """Record and complete one buffered preview flush."""
        self.flush_count += 1
        super().flush()


class _CleanupFailingConnection:
    """Delegate SQLite work while failing one requested post-commit cleanup action."""

    def __init__(self, connection: sqlite3.Connection, failure: str) -> None:
        """Wrap ``connection`` and select either progress-clear or close failure."""
        self._connection = connection
        self._failure = failure

    def __getattr__(self, name: str) -> object:
        """Delegate unmodified SQLite connection behavior to the real connection."""
        return getattr(self._connection, name)

    def set_progress_handler(self, handler: object, instructions: int) -> None:
        """Fail only when the application clears its post-commit deadline handler."""
        self._connection.set_progress_handler(handler, instructions)
        if self._failure == "progress clear" and handler is None:
            raise sqlite3.OperationalError("injected progress cleanup failure")

    def close(self) -> None:
        """Close the real connection before reporting the injected cleanup failure."""
        self._connection.close()
        if self._failure == "close":
            raise sqlite3.OperationalError("injected close cleanup failure")


if __name__ == "__main__":
    unittest.main()
