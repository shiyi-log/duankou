"""将受限目录发现结果与台账身份核对，生成只读路径状态和登记建议。"""

import hashlib
import os
from pathlib import Path
import stat


def directory_status(path, identity):
    """路径存在仍需比对登记时的设备和文件编号，防止把新目录的活动记入旧档。"""
    path = Path(path)
    try:
        current = path.stat()
    except FileNotFoundError:
        if path.parts[:2] == ("/", "Volumes") and len(path.parts) >= 3:
            volume = Path(*path.parts[:3])
            if not volume.is_mount():
                return "unmounted"
        return "missing"
    except NotADirectoryError:
        return "replaced"
    except PermissionError:
        return "inaccessible"
    except OSError:
        return "unknown"
    if not stat.S_ISDIR(current.st_mode):
        return "replaced"
    if None in identity:
        # 首次导入时缺失的路径必须先由端口同步回填身份，不能把链接目标当作原目录。
        try:
            return "replaced" if path.resolve(strict=True) != path else "unknown"
        except (OSError, RuntimeError):
            return "unknown"
    if (current.st_dev, current.st_ino) != identity:
        return "replaced"
    if not os.access(path, os.R_OK | os.X_OK):
        return "inaccessible"
    return "ok"


def _owner_suggestion(main_path, owners):
    # 只有工作树的主仓库已登记且归属唯一时才预选。目录名相同不足以证明归属。
    if main_path:
        try:
            info = Path(main_path).stat()
        except OSError:
            return []
        projects = owners.get((info.st_dev, info.st_ino), [])
        if len(projects) == 1:
            return list(projects)
    return []


def reconcile_directories(registered, identities, discovered, projects, ignored):
    """返回按登记编号索引的观测和候选。移动目标只作提示，不改写端口路径和历史。"""
    by_identity = {(row["device"], row["inode"]): row for row in discovered}
    active_projects = {p["id"] for p in projects if not p["archived"]}
    owners, observations = {}, {}
    excluded = set(ignored)
    for item in registered:
        resource_id, path = item["id"], item["path"]
        excluded.add(path)
        identity = identities.get(resource_id, (None, None))
        match = by_identity.pop(identity, None)
        if item["archived"]:
            continue
        status = directory_status(path, identity)
        moved_to = None
        if match and status in {"missing", "replaced"} and path != match["path"]:
            moved_to = match["path"]
            if status == "missing":
                status = "moved"
        if status == "ok" and None not in identity:
            owners[identity] = sorted(active_projects.intersection(item["project_ids"]))
        observations[resource_id] = {
            "directory_status": status, "moved_to": moved_to,
            "category": (match or {}).get("category", "other"),
            "main_path": (match or {}).get("main_path"), "markers": (match or {}).get("markers", []),
        }

    candidates = {}
    for identity, row in by_identity.items():
        if row["path"] in excluded:
            continue
        suggested = _owner_suggestion(row["main_path"], owners)
        # 路径复用、推断分类和建议归属变化时，使旧选择失效。
        fingerprint = (row["path"], identity, row["category"], row["main_path"], suggested)
        key = hashlib.sha256(repr(fingerprint).encode()).hexdigest()
        candidates[key] = {
            **row, "kind": "directory", "provider": "filesystem", "source": "directories",
            "native_key": key, "state": "unknown", "directory_status": "ok",
            "suggested_project_ids": suggested,
        }
    return observations, candidates
