# 整体目标委托与 Decision 入口

从 [快速开始](QUICK_START.md) 生成固定的 `SETUP.json`。同一公开政策启用自治治理、整体目标、受管工具、按需协作与 Stage 生命周期。Owner 原件单独定义项目、资源、验收与权限。启动后不能通过更换配置把新授权合并进正在运行的委托。

网页入口打开已准备的 SETUP，显示实际 Stage、Task、活动、运行状态、角色与正式材料。相同的绑定用于 CLI 观察，下面的操作仅连接已有 Host。关闭网页或重启 UI 后，用原 SETUP 重连。

```powershell
$binding = 'C:\project-inputs\approved\canonical\canonical-binding.json'
python -B tools/loommode.py --binding $binding --op status
python -B tools/loommode.py --binding $binding --op watch --watch-format text
```

每个 Stage 先进行独立准备、滚动计划及 Decision 确认。Task 使用正式 Intent、Final、真实执行与接受证据。无必需普通讨论时可直接形成 Final。适用的 fresh 审查保持独立。阶段独立验收、内部收束、Owner 确认和发布各有独立证据，已获授权的后继 Stage 可继续使用同一 Run。

普通开发问题交相应 AI 角色，工作流级问题由 Decision 根据实际故障证据组织处理。未知写入效果、真实授权不足及明确的人工 Gate 依原状态与证据处理。停机使用控制台「停止后台」，核对 Worker 和 Writer 的实际释放回执。日志、授权原件、会话与接收凭据在本机管理。

高级 Runtime 装配沿用显式的 bootstrap 配置。其他 Provider 须有真实资源授权，各自的工具和验收范围见 [支持说明](SUPPORT.md)。推荐 Objective 使用已验证的受管 Codex 路线。更早的手动单 Task 入口见 [历史模式](MANAGED_TASK.md)。
