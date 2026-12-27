# 在 Agents Anywhere 使用 Pi Agent

## 在工作设备安装并配置 Pi

需要 Agents Anywhere Server、工作设备的 Desktop 或 Connector，以及用于发任务的客户端均为 **2.3.0 或更新版本**。Pi 在工作设备上运行，不需要在手机或 Server 上安装。已验证官方 Pi **1.12.0**；该版要求 Node.js 22.19.0 或更新版本。

```bash
npm install -g @earendil-works/pi-coding-agent@1.12.0
pi --version
```

在工作设备上运行 `pi`，用 `/login` 配置模型供应商。以 OpenCode Go 为例：在 Pi 中选择 `opencode-go`，模型选 `deepseek-v4.1-flash`，推理强度选 `max`。如果已有 DSH 的 Go 账号，使用同一账号的 API Key 即可；Agents Anywhere 不会自行读取或迁移 DSH 凭据。密钥由 Pi 本地保管，不填到 Agents Anywhere 的运行时配置中。

可在工作设备上先用一个短请求验证配置：

```bash
pi --provider opencode-go --model deepseek-v4.1-flash --thinking max -p 'Reply with PI_OK.'
```

## 启用 Pi 并发任务

1. 在 Agents Anywhere 的设备设置中，打开工作设备的运行时列表，刷新可用类型，新增并启用 **Pi Agent**。
2. 如果提示找不到 Pi，在终端运行 `command -v pi`（Windows 用 `where.exe pi`），把绝对路径填进 **Pi executable path**。桌面启动时的 PATH 可能与终端不同；如果 Pi 由 `nvm` 安装，填对应 Node 版本的 `bin/pi`。
3. 新建会话，选择该工作设备、项目目录和 **Pi Agent**。模型列表来自本机 Pi；可沿用 Pi 默认模型，也可选择供应商、模型和支持的推理强度。发送文本后，可在时间线看到流式正文、推理（模型提供时）、工具过程和最终结果。
4. 可以在同一会话继续发消息或中断当前轮。活动任务因 Connector 停止而中断时，不会自动重发。重新连接后可手动续聊。

此版不导入独立 Pi 终端的历史会话，不支持附件、排队或扩展交互。Pi 使用当前工作设备用户权限运行工具，不等同于沙箱，也不由 Agents Anywhere 弹审批。请只配对可信设备、使用可信工作目录。适配器不会自动批准 Pi 的项目级信任配置，并且禁用了扩展。
