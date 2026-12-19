import {
  apiDelete,
  apiGet,
  apiPost,
  apiPut,
  confirmModal,
  copyText,
  createIcon,
  escapeHtml,
  saveShortcutLabel,
  showToast,
} from '../api.js';

const TOML_SPECS = [
  {
    key: 'require_mention',
    source: 'toml',
    tab: 'listening',
    label: '严格仅 @ 点名模式',
    type: 'boolean',
    restart: 'full',
    desc: '开启后群聊只响应显式 @机器人，忽略被动潜水和普通叫名字。',
  },
  {
    key: 'display_thinking_messages',
    source: 'toml',
    tab: 'style',
    label: '显示思考过程消息',
    type: 'boolean',
    restart: 'full',
    desc: '是否将模型的思考过程输出到聊天窗口（建议关闭以保持自然聊天）。',
  },
  {
    key: 'display_tool_messages',
    source: 'toml',
    tab: 'style',
    label: '显示工具调用提示',
    type: 'boolean',
    restart: 'full',
    desc: '是否向 QQ 输出工具调用状态提示（建议关闭）。',
  },
  {
    key: 'display_reply_footer',
    source: 'toml',
    tab: 'style',
    label: '显示回复底部脚注',
    type: 'boolean',
    restart: 'full',
    desc: '是否在每条回复底部附加模型/耗时脚注（建议关闭）。',
  },
  {
    key: 'auto_compress_enabled',
    source: 'toml',
    tab: 'memory_cfg',
    label: '会话上下文自动压缩',
    type: 'boolean',
    restart: 'full',
    desc: '对话 token 接近阈值时自动总结旧上下文，避免超限报错。',
  },
  {
    key: 'auto_compress_max_tokens',
    source: 'toml',
    tab: 'memory_cfg',
    label: '自动压缩触发阈值',
    type: 'number',
    min: 8000,
    max: 1000000,
    step: 1000,
    unit: 'tokens',
    restart: 'full',
    desc: '估算会话上下文达到此 token 数时触发自动压缩。',
  },
  {
    key: 'auto_compress_min_gap_mins',
    source: 'toml',
    tab: 'memory_cfg',
    label: '自动压缩最小间隔',
    type: 'number',
    min: 1,
    max: 1440,
    step: 1,
    unit: '分',
    restart: 'full',
    desc: '同一会话两次自动压缩之间至少间隔多少分钟。',
  },
  {
    key: 'auto_compress_hard_max_tokens',
    source: 'toml',
    tab: 'memory_cfg',
    label: '自动压缩硬上限',
    type: 'number',
    min: 0,
    max: 2000000,
    step: 1000,
    unit: 'tokens',
    restart: 'full',
    desc: '上下文超过此值时不必等满最小间隔就再次压缩（0 = 关闭），防止高活跃群在间隔期内滚雪球。',
  },
  {
    key: 'auto_compress_hard_min_gap_mins',
    source: 'toml',
    tab: 'memory_cfg',
    label: '硬上限压缩间隔',
    type: 'number',
    min: 1,
    max: 1440,
    step: 1,
    unit: '分',
    restart: 'full',
    desc: '超过硬上限时，两次压缩之间至少间隔多少分钟（防止反复压缩）。',
  },
  {
    key: 'agent_session_idle_timeout_mins',
    source: 'toml',
    tab: 'memory_cfg',
    label: 'ACP 进程空闲回收',
    type: 'number',
    min: 1,
    max: 1440,
    step: 1,
    unit: '分',
    restart: 'full',
    desc: '空闲超过此时长自动释放底层 ACP 子进程（下次聊天自动重建）。',
  },
  {
    key: 'reset_on_idle_mins',
    source: 'toml',
    tab: 'memory_cfg',
    label: '长时静默重置上下文',
    type: 'number',
    min: 0,
    max: 10080,
    step: 1,
    unit: '分',
    restart: 'full',
    desc: '群聊或私聊冷场超过此时长后自动开一个新会话（WebUI 里会多出一条同名对话）。0 = 关闭：永远沿用原来的会话窗口，重启也不换新，上下文由自动压缩控制长度。',
  },
];

const THOUGHT_KEYS = new Set([
  'AGY_THOUGHT_LEVEL',
  'AGY_TASK_THOUGHT_LEVEL',
  'MEMORY_EFFORT',
]);

const THOUGHT_LABELS = {
  minimal: '极简',
  low: '轻度',
  medium: '均衡',
  high: '较深',
  xhigh: '深度',
};

const SEGMENT_SELECT_LABELS = {
  BOT_PROMPT_MODE: {
    lean: 'lean · 增量规则',
    v2: 'v2 · 宪法省流',
    v4: 'v4 · 技能卡与洗白',
    full: 'full · 每轮全量',
  },
  MEMORY_AGY_TRANSPORT: {
    print: 'print · 旧版 CLI',
    acp: 'acp · 精简 ACP',
  },
};

const MODEL_PICKER_KEYS = new Set([
  'AGY_CHAT_MODEL',
  'MEMORY_MODEL',
]);

const ENV_TAB_MAP = {
  // 1. Listening, wakeup, batch merge & multi-bubble reply
  GUARD_AMBIENT_LISTEN: 'listening',
  GUARD_AMBIENT_DAILY_LIMIT: 'listening',
  GUARD_SOFT_CALL_WAKEUP: 'listening',
  AMBIENT_MIN_GAP_SECS: 'listening',
  AMBIENT_LOOKUP_ENABLED: 'listening',
  AMBIENT_LOOKUP_MAX_PER_HOUR: 'listening',
  ACTIVE_CONV_WINDOW_SECS: 'listening',
  ACTIVE_CONV_MIN_GAP_SECS: 'listening',
  LOW_SIGNAL_FILLER: 'listening',
  GUARD_POKE_LISTEN: 'listening',
  GUARD_POKE_COOLDOWN_SECS: 'listening',
  GUARD_JOIN_LISTEN: 'listening',
  GUARD_JOIN_BATCH_SECS: 'listening',
  GUARD_JOIN_COOLDOWN_SECS: 'listening',
  BATCH_MERGE_ENABLED: 'listening',
  BATCH_MAX_ITEMS: 'listening',
  BATCH_GATHER_MS: 'listening',
  REPLY_MULTI_BUBBLE: 'listening',
  REPLY_MAX_BUBBLES: 'listening',
  REPLY_SINGLE_MAX_BUBBLES: 'listening',
  REPLY_BUBBLE_GAP_MS: 'listening',
  // 2. Media, stickers, repeat & forward
  VISION_QUOTED_IMAGES: 'media',
  CONTEXT_MEDIA_V2: 'media',
  UNSEEN_IMAGE_MAX: 'media',
  CONTEXT_IMAGE_MAX_AGE_SECS: 'media',
  FORWARD_MSG_READ_ENABLED: 'media',
  FORWARD_MSG_READ_IMAGES: 'media',
  MAX_RAW_IMAGE_BYTES: 'media',
  STICKER_MAX_TOTAL_BYTES: 'media',
  STICKER_COLLECT_PER_CHAT_DAILY_LIMIT: 'media',
  STICKER_COLLECT_PER_USER_DAILY_LIMIT: 'media',
  STICKER_AUTO_APPROVE_NON_ADMIN: 'media',
  REPEAT_ENABLED: 'media',
  REPEAT_PHOTOS: 'media',
  REPEAT_MIN_COUNT: 'media',
  REPEAT_WINDOW_SECS: 'media',
  REPEAT_COOLDOWN_SECS: 'media',
  REPEAT_MAX_CHARS: 'media',
  REPEAT_BLOCK_WORDS: 'media',
  FORWARD_LONG_MSG_GROUP: 'media',
  FORWARD_LONG_MSG_DM: 'media',
  FORWARD_LONG_MSG_CHARS: 'media',
  FORWARD_MIN_CHARS: 'media',
  FORWARD_MIN_LINES: 'media',
  FORWARD_NODE_MAX_CHARS: 'media',
  FORWARD_NICKNAME: 'media',
  // 3. Naming & display
  BOT_CALL_NAMES: 'style',
  BOT_SOFT_CALL_CUES: 'style',
  BOT_CALL_POSITION_ONLY: 'style',
  ADMIN_DM_TURBO: 'style',
  // 4. Reasoning, unseen window, rollover & router
  AGY_CHAT_MODEL: 'reasoning',
  AGY_THOUGHT_LEVEL: 'reasoning',
  AGY_TASK_THOUGHT_LEVEL: 'reasoning',
  BOT_PROMPT_MODE: 'reasoning',
  GROUP_HISTORY_COUNT: 'reasoning',
  UNSEEN_WINDOW_ENABLED: 'reasoning',
  GROUP_UNSEEN_MAX: 'reasoning',
  GROUP_UNSEEN_MAX_CHARS: 'reasoning',
  ROLLOVER_TURNS: 'reasoning',
  ROLLOVER_CTX: 'reasoning',
  ROLLOVER_FORCE_TURNS: 'reasoning',
  ROLLOVER_FORCE_CTX: 'reasoning',
  ROLLOVER_IDLE_SECS: 'reasoning',
  ROLLOVER_SUMMARY_MAX_CHARS: 'reasoning',
  ROLLOVER_HANDOFF_RAW_LINES: 'reasoning',
  PROMPT_V4_MAX_CHARS: 'reasoning',
  BOT_ROUTER_URL: 'reasoning',
  BOT_ROUTER_MODEL: 'reasoning',
  BOT_ROUTER_API_KEY: 'reasoning',
  MEMORY_MODEL: 'reasoning',
  MEMORY_EFFORT: 'reasoning',
  MEMORY_AGY_TRANSPORT: 'reasoning',
  // 5. Architecture, isolation & ACP pools
  BOT_AGY_HOME: 'architecture',
  BOT_MCP_PULL_ENABLED: 'architecture',
  SANDBOX_ISOLATE_HOME: 'architecture',
  WORKER_ACP_POOL_SIZE: 'architecture',
  ACP_SESSIONS_PER_PROC: 'architecture',
  // 6. Identity, connection & timeouts
  BOT_QQ_ID: 'system',
  BOT_NAME: 'system',
  ADMIN_QQ_IDS: 'system',
  BOT_OWNER_QQ: 'system',
  GROUP_WHITELIST_ENABLED: 'system',
  GROUP_WHITELIST_IDS: 'system',
  IGNORED_BOT_QQ_IDS: 'system',
  PEER_BOT_QQ_IDS: 'system',
  PEER_BOT_NAMES: 'system',
  PEER_BOT_WAKE_PER_HOUR: 'system',
  PEER_BOT_WAKE_COOLDOWN_SECS: 'system',
  BOT_OWNER_NAME: 'system',
  BOT_SELF_CORE: 'system',
  UPSTREAM_ERROR_REPLY: 'system',
  NAPCAT_HTTP_URL: 'system',
  NAPCAT_WS_URL: 'system',
  NAPCAT_TOKEN: 'system',
  GROUP_TURN_TIMEOUT_SECS: 'system',
  ADMIN_DM_TIMEOUT_SECS: 'system',
  TOKEN_USAGE_RETENTION_DAYS: 'system',
  AGY_BIN: 'system',
  AGY_WORK_DIR: 'system',
};

