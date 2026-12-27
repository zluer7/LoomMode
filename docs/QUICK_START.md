# LoomMode 2.1.0 快速开始

## 获取并独立安装

从 [2.1.0 预发布](https://github.com/zluer7/LoomMode/releases/tag/v2.1.0)下载 `LoomMode-2.1.0-Work-Package.zip`、`SHA256SUMS.txt`，先用 `Get-FileHash -Algorithm SHA256` 逐项核对。解压后在包根用 `python -B tools/agent_test_integrity.py --directory .` 核对内部清单。包内包含 Python wheel、运行工具、配置、角色与现行政策。独立 wheel 安装 Python 库，GitHub 自动生成的 Source code ZIP 是 Git tag 源码，缺少已构建 wheel。开发者可以 `git clone --branch v2.1.0 https://github.com/zluer7/LoomMode.git` 后依 [BUILD.md](../BUILD.md) 构建。

在普通 Windows 用户会话使用 Git 和 Python 3.11 或以上。推荐 Objective 的无网络固定测试使用一套独立安装的 Windows CPython 3.13 基础解释器，以及 2.1.0 已核验的 Windows x64 Codex 0.160.1 可执行文件。实际 START 需要现有可用 Codex 订阅及本项目授权。

```powershell
python -m venv C:\lm-env
C:\lm-env\Scripts\python.exe -m pip install --no-index --no-deps .\wheels\loommode-2.1.0-py3-none-any.whl
C:\lm-env\Scripts\python.exe -c "from importlib.metadata import version; print(version('loommode'))"
```

下文命令从解压的工作包或 tag 检出根运行。可以用已验证的隔离环境 Python 替换命令中的 `python`。受管测试解释器须固定到完整基础安装中的 `python.exe`。

## 准备一项新的 Objective

1. 选独立且已有正常 Git 初始提交的工作区。为 Records、运行状态及授权输入准备三个独立目录。新项目可用 `git init` 并提交自己的初始源码，现有项目使用 Owner 认可的干净起点。
2. 将 [目标示例](../config/objective_owner.example.json)、[资源示例](../config/objective_resources.example.json) 和 [装配请求示例](../config/objective_setup.example.json) 复制到本机管理目录。按 Owner 的真实决定填写目标、验收、开发目录、排除项、有效资源期限和是否授权精确本地提交。推荐路径要求该 Git 授权。保持未来任务、系列及后继阶段列表为空，仅填入场 Stage。
3. 用 `Get-FileHash -Algorithm SHA256` 固定两份 Owner 原件、实际 Codex 二进制和测试 Python。Owner 原件使用 UTF-8 无 BOM。资源的 `scope_sha256` 使用 Objective SHA-256，且 `scope_ref` 为 `objective`。请求的 `readable_paths` 仅列所需的额外只读相对文件。开发的可读和可写目录来自原 Objective；固定测试发现入口为 `tests/test_*.py`。
4. 生成惰性配置。目标目录应尚不存在，且与源码、Records 和运行目录分离。该命令检查原件、内置 B7 生命周期政策、配套角色、固定工具和版本，无模型派发。

```powershell
python -B tools/agent_test_setup.py --request C:\project-inputs\request.json --target C:\project-inputs\preview
$digest = (Get-FileHash C:\project-inputs\preview\bootstrap.json -Algorithm SHA256).Hash.ToLower()
python -B tools/loommode_bootstrap_preflight.py --config C:\project-inputs\preview\bootstrap.json --sha256 $digest
```

## 启动、观察和关停

获得本项目真实授权后，用同一请求在新的管理目录创建启动配置。将 `$ownerDigest` 设为已核实的 Objective 原件 SHA-256。准备与打开页面并不会自行发出 START。

```powershell
python -B tools/agent_test_setup.py --request C:\project-inputs\request.json --target C:\project-inputs\approved --activate --owner-source-sha256 $ownerDigest
python -B tools/loommode_ui.py --project C:\project-inputs\approved\canonical\SETUP.json
```

在网页选择项目，核对原目标后点击「启动委托」。正常操作以 Stage 为托管单位，AI 团队按进度规划 Task。网页可关闭后重连。停止后台须通过已有 Host 控制并核对安全回执。 [运行控制与人工 Gate](Decision_Entry.md) · [页面操作及可选通知](Local_Web_Console.md)
