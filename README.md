# 本地端口管理器

面向 macOS 的本机端口与资源台账。登记项目端口、虚拟机、Docker 资源、虚拟盘和目录，查看运行状态、归属和活跃历史。登记保存在用户目录，服务停止后仍可恢复。

当前代码版本见 [VERSION](VERSION)，已发布的安装包和校验值见 [GitHub Releases](https://github.com/shiyi-log/duankou/releases)。

[![CI](https://github.com/shiyi-work/duankou/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shiyi-work/duankou/actions/workflows/ci.yml)

## 功能

- 查看本机 TCP 监听端口、进程、PID、项目归属和登记状态。
- 管理器在后台每 15 秒扫描一次；面板每 5 秒读取最新快照，也可立即触发扫描。
- 只读识别 Docker 发布端口对应的 Compose 项目、服务和容器名；监听工作目录恰好是 Git 仓库根目录时，也显示项目目录名。
- 为项目登记一个或多个专属端口；端口已被占用或已分配时拒绝登记。
- 登记并绑定项目目录；检查监听进程是否归属对应项目。
- 受管启动前检查端口登记和占用情况，并监测本次启动的进程组是否监听未登记端口；可按有限次数自动保活。
- 通过资源台账登记探测到的本机资源或手工添加资源，查看项目归属和活跃历史。
- 不需要登录；服务仅绑定 `127.0.0.1`。
- 用户级注册表位于 `~/Library/Application Support/LocalPortManager/registry.json`，不会写入本仓库。

## 运行

要求 macOS、Python 3.9 或更高版本，以及系统自带的 `lsof`。

```sh
python3 server.py
```

启动时会输出本机访问地址。打开该地址即可使用面板。停止服务不会释放登记端口；从面板显式删除项目登记后才会释放。

## 资源台账

在面板中打开「资源台账」，按资源类型、项目、登记状态或活跃状态筛选。可从发现列表登记，或手工填写资源。资源可绑定现有端口项目，也可绑定在资源台账新建的无端口项目。同步现有端口项目的目录关联时，会保留同一目录已有的多个项目。资源详情显示最近活跃时间、最近七天累计时长、活动时间线和归属变更记录。归档保留历史。

| 类型 | 探测来源与活跃判断 |
| --- | --- |
| 虚拟机 | OrbStack、Lima、Colima。确认虚拟机运行时计时，暂停或停止时结束 |
| Docker | 本机 Unix socket，指向同一 socket 的上下文合并。容器运行、Compose 任一成员运行、卷被运行容器挂载时分别计时 |
| 虚拟盘 | macOS 磁盘映像和 Lima 附加盘。确认已挂载、附加到运行的虚拟机或由运行容器使用时计时 |
| 目录 | macOS FSEvents 观察已登记目录中的文件新增、修改和移动。本机进程工作目录、Compose 工作目录和容器绑定挂载可提供运行信号 |

资源状态每 60 秒独立采集，也可手动刷新。活跃记录从登记后开始。探测失败、缺少权限或长时间断档时显示「未知」，计时截至上一次成功观测。目录按五分钟空闲间隔合并文件活动，文件、进程和容器活动的重叠时长只计一次。文件系统活动只记录目录及时间，子文件名和内容留在原目录。

资源登记和历史存放在 `~/Library/Application Support/LocalPortManager/resources.sqlite3`。端口登记仍通过 `registry.json` 读取和写入。降级到 `1.0.4` 可以继续使用端口面板，重新升级到 `1.1.0` 后可读取此前的资源历史。资源探测只读，登记和归档只修改台账。

### 磁盘空间

进入「资源台账」查看台账所在卷的容量和剩余空间。点击「按目录占用查看」可按磁盘占用或近 7 天变化排序，目录详情提供近 30 个本机自然日的趋势图。点击「刷新统计」可手动启动一轮后台测量。

- 仅测量已登记且未归档的目录。首次成功读取登记范围后自动测量，通常每 24 小时更新一次，范围变化后下次资源采集会重新排队。重启后复用已有同一范围样本。手动刷新不会并发启动多轮。
- 按文件系统分配块估算，目录单项含子目录及隐藏文件。合计对嵌套目录和硬链接去重。不会跟随符号链接、跨文件系统或读取文件内容。APFS 克隆共享的底层块可能重复计入，目录占用不能直接用作可释放空间。
- 路径缺失、无权访问、身份变化或超过上限时，面板明确标注未完成项。合计只含完整测量的目录。单轮预算为 300 秒、500 万条目、50 万个多链接文件身份及 64 层递归。未开始的独立目录优先轮转，约 15 分钟后重试。单个超大目录可能反复无法完整测量，其余目录将分轮优先测量，大目录移到队尾。单独登记在大型父目录下的子目录可以独立测量。
- 七天变化取本次采样前 7 天及其前 24 小时内最近的有效基线，只比较相同身份。合计还须登记范围及本轮完整测量的目录集合均一致。数据不足时显示空值。原始样本滚动保留 31 天，图表按本机自然日展示每日最后一次可比结果。
- macOS 用户启动任务需要足够的文件描述符。若 FSEvents 日志提示错误 24，核对该用户任务的 `SoftResourceLimits.NumberOfFiles`，避免为单项服务修改全局上限。

### 发现和核对目录

在「资源台账」中选择「待登记」，按类型筛选「目录」。逐项查看路径、识别依据和主仓库，勾选后可批量登记或忽略。每批最多 100 项。要调整单项分类或项目归属，点击该行「登记」。已有关联的端口项目继续自动同步，共享目录保留全部归属。已归档的目录不会作为新候选出现。

- **扫描范围**　默认检查 `~/Documents`、`~/Documents/ChatGPT`、`~/.codex/worktrees`、`~/.codex/private` 及各自下两级，另检查 `/private/tmp` 中属于当前用户的一级子目录。可在「目录设置」中指定最多 32 个绝对路径、恢复默认范围或取消忽略。清空范围只停用新目录发现，已登记目录继续监听。
- **识别依据**　读取 Git 目录标志、工作树双向指针及常见项目清单的存在性，也识别范围内的进程工作目录、容器挂载和 Compose 工作目录。跳过子目录符号链接、隐藏目录、依赖及构建缓存。识别到项目的子目录后停止向下扫描。每轮最多检查 3,000 个目录、20,000 个目录项，并在遍历中检查 2 秒时间预算。权限不足或达到上限时保留部分结果并提示。空列表仅说明当前范围内没有可见候选。
- **工作树归属**　只有 Git 双向指针吻合且已登记的主仓库有唯一有效归属时，才建议该项目。提交前仍可调整。登记时复核文件身份、主仓库指针和建议归属，过期或重复的选择会让整批回滚。手工登记的分类优先于扫描推断。
- **路径异常**　点击「路径异常」核对原路径、可能的新位置与关联项目。区分缺失、同一设备及文件编号匹配的疑似移动、原位置被替换、无权访问及卷可能未挂载。跨卷移动、超出扫描范围的移动或文件编号复用需要人工核对。面板不自动改绑、归档、删除文件或释放端口。
- **采集不完整**　进程及本机 Docker 采集遇到命令超时按来源限次重试。卷查询失败时保留已验证的容器信息。缺少充分证据时，活跃状态显示待确认。

## 通过 Fuwu 安装、升级和降级

在本仓库目录运行以下命令。安装包来自 Fuwu 的 `duankou` 稳定频道，下载无需登录。

```sh
python3 fuwu_update.py versions
python3 fuwu_update.py install
python3 fuwu_update.py status
python3 fuwu_update.py upgrade
python3 fuwu_update.py downgrade 1.0.2
```

首次安装可用 `install --version X.Y.Z` 选择稳定频道的历史版本。升级只接受比当前安装更新的 stable 版本。降级只接受明确指定的较早稳定版，Fuwu 的 stable 指针维持原值。可降级范围以 `versions` 输出为准。GitHub 的 `v1.0.0` 和 `v1.0.1` 是旧的源码发布。

安装器校验 Fuwu 的清单、`SHA256SUMS` 和安装包后，将代码安装到 `~/Library/Application Support/LocalPortManager/installation/releases/`。切换采用原子替换 `current` 链接，保留历史版本目录。各版本共用原有的 `registry.json`，项目端口登记随版本切换继续有效。

如果面板已有 macOS LaunchAgent，可在首次安装后接管该服务。命令会检查旧配置和正在运行的面板。把示例标签替换为自己的 LaunchAgent 标签，并从旧服务入口所在的仓库运行。之后每次切换都会重启服务并核验运行版本，启动失败会恢复上一版。

```sh
python3 fuwu_update.py adopt-launch-agent com.shiyi.localportmanager
```

手工启动时，退出原来的前台进程，再运行 `python3 fuwu_update.py run` 启动当前版本。未接管 LaunchAgent 时，切换影响下一次启动。安装后也可以用安装目录下的 `current/fuwu_update.py` 执行更新。

## 端口使用约定

1. 使用前先登记端口，并把端口配置写入对应项目。
2. 项目登记必须绑定本地项目目录；受管启动会固定从该目录启动。
3. 项目只能使用自己登记的端口，不能临时改用其他项目的端口或未登记端口。
4. 对未登记的监听端口，先确认其项目归属；不要仅凭端口号结束进程。
5. 如果首选端口被占用，为项目登记另一个空闲端口后再更新配置。

面板用于本机登记、校验和审计。端口登记会在服务停止后继续保留。面板不会接管其他进程，也不会自动终止占用端口的服务。管理器的使用权校验只确认端口登记给哪个项目，不代表端口当前空闲；启动前应使用 `portctl.py check` 或受管 `run` 检查占用情况。

Docker 名称和 Git 根目录名是监听扫描得到的发现线索，面板会标为“探测发现 · 待登记”，不会自动写入项目登记或改变端口所有权。Docker 仅按运行中容器的 TCP 发布端口匹配已知代理监听；原生进程仅当工作目录恰好等于 Git 仓库根目录时才显示目录名。容器元数据不可读、目录不匹配或扫描失败时，面板保留未分配/上次成功快照并显示扫描状态，不会猜测归属或停止进程。

受管启动会将项目工作目录固定为登记目录，并监测本次启动的进程组。它不是操作系统级端口隔离：绕过管理器启动、脱离该进程组运行或在扫描间隔内短暂监听的程序，不能保证被受管启动拦截；面板会报告扫描时观察到的未登记监听。已有监听只有在其工作目录与登记目录相同，或位于登记目录下且 Git 仓库根目录恰好等于登记目录时，才可能被认作该项目。文件系统根目录和用户主目录不能用于认领监听。

## 受管启动与保活

```sh
# 查看项目编号和登记端口
python3 portctl.py status

# 登记时绑定项目目录
python3 portctl.py register --name "订单 API" --ports 8300,8301 --path "/Users/用户名/Projects/order-api"

# 检查端口属于该项目且当前没有被占用
python3 portctl.py check --project <项目编号> --ports 8300

# 受管启动，并在退出后最多重启五次
python3 portctl.py run --project <项目编号> --ports 8300 --keepalive -- python3 app.py
```

`POST /api/projects/{id}/validate` 只确认登记归属，不检查端口是否空闲。`check` 会同时检查登记归属和当前监听；`run` 启动前也会执行这两项检查。`run` 只会监测和停止本次创建的进程组；发现该组监听未登记端口时，会停止本次启动并退出，不会结束系统中的其他进程。`--keepalive` 的默认上限为五次重启。

旧登记如果没有绑定目录，可用 `python3 portctl.py bind --project <项目编号> --path "/项目目录"` 绑定后再受管启动。目录变更需先释放原登记并重新登记。

## 验证

```sh
python3 -m unittest discover -v
node --test web/tests/*.test.mjs
```

## 发布

[组织仓库](https://github.com/shiyi-work/duankou) 的 `main` 是发布基线。开发分支从 `shiyi-log/duankou` 提交 PR 到组织仓库。两端的 GitHub Fork 关系与发布方向相反。PR、主分支和发布前检查使用 Ubuntu 24.04，运行 Python 3.9 和最新稳定版 Python 测试、前端测试和试打包。

Linux 会跳过依赖 macOS FSEvents 和文件系统路径查询的测试。合并前在本地 Mac 对实际合并候选运行完整检查，发布前对锁定的组织提交复验。分别将 `PYTHON` 指向 Python 3.9 和最新稳定版解释器，例如 `PYTHON=python3.9 bash scripts/check_ci.sh`，确认没有跳过平台专属测试。

### 单人维护下的独立审查

合并前必须更新到组织最新主线、解决审查讨论，并通过 PR Agent、Ubuntu CI 和 `Independent Codex Review`。三项检查相互独立。

组织仓库在每次推送时使用 [Codex 官方 GitHub 审查](https://chatgpt.com/settings/code-review/repositories/github-1503368162)。只为维护者从个人仓库功能分支发往组织 `main` 的非草稿 PR 核验审查结论。GitHub 状态跟随提交，无法天然隔离不同 PR。发现源提交移走或被不符合条件的 PR 复用时，仅撤销可核实的本项目旧绑定。审查使用 ChatGPT 账户的用量设置，无须配置 OpenAI API 密钥。达到套餐限额后，是否使用已有额度由账户的审查偏好决定。

`review.yml` 收到官方机器人评论或 CI 启动事件时，用组织默认分支的脚本读取最新审查摘要。它核对 GitHub App、作者、最后编辑者、完整源提交、当前基线和合并候选的父提交及文件树。只在官方代码审查明确完成且无问题时，才通过 GitHub Actions 自带的仓库令牌写入成功状态。摘要必须包含 `security_review` 对象。只有四个约定字段均为 `null` 时才视为未启用。已启用的安全审查须在当前提交上完成且没有未解决意见。字段缺失、对象本身为 `null` 或格式异常时，核验保持待定。代码审查和安全审查分别计量，此状态仅证明代码审查结论。工作流不运行 PR 代码，不写个人仓库，也不代替人工审批。

摘要缺失、过期、格式变化或结论不明时不自动放行。首次核验异常时也记录待定状态。无法确认首次合并候选时，恢复后要求重审。多个 PR 共用源提交时，待定记录不绑定其中任何一条 PR，恢复唯一归属后需重审。同一源提交切换 PR 或合并候选后，只采信当前候选最近一次重审标记之后完成的代码审查。后续成功或普通待定状态不会清除这个时间限制。即使源提交退回原值，也会核对 GitHub 时间线中最近一次强制更新、分支删除或恢复、目标分支变更、重新打开或草稿状态变更的时间，拒绝早于该事件的结论。同一候选暂时无法核实时，撤回成功状态，待 GitHub 恢复后重新核验。先在 PR 上确认最新提交的审查是否完成。如需重新审查，可在 PR 中请求 `@codex review`。GitHub 不提供跨评论、候选和提交状态的原子操作。程序在放行前重新读取证据，写入后再次核验，最终读取之后发生的变化由后续事件或定时扫描处理。

如果首次读取 PR 列表失败，备用路径仅通过开放的 Issues 查找相关 PR 并撤销放行。若 GitHub 也无法提供必要的仓库、分支或状态记录，核验任务会失败，旧状态可能暂时保留，合并前需确认最近一次核验已经成功。工作流每半小时补查，也可以从组织 `main` 手动运行 **Verify Codex review**。同一候选的明确代码阻断需修复并推送新提交。候选切换后，旧候选的云端失败不能代替新审查。切换前的 Mac 独立审查失败不能被云端成功覆盖。

### 主分支同步

组织公共镜像控制器持有两端的 GitHub App 凭据，按单仓范围串行快进个人 `main`。控制器定时核对，也可由维护者手动触发。组织 `main` 更新时，`sync-main.yml` 等待并独立核验两端公开提交，项目无需保存跨仓库私钥。

两端主线有差异时，公共控制器复用匹配的核验 PR。缺少核验 PR 时，它在个人仓库用组织原始提交创建临时分支，向个人 `main` 发起核验。此过程需要目标 GitHub App 获准读检查并写入 PR。请勿在个人端手动合并核验 PR。

控制器核对指定 PR Agent 的检查、报告、提交和讨论。个人端的 `neutral` 结论只有附带可完整识别的无问题报告时才符合快进条件。核验通过后，控制器检查主线仍指向预期提交，再快进并核实结果。只有确认核验 PR 已合入且临时分支未变时才清理分支。

遇到分叉、授权不足、无法确认检查来源或未解决意见时，保留现场并检查控制器运行记录。修复后单独补跑项目同步。如果组织端已超时，再从组织 `main` 运行 **Sync main** 核验。禁止强推。

### 发布稳定版

1. 在 PR 中更新 `VERSION` 和 [CHANGELOG.md](CHANGELOG.md)。合并和主分支验证通过后，在组织仓库的 **Release** 工作流选择 `main` 和 `publish`，填写版本标签（例如 `v1.3.1`）及已验证的 40 位提交 SHA。推送标签不会触发发布。
2. 工作流锁定版本与提交，重跑 Ubuntu 检查，保存一套正式附件。组织标签和草稿创建后，逐项回读源码 ZIP、对应校验文件、`manifest.json`、`SHA256SUMS` 和 `duankou-python-X.Y.Z.tar.gz`，核验通过再发布。建议两端在仓库设置中启用不可变发行。
3. 组织发布成功后，控制器复制原标签对象、说明、发布状态和原始附件到个人仓库。发布工作流显式调用主分支核验，等待个人发行并逐文件比较 SHA256。Fuwu 继续使用个人仓库的发行清单。

正式构建的 Actions 制品保存 30 天。组织上传中断时，在原运行中只重跑失败作业。组织已发布而镜像失败时，先在控制器补跑项目同步，再在 **Release** 选择 `mirror` 并填写原标签和原 SHA 重新核验。遇到残留草稿、同名不同对象、说明或附件差异时停止核查，保留源端正式发行。已发布版本的修复通过新 PR 和新版本完成。

在 Fuwu 将项目 `duankou` 绑定到 `shiyi-log/duankou`。用发行管理的「立即检查并同步」导入首个带 Fuwu 制品的正式版，后续由 Fuwu 发现新发行。首版需手工导入，因为旧 GitHub Release 的源码资产没有 Fuwu 发行清单。

## 本地端口管理技能

Codex 技能源文件位于 `skills/local-port-management/SKILL.md`。克隆本仓库后，可将它安装到个人技能目录：

```sh
mkdir -p "$HOME/.codex/skills/local-port-management"
cp skills/local-port-management/SKILL.md "$HOME/.codex/skills/local-port-management/SKILL.md"
```

该技能指导 Codex 在选择或更改项目端口前检查共享登记表，并遵守项目端口归属。安装技能不会自动启动端口管理器。

需要跨项目登记虚拟机、Docker、虚拟盘和目录，或核对归属与活跃历史时，可使用 [通用资源登记技能](skills/resource-registration/SKILL.md)。将整个 `skills/resource-registration` 目录复制到 `~/.codex/skills/` 后，可在其他项目中使用 `$resource-registration`。

## API

- `GET /api/health`，返回监听地址、健康状态和该进程启动时的 `version`
- `GET /api/ports`，返回最近监听快照及 `scan.interval_seconds`、`scan.scanned_at`、`scan.next_scan_at`、`scan.scanning`、`scan.error`
- `POST /api/scan`，立即触发扫描并返回最新快照
- `GET /api/projects`
- `POST /api/projects`，JSON：`{"name":"web","ports":[5173],"path":"/项目目录"}`
- `POST /api/projects/{id}/validate`，JSON：`{"port":5173}`
- `DELETE /api/projects/{id}`

资源接口同样由本机回环地址提供。

| 方法与路径 | 成功响应与参数 |
| --- | --- |
| `GET /api/resources` | 200。支持 `kind`、`scope`，返回资源、数据源和扫描状态 |
| `GET /api/resources/directories/usage` | 200。返回卷容量、去重合计、各目录占用历史和后台任务状态 |
| `POST /api/resources/directories/usage` | 202。提交空对象 `{}` 启动统计，已有任务或无可统计根时 `accepted` 为 false，不接受任意路径 |
| `PATCH /api/resources/directories/settings` | 200。提交 `{"roots":["/绝对路径"]}`，空数组停用，`null` 恢复默认 |
| `POST /api/resources/directories/batch` | 200。按 `action` 批量登记、忽略或取消忽略，返回 `count` 和 `ids`。详见[目录接口说明](skills/resource-registration/references/local-port-manager.md#目录发现与批量操作) |
| `POST /api/resources` | 201。登记手工资源或探测到的资源，可以同时绑定项目 |
| `PATCH /api/resources/{id}` | 200。更改资源名称或归属，虚拟盘可关联虚拟机 |
| `DELETE /api/resources/{id}` | 200。归档资源，保留归属及活动历史 |
| `GET /api/resources/{id}/activity` | 200。通过 `from`、`to`、`cursor` 查询活动时段和归属变更 |
| `GET /api/resource-projects` | 200。列出现有端口项目和资源项目 |
| `POST /api/resource-projects` | 201。以 `name` 创建无端口项目 |
| `POST /api/resources/scan` | 202。请求后台扫描，通过列表接口读取结果 |

时间字段使用 Unix 秒数。活动查询返回 `items` 及分页游标 `next_cursor`。写接口只接受本机来源请求。

## 许可证

MIT 许可证，详见 [LICENSE](LICENSE)。