const GROUP_STATE_KEYS = [
  'GROUP_STATE_BLOCK_ENABLED',
  'GROUP_STATE_MAX_CHARS',
  'GROUP_STATE_CURATOR',
  'PEER_BOT_NOMINATE',
  'PEER_BOT_AUTO_ACCEPT_AFTER',
  'SELF_MEMORY_WEEKLY_PRUNE',
];

const MEMORY_COMMON_KEYS = new Set([
  'USER_MEMORY_ENABLED',
  'MEMORY_GROUP_MEMORY_ENABLED',
  'MEMORY_SLEEP_ENABLED',
  'CHAT_HISTORY_ENABLED',
]);

const TAB_GROUPS = [
  {
    label: '快速切换',
    items: [
      { id: 'presets', label: '场景预设', icon: 'layers' },
    ],
  },
  {
    label: '互动与发言',
    items: [
      { id: 'listening', label: '监听与唤醒', icon: 'activity' },
      { id: 'media', label: '媒体与转发', icon: 'repeat' },
      { id: 'style', label: '点名与显示', icon: 'chat' },
    ],
  },
  {
    label: '模型与记忆',
    items: [
      { id: 'reasoning', label: '模型与提示词', icon: 'cpu' },
      { id: 'memory_cfg', label: '记忆与会话', icon: 'brain' },
    ],
  },
  {
    label: '系统与架构',
    items: [
      { id: 'architecture', label: '精简与隔离', icon: 'box' },
      { id: 'system', label: '基础与连接', icon: 'server' },
    ],
  },
];

const TABS = TAB_GROUPS.flatMap((g) => g.items);
const TAB_ALIASES = {
  repeat: 'media',
  advanced: 'architecture',
};

const REPEAT_QUICK_SAMPLES = [
  '666',
  '哈基米出来玩',
  'https://example.com',
  '13800138000',
  '笑死我了',
  '/help',
  '确实',
  '猫猫今天吃啥',
];

function toBool(v) {
  if (typeof v === 'boolean') return v;
  return ['1', 'true', 'yes', 'on'].includes(String(v ?? '').trim().toLowerCase());
}

