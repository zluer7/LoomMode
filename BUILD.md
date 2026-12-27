# 构建 2.1.0 工作包

已验证构建工具为 Python 3.13.5、setuptools 72.1.0 和 wheel 0.45.1。它们由独立构建环境提供。应用本身使用标准库。固定 `v2.1.0` 后，从干净检出执行：

```powershell
python -B tools/agent_test_package.py --source . --specification config/agent_test_package.json --target C:\lm-build\package --evidence C:\lm-build\evidence --archive C:\lm-build\assets\LoomMode-2.1.0-Work-Package.zip
```

使用各自独立且未使用的目标路径。构建器按显式清单生成 ZIP 和安装 wheel，并核对所有内容。需要固定容器时间戳时指定 `--source-date-epoch`，更换工具版本后按实际产物摘要核对。
