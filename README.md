# QQ 机器人「哈基米」（纯原生 Python 异步引擎 · NapCat + Antigravity ACP）

> 基于 **NapCatQQ（OneBot v11）+ 纯原生 Python 3.9+ 异步三进程架构（Architecture B）+ Antigravity CLI（ACP）** 的高拟真 QQ 群聊与个人助手机器人（同时支持可选的 **WorkBuddy / CodeBuddy Code CLI `codebuddy --acp`** 后端，设置 `BOT_BACKEND=codebuddy` 即可切换，详见 [WorkBuddy / CodeBuddy 适配说明](./docs/CODEBUDDY_ADAPTATION.md)）。彻底移除旧版 Go `cc-connect` 与双层代理依赖，零第三方运行依赖；内置 **Memory Engine V3（SQLite Schema v5 账本/防反馈防火墙/Wiki 知识页/4 通道混合召回/夜间 Sleep/DLQ）**、**Prompt V4 省流与结构化出站协议**、**19 项模块化插件热重载**、**22 项细粒度 QQ 动作权限**、**本地表情包库**、**双层沙箱与权限隔离**及**本地可视化 Web 控制台**，全面支持 **macOS（Apple Silicon / Intel）** 与 **Windows 10/11**。

## 核心特性与 v2.3 升级亮点

- **纯原生 Python 异步三进程引擎（零 Go / 零 `cc-connect` 依赖）**：由 `hakimi-supervisor` 统一守护 `hakimi-core`（直连 NapCat WS/HTTP + 原生异步 ACP 会话池 + Control API `:9820` 与实时告警 SSE）与 `hakimi-worker`（全局单例后台 LLM 执行器），单子进程崩溃自动指数退避重启（1s → 30s）互不影响；安装包体积大幅缩减，Windows 彻底告别 Go 二进制杀毒误报。支持默认 **Antigravity CLI（`BOT_BACKEND=agy`）** 与可选 **WorkBuddy / CodeBuddy Code（`BOT_BACKEND=codebuddy`）** 双 ACP 后端。
- **群状态与自我记忆（v2.3）**：后台整理记忆时顺便记下群约定、未完的事、成员近况，以及机器人自己的经历、喜好和答应过的事，聊到相关的人或话题时自动带上；在 Web 控制台可查看、修改和按批撤销。别人单方面说“你欠我、你答应过我”不会被当真。
- **更准的记忆召回与聊天记录检索（v2.3）**：结合引用内容和近期对话找记忆，支持“上次”“第一次”“十二月”这类按时间问法，同一件事的前后经过会串在一起；聊天记录改用分词全文检索，可按发言人和时间翻页（装了 `jieba` 效果更好，没装自动退回逐字匹配）。
- **叫名字按位置判断、识别其他机器人（v2.3）**：句子里只是提到名字不再算叫它；群里其他机器人会被单独标记，它们说的话不进记忆，也不会和它没完没了地互聊。
- **未读消息窗口、跨人排队合并与多气泡分段回复（v2.2）**：每次唤醒仅带入上次会话水位线后的未读消息（默认最多 30 条、约 2400 字，超出给系统省略提示，自动过滤机器人自身旧发言）；忙碌期间多人连续 `@` 按权限档位自动合批为单轮推理并保留各自引用与配图；支持 `[[QQ:split]]` 多气泡分段回复，逐人精准引用发出并共享每轮安全与配额上限。
- **定时非 `@` 续聊/潜水与全量配置热加载（v2.2）**：群聊非 `@` 交互精简为按群定时攒批（机器人发言后 60 秒滚动续聊窗 + 固定间隔潜水打包，共享每日上限）；绝大部分 `bot.env` 配置改完下一轮即刻热生效，仅 13 项启动期连接/路径/进程池配置需要重启。
- **新版会话换代与只读 MCP 查表 + QQ 语音发送（v2.1 ~ v2.2）**：非管理员群聊会话放宽至 30 轮 / 40k 上下文触发后台分段全覆盖交接摘要（40 轮 / 55k 强制换代，避免过早遗忘）；内置受限只读本地 MCP `qq_lookup`（支持聊天记录关键词/发言人/分页/回看原图与 Wiki/技能卡按需拉取）；支持 QQ 语音（PTT）上传、试听与发送。
- **统一运行态数据库（`data/runtime.db`）与 Memory Engine V3（`data/memory.db` · Schema v5）**：SQLite WAL + FTS5 统一管理消息归档、会话状态、表情包索引、Token 统计与快/慢双通道任务队列；记忆引擎内置不可变原始账本、单写入闸门、确定性防反馈防火墙、Wiki 知识页、L0/L1/L2 四通道混合召回、夜间 4 阶段 Sleep 维护与 DLQ 死信队列，群聊与私聊记忆严格物理隔离。
- **Prompt V4、纵深安全边界与本地 Web 控制台**：顶部静态宪法最大化 KV Cache 命中，严格 ASCII 出站信封 `<reply>` / `<silent/>` / `<lookup>` 与统一防泄露守卫；独立 `BOT_AGY_HOME` / `BOT_AGY_ADMIN_HOME` 物理隔离、非管理员锁死 `chat-sandbox/`、Tainted Admin DM 防护、防 SSRF 下载器（含 `gxh.vip.qq.com` 商城/超级表情放行）、第三方插件无密钥隔离子进程，以及纯标准库本地 Web 控制台（实时运行态、换会话指标、本地午夜记忆预算提醒与 SSE 告警流）。

