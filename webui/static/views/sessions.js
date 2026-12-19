import {
  apiDelete,
  apiGet,
  apiPost,
  confirmModal,
  createIcon,
  escapeHtml,
  formatBytes,
  formatRelativeTime,
  formatTime,
  qqAvatarUrl,
  showToast,
} from '../api.js';

const MAX_VOICE_BYTES = 16 * 1024 * 1024;
const ALLOWED_VOICE_EXTS = new Set(['.mp3', '.wav']);
const ALLOWED_VOICE_MIMES = new Set([
  'audio/mpeg',
  'audio/mp3',
  'audio/wav',
  'audio/x-wav',
  'audio/wave',
  'audio/vnd.wave',
]);

function validateVoiceFile(file) {
  if (!file || typeof file.size !== 'number' || !Number.isFinite(file.size) || file.size <= 0) {
    return '音频文件为空';
  }
  if (file.size > MAX_VOICE_BYTES) {
    return '音频文件超过 16 MB 上限';
  }
  const name = String(file.name || '').trim();
  const dotIdx = name.lastIndexOf('.');
  const ext = dotIdx >= 0 ? name.slice(dotIdx).toLowerCase() : '';
  const mime = String(file.type || '').trim().toLowerCase();
  if (ext && !ALLOWED_VOICE_EXTS.has(ext)) {
    return '仅支持上传 .mp3 或 .wav 格式音频';
  }
  if (!ext && (!mime || !ALLOWED_VOICE_MIMES.has(mime))) {
    return '无法识别音频格式，请选择 .mp3 或 .wav 文件';
  }
  return '';
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('读取本地音频文件失败'));
    reader.readAsDataURL(file);
  });
}

function getAvatarUrl(isGroup, targetId) {
  return qqAvatarUrl(targetId, { isGroup: Boolean(isGroup) });
}

function normalizeSession(raw) {
  const key = String(raw.session_key || raw.chat_key || raw.key || '');
  const isGroup =
    Boolean(raw.is_group) ||
    raw.type === 'group' ||
    key.startsWith('g:') ||
    key.includes(':g:') ||
    key.includes(':group:') ||
    key.startsWith('group:');
  const targetId = String(
    raw.target_id ||
      (isGroup ? raw.group_id : raw.user_id) ||
      (key.match(/(\d+)$/)?.[1] || ''),
  );
  const name = raw.display_name || raw.name || raw.chat_name || raw.user_name || key || targetId || '未命名会话';
  return {
    ...raw,
    id: String(raw.id || key),
    session_key: key,
    is_group: isGroup,
    target_id: targetId,
    display_name: name,
    is_live: Boolean(raw.live || raw.active),
    count: Number(raw.history_count ?? raw.message_count ?? 0),
    updated: raw.last_user_activity || raw.updated_at || raw.created_at || '',
  };
}

function formatRichMessageHtml(msg) {
  if (Array.isArray(msg.message) && msg.message.length) {
    return msg.message.map((seg) => {
      const t = seg?.type || 'text';
      const d = seg?.data || {};
      if (t === 'text') return escapeHtml(d.text || '');
      if (t === 'at') return `<span class="cq-tag">@${escapeHtml(d.name || d.qq || '成员')}</span>`;
      if (t === 'image') return `<span class="cq-tag">[图片]</span>`;
      if (t === 'face') return `<span class="cq-tag">[表情:${escapeHtml(d.id || '')}]</span>`;
      if (t === 'reply') return `<span class="cq-tag">[引用]</span>`;
      if (t === 'forward') return `<span class="cq-tag">[合并转发]</span>`;
      if (t === 'record') return `<span class="cq-tag">[语音]</span>`;
      if (t === 'video') return `<span class="cq-tag">[视频]</span>`;
      if (t === 'file') return `<span class="cq-tag">[文件:${escapeHtml(d.name || '')}]</span>`;
      return `<span class="cq-tag">[${escapeHtml(t)}]</span>`;
    }).join('');
  }
  const raw = String(msg.content ?? msg.text ?? msg.raw_message ?? '');
  return escapeHtml(raw).replace(/\[CQ:([a-zA-Z0-9_-]+)([^\]]*)\]/g, (_, cqType) => {
    const map = { image: '图片', at: '@成员', face: '表情', reply: '引用', forward: '合并转发', record: '语音', video: '视频', file: '文件' };
    return `<span class="cq-tag">[${map[cqType] || cqType}]</span>`;
  });
}

function extractSenderFromUserContent(content) {
  const s = String(content || '');
  const m = s.match(/^\[?([^\](\n:：]{1,32})\((\d{5,15})\)\]?\s*[:：]\s*([\s\S]*)$/);
  if (m) return { senderName: m[1].trim(), senderId: m[2], body: m[3] };
  return { senderName: '', senderId: '', body: s };
}

