/* Local Dots 前端逻辑——无框架。一切经 /api，前端不直连引擎。 */
"use strict";

/* 状态词表清单（#92）：分类表由后端拥有并经 GET /api/vocabulary 发布
   （任务终态 / 展示分组 settled·active / 工厂可暂停集 / 等待原因标签 /
   恢复标签），JS 只渲染，不再手工镜像。新增等待原因码在后端登记即自动
   有标签；清单未就绪时按空集降级，下次 refreshAll 重试装载。 */
const VOCAB_EMPTY = {
  settled: new Set(), active: new Set(), factoryStoppable: new Set(),
  waitReasonLabels: {}, recoveryOutcome: {}, recoveryAction: {}, agentStatusLabels: {},
};
async function loadVocabulary() {
  try {
    const v = await api("/api/vocabulary");
    const d = v.task_display || {};
    const r = v.recovery_labels || {};
    state.vocab = {
      settled: new Set(d.settled || []),
      active: new Set(d.active || []),
      factoryStoppable: new Set(v.factory_stoppable_states || []),
      waitReasonLabels: v.wait_reason_labels || {},
      recoveryOutcome: r.outcome || {},
      recoveryAction: r.action || {},
      // #93：Agent 目录状态标签——清单字段 agent_status_labels 由后端登记处发布
      // （字段缺口已在 PR 标注、后端另单）；未发布前按空表降级，渲染如实回退原状态码
      agentStatusLabels: v.agent_status_labels || {},
    };
  } catch { /* 401 已弹登录；网络错误保持空集，下次刷新重试 */ }
}
function vocab() { return state.vocab || VOCAB_EMPTY; }
function ensureVocabulary() { return state.vocab ? Promise.resolve() : loadVocabulary(); }
const H = (id) => document.getElementById(id);

const state = {
  token: localStorage.getItem("ld_token") || "",
  vocab: null,             // #92：状态词表清单（登录后从 /api/vocabulary 装载；null=未就绪）
  history: [],
  es: null,
  panel: "chat",
  busy: false,
  seenNotifs: new Set(),  // 任务通知卡去重（票 10，上限 200 FIFO 淘汰）
  openDetails: new Set(),  // 已展开的任务详情：自动刷新全量重建后按此集合恢复，不再收起
  detailCache: new Map(),   // 展开时的完整任务对象（含 runs/notifications）：重建恢复优先用它，不再重新 fetch
  activeConv: null,          // 票 13：选中的对话 conversation_id（null=未选，全量显示）
  convTaskIds: new Set(),   // 票 13：当前对话派发过的 task_id（筛选域）
  factoryFilter: "all",     // #168：代理工作台筛选（all|running|attention|done；自动刷新后保持）
};

/* ---------- 聊天记录持久化（方案 A）：localStorage，刷新页面不丢对话 ---------- */
const HISTORY_KEY = "ld_chat_history";
function loadHistory() {
  try {
    const arr = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
    if (Array.isArray(arr)) {
      state.history = arr.filter(
        (m) => m && typeof m.content === "string" && (m.role === "user" || m.role === "assistant")
      ).map((m) => ({ role: m.role, content: m.content })).slice(-16);
    }
  } catch { state.history = []; }
}
function saveHistory() {
  localStorage.setItem(HISTORY_KEY, JSON.stringify(state.history));
}
function restoreChatUI() {
  for (const m of state.history) addMsg(m.role, m.content);
  // 聊天页默认对齐最下方：恢复历史后滚到最新消息
  const w = H("wrap");
  if (w) w.scrollTo({ top: w.scrollHeight, behavior: "smooth" });
}
loadHistory();

/* #168 安全修复：纯字符串转义（不经 DOM 序列化）。浏览器 textContent→innerHTML
   只转义 & < > 不转义引号，动态值进 title 等属性时可被引号逃逸；这里显式转义
   引号（" 与 '），文本节点上下文无害（实体在文本中正常解码回原字符）。 */
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
/* ---------- 零依赖 Markdown 渲染（票 10）：先 esc 再转换，链接 URL 白名单 ---------- */
function mdSafeUrl(u) {
  const s = String(u || "").trim();
  if (/^https?:\/\//i.test(s)) return s;
  if (s.toLowerCase().startsWith("mailto:")) return s;
  if (s === "#" || s.startsWith("/")) return s;
  return "#";
}
function mdInline(t) {
  let x = t;
  x = x.replace(/`([^`\n]+)`/g, (m, c) => "<code>" + c + "</code>");
  x = x.replace(/\*\*([^*\n]+)\*\*/g, (m, b) => "<b>" + b + "</b>");
  x = x.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, (m, pre, i) => pre + "<i>" + i + "</i>");
  x = x.replace(/\[([^\]\n]+)\]\(([^)\n]+)\)/g, (m, label, url) =>
    '<a href="' + mdSafeUrl(url) + '" target="_blank" rel="noopener">' + label + "</a>");
  return x;
}
function mdToHtml(src) {
  const lines = String(src == null ? "" : src).split("\n").map((l) => esc(l));
  let html = "";
  let para = [];
  let list = null;
  let fence = false;
  let code = "";
  const flushPara = () => { if (para.length) { html += "<p>" + para.join("<br>") + "</p>"; para = []; } };
  const flushList = () => {
    if (!list) return;
    html += "<" + list.type + ">" + list.items.map((it) => "<li>" + mdInline(it) + "</li>").join("") + "</" + list.type + ">";
    list = null;
  };
  const flushBoth = () => { flushPara(); flushList(); };
  for (const raw of lines) {
    if (/^```/.test(raw)) {
      if (fence) { html += '<pre class="md-pre"><code>' + code + "</code></pre>"; code = ""; fence = false; }
      else { flushBoth(); fence = true; }
      continue;
    }
    if (fence) { code += (code ? "\n" : "") + raw; continue; }
    if (!raw.trim()) { flushBoth(); continue; }
    const h = raw.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      flushBoth();
      const lvl = Math.min(h[1].length + 2, 6);
      html += "<h" + lvl + ' class="md-h">' + mdInline(h[2]) + "</h" + lvl + ">";
      continue;
    }
    const li = raw.match(/^(?:[-*\u2022]|\d+[.)])\s+(.*)$/);
    if (li) {
      flushPara();
      const type = /^\d/.test(raw) ? "ol" : "ul";
      if (!list || list.type !== type) { flushList(); list = { type, items: [] }; }
      list.items.push(mdInline(li[1]));
      continue;
    }
    flushList();
    para.push(raw);
  }
  if (fence && code) html += '<pre class="md-pre"><code>' + code + "</code></pre>";
  flushBoth();
  return html;
}


async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers);
  headers["Authorization"] = "Bearer " + state.token;
  if (opts.body != null) headers["Content-Type"] = "application/json";
  const r = await fetch(path, Object.assign({}, opts, { headers }));
  if (r.status === 401) {
    showLogin("Token 失效，请重新输入");
    throw new Error("401");
  }
  if (!r.ok) throw new Error(r.status + " " + (await r.text().catch(() => "")));
  return r.status === 204 ? null : r.json();
}

/* ---------- 登录 ---------- */
function showLogin(msg) {
  if (msg) H("login-err").textContent = msg;
  H("login").classList.remove("hidden");
}
function hideLogin() { H("login").classList.add("hidden"); }

async function tryLogin(token) {
  state.token = token;
  localStorage.setItem("ld_token", token);
  await api("/api/health");
  hideLogin();
  connectSSE();
  await ensureVocabulary();  // #92：先装词表清单，首屏即按清单渲染
  refreshAll();
  startPolling();
  restoreChatUI();
  migrateLegacyHistory();
}

H("login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  H("login-err").textContent = "";
  const t = H("login-token").value.trim();
  if (!t) return;
  tryLogin(t).catch(() => showLogin("连接失败：检查服务是否运行（127.0.0.1:8000）与 Token"));
});
H("btn-logout").addEventListener("click", () => {
  localStorage.removeItem("ld_token");
  localStorage.removeItem(HISTORY_KEY);
  location.reload();
});

/* ---------- SSE 状态推送 ---------- */
function connectSSE() {
  if (state.es) state.es.close();
  const es = new EventSource("/api/events?token=" + encodeURIComponent(state.token));
  es.onopen = () => { setConn(true); catchUp(); };
  es.onerror = () => setConn(false); // 浏览器自动重连
  es.onmessage = (e) => {
    let ev;
    try { ev = JSON.parse(e.data); } catch { return; }
    if (ev.type === "task_state") {
      refreshApprovals();
      refreshBadges();
      if (state.panel === "tasks" || state.panel === "results") refreshCurrent();
    }
    if (ev.type === "notification") chatTaskNotice(ev);
    if (ev.type === "conversation_updated") { loadConversations(); reloadConversationMessages(ev.conversation_id); }
    if (ev.type === "conversation_deleted") {
      if (state.activeConv === ev.conversation_id) newConversation();
      else loadConversations();
    }
  };
  state.es = es;
}
function setConn(ok) {
  const c = H("conn");
  c.textContent = ok ? "● 在线（SSE）" : "● 离线";
  c.classList.toggle("ok", ok);
  c.classList.toggle("bad", !ok);
}

/* ---------- 断线自愈兜底（票 07）：SSE 仅推送；手机锁屏/切后台时 EventSource 会静默断开，
     之后任务列表/审批/角标全停更。三重兜底：
     ① SSE 重连即补齐错过状态（onopen 里的 catchUp）；
     ② 周期轮询兜底 —— 即便 SSE 全断，POLL_MS 内必补齐；
     ③ 页面前台返回 / 亮屏唤醒时立即补齐。 ---------- */
const POLL_MS = 10000;
let pollTimer = null;
function catchUp() { refreshAll(); loadConversations(); }
/* #168：轮询 tick 提为具名函数（可测）；工厂面板接入周期刷新——停留在工厂页
   才随 tick 刷新（refreshCurrent 按当前面板分发），切走不产生额外请求。 */
function pollTick() {
  refreshBadges();
  if (state.panel === "tasks" || state.panel === "results" || state.panel === "approvals"
    || state.panel === "agents" || state.panel === "factory") refreshCurrent();
}
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(pollTick, POLL_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) catchUp(); });
  window.addEventListener("focus", catchUp);
}
/* ---------- 聊天面板任务通知卡（SSE notification，票 10）：终态/挂起主动反馈，按 notification_id 去重 ---------- */
const NOTICE_KINDS = {
  task_completed: ["任务完成", "ok"],
  task_failed: ["任务失败", "bad"],
  task_rejected: ["任务被拒绝", "bad"],
  task_cancelled: ["任务已取消", "bad"],
  approval_requested: ["等待审批", "warn"],
};
function chatTaskNotice(ev) {
  const key = ev.notification_id || ev.task_id + ":" + ev.kind;
  if (state.seenNotifs.has(key)) return;
  if (state.seenNotifs.size >= 200) state.seenNotifs.delete(state.seenNotifs.values().next().value);
  state.seenNotifs.add(key);
  const meta = NOTICE_KINDS[ev.kind] || [ev.kind, "warn"];
  const p = ev.payload || {};
  let body;
  if (ev.kind === "task_completed") body = '<div class="tn-body md">' + mdToHtml(p.result) + "</div>";
  else if (ev.kind === "task_failed") body = '<div class="tn-body err">' + esc(p.error || "无错误明细") + "</div>";
  else if (ev.kind === "task_rejected") body = '<div class="tn-body err">' + esc(p.reject_reason || "无拒绝原因") + "</div>";
  else if (ev.kind === "task_cancelled") body = "<div class='tn-body'>Side-Effect Ledger " + (p.ledger || []).length + " 条（只追加不回滚）</div>";
  else if (ev.kind === "approval_requested") body = "<div class='tn-body'>" + esc(p.run_id || "") + "（原因 " + esc(p.wait_reason || "—") + "）</div>";
  else body = '<div class="tn-body">' + esc(JSON.stringify(p)) + "</div>";
  const isApproval = ev.kind === "approval_requested";
  const card = document.createElement("div");
  card.className = "msg assistant task-notice " + meta[1];
  card.innerHTML =
    '<div class="tn-head"><span class="status ' + meta[1] + '">' + meta[0] + '</span> ' +
    '<span class="muted">' + esc(ev.task_id || "") + "</span></div>" +
    body +
    '<div class="tn-actions"><button class="ghost">' + (isApproval ? "去审批" : "查看结果") + "</button></div>";
  card.querySelector("button").addEventListener("click", async () => {
    if (isApproval) { switchPanel("approvals"); refreshApprovals(); return; }
    // 定位模式：切面板不滚顶；结果渲染后按 task_id 精确定位到对应项（点“结果”标签的路径仍保持滚顶）
    switchPanel("results", { jumpTo: ev.task_id });
    await refreshResults(ev.task_id);
    if (!H("res-" + ev.task_id)) openTask(ev.task_id); // 极少数（被对话筛选排除）：退回任务详情
  });
  H("chat-msgs").appendChild(card);
  if (chatNearBottom()) card.scrollIntoView({ block: "end" }); // 贴近底才跟随，翻历史不被拽回
}


