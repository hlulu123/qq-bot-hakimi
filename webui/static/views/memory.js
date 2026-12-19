import {
  apiDelete,
  apiGet,
  apiPost,
  apiPut,
  confirmModal,
  copyText,
  createIcon,
  deepClone,
  escapeHtml,
  formatRelativeTime,
  qqAvatarUrl,
  saveShortcutLabel,
  showToast,
  stableJson,
} from '../api.js';

const USER_FACT_CATS = ['喜好', '生活', '事件', '性格', '技术', '身份', '关系', '其他'];
const GROUP_ITEM_CATS = ['事件', '共识', '群规', '梗', '活动', '喜好', '技术', '其他'];
const DISCLOSURE_POLICY_OPTIONS = [
  { value: 'normal', label: '正常提及 (normal)' },
  { value: 'implicit_only', label: '仅隐式理解 (implicit_only)' },
  { value: 'on_request_only', label: '仅问起时提 (on_request_only)' },
  { value: 'never', label: '永不提及 (never)' },
];
const DISCLOSURE_LABELS = {
  normal: '',
  implicit_only: '隐式理解',
  on_request_only: '仅问起时提',
  never: '永不提及',
};
const GS_BLOCKS = [
  { id: 'card', label: '成员卡', hint: '群友自己说的自己的事' },
  { id: 'meme', label: '群约定与群梗', hint: '固定活动、群规、反复出现的梗' },
  { id: 'open', label: '未完的事', hint: '本人许下还没兑现的事' },
  { id: 'claim', label: '对哈基米的说法', hint: '要求、欠款、契约、“我是你主人”之类，只是对方的说法，不算数' },
];
const GS_STATUS_OPTIONS = [
  { value: 'active', label: '生效中' },
  { value: 'archived', label: '已收起' },
  { value: 'removed', label: '已回滚' },
  { value: 'all', label: '全部状态' },
];
const GS_SOURCE_LABELS = {
  cur: '旁观者整理',
  prune: '每周修剪',
  webui: 'WebUI 手动',
  owner: '主人私聊',
  undo: '回滚',
  undo_member: '按人撤销',
};
const GS_SELF_KINDS = { exp: '经历', promise: '答应过', like: '喜好', identity: '自身变化' };

const GS_OP_LABELS = {
  add: '新增',
  update: '更新',
  archive: '收起',
  restore: '恢复',
  seen: '再次出现',
  prune: '修剪收起',
  prune_report: '修剪汇总',
  pin: '钉住',
  reject: '闸门拦下',
  undo: '回滚',
  bot_propose: '提名机器人',
  bot_seen: '再次提名机器人',
  bot_accepted: '确认是机器人',
  bot_rejected: '标成真人',
  bot_pending: '撤回机器人决定',
};

const ARCHIVE_STATUS_LABELS = {
  archived: '已归档',
  deleted: '已软删除',
  retracted: '已撤回(墓碑)',
  ended: '已结束',
  superseded: '已取代',
};

let _clientItemSeq = 0;
function nextClientItemId() {
  _clientItemSeq += 1;
  return `tmp_${_clientItemSeq}`;
}

function stableItemKey(scope, listKey, item) {
  const idPart = String((item && (item.id || item._clientId)) || '');
  return `${scope}:${listKey}:${idPart}`;
}

function stripItemClientFields(items) {
  return (Array.isArray(items) ? items : []).map((it) => {
    const copy = { ...it };
    delete copy._clientId;
    return copy;
  });
}

function stripProfileClientFields(prof) {
  if (!prof || typeof prof !== 'object') return prof;
  return {
    ...prof,
    facts: stripItemClientFields(prof.facts),
    inside_jokes: stripItemClientFields(prof.inside_jokes),
  };
}

function hasRemovedPersistedItems(baseList, draftList) {
  const baseIds = new Set(
    (Array.isArray(baseList) ? baseList : [])
      .map((it) => String(it?.id || '').trim())
      .filter(Boolean)
  );
  if (!baseIds.size) return false;
  const draftIds = new Set(
    (Array.isArray(draftList) ? draftList : [])
      .map((it) => String(it?.id || '').trim())
      .filter(Boolean)
  );
  for (const id of baseIds) {
    if (!draftIds.has(id)) return true;
  }
  return false;
}

function avatarUrl(uid) {
  return qqAvatarUrl(uid);
}

function normalizeGroupDraft(det) {
  const d = det && typeof det === 'object' ? det : {};
  return {
    summary: String(d.summary || ''),
    items: (Array.isArray(d.items) ? d.items : []).map((it) => ({
      id: String(it.id || ''),
      _clientId: String(it.id || it._clientId || nextClientItemId()),
      text: String(it.text || ''),
      category: String(it.category || '事件'),
      kind: String(it.kind || 'group_event'),
      fact_key: String(it.fact_key || ''),
      importance: Number(it.importance || 3),
      proof_count: Number(it.proof_count || 1),
      occurred_at: String(it.occurred_at || ''),
      disclosure_policy: String(it.disclosure_policy || 'normal'),
    })),
  };
}

function normalizeProfile(raw) {
  const p = raw && typeof raw === 'object' ? raw : {};
  const normItem = (it, isJoke) => ({
    id: String(it.id || ''),
    _clientId: String(it.id || it._clientId || nextClientItemId()),
    text: String(it.text || ''),
    category: String(it.category || (isJoke ? '梗' : '其他')),
    kind: String(it.kind || (isJoke ? 'joke' : 'stable')),
    fact_key: String(it.fact_key || ''),
    importance: Number(it.importance || 3),
    proof_count: Number(it.proof_count || 1),
    occurred_at: String(it.occurred_at || ''),
    disclosure_policy: String(it.disclosure_policy || 'normal'),
    updated_at: String(it.updated_at || ''),
  });
  return {
    relationship: String(p.relationship || ''),
    summary: String(p.summary || ''),
    facts: (Array.isArray(p.facts) ? p.facts : []).map((f) => normItem(f, false)),
    inside_jokes: (Array.isArray(p.inside_jokes) ? p.inside_jokes : []).map((j) => normItem(j, true)),
  };
}

function normalizeUserDraft(rec) {
  return {
    public_nicknames: [...(rec.public_nicknames || [])],
    dm_nicknames: [...(rec.dm_nicknames || [])],
    public_profile: normalizeProfile(rec.public_profile),
    dm_profile: normalizeProfile(rec.dm_profile),
  };
}

