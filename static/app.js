/* ==========================================================================
   有声书生成工具 —— 前端逻辑（无框架）
   四个页面：生成书 / 书库 / 多音字 / 设置；底部是任务状态栏；试听用弹窗 + 迷你播放条。
   ========================================================================== */
'use strict';

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

const state = {
  files: [], books: [], parsed: null, sel: new Set(),
  seq: 0, running: false, runningPrev: false, timer: null, view: 'generate',
  settings: null, settingsDirty: false,
  voices: null, profiles: [], profileId: '',
  refAudio: '',                       // 本次上传的参考音频路径；'' 表示用程序自带的默认音频
  refName: '',                        // 参考音频给人看的名字
  voice: { mode: 'clone', speaker: '', instruct: '' },
  outputDir: '', poly: null,
};

// ─────────────────────────── 工具 ───────────────────────────
const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtChars = n => n >= 10000 ? (n / 10000).toFixed(1) + ' 万字' : n + ' 字';
const fmtSize = n => n >= 1073741824 ? (n / 1073741824).toFixed(2) + ' GB' : n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB';
const fmtTime = s => {
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  return h ? `${h} 小时 ${m} 分` : m ? `${m} 分 ${s % 60} 秒` : `${s} 秒`;
};
const fmtClock = s => {
  if (!isFinite(s) || s < 0) return '0:00';
  s = Math.floor(s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${x}` : `${m}:${x}`;
};
const STATUS_TEXT = { running: '生成中', done: '已完成', paused: '已暂停', stopped: '已暂停', '': '未开始', error: '出错了' };
const JOB_TITLE = { idle: '空闲', running: '生成中', done: '已完成', stopped: '已停止', error: '出错了' };
const IMPACT_TEXT = { regen: '需重新生成', remux: '快速重拼', new: '仅新内容', speed: '只影响速度' };

let toastTimer;
function toast(msg, kind = '') {
  const el = $('#toast');
  el.textContent = msg;
  el.dataset.kind = kind;
  el.classList.add('is-on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('is-on'), kind === 'error' ? 6000 : 3200);
}

async function api(path, opts = {}) {
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers);
    opts.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, opts);
  if (!r.ok) {
    let d = '';
    try { d = (await r.json()).detail || ''; } catch { }
    throw new Error(d || `请求失败（HTTP ${r.status}）`);
  }
  return r.json();
}
const post = (path, body) => api(path, { method: 'POST', body: body ?? {} });

async function copyText(t) {
  try { await navigator.clipboard.writeText(t); return true; } catch { }
  try {
    const ta = document.createElement('textarea');
    ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    document.execCommand('copy'); ta.remove(); return true;
  } catch { return false; }
}
const copyPath = async (t, what = '路径') => {
  const ok = await copyText(t);
  toast(ok ? `已复制${what}，可粘贴到资源管理器的地址栏` : '复制失败，请手动复制', ok ? '' : 'error');
};

function downloadText(name, text, mime = 'text/plain;charset=utf-8') {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([text], { type: mime }));
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}

// 两段式确认：第一下变成"确认？"，4 秒内再点一下才执行
function armButton(btn, label, action) {
  if (btn.dataset.armed === '1') {
    btn.dataset.armed = '0'; btn.textContent = label;
    return action();
  }
  $$('.btn[data-armed="1"]').forEach(o => { if (o !== btn) { o.dataset.armed = '0'; o.textContent = o.dataset.label; } });
  btn.dataset.armed = '1'; btn.dataset.label = label; btn.textContent = '确认删除？';
  setTimeout(() => {
    if (btn.isConnected && btn.dataset.armed === '1') { btn.dataset.armed = '0'; btn.textContent = label; }
  }, 4000);
}

// ─────────────────────────── 主题 / 页签 ───────────────────────────
const THEMES = ['auto', 'light', 'dark'];
function applyTheme(t, persist = true) {
  document.documentElement.dataset.theme = t;
  if (persist) localStorage.setItem('ab-theme', t);
  $('#btnTheme').title = { auto: '主题：跟随系统', light: '主题：亮色', dark: '主题：暗色' }[t];
}
$('#btnTheme').onclick = () => {
  const cur = document.documentElement.dataset.theme || 'auto';
  applyTheme(THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length]);
};

async function setView(v) {
  if (!['generate', 'library', 'polyphone', 'settings'].includes(v)) v = 'generate';
  state.view = v;
  $$('.tab').forEach(b => b.classList.toggle('is-active', b.dataset.view === v));
  $$('.view').forEach(s => s.classList.toggle('is-active', s.id === `view-${v}`));
  $('.main').scrollTop = 0;
  if (v === 'library') refreshBooks();
  if (v === 'polyphone' && !state.poly) await loadPoly();
  if (v === 'settings' && !state.settings) await loadSettings();
}
$$('.tab').forEach(b => b.onclick = () => setView(b.dataset.view));

// ─────────────────────────── 试听 ───────────────────────────
const player = { audio: new Audio(), items: [], name: '', idx: -1, started: false, seeking: false, open: false };
player.audio.preload = 'metadata';
const cur = () => player.items[player.idx] || null;

function syncPlayButtons(playing) {
  for (const el of [$('#btnPlay'), $('#miniPlay')]) {
    el.classList.toggle('is-paused', !playing);
  }
}
function trackUrl(it) { return '/api/audio?path=' + encodeURIComponent(it.rel); }

function loadTrack(i, autoplay) {
  if (i < 0 || i >= player.items.length) return;
  player.idx = i;
  const it = cur();
  player.audio.src = trackUrl(it);
  $('#playTitle').textContent = it.label;
  $('#miniTitle').textContent = it.label;
  $('#playCur').textContent = '0:00';
  $('#playDur').textContent = '…';
  $('#playSeek').value = 0;
  $$('#trackList .track').forEach((el, k) => el.classList.toggle('is-on', k === i));
  const on = $('#trackList .track.is-on');
  if (on) on.scrollIntoView({ block: 'nearest' });
  if (autoplay) { player.started = true; player.audio.play().catch(() => { }); }
}

function togglePlay() {
  if (!cur()) return;
  if (player.audio.paused) { player.started = true; player.audio.play().catch(() => toast('播放失败', 'error')); }
  else player.audio.pause();
}

player.audio.addEventListener('playing', () => syncPlayButtons(true));
player.audio.addEventListener('pause', () => syncPlayButtons(false));
player.audio.addEventListener('loadedmetadata', () => { $('#playDur').textContent = fmtClock(player.audio.duration); });
player.audio.addEventListener('timeupdate', () => {
  if (player.seeking) return;
  const d = player.audio.duration;
  $('#playCur').textContent = fmtClock(player.audio.currentTime);
  if (isFinite(d) && d > 0) $('#playSeek').value = Math.round(player.audio.currentTime / d * 1000);
});
player.audio.addEventListener('ended', () => { if (player.idx < player.items.length - 1) loadTrack(player.idx + 1, true); });
player.audio.addEventListener('error', () => {
  if (!cur()) return;
  syncPlayButtons(false);
  toast(`播放失败：${cur().label}`, 'error');
});

$('#playSeek').addEventListener('pointerdown', () => { player.seeking = true; });
$('#playSeek').addEventListener('pointerup', () => { player.seeking = false; });
$('#playSeek').addEventListener('input', e => {
  const d = player.audio.duration;
  if (isFinite(d) && d > 0) player.audio.currentTime = d * e.target.value / 1000;
});
$('#btnPlay').onclick = togglePlay;
$('#miniPlay').onclick = togglePlay;
const stepTrack = d => loadTrack(Math.min(player.items.length - 1, Math.max(0, player.idx + d)), player.started && !player.audio.paused);
$('#btnPrev').onclick = () => stepTrack(-1);
$('#btnNext').onclick = () => stepTrack(1);
$('#miniPrev').onclick = () => stepTrack(-1);

function openListenModal() {
  player.open = true;
  $('#listenModal').hidden = false;
  $('#miniPlayer').hidden = true;
}
function closeListenModal() {
  player.open = false;
  $('#listenModal').hidden = true;
  $('#miniPlayer').hidden = !(player.idx >= 0 && player.started);
}
$('#miniOpen').onclick = openListenModal;
$('#miniClose').onclick = () => {
  player.audio.pause(); player.audio.removeAttribute('src');
  player.idx = -1; player.started = false;
  $('#miniPlayer').hidden = true;
};
$$('#listenModal [data-close]').forEach(el => el.onclick = closeListenModal);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && player.open) closeListenModal();
});

async function openListen(dir, name) {
  try {
    const r = await api('/api/book-audios?dir=' + encodeURIComponent(dir));
    if (!r.items.length) return toast('这本书还没有生成好的音频', 'error');
    player.items = r.items;
    player.name = r.name;
    $('#listenTitle').textContent = `试听《${r.name}》`;
    const nCh = r.items.filter(x => x.kind === 'chapter').length;
    $('#listenInfo').textContent = `${nCh} 章`
      + (r.asm_stale ? ' · 语速/静音等设置改过了，这本书可以重新拼接' : '');
    $('#trackList').innerHTML = r.items.map((it, i) => `
      <div class="track" data-i="${i}">
        <span class="track-idx">${it.kind === 'full' ? '整本' : String(it.index).padStart(2, '0')}</span>
        <span class="track-name" title="${esc(it.label)}">${esc(it.label)}</span>
        <span class="track-size">${fmtSize(it.size)}</span>
      </div>`).join('');
    $$('#trackList .track').forEach(el => el.onclick = () => loadTrack(+el.dataset.i, true));
    // 默认选中第一章（整本通常很大，不默认选它）
    const first = r.items.findIndex(x => x.kind === 'chapter');
    loadTrack(first >= 0 ? first : 0, false);
    openListenModal();
  } catch (e) { toast(e.message, 'error'); }
}

// ─────────────────────────── 生成页：选书 ───────────────────────────
function renderFileSelect(keep) {
  const sel = $('#fileSel');
  const curName = keep || sel.value;
  sel.innerHTML = '<option value="">— 选择电子书 —</option>' +
    state.files.map(f => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
  if (state.files.includes(curName)) sel.value = curName;
  const rw = $('#rwScanFile');
  const rwCur = rw.value;
  rw.innerHTML = '<option value="">— 选择要扫描的电子书 —</option>' +
    state.files.map(f => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
  if (state.files.includes(rwCur)) rw.value = rwCur;
}

async function parseFile(name) {
  try {
    state.parsed = await api('/api/parse?file=' + encodeURIComponent(name));
    state.sel = new Set(state.parsed.books.map(b => b.title));
    renderParsed();
  } catch (e) {
    state.parsed = null;
    $('#bookInfo').hidden = true;
    $('#bookHeadNote').textContent = '';
    toast(e.message, 'error');
  }
}

function renderParsed() {
  const p = state.parsed;
  $('#bookInfo').hidden = false;
  if (p.single) {
    const b = p.books[0];
    $('#volBox').hidden = true;
    $('#volBox').innerHTML = '';
    $('#bookHeadNote').textContent = `${b.chapters} 章 · ${fmtChars(b.chars)}`;
  } else {
    $('#volBox').hidden = false;
    $('#volBox').innerHTML = p.books.map(b => `
      <label class="vol ${state.sel.has(b.title) ? 'is-on' : ''}" data-title="${esc(b.title)}">
        <input type="checkbox" ${state.sel.has(b.title) ? 'checked' : ''}>
        <span class="vol-name" title="${esc(b.title)}">${esc(b.title)}</span>
        <span class="vol-meta">${b.chapters} 章 · ${fmtChars(b.chars)}</span>
      </label>`).join('');
    $$('#volBox .vol').forEach(el => {
      const cb = $('input', el);
      cb.onchange = () => {
        cb.checked ? state.sel.add(el.dataset.title) : state.sel.delete(el.dataset.title);
        el.classList.toggle('is-on', cb.checked);
        renderBookStats();
      };
    });
    renderBookStats();
  }
  const b = p.books[0];
  $('#previewOut').innerHTML = `<table class="prev-table"><thead><tr><th>#</th><th>章节</th><th>字数</th></tr></thead><tbody>`
    + b.preview.map(c => `<tr><td>${c.index}</td><td>${esc(c.title)}</td><td>${c.chars}</td></tr>`).join('')
    + `</tbody></table>`
    + (b.chapters > b.preview.length ? `<div class="hint">只列出前 ${b.preview.length} 章，共 ${b.chapters} 章</div>` : '');
  if (!$('#bookName').value.trim() && p.single) $('#bookName').placeholder = `留空则叫「${p.collection}」`;
}

function renderBookStats() {
  const p = state.parsed;
  if (!p || p.single) return;
  const chosen = p.books.filter(b => state.sel.has(b.title));
  if (!chosen.length) { $('#bookStats').textContent = '一本分册都没选。'; return; }
  const ch = chosen.reduce((a, b) => a + b.chapters, 0);
  const chars = chosen.reduce((a, b) => a + b.chars, 0);
  const mins = chars / 300;                     // 有声书约 300 字/分钟
  $('#bookStats').innerHTML = `已选 <b>${chosen.length}/${p.books.length}</b> 册 · ${ch} 章 · ${fmtChars(chars)}`
    + ` · 成品约 <b>${mins >= 60 ? (mins / 60).toFixed(1) + ' 小时' : Math.round(mins) + ' 分钟'}</b>`;
  $('#bookHeadNote').textContent = `${p.books.length} 册`;
}

$('#fileSel').onchange = e => { if (e.target.value) parseFile(e.target.value); };
$('#fileUp').onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  const fd = new FormData(); fd.append('file', f);
  try {
    const r = await api('/api/upload', { method: 'POST', body: fd });
    state.files = r.files;
    renderFileSelect(r.file);
    await parseFile(r.file);
  } catch (err) { toast(err.message, 'error'); }
  e.target.value = '';
};

