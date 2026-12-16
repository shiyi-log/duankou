"""只读探测本机的虚拟机、Docker、虚拟盘和进程工作目录。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import socket
import stat
import subprocess
from urllib.parse import unquote, urlsplit
from xml.parsers.expat import ExpatError


_COMMAND_TIMEOUT = 6
_DOCKER_BATCH_SIZE = 100
_DOCKER_ID = re.compile(r"[a-f0-9]{64}")
_DOCKER_VOLUME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_SHELLS_AND_TOOLS = {
    "ash", "bash", "csh", "dash", "fish", "ksh", "lsof", "nu", "sh", "tcsh", "zsh",
}
_INACTIVE_STATES = {"created", "dead", "exited", "paused", "stopped", "suspended"}

# 只读取资源身份、状态、挂载和归属相关的指定字段。
_DOCKER_CONTEXT_FORMAT = (
    '{"name":{{json .Name}},"endpoint":{{json .DockerEndpoint}}}'
)
_DOCKER_CONTAINER_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"state":{{json .State.Status}},'
    '"compose_project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"compose_service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"working_dir":{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},'
    '"mounts":[{{range $index, $mount := .Mounts}}{{if $index}},{{end}}'
    '{"type":{{json (index $mount "Type")}},"name":{{json (index $mount "Name")}},'
    '"source":{{json (index $mount "Source")}}}{{end}}]}'
)
_DOCKER_VOLUME_FORMAT = '{"name":{{json .Name}},"created_at":{{json .CreatedAt}}}'
_LIMA_FORMAT = '{"name":{{json .Name}},"dir":{{json .Dir}},"status":{{json .Status}}}'


class ResourceDiscoveryError(RuntimeError):
    """采集器不可用或结果不完整，无法判断资源状态。"""

    def __init__(self, message, *, reason=None):
        super().__init__(message)
        self.reason = reason


class _DockerVolumesUnavailable(ResourceDiscoveryError):
    """卷信息不可用时，仍保留已通过完整性检查的容器和 Compose 快照。"""

    def __init__(self, error, records):
        super().__init__(f"Docker 卷采集失败，{error}", reason=error.reason)
        self.records = records


@dataclass
class _Source:
    provider: str
    label: str
    records: list
    error: str = ""
    reason: str = ""
    containers_ok: bool = False

    def summary(self):
        result = {"provider": self.provider, "label": self.label,
                  "status": "unknown" if self.error else "ok"}
        if self.error:
            result["error"] = self.error
        if self.reason:
            result["reason"] = self.reason
        if self.containers_ok:
            result["containers_ok"] = True
        return result


def _run(command, *, env=None, allow_empty=False, require_complete=False):
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=_COMMAND_TIMEOUT, env=env, check=False,
        )
    except FileNotFoundError as exc:
        raise ResourceDiscoveryError("本机未安装对应的采集命令", reason="missing_command") from exc
    except subprocess.TimeoutExpired as exc:
        raise ResourceDiscoveryError("采集命令超时", reason="timeout") from exc
    except PermissionError as exc:
        raise ResourceDiscoveryError("无权运行采集命令", reason="permission_denied") from exc
    except OSError as exc:
        raise ResourceDiscoveryError("无法运行采集命令", reason="execution_error") from exc
    empty_result = allow_empty and result.returncode == 1 and not result.stdout and not result.stderr
    if result.returncode != 0 and not empty_result:
        raise ResourceDiscoveryError("采集命令失败", reason="command_failed")
    if require_complete and result.stderr:
        raise ResourceDiscoveryError("采集命令无法完整读取状态", reason="incomplete")
    return result.stdout


def _retry_timeout_once(runner):
    # 每个来源整轮只增加一次命令超时预算，避免 Docker 分批读取时按批次反复重试。
    retried = False

    def run(command, **options):
        nonlocal retried
        try:
            return runner(command, **options)
        except ResourceDiscoveryError as exc:
            if retried or exc.reason != "timeout":
                raise
            retried = True
            return runner(command, **options)

    return run


def _json_rows(data):
    try:
        cleaned = data.strip()
        if not cleaned:
            return []
        if cleaned.startswith(b"["):
            rows = json.loads(cleaned)
        else:
            rows = [json.loads(line) for line in cleaned.splitlines() if line.strip()]
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ResourceDiscoveryError("采集结果不是有效的 JSON") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ResourceDiscoveryError("采集结果格式无效")
    return rows


def _text(value):
    if isinstance(value, str) and value.strip() and "\0" not in value:
        return value.strip()
    return None


def _required_text(value):
    text = _text(value)
    if text is None:
        raise ResourceDiscoveryError("采集结果缺少资源身份字段")
    return text


def _path(value):
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        return None
    try:
        return str(Path(value).resolve())
    except (OSError, ValueError, RuntimeError):
        return None


def _required_path(value):
    path = _path(value)
    if path is None:
        raise ResourceDiscoveryError("采集结果包含无法解析的路径")
    return path


def _key(*parts):
    identity = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(identity).hexdigest()


def _state(value):
    if isinstance(value, str):
        cleaned = value.strip().casefold()
        if cleaned == "running":
            return "active"
        if cleaned in _INACTIVE_STATES:
            return "inactive"
    return "unknown"


def _record(kind, provider, native_key, name, state, *, source=None, location=None, metadata=None):
    return {
        "kind": kind,
        "provider": provider,
        "source": source or provider,
        "native_key": native_key,
        "name": name,
        "state": state,
        "location": location,
        "metadata": metadata if metadata is not None else {},
    }


def _source(provider, label, collect):
    try:
        records = collect()
        keys = {(item["kind"], item["native_key"]) for item in records}
        if len(keys) != len(records):
            raise ResourceDiscoveryError("采集结果包含重复的资源身份")
        return _Source(provider, label, records)
    except _DockerVolumesUnavailable as exc:
        return _Source(provider, label, exc.records, str(exc), exc.reason, containers_ok=True)
    except ResourceDiscoveryError as exc:
        return _Source(provider, label, [], str(exc), exc.reason)


def _orbstack(runner):
    # OrbStack 未运行时只报告探测不可用，不触发启动。
    status = runner(["orbctl", "status"]).strip().lower()
    if status != b"running":
        raise ResourceDiscoveryError("OrbStack 未运行")
    rows = _json_rows(runner(["orbctl", "list", "--format", "json"]))
    return [
        _record("vm", "orbstack", _required_text(row.get("id")), _required_text(row.get("name")),
                _state(row.get("state")), metadata={"builtin": row.get("builtin") is True})
        for row in rows
    ]


def _lima_instances(runner):
    rows = _json_rows(runner(["limactl", "list", "--format", _LIMA_FORMAT]))
    records = []
    for row in rows:
        location = _required_path(row.get("dir"))
        records.append(_record(
            "vm", "lima", _key(location), _required_text(row.get("name")),
            _state(row.get("status")), location=location,
        ))
    return records


def _lima_disks(runner, instances):
    by_location = {item["location"]: item for item in instances}
    rows = _json_rows(runner(["limactl", "disk", "list", "--json"]))
    records = []
    for row in rows:
        name = _required_text(row.get("name"))
        disk_dir = _required_path(row.get("dir"))
        location = _required_path(str(Path(disk_dir) / "datadisk"))
        instance_dir = _path(row.get("instanceDir"))
        instance = by_location.get(instance_dir)
        # Lima 的过期在用标记可能仍在，只有对应虚拟机的运行状态才能确认活跃。
        if instance is not None:
            state = instance["state"]
        elif instance_dir or row.get("instance"):
            state = "unknown"
        else:
            state = "inactive"
        metadata = {"format": _text(row.get("format"))}
        if instance_dir:
            metadata["attached_vm"] = {"provider": "lima", "native_key": _key(instance_dir)}
        records.append(_record("disk", "lima", _key(location), name, state,
                               source="lima-disks", location=location, metadata=metadata))
    return records


def _colima(runner):
    rows = _json_rows(runner(["colima", "list", "--json"]))
    configured_home = os.environ.get("COLIMA_HOME", str(Path.home() / ".colima"))
    scope = _required_path(str(Path(configured_home).expanduser().absolute()))
    records = []
    for row in rows:
        name = _required_text(row.get("name"))
        records.append(_record("vm", "colima", _key(scope, name), name, _state(row.get("status")),
                               metadata={"runtime": _text(row.get("runtime"))}))
    return records


def _disk_images(runner):
    try:
        document = plistlib.loads(runner(["hdiutil", "info", "-plist"]))
    except (plistlib.InvalidFileException, ExpatError, ValueError, OverflowError) as exc:
        raise ResourceDiscoveryError("磁盘映像列表格式无效") from exc
    if not isinstance(document, dict) or not isinstance(document.get("images"), list):
        raise ResourceDiscoveryError("磁盘映像列表格式无效")
    images = {}
    for item in document["images"]:
        if not isinstance(item, dict):
            raise ResourceDiscoveryError("磁盘映像条目格式无效")
        location = _path(item.get("image-path"))
        if location is None:
            continue
        entities = item.get("system-entities", [])
        if not isinstance(entities, list) or any(not isinstance(entity, dict) for entity in entities):
            raise ResourceDiscoveryError("磁盘挂载信息格式无效")
        mount_paths = images.setdefault(location, set())
        for entry in entities:
            mount_path = _path(entry.get("mount-point"))
            if mount_path:
                mount_paths.add(mount_path)
    return [
        _record("disk", "hdiutil", _key(location), Path(location).name,
                "active" if mount_paths else "inactive",
                location=location, metadata={"mount_paths": sorted(mount_paths)})
        for location, mount_paths in sorted(images.items())
    ]


def _docker_env():
    return {key: value for key, value in os.environ.items() if key not in {
        "DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_API_VERSION",
        "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
    }}


def _socket_path(endpoint):
    if not isinstance(endpoint, str) or not endpoint.startswith("unix:///"):
        return None
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return None
    if parts.netloc or parts.query or parts.fragment:
        return None
    return _path(unquote(parts.path))


def _docker_endpoints(runner, env):
    rows = _json_rows(runner(["docker", "context", "ls", "--format", _DOCKER_CONTEXT_FORMAT], env=env))
    endpoints = {}
    for row in rows:
        socket = _socket_path(row.get("endpoint"))
        if socket:
            names = endpoints.setdefault(socket, [])
            names.append(_required_text(row.get("name")))
    # LaunchAgent 可以通过 DOCKER_HOST 指向额外的本机引擎。仍只接受本机 socket。
    configured = _socket_path(os.environ.get("DOCKER_HOST"))
    if configured:
        endpoints.setdefault(configured, []).append("DOCKER_HOST")
    return endpoints


def _docker_values(data, pattern):
    try:
        items = data.decode("utf-8").splitlines()
    except UnicodeError as exc:
        raise ResourceDiscoveryError("Docker 采集结果包含无效字符") from exc
    if any(not pattern.fullmatch(value) for value in items) or len(set(items)) != len(items):
        raise ResourceDiscoveryError("Docker 采集结果包含无效或重复的资源身份")
    return items


def _docker_inspect(runner, command, identifiers, options):
    rows = []
    for offset in range(0, len(identifiers), _DOCKER_BATCH_SIZE):
        batch = identifiers[offset:offset + _DOCKER_BATCH_SIZE]
        rows.extend(_json_rows(runner(command + batch, **options)))
    return rows


def _docker_socket_missing():
    return ResourceDiscoveryError("本机 Docker socket 无监听", reason="socket_missing")


def _check_docker_socket(socket_path):
    try:
        mode = Path(socket_path).stat().st_mode
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _docker_socket_missing() from exc
    except OSError as exc:
        raise ResourceDiscoveryError("无法访问本机 Docker socket") from exc
    if not stat.S_ISSOCK(mode):
        raise _docker_socket_missing()


def _docker_socket_not_listening(socket_path):
    # 一些已停止的引擎会保留 socket 文件，只有确认没有监听才视为不可用。
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            probe.connect(socket_path)
    except OSError as exc:
        return exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ENOTSOCK, errno.ECONNREFUSED}
    return False


def _docker_inventory(runner, socket_path, source, env):
    # 显式传递已确认的本机 socket，避免 CLI 环境指向 SSH 或 TCP 端点。
    _check_docker_socket(socket_path)
    runner = _retry_timeout_once(runner)
    docker = ["docker", "--host", f"unix://{socket_path}"]
    options = {"env": env}
    try:
        listed = runner(docker + ["ps", "--all", "--quiet", "--no-trunc"], **options)
    except ResourceDiscoveryError as exc:
        if _docker_socket_not_listening(socket_path):
            raise _docker_socket_missing() from exc
        raise
    ids = _docker_values(listed, _DOCKER_ID)
    rows = _docker_inspect(runner, docker + ["inspect", "--type", "container", "--format",
                                           _DOCKER_CONTAINER_FORMAT], ids, options)
    if {_required_text(row.get("id")) for row in rows} != set(ids) or len(rows) != len(ids):
        raise ResourceDiscoveryError("容器在采集期间发生变化")

    records = []
    compose_groups = {}
    volume_consumers = {}
    unidentified_usage = False
    for row in rows:
        native_key = _key(source, row["id"])
        name = _required_text(row.get("name")).lstrip("/")
        if not name:
            raise ResourceDiscoveryError("容器名称无效")
        state = _state(row.get("state"))
        project = _text(row.get("compose_project"))
        service = _text(row.get("compose_service"))
        cwd = _path(row.get("working_dir"))
        mounts = row.get("mounts")
        if not isinstance(mounts, list) or any(not isinstance(mount, dict) for mount in mounts):
            raise ResourceDiscoveryError("容器挂载信息格式无效")
        bind_paths = set()
        for mount in mounts:
            if mount.get("type") == "bind":
                path = _path(mount.get("source"))
                if path:
                    bind_paths.add(path)
            if state != "inactive" and mount.get("type") == "volume":
                volume_name = _text(mount.get("name"))
                if volume_name:
                    volume_consumers.setdefault(volume_name, {})[native_key] = state
                else:
                    unidentified_usage = True
        records.append(_record(
            "container", "docker", native_key, name, state, source=source, location=cwd,
            metadata={"working_dir": cwd, "bind_paths": sorted(bind_paths),
                      "compose_project": project, "compose_service": service},
        ))
        if project:
            compose_groups.setdefault((project, cwd), {})[native_key] = state

    for (project, cwd), members in compose_groups.items():
        records.append(_record(
            "compose", "docker", _key(source, project, cwd), project,
            _group_state(members.values()), source=source, location=cwd,
            metadata={"working_dir": cwd, "container_keys": sorted(members)},
        ))
    try:
        volume_names = _docker_values(runner(docker + ["volume", "ls", "--quiet"], **options), _DOCKER_VOLUME)
        volume_rows = _docker_inspect(runner, docker + ["volume", "inspect", "--format", _DOCKER_VOLUME_FORMAT],
                                      volume_names, options)
        if {_required_text(row.get("name")) for row in volume_rows} != set(volume_names) \
                or len(volume_rows) != len(volume_names):
            raise ResourceDiscoveryError("Docker 卷在采集期间发生变化")
    except ResourceDiscoveryError as exc:
        raise _DockerVolumesUnavailable(exc, records) from exc
    for row in volume_rows:
        name = row["name"]
        consumers = volume_consumers.get(name, {})
        state = _group_state(consumers.values())
        if state == "inactive" and unidentified_usage:
            state = "unknown"
        records.append(_record(
            "volume", "docker", _key(source, name, _text(row.get("created_at"))), name,
            state, source=source,
            metadata={"container_keys": sorted(key for key, state in consumers.items() if state == "active")},
        ))
    return records


def _group_state(states):
    if "active" in states:
        return "active"
    return "unknown" if "unknown" in states else "inactive"


def _docker(runner):
    env = _docker_env()
    try:
        endpoints = _docker_endpoints(_retry_timeout_once(runner), env)
    except ResourceDiscoveryError as exc:
        return {"docker": _Source("docker", "Docker", [], str(exc), exc.reason)}
    result = {"docker": _Source("docker", "Docker", [])}
    with ThreadPoolExecutor(max_workers=4) as pool:
        scans = {}
        for socket, names in endpoints.items():
            source = f"docker:{_key(socket)}"
            label = "Docker · " + " / ".join(sorted(set(names)))
            scans[source] = pool.submit(
                _source, "docker", label,
                lambda socket=socket, source=source: _docker_inventory(runner, socket, source, env),
            )
        for source, scan in scans.items():
            result[source] = scan.result()
    return result


def discover_resources(runner=None):
    """返回资源快照及采集源状态；某个采集源失败时保留其他源的结果。"""
    runner = runner or _run
    with ThreadPoolExecutor(max_workers=5) as pool:
        orbstack = pool.submit(_source, "orbstack", "OrbStack", lambda: _orbstack(runner))
        lima = pool.submit(_source, "lima", "Lima", lambda: _lima_instances(_retry_timeout_once(runner)))
        colima = pool.submit(_source, "colima", "Colima", lambda: _colima(_retry_timeout_once(runner)))
        hdiutil = pool.submit(_source, "hdiutil", "macOS 磁盘映像", lambda: _disk_images(runner))
        docker = pool.submit(_docker, runner)
        instances = lima.result()
        disks = pool.submit(_source, "lima", "Lima 附加盘", lambda: _lima_disks(runner, instances.records))
        sources = {"orbstack": orbstack.result(), "lima": instances, "lima-disks": disks.result(),
                   "colima": colima.result(), "hdiutil": hdiutil.result(), **docker.result()}
    return (
        [record for source in sources.values() for record in source.records],
        {name: source.summary() for name, source in sources.items()},
    )


def discover_project_processes(runner=None):
    """返回当前用户可识别的进程工作目录，忽略交互 shell 和台账进程。"""
    runner = _retry_timeout_once(runner or _run)
    raw = runner(["lsof", "-nPl", "-a", "-d", "cwd", "-u", str(os.getuid()), "-F0pcn"],
                 allow_empty=True, require_complete=True)
    ignored_pids = {str(os.getpid()), str(os.getppid())}
    paths = set()
    pid = command = None
    for entry in raw.split(b"\0"):
        field = os.fsdecode(entry.lstrip(b"\n"))
        if field.startswith("p"):
            token = field[1:]
            pid = token if token.isascii() and token.isdecimal() else None
            command = None
        elif field.startswith("c"):
            command = Path(field[1:]).name.lstrip("-").casefold()
        elif field.startswith("n") and pid and command and pid not in ignored_pids \
                and command not in _SHELLS_AND_TOOLS:
            location = _path(field[1:])
            if location:
                paths.add(location)
    if raw and pid is None:
        raise ResourceDiscoveryError("进程工作目录采集格式无效")
    paths.discard("/")
    paths.discard(str(Path.home().resolve()))
    return paths
