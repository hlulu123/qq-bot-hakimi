# QQ 机器人「哈基米」一键部署包（v2.3 原生架构版）

> 基于 **NapCatQQ（OneBot v11）+ 纯原生 Python 3.9+ 异步三进程引擎（Architecture B）+ Antigravity CLI（ACP）** 的高拟真 QQ 群聊与个人助手机器人，彻底移除旧版 Go `cc-connect` 二进制，零第三方运行依赖；自带本地可视化 Web 控制台与一键懒人启动器，支持 **macOS（Apple Silicon / Intel）** 与 **Windows 10/11**。

---

## 核心特性

- **纯原生 Python 异步三进程架构**：由 `hakimi-supervisor` 守护 `hakimi-core`（直连 NapCat WS/HTTP + 原生异步 ACP 会话池 + Control API `:9820` 与实时告警 SSE）与 `hakimi-worker`（全局单例后台 LLM 执行器），崩溃指数退避自动恢复且互不影响；不再包含 Go 二进制文件，体积更轻量，Windows 不再触发杀毒软件误报。
- **群状态与自我记忆（v2.3）**：后台整理记忆时顺便记下群约定、未完的事、成员近况，以及机器人自己的经历、喜好和答应过的事，聊到相关的人或话题时自动带上；在 Web 控制台可查看、修改和按批撤销。别人单方面说“你欠我、你答应过我”不会被当真。
- **更准的记忆召回与聊天记录检索（v2.3）**：结合引用内容和近期对话找记忆，支持“上次”“第一次”“十二月”这类按时间问法，同一件事的前后经过会串在一起；聊天记录改用分词全文检索，可按发言人和时间翻页（装了 `jieba` 效果更好，没装自动退回逐字匹配）。
- **叫名字按位置判断、识别其他机器人（v2.3）**：句子里只是提到名字不再算叫它；群里其他机器人会被单独标记，它们说的话不进记忆，也不会和它没完没了地互聊。
- **未读消息窗口、跨人排队合并与多气泡分段回复（v2.2）**：每次唤醒仅带入上次会话水位线后的未读消息（默认最多 30 条、约 2400 字，超出给系统省略提示并过滤机器人自身旧发言）；忙碌期间多人连续 `@` 按权限档位自动合批处理并保留各自引用与配图；支持 `[[QQ:split]]` 多气泡分段回复，逐人精准引用发出并共享每轮安全与配额上限。
- **高拟真自然聊天、只读 MCP 查表与 QQ 语音（v2.1 ~ v2.2）**：内置「哈基米」人设，支持按群定时续聊（60 秒滚动窗）与固定间隔潜水打包；Prompt V4 顶部静态规则保 KV Cache，配合 8 张按需技能卡、本地受限只读 MCP `qq_lookup`（支持聊天记录关键词/发言人/分页/回看原图）、30 轮 / 40k 上下文分段全覆盖换会话摘要，以及 WebUI 本地上传/试听发送 QQ 语音（PTT）。
- **Memory Engine V3（SQLite Schema v5）& 历史自主翻查**：由 `memory_engine/` 驱动（`data/memory.db`），具备不可变账本、单写入闸门、确定性防反馈污染防火墙、Wiki 知识页、L0/L1/L2 四通道混合召回、群共享记忆、夜间 Sleep 自动整理与 DLQ 死信队列管理，**群聊与私聊记忆严格隔离**；配合 `data/runtime.db` 本地 FTS5 归档与 NapCat 分页回溯，遗忘前文时可自主翻查历史聊天记录。
- **19 项模块化插件、22 项细粒度权限与全量配置热加载**：`bot_plugins.py` 管理 19 项可选功能插件与 Token 省流预设（第三方插件隔离在无密钥子进程运行）；`bot_permissions.py` + `hakimi/qq/actions.py` 提供 22 项 QQ 动作权限按身份与按群精细控制；绝大部分 `bot.env` 配置保存后下一轮立即热生效，仅 13 项启动期连接/路径/进程池配置需要重启。
- **智能复读与长消息防刷屏**：识别群友连续复读（含表情包与图片）并由模型决定是否原样跟风；长回复自动转为“合并转发聊天记录”卡片发出。
- **严格的双层沙箱与纵深安全模型**：管理员私聊可读写工作目录、写代码、跑命令（且支持污染追踪防高危出站动作）；群聊与普通人私聊全程隔离在 `chat-sandbox/`，仅允许经严格校验的只读联网搜索。
- **本地可视化 Web 控制台**：内置纯 Python WebUI（`http://127.0.0.1:8765`，本机默认免登录，带 CSRF 防护），一站式管理运行状态、QQ 扫码、实时告警 SSE、换会话统计、24 小时回复与 Token 用量、会话与语音发送、入群审批、表情包库、人设编辑、长期记忆/Wiki/DLQ、插件开关、QQ 权限、行为配置与实时日志流。
- **全本地回环监听**：NapCat、Core Control API、Web 控制台全部只监听 `127.0.0.1`，同一 Wi-Fi / 局域网内其他设备无法访问。