## Web 控制台实机预览

内置本地可视化控制台（纯 Python 3.9+ 标准库，仅监听 `127.0.0.1:8765`，本机默认免登录，带 CSRF 防护），通过 Control API 与 `hakimi-core` 实时联动，一站式管理运行状态、插件省流、权限沙盒、Token 统计、长期记忆与人设编辑（点击图片可查看大图）：

<table>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-overview.png" alt="控制台总览" />
      <br />
      <sub><b>控制台总览</b> · 服务链路状态、配置体检与运行指标一览</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-plugins.png" alt="模块化插件与省流预设" />
      <br />
      <sub><b>插件管理与省流预设</b> · 一键切换场景模式，实时预估 Token 节省</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-permissions.png" alt="细粒度 QQ 动作权限与沙盒" />
      <br />
      <sub><b>权限与沙盒</b> · 按身份分级授权与高危操作二次确认</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-tokens.png" alt="分群 Token 用量统计" />
      <br />
      <sub><b>Token 用量统计</b> · 24 小时消耗趋势、沉默监听占比与分群明细</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-memory.png" alt="长期记忆与群友画像" />
      <br />
      <sub><b>长期记忆档案</b> · 群友画像、私聊隔离、Wiki 知识页、DLQ 与 Sleep 整理</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-persona.png" alt="人设与角色卡分栏编辑器" />
      <br />
      <sub><b>人设与指令编辑</b> · 实时 Markdown 分栏预览、历史回滚与沙盒同步</sub>
    </td>
  </tr>
</table>

## 快速开始

### 方式一：直接下载一键懒人包（推荐）