// ─────────────────────────── 生成页：选声音 ───────────────────────────
function setRefHint(text, warns = []) {
  $('#refHint').textContent = text;
  const box = $('#refWarn');
  box.hidden = !warns.length;
  box.innerHTML = warns.map(w => `<li>${esc(w)}</li>`).join('');
}

function initRef(b) {
  state.refAudio = '';
  state.refName = '';
  $('#refText').value = b.default_ref_text || '';
  if (b.default_ref_audio_exists) {
    $('#refPlayer').src = '/api/ref-audio';
    setRefHint(`现在用的是程序自带的示例音频（${b.default_ref_audio}）。想要别的声音，上传一段 5~10 秒的。`);
  } else {
    $('#refPlayer').removeAttribute('src');
    setRefHint('还没有参考音频：上传一段 5~10 秒、只有一个人说话的干净录音。');
  }
}

$('#refUp').onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  const fd = new FormData(); fd.append('file', f);
  try {
    const r = await api('/api/upload-ref', { method: 'POST', body: fd });
    state.refAudio = r.path;
    state.refName = r.name;
    $('#refPlayer').src = `/api/ref-audio?path=${encodeURIComponent(r.path)}`;
    setRefHint(`现在用的是：${r.name}`, r.warnings || []);
    if (!$('#profileName').value.trim()) $('#profileName').value = r.name.replace(/\.[^.]+$/, '');
    if (!$('#refText').value.trim()) toast('再填上这段音频里读的文字');
    renderVoiceHead();
  } catch (err) { toast(err.message, 'error'); }
  e.target.value = '';
};

