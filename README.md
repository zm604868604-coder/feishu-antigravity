# Feishu ↔ Antigravity 长连接桥接服务

一套轻量、低资源占用的 **飞书 WebSocket 长连接 ↔ 本机 Antigravity CLI (`agy`) / Python SDK** 双向桥接程序。让你可以在手机或桌面飞书私聊、群聊 `@` 机器人，直接远程指挥本机 Antigravity 执行文件读写、命令运行、图片分析与多轮工程任务。

---

## 核心特性总览

* **无需公网 IP / 内网穿透**：基于飞书官方 `lark-oapi` WebSocket 长连接实时接收事件，本地 Mac 处于家庭/公司内网也可开箱即用。
* **待机零额度消耗**：常驻监听进程只维持飞书长连接（几十 MB 内存），不发消息时完全不调用大模型。
* **多模态消息与附件支持**：
  * **纯文本（`text`）**、**富文本图文混排（`post`）**、**独立图片/截图（`image`）**、**文件附件（`file`）**；
  * 自动通过飞书资源下载接口拉取图片与文件（单附件上限 25 MB），根据魔数与 `Content-Type` 自动补全真实扩展名并保存至工作区 `.media/`（自动清理超过 7 天或超出 200 个的旧附件）；
  * 收到图片或图文消息时，自动引导 `agy` 先调用 `read_file` 查看图像内容再结合文字说明作答。
* **流式交互卡片与超长自动分段**：
  * 收到指令后秒回「思考与执行中」交互卡片，执行过程中节流原地 `PATCH` 工具调用记录与输出预览；
  * 完成后更新为绿色结果卡片，并在底部展示耗时、当前目录、模型与 Token 消耗；
  * 若回复超过单卡上限（约 18 KB UTF-8），自动按行边界切分并补发多张连续卡片。
* **多会话隔离与完整控制指令**：
  * 按飞书 `chat_id` 自动隔离不同私聊与群聊的上下文、工作目录、模型与推理强度，会话状态持久化至 `.sessions.json`；
  * 内置消息去重、启动前历史旧消息过滤与 `FEISHU_ALLOWED_OPEN_IDS` 用户白名单校验；
  * 支持 `/help`、`/status`、`/cancel`、`/new`、`/cd`、`/model`、`/effort`，其中 `/help`、`/status`、`/cancel` 在任务执行中也可秒级响应。
* **双后端与双会话模式**：
  * `ANTIGRAVITY_BACKEND=agy`（默认推荐）：复用本机 `agy` CLI 登录态，支持 `persistent`（按会话常驻 `stream-json` 子进程，无冷启动延迟）与 `oneshot`（每轮单次调用并用 `--conversation` 续接，待机零子进程内存）；
  * `ANTIGRAVITY_BACKEND=sdk`（可选）：通过 `google-antigravity` Python SDK 驱动 `Agent` + `LocalAgentConfig` 并支持断点续传。
* **主动消息推送与单次双向联调**：
  * `bridge.py send` 支持从脚本或命令行主动向指定用户/群发送纯文本或自定义标题颜色的交互卡片；
  * `bridge.py listen --relay-once` 支持发送就绪卡片并在收到首条回复后输出 JSON 回执。
* **macOS 开机自启与智能防休眠**：
  * [install_macos_service.sh](install_macos_service.sh) 一键注册 `LaunchAgent`（`com.antigravity.feishu-bridge`）后台常驻；
  * 默认外层托管 `/usr/bin/caffeinate -is`（阻止系统空闲/插电休眠，**不传入 `-d`**，允许显示器正常熄屏与锁屏）。

---

## 项目结构

