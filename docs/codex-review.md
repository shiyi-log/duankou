# 单人维护下的独立审查

合并前对齐组织 main，解决讨论，核对最新候选的 PR Agent、Ubuntu CI 和 Independent Codex Review。证据不全或超限时禁止凭旧成功合并。

[官方审查](https://chatgpt.com/settings/code-review/repositories/github-1503368162)按账户设置使用订阅或额度。合入前由 Mac 核验。合入后机器人评论、CI 启动及半小时定时任务触发 `review.yml`，仅运行组织主线脚本，用 Actions 令牌回写。Mac 可离线。

限维护者个人分支到组织 main 的非草稿 PR。核对 App、作者、编辑者、提交、基线、候选双亲和树。代码与启用的安全审查均须完成且两项发现标志均为 false。`security_review` 仅四字段全 null 表示停用。

## 重审与恢复

首次候选不明、恢复唯一归属、换 PR 或候选（含切回）、强推、恢复分支、改目标、重开或草稿变化均须重审。普通待定及成功保留时限。回执丢失时按运行标记限时轮询撤销，超时仍须复核迟到状态。同 PR、基线、源提交的有效失败须推送修复。保留 Mac 阻断。

同源状态跨 PR 共享。放行前后复查，最多追踪四次换源，每段至多千个强推前祖先。仅从 Actions 待定记录恢复进度。按运行序号轮查，保留首项历史核验额度，按剩余队列为复查与撤销分配预算。可请求 `@codex review` 或在组织 main 运行 **Verify Codex review**。