function renderVoiceModes(v) {
  state.voices = v;
  state.voice = { mode: v.mode === 'custom' && v.custom_available ? 'custom' : 'clone',
    speaker: v.speaker, instruct: v.instruct || '' };
  const items = [
    { id: 'clone', title: '克隆', sub: '用你上传的声音', ok: v.clone_available },
    { id: 'custom', title: '预置', sub: '模型自带的声音', ok: v.custom_available },
  ];
  $('#voiceModes').innerHTML = items.map(m => `
    <label class="vm ${m.ok ? '' : 'is-off'}" title="${m.ok ? '' : '没有找到对应的模型'}">
      <input type="radio" name="vMode" value="${m.id}" ${m.id === state.voice.mode ? 'checked' : ''} ${m.ok ? '' : 'disabled'}>
      <span>${m.title}<small>${m.ok ? m.sub : '未找到模型'}</small></span>
    </label>`).join('');
  $$('#voiceModes input').forEach(el => el.onchange = () => { state.voice.mode = el.value; applyVoiceMode(); });
  $('#spkSel').innerHTML = (v.speakers || []).map(s =>
    `<option value="${esc(s.id)}" ${s.id === v.speaker ? 'selected' : ''}>${esc(s.label)}</option>`).join('');
  $('#instructInput').value = state.voice.instruct;
  applyVoiceMode();
}

function applyVoiceMode() {
  const custom = state.voice.mode === 'custom';
  $$('#voiceModes input').forEach(el => { el.checked = el.value === state.voice.mode; });
  $('#clonePane').hidden = custom;
  $('#presetPane').hidden = !custom;
  renderVoiceHead();
}

function renderVoiceHead() {
  const n = $('#voiceHeadNote');
  if (state.voice.mode === 'custom') {
    const o = $('#spkSel').selectedOptions[0];
    n.textContent = `预置 · ${o ? o.textContent : ''}`;
  } else {
    n.textContent = state.refAudio ? `克隆 · ${state.refName || '自己的声音'}` : '克隆 · 示例声音';
  }
  renderGoChips();
}
$('#spkSel').onchange = () => { state.voice.speaker = $('#spkSel').value; renderVoiceHead(); };
$('#instructInput').oninput = () => { state.voice.instruct = $('#instructInput').value.trim(); };

// ─────────────────────────── 音色配置 ───────────────────────────
// 参考音频给人看的名字（服务端已去掉内部前缀；和配置重名时就不重复显示）
const refLabel = p => String((p && (p.ref_audio_label || p.ref_audio_name)) || '').trim();
const refTag = p => { const l = refLabel(p); return l && l !== p.name ? `克隆 · ${l}` : '克隆'; };

function renderProfiles() {
  const sel = $('#profileSel');
  sel.innerHTML = '<option value="">— 不保存，临时用 —</option>'
    + state.profiles.map(p => {
      const tag = p.mode === 'custom' ? `预置 ${p.speaker || ''}`.trim() : refTag(p);
      return `<option value="${esc(p.id)}" ${p.id === state.profileId ? 'selected' : ''}>${esc(p.name)}（${esc(tag)}）</option>`;
    }).join('');
  syncProfileButtons();
}

function syncProfileButtons() {
  const p = state.profiles.find(x => x.id === state.profileId);
  $('#btnProfileUpdate').disabled = !p;
  $('#btnProfileDel').disabled = !p;
  const bits = [];
  if (p) {
    if (p.mode === 'custom') bits.push(`预置声音 ${p.speaker || ''}`.trim());
    else if (!p.ref_audio_exists) bits.push('⚠ 参考音频文件不见了，请重新上传后点「保存修改」');
    else bits.push(refTag(p));
    const s = p.settings || {};
    if (s.speech_rate != null) bits.push(`语速 ${Number(s.speech_rate).toFixed(2)}`);
    if (s.subtalker_temperature != null) bits.push(`音色细节 ${s.subtalker_temperature}`);
    $('#profileName').value = p.name;
  }
  $('#profileHint').textContent = bits.length
    ? `选中即生效：${bits.join(' · ')}`
    : '选中一份就立刻换成它的声音和参数。「存为新的」会把现在的声音、语速等一起记下来。';
}

$('#profileSel').onchange = async () => {
  const id = $('#profileSel').value;
  if (!id) { state.profileId = ''; syncProfileButtons(); return; }
  try {
    const r = await post('/api/profiles/apply', { id });
    const p = r.profile;
    state.profileId = id;
    state.voice.mode = p.mode;
    if (p.mode === 'custom') {
      state.voice.speaker = p.speaker || state.voice.speaker;
      if ([...$('#spkSel').options].some(o => o.value === p.speaker)) $('#spkSel').value = p.speaker;
      state.voice.instruct = p.instruct || '';
      $('#instructInput').value = state.voice.instruct;
    } else {
      state.refAudio = r.ref_path || '';
      state.refName = refLabel(p) || p.ref_audio_name || '';
      $('#refText').value = p.ref_text || '';
      if (r.ref_path) {
        $('#refPlayer').src = `/api/ref-audio?path=${encodeURIComponent(r.ref_path)}`;
        setRefHint(`现在用的是这份配置里的参考音频（${state.refName}）`);
      }
    }
    applyVoiceMode();
    if (state.settings) { state.settings = r.settings; renderSettings(r.settings); }
    syncProfileButtons();
    toast(r.warning ? r.warning : `已换上「${p.name}」`, r.warning ? 'error' : '');
  } catch (e) {
    state.profileId = '';
    toast(e.message, 'error');
  }
  renderProfiles();
};

