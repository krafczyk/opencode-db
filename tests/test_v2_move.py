"""U36 structured relocation contracts on real SQLite and copied Git trees."""
from contextlib import closing, redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
from opencode_db import cli, move, move_repair
from opencode_db.model import EXIT_PRECONDITION_REFUSED
from opencode_db.schema import directory_binding_key, session_dependencies
from move_test_support import move_fixture, temporary_directory, tree_snapshot
from sqlite_fixtures import create_v2_database


def fixture(root):
    """Return dirty copied siblings and native-layout synthetic migrated state."""
    source, target, legacy = move_fixture(root)
    database = root / 'v2.db'
    create_v2_database(database)
    for family in (source, target):
        for checkout in family.iterdir():
            subprocess.run(['git', '-C', str(checkout), 'remote', 'add', 'origin',
                            'https://example.invalid/project.git'], check=True)
            (checkout / 'marker').write_text('dirty tracked bytes')
            (checkout / 'untracked').write_text('untracked bytes')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE project SET worktree=?,sandboxes=? WHERE id="new"',
                   (str(source / 'main'), json.dumps([str(source / 'sandbox')])))
        db.execute('UPDATE session_v2 SET directory=? WHERE id="s"', (str(source / 'session'),))
        db.execute('INSERT INTO project_directory VALUES("new",?,"root",NULL,1)', (str(source / 'directory'),))
        db.execute('INSERT INTO worktree VALUES("new",?,NULL,1)', (str(source / 'main'),))
        db.execute('INSERT INTO kv VALUES(?,?,1,1)',
                   (directory_binding_key(str(source / 'session'), None),
                    json.dumps({'projectID': 'new', 'root': str(source / 'main')})))
        db.execute('INSERT INTO event_sequence VALUES("new",4,NULL)')
        db.execute('INSERT INTO event VALUES("resolved","new",4,4,"worktree.resolved.1",?)',
                   (json.dumps({'projectID': 'new', 'directory': str(source / 'main'), 'previous': 'old'}),))
        db.execute('INSERT INTO event VALUES("moved","s",12,12,"session.moved.1",?)',
                   (json.dumps({'sessionID': 's', 'projectID': 'new', 'location': {'directory': str(source / 'session')},
                                'directoryControl': {'expectedSource': {'directory': str(source / 'main')},
                                                     'projectID': 'new', 'root': str(source / 'main')}}),))
        db.execute('INSERT INTO session_message VALUES("notice","s","location-switched",3,1,1,?)',
                   (json.dumps({'location': {'directory': str(source / 'session')}, 'projectID': 'new',
                                'previous': {'location': {'directory': str(source / 'main')}, 'projectID': 'new'},
                                'metadata': {'opaque': str(source / 'main')}, 'time': {'created': 1}}),))
        db.execute('UPDATE session_message SET data=? WHERE id="msg_u"',
                   (json.dumps({'text': str(source / 'main'), 'time': {'created': 1}}),))
    return source, target, database


def snapshot(database):
    """Read complete fixture rows in stable order, including protected sentinels."""
    with closing(sqlite3.connect(database)) as db:
        return {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def recontaminate(database, source, target):
    """Model explicit old-family registration and placement after a completed move."""
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE project SET sandboxes=? WHERE id="new"',
                   (json.dumps([str(target / 'sandbox'), str(source / 'main')]),))
        db.execute('INSERT INTO worktree VALUES("new",?,NULL,2)', (str(source / 'main'),))
        db.execute('INSERT INTO project_directory VALUES("new",?,"root",NULL,2)', (str(source / 'directory'),))
        db.execute('UPDATE session_v2 SET directory=? WHERE id="s"', (str(source / 'session'),))
        db.execute('INSERT INTO kv VALUES(?,?,2,2)',
                   (directory_binding_key(str(source / 'session'), None),
                    json.dumps({'projectID': 'new', 'root': str(source / 'main')})))


def foreign_session(database):
    """Add a current foreign-owned session with a reserved, unarchived baseline."""
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES("foreign","old","foreign","/old","2",1,1)')
        db.execute('INSERT INTO event_sequence VALUES("foreign",12,NULL)')


