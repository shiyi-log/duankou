"""独立于端口采集的本机资源台账。"""

import logging
import math
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from directory_watch import DirectoryWatcher
from resource_discovery import ResourceDiscoveryError, discover_project_processes, discover_resources
from resource_store import (
    ResourceConflictError, ResourceNotFoundError, ResourceValidationError, canonical_disk_path,
)


KINDS = {"vm", "container", "compose", "volume", "disk", "directory"}
IMAGE_EXTENSIONS = {".dmg", ".iso", ".cdr", ".sparseimage", ".sparsebundle"}


def resource_key(item):
    return item["kind"], item["provider"], item["native_key"]


def _local_path(path):
    if not isinstance(path, (str, Path)) or not path:
        return None
    try:
        absolute = Path(path)
        if absolute.is_absolute():
            return absolute.resolve()
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _disk_path(path):
    resolved = _local_path(path)
    return canonical_disk_path(resolved) if resolved is not None else None


def _inside(root, paths):
    if any(path == root or root in path.parents for path in paths):
        return True
    root_spelling = unicodedata.normalize("NFC", str(root)).casefold()
    depth = len(root.parts)
    for path in paths:
        if len(path.parts) < depth:
            continue
        ancestor = Path(*path.parts[:depth])
        if unicodedata.normalize("NFC", str(ancestor)).casefold() == root_spelling:
            try:
                if ancestor.samefile(root):
                    return True
            except OSError:
                continue
    return False


def _observation(state, *signals):
    return {"state": state, "signals": list(signals) if state == "active" else []}


