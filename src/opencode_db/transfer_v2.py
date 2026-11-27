"""Current-v2 placement-preserving transfer, called only by the public transfer API.

Archives hold a projected snapshot, its reserved watermarks and optional retained
events; import never replays history or infers runtime archival settings. Shared
schema inventory supplies dependency selectors, while this module separately
owns closed archives, destination compatibility, conflicts and atomic writes.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .schema import (
    SessionDependencies, detect_schema, directory_binding_key,
    session_dependencies, validate_legacy_part_ownership,
)
from . import transfer as common

_VERSION = 2
_MODE = "projection-watermark-optional-tail"
_META_COLUMNS = ("schema_version", "export_dir", "source_project_id", "source_directory",
                 "source_family", "source_versions", "state_mode")
_SHARED = {"instruction_blob": "hash", "workspace": "id", "kv": "key"}
_BASE_TABLES = {"project", "migration", "worktree", *_SHARED}


def prepare_export(db: sqlite3.Connection, directory: Path) -> tuple[str, SessionDependencies]:
    """Validate a v2 source snapshot and return its project and closure selectors.

    ``db`` is in the public caller's read transaction; ``directory`` is canonical.
    Raises SchemaError/TransferError for unknown or incomplete ownership, missing
    ancestors or incompatible legacy references. Reads only SQL/metadata, writes
    nothing and returns no private row data. This grants no mutation authority.
    """
    schema = detect_schema(db)
    if schema.family != "v2":
        raise common.TransferError("archive and database schema families are incompatible")
    matches = common._session_directory_matches(db, directory, session_table="session_v2")
    project, _ = common._resolve_project(db, directory, matches, session_table="session_v2")
    return project, _selection(db, schema, project, matches)


def _selection(db, schema, project, matches):
    roots = common._export_session_ids(db, project, matches, session_table="session_v2")
    selection = session_dependencies(db, frozenset(roots))
    if "session" in schema.tables:
        columns = common._columns(db, "session")
        if "parent_id" in columns:
            parent_index = columns.index("parent_id")
            legacy_parents = {row[0]: row[parent_index] for row in _selected_rows(db, "session", "id", selection.session_ids)}
            for parent in legacy_parents.values():
                if parent is not None and parent not in legacy_parents:
                    raise common.TransferError("retained legacy session parent is outside transfer scope")
    return selection


def _selected_rows(db, table, selector, keys):
    values = sorted(keys)
    for start in range(0, len(values), common._COPY_BATCH_SIZE):
        batch = values[start:start + common._COPY_BATCH_SIZE]
        cursor = db.execute(f'SELECT * FROM {common._quote(table)} WHERE {common._quote(selector)} IN ({",".join("?" for _ in batch)})', batch)
        while rows := cursor.fetchmany(common._COPY_BATCH_SIZE):
            yield from rows


def _selectors(db, selection):
    schema = detect_schema(db)
    selectors = {table: (column, selection.session_ids) for table, column in schema.owned}
    aggregates = selection.session_ids | selection.project_aggregates
    for table in ("event_sequence", "event"):
        selectors[table] = ("aggregate_id", aggregates)
    selectors["instruction_blob"] = ("hash", selection.blob_hashes)
    selectors["workspace"] = ("id", selection.workspace_ids)
    kv = set(selection.kv_keys)
    if db.execute("SELECT 1 FROM kv WHERE key='migration.v1-v2'").fetchone():
        kv.add("migration.v1-v2")
    selectors["kv"] = ("key", frozenset(kv))
    return selectors


def _projects_and_worktrees(db, selection, project):
    projects = {project, *selection.project_aggregates}
    locations = set()
    for sid in sorted(selection.session_ids):
        project, directory = db.execute("SELECT project_id,directory FROM session_v2 WHERE id=?", (sid,)).fetchone()
        projects.add(project)
        locations.add((project, directory))
    if "session" in common._table_names(db):
        columns = common._columns(db, "session")
        for row in _selected_rows(db, "session", "id", selection.session_ids):
            projects.add(row[columns.index("project_id")])
    for key in sorted(selection.kv_keys):
        if key.startswith("mkchad.directory:"):
            value = json.loads(db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()[0])
            projects.add(value["projectID"])
            locations.add((value["projectID"], value["root"]))
    return frozenset(projects), frozenset(locations)


def _worktree_rows(db, locations):
    for project, directory in sorted(locations):
        yield from db.execute("SELECT * FROM worktree WHERE project_id=? AND directory=?", (project, directory))


def _versions(db):
    return json.dumps(sorted(row[0] for row in db.execute("SELECT id FROM migration")), separators=(",", ":"))


def write_archive(
    source: sqlite3.Connection, path: Path, export_dir: Path, directory: Path,
    project: str, selection: SessionDependencies,
) -> None:
    """Write a private temporary v2 archive from an already validated snapshot.

    Paths and immutable closure selectors come from the public export boundary.
    Copies exact session/shared scalar values plus minimal Project identity and
    migration metadata; global credentials/configuration are excluded. Validates
    the resulting closed archive before committing. Raises SchemaError,
    TransferError or SQLite errors on failure; publication remains caller-owned.
    """
    selectors = _selectors(source, selection)
    projects, locations = _projects_and_worktrees(source, selection, project)
    definitions = common._table_names(source)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)) as archive:
        archive.execute(f'CREATE TABLE {common._quote(common.ARCHIVE_METADATA_TABLE)} (schema_version INTEGER NOT NULL,export_dir TEXT NOT NULL,source_project_id TEXT NOT NULL,source_directory TEXT NOT NULL,source_family TEXT NOT NULL,source_versions TEXT NOT NULL,state_mode TEXT NOT NULL)')
        archive.execute(f'INSERT INTO {common._quote(common.ARCHIVE_METADATA_TABLE)} VALUES(?,?,?,?,?,?,?)', (_VERSION, str(export_dir), project, str(directory), "v2", _versions(source), _MODE))
        # Only identity/worktree are transfer dependencies; project commands,
        # arbitrary configuration and dormant registrations are not archive data.
        archive.execute("CREATE TABLE project(id TEXT PRIMARY KEY,worktree TEXT NOT NULL)")
        for project_id in sorted(projects):
            row = source.execute("SELECT id,worktree FROM project WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise common.TransferError("database project dependency is missing")
            archive.execute("INSERT INTO project VALUES(?,?)", row)
        for table in (*selectors, "worktree", "migration"):
            archive.execute(definitions[table])
            if table in selectors:
                selector, keys = selectors[table]
                rows = _selected_rows(source, table, selector, keys)
            elif table == "worktree":
                rows = _worktree_rows(source, locations)
            else:
                rows = source.execute("SELECT * FROM migration")
            for row in rows:
                common._insert_rows(archive, table, [row])
        _read_archive(archive)
        archive.commit()


def _read_archive(archive):
    schema = detect_schema(archive)
    required = set(dict(schema.owned)) | _BASE_TABLES | {common.ARCHIVE_METADATA_TABLE}
    if schema.family != "v2" or set(common._table_names(archive)) != required:
        raise common.TransferError("archive schema is invalid")
    common._validate_database(archive)
    for kind, definition in archive.execute("SELECT type,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"):
        if kind not in {"table", "index"} or kind == "index" and definition is not None:
            raise common.TransferError("archive schema is invalid")
    if common._columns(archive, "project") != ("id", "worktree") or common._columns(archive, common.ARCHIVE_METADATA_TABLE) != _META_COLUMNS:
        raise common.TransferError("archive schema is invalid")
    metadata = archive.execute(f'SELECT * FROM {common._quote(common.ARCHIVE_METADATA_TABLE)}').fetchall()
    if len(metadata) != 1:
        raise common.TransferError("archive metadata is invalid")
    version, export_dir, project, directory, family, versions, mode = metadata[0]
    if (type(version) is not int or version != _VERSION or family != "v2" or mode != _MODE
            or not all(isinstance(v, str) and v for v in (project, export_dir, directory))
            or not Path(export_dir).is_absolute() or not Path(directory).is_absolute()
            or versions != _versions(archive)):
        raise common.TransferError("archive family or version metadata is invalid")
    if archive.execute("SELECT 1 FROM project WHERE id=?", (project,)).fetchone() is None:
        raise common.TransferError("archive project selection is invalid")
    matches = common._session_directory_matches(archive, Path(directory), session_table="session_v2")
    selection = _selection(archive, schema, project, matches)
    selectors = _selectors(archive, selection)
    projects, locations = _projects_and_worktrees(archive, selection, project)
    for table, (selector, keys) in selectors.items():
        selected = sum(1 for _ in _selected_rows(archive, table, selector, keys))
        if selected != archive.execute(f'SELECT COUNT(*) FROM {common._quote(table)}').fetchone()[0]:
            raise common.TransferError("archive contains rows outside dependency scope")
        if table in _SHARED:
            _shared_rows(archive, table, selector, keys)
    if projects != frozenset(row[0] for row in archive.execute("SELECT id FROM project")):
        raise common.TransferError("archive contains unrelated projects")
    if sum(1 for _ in _worktree_rows(archive, locations)) != archive.execute("SELECT COUNT(*) FROM worktree").fetchone()[0]:
        raise common.TransferError("archive contains unrelated worktree state")
    return project, Path(directory), selection, selectors


def _shared_rows(db, table, selector, keys):
    rows = {}
    index = common._columns(db, table).index(selector)
    for row in _selected_rows(db, table, selector, keys):
        key = row[index]
        if key in rows:
            raise common.TransferError("shared dependency key conflict")
        rows[key] = row
    return rows


def _preflight(archive, target, selection, selectors):
    source_schema, target_schema = detect_schema(archive), detect_schema(target)
    validate_legacy_part_ownership(target)
    if target_schema.family != "v2":
        raise common.TransferError("archive and database schema families are incompatible")
    if dict(source_schema.owned) != dict(target_schema.owned) or _versions(target) != _versions(archive):
        raise common.TransferError("destination schema version is incompatible")
    for table in set(selectors) | {"worktree", "migration"}:
        if common._table_signature(target, table) != common._table_signature(archive, table):
            raise common.TransferError("destination session schema is incompatible")
    for project_id, worktree in archive.execute("SELECT id,worktree FROM project"):
        row = target.execute("SELECT worktree FROM project WHERE id=?", (project_id,)).fetchone()
        if row is None or row[0] != worktree:
            raise common.TransferError("destination project placement dependency is incompatible")
    # The current identity outranks stale retained legacy Project/placement.
    for sid in sorted(selection.session_ids):
        source = archive.execute("SELECT project_id,directory,workspace_id FROM session_v2 WHERE id=?", (sid,)).fetchone()
        existing = target.execute("SELECT project_id,directory,workspace_id FROM session_v2 WHERE id=?", (sid,)).fetchone()
        if existing is not None and existing[0] != source[0]:
            raise common.TransferError("imported session ID belongs to another project")
        if existing is not None and existing != source:
            raise common.TransferError("imported session placement conflicts with destination")
        if existing is None and "session" in target_schema.tables:
            old = target.execute("SELECT project_id,directory FROM session WHERE id=?", (sid,)).fetchone()
            stored = archive.execute("SELECT project_id,directory FROM session WHERE id=?", (sid,)).fetchone()
            if old is not None and old != stored:
                raise common.TransferError("imported legacy session ID belongs to another project")
    if "session" in source_schema.tables and archive.execute("SELECT 1 FROM session LIMIT 1").fetchone():
        marker = target.execute("SELECT value FROM kv WHERE key='migration.v1-v2'").fetchone()
        if marker is None or json.loads(marker[0]) != {"phase": "completed"}:
            raise common.TransferError("destination migration completion dependency is missing")
    binding_keys = {directory_binding_key(directory, workspace)
                    for directory, workspace in archive.execute("SELECT directory,workspace_id FROM session_v2")}
    for key in sorted(binding_keys - selectors["kv"][1]):
        if target.execute("SELECT 1 FROM kv WHERE key=?", (key,)).fetchone():
            raise common.TransferError("destination-only directory binding conflicts with source placement")
    additions = {}
    for table, selector in _SHARED.items():
        keys = selectors[table][1] - ({"migration.v1-v2"} if table == "kv" else set())
        incoming = _shared_rows(archive, table, selector, keys)
        existing = _shared_rows(target, table, selector, keys)
        additions[table] = []
        for key, row in incoming.items():
            # A reset cutoff belongs to the replaced session, unlike a shared
            # exact-location binding, workspace or content-addressed blob.
            if table == "kv" and key.startswith("mkchad.instructions-reset:"):
                additions[table].append(row)
            elif key in existing:
                if existing[key] != row:
                    raise common.TransferError("shared dependency key conflict")
            else:
                additions[table].append(row)
    additions["worktree"] = []
    for row in archive.execute("SELECT * FROM worktree"):
        existing = target.execute("SELECT * FROM worktree WHERE project_id=? AND directory=?", row[:2]).fetchone()
        if existing is None:
            additions["worktree"].append(row)
        elif existing != row:
            raise common.TransferError("shared worktree dependency conflict")
    additions["event_sequence"], additions["event"] = [], []
    for aggregate in sorted(selection.project_aggregates):
        for table in ("event_sequence", "event"):
            incoming = list(_selected_rows(archive, table, "aggregate_id", {aggregate}))
            existing = list(_selected_rows(target, table, "aggregate_id", {aggregate}))
            if existing and sorted(existing) != sorted(incoming):
                raise common.TransferError("shared project event dependency conflict")
            if not existing:
                additions[table].extend(incoming)
    return additions


def import_archive(archive: sqlite3.Connection, target_path: Path, directory: Path) -> common.ImportOutcome:
    """Atomically import a closed v2 snapshot into a placement-compatible target.

    ``archive`` is a caller-owned read snapshot; ``target_path`` already names an
    existing file and ``directory`` is canonical. Validates source/family/version,
    exact closure and destination conflicts before persistent writes, then replaces
    only closure-owned rows in one immediate/deferred-FK transaction. Legacy part
    ownership is checked before cascades. Shared rows must agree or be absent;
    an archived location without a binding must also be unbound in the target.
    Projects/credentials/global configuration never change. Raises TransferError,
    SchemaError or SQLite errors with rollback;
    returns the target project/count after commit. No migration or event replay.
    """
    project, source_dir, selection, selectors = _read_archive(archive)
    if directory != source_dir:
        raise common.TransferError("v2 transfer preserves source placement; relocation is not supported")
    with closing(common._open_rw(target_path)) as target:
        try:
            target.execute("BEGIN IMMEDIATE")
            target.execute("PRAGMA defer_foreign_keys=ON")
            common._validate_database(target)
            schema = detect_schema(target)
            if schema.family != "v2":
                raise common.TransferError("archive and database schema families are incompatible")
            matches = common._session_directory_matches(target, directory, session_table="session_v2")
            target_project, _ = common._resolve_project(target, directory, matches, session_table="session_v2")
            if target_project != project:
                raise common.TransferError("v2 transfer preserves source project placement")
            additions = _preflight(archive, target, selection, selectors)
            common._prepare_session_selection(target, sorted(selection.session_ids))
            for table, selector in reversed(schema.owned):
                target.execute(f'DELETE FROM {common._quote(table)} WHERE {common._quote(selector)} IN (SELECT id FROM temp.{common._quote(common._SELECTION_TABLE)})')
            for sid in sorted(selection.session_ids):
                target.execute("DELETE FROM kv WHERE key=?", (f"mkchad.instructions-reset:{sid}",))
            for table in ("instruction_blob", "workspace", "worktree", "kv", "event_sequence", "event"):
                common._insert_rows(target, table, additions[table])
            for table, selector in schema.owned:
                for row in _selected_rows(archive, table, selector, selection.session_ids):
                    common._insert_rows(target, table, [row])
            common._validate_database(target)
            session_dependencies(target, selection.session_ids)
            target.commit()
            return common.ImportOutcome(project, len(selection.session_ids))
        except BaseException:
            target.rollback()
            raise