async function saveProfile(update) {
  const body = {
    id: update ? state.profileId : '',
    name: $('#profileName').value.trim(),
    mode: state.voice.mode,
    ref_audio: state.refAudio,
    ref_text: $('#refText').value.trim(),
    speaker: state.voice.speaker,
    instruct: state.voice.instruct,
  };
  try {
    const r = await post('/api/profiles/save', body);
    state.profiles = r.profiles;
    state.profileId = r.profile.id;
    renderProfiles();
    toast(`${update ? '已更新' : '已保存'}「${r.profile.name}」`);
  } catch (e) { toast(e.message, 'error'); }
}
$('#btnProfileSave').onclick = () => saveProfile(false);
$('#btnProfileUpdate').onclick = () => saveProfile(true);
$('#btnProfileDel').onclick = e => armButton(e.currentTarget, '删除', async () => {
  try {
    const r = await post('/api/profiles/delete', { id: state.profileId });
    state.profiles = r.profiles; state.profileId = '';
    renderProfiles();
    toast('已删除');
  } catch (err) { toast(err.message, 'error'); }
});

// ─────────────────────────── 生成页：开始 ───────────────────────────
function renderGoChips() {
  const v = (state.settings && state.settings.values) || {};
  const who = state.voice.mode === 'custom'
    ? `预置 ${state.voice.speaker}` : (state.refAudio ? `克隆 ${state.refName || '自己的声音'}` : '克隆示例声音');
  $('#goChips').innerHTML = [
    `<span class="chip">每段 ≤ <b>${v.max_chars ?? '—'}</b> 字</span>`,
    `<span class="chip">段间停顿 <b>${v.seg_silence ?? '—'}</b> 秒</span>`,
    `<span class="chip">语速 <b>${Number(v.speech_rate ?? 1).toFixed(2)}</b>×</span>`,
    `<span class="chip">每段 <b>${v.best_of ?? 1}</b> 个候选</span>`,
    `<span class="chip">声音：<b>${esc(who)}</b></span>`,
    `<a class="chip" href="#" id="chipSettings">改设置</a>`,
  ].join('');
  const a = $('#chipSettings');
  if (a) a.onclick = e => { e.preventDefault(); setView('settings'); };
}

// ─────────────────────────── 试听一句话 ───────────────────────────
// 用当前选中的声音 +「设置」里的参数合一句，不写进书里。
// 同样的句子 / 同样的参数服务端会直接复用上次的结果，所以改参数前点几次都很快。
async function tryVoice() {
  const btn = $('#btnTry'), text = $('#tryText').value.trim();
  if (!text) return toast('先输入一句要试听的话', 'error');
  if (btn.disabled || state.running) return;
  btn.disabled = true; btn.textContent = '合成中…';
  try {
    const r = await post('/api/preview', {
      text,
      ref_audio: state.refAudio,
      ref_text: $('#refText').value.trim(),
      voice_mode: state.voice.mode,
      speaker: state.voice.speaker,
      instruct: state.voice.instruct,
      profile: state.voice.mode === 'custom' ? '' : state.profileId,
    });
    const a = $('#tryPlayer');
    if (a.getAttribute('src') !== r.url) a.src = r.url;
    $('#tryOut').hidden = false;
    $('#tryHint').textContent = r.cached ? '同一句已经合过，直接播' : '合好了，听听看';
    a.currentTime = 0;
    a.play().catch(() => { });
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    btn.disabled = false; btn.textContent = '试听';
  }
}
$('#btnTry').onclick = tryVoice;
$('#tryText').onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); tryVoice(); } };

$('#btnStart').onclick = async () => {
  if (!state.parsed) return toast('先选一本电子书', 'error');
  if (!state.sel.size) return toast('至少选一本分册', 'error');
  const custom = state.voice.mode === 'custom';
  const refText = $('#refText').value.trim();
  if (!custom && !refText) return toast('把参考音频里读的文字填上，要逐字一致', 'error');
  try {
    await post('/api/generate', {
      file: $('#fileSel').value,
      book_name: $('#bookName').value,
      volumes: [...state.sel],
      ref_audio: state.refAudio,
      ref_text: refText,
      voice_mode: state.voice.mode,
      speaker: state.voice.speaker,
      instruct: state.voice.instruct,
      profile: custom ? '' : state.profileId,
    });
    $('#dock').classList.add('is-open');
    startPolling();
    toast('已开始生成，进度在底部');
  } catch (e) { toast(e.message, 'error'); }
};
$('#btnStop').onclick = async () => {
  try { toast((await post('/api/stop')).message); } catch (e) { toast(e.message, 'error'); }
};

// ─────────────────────────── 书库 ───────────────────────────
async function refreshBooks() {
  try {
    state.books = (await api('/api/books')).books;
    renderLibrary();
  } catch { }
}

function renderLibrary() {
  const box = $('#libList');
  $('#bookCount').hidden = !state.books.length;
  $('#bookCount').textContent = state.books.length;
  if (!state.books.length) {
    box.innerHTML = `<div class="card"><div class="empty-sm">书库是空的。<a href="#" id="goGen">去做第一本书</a></div></div>`;
    const a = $('#goGen');
    if (a) a.onclick = e => { e.preventDefault(); setView('generate'); };
    return;
  }
  const jobDir = state.job && state.job.book_dir;
  box.innerHTML = state.books.map(b => {
    const busy = state.running;
    const isRunning = busy && b.dir === jobDir;
    const hasAudio = b.done > 0 || b.full_mp3_exists;
    let main;
    if (isRunning) main = '<button class="btn btn-primary" disabled>生成中…</button>';
    else if (b.status === 'done' && b.asm_stale) main = '<button class="btn btn-primary" data-resume="1">按新设置重新拼接</button>';
    else if (b.status === 'done') main = '<button class="btn btn-ghost" disabled>已完成</button>';
    else main = '<button class="btn btn-primary" data-resume="1">继续生成</button>';
    const bad = b.status === 'error';
    return `<div class="lib-card ${isRunning ? 'is-running' : ''}" data-dir="${esc(b.dir)}" data-name="${esc(b.name)}">
      <div class="lib-main">
        <div class="row" style="gap:8px">
          <span class="lib-name" title="${esc(b.name)}">${esc(b.name)}</span>
          <span class="badge" data-s="${esc(b.status)}">${isRunning ? '生成中' : (STATUS_TEXT[b.status] || b.status)}</span>
        </div>
        <div class="lib-meta">
          <span class="lib-bar"><i style="width:${(b.ratio * 100).toFixed(1)}%"></i></span>
          <span>${b.done}/${b.total} 章</span>
          <span>${fmtChars(b.chars)}</span>
          <span>声音：${esc(b.voice_label)}</span>
          <span>${esc((b.created || '').slice(0, 10))}</span>
        </div>
        ${b.asm_stale ? '<div class="lib-note">语速、段间静音或音质设置改过了。重新拼接很快，不用重新生成。</div>' : ''}
        ${bad ? '<div class="lib-note">上次生成出错了，日志在底部。点「继续生成」会从断点接着做。</div>' : ''}
      </div>
      <div class="lib-actions">
        <button class="btn btn-ghost" data-listen="1" ${hasAudio ? '' : 'disabled'}>
          <svg viewBox="0 0 24 24"><path d="M7 4l12 8-12 8z"/></svg>试听
        </button>
        ${main}
        <button class="btn btn-ghost" data-copy="1" title="复制这本书的文件夹路径">
          <svg viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5h10"/></svg>复制路径
        </button>
        <button class="btn btn-danger-ghost" data-del="1" ${busy ? 'disabled' : ''}>删除</button>
      </div>
    </div>`;
  }).join('');

  // 卡片上的按钮随状态增减（已完成的书没有「继续生成」），绑定事件前逐个判空
  const bind = (sel, root, fn) => { const el = $(sel, root); if (el) el.onclick = fn; };
  $$('#libList .lib-card').forEach(card => {
    const dir = card.dataset.dir, name = card.dataset.name;
    bind('[data-listen]', card, () => openListen(dir, name));
    bind('[data-copy]', card, () => copyPath(dir, '《' + name + '》的路径'));
    bind('[data-resume]', card, async () => {
      try { await post('/api/resume', { dir }); $('#dock').classList.add('is-open'); startPolling(); }
      catch (e) { toast(e.message, 'error'); }
    });
    bind('[data-del]', card, e => armButton(e.currentTarget, '删除', async () => {
      try {
        await post('/api/delete-book', { dir, dirname: dir.split(/[\\/]/).pop() });
        toast(`已删除《${name}》`);
        await refreshBooks();
      } catch (err) { toast('删除失败：' + err.message, 'error'); }
    }));
  });
}