前往本仓库的 **[Releases](https://github.com/hlulu123/qq-bot-hakimi/releases)** 页面下载对应平台压缩包（纯 Python 轻量化打包，无需 Go 编译，内置双击一键安装向导）：

- **macOS（Apple Silicon + Intel 通用版）**：`QQ机器人-哈基米-macOS-通用版.dmg` 或 `.zip`
  - 详细部署说明见 [installer/macos/部署指南-macOS.md](./installer/macos/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-macOS.md)
- **Windows 10 / 11（x64 懒人包）**：`QQ机器人-哈基米-Windows-x64懒人包.zip`
  - 详细部署说明见 [installer/windows/部署指南-Windows.md](./installer/windows/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-Windows.md)

### 方式二：交给 AI 编程助手自动部署（Antigravity / Claude Code / Cursor 等）

本仓库内置专门写给 AI 助手阅读的标准化部署手册 **[AI_INSTALL.md](./AI_INSTALL.md)**。把本仓库克隆到本地后，直接在你的 AI 编程助手里发送下面这句话即可，AI 会自动完成环境检测、创建 `.venv`、安装 `agy`、非交互生成配置、拉起服务并跑完 `doctor` 体检（全流程仅在 Google 授权和手机 QQ 扫码两处暂停由你本人操作）：

```text
请先阅读项目根目录的 AI_INSTALL.md，严格按其中的步骤帮我完成本机部署与 doctor 验收。
```

### 方式三：手动从源码部署

1. 准备基础环境：Python 3.9+（核心零第三方依赖；可选安装 `Pillow` 以支持动图/GIF 表情包解析）、Antigravity CLI (`agy`)，以及 Docker / OrbStack（或 Windows 原生 NapCat）。
2. 克隆仓库并运行配置向导自动生成 `bot.env` 与 `docker-compose.napcat.yml`（也可参考根目录的 `*.example` 模板手动配置，或用 `--non-interactive --bot-qq ... --admin-qq ...` 非交互生成）：
   ```bash
   python3 setup_wizard.py
   ```
3. 启动 NapCat 并扫码登录，随后启动原生后台服务与本地 Web 控制台：
   ```bash
   python3 bot_runner.py napcat up
   python3 bot_runner.py start-bg
   python3 bot_runner.py webui open
   ```

## 系统架构（Architecture B 原生三进程）

```text
QQ ⇄ NapCat（Docker 容器或 Windows 原生版；仅绑 127.0.0.1：3000 HTTP / 3001 WS / 6099 WebUI）
        ⇅ OneBot v11 WebSocket + Keep-Alive HTTP
     hakimi-core（python3 -m hakimi.daemons.core；内嵌 Control API 127.0.0.1:9820 + SSE）
        ├─ hakimi/qq/    → 三轨消息解耦、单权威 per-chat 并发调度/定时续聊潜水/跨人合批/复读协同、
        │                  Prompt V4 未读窗口与媒体 V2 组装、只读 MCP 查表与三阶段原子多气泡出站
        ├─ hakimi/acp/   → 原生异步 ACP JSON-RPC 2.0 会话池（群聊 K=5 复用池 + 管理员私聊隔离池）、
        │                  双层沙箱强制隔离、按需自回收 Pillow 媒体子进程
        └─ hakimi/infra/ → 混合结构化出站信封 (<reply>/<silent/>/<lookup>)、统一防泄露守卫、
                           Pre-L0 敏感脱敏、IP 固定防 SSRF 下载器、第三方插件无密钥隔离子进程

     hakimi-worker（python3 -m hakimi.daemons.worker；全局单例后台 LLM 执行器）
        └─ WarmWorkerACPPool + worker_jobs 快/慢双通道消费：
           三阈值窗口记忆提炼 + DLQ 死信隔离、夜间 4 阶段 Sleep、分段全覆盖换会话交接摘要、
           表情包视觉批量标注、入群申请同步、孤儿制品清理与双库 WAL 维护

     数据层（统一 SQLite WAL + FTS5）：
        ├─ data/runtime.db（hakimi/store/）  → 消息归档、会话状态、表情包索引、Token 统计、后台任务队列
        └─ data/memory.db （memory_engine/） → Memory Engine V3（Schema v5 账本、防反馈防火墙、Wiki、4 通道召回）

     守护与控制台：
        ├─ hakimi-supervisor（bot_runner.py / hakimi/daemons/runner.py）→ 崩溃指数退避自启、启停锁、日志轮转、doctor 体检、pin-agy 锁版
        └─ webui/（纯 Python 标准库，仅监听 127.0.0.1:8765）→ Bearer/Session 鉴权 + CSRF 防护 + Control API 实时联动
```

## 文件结构

| 路径 | 作用 |
| --- | --- |
| `hakimi/infra/` | **Layer 0 基础设施**：配置快照（`env.py`）、防 SSRF Keep-Alive HTTP（`http.py`）、跨平台文件锁（`locks.py`）、SQLite WAL 基座（`sqlite.py`）、进程树管理（`proc.py`）、结构化出站协议与防泄露守卫（`outbound_protocol.py` / `reply_guard.py` / `sanitize.py`）、不可变权限快照（`permissions.py`）、内置特性开关与第三方插件无密钥隔离宿主（`plugins.py` / `plugin_host.py`） |
| `hakimi/store/` | **Layer 1 运行态存储（`data/runtime.db`）**：统一 Schema 与迁移（`runtime_db.py` / `migrate.py`）、消息 FTS5 归档（`messages.py`）、会话状态（`sessions.py`）、表情包索引（`stickers.py`）、Token 统计（`tokens.py`）、持久化快/慢双通道后台任务队列（`jobs.py`） |
| `hakimi/acp/` | **Layer 2 原生异步 ACP 层**：纯标准库 JSON-RPC 2.0 客户端（`client.py`）、多会话群聊池/管理员隔离池/后台预热池（`pool.py`）、双层沙箱与安全 GC（`sandbox.py`）、按需自回收 Pillow 媒体子进程（`media_helper.py`） |
| `hakimi/qq/` | **Layer 2B QQ 业务引擎**：NapCat WS/HTTP 协议与三轨文本提取（`onebot.py`）、单权威并发调度/定时续聊潜水/跨人排队合批/复读协同（`scheduler.py`）、Prompt V4 未读窗口 + Context Media V2 并发组装与污染追踪（`prompt.py`）、只读 MCP 与多轮查表 `skill/wiki/history` 含图文分页（`lookup.py`）、三阶段原子多气泡出站与语音发送（`actions.py`） |
| `hakimi/daemons/` | **Layer 3 原生守护进程**：单进程异步主引擎与 Control API（`core.py`）、全局单例后台执行器（`worker.py`）、崩溃退避监控器与跨平台生命周期管理（`runner.py`） |
| `memory_engine/` | **Memory Engine V3（`data/memory.db` · Schema v5）**：Schema 迁移（`schema.py`）、单写入闸门（`ledger.py`）、确定性防反馈污染防火墙（`firewall.py`）、Wiki 知识页暂存与原子晋升（`wiki.py`）、实时入库与质量闸门（`ingest.py` / `quality_gate.py` / `normalize.py`）、4 通道混合召回与 L0 热画像（`retrieve.py`）、增量整理与 DLQ（`consolidate.py`）、夜间 4 阶段 Sleep（`sleep.py`）、跨会话续接（`continuity.py`）、零依赖分词与可选向量嵌入（`tokenizer.py` / `embedder.py`） |
| `bot_runner.py` | 跨平台统一运维 CLI（`start` / `start-bg` / `stop` / `stop-all` / `restart` / `restart-ws-guard` 热重载 / `status` / `webui` / `napcat` / `sync-sandbox` / `doctor` / `pin-agy`）；根目录 `.sh` / `.command` 均转发至此 |
| `setup_wizard.py` | 交互式/非交互式配置向导，自动生成 `0o600` 权限的 `bot.env`、`napcat/config/` 与 `docker-compose.napcat.yml` 并编译沙箱人设 |
| `bot.env.example` | 共享配置模板（运行向导生成本地 `bot.env`）：QQ 号、管理员、NapCat Token、点名词、群白名单、Prompt V4、记忆引擎及节流参数 |
| `prompt_spec.py` & `prompt_diet.py` & `skill_cards.py` | Prompt V4 单一真相源（S 层静态规则宪法、T 层状态向量、字母码权限掩码）、8 张按需加载技能卡与增量历史/记忆去重游标 |
| `silence_judge.py` & `repeat_chain.py` & `signal_filter.py` | 无状态沉默轮旁路判官（`off` / `shadow` / `active`）、连续复读检测与低信号噪声过滤 |
| `bot_permissions.py` & `qq_actions.py` | 22 项细粒度 QQ 动作权限策略引擎（`data/bot_permissions.json`，按身份与按群覆写、热重载）与 NapCat 动作解析/执行层 |
| `bot_plugins.py` & `plugins/` | 模块化插件管理器（`data/bot_plugins.json`）、19 项内置可选插件与自定义扩展模板（`_template.py.example`、`README.md`） |
| `user_memory.py` & `chat_history.py` & `sticker_library.py` & `group_requests.py` & `token_usage.py` | 领域门面与核心模块：长期记忆门面、本地聊天归档与 NapCat 分页回溯、本地表情包库（dHash 去重 + 视觉自动标注）、入群申请监控审批、Token 用量统计 |
| `agy_home.py` & `agy_oneshot.py` & `agy_session_alias.py` | 独立 `BOT_AGY_HOME` / `BOT_AGY_ADMIN_HOME` 数据目录管理、一次性 ACP 通道与会话别名映射 |
| `bot_core/` | 共享底盘工具（`sandbox_sync.py` 原子编译 `chat-sandbox/GEMINI.md` 与 `hajimi-chat.md`、`safe_primitives.py` 及兼容层） |
| `webui/` | 本地可视化 Web 控制台（纯 Python 3.9+ 标准库，仅监听 `127.0.0.1:8765`，内含总览、表情包库、插件、权限、记忆/Wiki/DLQ、Token 统计、入群审批、会话、按群配置、人设编辑与实时日志） |
| `workspace/GEMINI.md` | **线上生效的人设与规则（唯一来源）**，启动或保存时自动原子编译同步到 `chat-sandbox/` |
| `AI_INSTALL.md` | **给 AI 编程助手的自动部署手册**（含非交互 `setup_wizard.py` 参数、人类授权检查点、`doctor` 验收与故障排查） |
| `docs/` | 设计与架构文档：[人设设计](docs/CHARACTER_CARD.md)、[提示词瘦身 V2 方案](docs/PROMPT_DIET_V2.md)、[独立 agy 与精简 Agent 规划](docs/AGY_SPLIT_PLAN.md)、[分步实施手册](docs/AGY_SPLIT_RUNBOOK.md) |
| `tools/` | 离线审计与评测工具：`prompt_audit.py`（支持 V4 剖析真实请求构成）与 `prompt_replay_eval.py`（回放与红队评测） |
| `installer/` & `build_packages.py` | macOS / Windows 一键懒人包脚本、脱敏模板与打包安全审计工具（自动扫描防密钥/隐私泄露） |
| `tests/` | 全隔离单元测试与回归套件（730+ 项用例，覆盖原生三进程引擎、未读窗口、跨人合批与多气泡出站、Prompt V4、只读 MCP、Memory Engine V3、配置一致性、权限安全、WebUI 鉴权与打包审计） |

## 安全与权限模型

| 会话 | 工作目录 | 本地文件 / 命令 | 工具与出站安全策略 |
| --- | --- | --- | --- |
| 管理员自己的私聊 | `workspace/`（可选独立 `BOT_AGY_ADMIN_HOME`） | 允许 | 默认 Turbo 自动放行（`bot.env` 设 `ADMIN_DM_TURBO=0` 可改为逐条确认）；如上下文含不可信群聊/转发污染（Tainted Admin DM），自动拦截高危出站动作 |
| 群聊（管理员在群内也算） | `chat-sandbox/` | **完全禁止**（触发本地工具立即中止本轮） | 仅放行严格校验后的只读联网搜索（拦截本地路径、回环地址与 SSRF），其余工具静默拒绝 |
| 其他人私聊 | `chat-sandbox/` | **完全禁止**（同上） | 同上 |

- 管理员要让机器人干本地任务（改文件、写代码、跑脚本），请务必**私聊机器人**。
- 所有本地端口（NapCat `3000` / `3001` / `6099`、WebUI `8765`、Core Control API `9820`）默认**仅绑定 `127.0.0.1`**，局域网设备无法访问。
- WebUI 只监听本机时默认免登录（要令牌就在启动环境里设 `WEBUI_REQUIRE_AUTH=1`，`--allow-remote` 远程监听始终强制令牌）；Control API 启用本地随机 Bearer Token 鉴权（`data/run/core.token`，`0o600` 权限）；两者都有 Host/CSRF 防护；第三方扩展插件在剥离敏感环境变量的独立子进程（`plugin_host.py`）中按需运行。

### 插件化管理与 Token 省流（热生效）

在本地 Web UI（`http://127.0.0.1:8765` →「插件管理」）中可按需开关全部 **19 项内置非核心功能插件**以及放入 `plugins/` 目录的自定义扩展插件，状态保存在 `data/bot_plugins.json`，保存后通过 Control API 立即热重载并重新编译 `chat-sandbox/GEMINI.md`（不修改 `workspace/GEMINI.md` 原稿）：

- **四大分类**：
  - 群聊触发与互动：主动潜水冒泡 / 模糊昵称唤醒 / 戳一戳感知与唤醒 / 新人进群感知与欢迎 / 跟风复读 / QQ 互动与群管动作 / 本地表情包库（WebUI 导入 + 视觉自动标注 + 语义挑图 + 聊天中收藏）
  - 记忆与历史检索：长期记忆检索注入 / 跨会话对话续接 / 后台记忆自动提炼 / 夜间记忆整理 Sleep / 聊天记录自助翻查
  - 多模态与联网能力：图片与表情包视觉理解（含引用消息原图）/ 转发聊天记录解析 / 只读联网搜索
  - 提示词与体验增强：每轮风格强化与口癖防重 / 扩展群聊上下文窗口 / 人设少样本对话示例 / 长回复合并转发卡片
- **一键场景预设**：内置「极简省流模式」「日常省流均衡」「活跃群聊均衡」「全功能完整模式」，直观对比 Token 节省量。
- **扩展规范**：复制 `plugins/_template.py.example` 到 `plugins/<插件名>.py` 并继承 `bot_plugins.BotPlugin`（详见 [plugins/README.md](plugins/README.md)），在「插件管理」点击重新扫描即可启用（第三方插件自动隔离在无密钥子进程运行）。

### Prompt V4、独立 agy 目录与记忆引擎 V3

- **Prompt V4（`BOT_PROMPT_MODE=v4`，默认开启）**：顶部静态宪法稳定保 KV Cache，未读消息窗口（默认 10 条）与 8 张按需技能卡（`meme` / `poke` / `react` / `reply_at` / `history` / `wiki` / `image` / `admin_mod`）配合本地只读 MCP `qq_lookup` 按需查表；群聊 30 轮或 40k 上下文触发 `hakimi-worker` 分段全覆盖交接摘要，40 轮或 55k 强制无感换会话，配合统一 `AGY_THOUGHT_LEVEL` 防止频繁切档撕裂缓存。
- **独立 `BOT_AGY_HOME` 与管理员隔离 `BOT_AGY_ADMIN_HOME`**：将机器人会话与宿主 `~/.gemini` 完全解耦，配合 `python3 bot_runner.py pin-agy` 锁定已验证的 `agy` 二进制版本；群聊自动使用裁剪后的精简 `hajimi-chat` Agent（`BOT_LEAN_AGENT=1`）。
- **Memory Engine V3（Schema v5）**：所有记忆写入均通过单写入闸门 `ledger.py` 与确定性防反馈防火墙 `firewall.py`，杜绝模型幻觉自强化和敏感信息写入；支持在 WebUI「长期记忆」页管理群友画像、私聊隔离记忆、Wiki 知识页、冲突消解与死信队列（DLQ）重试。

### 细粒度 QQ 动作权限管理（热生效）

在本地 Web UI（`http://127.0.0.1:8765` →「权限管理」）中可按全局、身份（管理员 / 普通群友 / 机器人自主）与单个 QQ 群精细管控 **22 项 QQ 能力**：

- **覆盖能力**：消息撤回（撤回自己 / 群管撤回他人）、@提及（@指定群友 / @全体成员）、图片与表情包（网络图片 / 工作区本地图片 / 群内表情包跟图 / 本地表情包库发送与收藏）、QQ 互动（引用回复 / 戳一戳 / 消息贴表情回应）、群管高危操作（禁言 / 踢人 / 改群名片 / 设群精华，默认全部关闭）、入群审批、历史与 Wiki 查表、以及已有能力收口（复读 / 合并转发 / 只读联网搜索 / 管理员私聊本地工具）。
- **纵深防越权**：模型层仅注入本轮允许的能力掩码；`hakimi/qq/actions.py` 在三阶段原子出站前二次校验权限、消息归属、管理员/自身免禁言踢人保护、SSRF 与本地路径白名单，并统一执行 CQ 码出站硬拦截。

## 启动与停止

根目录的 `.sh` 与 `.command` 快捷脚本均统一转发至 `bot_runner.py`（自动探测 `.venv`、独立 `bot.lock`/`webui.lock` 锁保护、10MB×3 日志自动轮转）：

- **后台运行（推荐）**：在 Finder 里双击 `start-background.command`，或在终端执行 `python3 bot_runner.py start-bg`。日志分别写到 `data/hakimi-supervisor.log`、`data/hakimi-core.log` 与 `data/hakimi-worker.log`。
- **前台运行**：在 Terminal.app / iTerm 里执行 `./start.sh`（等价于 `python3 bot_runner.py start`），`Ctrl+C` 优雅停止。
- **停止全部**：`./stop.sh` 或 `python3 bot_runner.py stop-all`（仅停机器人保留 WebUI 可用 `python3 bot_runner.py stop`）。
- **热重载配置与策略**：双击 `restart-ws-guard.command` 或运行 `python3 bot_runner.py restart-ws-guard`（通过 Control API 热重载 `hakimi-core` 配置与权限，不中断在线连接）。
- **状态与体检**：`python3 bot_runner.py status` 查看进程与端口，`python3 bot_runner.py doctor` 运行全链路自检，`python3 bot_runner.py pin-agy` 锁版 `agy` 到 `BOT_AGY_HOME/bin/`。
- **可视化 Web UI**：双击 `start-webui.command`，或执行 `./webui.sh start`（支持 `start | stop | restart | status | fg | open`），自动附带一次性登录码打开 `http://127.0.0.1:8765`。
- ⚠️ 不要从 Claude 桌面应用（含其内置终端）中直接启动：受沙箱网络限制可能无法连接 `127.0.0.1`。

## 构建懒人安装包

如需构建脱敏后的 macOS 通用版（`.zip` / `.dmg`）与 Windows x64 懒人包（纯 Python，不再需要 Go 环境，自动执行防隐私/密钥泄露安全审计并生成 `SHA256SUMS.txt`）：

```bash
python3 build_packages.py
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