---

## 系统架构

```text
QQ ⇄ NapCat（Docker 容器或 Windows 原生版；仅绑 127.0.0.1: 3000 HTTP / 3001 WS / 6099 WebUI）
        ⇅ OneBot v11 WebSocket + Keep-Alive HTTP
     hakimi-core（python3 -m hakimi.daemons.core；内嵌 Control API 127.0.0.1:9820 + SSE）
        ├─ hakimi/qq/    ──▶ 三轨消息解耦、单权威并发调度/定时续聊潜水/跨人合批/复读协同、
        │                    Prompt V4 未读窗口与媒体 V2、只读 MCP 查表与原子多气泡/语音出站
        ├─ hakimi/acp/   ──▶ 原生异步 ACP 会话池（群聊复用池 + 管理员私聊隔离池）、双层沙箱、按需 Pillow 子进程
        └─ hakimi/infra/ ──▶ 结构化出站信封、静音/CoT/上游报错防泄露、防 SSRF 下载器、第三方插件隔离宿主

     hakimi-worker（python3 -m hakimi.daemons.worker；全局单例后台 LLM 执行器）
        └─ 消费 runtime.db:worker_jobs：窗口记忆提炼 + DLQ、夜间 Sleep、分段全覆盖换会话摘要、表情包自动标注、WAL 维护

数据存储：data/runtime.db（消息归档/会话/表情包/Token/任务队列）+ data/memory.db（Memory Engine V3 Schema v5）
Web 控制台：webui/（仅监听 127.0.0.1:8765，默认免登录，CSRF 保护）
统一守护与管理：bot_runner.py（hakimi-supervisor 崩溃退避自启 / 启停锁 / 日志轮转 / 体检 / agy 锁版）
```

---

## 一键安装与启动

> **想让 AI 编程助手帮你自动部署？** 如果你在电脑上使用 Antigravity / Claude Code / Cursor 等 AI 助手，解压本包后直接让 AI 阅读同目录的 **[AI_INSTALL.md](./AI_INSTALL.md)** 并按步骤执行即可（全流程仅 Google 授权与 QQ 扫码两处需要你本人操作）。

### macOS（Apple Silicon / Intel）

> 详细步骤请参阅同目录的 **[部署指南-macOS.md](./部署指南-macOS.md)** 与 **[首次运行必读.txt](./首次运行必读.txt)**。

1. **拖出镜像**：如果你是从 `.dmg` 打开的，请先把整个文件夹复制到桌面（例如 `~/Desktop/QQ机器人-哈基米`），不要在 DMG 里直接运行。
2. **首次放行并安装**：右键点击 **`1-一键安装与配置.command`** → 选择「打开」（或在终端执行 `xattr -dr com.apple.quarantine <本文件夹路径>`）。脚本会自动完成：
   - 创建 `.venv` 虚拟环境并安装可选 `Pillow`（支持动图表情包识别）
   - 检测/一键安装 Antigravity CLI (`agy`) 并引导完成 Google 账号登录
   - 检测/引导安装 OrbStack（轻量级 Docker）
   - 运行交互式配置向导，自动生成 `bot.env`、`docker-compose.napcat.yml` 与随机密钥
   - 启动 NapCat 并自动打开 `http://127.0.0.1:6099/webui/` 供手机 QQ 扫码登录
   - 一键后台启动机器人并打开本地 Web 控制台
3. **日常使用**：以后只需双击 **`2-启动机器人(后台).command`** 启动，双击 **`3-打开Web控制台.command`** 查看状态。

### Windows 10 / 11

> 详细步骤请参阅同目录的 **[部署指南-Windows.md](./部署指南-Windows.md)** 与 **[首次运行必读.txt](./首次运行必读.txt)**。

1. **完整解压**：右键 ZIP 压缩包 →「全部解压缩」到本地目录（例如 `D:\QQ机器人-哈基米`），**不要在压缩包预览界面里直接双击脚本**。
2. **一键安装**：双击 **`1-一键安装与配置.bat`**（若弹出 Windows SmartScreen 蓝色提示，点「更多信息」→「仍要运行」）。脚本会自动完成：
   - 检测并一键安装 Python 3.12（自动跳过 Microsoft Store 假壳，免重启刷新 PATH）
   - 创建 `.venv` 并安装可选 `Pillow`（支持动图/GIF 表情包）
   - 检测/一键安装 Antigravity CLI (`agy`) 并引导 Google 登录
   - 支持 **Docker Desktop 模式** 或 **Windows 原生 NapCat（免 Docker）模式** 任选其一
   - 运行交互式配置向导，并自动引导 QQ 扫码与一键启动
