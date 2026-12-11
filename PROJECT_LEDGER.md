# 本地端口管理器项目台账

## 项目与基线

本项目在 macOS 管理项目端口登记、监听状态及受管启动。仓库为 `shiyi-log/duankou`，默认分支为 `main`。截至 2026-12-12 接入前，远端基线为 `8de22ae`，已发布 `v1.0.0` 和 `v1.0.1` 两个源码版。

## 里程碑与版本

| 范围 | 实现与发布依据 | 数据迁移 |
| --- | --- | --- |
| Fuwu 发行制品 | `VERSION` 派生标签，GitHub Release 工作流构建安装包、清单和摘要 | 无 |
| 本机升级与降级 | `fuwu_update.py` 更新 `current`，接管 LaunchAgent 后重启并核验版本 | 继续使用同一份登记表 |
| 首次线上同步 | 在 Fuwu 登记 `duankou` 后，手工导入首个符合清单协议的正式版 | 无 |
| 双版本验收 | `1.0.2` 作为首次接入版本，`1.0.3` 作为稳定版升级目标 | 无 |

## 接口约定

| 方法与路径 | 访问 | 约定 |
| --- | --- | --- |
| `GET /api/health` | 本机匿名 | 200，继续返回 `ok`、`host`，增加启动时读取的 `version` |
| `GET /api/downloads/duankou/stable/latest.json` | Fuwu 匿名 HTTPS | 当前 stable 指针。普通升级仅选择更新版本 |
| `GET /api/downloads/duankou/versions.json` | Fuwu 匿名 HTTPS | 历史稳定版目录。安装器从中选择显式指定的版本 |
| `GET /api/downloads/duankou/{version}/{filename}` | Fuwu 匿名 HTTPS | 已发布的清单、摘要和不可变制品。客户端失败时保留当前安装 |

## 验收与后续记录

- 2026-12-12 用隔离的 Fuwu HTTP 服务、SQLite 和内存对象存储发布测试包，使用 macOS Python 3.9.6 完成 `1.0.2 → 1.0.3 → 1.0.2`。每次启动检查面板及健康版本，测试端口和登记一致，Fuwu stable 保持 `1.0.3`。
- 2026-12-12 首次实机接管验证了失败恢复。launchd 记录显示旧任务尚在卸载时重新加载被拒绝。加入有界等待后，重新接管成功，面板健康接口报告 `1.0.2`，原面板端口和全部 49 条项目登记经核对一致。
- 后端和安装器使用 `python3 -m unittest discover -v`，前端使用 `node --test web/tests/*.test.mjs`。正式发布由 tag 工作流记录构建和校验。
- 线上验收需分别核对 GitHub 发行制品、Fuwu stable 与历史目录、Mac 实际运行版本及端口登记。

## 变更记录

- 2026-12-12 接入 Fuwu 稳定版发行和本机版本切换，详见 [更新记录](CHANGELOG.md)。