```text
feishu-antigravity-bridge/
├── bridge.py                 # 主入口：WebSocket 监听、消息解析、附件下载、指令路由、卡片流式更新、send CLI
├── backends.py               # 后端实现：AgyCliBackend（persistent/oneshot）与 AntigravitySdkBackend
├── feishu_api.py             # 飞书 OpenAPI REST 客户端（token 缓存刷新、卡片发送/更新、资源二进制下载）
├── install_macos_service.sh  # macOS LaunchAgent 安装脚本（支持 --dry-run 与 caffeinate -is 控制）
├── requirements.txt          # Python 依赖（lark-oapi；可选 google-antigravity）
├── .env.example              # 环境变量配置模板
└── tests/
    ├── fake_agy.py           # 用于本地自动化测试的模拟 agy CLI
    └── test_bridge.py        # 单元测试与端到端集成测试
```

---

## 1. 飞书开放平台配置清单

> 注意：请使用**飞书企业/团队自建应用**（个人账号/豆包关联账号下的自建应用可能因平台策略报 `21001` 错误）。

1. **启用机器人能力**：应用详情页 →「添加应用能力」→ 添加「机器人」。
2. **开通核心权限**（「权限管理」）：
   * `im:message`（获取与发送单聊、群组消息，以及读取消息中的图片/文件资源）
   * `im:message:send_as_bot`（以应用身份发消息）
   * `im:message.p2p_msg:readonly`（接收用户发给机器人的单聊消息）
   * `im:message.group_at_msg:readonly`（接收群聊中 `@机器人` 的消息，可选）
   * 如需下载图片/文件，确保已开通消息资源读取相关权限（例如 `im:resource` 或 `im:message:readonly`）。
3. **开启长连接并订阅事件**（「事件与回调」→「事件配置」）：
   * 订阅方式选择 **「使用长连接接收事件」**；
   * 添加事件：**「接收消息 v2.0」(`im.message.receive_v1`)**。
4. **发布应用**：在「版本管理与发布」创建版本并发布上线。

---

## 2. 快速开始（macOS / Linux）

### 前提条件
* 已安装 **Python 3.10+**
* 已安装并登录本机 **Antigravity CLI (`agy`)**
  * 若通过 Gemini 桌面版附带安装且尚未加入 `PATH`，可在 `/Applications/Gemini.app/Contents/Helpers/agy` 找到二进制并软链至 `~/.local/bin/agy`：
    ```bash
    mkdir -p ~/.local/bin
    ln -sf /Applications/Gemini.app/Contents/Helpers/agy ~/.local/bin/agy
    ```
  * 终端运行一次 `agy` 或 `agy models` 确认已完成登录（桥接程序会自动复用本机登录态）。

### 安装与前台启动
```bash
git clone https://github.com/zm604868604-coder/feishu-antigravity.git
cd feishu-antigravity

# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt

# 2. 复制配置模板并设置 600 权限
cp .env.example .env
chmod 600 .env
# 编辑 .env，填入 FEISHU_APP_ID、FEISHU_APP_SECRET、FEISHU_ALLOWED_OPEN_IDS 等

# 3. 前台启动监听测试
./.venv/bin/python3 -u bridge.py listen
```

---

## 3. 环境变量说明（`.env`）