def foreign_control(database, table, source, *, project_id='new', kind='move'):
    """Queue one declared control without manufacturing an archived enqueue event."""
    payload = {'projectID': project_id, 'location': {'directory': str(source / 'sandbox')},
               'subpath': 'new'}
    if kind == 'synthetic':
        payload = {'text': str(source / 'main'),
                   'metadata': {'projectID': 'new', 'location': {'directory': str(source / 'sandbox')}}}
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f'INSERT INTO {table} VALUES("foreign_control","foreign",?, ?,"queue",10,10)',
                   (kind, json.dumps(payload)))


class V2MoveTests(unittest.TestCase):
    """Preserve identity/history while atomically changing only declared locations."""

    def test_move_preserves_dirty_trees_baseline_blobs_and_unrelated_state(self):
        with temporary_directory() as root:
            source, target, database = fixture(root)
            before = snapshot(database)
            trees = tree_snapshot(source), tree_snapshot(target)
            reviewed = move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main')))
            self.assertEqual(snapshot(database), before)
            move.apply_sibling_move(reviewed)
            after = snapshot(database)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute('SELECT directory FROM session_v2').fetchone(), (str(target / 'session'),))
                self.assertEqual(db.execute('SELECT directory FROM worktree').fetchone(), (str(target / 'main'),))
                key, value = db.execute('SELECT key,value FROM kv WHERE key LIKE "mkchad.directory:%"').fetchone()
                self.assertEqual(key, directory_binding_key(str(target / 'session'), None))
                self.assertEqual(json.loads(value), {'projectID': 'new', 'root': str(target / 'main')})
                data = json.loads(db.execute('SELECT data FROM event WHERE id="moved"').fetchone()[0])
                self.assertEqual(data['directoryControl']['expectedSource']['directory'], str(target / 'main'))
                self.assertEqual(data['directoryControl']['root'], str(target / 'main'))
                notice = json.loads(db.execute('SELECT data FROM session_message WHERE id="notice"').fetchone()[0])
                self.assertEqual(notice['previous']['location']['directory'], str(target / 'main'))
                self.assertEqual(notice['metadata']['opaque'], str(source / 'main'))
                session_dependencies(db, frozenset({'s'}))
            for table in ('session', 'message', 'part', 'instruction_blob', 'instruction_state', 'credential', 'event_sequence', 'session_inbox'):
                self.assertEqual(before[table], after[table], table)
            self.assertEqual(before['session_message'][:3], after['session_message'][:3])
            self.assertEqual(before['project'][0], after['project'][0])
            self.assertEqual(trees, (tree_snapshot(source), tree_snapshot(target)))

    def test_repair_after_registration_preserves_exact_scope(self):
        with temporary_directory() as root:
            source, target, database = fixture(root)
            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
            recontaminate(database, source, target)
            before = snapshot(database)
            reviewed = move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
            move_repair.apply_move_repair(reviewed)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM worktree').fetchone(), (1,))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM project_directory').fetchone(), (1,))
                self.assertEqual(db.execute('SELECT directory FROM session_v2').fetchone(), (str(target / 'session'),))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM kv WHERE key LIKE "mkchad.directory:%"').fetchone(), (1,))
            for table in ('instruction_blob', 'instruction_state', 'event', 'event_sequence', 'session', 'credential'):
                self.assertEqual(before[table], snapshot(database)[table], table)

    def test_public_cli_move_and_repair_keep_preview_and_confirmation(self):
        with temporary_directory() as root:
            source, target, database = fixture(root)
            base = ['--project-id', 'new', '--target-project-dir', str(target / 'main'), '--db', str(database)]
            before = snapshot(database)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(['mv', *base]), EXIT_PRECONDITION_REFUSED)
            self.assertEqual(before, snapshot(database))
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(['mv', *base, '--yes']), 0)
            self.assertIn('session_v2.directory=1', out.getvalue())
            self.assertIn('move committed', out.getvalue())
            recontaminate(database, source, target)
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(['repair-move', *base, '--source-project-dir', str(source / 'main'), '--yes']), 0)
            self.assertIn('action=drop', out.getvalue())
            self.assertIn('move repair committed', out.getvalue())

    def assert_refuses_without_dml(self, database, operation, *, message=None):
        """Prove a public refusal precedes persistent DML and preserves all rows/bytes."""
        before, contents = snapshot(database), database.read_bytes()
        writes = []
        connect = sqlite3.connect
        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            def authorize(action, table, column, name, trigger):
                if name == 'main' and action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE}:
                    writes.append((action, table))
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        refusal = self.assertRaisesRegex(move.MoveError, message) if message else self.assertRaises(move.MoveError)
        with patch('sqlite3.connect', side_effect=traced), refusal:
            operation()
        self.assertEqual(writes, [])
        self.assertEqual(snapshot(database), before)
        self.assertEqual(database.read_bytes(), contents)

    def test_non_fk_failures_and_ambiguous_mapping_refuse_before_dml(self):
        cases = (
            "DELETE FROM instruction_blob WHERE hash='history'",
            "DELETE FROM worktree",
            "UPDATE session_v2 SET workspace_id='missing'",
            "UPDATE session_v2 SET parent_id='missing'",
            "UPDATE event_sequence SET seq=1 WHERE aggregate_id='s'",
            "ALTER TABLE worktree ADD COLUMN unknown_location TEXT",
            "CREATE UNIQUE INDEX json_ref ON event(data)",
            "UPDATE event SET data=json_set(data,'$.location.directory','/third/nested') WHERE id='moved'",
            "UPDATE event SET data=json_set(data,'$.projectID','old') WHERE id='moved'",
            "UPDATE kv SET value=json_set(value,'$.projectID','old') WHERE key LIKE 'mkchad.directory:%'",
            "INSERT INTO workspace VALUES('bound','provider','{\"directory\":\"/opaque\"}',1,1); UPDATE session_v2 SET workspace_id='bound'",
        )
        for sql in cases:
            with self.subTest(sql=sql), temporary_directory() as root:
                source, target, database = fixture(root)
                with closing(sqlite3.connect(database)) as db, db:
                    db.executescript(sql)
                self.assert_refuses_without_dml(database, lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))

    def test_move_and_repair_freshness_bind_non_fk_dependencies_and_git(self):
        changes = (
            "UPDATE instruction_blob SET value='\"changed\"' WHERE hash='history'",
            "UPDATE instruction_state SET epoch_start=9",
            "UPDATE event_sequence SET owner_id='changed' WHERE aggregate_id='s'",
            "UPDATE kv SET time_updated=7 WHERE key LIKE 'mkchad.directory:%'",
            "UPDATE worktree SET strategy='changed'",
            "UPDATE session_v2 SET title='changed' WHERE id='s'",
        )
        for repair in (False, True):
            for sql in (*changes, 'git'):
                with self.subTest(repair=repair, sql=sql), temporary_directory() as root:
                    source, target, database = fixture(root)
                    if repair:
                        move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                        recontaminate(database, source, target)
                        reviewed = move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
                        apply = lambda: move_repair.apply_move_repair(reviewed)
                    else:
                        reviewed = move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main')))
                        apply = lambda: move.apply_sibling_move(reviewed)
                    if sql == 'git':
                        subprocess.run(['git', '-C', str(target / 'main'), 'checkout', '--detach'], check=True, capture_output=True)
                    else:
                        with closing(sqlite3.connect(database)) as db, db:
                            db.execute(sql)
                    self.assert_refuses_without_dml(database, apply)

    def test_late_failure_and_interruption_roll_back_then_recover(self):
        for repair in (False, True):
            for failure in (move.MoveOperationalError('injected late failure'), KeyboardInterrupt()):
                with self.subTest(repair=repair, failure=type(failure).__name__), temporary_directory() as root:
                    source, target, database = fixture(root)
                    if repair:
                        move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                        recontaminate(database, source, target)
                        reviewed = move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
                        apply = lambda: move_repair.apply_move_repair(reviewed)
                    else:
                        reviewed = move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main')))
                        apply = lambda: move.apply_sibling_move(reviewed)
                    before, contents = snapshot(database), database.read_bytes()
                    trees = tree_snapshot(source), tree_snapshot(target)
                    def interrupt(group):
                        if group == 'pre_commit':
                            raise failure
                    with patch.object(move, '_after_move_update_group', side_effect=interrupt), self.assertRaises(type(failure)):
                        apply()
                    self.assertEqual(snapshot(database), before)
                    self.assertEqual(database.read_bytes(), contents)
                    self.assertEqual((tree_snapshot(source), tree_snapshot(target)), trees)
                    apply()
                    self.assert_refuses_without_dml(database, apply)

    def test_target_collision_and_repair_conflicting_twins_refuse(self):
        for kind in ('project', 'binding', 'worktree'):
            with self.subTest(kind=kind), temporary_directory() as root:
                source, target, database = fixture(root)
                with closing(sqlite3.connect(database)) as db, db:
                    if kind == 'project':
                        db.execute('UPDATE project SET worktree=? WHERE id="old"', (str(target / 'main'),))
                    elif kind == 'worktree':
                        db.execute('INSERT INTO worktree VALUES("new",?,NULL,1)', (str(target / 'main'),))
                    else:
                        db.execute('INSERT INTO kv VALUES(?,?,1,1)', (directory_binding_key(str(target / 'session'), None), json.dumps({'projectID': 'old', 'root': '/old'})))
                self.assert_refuses_without_dml(database, lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
        for kind in ('worktree', 'binding'):
            with self.subTest(repair_conflict=kind), temporary_directory() as root:
                source, target, database = fixture(root)
                move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                recontaminate(database, source, target)
                with closing(sqlite3.connect(database)) as db, db:
                    if kind == 'worktree':
                        db.execute('UPDATE worktree SET strategy="other" WHERE directory=?', (str(source / 'main'),))
                    else:
                        db.execute('UPDATE kv SET value=? WHERE key=?', (json.dumps({'projectID': 'new', 'root': str(target / 'main')}), directory_binding_key(str(source / 'session'), None)))
                        db.execute('UPDATE kv SET value=? WHERE key=?', (json.dumps({'projectID': 'new', 'root': str(target / 'sandbox')}), directory_binding_key(str(target / 'session'), None)))
                        db.execute('INSERT INTO worktree VALUES("new",?,NULL,1)', (str(target / 'sandbox'),))
                self.assert_refuses_without_dml(database, lambda: move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main'))))

    def test_null_bound_workspace_and_pending_structured_moves(self):
        with temporary_directory() as root:
            source, target, database = fixture(root)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('INSERT INTO workspace VALUES("ws","provider",NULL,1,1)')
                db.execute('UPDATE session_v2 SET workspace_id="ws"')
                payload = {'projectID': 'new', 'location': {'directory': str(source / 'sandbox'), 'workspaceID': 'ws'}, 'subpath': 'relative'}
                db.execute('INSERT INTO session_inbox VALUES("pending_move","s","move",?,"queue",10,10)', (json.dumps(payload),))
                db.execute('INSERT INTO session_pending VALUES("old_move","s","move",?,"queue",7,7)', (json.dumps(payload),))
                db.execute('INSERT INTO event VALUES("enqueue","s",10,10,"session.inbox.enqueued.1",?)',
                           (json.dumps({'sessionID': 's', 'inboxID': 'pending_move', 'item': {'type': 'move', 'payload': payload, 'delivery': 'queue'}}),))
            before = snapshot(database)
            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
            with closing(sqlite3.connect(database)) as db:
                for table, column in (('session_inbox', 'payload'), ('session_pending', 'data')):
                    value = json.loads(db.execute(f'SELECT {column} FROM {table} WHERE type="move"').fetchone()[0])
                    self.assertEqual(value['location']['directory'], str(target / 'sandbox'))
                    self.assertEqual(value['location']['workspaceID'], 'ws')
                    self.assertEqual(value['subpath'], 'relative')
            self.assertEqual(before['workspace'], snapshot(database)['workspace'])

    def test_foreign_pending_move_without_event_refuses_move_and_repair(self):
        """Refuse inbound foreign controls at preview, preserving DB and dirty trees."""
        for repair in (False, True):
            for table in ('session_inbox', 'session_pending'):
                with self.subTest(repair=repair, table=table), temporary_directory() as root:
                    source, target, database = fixture(root)
                    if repair:
                        move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                        recontaminate(database, source, target)
                    foreign_session(database)
                    foreign_control(database, table, source)
                    with closing(sqlite3.connect(database)) as db:
                        session_dependencies(db, frozenset({'s', 'foreign'}))
                        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                        self.assertEqual(db.execute('SELECT * FROM event WHERE aggregate_id="foreign"').fetchall(), [])
                    before, contents = snapshot(database), database.read_bytes()
                    trees = tree_snapshot(source), tree_snapshot(target)
                    # Check preservation even on the expected pre-fix missing refusal.
                    try:
                        if repair:
                            operation = lambda: move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
                        else:
                            operation = lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main')))
                        self.assert_refuses_without_dml(database, operation, message='foreign pending move')
                    finally:
                        self.assertEqual(snapshot(database), before)
                        self.assertEqual(database.read_bytes(), contents)
                        self.assertEqual((tree_snapshot(source), tree_snapshot(target)), trees)

    def test_foreign_pending_controls_inserted_after_preview_refuse_before_dml(self):
        """Recapture inbound moves and bind even unrelated move observations to freshness."""
        for repair in (False, True):
            for table in ('session_inbox', 'session_pending'):
                for project_id in ('new', 'old'):
                    with self.subTest(repair=repair, table=table, project_id=project_id), temporary_directory() as root:
                        source, target, database = fixture(root)
                        if repair:
                            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                            recontaminate(database, source, target)
                        foreign_session(database)
                        if repair:
                            reviewed = move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
                            operation = lambda: move_repair.apply_move_repair(reviewed)
                        else:
                            reviewed = move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main')))
                            operation = lambda: move.apply_sibling_move(reviewed)
                        foreign_control(database, table, source, project_id=project_id)
                        trees = tree_snapshot(source), tree_snapshot(target)
                        self.assert_refuses_without_dml(database, operation,
                                                        message='foreign pending move' if project_id == 'new' else 'preview is stale')
                        self.assertEqual((tree_snapshot(source), tree_snapshot(target)), trees)

    def test_foreign_move_payloads_remain_bounded_and_malformed_moves_refuse(self):
        """Apply the existing structured JSON bound only to declared foreign move controls."""
        for table, column in (('session_inbox', 'payload'), ('session_pending', 'data')):
            for value, message in (('{', 'structured JSON is malformed'),
                                   (json.dumps({'projectID': 'old', 'metadata': 'x' * 2048}), 'structured JSON limit')):
                with self.subTest(table=table, message=message), temporary_directory() as root:
                    source, target, database = fixture(root)
                    foreign_session(database)
                    foreign_control(database, table, source, project_id='old')
                    with closing(sqlite3.connect(database)) as db, db:
                        db.execute(f'UPDATE {table} SET {column}=? WHERE id="foreign_control"', (value,))
                    with patch.object(move, 'MAX_SANDBOX_BYTES', 1024):
                        self.assert_refuses_without_dml(database, lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))), message=message)

    def test_foreign_controls_only_declared_move_destination_is_authority(self):
        """Preserve unrelated moves and non-move payloads containing selected-ID/path strings."""
        for repair in (False, True):
            for table in ('session_inbox', 'session_pending'):
                for kind, project_id in (('move', 'old'), ('synthetic', 'new')):
                    with self.subTest(repair=repair, table=table, kind=kind), temporary_directory() as root:
                        source, target, database = fixture(root)
                        if repair:
                            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                            recontaminate(database, source, target)
                        foreign_session(database)
                        foreign_control(database, table, source, project_id=project_id, kind=kind)
                        before = snapshot(database)
                        trees = tree_snapshot(source), tree_snapshot(target)
                        if repair:
                            move_repair.apply_move_repair(move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main'))))
                        else:
                            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                        after = snapshot(database)
                        for name in ('session_inbox', 'session_pending', 'event_sequence', 'instruction_blob', 'credential'):
                            self.assertEqual(before[name], after[name], name)
                        self.assertEqual(before['session_v2'][-1], after['session_v2'][-1])
                        self.assertEqual((tree_snapshot(source), tree_snapshot(target)), trees)

    def test_baseline_without_retained_tail_never_manufactures_events(self):
        with temporary_directory() as root:
            source, target, database = fixture(root)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('DELETE FROM event')
            before = snapshot(database)
            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
            after = snapshot(database)
            self.assertEqual(after['event'], [])
            self.assertEqual(before['event_sequence'], after['event_sequence'])
            self.assertEqual(before['session_message'][:3], after['session_message'][:3])
            self.assertEqual(before['instruction_blob'], after['instruction_blob'])

    def test_v2_capture_bounds_refuse_without_mutation(self):
        for constant, limit in (('MAX_CAPTURE_BYTES', 1), ('MAX_SELECTED_ROWS', 1), ('MAX_LOCATIONS', 1)):
            with self.subTest(constant=constant), temporary_directory() as root:
                source, target, database = fixture(root)
                with patch.object(move, constant, limit):
                    self.assert_refuses_without_dml(database, lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))

    def test_v2_help_names_supported_and_refused_mapping(self):
        for command, expected in (('mv', 'Provider-bound workspace relocation'), ('repair-move', 'registration/binding twins')):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([command, '--help']), 0)
            self.assertIn('current-v2', output.getvalue())
            self.assertIn(expected, output.getvalue())

    def test_shared_source_binding_and_unknown_mutation_keys_refuse(self):
        for case in ('shared', 'missing_pk'):
            with self.subTest(case=case), temporary_directory() as root:
                source, target, database = fixture(root)
                with closing(sqlite3.connect(database)) as db, db:
                    if case == 'shared':
                        db.execute('INSERT INTO session_v2(id,project_id,slug,directory,version,time_created,time_updated) VALUES("other","old","o",?,"2",1,1)', (str(source / 'session'),))
                    else:
                        db.executescript('ALTER TABLE kv RENAME TO old_kv; CREATE TABLE kv(key text,value text NOT NULL,time_created integer NOT NULL,time_updated integer NOT NULL); INSERT INTO kv SELECT * FROM old_kv; DROP TABLE old_kv;')
                self.assert_refuses_without_dml(database, lambda: move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))

    def test_repair_rebases_both_binding_roots_before_twin_comparison(self):
        """Re-registration can contaminate a target binding root as well as its twin."""
        with temporary_directory() as root:
            source, target, database = fixture(root)
            move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
            recontaminate(database, source, target)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('UPDATE kv SET value=? WHERE key=?', (json.dumps({'projectID': 'new', 'root': str(source / 'main')}), directory_binding_key(str(target / 'session'), None)))
            reviewed = move_repair.plan_move_repair(move_repair.MoveRepairRequest(database, 'new', str(source / 'main'), str(target / 'main')))
            move_repair.apply_move_repair(reviewed)
            with closing(sqlite3.connect(database)) as db:
                rows = db.execute('SELECT value FROM kv WHERE key LIKE "mkchad.directory:%"').fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(json.loads(rows[0][0]), {'projectID': 'new', 'root': str(target / 'main')})

    def test_source_backed_optional_tail_sequence_fence_keeps_moved_baseline(self):
        """SQLite characterization of pinned Bus fence/Moved projection, not native execution."""
        for persist in (False, True):
            with self.subTest(persist=persist), temporary_directory() as root:
                source, target, database = fixture(root)
                move.apply_sibling_move(move.plan_sibling_move(move.MoveRequest(database, 'new', str(target / 'main'))))
                baseline = snapshot(database)
                with closing(sqlite3.connect(database)) as db, db:
                    retained = json.loads(db.execute('SELECT data FROM event WHERE id="moved"').fetchone()[0])
                    latest = db.execute('SELECT seq FROM event_sequence WHERE aggregate_id="s"').fetchone()[0]
                    # Bus.commitDurableEvent ignores retained seq <= watermark.
                    def deliver(seq):
                        current = db.execute('SELECT seq FROM event_sequence WHERE aggregate_id="s"').fetchone()[0]
                        if seq <= current:
                            return
                        self.assertEqual(seq, current + 1)
                        db.execute('UPDATE event_sequence SET seq=? WHERE aggregate_id="s"', (seq,))
                        if persist:
                            db.execute('INSERT INTO event VALUES("later","s",?,20,"session.moved.1",?)', (seq, json.dumps(retained)))
                        # Narrow SessionProjector.Moved placement + location notice seam.
                        db.execute('UPDATE session_v2 SET directory=?,project_id=? WHERE id="s"', (retained['location']['directory'], retained['projectID']))
                        db.execute('INSERT INTO session_message VALUES("later_notice","s","location-switched",?,20,20,?)', (seq, json.dumps({'location': retained['location']})))
                    deliver(latest)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM session_message').fetchone()[0], len(baseline['session_message']))
                    deliver(latest + 1)
                    deliver(latest + 1)
                    self.assertEqual(db.execute('SELECT directory FROM session_v2').fetchone(), (str(target / 'session'),))
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM session_message').fetchone()[0], len(baseline['session_message']) + 1)
                after = snapshot(database)
                self.assertEqual(baseline['session_message'], after['session_message'][:-1])
                self.assertEqual(baseline['instruction_blob'], after['instruction_blob'])