3. **日常使用**：以后只需双击 **`2-启动机器人(后台).bat`** 启动，双击 **`3-打开Web控制台.bat`** 查看状态。

---

## 日常管理速查

### 懒人双击启动器

| 功能 | macOS 双击文件 | Windows 双击文件 |
| :--- | :--- | :--- |
| 首次一键安装与向导配置 | `1-一键安装与配置.command` | `1-一键安装与配置.bat` |
| 后台启动机器人并打开 WebUI | `2-启动机器人(后台).command` | `2-启动机器人(后台).bat` |
| 打开本地 Web 控制台 | `3-打开Web控制台.command` | `3-打开Web控制台.bat` |
| 热重载配置与权限策略（不掉线） | `4-重启ws-guard.command` | `4-重启ws-guard.bat` |
| 停止全部机器人服务 | `5-停止全部服务.command` | `5-停止全部服务.bat` |
| 一键环境体检（Doctor） | `6-环境体检(Doctor).command` | `6-环境体检(Doctor).bat` |
| 前台运行查看实时日志 | `./start.sh` | `前台调试启动.bat` |

### 命令行管理（CLI 高级用户）

统一通过 `bot_runner.py` 管理（建议优先使用项目 `.venv` 内的 Python）：

```bash
# 查看全链路运行状态
python3 bot_runner.py status

# 后台启动 / 前台启动 / 重启 / 停止全部
python3 bot_runner.py start-bg
python3 bot_runner.py start
python3 bot_runner.py restart
python3 bot_runner.py stop-all

# 热重载 hakimi-core 配置与权限策略（无需全量重启）
python3 bot_runner.py restart-ws-guard

# Web 控制台管理
python3 bot_runner.py webui start|stop|restart|status|fg|open

# NapCat Docker 容器管理
python3 bot_runner.py napcat up|down|status|logs

# 全链路环境体检、同步沙箱人设与锁版 agy
python3 bot_runner.py doctor
python3 bot_runner.py sync-sandbox
python3 bot_runner.py pin-agy
```

macOS 下同时保留了 `./start.sh`、`./stop.sh`、`./webui.sh` 快捷命令。

---

## 本地 Web 控制台（`http://127.0.0.1:8765`）

启动后通过 `3-打开Web控制台` 或 `python3 bot_runner.py webui open` 打开（会自动附带一次性登录验证码；也可从 `data/run/webui.token` 复制本地访问令牌）：

- **运行总览与 QQ 连接**：实时展示 NapCat、`hakimi-supervisor`、`hakimi-core`、`hakimi-worker`、WebUI 健康状态、QQ 扫码/在线状态、24 小时回复与 Token 用量统计。
- **QQ 会话、入群监控与日志**：浏览群聊/私聊记录、审批/监控入群申请，实时追踪 `hakimi-core.log`、`hakimi-worker.log` 与 `hakimi-supervisor.log`（支持 10MB×3 自动轮转）。
- **人设编辑器**：在线修改 `workspace/GEMINI.md`，支持保存前 diff 对比、历史版本回滚与一键沙箱同步。
- **Memory Engine V3 长期记忆管理**：分群聊 / 私聊 / 群共享记忆视图查看、检索与编辑记忆，管理 Wiki 知识页、冲突消解、夜间 Sleep 记录与 DLQ 死信重试。
- **表情包库、插件与权限管理（热生效）**：可视化导入与管理表情包；一键切换 19 项可选插件与 Token 省流预设；按全局 / 身份 / 单群精细管控 22 项 QQ 动作权限。
- **行为配置与按群独立设置**：可视化修改 `bot.env` 与分群参数（自动校验并提示生效方式），内置复读判定测试。

---

## 安全与权限模型

| 对话来源 | 工作目录 | 本地文件 / 命令行权限 | 权限与安全策略 |
| :--- | :--- | :--- | :--- |
| **管理员私聊** | `workspace/` | 允许 | 默认 Turbo 自动放行（可在 `bot.env` 设 `ADMIN_DM_TURBO=0` 改为逐条确认）；如受不可信外部消息污染则自动拦截高危出站动作 |
| **群聊（含管理员在群内）** | `chat-sandbox/` | **完全禁止**（碰本地工具立刻中止本轮） | 仅放行经安全校验的只读联网搜索，其余全部拒绝 |
| **普通用户私聊** | `chat-sandbox/` | **完全禁止**（同上） | 同上 |

- **管理员想让机器人干本地活（写代码、改文件、跑脚本）时，请务必私聊机器人**，在群里发命令会被安全策略统一拦截。
- 所有监听端口（`3000` / `3001` / `6099` / `8765` / `9820`）默认仅绑定 `127.0.0.1`。
- `bot.env`、`data/run/*.token` 与 `napcat/config/` 包含你的账号与随机 Token，**切勿上传到公开仓库或发给他人**。