$('#btnRefresh').onclick = refreshBooks;
$('#btnCopyOut').onclick = () => copyPath(state.outputDir, '输出目录的路径');

// ─────────────────────────── 任务状态 ───────────────────────────
function startPolling() {
  state.seq = 0;
  $('#log').textContent = '';
  if (state.timer) clearInterval(state.timer);
  state.timerMs = 1200;
  state.timer = setInterval(poll, 1200);
  poll();
}

async function poll() {
  let s;
  try { s = await api('/api/status?since=' + state.seq); } catch { return; }
  state.seq = s.seq;
  state.job = s;
  const wasRunning = state.running;
  state.running = s.running;

  if (s.log && s.log.length) {
    const el = $('#log');
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    el.textContent += (el.textContent ? '\n' : '') + s.log.join('\n');
    if (atBottom) el.scrollTop = el.scrollHeight;
  }

  $('#jobDot').dataset.state = s.state;
  $('#jobTitle').textContent = JOB_TITLE[s.state] || s.state;
  if (s.book) {
    const parts = [];
    if (s.chapter_total) parts.push(`第 ${s.chapter}/${s.chapter_total} 章`);
    if (s.seg_total) parts.push(`${s.seg_done}/${s.seg_total} 段`);
    if (s.audio_sec) parts.push(`已生成 ${(s.audio_sec / 60).toFixed(1)} 分钟`);
    if (s.elapsed) parts.push(`用时 ${fmtTime(s.elapsed)}`);
    $('#jobSub').textContent = `${s.book} · ${parts.join(' · ')}`;
  } else {
    $('#jobSub').textContent = s.message || '';
  }
  const pct = s.chapter_total
    ? ((s.chapter - 1 + (s.seg_total ? s.seg_done / s.seg_total : 0)) / s.chapter_total * 100) : 0;
  $('#progFill').style.width = Math.min(100, Math.max(0, pct)).toFixed(1) + '%';
  $('#progPct').textContent = s.chapter_total ? Math.round(pct) + '%' : '';

  $('#btnStop').disabled = !s.running;
  $('#btnStart').disabled = s.running;
  syncLock(s.running);

  const canListen = !s.running && s.state === 'done' && s.book_dir
    && state.books.some(b => b.dir === s.book_dir && (b.done > 0 || b.full_mp3_exists));
  $('#btnDockListen').hidden = !canListen;

  // 任务刚结束：书库、页签上的数字都要跟着变
  if (wasRunning && !s.running) await refreshBooks();
  // 不在跑的时候不用盯着那么紧
  const want = s.running ? 1200 : 3000;
  if (state.timer && state.timerMs !== want) {
    clearInterval(state.timer);
    state.timerMs = want;
    state.timer = setInterval(poll, want);
  }
}

// 生成进行中：会改参数、改词表的控件全部锁住（服务端同样会拒绝，这里是让界面自己说清楚）
let wasLocked = false;
const LOCKED = '#settingsGrid input, #settingsGrid select, #btnSaveSettings, #btnResetSettings, '
  + '#btnPolySave, #btnPolyAdd, #btnPolyAddExc, #btnPolyExamples, #btnPolyPresets, #btnRwScan, #btnRwApply, '
  + '#btnProfileSave, #btnProfileUpdate, #btnProfileDel, #btnTry, #tryText';

function syncLock(running) {
  $$(LOCKED).forEach(el => { el.disabled = running; });
  if (!running) {
    // 解锁后各按钮回到"看当前选择"的状态
    syncProfileButtons();
    $('#btnProfileSave').disabled = false;
    if (rwItems.length) renderRwHead();
    if (state.settings) markSettingsDirty(true);
    if ($('#rwInfo').textContent.startsWith('生成中')) $('#rwInfo').textContent = '';
  } else if (state.view === 'settings') {
    $('#settingsStatus').textContent = '生成中，设置暂时锁定；停止后可以修改';
  }
  if (wasLocked !== running) { wasLocked = running; renderLibrary(); }
}

$('#dockToggle').onclick = () => $('#dock').classList.toggle('is-open');
$('#btnDockListen').onclick = e => { e.stopPropagation(); if (state.job) openListen(state.job.book_dir, ''); };
$('#btnDock').onclick = e => { e.stopPropagation(); $('#dock').classList.toggle('is-open'); };

// ─────────────────────────── 设置 ───────────────────────────
async function loadSettings() {
  try {
    state.settings = await api('/api/settings');
    renderSettings(state.settings);
  } catch (e) { toast('读取设置失败：' + e.message + '（请按 Ctrl+F5 强制刷新一次）', 'error'); }
}

function setRowHtml(s, k) {
  const m = s.meta[k], r = s.ranges[k] || [0, 0], v = s.values[k];
  const tag = `<span class="tag" data-i="${m.impact}" title="${esc(IMPACT_TEXT[m.impact])}">${esc(IMPACT_TEXT[m.impact])}</span>`;
  let ctrl = '';
  if (s.types[k] === 'bool') {
    ctrl = `<span class="switch"><input type="checkbox" id="set-${k}" ${v ? 'checked' : ''} aria-label="${esc(m.label)}"><i></i></span>`;
  } else if (s.choices[k]) {
    ctrl = `<select id="set-${k}" aria-label="${esc(m.label)}">` + s.choices[k].map(o =>
      `<option value="${esc(o)}" ${String(v) === String(o) ? 'selected' : ''}>${esc(o)}</option>`).join('') + '</select>';
  } else {
    const slider = m.step && !Number.isInteger(m.step) && (r[1] - r[0]) <= 100
      ? `<input type="range" id="rng-${k}" min="${r[0]}" max="${r[1]}" step="${m.step}" value="${v}" aria-label="${esc(m.label)}">` : '';
    ctrl = `${slider}<input type="number" id="set-${k}" min="${r[0]}" max="${r[1]}" step="${m.step || 1}" value="${v}" aria-label="${esc(m.label)}">`;
  }
  let help = esc(m.help);
  if (k === 'batch_size') {
    help += `<div class="row" style="margin-top:6px"><button class="btn btn-ghost btn-sm" id="btnSuggestBatch" type="button">按显存推荐</button>
      <span class="hint" style="margin:0">${esc((s.gpu && s.gpu.note) || '')}</span></div>`;
  }
  return `<div class="set-row" data-k="${k}">
    <div class="set-top"><span class="set-label">${esc(m.label)}${tag}</span><span class="set-ctrl">${ctrl}</span></div>
    <div class="set-help">${help}</div>
  </div>`;
}