/* ---------- 面板切换 ---------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => switchPanel(btn.dataset.panel));
});
function switchPanel(name, opts) {
  state.panel = name;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.panel === name));
  ["chat", "tasks", "approvals", "results", "factory", "agents"].forEach((p) =>
    H("panel-" + p).classList.toggle("hidden", p !== name)
  );
  const jump = opts && opts.jumpTo;
  if (name === "tasks") refreshTasks();
  if (name === "approvals") refreshApprovals();
  // 定位模式：由调用方 await refreshResults(jump) 渲染并定位，此处不重复刷新
  if (name === "results" && !jump) refreshResults();
  if (name === "factory") refreshFactory();
  if (name === "agents") refreshAgents();
  // 默认滚动位：聊天贴底（最新消息），其余面板置顶；定位模式留给目标项 scrollIntoView，不滚顶
  const w = H("wrap");
  if (w && !jump) w.scrollTo({ top: name === "chat" ? w.scrollHeight : 0, behavior: "smooth" });
}
function refreshCurrent() {
  if (state.panel === "tasks") refreshTasks(true);
  else if (state.panel === "approvals") refreshApprovals();
  else if (state.panel === "results") refreshResults();
  else if (state.panel === "factory") refreshFactory({ preserve: true }); // #168：轮询/追平保留阅读位置
  else if (state.panel === "agents") refreshAgents();
}
function refreshAll() {
  ensureVocabulary();  // #92：清单未就绪时随全局刷新重试装载（已装载即 no-op）
  refreshTasks(true); refreshApprovals(); refreshResults(); refreshBadges(); refreshAutoMode();
  refreshFactory({ preserve: true }); // T13：工厂熔断状态随全局刷新（内部吞 api 失败，不影响其他面板；#168：追平路径保留监控台阅读位置）
  refreshEngines(); // #51：引擎可见性状态条随全局刷新（同吞错纪律）
  refreshAgents();  // #93：Agent 目录随全局刷新（同吞错纪律）
}

/* ---------- #51：引擎可见性（只读状态条：安装/挂载/版本；未安装置灰 + 「未安装」） ---------- */
async function refreshEngines() {
  let d;
  try { d = await api("/api/engines"); } catch { return; }
  const strip = H("engine-strip");
  if (!strip) return;
  strip.innerHTML = "";
  for (const e of (d.engines || [])) {
    const off = !e.installed;
    const idle = e.installed && !e.mounted;
    const chip = document.createElement("span");
    chip.className = "engine-chip" + (off ? " off" : idle ? " idle" : "");
    const label = off ? "未安装" : idle ? "未挂载" : (e.cli_version || "就绪");
    chip.textContent = e.name + " " + label;
    chip.title = off
      ? e.name + "：未安装（不可路由；安装并重启服务后生效）"
      : e.name + (e.cli_path ? " · " + e.cli_path : "")
        + (e.cli_version ? " · " + e.cli_version : "");
    strip.appendChild(chip);
  }
}

/* ---------- 聊天面板 ---------- */
function chatNearBottom() {
  const w = H("wrap");
  if (!w) return true;
  return w.scrollTop + w.clientHeight >= w.scrollHeight - 120;
}
function addMsg(role, text, cls) {
  if (role === "report") {
    const card = document.createElement("div");
    card.className = "msg report" + (cls ? " " + cls : "");
    const tag = document.createElement("span");
    tag.className = "report-tag";
    tag.textContent = "任务跟进";
    const body = document.createElement("div");
    body.className = "report-body";
    body.textContent = text;
    card.appendChild(tag);
    card.appendChild(body);
    H("chat-msgs").appendChild(card);
    if (chatNearBottom()) card.scrollIntoView({ block: "end" });
    return card;
  }
  const m = document.createElement("div");
  m.className = "msg " + role + (cls ? " " + cls : "");
  m.textContent = text;
  H("chat-msgs").appendChild(m);
  if (chatNearBottom()) m.scrollIntoView({ block: "end" }); // 贴近底才跟随，翻历史不被拽走
  return m;
}
function addTaskChips(holder, taskIds) {
  if (!taskIds.length) return;
  const chips = document.createElement("div");
  chips.className = "chips";
  for (const id of taskIds) {
    const c = document.createElement("span");
    c.className = "chip";
    c.textContent = id;
    c.addEventListener("click", () => { switchPanel("tasks"); openTask(id); });
    chips.appendChild(c);
  }
  holder.appendChild(chips);
}
/* 票 14：SSE conversation_updated -> 只重载当前激活对话的消息（不干扰其他对话的阅读位置） */
async function reloadConversationMessages(cid) {
  if (cid !== state.activeConv) return;
  let d;
  try { d = await api("/api/conversations/" + encodeURIComponent(cid)); } catch { return; }
  if (!d || !Array.isArray(d.messages)) return;
  state.convTaskIds = new Set(d.task_ids || []);
  const w = H("wrap");
  const nearBottom = chatNearBottom();
  const prevTop = w ? w.scrollTop : 0;
  const box = H("chat-msgs");
  if (box) box.innerHTML = "";
  for (const m of d.messages) addMsg(m.role, m.content, "no-follow");
  if (w) w.scrollTop = nearBottom ? w.scrollHeight : prevTop; // 贴底才跟新消息，翻历史不被拽走
}
H("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (state.busy) return;
  const input = H("chat-input");
  const msg = input.value.trim();
  if (!msg) return;
  input.value = "";
  state.busy = true;
  addMsg("user", msg);
  state.history.push({ role: "user", content: msg });
  saveHistory();
  const pend = addMsg("assistant", "秘书处理中…", "pending");
  const stick = chatNearBottom(); // 发送时贴底：回话到达自动跟底（期间插入的任务通知卡不打断跟随）
  try {
    const r = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        message: msg,
        history: state.history.filter((m) => m.role === "user" || m.role === "assistant").slice(0, -1),
        conversation_id: state.activeConv,
      }),
    });
    pend.remove();
    const reply = r.reply || "（无文字回复）";
    const m = addMsg("assistant", reply);
    addTaskChips(m, r.task_ids || []);
    state.history.push({ role: "assistant", content: reply });
    if (state.history.length > 16) state.history.splice(0, state.history.length - 16);
    saveHistory();
    if (r.conversation_id) {
      const wasNew = state.activeConv !== r.conversation_id;
      state.activeConv = r.conversation_id;
      for (const tid of r.task_ids || []) state.convTaskIds.add(tid);
      if (wasNew) loadConversations();
    }
    refreshTasks(true); refreshBadges();
    if (stick) m.scrollIntoView({ block: "end" });
  } catch (err) {
    pend.remove();
    const em = addMsg("assistant", "出错了：" + err.message);
    if (stick) em.scrollIntoView({ block: "end" });
  } finally {
    state.busy = false;
    H("chat-input").focus();
  }
});

/* ---------- 对话侧栏（票 13）：左侧历史对话选择 + 首轮自动摘要 + 跨对话共享记忆 ---------- */
// 筛选域：选中对话时只看该对话派发的任务；未选中（activeConv=null）全量显示
function convFilter(list, keyOf) {
  if (!Array.isArray(list)) return [];
  if (!state.activeConv) return list;
  const key = keyOf || ((t) => t.task_id);
  return list.filter((t) => state.convTaskIds.has(key(t)));
}
async function loadConversations() {
  let rows;
  try { rows = await api("/api/conversations"); } catch { return; }
  if (!Array.isArray(rows)) rows = [];
  if (state.activeConv && !rows.some((r) => r.conversation_id === state.activeConv)) {
    newConversation(); /* 当前激活对话已在其他端/离线窗口被删除：清面板并重新拉取 */
    return;
  }
  const box = H("conv-list");
  if (!box) return;
  box.innerHTML = "";
  if (!rows.length) {
    box.innerHTML = '<div class="conv-empty">暂无对话</div>';
    return;
  }
  for (const c of rows) {
    const item = document.createElement("div");
    item.className = "conv-item" + (state.activeConv === c.conversation_id ? " active" : "");
    const top = document.createElement("div");
    top.className = "conv-top";
    const titleEl = document.createElement("div");
    titleEl.className = "conv-title";
    titleEl.textContent = c.title || "未命名对话";
    const del = document.createElement("button");
    del.className = "conv-del";
    del.type = "button";
    del.title = "删除对话";
    del.textContent = "×";
    del.addEventListener("click", (e) => { e.stopPropagation(); deleteConversation(c.conversation_id); });
    top.appendChild(titleEl);
    top.appendChild(del);
    item.appendChild(top);
    const sum = document.createElement("div");
    sum.className = "conv-summary";
    sum.textContent = c.summary || "";
    item.appendChild(sum);
    item.addEventListener("click", () => selectConversation(c.conversation_id));
    box.appendChild(item);
  }
}
async function selectConversation(cid) {
  let d;
  try { d = await api("/api/conversations/" + encodeURIComponent(cid)); } catch { return; }
  if (!d || !Array.isArray(d.messages)) return;
  state.activeConv = cid;
  state.convTaskIds = new Set(d.task_ids || []);
  state.openDetails.clear();
  state.detailCache.clear();
  const box = H("chat-msgs");
  if (box) box.innerHTML = "";
  state.history = d.messages.filter((m) => m.role === "user" || m.role === "assistant").slice(-16).map((m) => ({ role: m.role, content: m.content }));
  saveHistory();
  if (box) for (const m of d.messages) addMsg(m.role, m.content, "no-follow");
  const w = H("wrap");
  if (w) w.scrollTo({ top: w.scrollHeight });
  loadConversations();
  closeConvDrawer();
  refreshAll();
}
function newConversation() {
  state.activeConv = null;
  state.convTaskIds = new Set();
  state.history = [];
  saveHistory();
  state.openDetails.clear();
  state.detailCache.clear();
  const box = H("chat-msgs");
  if (box) box.innerHTML = "";
  loadConversations();
  refreshAll();
  closeConvDrawer();
}
async function deleteConversation(cid) {
  try { await api("/api/conversations/" + encodeURIComponent(cid), { method: "DELETE" }); } catch { return; }
  if (state.activeConv === cid) {
    state.activeConv = null;
    state.convTaskIds = new Set();
    state.history = [];
    saveHistory();
    const box = H("chat-msgs");
    if (box) box.innerHTML = "";
  }
  loadConversations();
  refreshAll();
}
/* 旧 localStorage 聊天记录一次性迁移：对话表为空且有旧记录 → 建新对话并移除本地键 */
async function migrateLegacyHistory() {
  let rows;
  try { rows = await api("/api/conversations"); } catch { return; }
  if (!Array.isArray(rows)) return;
  if (rows.length > 0) return;
  const legacy = state.history.slice();
  if (!legacy.length) return;
  try {
    const c = await api("/api/conversations", {
      method: "POST",
      body: JSON.stringify({ messages: legacy }),
    });
    localStorage.removeItem(HISTORY_KEY);
    if (c && c.conversation_id) { state.activeConv = c.conversation_id; state.convTaskIds = new Set(); }
    loadConversations();
  } catch { /* 迁移失败保留旧 localStorage，下次再试 */ }
}
function openConvDrawer() {
  const sb = H("conv-sidebar"), bd = H("conv-backdrop");
  if (sb) sb.classList.add("open");
  if (bd) bd.classList.remove("hidden");
}
function closeConvDrawer() {
  const sb = H("conv-sidebar"), bd = H("conv-backdrop");
  if (sb) sb.classList.remove("open");
  if (bd) bd.classList.add("hidden");
}
(function bindConvSidebar() {
  const t = H("btn-conv-toggle");
  if (t) t.addEventListener("click", openConvDrawer);
  const n = H("btn-new-conv");
  if (n) n.addEventListener("click", () => { newConversation(); openConvDrawer(); });
  const b = H("conv-backdrop");
  if (b) b.addEventListener("click", closeConvDrawer);
})();

/* ---------- 任务列表面板 ---------- */
async function refreshTasks(preserveScroll) {
  try {
    const tasks = convFilter(await api("/api/tasks"));
    renderTasks(tasks, preserveScroll);
  } catch { /* 401 已弹登录；网络错误保持旧列表 */ }
}
function renderTasks(tasks, preserveScroll) {
  const box = H("task-list");
  const wrap = H("wrap");
  // 面板切换（switchPanel → refreshTasks() 缺省 false）：滚动定位统一交给 switchPanel，
  // 重建不得写回旧 scrollTop（会取消“回到顶部”的 smooth 滚动，任务页切换后不滚顶的根因）；
  // 后台刷新（10s 轮询 / SSE / catchUp / 聊天后刷新）传 preserveScroll=true：全量重建不打断阅读位置
  const top = wrap && preserveScroll ? wrap.scrollTop : 0;
  box.innerHTML = "";
  if (!tasks.length) {
    box.innerHTML = '<div class="empty">暂无任务</div>';
    if (wrap && preserveScroll) wrap.scrollTop = top;
    return;
  }
  for (const t of tasks) box.appendChild(taskCard(t));
  for (const t of tasks) if (state.openDetails.has(t.task_id)) {
    // 优先用展开时缓存的完整对象（含 runs/notifications），无缓存才退回列表数据
    fillTaskDetail(state.detailCache.get(t.task_id) || t, H("detail-" + t.task_id));
  }
  if (wrap && preserveScroll) wrap.scrollTop = top; // 后台刷新全量重建不打断阅读位置（不被拉回顶）
}
function taskCard(t) {
  const card = document.createElement("div");
  card.className = "card";
  card.id = "task-" + t.task_id;
  const head = document.createElement("div");
  head.style.cssText = "display:flex;gap:8px;align-items:center;cursor:pointer";
  head.innerHTML =
    '<span class="status ' + esc(t.status) + '">' + esc(t.status) + "</span>" +
    "<b>" + esc(t.task_id) + "</b><span class='muted'>" + esc(t.engine || "") + "</span>" +
    '<span class="muted" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' +
    esc(t.instruction || "") + "</span>";
  head.addEventListener("click", () => toggleTaskDetail(t.task_id, t));
  card.appendChild(head);
  const detail = document.createElement("div");
  detail.className = "detail hidden";
  detail.id = "detail-" + t.task_id;
  card.appendChild(detail);
  return card;
}
function fillTaskDetail(t, detail) {
  if (!detail) return;
  detail.innerHTML = detailHtml(t);
  detail.classList.remove("hidden");
  bindTaskDetail(t, detail);
}

