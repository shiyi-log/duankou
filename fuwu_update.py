"""从 Fuwu 安装、升级和降级本地端口管理器。"""

import argparse
from contextlib import contextmanager
import fcntl
import filecmp
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile

from fuwu_catalog import Catalog, CatalogError, DEFAULT_BASE, version_key
from fuwu_launch_agent import LaunchAgent, LaunchAgentError


DEFAULT_ROOT = Path.home() / "Library" / "Application Support" / "LocalPortManager" / "installation"
REQUIRED_FILES = {
    "VERSION", "server.py", "portctl.py", "local_port_manager.py", "container_discovery.py",
    "project_discovery.py", "fuwu_update.py", "fuwu_catalog.py", "fuwu_launch_agent.py",
    "web/index.html",
}
MEMBER_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
PACKAGE_LIMIT = 32 * 1024 * 1024
MEMBER_LIMIT = 512


class UpdateError(RuntimeError):
    """本机安装状态无效，或版本切换失败。"""


def extract_release(archive_path, target, version):
    seen = set()
    total_size = 0
    with tarfile.open(archive_path, "r|gz") as archive:
        for member in archive:
            parts = member.name.split("/")
            folded_name = member.name.lower()
            if (
                not all(MEMBER_COMPONENT.fullmatch(part) for part in parts)
                or folded_name in seen
                or len(seen) >= MEMBER_LIMIT
                or not (member.isdir() or member.isreg())
                or member.issparse()
            ):
                raise UpdateError("安装包含有无效、重复或不支持的路径")
            seen.add(folded_name)
            total_size += member.size
            if member.size < 0 or total_size > PACKAGE_LIMIT:
                raise UpdateError("安装包解压大小超出限制")
            destination = target.joinpath(*parts)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, destination.open("xb") as output:
                    shutil.copyfileobj(source, output)

    if not all((target / path).is_file() for path in REQUIRED_FILES):
        raise UpdateError("安装包缺少运行所需的文件")
    if (target / "VERSION").read_bytes() != f"{version}\n".encode("ascii"):
        raise UpdateError("安装包中的 VERSION 与发行版本不符")


