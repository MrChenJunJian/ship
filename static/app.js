const { createApp } = Vue;

async function api(method, url, body) {
  const r = await fetch(url, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty */ }
  if (!r.ok) throw new Error((data && data.detail) || ('请求失败 ' + r.status));
  return data;
}

const MERGE = {
  todo: ['待合并', ''], checking: ['检查中', 'blue'], waiting_ci: ['等 MR 流水线', 'blue'],
  waiting_dep: ['等依赖', 'amber'], waiting_merge: ['等待合并', 'amber'], merging: ['合并中', 'blue'], ci_running: ['目标分支 CI', 'blue'],
  done: ['已合并', 'green'], nochange: ['无改动', ''], conflict: ['有冲突', 'red'], ci_failed: ['CI 失败', 'red'],
  no_target: ['目标分支不存在', 'red'], no_source: ['无开发分支', ''], error: ['出错', 'red'], mr_closed: ['MR 已关闭', 'amber'],
};
const BUILD = {
  todo: ['未发布', ''], queued: ['排队中', 'blue'], building: ['构建中', 'blue'], success: ['已发布', 'green'], failed: ['发布失败', 'red'], aborted: ['已取消', 'amber'],
};
const BAD = ['conflict', 'ci_failed', 'no_target', 'error'];

