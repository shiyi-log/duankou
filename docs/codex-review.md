# 独立审查

合并前对齐组织 main，解决讨论，核对最新候选的 PR Agent、Ubuntu CI、Independent Codex Review。证据不全或超限时禁止合并。

[官方审查](https://chatgpt.com/settings/code-review/repositories/github-1503368162)按账户设置使用订阅或额度。合入前由 Mac 核验。合入后机器人评论、CI 启动及半小时定时任务触发 `review.yml`，仅运行组织主线脚本，以 Actions 令牌回写。

限维护者个人分支到组织 main 的非草稿 PR。核对 App、作者、编辑者、提交、基线、候选双亲和树。代码与安全审查须完成且无发现。`security_review` 仅四字段全 null 表示停用。

首次候选不明、恢复唯一归属、换 PR 或候选（含切回）、强推、恢复分支、改目标、重开或草稿变化均须重审。普通待定及成功保留时限。可请求 `@codex review`。有效失败须推送修复，保留 Mac 阻断。

同源状态跨 PR 共享。放行前后复查，最多追踪四次换源，按千个祖先分段轮查。仅从 Actions 待定记录恢复进度。回执丢失时按运行标记限时轮询撤销，超时须复核迟到状态。