async function openTask(id) {
  await toggleTaskDetail(id, null);
  const el = H("task-" + id);
  if (el) el.scrollIntoView({ block: "start", behavior: "smooth" });
}
async function toggleTaskDetail(id, cached) {
  const detail = H("detail-" + id);
  if (!detail) return;
  const visible = !detail.classList.contains("hidden");
  detail.classList.add("hidden");
  if (visible) { state.openDetails.delete(id); return; }
  let t = cached;
  try { t = await api("/api/tasks/" + encodeURIComponent(id)); } catch { t = cached; }
  if (!t) return;
  state.openDetails.add(id);
  if (state.detailCache.size >= 200) state.detailCache.delete(state.detailCache.keys().next().value);
  state.detailCache.set(id, t);
  // 竞态：await 期间自动刷新可能已全量重建 DOM，回填前重新取节点，落到新 DOM 上
  fillTaskDetail(t, H("detail-" + id) || detail);
}
function detailHtml(t) {
  let runs = "";
  for (const r of t.runs || []) {
    runs +=
      '<div class="run-row"><span class="status ' + esc(r.state) + '">' + esc(r.state) +
      "</span> <span>第" + r.attempt + "次</span> <span class='muted'>来源 " + esc(r.origin) +
      "</span> " +
      (r.side_effects && r.side_effects.length ? "<span class='muted'>副作用 " + r.side_effects.length + " 条</span>" : "") +
      "</div>";
  }
  const notifs = (t.notifications || []).map(
    (n) => '<div class="kv">◆ ' + esc(n.kind) + "：" + esc(JSON.stringify(n.payload == null ? "" : n.payload)) + "</div>"
  ).join("");
  const followable = !vocab().active.has(t.status);
  return (
    '<div class="kv"><b>引擎</b> ' + esc(t.engine) + "　<b>线程</b> " + esc(t.engine_thread_id || "—") +
    "　<b>可写</b> " + (t.writes_authorized ? "是" : "否") + "</div>" +
    '<div class="kv"><b>工作区</b> ' + esc(t.workspace || "—") + "</div>" +
    (t.result ? '<div class="kv"><b>结果</b></div><div class="md">' + mdToHtml(t.result) + "</div>" : "") +
    (t.error ? '<div class="kv" style="color:var(--bad)"><b>错误</b> ' + esc(t.error) + "</div>" : "") +
    (t.reject_reason ? '<div class="kv" style="color:var(--warn)"><b>拒绝原因</b> ' + esc(t.reject_reason) + "</div>" : "") +
    (runs ? '<div class="kv"><b>Run 历史</b></div>' + runs : "") +
    (notifs ? '<div class="kv"><b>通知</b></div>' + notifs : "") +
    '<div class="actions">' +
      (followable
        ? '<input id="fu-' + t.task_id + '" placeholder="在本任务内追问…"><button class="primary" id="fu-btn-' + t.task_id + '">追问</button>'
        : "<span class='muted'>任务进行中，不可追问（完成后即可在同一 Thread 内追问）</span>") +
      (vocab().active.has(t.status) ? '<button class="danger" id="cx-' + t.task_id + '">取消任务</button>' : "") +
    "</div>"
  );
}
function bindTaskDetail(t, detail) {
  const fu = H("fu-" + t.task_id);
  if (fu) {
    H("fu-btn-" + t.task_id).addEventListener("click", async () => {
      const instr = fu.value.trim();
      if (!instr) return;
      fu.value = "";
      try {
        await api("/api/tasks/" + encodeURIComponent(t.task_id) + "/followup", {
          method: "POST", body: JSON.stringify({ instruction: instr }),
        });
        refreshTasks(true); refreshBadges();
      } catch (err) { alert("追问失败：" + err.message); refreshTasks(true); }
    });
  }
  const cx = H("cx-" + t.task_id);
  if (cx) {
    cx.addEventListener("click", async () => {
      try {
        const r = await api("/api/tasks/" + encodeURIComponent(t.task_id) + "/cancel", { method: "POST" });
        alert("已取消（Side-Effect Ledger " + (r.ledger || []).length + " 条，只追加不回滚）");
        refreshTasks(true); refreshBadges();
      } catch (err) { alert("取消失败：" + err.message); }
    });
  }
}
H("btn-refresh-tasks").addEventListener("click", refreshTasks);

/* ---------- 审批面板 ---------- */
async function refreshApprovals() {
  let items;
  try { items = await api("/api/approvals"); } catch { return; }
  items = Array.isArray(items) ? convFilter(items, (a) => a.task_id) : [];
  const box = H("approval-list");
  box.innerHTML = "";
  setBadge("approvals", items.length);
  if (!items.length) { box.innerHTML = '<div class="empty">没有待审批的 Run</div>'; return; }
  for (const a of items) box.appendChild(approvalCard(a));
}
function srcLabel(reason) {
  // #92：标签来自后端词表清单（新码登记即有标签）；表外码如实回退，不造假标签
  const label = vocab().waitReasonLabels[reason];
  return label || "来源：" + (reason || "未知");
}
function approvalCard(a) {
  const card = document.createElement("div");
  card.className = "card approval";
  const po = (a.pending_op && a.pending_op.pending_op) || a.pending_op || {};
  card.innerHTML =
    '<h3>' + esc(a.run_id) + "（" + esc(a.task_id) + "）" +
    (a.timeout_at ? ' <span class="muted">超时于 ' + new Date(a.timeout_at).toLocaleString() + "</span>" : "") + "</h3>" +
    '<div class="op">' + esc(po.kind || "—") + " " + esc(po.path || "—") +
    (po.detail ? "（" + esc(po.detail) + "）" : "") + "</div>" +
    '<div class="kv"><b>挂起原因</b> ' + esc(a.wait_reason || "—") + "</div>" +
    '<div class="kv src">来源：' + esc(srcLabel(a.wait_reason)) + "</div>" +
    (a.instruction ? '<div class="kv"><b>指令</b> ' + esc(a.instruction) + "</div>" : "") +
    (a.workspace ? '<div class="kv"><b>工作区</b> ' + esc(a.workspace) + "</div>" : "") +
    (a.approved_paths && a.approved_paths.length ? '<div class="kv"><b>已放行路径</b> ' + esc(a.approved_paths.join(", ")) + "</div>" : "") +
    (po.actions && po.actions.length ? '<div class="kv"><b>动作</b> ' + esc(po.actions.map((x) => x.tool + " " + x.arg).join("; ")) + "</div>" : "") +
    (a.side_effects && a.side_effects.length ? '<div class="kv"><b>Side-Effect Ledger（' + a.side_effects.length + " 条）</b></div><pre class='ledger'>" + esc(JSON.stringify(a.side_effects, null, 1)) + "</pre>" : "") +
    '<div class="actions"><button class="primary" data-act="approve">批准</button>' +
    '<input data-reason placeholder="拒绝原因（必填）"><button class="warn" data-act="reject">拒绝</button></div>';
  card.querySelector('[data-act="approve"]').addEventListener("click", async () => {
    try { await api("/api/approvals/" + encodeURIComponent(a.run_id) + "/approve", { method: "POST" }); refreshAll(); }
    catch (err) { alert("批准失败：" + err.message); refreshApprovals(); }
  });
  card.querySelector('[data-act="reject"]').addEventListener("click", async () => {
    const reason = card.querySelector("[data-reason]").value.trim() || "（未填写）";
    try { await api("/api/approvals/" + encodeURIComponent(a.run_id) + "/reject", { method: "POST", body: JSON.stringify({ reason }) }); refreshAll(); }
    catch (err) { alert("拒绝失败：" + err.message); refreshApprovals(); }
  });
  return card;
}
H("btn-refresh-approvals").addEventListener("click", refreshApprovals);

/* ---------- 代审模式（auto_safe / yolo） ---------- */
async function refreshAutoMode() {
  let info;
  try { info = await api("/api/approval-mode"); } catch { return; }
  for (const b of document.querySelectorAll(".auto-mode-btn")) {
    b.classList.toggle("active", b.dataset.mode === info.mode);
  }
  const note = H("auto-mode-note");
  if (!note) return;
  note.textContent =
    info.mode === "yolo" ? "YOLO：全部审批自动放行（含文件改动/删除），风险自负"
    : info.mode === "auto_safe" ? "有限代审：仅只读命令（读文件、查状态等）自动放行，文件写/删仍需人工"
    : "手动：逐条人工审批（代审模式重启后回落 .env 的 LD_APPROVAL_MODE 配置值）";
}
for (const b of document.querySelectorAll(".auto-mode-btn")) {
  b.addEventListener("click", async () => {
    try {
      await api("/api/approval-mode", { method: "POST", body: JSON.stringify({ mode: b.dataset.mode }) });
      refreshAutoMode(); refreshApprovals();
    } catch (err) { alert("切换代审模式失败：" + err.message); }
  });
}

/* ---------- 结果面板 ---------- */
async function refreshResults(jumpId) {
  let tasks;
  try { tasks = convFilter(await api("/api/tasks")); } catch { return; }
  const done = tasks.filter((t) => vocab().settled.has(t.status));
  setBadge("results", done.length);
  const box = H("result-list");
  box.innerHTML = "";
  if (!done.length) { box.innerHTML = '<div class="empty">暂无已终结任务</div>'; return; }
  let list = done.slice(0, 30);
  // 跳转定位：目标在前 30 条之外时也必须保证在场（task_id 精确匹配）
  if (jumpId && !list.some((t) => t.task_id === jumpId)) {
    const extra = done.find((t) => t.task_id === jumpId);
    if (extra) list = list.concat([extra]);
  }
  for (const t of list) box.appendChild(resultCard(t));
  if (jumpId) {
    const el = H("res-" + jumpId);
    if (el) {
      el.scrollIntoView({ block: "start", behavior: "smooth" });
      el.classList.add("res-flash");
      el.addEventListener("animationend", () => el.classList.remove("res-flash"), { once: true });
    }
  }
}
function resultCard(t) {
  const card = document.createElement("div");
  card.className = "card";
  card.id = "res-" + t.task_id;  // 聊天面板通知卡跳转目标
  card.dataset.taskId = t.task_id; // 稳定锚点：精确匹配用 task_id，不做模糊文本匹配
  const ledger = (t.runs || []).flatMap((r) => r.side_effects || []);
  card.innerHTML =
    '<div style="display:flex;gap:8px;align-items:center;cursor:pointer" class="rc-head">' +
    '<span class="status ' + esc(t.status) + '">' + esc(t.status) + "</span>" +
    "<b>" + esc(t.task_id) + "</b>" +
    '<span class="muted" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' +
    esc(t.instruction || "") + "</span></div>" +
    (t.result ? '<div class="kv"><b>结果</b></div><div class="md">' + mdToHtml(t.result) + "</div>" : "") +
    (t.error ? '<div class="kv" style="color:var(--bad)"><b>错误</b> ' + esc(t.error) + "</div>" : "") +
    (t.reject_reason ? '<div class="kv" style="color:var(--warn)"><b>拒绝</b> ' + esc(t.reject_reason) + "</div>" : "") +
    '<div class="kv"><b>Side-Effect Ledger（' + ledger.length + " 条，只追加）</b></div>" +
    '<pre class="ledger">' + esc(ledger.length ? JSON.stringify(ledger, null, 1) : "[]") + "</pre>";
  card.querySelector(".rc-head").addEventListener("click", () => {});
  return card;
}
H("btn-refresh-results").addEventListener("click", refreshResults);

/* ---------- Agent 目录面板（#93）：列表按状态分组 + 审批/拒绝 + 启停 ----------
   数据面 = GET /api/agents（票 02 后端，Bearer 鉴权），操作面 = approve/reject/
   enable/disable 四端点；本面板只消费既有端点，不加新后端。
   标签纪律（#92）：状态标签只经 /api/vocabulary 词表清单消费（agentStatusLabels
   ← 清单字段 agent_status_labels，后端登记处发布后前端零改动自动生效）；清单未
   发布该字段前如实回退原状态码，不手工镜像标签表（字段缺口见 PR #93，后端另单）。
   操作按钮按清单渲染（#127，取代原「操作按钮恒显」）：按钮只按后端发布的
   a.actions 清单渲染（approve/reject/enable/disable，由 AGENT_STATUS_TRANSITIONS
   与 override 位派生）；清单缺失/为空 → 不渲染任何操作按钮（fail-closed，好过
   必败按钮）。迁移合法性仍由后端状态机唯一裁决（非法迁移 409 → 提示，守卫保留
   为双保险），前端不复制迁移表、不判断状态。
   POST /api/agents/sync（发现同步）不在本票四操作清单——同步入口
   未建，归后续（PR 已注明）。 ---------- */
