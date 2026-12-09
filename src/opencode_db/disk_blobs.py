"""Preview and explicitly sweep orphan files in one offline database's blob root.

The operator guarantees exclusive directory ownership and stops all users of the
database/directory. Every blob_v2 row is an independent reference, regardless of
its session label. Only direct regular files named by their lowercase SHA-256
are eligible; unrelated entries, symlinks and subdirectories are never followed.
No database rows, catalog records or external files outside this root are changed.
"""

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .prune import (
    PRUNE_TIMEOUT_SECONDS, PruneError, PruneOperationalError,
    _check_prune_deadline, _install_prune_deadline, _layout,
    _open_prune_read_connection, _prune_database_path, _validate_for_prune,
    parse_prune_timeout,
)
from .session_schema import schema_identity

_HASH = re.compile(r"[a-f0-9]{64}\Z")
_MAX_ENTRIES = 1_000_000
_MAX_METADATA = 128 * 1024 * 1024


@dataclass(frozen=True)
class DiskBlobRequest:
    """Select a database and its exclusive blob directory, without any I/O.

    Both paths must be explicit and absolute. By default only preview; ``delete``
    permits removal after confirmation, and ``yes`` bypasses only that prompt.
    ``list_references`` includes referenced paths, never contents or session IDs.
    ``timeout_seconds`` bounds planning and application separately; ``work_dir``
    selects the existing CLI scratch policy, not another blob location.
    """

    database: str
    blob_dir: str
    delete: bool = False
    yes: bool = False
    list_references: bool = False
    timeout_seconds: float = PRUNE_TIMEOUT_SECONDS
    work_dir: str | None = None
    command: str = "prune disk-blobs"


@dataclass(frozen=True)
class DiskBlobFile:
    """Bind a private direct-child hash filename to reviewed filesystem metadata.

    ``identity`` contains device, inode, size, mtime and ctime from lstat. No
    content is retained and construction performs no I/O. Not deletion authority
    on its own; apply_disk_blob_plan revalidates the full reviewed inventory.
    """

    name: str = field(repr=False)
    identity: tuple[int, ...]

    @property
    def size(self) -> int:
        """Return the reviewed physical file length, in bytes, without I/O."""
        return self.identity[2]


@dataclass(frozen=True)
class DiskBlobPlan:
    """Keep one immutable, read-only external inventory for review/revalidation.

    Every catalog row counts, including duplicate hashes and absent session IDs.
    ``references`` lists distinct hashes; ``missing`` lists absent/nonregular
    referenced files. ``files`` are recognized direct files; ``selected`` are
    their content-verified orphans. ``ignored_entries`` counts everything else.
    Private source and directory bindings reject changed authority before unlink.
    Construction has no side effects; this is not a persisted recovery manifest.
    """

    request: DiskBlobRequest
    database: Path
    directory: Path
    catalog_rows: int
    references: tuple[str, ...] = field(repr=False)
    missing: tuple[str, ...] = field(repr=False)
    files: tuple[DiskBlobFile, ...] = field(repr=False)
    selected: tuple[DiskBlobFile, ...] = field(repr=False)
    ignored_entries: int
    source_signature: tuple = field(repr=False)
    catalog_digest: str = field(repr=False)
    directory_identity: tuple[int, int] = field(repr=False)


class DiskBlobPartialError(PruneOperationalError):
    """Report confirmed irreversible unlinks on failure; rerun inventory to resume.

    ``deleted_files``/``deleted_bytes`` count confirmed completed deletions. No
    filesystem rollback or database mutation is attempted. The original cause is
    chained privately; public text never includes arbitrary paths or contents.
    """

    def __init__(self, deleted_files: int, deleted_bytes: int):
        """Store confirmed removal counts, without performing recovery or I/O."""
        super().__init__("disk blob sweep stopped; rerun the preview before retrying")
        self.deleted_files = deleted_files
        self.deleted_bytes = deleted_bytes