| 变量名 | 默认值 / 示例 | 说明 |
| --- | --- | --- |
| `FEISHU_APP_ID` | `cli_xxx` | **必填**，飞书应用 App ID |
| `FEISHU_APP_SECRET` | `xxx` | **必填**，飞书应用 App Secret |
| `FEISHU_DOMAIN` | `https://open.feishu.cn` | 国内版飞书填 `https://open.feishu.cn`；国际版 Lark 填 `https://open.larksuite.com` |
| `FEISHU_ALLOWED_OPEN_IDS` | `ou_xxx,ou_yyy` | 允许控制本机的飞书用户 `open_id` 白名单（英文逗号分隔；强烈建议填写） |
| `ANTIGRAVITY_BACKEND` | `agy` | 后端模式：`agy`（调用本机 CLI，推荐）或 `sdk`（调用 `google-antigravity` Python SDK） |
| `ANTIGRAVITY_WORKDIR` | `/Users/yourname/Projects` | Agent 默认工作目录；**请填写展开后的绝对路径**（`.env` 解析器不会展开 `$HOME`） |
| `AGY_BIN` | 自动探测 | 可选，显式指定 `agy` 可执行文件路径 |
| `AGY_SESSION_MODE` | `persistent` | `persistent`（常驻 `stream-json` 子进程，低延迟）或 `oneshot`（每轮单次调用并通过 `--conversation` 续接） |
| `AGY_MODEL` | 留空用默认 | 可选，默认模型 slug（如 `gemini-4-neon-high`） |
| `AGY_EFFORT` | 留空用默认 | 可选，默认推理强度（`low` / `medium` / `high` / `xhigh` / `max`） |
| `AGY_SKIP_PERMISSIONS` | `false` | 设为 `true` 时传入 `--dangerously-skip-permissions`，避免无界面后台执行命令被权限弹窗拦截；**请务必配合 `FEISHU_ALLOWED_OPEN_IDS` 使用** |
| `AGY_TURN_TIMEOUT_SECONDS` | 无限制 | 可选，单轮最大执行秒数，超时自动终止子进程 |
| `MACOS_PREVENT_SLEEP` | `true` | `bridge.py` 前台启动时是否自动附带 `caffeinate -is` |
| `GEMINI_API_KEY` | 留空 | 仅当 `ANTIGRAVITY_BACKEND=sdk` 时需要 |

---

## 4. macOS 开机自启与防休眠（LaunchAgent）

填好 `.env` 后，使用虚拟环境中的 Python 一键安装并启动后台常驻服务：

```bash
chmod +x install_macos_service.sh
PYTHON_BIN="$PWD/.venv/bin/python3" ./install_macos_service.sh
```

脚本支持以下选项与环境变量：
* `./install_macos_service.sh --dry-run`：仅预览生成的 `plist` 内容，不实际安装；
* `PREVENT_SLEEP=0 ./install_macos_service.sh`：关闭外层 `caffeinate -is` 防休眠包装。

### 常用运维与检查命令
```bash
# 查看服务运行状态（第一列为 PID，第二列为 0 表示正常）
launchctl list | grep com.antigravity.feishu-bridge

# 验证防休眠生效（应看到 PreventUserIdleSystemSleep / PreventSystemSleep，且命令参数为 caffeinate -is，无 -d）
pmset -g assertions | grep -i caffeinate

# 查看实时日志（确认出现 connected to wss://）
tail -f ~/Library/Logs/feishu-antigravity-bridge/bridge.stdout.log
tail -f ~/Library/Logs/feishu-antigravity-bridge/bridge.stderr.log

# 修改 .env 或升级代码后重启服务
launchctl unload ~/Library/LaunchAgents/com.antigravity.feishu-bridge.plist && \
launchctl load -w ~/Library/LaunchAgents/com.antigravity.feishu-bridge.plist

# 停止并卸载服务
launchctl unload ~/Library/LaunchAgents/com.antigravity.feishu-bridge.plist
```

> **MacBook 合盖说明**：`caffeinate -is` 仅在开盖或外接显示器时有效，允许屏幕自动熄屏锁屏；若不接外接显示器直接合盖，macOS 硬件层面仍会强制休眠。外出保持在线时请让屏幕微开自动熄屏即可。

---

## 5. 内置飞书指令表

在飞书与机器人对话时，可直接发送以下指令（即使当前有耗时任务正在运行，`/help`、`/status`、`/cancel` 也会立即响应）：