async function refreshAgents() {
  let d;
  try { d = await api("/api/agents"); } catch { return; } // 401 已弹登录；网络错误保持旧列表
  renderAgents((d && d.agents) || []);
}
function agentStatusLabel(s) {
  // #92 纪律：标签只来自词表清单；表外码如实回退原状态码，不造假标签（同 srcLabel）
  return vocab().agentStatusLabels[s] || s;
}
function renderAgents(agents) {
  const box = H("agent-list");
  if (!box) return;
  box.innerHTML = "";
  if (!agents.length) { box.innerHTML = '<div class="empty">暂无 Agent</div>'; return; }
  // 分组由数据自身派生（不镜像状态集合）；组序 = 状态在列表中的首次出现序
  const groups = new Map();
  for (const a of agents) {
    const s = a.effective_status || a.discovery_status || "unknown";
    if (!groups.has(s)) groups.set(s, []);
    groups.get(s).push(a);
  }
  for (const [s, list] of groups) {
    const head = document.createElement("div");
    head.className = "kv agent-group-head";
    head.innerHTML =
      '<span class="status ' + esc(s) + '">' + esc(agentStatusLabel(s)) + "</span> <b>" + list.length + "</b>";
    box.appendChild(head);
    for (const a of list) box.appendChild(agentCard(a));
  }
}
/* #127：动作 → 按钮外观唯一表（label/class）。动作清单本身由后端发布（a.actions，
   由 AGENT_STATUS_TRANSITIONS 与 override 位派生）；前端只渲染、不判断状态、
   不复制迁移表。表外动作码如实丢弃（后端只会发布上列四种）。 */
const AGENT_ACTION_BUTTONS = {
  approve: { label: "审批通过", cls: "primary" },
  reject: { label: "拒绝", cls: "warn" },
  enable: { label: "启用", cls: "primary agent-toggle" },
  disable: { label: "停用", cls: "danger agent-toggle" },
};
function agentCard(a) {
  const card = document.createElement("div");
  card.className = "card agent-card";
  const st = a.effective_status || a.discovery_status || "unknown";
  // #127：按钮只按后端 actions 清单渲染；清单缺失/为空 → 不渲染任何操作按钮
  // （fail-closed，好过必败按钮）。合法性仍由后端状态机/override 唯一裁决。
  const acts = (Array.isArray(a.actions) ? a.actions : [])
    .map((act) => [act, AGENT_ACTION_BUTTONS[act]])
    .filter((pair) => !!pair[1]);
  const buttons = acts.map(([act, b]) =>
    '<button class="' + b.cls + '" data-act="' + act + '">' + b.label + "</button>").join("");
  card.innerHTML =
    '<div class="kv"><span class="status ' + esc(st) + '">' + esc(agentStatusLabel(st)) + "</span> " +
    "<b>" + esc(a.name || a.agent_id) + "</b> " +
    '<span class="muted">' + esc(a.agent_id) + "</span></div>" +
    '<div class="kv"><b>引擎</b> ' + esc(a.engine || "—") +
    (a.engine_profile_id ? " · " + esc(a.engine_profile_id) : "") +
    "　<b>来源</b> " + esc(a.source_scope || "—") +
    "　<b>调用</b> " + esc(a.invocation_mode || "—") +
    "　<b>信任</b> " + esc(a.trust_state || "—") + "</div>" +
    (a.description ? '<div class="kv muted">' + esc(a.description) + "</div>" : "") +
    (buttons ? '<div class="actions">' + buttons + "</div>" : "");
  for (const [act] of acts) {
    card.querySelector('[data-act="' + act + '"]').addEventListener("click",
      () => agentAction(a.agent_id, act));
  }
  return card;
}
async function agentAction(agentId, act) {
  try {
    await api("/api/agents/" + encodeURIComponent(agentId) + "/" + act, { method: "POST" });
    refreshAgents();
  } catch (err) {
    alert("操作失败：" + err.message);
    refreshAgents();
  }
}
H("btn-refresh-agents").addEventListener("click", refreshAgents);

/* ---------- 工厂面板 ---------- */
/* #168：opts.preserve（轮询 tick / 追平路径传 true）——监控台后台全量重建
   保留阅读滚动位置；面板切换路径不传（switchPanel 统一滚顶，不得被重建写回）。 */
async function refreshFactory(opts) {
  refreshFactoryDashboard(!!(opts && opts.preserve));
  refreshFactoryCampaigns();
  // 工单 factory-conv-filter：随左侧对话圈定——activeConv 非空时按对话统计 issue
  const conv = state.activeConv;
  const q = conv ? "?conversation_id=" + encodeURIComponent(conv) : "";
  let st;
  try { st = await api("/api/factory/status" + q); } catch { return; }
  const box = H("factory-list");
  box.innerHTML = "";
  if (conv) {
    const note = document.createElement("div");
    note.className = "muted";
    note.textContent = "当前对话范围：仅统计由本对话驱动的 issue（gh 发现类属全局）";
    box.appendChild(note);
  }
  const projects = st.projects || [];
  factoryProjectsCache = projects;
  if (!projects.length) { box.innerHTML = '<div class="empty">暂无登记工厂仓库</div>'; return; }
  // #99：档位徽章数据流——每仓库并行读既有 GET /api/factory/repo/autonomy
  // （不加新后端）；单仓库读取失败 → null（该行不渲染徽章，fail-soft）
  const tiers = await factoryTiersByRepo(projects);
  for (const p of projects) box.appendChild(factoryRow(p, tiers[p.repo_id]));
}

/* #99：每仓库自治档位预取（repo_id → config|null）。失败语义：单仓库读取
   失败只置 null，不拖垮整板；切换档位后重新 refreshFactory 即更新徽章。 */
async function factoryTiersByRepo(projects) {
  const out = {};
  await Promise.all(projects.map(async (p) => {
    try {
      const data = await api("/api/factory/repo/autonomy?repo_id="
        + encodeURIComponent(p.repo_id));
      out[p.repo_id] = (data && data.config) || null;
    } catch { out[p.repo_id] = null; }
  }));
  return out;
}

/* #38 子单 D / #92：恢复呈现的单一渲染器——工厂 BLOCKED 卡片与监控台
   issue 详情共用。数据来源 recovery_view（后端已脱敏：规则表枚举词/数字/
   状态名），中文标签取自词表清单 recovery_labels，此处不再硬编码映射。 */
function recoveryDiagHtml(rec) {
  if (!rec || !rec.state) {
    return '<div class="factory-diag muted">机器未介入恢复</div>';
  }
  const lab = vocab();
  const budget = rec.budget || {};
  const parts = ["子态 " + esc(rec.state)];
  if (budget.attempts_total !== null && budget.attempts_total !== undefined) {
    const used = budget.attempts_used === null || budget.attempts_used === undefined
      ? 0 : budget.attempts_used;
    parts.push("预算 " + esc(String(used)) + "/" + esc(String(budget.attempts_total)));
  }
  if (budget.last_root_cause) {
    parts.push("根因 " + esc(budget.last_root_cause));
  }
  parts.push("建议 " + esc(lab.recoveryAction[rec.suggested_action]
    || rec.suggested_action || "未知"));
  let html = '<div class="factory-diag"><b>机器诊断</b> ' + parts.join(" · ") + "</div>";
  const attempts = rec.attempts || [];
  if (attempts.length) {
    const lines = attempts.map((a) => {
      const outcome = lab.recoveryOutcome[a.outcome] || a.outcome || "未知";
      let line = "尝试 " + esc(String(a.n))
        + (a.cause ? " · " + esc(a.cause) : "")
        + " → " + esc(outcome);
      if (a.verify) line += "（验证 " + esc(a.verify) + "）";
      if (a.escalation_rule) line += " [" + esc(a.escalation_rule) + "]";
      if (a.to_state) line += " → " + esc(a.to_state);
      return "<div>" + line + "</div>";
    });
    html += '<div class="factory-diag-attempts">' + lines.join("") + "</div>";
  }
  return html;
}

function factoryRow(p, tierCfg) {
  const row = document.createElement("div");
  row.className = "factory-row" + (p.integration_breaker ? " factory-bad" : "");
  const counts = p.issue_counts ? Object.entries(p.issue_counts).map((kv) => kv[0] + "=" + kv[1]).join(" ") : "";
  row.innerHTML =
    '<div class="kv factory-row-head"><b>' + esc(p.repo_id) + "</b> " +
    (p.base_ref ? '<span class="muted">' + esc(p.base_ref) + "</span> " : "") +
    factoryStoppedBadge(!p.enabled) +
    factoryTierBadgeHtml(tierCfg) +
    factorySwitchHtml(p) +
    '<button class="ghost factory-test-config" type="button">测试配置</button>' +
    '<button class="ghost factory-autonomy" type="button">自治</button>' +
    (counts ? '<div class="factory-counts">' + esc(counts) + "</div>" : "") +
    (p.integration_breaker ? '<div class="kv" style="color:var(--bad)"><b>熔断</b> ' +
      '<span class="factory-bad-label">激活</span></div>' +
      '<button class="ghost factory-clear" type="button">清除熔断</button>' : "");
  const sw = row.querySelector(".factory-switch-input");
  if (sw) {
    sw.addEventListener("change", async () => {
      sw.disabled = true;
      const ok = sw.checked
        ? await factoryConfirmStart(p.repo_id)
        : await factoryConfirmStop(p.repo_id);
      if (!ok) sw.checked = !sw.checked;  // 取消确认：回弹开关
      sw.disabled = false;
    });
  }
  row.querySelector(".factory-test-config").addEventListener("click", () => {
    factoryTestingConfigDialog(p.repo_id);
  });
  row.querySelector(".factory-autonomy").addEventListener("click", () => {
    factoryAutonomyDialog(p.repo_id);
  });
  if (p.integration_breaker) {
    row.querySelector(".factory-clear").addEventListener("click", async () => {
      try {
        await api("/api/factory/breaker/clear", { method: "POST", body: JSON.stringify({ repo_id: p.repo_id }) });
        refreshFactory();
      } catch (err) { alert("清除熔断失败：" + err.message); }
    });
  }
  const blocked = p.blocked_issues || [];
  for (const b of blocked) {
    const card = document.createElement("div");
    card.className = "factory-blocked kv";
    card.innerHTML =
      '<b style="color:var(--bad)">BLOCKED #' + esc(b.gh_issue_number) + "</b> " +
      '<span class="muted">' + esc(b.issue_id) + "</span>" +
      recoveryDiagHtml(b.recovery) +
      '<input class="factory-unblock-reason" type="text" placeholder="解除理由（必填）" /> ' +
      '<label class="muted"><input type="checkbox" class="factory-unblock-redispatch" /> 解除后重新派发</label> ' +
      '<button class="ghost factory-unblock-btn" type="button">解除阻塞</button>';
    card.querySelector(".factory-unblock-btn").addEventListener("click", async () => {
      const reason = card.querySelector(".factory-unblock-reason").value.trim();
      if (!reason) { alert("请填写解除理由"); return; }
      const doRedispatch = card.querySelector(".factory-unblock-redispatch").checked;
      if (doRedispatch && !confirm("解除后随即重新派发（走既有重试链），确认？")) return;
      try {
        await api("/api/factory/issues/" + encodeURIComponent(b.issue_id) + "/unblock",
                  { method: "POST", body: JSON.stringify({ reason, redispatch: doRedispatch }) });
        refreshFactory();
      } catch (err) { alert("解除阻塞失败：" + err.message); }
    });
    row.appendChild(card);
  }
  return row;
}

H("btn-refresh-factory").addEventListener("click", refreshFactory);

/* ---------- #70 蜂群测试战役 ---------- */

const FACTORY_DIMENSIONS = [
  ["functional", "功能正确性"],
  ["boundary", "边界条件"],
  ["exception", "异常与恢复"],
  ["regression", "回归验证"],
  ["concurrency", "并发与资源"],
  ["integration", "集成验证"],
  ["performance", "性能验证"],
];
const FACTORY_DIM_LABEL = Object.fromEntries(FACTORY_DIMENSIONS);
const FACTORY_CAMPAIGN_STATES = {
  running: "进行中", summarizing: "汇总中", done: "已完成", failed: "失败",
};
const FACTORY_RUN_STATES = {
  pending: "待派发", running: "进行中", reported: "已报告",
  invalid: "无效", failed: "失败",
};
const FACTORY_CONCLUSIONS = {
  "release-blocked": "阻断发布",
  "release-caution": "谨慎发布",
  "release-ready": "可发布",
};
let factoryProjectsCache = [];

async function refreshFactoryCampaigns() {
  const box = H("factory-campaigns");
  if (!box) return;
  let data;
  try { data = await api("/api/factory/campaigns?limit=20"); } catch { return; }
  const rows = (data && data.campaigns) || [];
  box.innerHTML =
    '<div class="kv factory-row-head"><b>测试战役</b> '
    + '<button class="ghost factory-campaign-new" type="button">手动触发战役</button></div>';
  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "暂无测试战役（可手动触发；合并后按仓库配置自动审计）";
    box.appendChild(empty);
  }
  for (const c of rows) box.appendChild(factoryCampaignCard(c));
  box.querySelector(".factory-campaign-new").addEventListener("click",
    factoryCampaignTriggerDialog);
}

