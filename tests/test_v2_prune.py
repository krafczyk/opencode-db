"""U37/R18-R19: real SQLite selection, historical ownership and recovery."""
from contextlib import closing, redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
from opencode_db import cli, prune
from opencode_db.model import EXIT_OPERATIONAL_FAILURE, EXIT_PRECONDITION_REFUSED
from sqlite_fixtures import create_v2_database


def snapshot(path):
    """Return every synthetic table's stored rows, closing the SQLite handle."""
    with closing(sqlite3.connect(path)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {t: db.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall() for t in tables}


def add_session(db, sid, project='new', stamp=20):
    """Add an independent current baseline with a reserved but unarchived sequence."""
    db.execute("INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES(?,?,?,'/new','2',1,?)", (sid, project, sid, stamp))
    db.execute('INSERT INTO event_sequence VALUES(?,100,NULL)', (sid,))


class V2PruneTests(unittest.TestCase):
    """Exercise public APIs and CLI on source-backed synthetic migrated state."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'fixture.db'
        create_v2_database(self.path)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(['prune', '--db', str(self.path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_current_selection_deletes_only_owned_state_and_exclusive_blobs(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'survivor', 'old')
            db.execute("INSERT INTO session(id,project_id,slug,directory,title,version,time_created,time_updated) VALUES('dormant','new','d','/new','Dormant','1',1,0)")
            db.execute("INSERT INTO kv VALUES('mkchad.instructions-reset:s','10',1,1)")
            db.execute("INSERT INTO worktree VALUES('new','/new',NULL,1)")
            db.execute("INSERT INTO kv VALUES('mkchad.directory:[\"/new\",null]','{\"projectID\":\"new\",\"root\":\"/new\"}',1,1)")
            db.execute("INSERT INTO instruction_blob VALUES('unreferenced','opaque')")
        before = snapshot(self.path)
        outcome = prune.prune_sessions(self.path, project_id='new', oldest='1', estimate_size=True)
        self.assertEqual(outcome.deleted_sessions, 1)
        after = snapshot(self.path)
        self.assertEqual([r[0] for r in after['session_v2']], ['survivor'])
        self.assertEqual([r[0] for r in after['session']], ['dormant'])
        self.assertEqual(after['instruction_blob'], [('unreferenced', 'opaque')])
        for table in ('project', 'worktree', 'workspace', 'credential', 'migration'):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual([r for r in after['kv'] if r[0] != 'mkchad.instructions-reset:s'],
                         [r for r in before['kv'] if r[0] != 'mkchad.instructions-reset:s'])
        for table in ('message', 'part', 'session_message', 'session_inbox', 'instruction_state', 'event'):
            self.assertEqual(after[table], [], table)

    def test_survivor_and_deleted_aggregate_history_keep_shared_blobs(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'survivor', 'old')
            db.execute("INSERT INTO event VALUES('survivor-history','survivor',99,1,'session.instructions.updated.2','{\"sessionID\":\"survivor\",\"delta\":{\"x\":\"history\"}}')")
            db.execute("INSERT INTO event_sequence VALUES('deleted',2,NULL)")
            db.execute("INSERT INTO event VALUES('deleted-history','deleted',1,1,'session.instructions.updated.2','{\"sessionID\":\"deleted\",\"delta\":{\"x\":\"current\"}}')")
            db.execute("INSERT INTO event VALUES('deleted-fact','deleted',2,1,'session.deleted.2','{\"sessionID\":\"deleted\"}')")
        before = snapshot(self.path)
        prune.prune_sessions(self.path, project_id='new', oldest='1')
        after = snapshot(self.path)
        self.assertEqual(after['instruction_blob'], before['instruction_blob'])
        self.assertEqual([r[0] for r in after['event']], ['survivor-history', 'deleted-history', 'deleted-fact'])

    def test_public_cli_committed_vacuum_failure_then_only_vacuum(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'survivor')
        open_writer = prune._open_prune_connection
        def deny_vacuum(path):
            db = open_writer(path)
            db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ATTACH else sqlite3.SQLITE_OK)
            return db
        with patch.object(prune, '_open_prune_connection', side_effect=deny_vacuum):
            code, out, err = self.run_cli('--oldest', '1', '--vacuum', '--yes')
        self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn('pruned_sessions: 1', out)
        self.assertIn('do not repeat the prune request', err)
        self.assertIn('--vacuum-only', err)
        self.assertNotIn('private SQLite text', err)
        before = snapshot(self.path)
        code, out, err = self.run_cli('--vacuum-only', '--yes')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('opencode-db: vacuumed', out)
        self.assertEqual(snapshot(self.path), before)
        self.assertEqual([r[0] for r in before['session_v2']], ['survivor'])

    def test_post_commit_vacuum_interrupt_reports_committed_outcome(self):
        """An interrupted post-commit compaction must not imply deletion rolled back."""
        with patch.object(prune, '_vacuum', side_effect=KeyboardInterrupt()):
            try:
                code, out, err = self.run_cli('--oldest', '1', '--vacuum', '--yes')
            except KeyboardInterrupt:
                self.fail('post-commit interruption lost the committed deletion outcome')
        self.assertEqual(code, EXIT_OPERATIONAL_FAILURE)
        self.assertIn('pruned_sessions: 1', out)
        self.assertIn('--vacuum-only', err)
        self.assertEqual(snapshot(self.path)['session_v2'], [])

    def test_unknown_watermark_owner_and_ambiguous_hash_maps_refuse(self):
        """Even zero-selection requests cannot admit unknown owners or hidden hashes."""
        for change in (
            "INSERT INTO event_sequence VALUES('unknown',100,NULL)",
            "UPDATE instruction_state SET initial_values='{\"a\":\"missing\",\"a\":\"current\"}'",
            "INSERT INTO todo VALUES('missing','body','pending','high',0,1,1)",
        ):
            with self.subTest(change=change):
                path = Path(self.temp.name) / 'bad.db'
                if path.exists():
                    path.unlink()
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(change)
                before = path.read_bytes()
                with self.assertRaises(prune.PruneError):
                    prune.prune_sessions(path, keep_newest='100')
                self.assertEqual(path.read_bytes(), before)

    def test_selector_boundaries_use_current_timestamps_and_union_sizes(self):
        day = 86_400_000
        for name, kwargs, expected in (
            ('ties', {'keep_newest': '2'}, ['a', 'newest']),
            ('oldest-count', {'oldest': '1'}, ['a', 'newest']),
            ('oldest-window', {'oldest': '1d'}, ['newest']),
            ('keep-window', {'keep_newest': '1d', 'now_ms': 2 * day}, ['edge', 'newest']),
        ):
            with self.subTest(name=name):
                path = Path(self.temp.name) / (name + '.db')
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE session_v2 SET id='z',time_updated=0")
                    # No dependent rows may name the old ID after fixture rekeying.
                    for table, col in (('session_message', 'session_id'), ('session_inbox', 'session_id'), ('instruction_state', 'session_id'), ('event', 'aggregate_id'), ('event_sequence', 'aggregate_id')):
                        db.execute(f'DELETE FROM {table}')
                    add_session(db, 'a', stamp=0)
                    add_session(db, 'newest', stamp=day + 1)
                    if name in {'oldest-window', 'keep-window'}:
                        add_session(db, 'edge', stamp=day)
                prune.prune_sessions(path, **kwargs)
                self.assertEqual(sorted(r[0] for r in snapshot(path)['session_v2']), expected)
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'older', stamp=1)
            db.execute("INSERT INTO instruction_state VALUES('older',0,0,'{\"a\":\"current\"}','{\"a\":\"current\"}')")
            from opencode_db.schema import project_logical_bytes, session_logical_sizes
            target = project_logical_bytes(db, 'new')
            self.assertLess(target, sum(session_logical_sizes(db).values()))
        before = self.path.read_bytes()
        with patch.object(prune, '_open_prune_connection') as writer:
            self.assertEqual(prune.prune_sessions(self.path, target_size=f'{target}B').deleted_sessions, 0)
            writer.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(prune.prune_sessions(self.path, target_size=f'{target-1}B').deleted_sessions, 1)
        self.assertEqual([r[0] for r in snapshot(self.path)['session_v2']], ['s'])
        self.assertEqual(prune.prune_sessions(self.path, target_size='1B').deleted_sessions, 1)

    def test_preview_removable_bytes_equal_real_table_payload_delta(self):
        """Use independent SQL payload totals, not summed overlapping closures."""
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'survivor', 'old')
            db.execute("INSERT INTO instruction_state VALUES('survivor',0,0,'{\"x\":\"current\"}','{\"x\":\"current\"}')")
            db.execute("INSERT INTO kv VALUES('mkchad.instructions-reset:s','10',1,1)")
        def total():
            with closing(sqlite3.connect(self.path)) as db:
                return sum(db.execute('SELECT COALESCE(SUM(' + '+'.join(f'COALESCE(length(CAST("{c[1]}" AS BLOB)),0)' for c in db.execute(f'PRAGMA table_info("{t}")')) + f'),0) FROM "{t}"').fetchone()[0] for t in snapshot(self.path))
        before = total()
        plan = prune.plan_prune(prune.PruneRequest(str(self.path), project_id='new', oldest='1', estimate_size=True))
        result = prune.apply_prune_plan(plan)
        after = total()
        self.assertEqual(result.deleted_logical_bytes, before - after)
        self.assertEqual(plan.preview.projected_logical_bytes_deleted, before - after)
        self.assertEqual(plan.preview.projected_logical_database_bytes_after_prune, after)
        self.assertEqual(result.logical_database_bytes, after)

    def test_survivor_initial_current_and_fork_only_references_keep_blobs(self):
        for holder in ('initial', 'current', 'fork'):
            with self.subTest(holder=holder):
                path = Path(self.temp.name) / (holder + '.db')
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE session_v2 SET project_id='old'")
                    add_session(db, 'victim', stamp=0)
                    add_session(db, 'survivor', 'old')
                    db.execute("INSERT INTO instruction_blob VALUES('shared','\"shared text\"')")
                    db.execute("INSERT INTO instruction_state VALUES('victim',0,0,'{\"x\":\"shared\"}','{\"x\":\"shared\"}')")
                    if holder == 'fork':
                        db.execute("INSERT INTO event VALUES('fork','survivor',100,1,'session.forked.2',?)", (json.dumps({'sessionID': 'survivor', 'parentID': 's', 'boundary': {'type': 'through', 'messageID': 'msg_a'}, 'instructions': {'x': 'shared'}}),))
                    else:
                        initial, current = ('{"x":"shared"}', '{}') if holder == 'initial' else ('{}', '{"x":"shared"}')
                        db.execute("INSERT INTO instruction_state VALUES('survivor',0,0,?,?)", (initial, current))
                prune.prune_sessions(path, project_id='new', oldest='1')
                self.assertIn(('shared', '"shared text"'), snapshot(path)['instruction_blob'])

    def test_parent_fork_event_and_retained_legacy_dependencies_refuse(self):
        for relationship in ('parent', 'fork', 'event', 'deleted-event', 'legacy'):
            with self.subTest(relationship=relationship):
                path = Path(self.temp.name) / (relationship + '.db')
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    add_session(db, 'child', 'old')
                    if relationship == 'parent':
                        db.execute("UPDATE session_v2 SET parent_id='s' WHERE id='child'")
                    elif relationship == 'fork':
                        db.execute("UPDATE session_v2 SET fork_session_id='s',fork_boundary='{\"type\":\"through\",\"messageID\":\"msg_a\"}' WHERE id='child'")
                    elif relationship in {'event', 'deleted-event'}:
                        db.execute("INSERT INTO event VALUES('created','child',1,1,'session.created.1','{\"sessionID\":\"child\",\"parentID\":\"s\"}')")
                        if relationship == 'deleted-event':
                            db.execute("DELETE FROM session_v2 WHERE id='child'")
                            db.execute("INSERT INTO event VALUES('deleted','child',2,1,'session.deleted.2','{\"sessionID\":\"child\"}')")
                    else:
                        db.execute("INSERT INTO session(id,project_id,parent_id,slug,directory,title,version,time_created,time_updated) VALUES('legacy-child','old','s','c','/old','Legacy','1',1,1)")
                before = path.read_bytes()
                with self.assertRaisesRegex(prune.PruneError, 'depends on a selected'):
                    prune.prune_sessions(path, project_id='new', oldest='1')
                self.assertEqual(path.read_bytes(), before)

    def test_unknown_schema_events_and_missing_refs_refuse_before_persistent_dml(self):
        changes = (
            "INSERT INTO migration VALUES('future',1)",
            "UPDATE event SET type='session.instructions.updated.99'",
            "CREATE TABLE future_state(session_id TEXT)",
            "DELETE FROM instruction_blob WHERE hash='history'",
            "UPDATE session_v2 SET parent_id='missing'",
            "UPDATE session_v2 SET workspace_id='missing'",
            "UPDATE event_sequence SET seq=0",
            "UPDATE event SET data='{\"sessionID\":\"wrong\",\"delta\":{}}'",
        )
        for index, change in enumerate(changes):
            with self.subTest(change=change):
                path = Path(self.temp.name) / f'refused{index}.db'
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(change)
                before = path.read_bytes()
                with patch.object(prune, '_open_prune_connection') as writer:
                    with self.assertRaises(prune.PruneError):
                        prune.prune_sessions(path, oldest='1')
                    writer.assert_not_called()
                self.assertEqual(path.read_bytes(), before)

    def test_freshness_binds_reference_state_and_rolls_back_late_failures(self):
        plan = prune.plan_prune(prune.PruneRequest(str(self.path), oldest='1'))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE instruction_blob SET value='\"changed\"' WHERE hash='history'")
        before = self.path.read_bytes()
        statements = []
        open_writer = prune._open_prune_connection
        def writer(path):
            db = open_writer(path)
            db.set_trace_callback(statements.append)
            return db
        with patch.object(prune, '_open_prune_connection', side_effect=writer):
            with self.assertRaisesRegex(prune.PruneError, 'preview is stale'):
                prune.apply_prune_plan(plan)
        self.assertFalse(any(s.lstrip().upper().startswith(('DELETE ', 'INSERT ', 'UPDATE ')) for s in statements))
        self.assertEqual(self.path.read_bytes(), before)
        for failure in (sqlite3.OperationalError('late private failure'), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                plan = prune.plan_prune(prune.PruneRequest(str(self.path), oldest='1'))
                validate = prune._validate_for_prune
                calls = 0
                def late(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    result = validate(*args, **kwargs)
                    if calls == 2:
                        raise failure
                    return result
                with patch.object(prune, '_validate_for_prune', side_effect=late):
                    with self.assertRaises((prune.PruneOperationalError, KeyboardInterrupt)):
                        prune.apply_prune_plan(plan)
                self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(prune.apply_prune_plan(plan).deleted_sessions, 1)

    def test_v2_staged_source_refuses_before_job_allocation(self):
        work = Path(self.temp.name) / 'work'
        work.mkdir(mode=0o700)
        before = self.path.read_bytes()
        code, out, err = self.run_cli('--oldest', '1', '--staged', '--work-dir', str(work), '--yes')
        self.assertEqual(code, EXIT_PRECONDITION_REFUSED)
        self.assertIn('v2 staged prune/catch-up is not supported', err)
        self.assertNotIn('operation:', out)
        self.assertFalse(list(work.rglob('job.json')))
        self.assertEqual(self.path.read_bytes(), before)

    def test_outside_selection_metadata_cascade_and_legacy_part_conflict_refuse(self):
        """Never allow cascades to widen reviewed ownership through retained tables."""
        for mutation in ('metadata', 'legacy-part'):
            with self.subTest(mutation=mutation):
                path = Path(self.temp.name) / (mutation + '.db')
                create_v2_database(path)
                with closing(sqlite3.connect(path)) as db, db:
                    if mutation == 'metadata':
                        db.execute('ALTER TABLE project_directory ADD COLUMN parent_message TEXT REFERENCES session_message(id) ON DELETE CASCADE')
                        db.execute("INSERT INTO project_directory VALUES('old','/old',NULL,NULL,1,'msg_a')")
                    else:
                        db.execute("INSERT INTO session(id,project_id,slug,directory,title,version,time_created,time_updated) VALUES('other','old','o','/old','Other','1',1,1)")
                        db.execute("UPDATE part SET session_id='other'")
                before = path.read_bytes()
                with self.assertRaisesRegex(prune.PruneError, 'foreign key crosses|part ownership'):
                    prune.prune_sessions(path, oldest='1')
                self.assertEqual(path.read_bytes(), before)

    def test_retained_baseline_watermark_and_project_event_tail_are_unchanged(self):
        """Deletion neither reconstructs replay history nor touches shared placement."""
        with closing(sqlite3.connect(self.path)) as db, db:
            add_session(db, 'survivor', 'old')
            db.execute("INSERT INTO session_message VALUES('baseline','survivor','user',50,1,1,'{\"text\":\"baseline\"}')")
            db.execute("INSERT INTO event VALUES('tail','survivor',99,1,'session.usage.recorded.1','{\"sessionID\":\"survivor\"}')")
            db.execute("INSERT INTO event_sequence VALUES('new',100,NULL)")
            db.execute("INSERT INTO event VALUES('project-tail','new',99,1,'worktree.resolved.1','{\"projectID\":\"new\",\"directory\":\"/new\"}')")
        before = snapshot(self.path)
        prune.prune_sessions(self.path, project_id='new', oldest='1')
        after = snapshot(self.path)
        self.assertEqual(after['session_message'], [r for r in before['session_message'] if r[1] == 'survivor'])
        self.assertEqual(after['event_sequence'], [r for r in before['event_sequence'] if r[0] != 's'])
        self.assertEqual(after['event'], [r for r in before['event'] if r[1] != 's'])

    def test_global_inventory_bounds_refuse_and_successful_plan_cannot_delete_twice(self):
        before = self.path.read_bytes()
        with patch.object(prune, '_MAX_PRUNE_CANDIDATES', 1):
            with self.assertRaisesRegex(prune.PruneOperationalError, 'inventory exceeds'):
                prune.plan_prune(prune.PruneRequest(str(self.path), oldest='1'))
        with patch.object(prune, '_MAX_PRUNE_EVIDENCE_BYTES', 10):
            with self.assertRaisesRegex(prune.PruneOperationalError, 'inventory exceeds'):
                prune.plan_prune(prune.PruneRequest(str(self.path), oldest='1'))
        self.assertEqual(self.path.read_bytes(), before)
        plan = prune.plan_prune(prune.PruneRequest(str(self.path), oldest='1'))
        prune.apply_prune_plan(plan)
        after = self.path.read_bytes()
        with self.assertRaisesRegex(prune.PruneError, 'preview is stale'):
            prune.apply_prune_plan(plan)
        self.assertEqual(self.path.read_bytes(), after)

    def test_estimate_deadline_expires_inside_real_parent_fork_closure(self):
        """Stop within ancestor traversal, before finishing even one deep closure."""
        from opencode_db import schema

        with closing(sqlite3.connect(self.path)) as db, db:
            parent, message = 's', 'msg_a'
            for index in range(32):
                sid = f'chain-{index:02}'
                add_session(db, sid)
                if index % 2:
                    db.execute('UPDATE session_v2 SET fork_session_id=?,fork_boundary=? WHERE id=?',
                               (parent, json.dumps({'type': 'through', 'messageID': message}), sid))
                else:
                    db.execute('UPDATE session_v2 SET parent_id=? WHERE id=?', (parent, sid))
                message = f'chain-message-{index:02}'
                db.execute("INSERT INTO session_message VALUES(?,?,'user',0,1,1,'{}')", (message, sid))
                parent = sid
        before = self.path.read_bytes()
        now = 0.0
        visited = []
        completed = []
        expand = schema._expand_closure

        class ObservedDependencies(dict):
            def __getitem__(self, sid):
                nonlocal now
                visited.append(sid)
                if len(visited) == 4:
                    now = 2.0
                return super().__getitem__(sid)

        def observe(selected, dependencies, *args, **kwargs):
            result = expand(selected, ObservedDependencies(dependencies), *args, **kwargs)
            completed.append(result)
            return result

        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            with patch.object(prune.time, 'monotonic', side_effect=lambda: now), patch.object(
                schema, '_expand_closure', side_effect=observe
            ):
                # SQLite progress handling is active too, but closure is pure Python.
                prune._install_prune_deadline(db, 1.0)
                try:
                    with self.assertRaisesRegex(prune.PruneOperationalError, '^prune operation timed out$'):
                        prune.session_logical_sizes(db, session_id=parent, deadline=1.0)
                finally:
                    db.set_progress_handler(None, 0)
            self.assertEqual(now, 2.0, 'expiry must occur during actual ancestor reads')
            self.assertGreaterEqual(len(visited), 4)
            self.assertLessEqual(len(visited), 5, 'must stop promptly after traversal crosses the deadline')
            self.assertEqual(completed, [], 'the expired closure must not finish')
            # The same snapshot remains usable, with exact filters and no deadline.
            self.assertGreater(prune.session_logical_sizes(db, session_id=parent)[parent], 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_estimate_deadline_expires_during_real_event_inventory(self):
        """Cooperate while scanning retained history, before any closure starts."""
        from opencode_db import schema

        with closing(sqlite3.connect(self.path)) as db, db:
            for index in range(20):
                db.execute("INSERT INTO event VALUES(?,'s',?,1,'session.instructions.updated.2',?)",
                           (f'extra-{index}', index + 30, json.dumps({'sessionID': 's', 'delta': {}})))
            db.execute("UPDATE event_sequence SET seq=100 WHERE aggregate_id='s'")
        before = self.path.read_bytes()
        now = 0.0
        fetched = 0

        def clocked_row(cursor, row):
            nonlocal now, fetched
            if tuple(c[0] for c in cursor.description) == ('aggregate_id', 'type', 'data'):
                fetched += 1
                if fetched == 3:
                    now = 2.0
            return row

        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = clocked_row
            db.execute('BEGIN')
            with patch.object(prune.time, 'monotonic', side_effect=lambda: now), patch.object(
                schema, '_expand_closure', wraps=schema._expand_closure
            ) as expand:
                with self.assertRaisesRegex(prune.PruneOperationalError, '^prune operation timed out$'):
                    prune.session_logical_sizes(db, deadline=1.0)
                self.assertEqual(fetched, 3, 'stop when a real inventory row crosses the deadline')
                expand.assert_not_called()
            self.assertGreater(prune.session_logical_sizes(db)['s'], 0)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