function renderSettings(s) {
  const order = Object.keys(s.meta);
  $('#settingsGrid').innerHTML = s.groups.map(g => {
    const keys = order.filter(k => s.meta[k].group === g.name);
    if (!keys.length) return '';
    return `<div class="card"><div class="card-head"><h2>${esc(g.name)}</h2><span class="head-note">${esc(g.hint)}</span></div>
      <div class="card-body" style="padding:0">${keys.map(k => setRowHtml(s, k)).join('')}</div></div>`;
  }).join('');
  state.settingsDirty = false;
  markSettingsDirty(false);

  $$('#settingsGrid .set-row').forEach(row => {
    const k = row.dataset.k;
    const inp = $('#set-' + k), rng = $('#rng-' + k);
    const on = () => {
      if (rng && inp.value !== '' && Number(inp.value) >= +rng.min && Number(inp.value) <= +rng.max) rng.value = inp.value;
      checkSettingsDirty();
    };
    inp.oninput = on; inp.onchange = on;
    if (rng) rng.oninput = () => { inp.value = rng.value; checkSettingsDirty(); };
  });
  const sb = $('#btnSuggestBatch');
  if (sb) sb.onclick = () => {
    const g = state.settings.gpu;
    if (g && g.suggested_batch) { $('#set-batch_size').value = g.suggested_batch; checkSettingsDirty(); }
  };
  syncLock(state.running);
}

function readSetting(k) {
  const s = state.settings, el = $('#set-' + k);
  if (!el) return undefined;
  if (s.types[k] === 'bool') return el.checked;
  if (s.choices[k]) return el.value;
  const n = el.value === '' ? NaN : Number(el.value);      // 空着不算 0
  return Number.isFinite(n) ? n : NaN;
}

function checkSettingsDirty() { markSettingsDirty(true); }

function markSettingsDirty(compare) {
  const s = state.settings;
  if (!s) return;
  let dirty = false, bad = '';
  $$('#settingsGrid .set-row').forEach(row => {
    const k = row.dataset.k;
    const now = readSetting(k);
    if (typeof now === 'number' && Number.isNaN(now)) bad = s.meta[k].label;
    const changed = compare && String(now) !== String(s.values[k]);
    row.classList.toggle('is-changed', !!changed);
    if (changed) dirty = true;
  });
  state.settingsDirty = dirty;
  $('#settingsDirty').hidden = !dirty;
  $('#btnSaveSettings').disabled = state.running || !dirty;
  $('#settingsStatus').textContent = bad ? `「${bad}」要填一个数字` : '';
}

$('#btnSaveSettings').onclick = async () => {
  const body = {}, s = state.settings;
  for (const k of Object.keys(s.meta)) body[k] = readSetting(k);
  if (Object.values(body).some(v => typeof v === 'number' && Number.isNaN(v))) return toast('有参数不是数字，请检查', 'error');
  const changed = Object.keys(s.meta).filter(k => String(body[k]) !== String(s.values[k]));
  try {
    const r = await post('/api/settings', body);
    const prev = state.settings;
    state.settings = r.settings;
    renderSettings(r.settings);
    renderGoChips();
    refreshBooks();
    const by = i => changed.filter(k => prev.meta[k].impact === i).map(k => prev.meta[k].label);
    const a = by('regen'), b = by('remux');
    toast('已保存'
      + (a.length ? `。${a.join('、')}需要重新生成：已有的书点「继续生成」会按新设置重做` : '')
      + (b.length ? `。${b.join('、')}已生效：已完成的书在书库里点「重新拼接」即可` : '')
      + (!a.length && !b.length ? '' : ''));
  } catch (e) { toast(e.message, 'error'); }
};

$('#btnResetSettings').onclick = () => {
  const d = state.settings.defaults;
  $$('#settingsGrid .set-row').forEach(row => {
    const k = row.dataset.k, el = $('#set-' + k), rng = $('#rng-' + k);
    if (d[k] === undefined) return;
    if (state.settings.types[k] === 'bool') el.checked = !!d[k]; else el.value = d[k];
    if (rng) rng.value = d[k];
  });
  markSettingsDirty(true);
};

// ─────────────────────────── 多音字词表 ───────────────────────────
let polyEntries = [];          // 规则：{word, say, note, enabled}
let polyProtect = [];          // 例外：{word, note, enabled}
let polyDirty = false;

const copyRule = e => ({ word: e.word || '', say: e.say || '', note: e.note || '', enabled: e.enabled !== false });
const copyExc = e => ({ word: e.word || '', note: e.note || '', enabled: e.enabled !== false });
function polyFromServer(r) {
  polyEntries = (r.entries || []).map(copyRule);
  polyProtect = (r.protect || []).map(copyExc);
  state.poly = r;
  polyDirty = false;
  $('#polyCount').textContent = r.enabled;
  $('#polyCount').hidden = !r.enabled;
}

async function loadPoly() {
  try { polyFromServer(await api('/api/polyphone')); renderPoly(); }
  catch (e) { toast('读取词表失败：' + e.message, 'error'); }
}

function polyShown() {
  const filter = $('#polyFilter').value || 'all';
  const q = $('#polySearch').value.trim().toLowerCase();
  const out = [];
  polyEntries.forEach((e, i) => out.push({ kind: 'rule', i, e }));
  polyProtect.forEach((e, i) => out.push({ kind: 'exception', i, e }));
  return out
    .filter(r => filter === 'all' || r.kind === filter)
    .filter(r => !q || [r.e.word, r.e.say, r.e.note].some(v => (v || '').toLowerCase().includes(q)))
    .sort((a, b) => a.e.word.localeCompare(b.e.word, 'zh'));
}