class ResourceMonitor:
    def __init__(
        self, store, registry, *, providers=discover_resources, processes=discover_project_processes,
        watcher_factory=DirectoryWatcher, interval=60, wall_clock=time.time, monotonic=time.monotonic,
    ):
        self.store = store
        self.registry = registry
        self.providers = providers
        self.processes = processes
        self.interval = interval
        self.wall_clock = wall_clock
        self.monotonic = monotonic
        self.watcher = watcher_factory(self._directory_event, self._directory_gap)
        self.watcher.exclude_root(store.path.parent)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._sources = {}
        self._candidates = {}
        self._last_started = None
        self._scan = {"scanning": False, "scanned_at": None, "interval_seconds": interval, "error": None}

    def _directory_event(self, resource_id, kind, observed_at):
        try:
            self.store.record_directory_event(resource_id, kind, observed_at)
        except ResourceNotFoundError:
            # 事件可能在资源归档和监听列表刷新之间已经排队。
            pass

    def _directory_gap(self, ids, _reason):
        self.store.end_directory_activity(ids)

    def start(self):
        if self._thread is None:
            self._wake.set()
            self._thread = threading.Thread(target=self._run, name="resource-monitor", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.watcher.stop()

    def request_scan(self):
        with self._lock:
            if not self._scan["scanning"]:
                self._wake.set()

    def _changed(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            if not self._stop.is_set():
                self.scan()

    def scan(self):
        with self._lock:
            if self._scan["scanning"]:
                return
            self._scan.update(scanning=True, error=None)
        try:
            result = self._collect()
        except Exception as exc:
            try:
                unknown = {item["id"]: _observation("unknown") for item in self.store.list_resources()}
                self.store.apply_observations(unknown, self.wall_clock(), discontinuity=True)
            except Exception as storage_error:
                logging.warning("资源状态更新失败（%s）", type(storage_error).__name__)
            with self._lock:
                self._scan["error"] = "资源登记或探测暂不可用"
                self._scan["scanning"] = False
                self._candidates = {}
                self._sources = {}
                self._last_started = None
            logging.warning("资源探测失败（%s）", type(exc).__name__)
        else:
            with self._lock:
                if result is not None:
                    self._sources, self._candidates, observed_at = result
                    self._scan["scanned_at"] = observed_at
                self._scan["scanning"] = False

    def _collect(self):
        wall, monotonic = self.wall_clock(), self.monotonic()
        prior = self._last_started
        self._last_started = (wall, monotonic)
        discontinuity = (
            prior is None
            or wall < prior[0]
            or wall - prior[0] > self.interval + 30
            or abs((wall - prior[0]) - (monotonic - prior[1])) > 2
        )
        self.store.sync_port_projects(self.registry.list_projects()["projects"])
        items = self.store.list_resources()
        if discontinuity:
            self.store.end_directory_activity()
        self.watcher.sync_roots({item["id"]: item["path"] for item in items if item["kind"] == "directory"})
        records, sources = self.providers()
        try:
            host_paths = {_local_path(path) for path in self.processes()}
            process_ok = True
        except ResourceDiscoveryError:
            host_paths = set()
            process_ok = False
        host_paths.discard(None)
        container_paths = set()
        bind_paths = set()
        for record in records:
            if record["kind"] == "container" and record["state"] == "active":
                metadata = record.get("metadata") or {}
                bind_paths.update(_local_path(path) for path in metadata.get("bind_paths", []))
                container_paths.add(_local_path(metadata.get("working_dir")))
        bind_paths.discard(None)
        container_paths.discard(None)
        container_paths.update(bind_paths)
        sources = {
            **sources, "processes": {
                "provider": "processes", "label": "本机项目进程", "status": "ok" if process_ok else "unknown",
            },
        }
        docker_ok = sources.get("docker", {}).get("status") == "ok" and all(
            source["status"] == "ok" or source.get("reason") == "socket_missing"
            for key, source in sources.items() if key.startswith("docker:")
        )
        detected = {resource_key(record): record for record in records}
        disk_usage = {}
        for record in records:
            if record["kind"] == "disk" and record["state"] == "active":
                path = _disk_path(record.get("location"))
                if path is not None:
                    signal = "mount" if record["provider"] == "hdiutil" else "attachment"
                    disk_usage.setdefault(path, set()).add(signal)
        for path in bind_paths:
            disk_usage.setdefault(canonical_disk_path(path), set()).add("container")
        watch_states = self.watcher.status()
        observations = {}
        for item in items:
            kind = item["kind"]
            resolve = _disk_path if kind == "disk" else _local_path
            root = resolve(item.get("path") or item.get("location"))
            if kind == "directory":
                if root is None or not root.is_dir():
                    observation = _observation("unknown")
                else:
                    signals = []
                    if _inside(root, host_paths):
                        signals.append("process")
                    if _inside(root, container_paths):
                        signals.append("container")
                    ready = process_ok and docker_ok and watch_states.get(item["id"]) == "watching"
                    state = "active" if signals else ("inactive" if ready else "unknown")
                    observation = _observation(state, *signals)
            elif kind == "disk" and root in disk_usage:
                observation = _observation("active", *sorted(disk_usage[root]))
            elif kind == "disk" and item["provider"] == "manual":
                # 登记的虚拟机关联可以说明归属，只有探测到实际附加才算活跃。
                mounted_source_available = (
                    not item.get("linked_vm_id") and root is not None and root.exists()
                    and root.suffix.lower() in IMAGE_EXTENSIONS
                    and sources.get("hdiutil", {}).get("status") == "ok"
                )
                observation = _observation("inactive" if mounted_source_available else "unknown")
            else:
                state = self._detected_state(item, detected, sources)
                signal = {
                    "disk": "mount" if item["provider"] == "hdiutil" else "attachment",
                    "volume": "container",
                }.get(kind, "running")
                observation = _observation(state, signal)
            observations[item["id"]] = observation
        if self._stop.is_set():
            return None
        observed_at = self.wall_clock()
        self.store.apply_observations(observations, observed_at, discontinuity=discontinuity)
        return sources, detected, observed_at

    @staticmethod
    def _detected_state(item, detected, sources):
        if item is None or item.get("provider") == "manual":
            return "unknown"
        record = detected.get(resource_key(item))
        if record is not None:
            return record["state"]
        return "inactive" if sources.get(item.get("source"), {}).get("status") == "ok" else "unknown"

    def list_resources(self, kind=None, scope="all"):
        with self._lock:
            candidates = tuple(self._candidates.values())
            scan = dict(self._scan)
            sources = dict(self._sources)
        records = self.store.list_resources(kind=kind, include_archived=True)
        watch_states = self.watcher.status()
        registered_keys = {resource_key(item) for item in records if not item["archived"]}
        registered_disks = {
            _disk_path(item.get("path") or item.get("location"))
            for item in records if item["kind"] == "disk" and not item["archived"]
        }
        registered_disks.discard(None)
        result = []
        if scope in {"all", "registered", "archived"}:
            for item in records:
                if item["archived"] != (scope == "archived"):
                    continue
                if item["kind"] == "directory":
                    item["directory_watch"] = watch_states.get(item["id"], "pending")
                result.append(item)
        if scope in {"all", "discovered"}:
            result.extend(
                {**item, "id": None, "path": item.get("location"), "project_ids": []}
                for item in candidates
                if resource_key(item) not in registered_keys and (kind is None or item["kind"] == kind)
                and not (item["kind"] == "disk" and _disk_path(item.get("location")) in registered_disks)
            )
        return {"items": result, "sources": sources, "scan": scan}

    def register(self, payload):
        provider = payload.get("provider", "filesystem" if payload.get("kind") == "directory" else "manual")
        if not isinstance(provider, str):
            raise ResourceValidationError("资源来源无效")
        if provider in {"manual", "filesystem"}:
            if set(payload) - {"kind", "provider", "name", "path", "project_ids", "linked_vm_id"}:
                raise ResourceValidationError("手工登记参数无效")
        else:
            if set(payload) - {"kind", "provider", "native_key", "name", "project_ids", "linked_vm_id"}:
                raise ResourceValidationError("探测登记参数无效")
            if not all(isinstance(payload.get(key), str) for key in ("kind", "provider", "native_key")):
                raise ResourceValidationError("探测资源标识无效")
            with self._lock:
                discovered = self._candidates.get(resource_key(payload))
            if discovered is None:
                raise ResourceNotFoundError("未找到该探测资源，请重新扫描")
            payload = {
                **payload, "name": payload.get("name") or discovered["name"],
                "source": discovered["source"], "location": discovered.get("location"),
                "metadata": discovered.get("metadata", {}),
            }
            if discovered["kind"] == "disk":
                path = _disk_path(discovered.get("location"))
                if path is not None:
                    payload["path"] = str(path)
        saved = self.store.create_resource(payload)
        self._changed()
        return saved


def _query(parsed, names):
    values = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=len(names))
    if set(values) - names or any(len(items) != 1 for items in values.values()):
        raise ValueError("查询参数无效")
    return {name: items[0] for name, items in values.items()}


def _time_filter(query, name):
    value = query.get(name)
    if value is None:
        return None
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError("活动时间参数无效")
    return parsed


def serves_resources(path):
    return any(path == root or path.startswith(root + "/") for root in ("/api/resources", "/api/resource-projects"))


def handle_resource_request(handler, monitor):
    if monitor is None:
        return handler._json(503, {"error": "本机资源台账暂不可用"})
    parsed = urlsplit(handler.path)
    items = [unquote(piece) for piece in parsed.path.split("/")[1:]]
    method = handler.command
    try:
        if method != "GET" and not handler._check_local_origin():
            return handler._json(403, {"error": "不允许跨来源请求"})
        if method in {"POST", "PATCH"} and not (method == "POST" and items == ["api", "resources", "scan"]):
            payload = handler._body()
            if not isinstance(payload, dict):
                raise ValueError("请求内容必须是 JSON 对象")
        if items == ["api", "resources"]:
            if method == "GET":
                query = _query(parsed, {"kind", "scope"})
                kind, scope = query.get("kind"), query.get("scope", "all")
                if (kind is not None and kind not in KINDS) or scope not in {"all", "registered", "discovered", "archived"}:
                    raise ValueError("资源类型或范围无效")
                return handler._json(200, monitor.list_resources(kind, scope))
            if method == "POST":
                return handler._json(201, monitor.register(payload))
        if items == ["api", "resource-projects"]:
            if method == "GET":
                return handler._json(200, {"items": monitor.store.list_projects()})
            if method == "POST":
                return handler._json(201, monitor.store.create_project(payload))
        if items == ["api", "resources", "scan"] and method == "POST":
            monitor.request_scan()
            return handler._json(202, {"accepted": True})
        if len(items) >= 3 and items[:2] == ["api", "resources"]:
            resource_id = items[2]
            if len(items) == 3 and method == "PATCH":
                result = monitor.store.update_resource(resource_id, payload)
                monitor._changed()
                return handler._json(200, result)
            if len(items) == 3 and method == "DELETE":
                monitor.store.archive_resource(resource_id)
                monitor._changed()
                return handler._json(200, {"archived": True})
            if len(items) == 4 and items[3] == "activity" and method == "GET":
                query = _query(parsed, {"from", "to", "cursor"})
                return handler._json(200, monitor.store.activity(
                    resource_id, from_time=_time_filter(query, "from"), to_time=_time_filter(query, "to"),
                    cursor=query.get("cursor"),
                ))
        return handler._json(404, {"error": "未找到该接口"})
    except ResourceNotFoundError as exc:
        return handler._json(404, {"error": str(exc)})
    except ResourceConflictError as exc:
        return handler._json(409, {"error": str(exc)})
    except ValueError as exc:
        return handler._json(400, {"error": str(exc)})
    except Exception:
        return handler._json(503, {"error": "本机资源台账暂不可用"})