function splitTags(val) {
  return String(val ?? '')
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function valuesEqual(a, b, type) {
  if (type === 'boolean') return toBool(a) === toBool(b);
  if (type === 'number') {
    const sa = String(a ?? '').trim();
    const sb = String(b ?? '').trim();
    if (sa !== '' && sb !== '' && !Number.isNaN(Number(sa)) && !Number.isNaN(Number(sb))) {
      return Number(sa) === Number(sb);
    }
    return sa === sb;
  }
  if (type === 'tags') {
    return splitTags(a).join(',') === splitTags(b).join(',');
  }
  return String(a ?? '').trim() === String(b ?? '').trim();
}

function numOr(val, fallback) {
  if (val === undefined || val === null) return fallback;
  const s = String(val).trim();
  if (s === '') return fallback;
  const n = Number(s);
  return Number.isFinite(n) ? n : fallback;
}

function fieldNeedsRestart(field) {
  if (!field) return true;
  if (field.source === 'toml') return true;
  return field.restart !== 'none';
}

export async function mount(container, ctx) {
  const validTabIds = new Set(TABS.map((t) => t.id));
  const rawParamTab = String(ctx.params?.tab || '').trim();
  const resolvedParamTab = TAB_ALIASES[rawParamTab] || rawParamTab;
  let activeTab = validTabIds.has(resolvedParamTab) ? resolvedParamTab : 'presets';
  let searchQuery = '';

  let wbData = null;
  let cfgData = null;
  let allFields = []; // unified list of { key, source:'env'|'toml', tab, advanced?, ...schema }
  let fieldMap = new Map();

  let baseEnv = {};
  let baseToml = {};
  let draftEnv = {};
  let draftToml = {};
  let selectedPresetId = '';
  let showPresetForm = false;
  let showDiffDrawer = false;
  let revealedSecrets = new Set();
  let lastPositiveVals = new Map();
  let saving = false;
  let loadSeq = 0;

  function isFieldReadonly(field) {
    return Boolean(field && (field.readonly || field.read_only));
  }

  function filterWritableEnv(envObj) {
    const out = {};
    for (const [k, v] of Object.entries(envObj || {})) {
      const f = fieldMap.get(`env:${k}`);
      if (f && isFieldReadonly(f)) continue;
      out[k] = v;
    }
    return out;
  }

  function isZeroUnlimited(field, val) {
    if (!field?.zero_label) return false;
    const s = String(val ?? '').trim();
    return s !== '' && Number(s) === 0;
  }

  function syncZeroControlUi(body, fid, field, rawVal) {
    if (!field?.zero_label) return;
    const s = String(rawVal ?? '').trim();
    const num = s === '' ? NaN : Number(s);
    const zeroOn = Number.isFinite(num) && num === 0;
    if (Number.isFinite(num) && num > 0) {
      lastPositiveVals.set(fid, num);
    }
    const wrap = body.querySelector(`[data-zero-wrap="${CSS.escape(fid)}"]`);
    if (wrap) wrap.classList.toggle('is-unlimited', zeroOn);
    const btn = body.querySelector(`[data-zero-toggle="${CSS.escape(fid)}"]`);
    if (btn) {
      btn.classList.toggle('active', zeroOn);
      btn.setAttribute('aria-pressed', zeroOn ? 'true' : 'false');
    }
  }

  // Repeat tester state
  let repeatInput = '';
  let repeatResult = null;
  let repeatHistory = [];

  let destroyed = false;

  // Build static top shell so search box NEVER loses IME focus
  container.innerHTML = `
    <div class="settings-layout">
      <aside class="settings-nav">
        <div class="search-box">
          <span class="search-icon">${createIcon('search', 14)}</span>
          <input type="text" id="set-search-input" placeholder="搜索全部参数" autocomplete="off" />
          <button type="button" class="search-clear" id="set-search-clear" style="display:none;" aria-label="清除搜索">${createIcon('x', 12)}</button>
        </div>
        <nav class="vnav" id="set-tabs">
          ${TAB_GROUPS.map((grp) => `
            <div class="vnav-group">
              <div class="vnav-group-label">${escapeHtml(grp.label)}</div>
              ${grp.items.map((t) => `
                <button type="button" class="vnav-item ${t.id === activeTab ? 'active' : ''}" data-tab="${t.id}">
                  ${createIcon(t.icon, 16)}
                  <span>${escapeHtml(t.label)}</span>
                  <span class="dirty-dot" data-tab-dot="${t.id}" style="display:none;" title="有未保存的改动"></span>
                </button>
              `).join('')}
            </div>
          `).join('')}
        </nav>
      </aside>

      <div class="settings-main">
        <div id="set-body">
          <div class="loading-skeleton" style="height:260px;"></div>
        </div>
        <div id="set-sticky-root"></div>
      </div>
    </div>
  `;

  function buildFieldCatalog() {
    const list = [];
    const schemaGroups = Array.isArray(cfgData?.schema) ? cfgData.schema : [];

    for (const grp of schemaGroups) {
      const gid = grp.id || grp.group || '';
      const items = grp.fields || grp.items || [];
      for (const it of items) {
        let tab = ENV_TAB_MAP[it.key];
        let advanced = false;
        if (!tab) {
          if (gid === 'memory') {
            tab = 'memory_cfg';
            advanced = !MEMORY_COMMON_KEYS.has(it.key);
          } else if (gid === 'identity' || gid === 'connection') {
            tab = 'system';
          } else if (gid === 'persona_cues') {
            tab = 'style';
          } else if (gid === 'repeat' || gid === 'forward' || gid === 'media_read') {
            tab = 'media';
          } else if (gid === 'pacing') {
            tab = 'listening';
          } else if (gid === 'advanced') {
            tab = 'architecture';
          } else {
            tab = 'system';
          }
        }
        list.push({
          ...it,
          source: 'env',
          tab,
          schemaGroup: gid,
          advanced,
        });
      }
    }

    for (const ts of TOML_SPECS) {
      list.push({ ...ts, schemaGroup: 'toml', advanced: false });
    }

    allFields = list;
    fieldMap = new Map(list.map((f) => [`${f.source}:${f.key}`, f]));
  }

  function getVal(field, fromBase = false) {
    if (field.source === 'toml') {
      return (fromBase ? baseToml : draftToml)[field.key];
    }
    return (fromBase ? baseEnv : draftEnv)[field.key];
  }

  function setVal(field, val) {
    if (isFieldReadonly(field)) return;
    if (field.source === 'toml') {
      draftToml[field.key] = val;
    } else {
      draftEnv[field.key] = val;
    }
    selectedPresetId = '';
  }

  function computeDiff() {
    const envChanged = {};
    const tomlChanged = {};
    const items = [];
    for (const f of allFields) {
      if (isFieldReadonly(f)) continue;
      const base = getVal(f, true);
      const cur = getVal(f, false);
      if (!valuesEqual(base, cur, f.type)) {
        if (f.source === 'toml') tomlChanged[f.key] = cur;
        else envChanged[f.key] = cur;
        items.push({ field: f, from: base, to: cur });
      }
    }
    const needsRestart = items.some(({ field }) => fieldNeedsRestart(field));
    const scope = items.length === 0 ? 'none' : (needsRestart ? 'full' : 'none');
    return { envChanged, tomlChanged, items, total: items.length, scope };
  }

  function updateTabDirtyDots() {
    const diff = computeDiff();
    const dirtyTabs = new Set(diff.items.map((x) => x.field.tab));
    for (const t of TABS) {
      const dot = container.querySelector(`[data-tab-dot="${t.id}"]`);
      if (dot) dot.style.display = dirtyTabs.has(t.id) ? 'inline-block' : 'none';
    }
    refreshPacingSummary();
    renderStickyBar(diff);
  }

  function formatDisplayVal(field, val) {
    if (field.type === 'boolean') return toBool(val) ? '开' : '关';
    if (field.type === 'secret') return '••••••';
    const s = String(val ?? '').trim();
    if (field.type === 'number' && field.zero_label && s !== '' && Number(s) === 0) {
      return field.zero_label;
    }
    if (THOUGHT_KEYS.has(field.key) && THOUGHT_LABELS[s]) return THOUGHT_LABELS[s];
    if (SEGMENT_SELECT_LABELS[field.key] && SEGMENT_SELECT_LABELS[field.key][s]) {
      return SEGMENT_SELECT_LABELS[field.key][s];
    }
    return field.unit && s ? `${s}${field.unit}` : (s || '(空)');
  }

  function renderStickyBar(diff = computeDiff()) {
    const root = container.querySelector('#set-sticky-root');
    if (!root) return;
    if (diff.total === 0) {
      root.innerHTML = '';
      showDiffDrawer = false;
      return;
    }

    const isHotOnly = diff.scope === 'none';
    const primaryLabel = isHotOnly ? '保存并生效' : '保存并重启机器人';
    const scopeHint = isHotOnly
      ? '保存后立即生效，无需重启'
      : '包含启动期配置，需要重启机器人才能完全生效';

    root.innerHTML = `
      <div class="sticky-action-bar">
        <div class="row-between wrap">
          <div class="row-sm wrap">
            <span class="dirty-dot"></span>
            <span class="font-semibold text-sm">${diff.total} 项改动未保存</span>
            <span class="text-xs text-muted">${scopeHint}</span>
            <button type="button" class="link-btn text-xs" id="set-toggle-diff">${showDiffDrawer ? '收起' : '查看改动'}</button>
          </div>
          <div class="row-sm wrap">
            <button type="button" class="btn btn-ghost btn-sm" id="set-revert-btn" ${saving ? 'disabled' : ''}>撤销</button>
            ${isHotOnly ? '' : `<button type="button" class="btn btn-secondary btn-sm" id="set-save-only-btn" ${saving ? 'disabled' : ''}>仅保存 <span class="text-muted">${saveShortcutLabel()}</span></button>`}
            <button type="button" class="btn btn-primary btn-sm" id="set-save-apply-btn" ${saving ? 'disabled' : ''}>${escapeHtml(primaryLabel)}</button>
          </div>
        </div>
        ${showDiffDrawer ? `
          <div class="sticky-diff-panel">
            ${diff.items.map(({ field, to }) => `
              <span class="badge">${escapeHtml(field.label)} → <strong style="color:var(--text);">${escapeHtml(formatDisplayVal(field, to))}</strong></span>
            `).join('')}
          </div>
        ` : ''}
      </div>
    `;

    root.querySelector('#set-toggle-diff')?.addEventListener('click', () => {
      showDiffDrawer = !showDiffDrawer;
      renderStickyBar();
    });
    root.querySelector('#set-revert-btn')?.addEventListener('click', () => {
      draftEnv = { ...baseEnv };
      draftToml = { ...baseToml };
      selectedPresetId = '';
      renderBody();
      updateTabDirtyDots();
    });
    root.querySelector('#set-save-only-btn')?.addEventListener('click', () => saveChanges('none'));
    root.querySelector('#set-save-apply-btn')?.addEventListener('click', () => {
      saveChanges(isHotOnly ? 'none' : 'restart-bot');
    });
  }

  async function saveChanges(applyRestart = 'none', explicitPayload = null) {
    if (saving) return;
    const diff = explicitPayload ? null : computeDiff();
    const envUpdates = explicitPayload ? explicitPayload.env : diff.envChanged;
    const tomlUpdates = explicitPayload ? explicitPayload.toml : diff.tomlChanged;
    const totalCount = Object.keys(envUpdates).length + Object.keys(tomlUpdates).length;
    if (totalCount === 0) {
      showToast('当前没有待保存的改动', 'info');
      return;
    }

    if (applyRestart === 'restart-bot') {
      const ok = await confirmModal({
        title: '保存配置并平滑重启机器人？',
        message: `将写入 ${totalCount} 项配置并自动平滑重启机器人以完整生效，期间会有数秒短暂中断。`,
        confirmText: '保存并重启',
      });
      if (!ok || destroyed) return;
    }

    saving = true;
    renderStickyBar();
    try {
      const res = await apiPut('/api/workbench', {
        env_updates: envUpdates,
        toml_updates: tomlUpdates,
        apply_restart: applyRestart,
      });
      if (destroyed) return;
      const ctrl = res?.control_result;
      if (ctrl && ctrl.ok === false) {
        showToast(`配置已保存，但重启失败: ${ctrl.error || ctrl.message}`, 'warning');
      } else if (applyRestart === 'reload-core') {
        showToast(`已保存 ${totalCount} 项配置并热重载 hakimi-core`, 'success');
      } else if (applyRestart === 'restart-bot') {
        showToast(`已保存 ${totalCount} 项配置并平滑重启机器人`, 'success');
      } else if (res?.restart_scope === 'none') {
        showToast(`已保存 ${totalCount} 项配置，已生效`, 'success');
      } else {
        showToast(`已保存 ${totalCount} 项配置到磁盘（重启后生效）`, 'success');
      }
      await loadAll({ keepTab: true, wbOverride: res?.state || null });
      ctx.refreshGlobalStatus?.({ silent: true });
    } catch (err) {
      if (!destroyed) showToast(`保存失败: ${err.message}`, 'error');
    } finally {
      saving = false;
      if (!destroyed) updateTabDirtyDots();
    }
  }

  function renderFieldRow(field) {
    const fid = `${field.source}:${field.key}`;
    const val = getVal(field, false);
    const ro = isFieldReadonly(field);
    const disAttr = ro ? ' disabled' : '';
    const dirty = !ro && !valuesEqual(getVal(field, true), val, field.type);
    const isStack = field.type === 'tags' || MODEL_PICKER_KEYS.has(field.key);

    let controlHtml = '';
    if (field.type === 'boolean') {
      const checked = toBool(val);
      controlHtml = `
        <label class="switch">
          <input type="checkbox" data-fid="${escapeHtml(fid)}" ${checked ? 'checked' : ''}${disAttr} />
          <span class="switch-track"></span>
        </label>
      `;
    } else if (THOUGHT_KEYS.has(field.key)) {
      const opts = Array.isArray(wbData?.thought_options) && wbData.thought_options.length
        ? wbData.thought_options
        : (field.options || ['minimal', 'low', 'medium', 'high', 'xhigh']);
      const cur = String(val || 'medium');
      controlHtml = `
        <div class="segment-group" data-seg-fid="${escapeHtml(fid)}">
          ${opts.map((o) => `
            <button type="button" class="segment-btn ${cur === o ? 'active' : ''}" data-seg-val="${escapeHtml(o)}"${disAttr}>
              ${escapeHtml(THOUGHT_LABELS[o] || o)}
            </button>
          `).join('')}
        </div>
      `;
    } else if (SEGMENT_SELECT_LABELS[field.key]) {
      const labelsMap = SEGMENT_SELECT_LABELS[field.key];
      const opts = Array.isArray(field.options) && field.options.length ? field.options : Object.keys(labelsMap);
      const cur = String(val || field.default || opts[0] || '');
      controlHtml = `
        <div class="segment-group" data-seg-fid="${escapeHtml(fid)}">
          ${opts.map((o) => `
            <button type="button" class="segment-btn ${cur === o ? 'active' : ''}" data-seg-val="${escapeHtml(o)}"${disAttr}>
              ${escapeHtml(labelsMap[o] || o)}
            </button>
          `).join('')}
        </div>
      `;
    } else if (MODEL_PICKER_KEYS.has(field.key)) {
      const isChatModel = field.key === 'AGY_CHAT_MODEL';
      const presets = isChatModel
        ? (Array.isArray(wbData?.chat_model_options)
          ? wbData.chat_model_options
          : ['gemini-4-neon', 'gemini-4-hydrogen', 'gemini-4-carbon'])
        : (Array.isArray(wbData?.memory_model_options)
          ? wbData.memory_model_options
          : ['gemini-4-neon', 'gemini-3-flash', 'gemini-2.5-pro', 'gemini-2.5-flash']);
      const cur = String(val || '');
      const inheritLabel = isChatModel ? 'agy 默认' : '';
      const allowInherit = Boolean(inheritLabel);
      const placeholder = isChatModel ? '留空则用 agy 默认，或输入模型系列 ID' : '或输入自定义模型 ID';
      controlHtml = `
        <div class="stack-sm" style="width:100%;">
          <div class="filter-pills">
            ${allowInherit ? `<button type="button" class="pill-btn ${cur === '' ? 'active' : ''}" data-model-fid="${escapeHtml(fid)}" data-model-pick=""${disAttr}>${escapeHtml(inheritLabel)}</button>` : ''}
            ${presets.map((m) => `
              <button type="button" class="pill-btn ${cur === m ? 'active' : ''}" data-model-fid="${escapeHtml(fid)}" data-model-pick="${escapeHtml(m)}"${disAttr}>${escapeHtml(m)}</button>
            `).join('')}
          </div>
          <input type="text" class="input input-sm mono" data-fid="${escapeHtml(fid)}" value="${escapeHtml(cur)}" placeholder="${escapeHtml(placeholder)}" style="max-width:340px;"${disAttr} />
        </div>
      `;
    } else if (field.type === 'select') {
      const opts = field.options || [];
      controlHtml = `
        <select class="select select-sm" data-fid="${escapeHtml(fid)}" style="width:180px;"${disAttr}>
          ${opts.map((o) => `<option value="${escapeHtml(o)}" ${String(val) === String(o) ? 'selected' : ''}>${escapeHtml(o)}</option>`).join('')}
        </select>
      `;
    } else if (field.type === 'number') {
      const hasRange = field.min !== undefined && field.max !== undefined && (field.max - field.min) <= 200000;
      const numVal = val !== undefined && val !== null && val !== '' ? Number(val) : '';
      const step = field.step || (field.max > 10000 ? 1000 : 1);
      const zeroOn = isZeroUnlimited(field, val);
      if (field.zero_label && numVal !== '' && Number(numVal) > 0) {
        lastPositiveVals.set(fid, Number(numVal));
      }
      controlHtml = `
        <div class="range-control${field.zero_label ? ' has-zero-toggle' : ''}${zeroOn ? ' is-unlimited' : ''}" data-zero-wrap="${escapeHtml(fid)}">
          ${field.zero_label ? `<button type="button" class="pill-btn range-unlimited-btn${zeroOn ? ' active' : ''}" data-zero-toggle="${escapeHtml(fid)}" aria-pressed="${zeroOn ? 'true' : 'false'}" title="设为 0 表示${escapeHtml(field.zero_label)}"${disAttr}>${escapeHtml(field.zero_label)}</button>` : ''}
          ${hasRange ? `<input type="range" data-range-fid="${escapeHtml(fid)}" min="${field.min}" max="${field.max}" step="${step}" value="${numVal === '' ? field.min : Math.min(field.max, Math.max(field.min, numVal))}"${disAttr} />` : ''}
          <input type="number" class="input input-sm mono" data-fid="${escapeHtml(fid)}" ${field.min !== undefined ? `min="${field.min}"` : ''} ${field.max !== undefined ? `max="${field.max}"` : ''} step="${step}" value="${escapeHtml(numVal)}"${disAttr} />
          ${field.unit ? `<span class="unit-label">${escapeHtml(field.unit)}</span>` : ''}
        </div>
      `;
    } else if (field.type === 'secret') {
      const shown = revealedSecrets.has(fid);
      const strVal = String(val || '');
      const isMasked = strVal.includes('•');
      controlHtml = `
        <div class="row-sm" style="width:280px;">
          <input type="${shown ? 'text' : 'password'}" class="input input-sm mono flex-1" data-fid="${escapeHtml(fid)}" value="${escapeHtml(strVal)}" placeholder="${ro ? '仅限本地 bot.env 修改' : isMasked ? '已脱敏，输入新值可覆盖' : '输入密钥'}" autocomplete="off"${disAttr} />
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-toggle-secret="${escapeHtml(fid)}" title="${shown ? '隐藏' : '显示'}">${createIcon(shown ? 'eyeOff' : 'eye', 14)}</button>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-copy-secret="${escapeHtml(fid)}" title="${isMasked ? '密钥已脱敏' : '复制'}">${createIcon('copy', 14)}</button>
        </div>
      `;
    } else if (field.type === 'tags') {
      const tags = splitTags(val);
      controlHtml = `
        <div class="chip-editor" data-chip-fid="${escapeHtml(fid)}" style="width:100%;">
          ${tags.map((t, idx) => `
            <span class="chip">
              <span>${escapeHtml(t)}</span>
              ${ro ? '' : `<button type="button" class="chip-remove" data-chip-del="${idx}" aria-label="删除">×</button>`}
            </span>
          `).join('')}
          ${ro ? (tags.length ? '' : '<span class="text-xs text-muted">(空)</span>') : `<input type="text" data-chip-input="${escapeHtml(fid)}" placeholder="输入后按回车或逗号添加" />`}
        </div>
      `;
    } else {
      controlHtml = `
        <input type="text" class="input input-sm mono" data-fid="${escapeHtml(fid)}" value="${escapeHtml(val ?? '')}" style="width:280px;"${ro ? ' readonly disabled title="出于安全策略，该参数仅支持在本地 bot.env 中修改"' : ''} />
      `;
    }

    const extraAction = field.key === 'GROUP_WHITELIST_IDS'
      ? `<button type="button" class="link-btn text-xs" data-goto-napcat-wl style="margin-top:6px;color:var(--accent);">在 QQ 连接页按群勾选 ${createIcon('arrowRight', 12)}</button>`
      : '';

    return `
      <div class="setting-row${isStack ? ' setting-row-stack' : ''}${dirty ? ' is-dirty' : ''}" data-row-fid="${escapeHtml(fid)}">
        <div class="setting-info">
          <div class="setting-title-line">
            <span class="setting-label">${escapeHtml(field.label || field.key)}</span>
            <span class="setting-key">${escapeHtml(field.source === 'toml' ? `config.toml · ${field.key}` : field.key)}</span>
            ${ro ? '<span class="badge badge-sm badge-muted" title="出于安全限制，此项仅支持在本地 bot.env 中手动修改">只读</span>' : ''}
          </div>
          ${field.desc ? `<div class="setting-desc">${escapeHtml(field.desc)}</div>` : ''}
          ${extraAction}
        </div>
        <div class="setting-control">${controlHtml}</div>
      </div>
    `;
  }

  function renderPacingSummary() {
    const ambientOn = toBool(draftEnv.GUARD_AMBIENT_LISTEN);
    const pokeOn = toBool(draftEnv.GUARD_POKE_LISTEN ?? '1');
    const pokeCd = numOr(draftEnv.GUARD_POKE_COOLDOWN_SECS, 15);
    const joinOn = toBool(draftEnv.GUARD_JOIN_LISTEN ?? '1');
    const joinCd = numOr(draftEnv.GUARD_JOIN_COOLDOWN_SECS, 60);
    const reqMention = toBool(draftToml.require_mention);
    const minGap = numOr(draftEnv.AMBIENT_MIN_GAP_SECS, 120);
    const acWin = numOr(draftEnv.ACTIVE_CONV_WINDOW_SECS, 60);
    const acGap = numOr(draftEnv.ACTIVE_CONV_MIN_GAP_SECS, 10);
    const dailyCap = numOr(draftEnv.GUARD_AMBIENT_DAILY_LIMIT, 300);
    const dailyText = dailyCap > 0 ? `每日不 @ 上限 ${dailyCap} 次` : '每日不 @ 次数不限';
    const acText = acWin > 0 ? `续聊 ${acWin}s 内每 ${acGap}s 打包` : '续聊已关';
    const pokeText = pokeOn
      ? (pokeCd > 0 ? `戳一戳唤醒已开（冷却 ${pokeCd}s）` : '戳一戳唤醒已开（无冷却）')
      : '戳一戳唤醒已关';
    const joinText = joinOn
      ? (joinCd > 0 ? `进群感知已开（冷却 ${joinCd}s）` : '进群感知已开（无冷却）')
      : '进群感知已关';
    const modeText = reqMention
      ? `严格仅 @ 模式（被动潜水已屏蔽）· ${pokeText} · ${joinText}`
      : ambientOn
        ? `全群定时潜水已开（每 ${minGap}s）· ${acText} · ${dailyText} · ${pokeText} · ${joinText}`
        : `被动潜水已关闭 · ${acText} · ${pokeText} · ${joinText}`;
    return `
      <div class="alert-banner ${reqMention ? 'alert-warning' : ''}" id="set-pacing-summary">
        <div class="row-sm">
          <span class="${reqMention ? 'text-amber' : 'text-muted'}">${createIcon(reqMention ? 'alert' : 'info', 16)}</span>
          <span>${escapeHtml(modeText)}</span>
        </div>
      </div>
    `;
  }

  function refreshPacingSummary() {
    const el = container.querySelector('#set-pacing-summary');
    if (!el) return;
    el.outerHTML = renderPacingSummary();
  }

  function renderPresetsTab() {
    const presets = Array.isArray(wbData?.presets) ? wbData.presets : [];
    const activePresetId = wbData?.active_preset_id || '';
    const ambientOn = toBool(draftEnv.GUARD_AMBIENT_LISTEN);
    const reqMention = toBool(draftToml.require_mention);
    const repeatOn = toBool(draftEnv.REPEAT_ENABLED);
    const ambientGap = numOr(draftEnv.AMBIENT_MIN_GAP_SECS, 120);
    const dailyLimit = numOr(draftEnv.GUARD_AMBIENT_DAILY_LIMIT, 300);
    const chat = THOUGHT_LABELS[draftEnv.AGY_THOUGHT_LEVEL] || draftEnv.AGY_THOUGHT_LEVEL || '均衡';
    const task = THOUGHT_LABELS[draftEnv.AGY_TASK_THOUGHT_LEVEL] || draftEnv.AGY_TASK_THOUGHT_LEVEL || '深度';

    return `
      <div class="stack-lg">
        <section class="section">
          <div class="section-head">
            <div>
              <h2 class="section-title">当前生效</h2>
              <p class="section-desc">机器人此刻的行为组合，可以保存为自定义预设随时切回。</p>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" id="set-toggle-preset-form">
              ${createIcon(showPresetForm ? 'x' : 'plus', 14)}${showPresetForm ? '取消' : '存为预设'}
            </button>
          </div>
          <div class="kpi-strip">
            <div class="kpi"><span class="kpi-label">监听模式</span><span class="kpi-value" style="font-size:20px;">${reqMention ? '仅 @ 回复' : ambientOn ? '定时潜水' : '点名模式'}</span></div>
            <div class="kpi"><span class="kpi-label">潜水与上限</span><span class="kpi-value" style="font-size:20px;">${ambientGap}s <span class="kpi-unit">/ ${dailyLimit > 0 ? `日上限 ${dailyLimit}` : '不限'}</span></span></div>
            <div class="kpi"><span class="kpi-label">思考强度</span><span class="kpi-value" style="font-size:20px;">${escapeHtml(chat)}</span><span class="kpi-sub">管理员任务 ${escapeHtml(task)}</span></div>
            <div class="kpi"><span class="kpi-label">群聊复读</span><span class="kpi-value" style="font-size:20px;">${repeatOn ? '开启' : '关闭'}</span></div>
          </div>
          ${showPresetForm ? `
            <div class="card card-body">
              <div class="row wrap" style="gap:10px;">
                <input type="text" class="input" id="set-preset-name" maxlength="24" placeholder="预设名称，如：周末摸鱼模式" style="width:240px;" />
                <input type="text" class="input flex-1" id="set-preset-tagline" maxlength="64" placeholder="一句话说明（选填）" />
                <button type="button" class="btn btn-ghost btn-sm" id="set-cancel-preset">取消</button>
                <button type="button" class="btn btn-primary btn-sm" id="set-save-preset">保存预设</button>
              </div>
            </div>
          ` : ''}
        </section>

        <section class="section">
          <div class="section-head">
            <div>
              <h2 class="section-title">场景预设</h2>
              <p class="section-desc">点击卡片把参数载入草稿预览，确认后保存；或直接一键应用。</p>
            </div>
          </div>
        <div class="preset-grid">
          ${presets.map((p) => {
            const isActive = activePresetId === p.id;
            const isSelected = selectedPresetId === p.id;
            const pEnv = p.env || {};
            const pToml = p.toml || {};
            const tags = [];
            if (pToml.require_mention) tags.push('严格仅 @');
            else if (pEnv.GUARD_AMBIENT_LISTEN === '0') tags.push('关闭潜水');
            else tags.push('定时潜水');
            if (pEnv.AMBIENT_MIN_GAP_SECS !== undefined && String(pEnv.AMBIENT_MIN_GAP_SECS).trim() !== '') {
              tags.push(`间隔 ${pEnv.AMBIENT_MIN_GAP_SECS}s`);
            }
            if (pEnv.GUARD_AMBIENT_DAILY_LIMIT !== undefined && String(pEnv.GUARD_AMBIENT_DAILY_LIMIT).trim() !== '') {
              tags.push(Number(pEnv.GUARD_AMBIENT_DAILY_LIMIT) > 0 ? `日上限 ${pEnv.GUARD_AMBIENT_DAILY_LIMIT}` : '日不限次');
            }
            if (pEnv.AGY_THOUGHT_LEVEL) tags.push(`思考 ${THOUGHT_LABELS[pEnv.AGY_THOUGHT_LEVEL] || pEnv.AGY_THOUGHT_LEVEL}`);
            if (pEnv.REPEAT_ENABLED !== undefined) tags.push(toBool(pEnv.REPEAT_ENABLED) ? '复读开' : '复读关');

            return `
              <div class="preset-card${isActive ? ' is-active' : ''}${isSelected ? ' is-selected' : ''}" data-preset-preview="${escapeHtml(p.id)}">
                <div class="row-between">
                  <div class="row-sm" style="min-width:0;">
                    <span class="font-semibold truncate" style="font-size:14.5px;">${escapeHtml(p.name)}</span>
                    ${isActive ? '<span class="badge badge-sm badge-success">生效中</span>' : p.badge ? `<span class="badge badge-sm">${escapeHtml(p.badge)}</span>` : ''}
                  </div>
                  ${!p.builtin ? `<button type="button" class="btn btn-ghost btn-icon btn-xs" data-preset-del="${escapeHtml(p.id)}" title="删除自定义预设">${createIcon('trash', 13)}</button>` : ''}
                </div>
                <div class="text-sm text-muted" style="min-height:40px;">${escapeHtml(p.tagline || '一键切换整组行为参数')}</div>
                <div class="text-xs text-secondary">${tags.map((t) => escapeHtml(t)).join(' · ')}</div>
                <div class="row-between" style="padding-top:12px;margin-top:4px;border-top:1px solid var(--border-subtle);">
                  <span class="text-xs ${isSelected ? 'text-accent' : 'text-muted'}">${isSelected ? '已载入草稿' : '点击预览'}</span>
                  <button type="button" class="btn btn-secondary btn-xs" data-preset-apply="${escapeHtml(p.id)}">应用</button>
                </div>
              </div>
            `;
          }).join('')}
        </div>
        </section>
      </div>
    `;
  }

  function renderRepeatTesterCard() {
    const repeatOk = Boolean(repeatResult && (repeatResult.qualifies || repeatResult.allowed || repeatResult.pass || repeatResult.eligible));
    const resHtml = repeatResult
      ? `
        <div class="alert-banner ${repeatOk ? 'alert-success' : 'alert-warning'} mt-8">
          <div class="row-sm">
            <span class="badge badge-sm ${repeatOk ? 'badge-success' : 'badge-amber'}">
              ${repeatOk ? '允许复读' : '拦截 / 跳过'}
            </span>
            <span class="text-sm">${escapeHtml(repeatResult.reason || repeatResult.message || '已完成规则判定')}</span>
          </div>
          ${repeatResult.key_desc || repeatResult.norm_key ? `<span class="mono text-xs text-muted">${escapeHtml(repeatResult.key_desc || repeatResult.norm_key)}</span>` : ''}
        </div>
      `
      : '';

    return `
      <section class="section">
        <div class="section-head">
          <div>
            <h2 class="section-title">复读规则测试</h2>
            <p class="section-desc">用已保存的 repeat_chain.py 规则，验证一条消息是否会被跟进复读。</p>
          </div>
        </div>
        <div class="card card-body">
          <div class="row">
            <input type="text" class="input flex-1" id="set-repeat-test-input" value="${escapeHtml(repeatInput)}" placeholder="输入一条群聊消息" />
            <button type="button" class="btn btn-primary" id="set-repeat-test-btn">测试</button>
          </div>
          <div class="filter-pills mt-8">
            ${REPEAT_QUICK_SAMPLES.map((s) => `<button type="button" class="pill-btn" data-repeat-sample="${escapeHtml(s)}">${escapeHtml(s)}</button>`).join('')}
          </div>
          ${resHtml}
          ${repeatHistory.length > 1 ? `
            <div class="table-wrap mt-12">
              <table class="data-table">
                <thead><tr><th>测试文本</th><th style="width:90px;">判定</th><th>原因</th></tr></thead>
                <tbody>
                  ${repeatHistory.slice(0, 6).map((h) => `
                    <tr>
                      <td class="mono text-xs">${escapeHtml(h.text)}</td>
                      <td><span class="badge badge-sm ${h.ok ? 'badge-success' : 'badge-amber'}">${h.ok ? '允许' : '拦截'}</span></td>
                      <td class="text-xs text-muted">${escapeHtml(h.reason)}</td>
                    </tr>
                  `).join('')}
                </tbody>
              </table>
            </div>
          ` : ''}
        </div>
      </section>
    `;
  }

  function renderPluginBadge(pluginId) {
    if (!pluginId) return '';
    const pf = cfgData?.plugin_flags?.[pluginId];
    if (!pf) return '';
    const on = Boolean(pf.enabled);
    const label = on ? `插件「${pf.name || pluginId}」已启用` : `插件「${pf.name || pluginId}」未启用`;
    return `<button type="button" class="link-btn text-xs" data-goto-plugin="${escapeHtml(pluginId)}" title="前往插件页开关此功能"><span class="status-dot ${on ? 'online' : 'warn'}" style="width:6px;height:6px;"></span>${escapeHtml(label)} ${createIcon('arrowRight', 12)}</button>`;
  }

  function renderFieldsCard(title, subtitle, fields, pluginId = '') {
    if (!fields.length) return '';
    return `
      <section class="section">
        <div class="section-head">
          <div>
            <h2 class="section-title">${escapeHtml(title)}</h2>
            ${subtitle ? `<p class="section-desc">${escapeHtml(subtitle)}</p>` : ''}
          </div>
          ${renderPluginBadge(pluginId)}
        </div>
        <div class="card setting-list">${fields.map(renderFieldRow).join('')}</div>
      </section>
    `;
  }

  function renderBody() {
    const body = container.querySelector('#set-body');
    if (!body || !wbData || !cfgData) return;

    const q = searchQuery.trim().toLowerCase();
    if (q) {
      const matched = allFields.filter((f) => {
        const hay = `${f.label || ''} ${f.key || ''} ${f.desc || ''}`.toLowerCase();
        return hay.includes(q);
      });
      body.innerHTML = matched.length
        ? renderFieldsCard(`「${searchQuery.trim()}」的搜索结果`, `在 bot.env 与 config.toml 的全部参数中找到 ${matched.length} 项`, matched)
        : `<div class="card"><div class="empty-state"><div class="empty-state-icon">${createIcon('search', 20)}</div><div class="empty-state-title">没有找到「${escapeHtml(searchQuery.trim())}」</div><div class="text-sm">换个关键词试试，支持中文名称和参数键名。</div></div></div>`;
      bindBodyEvents();
      return;
    }

    const pickByKeys = (keys) => {
      const list = [];
      for (const k of keys) {
        const f = allFields.find((x) => x.key === k);
        if (f) list.push(f);
      }
      return list;
    };
    const remainingForTab = (tabId, usedFields) => {
      const used = new Set(usedFields.map((f) => `${f.source}:${f.key}`));
      return allFields.filter((f) => f.tab === tabId && !used.has(`${f.source}:${f.key}`));
    };

    let html = '';
    if (activeTab === 'presets') {
      html = renderPresetsTab();
    } else if (activeTab === 'listening') {
      const coreListening = pickByKeys([
        'require_mention',
        'GUARD_AMBIENT_LISTEN',
        'AMBIENT_MIN_GAP_SECS',
        'AMBIENT_LOOKUP_ENABLED',
        'AMBIENT_LOOKUP_MAX_PER_HOUR',
        'ACTIVE_CONV_WINDOW_SECS',
        'ACTIVE_CONV_MIN_GAP_SECS',
        'GUARD_AMBIENT_DAILY_LIMIT',
        'GUARD_SOFT_CALL_WAKEUP',
        'LOW_SIGNAL_FILLER',
      ]);
      const batchReplyFields = pickByKeys([
        'BATCH_MERGE_ENABLED',
        'BATCH_MAX_ITEMS',
        'BATCH_GATHER_MS',
        'REPLY_MULTI_BUBBLE',
        'REPLY_MAX_BUBBLES',
        'REPLY_SINGLE_MAX_BUBBLES',
        'REPLY_BUBBLE_GAP_MS',
      ]);
      const pokeFields = pickByKeys(['GUARD_POKE_LISTEN', 'GUARD_POKE_COOLDOWN_SECS']);
      const joinFields = pickByKeys(['GUARD_JOIN_LISTEN', 'GUARD_JOIN_BATCH_SECS', 'GUARD_JOIN_COOLDOWN_SECS']);
      const extraListening = remainingForTab('listening', [...coreListening, ...batchReplyFields, ...pokeFields, ...joinFields]);
      html = `
        <div class="stack-lg">
          ${renderPacingSummary()}
          <div class="alert-banner">
            <div class="text-sm text-secondary">需要让不同 QQ 群使用不同的潜水开关、唤醒方式或发言节奏？</div>
            <button type="button" class="btn btn-secondary btn-sm" id="set-goto-group-listening">按群独立管理权限与冒泡 →</button>
          </div>
          ${renderFieldsCard('核心监听、定时潜水与续聊', '控制未点名消息的定时打包间隔、续聊窗口、每日不 @ 总上限与噪点过滤（全部即时热生效）', [...coreListening, ...extraListening], 'ambient_listen')}
          ${renderFieldsCard('跨人排队合并与多气泡分段回复', '多人同时 @ 排队时自动合并批次，并按人拆分为多个气泡依次回复', batchReplyFields)}
          ${renderFieldsCard('戳一戳感知与唤醒', '控制群聊或私聊中有人戳机器人时是否唤醒回应，以及防连戳冷却时间', pokeFields, 'poke_wakeup')}
          ${renderFieldsCard('新人进群感知与欢迎', '控制群里有新成员进群时是否通知机器人并主动欢迎，以及批量合并与冷却时间', joinFields, 'group_join_welcome')}
        </div>
      `;
    } else if (activeTab === 'media') {
      const mediaReadFields = pickByKeys([
        'VISION_QUOTED_IMAGES',
        'CONTEXT_MEDIA_V2',
        'UNSEEN_IMAGE_MAX',
        'CONTEXT_IMAGE_MAX_AGE_SECS',
        'FORWARD_MSG_READ_ENABLED',
        'FORWARD_MSG_READ_IMAGES',
        'MAX_RAW_IMAGE_BYTES',
      ]);
      const stickerLimitFields = pickByKeys([
        'STICKER_MAX_TOTAL_BYTES',
        'STICKER_COLLECT_PER_CHAT_DAILY_LIMIT',
        'STICKER_COLLECT_PER_USER_DAILY_LIMIT',
        'STICKER_AUTO_APPROVE_NON_ADMIN',
      ]);
      const repeatFields = pickByKeys([
        'REPEAT_ENABLED',
        'REPEAT_MIN_COUNT',
        'REPEAT_WINDOW_SECS',
        'REPEAT_COOLDOWN_SECS',
        'REPEAT_MAX_CHARS',
        'REPEAT_PHOTOS',
        'REPEAT_BLOCK_WORDS',
      ]);
      const fwdFields = pickByKeys([
        'FORWARD_LONG_MSG_GROUP',
        'FORWARD_LONG_MSG_DM',
        'FORWARD_LONG_MSG_CHARS',
        'FORWARD_MIN_CHARS',
        'FORWARD_MIN_LINES',
        'FORWARD_NODE_MAX_CHARS',
        'FORWARD_NICKNAME',
      ]);
      const extraMedia = remainingForTab('media', [...mediaReadFields, ...stickerLimitFields, ...repeatFields, ...fwdFields]);
      html = `
        <div class="stack-lg">
          ${renderFieldsCard('看图、上下文选图与转发记录读取', '控制引用图片、未读上下文自动补图与合并转发展开规则（全部即时热生效）', [...mediaReadFields, ...extraMedia], 'forward_msg_read')}
          ${renderFieldsCard('表情包库容量与收藏限额', '控制本地表情包库磁盘上限、群/人每日收藏额度与免审策略', stickerLimitFields, 'sticker_library')}
          ${renderFieldsCard('群聊复读机制', '控制复读阈值、窗口、冷却与屏蔽词', repeatFields, 'repeat_chain')}
          ${renderRepeatTesterCard()}
          ${renderFieldsCard('长消息合并转发', '长回复自动转为 QQ 合并转发卡片，避免刷屏', fwdFields, 'long_msg_forward')}
        </div>
      `;
    } else if (activeTab === 'style') {
      const cueFields = allFields.filter((f) => f.tab === 'style' && f.key.startsWith('BOT_'));
      const dispFields = allFields.filter((f) => f.tab === 'style' && !f.key.startsWith('BOT_'));
      html = `
        <div class="stack-lg">
          ${renderFieldsCard('点名唤起线索', '配置直接点名昵称与模糊软点名提示词', cueFields)}
          ${renderFieldsCard('窗口显示与权限行为', '控制思考/工具提示显示与管理员私聊 Turbo', dispFields)}
        </div>
      `;
    } else if (activeTab === 'reasoning') {
      const chatModelFields = pickByKeys(['AGY_CHAT_MODEL']);
      const thoughtFields = pickByKeys([
        'AGY_THOUGHT_LEVEL',
        'AGY_TASK_THOUGHT_LEVEL',
      ]);
      const promptFields = pickByKeys([
        'BOT_PROMPT_MODE',
        'UNSEEN_WINDOW_ENABLED',
        'GROUP_UNSEEN_MAX',
        'GROUP_UNSEEN_MAX_CHARS',
        'GROUP_HISTORY_COUNT',
        'PROMPT_V4_MAX_CHARS',
      ]);
      const rolloverFields = pickByKeys([
        'ROLLOVER_TURNS',
        'ROLLOVER_CTX',
        'ROLLOVER_FORCE_TURNS',
        'ROLLOVER_FORCE_CTX',
        'ROLLOVER_IDLE_SECS',
        'ROLLOVER_SUMMARY_MAX_CHARS',
        'ROLLOVER_HANDOFF_RAW_LINES',
      ]);
      const routerFields = pickByKeys([
        'BOT_ROUTER_URL',
        'BOT_ROUTER_MODEL',
        'BOT_ROUTER_API_KEY',
      ]);
      const memModelFields = pickByKeys([
        'MEMORY_MODEL',
        'MEMORY_EFFORT',
        'MEMORY_AGY_TRANSPORT',
      ]);
      const extraReasoning = remainingForTab('reasoning', [...chatModelFields, ...thoughtFields, ...promptFields, ...rolloverFields, ...routerFields, ...memModelFields]);
      html = `
        <div class="stack-lg">
          ${renderFieldsCard('聊天模型与思考强度', '选择对话模型系列并调节群聊常规对话与管理员复杂任务的思考深度（即时热生效）', [...chatModelFields, ...thoughtFields, ...extraReasoning])}
          ${renderFieldsCard('提示词模式与未读窗口历史', '控制 V4 提示词模式与每轮注入的未读群聊窗口条数、字数上限', promptFields)}
          <div class="alert-banner">
            <div class="row-sm text-sm text-secondary">
              <span class="text-accent">${createIcon('cpu', 15)}</span>
              <span>查看各活跃会话当前轮数、上下文占比与换会话交接摘要实时状态？</span>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" data-goto-runtime="sessions_runtime">查看会话与换会话状态 →</button>
          </div>
          ${renderFieldsCard('换会话与交接摘要阈值', '决定何时在后台生成交接摘要并在下一轮切换至干净新会话（全部即时热生效）', rolloverFields)}
          ${routerFields.length ? renderFieldsCard('V4 前置并发路由小模型（可选）', '留空默认纯本地规则 <5ms 零费用；配置后在 V4 模式下并发调用轻量 OpenAI 兼容端点路由技能卡', routerFields) : ''}
          ${renderFieldsCard('后台记忆模型与调用通道', '控制后台记忆提炼与夜间 Sleep 使用的模型、思考深度与调用通道（acp 省流约 13.5K tok/次）', memModelFields)}
        </div>
      `;
    } else if (activeTab === 'memory_cfg') {
      const gsFields = pickByKeys(GROUP_STATE_KEYS);
      const gsKeys = new Set(GROUP_STATE_KEYS);
      const commonFields = allFields.filter((f) => f.tab === 'memory_cfg' && !f.advanced && !gsKeys.has(f.key));
      const advFields = allFields.filter((f) => f.tab === 'memory_cfg' && f.advanced && !gsKeys.has(f.key));
      html = `
        <div class="stack-lg">
          ${renderFieldsCard('常用记忆与会话生命周期', '开关长期记忆、群共享记忆、Sleep 整理，以及上下文自动压缩软/硬上限与进程回收', commonFields, 'memory_recall')}
          <div class="alert-banner">
            <div class="row-sm text-sm text-secondary">
              <span class="text-accent">${createIcon('users', 15)}</span>
              <span>想看旁观者记下了什么、被闸门拦下了什么，或者回滚某一批？</span>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" id="set-goto-gstate">查看群状态 →</button>
          </div>
          ${renderFieldsCard('群状态与自我记忆', '每轮按在场的人拼入成员卡、群梗、未完的事和别人对哈基米的说法；后台旁观者负责写入，自我记忆每周修剪（全部即时热生效）', gsFields)}
          <details class="card accordion-card">
            <summary>
              <div>
                <div class="font-semibold">记忆与历史高级参数 <span class="text-muted" style="font-weight:500;">${advFields.length}</span></div>
                <div class="text-xs text-muted">窗口提炼、混合召回预算、事件半衰期、Sleep 时段、外接 Embedding、历史翻查与只读路径</div>
              </div>
              <span class="accordion-chevron">${createIcon('chevronDown', 15)}</span>
            </summary>
            <div class="setting-list">${advFields.map(renderFieldRow).join('')}</div>
          </details>
        </div>
      `;
    } else if (activeTab === 'architecture') {
      const homeFields = pickByKeys(['BOT_AGY_HOME', 'BOT_MCP_PULL_ENABLED', 'SANDBOX_ISOLATE_HOME']);
      const poolFields = pickByKeys(['ACP_SESSIONS_PER_PROC', 'WORKER_ACP_POOL_SIZE']);
      const extraArch = remainingForTab('architecture', [...homeFields, ...poolFields]);
      html = `
        <div class="stack-lg">
          <div class="alert-banner">
            <div class="row-sm text-sm text-secondary">
              <span class="text-accent">${createIcon('cpu', 15)}</span>
              <span>需要初始化独立目录、执行 <code class="mono">pin-agy</code> 锁版、或查看会话换代与回迁预览？</span>
            </div>
            <button type="button" class="btn btn-primary btn-sm" data-goto-runtime="agy_home">前往引擎与诊断 →</button>
          </div>
          ${renderFieldsCard('独立目录、MCP 工具与沙箱隔离', '修改这些启动期隔离选项后需重启机器人才能生效', homeFields)}
          ${renderFieldsCard('ACP 常驻进程池规模', '控制 hakimi-core 聊天进程复用度与 hakimi-worker 后台进程数（修改后需重启）', [...poolFields, ...extraArch])}
        </div>
      `;
    } else if (activeTab === 'system') {
      const consistency = cfgData.consistency || {};
      const problems = Array.isArray(consistency.problems) ? consistency.problems : [];
      const idFields = pickByKeys([
        'BOT_QQ_ID',
        'BOT_NAME',
        'ADMIN_QQ_IDS',
        'BOT_OWNER_QQ',
        'BOT_OWNER_NAME',
        'BOT_SELF_CORE',
        'GROUP_WHITELIST_ENABLED',
        'GROUP_WHITELIST_IDS',
        'IGNORED_BOT_QQ_IDS',
        'PEER_BOT_QQ_IDS',
        'PEER_BOT_NAMES',
        'PEER_BOT_WAKE_PER_HOUR',
        'PEER_BOT_WAKE_COOLDOWN_SECS',
        'UPSTREAM_ERROR_REPLY',
      ]);
      const connFields = pickByKeys([
        'NAPCAT_HTTP_URL',
        'NAPCAT_WS_URL',
        'NAPCAT_TOKEN',
        'GROUP_TURN_TIMEOUT_SECS',
        'ADMIN_DM_TIMEOUT_SECS',
        'TOKEN_USAGE_RETENTION_DAYS',
      ]);
      const pathFields = pickByKeys(['AGY_BIN', 'AGY_WORK_DIR']);
      const extraSys = remainingForTab('system', [...idFields, ...connFields, ...pathFields]);

      const consistencyHtml = consistency.valid === false || problems.length > 0
        ? `
          <div class="alert-banner alert-danger">
            <div class="row-sm">
              <span class="text-danger">${createIcon('alert', 16)}</span>
              <span>配置不一致：${escapeHtml(problems.join('；') || 'bot.env 与 config.toml 存在差异')}</span>
            </div>
            <button type="button" class="btn btn-primary btn-sm" id="set-sync-toml-btn">同步到 config.toml</button>
          </div>
        `
        : `
          <div class="alert-banner">
            <div class="row-sm text-secondary">
              <span class="text-success">${createIcon('checkCircle', 16)}</span>
              <span>bot.env 与 config.toml 的关键字段一致（管理员 QQ、NapCat Token）</span>
            </div>
            <button type="button" class="btn btn-ghost btn-sm" id="set-sync-toml-btn">手动同步</button>
          </div>
        `;

      html = `
        <div class="stack-lg">
          ${consistencyHtml}
          ${renderFieldsCard('身份、主人与群白名单', '配置机器人 QQ、管理员与主人、只读自我设定、群聊白名单，以及要忽略或要认出来的其他机器人', idFields)}
          ${renderFieldsCard('NapCat 连接、端口与保护超时', '修改端口或连接地址后需重启对应服务生效', [...connFields, ...extraSys])}
          ${renderFieldsCard('本地运行路径（只读）', '出于安全限制，可执行文件与工作目录路径仅支持在本地 bot.env 中手动修改', pathFields)}
          <details class="card accordion-card">
            <summary>
              <div>
                <div class="font-semibold">原始配置文件</div>
                <div class="text-xs text-muted">bot.env 与 config.toml 只读预览，敏感值已脱敏</div>
              </div>
              <span class="accordion-chevron">${createIcon('chevronDown', 15)}</span>
            </summary>
            <div class="card-body">
              <div class="grid-2">
                <div class="stack-sm">
                  <div class="row-between">
                    <span class="font-semibold mono text-xs">bot.env</span>
                    <button type="button" class="btn btn-ghost btn-xs" id="set-copy-env">${createIcon('copy', 12)} 复制</button>
                  </div>
                  <pre class="code-block" style="max-height:320px;">${escapeHtml(cfgData.env_raw || '')}</pre>
                </div>
                <div class="stack-sm">
                  <div class="row-between">
                    <span class="font-semibold mono text-xs">config.toml</span>
                    <button type="button" class="btn btn-ghost btn-xs" id="set-copy-toml">${createIcon('copy', 12)} 复制</button>
                  </div>
                  <pre class="code-block" style="max-height:320px;">${escapeHtml(cfgData.toml_raw || '')}</pre>
                </div>
              </div>
            </div>
          </details>
        </div>
      `;
    }

    body.innerHTML = html;
    bindBodyEvents();
  }

  function bindBodyEvents() {
    const body = container.querySelector('#set-body');
    if (!body) return;

    // Presets interactions
    body.querySelector('#set-toggle-preset-form')?.addEventListener('click', () => {
      showPresetForm = !showPresetForm;
      renderBody();
    });
    body.querySelector('#set-cancel-preset')?.addEventListener('click', () => {
      showPresetForm = false;
      renderBody();
    });
    body.querySelector('#set-save-preset')?.addEventListener('click', async () => {
      const name = (body.querySelector('#set-preset-name')?.value || '').trim();
      const tagline = (body.querySelector('#set-preset-tagline')?.value || '').trim();
      if (!name) {
        showToast('请填写预设名称', 'warning');
        return;
      }
      try {
        const res = await apiPost('/api/workbench/presets', { name, tagline, env: draftEnv, toml: draftToml });
        if (destroyed) return;
        showToast(`自定义预设「${name}」已保存`, 'success');
        showPresetForm = false;
        if (res?.state) {
          wbData = res.state;
          renderBody();
          updateTabDirtyDots();
        } else {
          await loadAll({ keepTab: true });
        }
      } catch (err) {
        showToast(`保存预设失败: ${err.message}`, 'error');
      }
    });

    body.querySelectorAll('[data-preset-preview]').forEach((card) => {
      card.addEventListener('click', (e) => {
        if (e.target.closest('button')) return;
        const pid = card.dataset.presetPreview;
        const p = (wbData?.presets || []).find((x) => x.id === pid);
        if (!p) return;
        draftEnv = { ...baseEnv, ...filterWritableEnv(p.env || {}) };
        draftToml = { ...baseToml, ...(p.toml || {}) };
        selectedPresetId = pid;
        renderBody();
        updateTabDirtyDots();
        showToast(`已将「${p.name}」载入草稿预览，可点击底部保存条应用`, 'info');
      });
    });

    body.querySelectorAll('[data-preset-apply]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const pid = btn.dataset.presetApply;
        const p = (wbData?.presets || []).find((x) => x.id === pid);
        if (!p) return;
        const pEnv = filterWritableEnv(p.env || {});
        const pToml = p.toml || {};
        const needsFull = Object.keys(pToml).length > 0
          || Object.keys(pEnv).some((k) => fieldNeedsRestart(fieldMap.get(`env:${k}`)));
        await saveChanges(needsFull ? 'restart-bot' : 'none', { env: pEnv, toml: pToml });
      });
    });

    body.querySelectorAll('[data-preset-del]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const pid = btn.dataset.presetDel;
        const p = (wbData?.presets || []).find((x) => x.id === pid);
        const ok = await confirmModal({
          title: `删除自定义预设「${p?.name || pid}」？`,
          message: '删除后不可恢复，但不影响当前运行配置。',
          confirmText: '确认删除',
          danger: true,
        });
        if (!ok || destroyed) return;
        try {
          const res = await apiDelete(`/api/workbench/presets/${encodeURIComponent(pid)}`);
          if (destroyed) return;
          showToast('预设已删除', 'success');
          if (selectedPresetId === pid) selectedPresetId = '';
          if (res?.state) {
            wbData = res.state;
            renderBody();
            updateTabDirtyDots();
          } else {
            await loadAll({ keepTab: true });
          }
        } catch (err) {
          showToast(`删除失败: ${err.message}`, 'error');
        }
      });
    });

    body.querySelector('#set-goto-group-listening')?.addEventListener('click', () => {
      ctx.navigate('permissions', { tab: 'groups', sub: 'listening' });
    });
    body.querySelector('#set-goto-gstate')?.addEventListener('click', () => {
      ctx.navigate('memory', { tab: 'gstate' });
    });

    // Standard inputs & switches
    body.querySelectorAll('[data-fid]').forEach((el) => {
      const fid = el.dataset.fid;
      const field = fieldMap.get(fid);
      if (!field || isFieldReadonly(field)) return;

      const onChange = () => {
        if (field.type === 'boolean') {
          const checked = el.checked;
          setVal(field, field.source === 'toml' ? checked : (checked ? '1' : '0'));
        } else if (field.type === 'number') {
          const v = el.value;
          setVal(field, field.source === 'toml' ? (v === '' ? '' : Number(v)) : v);
          const rangeEl = body.querySelector(`[data-range-fid="${CSS.escape(fid)}"]`);
          if (rangeEl && v !== '') {
            const clamped = Math.min(field.max, Math.max(field.min, Number(v)));
            if (Number.isFinite(clamped)) rangeEl.value = String(clamped);
          }
          syncZeroControlUi(body, fid, field, v);
        } else {
          setVal(field, el.value);
          if (MODEL_PICKER_KEYS.has(field.key)) {
            body.querySelectorAll(`[data-model-fid="${CSS.escape(fid)}"]`).forEach((b) => {
              b.classList.toggle('active', b.dataset.modelPick === el.value);
            });
          }
        }
        const row = body.querySelector(`[data-row-fid="${CSS.escape(fid)}"]`);
        if (row) {
          row.classList.toggle('is-dirty', !valuesEqual(getVal(field, true), getVal(field, false), field.type));
        }
        updateTabDirtyDots();
      };

      el.addEventListener(el.type === 'checkbox' || el.tagName === 'SELECT' ? 'change' : 'input', onChange);
    });

    // Range sliders synced with number inputs
    body.querySelectorAll('[data-range-fid]').forEach((rangeEl) => {
      const fid = rangeEl.dataset.rangeFid;
      const field = fieldMap.get(fid);
      if (!field) return;
      rangeEl.addEventListener('input', () => {
        const numInput = body.querySelector(`input[type="number"][data-fid="${CSS.escape(fid)}"]`);
        if (numInput) numInput.value = rangeEl.value;
        setVal(field, field.source === 'toml' ? Number(rangeEl.value) : rangeEl.value);
        syncZeroControlUi(body, fid, field, rangeEl.value);
        const row = body.querySelector(`[data-row-fid="${CSS.escape(fid)}"]`);
        if (row) row.classList.toggle('is-dirty', !valuesEqual(getVal(field, true), getVal(field, false), field.type));
        updateTabDirtyDots();
      });
    });

    // Unlimited (0) toggle pills for number fields with zero_label
    body.querySelectorAll('[data-zero-toggle]').forEach((btn) => {
      const fid = btn.dataset.zeroToggle;
      const field = fieldMap.get(fid);
      if (!field) return;
      btn.addEventListener('click', () => {
        const curVal = getVal(field, false);
        const currentlyZero = isZeroUnlimited(field, curVal);
        let nextNum;
        if (currentlyZero) {
          const remembered = lastPositiveVals.get(fid);
          const fallback = field.restore_default ?? Math.min(field.max ?? 4, Math.max((field.min ?? 0) + 1, 4));
          nextNum = Number.isFinite(Number(remembered)) && Number(remembered) > 0
            ? Number(remembered)
            : fallback;
        } else {
          const curNum = Number(curVal);
          if (Number.isFinite(curNum) && curNum > 0) lastPositiveVals.set(fid, curNum);
          nextNum = 0;
        }
        const nextVal = field.source === 'toml' ? nextNum : String(nextNum);
        setVal(field, nextVal);
        const numInput = body.querySelector(`input[type="number"][data-fid="${CSS.escape(fid)}"]`);
        if (numInput) numInput.value = String(nextNum);
        const rangeEl = body.querySelector(`[data-range-fid="${CSS.escape(fid)}"]`);
        if (rangeEl) {
          const clamped = Math.min(field.max, Math.max(field.min, nextNum));
          if (Number.isFinite(clamped)) rangeEl.value = String(clamped);
        }
        syncZeroControlUi(body, fid, field, nextVal);
        const row = body.querySelector(`[data-row-fid="${CSS.escape(fid)}"]`);
        if (row) row.classList.toggle('is-dirty', !valuesEqual(getVal(field, true), getVal(field, false), field.type));
        updateTabDirtyDots();
      });
    });

    // Segmented thought-level buttons
    body.querySelectorAll('[data-seg-fid]').forEach((grp) => {
      const fid = grp.dataset.segFid;
      const field = fieldMap.get(fid);
      if (!field) return;
      grp.querySelectorAll('[data-seg-val]').forEach((btn) => {
        btn.addEventListener('click', () => {
          setVal(field, btn.dataset.segVal);
          grp.querySelectorAll('[data-seg-val]').forEach((b) => b.classList.toggle('active', b === btn));
          const row = body.querySelector(`[data-row-fid="${CSS.escape(fid)}"]`);
          if (row) row.classList.toggle('is-dirty', !valuesEqual(getVal(field, true), getVal(field, false), field.type));
          updateTabDirtyDots();
        });
      });
    });

    // Model quick pick chips (AGY_CHAT_MODEL & MEMORY_MODEL)
    body.querySelectorAll('[data-model-pick]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const fid = btn.dataset.modelFid || 'env:MEMORY_MODEL';
        const field = fieldMap.get(fid);
        if (!field) return;
        const val = btn.dataset.modelPick ?? '';
        setVal(field, val);
        const inp = body.querySelector(`[data-fid="${CSS.escape(fid)}"]`);
        if (inp) inp.value = val;
        body.querySelectorAll(`[data-model-fid="${CSS.escape(fid)}"]`).forEach((b) => b.classList.toggle('active', b === btn));
        const row = body.querySelector(`[data-row-fid="${CSS.escape(fid)}"]`);
        if (row) {
          row.classList.toggle('is-dirty', !valuesEqual(getVal(field, true), getVal(field, false), field.type));
        }
        updateTabDirtyDots();
      });
    });

    body.querySelectorAll('[data-goto-runtime]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const sub = btn.dataset.gotoRuntime || 'doctor';
        ctx.navigate?.('runtime', { tab: sub });
      });
    });

    // Secret reveal & copy
    body.querySelectorAll('[data-toggle-secret]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const fid = btn.dataset.toggleSecret;
        if (revealedSecrets.has(fid)) revealedSecrets.delete(fid);
        else revealedSecrets.add(fid);
        renderBody();
      });
    });
    body.querySelectorAll('[data-copy-secret]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const field = fieldMap.get(btn.dataset.copySecret);
        if (!field) return;
        const val = String(getVal(field, false) || '');
        if (val.includes('•')) {
          showToast('密钥已脱敏显示，如需完整密钥请直接查看本地 bot.env', 'info');
          return;
        }
        copyText(val, '已复制密钥');
      });
    });

    // Chip tag editors
    body.querySelectorAll('[data-chip-fid]').forEach((editor) => {
      const fid = editor.dataset.chipFid;
      const field = fieldMap.get(fid);
      if (!field || isFieldReadonly(field)) return;
      const inp = editor.querySelector('input');

      const commitTokens = (raw) => {
        const existing = splitTags(getVal(field, false));
        const incoming = splitTags(raw);
        let changed = false;
        for (const t of incoming) {
          if (!existing.includes(t)) {
            existing.push(t);
            changed = true;
          }
        }
        if (changed) {
          setVal(field, existing.join(','));
          renderBody();
          updateTabDirtyDots();
        }
      };

      editor.addEventListener('click', () => inp?.focus());
      editor.querySelectorAll('[data-chip-del]').forEach((delBtn) => {
        delBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          const idx = Number(delBtn.dataset.chipDel);
          const existing = splitTags(getVal(field, false));
          existing.splice(idx, 1);
          setVal(field, existing.join(','));
          renderBody();
          updateTabDirtyDots();
        });
      });

      inp?.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
          e.preventDefault();
          const v = inp.value.trim();
          if (v) {
            inp.value = '';
            commitTokens(v);
          }
        } else if (e.key === 'Backspace' && !inp.value) {
          const existing = splitTags(getVal(field, false));
          if (existing.length) {
            existing.pop();
            setVal(field, existing.join(','));
            renderBody();
            updateTabDirtyDots();
          }
        }
      });
      inp?.addEventListener('blur', () => {
        const v = inp.value.trim();
        if (v) {
          inp.value = '';
          commitTokens(v);
        }
      });
    });

    // Jump to NapCat whitelist
    body.querySelector('[data-goto-napcat-wl]')?.addEventListener('click', () => {
      ctx.navigate('napcat', { tab: 'contacts' });
    });

    // Repeat tester
    const runRepeatTest = async (txt) => {
      const val = String(txt ?? repeatInput).trim();
      if (!val) return;
      repeatInput = val;
      try {
        const res = await apiPost('/api/tools/test-repeat', { text: val });
        if (destroyed) return;
        repeatResult = res;
        const ok = Boolean(res?.qualifies || res?.allowed || res?.pass || res?.eligible);
        repeatHistory.unshift({ text: val, ok, reason: res?.reason || res?.message || '' });
        if (repeatHistory.length > 8) repeatHistory.pop();
        renderBody();
      } catch (err) {
        if (!destroyed) showToast(`测试失败: ${err.message}`, 'error');
      }
    };
    const rInput = body.querySelector('#set-repeat-test-input');
    rInput?.addEventListener('input', () => { repeatInput = rInput.value; });
    rInput?.addEventListener('keydown', (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Enter') { e.preventDefault(); runRepeatTest(rInput.value); }
    });
    body.querySelector('#set-repeat-test-btn')?.addEventListener('click', () => runRepeatTest(rInput?.value));
    body.querySelectorAll('[data-repeat-sample]').forEach((btn) => {
      btn.addEventListener('click', () => runRepeatTest(btn.dataset.repeatSample));
    });

    // Sync config.toml & Copy raw previews
    body.querySelector('#set-sync-toml-btn')?.addEventListener('click', async () => {
      try {
        await apiPost('/api/config/sync-toml', {});
        showToast('已同步 ADMIN_QQ_IDS 与 NAPCAT_TOKEN 到 config.toml', 'success');
        await loadAll({ keepTab: true });
        ctx.refreshGlobalStatus?.({ silent: true });
      } catch (err) {
        showToast(`同步失败: ${err.message}`, 'error');
      }
    });
    body.querySelector('#set-copy-env')?.addEventListener('click', () => copyText(cfgData?.env_raw || '', '已复制 bot.env 预览'));
    body.querySelector('#set-copy-toml')?.addEventListener('click', () => copyText(cfgData?.toml_raw || '', '已复制 config.toml 预览'));
    body.querySelectorAll('[data-goto-plugin]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const pid = btn.dataset.gotoPlugin;
        if (pid) ctx.navigate?.('plugins', { plugin: pid });
      });
    });
  }

  async function loadAll({ keepTab = true, wbOverride = null } = {}) {
    const seq = ++loadSeq;
    try {
      const [wb, cfg] = wbOverride
        ? [wbOverride, await apiGet('/api/config')]
        : await Promise.all([apiGet('/api/workbench'), apiGet('/api/config')]);
      if (destroyed || seq !== loadSeq) return;
      wbData = wb;
      cfgData = cfg;
      buildFieldCatalog();
      baseEnv = { ...(cfg.env || {}), ...(wb.env || {}) };
      baseToml = { ...(wb.toml || {}) };
      draftEnv = { ...baseEnv };
      draftToml = { ...baseToml };
      selectedPresetId = '';
      if (!keepTab) activeTab = 'presets';
      renderBody();
      updateTabDirtyDots();
    } catch (err) {
      if (destroyed || seq !== loadSeq) return;
      const body = container.querySelector('#set-body');
      if (body) {
        body.innerHTML = `
          <div class="card"><div class="empty-state">
            <div class="empty-state-icon">${createIcon('alert', 20)}</div>
            <div class="empty-state-title">加载配置失败</div>
            <div class="text-sm text-muted">${escapeHtml(err.message)}</div>
            <button type="button" class="btn btn-primary btn-sm mt-8" id="set-retry-btn">重试</button>
          </div></div>
        `;
        body.querySelector('#set-retry-btn')?.addEventListener('click', () => loadAll());
      }
    }
  }

  // Top tabs & IME-safe search
  container.querySelectorAll('#set-tabs [data-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.tab;
      if (next === activeTab && !searchQuery) return;
      activeTab = next;
      if (searchQuery) {
        searchQuery = '';
        const inp = container.querySelector('#set-search-input');
        if (inp) inp.value = '';
        const clr = container.querySelector('#set-search-clear');
        if (clr) clr.style.display = 'none';
      }
      container.querySelectorAll('#set-tabs [data-tab]').forEach((b) => b.classList.toggle('active', b.dataset.tab === activeTab));
      renderBody();
    });
  });

  const searchInput = container.querySelector('#set-search-input');
  const searchClear = container.querySelector('#set-search-clear');
  searchInput?.addEventListener('input', () => {
    searchQuery = searchInput.value;
    if (searchClear) searchClear.style.display = searchQuery ? 'inline-flex' : 'none';
    renderBody();
  });
  searchClear?.addEventListener('click', () => {
    searchQuery = '';
    if (searchInput) { searchInput.value = ''; searchInput.focus(); }
    searchClear.style.display = 'none';
    renderBody();
  });

  const onKeyDown = (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      const diff = computeDiff();
      if (diff.total > 0) {
        e.preventDefault();
        saveChanges('none');
      }
    }
  };
  document.addEventListener('keydown', onKeyDown);

  await loadAll();

  return {
    cleanup() {
      destroyed = true;
      document.removeEventListener('keydown', onKeyDown);
    },
    async refresh() {
      await loadAll({ keepTab: true });
    },
  };
}