function renderPoly() {
  const shown = polyShown();
  const total = polyEntries.length + polyProtect.length;
  $('#polyStats').textContent = `${polyEntries.length} 条规则 · ${polyProtect.length} 条例外`
    + (polyDirty ? ' · 有改动没保存' : '');
  $('#polyCount').textContent = polyEntries.filter(e => e.enabled && e.word).length;
  $('#polyCount').hidden = !$('#polyCount').textContent || $('#polyCount').textContent === '0';
  const dup = polyEntries.filter(e => e.word && polyProtect.some(p => p.word === e.word)).length;
  $('#polyDup').hidden = !dup;
  $('#polyDup').textContent = `有 ${dup} 个词同时写在规则和例外里。保存时会留下规则、去掉那条例外。`;
  const allOn = shown.length > 0 && shown.every(r => r.e.enabled);
  $('#polyHeadEn').checked = allOn;
  $('#polyHeadEn').indeterminate = shown.some(r => r.e.enabled) && !allOn;

  $('#polyRows').innerHTML = shown.map(r => {
    const e = r.e;
    const tag = r.kind === 'rule'
      ? '<span class="rw-kind" data-k="pair">规则</span>' : '<span class="rw-kind" data-k="exception">例外</span>';
    return `<tr data-kind="${r.kind}" data-i="${r.i}" class="${e.enabled ? '' : 'is-off'}">
      <td><input type="checkbox" class="pm-en" ${e.enabled ? 'checked' : ''} aria-label="启用"></td>
      <td>${tag}</td>
      <td><input type="text" class="pm-word" value="${esc(e.word)}" placeholder="词" spellcheck="false" aria-label="词"></td>
      <td>${r.kind === 'rule'
        ? `<input type="text" class="pm-say" value="${esc(e.say)}" placeholder="同音写法" spellcheck="false" aria-label="读作">`
        : '<span class="text-3">保持原样</span>'}</td>
      <td><input type="text" class="pm-note poly-note-in" value="${esc(e.note)}" placeholder="备注" spellcheck="false" aria-label="备注"></td>
      <td><button class="btn btn-ghost poly-del" type="button" title="删除这一行" aria-label="删除">✕</button></td>
    </tr>`;
  }).join('') || `<tr><td colspan="6" class="empty-sm">${total ? '没有符合条件的词' : '词表是空的。可以「载入常用词」开始，或用下面的「智能建议」扫一遍书稿。'}</td></tr>`;

  $$('#polyRows tr[data-kind]').forEach(tr => {
    const kind = tr.dataset.kind, i = +tr.dataset.i;
    const arr = kind === 'rule' ? polyEntries : polyProtect;
    const q = s => tr.querySelector(s);
    q('.pm-en').onchange = () => { arr[i].enabled = q('.pm-en').checked; polyDirty = true; renderPoly(); };
    q('.pm-word').oninput = () => { arr[i].word = q('.pm-word').value.trim(); polyDirty = true; };
    // 单字规则（地→的）会影响全文：自动把该字的预置例外补进例外表
    q('.pm-word').onchange = () => {
      const w = arr[i].word, ps = (state.poly && state.poly.presets) || {};
      if (kind !== 'rule' || w.length !== 1 || !ps[w]) return;
      const have = new Set([...polyProtect.map(e => e.word), ...polyEntries.map(e => e.word)]);
      const add = (ps[w] || []).filter(x => !have.has(x));
      if (!add.length) return;
      polyProtect = add.map(x => ({ word: x, note: '配单字规则自动加的例外', enabled: true })).concat(polyProtect);
      polyDirty = true; renderPoly();
      toast(`「${w}」是单字规则，会改到全文。已自动加 ${add.length} 条例外，免得「${w}方」这类词被改坏`);
    };
    q('.pm-note').oninput = () => { arr[i].note = q('.pm-note').value; polyDirty = true; };
    if (q('.pm-say')) q('.pm-say').oninput = () => { arr[i].say = q('.pm-say').value.trim(); polyDirty = true; };
    q('.poly-del').onclick = () => { arr.splice(i, 1); polyDirty = true; renderPoly(); };
  });
}

$('#polyFilter').onchange = renderPoly;
$('#polySearch').oninput = renderPoly;
$('#polySearch').onkeydown = e => { if (e.key === 'Escape') { e.target.value = ''; renderPoly(); } };
$('#polyHeadEn').onchange = e => {
  const on = e.target.checked;
  polyShown().forEach(r => { r.e.enabled = on; });
  polyDirty = true; renderPoly();
};

function addRow(kind) {
  (kind === 'rule' ? polyEntries : polyProtect).unshift(kind === 'rule'
    ? { word: '', say: '', note: '', enabled: true } : { word: '', note: '', enabled: true });
  polyDirty = true;
  $('#polyFilter').value = 'all'; $('#polySearch').value = '';
  renderPoly();
  const first = $('#polyRows .pm-word'); if (first) first.focus();
}
$('#btnPolyAdd').onclick = () => addRow('rule');
$('#btnPolyAddExc').onclick = () => addRow('exception');

$('#btnPolyExamples').onclick = () => {
  const ex = (state.poly && state.poly.examples) || [];
  const have = new Set(polyEntries.map(e => e.word));
  const add = ex.map(copyRule).filter(e => !have.has(e.word));
  if (!add.length) return toast('常用词已经在词表里了');
  // 同一个词不能同时是规则和例外：示例若在例外里，就移到规则
  polyProtect = polyProtect.filter(e => !add.some(a => a.word === e.word));
  polyEntries = add.concat(polyEntries);
  polyDirty = true; renderPoly();
  toast(`加了 ${add.length} 条常用词。看一眼没问题就点「保存词表」`);
};

$('#btnPolyPresets').onclick = () => {
  const ps = (state.poly && state.poly.presets) || {};
  const have = new Set([...polyProtect.map(e => e.word), ...polyEntries.map(e => e.word)]);
  const add = [];
  Object.keys(ps).forEach(ch => (ps[ch] || []).forEach(w => {
    if (!have.has(w)) { add.push({ word: w, note: ch === '地' ? 'dì' : 'dé', enabled: true }); have.add(w); }
  }));
  if (!add.length) return toast('这些词已经在词表里了');
  polyProtect = add.concat(polyProtect);
  polyDirty = true; renderPoly();
  toast(`加了 ${add.length} 条例外。它只在词表里有单字规则「地→的」时才用得上`);
};

$('#polyImport').onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  try {
    const r = await post('/api/polyphone/import', { text: await f.text(), format: 'auto' });
    if (!r.count) return toast('没认出词条。规则写成「词=替换」，例外每行一个词', 'error');
    const rMap = new Map(polyEntries.map(x => [x.word, x])), pMap = new Map(polyProtect.map(x => [x.word, x]));
    (r.entries || []).forEach(x => rMap.set(x.word, copyRule(x)));
    (r.protect || []).forEach(x => pMap.set(x.word, copyExc(x)));
    polyEntries = [...rMap.values()]; polyProtect = [...pMap.values()];
    polyDirty = true; renderPoly();
    toast(`导入：规则 ${r.entries.length} 条 · 例外 ${r.protect.length} 条。记得点「保存词表」`);
  } catch (err) { toast('导入失败：' + err.message, 'error'); }
  e.target.value = '';
};