function factoryCampaignCard(c) {
  const card = document.createElement("div");
  card.className = "factory-row kv";
  const dc = c.defect_counts || {};
  const runs = (c.runs || []).map((r) =>
    (FACTORY_DIM_LABEL[r.dimension] || r.dimension) + "="
    + (FACTORY_RUN_STATES[r.state] || r.state)).join(" ");
  card.innerHTML =
    "<b>" + esc(c.repo_id) + "</b> "
    + '<span class="muted">' + esc(String(c.target_sha).slice(0, 12)) + "</span> "
    + '<span class="muted">' + esc(c.mode || "?") + "/" + esc(c.trigger_source || "?") + "</span> "
    + "<b>" + esc(FACTORY_CAMPAIGN_STATES[c.state] || c.state) + "</b> "
    + (c.conclusion
      ? "结论：" + esc(FACTORY_CONCLUSIONS[c.conclusion] || c.conclusion) + " " : "")
    + (dc.total
      ? '<span class="muted">缺陷 ' + esc(String(dc.total))
        + "（确认 " + esc(String(dc.confirmed))
        + " / 风险 " + esc(String(dc.risk))
        + " / 环境 " + esc(String(dc.environment)) + "）</span> "
      : "")
    + (runs ? '<div class="factory-counts">' + esc(runs) + "</div>" : "")
    + (c.pr_url
      ? '<a href="' + esc(c.pr_url) + '" target="_blank" rel="noopener">测试 PR #'
        + esc(String(c.pr_number)) + "</a> "
      : "")
    + '<button class="ghost factory-campaign-detail" type="button">详情</button>';
  card.querySelector(".factory-campaign-detail").addEventListener("click", async () => {
    try {
      factoryCampaignDetailDialog(
        await api("/api/factory/campaigns/" + encodeURIComponent(c.campaign_id)));
    } catch (err) {
      alert("读取战役详情失败：" + ((err && err.message) || err));
    }
  });
  return card;
}

function factoryDefectLines(list) {
  if (!list || !list.length) return '<p class="muted">（无）</p>';
  return "<ul>" + list.map((d) => "<li>[" + esc(d.severity || "?") + "] "
    + esc(d.title || "") + "</li>").join("") + "</ul>";
}