class Installation:
    def __init__(self, root):
        self.root = root.expanduser().resolve()
        self.releases = self.root / "releases"
        self.current = self.root / "current"
        self.agent_file = self.root / "launch-agent"

    @contextmanager
    def _lock(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / ".update.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def active_version(self):
        try:
            link = self.current.readlink()
        except FileNotFoundError:
            return None
        version = link.name
        if link != Path("releases") / version:
            raise UpdateError("current 未指向本机的版本目录")
        version_key(version)
        target = self.releases / version
        if self.releases.is_symlink() or target.is_symlink() or not (target / "server.py").is_file():
            raise UpdateError("当前版本目录不完整")
        return version

    def _set_active(self, version):
        if version is None:
            self.current.unlink()
            return
        # 新旧版本目录与切换链接位于同一文件系统，替换期间始终可读取完整版本。
        with tempfile.TemporaryDirectory(prefix=".switch-", dir=self.root) as staging:
            link = Path(staging) / "current"
            link.symlink_to(Path("releases") / version)
            link.replace(self.current)

    def _activate(self, version, previous):
        agent = None
        if self.agent_file.exists():
            agent = LaunchAgent(self.root, self.agent_file.read_text(encoding="utf-8").strip())
        try:
            self._set_active(version)
            if agent is not None:
                agent.restart(version)
        except (LaunchAgentError, OSError, KeyboardInterrupt) as error:
            if self.active_version() != version:
                raise
            self._set_active(previous)
            if agent is not None and previous is not None:
                try:
                    agent.restart(previous)
                except (LaunchAgentError, KeyboardInterrupt) as recovery_error:
                    raise UpdateError(f"已恢复版本链接 {previous}，但服务恢复失败：{recovery_error}") from error
            restored = previous or "尚未安装"
            raise UpdateError(f"切换至 {version} 失败，已恢复原状态 {restored}：{error}") from error

    def _stage(self, catalog, release):
        version = release["version"]
        self.releases.mkdir(exist_ok=True)
        if self.releases.is_symlink():
            raise UpdateError("releases 必须是本机安装目录中的普通目录")
        target = self.releases / version
        with tempfile.TemporaryDirectory(prefix=".install-", dir=self.root) as staging:
            archive = Path(staging) / "release.tar.gz"
            digest = catalog.download(release, archive)
            payload = Path(staging) / "payload"
            payload.mkdir(mode=0o700)
            extract_release(archive, payload, version)
            (payload / ".artifact-sha256").write_text(digest + "\n", encoding="ascii")

            if target.is_symlink():
                raise UpdateError(f"版本目录 {version} 无效")
            if target.exists():
                for verified in payload.rglob("*"):
                    installed = target / verified.relative_to(payload)
                    if installed.is_symlink() or (
                        verified.is_dir() and not installed.is_dir()
                    ) or (
                        verified.is_file()
                        and (not installed.is_file() or not filecmp.cmp(verified, installed, shallow=False))
                    ):
                        raise UpdateError(f"本机已有的 {version} 与 Fuwu 制品不一致")
                return
            payload.rename(target)

    def change(self, catalog, action, requested=None):
        with self._lock():
            previous = self.active_version()
            if action == "install" and previous is not None:
                raise UpdateError(f"已安装 {previous}，请使用 upgrade 或 downgrade")
            if action != "install" and previous is None:
                raise UpdateError("请先安装端口管理器")
            release = catalog.version(requested) if requested is not None else catalog.latest()
            version = release["version"]
            if action == "upgrade" and version_key(version) <= version_key(previous):
                return f"当前版本 {previous}，stable 指向 {version}，无需升级。"
            if action == "downgrade" and version_key(version) >= version_key(previous):
                raise UpdateError(f"降级目标必须低于当前版本 {previous}")
            self._stage(catalog, release)
            self._activate(version, previous)
            return f"当前版本已切换至 {version}。"

    def adopt(self, label, legacy_server):
        with self._lock():
            version = self.active_version()
            if version is None:
                raise UpdateError("请先安装端口管理器")
            agent = LaunchAgent(self.root, label)
            with self.agent_file.open("x", encoding="utf-8") as marker:
                marker.write(label + "\n")
            try:
                agent.adopt(legacy_server, version)
            except (LaunchAgentError, OSError, KeyboardInterrupt):
                self.agent_file.unlink()
                raise

    def run(self):
        version = self.active_version()
        if version is None:
            raise UpdateError("请先安装端口管理器")
        server = self.releases / version / "server.py"
        os.execv(sys.executable, [sys.executable, str(server)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="独立安装目录")
    parser.add_argument("--base-url", default=DEFAULT_BASE, help="Fuwu 下载入口")
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install", help="首次安装，可指定 Fuwu 历史稳定版")
    install.add_argument("--version")
    commands.add_parser("upgrade", help="升级至 Fuwu stable 指向的较新版本")
    downgrade = commands.add_parser("downgrade", help="降级至指定的 Fuwu 历史稳定版")
    downgrade.add_argument("version")
    commands.add_parser("versions", help="列出 Fuwu 已发布的稳定版本")
    commands.add_parser("status", help="显示本机安装的当前版本")
    commands.add_parser("run", help="以前台方式运行当前版本的面板")
    adopt = commands.add_parser("adopt-launch-agent", help="将已有 macOS 用户服务切换至版本目录")
    adopt.add_argument("label")
    adopt.add_argument("--legacy-server", type=Path, default=Path(__file__).resolve().with_name("server.py"))
    args = parser.parse_args(argv)

    try:
        installation = Installation(args.root)
        if args.action == "status":
            print(installation.active_version() or "尚未安装")
        elif args.action == "run":
            installation.run()
        elif args.action == "adopt-launch-agent":
            installation.adopt(args.label, args.legacy_server)
            print(f"LaunchAgent {args.label} 已使用受管理版本。")
        else:
            catalog = Catalog(args.base_url)
            if args.action == "versions":
                for release in catalog.versions():
                    print(release["version"])
            else:
                print(installation.change(catalog, args.action, getattr(args, "version", None)))
    except (CatalogError, UpdateError, LaunchAgentError, OSError, EOFError, ValueError, tarfile.TarError) as error:
        print(f"端口管理器更新失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