def plan_disk_blobs(request: DiskBlobRequest) -> DiskBlobPlan:
    """Read/validate an offline catalog and content-verify its disk orphan set.

    Returns immutable review evidence. Raises PruneError for unsupported schema,
    malformed hashes, mismatched content or changed authority; operational errors
    are bounded/sanitized. Reads SQLite in mode=ro and file payloads in chunks,
    never changes database rows or blob payloads. SQLite may maintain WAL reader
    coordination sidecars. Requires blob_v2, even
    when empty: a missing table is not authorization to empty a directory.
    """
    if not isinstance(request, DiskBlobRequest):
        raise PruneError("disk blob request is malformed")
    if any(type(value) is not bool for value in (request.delete, request.yes, request.list_references)) or request.yes and not request.delete:
        raise PruneError("--yes requires --delete for disk blobs")
    timeout = parse_prune_timeout(request.timeout_seconds)
    deadline = time.monotonic() + timeout
    try:
        database = _prune_database_path(request.database)
        if not isinstance(request.blob_dir, str) or "\x00" in request.blob_dir or not Path(request.blob_dir).is_absolute():
            raise PruneError("blob directory must be an explicit absolute path")
        directory = Path(request.blob_dir).resolve(strict=True)
        if not directory.is_dir() or database.is_relative_to(directory):
            raise PruneError("blob directory must exist and must not contain the selected database")
        directory_identity = _directory_identity(directory)
        before = _source_signature(database)
        with closing(_open_prune_read_connection(database)) as db:
            _install_prune_deadline(db, deadline)
            db.execute("BEGIN")
            _validate_for_prune(db)
            if "blob_v2" not in _layout(db).independent:
                raise PruneError("external blob catalog blob_v2 is missing; refusing an empty-reference sweep")
            records = []
            metadata_bytes = 0
            for identifier, key in db.execute("SELECT id,hash FROM blob_v2"):
                _check_prune_deadline(deadline)
                if not isinstance(identifier, str) or not 0 < len(identifier.encode()) <= 16384 or not isinstance(key, str) or not _HASH.fullmatch(key):
                    raise PruneError("external blob catalog has malformed identifiers or hashes")
                records.append((identifier, key))
                metadata_bytes += len(identifier.encode()) + len(key) + 32
                if len(records) > _MAX_ENTRIES or metadata_bytes > _MAX_METADATA:
                    raise PruneError("external blob catalog exceeds supported bounds")
            # Row order is not authority; duplicate file hashes are normal aliases.
            encoded = json.dumps(sorted(records), ensure_ascii=True).encode()
            if len(encoded) > _MAX_METADATA:
                raise PruneError("external blob catalog exceeds supported bounds")
            digest = hashlib.sha256(schema_identity(db).encode() + encoded).hexdigest()
            references = {key for _, key in records}
            db.rollback()
        if _source_signature(database) != before:
            raise PruneError("database file set changed during disk blob planning; stop all clients and retry")
        files = []
        ignored = 0
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries, 1):
                _check_prune_deadline(deadline)
                if count > _MAX_ENTRIES:
                    raise PruneError("blob directory exceeds supported bounds")
                info = entry.stat(follow_symlinks=False)
                if _HASH.fullmatch(entry.name) and stat.S_ISREG(info.st_mode):
                    files.append(DiskBlobFile(entry.name, _identity(info)))
                else:
                    ignored += 1
        files.sort(key=lambda item: item.name)
        selected = tuple(item for item in files if item.name not in references)
        for item in selected:
            _verify_content(directory / item.name, item, deadline)
        if _directory_identity(directory) != directory_identity or _source_signature(database) != before:
            raise PruneError("disk blob planning authority changed; rerun the command")
        _check_prune_deadline(deadline)
        return DiskBlobPlan(request, database, directory, len(records), tuple(sorted(references)),
                            tuple(sorted(references - {item.name for item in files})), tuple(files), selected,
                            ignored, before, digest, directory_identity)
    except PruneError:
        raise
    except (sqlite3.Error, OSError, ValueError, OverflowError) as error:
        _check_prune_deadline(deadline)
        raise PruneOperationalError("disk blob inventory could not be read") from error


def apply_disk_blob_plan(plan: DiskBlobPlan) -> tuple[int, int]:
    """Revalidate then unlink exactly the explicitly authorized orphan selection.

    Requires a plan with request.delete=True; the caller owns operator confirmation
    and the offline/exclusive-directory contract. Returns (files, physical bytes)
    deleted. Before first unlink, rereads catalog, directory and orphan contents;
    before each unlink, rechecks source file set and target metadata. Staleness
    before mutation raises PruneError. Any interrupted/failed sweep raises
    DiskBlobPartialError with confirmed counts; completed unlinks are irreversible.
    The database stays read-only and unknown/retained files are never touched.
    """
    if not isinstance(plan, DiskBlobPlan) or not plan.request.delete:
        raise PruneError("disk blob deletion requires an explicitly authorized --delete plan")
    deadline = time.monotonic() + parse_prune_timeout(plan.request.timeout_seconds)
    current = plan_disk_blobs(plan.request)
    if current != plan:
        raise PruneError("disk blob preview is stale: rerun the command")
    deleted_files = deleted_bytes = 0
    try:
        _check_prune_deadline(deadline)
        for item in plan.selected:
            _check_prune_deadline(deadline)
            if _source_signature(plan.database) != plan.source_signature or _directory_identity(plan.directory) != plan.directory_identity:
                raise PruneError("disk blob deletion authority changed")
            target = plan.directory / item.name
            if _file_record(target) != item:
                raise PruneError("disk blob file changed")
            target.unlink()
            deleted_files += 1
            deleted_bytes += item.size
        if deleted_files:
            _check_prune_deadline(deadline)
            descriptor = os.open(plan.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _check_prune_deadline(deadline)
        return deleted_files, deleted_bytes
    except (PruneError, OSError, KeyboardInterrupt) as error:
        raise DiskBlobPartialError(deleted_files, deleted_bytes) from error


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _directory_identity(directory):
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise PruneError("blob directory changed")
    return (info.st_dev, info.st_ino)


def _file_record(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PruneError("blob candidate is no longer a regular file")
    return DiskBlobFile(path.name, _identity(info))


def _source_signature(database):
    result = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(database) + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not suffix:
                raise PruneError("selected database disappeared") from None
            if suffix == "-shm":
                continue
            result.append(None)
            continue
        if not stat.S_ISREG(info.st_mode):
            raise PruneError("database file set contains an unsupported entry")
        # Read-only WAL connections can create coordination files and an empty
        # WAL. Neither carries committed data; bind every nonempty data sidecar.
        if suffix == "-shm":
            continue
        result.append(None if suffix and info.st_size == 0 else _identity(info))
    return tuple(result)


def _verify_content(path, item, deadline):
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode) or _identity(os.fstat(reader.fileno())) != item.identity:
            raise PruneError("disk blob file changed during planning")
        while block := reader.read(1024 * 1024):
            _check_prune_deadline(deadline)
            digest.update(block)
    if _file_record(path) != item or digest.hexdigest() != item.name:
        raise PruneError("orphan file does not match its hash filename; no files were deleted")