function factoryCampaignDetailDialog(d) {
  const c = d.campaign || {};
  const s = d.summary || {};
  const dc = s.defect_counts || {};
  const runs = (s.runs || []).map((r) =>
    (FACTORY_DIM_LABEL[r.dimension] || r.dimension) + "="
    + (FACTORY_RUN_STATES[r.state] || r.state)
    + (r.evidence_verified === false ? "（证据未验证）" : "")).join("，");
  const blind = (s.blind_spots || []).map((b) =>
    "<li>" + esc(b.detail || "") + "</li>").join("");
  const dlg = factoryDialog(
    "<h3>战役 " + esc(c.campaign_id || "?") + "</h3>"
    + '<p class="muted">' + esc(c.repo_id || "") + " @ "
    + esc(String(c.target_sha || "").slice(0, 12)) + " · "
    + esc(FACTORY_CAMPAIGN_STATES[c.state] || c.state || "?") + "</p>"
    + (s.conclusion
      ? "<p><b>结论：" + esc(FACTORY_CONCLUSIONS[s.conclusion] || s.conclusion)
        + "</b> " + esc(s.recommendation || "") + "</p>"
      : '<p class="muted">尚未汇总</p>')
    + (dc.total
      ? "<p>缺陷：总 " + esc(String(dc.total)) + " · 确认 " + esc(String(dc.confirmed))
        + " · 风险 " + esc(String(dc.risk)) + " · 环境 " + esc(String(dc.environment)) + "</p>"
      : "")
    + "<p><b>阻断项</b></p>" + factoryDefectLines(s.blocking)
    + "<p><b>优先修复</b></p>" + factoryDefectLines(s.priority_fix)
    + "<p><b>风险项</b></p>" + factoryDefectLines(s.risks)
    + "<p><b>环境项</b></p>" + factoryDefectLines(s.environments)
    + (runs ? "<p><b>维度 run</b></p><p>" + esc(runs) + "</p>" : "")
    + (blind ? "<p><b>覆盖盲区</b></p><ul>" + blind + "</ul>" : "")
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="fcamp-close">关闭</button></div>');
  dlg.querySelector("#fcamp-close").addEventListener("click", () => dlg.close());
}

/* 手动触发：仓库下拉（已登记工厂仓库）+ 目标 SHA；同 repo+sha 去重由后端兜底。 */
async function factoryCampaignTriggerDialog() {
  const repos = factoryProjectsCache.map((p) => p.repo_id);
  if (!repos.length) { alert("暂无登记工厂仓库"); return; }
  const dlg = factoryDialog(
    "<h3>手动触发测试战役</h3>"
    + '<p class="muted">钉死目标 commit，按维度 fan-out 测试 run（只写测试代码）。</p>'
    + '<label class="muted">仓库 <select id="fcamp-repo">'
    + repos.map((r) => "<option>" + esc(r) + "</option>").join("")
    + "</select></label>"
    + '<label class="muted">目标 SHA <input id="fcamp-sha" type="text" '
    + 'placeholder="commit SHA（7-40 位十六进制）"></label>'
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="fcamp-no">取消</button>'
    + '<button type="button" class="primary" id="fcamp-yes">触发</button></div>');
  const yes = await new Promise((resolve) => {
    dlg.querySelector("#fcamp-no").addEventListener("click", () => { dlg.close(); resolve(false); });
    dlg.querySelector("#fcamp-yes").addEventListener("click", () => { dlg.close(); resolve(true); });
  });
  if (!yes) return;
  const repoId = dlg.querySelector("#fcamp-repo").value;
  const sha = dlg.querySelector("#fcamp-sha").value.trim();
  if (!/^[0-9a-fA-F]{7,40}$/.test(sha)) { alert("SHA 非法（7-40 位十六进制）"); return; }
  try {
    const res = await api("/api/factory/campaigns", {
      method: "POST",
      body: JSON.stringify({ repo_id: repoId, target_sha: sha }),
    });
    if (res && res.skipped) alert("同仓库 + SHA 已有战役，未重复触发");
    else await refreshFactoryCampaigns();
  } catch (err) {
    alert("触发失败：" + ((err && err.message) || err));
  }
}

/* 每仓库测试配置：维度开关 / 三开关 / 并发 / 用例预算；保存带确认框（配置属人的动作）。 */
async function factoryTestingConfigDialog(repoId) {
  let cfg;
  try {
    const data = await api("/api/factory/testing/config?repo_id="
      + encodeURIComponent(repoId));
    cfg = (data && data.config) || {};
  } catch (err) {
    alert("读取测试配置失败：" + ((err && err.message) || err));
    return;
  }
  const dims = cfg.dimensions || {};
  const dlg = factoryDialog(
    "<h3>测试战役配置 · " + esc(repoId) + "</h3>"
    + "<p><b>维度</b></p>"
    + FACTORY_DIMENSIONS.map(([k, label]) =>
        '<label class="factory-dim"><input type="checkbox" class="fcfg-dim" value="' + k + '"'
        + (dims[k] ? " checked" : "") + "> " + esc(label) + "</label>").join("")
    + "<p><b>开关</b></p>"
    + '<label><input type="checkbox" class="fcfg-flag" value="post_merge_audit"'
    + (cfg.post_merge_audit ? " checked" : "") + '"> 合并后审计（合并后自动触发战役）</label><br>'
    + '<label><input type="checkbox" class="fcfg-flag" value="pre_merge_gate"'
    + (cfg.pre_merge_gate ? " checked" : "") + '"> 合并前门禁（确认 CRITICAL 阻断合并）</label><br>'
    + '<label><input type="checkbox" class="fcfg-flag" value="externalize"'
    + (cfg.externalize ? " checked" : "") + '"> 确认缺陷外化（自动建 GitHub issue）</label>'
    + "<p><b>并发与预算</b></p>"
    + '<label class="muted">滚动并发上限（1-8）<input id="fcfg-conc" type="number" '
    + 'min="1" max="8" value="' + esc(String(cfg.concurrency || 2)) + '"></label> '
    + '<label class="muted">用例预算<input id="fcfg-budget" type="number" '
    + 'min="1" max="500" value="' + esc(String(cfg.case_budget || 40)) + '"></label>'
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="fcfg-no">取消</button>'
    + '<button type="button" class="primary" id="fcfg-save">保存</button></div>');
  const yes = await new Promise((resolve) => {
    dlg.querySelector("#fcfg-no").addEventListener("click", () => { dlg.close(); resolve(false); });
    dlg.querySelector("#fcfg-save").addEventListener("click", () => { dlg.close(); resolve(true); });
  });
  if (!yes) return;
  if (!confirm("保存测试战役配置？即时生效，作用于后续战役。")) return;
  const dimensions = {};
  for (const el of dlg.querySelectorAll(".fcfg-dim")) dimensions[el.value] = el.checked;
  const patch = { dimensions };
  for (const el of dlg.querySelectorAll(".fcfg-flag")) patch[el.value] = el.checked;
  patch.concurrency = Number(dlg.querySelector("#fcfg-conc").value) || 2;
  patch.case_budget = Number(dlg.querySelector("#fcfg-budget").value) || 40;
  try {
    await api("/api/factory/testing/config", {
      method: "POST",
      body: JSON.stringify({ repo_id: repoId, patch }),
    });
    alert("已保存（即时生效）");
  } catch (err) {
    alert("保存失败：" + ((err && err.message) || err));
  }
}

/* ---------- #71 自治档位与审计查看 ---------- */

const FACTORY_AUTONOMY_TIERS = [
  ["full", "全托管", "失败自主终止（记录 + 终止该 issue），零人工决策点"],
  ["ai-first", "AI 先判", "AI 分诊：高置信自动处置，低置信升级人工"],
  ["human", "人决策", "保持现状：一切升级人工"],
];

/* #99：档位徽章——行级生效档位可见（消费上方自治对话框同源静态表，徽章与
   对话框文案自洽；表外码如实显示原码、不造假标签（#92 纪律）；读取失败/
   缺失 → 不渲染，fail-soft 不误导）。 */
function factoryTierBadgeHtml(cfg) {
  const tier = cfg && cfg.tier;
  if (!tier) return "";
  const known = FACTORY_AUTONOMY_TIERS.find(([k]) => k === tier);
  const label = known ? known[1] + "（" + tier + "）" : String(tier);
  return '<span class="factory-tier-badge" title="自治档位（热生效）">'
    + esc(label) + "</span>";
}

/* #99：开启工厂确认框档位提示——full 档明确告知「失败 issue 将自主终止」
   （共识 2 默认档语义）；表外码如实显示；读取失败只降级如实提示，不阻断
   开启流程（开启闸本身仍是唯一人为门）。 */
function factoryTierNoticeHtml(cfg) {
  const tier = cfg && cfg.tier;
  if (!tier) {
    return '<p class="muted">自治档位读取失败：开启后按后端生效档位执行。</p>';
  }
  const known = FACTORY_AUTONOMY_TIERS.find(([k]) => k === tier);
  const head = known
    ? "当前自治档位：<b>" + esc(known[1] + "（" + tier + "）") + "</b>"
    : "当前自治档位：<b>" + esc(tier) + "</b>";
  if (tier === "full") {
    return "<p>" + head + "——<b>失败 issue 将自主终止</b>"
      + "（记录 + 终止该 issue，零人工决策点）。</p>";
  }
  return "<p>" + head + (known ? "——" + esc(known[2]) : "") + "。</p>";
}

async function factoryAutonomyDialog(repoId) {
  let cfg;
  try {
    const data = await api("/api/factory/repo/autonomy?repo_id="
      + encodeURIComponent(repoId));
    cfg = (data && data.config) || {};
  } catch (err) {
    alert("读取自治配置失败：" + ((err && err.message) || err));
    return;
  }
  const dlg = factoryDialog(
    "<h3>自治档位 · " + esc(repoId) + "</h3>"
    + '<p class="muted">档位热生效：每轮重读配置，无需重启。</p>'
    + "<p><b>档位</b></p>"
    + '<select id="faut-tier" class="factory-input">'
    + FACTORY_AUTONOMY_TIERS.map(([k, label]) =>
        '<option value="' + k + '"' + (cfg.tier === k ? " selected" : "")
        + ">" + esc(label) + "（" + esc(k) + "）</option>").join("")
    + "</select>"
    + '<p id="faut-tier-desc" class="muted"></p>'
    + "<p><b>并行度</b></p>"
    + '<label class="muted">每仓库并行上限（1-16，留空 = 继承全局滚动上限）'
    + '<input id="faut-par" type="number" min="1" max="16" value="'
    + (cfg.max_parallel === null || cfg.max_parallel === undefined
        ? "" : esc(String(cfg.max_parallel))) + '"></label>'
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="faut-audit">审计查看</button>'
    + '<button type="button" class="ghost" id="faut-no">取消</button>'
    + '<button type="button" class="primary" id="faut-save">保存</button></div>');
  const sel = dlg.querySelector("#faut-tier");
  const descEl = dlg.querySelector("#faut-tier-desc");
  const syncDesc = () => {
    const t = FACTORY_AUTONOMY_TIERS.find(([k]) => k === sel.value);
    descEl.textContent = t ? t[2] : "";
  };
  sel.addEventListener("change", syncDesc);
  syncDesc();
  // 值在关闭前捕获（close 事件会移除对话框节点）
  let pending = null;
  const act = await new Promise((resolve) => {
    dlg.querySelector("#faut-no").addEventListener("click",
      () => { dlg.close(); resolve("no"); });
    dlg.querySelector("#faut-audit").addEventListener("click",
      () => { dlg.close(); resolve("audit"); });
    dlg.querySelector("#faut-save").addEventListener("click", () => {
      pending = {
        tier: dlg.querySelector("#faut-tier").value,
        par: dlg.querySelector("#faut-par").value.trim(),
      };
      dlg.close();
      resolve("save");
    });
  });
  if (act === "audit") { factoryAuditDialog(repoId); return; }
  if (act !== "save" || !pending) return;
  if (!confirm("保存「" + repoId + "」自治档位？即时生效，作用于后续恢复决策。")) {
    return;
  }
  const body = { repo_id: repoId, tier: pending.tier };
  if (pending.par !== "") body.max_parallel = Number(pending.par);
  try {
    await api("/api/factory/repo/autonomy", {
      method: "POST", body: JSON.stringify(body),
    });
    alert("已保存（即时生效）");
  } catch (err) {
    alert("保存失败：" + ((err && err.message) || err));
  }
}

/* 审计查看（只读，不设操作门）：issue 级事件 + 仓库级事件，最近 50 条。 */
async function factoryAuditDialog(repoId) {
  let rows;
  try {
    const data = await api("/api/factory/audit?repo_id="
      + encodeURIComponent(repoId) + "&limit=50");
    rows = (data && data.events) || [];
  } catch (err) {
    alert("读取审计失败：" + ((err && err.message) || err));
    return;
  }
  const dlg = factoryDialog(
    "<h3>自主处置审计 · " + esc(repoId) + "</h3>"
    + '<p class="muted">只读查看（最近 50 条；自主处置逐条留存）。</p>'
    + (rows.length
      ? '<ul class="factory-issue-list factory-audit-list">' + rows.map((e) => {
          const head = "<li><code>" + esc(e.kind) + "</code>"
            + (e.to_state ? " → " + esc(e.to_state) : "")
            + (e.object_id && e.object_id !== repoId
                ? ' <span class="muted">' + esc(e.object_id) + "</span>" : "");
          const detail = e.result
            ? '<div class="muted">' + esc(String(e.result).slice(0, 160)) + "</div>"
            : "";
          const ts = e.ts
            ? '<div class="muted">' + esc(String(e.ts)) + "</div>"
            : "";
          return head + detail + ts + "</li>";
        }).join("") + "</ul>"
      : '<p class="muted">（暂无审计事件）</p>')
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="faudit-close">关闭</button></div>');
  dlg.querySelector("#faudit-close").addEventListener("click", () => dlg.close());
}

/* ---------- #68 仓库接入与工厂跟进开关 ---------- */

function factoryStoppedBadge(stopped) {
  return stopped
    ? '<span class="factory-stopped-badge" title="工厂跟进已关闭：发现/派发/合并全停">'
      + "已停止</span>"
    : "";
}

function factorySwitchHtml(p) {
  return '<label class="factory-switch"><input type="checkbox" class="factory-switch-input"'
    + (p.enabled ? " checked" : "") + '> 工厂跟进</label>';
}

async function factoryRepoIssues(repoId, state) {
  // repo_id 走查询参数（仓库全名含斜杠，不做路径段——同后端 breaker/clear 约定）
  let q = "?repo_id=" + encodeURIComponent(repoId);
  if (state) q += "&state=" + encodeURIComponent(state);
  const data = await api("/api/factory/repo/issues" + q, { method: "GET" });
  return Array.isArray(data && data.issues) ? data.issues : [];
}

function factoryIssueListHtml(issues) {
  if (!issues.length) return '<p class="muted">（无）</p>';
  return '<ul class="factory-issue-list">' + issues
    .map((i) => "<li><code>#" + esc(String(i.gh_issue_number)) + "</code> "
      + esc(i.state)
      + (i.prior_state ? ' <span class="muted">(暂停前 ' + esc(i.prior_state) + ")</span>" : "")
      + "</li>")
    .join("") + "</ul>";
}

function factoryDialog(html) {
  const dlg = document.createElement("dialog");
  dlg.className = "factory-dialog";
  dlg.innerHTML = html;
  document.body.appendChild(dlg);
  dlg.showModal();
  dlg.addEventListener("close", () => dlg.remove());
  return dlg;
}

/* 关闭开关确认框：仓库名、非终态 issue 清单、处置三选（C 含取消在飞任务）。 */
async function factoryConfirmStop(repoId) {
  let issues;
  try {
    issues = (await factoryRepoIssues(repoId))
      .filter((i) => i.state !== "PAUSED" && vocab().factoryStoppable.has(i.state));
  } catch (e) {
    alert("读取 issue 清单失败：" + ((e && e.message) || e));
    return false;
  }
  const dlg = factoryDialog(
    "<h3>停止「" + esc(repoId) + "」工厂跟进</h3>"
    + '<p class="muted">停止后：发现、派发、自动合并全部跳过该仓库；台账与 worktree 保留（停止 ≠ 删除）。</p>'
    + "<p>将被暂停的非终态 issue（" + issues.length + "）：</p>"
    + factoryIssueListHtml(issues)
    + '<div class="factory-dispo">'
    + '<label><input type="radio" name="fstop-dispo" value="A"> A 只停新派发与合并；在飞任务跑完</label>'
    + '<label><input type="radio" name="fstop-dispo" value="B" checked> B 停新 + 暂停在飞 issue（防 push/PR，默认）</label>'
    + '<label><input type="radio" name="fstop-dispo" value="C"> C 在 B 基础上取消在飞任务（全停）</label>'
    + "</div>"
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="fstop-no">取消</button>'
    + '<button type="button" class="warn" id="fstop-yes">确认停止</button>'
    + "</div>");
  const yes = await new Promise((resolve) => {
    dlg.querySelector("#fstop-no").addEventListener("click", () => { dlg.close(); resolve(false); });
    dlg.querySelector("#fstop-yes").addEventListener("click", () => { dlg.close(); resolve(true); });
  });
  if (!yes) return false;
  const dispo = dlg.querySelector('input[name="fstop-dispo"]:checked').value;
  const ok = await factoryToggle(repoId, false,
    { disposition: dispo, cancel_tasks: dispo === "C" });
  if (ok.ok) await refreshFactory();
  return ok.ok;
}

/* 开启开关确认框：列出待恢复的 PAUSED issue，确认后批量恢复现场态。
   #99：确认框带当前自治档位提示（full 档明确告知失败 issue 将自主终止）。 */
async function factoryConfirmStart(repoId) {
  let paused;
  try {
    paused = await factoryRepoIssues(repoId, "PAUSED");
  } catch (e) {
    alert("读取暂停清单失败：" + ((e && e.message) || e));
    return false;
  }
  // #99：档位提示数据读既有 /api/factory/repo/autonomy（不加新后端）；
  // 读取失败降级为如实提示，不阻断开启流程
  let tierCfg = null;
  try {
    const data = await api("/api/factory/repo/autonomy?repo_id="
      + encodeURIComponent(repoId));
    tierCfg = (data && data.config) || null;
  } catch { tierCfg = null; }
  const dlg = factoryDialog(
    "<h3>开启「" + esc(repoId) + "」工厂跟进</h3>"
    + '<p class="muted">开启后恢复发现、派发与自动合并（自动合并仍受该仓库 auto_merge 配置约束）。</p>'
    + factoryTierNoticeHtml(tierCfg)
    + (paused.length
      ? "<p>将恢复现场态的已暂停 issue（" + paused.length + "）：</p>"
        + factoryIssueListHtml(paused)
      : '<p class="muted">没有暂停中的 issue，无需恢复。</p>')
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="fstart-no">取消</button>'
    + '<button type="button" class="primary" id="fstart-yes">确认开启</button>'
    + "</div>");
  const yes = await new Promise((resolve) => {
    dlg.querySelector("#fstart-no").addEventListener("click", () => { dlg.close(); resolve(false); });
    dlg.querySelector("#fstart-yes").addEventListener("click", () => { dlg.close(); resolve(true); });
  });
  if (!yes) return false;
  const ok = await factoryToggle(repoId, true, {});
  if (ok.ok) await refreshFactory();
  return ok.ok;
}

async function factoryToggle(repoId, enabled, extra) {
  try {
    await api("/api/factory/repo/toggle", {
      method: "POST",
      body: JSON.stringify(Object.assign(
        { repo_id: repoId, enabled: enabled }, extra || {})),
    });
    return { ok: true };
  } catch (e) {
    alert("操作失败：" + ((e && e.message) || e));
    return { ok: false };
  }
}

/* 接入仓库：表单校验 → 确认框 → POST /api/factory/repos（克隆失败不写台账）。 */
function factoryWireRegister() {
  const btn = H("factory-register-btn");
  const form = H("factory-register-form");
  if (!btn || !form) return;
  btn.addEventListener("click", () => {
    form.classList.toggle("hidden");
    if (!form.classList.contains("hidden")) H("factory-repo").focus();
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = H("factory-register-err");
    err.textContent = "";
    const repo = H("factory-repo").value.trim();
    const branch = H("factory-branch").value.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/.test(repo)) {
      err.textContent = "仓库全名格式非法（应为 owner/repo）";
      return;
    }
    const yes = await factoryConfirmRegister(repo, branch);
    if (!yes) return;
    btn.disabled = true;
    try {
      await api("/api/factory/repos", {
        method: "POST",
        body: JSON.stringify({ repo: repo, base_branch: branch || null }),
      });
      H("factory-repo").value = "";
      H("factory-branch").value = "";
      form.classList.add("hidden");
      await refreshFactory();
    } catch (e2) {
      err.textContent = "注册失败：" + ((e2 && e2.message) || e2);
    } finally {
      btn.disabled = false;
    }
  });
}

async function factoryConfirmRegister(repo, branch) {
  const dlg = factoryDialog(
    "<h3>接入仓库</h3>"
    + "<p><b>" + esc(repo) + "</b><br>基线分支："
    + (branch ? esc(branch) : '<span class="muted">自动探测默认分支（gh api）</span>') + "</p>"
    + '<p class="muted">系统自动克隆到数据目录（同名目录复用）；新仓库默认关闭工厂跟进，克隆失败不写台账。</p>'
    + '<div class="factory-dialog-actions">'
    + '<button type="button" class="ghost" id="freg-no">取消</button>'
    + '<button type="button" class="primary" id="freg-yes">确认接入</button>'
    + "</div>");
  return new Promise((resolve) => {
    dlg.querySelector("#freg-no").addEventListener("click", () => { dlg.close(); resolve(false); });
    dlg.querySelector("#freg-yes").addEventListener("click", () => { dlg.close(); resolve(true); });
  });
}

factoryWireRegister();

/* ---------- 角标 / 徽章 ---------- */
async function refreshBadges() {
  let tasks;
  try { tasks = convFilter(await api("/api/tasks")); } catch { return; }
  setBadge("tasks", tasks.filter((t) => vocab().active.has(t.status)).length);
  let ap = 0;
  try {
    const apItems = await api("/api/approvals");
    ap = (Array.isArray(apItems) ? convFilter(apItems, (a) => a.task_id) : []).length;
  } catch {}
  setBadge("approvals", ap);
}
function setBadge(name, n) {
  const b = H("badge-" + name);
  b.textContent = String(n);
  b.classList.toggle("hidden", n === 0);
}

/* ---------- 悬浮回顶/回底控件：跟随 .wrap 滚动容器，按可滚动量自动显隐 ---------- */
(function bindScrollArrows() {
  const wrap = H("wrap");
  const up = H("to-top");
  const down = H("to-bottom");
  if (!wrap || !up || !down) return;
  const sync = () => {
    const over = wrap.scrollHeight > wrap.clientHeight + 8;
    const atBottom = over && wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 8;
    up.classList.toggle("hidden", !over);
    // 贴底时“回底”箭头正好压在聊天输入行（fixed 右下角）上会挡住输入/发送，贴底时隐藏
    down.classList.toggle("hidden", !over || atBottom);
  };
  up.addEventListener("click", () => wrap.scrollTo({ top: 0, behavior: "smooth" }));
  down.addEventListener("click", () => wrap.scrollTo({ top: wrap.scrollHeight, behavior: "smooth" }));
  wrap.addEventListener("scroll", sync, { passive: true });
  window.addEventListener("resize", sync);
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(sync);
    ro.observe(wrap);
    document.querySelectorAll(".panel").forEach((p) => ro.observe(p));
  }
  sync();
})();

