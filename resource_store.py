"""持久化本机资源、项目归属及可核实的活跃时段。"""

import fcntl
import json
import math
import os
import sqlite3
import stat
import sys
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path


RESOURCE_KINDS = frozenset({"vm", "container", "compose", "volume", "disk", "directory"})
RESOURCE_STATES = frozenset({"active", "inactive", "unknown"})
SAMPLE_GAP_SECONDS = 90
FILE_WINDOW_SECONDS = 300
WEEK_SECONDS = 7 * 24 * 60 * 60
PAGE_SIZE = 50

_SCHEMA = """
CREATE TABLE IF NOT EXISTS resource_projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    port_project_id TEXT UNIQUE,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS resource_project_names ON resource_projects(name_key)
    WHERE port_project_id IS NULL AND archived = 0;
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_key TEXT NOT NULL,
    source TEXT,
    name TEXT NOT NULL,
    path TEXT,
    location TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    device INTEGER,
    inode INTEGER,
    linked_vm_id TEXT REFERENCES resources(id),
    created_at REAL NOT NULL,
    archived_at REAL,
    state TEXT NOT NULL DEFAULT 'unknown',
    observed_at REAL,
    signals TEXT NOT NULL DEFAULT '[]',
    last_active_at REAL,
    file_active_at REAL,
    UNIQUE (kind, provider, native_key)
);
CREATE INDEX IF NOT EXISTS resource_directory_identity ON resources(kind, device, inode);
CREATE UNIQUE INDEX IF NOT EXISTS resource_disk_paths ON resources(path) WHERE kind = 'disk' AND path IS NOT NULL;
CREATE TABLE IF NOT EXISTS resource_owners (
    resource_id TEXT NOT NULL REFERENCES resources(id),
    project_id TEXT NOT NULL REFERENCES resource_projects(id),
    provenance TEXT NOT NULL,
    PRIMARY KEY (resource_id, project_id, provenance)
);
CREATE TABLE IF NOT EXISTS resource_history (
    id INTEGER PRIMARY KEY,
    resource_id TEXT NOT NULL REFERENCES resources(id),
    type TEXT NOT NULL,
    source TEXT,
    start_at REAL NOT NULL,
    end_at REAL NOT NULL,
    open INTEGER NOT NULL DEFAULT 0,
    owner_previous TEXT,
    owner_current TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS resource_open_history ON resource_history(resource_id, source)
    WHERE open = 1;
CREATE INDEX IF NOT EXISTS resource_timeline ON resource_history(resource_id, start_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS resource_activity_end ON resource_history(resource_id, end_at)
    WHERE type = 'activity';
"""


class ResourceValidationError(ValueError):
    """资源输入无效。"""


class ResourceConflictError(ResourceValidationError):
    """资源或项目已存在。"""


class ResourceNotFoundError(LookupError):
    """资源不存在或不可操作。"""