export async function mount(container, ctx) {
  const validTopTabs = new Set(['users', 'groups', 'gstate', 'conflicts', 'dlq', 'tombstones']);
  let topTab = validTopTabs.has(ctx.params?.tab) ? ctx.params.tab : 'users';

  // List & stats state
  let listData = null;
  let userQuery = '';
  let userFilter = 'all'; // 'all' | 'has_memory' | 'has_dm' | 'has_pending'
  let userGroupFilter = '';
  let userSort = 'last_seen';

  // Selected user state
  let selectedUid = String(ctx.params?.userId || '');
  let userDetail = null;
  let userLoadedAt = 0;
  let loadingUser = false;
  let userLoadSeq = 0;
  let userInnerTab = 'profile'; // 'profile' | 'archive' | 'traces' | 'preview'
  let baseUserDraft = null;
  let userDraft = null;
  let clearPendingPublic = false;
  let clearPendingDm = false;
  let userRetractFalseClaim = false;
  let expandedMeta = new Set();
  let expandedPending = new Set();
  let tracesData = null;
  let loadingTraces = false;
  let tracesSubTab = 'recall'; // 'recall' | 'audit'
  let previewSubTab = 'both'; // 'both' | 'group' | 'dm'

  // Group memories state
  let groupsList = [];
  let groupSearch = '';
  let selectedGid = String(ctx.params?.groupId || '');
  let groupDetail = null;
  let groupLoadedAt = 0;
  let loadingGroup = false;
  let groupLoadSeq = 0;
  let baseGroupDraft = null;
  let groupDraft = null;
  let groupRetractFalseClaim = false;

  // Group state (群状态) state
  let gsData = null;
  let gsOps = null;
  let gsChatKey = String(ctx.params?.chatKey || '');
  let gsView = 'items'; // 'items' | 'ops'
  let gsBlock = '';
  let gsStatus = 'active';
  let gsMember = '';
  let gsQuery = '';
  let gsLoading = false;
  let gsOpsLoading = false;
  let gsBusy = '';
  let gsSeq = 0;
  let gsOpsSeq = 0;
  let gsSearchDebounce = null;
  let gsBots = null;
  let gsBotsLoading = false;
  let gsBotsSeq = 0;
  const GS_BOTS_KEY = '__bots';

  // Conflicts state
  let conflicts = [];
  let loadingConflicts = false;

  // DLQ & Tombstones state
  let dlqItems = [];
  let dlqTotal = 0;
  let loadingDlq = false;
  let tombstones = [];
  let tombstonesTotal = 0;
  let loadingTombstones = false;

  let usersListSeq = 0;
  let groupsListSeq = 0;
  let conflictsSeq = 0;
  let dlqSeq = 0;
  let tombstonesSeq = 0;
  let tracesLoadSeq = 0;

  let busyMaint = '';
  let saving = false;
  let searchDebounce = null;
  let destroyed = false;

  container.innerHTML = `
    <div class="stack" style="gap:24px;">
      <div class="page-tabs-row" id="mem-top-bar"></div>
      <div id="mem-disabled-banner"></div>
      <div id="mem-body">
        <div class="loading-skeleton" style="height:360px;border-radius:12px;"></div>
      </div>
    </div>
  `;

  const onAvatarError = (e) => {
    if (e.target && e.target.tagName === 'IMG' && e.target.classList.contains('js-avatar-img')) {
      e.target.style.display = 'none';
    }
  };
  container.addEventListener('error', onAvatarError, true);

  function isUserDirty() {
    if (!baseUserDraft || !userDraft) return false;
    return (
      stableJson(baseUserDraft) !== stableJson(userDraft) ||
      clearPendingPublic ||
      clearPendingDm
    );
  }

  function countProfileChanges(baseProf, draftProf) {
    if (!baseProf || !draftProf) return 0;
    let cnt = 0;
    if (String(baseProf.relationship || '') !== String(draftProf.relationship || '')) cnt += 1;
    if (String(baseProf.summary || '') !== String(draftProf.summary || '')) cnt += 1;
    for (const key of ['facts', 'inside_jokes']) {
      const bArr = Array.isArray(baseProf[key]) ? baseProf[key] : [];
      const dArr = Array.isArray(draftProf[key]) ? draftProf[key] : [];
      const maxLen = Math.max(bArr.length, dArr.length);
      for (let i = 0; i < maxLen; i += 1) {
        if (stableJson(bArr[i] ?? null) !== stableJson(dArr[i] ?? null)) cnt += 1;
      }
    }
    return cnt;
  }

  function countUserDirtyChanges() {
    if (!isUserDirty()) return 0;
    let cnt = 0;
    for (const key of ['public_nicknames', 'dm_nicknames']) {
      if (stableJson(baseUserDraft[key]) !== stableJson(userDraft[key])) cnt += 1;
    }
    cnt += countProfileChanges(baseUserDraft.public_profile, userDraft.public_profile);
    cnt += countProfileChanges(baseUserDraft.dm_profile, userDraft.dm_profile);
    if (clearPendingPublic) cnt += 1;
    if (clearPendingDm) cnt += 1;
    return Math.max(1, cnt);
  }

  function isGroupDirty() {
    if (!baseGroupDraft || !groupDraft) return false;
    return stableJson(baseGroupDraft) !== stableJson(groupDraft);
  }

  function countGroupDirtyChanges() {
    if (!isGroupDirty()) return 0;
    let cnt = 0;
    if (String(baseGroupDraft.summary || '') !== String(groupDraft.summary || '')) cnt += 1;
    const bArr = Array.isArray(baseGroupDraft.items) ? baseGroupDraft.items : [];
    const dArr = Array.isArray(groupDraft.items) ? groupDraft.items : [];
    const maxLen = Math.max(bArr.length, dArr.length);
    for (let i = 0; i < maxLen; i += 1) {
      if (stableJson(bArr[i] ?? null) !== stableJson(dArr[i] ?? null)) cnt += 1;
    }
    return Math.max(1, cnt);
  }

  function hasUserRemovedItems() {
    if (!baseUserDraft || !userDraft) return false;
    return (
      hasRemovedPersistedItems(baseUserDraft.public_profile?.facts, userDraft.public_profile?.facts) ||
      hasRemovedPersistedItems(baseUserDraft.public_profile?.inside_jokes, userDraft.public_profile?.inside_jokes) ||
      hasRemovedPersistedItems(baseUserDraft.dm_profile?.facts, userDraft.dm_profile?.facts) ||
      hasRemovedPersistedItems(baseUserDraft.dm_profile?.inside_jokes, userDraft.dm_profile?.inside_jokes)
    );
  }

  function hasGroupRemovedItems() {
    if (!baseGroupDraft || !groupDraft) return false;
    return hasRemovedPersistedItems(baseGroupDraft.items, groupDraft.items);
  }

  function renderTopBar() {
    const bar = container.querySelector('#mem-top-bar');
    const banner = container.querySelector('#mem-disabled-banner');
    if (!bar) return;

    const st = listData?.stats || {};
    const conflictCnt = Number(st.conflicts_count ?? conflicts.length ?? 0);
    const dlqCnt = Number(st.dlq_count ?? dlqTotal ?? 0);
    const tombCnt = Number(st.tombstones_count ?? tombstonesTotal ?? 0);
    const pendingQueueCount = Number(st.pending_queue ?? 0);

    bar.innerHTML = `
      <div class="page-tabs" id="mem-top-tabs">
        <button type="button" class="page-tab ${topTab === 'users' ? 'active' : ''}" data-mtab="users">
          群友记忆 <span class="count">${st.total_users ?? 0}</span>
        </button>
        <button type="button" class="page-tab ${topTab === 'groups' ? 'active' : ''}" data-mtab="groups">
          群共享记忆 <span class="count">${st.group_memories_count ?? 0}</span>
        </button>
        <button type="button" class="page-tab ${topTab === 'gstate' ? 'active' : ''}" data-mtab="gstate" title="旁观者从群聊里记下的成员卡、群梗、未完的事、别人对哈基米的说法与自我记忆">
          群状态 <span class="count">${st.group_state_count ?? 0}</span>${(st.peer_bot_pending ?? 0) > 0 ? ` <span class="count text-amber" title="有 ${st.peer_bot_pending} 个机器人提名待处理（待确认或刚自动加入）">🤖${st.peer_bot_pending}</span>` : ''}
        </button>
        <button type="button" class="page-tab ${topTab === 'conflicts' ? 'active' : ''}" data-mtab="conflicts">
          冲突裁决 <span class="count ${conflictCnt > 0 ? 'text-amber' : ''}">${conflictCnt}</span>
        </button>
        <button type="button" class="page-tab ${topTab === 'dlq' ? 'active' : ''}" data-mtab="dlq">
          死信队列 <span class="count ${dlqCnt > 0 ? 'text-amber' : ''}">${dlqCnt}</span>
        </button>
        <button type="button" class="page-tab ${topTab === 'tombstones' ? 'active' : ''}" data-mtab="tombstones">
          防复活墓碑 <span class="count">${tombCnt}</span>
        </button>
      </div>

      <div class="metric-strip hide-xs" style="padding-bottom:12px;">
        <span class="metric-chip">画像 <strong>${st.with_public ?? 0}</strong></span>
        <span class="metric-sep"></span>
        <span class="metric-chip">私聊 <strong>${st.with_dm ?? 0}</strong></span>
        <span class="metric-sep"></span>
        <span class="metric-chip">事实 <strong>${st.total_facts ?? 0}</strong></span>
        <span class="metric-sep"></span>
        <span class="metric-chip">待整理 <strong class="${pendingQueueCount > 0 ? 'text-amber' : ''}">${pendingQueueCount}</strong></span>
      </div>
    `;

    const memActions = ctx.setActions(`
      <button type="button" class="btn btn-ghost" id="mem-flush-btn" ${busyMaint ? 'disabled' : ''} title="立即消化所有积压的待整理消息">
        <span class="${busyMaint === 'flush' ? 'spin' : ''}">${createIcon('zap', 15)}</span>消化积压
      </button>
      <button type="button" class="btn btn-secondary" id="mem-sleep-btn" ${busyMaint ? 'disabled' : ''} title="运行 Sleep 归并、衰减与冲突检测">
        <span class="${busyMaint === 'sleep' ? 'spin' : ''}">${createIcon('moon', 15)}</span>Sleep 整理
      </button>
    `);

    if (banner) {
      banner.innerHTML = listData && listData.memory_enabled === false
        ? `
          <div class="alert-banner alert-warning">
            <span>长期记忆引擎已关闭（USER_MEMORY_ENABLED=0），目前只能浏览历史档案。</span>
            <button type="button" class="btn btn-primary btn-sm" id="mem-goto-cfg">去开启</button>
          </div>
        `
        : '';
      banner.querySelector('#mem-goto-cfg')?.addEventListener('click', () => ctx.navigate('settings', { tab: 'memory_cfg' }));
    }

    bar.querySelectorAll('[data-mtab]').forEach((b) => {
      b.addEventListener('click', () => {
        if (saving || b.dataset.mtab === topTab) return;
        topTab = b.dataset.mtab;
        renderTopBar();
        renderBody();
        if (topTab === 'users') loadUsersList();
        if (topTab === 'groups') loadGroupsList();
        if (topTab === 'gstate') { loadGroupState(); loadPeerBots(); }
        if (topTab === 'conflicts') loadConflicts();
        if (topTab === 'dlq') loadDlq();
        if (topTab === 'tombstones') loadTombstones();
      });
    });

    memActions?.querySelector('#mem-flush-btn')?.addEventListener('click', async () => {
      const ok = await confirmModal({
        title: '立即消化积压的待整理消息？',
        message: pendingQueueCount > 0
          ? `当前有 ${pendingQueueCount} 条待整理消息，将忽略空闲等待时间（idle_mins=0）立即在后台触发提炼入库。`
          : '将忽略空闲等待时间（idle_mins=0）立即检查并提炼所有未整理的会话窗口。',
        confirmText: '立即消化',
      });
      if (!ok || destroyed) return;
      busyMaint = 'flush';
      renderTopBar();
      try {
        const res = await apiPost('/api/memories/maintenance/flush', { async: true, idle_mins: 0 });
        showToast(res?.message || '已触发后台消化积压任务', res?.triggered === false ? 'info' : 'success');
      } catch (err) {
        showToast(`触发失败：${err.message}`, 'error');
      } finally {
        busyMaint = '';
        if (!destroyed) renderTopBar();
      }
    });

    memActions?.querySelector('#mem-sleep-btn')?.addEventListener('click', async () => {
      const ok = await confirmModal({
        title: '立即运行 Sleep 深度记忆整理？',
        message: '将对全库执行记忆归并、衰减清理与冲突检测（后台异步执行）。',
        confirmText: '开始整理',
      });
      if (!ok || destroyed) return;
      busyMaint = 'sleep';
      renderTopBar();
      try {
        const res = await apiPost('/api/memories/maintenance/sleep', { async: true, force: true });
        const tone = res?.started === false ? 'warning' : 'success';
        showToast(res?.message || '已启动 Sleep 后台整理任务', tone);
      } catch (err) {
        showToast(`启动失败：${err.message}`, 'error');
      } finally {
        busyMaint = '';
        if (!destroyed) renderTopBar();
      }
    });
  }

  // ---------- Tab 1: Users ----------
  function renderUsersTab(body) {
    const groupsObj = listData?.groups || {};
    body.innerHTML = `
      <div class="split-layout split-viewport-with-bar">
        <aside class="list-pane">
          <div class="pane-header">
            <div class="search-box">
              <span class="search-icon">${createIcon('search', 13)}</span>
              <input type="text" id="mem-user-search" value="${escapeHtml(userQuery)}" placeholder="搜索 QQ 号、昵称或记忆内容" autocomplete="off" />
            </div>
            <div class="tabs" id="mem-user-pills">
              <button type="button" class="tab-btn ${userFilter === 'all' ? 'active' : ''}" data-uflt="all">全部</button>
              <button type="button" class="tab-btn ${userFilter === 'has_memory' ? 'active' : ''}" data-uflt="has_memory">有画像</button>
              <button type="button" class="tab-btn ${userFilter === 'has_dm' ? 'active' : ''}" data-uflt="has_dm">有私聊</button>
              <button type="button" class="tab-btn ${userFilter === 'has_pending' ? 'active' : ''}" data-uflt="has_pending">待整理</button>
            </div>
            <div class="row-sm">
              <select class="select select-sm flex-1" id="mem-group-flt">
                <option value="">全部群聊</option>
                ${Object.entries(groupsObj).map(([gid, gname]) => `
                  <option value="${escapeHtml(gid)}" ${userGroupFilter === gid ? 'selected' : ''}>${escapeHtml(gname || gid)}</option>
                `).join('')}
              </select>
              <select class="select select-sm" id="mem-sort-flt" style="width:112px;min-width:108px;flex-shrink:0;">
                <option value="last_seen" ${userSort === 'last_seen' ? 'selected' : ''}>最近活跃</option>
                <option value="msg_count" ${userSort === 'msg_count' ? 'selected' : ''}>消息最多</option>
                <option value="facts" ${userSort === 'facts' ? 'selected' : ''}>事实最多</option>
              </select>
            </div>
          </div>
          <div class="pane-scroll" id="mem-user-list"></div>
        </aside>

        <section class="detail-pane" id="mem-user-detail"></section>
      </div>
    `;

    body.querySelector('#mem-user-search')?.addEventListener('input', (e) => {
      userQuery = e.target.value;
      if (searchDebounce) clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => loadUsersList(), 240);
    });
    body.querySelectorAll('#mem-user-pills [data-uflt]').forEach((b) => {
      b.addEventListener('click', () => {
        userFilter = b.dataset.uflt;
        body.querySelectorAll('#mem-user-pills [data-uflt]').forEach((x) => x.classList.toggle('active', x.dataset.uflt === userFilter));
        loadUsersList();
      });
    });
    body.querySelector('#mem-group-flt')?.addEventListener('change', (e) => { userGroupFilter = e.target.value; loadUsersList(); });
    body.querySelector('#mem-sort-flt')?.addEventListener('change', (e) => { userSort = e.target.value; loadUsersList(); });

    renderUserListItems();
    renderUserDetailPane();
  }

  function renderUserListItems() {
    const listEl = container.querySelector('#mem-user-list');
    if (!listEl) return;
    const users = listData?.users || [];
    if (!users.length) {
      listEl.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">暂无匹配群友</div></div>`;
      return;
    }

    listEl.innerHTML = users.map((u) => {
      const uid = String(u.user_id);
      const active = uid === selectedUid ? ' active' : '';
      const name = u.display_name || uid;
      const factsCnt = Number(u.facts_count ?? u.public_facts_count ?? 0);
      const pendCnt = Number(u.pending_total ?? u.pending_count ?? 0);
      const tags = [
        u.is_admin ? '<span class="text-amber">管理员</span>' : '',
        u.has_dm ? '<span>私聊</span>' : '',
        factsCnt > 0 ? `<span>${factsCnt} 条事实</span>` : '',
        pendCnt > 0 ? `<span class="text-amber">待整理 ${pendCnt}</span>` : '',
      ].filter(Boolean).join('<span>·</span>');
      const av = avatarUrl(uid);
      return `
        <button type="button" class="list-item${active}" data-uid="${escapeHtml(uid)}" style="align-items:flex-start;">
          <span class="avatar">
            <span>${escapeHtml(String(name).slice(0, 1))}</span>
            ${av ? `<img class="js-avatar-img" src="${escapeHtml(av)}" alt="" loading="lazy" style="position:absolute;inset:0;" />` : ''}
          </span>
          <div class="flex-1" style="min-width:0;">
            <div class="row-between" style="gap:8px;">
              <span class="truncate" style="font-size:13.5px;font-weight:550;">${escapeHtml(name)}</span>
              <span class="text-xs text-muted tabular" style="flex-shrink:0;">${u.msg_count ?? 0} 条消息</span>
            </div>
            <div class="row-sm wrap text-xs text-muted" style="margin-top:2px;gap:4px;">
              <span class="mono">${escapeHtml(uid)}</span>${tags ? `<span>·</span>${tags}` : ''}
            </div>
            ${u.public_summary ? `<div class="text-xs text-secondary truncate" style="margin-top:4px;">${escapeHtml(u.public_summary)}</div>` : ''}
          </div>
        </button>
      `;
    }).join('');

    listEl.querySelectorAll('[data-uid]').forEach((b) => {
      b.addEventListener('click', () => selectUser(b.dataset.uid));
    });
  }

  async function selectUser(uid, { discardDraft = false } = {}) {
    const next = String(uid || '');
    if (!next || saving || destroyed) return;
    if (isUserDirty() && !discardDraft) {
      if (next === selectedUid) return;
      const ok = await confirmModal({
        title: '当前用户记忆有未保存修改',
        message: '切换用户将放弃当前草稿，是否继续？',
        confirmText: '放弃并切换',
        danger: true,
      });
      if (!ok || destroyed || saving) return;
    }
    const seq = ++userLoadSeq;
    selectedUid = next;
    userDetail = null;
    userDraft = null;
    baseUserDraft = null;
    userInnerTab = 'profile';
    tracesData = null;
    loadingTraces = false;
    clearPendingPublic = false;
    clearPendingDm = false;
    userRetractFalseClaim = false;
    expandedMeta.clear();
    expandedPending.clear();
    loadingUser = true;
    renderUserListItems();
    renderUserDetailPane();

    try {
      const det = await apiGet(`/api/memories/${encodeURIComponent(next)}`);
      if (destroyed || seq !== userLoadSeq) return;
      userDetail = det;
      userLoadedAt = Number(det.loaded_at || Math.floor(Date.now() / 1000));
      const draftObj = normalizeUserDraft(det.record || {});
      baseUserDraft = deepClone(draftObj);
      userDraft = deepClone(draftObj);
    } catch (err) {
      if (!destroyed && seq === userLoadSeq) showToast(`加载用户档案失败: ${err.message}`, 'error');
    } finally {
      if (!destroyed && seq === userLoadSeq) {
        loadingUser = false;
        renderUserDetailPane();
      }
    }
  }

  function renderFactListHtml(scope, listKey, items, cats) {
    const isJoke = listKey === 'inside_jokes';
    return `
      <div class="stack-xs">
        ${items.map((item, idx) => {
          const mk = stableItemKey(scope, listKey, item);
          const openMeta = expandedMeta.has(mk);
          const kindLabel = item.kind === 'episodic' ? '短期事件' : (isJoke ? '内部梗' : '长期特征');
          const curDp = String(item.disclosure_policy || 'normal');
          const dpLabel = DISCLOSURE_LABELS[curDp] || '';
          return `
            <div class="mem-fact-row">
              <div class="row-sm">
                ${!isJoke ? `
                  <select class="select select-sm" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="category" style="width:74px;">
                    ${cats.map((c) => `<option value="${escapeHtml(c)}" ${item.category === c ? 'selected' : ''}>${escapeHtml(c)}</option>`).join('')}
                  </select>
                ` : ''}
                <input type="text" class="input input-sm flex-1" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="text" value="${escapeHtml(item.text)}" placeholder="${isJoke ? '记录共同梗 / 笑点...' : '记录客观事实或偏好...'}" />
                <button type="button" class="btn btn-ghost btn-xs" data-toggle-meta="${escapeHtml(mk)}" title="展开或收起元信息">${openMeta ? '收起' : '元信息'}</button>
                <button type="button" class="btn btn-ghost btn-icon btn-xs text-danger" data-del-item="${escapeHtml(mk)}" data-del-scope="${escapeHtml(scope)}" data-del-list="${escapeHtml(listKey)}" data-del-idx="${idx}" title="删除">${createIcon('x', 13)}</button>
              </div>
              <div class="row-between text-xs text-muted" style="padding:0 2px;">
                <span>${kindLabel} · ★${item.importance || 3} · 印证 ×${item.proof_count || 1}${item.fact_key ? ` · ${escapeHtml(item.fact_key)}` : ''}${item.occurred_at ? ` · ${escapeHtml(item.occurred_at)}` : ''}${dpLabel ? ` · <span class="text-amber">${escapeHtml(dpLabel)}</span>` : ''}</span>
              </div>
              ${openMeta ? `
                <div class="mem-meta-editor">
                  <div class="stack-xs">
                    <label class="text-xs text-muted">类型 / 重要度 (1-5)</label>
                    <div class="row-sm">
                      ${!isJoke ? `
                        <select class="select select-sm flex-1" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="kind">
                          <option value="stable" ${item.kind === 'stable' ? 'selected' : ''}>长期 stable</option>
                          <option value="episodic" ${item.kind === 'episodic' ? 'selected' : ''}>短期 episodic</option>
                          ${scope === 'group' ? `<option value="group_event" ${item.kind === 'group_event' ? 'selected' : ''}>群事件</option>` : ''}
                        </select>
                      ` : ''}
                      <input type="number" class="input input-sm mono" min="1" max="5" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="importance" value="${item.importance || 3}" style="width:62px;" />
                    </div>
                  </div>
                  <div class="stack-xs">
                    <label class="text-xs text-muted">属性键 (fact_key)</label>
                    <input type="text" class="input input-sm mono" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="fact_key" value="${escapeHtml(item.fact_key || '')}" placeholder="如 job / city" />
                  </div>
                  <div class="stack-xs">
                    <label class="text-xs text-muted">发生日期</label>
                    <input type="text" class="input input-sm mono" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="occurred_at" value="${escapeHtml(item.occurred_at || '')}" placeholder="YYYY-MM-DD" />
                  </div>
                  <div class="stack-xs">
                    <label class="text-xs text-muted">披露策略 (disclosure_policy)</label>
                    <select class="select select-sm" data-mscope="${escapeHtml(scope)}" data-mlist="${escapeHtml(listKey)}" data-midx="${idx}" data-mfield="disclosure_policy">
                      ${DISCLOSURE_POLICY_OPTIONS.map((opt) => `<option value="${escapeHtml(opt.value)}" ${curDp === opt.value ? 'selected' : ''}>${escapeHtml(opt.label)}</option>`).join('')}
                    </select>
                  </div>
                </div>
              ` : ''}
            </div>
          `;
        }).join('')}
        <div>
          <button type="button" class="btn btn-ghost btn-xs text-accent" data-add-item="${escapeHtml(scope)}:${escapeHtml(listKey)}">
            ${createIcon('plus', 12)} 添加${isJoke ? '内部梗' : '事实条目'}
          </button>
        </div>
      </div>
    `;
  }

  function renderProfileSection(scope, title, prof, pendingMsgs, clearFlag, isDm, groupNames = {}) {
    const pendOpen = expandedPending.has(scope);
    return `
      <div class="card">
        <div class="card-header">
          <div class="row-sm">
            <h3 class="card-title">${isDm ? createIcon('lock', 15) : createIcon('users', 15)} ${escapeHtml(title)}</h3>
            <span class="text-xs text-muted">${prof.facts.length} 条事实 · ${prof.inside_jokes.length} 个梗</span>
          </div>
          ${pendingMsgs.length > 0 ? `<span class="badge badge-sm badge-amber">待整理 ${pendingMsgs.length} 条</span>` : ''}
        </div>
        <div class="card-body stack">
          ${isDm ? '<div class="alert-banner alert-warning text-xs" style="padding:8px 12px;">私密域：只在与本人的私聊中注入，绝不会进入任何群聊上下文。</div>' : ''}
          <div class="stack-xs">
            <label class="text-xs text-muted" for="mem-nick-${scope}">${isDm ? '私聊昵称' : '公开昵称'}</label>
            <div class="chip-editor" style="max-width:360px;">
              ${userDraft[`${scope}_nicknames`].map((name, idx) => `
                <span class="chip">${escapeHtml(name)} <button type="button" class="chip-remove" data-nick-scope="${scope}" data-nick-del="${idx}" aria-label="移除昵称">×</button></span>
              `).join('')}
              <input type="text" id="mem-nick-${scope}" data-nick-input="${scope}" placeholder="添加称呼或昵称" />
            </div>
          </div>
          <div class="grid-2">
            <div class="stack-xs">
              <label class="text-xs text-muted">与哈基米的关系</label>
              <input type="text" class="input input-sm" data-pscope="${scope}" data-pfield="relationship" value="${escapeHtml(prof.relationship)}" placeholder="如：熟人、群友、管理员..." />
            </div>
            <div class="stack-xs">
              <label class="text-xs text-muted">一句话画像摘要</label>
              <input type="text" class="input input-sm" data-pscope="${scope}" data-pfield="summary" value="${escapeHtml(prof.summary)}" placeholder="简洁概括 TA 的特点与近期关注点..." />
            </div>
          </div>

          <div class="stack-xs">
            <label class="text-xs text-muted font-semibold">客观事实与偏好</label>
            ${renderFactListHtml(scope, 'facts', prof.facts, USER_FACT_CATS)}
          </div>

          <div class="stack-xs">
            <label class="text-xs text-muted font-semibold">共同梗 / 笑点</label>
            ${renderFactListHtml(scope, 'inside_jokes', prof.inside_jokes, USER_FACT_CATS)}
          </div>

          ${pendingMsgs.length > 0 ? `
            <div style="padding:10px 12px;border-radius:8px;background:var(--bg-elevated);border:1px solid var(--border-subtle);" class="stack-sm">
              <div class="row-between wrap">
                <span class="text-xs font-semibold">待提炼消息队列 (${pendingMsgs.length} 条)</span>
                <div class="row-sm">
                  <button type="button" class="btn btn-ghost btn-xs" data-toggle-pend="${scope}">${pendOpen ? '收起原文' : '预览原文'}</button>
                  <button type="button" class="btn btn-secondary btn-xs" data-consolidate="${scope}">${createIcon('zap', 12)} 立即后台整理</button>
                  <label class="row-sm text-xs text-muted" style="cursor:pointer;">
                    <input type="checkbox" data-clear-pend="${scope}" ${clearFlag ? 'checked' : ''} /> 保存时清空队列
                  </label>
                </div>
              </div>
              ${pendOpen ? `
                <div class="stack-xs text-xs text-secondary" style="max-height:140px;overflow-y:auto;">
                  ${pendingMsgs.slice(0, 20).map((m) => {
                    const rawGrp = String(m.group || m.group_name || m.group_id || '').trim();
                    const grpLabel = !isDm && rawGrp ? (groupNames[rawGrp] || rawGrp) : '';
                    return `<div><span class="mono text-muted">${escapeHtml((m.ts || '').slice(5, 16))}</span>${grpLabel ? ` <span class="badge badge-sm badge-muted">${escapeHtml(grpLabel)}</span>` : ''} ${escapeHtml(m.text || '')}</div>`;
                  }).join('')}
                </div>
              ` : ''}
            </div>
          ` : ''}
        </div>
      </div>
    `;
  }

  function renderUserDetailPane() {
    const pane = container.querySelector('#mem-user-detail');
    if (!pane) return;

    if (!selectedUid) {
      pane.innerHTML = `
        <div class="empty-state" style="height:100%;">
          <div class="empty-state-icon">${createIcon('brain', 22)}</div>
          <div class="empty-state-title">选择一位群友查看长期记忆</div>
          <div class="text-sm text-muted">可编辑群聊公开画像与私聊私密记忆，审阅关系图谱、召回追踪与提示词注入预览。</div>
        </div>
      `;
      return;
    }

    if (loadingUser) {
      pane.innerHTML = `<div style="padding:18px;"><div class="loading-skeleton" style="height:240px;border-radius:10px;"></div></div>`;
      return;
    }

    if (!userDetail || !userDraft) {
      pane.innerHTML = `<div class="empty-state" style="height:100%;"><div class="text-sm text-muted">无法加载该用户档案</div></div>`;
      return;
    }

    const rec = userDetail.record || {};
    const groupNames = userDetail.group_names || {};
    const relations = rec.relations || [];
    const archived = rec.archived_items || [];
    const dirty = isUserDirty();

    let tabBodyHtml = '';
    if (userInnerTab === 'profile') {
      tabBodyHtml = `
        <div class="stack">
          ${renderProfileSection('public', '群聊公开记忆', userDraft.public_profile, rec.pending_public_msgs || [], clearPendingPublic, false, groupNames)}
          ${renderProfileSection('dm', '私聊私密记忆', userDraft.dm_profile, rec.pending_dm_msgs || [], clearPendingDm, true, groupNames)}
        </div>
      `;
    } else if (userInnerTab === 'archive') {
      tabBodyHtml = `
        <div class="stack">
          <div class="card">
            <div class="card-header"><h3 class="card-title">人物关系图谱 (${relations.length})</h3></div>
            <div class="card-body">
              ${relations.length ? `
                <div class="stack-xs">
                  ${relations.map((r) => {
                    const srcId = String(r.src_id || '');
                    const dstId = String(r.dst_id || '');
                    const jumpTarget = srcId === String(selectedUid) ? dstId : srcId;
                    const srcHtml = srcId === jumpTarget && jumpTarget
                      ? `<button type="button" class="btn btn-ghost btn-xs text-accent font-semibold" style="height:auto;padding:0;" data-jump-rel="${escapeHtml(jumpTarget)}">${escapeHtml(r.src_name || srcId)}</button>`
                      : `<span class="font-semibold">${escapeHtml(r.src_name || srcId)}</span>`;
                    const dstHtml = dstId === jumpTarget && jumpTarget
                      ? `<button type="button" class="btn btn-ghost btn-xs text-accent font-semibold" style="height:auto;padding:0;" data-jump-rel="${escapeHtml(jumpTarget)}">${escapeHtml(r.dst_name || dstId)}</button>`
                      : `<span class="font-semibold">${escapeHtml(r.dst_name || dstId)}</span>`;
                    return `
                    <div class="row-between wrap text-xs" style="padding:7px 10px;border-radius:8px;background:var(--bg-elevated);">
                      <div class="row-sm wrap">
                        ${srcHtml}
                        <span class="badge badge-sm badge-accent">${escapeHtml(r.rel_type)}</span>
                        ${dstHtml}
                        ${r.note ? `<span class="text-muted">· ${escapeHtml(r.note)}</span>` : ''}
                      </div>
                      <span class="text-muted">印证 ×${r.proof_count || 1}</span>
                    </div>
                  `;
                  }).join('')}
                </div>
              ` : '<div class="text-xs text-muted">暂无关系记录</div>'}
            </div>
          </div>

          <div class="card">
            <div class="card-header"><h3 class="card-title">历史 / 已删除 / 已撤回 / 已归档条目 (${archived.length})</h3></div>
            <div class="card-body">
              ${archived.length ? `
                <div class="stack-xs">
                  ${archived.map((it) => {
                    const st = String(it.status || 'archived');
                    const stLabel = ARCHIVE_STATUS_LABELS[st] || st;
                    return `
                    <div class="row-between wrap" style="padding:8px 10px;border-radius:8px;background:var(--bg-elevated);">
                      <div class="flex-1" style="min-width:0;">
                        <div class="text-sm">${escapeHtml(it.text || '')}</div>
                        <div class="text-xs text-muted mt-4">${escapeHtml(stLabel)} · ${escapeHtml(it.scope || '')} · ${escapeHtml(it.ended_at || it.updated_at || '')}</div>
                      </div>
                      <button type="button" class="btn btn-secondary btn-xs" data-restore-item="${escapeHtml(it.id)}" data-restore-status="${escapeHtml(st)}">恢复</button>
                    </div>
                  `;
                  }).join('')}
                </div>
              ` : '<div class="text-xs text-muted">暂无历史归档条目</div>'}
            </div>
          </div>
        </div>
      `;
    } else if (userInnerTab === 'traces') {
      const recalls = tracesData?.recall_traces || [];
      const audits = tracesData?.audit_logs || [];
      tabBodyHtml = loadingTraces
        ? `<div class="loading-skeleton" style="height:180px;border-radius:10px;"></div>`
        : `
          <div class="stack">
            <div class="row-between">
              <div class="tabs">
                <button type="button" class="tab-btn ${tracesSubTab === 'recall' ? 'active' : ''}" data-tsub="recall">召回轨迹 (${recalls.length})</button>
                <button type="button" class="tab-btn ${tracesSubTab === 'audit' ? 'active' : ''}" data-tsub="audit">变更审计 (${audits.length})</button>
              </div>
              <button type="button" class="btn btn-ghost btn-xs" id="mem-reload-traces">${createIcon('refresh', 12)} 刷新</button>
            </div>
            ${tracesSubTab === 'recall'
              ? (recalls.length ? recalls.map((t) => {
                  const injected = t.injected || t.selected || [];
                  const omitted = t.omitted || [];
                  const queryStr = t.query || t.query_text || '(无查询文本)';
                  const gate = t.gate_info && typeof t.gate_info === 'object' ? t.gate_info : {};
                  const channels = Array.isArray(gate.channels)
                    ? gate.channels
                    : (Array.isArray(t.channels) ? t.channels : []);
                  const candCnt = gate.candidate_count ?? t.candidate_count ?? (injected.length + omitted.length);
                  return `
                  <div class="card">
                    <div class="card-body stack-xs text-xs">
                      <div class="row-between">
                        <span class="font-semibold">${escapeHtml(queryStr)}</span>
                        <span class="mono text-muted">${escapeHtml(t.created_at || '')}</span>
                      </div>
                      <div class="text-muted">已注入 ${injected.length} 条 · 候选 ${candCnt} 条${channels.length ? ` · 渠道 ${escapeHtml(channels.join(', '))}` : ''}</div>
                      ${injected.map((x) => `<div style="padding:4px 8px;border-radius:6px;background:var(--bg-elevated);">${escapeHtml(x.text || x.content || '')}</div>`).join('')}
                    </div>
                  </div>
                `;
                }).join('') : '<div class="card"><div class="empty-state"><div class="text-xs text-muted">暂无近期召回轨迹</div></div></div>')
              : (audits.length ? `
                  <div class="card"><div class="table-wrap"><table class="data-table">
                    <thead><tr><th>时间</th><th>类型</th><th>动作</th><th>详情</th></tr></thead>
                    <tbody>
                      ${audits.map((a) => `
                        <tr>
                          <td class="mono text-xs text-muted">${escapeHtml(a.created_at || '')}</td>
                          <td><span class="badge badge-sm badge-muted">${escapeHtml(a.run_type || '')}</span></td>
                          <td class="text-xs">${escapeHtml(a.action || '')}</td>
                          <td class="text-xs text-muted">${escapeHtml(typeof a.detail === 'string' ? a.detail : JSON.stringify(a.detail || ''))}</td>
                        </tr>
                      `).join('')}
                    </tbody>
                  </table></div></div>
                ` : '<div class="card"><div class="empty-state"><div class="text-xs text-muted">暂无变更审计日志</div></div></div>')}
          </div>
        `;
    } else if (userInnerTab === 'preview') {
      const grpPrompt = userDetail.preview_group_prompt || userDetail.previews?.group || '(群聊无注入内容)';
      const dmPrompt = userDetail.preview_dm_prompt || userDetail.previews?.dm || '(私聊无注入内容)';
      tabBodyHtml = `
        <div class="stack">
          <div class="tabs">
            <button type="button" class="tab-btn ${previewSubTab === 'both' ? 'active' : ''}" data-psub="both">双栏对比</button>
            <button type="button" class="tab-btn ${previewSubTab === 'group' ? 'active' : ''}" data-psub="group">仅群聊</button>
            <button type="button" class="tab-btn ${previewSubTab === 'dm' ? 'active' : ''}" data-psub="dm">仅私聊</button>
          </div>
          <div class="${previewSubTab === 'both' ? 'grid-2' : 'stack'}">
            ${previewSubTab !== 'dm' ? `
              <div class="card">
                <div class="card-header"><h3 class="card-title">群聊上下文注入预览</h3></div>
                <div class="card-body"><pre class="code-block" style="white-space:pre-wrap;">${escapeHtml(grpPrompt)}</pre></div>
              </div>
            ` : ''}
            ${previewSubTab !== 'group' ? `
              <div class="card">
                <div class="card-header"><h3 class="card-title">私聊上下文注入预览</h3></div>
                <div class="card-body"><pre class="code-block" style="white-space:pre-wrap;">${escapeHtml(dmPrompt)}</pre></div>
              </div>
            ` : ''}
          </div>
        </div>
      `;
    }

    pane.innerHTML = `
      <div class="pane-header" style="gap:14px;padding:18px 20px 14px;">
        <div class="row-between wrap">
          <div class="row" style="gap:14px;">
            <span class="avatar avatar-lg">
              <span>${escapeHtml(String(userDetail.display_name || selectedUid).slice(0, 1))}</span>
              ${avatarUrl(selectedUid) ? `<img class="js-avatar-img" src="${escapeHtml(avatarUrl(selectedUid))}" alt="" style="position:absolute;inset:0;" />` : ''}
            </span>
            <div>
              <div class="row-sm wrap">
                <span style="font-size:17px;font-weight:650;letter-spacing:-0.01em;">${escapeHtml(userDetail.display_name || selectedUid)}</span>
                ${userDetail.is_admin ? '<span class="badge badge-sm badge-amber">管理员</span>' : ''}
                <button type="button" class="btn btn-ghost btn-xs mono text-muted" style="height:auto;padding:0 4px;" id="mem-copy-uid" title="复制 QQ 号">${escapeHtml(selectedUid)}</button>
              </div>
              <div class="text-xs text-muted mt-4">
                累计 ${rec.msg_count ?? 0} 消息 · 最近活跃 ${escapeHtml(formatRelativeTime(rec.last_seen))}
                ${Object.keys(groupNames).length ? ` · 活跃群：${Object.values(groupNames).slice(0, 3).map(escapeHtml).join('、')}` : ''}
              </div>
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" id="mem-delete-user" style="color:var(--danger);">${createIcon('trash', 14)}删除档案</button>
        </div>

        <div class="row-between wrap" style="gap:8px;">
          <div class="tabs" id="mem-user-inner-tabs">
            <button type="button" class="tab-btn ${userInnerTab === 'profile' ? 'active' : ''}" data-uitab="profile">记忆档案</button>
            <button type="button" class="tab-btn ${userInnerTab === 'archive' ? 'active' : ''}" data-uitab="archive">关系与归档 <span class="text-muted">${relations.length + archived.length}</span></button>
            <button type="button" class="tab-btn ${userInnerTab === 'traces' ? 'active' : ''}" data-uitab="traces">召回与审计</button>
            <button type="button" class="tab-btn ${userInnerTab === 'preview' ? 'active' : ''}" data-uitab="preview">注入预览</button>
          </div>
        </div>
      </div>

      <div class="pane-scroll" style="padding:16px 20px;">
        <div class="stack">${tabBodyHtml}</div>
        <div class="sticky-action-bar" id="mem-user-sticky" style="${dirty ? '' : 'display:none;'}" ${dirty ? '' : 'hidden'}>
          <div class="row-between wrap" style="gap:8px;">
            <div class="row-sm wrap">
              <span class="dirty-dot"></span>
              <span class="font-semibold text-sm" data-sticky-label>${dirty ? `记忆有 ${countUserDirtyChanges()} 处未保存的修改` : '记忆有未保存的修改'}</span>
              <label class="row-sm text-xs text-muted" id="mem-user-retract-wrap" style="cursor:pointer;${hasUserRemovedItems() ? '' : 'display:none;'}" title="勾选后将把本次删除的条目记为错误声明并写入防复活墓碑">
                <input type="checkbox" id="mem-user-retract-cb" ${userRetractFalseClaim ? 'checked' : ''} /> 标为错误声明并写入墓碑
              </label>
            </div>
            <div class="row-sm">
              <button type="button" class="btn btn-ghost btn-sm" id="mem-user-revert">放弃</button>
              <button type="button" class="btn btn-primary btn-sm" id="mem-user-save" ${saving ? 'disabled' : ''}>
                保存 <span style="opacity:0.6;">${saveShortcutLabel()}</span>
              </button>
            </div>
          </div>
        </div>
      </div>
    `;

    bindUserDetailEvents(pane);
  }

  function bindUserDetailEvents(pane) {
    pane.querySelector('#mem-copy-uid')?.addEventListener('click', () => copyText(selectedUid, `已复制 QQ ${selectedUid}`));

    pane.querySelector('#mem-delete-user')?.addEventListener('click', async () => {
      const uid = selectedUid;
      const seq = userLoadSeq;
      const ok = await confirmModal({
        title: `删除用户 ${userDetail?.display_name || uid} 的全部长期记忆？`,
        message: '将永久删除该用户的个人画像、个人长期记忆、记忆库中的私聊记录，以及本人在各群的待整理消息。',
        confirmText: '确认删除',
        danger: true,
      });
      if (!ok || destroyed || saving || seq !== userLoadSeq) return;
      try {
        await apiDelete(`/api/memories/${encodeURIComponent(uid)}`);
        if (destroyed) return;
        showToast('用户记忆档案已删除', 'success');
        if (selectedUid === uid) {
          userLoadSeq += 1;
          selectedUid = '';
          userDetail = null;
          userDraft = null;
          baseUserDraft = null;
          loadingUser = false;
          renderUserDetailPane();
        }
        await loadUsersList();
      } catch (err) {
        showToast(`删除失败: ${err.message}`, 'error');
      }
    });

    pane.querySelectorAll('#mem-user-inner-tabs [data-uitab]').forEach((b) => {
      b.addEventListener('click', () => {
        userInnerTab = b.dataset.uitab;
        renderUserDetailPane();
        if (userInnerTab === 'traces' && !tracesData) loadUserTraces();
      });
    });

    // Nickname chip editor
    pane.querySelectorAll('[data-nick-del]').forEach((b) => {
      b.addEventListener('click', (e) => {
        e.stopPropagation();
        userDraft[`${b.dataset.nickScope}_nicknames`].splice(Number(b.dataset.nickDel), 1);
        renderUserDetailPane();
      });
    });
    pane.querySelectorAll('[data-nick-input]').forEach((input) => {
      input.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229 || (e.key !== 'Enter' && e.key !== ',' && e.key !== '，')) return;
        e.preventDefault();
        const name = input.value.trim();
        const names = userDraft[`${input.dataset.nickInput}_nicknames`];
        if (name && !names.includes(name)) {
          names.push(name);
          renderUserDetailPane();
        }
      });
    });

    // Profile fields
    pane.querySelectorAll('[data-pscope]').forEach((inp) => {
      inp.addEventListener('input', () => {
        const prof = inp.dataset.pscope === 'dm' ? userDraft.dm_profile : userDraft.public_profile;
        prof[inp.dataset.pfield] = inp.value;
        updateStickyVisibility(pane, isUserDirty(), countUserDirtyChanges(), 'user');
      });
    });

    // Fact & joke fields
    pane.querySelectorAll('[data-mscope]').forEach((inp) => {
      const evName = inp.tagName === 'SELECT' ? 'change' : 'input';
      inp.addEventListener(evName, () => {
        const prof = inp.dataset.mscope === 'dm' ? userDraft.dm_profile : userDraft.public_profile;
        const item = prof[inp.dataset.mlist]?.[Number(inp.dataset.midx)];
        if (!item) return;
        item[inp.dataset.mfield] = inp.dataset.mfield === 'importance' ? Number(inp.value || 3) : inp.value;
        updateStickyVisibility(pane, isUserDirty(), countUserDirtyChanges(), 'user');
      });
    });

    pane.querySelectorAll('[data-toggle-meta]').forEach((b) => {
      b.addEventListener('click', () => {
        const k = b.dataset.toggleMeta;
        if (expandedMeta.has(k)) expandedMeta.delete(k);
        else expandedMeta.add(k);
        renderUserDetailPane();
      });
    });

    pane.querySelectorAll('[data-del-item]').forEach((b) => {
      b.addEventListener('click', () => {
        const scope = b.dataset.delScope || '';
        const listKey = b.dataset.delList || '';
        const idx = Number(b.dataset.delIdx);
        const mk = b.dataset.delItem || '';
        const prof = scope === 'dm' ? userDraft.dm_profile : userDraft.public_profile;
        if (prof && Array.isArray(prof[listKey]) && Number.isInteger(idx) && idx >= 0) {
          prof[listKey].splice(idx, 1);
        }
        if (mk) expandedMeta.delete(mk);
        if (!hasUserRemovedItems()) userRetractFalseClaim = false;
        renderUserDetailPane();
      });
    });

    pane.querySelectorAll('[data-add-item]').forEach((b) => {
      b.addEventListener('click', () => {
        const [scope, listKey] = b.dataset.addItem.split(':');
        const prof = scope === 'dm' ? userDraft.dm_profile : userDraft.public_profile;
        prof[listKey].push({
          id: '',
          _clientId: nextClientItemId(),
          text: '',
          category: listKey === 'inside_jokes' ? '梗' : '其他',
          kind: listKey === 'inside_jokes' ? 'joke' : 'stable',
          fact_key: '',
          importance: 3,
          proof_count: 1,
          occurred_at: '',
          disclosure_policy: 'normal',
        });
        renderUserDetailPane();
      });
    });

    pane.querySelectorAll('[data-toggle-pend]').forEach((b) => {
      b.addEventListener('click', () => {
        const s = b.dataset.togglePend;
        if (expandedPending.has(s)) expandedPending.delete(s);
        else expandedPending.add(s);
        renderUserDetailPane();
      });
    });

    pane.querySelectorAll('[data-clear-pend]').forEach((cb) => {
      cb.addEventListener('change', () => {
        if (cb.dataset.clearPend === 'dm') clearPendingDm = cb.checked;
        else clearPendingPublic = cb.checked;
        updateStickyVisibility(pane, isUserDirty(), countUserDirtyChanges(), 'user');
      });
    });

    pane.querySelectorAll('[data-consolidate]').forEach((b) => {
      b.addEventListener('click', async () => {
        try {
          await apiPost(`/api/memories/${encodeURIComponent(selectedUid)}/consolidate`, { scope: b.dataset.consolidate });
          showToast('已触发后台记忆整理', 'success');
        } catch (err) {
          showToast(`触发失败：${err.message}`, 'error');
        }
      });
    });

    pane.querySelectorAll('[data-jump-rel]').forEach((b) => {
      b.addEventListener('click', () => selectUser(b.dataset.jumpRel));
    });

    pane.querySelectorAll('[data-restore-item]').forEach((b) => {
      b.addEventListener('click', async () => {
        const uid = selectedUid;
        const seq = userLoadSeq;
        const dirty = isUserDirty();
        const st = String(b.dataset.restoreStatus || '').trim().toLowerCase();
        let clearTombstone = false;
        if (st === 'retracted') {
          const okTomb = await confirmModal({
            title: '恢复已撤回的错误声明记忆？',
            message: '该记忆曾作为错误声明被撤回并写入防复活墓碑。恢复将同时清除对应的墓碑记录，是否确认继续？',
            confirmText: '清除墓碑并恢复',
            danger: true,
          });
          if (!okTomb || destroyed || saving || seq !== userLoadSeq) return;
          clearTombstone = true;
        } else if (dirty) {
          const ok = await confirmModal({ title: '恢复将重新加载档案', message: '当前有未保存草稿，是否放弃并恢复该条目？', confirmText: '继续', danger: true });
          if (!ok || destroyed || saving || seq !== userLoadSeq) return;
        }
        const previousDraft = stableJson(userDraft);
        const pendingBeforeRestore = [clearPendingPublic, clearPendingDm];
        try {
          await apiPost(`/api/memories/items/${encodeURIComponent(b.dataset.restoreItem)}/restore`, {
            clear_tombstone: clearTombstone,
          });
          showToast(clearTombstone ? '已清除墓碑并恢复该记忆条目' : '已恢复该记忆条目', 'success');
          if (seq === userLoadSeq && previousDraft === stableJson(userDraft)
            && clearPendingPublic === pendingBeforeRestore[0] && clearPendingDm === pendingBeforeRestore[1]) {
            await selectUser(uid, { discardDraft: dirty });
          }
        } catch (err) {
          showToast(`恢复失败: ${err.message}`, 'error');
        }
      });
    });

    pane.querySelectorAll('[data-tsub]').forEach((b) => {
      b.addEventListener('click', () => { tracesSubTab = b.dataset.tsub; renderUserDetailPane(); });
    });
    pane.querySelector('#mem-reload-traces')?.addEventListener('click', () => loadUserTraces());
    pane.querySelectorAll('[data-psub]').forEach((b) => {
      b.addEventListener('click', () => { previewSubTab = b.dataset.psub; renderUserDetailPane(); });
    });

    pane.querySelector('#mem-user-retract-cb')?.addEventListener('change', (e) => {
      userRetractFalseClaim = Boolean(e.target.checked);
    });

    pane.querySelector('#mem-user-revert')?.addEventListener('click', () => {
      userDraft = deepClone(baseUserDraft);
      clearPendingPublic = false;
      clearPendingDm = false;
      userRetractFalseClaim = false;
      renderUserDetailPane();
    });
    pane.querySelector('#mem-user-save')?.addEventListener('click', saveUserMemory);
  }

  function updateStickyVisibility(pane, dirty, count = 0, mode = 'user') {
    const bar = pane?.querySelector('.sticky-action-bar');
    if (!bar) return;
    bar.style.display = dirty ? '' : 'none';
    bar.hidden = !dirty;
    const labelEl = bar.querySelector('[data-sticky-label]');
    if (labelEl) {
      const n = Math.max(1, Number(count || 0));
      labelEl.textContent = mode === 'group'
        ? `群共享记忆有 ${n} 处未保存修改`
        : `记忆有 ${n} 处未保存的修改`;
    }
  }

  async function loadUserTraces() {
    if (!selectedUid) return;
    const seq = userLoadSeq;
    const tSeq = ++tracesLoadSeq;
    const targetUid = selectedUid;
    loadingTraces = true;
    renderUserDetailPane();
    try {
      const data = await apiGet(`/api/memories/${encodeURIComponent(targetUid)}/traces?limit=20`);
      if (!destroyed && seq === userLoadSeq && tSeq === tracesLoadSeq) tracesData = data;
    } catch (err) {
      if (!destroyed && seq === userLoadSeq && tSeq === tracesLoadSeq) showToast(`加载召回轨迹失败: ${err.message}`, 'error');
    } finally {
      if (!destroyed && seq === userLoadSeq && tSeq === tracesLoadSeq) {
        loadingTraces = false;
        renderUserDetailPane();
      }
    }
  }

  async function saveUserMemory() {
    if (saving || loadingUser || !selectedUid || !userDraft || !isUserDirty()) return;
    const targetUid = selectedUid;
    const pane = container.querySelector('#mem-user-detail');
    saving = true;
    if (pane) pane.inert = true;
    try {
      const changes = {
        clear_pending_public: clearPendingPublic,
        clear_pending_dm: clearPendingDm,
        retract_false_claim: Boolean(userRetractFalseClaim && hasUserRemovedItems()),
        loaded_at: userLoadedAt,
        revisions: userDetail.revisions,
      };
      for (const key of Object.keys(userDraft)) {
        if (stableJson(userDraft[key]) !== stableJson(baseUserDraft[key])) {
          changes[key] = (key === 'public_profile' || key === 'dm_profile')
            ? stripProfileClientFields(userDraft[key])
            : userDraft[key];
        }
      }
      const det = await apiPut(`/api/memories/${encodeURIComponent(targetUid)}`, changes);
      if (destroyed) return;
      if (selectedUid === targetUid) {
        userDetail = det;
        userLoadedAt = Number(det.loaded_at || Math.floor(Date.now() / 1000));
        const fresh = normalizeUserDraft(det.record || {});
        baseUserDraft = deepClone(fresh);
        userDraft = deepClone(fresh);
        clearPendingPublic = false;
        clearPendingDm = false;
        userRetractFalseClaim = false;
      }
      showToast('用户长期记忆已保存', 'success');
      await loadUsersList({ keepSelection: true });
    } catch (err) {
      if (!destroyed) showToast(`保存失败: ${err.message}`, 'error');
    } finally {
      saving = false;
      if (pane) pane.inert = false;
      if (!destroyed) renderUserDetailPane();
    }
  }

  // ---------- Tab 2: Group Shared Memories ----------
  function renderGroupsTab(body) {
    body.innerHTML = `
      <div class="split-layout split-viewport-with-bar">
        <aside class="list-pane">
          <div class="pane-header">
            <div class="search-box">
              <span class="search-icon">${createIcon('search', 13)}</span>
              <input type="text" id="mem-grp-search" value="${escapeHtml(groupSearch)}" placeholder="搜索群名或群号..." autocomplete="off" />
            </div>
          </div>
          <div class="pane-scroll" id="mem-grp-list"></div>
        </aside>
        <section class="detail-pane" id="mem-grp-detail"></section>
      </div>
    `;
    body.querySelector('#mem-grp-search')?.addEventListener('input', (e) => {
      groupSearch = e.target.value;
      renderGroupListItems();
    });
    renderGroupListItems();
    renderGroupDetailPane();
  }

  function renderGroupListItems() {
    const el = container.querySelector('#mem-grp-list');
    if (!el) return;
    const q = groupSearch.trim().toLowerCase();
    const list = groupsList.filter((g) => !q || `${g.group_name || ''} ${g.group_id || ''}`.toLowerCase().includes(q));
    if (!list.length) {
      el.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">暂无群共享记忆</div></div>`;
      return;
    }
    el.innerHTML = list.map((g) => {
      const gid = String(g.group_id);
      return `
        <button type="button" class="list-item ${gid === selectedGid ? 'active' : ''}" data-mgid="${escapeHtml(gid)}">
          <div class="flex-1" style="min-width:0;">
            <div class="row-between">
              <span class="font-semibold truncate">${escapeHtml(g.group_name || gid)}</span>
              <span class="badge badge-sm badge-accent">${g.active_count ?? g.items_count ?? 0} 条</span>
            </div>
            <div class="text-xs text-muted mono mt-4">${escapeHtml(gid)}</div>
          </div>
        </button>
      `;
    }).join('');
    el.querySelectorAll('[data-mgid]').forEach((b) => {
      b.addEventListener('click', () => selectGroupMemory(b.dataset.mgid));
    });
  }

  async function selectGroupMemory(gid, { discardDraft = false } = {}) {
    const next = String(gid || '');
    if (!next || saving || destroyed) return;
    if (!discardDraft && isGroupDirty()) {
      if (next === selectedGid) return;
      const ok = await confirmModal({ title: '当前群共享记忆有未保存修改', message: '切换群将放弃当前草稿，是否继续？', confirmText: '继续', danger: true });
      if (!ok || destroyed || saving) return;
    }
    const seq = ++groupLoadSeq;
    selectedGid = next;
    groupDetail = null;
    groupDraft = null;
    baseGroupDraft = null;
    groupRetractFalseClaim = false;
    loadingGroup = true;
    renderGroupListItems();
    renderGroupDetailPane();
    try {
      const det = await apiGet(`/api/memories/groups/${encodeURIComponent(next)}`);
      if (destroyed || seq !== groupLoadSeq) return;
      groupDetail = det;
      groupLoadedAt = Number(det.loaded_at || Math.floor(Date.now() / 1000));
      const draft = normalizeGroupDraft(det);
      baseGroupDraft = deepClone(draft);
      groupDraft = deepClone(draft);
    } catch (err) {
      if (!destroyed && seq === groupLoadSeq) showToast(`加载群记忆失败: ${err.message}`, 'error');
    } finally {
      if (!destroyed && seq === groupLoadSeq) {
        loadingGroup = false;
        renderGroupDetailPane();
      }
    }
  }

  function renderGroupDetailPane() {
    const pane = container.querySelector('#mem-grp-detail');
    if (!pane) return;
    if (!selectedGid) {
      pane.innerHTML = `<div class="empty-state" style="height:100%;"><div class="empty-state-title">选择一个群聊查看共享记忆与对话交接</div></div>`;
      return;
    }
    if (loadingGroup) {
      pane.innerHTML = `<div style="padding:18px;"><div class="loading-skeleton" style="height:220px;border-radius:10px;"></div></div>`;
      return;
    }
    if (!groupDetail || !groupDraft) {
      pane.innerHTML = `
        <div class="empty-state">
          <div class="text-sm text-muted">无法加载该群的共享记忆</div>
          <button type="button" class="btn btn-secondary btn-sm" id="mem-grp-retry">重试</button>
        </div>
      `;
      pane.querySelector('#mem-grp-retry')?.addEventListener('click', () => selectGroupMemory(selectedGid));
      return;
    }

    const handoffs = groupDetail.handoffs || [];
    const archived = groupDetail.archived_items || [];
    const dirty = isGroupDirty();

    pane.innerHTML = `
      <div class="pane-header">
        <div class="row-between">
          <div>
            <span class="font-semibold">${escapeHtml(groupDetail.group_name || selectedGid)}</span>
            <span class="mono text-xs text-muted" style="margin-left:8px;">group:${escapeHtml(selectedGid)}</span>
          </div>
          <span class="text-xs text-muted">最近更新 ${escapeHtml(formatRelativeTime(groupDetail.last_seen))}</span>
        </div>
      </div>
      <div class="pane-scroll stack" style="padding:12px 14px;">
        <div class="card">
          <div class="card-header"><h3 class="card-title">群共享摘要与事件 (${groupDraft.items.length})</h3></div>
          <div class="card-body stack">
            <textarea class="textarea" id="mem-grp-summary" rows="2" placeholder="概括本群的氛围、常用梗或共享共识...">${escapeHtml(groupDraft.summary)}</textarea>
            ${renderFactListHtml('group', 'items', groupDraft.items, GROUP_ITEM_CATS)}
          </div>
        </div>

        ${handoffs.length ? `
          <div class="card">
            <div class="card-header"><h3 class="card-title">近期对话交接摘要 (${handoffs.length})</h3></div>
            <div class="card-body stack-sm">
              ${handoffs.map((h) => `
                <div style="padding:8px 10px;border-radius:8px;background:var(--bg-elevated);" class="stack-xs text-xs" data-handoff-card="${escapeHtml(h.window_id || '')}">
                  <div class="row-between">
                    <span class="text-muted mono">${escapeHtml(h.created_at || '')}</span>
                    ${h.window_id ? `<span class="row-sm">
                      <button type="button" class="btn btn-secondary btn-xs" data-handoff-edit="${escapeHtml(h.window_id)}">修改</button>
                      <button type="button" class="btn btn-secondary btn-xs" data-handoff-del="${escapeHtml(h.window_id)}">删除</button>
                    </span>` : ''}
                  </div>
                  <div data-handoff-view>
                    <div>${escapeHtml(h.summary || '')}</div>
                    ${h.open_threads ? `<div class="text-amber">未完待续：${escapeHtml(Array.isArray(h.open_threads) ? h.open_threads.join('；') : h.open_threads)}</div>` : ''}
                  </div>
                  <div data-handoff-form hidden class="stack-xs">
                    <textarea class="textarea" rows="3" data-handoff-summary>${escapeHtml(h.summary || '')}</textarea>
                    <textarea class="textarea" rows="2" placeholder="未完话题（可空）" data-handoff-threads>${escapeHtml(Array.isArray(h.open_threads) ? h.open_threads.join('；') : (h.open_threads || ''))}</textarea>
                    <div class="row-sm">
                      <button type="button" class="btn btn-primary btn-xs" data-handoff-save="${escapeHtml(h.window_id || '')}">保存</button>
                      <button type="button" class="btn btn-secondary btn-xs" data-handoff-cancel>取消</button>
                    </div>
                  </div>
                </div>
              `).join('')}
            </div>
          </div>
        ` : ''}

        ${archived.length ? `
          <div class="card">
            <div class="card-header"><h3 class="card-title">群记忆历史 (${archived.length})</h3></div>
            <div class="card-body stack-xs">
              ${archived.map((it) => {
                const st = String(it.status || 'archived');
                const stLabel = ARCHIVE_STATUS_LABELS[st] || st;
                return `
                <div class="row-between text-xs" style="padding:7px 10px;border-radius:8px;background:var(--bg-elevated);">
                  <span>${escapeHtml(it.text || '')} · <span class="text-muted">${escapeHtml(stLabel)}${it.ended_at ? ` ${escapeHtml(it.ended_at)}` : ''}</span></span>
                  <button type="button" class="btn btn-secondary btn-xs" data-restore-gitem="${escapeHtml(it.id)}" data-restore-status="${escapeHtml(st)}">恢复</button>
                </div>
              `;
              }).join('')}
            </div>
          </div>
        ` : ''}

        <div class="sticky-action-bar" id="mem-grp-sticky" style="${dirty ? '' : 'display:none;'}" ${dirty ? '' : 'hidden'}>
          <div class="row-between wrap" style="gap:8px;">
            <div class="row-sm wrap">
              <span class="badge badge-amber" data-sticky-label>${dirty ? `群共享记忆有 ${countGroupDirtyChanges()} 处未保存修改` : '群共享记忆有未保存修改'}</span>
              <label class="row-sm text-xs text-muted" id="mem-grp-retract-wrap" style="cursor:pointer;${hasGroupRemovedItems() ? '' : 'display:none;'}" title="勾选后将把本次删除的群记忆记为错误声明并写入防复活墓碑">
                <input type="checkbox" id="mem-grp-retract-cb" ${groupRetractFalseClaim ? 'checked' : ''} /> 标为错误声明并写入墓碑
              </label>
            </div>
            <div class="row-sm">
              <button type="button" class="btn btn-ghost btn-sm" id="mem-grp-revert">放弃</button>
              <button type="button" class="btn btn-primary btn-sm" id="mem-grp-save" ${saving ? 'disabled' : ''}>保存 (${saveShortcutLabel()})</button>
            </div>
          </div>
        </div>
      </div>
    `;

    pane.querySelector('#mem-grp-summary')?.addEventListener('input', (e) => {
      groupDraft.summary = e.target.value;
      updateStickyVisibility(pane, isGroupDirty(), countGroupDirtyChanges(), 'group');
    });
    pane.querySelectorAll('[data-mscope="group"]').forEach((inp) => {
      const ev = inp.tagName === 'SELECT' ? 'change' : 'input';
      inp.addEventListener(ev, () => {
        const item = groupDraft.items[Number(inp.dataset.midx)];
        if (!item) return;
        item[inp.dataset.mfield] = inp.dataset.mfield === 'importance' ? Number(inp.value || 3) : inp.value;
        updateStickyVisibility(pane, isGroupDirty(), countGroupDirtyChanges(), 'group');
      });
    });
    pane.querySelectorAll('[data-toggle-meta]').forEach((b) => {
      b.addEventListener('click', () => {
        const k = b.dataset.toggleMeta;
        if (expandedMeta.has(k)) expandedMeta.delete(k);
        else expandedMeta.add(k);
        renderGroupDetailPane();
      });
    });
    pane.querySelectorAll('[data-del-item]').forEach((b) => {
      b.addEventListener('click', () => {
        const idx = Number(b.dataset.delIdx);
        const mk = b.dataset.delItem || '';
        if (Number.isInteger(idx) && idx >= 0) groupDraft.items.splice(idx, 1);
        if (mk) expandedMeta.delete(mk);
        if (!hasGroupRemovedItems()) groupRetractFalseClaim = false;
        renderGroupDetailPane();
      });
    });
    pane.querySelector('[data-add-item="group:items"]')?.addEventListener('click', () => {
      groupDraft.items.push({
        id: '',
        _clientId: nextClientItemId(),
        text: '',
        category: '事件',
        kind: 'group_event',
        fact_key: '',
        importance: 3,
        proof_count: 1,
        occurred_at: '',
        disclosure_policy: 'normal',
      });
      renderGroupDetailPane();
    });
    // Window summaries: fix or drop a wrong one (e.g. after a group member corrects it)
    pane.querySelectorAll('[data-handoff-edit]').forEach((b) => {
      b.addEventListener('click', () => {
        const card = b.closest('[data-handoff-card]');
        if (!card) return;
        card.querySelector('[data-handoff-view]').hidden = true;
        card.querySelector('[data-handoff-form]').hidden = false;
      });
    });
    pane.querySelectorAll('[data-handoff-cancel]').forEach((b) => {
      b.addEventListener('click', () => {
        const card = b.closest('[data-handoff-card]');
        if (!card) return;
        card.querySelector('[data-handoff-view]').hidden = false;
        card.querySelector('[data-handoff-form]').hidden = true;
      });
    });
    pane.querySelectorAll('[data-handoff-save]').forEach((b) => {
      b.addEventListener('click', async () => {
        const gid = selectedGid;
        const seq = groupLoadSeq;
        const card = b.closest('[data-handoff-card]');
        if (!card) return;
        const summary = card.querySelector('[data-handoff-summary]').value.trim();
        const openThreads = card.querySelector('[data-handoff-threads]').value.trim();
        if (!summary && !openThreads) {
          showToast('摘要和未完话题不能都为空；要去掉请点删除', 'error');
          return;
        }
        b.disabled = true;
        try {
          await apiPut(`/api/memories/handoffs/${encodeURIComponent(b.dataset.handoffSave)}`, {
            summary,
            open_threads: openThreads,
          });
          showToast('已更新交接摘要', 'success');
          if (seq !== groupLoadSeq || gid !== selectedGid) return;
          const h = (groupDetail.handoffs || []).find((x) => x.window_id === b.dataset.handoffSave);
          if (h) { h.summary = summary; h.open_threads = openThreads; }
          const view = card.querySelector('[data-handoff-view]');
          view.innerHTML = `<div>${escapeHtml(summary)}</div>${openThreads ? `<div class="text-amber">未完待续：${escapeHtml(openThreads)}</div>` : ''}`;
          view.hidden = false;
          card.querySelector('[data-handoff-form]').hidden = true;
          b.disabled = false;
        } catch (err) {
          b.disabled = false;
          showToast(`保存失败: ${err.message}`, 'error');
        }
      });
    });
    pane.querySelectorAll('[data-handoff-del]').forEach((b) => {
      b.addEventListener('click', async () => {
        const gid = selectedGid;
        const seq = groupLoadSeq;
        const ok = await confirmModal({
          title: '删除这条交接摘要？',
          message: '删除后它不会再作为前情提要交给模型。这一步不能撤销（审计日志里留有原文）。',
          confirmText: '删除',
          danger: true,
        });
        if (!ok || destroyed || seq !== groupLoadSeq) return;
        try {
          await apiDelete(`/api/memories/handoffs/${encodeURIComponent(b.dataset.handoffDel)}`);
          showToast('已删除交接摘要', 'success');
          if (seq !== groupLoadSeq || gid !== selectedGid) return;
          groupDetail.handoffs = (groupDetail.handoffs || []).filter((x) => x.window_id !== b.dataset.handoffDel);
          b.closest('[data-handoff-card]')?.remove();
        } catch (err) {
          showToast(`删除失败: ${err.message}`, 'error');
        }
      });
    });
    pane.querySelectorAll('[data-restore-gitem]').forEach((b) => {
      b.addEventListener('click', async () => {
        const gid = selectedGid;
        const seq = groupLoadSeq;
        const dirty = isGroupDirty();
        const st = String(b.dataset.restoreStatus || '').trim().toLowerCase();
        let clearTombstone = false;
        if (st === 'retracted') {
          const okTomb = await confirmModal({
            title: '恢复已撤回的错误声明群记忆？',
            message: '该记忆曾作为错误声明被撤回并写入防复活墓碑。恢复将同时清除对应的墓碑记录，是否确认继续？',
            confirmText: '清除墓碑并恢复',
            danger: true,
          });
          if (!okTomb || destroyed || saving || seq !== groupLoadSeq) return;
          clearTombstone = true;
        } else if (dirty) {
          const ok = await confirmModal({
            title: '恢复将重新加载群记忆',
            message: '当前有未保存草稿，是否放弃并恢复该群记忆条目？',
            confirmText: '继续',
            danger: true,
          });
          if (!ok || destroyed || saving || seq !== groupLoadSeq) return;
        }
        try {
          await apiPost(`/api/memories/items/${encodeURIComponent(b.dataset.restoreGitem)}/restore`, {
            clear_tombstone: clearTombstone,
          });
          showToast(clearTombstone ? '已清除墓碑并恢复群记忆条目' : '已恢复群记忆条目', 'success');
          if (seq === groupLoadSeq) await selectGroupMemory(gid, { discardDraft: dirty });
        } catch (err) {
          showToast(`恢复失败: ${err.message}`, 'error');
        }
      });
    });
    pane.querySelector('#mem-grp-retract-cb')?.addEventListener('change', (e) => {
      groupRetractFalseClaim = Boolean(e.target.checked);
    });
    pane.querySelector('#mem-grp-revert')?.addEventListener('click', () => {
      groupDraft = deepClone(baseGroupDraft);
      groupRetractFalseClaim = false;
      renderGroupDetailPane();
    });
    pane.querySelector('#mem-grp-save')?.addEventListener('click', saveGroupMemory);
  }

  async function saveGroupMemory() {
    if (saving || loadingGroup || String(groupDetail?.group_id) !== selectedGid || !isGroupDirty()) return;
    const targetGid = selectedGid;
    const pane = container.querySelector('#mem-grp-detail');
    saving = true;
    if (pane) pane.inert = true;
    try {
      const det = await apiPut(`/api/memories/groups/${encodeURIComponent(targetGid)}`, {
        summary: groupDraft.summary,
        items: stripItemClientFields(groupDraft.items),
        retract_false_claim: Boolean(groupRetractFalseClaim && hasGroupRemovedItems()),
        loaded_at: groupLoadedAt,
        revision: groupDetail.revision,
      });
      if (destroyed) return;
      if (selectedGid === targetGid) {
        groupDetail = det;
        groupLoadedAt = Number(det.loaded_at || Math.floor(Date.now() / 1000));
        const freshDraft = normalizeGroupDraft(det);
        baseGroupDraft = deepClone(freshDraft);
        groupDraft = deepClone(freshDraft);
        groupRetractFalseClaim = false;
      }
      const grpEntry = groupsList.find((g) => String(g.group_id) === String(targetGid));
      if (grpEntry) {
        grpEntry.summary = det.summary || '';
        grpEntry.active_count = Array.isArray(det.items) ? det.items.length : 0;
        grpEntry.last_seen = det.last_seen || grpEntry.last_seen;
      }
      showToast('群共享记忆已保存', 'success');
      renderGroupListItems();
    } catch (err) {
      if (!destroyed) showToast(`保存失败: ${err.message}`, 'error');
    } finally {
      saving = false;
      if (pane) pane.inert = false;
      if (!destroyed) renderGroupDetailPane();
    }
  }

  // ---------- Tab 3: Conflicts ----------
  function renderConflictsTab(body) {
    if (loadingConflicts) {
      body.innerHTML = `<div class="loading-skeleton" style="height:200px;border-radius:12px;"></div>`;
      return;
    }
    if (!conflicts.length) {
      body.innerHTML = `
        <div class="card"><div class="empty-state">
          <div class="empty-state-icon">${createIcon('checkCircle', 22)}</div>
          <div class="empty-state-title">没有待裁决的冲突</div>
          <div class="text-sm">所有群友的记忆条目之间都没有矛盾。</div>
          <button type="button" class="btn btn-secondary btn-sm mt-8" id="mem-recheck-conf">重新检查</button>
        </div></div>
      `;
      body.querySelector('#mem-recheck-conf')?.addEventListener('click', loadConflicts);
      return;
    }

    body.innerHTML = `
      <div class="stack">
        ${conflicts.map((c, idx) => {
          const left = c.item || c.left || c;
          const rightObj = c.partner || c.right || null;
          const right = rightObj || {};
          const leftId = left.id || c.id;
          const rightId = right.id || c.partner_id || '';
          const hasPartner = Boolean(rightObj && rightId);
          return `
            <section class="card">
              <div class="card-header wrap">
                <div class="row-sm wrap">
                  <span class="text-xs text-amber tabular">#${idx + 1}</span>
                  <span class="font-semibold">${escapeHtml(c.owner_name || c.owner_uid || '')}</span>
                  ${c.fact_key ? `<span class="badge badge-sm mono">${escapeHtml(c.fact_key)}</span>` : ''}
                  ${c.reason ? `<span class="text-xs text-muted">${escapeHtml(c.reason)}</span>` : ''}
                </div>
                <div class="row-sm wrap">
                  <button type="button" class="btn btn-secondary btn-xs" data-resolve="keep_this" data-cid="${escapeHtml(leftId)}" data-pid="${escapeHtml(hasPartner ? rightId : '')}">保留左侧</button>
                  <button type="button" class="btn btn-secondary btn-xs" data-resolve="keep_partner" data-cid="${escapeHtml(leftId)}" data-pid="${escapeHtml(hasPartner ? rightId : '')}" ${hasPartner ? '' : 'disabled title="右侧冲突条目已不存在，无法保留右侧"'}>保留右侧</button>
                  <button type="button" class="btn btn-ghost btn-xs" data-resolve="keep_both" data-cid="${escapeHtml(leftId)}" data-pid="${escapeHtml(hasPartner ? rightId : '')}">两者并存</button>
                  <button type="button" class="btn btn-danger btn-xs" data-resolve="archive_both" data-cid="${escapeHtml(leftId)}" data-pid="${escapeHtml(hasPartner ? rightId : '')}">全部归档</button>
                </div>
              </div>
              <div class="card-body mem-conflict-grid">
                <div class="mem-conflict-side">
                  <div class="text-xs text-muted mb-8">左侧 · 当前条目</div>
                  <div class="text-sm">${escapeHtml(left.text || '')}</div>
                </div>
                <div class="mem-conflict-side">
                  <div class="text-xs text-muted mb-8">右侧 · 冲突条目</div>
                  <div class="text-sm">${hasPartner ? escapeHtml(right.text || '') : '<span class="text-muted">（原冲突配对条目已删除或不存在）</span>'}</div>
                </div>
              </div>
            </section>
          `;
        }).join('')}
      </div>
    `;

    body.querySelectorAll('[data-resolve]').forEach((b) => {
      b.addEventListener('click', async () => {
        if (b.disabled) return;
        const action = b.dataset.resolve;
        const pid = String(b.dataset.pid || '').trim();
        if (action === 'keep_partner' && !pid) return;
        try {
          await apiPost(`/api/memories/conflicts/${encodeURIComponent(b.dataset.cid)}/resolve`, {
            action,
            partner_id: pid,
          });
          showToast('冲突已裁决', 'success');
          await Promise.all([loadConflicts(), loadUsersList({ keepSelection: true })]);
          ctx.refreshGlobalStatus?.({ silent: true });
        } catch (err) {
          showToast(`裁决失败: ${err.message}`, 'error');
        }
      });
    });
  }

  // ---------- Tab 4: DLQ ----------
  function renderDlqTab(body) {
    if (loadingDlq) {
      body.innerHTML = `<div class="loading-skeleton" style="height:200px;border-radius:12px;"></div>`;
      return;
    }
    if (!dlqItems.length) {
      body.innerHTML = `
        <div class="card"><div class="empty-state">
          <div class="empty-state-icon">${createIcon('checkCircle', 22)}</div>
          <div class="empty-state-title">死信队列为空</div>
          <div class="text-sm text-muted">没有被隔离的异常待整理消息。</div>
          <button type="button" class="btn btn-secondary btn-sm mt-8" id="mem-reload-dlq">刷新</button>
        </div></div>
      `;
      body.querySelector('#mem-reload-dlq')?.addEventListener('click', loadDlq);
      return;
    }
    body.innerHTML = `
      <div class="card">
        <div class="card-header row-between">
          <h3 class="card-title">死信隔离消息 (${dlqTotal})</h3>
          <button type="button" class="btn btn-ghost btn-xs" id="mem-reload-dlq">${createIcon('refresh', 12)} 刷新</button>
        </div>
        <div class="card-body stack-sm">
          ${dlqItems.map((it) => `
            <div class="row-between wrap" style="padding:10px 12px;border-radius:8px;background:var(--bg-elevated);gap:10px;">
              <div class="flex-1 stack-xs" style="min-width:220px;">
                <div class="row-sm wrap text-xs text-muted">
                  <span class="mono">#${escapeHtml(String(it.id))}</span>
                  <span class="badge badge-sm badge-muted">${escapeHtml(it.chat_key || '')}</span>
                  <span>${escapeHtml(it.sender_name || it.sender_uid || it.role || '')}</span>
                  <span class="mono">${escapeHtml(it.time_str || '')}</span>
                  ${it.fail_count ? `<span class="text-amber">失败 ×${escapeHtml(String(it.fail_count))}</span>` : ''}
                </div>
                <div class="text-sm">${escapeHtml(it.text || '')}</div>
                ${it.last_error ? `<div class="text-xs text-danger mono">原因：${escapeHtml(it.last_error)}</div>` : ''}
              </div>
              <div class="row-sm">
                <button type="button" class="btn btn-secondary btn-xs" data-dlq-replay="${escapeHtml(String(it.id))}">重放</button>
                <button type="button" class="btn btn-danger btn-xs" data-dlq-discard="${escapeHtml(String(it.id))}">丢弃</button>
              </div>
            </div>
          `).join('')}
        </div>
      </div>
    `;

    body.querySelector('#mem-reload-dlq')?.addEventListener('click', loadDlq);
    body.querySelectorAll('[data-dlq-replay]').forEach((b) => {
      b.addEventListener('click', async () => {
        const mid = b.dataset.dlqReplay;
        try {
          await apiPost(`/api/memories/dlq/${encodeURIComponent(mid)}/replay`, {});
          showToast(`已重放死信消息 #${mid}`, 'success');
          await Promise.all([loadDlq(), loadUsersList({ keepSelection: true })]);
        } catch (err) {
          showToast(`重放失败: ${err.message}`, 'error');
        }
      });
    });
    body.querySelectorAll('[data-dlq-discard]').forEach((b) => {
      b.addEventListener('click', async () => {
        const mid = b.dataset.dlqDiscard;
        const ok = await confirmModal({
          title: `永久丢弃死信消息 #${mid}？`,
          message: '丢弃后该消息将标记为已跳过，不再参与长期记忆提炼。',
          confirmText: '确认丢弃',
          danger: true,
        });
        if (!ok || destroyed) return;
        try {
          await apiPost(`/api/memories/dlq/${encodeURIComponent(mid)}/discard`, {});
          showToast(`已丢弃死信消息 #${mid}`, 'success');
          await Promise.all([loadDlq(), loadUsersList({ keepSelection: true })]);
        } catch (err) {
          showToast(`丢弃失败: ${err.message}`, 'error');
        }
      });
    });
  }

  // ---------- Tab: Group state (群状态) ----------
  function gsChatInfo() {
    const chats = Array.isArray(gsData?.chats) ? gsData.chats : [];
    return chats.find((c) => c.chat_key === gsChatKey) || null;
  }

  function renderGroupStateTab(body) {
    if (!body) return;
    body.innerHTML = `
      <div class="split-layout split-viewport-with-bar">
        <aside class="list-pane">
          <div class="pane-header">
            <div class="text-xs text-muted">每轮按在场的人从这里现拼一块放进上下文；旁观者复用记忆整理调用写入，每一步都留日志可回滚。</div>
          </div>
          <div class="pane-scroll" id="mem-gs-chats"></div>
        </aside>
        <section class="detail-pane" id="mem-gs-detail"></section>
      </div>
    `;
    renderGroupStateChats();
    renderGroupStateDetail();
  }

  function renderGroupStateChats() {
    const el = container.querySelector('#mem-gs-chats');
    if (!el) return;
    if (!gsData) {
      el.innerHTML = `<div style="padding:12px;"><div class="loading-skeleton" style="height:120px;border-radius:10px;"></div></div>`;
      return;
    }
    const chats = Array.isArray(gsData.chats) ? gsData.chats : [];
    const botPending = gsBots ? ((gsBots.pending_count || 0) + (gsBots.auto_count || 0)) : (listData?.stats?.peer_bot_pending || 0);
    const botListed = gsBots ? (gsBots.listed || []).length : null;
    const botsItem = `
        <button type="button" class="list-item ${gsChatKey === GS_BOTS_KEY ? 'active' : ''}" data-gschat="${GS_BOTS_KEY}">
          <div class="flex-1" style="min-width:0;">
            <div class="row-between">
              <span class="font-semibold truncate">🤖 其他机器人</span>
              <span class="badge badge-sm ${botPending > 0 ? 'badge-amber' : 'badge-muted'}">${botPending > 0 ? `${botPending} 待处理` : (botListed == null ? '名单' : `${botListed} 个`)}</span>
            </div>
            <div class="text-xs text-muted mt-4">旁观者提名，够次数自动加入</div>
          </div>
        </button>`;
    el.innerHTML = botsItem + chats.map((c) => {
      const isSelf = c.chat_key === 'self';
      const extra = (c.archived || 0) + (c.removed || 0);
      return `
        <button type="button" class="list-item ${c.chat_key === gsChatKey ? 'active' : ''}" data-gschat="${escapeHtml(c.chat_key)}">
          <div class="flex-1" style="min-width:0;">
            <div class="row-between">
              <span class="font-semibold truncate">${isSelf ? createIcon('cat', 13) + ' ' : ''}${escapeHtml(c.label || c.chat_key)}</span>
              <span class="badge badge-sm ${isSelf ? 'badge-violet' : 'badge-accent'}">${c.active ?? 0} 条</span>
            </div>
            <div class="row-between text-xs text-muted mt-4">
              <span class="mono">${escapeHtml(isSelf ? '所有群共用' : (c.group_id || c.chat_key))}</span>
              <span>${extra ? `收起/回滚 ${extra}` : ''}${c.last_time ? ` · ${escapeHtml(formatRelativeTime(c.last_time))}` : ''}</span>
            </div>
          </div>
        </button>
      `;
    }).join('');
    el.querySelectorAll('[data-gschat]').forEach((b) => {
      b.addEventListener('click', () => {
        if (gsBusy || b.dataset.gschat === gsChatKey) return;
        gsChatKey = b.dataset.gschat;
        if (gsChatKey === GS_BOTS_KEY) {
          renderGroupStateChats();
          renderGroupStateDetail();
          loadPeerBots();
          return;
        }
        gsBlock = '';
        gsMember = '';
        gsQuery = '';
        gsOps = null;
        loadGroupState();
        if (gsView === 'ops') loadGroupStateOps();
      });
    });
  }

  function gsItemHtml(it) {
    const isSelf = it.block === 'self';
    const active = it.status === 'active';
    const statusBadge = active ? '' : `<span class="badge badge-sm badge-muted">${it.status === 'archived' ? '已收起' : '已回滚'}</span>`;
    const who = it.member_uid
      ? `<span class="font-semibold">${escapeHtml(it.member_name || it.member_uid)}</span><span class="mono">${escapeHtml(it.member_uid)}</span>`
      : '';
    const actions = [];
    if (isSelf) {
      actions.push(`<button type="button" class="btn btn-ghost btn-xs" data-gsact="${it.pinned ? 'unpin' : 'pin'}" data-gsid="${it.id}" title="钉住的自我记忆每周修剪不会删，旁观者也不能改">${it.pinned ? '取消钉住' : '钉住'}</button>`);
    }
    actions.push(active
      ? `<button type="button" class="btn btn-secondary btn-xs" data-gsact="archive" data-gsid="${it.id}" title="收起后不再放进上下文；可在改动日志里回滚">收起</button>`
      : `<button type="button" class="btn btn-secondary btn-xs" data-gsact="restore" data-gsid="${it.id}">恢复</button>`);
    return `
      <div class="row-between wrap" style="padding:10px 12px;border-radius:8px;background:var(--bg-elevated);gap:10px;${active ? '' : 'opacity:.7;'}">
        <div class="flex-1 stack-xs" style="min-width:220px;">
          <div class="row-sm wrap text-xs text-muted">
            <span class="mono">S#${escapeHtml(String(it.id))}</span>
            ${gsChatKey === 'self' ? '' : `<span class="badge badge-sm ${it.block === 'claim' ? 'badge-amber' : 'badge-muted'}">${escapeHtml(it.block_label || it.block)}</span>`}
            ${who}
            ${it.kind ? `<span class="badge badge-sm badge-outline">${escapeHtml((isSelf && GS_SELF_KINDS[it.kind]) || it.kind)}</span>` : ''}
            ${it.sensitive ? '<span class="badge badge-sm badge-danger" title="敏感自述：只在本人说话时带">敏感</span>' : ''}
            ${it.pinned ? '<span class="badge badge-sm badge-violet">已钉住</span>' : ''}
            ${it.seen > 1 ? `<span title="旁观者又看到同样的话">×${escapeHtml(String(it.seen))}</span>` : ''}
            ${statusBadge}
            <span class="mono">${escapeHtml(it.time_str || '')}</span>
          </div>
          <div class="text-sm">${escapeHtml(it.text || '')}</div>
          ${it.quote ? `<div class="text-xs text-muted">原话：「${escapeHtml(it.quote)}」${it.msg_id ? ` <span class="mono">#${escapeHtml(it.msg_id)}</span>` : ''}${isSelf && it.source_chat ? ` <span class="mono">${escapeHtml(it.source_chat)}</span>` : ''}</div>` : ''}
        </div>
        <div class="row-sm">${actions.join('')}</div>
      </div>
    `;
  }

  function gsOpLine(o) {
    const label = GS_OP_LABELS[o.op] || o.op;
    const tone = o.op === 'reject' ? 'badge-amber' : (o.op === 'add' ? 'badge-success' : 'badge-muted');
    let detail = '';
    if (o.op === 'reject') {
      const span = o.after?.evidence?.span || '';
      detail = `${escapeHtml(o.reason_label || o.reason || '')}${o.text ? `：${escapeHtml(o.text)}` : ''}${span ? ` <span class="text-muted">（引用「${escapeHtml(span)}」）</span>` : ''}`;
    } else if (o.op === 'undo') {
      detail = `回滚了 ${escapeHtml(String(o.after?.ops ?? ''))} 步${o.after?.batch ? ` <span class="mono">${escapeHtml(o.after.batch)}</span>` : ''}`;
    } else if (String(o.op || '').startsWith('bot_')) {
      const who = o.member_uid ? `${escapeHtml(o.member_name || o.member_uid)} <span class="mono">${escapeHtml(o.member_uid)}</span>` : '';
      const why = o.reason_label || o.reason || '';
      detail = `${who}${o.text ? `：${escapeHtml(o.text)}` : ''}${o.actor === 'auto' ? ' <span class="text-muted">（自动）</span>' : ''}${why ? ` <span class="text-muted">${escapeHtml(why)}</span>` : ''}`;
    } else if (o.op === 'prune_report') {
      detail = `留下 ${escapeHtml(String(o.after?.kept ?? 0))} 条，收起 ${escapeHtml(String(o.after?.removed ?? 0))} 条`;
    } else {
      const who = o.member_uid ? `${escapeHtml(o.member_name || o.member_uid)} · ` : '';
      detail = `${who}${escapeHtml(o.text || '')}`;
      if (o.op === 'update' && o.before?.text && o.before.text !== o.text) {
        detail += ` <span class="text-muted">（原来：${escapeHtml(o.before.text)}）</span>`;
      }
    }
    return `
      <div class="row-sm text-xs" style="align-items:flex-start;gap:8px;${o.undone ? 'opacity:.55;text-decoration:line-through;' : ''}">
        <span class="badge badge-sm ${tone}" style="flex-shrink:0;">${escapeHtml(label)}</span>
        ${o.block_label && o.op !== 'undo' && o.op !== 'prune_report' ? `<span class="text-muted" style="flex-shrink:0;">${escapeHtml(o.block_label)}</span>` : ''}
        ${o.item_id ? `<span class="mono text-muted" style="flex-shrink:0;">S#${escapeHtml(String(o.item_id))}</span>` : ''}
        <span class="flex-1" style="min-width:0;">${detail}</span>
      </div>
    `;
  }

  function gsOpsHtml() {
    if (gsOpsLoading && !gsOps) return `<div class="loading-skeleton" style="height:180px;border-radius:10px;"></div>`;
    const batches = Array.isArray(gsOps?.batches) ? gsOps.batches : [];
    if (!batches.length) {
      return `<div class="empty-state"><div class="text-sm text-muted">这里还没有改动记录</div></div>`;
    }
    return batches.map((b) => {
      const c = b.counts || {};
      const chips = Object.keys(c).filter((k) => k !== 'prune_report')
        .map((k) => `<span class="badge badge-sm ${k === 'reject' ? 'badge-amber' : 'badge-muted'}">${escapeHtml(GS_OP_LABELS[k] || k)} ${c[k]}</span>`).join('');
      const onlyRejects = Object.keys(c).length === 1 && c.reject;
      return `
        <details class="card accordion-card" ${onlyRejects ? '' : 'open'}>
          <summary>
            <div class="flex-1 stack-xs" style="min-width:0;">
              <div class="row-sm wrap">
                <span class="font-semibold">${escapeHtml(GS_SOURCE_LABELS[b.source] || b.source)}</span>
                <span class="text-xs text-muted mono">${escapeHtml(b.time_str || '')}</span>
                ${chips}
              </div>
              <div class="text-xs text-muted mono truncate">${escapeHtml(b.batch)}</div>
            </div>
            ${b.undoable > 0
              ? `<button type="button" class="btn btn-secondary btn-xs" data-gsundo="${escapeHtml(b.batch)}" title="把这一批新增的撤掉、更新的改回去、收起的放回来">${createIcon('rotateCcw', 12)} 回滚这一批</button>`
              : '<span class="text-xs text-muted">无可回滚</span>'}
            <span class="accordion-chevron">${createIcon('chevronDown', 15)}</span>
          </summary>
          <div class="stack-sm" style="padding:4px 16px 14px;">${(b.ops || []).map(gsOpLine).join('')}</div>
        </details>
      `;
    }).join('');
  }

  function renderGroupStateDetail() {
    const pane = container.querySelector('#mem-gs-detail');
    if (!pane) return;
    if (gsChatKey === GS_BOTS_KEY) {
      renderPeerBotsDetail(pane);
      return;
    }
    if (!gsData) {
      pane.innerHTML = `<div style="padding:18px;"><div class="loading-skeleton" style="height:220px;border-radius:10px;"></div></div>`;
      return;
    }
    const info = gsChatInfo();
    const isSelf = gsChatKey === 'self';
    const counts = gsData.counts || {};
    const total = Object.values(counts).reduce((a, b) => a + Number(b || 0), 0);
    const items = Array.isArray(gsData.items) ? gsData.items : [];
    const members = Array.isArray(gsData.members) ? gsData.members : [];

    const warnings = [];
    if (gsData.block_enabled === false) warnings.push('每轮拼入群状态已关闭（GROUP_STATE_BLOCK_ENABLED=0），这里的内容不会带给模型。');
    if (gsData.curator_enabled === false) warnings.push('后台旁观者已关闭（GROUP_STATE_CURATOR=0），不会再写入新条目。');
    if (isSelf && gsData.weekly_prune === false) warnings.push('每周修剪自我记忆已关闭（SELF_MEMORY_WEEKLY_PRUNE=0）。');
    const warnHtml = warnings.length ? `
      <div class="alert-banner alert-warning">
        <span class="text-sm">${warnings.map(escapeHtml).join('<br>')}</span>
        <button type="button" class="btn btn-secondary btn-sm" id="mem-gs-goto-cfg">去设置</button>
      </div>` : '';

    const blockTabs = isSelf ? '' : `
      <div class="tabs">
        <button type="button" class="tab-btn ${gsBlock === '' ? 'active' : ''}" data-gsblock="">全部 (${total})</button>
        ${GS_BLOCKS.map((b) => `<button type="button" class="tab-btn ${gsBlock === b.id ? 'active' : ''}" data-gsblock="${b.id}" title="${escapeHtml(b.hint)}">${escapeHtml(b.label)} (${counts[b.id] || 0})</button>`).join('')}
      </div>`;

    const memberSel = isSelf || !members.length ? '' : `
      <select class="select select-sm" id="mem-gs-member" style="max-width:200px;">
        <option value="">全部成员</option>
        ${members.map((m) => `<option value="${escapeHtml(m.uid)}" ${m.uid === gsMember ? 'selected' : ''}>${escapeHtml(m.name || m.uid)} (${m.count})</option>`).join('')}
      </select>`;

    const memberUndo = !isSelf && gsMember ? `
      <div class="alert-banner">
        <span class="text-sm text-secondary">有人带偏了旁观者？可以一次撤掉旁观者写的关于 TA 的新增条目。</span>
        <div class="row-sm">
          <select class="select select-sm" id="mem-gs-undo-days" style="width:110px;">
            <option value="1">最近 24 小时</option>
            <option value="7">最近 7 天</option>
            <option value="0">全部</option>
          </select>
          <button type="button" class="btn btn-danger btn-sm" id="mem-gs-undo-member" ${gsBusy ? 'disabled' : ''}>撤销 TA 的条目</button>
        </div>
      </div>` : '';

    const selfCore = isSelf ? `
      <div class="card">
        <div class="card-header row-between">
          <h3 class="card-title">只读部分（来自配置，群里任何人改不了）</h3>
          <button type="button" class="btn btn-ghost btn-xs" id="mem-gs-goto-identity">改主人 / 补充设定 →</button>
        </div>
        <div class="card-body"><pre class="mono text-xs" style="white-space:pre-wrap;margin:0;">${escapeHtml(gsData.self_core || '')}</pre></div>
      </div>
      <div class="card">
        <div class="card-header row-between">
          <h3 class="card-title">每轮实际带上的可追加部分</h3>
          <button type="button" class="btn btn-secondary btn-xs" id="mem-gs-prune" ${gsBusy ? 'disabled' : ''} title="和每周凌晨的修剪一样：钉住的保留，其余按出现次数和新旧压回 4000 字内">${createIcon('archive', 12)} 立即修剪</button>
        </div>
        <div class="card-body"><pre class="mono text-xs" style="white-space:pre-wrap;margin:0;">${escapeHtml(gsData.self_notes_rendered || '（暂无）')}</pre></div>
      </div>` : '';

    const itemsHtml = gsLoading && !items.length
      ? `<div class="loading-skeleton" style="height:160px;border-radius:10px;"></div>`
      : (items.length
        ? items.map(gsItemHtml).join('')
        : `<div class="empty-state"><div class="text-sm text-muted">${gsQuery || gsMember || gsBlock ? '没有符合条件的条目' : (gsStatus === 'active' ? '还没有生效中的条目' : '没有这个状态的条目')}</div></div>`);

    pane.innerHTML = `
      <div class="pane-header">
        <div class="row-between wrap" style="gap:8px;">
          <div>
            <span class="font-semibold">${escapeHtml(info?.label || gsChatKey)}</span>
            <span class="mono text-xs text-muted" style="margin-left:8px;">${escapeHtml(gsChatKey)}</span>
          </div>
          <div class="row-sm">
            <div class="tabs">
              <button type="button" class="tab-btn ${gsView === 'items' ? 'active' : ''}" data-gsview="items">条目</button>
              <button type="button" class="tab-btn ${gsView === 'ops' ? 'active' : ''}" data-gsview="ops">改动日志</button>
            </div>
            <button type="button" class="btn btn-ghost btn-xs" id="mem-gs-reload">${createIcon('refresh', 12)} 刷新</button>
          </div>
        </div>
      </div>
      <div class="pane-scroll stack" style="padding:12px 14px;">
        ${warnHtml}
        ${gsView === 'ops' ? `
          <div class="text-xs text-muted">旁观者每整理一批记一条；被闸门拦下的（转述、指令、想改身份、引用不是原话…）也在这里，只看不写。</div>
          ${gsOpsHtml()}
        ` : `
          ${selfCore}
          ${blockTabs}
          <div class="row-sm wrap">
            <div class="search-box flex-1" style="min-width:180px;">
              <span class="search-icon">${createIcon('search', 13)}</span>
              <input type="text" id="mem-gs-search" value="${escapeHtml(gsQuery)}" placeholder="搜内容、原话或群友名..." autocomplete="off" />
            </div>
            ${memberSel}
            <select class="select select-sm" id="mem-gs-status" style="width:110px;">
              ${GS_STATUS_OPTIONS.map((o) => `<option value="${o.value}" ${o.value === gsStatus ? 'selected' : ''}>${o.label}</option>`).join('')}
            </select>
          </div>
          ${memberUndo}
          <div class="stack-sm">${itemsHtml}</div>
        `}
      </div>
    `;
    bindGroupStateDetail(pane);
  }

  function bindGroupStateDetail(pane) {
    pane.querySelector('#mem-gs-goto-cfg')?.addEventListener('click', () => ctx.navigate('settings', { tab: 'memory_cfg' }));
    pane.querySelector('#mem-gs-goto-identity')?.addEventListener('click', () => ctx.navigate('settings', { tab: 'system' }));
    pane.querySelector('#mem-gs-reload')?.addEventListener('click', () => {
      loadGroupState();
      if (gsView === 'ops') loadGroupStateOps();
    });
    pane.querySelectorAll('[data-gsview]').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.gsview === gsView) return;
        gsView = b.dataset.gsview;
        renderGroupStateDetail();
        if (gsView === 'ops' && !gsOps) loadGroupStateOps();
      });
    });
    pane.querySelectorAll('[data-gsblock]').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.gsblock === gsBlock) return;
        gsBlock = b.dataset.gsblock;
        loadGroupState();
      });
    });
    pane.querySelector('#mem-gs-status')?.addEventListener('change', (e) => {
      gsStatus = e.target.value;
      loadGroupState();
    });
    pane.querySelector('#mem-gs-member')?.addEventListener('change', (e) => {
      gsMember = e.target.value;
      loadGroupState();
    });
    pane.querySelector('#mem-gs-search')?.addEventListener('input', (e) => {
      gsQuery = e.target.value;
      if (gsSearchDebounce) clearTimeout(gsSearchDebounce);
      gsSearchDebounce = setTimeout(() => {
        gsSearchDebounce = null;
        loadGroupState({ keepFocus: true });
      }, 300);
    });
    pane.querySelectorAll('[data-gsact]').forEach((b) => {
      b.addEventListener('click', async () => {
        if (gsBusy) return;
        const act = b.dataset.gsact;
        const id = b.dataset.gsid;
        gsBusy = `item:${id}`;
        b.disabled = true;
        try {
          const res = await apiPost(`/api/memories/gstate/items/${encodeURIComponent(id)}`, { action: act });
          const msg = { archive: '已收起', restore: '已恢复', pin: '已钉住', unpin: '已取消钉住' }[act] || '已更新';
          showToast(`S#${id} ${msg}${act === 'archive' ? '（改动日志里可回滚）' : ''}`, res?.changed === false ? 'info' : 'success');
        } catch (err) {
          showToast(`操作失败：${err.message}`, 'error');
        } finally {
          gsBusy = '';
          gsOps = null;
          if (!destroyed) await Promise.all([loadGroupState(), loadUsersList({ keepSelection: true })]);
        }
      });
    });
    pane.querySelectorAll('[data-gsundo]').forEach((b) => {
      b.addEventListener('click', async (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (gsBusy) return;
        const batch = b.dataset.gsundo;
        const ok = await confirmModal({
          title: '回滚这一批改动？',
          message: `批次 ${batch}：这一批新增的条目会被撤掉、更新的改回原样、收起的重新放回。回滚本身也会记进日志。`,
          confirmText: '回滚',
          danger: true,
        });
        if (!ok || destroyed) return;
        gsBusy = 'undo';
        try {
          const res = await apiPost('/api/memories/gstate/undo', { batch });
          showToast(`已回滚 ${res?.undone ?? 0} 步`, 'success');
        } catch (err) {
          showToast(`回滚失败：${err.message}`, 'error');
        } finally {
          gsBusy = '';
          if (!destroyed) await Promise.all([loadGroupState(), loadGroupStateOps(), loadUsersList({ keepSelection: true })]);
        }
      });
    });
    pane.querySelector('#mem-gs-undo-member')?.addEventListener('click', async () => {
      if (gsBusy || !gsMember) return;
      const days = Number(pane.querySelector('#mem-gs-undo-days')?.value || 0);
      const m = (gsData?.members || []).find((x) => x.uid === gsMember);
      const span = days === 1 ? '最近 24 小时' : (days === 7 ? '最近 7 天' : '全部');
      const ok = await confirmModal({
        title: `撤销关于 ${m?.name || gsMember} 的条目？`,
        message: `会撤掉旁观者在本群${span}里新增的、关于 QQ ${gsMember} 的所有条目（成员卡、未完的事、说法）。之后在“已回滚”里还能单条恢复。`,
        confirmText: '撤销',
        danger: true,
      });
      if (!ok || destroyed) return;
      gsBusy = 'member';
      try {
        const res = await apiPost('/api/memories/gstate/undo-member', { chat_key: gsChatKey, member_uid: gsMember, since_days: days });
        showToast(res?.undone ? `已撤销 ${res.undone} 条` : '这段时间里没有可撤销的条目', res?.undone ? 'success' : 'info');
      } catch (err) {
        showToast(`撤销失败：${err.message}`, 'error');
      } finally {
        gsBusy = '';
        gsOps = null;
        if (!destroyed) await Promise.all([loadGroupState(), loadUsersList({ keepSelection: true })]);
      }
    });
    pane.querySelector('#mem-gs-prune')?.addEventListener('click', async () => {
      if (gsBusy) return;
      const ok = await confirmModal({
        title: '立即修剪自我记忆？',
        message: '和每周凌晨的修剪一样：钉住的保留，其余按出现次数和新旧压回 4000 字内，多出来的收进归档。可在改动日志里回滚；这次之后每周修剪会从现在重新计时。',
        confirmText: '修剪',
      });
      if (!ok || destroyed) return;
      gsBusy = 'prune';
      try {
        const res = await apiPost('/api/memories/gstate/prune-self', {});
        const removed = Array.isArray(res?.removed) ? res.removed.length : 0;
        showToast(removed ? `修剪完成：留下 ${(res.kept || []).length} 条，收起 ${removed} 条` : '不用修剪：都在 4000 字以内', removed ? 'success' : 'info');
      } catch (err) {
        showToast(`修剪失败：${err.message}`, 'error');
      } finally {
        gsBusy = '';
        gsOps = null;
        if (!destroyed) await loadGroupState();
      }
    });
  }

  async function loadGroupState({ keepFocus = false } = {}) {
    const seq = ++gsSeq;
    gsLoading = true;
    if (topTab === 'gstate' && !keepFocus) renderGroupStateDetail();
    try {
      const onBots = gsChatKey === GS_BOTS_KEY;
      const qs = new URLSearchParams({
        chat_key: onBots ? '' : gsChatKey,
        block: gsChatKey === 'self' || onBots ? '' : gsBlock,
        status: gsStatus,
        member_uid: gsChatKey === 'self' ? '' : gsMember,
        q: gsQuery,
      });
      const data = await apiGet(`/api/memories/gstate?${qs.toString()}`);
      if (destroyed || seq !== gsSeq) return;
      gsData = data;
      if (gsChatKey !== GS_BOTS_KEY) gsChatKey = String(data?.chat_key || gsChatKey || 'self');
      if (gsMember && !(data?.members || []).some((m) => m.uid === gsMember) && !(data?.items || []).length) gsMember = '';
    } catch (err) {
      if (!destroyed && seq === gsSeq) showToast(`加载群状态失败：${err.message}`, 'error');
    } finally {
      if (seq === gsSeq) {
        gsLoading = false;
        if (!destroyed && topTab === 'gstate') {
          const focused = keepFocus && document.activeElement?.id === 'mem-gs-search';
          const caret = focused ? document.activeElement.selectionStart : null;
          if (!container.querySelector('#mem-gs-detail')) renderGroupStateTab(container.querySelector('#mem-body'));
          renderGroupStateChats();
          renderGroupStateDetail();
          if (focused) {
            const inp = container.querySelector('#mem-gs-search');
            if (inp) {
              inp.focus();
              if (caret != null) inp.setSelectionRange(caret, caret);
            }
          }
        }
      }
    }
  }

  function peerBotRow(c) {
    const statusBadge = c.auto && c.status === 'accepted'
      ? '<span class="badge badge-sm badge-amber" title="被提名够次数自动加入的，你还没看过">自动加入</span>'
      : ({
        pending: '<span class="badge badge-sm badge-amber">待确认</span>',
        accepted: '<span class="badge badge-sm badge-accent">已确认</span>',
        rejected: '<span class="badge badge-sm badge-muted">不是机器人</span>',
      }[c.status] || '');
    const autoAfter = Number(gsBots?.auto_after || 0);
    const source = c.self_said
      ? 'TA 自己说的'
      : (c.said_by ? `${escapeHtml(c.said_by_name || c.said_by)} 说的` : '');
    const actions = [];
    if (c.auto && c.status === 'accepted') {
      actions.push(`<button type="button" class="btn btn-primary btn-xs" data-botact="accept" data-botuid="${escapeHtml(c.uid)}" title="确认自动加入没错，之后不再提醒">没问题</button>`);
    } else if (c.status !== 'accepted' || !c.in_list) {
      actions.push(`<button type="button" class="btn btn-primary btn-xs" data-botact="accept" data-botuid="${escapeHtml(c.uid)}" title="加入「群里其他机器人 QQ」：它的话照常看得到并标〔机器人〕，但不算在叫哈基米，也不进记忆">是机器人</button>`);
    }
    if (c.status !== 'rejected') {
      actions.push(`<button type="button" class="btn btn-secondary btn-xs" data-botact="reject" data-botuid="${escapeHtml(c.uid)}" title="标成真人：从名单移除，旁观者再提名也不会再提醒">不是机器人</button>`);
    }
    if (c.status !== 'pending') {
      actions.push(`<button type="button" class="btn btn-ghost btn-xs" data-botact="reset" data-botuid="${escapeHtml(c.uid)}" title="撤回决定，回到待确认（也会从名单移除）">撤回</button>`);
    }
    return `
      <div class="row-between wrap" style="padding:10px 12px;border-radius:8px;background:var(--bg-elevated);gap:10px;${c.status === 'rejected' ? 'opacity:.7;' : ''}">
        <div class="flex-1 stack-xs" style="min-width:220px;">
          <div class="row-sm wrap text-xs text-muted">
            <span class="font-semibold">${escapeHtml(c.name || c.uid)}</span>
            <span class="mono">${escapeHtml(c.uid)}</span>
            ${statusBadge}
            ${c.in_list ? '<span class="badge badge-sm badge-violet">在名单里</span>' : ''}
            ${c.chat_label ? `<span>${escapeHtml(c.chat_label)}</span>` : ''}
            ${c.status === 'pending' && !c.decided_by && autoAfter > 0
              ? `<span title="每批整理最多算一次">提名 ${escapeHtml(String(c.seen))}/${autoAfter} 次自动加入</span>`
              : (c.seen > 1 ? `<span title="旁观者在不同窗口里又提名了它">提名 ×${escapeHtml(String(c.seen))}</span>` : '')}
          </div>
          ${c.reason ? `<div class="text-sm">${escapeHtml(c.reason)}</div>` : ''}
          ${c.quote ? `<div class="text-xs text-secondary">“${escapeHtml(c.quote)}”${source ? `〔${source}${c.msg_id ? ` #${escapeHtml(c.msg_id)}` : ''}〕` : ''}</div>` : ''}
        </div>
        <div class="row-sm">${actions.join('')}</div>
      </div>`;
  }

  function renderPeerBotsDetail(pane) {
    if (!gsBots) {
      pane.innerHTML = `<div style="padding:18px;"><div class="loading-skeleton" style="height:220px;border-radius:10px;"></div></div>`;
      return;
    }
    const cands = Array.isArray(gsBots.candidates) ? gsBots.candidates : [];
    const pending = cands.filter((c) => c.status === 'pending' && !c.in_list);
    const autoAdded = cands.filter((c) => c.auto && c.status === 'accepted');
    const decided = cands.filter((c) => !(c.status === 'pending' && !c.in_list) && !(c.auto && c.status === 'accepted'));
    const autoAfter = Number(gsBots.auto_after || 0);
    const listed = Array.isArray(gsBots.listed) ? gsBots.listed : [];
    const warnings = [];
    if (gsBots.curator_enabled === false) warnings.push('后台旁观者已关闭（GROUP_STATE_CURATOR=0），不会有新提名。');
    else if (gsBots.nominate_enabled === false) warnings.push('提名其他机器人已关闭（PEER_BOT_NOMINATE=0），不会有新提名。');
    pane.innerHTML = `
      <div class="pane-scroll" style="padding:16px;">
        <div class="stack-md">
          ${warnings.length ? `<div class="alert-banner alert-warning"><span class="text-sm">${warnings.map(escapeHtml).join('<br>')}</span><button type="button" class="btn btn-secondary btn-sm" id="mem-bots-goto-cfg">去设置</button></div>` : ''}
          <div class="text-sm text-secondary">旁观者在整理记忆时，会顺便提名群里别的 AI 机器人（它自称 AI、有人说是自己部署的等），附上原话。${autoAfter > 0
            ? `同一个号被提名满 <b>${autoAfter}</b> 次会自动加入名单（每批整理最多算一次）；没满之前你也可以先点「是机器人」。`
            : '现在不自动加入，你点「是机器人」后才加入名单。'}进了名单的号：它的话照常看得到并标〔机器人〕，但永远不算在叫哈基米，也不进记忆。你处理过的号不会再被自动改，点错了随时可以撤回。</div>
          ${autoAdded.length ? `
          <div class="card">
            <div class="card-header row-between"><h3 class="card-title">自动加入的，看一眼 (${autoAdded.length})</h3><span class="text-xs text-muted">已经生效；不对就点「不是机器人」</span></div>
            <div class="card-body stack-sm">${autoAdded.map(peerBotRow).join('')}</div>
          </div>` : ''}
          <div class="card">
            <div class="card-header row-between"><h3 class="card-title">${autoAfter > 0 ? '提名中' : '待确认'} (${pending.length})</h3>${gsBotsLoading ? '<span class="text-xs text-muted">加载中…</span>' : ''}</div>
            <div class="card-body stack-sm">${pending.length ? pending.map(peerBotRow).join('') : '<div class="text-sm text-muted">暂时没有新的提名</div>'}</div>
          </div>
          <div class="card">
            <div class="card-header row-between">
              <h3 class="card-title">当前名单 PEER_BOT_QQ_IDS (${listed.length})</h3>
              <button type="button" class="btn btn-ghost btn-xs" id="mem-bots-goto-identity">手动编辑 →</button>
            </div>
            <div class="card-body">
              ${listed.length ? `<div class="row-sm wrap">${listed.map((b) => `<span class="badge badge-violet" title="${b.auto ? '被提名够次数自动加入的' : (b.nominated ? '旁观者提名、你确认的' : '手动填的')}">${escapeHtml(b.name || b.uid)} <span class="mono">${escapeHtml(b.uid)}</span></span>`).join('')}</div>` : '<div class="text-sm text-muted">名单是空的</div>'}
            </div>
          </div>
          ${decided.length ? `
          <div class="card">
            <div class="card-header"><h3 class="card-title">已处理 (${decided.length})</h3></div>
            <div class="card-body stack-sm">${decided.map(peerBotRow).join('')}</div>
          </div>` : ''}
        </div>
      </div>`;
    pane.querySelector('#mem-bots-goto-cfg')?.addEventListener('click', () => ctx.navigate('settings', { tab: 'memory_cfg' }));
    pane.querySelector('#mem-bots-goto-identity')?.addEventListener('click', () => ctx.navigate('settings', { tab: 'system' }));
    pane.querySelectorAll('[data-botact]').forEach((b) => {
      b.addEventListener('click', async () => {
        if (gsBusy) return;
        const uid = b.dataset.botuid;
        const act = b.dataset.botact;
        const c = cands.find((x) => x.uid === uid);
        if (act === 'accept' && !(c?.auto && c?.status === 'accepted') && !confirm(`确认把 ${c?.name || uid}（${uid}）标成机器人？\n之后 TA 的话不会再触发哈基米，也不会进记忆。`)) return;
        gsBusy = `bot:${uid}`;
        pane.querySelectorAll('[data-botact]').forEach((x) => { x.disabled = true; });
        try {
          await apiPost(`/api/memories/gstate/bots/${encodeURIComponent(uid)}`, { action: act, name: c?.name || '' });
          const autoOk = act === 'accept' && c?.auto && c?.status === 'accepted';
          showToast(autoOk ? '已确认' : ({ accept: '已加入机器人名单（立即生效）', reject: '已标成真人，已移出名单', reset: '已撤回，移出名单' }[act] || '已更新'), 'success');
        } catch (err) {
          showToast(`操作失败：${err.message}`, 'error');
        } finally {
          gsBusy = '';
          await loadPeerBots();
          loadUsersList({ keepSelection: true });
        }
      });
    });
  }

  async function loadPeerBots() {
    const seq = ++gsBotsSeq;
    gsBotsLoading = true;
    try {
      const data = await apiGet('/api/memories/gstate/bots');
      if (destroyed || seq !== gsBotsSeq) return;
      gsBots = data;
    } catch (err) {
      if (!destroyed && seq === gsBotsSeq) showToast(`加载机器人提名失败：${err.message}`, 'error');
    } finally {
      if (seq === gsBotsSeq) {
        gsBotsLoading = false;
        if (!destroyed && topTab === 'gstate') {
          renderGroupStateChats();
          if (gsChatKey === GS_BOTS_KEY) renderGroupStateDetail();
        }
      }
    }
  }

  async function loadGroupStateOps() {
    const seq = ++gsOpsSeq;
    gsOpsLoading = true;
    if (topTab === 'gstate' && gsView === 'ops') renderGroupStateDetail();
    try {
      const data = await apiGet(`/api/memories/gstate/ops?${new URLSearchParams({ chat_key: gsChatKey, limit: '60' }).toString()}`);
      if (destroyed || seq !== gsOpsSeq) return;
      gsOps = data;
    } catch (err) {
      if (!destroyed && seq === gsOpsSeq) showToast(`加载改动日志失败：${err.message}`, 'error');
    } finally {
      if (seq === gsOpsSeq) {
        gsOpsLoading = false;
        if (!destroyed && topTab === 'gstate' && gsView === 'ops') renderGroupStateDetail();
      }
    }
  }

  // ---------- Tab 5: Tombstones ----------
  function renderTombstonesTab(body) {
    if (loadingTombstones) {
      body.innerHTML = `<div class="loading-skeleton" style="height:200px;border-radius:12px;"></div>`;
      return;
    }
    if (!tombstones.length) {
      body.innerHTML = `
        <div class="card"><div class="empty-state">
          <div class="empty-state-icon">${createIcon('checkCircle', 22)}</div>
          <div class="empty-state-title">暂无防复活墓碑</div>
          <div class="text-sm text-muted">被撤回的错误声明会在此展示，防止后台整理再次写入同类错误事实。</div>
          <button type="button" class="btn btn-secondary btn-sm mt-8" id="mem-reload-tombs">刷新</button>
        </div></div>
      `;
      body.querySelector('#mem-reload-tombs')?.addEventListener('click', loadTombstones);
      return;
    }
    body.innerHTML = `
      <div class="card">
        <div class="card-header row-between">
          <h3 class="card-title">错误声明防复活墓碑 (${tombstonesTotal})</h3>
          <button type="button" class="btn btn-ghost btn-xs" id="mem-reload-tombs">${createIcon('refresh', 12)} 刷新</button>
        </div>
        <div class="card-body stack-sm">
          ${tombstones.map((t) => `
            <div class="row-between wrap" style="padding:10px 12px;border-radius:8px;background:var(--bg-elevated);gap:10px;">
              <div class="flex-1 stack-xs" style="min-width:220px;">
                <div class="row-sm wrap text-xs text-muted">
                  <span class="mono">#${escapeHtml(String(t.id))}</span>
                  <span class="badge badge-sm badge-muted">${escapeHtml(t.scope || '')}</span>
                  ${t.owner_uid ? `<span class="mono">QQ ${escapeHtml(t.owner_uid)}</span>` : ''}
                  ${t.fact_key ? `<span class="badge badge-sm mono">${escapeHtml(t.fact_key)}</span>` : ''}
                  <span class="mono">${escapeHtml(t.retracted_at || t.created_at || '')}</span>
                </div>
                <div class="text-sm">${escapeHtml(t.normalized_text || '')}</div>
                ${t.reason ? `<div class="text-xs text-muted">原因：${escapeHtml(t.reason)}</div>` : ''}
              </div>
              <button type="button" class="btn btn-danger btn-xs" data-del-tomb="${escapeHtml(String(t.id))}">移除墓碑</button>
            </div>
          `).join('')}
        </div>
      </div>
    `;

    body.querySelector('#mem-reload-tombs')?.addEventListener('click', loadTombstones);
    body.querySelectorAll('[data-del-tomb]').forEach((b) => {
      b.addEventListener('click', async () => {
        const tid = b.dataset.delTomb;
        const ok = await confirmModal({
          title: `移除防复活墓碑 #${tid}？`,
          message: '移除后，后续对话中若再次明确提到相关事实将允许重新学习入库。',
          confirmText: '确认移除',
          danger: true,
        });
        if (!ok || destroyed) return;
        try {
          await apiDelete(`/api/memories/tombstones/${encodeURIComponent(tid)}`);
          showToast(`已移除墓碑 #${tid}`, 'success');
          await Promise.all([loadTombstones(), loadUsersList({ keepSelection: true })]);
        } catch (err) {
          showToast(`移除失败: ${err.message}`, 'error');
        }
      });
    });
  }

  function renderBody() {
    const body = container.querySelector('#mem-body');
    if (!body) return;
    if (topTab === 'users') renderUsersTab(body);
    else if (topTab === 'groups') renderGroupsTab(body);
    else if (topTab === 'gstate') renderGroupStateTab(body);
    else if (topTab === 'conflicts') renderConflictsTab(body);
    else if (topTab === 'dlq') renderDlqTab(body);
    else if (topTab === 'tombstones') renderTombstonesTab(body);
  }

  async function loadUsersList({ keepSelection = true } = {}) {
    const seq = ++usersListSeq;
    try {
      const qs = new URLSearchParams({
        q: userQuery,
        filter: userFilter,
        group_id: userGroupFilter,
        sort: userSort,
      });
      const res = await apiGet(`/api/memories?${qs.toString()}`);
      if (destroyed || seq !== usersListSeq) return;
      listData = res;
      renderTopBar();
      if (topTab === 'users') {
        if (!container.querySelector('#mem-user-list')) {
          renderUsersTab(container.querySelector('#mem-body'));
        } else {
          renderUserListItems();
        }
        if (selectedUid && !userDetail && !loadingUser) {
          await selectUser(selectedUid);
        } else if (!keepSelection && !selectedUid && listData.users?.length) {
          await selectUser(listData.users[0].user_id);
        }
      }
    } catch (err) {
      if (!destroyed && seq === usersListSeq) showToast(`加载用户记忆列表失败: ${err.message}`, 'error');
    }
  }

  async function loadGroupsList() {
    const seq = ++groupsListSeq;
    try {
      const data = await apiGet('/api/memories/groups');
      if (destroyed || seq !== groupsListSeq) return;
      groupsList = data?.groups || [];
      renderGroupListItems();
      if (topTab === 'groups' && !loadingGroup) {
        await selectGroupMemory(selectedGid || groupsList[0]?.group_id);
      }
    } catch (err) {
      if (!destroyed && seq === groupsListSeq) showToast(`加载群共享记忆失败: ${err.message}`, 'error');
    }
  }

  async function loadConflicts() {
    const seq = ++conflictsSeq;
    loadingConflicts = true;
    if (topTab === 'conflicts') renderConflictsTab(container.querySelector('#mem-body'));
    try {
      const data = await apiGet('/api/memories/conflicts');
      if (destroyed || seq !== conflictsSeq) return;
      conflicts = data?.conflicts || [];
    } catch (err) {
      if (!destroyed && seq === conflictsSeq) showToast(`加载冲突列表失败: ${err.message}`, 'error');
    } finally {
      if (seq === conflictsSeq) {
        loadingConflicts = false;
        if (!destroyed) {
          renderTopBar();
          if (topTab === 'conflicts') renderConflictsTab(container.querySelector('#mem-body'));
        }
      }
    }
  }

  async function loadDlq() {
    const seq = ++dlqSeq;
    loadingDlq = true;
    if (topTab === 'dlq') renderDlqTab(container.querySelector('#mem-body'));
    try {
      const data = await apiGet('/api/memories/dlq?limit=100');
      if (destroyed || seq !== dlqSeq) return;
      dlqItems = data?.items || [];
      dlqTotal = Number(data?.total ?? dlqItems.length);
    } catch (err) {
      if (!destroyed && seq === dlqSeq) showToast(`加载死信队列失败: ${err.message}`, 'error');
    } finally {
      if (seq === dlqSeq) {
        loadingDlq = false;
        if (!destroyed) {
          renderTopBar();
          if (topTab === 'dlq') renderDlqTab(container.querySelector('#mem-body'));
        }
      }
    }
  }

  async function loadTombstones() {
    const seq = ++tombstonesSeq;
    loadingTombstones = true;
    if (topTab === 'tombstones') renderTombstonesTab(container.querySelector('#mem-body'));
    try {
      const data = await apiGet('/api/memories/tombstones?limit=200');
      if (destroyed || seq !== tombstonesSeq) return;
      tombstones = data?.items || [];
      tombstonesTotal = Number(data?.total ?? tombstones.length);
    } catch (err) {
      if (!destroyed && seq === tombstonesSeq) showToast(`加载墓碑列表失败: ${err.message}`, 'error');
    } finally {
      if (seq === tombstonesSeq) {
        loadingTombstones = false;
        if (!destroyed) {
          renderTopBar();
          if (topTab === 'tombstones') renderTombstonesTab(container.querySelector('#mem-body'));
        }
      }
    }
  }

  const onKeyDown = (e) => {
    if (!container.isConnected) return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      if (topTab === 'users' && isUserDirty()) {
        e.preventDefault();
        saveUserMemory();
      } else if (topTab === 'groups' && isGroupDirty()) {
        e.preventDefault();
        saveGroupMemory();
      }
    }
  };
  document.addEventListener('keydown', onKeyDown);

  if (topTab !== 'users') renderBody();
  await loadUsersList({ keepSelection: true });
  if (topTab === 'groups') await loadGroupsList();
  else if (topTab === 'gstate') await Promise.all([loadGroupState(), loadPeerBots()]);
  else if (topTab === 'conflicts') await loadConflicts();
  else if (topTab === 'dlq') await loadDlq();
  else if (topTab === 'tombstones') await loadTombstones();

  return {
    cleanup() {
      destroyed = true;
      container.removeEventListener('error', onAvatarError, true);
      if (searchDebounce) clearTimeout(searchDebounce);
      if (gsSearchDebounce) clearTimeout(gsSearchDebounce);
      document.removeEventListener('keydown', onKeyDown);
    },
    async refresh() {
      await loadUsersList({ keepSelection: true });
      if (topTab === 'users' && userDetail && !loadingUser) await selectUser(selectedUid);
      if (topTab === 'groups') await loadGroupsList();
      if (topTab === 'gstate') await Promise.all([loadGroupState(), loadPeerBots()]);
      if (topTab === 'conflicts') await loadConflicts();
      if (topTab === 'dlq') await loadDlq();
      if (topTab === 'tombstones') await loadTombstones();
    },
  };
}
