# 本地端口管理器项目台账

## 项目与基线

本项目在 macOS 管理项目端口登记、监听状态及受管启动。组织仓库 `shiyi-work/duankou` 的 `main` 为权威分支，个人仓库 `shiyi-log/duankou` 承载开发分支、发行镜像与 Fuwu 下载。同步和补跑步骤见 [发布说明](README.md#发布)。

### 历史基线

截至 2026-12-12 接入前，远端基线为 `8de22ae`，已发布 `v1.0.0` 和 `v1.0.1` 两个源码版。

截至 2026-12-17 08:16 +08:00，`git status --short --branch` 显示 `codex/disk-usage-1-3-0` 工作区干净，当前开发基于远端 `main` 的 `231dd61`，含轮转队列与重启时序修复。当前 PR #6 最终候选等待必需检查。版本为 `1.3.0`。本机健康接口仍为 `1.2.0`。新版尚未发布。

## 里程碑与版本

| 范围 | 实现与发布依据 | 数据迁移 |
| --- | --- | --- |
| Fuwu 发行制品 | `VERSION` 派生标签，GitHub Release 工作流构建安装包、清单和摘要 | 无 |
| 本机升级与降级 | `fuwu_update.py` 更新 `current`，接管 LaunchAgent 后重启并核验版本 | 继续使用同一份登记表 |
| 首次线上同步 | 在 Fuwu 登记 `duankou` 后，手工导入首个符合清单协议的正式版 | 无 |
| 双版本验收 | `1.0.2` 作为首次接入版本，`1.0.3` 作为稳定版升级目标 | 无 |
| 资源台账 `1.1.0` | 发现和登记虚拟机、Docker、虚拟盘及目录，保存归属与活跃历史 | 保持原端口数据格式，初始化独立 `resources.sqlite3` 并导入既有目录关联 |
| 目录发现 `1.2.0`（已发布） | 合并采集可靠性和目录管理两个阶段。识别 Git 主仓库、工作树与候选路径，保留人工确认 | SQLite 新增 `directory_settings`、`ignored_directories` 和 `port_directory_bindings`。分类保存在原有 metadata 中，端口登记格式不变 |
| 目录占用 `1.3.0`（本地开发） | 独立后台测量、占用和增长排序、历史趋势 | 新增 directory_usage_samples 表，旧版可继续读取原有数据 |

## 接口约定

| 方法与路径 | 访问 | 约定 |
| --- | --- | --- |
| `GET /api/health` | 本机匿名 | 200，继续返回 `ok`、`host`，增加启动时读取的 `version` |
| `GET /api/downloads/duankou/stable/latest.json` | Fuwu 匿名 HTTPS | 当前 stable 指针。普通升级仅选择更新版本 |
| `GET /api/downloads/duankou/versions.json` | Fuwu 匿名 HTTPS | 历史稳定版目录。安装器从中选择显式指定的版本 |
| `GET /api/downloads/duankou/{version}/{filename}` | Fuwu 匿名 HTTPS | 已发布的清单、摘要和不可变制品。客户端失败时保留当前安装 |
| `GET /api/resources` | 本机匿名 | 200，资源列表及探测状态。查询参数 `kind`、`scope` |
| `POST /api/resources` | 本机匿名、校验请求来源 | 201，登记发现的资源或手工登记。参数错误为 400，重复登记为 409 |
| `PATCH /api/resources/{id}`、`DELETE /api/resources/{id}` | 本机匿名、校验请求来源 | 200，更新资源或归档。资源不存在为 404 |
| `GET /api/resources/{id}/activity` | 本机匿名 | 200，以 `from`、`to`、`cursor` 查询活动和归属变更。资源不存在为 404 |
| `GET /api/resource-projects`、`POST /api/resource-projects` | 本机匿名、写入校验请求来源 | 200 列出项目，201 创建无端口项目 |
| `POST /api/resources/scan` | 本机匿名、校验请求来源 | 202，接受后台资源扫描请求 |
| `PATCH /api/resources/directories/settings` | 本机匿名、校验请求来源 | 200，提交 roots 绝对路径列表、空数组或 null，返回当前和默认范围及忽略列表。配置无效为 400 |
| `POST /api/resources/directories/batch` | 本机匿名、校验请求来源 | 200，按 action 对 1 至 100 条 items 执行登记、忽略或取消忽略，返回 count 和 ids。无效参数为 400，候选失效为 404，身份或归属冲突为 409，整批回滚 |
| `GET /api/resources/directories/usage` | 本机匿名 | 200，返回 scan、volume、summary 及以资源 ID 为键的 items。bytes、change_7d、baseline_at 可为空，时间为 Unix 秒 |
| `POST /api/resources/directories/usage` | 本机匿名、校验请求来源 | 空对象，202 返回 accepted。已有任务或无目录为 false。额外字段为 400，跨来源为 403，台账不可用为 503 |

目录扩展沿用 `server.py` 的回环地址及来源校验。`resource_monitor.py` 的 `handle_resource_request` 处理 JSON 请求，存储错误返回 503。`GET /api/resources` 增加 directory_settings、目录路径状态和建议归属。单项登记和修改支持 category。字段及请求示例见[目录接口说明](skills/resource-registration/references/local-port-manager.md#目录发现与批量操作)。

## 资源台账决策与边界

- 探测仅访问本机资源。Docker 仅连接本机 Unix socket，归档仅更改台账。虚拟盘按已确认的挂载或实际附加状态计时。
- 资源历史从首次登记后开始。采集失败、权限不足和休眠断档按「未知」处理。目录活动只保存登记根及聚合时间。
- 数据库与安装目录分离。发布验收需确认降级至 `1.0.4` 后端口功能可用，重新升级后能读出先前的资源记录。

## 验收与后续记录

- 2026-12-12 用隔离的 Fuwu HTTP 服务、SQLite 和内存对象存储发布测试包，使用 macOS Python 3.9.6 完成 `1.0.2 → 1.0.3 → 1.0.2`。每次启动检查面板及健康版本，测试端口和登记一致，Fuwu stable 保持 `1.0.3`。
- 2026-12-12 首次实机接管验证了失败恢复。launchd 记录显示旧任务尚在卸载时重新加载被拒绝。加入有界等待后，重新接管成功，面板健康接口报告 `1.0.2`，原面板端口和全部 49 条项目登记经核对一致。
- 后端和安装器使用 `python3 -m unittest discover -v`，前端使用 `node --test web/tests/*.test.mjs`。正式发布由 tag 工作流记录构建和校验。
- 线上验收需分别核对 GitHub 发行制品、Fuwu stable 与历史目录、Mac 实际运行版本及端口登记。
- `1.1.0` 的自动化测试、本机资源探测验收、GitHub CI、Fuwu 正式发布与回退演练按各自证据记录，当前待验收。
- 2026-12-12 `1.1.0` 的 Python 3.9 共 104 项测试、前端 41 项测试及 GitHub 正式构建通过。隔离环境验证了真实 Fuwu HTTP 安装链、目录文件事件、虚拟盘挂载及回退后数据恢复。
- 2026-12-12 `1.1.1` 修正编辑虚拟盘时的已归档虚拟机关联保留，以及 macOS 等价虚拟盘路径的匹配。Chrome 复验了未更改关联及显式解除两条路径，SQLite 格式保持兼容。

### 2026-12-17 目录管理验证

- `/usr/bin/python3 -m unittest discover -q`（3.9.6）及 `python3 -m unittest discover -q`（3.15.2）各通过 134 项。`node --test web/tests/*.test.mjs` 通过 47 项。`node --check` 检查两个页面入口通过。`quick_validate.py` 验证仓库与个人技能副本通过。
- 隔离 Chromium 验证桌面和小屏布局、跨页选择及确认。使用临时 SQLite、实际请求处理函数和目录扫描器，模拟端口项目、监听和外部采集，验证单项登记、批量登记、忽略恢复、移动提示和关闭发现。HTTP 测试另覆盖跨来源拒绝与写入读回。
- 05:39 +08:00 只读核对旧服务目录清单与本机扫描结果。已登记 46 个，其中 36 个有效、10 个缺失。默认范围额外得到 59 个候选，含 27 个工作树。两个常用项目根下一级 Git 仓库共 29 个，已登记 17 个、候选 12 个。该观测不保证未来数量或全盘覆盖。旧服务的进程与 Docker 采集曾自行恢复，暂时无法确认原超时诱因。
- 使用 `scripts/package_release.py` 的运行文件清单在临时 Git 仓库构建 `1.2.0`，校验摘要，用 `fuwu_update.extract_release` 解包并从安装目录导入服务。用基线 `resource_store.py` 和新代码对临时数据库完成 `1.1.1 → 1.2.0 → 1.1.1 → 1.2.0` 读写，原有归属和历史、新增分类、扫描范围与忽略项均保留。

### 2026-12-17 正式发布与空间统计开发

- [PR #5](https://github.com/shiyi-log/duankou/pull/5) 的候选提交 `284f4c8` 修复首次导入缺失路径后被符号链接替换的误计问题。独立复审通过，必需的 Shiyi PR Agent 结论 neutral，额外云端 Codex 审查额度不足。[主分支 CI](https://github.com/shiyi-log/duankou/actions/runs/49916747339) 和[发行流程](https://github.com/shiyi-log/duankou/actions/runs/49917127489) 均成功，标签 `v1.2.0` 与 Fuwu stable 均核对为 `231dd61`。本机升级后原有登记、资源归属与历史均保留。因文件描述符软上限不足，单独调整本机用户启动任务为 4096，正式包未更改该默认设置。
- `1.3.0` 使用 `usage_monitor.py` 独立调度。按设备、文件编号及根目录集合比对历史，完整测量的集合不同则不计算合计变化。缺测不补零。APFS 克隆共享块可能重复计量，不作为清理依据。
- 本地执行 `/usr/bin/python3 -m unittest discover -q` 和 `python3 -m unittest discover -q`，Python 3.9.6 与 3.15.2 各通过 166 项。前端 `node --test web/tests/*.test.mjs` 通过 52 项。隔离 Chrome 验证桌面、小屏、排序、趋势和错误状态。临时库验证旧版读回及模拟七天基线。备份副本试算包含缺失路径时的去重合计，真实七天增长尚无基线。初轮为 66 个登记目录测量 56 个完整项，按嵌套目录与硬链接去重后合计 61,691,256,832 B，路径缺失的 10 项保持未统计。本地和远端复审提出的限额队列饥饿、归档后旧编号、失败读数覆盖、重启重试时序、排队子项顺序、队列未结束、私有常量跨模块引用、超限标记丢失及无目录时样本过期问题均已修复并增加回归。最终 PR 审查和 CI 状态以最终候选 SHA 为准。

## 风险与后续工作

- 扫描仅覆盖配置范围，存在深度、时间和数量限制。疑似移动仅提示。识别异常时不自动改绑、删除或释放端口。现有数据库回退演练未涵盖旧版对已替换路径的重新采集。
- 后续发布需单独验证 GitHub CI、Fuwu 发行包和本机升级。真实长期采样及工作树清理评估仍待后续验证。

## 变更记录

- 2026-12-17 记录 1.2.0 正式发布、本机 20 个目录登记及 v1.3.0 空间统计开发与临时数据库测量。

- 2026-12-17 在本地实现目录发现与批量登记，更新登记技能及验证记录。详见 [更新记录](CHANGELOG.md)。
- 2026-12-12 开始扩展资源台账时，`main` 与 `origin/main` 同在 `9393cf2`，版本为 `1.0.4`，当时计划升级至 `1.1.0`。

- 2026-12-12 接入 Fuwu 稳定版发行和本机版本切换，详见 [更新记录](CHANGELOG.md)。
- 2026-12-12 增加资源台账版本和接口，保留原端口与 Fuwu 发行契约。
