# Sandbox 沙箱服务

本目录预留给后续的执行服务。当前 Harness 支持直接使用 Filesystem，`harness.toml` 中保持 `[sandbox]` 的 `enabled = false`。

在仓库根目录使用统一入口 `python deploy.py sandbox status`。当前 `init`、`start`、`install` 和 `status` 都会提示“Sandbox 尚未实现”并返回非零退出码。