export async function mount(container, ctx) {
  let sessions = [];
  let selectedId = '';
  let listFilter = 'all';
  let listQuery = '';

  let detailTab = 'cc'; // 'cc' | 'napcat' | 'archive'
  let ccLimit = 80;
  let napcatCount = 40;
  let archiveLimit = 80;
  let hideSilent = false;
  let onlyBot = false;
  let chatQuery = '';
  let archiveSearchTimer = null;

  let ccDetail = null;
  let napcatDetail = null;
  let archiveDetail = null;
  let loadingDetail = false;
  let detailError = '';
  let detailLoadSeq = 0;
  let sessionsLoadSeq = 0;

  let composerText = '';
  let voiceDraft = null;
  let composerDragDepth = 0;
  let sendChannel = 'hakimi-core';
  let sending = false;
  let destroyed = false;

  function revokeVoiceDraftUrl(draft) {
    if (draft && draft.objectUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
      try {
        URL.revokeObjectURL(draft.objectUrl);
      } catch (_) {}
    }
  }

  // Root static shell so search inputs & composer NEVER lose focus or drafts
  container.innerHTML = `
    <div class="split-layout split-viewport chat-layout">
      <aside class="list-pane">
        <div class="pane-header">
          <div class="row-sm" style="gap:6px;">
            <div class="search-box" style="flex:1;min-width:0;">
              <span class="search-icon">${createIcon('search', 14)}</span>
              <input type="text" id="sess-list-search" placeholder="搜索群名、昵称或 QQ 号" autocomplete="off" />
            </div>
            <button type="button" class="btn btn-secondary btn-icon btn-sm" id="sess-open-target-btn" title="指定任意群聊或 QQ 打开会话 / 发送语音" aria-label="指定群或QQ">${createIcon('plus', 15)}</button>
          </div>
          <div class="row-between">
            <div class="tabs" id="sess-filter-pills">
              <button type="button" class="tab-btn active" data-flt="all">全部</button>
              <button type="button" class="tab-btn" data-flt="group">群聊</button>
              <button type="button" class="tab-btn" data-flt="private">私聊</button>
              <button type="button" class="tab-btn" data-flt="live">活跃</button>
            </div>
            <span class="text-xs text-muted tabular" id="sess-count-badge">0</span>
          </div>
        </div>
        <div class="pane-scroll" id="sess-list-body"></div>
      </aside>

      <section class="detail-pane" id="sess-detail-pane"></section>
    </div>
  `;

  // Capture-phase fallback for broken QQ avatars (CSP-safe, no inline onerror)
  container.addEventListener(
    'error',
    (e) => {
      if (e.target && e.target.tagName === 'IMG' && e.target.classList.contains('js-avatar-img')) {
        e.target.style.display = 'none';
      }
    },
    true,
  );

  function getSelected() {
    return sessions.find((s) => s.id === selectedId) || null;
  }

  function renderSessionList() {
    const body = container.querySelector('#sess-list-body');
    const countBadge = container.querySelector('#sess-count-badge');
    if (!body) return;

    const q = listQuery.trim().toLowerCase();
    const filtered = sessions.filter((s) => {
      if (listFilter === 'group' && !s.is_group) return false;
      if (listFilter === 'private' && s.is_group) return false;
      if (listFilter === 'live' && !s.is_live) return false;
      if (q) {
        const hay = `${s.display_name} ${s.session_key} ${s.target_id} ${s.id}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (countBadge) countBadge.textContent = `${filtered.length} 个`;

    if (!filtered.length) {
      body.innerHTML = `<div class="empty-state" style="padding:36px 12px;"><div class="text-sm text-muted">无匹配会话</div></div>`;
      return;
    }

    body.innerHTML = filtered.map((s) => {
      const active = s.id === selectedId ? ' active' : '';
      const avUrl = getAvatarUrl(s.is_group, s.target_id);
      const initials = escapeHtml((s.display_name || '?').slice(0, 1));
      const kind = s.is_admin_dm ? '管理员私聊' : s.is_group ? '群聊' : '私聊';
      return `
        <button type="button" class="list-item${active}" data-sid="${escapeHtml(s.id)}">
          <span class="avatar">
            <span>${initials}</span>
            ${avUrl ? `<img class="js-avatar-img" src="${escapeHtml(avUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" style="position:absolute;inset:0;" />` : ''}
            ${s.is_live ? '<span class="avatar-live" title="活跃中"></span>' : ''}
          </span>
          <div class="flex-1" style="min-width:0;">
            <div class="row-between" style="gap:8px;">
              <span class="truncate" style="font-size:13.5px;font-weight:550;">${escapeHtml(s.display_name)}</span>
              <span class="text-xs text-muted" style="flex-shrink:0;">${escapeHtml(formatRelativeTime(s.updated))}</span>
            </div>
            <div class="text-xs text-muted truncate" style="margin-top:2px;">
              ${kind} · ${s.count} 条记录${s.agy_agent === 'hajimi-chat' ? ' · 精简' : ''}${Number(s.rollover_count || 0) > 0 ? ` · 压缩×${s.rollover_count}` : ''}
            </div>
          </div>
        </button>
      `;
    }).join('');

    body.querySelectorAll('[data-sid]').forEach((btn) => {
      btn.addEventListener('click', () => selectSession(btn.dataset.sid));
    });
  }

  function renderDetailShell() {
    const pane = container.querySelector('#sess-detail-pane');
    if (!pane) return;
    const s = getSelected();
    if (!s) {
      pane.innerHTML = `
        <div class="empty-state" style="height:100%;">
          <div class="empty-state-icon">${createIcon('chat', 22)}</div>
          <div class="empty-state-title">选择一个会话</div>
          <div class="text-sm" style="max-width:360px;">查看机器人的会话上下文，或对比 NapCat 拉取的群聊原文，也可以直接发送消息。</div>
        </div>
      `;
      return;
    }

    const avUrl = getAvatarUrl(s.is_group, s.target_id);
    const workdir = s.is_admin_dm ? 'workspace/（管理员）' : 'chat-sandbox/';

    pane.innerHTML = `
      <div class="chat-head">
        <div class="row" style="min-width:0;gap:12px;">
          <span class="avatar">
            <span>${escapeHtml((s.display_name || '?').slice(0, 1))}</span>
            ${avUrl ? `<img class="js-avatar-img" src="${escapeHtml(avUrl)}" alt="" referrerpolicy="no-referrer" style="position:absolute;inset:0;" />` : ''}
          </span>
          <div style="min-width:0;line-height:1.35;">
            <div class="row-sm wrap" style="min-width:0;">
              <span class="truncate" style="font-size:15px;font-weight:600;max-width:340px;">${escapeHtml(s.display_name)}</span>
              ${s.is_live ? '<span class="badge badge-sm badge-success">活跃</span>' : ''}
              ${s.agy_agent === 'hajimi-chat' ? '<span class="badge badge-sm badge-accent" title="使用精简 hajimi-chat Agent">精简 Agent</span>' : ''}
              ${Number(s.rollover_count || 0) > 0 ? `<span class="badge badge-sm" title="已执行换会话压缩 ${s.rollover_count} 次">压缩×${s.rollover_count}</span>` : ''}
            </div>
            <div class="text-xs text-muted truncate">
              <span class="mono">${escapeHtml(s.session_key || s.id)}</span> · ${s.count} 条 · 工作目录 ${escapeHtml(workdir)}
            </div>
          </div>
        </div>
        <div class="row-sm" style="flex-shrink:0;">
          ${s.is_group ? `<button type="button" class="btn btn-ghost btn-icon btn-sm" id="sess-jump-logs" title="在日志中筛选此群">${createIcon('terminal', 16)}</button>` : ''}
          <button type="button" class="btn btn-ghost btn-icon btn-sm" id="sess-refresh-detail" title="刷新记录">${createIcon('refresh', 16)}</button>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" id="sess-delete-btn" title="删除会话上下文" style="color:var(--danger);">${createIcon('trash', 16)}</button>
        </div>
      </div>

      <div class="chat-toolbar">
        <div class="tabs">
          <button type="button" class="tab-btn ${detailTab === 'cc' ? 'active' : ''}" data-dtab="cc">AI 会话</button>
          ${s.is_group ? `<button type="button" class="tab-btn ${detailTab === 'napcat' ? 'active' : ''}" data-dtab="napcat">群聊原文</button>` : ''}
          <button type="button" class="tab-btn ${detailTab === 'archive' ? 'active' : ''}" data-dtab="archive">本地归档</button>
        </div>
        <div class="row-sm wrap" id="sess-toolbar-filters"></div>
      </div>

      <div class="chat-stream" id="sess-chat-stream"></div>

      <div class="chat-composer">
        <div class="composer-box" id="sess-composer-box">
          <input type="file" id="sess-voice-input" accept=".mp3,.wav,audio/mpeg,audio/mp3,audio/wav,audio/x-wav,audio/wave" hidden />
          <div id="sess-voice-slot"></div>
          <textarea id="sess-composer-input" rows="2" placeholder="${s.is_group ? '发送到群聊（发送前会二次确认；也可上传/拖入 MP3、WAV 转语音发出）' : `发送给 ${escapeHtml(s.target_id || '对方')}（支持上传/拖入 MP3、WAV 转语音发出）`}"></textarea>
          <div class="composer-bar">
            <div class="row-sm" style="min-width:0;flex:1;flex-wrap:wrap;">
              <button type="button" class="btn btn-secondary btn-sm" id="sess-voice-pick-btn" title="上传本地 MP3 / WAV 音频转成 QQ 语音气泡发出">${createIcon('mic', 14)}上传语音</button>
              <select class="composer-select" id="sess-send-channel" title="发送通道">
                <option value="hakimi-core" ${sendChannel === 'hakimi-core' ? 'selected' : ''}>经 hakimi-core 发送（归档入库）</option>
                <option value="napcat" ${sendChannel === 'napcat' ? 'selected' : ''}>NapCat 发送（离线自动直连回退）</option>
              </select>
            </div>
            <div class="row-sm">
              <span class="text-xs text-muted hide-xs">⌘ / Ctrl + Enter</span>
              <button type="button" class="btn btn-primary btn-sm" id="sess-send-btn">${createIcon('send', 14)}发送</button>
            </div>
          </div>
        </div>
      </div>
    `;

    // Restore unsent composer text across tab switches
    const ta = pane.querySelector('#sess-composer-input');
    if (ta) {
      ta.value = composerText;
      ta.addEventListener('input', () => {
        composerText = ta.value;
        syncPrimarySendButtonLabel();
      });
      ta.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
          e.preventDefault();
          handleSend();
        }
      });
    }

    const voiceInput = pane.querySelector('#sess-voice-input');
    pane.querySelector('#sess-voice-pick-btn')?.addEventListener('click', () => {
      if (!sending) voiceInput?.click();
    });
    voiceInput?.addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      if (f) attachVoiceFile(f);
      e.target.value = '';
    });

    const cbox = pane.querySelector('#sess-composer-box');
    composerDragDepth = 0;
    cbox?.addEventListener('dragenter', (e) => {
      if (!e.dataTransfer || !Array.from(e.dataTransfer.types || []).includes('Files')) return;
      e.preventDefault();
      composerDragDepth += 1;
      cbox.classList.add('is-dragover');
    });
    cbox?.addEventListener('dragover', (e) => {
      if (!e.dataTransfer || !Array.from(e.dataTransfer.types || []).includes('Files')) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
      cbox.classList.add('is-dragover');
    });
    cbox?.addEventListener('dragleave', (e) => {
      if (!cbox.classList.contains('is-dragover')) return;
      e.preventDefault();
      composerDragDepth = Math.max(0, composerDragDepth - 1);
      if (composerDragDepth === 0) cbox.classList.remove('is-dragover');
    });
    cbox?.addEventListener('drop', (e) => {
      composerDragDepth = 0;
      cbox.classList.remove('is-dragover');
      const files = e.dataTransfer?.files;
      if (!files || !files.length) return;
      e.preventDefault();
      if (!sending) attachVoiceFile(files[0]);
    });

    pane.querySelector('#sess-send-channel')?.addEventListener('change', (e) => {
      sendChannel = e.target.value;
    });
    pane.querySelector('#sess-send-btn')?.addEventListener('click', handleSend);
    pane.querySelector('#sess-refresh-detail')?.addEventListener('click', () => loadDetail(true));
    pane.querySelector('#sess-delete-btn')?.addEventListener('click', handleDeleteSession);
    pane.querySelector('#sess-jump-logs')?.addEventListener('click', () => {
      ctx.navigate('logs', { q: s.target_id });
    });

    pane.querySelectorAll('[data-dtab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.dataset.dtab;
        if (next === detailTab) return;
        detailTab = next;
        pane.querySelectorAll('[data-dtab]').forEach((b) => b.classList.toggle('active', b.dataset.dtab === detailTab));
        renderToolbarFilters();
        loadDetail(false);
      });
    });

    renderVoiceSlot();
    renderToolbarFilters();
    renderChatStream();
  }

  function syncPrimarySendButtonLabel() {
    const btn = container.querySelector('#sess-send-btn');
    if (!btn) return;
    if (voiceDraft && !composerText.trim()) {
      btn.innerHTML = `${createIcon('mic', 14)}${sending ? '发送中…' : '发语音'}`;
    } else {
      btn.innerHTML = `${createIcon('send', 14)}${sending ? '发送中…' : '发送'}`;
    }
  }

  function clearVoiceDraft() {
    if (!voiceDraft) return;
    revokeVoiceDraftUrl(voiceDraft);
    voiceDraft = null;
    const inp = container.querySelector('#sess-voice-input');
    if (inp) inp.value = '';
    renderVoiceSlot();
  }

  function attachVoiceFile(file) {
    const err = validateVoiceFile(file);
    if (err) {
      showToast(err, 'warning');
      return false;
    }
    const name = String(file.name || 'audio').trim();
    const ext = name.toLowerCase().endsWith('.wav') || String(file.type || '').toLowerCase().includes('wav')
      ? 'WAV'
      : 'MP3';
    const prevTranscript = voiceDraft?.transcript || '';
    revokeVoiceDraftUrl(voiceDraft);
    let objectUrl = '';
    if (typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
      try {
        objectUrl = URL.createObjectURL(file);
      } catch (_) {
        objectUrl = '';
      }
    }
    voiceDraft = {
      file,
      name,
      size: file.size,
      formatLabel: ext,
      objectUrl,
      transcript: prevTranscript,
    };
    renderVoiceSlot();
    return true;
  }

  function renderVoiceSlot() {
    const slot = container.querySelector('#sess-voice-slot');
    syncPrimarySendButtonLabel();
    if (!slot) return;
    if (!voiceDraft) {
      slot.innerHTML = '';
      return;
    }
    slot.innerHTML = `
      <div class="composer-voice-card">
        <div class="composer-voice-head">
          <div class="composer-voice-meta">
            <span class="badge badge-sm badge-accent">${escapeHtml(voiceDraft.formatLabel)}</span>
            <span class="truncate" style="font-size:13px;font-weight:550;" title="${escapeHtml(voiceDraft.name)}">${escapeHtml(voiceDraft.name)}</span>
            <span class="text-xs text-muted tabular" style="flex-shrink:0;">${escapeHtml(formatBytes(voiceDraft.size))}</span>
          </div>
          <div class="row-sm" style="flex-shrink:0;">
            <button type="button" class="btn btn-primary btn-sm" id="sess-send-voice-btn" ${sending ? 'disabled' : ''}>${createIcon('mic', 13)}${sending ? '转码发送中…' : '转语音发出'}</button>
            <button type="button" class="btn btn-ghost btn-icon btn-sm" id="sess-clear-voice-btn" title="移除已选音频" aria-label="移除音频" ${sending ? 'disabled' : ''}>${createIcon('x', 14)}</button>
          </div>
        </div>
        ${voiceDraft.objectUrl ? `<audio class="composer-voice-audio" controls preload="metadata" src="${escapeHtml(voiceDraft.objectUrl)}"></audio>` : ''}
        <input type="text" class="composer-voice-note" id="sess-voice-transcript" maxlength="200" placeholder="可选：语音台词备注（仅记入本地历史，方便后续上下文衔接）" />
      </div>
    `;
    const noteInp = slot.querySelector('#sess-voice-transcript');
    if (noteInp) {
      noteInp.value = voiceDraft.transcript || '';
      noteInp.addEventListener('input', () => {
        if (voiceDraft) voiceDraft.transcript = noteInp.value;
      });
      noteInp.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Enter') {
          e.preventDefault();
          handleSendVoice();
        }
      });
    }
    slot.querySelector('#sess-send-voice-btn')?.addEventListener('click', handleSendVoice);
    slot.querySelector('#sess-clear-voice-btn')?.addEventListener('click', clearVoiceDraft);
  }

  function renderToolbarFilters() {
    const slot = container.querySelector('#sess-toolbar-filters');
    if (!slot) return;
    if (detailTab === 'cc') {
      slot.innerHTML = `
        <label class="switch switch-sm text-sm text-secondary">
          <input type="checkbox" id="sess-hide-silent" ${hideSilent ? 'checked' : ''} />
          <span class="switch-track"></span>隐藏潜水
        </label>
        <label class="switch switch-sm text-sm text-secondary">
          <input type="checkbox" id="sess-only-bot" ${onlyBot ? 'checked' : ''} />
          <span class="switch-track"></span>只看机器人
        </label>
        <select class="select select-sm" id="sess-cc-limit" style="width:auto;">
          <option value="80" ${ccLimit === 80 ? 'selected' : ''}>最近 80 条</option>
          <option value="200" ${ccLimit === 200 ? 'selected' : ''}>最近 200 条</option>
          <option value="500" ${ccLimit === 500 ? 'selected' : ''}>最近 500 条</option>
        </select>
        <div class="search-box" style="width:170px;">
          <span class="search-icon">${createIcon('search', 13)}</span>
          <input type="text" id="sess-chat-search" value="${escapeHtml(chatQuery)}" placeholder="筛选内容" style="height:30px;" />
        </div>
      `;
      slot.querySelector('#sess-hide-silent')?.addEventListener('change', (e) => {
        hideSilent = e.target.checked;
        loadDetail(true);
      });
      slot.querySelector('#sess-only-bot')?.addEventListener('change', (e) => {
        onlyBot = e.target.checked;
        renderChatStream();
      });
      slot.querySelector('#sess-cc-limit')?.addEventListener('change', (e) => {
        ccLimit = Number(e.target.value) || 80;
        loadDetail(true);
      });
    } else if (detailTab === 'napcat') {
      slot.innerHTML = `
        <select class="select select-sm" id="sess-nc-count" style="width:auto;">
          <option value="30" ${napcatCount === 30 ? 'selected' : ''}>拉取 30 条</option>
          <option value="40" ${napcatCount === 40 ? 'selected' : ''}>拉取 40 条</option>
          <option value="80" ${napcatCount === 80 ? 'selected' : ''}>拉取 80 条</option>
        </select>
        <div class="search-box" style="width:180px;">
          <span class="search-icon">${createIcon('search', 13)}</span>
          <input type="text" id="sess-chat-search" value="${escapeHtml(chatQuery)}" placeholder="筛选消息" style="height:30px;" />
        </div>
      `;
      slot.querySelector('#sess-nc-count')?.addEventListener('change', (e) => {
        napcatCount = Number(e.target.value) || 40;
        loadDetail(true);
      });
    } else {
      slot.innerHTML = `
        <select class="select select-sm" id="sess-arc-limit" style="width:auto;">
          <option value="80" ${archiveLimit === 80 ? 'selected' : ''}>最近 80 条</option>
          <option value="150" ${archiveLimit === 150 ? 'selected' : ''}>最近 150 条</option>
          <option value="200" ${archiveLimit === 200 ? 'selected' : ''}>最近 200 条</option>
        </select>
        <div class="search-box" style="width:190px;">
          <span class="search-icon">${createIcon('search', 13)}</span>
          <input type="text" id="sess-chat-search" value="${escapeHtml(chatQuery)}" placeholder="检索本地归档（关键字/QQ）" style="height:30px;" />
        </div>
      `;
      slot.querySelector('#sess-arc-limit')?.addEventListener('change', (e) => {
        archiveLimit = Number(e.target.value) || 80;
        loadDetail(true);
      });
    }
    slot.querySelector('#sess-chat-search')?.addEventListener('input', (e) => {
      chatQuery = e.target.value;
      if (detailTab === 'archive') {
        if (archiveSearchTimer) clearTimeout(archiveSearchTimer);
        archiveSearchTimer = setTimeout(() => {
          if (!destroyed) loadDetail(true);
        }, 280);
      } else {
        renderChatStream();
      }
    });
  }

  function renderChatStream() {
    const stream = container.querySelector('#sess-chat-stream');
    if (!stream) return;

    if (loadingDetail) {
      stream.innerHTML = `
        <div class="stack-sm">
          <div class="loading-skeleton" style="height:48px;border-radius:14px;width:60%;"></div>
          <div class="loading-skeleton" style="height:48px;border-radius:14px;width:45%;align-self:flex-end;"></div>
          <div class="loading-skeleton" style="height:48px;border-radius:14px;width:66%;"></div>
        </div>
      `;
      return;
    }

    if (detailError) {
      stream.innerHTML = `
        <div class="empty-state">
          <div class="empty-state-icon">${createIcon('alert', 20)}</div>
          <div class="empty-state-title">加载聊天记录失败</div>
          <div class="text-sm text-muted">${escapeHtml(detailError)}</div>
          <button type="button" class="btn btn-secondary btn-sm mt-8" id="sess-retry-detail">${createIcon('refresh', 13)} 重试</button>
        </div>
      `;
      stream.querySelector('#sess-retry-detail')?.addEventListener('click', () => loadDetail(true));
      return;
    }

    const q = chatQuery.trim().toLowerCase();
    const botUin = String(ctx.state.overview?.services?.napcat?.user_id || ctx.state.overview?.bot?.qq || '');

    if (detailTab === 'cc') {
      const msgs = Array.isArray(ccDetail?.messages) ? ccDetail.messages : [];
      let hiddenSilent = 0;
      const visible = msgs.filter((m) => {
        const isSilent = Boolean(m.is_silent) || String(m.content || '').trim() === 'NO_REPLY';
        if (hideSilent && isSilent) { hiddenSilent += 1; return false; }
        const isBot = m.role === 'assistant';
        if (onlyBot && (!isBot || isSilent)) return false;
        if (q) {
          const hay = `${m.sender_name || ''} ${m.sender_id || ''} ${m.content || ''}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      const totalHiddenSilent = hideSilent
        ? Math.max(hiddenSilent, Number(ccDetail?.silent_count || 0))
        : 0;

      if (!visible.length) {
        stream.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">当前筛选条件下暂无消息${totalHiddenSilent ? `（已隐藏 ${totalHiddenSilent} 条潜水记录）` : ''}</div></div>`;
        return;
      }

      const banner = totalHiddenSilent > 0
        ? `<div class="chat-silent-pill">已隐藏 ${totalHiddenSilent} 条潜水记录</div>`
        : '';

      stream.innerHTML = banner + visible.map((m) => {
        const isSilent = Boolean(m.is_silent) || String(m.content || '').trim() === 'NO_REPLY';
        if (isSilent) {
          return `<div class="chat-silent-pill">${escapeHtml(formatTime(m.timestamp))} · 选择潜水，未回复</div>`;
        }
        const isBot = m.role === 'assistant';
        const isRepeat = Boolean(m.is_follow_repeat);
        let senderName = isBot ? '哈基米' : (m.sender_name || '群友');
        let senderId = m.sender_id || '';
        let bodyText = String(m.content || '');
        if (!isBot) {
          const parsed = extractSenderFromUserContent(bodyText);
          if (parsed.senderId) {
            senderName = parsed.senderName || senderName;
            senderId = parsed.senderId;
            bodyText = parsed.body;
          }
        }
        const senderEl = !isBot && senderId
          ? `<button type="button" class="link-btn" style="font-size:11.5px;color:var(--text-secondary);" data-jump-uid="${escapeHtml(senderId)}" title="查看 ${escapeHtml(senderId)} 的记忆">${escapeHtml(senderName)}</button>`
          : `<span>${escapeHtml(senderName)}</span>`;

        return `
          <div class="chat-msg ${isBot ? 'bot' : 'user'} ${isRepeat ? 'repeat' : ''}">
            <span class="avatar avatar-sm ${isBot ? 'avatar-bot' : ''}">${isBot ? createIcon('cat', 14) : escapeHtml(senderName.slice(0, 1))}</span>
            <div style="min-width:0;">
              <div class="chat-meta">
                ${senderEl}
                ${isRepeat ? '<span class="badge badge-sm badge-amber">复读</span>' : ''}
                <span>${escapeHtml(formatTime(m.timestamp))}</span>
              </div>
              <div class="chat-bubble">${escapeHtml(bodyText || (m.media_only ? '[图片 / 表情包 / 非文本消息]' : ''))}</div>
            </div>
          </div>
        `;
      }).join('');
    } else if (detailTab === 'napcat') {
      const msgs = Array.isArray(napcatDetail?.messages) ? napcatDetail.messages : [];
      const visible = msgs.filter((m) => {
        if (!q) return true;
        const hay = `${m.sender_name || ''} ${m.user_id || ''} ${m.text || m.raw_message || ''}`.toLowerCase();
        return hay.includes(q);
      });

      if (!visible.length) {
        stream.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">暂无 NapCat 原始群聊记录</div></div>`;
        return;
      }

      stream.innerHTML = visible.map((m) => {
        const uid = String(m.user_id || m.sender_id || m.sender?.user_id || '');
        const isBot = Boolean(m.is_bot) || (botUin && uid === botUin);
        const sname = m.sender_name || m.sender?.card || m.sender?.nickname || uid || '群友';
        const avUrl = uid ? getAvatarUrl(false, uid) : '';
        const senderEl = !isBot && uid
          ? `<button type="button" class="link-btn" style="font-size:11.5px;color:var(--text-secondary);" data-jump-uid="${escapeHtml(uid)}" title="查看 ${escapeHtml(uid)} 的记忆">${escapeHtml(sname)}</button>`
          : `<span>${escapeHtml(sname)}</span>`;
        return `
          <div class="chat-msg ${isBot ? 'bot' : 'user'}">
            <span class="avatar avatar-sm">
              <span>${escapeHtml(sname.slice(0, 1))}</span>
              ${avUrl ? `<img class="js-avatar-img" src="${escapeHtml(avUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" style="position:absolute;inset:0;" />` : ''}
            </span>
            <div style="min-width:0;">
              <div class="chat-meta">
                ${senderEl}
                <span>${escapeHtml(formatTime(m.timestamp || m.time))}</span>
              </div>
              <div class="chat-bubble">${formatRichMessageHtml(m)}</div>
            </div>
          </div>
        `;
      }).join('');
    } else {
      const msgs = Array.isArray(archiveDetail?.messages) ? archiveDetail.messages : [];
      const total = Number(archiveDetail?.total || 0);
      const retDays = Number(archiveDetail?.retention_days ?? 30);
      if (!archiveDetail?.available) {
        stream.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">本地历史归档库（data/runtime.db）尚未生成</div></div>`;
        return;
      }
      if (!msgs.length) {
        stream.innerHTML = `<div class="empty-state"><div class="text-sm text-muted">${q ? `在本地归档中未搜索到「${escapeHtml(chatQuery.trim())}」` : '该会话暂无本地归档消息'}</div></div>`;
        return;
      }
      const headerBanner = `<div class="chat-silent-pill">本地归档共 ${total.toLocaleString()} 条${q ? '匹配' : ''}（显示最新 ${msgs.length} 条 · 保留 ${retDays > 0 ? `${retDays} 天` : '永久'}）</div>`;
      stream.innerHTML = headerBanner + msgs.map((m) => {
        const uid = String(m.user_id || '');
        const isBot = Boolean(m.is_bot) || (botUin && uid === botUin);
        const sname = m.sender_name || (isBot ? '及其猫' : uid || '群友');
        const avUrl = !isBot && uid ? getAvatarUrl(false, uid) : '';
        const senderEl = !isBot && uid
          ? `<button type="button" class="link-btn" style="font-size:11.5px;color:var(--text-secondary);" data-jump-uid="${escapeHtml(uid)}" title="查看 ${escapeHtml(uid)} 的记忆">${escapeHtml(sname)}</button>`
          : `<span>${escapeHtml(sname)}</span>`;
        return `
          <div class="chat-msg ${isBot ? 'bot' : 'user'}">
            <span class="avatar avatar-sm ${isBot ? 'avatar-bot' : ''}">
              ${isBot ? createIcon('cat', 14) : `<span>${escapeHtml(sname.slice(0, 1))}</span>${avUrl ? `<img class="js-avatar-img" src="${escapeHtml(avUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" style="position:absolute;inset:0;" />` : ''}`}
            </span>
            <div style="min-width:0;">
              <div class="chat-meta">
                ${senderEl}
                ${m.reply_to_id ? `<span class="badge badge-sm">回复 #${escapeHtml(m.reply_to_id)}</span>` : ''}
                ${m.has_image ? '<span class="badge badge-sm">图</span>' : ''}
                <span>${escapeHtml(formatTime(m.time_iso || m.ts))}</span>
              </div>
              <div class="chat-bubble">${escapeHtml(m.text || (m.has_image ? '[图片 / 表情包]' : ''))}</div>
            </div>
          </div>
        `;
      }).join('');
    }

    stream.querySelectorAll('[data-jump-uid]').forEach((btn) => {
      btn.addEventListener('click', () => ctx.navigate('memory', { userId: btn.dataset.jumpUid }));
    });
    stream.scrollTop = stream.scrollHeight;
  }

  async function loadDetail(force = false) {
    const s = getSelected();
    if (!s) return;
    if (detailTab === 'napcat' && !s.is_group) detailTab = 'cc';

    const seq = ++detailLoadSeq;
    loadingDetail = true;
    detailError = '';
    renderChatStream();

    try {
      if (detailTab === 'cc') {
        const qs = new URLSearchParams({ limit: String(ccLimit) });
        if (hideSilent) qs.set('hide_silent', '1');
        try {
          const data = await apiGet(`/api/sessions/${encodeURIComponent(s.id)}?${qs.toString()}`);
          if (seq !== detailLoadSeq || destroyed) return;
          ccDetail = data;
        } catch (innerErr) {
          if (s._synthetic && /找不到会话|not_found|404/i.test(String(innerErr?.message || ''))) {
            if (seq !== detailLoadSeq || destroyed) return;
            ccDetail = { messages: [], silent_count: 0 };
          } else {
            throw innerErr;
          }
        }
      } else if (detailTab === 'napcat') {
        if (force || !napcatDetail || napcatDetail._gid !== s.target_id || napcatDetail._cnt !== napcatCount) {
          const data = await apiGet(`/api/napcat/group-history?group_id=${encodeURIComponent(s.target_id)}&count=${napcatCount}`);
          if (seq !== detailLoadSeq || destroyed) return;
          napcatDetail = { ...data, _gid: s.target_id, _cnt: napcatCount };
        }
      } else {
        const qs = new URLSearchParams({
          session_key: s.session_key || '',
          target_id: s.target_id || '',
          is_group: s.is_group ? '1' : '0',
          limit: String(archiveLimit),
        });
        if (chatQuery.trim()) qs.set('q', chatQuery.trim());
        const data = await apiGet(`/api/sessions/archive?${qs.toString()}`);
        if (seq !== detailLoadSeq || destroyed) return;
        archiveDetail = data;
      }
    } catch (err) {
      if (seq !== detailLoadSeq || destroyed) return;
      detailError = err.message;
    } finally {
      if (seq === detailLoadSeq && !destroyed) {
        loadingDetail = false;
        renderChatStream();
      }
    }
  }

  function selectSession(sid) {
    if (selectedId === sid && ccDetail) return;
    selectedId = sid;
    detailTab = 'cc';
    ccDetail = null;
    napcatDetail = null;
    archiveDetail = null;
    chatQuery = '';
    renderSessionList();
    renderDetailShell();
    loadDetail(true);
  }

  function setSendingState(active) {
    sending = active;
    for (const sel of ['#sess-send-btn', '#sess-send-voice-btn', '#sess-clear-voice-btn', '#sess-voice-pick-btn']) {
      const el = container.querySelector(sel);
      if (el) el.disabled = active;
    }
    const vBtn = container.querySelector('#sess-send-voice-btn');
    if (vBtn) vBtn.innerHTML = `${createIcon('mic', 13)}${active ? '转码发送中…' : '转语音发出'}`;
    syncPrimarySendButtonLabel();
  }

  async function handleSendVoice() {
    const s = getSelected();
    if (!s || sending || !voiceDraft) return;
    const draft = voiceDraft;
    const note = String(draft.transcript || '').trim();

    if (s.is_group) {
      const ok = await confirmModal({
        title: `确认发送语音到群「${s.display_name}」？`,
        message:
          `音频：${draft.name}（${formatBytes(draft.size)}，自动转为 QQ 语音气泡）\n` +
          `通道：${sendChannel === 'hakimi-core' ? 'hakimi-core（归档入库）' : 'NapCat（离线自动直连）'}` +
          (note ? `\n台词备注：${note.slice(0, 80)}` : ''),
        confirmText: '发送语音',
      });
      if (!ok || destroyed) return;
    }

    setSendingState(true);
    try {
      const dataUrl = await readFileAsDataUrl(draft.file);
      if (destroyed) return;
      await apiPost('/api/sessions/send-voice', {
        session_key: s.session_key,
        chat_key: s.session_key,
        chat_type: s.is_group ? 'group' : 'private',
        target_id: s.target_id,
        group_id: s.is_group ? s.target_id : '',
        user_id: s.is_group ? '' : s.target_id,
        channel: sendChannel,
        audio_b64: dataUrl,
        transcript: note,
      });
      if (destroyed) return;
      s._synthetic = false;
      clearVoiceDraft();
      showToast('语音已发出', 'success');
      await loadDetail(true);
    } catch (err) {
      if (!destroyed) showToast(`语音发送失败：${err.message}`, 'error');
    } finally {
      if (!destroyed) setSendingState(false);
    }
  }

  async function handleSend() {
    const s = getSelected();
    if (!s || sending) return;
    const text = composerText.trim();
    if (!text && voiceDraft) {
      await handleSendVoice();
      return;
    }
    if (!text) {
      showToast('请输入消息内容，或点击「上传语音」选择 MP3 / WAV 文件', 'warning');
      return;
    }
    if (s.is_group) {
      const ok = await confirmModal({
        title: `确认发送到群「${s.display_name}」？`,
        message: `通道：${sendChannel === 'hakimi-core' ? 'hakimi-core（归档入库）' : 'NapCat（离线自动直连）'}\n内容：${text.slice(0, 120)}`,
        confirmText: '发送',
      });
      if (!ok || destroyed) return;
    }

    setSendingState(true);
    try {
      await apiPost('/api/sessions/send', {
        session_id: s.id,
        session_key: s.session_key,
        chat_type: s.is_group ? 'group' : 'private',
        target_id: s.target_id,
        group_id: s.is_group ? s.target_id : '',
        user_id: s.is_group ? '' : s.target_id,
        channel: sendChannel,
        via: sendChannel,
        message: text,
        text,
      });
      if (destroyed) return;
      s._synthetic = false;
      composerText = '';
      const ta = container.querySelector('#sess-composer-input');
      if (ta) ta.value = '';
      showToast('消息已发送', 'success');
      await loadDetail(true);
    } catch (err) {
      if (!destroyed) showToast(`发送失败：${err.message}`, 'error');
    } finally {
      if (!destroyed) setSendingState(false);
    }
  }

  async function openTargetPickerModal() {
    const root = document.getElementById('modal-root') || document.body;
    const backdrop = document.createElement('div');
    backdrop.className = 'modal-backdrop';
    backdrop.setAttribute('role', 'dialog');
    backdrop.setAttribute('aria-modal', 'true');
    backdrop.innerHTML = `
      <div class="modal-dialog" style="max-width:440px;">
        <div class="modal-header">
          <h3 class="modal-title">打开指定群聊 / 私聊</h3>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-tp-close aria-label="关闭">${createIcon('x', 16)}</button>
        </div>
        <div class="modal-body stack-sm">
          <div class="text-xs text-muted">选择机器人已加入的群，或直接输入群号 / QQ 号打开聊天面板并上传发送语音。</div>
          <div id="tp-joined-wrap" style="display:none;">
            <label class="text-xs text-secondary" style="display:block;margin-bottom:4px;">快捷选择已加群聊</label>
            <select class="select" id="tp-joined-group" style="width:100%;">
              <option value="">-- 从 NapCat 已加群聊选择 --</option>
            </select>
          </div>
          <div class="row-sm" style="gap:8px;">
            <select class="select" id="tp-kind" style="width:110px;flex-shrink:0;">
              <option value="group">群聊</option>
              <option value="private">私聊</option>
            </select>
            <input type="text" class="input" id="tp-target-id" inputmode="numeric" placeholder="输入群号或对方 QQ 号" style="flex:1;" autocomplete="off" />
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" data-tp-close>取消</button>
          <button type="button" class="btn btn-primary" id="tp-confirm-btn">打开会话</button>
        </div>
      </div>
    `;

    let closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      document.removeEventListener('keydown', onEsc);
      backdrop.remove();
    };
    const onEsc = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
      }
    };
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) close();
    });
    backdrop.querySelectorAll('[data-tp-close]').forEach((b) => b.addEventListener('click', close));
    document.addEventListener('keydown', onEsc);
    root.appendChild(backdrop);

    const idInp = backdrop.querySelector('#tp-target-id');
    const kindSel = backdrop.querySelector('#tp-kind');
    const grpSel = backdrop.querySelector('#tp-joined-group');
    const grpWrap = backdrop.querySelector('#tp-joined-wrap');
    idInp?.focus();

    let groupNameMap = {};
    apiGet('/api/permissions')
      .then((permData) => {
        if (closed || destroyed) return;
        const groups = Array.isArray(permData?.groups) ? permData.groups : [];
        if (!groups.length || !grpSel || !grpWrap) return;
        grpWrap.style.display = '';
        grpSel.innerHTML =
          '<option value="">-- 从已加群聊快捷选择 --</option>' +
          groups
            .map((g) => {
              const gid = String(g.group_id || '').trim();
              const gname = String(g.group_name || `群 ${gid}`).trim();
              if (gid) groupNameMap[gid] = gname;
              return gid ? `<option value="${escapeHtml(gid)}">${escapeHtml(gname)} (${escapeHtml(gid)})</option>` : '';
            })
            .join('');
      })
      .catch(() => {});

    grpSel?.addEventListener('change', () => {
      if (grpSel.value && idInp && kindSel) {
        kindSel.value = 'group';
        idInp.value = grpSel.value;
      }
    });

    const submit = () => {
      const tid = String(idInp?.value || '').trim();
      if (!/^[1-9]\d*$/.test(tid)) {
        showToast('请输入有效的纯数字群号或 QQ 号', 'warning');
        return;
      }
      const isGrp = kindSel?.value !== 'private';
      const ck = isGrp ? `g:${tid}` : `dm:${tid}`;
      let existing = sessions.find((item) => item.id === ck || item.session_key === ck);
      if (!existing) {
        const disp = isGrp ? (groupNameMap[tid] || `QQ 群 ${tid}`) : `QQ ${tid}`;
        existing = normalizeSession({
          id: ck,
          session_key: ck,
          chat_key: ck,
          is_group: isGrp,
          target_id: tid,
          display_name: disp,
          name: disp,
          history_count: 0,
          live: false,
        });
        existing._synthetic = true;
        sessions.unshift(existing);
      }
      close();
      listFilter = 'all';
      container.querySelectorAll('#sess-filter-pills .tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.flt === 'all'));
      selectSession(existing.id);
    };

    backdrop.querySelector('#tp-confirm-btn')?.addEventListener('click', submit);
    idInp?.addEventListener('keydown', (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Enter') {
        e.preventDefault();
        submit();
      }
    });
  }

  async function handleDeleteSession() {
    const s = getSelected();
    if (!s) return;
    const ok = await confirmModal({
      title: `删除「${s.display_name}」的会话上下文？`,
      message: '只删除 hakimi-core 本地会话上下文，QQ 聊天记录与长期记忆不受影响。',
      confirmText: '删除',
      danger: true,
    });
    if (!ok || destroyed) return;
    try {
      await apiDelete(`/api/sessions/${encodeURIComponent(s.id)}`);
      if (destroyed) return;
      showToast('会话已删除', 'success');
      selectedId = '';
      await loadSessions();
    } catch (err) {
      if (!destroyed) showToast(`删除失败：${err.message}`, 'error');
    }
  }

  async function loadSessions() {
    const seq = ++sessionsLoadSeq;
    try {
      const data = await apiGet('/api/sessions');
      if (destroyed || seq !== sessionsLoadSeq) return;
      const list = Array.isArray(data?.sessions) ? data.sessions : [];
      sessions = list.map(normalizeSession);

      // Deep link resolution
      const paramKey = ctx.params?.sessionKey || ctx.params?.session || '';
      const paramId = ctx.params?.sessionId || '';
      if (!selectedId) {
        const matched =
          (paramId && sessions.find((s) => s.id === paramId)) ||
          (paramKey && sessions.find((s) => s.id === paramKey || s.session_key === paramKey || s.target_id === paramKey)) ||
          sessions[0];
        if (matched) selectedId = matched.id;
      } else if (!sessions.some((s) => s.id === selectedId)) {
        selectedId = sessions[0]?.id || '';
      }

      renderSessionList();
      renderDetailShell();
      if (selectedId) await loadDetail(true);
    } catch (err) {
      if (destroyed || seq !== sessionsLoadSeq) return;
      const body = container.querySelector('#sess-list-body');
      if (body) {
        body.innerHTML = `<div class="empty-state"><div class="text-sm text-danger">${escapeHtml(err.message)}</div></div>`;
      }
    }
  }

  container.querySelector('#sess-list-search')?.addEventListener('input', (e) => {
    listQuery = e.target.value;
    renderSessionList();
  });
  container.querySelector('#sess-open-target-btn')?.addEventListener('click', openTargetPickerModal);
  container.querySelectorAll('#sess-filter-pills .tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      listFilter = btn.dataset.flt;
      container.querySelectorAll('#sess-filter-pills .tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.flt === listFilter));
      renderSessionList();
    });
  });

  await loadSessions();

  return {
    cleanup() {
      destroyed = true;
      revokeVoiceDraftUrl(voiceDraft);
      voiceDraft = null;
      if (archiveSearchTimer) {
        clearTimeout(archiveSearchTimer);
        archiveSearchTimer = null;
      }
    },
    async refresh() {
      await loadSessions();
    },
  };
}
