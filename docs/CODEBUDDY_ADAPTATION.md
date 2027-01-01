# WorkBuddy / CodeBuddy Code（`codebuddy --acp`）后端适配说明

本项目在原有 **Antigravity CLI（`agy acp`）** 后端的基础上，新增了可选的 **WorkBuddy / CodeBuddy Code CLI（`@tencent-ai/codebuddy-code`，`codebuddy --acp`）** 后端支持。

- **默认兼容上游行为**：默认后端仍为 `BOT_BACKEND=agy`，不影响任何已有 Antigravity 用户。
- **启用方式**：在 `bot.env` 中设置 `BOT_BACKEND=codebuddy`（或配置 `CODEBUDDY_BIN`，或设为 `BOT_BACKEND=auto` 按本机已安装的 CLI 自动探测）。

## 快速上手（Windows / macOS / Linux）

### 1. 安装并登录 CodeBuddy Code CLI
```bash
npm i -g @tencent-ai/codebuddy-code
codebuddy --version
codebuddy   # 首次运行按提示扫码或通过账号登录，完成后退出即可
```

### 2. 运行配置向导或修改 `bot.env`
```bash
python setup_wizard.py --agy-bin codebuddy
```
- 传入 `--agy-bin codebuddy`（或在已有 `bot.env` 中设置 `BOT_BACKEND=codebuddy`）时，向导会自动写入 `BOT_BACKEND=codebuddy`、`CODEBUDDY_BIN=<路径>`、`AGY_CHAT_MODEL=hy4flash-free`、`MEMORY_MODEL=hy4flash-free`、`ACP_SESSIONS_PER_PROC=1`。
- 若已有 `bot.env` 需要从 `agy` 切换到 `codebuddy`，按下方「常用配置」调整后重启机器人即可。
- 沙箱同步（`python bot_runner.py sync-sandbox`）会自动把 `workspace/GEMINI.md` 同步输出为：
  - `workspace/CODEBUDDY.md`（管理员私聊人设）
  - `chat-sandbox/CODEBUDDY.md` 与 `chat-sandbox/GEMINI.md`（群聊/普通私聊编译人设）

### 3. 启动 NapCat 并体检
```bash
python bot_runner.py doctor
python bot_runner.py start-bg
python bot_runner.py webui open
```

---

## 协议差异与核心适配点

| 能力项 | 原版 Antigravity (`agy acp`) | CodeBuddy (`codebuddy --acp`) | 适配方案 |
| :--- | :--- | :--- | :--- |
| **启动命令** | `agy acp --gemini-dir <dir> --agent <name>` | `codebuddy --acp --tools ... --permission-mode ...` | `hakimi/acp/client.py` 与 `agy_oneshot.py` 按 `BOT_BACKEND` 自动分流 |
| **Windows `.cmd` 传参** | `cmd.exe /d /c agy.cmd ...` | npm shim `codebuddy.cmd` 经 `cmd.exe` 会吞掉空参数 `--tools ""` | `hakimi/infra/proc.py` 自动解包 npm `.cmd` shim 直接拉起 `[node, <script>, ...]` |
| **单进程多会话** | 支持单进程复用 `K=5` 会话 | 同一进程创建第 2 个并发会话会导致旧会话挂起 | `ACPSessionPool` 在 `codebuddy` 模式下强制 `max_sessions_per_proc=1`（每个活跃群独立进程，闲置自动回收） |
| **后台无工具 Worker** | `--agent hajimi-worker-notools` | `--tools "" --permission-mode dontAsk --no-session-persistence --system-prompt ...` | `WarmWorkerACPPool` + `agy_oneshot.py` 全内存零落盘顺序复用；Node.js Worker 内存阈值放宽至 `900 MB` |
| **`session/close`** | 返回成功并清理 4 类落盘文件 | 返回 `-32601 Method not found` | `ACPClient.close_session()` 对 CodeBuddy 的 `-32601` 优雅放行，跳过 `antigravity-cli` 4-artifact GC |
| **人设与规则文件** | `GEMINI.md` | `CODEBUDDY.md`（群聊通过 `--system-prompt-file` 加载） | `bot_core/sandbox_sync.py` 与 `ensure_worker_agent_file()` 同步输出 `CODEBUDDY.md` |
| **只读 MCP 与联网工具名** | `mcp_hakimi_ro_qq_lookup` / `search_web` | `mcp__hakimi_ro__qq_lookup` / `WebSearch` | `hakimi/acp/sandbox.py` 严格白名单同时兼容两种命名 |
| **Token 统计 (`usage_update`)** | 顶层 `usage` / `inputTokens` | 顶层 `used`/`size` + `_meta.usage`（`prompt_tokens` / `completion_tokens` / `completion_thinking_tokens` / `prompt_cache_hit_tokens`） | `hakimi/infra/proc.py:normalize_usage()` 合并提取顶层与 `_meta.usage` |
| **模型与思考强度** | `gemini-4-neon` + `low`/`medium`/`high` | 推荐免费 `hy4flash-free`，可选 `hy4.1-flash` / `kimi-k3.2-flash` / `hy4std` / `minimax-m4` / `deepseek-v4.1-flash` / `qwen4-max` 等 | `configure_session()` 遇到模型不支持的 `thought_level` 自动回退 `enabled`；WebUI 模型下拉已内置 CodeBuddy 常用模型 |

## 常用配置（`bot.env`）

```env
# 切换后端：agy（默认，Antigravity CLI）或 codebuddy（WorkBuddy / CodeBuddy Code）
BOT_BACKEND=codebuddy
# 可选：显式指定 codebuddy 可执行文件路径（留空自动探测 PATH）
CODEBUDDY_BIN=
# 聊天与记忆模型（hy4flash-free 为免费模型）
AGY_CHAT_MODEL=hy4flash-free
MEMORY_MODEL=hy4flash-free
# 思考强度：enabled / high（部分模型支持 low / medium / high / xhigh）
AGY_THOUGHT_LEVEL=enabled
AGY_TASK_THOUGHT_LEVEL=high
# CodeBuddy 单进程单会话
ACP_SESSIONS_PER_PROC=1
```

若使用 API Key 认证，可在运行环境或 `bot.env` 中配置 `CODEBUDDY_API_KEY`（及可选 `CODEBUDDY_BASE_URL`），引擎仅将其透传给 CodeBuddy ACP 子进程，绝不泄露给第三方插件或媒体子进程。
