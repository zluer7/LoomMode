# 本地网页运行控制台

## 打开与选择项目

用已有有效委托的 `SETUP.json` 启动控制台。该文件由现有项目 setup 生成。可重复传入 `--project`，在网页上选择项目与其已准备的运行配置。

```powershell
python -B tools/loommode_ui.py --project "C:\project-inputs\approved\canonical\SETUP.json"
```

默认地址为本机 `http://127.0.0.1:8765`。端口占用时可加 `--port 0`，终端会输出可用地址。`--no-browser` 只启动服务。已有 Host 也可直接用它的 `canonical-binding.json` 作为观察入口。新委托启动支持已正式准备和激活的 v3 有限配置。初次准备方式和已有 CLI 命令见 [Decision Entry](Decision_Entry.md#canonical-foreground-entry-and-same-live-attachment)。

## 运行与重连

1. 在左栏选择项目和已准备的配置。展开「模型与高级设置」可核对路线、模型版本、阶段会话策略、软窗口及明确限额。切换设置通过选择另一份已经获准的配置生效。正在运行的委托使用原配置。
2. 点击「启动委托」，核对目标和阶段范围后确认。页面会显示原 Host 的回执。已连接的委托直接进入观察。
3. 在「当前任务」查看 Stage、Task、活动和 Writer。在「AI 团队」查看已观察到的角色线程、最近 turn 和退役会话。正式汇报出现在「Decision 汇报」，可从「正式记录」读取经 Host 核验的文本或定位原件。
4. 关闭标签页、刷新或退出控制台服务后，原 Host 可以继续运行。用相同配置重新打开网页，或点击「重新连接」，可以核对原 Run 和最新观测。如果连接中断，页面会标记现有快照的观测时间。

## 操作实际 Host

「请求暂停」发送既有 Owner 暂停请求。界面先显示回执，再展示 Host 实际达到的状态。「唤醒自动运行」适用于 Host 的临时推进阻断。正式暂停后的解除与重大事项通过已显示的 Owner Gate 或现有 CLI 处理。未满足证据和授权前提时，原 Host 会拒绝相应动作。

「停止后台」显式关闭确认的原 Run。Host 等待安全边界，回执说明 Worker 回收和 Writer 释放情况。如果回执暂不可得，可先刷新核对原 Run 的真实状态。关闭网页和退出 UI 服务只是结束观察。

当常规状态因工作流故障受保护时，界面可显示原 Host 的安全诊断。此时仅提供该诊断已证可用的关闭操作，后续业务处理以正式记录和原恢复入口为准。

页面只读显示已经绑定的本机配置。项目准备、真实授权、使用已有订阅、固定测试和正式记录继续由既有流程核验。

## 手机通知

通知默认关闭。打开网页下方的「手机通知」，选择接收通道和事件，开启并确认保存。任务完成提醒默认未选中。选择回退或双通道前，请确认两个接收端和两条外发路径。不同运行配置指向同一项目和工作区时共享设置。

ntfy 使用 38 至 64 个字母、数字、下划线或连字符组成的私密随机主题。公开预发布版的 Bark 使用 `api.day.app` 的设备 Key。请用受信任的交互式 PowerShell，从发行目录运行下列命令，按无回显提示输入。也可选择 `bark`、`fallback` 或 `dual`。公开版使用独立的本机通知配置，首次使用时重新确认接收端。 [ntfy 发布接口](https://docs.ntfy.sh/publish/#publish-as-json) · [Bark 接口](https://github.com/Finb/Bark/blob/master/docs/en-us/tutorial.md)

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python -B -m loommode.plugins.mobile_notification.configure --profile "C:\project-inputs\approved\canonical\SETUP.json" --mode ntfy
```

接收端单独保存在当前 Windows 用户的 LocalAppData 中，使用此用户配置目录的文件权限。网页只显示开关、通道和就绪状态。更换接收端后在网页确认并重新保存，以批准新接收端。原独立 NTFY Codex Hook 使用它自己的设置。

点击「发送测试通知」并确认，后台会尝试发送一条固定测试文字。状态会显示最近一次尝试。第三方服务能看到固定的事件描述，手机锁屏也可能显示通知。服务接受后，请在手机上核实实收。公开 ntfy 主题须私密保管，主题名称不能代替身份认证。回退或双通道可能让手机收到两条消息。

网页退出后，Host 按当前有效设置继续处理新事件。关闭通知或更改配置后，待发送事件会在发送前核对原配置，已经开始的请求无法撤回。旧事件不补发，网络异常和 Host 退出可能导致丢弃。通知只提示查阅本地状态，正式 Owner 操作仍在控制台或 CLI 处理。