---

## 常见问题（FAQ）

1. **怎么排查“机器人启动了但不回消息”？**
   - 先双击 **`6-环境体检(Doctor)`**，逐项检查 Python、`agy` 登录态、NapCat 端口连通性与配置完整性。
   - 确认 NapCat WebUI（`http://127.0.0.1:6099/webui/`）里机器人 QQ 处于**在线状态**，且 OneBot11 HTTP (3000) / WS (3001) 服务已启用。
   - 用管理员 QQ **私聊**机器人发一句“在吗”，检查是否正常响应（群聊未点名时默认潜水）。
   - 查看 `data/hakimi-core.log` 与 `data/hakimi-worker.log`（或直接在 WebUI「日志」页实时查看）。
2. **macOS 双击 `.command` 提示“无法验证开发者”？**
   - 右键文件选「打开」，或在终端运行 `xattr -dr com.apple.quarantine <本文件夹路径>` 一次性清除隔离属性。
3. **macOS 用户提醒：请勿在 Claude 桌面应用内置终端里启动机器人**
   - Claude 桌面应用内置终端存在沙箱网络限制，会导致无法连接 `127.0.0.1`。请使用系统自带「终端 (Terminal.app)」或直接双击 `.command` 启动。
4. **Windows 上找不到 `agy` 或登录 Google 失败？**
   - 请确认本机网络可访问 Google；如果使用系统代理，请在启动终端前设置代理环境变量（如 `HTTPS_PROXY=http://127.0.0.1:7890`，按你的实际代理端口替换）或在代理软件中开启 TUN / 系统代理模式。
5. **如何修改机器人名字、人设或说话频率？**
   - 改人设：直接编辑 `workspace/GEMINI.md`（或通过 Web 控制台「人设」页面），详细设计说明见 [docs/CHARACTER_CARD.md](./docs/CHARACTER_CARD.md)。
   - 改名字/频率/复读/合并转发：在 Web 控制台「行为配置」页面或直接编辑 `bot.env` 后热重载/重启。
6. **从 v1.x 旧版升级到 v2.0 注意事项？**
   - 先运行 `5-停止全部服务` 停掉旧版服务；备份好 `bot.env`、`data/`、`napcat/`、`workspace/GEMINI.md` 后，用新包程序文件覆盖旧目录（旧版 `agy-acp-wrapper.py`、`onebot-ws-guard.py` 与 `.tools/cc-connect` 可安全清理），再运行 `2-启动机器人(后台)`，系统会自动完成 `runtime.db` 与 `memory.db` Schema v5 迁移。

---

## 目录结构

| 路径 | 作用 |
| :--- | :--- |
| `hakimi/` | 原生 Architecture B 核心包（`infra/` 基础设施、`store/` `runtime.db`、`acp/` 原生异步 ACP 会话池与沙箱、`qq/` OneBot/调度/Prompt V4/查表/出站、`daemons/` 三进程守护） |
| `memory_engine/` & `user_memory.py` | Memory Engine V3（`data/memory.db` Schema v5 账本、防反馈防火墙、Wiki 知识页、4 通道召回、DLQ 与夜间 Sleep） |
| `bot_runner.py` | 跨平台进程守护、启停锁、日志轮转与 CLI 统一管理入口 |
| `setup_wizard.py` | 交互式首次安装与配置向导 |
| `bot.env` | 共享配置唯一来源（安装向导生成，请勿泄露） |
| `workspace/GEMINI.md` | 线上生效的机器人人设与行为规范 |
| `chat-sandbox/` | 群聊与普通用户私聊隔离目录（自动编译同步，勿手动放私密文件） |
| `prompt_spec.py` & `prompt_diet.py` & `skill_cards.py` | Prompt V4 宪法编译、增量游标与 8 张按需加载技能卡 |
| `bot_permissions.py` & `qq_actions.py` | 22 项细粒度 QQ 动作权限策略引擎与动作执行器 |
| `bot_plugins.py` & `plugins/` | 模块化功能插件管理器、19 项内置插件与扩展模板 |
| `chat_history.py` & `sticker_library.py` & `group_requests.py` & `token_usage.py` | 聊天历史翻查、表情包库、入群审批与 Token 统计模块 |
| `webui/` | 本地可视化 Web 控制台（`127.0.0.1:8765`） |
| `napcat/` | NapCat 配置与 QQ 登录态持久化目录 |
| `data/` | 运行日志、`runtime.db`、`memory.db`、运行态 PID/Token/锁文件 |
| `docs/CHARACTER_CARD.md` | 机器人角色设计理念与调教经验文档 |
