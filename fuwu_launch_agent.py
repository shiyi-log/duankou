"""在当前 macOS 用户会话中切换并验证端口管理器的 LaunchAgent。"""

import http.client
import json
import os
import plistlib
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from xml.parsers.expat import ExpatError

from local_port_manager import default_registry_path


class LaunchAgentError(RuntimeError):
    """用户服务的配置、重启或恢复失败。"""


def _absolute(path):
    return Path(os.path.abspath(Path(path).expanduser()))


class LaunchAgent:
    def __init__(self, root: Path, label: str):
        if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", label):
            raise LaunchAgentError("LaunchAgent 标签无效")
        self.server = _absolute(root) / "current" / "server.py"
        self.label = label
        self.uid = os.getuid()
        self.domain = f"gui/{self.uid}"
        self.target = f"{self.domain}/{label}"
        self.plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"

    def _launchctl(self, action, *arguments, allow_missing=False):
        try:
            result = subprocess.run(
                ["/bin/launchctl", action, *map(str, arguments)],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LaunchAgentError(f"无法执行 launchctl {action}") from error
        if result.returncode == 0:
            return result.stdout
        if allow_missing and result.returncode == 113 and "Could not find service" in result.stderr:
            return None
        raise LaunchAgentError(f"launchctl {action} 失败（退出状态 {result.returncode}）")

    def _read_plist(self):
        try:
            descriptor = os.open(self.plist, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                mode = stat.S_IMODE(info.st_mode)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != self.uid or mode & 0o022:
                    raise LaunchAgentError("LaunchAgent 配置文件的所有者或权限无效")
                body = source.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise LaunchAgentError("LaunchAgent 配置文件过大")
            config = plistlib.loads(body)
        except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as error:
            raise LaunchAgentError("无法读取 LaunchAgent 配置") from error
        if not isinstance(config, dict) or config.get("Label") != self.label:
            raise LaunchAgentError("LaunchAgent 配置标签不符")
        return body, mode, config

    def _verify_config(self, config, entrypoint):
        arguments = config.get("ProgramArguments")
        if (
            not isinstance(arguments, list) or len(arguments) != 2
            or not isinstance(arguments[0], str) or not Path(arguments[0]).is_absolute()
            or not Path(arguments[0]).is_file() or not os.access(arguments[0], os.X_OK)
            or arguments[1] != str(entrypoint)
            or config.get("Program", arguments[0]) != arguments[0]
            or config.get("WorkingDirectory") != str(entrypoint.parent)
            or config.get("RootDirectory") is not None
        ):
            raise LaunchAgentError("LaunchAgent 的解释器、入口或工作目录与端口管理器不符")
        disabled = self._launchctl("print-disabled", self.domain)
        if config.get("Disabled") is True or re.search(
            rf'^\s*"{re.escape(self.label)}"\s*=>\s*(?:disabled|true)\s*$', disabled, re.MULTILINE,
        ):
            raise LaunchAgentError("LaunchAgent 已停用")

    def _current_job(self):
        output = self._launchctl("print", self.target, allow_missing=True)
        if output is None:
            return None
        fields = dict(re.findall(r"^\t([a-z ]+) = ([^\r\n]+)$", output, re.MULTILINE))
        match = re.search(r"^\targuments = \{\n((?:\t\t[^\n]*\n)*)\t\}$", output, re.MULTILINE)
        fields["arguments"] = [line[2:] for line in match[1].splitlines()] if match is not None else []
        return fields

    def _matches_job(self, job, config):
        arguments = config["ProgramArguments"]
        return (
            job is not None and job.get("type") == "LaunchAgent" and job.get("path") == str(self.plist)
            and job.get("program") == arguments[0] and job.get("arguments") == arguments
            and job.get("working directory") == config["WorkingDirectory"]
        )

    def _verified_job(self, config):
        job = self._current_job()
        if not self._matches_job(job, config):
            raise LaunchAgentError("当前用户会话未加载与配置匹配的端口管理器 LaunchAgent")
        return job

    def _system_port(self, pid):
        # 登记表由服务原子写入，读取快照即可确认正在服务的进程及端口。
        try:
            registry = json.loads(default_registry_path().read_text(encoding="utf-8"))
            entry = registry["projects"]["local-port-manager"]
            port, = entry["ports"]
            if entry.get("system") is True and entry["pid"] == int(pid) and type(port) is int and 1 <= port <= 65535:
                return port
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            return None
        return None

    def _healthy(self, port, expected_version):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/api/health")
            with connection.getresponse() as response:
                if response.status != 200:
                    return False
                body = response.read(4097)
            if len(body) > 4096:
                return False
            health = json.loads(body)
            return (
                isinstance(health, dict) and health.get("ok") is True
                and (expected_version is None or health.get("version") == expected_version)
            )
        except (OSError, ValueError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def _wait(self, config, expected_version, *, previous_pid=None):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = self._verified_job(config)
            pid = job.get("pid")
            if job.get("state") == "running" and pid and pid.isascii() and pid.isdecimal() and pid != previous_pid:
                port = self._system_port(pid)
                if port and self._healthy(port, expected_version) and self._verified_job(config).get("pid") == pid:
                    return
            time.sleep(0.2)
        raise LaunchAgentError("LaunchAgent 未及时启动并报告预期版本")

    def _replace_plist(self, body, mode):
        try:
            with tempfile.NamedTemporaryFile(dir=self.plist.parent, prefix=".duankou-launch-", delete=False) as output:
                temporary = Path(output.name)
                try:
                    os.fchmod(output.fileno(), mode)
                    output.write(body)
                    output.flush()
                    os.fsync(output.fileno())
                    os.replace(temporary, self.plist)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError as error:
            raise LaunchAgentError("无法原子写入 LaunchAgent 配置") from error

    def _bootstrap(self):
        self._launchctl("bootstrap", self.domain, self.plist)
        self._launchctl("kickstart", self.target)

    def _bootout(self):
        self._launchctl("bootout", self.target)
        # bootout 返回时旧进程可能还在退出，须等待 launchd 移除任务后再加载。
        deadline = time.monotonic() + 10
        while self._current_job() is not None:
            if time.monotonic() >= deadline:
                raise LaunchAgentError("等待 LaunchAgent 卸载超时")
            time.sleep(0.1)

    def restart(self, expected_version: str):
        _, _, config = self._read_plist()
        self._verify_config(config, self.server)
        job = self._verified_job(config)
        self._launchctl("kickstart", "-k", self.target)
        self._wait(config, expected_version, previous_pid=job.get("pid"))

    def adopt(self, legacy_server: Path, expected_version: str):
        legacy_server = _absolute(legacy_server)
        if (
            legacy_server == self.server or legacy_server.name != "server.py"
            or not legacy_server.is_file() or not self.server.is_file()
        ):
            raise LaunchAgentError("接管需要已存在的旧服务入口和受管版本入口")
        original, mode, legacy_config = self._read_plist()
        self._verify_config(legacy_config, legacy_server)
        legacy_job = self._verified_job(legacy_config)
        legacy_pid = legacy_job.get("pid")
        legacy_port = self._system_port(legacy_pid)
        if (
            not legacy_port or not self._healthy(legacy_port, None)
            or self._verified_job(legacy_config).get("pid") != legacy_pid
        ):
            raise LaunchAgentError("无法通过端口登记和健康检查确认旧的端口管理器服务")
        managed_config = {
            **legacy_config,
            "ProgramArguments": [legacy_config["ProgramArguments"][0], str(self.server)],
            "WorkingDirectory": str(self.server.parent),
        }
        try:
            self._replace_plist(plistlib.dumps(managed_config), mode)
            self._bootout()
            self._bootstrap()
            self._wait(managed_config, expected_version, previous_pid=legacy_pid)
        except (LaunchAgentError, KeyboardInterrupt) as error:
            try:
                self._replace_plist(original, mode)
                job = self._current_job()
                if self._matches_job(job, managed_config):
                    self._bootout()
                    job = None
                if job is None:
                    self._bootstrap()
                self._wait(legacy_config, None)
            except (LaunchAgentError, KeyboardInterrupt) as recovery_error:
                raise LaunchAgentError(f"LaunchAgent 接管失败，旧服务恢复失败（{recovery_error}）") from error
            raise LaunchAgentError(f"LaunchAgent 接管失败，已恢复旧服务（{error}）") from error
