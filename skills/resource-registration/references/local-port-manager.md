# 本机资源台账

适用于 macOS 本机端口与资源台账。Fuwu 提供应用发行包。本机资源登记和历史由面板的回环 HTTP 接口读写。

## 确认连接

优先使用用户指定的本机面板地址，或当前任务已验证的面板回环地址。没有已知地址时，从本机端口登记表只读解析系统记录，避免沿用另一台机器或上次运行的端口。

```sh
RESOURCE_API=$(python3 - <<'PY'
import json
from pathlib import Path

registry = Path.home() / "Library" / "Application Support" / "LocalPortManager" / "registry.json"
try:
    manager = json.loads(registry.read_text(encoding="utf-8"))["projects"]["local-port-manager"]
    port, = manager["ports"]
    if manager.get("system") is not True or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError()
except (KeyError, OSError, TypeError, ValueError):
    raise SystemExit("未能从本机登记表确认资源台账端口")
print(f"http://127.0.0.1:{port}")
PY
)
```

变量解析成功后，用 `GET /api/health` 核对回环服务的 `ok` 和 `version`，再用 `GET /api/resources?scope=registered` 确认资源接口可用。本机访问可用 `curl --noproxy '*' -fsS --max-time 5 "$RESOURCE_API/api/health"`。服务不可用时可读取已有观测或报告待核实状态，记录变更通过服务接口完成。

## 定位资源和项目

- `GET /api/resources` 支持 `scope=all|registered|discovered|archived` 和 `kind=vm|container|compose|volume|disk|directory`。`all` 包含已登记和待登记资源，归档记录通过 `scope=archived` 查询。响应含 `items`、`sources`、`scan`。待登记候选的 `id` 为 `null`，探测身份使用同一条候选上的 `kind`、`provider`、`native_key`。已登记对象用 `id` 读回和更新。
- `GET /api/resource-projects` 返回可关联项目，写入时使用它的 `id`。源自端口登记的 ID 形如 `port:原端口项目编号`。创建无端口项目使用 `POST /api/resource-projects`，请求体为 `{"name":"项目名称"}`。遇到重名先重新查询并核实身份。
- 目录归属中的 `port_project_ids` 来自端口项目绑定目录。资源更新保留这些派生关系。修改手工归属时，以最新的 `project_ids` 为基线，提交本次期望的完整归属集合。

## 写入、读回和活动查询

| 请求 | 用法 |
| --- | --- |
| `POST /api/resources` 登记探测对象 | 从同一候选复制 `kind`、`provider`、`native_key`，提交名称及所选 `project_ids`。来源、路径和探测元数据由服务填充。 |
| `POST /api/resources` 手工登记 | 目录示例为 `{"kind":"directory","provider":"filesystem","name":"构建目录","path":"/绝对路径/build","project_ids":[]}`。其他手工登记使用 `provider:"manual"` 和资源类型及名称，有可信路径时可提供磁盘路径。 |
| `PATCH /api/resources/{id}` | 提交变更的 `name`、`project_ids` 或虚拟盘的 `linked_vm_id`。省略 `linked_vm_id` 会保留关联。显式 `null` 用于解除关联。新增关联目标须为已登记且未归档的虚拟机，关联本身仅记录关系。 |
| `DELETE /api/resources/{id}` | 归档登记并保留历史。确认归档结果时，从 `scope=archived` 按 ID 读回。 |

同一身份的再次登记有可能恢复归档记录。恢复前核对已有手工归属和磁盘关联，并按服务允许的字段保留它们。探测型资源需要仍在发现快照中。已归档的关联虚拟机无法作为新的登记关联时，报告具体限制并保留旧档，避免用同名手工记录代替。

写入后从 `scope=registered` 或 `scope=archived` 按精确 ID 读回。超时或 HTTP 409 时，先查询同一身份和当前归属。HTTP 404 时核对目标记录或探测候选，HTTP 503 时核对服务及采集状态。

需要更新探测结果时，`POST /api/resources/scan` 返回 202，随后有限等待列表中出现新的 `scan.scanned_at` 且 `scan.scanning` 为假。核对 `scan.error` 和目标 `sources`。Docker 引擎未监听、目录不可访问或资源状态未知时，按实际观测报告。

`GET /api/resources/{id}/activity` 支持 `from`、`to` 和 `cursor`，时间以 Unix 秒计。按用户时区计算自然日或自然周的起止，使用 `next_cursor` 读取所需分页。统计指定区间时，用查询起止裁剪各活动时段，再对重叠时段取并集，归属变更只按事件列出。列表中的 `active_seconds_7d` 已汇总重叠时段，口径为截至当前时刻的滚动七天。