createApp({
  data() {
    return {
      view: 'tasks', tasks: [], total: 0, query: '', fTarget: '', fSource: '', bq: '', branchOpts: { targets: [], sources: [] }, limit: 30, task: null, projects: [], envs: [], settings: null, showArchived: false,
      testRes: {}, probeJob: '', probeRes: [], bulkText: '',
      syncing: false, syncMsg: '', syncErrs: [], lastSync: 0,
      newEnv: { label: '', target_branch: '', jenkins_env: '', auto_merge: true },
      tm: { open: false, id: null, req_no: '', req_name: '', source_branch: '', design_url: '', ids: [], filter: '', scanning: false, scanMsg: '', scanErrs: [], parsing: false, parseMsg: '', parseWarn: [] },
      curGid: null, sqlOpen: false, am: false,
      sqlBusy: false, sqlStrip: localStorage.getItem('sqlStrip') === '1', sp: { open: false, text: '' },
      bp: { open: false, g: null, r: null, q: '', items: [], cur: '', loading: false, busy: false },
      gm: { open: false, id: null, label: '', target_branch: '', jenkins_env: '', auto_merge: true, assignee_id: null, assignee_name: '', q: '', users: [], env_id: null },
      lg: { open: false, gid: null, label: '', items: [], last: 0 },
      pm: { open: false, g: {}, mode: '', loading: false, rows: [], ids: [] },
      blk: { list: [], sel: [], filter: '', drag: [], over: null, tid: null, custom: false, own: [] },
      cf: { open: false, title: '', msg: '', rows: [], notes: [], checks: [], ok: '确定', danger: false },
      toast: { msg: '', err: false, k: 0 }, testBusy: '', _toastT: null, timer: null,
      projOpen: false, pq: '', ptype: 'all', pcollapsed: {}, pshow: 30, pedit: 0, addOpen: false,
      menu: '', openMsg: {}, hidT: [], hidG: [], lgAuto: true, lgErr: false, showTok: { gitlab_token: false, confluence_token: false, jenkins_token: false }, prevRun: {}, notifyMode: 'system', unread: 0, msgs: [], msgTotal: 0, msgFlt: 'all', md: { open: false, m: null }, _lastFocus: null,
      theme: localStorage.getItem('shipTheme') || 'auto', flt: 'all', motion: localStorage.getItem('shipMotion') !== 'off', loaded: false, showTop: false,
    };
  },
  computed: {
    projTabs() {
      const m = {};
      for (const p of this.projects) (m[p.type_label] = m[p.type_label] || { k: p.type_label, t: p.type_label, rank: p.rank, n: 0 }).n++;
      const dep = this.projects.filter(p => p.no_deploy).length;
      return [{ k: 'all', t: '全部', n: this.projects.length }, ...Object.values(m).sort((a, b) => a.rank - b.rank), ...(dep ? [{ k: '__dep', t: '依赖工程', n: dep }] : [])];
    },
    projFiltered() {
      const ws = this.pq.trim().toLowerCase().split(/\s+/).filter(Boolean);
      return this.projects.filter(p => {
        if (this.ptype === '__dep' ? !p.no_deploy : (this.ptype !== 'all' && p.type_label !== this.ptype)) return false;
        const s = `${p.name} ${p.gitlab_path} ${p.jenkins_job || ''}`.toLowerCase();
        return ws.every(w => s.includes(w));
      });
    },
    projGroups() {
      const list = this.pq.trim() ? this.projFiltered : this.projFiltered.slice(0, this.pshow);
      const m = {};
      for (const p of list) (m[p.rank + '|' + p.type_label] = m[p.rank + '|' + p.type_label] || { key: p.rank + '|' + p.type_label, label: p.type_label, items: [] }).items.push(p);
      return Object.keys(m).sort().map(k => m[k]);
    },
    lgItemsLen() { return this.lgView.length; },
    lgView() { return this.lgErr ? this.lg.items.filter(l => l.level === 'error') : this.lg.items; },
    anyModal() { return !!(this.cf.open || this.bp.open || this.tm.open || this.gm.open || this.pm.open || this.sp.open || this.md.open || this.am); },
    branchFilters() {
      const kw = this.bq.trim().toLowerCase();
      const mk = (k, name, tip, val, opts) => ({ k, name, tip, val, opts, shown: kw ? opts.filter(b => b.toLowerCase().includes(kw)) : opts });
      return [
        mk('t', '目标分支', '按合并目标分支筛选', this.fTarget, this.branchOpts.targets),
        mk('s', '开发分支', '按开发分支筛选', this.fSource, this.branchOpts.sources),
      ];
    },
    msgList() { return this.msgs.filter(m => this.msgFlt === 'unread' ? !m.is_read : this.msgFlt === 'failed' ? m.kind === 'failed' : true); },
    // group by day, newest first: 今天 / 昨天 / 日期
    msgGroups() {
      const pad = n => String(n).padStart(2, '0'), ymd = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
      const now = new Date(), today = ymd(now), yest = ymd(new Date(now.getTime() - 864e5)), g = [];
      for (const m of this.msgList) {
        const day = (m.created_at || '').slice(0, 10);
        if (!g.length || g[g.length - 1].day !== day) g.push({ day, label: day === today ? '今天' : day === yest ? '昨天' : day, items: [] });
        g[g.length - 1].items.push(m);
      }
      return g;
    },
    themeIcon() { return { auto: '🖥️', light: '☀️', dark: '🌙' }[this.theme]; },
    themeLabel() { return { auto: '跟随系统', light: '浅色', dark: '深色' }[this.theme]; },
    filterDefs() {
      const run = t => t.targets.some(g => g.run_state === 'running');
      const bad = t => t.targets.some(g => g.run_state === 'failed');
      const sql = t => this.sqlPending(t);
      return [
        { k: 'all', t: '全部', n: this.tasks.length },
        { k: 'run', t: '运行中', n: this.tasks.filter(run).length },
        { k: 'bad', t: '失败', n: this.tasks.filter(bad).length },
        { k: 'sql', t: 'SQL 未刷', n: this.tasks.filter(sql).length },
      ];
    },
    shownTasks() {
      const f = { all: () => true, run: t => t.targets.some(g => g.run_state === 'running'),
        bad: t => t.targets.some(g => g.run_state === 'failed'), sql: t => this.sqlPending(t) }[this.flt];
      return this.tasks.filter(f);
    },
    selectedProjects() {
      const ids = new Set(this.tm.ids);
      return this.projects.filter(p => ids.has(p.id))
        .sort((a, b) => (a.rank - b.rank) || a.name.localeCompare(b.name));
    },
    sqlDbs() { return [...new Set(((this.task && this.task.sqls) || []).map(s => s.db).filter(Boolean))]; },
    pubTotal() {
      return this.pm.rows.filter(r => r.locked && r.ok).length + this.pm.ids.length;
    },
    pmap() { const m = {}; for (const p of this.projects) m[p.id] = p; return m; },
    poolAll() {
      const used = new Set(this.blk.list.flatMap(b => b.ids));
      const own = this.blk.tid ? new Set(this.blk.own) : null;  // one task: only that task's projects
      return this.projects.filter(p => !used.has(p.id) && (!own || own.has(p.id)));
    },
    pool() {
      const f = this.blk.filter.trim().toLowerCase();
      return this.poolAll.filter(p => !f || p.name.toLowerCase().includes(f));
    },
    poolGroups() {
      const m = {};
      for (const p of this.pool) {
        const k = p.rank + '|' + p.type_label;
        (m[k] = m[k] || { label: p.type_label, items: [] }).items.push(p);
      }
      return Object.keys(m).sort().map(k => m[k]);
    },
    groupedProjects() {
      const f = this.tm.filter.trim().toLowerCase();
      const m = {};
      for (const p of this.projects) {
        if (f && !p.name.toLowerCase().includes(f)) continue;
        const k = p.rank + '|' + p.type_label;
        (m[k] = m[k] || { label: p.type_label, items: [] }).items.push(p);
      }
      return Object.keys(m).sort().map(k => m[k]);
    },
  },
  async mounted() {
    this.applyTheme(); this.applyMotion();
    window.addEventListener('keydown', this.onKey);
    document.addEventListener('click', () => { this.menu = ''; });
    this.$watch('anyModal', open => {
      if (open) {
        this._lastFocus = document.activeElement;
        this.$nextTick(() => {
          const m = document.querySelector('.mask .modal');
          if (m && !m.contains(document.activeElement)) { const f = m.querySelector('input:not([type=checkbox]),textarea,select,button.pri,button'); if (f) f.focus(); }
        });
      } else if (this._lastFocus && document.contains(this._lastFocus)) { this._lastFocus.focus(); this._lastFocus = null; }
    });
    this.$watch('lgItemsLen', () => { if (this.lgAuto) this.$nextTick(() => { const b = this.$refs.logbox; if (b) b.scrollTop = b.scrollHeight; }); });
    window.addEventListener('scroll', () => { this.showTop = window.scrollY > 500; }, { passive: true });
    await this.loadCommon();
    try { this.notifyMode = (await api('GET', '/api/settings')).notify_mode || 'system'; } catch (e) { /* default */ }
    await this.loadTasks();
    this.loaded = true;
    this.timer = setInterval(() => this.tick(), 2000);
    const m = location.hash.match(/^#task=(\d+)/);
    if (m) this.openDetail(+m[1]);
  },
  methods: {
    pct(a, b) { return b ? Math.round(a * 100 / b) : 0; },
  cstate(t) { const a = t.targets || []; return a.some(g => g.run_state === 'failed') ? 'st-bad' : a.some(g => g.run_state === 'running') ? 'st-run' : (a.length && a.every(g => g.build_total && g.built >= g.build_total)) ? 'st-ok' : ''; },
    // In-page confirm dialog (replaces window.confirm). ask('text' | {title, msg, rows, notes, ok, danger}) -> Promise<boolean>
    ask(o) {
      if (typeof o === 'string') o = { msg: o };
      const danger = o.danger !== undefined ? o.danger : /^(删除|停止|取消|关闭)/.test(o.msg || '');
      if (this._cfRes) this._cfRes(false);
      this.cf = { open: true, title: o.title || (danger ? '请确认' : '提示'), msg: o.msg || '', rows: o.rows || [], notes: o.notes || [], checks: (o.checks || []).map(c => ({ ...c })),
        ok: o.ok || (danger ? '确定' : '继续'), danger };
      this.$nextTick(() => { const b = document.getElementById('cf-ok'); if (b) b.focus(); });
      return new Promise(res => { this._cfRes = res; });
    },
    cfDone(v) { this.cf.open = false; const r = this._cfRes; this._cfRes = null; if (r) r(v); },
    applyMotion() { document.documentElement.toggleAttribute('data-motion-off', !this.motion); },
    toggleMotion() {
      this.motion = !this.motion;
      localStorage.setItem('shipMotion', this.motion ? 'on' : 'off');
      this.applyMotion(); this.say('动画：' + (this.motion ? '已开启' : '已关闭'));
    },
    applyTheme() {
      if (this.theme === 'auto') document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', this.theme);
    },
    cycleTheme() {
      this.theme = { auto: 'light', light: 'dark', dark: 'auto' }[this.theme];
      localStorage.setItem('shipTheme', this.theme);
      this.applyTheme(); this.say('主题：' + this.themeLabel);
    },
    toTop() { window.scrollTo({ top: 0, behavior: 'smooth' }); },
    // keyboard: "/" search, "n" new task, Esc closes the top-most dialog
    onKey(e) {
      if (e.key === 'Escape') {
        if (this.cf.open) return this.cfDone(false);
        for (const k of ['md', 'bp', 'gm', 'sp', 'pm', 'tm']) if (this[k].open) return (this[k].open = false);
        if (this.am) return (this.am = false);
        return;
      }
      if (e.key === 'Tab' && this.anyModal) {   // keep focus inside the open dialog
        const m = [...document.querySelectorAll('.mask .modal')].pop();
        const f = m ? [...m.querySelectorAll('input,textarea,select,button,a[href],[tabindex]')].filter(x => !x.disabled && x.offsetParent !== null && x.tabIndex >= 0) : [];
        if (f.length) {
          const first = f[0], last = f[f.length - 1];
          if (e.shiftKey && (document.activeElement === first || !m.contains(document.activeElement))) { e.preventDefault(); last.focus(); }
          else if (!e.shiftKey && (document.activeElement === last || !m.contains(document.activeElement))) { e.preventDefault(); first.focus(); }
        }
        return;
      }
      const el = e.target, typing = el && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || (el && el.isContentEditable);
      if (typing || e.ctrlKey || e.metaKey || e.altKey || this.cf.open || this.bp.open || this.tm.open || this.gm.open || this.pm.open || this.sp.open || this.md.open || this.am) return;
      if (this.view === 'tasks' && e.key === '/') { e.preventDefault(); const q = document.getElementById('q'); if (q) q.focus(); }
      else if (this.view === 'tasks' && (e.key === 'n' || e.key === 'N')) { e.preventDefault(); this.openTask(); }
    },
    say(msg, err = false, act = null, ms = 0) {
      const dur = ms || (err ? 5000 : 1800);
      this.toast = { msg, err, k: this.toast.k + 1, act, dur };
      clearTimeout(this._toastT);
      this._toastT = setTimeout(() => (this.toast.msg = ''), dur);
    },
    // do it "later": hide now, really do it after 5s unless the user taps undo
    undoable(msg, hide, show, doIt) {
      hide();
      const t = setTimeout(async () => { try { await doIt(); } catch (e) { show(); } }, 5000);
      this.say(msg, false, { t: '撤销', fn: () => { clearTimeout(t); show(); this.toast.msg = ''; } }, 5000);
    },
    toggleGrp(k) { this.pcollapsed = { ...this.pcollapsed, [k]: !this.pcollapsed[k] }; },
    toggleMenu(k) { this.menu = this.menu === k ? '' : k; },
    toggleMsg(k) { this.openMsg = { ...this.openMsg, [k]: !this.openMsg[k] }; },
    // a long failure text -> one short line; the full text and links open on click
    brief(m) {
      const s = (m || '').replace(/https?:\/\/[^\s)）]+/g, '').replace(/\bCI failed\b/i, 'CI 失败').replace(/\bpipeline\b/ig, '流水线')
        .replace(/\s+/g, ' ').replace(/[\s:：,，;；]+$/, '').trim();
      return s.length > 40 ? s.slice(0, 40) + '…' : s;
    },
    urls(m) { return (m || '').match(/https?:\/\/[^\s)）]+/g) || []; },
    hasMore(m) { return this.brief(m) !== (m || '').trim(); },
    async copyLogs() { await this.copy(this.lgView.map(l => l.ts.slice(11) + '  ' + l.msg).join('\n'), '已复制日志'); },
    async call(method, url, body, okMsg) {
      try {
        const r = await api(method, url, body);
        if (okMsg) this.say(okMsg);
        return r;
      } catch (e) { this.say(e.message, true); throw e; }
    },
    async loadCommon() {
      [this.projects, this.envs] = await Promise.all([api('GET', '/api/projects'), api('GET', '/api/envs')]);
    },
    async loadTasks() {
      const r = await api('GET', `/api/tasks?archived=${this.showArchived ? 1 : 0}&limit=${this.limit}&q=${encodeURIComponent(this.query.trim())}&target=${encodeURIComponent(this.fTarget)}&source=${encodeURIComponent(this.fSource)}`);
      this.tasks = (Array.isArray(r) ? r : (r.items || [])).filter(t => !this.hidT.includes(t.id));
      this.total = Array.isArray(r) ? r.length : (r.total || 0);
      this.branchOpts = (!Array.isArray(r) && r.branches) || { targets: [], sources: [] };
      // a selected branch that no longer exists (task deleted or archived) would hide everything: reset it
      if (this.fTarget && !this.branchOpts.targets.includes(this.fTarget)) { this.fTarget = ''; return this.loadTasks(); }
      if (this.fSource && !this.branchOpts.sources.includes(this.fSource)) { this.fSource = ''; return this.loadTasks(); }
    },
    onSearch() {
      clearTimeout(this._searchT);
      this._searchT = setTimeout(() => { this.limit = 30; this.loadTasks(); }, 250);
    },
    onFilter() { this.limit = 30; this.loadTasks(); },
    toggleBranchMenu(k) { this.bq = ''; this.toggleMenu('b' + k); this.$nextTick(() => document.querySelector('.bfind')?.focus()); },
    pickBranch(k, v) { if (k === 't') this.fTarget = v; else this.fSource = v; this.menu = ''; this.onFilter(); },
    clearSearch() { this.query = ''; this.limit = 30; this.loadTasks(); },
    async loadMore() { this.limit += 30; await this.loadTasks(); },
    async loadTask() {
      if (!this.task) return;
      const t = await api('GET', '/api/tasks/' + this.task.id);
      t.targets = t.targets.filter(g => !this.hidG.includes(g.id));
      this.task = t; this.pickTarget();
    },
    // the environment tab: keep the current one; else the one used last time (remembered by name); else the first
    pickTarget() {
      const ts = (this.task && this.task.targets) || [];
      if (!ts.length) { this.curGid = null; return; }
      if (ts.some(t => t.id === this.curGid)) return;
      const saved = localStorage.getItem('shipEnv');
      this.curGid = (ts.find(t => t.label === saved) || ts[0]).id;
    },
    selTarget(g) { this.curGid = g.id; localStorage.setItem('shipEnv', g.label); },
    shownTargets() { return ((this.task && this.task.targets) || []).filter(g => g.id === this.curGid); },
    async tick() {
      this.pollMsgs();
      try {
        if (this.view === 'task' && this.task) {
          await this.loadTask();
          if (this.lg.open) await this.loadLogs();
          this.watchRuns(this.task.targets, this.task.req_name);
        } else if (this.view === 'tasks') { await this.loadTasks(); this.watchRuns(this.tasks.flatMap(t => t.targets.map(g => ({ ...g, _t: t.req_name, _tid: t.id })))); }
        else document.title = '发布助手';
      } catch (e) { /* polling errors are silent */ }
    },
    // tell the user when a run ends, and show progress in the tab title
    watchRuns(gs, name) {
      let done = 0, all = 0, running = 0;
      for (const g of gs) {
        const prev = this.prevRun[g.id];
        if (prev === 'running' && g.run_state !== 'running') {
          const who = `「${g._t || name || ''} ${g.label}」`;
          const verb = { merge: '合并', deploy: '发布' }[g.run_mode] || '合并发布';
          const tid = g._tid || (this.task && this.task.id);
          if (g.run_state === 'done') { this.say(`${who}已完成`); this.browserNotify(`${verb}完成`, `${who}${this.brief(g.run_msg)}`, tid); }
          else if (g.run_state === 'failed') { this.say(`${who}已中止：${this.brief(g.run_msg)}`, true); this.browserNotify(`${verb}中止`, `${who}${this.brief(g.run_msg)}`, tid); }
        }
        this.prevRun[g.id] = g.run_state;
        if (g.run_state === 'running') { running++; done += (g.merged || 0) + (g.built || 0); all += (g.merge_total || 0) + (g.build_total || 0); }
      }
      if (this.view === 'task' && this.task) {
        const g = gs.find(x => x.run_state === 'running');
        if (g && g.rows) {  // same rule as the list: count only the steps that apply
          const en = g.rows.filter(r => r.enabled);
          const mt = en.filter(r => r.merge_state !== 'no_source'), bt = en.filter(r => !r.no_deploy);
          const d = mt.filter(r => ['done', 'nochange'].includes(r.merge_state)).length + bt.filter(r => r.build_state === 'success').length;
          document.title = `(${d}/${mt.length + bt.length}) 运行中 · 发布助手`; return;
        }
      }
      document.title = running ? `(${done}/${all}) 运行中 · 发布助手` : '发布助手';
    },
    async go(v) {
      this.view = v; this.lg.open = false;
      location.hash = '';
      if (v === 'tasks') { await this.loadTasks(); this.task = null; }
      if (v === 'blocks') {
        await this.loadCommon();
        const bs = await api('GET', '/api/blocks');
        this.blk = { list: bs.map(b => ({ name: b.name, ids: b.project_ids })), sel: [], filter: '', drag: [], over: null, tid: null, custom: false, own: [] };
      }
      if (v === 'messages') await this.loadMessages();
      if (v === 'settings') {
        this.settings = await api('GET', '/api/settings'); this.testRes = {};
        await this.loadCommon();
      }
    },
    async openDetail(id) {
      this.task = await api('GET', '/api/tasks/' + id);
      this.curGid = null; this.sqlOpen = false; this.pickTarget();
      await this.loadCommon();
      this.view = 'task'; location.hash = '#task=' + id;
    },

    // ---------- message log
    async pollMsgs() {
      try {
        if (this.view === 'messages') { if (!this.md.open) await this.loadMessages(); }
        else this.unread = (await api('GET', '/api/messages/unread')).unread;
      } catch (e) { /* silent */ }
    },
    async loadMessages() { const r = await api('GET', '/api/messages?limit=200'); this.msgs = r.items; this.msgTotal = r.total; this.unread = r.unread; },
    async showMsg(m) {
      try {
        const d = await api('GET', '/api/messages/' + m.id);
        if (!m.is_read) { m.is_read = 1; this.unread = Math.max(0, this.unread - 1); }
        this.md = { open: true, m: d };
      } catch (e) { this.say(e.message, true); await this.loadMessages(); }
    },
    async readAllMsgs() { await this.call('POST', '/api/messages/read', null, '已全部标为已读'); await this.loadMessages(); },
    async clearMsgs() {
      if (!await this.ask({ title: '清空消息记录', msg: `删除全部 ${this.msgTotal} 条消息记录？`, ok: '清空', danger: true })) return;
      await this.call('DELETE', '/api/messages', null, '已清空'); await this.loadMessages();
    },
    async delMsg(m) {
      if (!(await this.ask({ title: '删除消息', msg: '删除这条消息记录？', ok: '删除', danger: true }))) return;
      this.md.open = false; await this.call('DELETE', '/api/messages/' + m.id, null, '已删除'); await this.loadMessages(); },
    openMsgTask(m) { this.md.open = false; this.openDetail(m.task_id).catch(e => this.say(e.message, true)); },
    hm(t) { return (t || '').slice(11, 16); },
    dur(s) { s = s || 0; return s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`; },
    modeLabel(m) { return { merge: '只合并', deploy: '只发布', all: '合并并发布' }[m] || m; },
    // detail view: what was merged / what was published, failures first
    mergeRows(m) {
      const d = (m && m.detail) || {};
      if (d.mode === 'deploy') return [];
      return (d.projects || []).filter(p => p.merge_state !== 'no_source').sort((a, b) => BAD.includes(b.merge_state) - BAD.includes(a.merge_state));
    },
    buildRows(m) {
      const d = (m && m.detail) || {};
      if (d.mode === 'merge') return [];
      return (d.projects || []).filter(p => !p.no_deploy).sort((a, b) => (b.build_state === 'failed') - (a.build_state === 'failed'));
    },

    // ---------- merge blocks
    async openTaskOrder() {
      const tid = this.task.id;
      try {
        await this.loadCommon();
        const r = await api('GET', '/api/tasks/' + tid + '/merge_order');
        this.blk = { list: r.blocks.map(b => ({ name: b.name, ids: b.project_ids })), sel: [], filter: '', drag: [], over: null, tid, custom: r.custom, own: r.project_ids };
        this.view = 'taskorder'; this.lg.open = false;
      } catch (e) { this.say(e.message, true); }
    },
    async backToTask() { await this.openDetail(this.blk.tid); },
    async resetTaskOrder() {
      if (!(await this.ask('这个任务改回跟随「合并顺序」页里的全局顺序？这个任务单独设置的顺序会丢掉。'))) return;
      try {
        await api('DELETE', '/api/tasks/' + this.blk.tid + '/merge_order');
        await this.openTaskOrder(); this.say('已改回全局顺序');
      } catch (e) { this.say(e.message, true); }
    },
    pname(id) { return (this.pmap[id] || {}).name || ('#' + id); },
    async saveBlocks() {
      try {
        const body = { blocks: this.blk.list.map(b => ({ name: '', project_ids: b.ids })) };
        if (this.blk.tid) { await api('PUT', '/api/tasks/' + this.blk.tid + '/merge_order', body); this.blk.custom = true; }
        else await api('PUT', '/api/blocks', body);
        this.say('已保存');
      } catch (e) { this.say(e.message, true); }
    },
    addBlock() { this.blk.list.push({ name: '', ids: [] }); this.saveBlocks(); },
    async delBlock(i) {
      const b = this.blk.list[i];
      if (b.ids.length && !(await this.ask(`删除第 ${i + 1} 块？里面的 ${b.ids.length} 个工程会回到「立即合并」。`))) return;
      this.blk.list.splice(i, 1); this.saveBlocks();
    },
    moveBlock(i, d) { const l = this.blk.list; [l[i], l[i + d]] = [l[i + d], l[i]]; this.saveBlocks(); },
    toggleSel(id) { const s = this.blk.sel; this.blk.sel = s.includes(id) ? s.filter(x => x !== id) : [...s, id]; },
    moveTo(i, ids) {
      for (const b of this.blk.list) b.ids = b.ids.filter(x => !ids.includes(x));
      if (i !== null) this.blk.list[i].ids.push(...ids);
      this.blk.sel = this.blk.sel.filter(x => !ids.includes(x));
      this.saveBlocks();
    },
    dragStart(id, ev) {
      this.blk.drag = this.blk.sel.includes(id) ? [...this.blk.sel] : [id];
      ev.dataTransfer.setData('text/plain', String(id)); ev.dataTransfer.effectAllowed = 'move';
    },
    dropOn(i) { const ids = this.blk.drag; this.blk.over = null; this.blk.drag = []; if (ids.length) this.moveTo(i, ids); },

    // ---------- group sync
    async syncGroups() {
      this.syncing = true; this.syncMsg = ''; this.syncErrs = [];
      try {
        await api('PUT', '/api/settings', this.settings);
        const r = await api('POST', '/api/projects/sync_groups');
        this.syncMsg = `分组里共 ${r.found} 个工程，新增 ${r.added} 个，已有 ${r.skipped} 个。`;
        this.syncErrs = r.errors;
        await this.loadCommon();
      } catch (e) { this.say(e.message, true); }
      this.syncing = false;
    },
    async autoSync() {
      // quietly pull new projects of the configured groups (at most every 10 minutes)
      if (Date.now() - this.lastSync < 600000) return;
      this.lastSync = Date.now();
      try {
        const r = await api('POST', '/api/projects/sync_groups');
        if (r.added) { await this.loadCommon(); this.say(`从分组同步了 ${r.added} 个新工程`); }
      } catch (e) { /* not configured, or GitLab unreachable: ignore */ }
    },

    // ---------- task
    openTask(t) {
      if (!t) this.autoSync();
      this.tm = t
        ? { open: true, id: t.id, req_no: t.req_no, req_name: t.req_name, source_branch: t.source_branch, design_url: t.design_url || '', ids: [...t.project_ids], filter: '', scanning: false, scanMsg: '', scanErrs: [], parsing: false, parseMsg: '', parseWarn: [] }
        : { open: true, id: null, req_no: '', req_name: '', source_branch: '', design_url: '', ids: [], filter: '', scanning: false, scanMsg: '', scanErrs: [], parsing: false, parseMsg: '', parseWarn: [] };
    },
    autoParse() { if (!this.tm.id && !this.tm.req_name.trim() && !this.tm.source_branch.trim() && !this.tm.ids.length && this.tm.design_url.trim()) this.parseDoc(); },
    async parseDoc() {
      const url = this.tm.design_url.trim();
      if (!url) return this.say('先填设计文档的页面 ID', true);
      this.tm.parsing = true; this.tm.parseMsg = ''; this.tm.parseWarn = [];
      try {
        const r = await api('POST', '/api/parse_design', { url });
        if (r.req_no) this.tm.req_no = r.req_no;
        if (r.req_name) this.tm.req_name = r.req_name;
        if (r.branch) this.tm.source_branch = r.branch;
        if (r.project_ids.length) this.tm.ids = r.project_ids;
        const w = [];
        if (!r.has_section) w.push('文档里没找到「涉及工程」，只识别了标题');
        else {
          if (!r.branch) w.push('「涉及工程」里没找到开发分支，请手填');
          if (r.branches.length > 1) w.push('找到多个分支：' + r.branches.join('、') + '，用了第一个');
          if (!r.matched.length) w.push('「涉及工程」里没有对上工程清单的工程');
          if ((r.no_branch || []).length) w.push(`${r.no_branch.length} 个工程没有开发分支（${r.no_branch.join('、')}），已勾选。发布时它们不合并，只重新发布`);
          if (r.unmatched.length) w.push('不在工程清单里，没勾：' + r.unmatched.join('、'));
        }
        this.tm.parseWarn = w;
        this.tm.parseMsg = `已读取「${r.title}」：编号 ${r.req_no || '无'}，分支 ${r.branch || '无'}，勾选 ${r.matched.length} 个工程。`;
      } catch (e) { this.say(e.message, true); }
      this.tm.parsing = false;
    },
    autoScan() { if (!this.tm.id && !this.tm.ids.length && this.tm.source_branch.trim()) this.scan(); },
    async scan() {
      const br = this.tm.source_branch.trim();
      if (!br) return this.say('先填开发分支', true);
      if (!this.projects.length) return this.say('还没有工程，请先到「设置」里添加', true);
      this.tm.scanning = true; this.tm.scanMsg = ''; this.tm.scanErrs = [];
      try {
        const r = await api('POST', '/api/scan_branch', { branch: br });
        const hit = r.results.filter(x => x.exists && x.changed);
        const same = r.results.filter(x => x.exists && !x.changed);
        this.tm.ids = hit.map(x => x.id);
        this.tm.scanErrs = r.results.filter(x => x.error).map(x => x.name + '：' + x.error);
        this.tm.scanMsg = `在 ${r.results.length} 个工程里找到 ${hit.length} 个有这个分支且有新提交，已勾选。`
          + (same.length ? `另有 ${same.length} 个有分支但没有新提交，没勾：${same.map(x => x.name).join('、')}。` : '');
        if (!hit.length && !same.length && !this.tm.scanErrs.length) this.tm.scanMsg = '没有工程有这个分支，检查分支名。';
      } catch (e) { this.say(e.message, true); }
      this.tm.scanning = false;
    },
    async saveTask() {
      const b = { req_no: this.tm.req_no, req_name: this.tm.req_name, source_branch: this.tm.source_branch, project_ids: this.tm.ids, design_url: this.tm.design_url };
      if (!b.source_branch.trim()) return this.say('请填开发分支', true);
      const url = this.tm.design_url.trim();
      const urlChanged = url && (!this.tm.id || url !== (this.task.design_url || ''));
      let id = this.tm.id;
      if (id) await this.call('PUT', '/api/tasks/' + id, b);
      else id = (await this.call('POST', '/api/tasks', b)).id;
      this.tm.open = false;
      await this.openDetail(id);
      if (urlChanged) await this.fetchSql();   // read the SQL out of the design document right away
    },
    // ---------- SQL of the design document
    sqlPending(t) { return (t.sql_count || 0) > 0 && (!(t.targets || []).length || t.targets.some(g => !g.sql_done)); },
    sqlN(kind) { return this.task.sqls.filter(s => s.kind === kind).length; },
    saveSqlStrip() { localStorage.setItem('sqlStrip', this.sqlStrip ? '1' : '0'); },
    sqlText(s) { return this.sqlStrip ? s.plain : s.sql; },
    async fetchSql() {
      if (!this.task.design_url) return this.say('先在「编辑任务」里填设计文档页面 ID', true);
      this.sqlBusy = true;
      try {
        const r = await api('POST', `/api/tasks/${this.task.id}/sql/fetch`, {});
        await this.loadTask();
        this.sqlResult(r);
      } catch (e) { this.say(e.message, true); }
      this.sqlBusy = false;
    },
    sqlResult(r) {
      if (!r.count) this.say('读取成功，但没有找到表结构、INSERT、UPDATE 语句，无需刷 SQL');
      else this.say(`找到 ${r.count} 条 SQL（表结构 ${r.ddl}，数据 ${r.dml}）` + (r.changed ? '。内容变了，各环境已改回「SQL 未刷」' : ''));
    },
    async pasteSql() {
      try {
        const r = await api('POST', `/api/tasks/${this.task.id}/sql/paste`, { text: this.sp.text });
        this.sp.open = false; await this.loadTask(); this.sqlResult(r);
      } catch (e) { this.say(e.message, true); }
    },
    async clearSql() {
      if (!(await this.ask('清空这个任务的 SQL？'))) return;
      await this.call('DELETE', `/api/tasks/${this.task.id}/sql`); await this.loadTask();
    },
    async delSql(s) { await this.call('DELETE', `/api/tasks/${this.task.id}/sql/${s.id}`); await this.loadTask(); },
    copySql(kind) {
      const picked = this.task.sqls.filter(s => (kind === 'all' || s.kind === kind) && this.sqlText(s));
      const parts = [];
      let db = null;
      for (const s of picked) {   // a "-- 库：xxx" line wherever the database changes, so each statement is run in the right one
        if (s.db && s.db !== db) parts.push(`-- 库：${s.db}`);
        db = s.db || db;
        parts.push(this.sqlText(s) + '\n');
      }
      this.copy(parts.join('\n').trim(), `已复制 ${picked.length} 条 SQL` + (this.sqlStrip ? '（已去掉 COMMENT）' : ''));
    },
    copyOne(s) { this.copy(this.sqlText(s), '已复制 ' + s.label); },
    async toggleSqlDone(g) {
      await this.call('PUT', `/api/targets/${g.id}/sql_done`, { done: !g.sql_done });
      await this.loadTask();
    },
    async removeTask(t) {
      const id = t.id, name = t.req_name || t.req_no || '任务';
      if (!(await this.ask({ title: '删除任务', msg: `删除任务「${name}」？\n它的所有发布目标、SQL 和记录都会一起删除。`, ok: '删除', danger: true }))) return;
      this.undoable(`已删除「${name}」`,
        () => { this.hidT.push(id); },
        () => { this.hidT = this.hidT.filter(x => x !== id); this.loadTasks(); },
        async () => { await api('DELETE', '/api/tasks/' + id); this.hidT = this.hidT.filter(x => x !== id); });
      await this.go('tasks');
    },
    async archive(t) {
      const un = !!t.archived, name = t.req_name || t.req_no || '任务';
      if (!(await this.ask({ title: un ? '取消归档' : '归档任务', msg: un ? `把「${name}」放回任务列表？` : `归档「${name}」？归档后从任务列表隐藏，勾选「显示已归档」可以找回，也能取消归档。`, ok: un ? '取消归档' : '归档' }))) return;
      await this.call('POST', `/api/tasks/${t.id}/archive?archived=${t.archived ? 0 : 1}`); await this.go('tasks'); },

    // ---------- target
    addTarget(e) {
      this.gm = e
        ? { open: true, id: null, env_id: e.id, label: e.label, target_branch: e.preview, jenkins_env: e.jenkins_env, auto_merge: !!e.auto_merge, assignee_id: null, assignee_name: '', q: '', users: [] }
        : { open: true, id: null, env_id: null, label: '', target_branch: '', jenkins_env: '', auto_merge: true, assignee_id: null, assignee_name: '', q: '', users: [] };
    },
    editTarget(g) {
      this.gm = { open: true, id: g.id, env_id: null, label: g.label, target_branch: g.target_branch, jenkins_env: g.jenkins_env, auto_merge: !!g.auto_merge, assignee_id: g.assignee_id, assignee_name: g.assignee_name, q: '', users: [] };
    },
    async searchUsers() {
      if (!this.gm.q.trim()) return;
      try { this.gm.users = await api('GET', '/api/gitlab/users?search=' + encodeURIComponent(this.gm.q)); if (!this.gm.users.length) this.say('没有找到用户'); }
      catch (e) { this.say(e.message, true); }
    },
    async saveTarget() {
      const g = this.gm;
      const b = { env_id: g.env_id, label: g.label, target_branch: g.target_branch, jenkins_env: g.jenkins_env, auto_merge: g.auto_merge, assignee_id: g.assignee_id, assignee_name: g.assignee_name };
      if (!b.target_branch.trim() || !b.jenkins_env.trim()) return this.say('目标分支和发布环境必填', true);
      const before = new Set(this.task.targets.map(t => t.id));
      if (g.id) await this.call('PUT', '/api/targets/' + g.id, b);
      else await this.call('POST', `/api/tasks/${this.task.id}/targets`, b);
      g.open = false; await this.loadTask();
      const added = this.task.targets.find(t => !before.has(t.id));
      if (added) this.selTarget(added);
    },
    async removeTarget(g) {
      if (!(await this.ask({ title: '删除发布目标', msg: `删除「${g.label}」？\n这个环境下每个工程的合并和发布状态、日志都会一起删除。已合并的 MR 和已触发的构建不受影响。`, ok: '删除', danger: true }))) return;
      const id = g.id;
      this.undoable(`已删除发布目标「${g.label}」`,
        () => { this.hidG.push(id); this.task.targets = this.task.targets.filter(x => x.id !== id); this.curGid = null; this.pickTarget(); },
        () => { this.hidG = this.hidG.filter(x => x !== id); this.loadTask(); },
        async () => { await api('DELETE', '/api/targets/' + id); this.hidG = this.hidG.filter(x => x !== id); await this.loadTask(); });
    },

    // ---------- rows
    async setEnabled(g, r, v) { r.enabled = v ? 1 : 0; await this.call('PUT', `/api/targets/${g.id}/projects/${r.project_id}`, { enabled: v }); },
    async toggleAll(g, v) { for (const r of g.rows) await this.setEnabled(g, r, v); },
    async move(g, i, d) {
      const ids = g.rows.map(r => r.project_id);
      [ids[i], ids[i + d]] = [ids[i + d], ids[i]];
      await this.call('PUT', `/api/tasks/${this.task.id}/order`, { project_ids: ids });
      await this.loadTask();
    },
    async resetRow(g, r) {
      if (!(await this.ask({ title: '重置状态', msg: `重置「${r.name}」的所有状态（合并、CI、发布、制品）和顶部报错？\nGitLab 里的 MR 和 Jenkins 构建不会被删除。`, ok: '重置', danger: true }))) return;
      await this.call('POST', `/api/targets/${g.id}/projects/${r.project_id}/reset`); await this.loadTask(); },
    async resetAll(g) {
      if (!(await this.ask({ title: '重置全部', msg: `重置「${g.label}」里所有工程的状态（合并、CI、发布、制品）和顶部报错？\nGitLab 里的 MR 和 Jenkins 构建不会被删除。`, ok: '全部重置', danger: true }))) return;
      await this.call('POST', `/api/targets/${g.id}/reset`, null, '已重置'); await this.loadTask(); },
    async createBranch(g, r) {
      if (!(await this.ask(`在 ${r.name} 上从默认分支创建 ${g.target_branch}？`))) return;
      const res = await this.call('POST', `/api/targets/${g.id}/create_branch`, { project_id: r.project_id }, '已创建');
      if (res) await this.loadTask();
    },
    // ---------- per-project target branch
    async openBranchPick(g, r) {
      this.bp = { open: true, g, r, q: '', items: [], cur: r.eff_branch || g.target_branch, loading: true, busy: false };
      this.$nextTick(() => document.getElementById('bpq')?.focus());
      await this.loadBranchOpts();
    },
    async loadBranchOpts() {
      const { g, r, q } = this.bp, seq = (this._bpSeq = (this._bpSeq || 0) + 1);
      this.bp.loading = true;
      try {
        const res = await api('GET', `/api/targets/${g.id}/projects/${r.project_id}/branches?q=${encodeURIComponent(q.trim())}`);
        if (seq === this._bpSeq) this.bp.items = res.items;
      } catch (e) { this.say(e.message, true); this.bp.items = []; }
      if (seq === this._bpSeq) this.bp.loading = false;
    },
    searchBranches() { clearTimeout(this._bpT); this._bpT = setTimeout(() => this.loadBranchOpts(), 250); },
    async pickRowBranch(name) {
      const { g, r } = this.bp;
      this.bp.busy = true;
      try {
        await this.call('PUT', `/api/targets/${g.id}/projects/${r.project_id}/branch`, { branch: name }, `${r.name} 改用 ${name}`);
        this.bp.open = false;
        await this.loadTask();
      } catch (e) { /* call() already showed the error */ }
      this.bp.busy = false;
    },
    async resetRowBranch(g, r) {
      if (!(await this.ask({ title: '恢复默认分支', msg: `「${r.name}」不再单独用 ${r.branch}，改回环境默认的 ${g.target_branch}？`, ok: '恢复' }))) return;
      await this.call('PUT', `/api/targets/${g.id}/projects/${r.project_id}/branch`, { branch: '' }, '已恢复默认分支');
      await this.loadTask();
    },
    missing(g) { return g.rows.filter(r => r.enabled && r.merge_state === 'no_target'); },
    artifacts(g) { return g.rows.filter(r => r.artifact).map(r => r.artifact).join('\n'); },

    // ---------- run
    async preflight(g) {
      this.say('预检中…');
      await this.call('POST', `/api/targets/${g.id}/preflight`);
      await this.loadTask();
      const m = this.missing(this.task.targets.find(x => x.id === g.id));
      this.say(m.length ? `${m.length} 个工程缺目标分支` : '预检完成', !!m.length);
    },
    async start(g, mode) {
      const on = g.rows.filter(r => r.enabled).length;
      if (!on) return this.say('没有勾选任何工程', true);
      const rows = [['工程数', on + ' 个'], ['目标分支', g.target_branch], ['发布环境', g.jenkins_env]];
      let flat = false;
      if (mode === 'deploy') {
        if (!(await this.ask({ title: '发布到 Jenkins', rows, notes: ['按勾选的工程发布，不等 CI。'], ok: '发布' }))) return;
      } else {
        const notes = ['没有新提交的工程会自动跳过。'];
        if (mode === 'all') notes.push('每个工程合并后 5 秒发布，不等 CI。');
        const r2 = [['工程数', on + ' 个'], ['开发分支', this.task.source_branch], ['目标分支', g.target_branch],
          ['MR 指派人', g.assignee_name || '未指定'], ['合并方式', g.auto_merge ? '自动合并' : '只建 MR，等待手动合并']];
        if (mode === 'all') r2.push(['发布环境', g.jenkins_env]);
        const checks = [{ key: 'flat', label: '所有工程一次全部创建并合并', hint: '不勾选：按「合并顺序」里的顺序块，一块合并并通过 CI 后再下一块；没放进块的立即合并。', value: false }];
        if (!(await this.ask({ title: mode === 'all' ? '合并并发布' : '创建 MR 并合并', rows: r2, notes, checks, ok: mode === 'all' ? '合并并发布' : '开始合并' }))) return;
        flat = !!this.cf.checks[0].value;
      }
      await this.call('POST', `/api/targets/${g.id}/run`, { mode, all_at_once: flat });
      this.say('已开始，进度看每一行的状态');
      await this.loadTask();
    },
    async openPublish(g, mode) {
      if (!g.rows.some(r => r.enabled)) return this.say('没有勾选任何工程', true);
      this.pm = { open: true, g, mode, loading: mode === 'all', rows: [], ids: [], flat: false };
      try {
        let rows = g.rows;
        if (mode === 'all') {
          await api('POST', `/api/targets/${g.id}/preflight`);   // find out who really has new commits
          await this.loadTask();
          this.pm.g = this.task.targets.find(x => x.id === g.id) || g;
          rows = this.pm.g.rows;
        }
        const list = rows.filter(r => r.enabled).map(r => {
          if (r.no_deploy) return { ...r, locked: true, ok: false, note: '依赖工程，只合并不发布', cls: '' };
          const locked = mode === 'all' && !['nochange', 'no_source'].includes(r.merge_state);
          let note, cls = '', ok = true;
          if (mode === 'all') {
            if (r.merge_state === 'todo') note = '有新提交，合并后发布';
            else if (r.merge_state === 'no_source') note = r.needs_deploy ? '上次合并后还没发布' : '没有开发分支，依赖更新了就勾上';
            else if (r.merge_state === 'nochange') note = r.needs_deploy ? '上次合并后还没发布' : '没有新提交';
            else { note = this.mergeBadge(r.merge_state).t + '：' + (r.merge_msg || ''); cls = 'red'; ok = false; }
          } else note = r.needs_deploy ? '合并后还没发布' : r.build_state === 'success' ? '已发布过' : '还没发布';
          if (r.needs_deploy && !locked) cls = 'amber';
          return { ...r, locked, ok, note, cls };
        });
        this.pm.rows = list;
        this.pm.ids = list.filter(r => !r.locked && r.needs_deploy).map(r => r.project_id);
        this.pm.loading = false;
      } catch (e) { this.pm.open = false; this.say(e.message, true); }
    },
    togglePub(id, on) { this.pm.ids = on ? [...new Set([...this.pm.ids, id])] : this.pm.ids.filter(x => x !== id); },
    togglePubAll(on) { this.pm.ids = on ? this.pm.rows.filter(r => !r.locked).map(r => r.project_id) : []; },
    async confirmPublish() {
      const { g, mode, ids } = this.pm;
      const body = mode === 'all' ? { mode: 'all', extra_deploy: ids, all_at_once: !!this.pm.flat } : { mode: 'deploy', project_ids: ids };
      this.pm.open = false;
      await this.call('POST', `/api/targets/${g.id}/run`, body);
      this.say('已开始，进度看每一行的状态');
      await this.loadTask();
    },
    // an MR that may still be open (merge waiting, conflict, CI failed, run stopped halfway)
    canClose(r) {
      return !!r.mr_iid && (['waiting_ci', 'waiting_merge', 'merging', 'conflict', 'ci_failed', 'error', 'checking'].includes(r.merge_state)
        || (r.merge_state === 'todo' && r.merge_msg === '已停止'));
    },
    // merged, but the run is still waiting for the target-branch CI: it can be deployed without waiting
    canDeployNow(g, r) {
      return g.running && !g.auto_deploy && r.enabled && !r.no_deploy && ['ci_running', 'done'].includes(r.merge_state) && !['queued', 'building'].includes(r.build_state);
    },
    deployable(g) { return g.rows.filter(r => this.canDeployNow(g, r)); },
    async deployMerged(g) {
      const l = this.deployable(g);
      if (!(await this.ask({ title: '现在发布', msg: `不等 CI，把已合并的 ${l.length} 个工程发布到 ${g.jenkins_env}（分支 ${g.target_branch}）？\n${l.map(r => r.name).join('、')}`, ok: '现在发布' }))) return;
      await this.call('POST', `/api/targets/${g.id}/run`, { mode: 'deploy', project_ids: l.map(r => r.project_id) });
      this.say('已开始发布');
      await this.loadTask();
    },
    openMrs(g) { return g.rows.filter(r => r.enabled && this.canClose(r)); },
    closeReport(res) {
      const parts = [];
      if (res.closed.length) parts.push(`已关闭 ${res.closed.length} 个 MR`);
      if (res.merged.length) parts.push(`${res.merged.join('、')} 已经合并，不能关闭`);
      if (res.errors.length) parts.push('失败：' + res.errors.join('；'));
      this.say(parts.join('；') || '没有需要关闭的 MR', !!res.errors.length);
    },
    async closeMr(g, r) {
      if (!(await this.ask({ title: '关闭 MR', msg: `关闭「${r.name}」的 MR !${r.mr_iid}？\nMR 只是关闭，不会合并，代码不受影响。之后再点「合并」会重新创建。`, danger: true, ok: '关闭 MR' }))) return;
      this.closeReport(await this.call('POST', `/api/targets/${g.id}/projects/${r.project_id}/close_mr`));
      await this.loadTask();
    },
    async closeAll(g) {
      const l = this.openMrs(g);
      const run = g.running ? '\n正在运行的合并会停止创建新的 MR；已经在发布的工程不受影响。' : '';
      if (!(await this.ask({ title: '一键关闭 MR', msg: `关闭「${g.label}」下 ${l.length} 个还没合并的 MR？\nMR 只是关闭，不会合并，代码不受影响。之后再点合并会重新创建。` + run, danger: true, ok: '全部关闭' }))) return;
      this.closeReport(await this.call('POST', `/api/targets/${g.id}/close_mrs`));
      await this.loadTask();
    },
    async runRow(g, r, mode) {
      const br = r.eff_branch || g.target_branch;
      const now = mode === 'deploy' && this.canDeployNow(g, r);
      const q = mode === 'merge'
        ? { title: '只合并这个工程', msg: `只合并「${r.name}」到 ${br}，不发布。`, ok: '开始合并' }
        : { title: now ? '现在发布' : '只发布这个工程', msg: `把「${r.name}」发布到 ${g.jenkins_env}（分支 ${br}），不合并。`, ok: '发布' };
      if (!(await this.ask(q))) return;
      await this.call('POST', `/api/targets/${g.id}/run`, { mode, project_ids: [r.project_id] });
      if (g.running) this.say('已开始发布');
      await this.loadTask();
    },
    // the conflict is solved in GitLab: run this one project again, in the mode of the last run (merge, or merge and deploy)
    async continueRow(g, r) {
      const mode = g.run_mode === 'merge' ? 'merge' : 'all';
      await this.call('POST', `/api/targets/${g.id}/run`, { mode, project_ids: [r.project_id] });
      this.say(`「${r.name}」继续${mode === 'all' ? '合并并发布' : '合并'}`);
      await this.loadTask();
    },
    async stop(g) {
      const busy = g.rows.filter(r => ['building', 'queued'].includes(r.build_state)).length;
      const msg = `停止「${g.label}」？这会停止这个目标下所有勾选的工程（不影响其他目标）。\n已经合并的 MR 不会撤回。`
        + (busy ? `\n\nJenkins 里有 ${busy} 个工程在构建或排队，会一并取消。` : '');
      if (!(await this.ask(msg))) return;
      const r = await this.call('POST', `/api/targets/${g.id}/stop?abort_jenkins=1`, null);
      if (r.errors && r.errors.length) this.say('已停止助手，但 Jenkins 构建没取消成功：' + r.errors[0], true);
      else this.say(r.aborted ? `已停止，并取消了 ${r.aborted} 个 Jenkins 构建` : '已停止');
      await this.loadTask();
    },
    async cancelBuild(g, r) {
      if (!(await this.ask(`取消「${r.name}」在 Jenkins 的构建？这次发布会随之中止。`))) return;
      const res = await this.call('POST', `/api/targets/${g.id}/projects/${r.project_id}/cancel_build`);
      this.say(res.ok ? '已取消这个构建' : '没有可取消的构建', !res.ok);
    },
    async shutdown() {
      if (!(await this.ask('关闭发布助手服务？正在运行的任务会停止。要再用时双击 start.bat。'))) return;
      try { await api('POST', '/api/shutdown'); } catch (e) { /* server is gone */ }
      document.body.innerHTML = '<div style="padding:80px;text-align:center;font:16px sans-serif">服务已关闭，可以关掉这个页面。</div>';
    },

    // ---------- badges
    mergeBadge(s) { const m = MERGE[s] || [s, '']; return { t: m[0], c: m[1] }; },
    buildBadge(s) { const m = BUILD[s] || [s, '']; return { t: m[0], c: m[1] }; },
    ciBadge(s) { return s === 'success' ? 'green' : ['failed', 'canceled'].includes(s) ? 'red' : 'blue'; },
    isBad(s) { return BAD.includes(s); },
    runBadge(g) {
      const m = { running: ['运行中', 'blue'], done: ['已完成', 'green'], failed: ['已中止', 'red'], stopped: ['已停止', 'amber'], idle: ['空闲', ''] };
      const x = m[g.run_state] || ['', '']; return { t: x[0], c: x[1] };
    },

    // ---------- logs
    async toggleLogs(g) {
      if (this.lg.open && this.lg.gid === g.id) { this.lg.open = false; return; }
      this.lg = { open: true, gid: g.id, label: g.label, items: [], last: 0 };
      await this.loadLogs();
    },
    async loadLogs() {
      const rows = await api('GET', `/api/targets/${this.lg.gid}/logs?after=${this.lg.last}`);
      if (!rows.length) return;
      this.lg.items.push(...rows); this.lg.last = rows[rows.length - 1].id;
    },

    // ---------- clipboard
    async copy(text, msg) {
      try { await navigator.clipboard.writeText(text); }
      catch (e) {
        const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
        document.execCommand('copy'); ta.remove();
      }
      this.say(msg || '已复制');
    },

    // ---------- settings
    async saveSettings() { await this.call('PUT', '/api/settings', this.settings, '已保存'); this.settings = await api('GET', '/api/settings'); this.notifyMode = this.settings.notify_mode || 'system'; },
    // browser notification: only when this page is in the background (the in-page toast covers the foreground)
    browserNotify(title, body, tid) {
      if (this.notifyMode !== 'browser' || !('Notification' in window) || Notification.permission !== 'granted') return;
      if (!document.hidden && document.hasFocus()) return;
      try { const n = new Notification(title, { body, tag: 'ship-' + tid }); n.onclick = () => { window.focus(); n.close(); if (tid) this.openDetail(tid); }; } catch (e) { /* not allowed here */ }
    },
    async pickNotify(m) {
      this.settings.notify_mode = m;
      if (m !== 'browser') return;
      if (!('Notification' in window)) return this.say('这个浏览器不支持通知', true);
      if (Notification.permission === 'default') await Notification.requestPermission();
      if (Notification.permission === 'denied') this.say('浏览器已禁止本站通知：点地址栏左边的图标，把「通知」改成允许', true);
    },
    async testNotify() {
      await this.saveSettings();
      if (this.notifyMode === 'off') return this.say('通知已关闭', true);
      if (this.notifyMode === 'browser') {
        if (!('Notification' in window) || Notification.permission !== 'granted') return this.say('浏览器还没有允许通知，请重新点一次「浏览器通知」，并在弹窗里选允许', true);
        new Notification('发布助手', { body: '这是一条测试通知，能看到说明通知可用' });
        return this.say('测试通知已发出，请看系统右下角或右上角');
      }
      this.testBusy = 'notify'; try { const r = await api('POST', '/api/settings/notify-test'); this.say(r.ok ? '测试通知已发出，请看系统右下角或右上角' : '发送失败：' + r.msg, !r.ok); } catch (e) { this.say(e.message, true); } this.testBusy = ''; },
    async testConn(only) { await this.saveSettings(); this.testBusy = only; const { [only]: _x, ...rest } = this.testRes || {}; this.testRes = rest; this.say('测试中…'); try { const r = await api('POST', '/api/settings/test?only=' + only); this.testRes = { ...this.testRes, ...r }; } catch (e) { this.say(e.message, true); } this.testBusy = ''; },
    async probe() { try { this.probeRes = await api('GET', '/api/jenkins/params?job=' + encodeURIComponent(this.probeJob)); if (!this.probeRes.length) this.say('这个 job 没有参数'); } catch (e) { this.say(e.message, true); } },
    preview(t) {
      const d = new Date(), p = n => String(n).padStart(2, '0');
      return (t || '').replace('{date}', `${d.getFullYear()}.${p(d.getMonth() + 1)}.${p(d.getDate())}`).replace('{YYYY}', d.getFullYear()).replace('{MM}', p(d.getMonth() + 1)).replace('{DD}', p(d.getDate()));
    },
    async saveEnv(e) { await this.call('PUT', '/api/envs/' + e.id, { ...e, auto_merge: !!e.auto_merge }, '已保存'); },
    async addEnv() {
      const e = this.newEnv;
      if (!e.label || !e.target_branch || !e.jenkins_env) return this.say('三项都要填', true);
      await this.call('POST', '/api/envs', e); this.newEnv = { label: '', target_branch: '', jenkins_env: '', auto_merge: true }; await this.loadCommon();
    },
    async delEnv(e) { if (await this.ask('删除环境「' + e.label + '」？')) { await this.call('DELETE', '/api/envs/' + e.id); await this.loadCommon(); } },
    async saveProject(p) { await this.call('PUT', '/api/projects/' + p.id, p, '已保存'); await this.loadCommon(); },
    async delProject(p) { if (await this.ask('删除工程「' + p.name + '」？')) { try { await this.call('DELETE', '/api/projects/' + p.id); await this.loadCommon(); } catch (e) { /* shown */ } } },
    async bulkAdd() {
      const r = await this.call('POST', '/api/projects/bulk', { text: this.bulkText });
      this.say(`新增 ${r.added} 个，跳过重复 ${r.skipped} 个`); this.bulkText = ''; await this.loadCommon();
    },
  },
}).mount('#app');