/* ---------- 启动 ---------- */
if (state.token) {
  tryLogin(state.token).catch(() => showLogin(""));
  loadConversations();
} else {
  showLogin("");
}
/* ---------- 票 14：端到端执行监控台（只读）；#168 重做 ---------- */
/* #168：前端呈现常量（只渲染、不造数）：角色/关注原因/CI/事件类型中文标签，
   表外码一律如实回退原值（#92 纪律）。流水线六阶段名按 Issue #168 验收口径；
   issue 自身阶段标签仍消费后端 stage_label（后端单一来源，前端不重映射）。 */
const FDASH_ROLE_LABELS = { planner: "规划", dev: "开发", reviewer: "评审",
  external: "外部代理" };  // #170：外部代理上报会话（source 徽章另显来源）
const FDASH_ATTENTION_LABELS = {
  unknown_task: "任务未知", waiting_approval: "等待审批",
  failed: "任务失败", unknown_time: "时间未知", stalled: "卡滞",
  no_heartbeat: "无心跳",  // #169：从无心跳回退判超阈（与时间行「心跳 无」同口径）
};
const FDASH_FILTERS = [["all", "全部"], ["running", "运行中"],
  ["attention", "需要关注"], ["done", "已完成"]];
const FDASH_STAGES = ["规划", "开发", "提 PR", "评审", "CI", "合并"];
const FDASH_CI_LABELS = { passed: "通过", failed: "失败", pending: "进行中", unavailable: "不可用" };
/* 事件类型 → 中文动作（时间线可读性）；表外 kind 原样保留（不造假标签）。 */
const FDASH_KIND_LABELS = {
  task_created: "创建任务", task_retry: "重试任务", task_retry_scheduled: "安排重试",
  task_retry_exhausted: "重试耗尽", task_failed: "任务失败",
  review_task_created: "创建评审任务", review_task_failed: "评审任务失败",
  review_passed: "评审通过", review_redispatched: "评审重派",
  machine_transition: "机器状态转移", machine_release: "机器释放",
  recovery_attempt: "恢复尝试", recovery_verify_failed: "恢复验证失败",
  merged: "已合并", merge_started: "开始合并", merge_failed: "合并失败",
  merge_ready: "可合并", merge_refused: "合并被拒", merge_uncertain: "合并不确定",
  pr_open: "PR 已开", pr_failed: "PR 失败", pr_missing: "PR 缺失",
  push_failed: "推送失败", issues_created: "批量建 Issue",
  planning_promoted: "规划升级", human_transition: "人工转移",
  factory_report: "工厂上报", delivery_report: "交付上报",
  integration_breaker_set: "熔断置位", integration_breaker_cleared: "熔断解除",
  worktree: "工作树变更", worktree_failed: "工作树失败",
  restart_reconciled: "重启对账", base_verified: "基线已验证",
  base_verify_failed: "基线验证失败",
};

const fdash = {
  cursor: null, limit: 50,
  seq: 0,                 // #168：快照请求序号——过期响应丢弃，防旧盖新（竞态）
  tlSeq: 0,               // #168：时间线请求序号（同纪律；重置/加载更多互不踩踏）
  lastOkAt: null,         // #168：最后一次成功刷新时间（失败横幅「最后成功时间」）
  failSlot: null,         // #168：失败横幅槽引用（成功重建随整板重置）
  tlHead: null,           // #168：时间线事件容器引用（重建后指向新节点）
  openIssues: new Set(),  // #168：已展开详情的 issue——自动刷新全量重建后恢复
  detailCache: new Map(), // #168：issue_id → 详情节点（重建恢复直接复用，不重新 fetch）
};

function fdashSec(id, title) {
  const s = document.createElement("section");
  s.className = "fdash-sec";
  s.id = id;
  s.innerHTML = "<h4>" + esc(title) + "</h4>";
  H("factory-dashboard").appendChild(s);
  return s;
}

/* #168：时间戳/时长/字段值渲染——缺失一律「未知」，不拿当前时间冒充（后端同纪律）。 */
function fdashTs(ts) {
  if (ts === null || ts === undefined || ts === "") return "未知";
  return String(ts).replace("T", " ").slice(0, 16);
}
function fdashDur(sec) {
  const n = Number(sec);
  if (sec === null || sec === undefined || !isFinite(n) || n < 0) return "未知";
  if (n < 60) return Math.floor(n) + " 秒";
  if (n < 3600) return Math.floor(n / 60) + " 分钟";
  return Math.floor(n / 3600) + " 小时 " + Math.floor((n % 3600) / 60) + " 分钟";
}
function fdashVal(v) {  // KPI/字段值：缺失 → 「未知」（0 是事实，不吞）
  return v === null || v === undefined ? "未知" : String(v);
}
function fdashNum(v) {  // 编号类：缺失 → 「?」（与既有 issue 行口径一致）
  return v === null || v === undefined ? "?" : String(v);
}

/* #168：刷新失败横幅——不清旧数据，只在面板顶部槽位提示「最后成功时间」。
   槽位策略：成功重建时先建空槽（首子元素）并记引用；失败时槽还在直接填充，
   不在（首次加载即失败）则新建。 */
function fdashFailBar(box) {
  let slot = fdash.failSlot;
  if (!slot) {
    slot = document.createElement("div");
    slot.className = "fdash-fail-slot";
    fdash.failSlot = slot;
    box.appendChild(slot);
  }
  slot.innerHTML = "";
  const bar = document.createElement("div");
  bar.className = "fdash-fail";
  bar.textContent = fdash.lastOkAt
    ? "刷新失败，最后成功时间：" + fdashTs(fdash.lastOkAt) + "，已保留上次数据。"
    : "刷新失败，最后成功时间：无（首次加载即失败）。";
  slot.appendChild(bar);
}

/* #168：监控台刷新（自动刷新与手动刷新共用同一全量重建路径）。
   preserve=true（轮询 tick / 追平）保留阅读滚动位置；失败保留旧数据只挂横幅；
   序号守卫丢弃过期响应（旧请求晚到不得盖掉新数据）。 */
async function refreshFactoryDashboard(preserve) {
  const box = H("factory-dashboard");
  if (!box) return;  // 面板未挂载（最小 DOM 桩/异常布局）：直接跳过
  const conv = state.activeConv;
  const q = conv ? "?conversation_id=" + encodeURIComponent(conv) : "";
  const seq = ++fdash.seq;
  let snap;
  try { snap = await api("/api/factory/dashboard" + q); }
  catch {
    // #168 验证修复：过期请求晚失败不挂横幅（新请求已成功/接管时，失败事实由
    // 最新一次请求的结局决定），否则旧数据上会错误出现「刷新失败」
    if (seq !== fdash.seq) return;
    fdashFailBar(box);
    return;
  }
  if (seq !== fdash.seq) return;  // 过期响应：已有更新的刷新接管，丢弃
  fdash.lastOkAt = new Date().toISOString();
  const wrap = H("wrap");
  const top = wrap && preserve ? wrap.scrollTop : 0;
  box.innerHTML = "";
  fdash.cursor = null;
  fdash.failSlot = null;
  const slot = document.createElement("div");
  slot.className = "fdash-fail-slot";
  box.appendChild(slot);
  fdash.failSlot = slot;
  renderFdashStatusBar(snap, fdashSec("fdash-status", "产线状态"));
  renderFdashAgents(snap, fdashSec("fdash-agents", "代理工作台"));
  renderFdashIssues(snap, fdashSec("fdash-issues", "Issue 流水线"));
  renderFdashPrs(snap, fdashSec("fdash-prs", "PR / CI"));
  renderFdashWorktrees(snap, fdashSec("fdash-worktrees", "Worktree"));
  renderFdashApprovals(snap, fdashSec("fdash-approvals", "审批等待"));
  renderFdashTimelineHead(snap, fdashSec("fdash-timeline", "时间线"));
  if (wrap && preserve) wrap.scrollTop = top;  // 后台刷新全量重建不打断阅读位置
  await fdashLoadTimeline(true);  // 等待时间线装载完成：刷新语义完整、测试可判定
}

/* #168：顶部状态条 + KPI。状态条三态：熔断 > 需要关注 > 产线正常（文字标签，
   不只靠颜色）；summary 缺失整体降级「未知」，不造数。KPI 前四项消费顶层
   summary（#167 契约），后四项沿用既有 task_status/阈值/覆盖口径。 */
function renderFdashStatusBar(s, sec) {
  const sm = s.summary || null;
  let cls = "ok", txt = "产线正常";
  if (!sm) { cls = "warn"; txt = "未知"; }
  else if (sm.breaker_active) { cls = "bad"; txt = "熔断"; }
  else if (sm.attention_count > 0) { cls = "warn"; txt = "需要关注"; }
  const bar = document.createElement("div");
  bar.className = "fdash-statusbar";
  bar.innerHTML = '<span class="fdash-line ' + cls + '">' + esc(txt) + "</span>"
    + ' <span class="muted">最后刷新 ' + esc(fdashTs(fdash.lastOkAt || s.generated_at)) + "</span>";
  sec.appendChild(bar);
  const grid = document.createElement("div");
  grid.className = "fdash-grid";
  [["运行中代理", sm ? sm.running_agents : null],
   ["进行中 Issue", sm ? sm.active_issues : null],
   ["需要关注", sm ? sm.attention_count : null],
   ["等待 CI / 评审", sm ? sm.waiting_ci_or_review : null],
   ["活跃任务", (s.task_status || {}).active],
   ["排队任务", (s.task_status || {}).queued],
   ["卡滞阈值（分钟）", s.stall_threshold_min],
   ["事件覆盖", s.event_coverage === "truncated" ? "截断"
     : s.event_coverage === "complete" ? "完整" : null]]
  .forEach(([k, v]) => {
    const c = document.createElement("div");
    c.className = "card fdash-kpi";
    c.innerHTML = "<div class=\"kv\"><b>" + esc(String(k)) + "</b></div>"
      + "<div class=\"kv fdash-state\">" + esc(fdashVal(v)) + "</div>";
    grid.appendChild(c);
  });
  sec.appendChild(grid);
  const n = (s.issues || []).length + (s.approvals || []).length
    + (s.prs || []).length + (s.agents || []).length;
  if (n === 0) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "暂无监控数据";
    sec.appendChild(e);
  }
}

/* #168：代理工作台——按角色卡渲染（snap.agents[].roles[]）。筛选（全部/运行中/
   需要关注/已完成）存前端状态 state.factoryFilter：自动刷新全量重建后保持，
   切换筛选只重绘卡片、不重发请求；显式空态（有数据被筛掉 / 本来就没有）。 */
function fdashRoleMatchFilter(r, f) {
  if (f === "running") return r.status === "running";
  if (f === "attention") return !!r.attention;
  if (f === "done") return vocab().settled.has(r.status);  // #92：终态集消费词表清单
  return true;
}
function renderFdashAgents(s, sec) {
  const bar = document.createElement("div");
  bar.className = "fdash-filter";
  FDASH_FILTERS.forEach(([val, label]) => {
    const b = document.createElement("button");
    b.type = "button";  // 原生 <button>：键盘可操作（无障碍要求）
    b.className = "ghost fdash-filter-btn" + (state.factoryFilter === val ? " active" : "");
    b.textContent = label;
    b.addEventListener("click", () => {
      if (state.factoryFilter === val) return;
      state.factoryFilter = val;
      Array.prototype.forEach.call(bar.children, (x) => x.classList.toggle("active", x === b));
      paint();
    });
    bar.appendChild(b);
  });
  sec.appendChild(bar);
  const cards = document.createElement("div");
  cards.className = "fdash-agent-grid";
  sec.appendChild(cards);
  const paint = () => {
    cards.innerHTML = "";
    const all = [];
    (s.agents || []).forEach((row) => {
      (row.roles || []).forEach((r) => all.push({ row: row, r: r }));
    });
    const shown = all.filter((x) => fdashRoleMatchFilter(x.r, state.factoryFilter));
    if (!shown.length) {
      const e = document.createElement("div");
      e.className = "empty";
      e.textContent = all.length ? "无符合筛选的代理" : "暂无代理活动";
      cards.appendChild(e);
      return;
    }
    shown.forEach((x) => cards.appendChild(fdashAgentCard(x.r)));
  };
  paint();
}

/* #168：单角色卡。current_action / last_heartbeat_at 为心跳契约字段（#169 已接通：
   有值如实显示；null → 「暂无动作上报」/「无」，不按运行时长猜动作）。
   「卡滞：超过阈值无活动」补充行仅限 stalled=true 且关注原因非 stalled/no_heartbeat
   （#169：no_heartbeat 已由关注行完整表达，且「卡滞」一词专属停跳语义，不双行）。
   source ≠ factory → 外部代理徽标（如实显示来源原值）。所有后端字符串经 esc()。 */