| 指令 | 说明 | 示例 |
| --- | --- | --- |
| `/help` | 查看指令帮助与当前支持的消息类型 | `/help` |
| `/status` | 查看当前运行状态、后端模式、工作目录、模型、推理强度与会话 ID | `/status` |
| `/cancel` | 立即终止当前正在执行的任务 | `/cancel` |
| `/new` | 清空上下文并开启全新对话（保留当前工作目录和模型设置） | `/new` |
| `/cd [目录]` | 查看或切换当前会话的工作目录（切换目录会自动开启新会话） | `/cd ~/Projects/my-app` |
| `/model [slug]` | 无参数时列出 `agy models` 可用模型；带参数时切换模型（`default` 恢复默认） | `/model gemini-4-neon-high` |
| `/effort [level]` | 查看或设置推理强度（`low` / `medium` / `high` / `xhigh` / `max` / `default`） | `/effort high` |

> **多上下文窗口管理建议**：
> * 每个飞书会话（私聊或不同群聊的 `chat_id`）互相隔离，互不串上下文。你可以按项目创建多个仅包含自己与机器人的飞书群，实现多项目并行窗口管理；
> * 在同一窗口内切换无关任务时，建议发送 `/new` 清空上下文，以保持更快响应并减少 Token 消耗。

---

## 6. 主动推送与单次双向联调

```bash
# 向指定用户或群发送文本消息（超长自动分片）
./.venv/bin/python3 bridge.py send --to ou_xxx --id-type open_id --text "构建任务已完成！"

# 发送带标题与颜色主题的交互卡片
./.venv/bin/python3 bridge.py send --to oc_xxx --id-type chat_id --title "构建通知" --template green --text "✅ 所有测试已通过"

# 单次双向实测模式（发送就绪卡片，收到第一条用户消息后打印 RELAY_RESULT JSON 并退出）
./.venv/bin/python3 bridge.py listen --relay-once --notify-open-id ou_xxx --timeout 600
```

---

## 7. 常见问题排查（macOS）

1. **执行命令后返回 `（任务已完成，无文本输出）`**
   * 原因：`AGY_SKIP_PERMISSIONS=false` 且未在 `~/.gemini/antigravity-cli/settings.json` 放行命令时，后台无界面模式下 `agy` 会拒绝交互确认工具调用（`Print mode: soft-denying tool confirmation`）。
   * 解决：在确认已配置 `FEISHU_ALLOWED_OPEN_IDS` 的前提下，将 `.env` 中的 `AGY_SKIP_PERMISSIONS` 设为 `true` 后重启服务；或在 `~/.gemini/antigravity-cli/settings.json` 中配置精细化权限规则。
2. **首次操作桌面/下载目录卡住或报 `Operation not permitted`**
   * 从浏览器或飞书下载源码包解压后，文件可能带有 `com.apple.quarantine` 隔离属性，可执行 `xattr -dr com.apple.quarantine /path/to/feishu-antigravity-bridge` 清除；
   * 后台首次访问 `~/Desktop`、`~/Downloads`、`~/Documents` 时 macOS 会弹出 TCC 授权提示，在屏幕点击「允许」后即可正常访问。
3. **后台 `launchd` 中运行 `agy` 无法读取登录凭证**
   * 打开 macOS「钥匙串访问 (Keychain Access)」，搜索 Antigravity / Gemini 相关条目 → 右键「显示简介」→「访问控制」，确认已允许 `agy` 访问。
4. **飞书消息是否同步到 Antigravity 桌面端？**
   * `agy` CLI 会话记录保存在 `~/.gemini/antigravity-cli/`，与 Antigravity 桌面客户端（`~/.gemini/antigravity/`）数据目录相互独立。如需在终端直接接管飞书当前会话，可通过 `/status` 获取会话 ID 后运行：
     ```bash
     agy --conversation <会话ID>
     ```

---

## 8. 安全提示与本地自动化测试

* **保护凭证**：切勿提交 `.env`、`.sessions.json` 或 `.media/`；建议将 `.env` 权限设为 `600`，并始终配置 `FEISHU_ALLOWED_OPEN_IDS` 限制可操作本机的飞书账号。
* **运行自动化测试**：
  ```bash
  ./.venv/bin/python3 -m unittest discover -s tests -v
  ```