def _text(value, label, limit, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not (0 < len(value.strip()) <= limit) or "\x00" in value:
        raise ResourceValidationError(f"{label}必须为 1 至 {limit} 个字符")
    return value.strip()


def _timestamp(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ResourceValidationError("时间须为有效的 Unix 秒数") from exc
    if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number <= 253402300799:
        raise ResourceValidationError("时间须为有效的 Unix 秒数")
    return number


def _path(value):
    value = _text(value, "路径", 4096)
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ResourceValidationError("资源路径必须为绝对路径")
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ResourceValidationError("无法解析资源路径") from exc


def canonical_disk_path(path: Path) -> Path:
    """统一可访问磁盘映像的真实路径拼写，保留尚未挂载或无法访问的路径。"""
    resolved = path.resolve()
    if sys.platform != "darwin":
        return resolved
    try:
        mode = resolved.stat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return resolved
        # Darwin 的通知描述符无需读取映像内容。部分 Python 版本未导出此常量。
        flags = getattr(os, "O_EVTONLY", 0x8000) | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(resolved, flags)
        try:
            raw_path = fcntl.fcntl(descriptor, getattr(fcntl, "F_GETPATH", 50), bytes(1024))
        finally:
            os.close(descriptor)
        stored_path = Path(os.fsdecode(raw_path.split(b"\0", 1)[0]))
        if stored_path.is_absolute():
            return stored_path
    except OSError:
        pass
    return resolved


def _same_file(first, second):
    try:
        return Path(first).samefile(second)
    except OSError:
        return False


def _directory(value, *, must_exist):
    path = _path(value)
    if path in (Path("/").resolve(), Path.home().resolve()):
        raise ResourceValidationError("不能登记根目录或用户主目录")
    try:
        info = path.stat()
        if stat.S_ISDIR(info.st_mode):
            return str(path), info.st_dev, info.st_ino
    except OSError:
        pass
    if must_exist:
        raise ResourceValidationError("目录必须存在并可访问")
    return str(path), None, None


def _project_ids(value):
    if not isinstance(value, list):
        raise ResourceValidationError("项目归属必须是项目编号列表")
    return {_text(item, "项目编号", 128) for item in value}


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _seconds(intervals, lower, upper):
    total = 0.0
    previous_end = lower
    for start, end in intervals:
        start = max(start, lower, previous_end)
        end = min(end, upper)
        if end > start:
            total += end - start
            previous_end = end
    return round(total, 3)


class ResourceStore:
    def __init__(self, path, clock=None):
        self.path = Path(path)
        self.clock = clock or time.time
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        descriptor = os.open(
            self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("资源数据库必须是普通文件")
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)

    @contextmanager
    def _connection(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _owners(connection, resource_id):
        return [dict(row) for row in connection.execute(
            """SELECT DISTINCT p.id, p.name
               FROM resource_owners o JOIN resource_projects p ON p.id = o.project_id
               WHERE o.resource_id = ? ORDER BY p.id""",
            (resource_id,),
        )]

    def _note_ownership(self, connection, resource_id, before, now):
        after = self._owners(connection, resource_id)
        if [item["id"] for item in before] != [item["id"] for item in after]:
            connection.execute(
                """INSERT INTO resource_history
                   (resource_id, type, start_at, end_at, owner_previous, owner_current)
                   VALUES (?, 'ownership', ?, ?, ?, ?)""",
                (resource_id, now, now, _encode(before), _encode(after)),
            )

    @staticmethod
    def _lookup(connection, resource_id, *, require_active=False):
        row = connection.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if row is None or (require_active and row["archived_at"] is not None):
            raise ResourceNotFoundError("资源不存在或已归档")
        return row

    def _describe(self, connection, row, now):
        resource = dict(row)
        resource.pop("device")
        resource.pop("inode")
        resource["metadata"] = json.loads(resource["metadata"])
        resource["archived"] = resource["archived_at"] is not None
        observed_at = resource["observed_at"]
        fresh = observed_at is not None and 0 <= now - observed_at <= SAMPLE_GAP_SECONDS
        resource["state"] = resource["state"] if fresh and not resource["archived"] else "unknown"
        resource["signals"] = json.loads(resource["signals"]) if resource["state"] == "active" else []
        file_active_at = resource.pop("file_active_at")
        if not resource["archived"] and file_active_at is not None and 0 <= now - file_active_at <= FILE_WINDOW_SECONDS:
            resource["state"] = "active"
            resource["signals"].append("file")
        owners = connection.execute(
            "SELECT project_id, provenance FROM resource_owners WHERE resource_id = ?", (resource["id"],),
        ).fetchall()
        resource["project_ids"] = sorted({item["project_id"] for item in owners})
        resource["port_project_ids"] = sorted({
            item["project_id"] for item in owners if item["provenance"] == "port"
        })
        lower = now - WEEK_SECONDS
        intervals = connection.execute(
            """SELECT start_at, end_at FROM resource_history
               WHERE resource_id = ? AND type = 'activity' AND end_at >= ? AND start_at <= ?
               ORDER BY start_at, end_at""",
            (resource["id"], lower, now),
        )
        resource["active_seconds_7d"] = _seconds(intervals, lower, now)
        return resource

    def list_resources(self, kind=None, *, include_archived=False):
        if kind is not None and kind not in RESOURCE_KINDS:
            raise ResourceValidationError("未知资源类型")
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                """SELECT * FROM resources WHERE (? IS NULL OR kind = ?) AND (? OR archived_at IS NULL)
                   ORDER BY name COLLATE NOCASE, id""",
                (kind, kind, include_archived),
            )
            return [self._describe(connection, row, now) for row in rows]

    def get_resource(self, resource_id):
        with self._connection() as connection:
            connection.execute("BEGIN")
            return self._describe(connection, self._lookup(connection, resource_id), self.clock())

    @staticmethod
    def _find_directory(connection, path, device, inode):
        rows = connection.execute(
            """SELECT * FROM resources WHERE kind = 'directory' AND
               (path = ? OR (device = ? AND inode = ?)) ORDER BY path = ? DESC""",
            (path, device, inode, path),
        )
        for row in rows:
            if row["path"] == path:
                return row
            if _same_file(row["path"], path):
                return row
        return None

    @staticmethod
    def _linked_vm(connection, kind, resource_id):
        if resource_id is None:
            return None
        resource_id = _text(resource_id, "虚拟机编号", 128)
        if kind != "disk" or not connection.execute(
            "SELECT 1 FROM resources WHERE id = ? AND kind = 'vm' AND archived_at IS NULL",
            (resource_id,),
        ).fetchone():
            raise ResourceValidationError("虚拟盘只能关联到已登记的虚拟机")
        return resource_id

    def _set_manual_owners(self, connection, resource_id, project_ids):
        existing = connection.execute(
            "SELECT project_id, provenance FROM resource_owners WHERE resource_id = ?", (resource_id,),
        )
        derived = set()
        manual = set()
        for owner in existing:
            (derived if owner["provenance"] == "port" else manual).add(owner["project_id"])
        requested = (project_ids - derived) | (project_ids & manual)
        for project_id in requested - manual:
            if not connection.execute(
                "SELECT 1 FROM resource_projects WHERE id = ? AND archived = 0", (project_id,),
            ).fetchone():
                raise ResourceValidationError("所选项目不存在或已归档")
        connection.executemany(
            "DELETE FROM resource_owners WHERE resource_id = ? AND project_id = ? AND provenance = 'manual'",
            [(resource_id, item) for item in manual - requested],
        )
        connection.executemany(
            "INSERT INTO resource_owners (resource_id, project_id, provenance) VALUES (?, ?, 'manual')",
            [(resource_id, item) for item in requested - manual],
        )

    def create_resource(self, payload):
        if not isinstance(payload, dict):
            raise ResourceValidationError("资源必须是对象")
        kind = _text(payload.get("kind"), "资源类型", 20)
        if kind not in RESOURCE_KINDS:
            raise ResourceValidationError("未知资源类型")
        name = _text(payload.get("name"), "名称", 240)
        project_ids = _project_ids(payload.get("project_ids", []))
        source = _text(payload.get("source"), "探测来源", 256, required=False)
        location = _text(payload.get("location"), "位置", 4096, required=False)
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ResourceValidationError("资源元数据必须是对象")
        try:
            metadata = _encode(metadata)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ResourceValidationError("资源元数据无效") from exc
        if len(metadata.encode()) > 32 * 1024:
            raise ResourceValidationError("资源元数据过大")
        path = device = inode = None
        if kind == "directory":
            path, device, inode = _directory(payload.get("path"), must_exist=True)
            provider = "filesystem"
            native_key = path
        else:
            if payload.get("path") is not None:
                supplied_path = _path(payload["path"])
                path = str(canonical_disk_path(supplied_path) if kind == "disk" else supplied_path)
            provider = _text(payload.get("provider", "manual"), "资源提供方", 64)
            native_key = _text(payload.get("native_key"), "资源标识", 4096, required=False)
            if native_key is None:
                if provider != "manual":
                    raise ResourceValidationError("已探测资源必须带有资源标识")
                native_key = path if kind == "disk" and path is not None else uuid.uuid4().hex
        now = self.clock()
        with self._connection(write=True) as connection:
            linked_vm_id = self._linked_vm(connection, kind, payload.get("linked_vm_id"))
            if kind == "directory":
                existing = self._find_directory(connection, path, device, inode)
            else:
                matches = connection.execute(
                    """SELECT * FROM resources WHERE kind = ? AND
                       ((provider = ? AND native_key = ?) OR (kind = 'disk' AND path = ?))""",
                    (kind, provider, native_key, path),
                ).fetchall()
                if kind == "disk" and path is not None:
                    # 已从旧版本保存的路径可能有不同的大小写拼写。
                    known = {row["id"] for row in matches}
                    for row in connection.execute(
                        "SELECT * FROM resources WHERE kind = 'disk' AND path IS NOT NULL AND path != ?",
                        (path,),
                    ):
                        if row["id"] not in known and _same_file(path, row["path"]):
                            matches.append(row)
                if len(matches) > 1:
                    raise ResourceConflictError("资源标识与路径对应不同的登记")
                existing = matches[0] if matches else None
            if existing is None:
                resource_id = uuid.uuid4().hex
                connection.execute(
                    """INSERT INTO resources
                       (id, kind, provider, native_key, source, name, path, location, metadata, device, inode,
                        linked_vm_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (resource_id, kind, provider, native_key, source, name, path, location, metadata,
                     device, inode, linked_vm_id, now),
                )
            elif existing["archived_at"] is not None:
                resource_id = existing["id"]
                if (existing["provider"], existing["native_key"]) != (provider, native_key):
                    source, location, metadata = existing["source"], existing["location"], existing["metadata"]
                connection.execute(
                    """UPDATE resources SET archived_at = NULL, name = ?, source = ?, location = ?,
                       metadata = ?, device = ?, inode = ?, linked_vm_id = ? WHERE id = ?""",
                    (name, source, location, metadata, device, inode, linked_vm_id, resource_id),
                )
            else:
                raise ResourceConflictError("资源已登记")
            previous = self._owners(connection, resource_id)
            self._set_manual_owners(connection, resource_id, project_ids)
            self._note_ownership(connection, resource_id, previous, now)
            return self._describe(connection, self._lookup(connection, resource_id), now)

    def update_resource(self, resource_id, payload):
        if not isinstance(payload, dict) or not payload or payload.keys() - {"name", "project_ids", "linked_vm_id"}:
            raise ResourceValidationError("只能修改名称、项目归属或关联虚拟机")
        now = self.clock()
        with self._connection(write=True) as connection:
            row = self._lookup(connection, resource_id, require_active=True)
            name = _text(payload["name"], "名称", 240) if "name" in payload else row["name"]
            linked_vm_id = row["linked_vm_id"]
            if "linked_vm_id" in payload and payload["linked_vm_id"] != linked_vm_id:
                linked_vm_id = self._linked_vm(connection, row["kind"], payload["linked_vm_id"])
            connection.execute(
                "UPDATE resources SET name = ?, linked_vm_id = ? WHERE id = ?", (name, linked_vm_id, resource_id),
            )
            if "project_ids" in payload:
                previous = self._owners(connection, resource_id)
                self._set_manual_owners(connection, resource_id, _project_ids(payload["project_ids"]))
                self._note_ownership(connection, resource_id, previous, now)
            return self._describe(connection, self._lookup(connection, resource_id), now)

    def archive_resource(self, resource_id):
        now = self.clock()
        with self._connection(write=True) as connection:
            self._lookup(connection, resource_id)
            connection.execute(
                """UPDATE resources SET archived_at = COALESCE(archived_at, ?), state = 'unknown',
                   observed_at = NULL, signals = '[]', file_active_at = NULL WHERE id = ?""",
                (now, resource_id),
            )
            connection.execute("UPDATE resource_history SET open = 0 WHERE resource_id = ? AND open = 1", (resource_id,))
            return self._describe(connection, self._lookup(connection, resource_id), now)

    def list_projects(self):
        with self._connection() as connection:
            return [dict(row, archived=bool(row["archived"])) for row in connection.execute(
                """SELECT id, name, port_project_id, archived FROM resource_projects
                   ORDER BY archived, name COLLATE NOCASE, id""",
            )]

    def create_project(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"name"}:
            raise ResourceValidationError("新项目需要提供名称")
        name = _text(payload["name"], "项目名称", 120)
        name_key = unicodedata.normalize("NFKC", name).casefold()
        project_id = uuid.uuid4().hex
        with self._connection(write=True) as connection:
            try:
                connection.execute(
                    "INSERT INTO resource_projects (id, name, name_key) VALUES (?, ?, ?)",
                    (project_id, name, name_key),
                )
            except sqlite3.IntegrityError as exc:
                raise ResourceConflictError("已有同名的资源项目") from exc
        return {"id": project_id, "name": name, "port_project_id": None, "archived": False}

    def sync_port_projects(self, projects):
        if not isinstance(projects, list):
            raise ResourceValidationError("端口项目快照无效")
        records = []
        for project in projects:
            if project.get("system") or project.get("id") == "local-port-manager":
                continue
            port_id = _text(project.get("id"), "端口项目编号", 120)
            name = project.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ResourceValidationError("端口项目名称无效")
            directory = None
            if project.get("path"):
                try:
                    directory = _directory(project["path"], must_exist=False)
                except ResourceValidationError:
                    pass
            records.append((port_id, name, directory))
        now = self.clock()
        with self._connection(write=True) as connection:
            links = set()
            project_ids = set()
            for port_id, name, directory in records:
                project_id = f"port:{port_id}"
                project_ids.add(project_id)
                connection.execute(
                    """INSERT INTO resource_projects (id, name, name_key, port_project_id) VALUES (?, ?, ?, ?)
                       ON CONFLICT(port_project_id) DO UPDATE SET name = excluded.name, archived = 0
                       WHERE resource_projects.name != excluded.name OR resource_projects.archived = 1""",
                    (project_id, name, name, port_id),
                )
                if directory is None:
                    continue
                path, device, inode = directory
                existing = self._find_directory(connection, path, device, inode)
                if existing is None:
                    resource_id = uuid.uuid4().hex
                    connection.execute(
                        """INSERT INTO resources (id, kind, provider, native_key, name, path, device, inode, created_at)
                           VALUES (?, 'directory', 'filesystem', ?, ?, ?, ?, ?, ?)""",
                        (resource_id, path, Path(path).name, path, device, inode, now),
                    )
                else:
                    resource_id = existing["id"]
                    if device is not None and (existing["device"], existing["inode"]) != (device, inode):
                        connection.execute(
                            "UPDATE resources SET device = ?, inode = ? WHERE id = ?",
                            (device, inode, resource_id),
                        )
                links.add((resource_id, project_id))
            existing_ids = connection.execute(
                "SELECT id FROM resource_projects WHERE port_project_id IS NOT NULL AND archived = 0",
            )
            removed_ids = {row["id"] for row in existing_ids} - project_ids
            connection.executemany(
                "UPDATE resource_projects SET archived = 1 WHERE id = ?", [(item,) for item in removed_ids],
            )
            old_links = {tuple(row) for row in connection.execute(
                "SELECT resource_id, project_id FROM resource_owners WHERE provenance = 'port'",
            )}
            changed = {resource_id for resource_id, _ in links ^ old_links}
            before = {resource_id: self._owners(connection, resource_id) for resource_id in changed}
            connection.executemany(
                "DELETE FROM resource_owners WHERE resource_id = ? AND project_id = ? AND provenance = 'port'",
                sorted(old_links - links),
            )
            connection.executemany(
                "INSERT INTO resource_owners (resource_id, project_id, provenance) VALUES (?, ?, 'port')",
                sorted(links - old_links),
            )
            for resource_id, owners in before.items():
                self._note_ownership(connection, resource_id, owners, now)

    def apply_observations(self, observations, observed_at, discontinuity=False):
        observed_at = _timestamp(observed_at)
        with self._connection(write=True) as connection:
            for resource_id, sample in observations.items():
                row = connection.execute(
                    "SELECT * FROM resources WHERE id = ? AND archived_at IS NULL", (resource_id,),
                ).fetchone()
                if row is None:
                    continue
                state = sample.get("state", "unknown")
                if state not in RESOURCE_STATES:
                    raise ResourceValidationError("未知探测状态")
                signals = set(sample.get("signals") or ["runtime"]) if state == "active" else set()
                signals = {_text(signal, "活跃信号", 80) for signal in signals}
                if "file" in signals:
                    raise ResourceValidationError("文件事件由目录观察器记录")
                previous_at = row["observed_at"]
                gap = previous_at is not None and not 0 <= observed_at - previous_at <= SAMPLE_GAP_SECONDS
                active = {
                    entry["source"]: entry["id"] for entry in connection.execute(
                        """SELECT id, source FROM resource_history
                           WHERE resource_id = ? AND open = 1 AND source != 'file'""",
                        (resource_id,),
                    )
                }
                kept = set() if gap or discontinuity else set(active) & signals
                connection.executemany(
                    "UPDATE resource_history SET open = 0 WHERE id = ?",
                    [(active[signal],) for signal in active.keys() - kept],
                )
                connection.executemany(
                    "UPDATE resource_history SET end_at = ? WHERE id = ?",
                    [(observed_at, active[signal]) for signal in kept],
                )
                connection.executemany(
                    """INSERT INTO resource_history (resource_id, type, source, start_at, end_at, open)
                       VALUES (?, 'activity', ?, ?, ?, 1)""",
                    [(resource_id, signal, observed_at, observed_at) for signal in sorted(signals - kept)],
                )
                last_active = row["last_active_at"]
                if signals and (last_active is None or observed_at > last_active or discontinuity):
                    last_active = observed_at
                connection.execute(
                    """UPDATE resources SET state = ?, signals = ?, observed_at = ?, last_active_at = ?
                       WHERE id = ?""",
                    (state, _encode(sorted(signals)), observed_at, last_active, resource_id),
                )

    def record_directory_event(self, resource_id, kind, observed_at):
        _text(kind, "文件变化类型", 80)
        observed_at = _timestamp(observed_at)
        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM resources WHERE id = ? AND kind = 'directory' AND archived_at IS NULL",
                (resource_id,),
            ).fetchone()
            if row is None:
                return
            interval = connection.execute(
                "SELECT id, end_at FROM resource_history WHERE resource_id = ? AND source = 'file' AND open = 1",
                (resource_id,),
            ).fetchone()
            if interval is not None and observed_at < interval["end_at"]:
                return
            if interval is not None and observed_at - interval["end_at"] <= FILE_WINDOW_SECONDS:
                connection.execute(
                    "UPDATE resource_history SET end_at = ? WHERE id = ?", (observed_at, interval["id"]),
                )
            else:
                if interval is not None:
                    connection.execute("UPDATE resource_history SET open = 0 WHERE id = ?", (interval["id"],))
                connection.execute(
                    """INSERT INTO resource_history (resource_id, type, source, start_at, end_at, open)
                       VALUES (?, 'activity', 'file', ?, ?, 1)""",
                    (resource_id, observed_at, observed_at),
                )
            connection.execute(
                """UPDATE resources SET file_active_at = ?, last_active_at = MAX(COALESCE(last_active_at, ?), ?)
                   WHERE id = ?""",
                (observed_at, observed_at, observed_at, resource_id),
            )

    def end_directory_activity(self, resource_ids=None):
        with self._connection(write=True) as connection:
            if resource_ids is None:
                connection.execute("UPDATE resources SET file_active_at = NULL WHERE file_active_at IS NOT NULL")
                connection.execute("UPDATE resource_history SET open = 0 WHERE source = 'file' AND open = 1")
            else:
                ids = [(resource_id,) for resource_id in resource_ids]
                connection.executemany("UPDATE resources SET file_active_at = NULL WHERE id = ?", ids)
                connection.executemany(
                    """UPDATE resource_history SET open = 0
                       WHERE resource_id = ? AND source = 'file' AND open = 1""", ids,
                )

    def activity(self, resource_id, from_time=None, to_time=None, cursor=None):
        lower = _timestamp(from_time) if from_time is not None else 0
        upper = _timestamp(to_time) if to_time is not None else self.clock()
        if lower > upper:
            raise ResourceValidationError("开始时间不得晚于结束时间")
        if cursor is not None:
            try:
                start, entry = cursor.split(":")
                cursor_at = _timestamp(start)
                cursor_id = int(entry)
                if not 0 < cursor_id <= 2 ** 63 - 1:
                    raise ValueError()
            except (ValueError, AttributeError) as exc:
                raise ResourceValidationError("时间线分页游标无效") from exc
        else:
            cursor_at, cursor_id = upper + 1, 1
        with self._connection() as connection:
            row = self._lookup(connection, resource_id)
            events = connection.execute(
                """SELECT id, type, source, start_at, end_at, open, owner_previous, owner_current
                   FROM resource_history WHERE resource_id = ? AND start_at <= ? AND end_at >= ?
                   AND (start_at < ? OR (start_at = ? AND id < ?))
                   ORDER BY start_at DESC, id DESC LIMIT ?""",
                (resource_id, upper, lower, cursor_at, cursor_at, cursor_id, PAGE_SIZE + 1),
            ).fetchall()
        now = self.clock()
        items = []
        for event in events[:PAGE_SIZE]:
            item = dict(event)
            previous = item.pop("owner_previous")
            current = item.pop("owner_current")
            if item["type"] == "ownership":
                item.update(previous=json.loads(previous), current=json.loads(current))
            max_age = FILE_WINDOW_SECONDS if item["source"] == "file" else SAMPLE_GAP_SECONDS
            item["open"] = bool(item["open"] and row["archived_at"] is None and 0 <= now - item["end_at"] <= max_age)
            items.append(item)
        result = {"items": items, "next_cursor": None}
        if len(events) > PAGE_SIZE:
            last = items[-1]
            result["next_cursor"] = f"{last['start_at']}:{last['id']}"
        return result