function fdashAgentCard(r) {
  const c = document.createElement("div");
  const att = !!r.attention;
  c.className = "card fdash-agent" + (att ? " fdash-attention" : "");
  const aid = r.agent_id === null || r.agent_id === undefined ? "" : String(r.agent_id);
  const src = r.source && r.source !== "factory"
    ? ' <span class="fdash-src" title="外部代理">' + esc(r.source) + "</span>" : "";
  const hasIssue = r.issue_number !== null && r.issue_number !== undefined;
  c.innerHTML =
    '<div class="kv"><b>' + esc(FDASH_ROLE_LABELS[r.role] || r.role || "未知") + "</b>"
    + ' <span class="fdash-state' + (att ? " bad" : "") + '">'
    + esc(r.status_label || r.status || "未知") + "</span>" + src + "</div>"
    + '<div class="kv fdash-mut fdash-trunc" title="' + esc(aid) + '">代理 ' + esc(aid || "未知") + "</div>"
    + '<div class="kv fdash-trunc" title="' + esc(r.issue_title || "") + '">'
    + (hasIssue ? "#" + esc(String(r.issue_number)) : "无关联 Issue")
    + (r.issue_title ? " " + esc(r.issue_title) : "") + "</div>"
    + '<div class="kv fdash-mut">当前动作：' + esc(r.current_action || "暂无动作上报") + "</div>"
    + '<div class="kv fdash-mut">运行 ' + esc(fdashDur(r.elapsed_seconds))
    + " · 最后活动 " + esc(fdashTs(r.last_activity_at))
    + " · 心跳 " + esc(r.last_heartbeat_at ? fdashTs(r.last_heartbeat_at) : "无") + "</div>"
    + (att ? '<div class="kv fdash-reason">关注：'
      + esc(FDASH_ATTENTION_LABELS[r.attention_reason] || r.attention_reason || "未知") + "</div>" : "")
    + (r.stalled === true && r.attention_reason !== "stalled"
      && r.attention_reason !== "no_heartbeat"
      ? '<div class="kv fdash-reason">卡滞：超过阈值无活动</div>' : "");
  return c;
}

async function fdashIssueDetail(iid) {
  const p = H("fdash-detail-" + iid);
  if (!p) return;
  p.textContent = "加载中…";
  let d;
  try { d = await api("/api/factory/dashboard/issues/" + encodeURIComponent(iid)); }
  catch { p.textContent = "详情不可用"; return; }
  p.innerHTML = "";
  const b = d.issue;
  const rows = [["上游依赖", (b.upstreams || []).length ? b.upstreams.map(u => "#" + u.gh_issue_number + " " + u.state_label).join("、") : "无"],
    ["重试次数", b.retry_count],
    ["PR", b.pr_number ? "#" + b.pr_number : "无"],
    ["等待判定", b.waiting_view && b.waiting_view.wait_reason ? b.waiting_view.wait_reason : "无"]];
  const evs = (d.events || []).slice(-5)
    .map(e => e.kind + " → " + (e.to_state || "-")).join("；");
  rows.push(["最近事件", evs || "无"]);
  rows.forEach(([k, v]) => {
    const r = document.createElement("div");
    r.className = "kv";
    r.innerHTML = "<b>" + esc(String(k)) + "</b> " + esc(String(v));
    p.appendChild(r);
  });
  // #38 子单 D / #92：恢复呈现收成一个——与工厂 BLOCKED 卡片共用
  // recoveryDiagHtml（仅恢复子态存在时渲染，行为同旧「机器诊断行」）
  const rec = b.recovery || {};
  if (rec.state) {
    const diag = document.createElement("div");
    diag.innerHTML = recoveryDiagHtml(rec);
    p.appendChild(diag);
  }
}

/* #168：Issue 流水线——正常六阶段（stage_index 0–5）：当前高亮、过往完成色；
   done/blocked/paused/cancelled（stage_index=null）不硬塞流水线：醒目标签 +
   等待原因 + 下一步（有则渲染）。详情展开状态存 fdash.openIssues，自动刷新
   全量重建后恢复（缓存节点直接挂回，不重新 fetch）。 */
function renderFdashIssues(s, sec) {
  const list = s.issues || [];
  if (!list.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "暂无 issue";
    sec.appendChild(e);
    return;
  }
  list.forEach(b => {
    const c = document.createElement("div");
    const idx = b.stage_index;
    const normal = idx !== null && idx !== undefined;
    c.className = "card fdash-issue" + (normal ? "" : " fdash-issue-abn");
    let html = "<div class=\"kv\"><b>" + esc(b.repo_id || "未知")
      + "</b> #" + esc(fdashNum(b.gh_issue_number))
      + ' <span class="fdash-state">' + esc(b.stage_label || b.state_label || b.state || "未知") + "</span></div>";
    if (normal) {
      html += '<div class="fdash-pipe">';
      FDASH_STAGES.forEach((name, i) => {
        const cls = i === idx ? " cur" : (i < idx ? " done" : " todo");
        html += '<span class="fdash-stage' + cls + '">' + esc(name) + "</span>";
      });
      html += "</div>";
    } else {
      const flag = b.stage === "blocked" ? " bad"
        : (b.stage === "paused" || b.stage === "cancelled") ? " warn" : " ok";
      html += '<div class="kv"><span class="fdash-flag' + flag + '">'
        + esc(b.stage_label || b.state || "未知") + "</span></div>";
    }
    if (b.waiting_reason) html += '<div class="kv fdash-mut">等待原因：' + esc(b.waiting_reason) + "</div>";
    if (b.next_action) html += '<div class="kv fdash-mut">下一步：' + esc(b.next_action) + "</div>";
    const dev = b.dev_task || {};
    const pr = b.pr_number ? " PR#" + esc(String(b.pr_number)) : "";
    html += "<div class=\"kv fdash-mut fdash-trunc\" title=\"" + esc(dev.branch || "") + "\">分支 "
      + esc(dev.branch || "无")
      + " · 任务 " + esc(dev.status_label || dev.status || "未知")
      + (dev.retry_count ? " · 重试×" + esc(String(dev.retry_count)) : "") + pr + "</div>";
    c.innerHTML = html;
    c.style.cursor = "pointer";
    c.title = "点击查看全貌";
    const iid = b.issue_id;
    c.addEventListener("click", () => fdashToggleIssue(iid, c));
    // #168：自动刷新恢复——已展开的详情把缓存节点挂回新卡片（不重新 fetch）
    if (fdash.openIssues.has(iid) && fdash.detailCache.has(iid)) {
      c.appendChild(fdash.detailCache.get(iid));
    }
    sec.appendChild(c);
  });
}

/* #168：详情展开/收起。面板节点按 issue_id 缓存在 fdash.detailCache：收起只
   隐藏不丢弃；再展开/刷新重建直接复用，避免每次自动刷新重打详情接口。 */
function fdashToggleIssue(iid, card) {
  if (fdash.openIssues.has(iid)) {  // 已展开 → 收起
    fdash.openIssues.delete(iid);
    const p = fdash.detailCache.get(iid);
    if (p) p.style.display = "none";
    return;
  }
  fdash.openIssues.add(iid);
  let p = fdash.detailCache.get(iid);
  if (!p) {
    p = document.createElement("div");
    p.className = "fdash-detail";
    p.id = "fdash-detail-" + iid;
    fdash.detailCache.set(iid, p);
    card.appendChild(p);
    fdashIssueDetail(iid);
    return;
  }
  p.style.display = "";
  card.appendChild(p);  // 缓存节点挂回（真实 DOM 移动节点；桩下追加即可）
}

function renderFdashApprovals(s, sec) {
  const list = s.approvals || [];
  if (!list.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "无挂起审批";
    sec.appendChild(e);
    return;
  }
  list.forEach(a => {
    const c = document.createElement("div");
    c.className = "card fdash-approval";
    const wait = a.waited_minutes === null || a.waited_minutes === undefined
      ? "等待中" : "已等待 " + a.waited_minutes + " 分钟";
    const tmo = a.timed_out ? " · 已超时" : "";
    c.innerHTML = "<div class=\"kv\"><b>" + esc(String(a.kind || "未知"))
      + "</b> " + esc(String(a.path || ""))
      + (a.issue_id ? " · " + esc(a.issue_id) : "") + "</div>"
      + "<div class=\"kv fdash-mut\">" + esc(wait + tmo)
      + " · 任务 " + esc(a.task_status || "未知")
      + (a.wait_reason ? " · " + esc(a.wait_reason) : "") + "</div>";
    sec.appendChild(c);
  });
}

/* #168：PR / CI 区块——只呈现 merge 台账与 checks 事实；checks 缺失/不可用
   一律「未知/不可用 + 原因」，绝不猜 git 实况。长 sha 截断显示、title 全量。 */
function renderFdashPrs(s, sec) {
  const list = s.prs || [];
  if (!list.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "暂无 PR";
    sec.appendChild(e);
    return;
  }
  list.forEach(p => {
    const c = document.createElement("div");
    c.className = "card fdash-pr";
    const ck = p.checks || null;
    let ci = "未知";
    if (ck && ck.status) {
      ci = FDASH_CI_LABELS[ck.status] || ck.status;
      if (ck.status === "unavailable" && ck.reason) ci += "（" + ck.reason + "）";
    }
    const sha = p.head_sha ? String(p.head_sha) : "";
    c.innerHTML = "<div class=\"kv\"><b>" + esc(p.repo_id || "未知") + "</b> PR#"
      + esc(fdashNum(p.pr_number))
      + ' <span class="fdash-state">' + esc(p.state_label || p.state || "未知") + "</span></div>"
      + '<div class="kv fdash-mut">CI ' + esc(ci)
      + (sha ? ' · <span title="' + esc(sha) + '">' + esc(sha.slice(0, 7)) + "</span>" : "")
      + "</div>";
    sec.appendChild(c);
  });
}

/* #168：Worktree 区块——台账 + 租约占用；git_state 后端恒 unknown（不探测），
   如实显示「未知」，不猜 git 实况。长分支/路径截断显示、title 全量。 */
function renderFdashWorktrees(s, sec) {
  const list = s.worktrees || [];
  if (!list.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "暂无 worktree";
    sec.appendChild(e);
    return;
  }
  list.forEach(w => {
    const c = document.createElement("div");
    c.className = "card fdash-wt" + (w.occupied ? " fdash-wt-busy" : "");
    const branch = w.branch || "";
    const git = w.git_state && w.git_state !== "unknown" ? w.git_state : "未知";
    c.innerHTML = "<div class=\"kv\"><b>" + esc(w.repo_id || "未知仓库") + "</b>"
      + (w.occupied ? ' <span class="fdash-state warn">占用</span>'
        : ' <span class="fdash-state">空闲</span>')
      + (w.lease_holder ? ' <span class="fdash-mut">租约 ' + esc(w.lease_holder) + "</span>" : "") + "</div>"
      + '<div class="kv fdash-trunc" title="' + esc(branch) + '">分支 ' + esc(branch || "未知") + "</div>"
      + '<div class="kv fdash-mut fdash-trunc" title="' + esc(w.path || "") + '">'
      + esc(w.path || "路径未知") + "</div>"
      + '<div class="kv fdash-mut">台账状态 ' + esc(w.state || "未知")
      + " · git 实况 " + esc(git) + "</div>";
    sec.appendChild(c);
  });
}

function renderFdashTimelineHead(s, sec) {
  const head = document.createElement("div");
  head.className = "fdash-tl";
  sec.appendChild(head);
  fdash.tlHead = head;  // #168：引用留存——重建后指向新节点，加载器不再 querySelector
  const more = document.createElement("button");
  more.className = "ghost fdash-more";
  more.type = "button";
  more.textContent = "加载更多";
  more.addEventListener("click", () => fdashLoadTimeline(false));
  sec.appendChild(more);
  fdash.more = more;
}

/* #168：时间线加载——序号守卫（过期响应丢弃，不踩新重建的 DOM）；失败/过期
   不清空旧事件（先取后清）；事件动作消费中文标签表，表外 kind 原样保留。 */
async function fdashLoadTimeline(reset) {
  const sec = H("fdash-timeline");
  if (!sec) return;
  const head = fdash.tlHead;
  if (!head) return;
  const more = fdash.more;
  const snapSeq = fdash.seq;
  const tlSeq = ++fdash.tlSeq;
  if (reset) fdash.cursor = null;
  const conv = state.activeConv;
  let q = "?limit=" + fdash.limit;
  if (fdash.cursor !== null) q += "&before=" + fdash.cursor;
  if (conv) q += "&conversation_id=" + encodeURIComponent(conv);
  let t;
  try { t = await api("/api/factory/dashboard/timeline" + q); }
  catch { return; }  // 失败：保留旧事件与按钮状态，不清空
  if (snapSeq !== fdash.seq || tlSeq !== fdash.tlSeq) return;  // 过期响应：丢弃
  if (reset) head.innerHTML = "";
  (t.events || []).forEach(e => {
    const d = document.createElement("div");
    // #38 子单 D：恢复泳道（machine_transition / recovery_attempt /
    // machine_release / recovery_verify_failed）高亮标记
    const isRec = e.lane === "recovery";
    d.className = "kv" + (isRec ? " fdash-recovery" : "");
    const kind = e.kind || "";
    const action = FDASH_KIND_LABELS[kind] || kind || "未知事件";
    const trans = (e.from_state || e.to_state)
      ? "：" + esc(e.from_state || "?") + " → " + esc(e.to_state || "?") : "";
    d.innerHTML = "<b>" + esc(fdashTs(e.ts)) + "</b> " + esc(e.object_id || "未知对象")
      + " [" + esc(action) + "]" + trans
      + (isRec ? ' <span class="fdash-lane">恢复</span>' : "");
    head.appendChild(d);
  });
  fdash.cursor = t.next_cursor;
  if (more) more.style.display = t.next_cursor ? "" : "none";
}