// 导出：有未保存的改动就导出当前编辑的内容，否则直接下载服务端文件
function polyText() {
  const one = s => String(s || '').replace(/[\t\n\r#]/g, ' ').trim();
  const L = ['# 多音字词表（改完可以直接导回）', '# 规则：词=替换写法    例外：只写词', '# 行首加 - 表示停用；# 后面是备注', '# ---- 规则 ----'];
  polyEntries.forEach(e => { if (e.word && e.say) L.push(`${e.enabled ? '' : '-'}${one(e.word)}=${one(e.say)}\t# ${one(e.note)}`); });
  L.push('# ---- 例外 ----');
  polyProtect.forEach(e => { if (e.word) L.push(`${e.enabled ? '' : '-'}${one(e.word)}\t# ${one(e.note)}`); });
  return L.join('\n') + '\n';
}
$('#btnPolyExportTxt').onclick = e => { if (polyDirty) { e.preventDefault(); downloadText('多音字词表.txt', polyText()); } };
$('#btnPolyExportJson').onclick = e => {
  if (polyDirty) { e.preventDefault(); downloadText('多音字词表.json', JSON.stringify({ entries: polyEntries, protect: polyProtect }, null, 1), 'application/json;charset=utf-8'); }
};

$('#btnPolySave').onclick = async () => {
  if (polyEntries.some(e => e.word && !e.say)) return toast('有规则只写了词、没写「读作」', 'error');
  try {
    const r = await post('/api/polyphone', { entries: polyEntries, protect: polyProtect });
    polyFromServer(r); renderPoly();
    toast(`已保存：规则 ${r.enabled} 条 · 例外 ${r.protect_enabled} 条`
      + (r.dropped || r.added ? `（去掉 ${r.dropped} 条重复的例外，自动补 ${r.added} 条）` : '')
      + ((r.enabled || r.protect_enabled) ? '。已有的书下次会按新读音重做' : ''));
  } catch (e) { toast('保存失败：' + e.message, 'error'); }
};

$('#btnPolyTest').onclick = async () => {
  const text = $('#polyTestIn').value.trim();
  if (!text) return toast('先输入一句话', 'error');
  try {
    const r = await post('/api/polyphone/test', { text, entries: polyEntries, protect: polyProtect });
    let html = esc(r.result);
    const says = [...new Set(polyEntries.filter(e => e.enabled && e.say).map(e => e.say))].sort((a, b) => b.length - a.length);
    if (says.length) {
      const pat = new RegExp(says.map(s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|'), 'g');
      html = html.replace(pat, m => `<span class="hit">${m}</span>`);
    }
    $('#polyTestOut').innerHTML = html;
    $('#polyTestOut').hidden = false;
    const bits = [];
    if (r.count) bits.push(`替换 ${r.count} 处：${r.hits.map(([w, n]) => `${esc(w)}×${n}`).join('、')}`);
    if (r.protected.length) bits.push(`保持原样：${r.protected.map(([w]) => esc(w)).join('、')}`);
    $('#polyTestInfo').textContent = (bits.length ? bits.join('　') : '这句话里没有命中词表') + (polyDirty ? '（用的是没保存的改动）' : '');
  } catch (e) { toast(e.message, 'error'); }
};
$('#polyTestIn').onkeydown = e => { if (e.key === 'Enter') $('#btnPolyTest').click(); };

// ─────────────────────────── 智能建议 ───────────────────────────
const RW_KIND = { pair: '多音字', pos: '地/得', exception: '例外' };
let rwItems = [], rwSelected = new Set();

function renderRwRows() {
  $('#rwRows').innerHTML = rwItems.map(it => {
    const id = rwItems.indexOf(it);
    const sug = it.kind === 'exception' ? '<span class="text-3">保持原样</span>' : `<b>${esc(it.suggest)}</b>`;
    return `<tr data-id="${id}" class="${it.exists ? 'rw-done' : ''}">
      <td><input type="checkbox" class="rw-cb" ${rwSelected.has(id) ? 'checked' : ''} aria-label="选择"></td>
      <td><span class="rw-kind" data-k="${it.kind}">${RW_KIND[it.kind] || esc(it.kind)}</span></td>
      <td><b>${esc(it.word)}</b>${it.exists ? ' <span class="text-3">（已在词表）</span>' : ''}</td>
      <td>${sug}</td>
      <td>${it.count}</td>
      <td class="text-3">${esc(it.reason)}</td>
      <td class="poly-sample" title="${esc(it.sample)}">…${esc(it.sample)}…</td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" class="empty-sm">没有发现可能读错的词</td></tr>';
  $$('#rwRows .rw-cb').forEach(cb => cb.onchange = () => {
    const id = +cb.closest('tr').dataset.id;
    cb.checked ? rwSelected.add(id) : rwSelected.delete(id);
    renderRwHead();
  });
  renderRwHead();
  $('#rwWrap').hidden = !rwItems.length;
}

function renderRwHead() {
  const n = rwSelected.size;
  $('#rwHead').checked = rwItems.length > 0 && n === rwItems.length;
  $('#rwHead').indeterminate = n > 0 && n < rwItems.length;
  $('#btnRwApply').disabled = !n;
  $('#btnRwApply').textContent = n ? `加入词表（${n}）` : '加入词表';
}

$('#btnRwScan').onclick = async () => {
  const file = $('#rwScanFile').value;
  if (!file) return toast('先选一本电子书', 'error');
  $('#rwInfo').textContent = '扫描中，第一次要几秒钟加载词典…';
  $('#btnRwScan').disabled = true;
  try {
    const r = await post('/api/rewrite/scan', { file });
    rwItems = r.items || []; rwSelected = new Set();
    const n = k => rwItems.filter(x => x.kind === k).length;
    $('#rwInfo').textContent = `${r.source}：共 ${r.chars.toLocaleString()} 字，${r.seconds} 秒扫完。`
      + `建议 ${rwItems.length} 条（多音字 ${n('pair')} · 地/得 ${n('pos')} · 例外 ${n('exception')}）`;
    renderRwRows();
  } catch (e) { $('#rwInfo').textContent = '扫描失败：' + e.message; }
  finally { $('#btnRwScan').disabled = state.running; }
};
$('#rwHead').onchange = e => { rwSelected = e.target.checked ? new Set(rwItems.map((_, i) => i)) : new Set(); renderRwRows(); };
$('#btnRwAll').onclick = () => { rwSelected = new Set(rwItems.map((_, i) => i)); renderRwRows(); };
$('#btnRwNone').onclick = () => { rwSelected = new Set(); renderRwRows(); };
$('#btnRwApply').onclick = async () => {
  const picked = [...rwSelected].map(i => rwItems[i]).filter(Boolean);
  try {
    const r = await post('/api/rewrite/apply', { items: picked });
    polyFromServer(r); renderPoly();
    picked.forEach(it => { it.exists = true; });
    rwSelected = new Set(); renderRwRows();
    toast(`已加入：规则 +${r.added_rules} 条 · 例外 +${r.added_exceptions} 条`);
  } catch (e) { toast(e.message, 'error'); }
};

// ─────────────────────────── 启动 ───────────────────────────
(async function init() {
  const q = new URLSearchParams(location.search);
  applyTheme(THEMES.includes(q.get('theme')) ? q.get('theme') : (localStorage.getItem('ab-theme') || 'auto'),
    !THEMES.includes(q.get('theme')));
  try {
    const b = await api('/api/bootstrap');
    state.files = b.files;
    state.books = b.books;
    state.settings = b.settings;
    renderSettings(b.settings);
    state.profiles = (b.profiles && b.profiles.profiles) || [];
    state.job = b.job;
    state.outputDir = b.output_dir || '';
    $('#outputDir').textContent = state.outputDir;
    renderFileSelect();
    renderLibrary();
    initRef(b);
    renderVoiceModes(b.voices);
    renderProfiles();
    renderGoChips();
    setView(q.get('view'));
    if (b.job && b.job.state !== 'idle') {
      $('#log').textContent = (b.job.log || []).join('\n');
      state.seq = b.job.seq;
      if (b.job.running) $('#dock').classList.add('is-open');
    }
    state.timerMs = 3000;
    state.timer = setInterval(poll, 3000);
    poll();
  } catch (e) {
    toast('初始化失败：' + e.message + '（请按 Ctrl+F5 强制刷新一次）', 'error');
  }
})();
