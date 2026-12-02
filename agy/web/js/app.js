/**
 * AiManage Universal Suite - Antigravity & Kiro Multi-Account Web Console.
 */

const Cockpit = {
  theme: localStorage.getItem('cockpit_theme') || 'dark',
  navTab: localStorage.getItem('cockpit_nav_tab') || 'antigravity',
  accountsData: null,
  searchQuery: '',
  sortMode: (() => {
    const saved = localStorage.getItem('cockpit_sort_quota');
    if (saved === '1' || saved === 'desc') return 'desc';
    if (saved === 'asc') return 'asc';
    return 'default';
  })(),
  filterMode: 'all',
  selected: new Set(),
  loginPollTimer: null,
  autoRefreshTimer: null,
  countdownTimer: null,
  currentAddTab: 'oauth',
  currentKiroAddTab: 'sync',
  busy: false,
  _lastRenderedSig: '',
  _shouldAnimateEnter: false,
  _enterAnimTimer: null,
  _checkFilterOnNextData: false,
  _searchDebounceTimer: null,
  _eventSource: null,
  _sseDebounceTimer: null,
  _sseRetryTimer: null,
  _sseErrorCount: 0,
  _pendingVisibleRefresh: false,
  _lastRefreshTs: 0,
  _overviewInFlight: null,
  _overviewLastTs: 0,
  _moreMenuBusyCount: 0,
  _dialogResolver: null,
  _dialogMode: 'confirm',
  _loginPreActiveEmail: '',
  _platformOAuthPollTicks: 0,

  TAB_NAMES: {
    antigravity: 'Antigravity',
    kiro: 'Kiro',
    codex: 'Codex',
    claude: 'Claude',
    cursor: 'Cursor',
    grok: 'Grok',
  },

  init() {
    this.setTheme(this.theme);

    // Hydrate cached overview badges immediately at 0ms
    try {
      const cachedOverview = localStorage.getItem('cache_overview_counts');
      if (cachedOverview) this.applyOverviewBadges(JSON.parse(cachedOverview));
    } catch (_) {}

    this.bindEvents();
    this.bindKiroEvents();
    this.switchTab(this.navTab, true);
    this.renderIcons();
    this.autoRefreshTimer = setInterval(() => {
      if (!document.hidden) this.refreshData(true);
    }, 20000);
    this.countdownTimer = setInterval(() => {
      if (!document.hidden) this.updateLiveCountdowns();
    }, 1000);
    this.connectEvents();
  },

  connectEvents() {
    if (typeof EventSource === 'undefined') return;
    if (this._eventSource) {
      try { this._eventSource.close(); } catch (_) {}
      this._eventSource = null;
    }
    try {
      const es = new EventSource('/api/events');
      this._eventSource = es;
      es.addEventListener('open', () => {
        this._sseErrorCount = 0;
      });
      es.addEventListener('change', () => {
        if (document.hidden) {
          this._pendingVisibleRefresh = true;
          return;
        }
        clearTimeout(this._sseDebounceTimer);
        this._sseDebounceTimer = setTimeout(() => {
          this.refreshData(true);
          this.updateOverviewCounts(true);
        }, 350);
      });
      es.addEventListener('error', () => {
        this._sseErrorCount += 1;
        if (this._sseErrorCount >= 3 || es.readyState === EventSource.CLOSED) {
          try { es.close(); } catch (_) {}
          if (this._eventSource === es) this._eventSource = null;
          clearTimeout(this._sseRetryTimer);
          this._sseRetryTimer = setTimeout(() => {
            if (!document.hidden && !this._eventSource) this.connectEvents();
          }, 60000);
        }
      });
    } catch (_) {
      this._eventSource = null;
    }
  },

  renderIcons(scopeEl) {
    if (window.lucide && typeof window.lucide.createIcons === 'function') {
      if (scopeEl) {
        window.lucide.createIcons({ root: scopeEl });
      } else {
        window.lucide.createIcons();
      }
    }
  },

  setTheme(theme) {
    this.theme = theme;
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('cockpit_theme', theme);
  },

  toggleTheme() {
    this.setTheme(this.theme === 'light' ? 'dark' : 'light');
    this.toast(`已切换至 ${this.theme === 'light' ? '浅色' : '深色'} 主题`, 'info');
  },

  switchTab(tab, initial = false) {
    this.navTab = tab || 'antigravity';
    localStorage.setItem('cockpit_nav_tab', this.navTab);
    this.selected.clear();
    this._shouldAnimateEnter = true;
    this._lastRenderedSig = '';

    // Render only THIS tab's own payload to prevent cross-platform bleed.
    this.accountsData = this.readTabCache(this.navTab);
    if (this.filterMode === 'disabled') {
      if (this.accountsData && Array.isArray(this.accountsData.accounts)) {
        const disabledN = this.accountsData.accounts.filter(a => a.enabled === false).length;
        if (disabledN === 0) this.filterMode = 'all';
        this._checkFilterOnNextData = false;
      } else {
        this._checkFilterOnNextData = true;
      }
    } else {
      this._checkFilterOnNextData = false;
    }

    const allTabs = ['antigravity', 'kiro', 'codex', 'claude', 'cursor', 'grok'];
    allTabs.forEach(t => {
      const el = document.getElementById(`nav_${t}`);
      if (el) el.classList.toggle('active', this.navTab === t);
    });

    const activeNavBtn = document.getElementById(`nav_${this.navTab}`);
    if (activeNavBtn && typeof activeNavBtn.scrollIntoView === 'function') {
      try {
        activeNavBtn.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'center' });
      } catch (_) {}
    }

    this.render();
    this.refreshData(true);

    // Warm the other tabs after the current one settles.
    clearTimeout(this._prefetchTimer);
    this._prefetchTimer = setTimeout(() => this.prefetchOtherTabs(), 600);
  },

  // Per-tab account cache: memory first, then localStorage. Keyed strictly by tab
  // so one platform's payload can never be rendered under another.
  tabCache: {},
  tabCacheTs: {},

  statusUrl(tab) {
    if (tab === 'kiro') return '/api/kiro/status';
    if (tab === 'antigravity') return '/api/status';
    return `/api/platform/${tab}/status`;
  },

  readTabCache(tab) {
    if (this.tabCache[tab]) return this.tabCache[tab];
    try {
      const cached = localStorage.getItem(`cache_accounts_${tab}`);
      if (cached) {
        const parsed = JSON.parse(cached);
        if (parsed && parsed.__tab === tab && parsed.data && Array.isArray(parsed.data.accounts)) {
          this.tabCache[tab] = parsed.data;
          this.tabCacheTs[tab] = Number(parsed.ts || 0);
          return parsed.data;
        }
      }
    } catch (_) {}
    return null;
  },

  // Warm the other platforms' lists in the background so switching tabs never waits
  // on the network (each status call costs 50-300ms plus tunnel RTT).
  async prefetchOtherTabs() {
    if (document.hidden) return;
    const tabs = ['antigravity', 'kiro', 'codex', 'claude', 'cursor', 'grok'];
    for (const tab of tabs) {
      if (tab === this.navTab || document.hidden) continue;
      if (this.tabCache[tab] && Date.now() - (this.tabCacheTs[tab] || 0) < 60000) continue;
      try {
        const res = await this.api(this.statusUrl(tab));
        if (!res || !Array.isArray(res.accounts)) continue;
        this.tabCache[tab] = res;
        this.tabCacheTs[tab] = Date.now();
        try {
          localStorage.setItem(`cache_accounts_${tab}`, JSON.stringify({ __tab: tab, ts: this.tabCacheTs[tab], data: res }));
        } catch (_) {}
        const badge = document.getElementById(`nav_count_${tab === 'antigravity' ? 'agy' : tab}`);
        if (badge) badge.textContent = String(res.accounts.length);
      } catch (_) {}
      await new Promise(r => setTimeout(r, 120));
    }
  },

  // ============ Category Dispatchers ============
  triggerAddAccount() {
    if (this.navTab === 'kiro') {
      this.openModal('kiro_add_modal');
    } else if (this.navTab === 'antigravity') {
      this.openModal('login_modal');
    } else {
      const platConfig = {
        codex: {
          title: 'OpenAI Codex',
          hint: '支持 OpenAI API Key (sk-...)、ChatGPT SIWC OAuth 令牌、或 Codex Desktop 会话 auth.json。',
          placeholder: '粘贴 sk-proj-... API Key，或包含 accessToken / refreshToken 的 JSON 凭证',
          probeHint: 'Codex 使用 ChatGPT 官方 OAuth。完成后粘贴 localhost:1455 回调地址。也可读取本机 ~/.codex/auth.json。',
          oauthMode: 'callback'
        },
        claude: {
          title: 'Claude Code',
          hint: '支持 Anthropic API Key (sk-ant-...)、Claude Code 官方 OAuth 凭据、或 ~/.claude.json 会话。',
          placeholder: '粘贴 sk-ant-api... 或完整 credentials.json / sessionKey',
          probeHint: 'Claude Code 使用官方 OAuth。完成后粘贴 localhost:54545 回调地址。也可读取本机会话。',
          oauthMode: 'callback'
        },
        cursor: {
          title: 'Cursor Agent',
          hint: '支持 Cursor JWT Access Token (eyJhbGci...)、Workos 认证凭据、或批量账号。',
          placeholder: '粘贴 crsr_ API Key，或完整 Cursor auth.json',
          probeHint: '可以直接粘贴 crsr_ API Key，会自动兑换会话并拉取用量。也可以打开 Cursor 登录页。',
          oauthMode: 'login'
        },
        grok: {
          title: 'Grok Code',
          hint: '支持 xAI API Key (xai-...)、Grok CLI 会话凭据、或完整 auth.json。',
          placeholder: '粘贴 xai-... API Key 或 ~/.grok/auth.json 凭据',
          probeHint: 'Grok 使用 xAI 设备码登录。打开链接并确认设备码后会自动录入。',
          oauthMode: 'device'
        }
      };
      const cfg = platConfig[this.navTab] || {
        title: this.navTab.toUpperCase(),
        hint: '录入 API Key、Token 字符串或完整 JSON 凭据。',
        placeholder: '粘贴 API Key 或凭证 JSON',
        probeHint: '一键自动检测并吸纳当前环境活跃凭据。',
        oauthMode: 'none'
      };

      const titleEl = document.getElementById('platform_modal_title');
      if (titleEl) titleEl.innerHTML = `<i data-lucide="plus-circle" class="lucide-icon-sm" style="color: var(--gold-500);"></i> 添加 ${cfg.title} 账号`;

      const hintEl = document.getElementById('platform_modal_hint');
      if (hintEl) hintEl.textContent = cfg.hint;

      const authInput = document.getElementById('plat_auth_input');
      if (authInput) authInput.placeholder = cfg.placeholder;
      const batchInput = document.getElementById('plat_batch_textarea');
      if (batchInput) {
        const batchHints = {
          cursor: '每行一个 crsr_ API Key，或粘贴 JSON 数组',
          codex: '每行一个 sk- API Key，或 OAuth JSON',
          claude: '每行一个 sk-ant- API Key，或 OAuth JSON',
          grok: '每行一个 xai- API Key，或 OAuth JSON',
        };
        batchInput.placeholder = batchHints[this.navTab] || '每行一个 Key / Token，或粘贴 JSON 数组';
      }

      const oauthDesc = document.getElementById('platform_oauth_desc');
      if (oauthDesc) oauthDesc.textContent = cfg.probeHint;
      this.preparePlatformOAuth(cfg.oauthMode || 'none');

      this.openModal('platform_add_modal');
      this.switchPlatformAddTab('paste');
    }
  },

  triggerVerifyAll(el) {
    if (this.navTab === 'kiro') return this.verifyKiro(true, el);
    if (this.navTab === 'antigravity') return this.batchVerify(true, el);
    return this.batchRefreshPlatform(true, el);
  },

  triggerAutoSwitch(el) {
    if (this.navTab === 'kiro') {
      return this.autoSwitchKiro(el);
    } else if (this.navTab === 'antigravity') {
      return this.autoSwitch(el);
    } else {
      return this.autoSwitchPlatform(el);
    }
  },

  triggerRollback(el) {
    if (this.navTab === 'kiro') {
      return this.rollbackKiro(el);
    } else if (this.navTab === 'antigravity') {
      return this.rollback(el);
    } else {
      return this.rollbackPlatform(el);
    }
  },

  triggerExportAll(el) {
    if (this.navTab === 'kiro') return this.exportKiro(true, el);
    if (this.navTab === 'antigravity') return this.exportAccounts(true, el);
    return this.exportPlatformAccounts(true, el);
  },

  triggerBatchSwitch(el) {
    const list = this.selectedList();
    if (!list.length) return this.toast('请先勾选目标账号', 'warning');
    const target = list[0];
    if (list.length > 1) {
      this.toast(`已选择多个账号，将切换至第 1 个: ${target}`, 'info', 3000);
    }
    return this.triggerSwitch(target, el);
  },

  triggerBatchVerify(all, el) {
    if (this.navTab === 'kiro') return this.verifyKiro(all, el);
    if (this.navTab === 'antigravity') return this.batchVerify(all, el);
    return this.batchRefreshPlatform(all, el);
  },

  triggerBatchEnable(enable, el) {
    if (this.navTab === 'kiro') return this.batchEnableKiro(enable, el);
    if (this.navTab === 'antigravity') return this.batchEnable(enable, el);
    return this.batchPlatformEnable(enable, el);
  },

  triggerBatchExport(all, el) {
    if (this.navTab === 'kiro') return this.exportKiro(all, el);
    if (this.navTab === 'antigravity') return this.exportAccounts(all, el);
    return this.exportPlatformAccounts(all, el);
  },

  triggerBatchDelete(el) {
    if (this.navTab === 'kiro') return this.batchDeleteKiro(el);
    if (this.navTab === 'antigravity') return this.batchDelete(el);
    return this.batchPlatformDelete(el);
  },

  selectedOrAllEmails(all) {
    if (!all) return this.selectedList();
    return ((this.accountsData && this.accountsData.accounts) || []).map(a => a.email).filter(Boolean);
  },

  async batchRefreshPlatform(all, el) {
    const tab = this.navTab;
    const emails = this.selectedOrAllEmails(all);
    if (!emails.length) return this.toast(all ? '没有可刷新的账号' : '请先勾选账号', 'error');
    this.setActionBusy(el, true);
    let ok = 0;
    let lastErr = '';
    try {
      for (const email of emails) {
        const res = await this.api(`/api/platform/${tab}/refresh`, 'POST', { email });
        if (res && res.ok) ok += 1;
        else lastErr = (res && (res.error || res.message)) || lastErr;
      }
      this.toast(ok ? `已按各自登录方式刷新 ${ok} 个账号` : (lastErr || '刷新失败'), ok ? 'success' : 'error');
      await this.refreshData(true);
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchPlatformEnable(enable, el) {
    const tab = this.navTab;
    const emails = this.selectedList();
    if (!emails.length) return this.toast('请先勾选账号', 'error');
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/enable`, 'POST', { emails, enabled: !!enable });
      if (res && (res.ok || res.updated)) {
        this.toast(res.message || `已${enable ? '启用' : '停用'} ${res.count || emails.length} 个账号`, 'success');
        await this.refreshData(true);
      } else {
        this.toast((res && (res.error || res.message)) || '批量操作失败', 'error');
      }
    } catch (e) {
      this.toast(`批量操作失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchPlatformDelete(el) {
    const tab = this.navTab;
    const emails = this.selectedList();
    if (!emails.length) return this.toast('请先勾选账号', 'error');
    const ok = await this.confirmDialog({
      title: '批量删除账号',
      message: `确认删除已选的 ${emails.length} 个账号？此操作不可恢复。`,
      confirmText: '确认删除',
      danger: true,
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/delete`, 'POST', { emails });
      if (res && res.ok !== false) {
        this.toast(res.message || `已删除 ${res.count || emails.length} 个账号`, 'success');
        this.clearSelection();
        await this.refreshData(true);
      } else {
        this.toast((res && (res.error || res.message)) || '批量删除失败', 'error');
      }
    } catch (e) {
      this.toast(`批量删除失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async exportPlatformAccounts(all, el) {
    const tab = this.navTab;
    const emails = all ? null : this.selectedList();
    if (!all && !emails.length) return this.toast('请先勾选要导出的账号', 'error');
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/export`, 'POST', emails ? { emails } : {});
      if (res && res.ok === false) {
        this.toast(res.error || res.message || '导出失败', 'error');
        return;
      }
      const blob = new Blob([JSON.stringify(res.accounts || [], null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${tab}_accounts_${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(url);
      this.toast(`已导出 ${res.count || (res.accounts || []).length || 0} 个账号`, 'success');
    } catch (e) {
      this.toast(`导出失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  actionButton(el) {
    if (!el) return null;
    return el.closest ? (el.closest('button') || el) : el;
  },

  setActionBusy(el, on) {
    const btn = this.actionButton(el);
    if (!btn) return;
    const next = !!on;
    const wasBusy = btn.dataset && btn.dataset.busyActive === '1';
    btn.disabled = next;
    btn.classList.toggle('is-busy', next);
    if (btn.dataset) btn.dataset.busyActive = next ? '1' : '0';

    // Keep toolbar More button visibly busy while dropdown-triggered global actions run
    if (btn.closest && btn.closest('#more_dropdown_panel')) {
      if (next && !wasBusy) this._moreMenuBusyCount += 1;
      else if (!next && wasBusy) this._moreMenuBusyCount = Math.max(0, this._moreMenuBusyCount - 1);
      const moreBtn = document.getElementById('more_menu_btn');
      if (moreBtn) {
        moreBtn.classList.toggle('is-busy', this._moreMenuBusyCount > 0);
      }
    }
  },

  toast(msg, type = 'info', timeout = 3500) {
    const shelf = document.getElementById('toast_shelf');
    if (!shelf) return;
    const item = document.createElement('div');
    item.className = `toast toast-${type}`;
    item.setAttribute('role', 'status');
    item.textContent = msg || '操作完成';
    shelf.appendChild(item);
    setTimeout(() => {
      item.classList.add('leaving');
      setTimeout(() => item.remove(), 260);
    }, timeout);
  },

  confirmDialog({ title = '确认操作', message = '', confirmText = '确认', cancelText = '取消', danger = false } = {}) {
    return this._openDialog({ mode: 'confirm', title, message, confirmText, cancelText, danger });
  },

  promptDialog({ title = '请输入', message = '', defaultValue = '', placeholder = '', confirmText = '确定', cancelText = '取消' } = {}) {
    return this._openDialog({ mode: 'prompt', title, message, defaultValue, placeholder, confirmText, cancelText, danger: false });
  },

  _openDialog({ mode = 'confirm', title = '确认操作', message = '', defaultValue = '', placeholder = '', confirmText = '确认', cancelText = '取消', danger = false } = {}) {
    const modal = document.getElementById('cockpit_dialog_modal');
    const titleEl = document.getElementById('cockpit_dialog_title');
    const msgEl = document.getElementById('cockpit_dialog_message');
    const inputEl = document.getElementById('cockpit_dialog_input');
    const cancelBtn = document.getElementById('cockpit_dialog_cancel');
    const confirmBtn = document.getElementById('cockpit_dialog_confirm');
    if (!modal || !titleEl || !msgEl || !inputEl || !cancelBtn || !confirmBtn) {
      if (mode === 'prompt') return Promise.resolve(window.prompt(message || title, defaultValue));
      return Promise.resolve(window.confirm(message || title));
    }

    // Cancel any previous unresolved dialog
    if (this._dialogResolver) {
      const prev = this._dialogResolver;
      const prevMode = this._dialogMode;
      this._dialogResolver = null;
      prev(prevMode === 'prompt' ? null : false);
    }

    this._dialogMode = mode;
    titleEl.textContent = title;
    msgEl.textContent = message;
    msgEl.hidden = !message;
    cancelBtn.textContent = cancelText;
    confirmBtn.textContent = confirmText;
    confirmBtn.className = danger ? 'btn-cockpit-danger' : 'btn-cockpit-primary';

    if (mode === 'prompt') {
      inputEl.hidden = false;
      inputEl.value = defaultValue || '';
      inputEl.placeholder = placeholder || '';
    } else {
      inputEl.hidden = true;
      inputEl.value = '';
    }

    return new Promise((resolve) => {
      const finish = (val) => {
        if (!this._dialogResolver) return;
        const cb = this._dialogResolver;
        this._dialogResolver = null;
        modal.classList.remove('active');
        cb(val);
      };
      this._dialogResolver = resolve;

      cancelBtn.onclick = () => finish(mode === 'prompt' ? null : false);
      confirmBtn.onclick = () => finish(mode === 'prompt' ? inputEl.value : true);
      inputEl.onkeydown = (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          finish(inputEl.value);
        }
      };

      modal.classList.add('active');
      requestAnimationFrame(() => {
        if (mode === 'prompt') {
          inputEl.focus();
          inputEl.select();
        } else {
          confirmBtn.focus();
        }
      });
    });
  },

  formatShanghaiCountdown(isoUtcString, fallbackDesc = '—') {
    if (!isoUtcString) return fallbackDesc;
    try {
      const raw = String(isoUtcString).trim();
      let targetTime;
      if (/^\d{12,}$/.test(raw)) targetTime = Number(raw);
      else if (/^\d{10}$/.test(raw)) targetTime = Number(raw) * 1000;
      else {
        let normalized = raw.includes('T') ? raw : raw.replace(' ', 'T');
        if (!/([zZ]|[+-]\d{2}:?\d{2})$/.test(normalized)) {
          normalized += 'Z';
        }
        targetTime = new Date(normalized).getTime();
      }
      if (!Number.isFinite(targetTime)) return fallbackDesc;
      const nowTime = Date.now();
      const diffSec = Math.floor((targetTime - nowTime) / 1000);
      if (diffSec <= 0) return '已刷新';
      const hours = Math.floor(diffSec / 3600);
      const mins = Math.floor((diffSec % 3600) / 60);
      const secs = diffSec % 60;
      if (hours > 24) {
        const days = Math.floor(hours / 24);
        return `${days}天${hours % 24}时${mins}分`;
      }
      if (hours > 0) {
        return `${hours}时${mins}分${secs}秒`;
      }
      return `${mins}分${secs}秒`;
    } catch {
      return fallbackDesc;
    }
  },

  quotaPct(...values) {
    for (const v of values) {
      if (v == null || v === '') continue;
      const n = Number(v);
      if (!Number.isNaN(n) && n >= 0) return Math.min(100, Math.max(0, Math.round(n)));
    }
    return null;
  },

  quotaLabel(pct, rateLimited) {
    if (rateLimited) return '已限流';
    if (pct == null) return '—';
    return `${pct}%`;
  },

  quotaBarWidth(pct) {
    if (pct == null) return 0;
    return Math.min(100, Math.max(0, pct));
  },

  quotaFillClass(pct, rateLimited) {
    if (rateLimited) return 'fill-red';
    if (pct == null) return 'fill-orange';
    if (pct < 30) return 'fill-red';
    if (pct < 70) return 'fill-orange';
    return 'fill-green';
  },

  planBadge(account) {
    const raw = account && (account.tier || account.plan || (account.quota && account.quota.tier));
    if (!raw) return '';
    const upper = String(raw).toUpperCase();
    if (upper.includes('PRO') || upper.includes('ULTRA')) return 'PRO';
    if (upper.includes('FREE')) return 'FREE';
    return String(raw);
  },

  kiroPlanBadgeClass(plan) {
    const p = String(plan || '').toUpperCase();
    if (p.includes('PRO+')) return 'badge-kiro-pro-plus';
    if (p.includes('PRO')) return 'badge-kiro-pro';
    return 'badge-free';
  },

  kiroUsageColorClass(pctUsed) {
    if (pctUsed >= 0.9) return 'quota-danger';
    if (pctUsed >= 0.7) return 'quota-warn';
    return 'quota-good';
  },

  kiroUsageFillClass(pctUsed) {
    if (pctUsed >= 0.9) return 'fill-danger';
    if (pctUsed >= 0.7) return 'fill-warn';
    return 'fill-good';
  },

  quotaPercentClass(pct, rateLimited) {
    if (rateLimited) return 'quota-percent-red';
    if (pct == null) return 'quota-percent-muted';
    if (pct < 30) return 'quota-percent-red';
    if (pct < 70) return 'quota-percent-orange';
    return 'quota-percent-green';
  },

  accountQuotaScore(account) {
    const q = account.quota || {};
    if (this.navTab === 'kiro') {
      const u = account.usage || {};
      if (u.percent_used != null) return Math.round((1 - Number(u.percent_used)) * 100);
      return -1;
    }
    if (this.navTab === 'cursor') {
      const cursor = q.cursor || {};
      const primary = this.quotaPct(cursor.total_remaining);
      if (primary != null) return primary;
    }
    const fromWindows = (q.windows || []).map(item => this.quotaPct(item.remaining)).filter(v => v != null);
    if (fromWindows.length) return Math.min(...fromWindows);
    const vals = [
      this.quotaPct(q.gemini && q.gemini.five_hour_pct, q.gemini && q.gemini.pct),
      this.quotaPct(q.gemini && q.gemini.weekly_pct),
      this.quotaPct(q.claude && q.claude.five_hour_pct, q.claude && q.claude.pct),
      this.quotaPct(q.claude && q.claude.weekly_pct),
    ].filter(v => v != null);
    if (!vals.length) return -1;
    return Math.min(...vals);
  },

  visibleAccounts() {
    const accounts = (this.accountsData && this.accountsData.accounts) || [];
    const q = (this.searchQuery || '').trim().toLowerCase();
    let list = accounts.filter(a => {
      if (this.filterMode === 'disabled' && a.enabled !== false) return false;
      if (this.filterMode === 'enabled' && a.enabled === false) return false;
      if (!q) return true;
      return (a.email || '').toLowerCase().includes(q) || (a.alias || '').toLowerCase().includes(q);
    });
    if (this.sortMode === 'desc' || this.sortMode === 'asc') {
      const dir = this.sortMode === 'desc' ? -1 : 1;
      list = list.slice().sort((a, b) => {
        const sa = this.accountQuotaScore(a);
        const sb = this.accountQuotaScore(b);
        if (sa < 0 && sb < 0) return 0;
        if (sa < 0) return 1;
        if (sb < 0) return -1;
        return (sa - sb) * dir;
      });
    }
    return list;
  },

  isEnabled(account) {
    return !account || account.enabled !== false;
  },

  selectedList() {
    return Array.from(this.selected);
  },

  updateSelectionUI() {
    const n = this.selected.size;
    const bar = document.getElementById('batch_bar');
    const count = document.getElementById('batch_count');
    const hint = document.getElementById('selection_hint');
    const master = document.getElementById('select_all_checkbox');
    const visible = this.visibleAccounts();
    if (count) count.textContent = String(n);
    if (hint) hint.textContent = n ? `已选 ${n} 个` : '';
    if (bar) {
      bar.classList.toggle('visible', n > 0);
      bar.setAttribute('aria-hidden', n > 0 ? 'false' : 'true');
    }
    if (master) {
      const visEmails = visible.map(a => a.email);
      const allOn = visEmails.length > 0 && visEmails.every(e => this.selected.has(e));
      master.checked = allOn;
      master.indeterminate = n > 0 && !allOn;
    }
    document.querySelectorAll('.account-card[data-email]').forEach(card => {
      const email = card.getAttribute('data-email');
      const isSel = this.selected.has(email);
      card.classList.toggle('is-selected', isSel);
      const cb = card.querySelector('.acct-check');
      if (cb) cb.checked = isSel;
    });
  },

  toggleSelect(email, checked) {
    if (checked) this.selected.add(email);
    else this.selected.delete(email);
    this.updateSelectionUI();
  },

  toggleSelectAll(checked) {
    this.visibleAccounts().forEach(a => {
      if (checked) this.selected.add(a.email);
      else this.selected.delete(a.email);
    });
    this.updateSelectionUI();
  },

  clearSelection() {
    this.selected.clear();
    this.updateSelectionUI();
  },

  toggleSort() {
    const order = ['default', 'desc', 'asc'];
    const idx = order.indexOf(this.sortMode);
    this.sortMode = order[(idx + 1) % order.length];
    localStorage.setItem('cockpit_sort_quota', this.sortMode);
    this.render();
  },

  setFilter(mode) {
    this.filterMode = mode;
    this.render();
  },

  clearSearch() {
    this.searchQuery = '';
    const inp = document.getElementById('search_input');
    if (inp) inp.value = '';
    const clearBtn = document.getElementById('search_clear_btn');
    if (clearBtn) clearBtn.hidden = true;
    this.render();
    if (inp) inp.focus();
  },

  clearFilters() {
    this.searchQuery = '';
    this.filterMode = 'all';
    const inp = document.getElementById('search_input');
    if (inp) inp.value = '';
    const clearBtn = document.getElementById('search_clear_btn');
    if (clearBtn) clearBtn.hidden = true;
    this.render();
  },

  updateLiveCountdowns() {
    document.querySelectorAll('[data-reset-time]').forEach(el => {
      const iso = el.getAttribute('data-reset-time');
      const fallback = el.getAttribute('data-fallback') || '—';
      if (!iso) return;
      const text = this.formatShanghaiCountdown(iso, fallback);
      const prefix = el.getAttribute('data-reset-prefix') || '';
      const suffix = el.getAttribute('data-reset-suffix') || '';
      el.textContent = `${prefix}${text}${suffix}`;
      el.title = el.textContent;
    });
  },

  async api(endpoint, method = 'GET', data = null) {
    const opts = {
      method,
      headers: { 'Content-Type': 'application/json' },
    };
    if (data && method !== 'GET') opts.body = JSON.stringify(data);
    const resp = await fetch(endpoint, opts);
    let payload = null;
    try {
      payload = await resp.json();
    } catch {
      payload = { ok: resp.ok };
    }
    if (!resp.ok) {
      const msg = (payload && (payload.error || payload.message)) || `HTTP ${resp.status}`;
      throw new Error(msg);
    }
    return payload;
  },

  applyOverviewBadges(counts) {
    if (!counts) return;
    const agyBadge = document.getElementById('nav_count_agy');
    if (agyBadge && counts.antigravity != null) agyBadge.textContent = String(counts.antigravity);

    const kiroBadge = document.getElementById('nav_count_kiro');
    if (kiroBadge && counts.kiro != null) kiroBadge.textContent = String(counts.kiro);

    const codexBadge = document.getElementById('nav_count_codex');
    if (codexBadge && counts.codex != null) codexBadge.textContent = String(counts.codex);

    const claudeBadge = document.getElementById('nav_count_claude');
    if (claudeBadge && counts.claude != null) claudeBadge.textContent = String(counts.claude);

    const cursorBadge = document.getElementById('nav_count_cursor');
    if (cursorBadge && counts.cursor != null) cursorBadge.textContent = String(counts.cursor);

    const grokBadge = document.getElementById('nav_count_grok');
    if (grokBadge && counts.grok != null) grokBadge.textContent = String(counts.grok);
  },

  async updateOverviewCounts(force = false) {
    if (this._overviewInFlight) return this._overviewInFlight;
    if (!force && Date.now() - this._overviewLastTs < 1500) return;

    this._overviewInFlight = (async () => {
      try {
        const res = await this.api('/api/overview');
        if (res) {
          this._overviewLastTs = Date.now();
          this.applyOverviewBadges(res);
          try { localStorage.setItem('cache_overview_counts', JSON.stringify(res)); } catch (_) {}
        }
      } catch (_) {} finally {
        this._overviewInFlight = null;
      }
    })();
    return this._overviewInFlight;
  },

  async refreshData(silent = false) {
    const tab = this.navTab;
    const url = this.statusUrl(tab);

    try {
      const res = await this.api(url);
      if (tab !== this.navTab) return;

      this._lastRefreshTs = Date.now();
      this.accountsData = res;
      this.tabCache[tab] = res;
      this.tabCacheTs[tab] = Date.now();
      try {
        localStorage.setItem(`cache_accounts_${tab}`, JSON.stringify({ __tab: tab, ts: this.tabCacheTs[tab], data: res }));
      } catch (_) {}

      const accounts = res.accounts || [];
      if (this._checkFilterOnNextData) {
        this._checkFilterOnNextData = false;
        if (this.filterMode === 'disabled' && accounts.filter(a => a.enabled === false).length === 0) {
          this.filterMode = 'all';
        }
      }

      const live = new Set(accounts.map(a => a.email));
      Array.from(this.selected).forEach(e => {
        if (!live.has(e)) this.selected.delete(e);
      });

      const badgeKey = tab === 'antigravity' ? 'agy' : tab;
      const badge = document.getElementById(`nav_count_${badgeKey}`);
      if (badge) badge.textContent = String(accounts.length);

      let nextSig = '';
      try {
        nextSig = `${tab}::${JSON.stringify(res)}`;
      } catch (_) {}

      if (!silent || !nextSig || nextSig !== this._lastRenderedSig) {
        this.render();
      }
      this.updateOverviewCounts(!silent);
      if (!silent) this.toast('账号列表已更新', 'success');
    } catch (e) {
      if (tab !== this.navTab) return;
      if (!silent) this.toast(`刷新失败: ${e.message}`, 'error');
    }
  },

  escapeHtml(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  },

  // "Added to the system" time, rendered as YYYY/MM/DD HH:MM (Shanghai).
  addedAtText(a) {
    const raw = String((a && (a.added_at || a.created_at)) || '').trim();
    if (!raw) return '';
    const parts = raw.replace(/-/g, '/').split(' ');
    const date = parts[0] || '';
    const time = (parts[1] || '').slice(0, 5);
    return time ? `${date} ${time}` : date;
  },

  addedAtLine(a) {
    const text = this.addedAtText(a);
    if (!text) return '';
    return `<div class="card-timestamp-wrap card-added-at" title="添加进系统的时间 (上海时区)"><span>添加于</span><span>${this.escapeHtml(text)}</span></div>`;
  },

  render() {
    const gridEl = document.getElementById('accounts_grid');
    const tabLabel = this.TAB_NAMES[this.navTab] || this.navTab;
    if (!this.accountsData) {
      // Never leave the previous platform's cards on screen while the new tab loads.
      if (gridEl) {
        gridEl.innerHTML = `
        <div class="empty-state">
          <div class="empty-state-icon"><i data-lucide="loader-2" class="spin lucide-icon"></i></div>
          <div class="empty-state-title">正在加载 ${this.escapeHtml(tabLabel)} 账号…</div>
        </div>
      `;
        this.renderIcons(gridEl);
      }
      return;
    }
    const accounts = this.accountsData.accounts || [];
    const filtered = this.visibleAccounts();

    const countPill = document.getElementById('filter_total_pill');
    if (countPill) {
      countPill.innerHTML = `<i data-lucide="users" class="lucide-icon-xs"></i> 全部 (${accounts.length})`;
      countPill.classList.toggle('active', this.filterMode === 'all');
    }
    const disabledPill = document.getElementById('filter_disabled_pill');
    const disabledN = accounts.filter(a => a.enabled === false).length;
    if (disabledPill) {
      disabledPill.innerHTML = `<i data-lucide="ban" class="lucide-icon-xs"></i> 已停用 (${disabledN})`;
      disabledPill.classList.toggle('active', this.filterMode === 'disabled');
      disabledPill.hidden = disabledN <= 0 && this.filterMode !== 'disabled';
    }
    const sortBtn = document.getElementById('sort_quota_btn');
    if (sortBtn) {
      const sortMeta = this.sortMode === 'desc'
        ? { icon: 'arrow-down-wide-narrow', text: '余量高→低', active: true }
        : this.sortMode === 'asc'
          ? { icon: 'arrow-up-narrow-wide', text: '余量低→高', active: true }
          : { icon: 'arrow-down-up', text: '余量排序', active: false };
      sortBtn.innerHTML = `<i data-lucide="${sortMeta.icon}" class="lucide-icon-xs"></i> ${sortMeta.text}`;
      sortBtn.classList.toggle('active', sortMeta.active);
    }

    const cleanNames = {
      antigravity: ['清 AGY 进程', '只清理 Antigravity 的 ACP 进程'],
      kiro: ['清 Kiro 进程', '只清理 Kiro 的 ACP 进程'],
      codex: ['清 Codex 进程', '只清理 Codex 进程，不会动 Antigravity'],
      claude: ['清 Claude 进程', '只清理 Claude 进程，不会动 Antigravity'],
      cursor: ['清 Cursor 进程', '只清理 Cursor 进程，不会动 Antigravity'],
      grok: ['清 Grok 进程', '只清理 Grok 进程，不会动 Antigravity'],
    };
    const cleanLabel = document.getElementById('clean_proc_text');
    const cleanBtn = document.getElementById('btn_clean_acp');
    const cleanPair = cleanNames[this.navTab] || [`清 ${this.navTab} 进程`, '只清理当前智能体进程'];
    if (cleanLabel) cleanLabel.textContent = cleanPair[0];
    if (cleanBtn) cleanBtn.title = cleanPair[1];
    const poolTools = this.navTab === 'antigravity' || this.navTab === 'kiro' || this.navTab === 'cursor';
    const autoBtn = document.getElementById('btn_auto_switch');
    const rollBtn = document.getElementById('btn_rollback');
    if (autoBtn) autoBtn.hidden = !poolTools;
    if (rollBtn) rollBtn.hidden = !poolTools;

    const acpBadge = document.getElementById('acp_count_badge');
    const acpN = Number(this.accountsData.running_procs_count || 0);
    if (acpBadge) {
      acpBadge.textContent = String(acpN);
      acpBadge.hidden = acpN <= 0;
    }

    const kaModalEl = document.getElementById('keepalive_modal_text');
    if (kaModalEl) {
      const ka = this.accountsData.keepalive || {};
      const last = ka.last_run_at ? ` · 上次 ${String(ka.last_run_at).slice(11, 16)}` : '';
      kaModalEl.textContent = `守护运行中 · 周期 ${ka.interval_min || 8}m${last}`;
    }

    const strip = document.querySelector('.master-single-strip');
    if (strip) this.renderIcons(strip);

    const grid = document.getElementById('accounts_grid');
    if (!grid) return;

    if (filtered.length === 0) {
      this._shouldAnimateEnter = false;
      if (accounts.length === 0) {
        grid.innerHTML = `
          <div class="empty-state">
            <div class="empty-state-icon"><i data-lucide="inbox" class="lucide-icon"></i></div>
            <div class="empty-state-title">还没有 ${this.escapeHtml(tabLabel)} 账号</div>
            <div class="empty-state-desc">点击下方按钮录入或导入账号凭证，开始多账号调度。</div>
            <button type="button" class="btn-cockpit-primary" onclick="Cockpit.triggerAddAccount()">
              <i data-lucide="plus" class="lucide-icon-xs"></i> 添加账号
            </button>
          </div>
        `;
      } else {
        grid.innerHTML = `
          <div class="empty-state">
            <div class="empty-state-icon"><i data-lucide="search-x" class="lucide-icon"></i></div>
            <div class="empty-state-title">未找到匹配账号</div>
            <div class="empty-state-desc">当前搜索或筛选条件下没有结果，可清空筛选查看全部 ${accounts.length} 个账号。</div>
            <button type="button" class="btn-cockpit-secondary" onclick="Cockpit.clearFilters()">
              <i data-lucide="rotate-ccw" class="lucide-icon-xs"></i> 清空筛选
            </button>
          </div>
        `;
      }
      try { this._lastRenderedSig = `${this.navTab}::${JSON.stringify(this.accountsData)}`; } catch (_) {}
      this.updateSelectionUI();
      this.renderIcons(grid);
      return;
    }

    const renderer = this.Renderers[this.navTab] || this.Renderers.cursor;
    renderer.call(this, grid, filtered);

    if (this._shouldAnimateEnter) {
      this._shouldAnimateEnter = false;
      grid.classList.remove('animate-enter');
      void grid.offsetWidth;
      grid.classList.add('animate-enter');
      clearTimeout(this._enterAnimTimer);
      this._enterAnimTimer = setTimeout(() => grid.classList.remove('animate-enter'), 550);
    }

    try { this._lastRenderedSig = `${this.navTab}::${JSON.stringify(this.accountsData)}`; } catch (_) {}
    this.updateSelectionUI();
    this.renderIcons(grid);
  },

  Renderers: {
    kiro(grid, filtered) { Cockpit.renderKiroGrid(grid, filtered); },
    antigravity(grid, filtered) { Cockpit.renderAntigravityGrid(grid, filtered); },
    codex(grid, filtered) { Cockpit.renderCursorGrid(grid, filtered); },
    claude(grid, filtered) { Cockpit.renderCursorGrid(grid, filtered); },
    cursor(grid, filtered) { Cockpit.renderCursorGrid(grid, filtered); },
    grok(grid, filtered) { Cockpit.renderCursorGrid(grid, filtered); },
  },

  renderCursorGrid(grid, filtered) {
    grid.innerHTML = filtered.map((a, idx) => {
      const email = a.email || '';
      const safeEmail = this.escapeHtml(email);
      const shortEmail = email.length > 28 ? email.slice(0, 24) + '...' : email;
      const checked = this.selected.has(email) ? 'checked' : '';
      const selectedClass = this.selected.has(email) ? ' is-selected' : '';
      const enabled = this.isEnabled(a);
      const isAct = a.is_active;
      const alias = (a.alias && a.alias !== email.split('@')[0]) ? a.alias : '';
      const fullDate = a.last_verified || a.added_at || '';
      const dateParts = fullDate.replace(/-/g, '/').split(' ');
      const dateLine = dateParts[0] || '—';
      const timeLine = (dateParts[1] || '').slice(0, 5);
      const cursor = (a.quota && a.quota.cursor) || {};
      const windows = (a.quota && a.quota.windows) || [];
      const plan = cursor.plan || (a.quota && a.quota.plan) || a.plan || '';
      const mode = a.auth_mode || cursor.mode || (a.quota && a.quota.mode) || '';
      const cycleReset = cursor.reset_time || '';
      const bars = windows.length
        ? windows.map(item => [item.label || '额度', item.remaining, item.reset || cycleReset])
        : [
            ['Total', cursor.total_remaining, cycleReset],
            ['Auto + Composer', cursor.auto_remaining, cycleReset],
            ['API', cursor.api_remaining, cycleReset],
          ];
      const money = (cents) => {
        if (cents == null || cents === '') return '';
        const n = Number(cents) / 100;
        if (Number.isNaN(n)) return '';
        return `$${n.toFixed(2)}`;
      };
      const spent = money(cursor.total_spend_cents);
      const cap = money(cursor.limit_cents);
      const bonus = money(cursor.bonus_spend_cents);
      const autoMoney = money(cursor.auto_spend_cents);
      const apiMoney = money(cursor.api_spend_cents);
      const dollarFor = (label) => {
        if (label === 'Total' && spent && cap) return `${spent} / ${cap}`;
        if (String(label).startsWith('Auto') && autoMoney) return autoMoney;
        if (label === 'API' && apiMoney) return apiMoney;
        return '';
      };
      const barHtml = bars.map(([label, pct, reset]) => {
        const resetText = reset ? this.formatShanghaiCountdown(reset, '') : '';
        const dollars = dollarFor(label);
        let detail = '';
        if (label === 'Total' && spent && cap) {
          detail = `已用 ${spent}，套餐含 ${cap}${bonus && bonus !== '$0.00' ? `，另有赠送 ${bonus}` : ''}，剩余 ${this.quotaLabel(pct, false)}`;
        } else if (dollars) {
          detail = `已用 ${dollars}，剩余 ${this.quotaLabel(pct, false)}`;
        }
        return `
        <div class="quota-item">
          <div class="quota-row-label">
            <span>${this.escapeHtml(label)}</span>
            <span class="${this.quotaPercentClass(pct, false)}">${dollars ? this.escapeHtml(dollars) : this.quotaLabel(pct, false)}</span>
          </div>
          <div class="progress-bar-bg">
            <div class="progress-bar-fill ${this.quotaFillClass(pct, false)}" style="width: ${this.quotaBarWidth(pct)}%;"></div>
          </div>
          ${detail ? `<div class="quota-subtime">${this.escapeHtml(detail)}</div>` : ''}
          ${resetText ? `<div class="quota-subtime" data-reset-time="${this.escapeHtml(String(reset))}" data-reset-suffix=" 后重置" data-fallback="${this.escapeHtml(resetText)}">${this.escapeHtml(resetText)} 后重置</div>` : ''}
        </div>
      `;
      }).join('');
      const idxLabel = `#${String(idx + 1).padStart(2, '0')}`;
      return `
        <div class="account-card${isAct ? ' active-card' : ''}${selectedClass}${enabled ? '' : ' is-disabled'}" data-email="${safeEmail}" style="--i:${Math.min(idx, 8)}">
          <div class="card-top-row">
            <div class="card-email-wrap">
              <input type="checkbox" class="acct-check cockpit-checkbox" data-action="select" data-email="${safeEmail}" ${checked} />
              <span class="card-email" data-action="copy-email" data-email="${safeEmail}" title="点击复制邮箱: ${safeEmail}">${this.escapeHtml(alias ? `${alias} (${shortEmail})` : shortEmail)}</span>
            </div>
            <div class="badge-row">
              <span class="badge-idp">${idxLabel}</span>
              ${isAct ? '<span class="badge-current"><i data-lucide="check" class="lucide-icon-xs"></i> 当前生效</span>' : `<button type="button" class="btn-switch-pill" data-action="switch" data-email="${safeEmail}" title="切换到此号"><i data-lucide="play" class="lucide-icon-xs"></i> <span>切换到此号</span></button>`}
              ${plan ? `<span class="badge-tier">${this.escapeHtml(String(plan))}</span>` : ''}
              ${mode ? `<span class="badge-idp">${mode === 'api' ? 'API' : 'OAuth'}</span>` : ''}
              ${!enabled ? '<span class="badge-disabled">已停用</span>' : ''}
            </div>
          </div>
          <div class="quota-box quota-box--single">
            <div class="quota-column">
              ${barHtml}
              ${(cursor.message || (a.quota && a.quota.message)) ? `<div class="quota-subtime">${this.escapeHtml(String(cursor.message || a.quota.message))}</div>` : ''}
            </div>
          </div>
          <div class="card-bottom-row">
            <div class="card-meta-col">
              <div class="card-timestamp-wrap" title="凭证校验与同步时间 (上海时区)">
                <span>${this.escapeHtml(dateLine)}</span>
                <span>${this.escapeHtml(timeLine)}${timeLine ? ' · ' : ''}${mode === 'api' ? 'API Key' : 'OAuth'}</span>
              </div>
              ${this.addedAtLine(a)}
            </div>
            <div class="card-action-icons">
              <button type="button" class="card-btn-icon" title="改备注" data-action="edit-alias" data-email="${safeEmail}"><i data-lucide="pencil" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="按当前登录方式刷新用量" data-action="refresh-cursor" data-email="${safeEmail}"><i data-lucide="refresh-cw" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="${enabled ? '停用此号' : '启用此号'}" data-action="toggle-enable" data-email="${safeEmail}" data-next="${!enabled}"><i data-lucide="${enabled ? 'ban' : 'circle-check'}" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="导出此号" data-action="export-one" data-email="${safeEmail}"><i data-lucide="download" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="删除" data-action="delete" data-email="${safeEmail}"><i data-lucide="trash-2" class="lucide-icon-xs"></i></button>
            </div>
          </div>
        </div>
      `;
    }).join('');
  },

  async refreshCursor(email, el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/refresh`, 'POST', { email });
      if (res.ok) {
        this.toast(res.message || '用量已刷新', 'success');
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '刷新失败', 'error');
      }
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  renderAntigravityGrid(grid, filtered) {
    grid.innerHTML = filtered.map((a, idx) => {
      const isAct = a.is_active;
      const quota = a.quota || {};
      const geminiQuota = quota.gemini || {};
      const claudeQuota = quota.claude || {};
      const isRateLimited = quota.rate_limited || a.status_code === 'RATE_LIMITED';

      const gemini5hPct = this.quotaPct(geminiQuota.five_hour_pct, geminiQuota.pct);
      const claude5hPct = this.quotaPct(claudeQuota.five_hour_pct, claudeQuota.pct);
      const geminiWeeklyPct = this.quotaPct(geminiQuota.weekly_pct);
      const claudeWeeklyPct = this.quotaPct(claudeQuota.weekly_pct);

      const gemini5hResetIso = geminiQuota.reset_time || '';
      const geminiWeeklyResetIso = geminiQuota.weekly_reset_time || '';
      const claude5hResetIso = claudeQuota.reset_time || '';
      const claudeWeeklyResetIso = claudeQuota.weekly_reset_time || '';

      const gemini5hDesc = this.formatShanghaiCountdown(gemini5hResetIso, geminiQuota.five_hour_desc || '—');
      const geminiWeeklyDesc = this.formatShanghaiCountdown(geminiWeeklyResetIso, geminiQuota.weekly_desc || '—');
      const claude5hDesc = this.formatShanghaiCountdown(claude5hResetIso, claudeQuota.five_hour_desc || '—');
      const claudeWeeklyDesc = this.formatShanghaiCountdown(claudeWeeklyResetIso, claudeQuota.weekly_desc || '—');

      const email = a.email || '';
      const safeEmail = this.escapeHtml(email);
      const shortEmail = email.length > 22 ? email.slice(0, 18) + '...' : email;
      const checked = this.selected.has(email) ? 'checked' : '';
      const selectedClass = this.selected.has(email) ? ' is-selected' : '';
      const enabled = this.isEnabled(a);
      const disabledClass = enabled ? '' : ' is-disabled';
      const alias = (a.alias && a.alias !== email.split('@')[0]) ? a.alias : '';
      const tier = this.planBadge(a);
      const tierClass = String(tier).toLowerCase().replace(/[^a-z0-9_-]/g, '');
      const fullDate = a.last_verified || a.added_at || '';
      const dateParts = fullDate.replace(/-/g, '/').split(' ');
      const dateLine = dateParts[0] || '—';
      const timeLine = (dateParts[1] || '').slice(0, 5);
      const idxLabel = `#${String(idx + 1).padStart(2, '0')}`;

      return `
        <div class="account-card${isAct ? ' active-card' : ''}${selectedClass}${disabledClass}" data-email="${safeEmail}" style="--i:${Math.min(idx, 8)}">
          <div class="card-top-row">
            <div class="card-email-wrap">
              <input type="checkbox" class="acct-check cockpit-checkbox" data-action="select" data-email="${safeEmail}" ${checked} />
              <span class="card-email" data-action="copy-email" data-email="${safeEmail}" title="点击复制邮箱: ${safeEmail}">${this.escapeHtml(shortEmail)}</span>
            </div>
            <div class="badge-row">
              <span class="badge-idp">${idxLabel}</span>
              ${isAct ? '<span class="badge-current"><i data-lucide="check" class="lucide-icon-xs"></i> 当前生效</span>' : `<button type="button" class="btn-switch-pill" data-action="switch" data-email="${safeEmail}" title="切换到此号"><i data-lucide="play" class="lucide-icon-xs"></i> <span>切换到此号</span></button>`}
              ${!enabled ? '<span class="badge-disabled">已停用</span>' : ''}
              ${tier ? `<span class="badge-tier badge-${tierClass}">${this.escapeHtml(tier)}</span>` : ''}
            </div>
          </div>

          ${alias ? `<div class="card-alias">${this.escapeHtml(alias)}</div>` : ''}

          <div class="quota-box">
            <div class="quota-column">
              <h4>Claude</h4>
              <div class="quota-item">
                <div class="quota-row-label">
                  <span>5h</span>
                  <span class="${this.quotaPercentClass(claude5hPct, isRateLimited)}">${this.quotaLabel(claude5hPct, isRateLimited)}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${this.quotaFillClass(claude5hPct, isRateLimited)}" style="width: ${this.quotaBarWidth(claude5hPct)}%;"></div>
                </div>
                <div class="quota-subtime" data-reset-time="${this.escapeHtml(claude5hResetIso)}" data-fallback="—" title="${this.escapeHtml(claude5hDesc)}">${this.escapeHtml(claude5hDesc)}</div>
              </div>
              <div class="quota-item" style="margin-bottom: 0;">
                <div class="quota-row-label">
                  <span>Weekly</span>
                  <span class="${this.quotaPercentClass(claudeWeeklyPct, isRateLimited)}">${this.quotaLabel(claudeWeeklyPct, isRateLimited)}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${this.quotaFillClass(claudeWeeklyPct, isRateLimited)}" style="width: ${this.quotaBarWidth(claudeWeeklyPct)}%;"></div>
                </div>
                <div class="quota-subtime" data-reset-time="${this.escapeHtml(claudeWeeklyResetIso)}" data-fallback="—" title="${this.escapeHtml(claudeWeeklyDesc)}">${this.escapeHtml(claudeWeeklyDesc)}</div>
              </div>
            </div>
            <div class="quota-column">
              <h4>Gemini</h4>
              <div class="quota-item">
                <div class="quota-row-label">
                  <span>5h</span>
                  <span class="${this.quotaPercentClass(gemini5hPct, isRateLimited)}">${this.quotaLabel(gemini5hPct, isRateLimited)}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${this.quotaFillClass(gemini5hPct, isRateLimited)}" style="width: ${this.quotaBarWidth(gemini5hPct)}%;"></div>
                </div>
                <div class="quota-subtime" data-reset-time="${this.escapeHtml(gemini5hResetIso)}" data-fallback="—" title="${this.escapeHtml(gemini5hDesc)}">${this.escapeHtml(gemini5hDesc)}</div>
              </div>
              <div class="quota-item" style="margin-bottom: 0;">
                <div class="quota-row-label">
                  <span>Weekly</span>
                  <span class="${this.quotaPercentClass(geminiWeeklyPct, isRateLimited)}">${this.quotaLabel(geminiWeeklyPct, isRateLimited)}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${this.quotaFillClass(geminiWeeklyPct, isRateLimited)}" style="width: ${this.quotaBarWidth(geminiWeeklyPct)}%;"></div>
                </div>
                <div class="quota-subtime" data-reset-time="${this.escapeHtml(geminiWeeklyResetIso)}" data-fallback="—" title="${this.escapeHtml(geminiWeeklyDesc)}">${this.escapeHtml(geminiWeeklyDesc)}</div>
              </div>
            </div>
          </div>

          <div class="card-bottom-row">
            <div class="card-meta-col">
              <div class="card-timestamp-wrap" title="最后校验时间 (上海时区)">
                <span>${this.escapeHtml(dateLine)}</span>
                <span>${this.escapeHtml(timeLine)}${a.latency_ms ? ` · ${this.escapeHtml(String(a.latency_ms))}ms` : ''}</span>
              </div>
              ${this.addedAtLine(a)}
            </div>
            <div class="card-action-icons">
              <button type="button" class="card-btn-icon" title="查看官方配额" data-action="inspect-quota" data-email="${safeEmail}"><i data-lucide="clock" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="改备注" data-action="edit-alias" data-email="${safeEmail}"><i data-lucide="pencil" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="刷新此号额度" data-action="refresh-one" data-email="${safeEmail}"><i data-lucide="refresh-cw" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="${enabled ? '停用此号' : '启用此号'}" data-action="toggle-enable" data-email="${safeEmail}" data-next="${!enabled}"><i data-lucide="${enabled ? 'ban' : 'circle-check'}" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="导出此号" data-action="export-one" data-email="${safeEmail}"><i data-lucide="download" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="删除" data-action="delete" data-email="${safeEmail}"><i data-lucide="trash-2" class="lucide-icon-xs"></i></button>
            </div>
          </div>
        </div>
      `;
    }).join('');
  },

  renderKiroGrid(grid, filtered) {
    grid.innerHTML = filtered.map((a, idx) => {
      const isAct = a.is_active;
      const email = a.email || '';
      const safeEmail = this.escapeHtml(email);
      const shortEmail = email.length > 22 ? email.slice(0, 18) + '...' : email;
      const checked = this.selected.has(email) ? 'checked' : '';
      const selectedClass = this.selected.has(email) ? ' is-selected' : '';
      const enabled = this.isEnabled(a);
      const disabledClass = enabled ? '' : ' is-disabled';
      const alias = (a.alias && a.alias !== email.split('@')[0]) ? a.alias : '';

      const plan = (a.subscription && a.subscription.title) || 'KIRO PRO+';
      const provider = a.provider || 'Github';
      const usage = a.usage || {};
      const currentCredits = Number(usage.current || 0);
      const limitCredits = Number(usage.limit || 2000);
      const pctUsed = usage.percent_used != null ? Number(usage.percent_used) : (limitCredits > 0 ? currentCredits / limitCredits : 0);
      const remainCredits = Math.max(0, limitCredits - currentCredits);
      const remainPct = limitCredits > 0 ? remainCredits / limitCredits : 0;
      const resetIso = usage.next_reset_date || '';
      const resetFallback = usage.reset_desc ? String(usage.reset_desc).slice(0, 16) : '次月重置';
      const resetText = resetIso ? this.formatShanghaiCountdown(resetIso, resetFallback) : resetFallback;
      const ttlDesc = a.ttl_desc || '—';
      const ttlSec = a.ttl_seconds != null ? a.ttl_seconds : 2400;
      const ttlWarn = ttlSec < 900 || ttlDesc === '已过期';
      const ttlPct = Math.min(100, Math.max(0, Math.round((ttlSec / 3600) * 100)));

      // Kiro reports last_checked; older payloads used last_verified.
      const fullDate = a.last_checked || a.last_verified || a.added_at || a.created_at || '';
      const dateParts = fullDate.replace(/-/g, '/').split(' ');
      const dateLine = dateParts[0] || '—';
      const timeLine = (dateParts[1] || '').slice(0, 5);
      const idxLabel = `#${String(idx + 1).padStart(2, '0')}`;

      // Status fill classes matching Antigravity:
      const creditsFillClass = remainPct > 0.3 ? 'fill-green' : (remainPct > 0.1 ? 'fill-orange' : 'fill-red');
      const creditsLabelClass = remainPct > 0.3 ? 'quota-percent-green' : (remainPct > 0.1 ? 'quota-percent-orange' : 'quota-percent-red');
      const ttlFillClass = ttlWarn ? 'fill-red' : (ttlSec < 1800 ? 'fill-orange' : 'fill-green');
      const ttlLabelClass = ttlWarn ? 'quota-percent-red' : (ttlSec < 1800 ? 'quota-percent-orange' : 'quota-percent-green');

      const resetLineHtml = resetIso
        ? `<div class="quota-subtime" data-reset-time="${this.escapeHtml(resetIso)}" data-reset-suffix=" 后重置" data-fallback="${this.escapeHtml(resetFallback)}">${this.escapeHtml(resetText)} 后重置</div>`
        : `<div class="quota-subtime">${this.escapeHtml(resetFallback)}</div>`;

      return `
        <div class="account-card${isAct ? ' active-card' : ''}${selectedClass}${disabledClass}" data-email="${safeEmail}" style="--i:${Math.min(idx, 8)}">
          <div class="card-top-row">
            <div class="card-email-wrap">
              <input type="checkbox" class="acct-check cockpit-checkbox" data-action="select" data-email="${safeEmail}" ${checked} />
              <span class="card-email" data-action="copy-email" data-email="${safeEmail}" title="点击复制邮箱: ${safeEmail}">${this.escapeHtml(shortEmail)}</span>
            </div>
            <div class="badge-row">
              <span class="badge-idp">${idxLabel}</span>
              ${isAct ? '<span class="badge-current"><i data-lucide="check" class="lucide-icon-xs"></i> 当前生效</span>' : `<button type="button" class="btn-switch-pill" data-action="switch-kiro" data-email="${safeEmail}" title="切换到此号"><i data-lucide="play" class="lucide-icon-xs"></i> <span>切换到此号</span></button>`}
              ${!enabled ? '<span class="badge-disabled">已停用</span>' : ''}
              <span class="badge-tier ${this.kiroPlanBadgeClass(plan)}">${this.escapeHtml(plan)}</span>
              <span class="badge-idp">${this.escapeHtml(provider)}</span>
            </div>
          </div>

          ${alias ? `<div class="card-alias">${this.escapeHtml(alias)}</div>` : ''}

          <div class="quota-box">
            <div class="quota-column">
              <h4>积分额度</h4>
              <div class="quota-item" style="margin-bottom: 0;">
                <div class="quota-row-label">
                  <span>可用</span>
                  <span class="${creditsLabelClass}">${remainCredits.toFixed(1)} / ${limitCredits.toFixed(0)} (${(remainPct * 100).toFixed(0)}%)</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${creditsFillClass}" style="width: ${Math.min(100, Math.max(0, remainPct * 100))}%;"></div>
                </div>
                <div class="quota-subtime">已用 ${currentCredits.toFixed(1)} 点 (${(pctUsed * 100).toFixed(0)}%) · 月度配额</div>
                ${resetLineHtml}
              </div>
            </div>

            <div class="quota-column">
              <h4>凭证状态</h4>
              <div class="quota-item">
                <div class="quota-row-label">
                  <span>Token</span>
                  <span class="${ttlLabelClass}">${this.escapeHtml(ttlDesc)}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill ${ttlFillClass}" style="width: ${ttlPct}%;"></div>
                </div>
                <div class="quota-subtime">${ttlWarn ? '凭证需刷新' : 'SSO 凭证有效'}</div>
              </div>
              <div class="quota-item" style="margin-bottom: 0;">
                <div class="quota-row-label">
                  <span>ACP 进程</span>
                  <span class="${isAct ? 'quota-percent-green' : 'quota-percent-muted'}">${isAct ? 'ACP 监听中' : '就绪'}</span>
                </div>
                <div class="progress-bar-bg">
                  <div class="progress-bar-fill" style="width: ${isAct ? '100' : '0'}%; background: ${isAct ? 'var(--emerald-500)' : 'var(--border-hairline)'};"></div>
                </div>
                <div class="quota-subtime">${this.escapeHtml(provider)} 授权登录</div>
              </div>
            </div>
          </div>

          <div class="card-bottom-row">
            <div class="card-meta-col">
              <div class="card-timestamp-wrap" title="凭证校验与同步时间 (上海时区)">
                <span>${this.escapeHtml(dateLine)}</span>
                <span>${this.escapeHtml(timeLine)}${a.latency_ms ? ` · ${this.escapeHtml(String(a.latency_ms))}ms` : ''}</span>
              </div>
              ${this.addedAtLine(a)}
            </div>
            <div class="card-action-icons">
              <button type="button" class="card-btn-icon" title="查看 Kiro 额度与测速" data-action="quota-kiro" data-email="${safeEmail}"><i data-lucide="gauge" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="改备注" data-action="edit-kiro-alias" data-email="${safeEmail}"><i data-lucide="pencil" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="刷新此号额度" data-action="verify-kiro" data-email="${safeEmail}"><i data-lucide="refresh-cw" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="${enabled ? '停用此号' : '启用此号'}" data-action="toggle-enable-kiro" data-email="${safeEmail}" data-next="${!enabled}"><i data-lucide="${enabled ? 'ban' : 'circle-check'}" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="导出此号" data-action="export-kiro-one" data-email="${safeEmail}"><i data-lucide="download" class="lucide-icon-xs"></i></button>
              <button type="button" class="card-btn-icon" title="删除" data-action="delete-kiro" data-email="${safeEmail}"><i data-lucide="trash-2" class="lucide-icon-xs"></i></button>
            </div>
          </div>
        </div>
      `;
    }).join('');
  },
  switchAddTab(tab) {
    this.currentAddTab = tab;
    ['oauth', 'token', 'import'].forEach(t => {
      const btn = document.getElementById(`tab_btn_${t}`);
      const pane = document.getElementById(`tab_content_${t}`);
      if (btn) btn.classList.toggle('active', t === tab);
      if (pane) pane.style.display = t === tab ? 'block' : 'none';
    });
    const modal = document.getElementById('login_modal');
    if (modal) this.renderIcons(modal);
  },

  toggleExampleAccordion() {
    const acc = document.getElementById('example_accordion');
    const arrow = document.getElementById('accordion_arrow');
    if (!acc) return;
    acc.classList.toggle('open');
    if (arrow) {
      arrow.setAttribute('data-lucide', acc.classList.contains('open') ? 'chevron-down' : 'chevron-right');
      this.renderIcons(acc);
    }
  },

  async submitTokenJson() {
    const textarea = document.getElementById('token_json_input');
    const content = (textarea ? textarea.value : '').trim();
    if (!content) {
      this.toast('请输入 refresh_token 或 JSON', 'error');
      return;
    }
    const btn = document.querySelector('#tab_content_token .btn-cockpit-primary');
    this.setActionBusy(btn, true);
    try {
      const res = await this.api('/api/token/import', 'POST', { content });
      if (res && res.ok && res.success_count > 0) {
        this.toast(res.message || `成功导入 ${res.success_count} 个账号`, 'success', 5000);
        if (textarea) textarea.value = '';
        this.closeModal('login_modal');
        await this.refreshData(true);
      } else {
        this.toast((res && (res.message || res.error)) || '导入失败', 'error', 6000);
      }
    } catch (e) {
      this.toast(`请求失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async importFileTexts(texts) {
    const btn = document.getElementById('file_dropzone');
    this.setActionBusy(btn, true);
    let ok = 0;
    let lastErr = '';
    try {
      for (const text of texts) {
        const res = await this.api('/api/token/import', 'POST', { content: text });
        if (res && res.ok && res.success_count > 0) ok += res.success_count;
        else lastErr = (res && (res.message || res.error)) || lastErr;
      }
      if (ok > 0) {
        this.toast(`成功导入 ${ok} 个账号`, 'success', 5000);
        this.closeModal('login_modal');
        await this.refreshData(true);
      } else {
        this.toast(lastErr || '文件导入失败', 'error', 6000);
      }
    } catch (e) {
      this.toast(`导入失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async handleFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const texts = [];
    for (const file of files) {
      texts.push(await file.text());
    }
    await this.importFileTexts(texts);
  },

  async triggerBatchScan() {
    const btn = document.querySelector('#tab_content_import .btn-cockpit-secondary');
    this.setActionBusy(btn, true);
    try {
      const res = await this.api('/api/verify', 'POST', {});
      if (res.ok) {
        this.toast(res.message || '本地号池已同步', 'success');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '扫描失败', 'error');
      }
    } catch (e) {
      this.toast(`扫描失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async launchOAuthLogin() {
    const btn = document.querySelector('#tab_content_oauth .btn-cockpit-primary');
    this.setActionBusy(btn, true);
    try {
      let preActiveEmail = (this.accountsData && this.accountsData.last_active_email) || '';
      try {
        const curStatus = await this.api('/api/status');
        if (curStatus && curStatus.last_active_email) preActiveEmail = curStatus.last_active_email;
      } catch (_) {}
      this._loginPreActiveEmail = preActiveEmail;

      const res = await this.api('/api/login/start', 'POST', { force: true, restore_on_fail: false });
      const authUrl = res.authUrl || res.auth_url;
      const linkBox = document.getElementById('oauth_link_box');
      if (linkBox && authUrl) linkBox.value = authUrl;
      if (authUrl) {
        window.open(authUrl, '_blank');
        this.toast('已打开 Google 授权窗口，完成授权后请复制浏览器地址栏 URL 贴入下方', 'info', 7000);
      } else {
        this.toast(res.lastActionMsg || res.message || '生成授权链接中，请稍候...', 'info');
      }
      this.startLoginPolling(preActiveEmail);
    } catch (e) {
      this.toast(`启动失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async submitCallbackRelay(el) {
    const raw = (document.getElementById('cb_input_box')?.value || '').trim();
    if (!raw) {
      this.toast('请先粘贴回调地址', 'error');
      return;
    }
    const btn = el || document.getElementById('cb_submit_btn');
    this.setActionBusy(btn, true);
    try {
      const res = await this.api('/api/callback', 'POST', { callback_url: raw });
      if (res.ok) {
        this.toast(res.message || 'OAuth 授权凭证交换成功！', 'success', 5000);
        const inp = document.getElementById('cb_input_box');
        if (inp) inp.value = '';
        this.closeModal('login_modal');
        this.stopLoginPolling();
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '回调交换失败', 'error', 6000);
      }
    } catch (e) {
      this.toast(`提交失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  startLoginPolling(preActiveEmail = '') {
    this.stopLoginPolling();
    const baseline = preActiveEmail || this._loginPreActiveEmail || '';
    let ticks = 0;
    this.loginPollTimer = setInterval(async () => {
      const modal = document.getElementById('login_modal');
      if (!modal || !modal.classList.contains('active')) {
        this.stopLoginPolling();
        return;
      }
      ticks += 1;
      if (ticks > 90) {
        this.stopLoginPolling();
        return;
      }
      try {
        const status = await this.api('/api/status');
        const activeNow = status.last_active_email || '';
        const isSuccess = status.status === 'success' || (status.status === 'idle' && activeNow && activeNow !== baseline);
        if (isSuccess) {
          this.stopLoginPolling();
          this.toast(`账号授权完成${activeNow ? `: ${activeNow}` : ''}`, 'success');
          this.closeModal('login_modal');
          await this.refreshData(true);
        }
      } catch {
        /* poll silently */
      }
    }, 2500);
  },

  stopLoginPolling() {
    if (this.loginPollTimer) {
      clearInterval(this.loginPollTimer);
      this.loginPollTimer = null;
    }
  },

  async toggleEnableAccount(email, next, el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      let enableUrl = '/api/enable';
      if (tab === 'kiro') enableUrl = '/api/kiro/enable';
      else if (tab !== 'antigravity') enableUrl = `/api/platform/${tab}/enable`;
      const res = await this.api(enableUrl, 'POST', { email, enabled: next });
      if (res.ok) {
        this.toast(res.message || (next ? '账号已启用' : '账号已停用'), 'success');
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '操作失败', 'error');
      }
    } catch (e) {
      this.toast(`操作失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchEnable(enabled, el) {
    const emails = this.selectedList();
    if (!emails.length) {
      this.toast('请先勾选账号', 'error');
      return;
    }
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/enable', 'POST', { emails, enabled: !!enabled });
      if (res && (res.updated || res.ok)) {
        this.toast(`已${enabled ? '启用' : '停用'} ${res.count || emails.length} 个账号`, 'success');
        await this.refreshData(true);
      } else {
        this.toast((res && (res.error || res.message)) || '批量操作失败', 'error');
      }
    } catch (e) {
      this.toast(`批量操作失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  currentPlatformAddTab: 'paste',

  switchPlatformAddTab(tab) {
    this.currentPlatformAddTab = tab;
    ['paste', 'oauth', 'batch'].forEach(t => {
      const btn = document.getElementById(`ptab_btn_${t}`);
      const content = document.getElementById(`ptab_content_${t}`);
      if (btn) btn.classList.toggle('active', t === tab);
      if (content) content.style.display = (t === tab) ? 'block' : 'none';
    });
    const modal = document.getElementById('platform_add_modal');
    if (modal) this.renderIcons(modal);
  },

  platformOAuthPollTimer: null,

  preparePlatformOAuth(mode) {
    this.stopPlatformOAuthPoll();
    const startBtn = document.getElementById('plat_oauth_start_btn');
    const note = document.getElementById('plat_oauth_note');
    const linkGroup = document.getElementById('plat_oauth_link_group');
    const codeGroup = document.getElementById('plat_oauth_code_group');
    const cbGroup = document.getElementById('plat_oauth_callback_group');
    const link = document.getElementById('plat_oauth_link');
    const userCode = document.getElementById('plat_oauth_user_code');
    const callback = document.getElementById('plat_oauth_callback');
    if (link) link.value = '';
    if (userCode) userCode.value = '';
    if (callback) callback.value = '';
    if (linkGroup) linkGroup.style.display = 'none';
    if (codeGroup) codeGroup.style.display = 'none';
    const supported = mode === 'callback' || mode === 'device' || mode === 'login';
    if (startBtn) startBtn.style.display = supported ? '' : 'none';
    if (cbGroup) cbGroup.style.display = mode === 'callback' ? 'block' : 'none';
    if (note) {
      note.textContent = mode === 'device'
        ? 'Grok 使用设备码。启动后打开链接，在页面确认设备码，这里会自动录入。'
        : mode === 'login'
          ? '快速录入里直接粘贴 crsr_ API Key 即可。也可以打开 Cursor 登录页，完成后自动收进号池。'
          : mode === 'callback'
            ? '和反重力一样：启动官方授权，登录后把浏览器地址栏的完整回调贴回来。'
            : '请用下方的本机凭据，或在「快速录入」粘贴 Token。';
    }
  },

  stopPlatformOAuthPoll() {
    if (this.platformOAuthPollTimer) {
      clearInterval(this.platformOAuthPollTimer);
      this.platformOAuthPollTimer = null;
    }
    this._platformOAuthPollTicks = 0;
  },

  async startPlatformOAuth(el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/oauth-start`, 'POST', {});
      if (!res.ok) {
        this.toast(res.error || res.message || '无法启动授权', 'error');
        return;
      }
      const authUrl = res.authUrl || res.auth_url || '';
      const userCodeVal = res.userCode || res.user_code || '';
      const link = document.getElementById('plat_oauth_link');
      const linkGroup = document.getElementById('plat_oauth_link_group');
      if (link && authUrl) {
        link.value = authUrl;
        if (linkGroup) linkGroup.style.display = 'block';
        window.open(authUrl, '_blank');
      }
      const shouldPoll = tab === 'cursor' || res.mode === 'device' || res.mode === 'login' || Boolean(res.poll);
      if (shouldPoll) {
        const codeGroup = document.getElementById('plat_oauth_code_group');
        const userCode = document.getElementById('plat_oauth_user_code');
        if (userCode) userCode.value = userCodeVal;
        if (codeGroup) codeGroup.style.display = userCodeVal ? 'block' : 'none';
        const defaultMsg = res.mode === 'device' ? '请在浏览器确认设备码，完成后将自动录入' : '已打开登录页，完成后将自动录入号池';
        this.toast(res.message || defaultMsg, 'info', 7000);
        this.stopPlatformOAuthPoll();
        const wait = Math.max(3000, (res.interval || 5) * 1000);
        this._platformOAuthPollTicks = 0;
        this.platformOAuthPollTimer = setInterval(() => this.pollPlatformOAuth(tab), wait);
      } else {
        this.toast(res.message || '请完成登录后粘贴回调地址', 'info', 7000);
      }
      const modal = document.getElementById('platform_add_modal');
      if (modal) this.renderIcons(modal);
    } catch (e) {
      this.toast(`启动授权失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async submitPlatformOAuthCallback(el) {
    const raw = (document.getElementById('plat_oauth_callback')?.value || '').trim();
    if (!raw) return this.toast('请先粘贴回调地址', 'error');
    const tab = this.navTab;
    this.setActionBusy(el || document.getElementById('plat_oauth_cb_submit'), true);
    try {
      const res = await this.api(`/api/platform/${tab}/oauth-callback`, 'POST', { callback_url: raw });
      if (res.ok) {
        this.toast(res.message || '授权账号已录入', 'success');
        const box = document.getElementById('plat_oauth_callback');
        if (box) box.value = '';
        this.closeModal('platform_add_modal');
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '换票失败', 'error', 6000);
      }
    } catch (e) {
      this.toast(`录入失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el || document.getElementById('plat_oauth_cb_submit'), false);
    }
  },

  async pollPlatformOAuth(targetTab) {
    const tab = targetTab || this.navTab;
    const modal = document.getElementById('platform_add_modal');
    if (!modal || !modal.classList.contains('active')) {
      this.stopPlatformOAuthPoll();
      return;
    }
    this._platformOAuthPollTicks += 1;
    if (this._platformOAuthPollTicks > 90) {
      this.stopPlatformOAuthPoll();
      this.toast('授权等待超时，请重新发起授权', 'warning', 5000);
      return;
    }
    try {
      const res = await this.api(`/api/platform/${tab}/oauth-poll`, 'POST', {});
      if (res.pending) return;
      this.stopPlatformOAuthPoll();
      if (res.ok) {
        this.toast(res.message || '授权账号已录入', 'success');
        this.closeModal('platform_add_modal');
        if (this.navTab === tab) await this.refreshData(true);
      } else if (res.error || res.message) {
        this.toast(res.error || res.message, 'error', 6000);
      }
    } catch (_) {}
  },

  async probePlatformAuth(el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/probe`, 'POST', {});
      if (res.ok) {
        this.toast(res.message || '已成功探查并吸纳本地活跃凭据', 'success');
        this.closeModal('platform_add_modal');
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '未探查到活跃凭据', 'error');
      }
    } catch (e) {
      this.toast(`探查失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  parseBatchItems(text) {
    const raw = (text || '').trim();
    if (!raw) return [];
    const asItem = (value) => {
      if (typeof value === 'string') {
        const line = value.trim();
        if (!line) return null;
        if (line.includes('----')) {
          const parts = line.split('----');
          const email = (parts[0] || '').trim();
          const secret = (parts[1] || '').trim();
          const alias = (parts[2] || '').trim();
          return { email, alias, token: secret, raw_auth: secret };
        }
        return { token: line, raw_auth: line };
      }
      if (!value || typeof value !== 'object') return null;
      return {
        email: value.email || value.cachedEmail || '',
        alias: value.alias || '',
        token: value.token || value.accessToken || value.access_token || value.apiKey || value.OPENAI_API_KEY || '',
        raw_auth: value.raw_auth || value,
      };
    };
    if (raw.startsWith('[') || raw.startsWith('{')) {
      try {
        const parsed = JSON.parse(raw);
        const list = Array.isArray(parsed) ? parsed : [parsed];
        return list.map(asItem).filter(Boolean);
      } catch (_) {}
    }
    return raw.split('\n').map(line => asItem(line.trim())).filter(Boolean);
  },

  async submitPlatformBatchPaste(el, presetItems) {
    const area = document.getElementById('plat_batch_textarea');
    const items = Array.isArray(presetItems) ? presetItems : this.parseBatchItems(area ? area.value : '');
    if (!items.length) return this.toast('未解析到有效账号', 'error');

    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/batch-add`, 'POST', { items });
      if (res.ok) {
        this.toast(res.message || `成功批量录入 ${res.count || items.length} 个账号`, res.failed ? 'warning' : 'success', 6000);
        if (!res.failed) {
          this.closeModal('platform_add_modal');
          if (area) area.value = '';
        }
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '批量录入失败', 'error');
      }
    } catch (e) {
      this.toast(`批量录入失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async handlePlatformBatchFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const texts = await Promise.all(files.map(file => file.text()));
    const items = texts.flatMap(text => this.parseBatchItems(text));
    const area = document.getElementById('plat_batch_textarea');
    if (area) area.value = texts.join('\n\n');
    if (!items.length) {
      this.toast('文件中未解析到有效账号', 'error');
      return;
    }
    this.toast(`已读取 ${files.length} 个文件，共 ${items.length} 条，正在录入...`, 'info');
    const submitBtn = document.querySelector('#ptab_content_batch .btn-cockpit-primary');
    await this.submitPlatformBatchPaste(submitBtn, items);
  },

  async handlePlatformBatchFile(e) {
    const files = Array.from((e && e.target && e.target.files) || []);
    if (e && e.target) e.target.value = '';
    await this.handlePlatformBatchFiles(files);
  },

  async submitPlatformAccount(el) {
    const authEl = document.getElementById('plat_auth_input');
    if (!authEl) return;
    const auth = authEl.value.trim();
    if (!auth) return this.toast('请填写 API Key、Token 或 JSON', 'error');

    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      let parsed = auth;
      try { parsed = JSON.parse(auth); } catch (_) {}
      const token = typeof parsed === 'string'
        ? parsed
        : (parsed.OPENAI_API_KEY || parsed.accessToken || parsed.token || parsed.access_token || auth);
      const res = await this.api(`/api/platform/${tab}/add`, 'POST', {
        raw_auth: parsed,
        token
      });
      if (res.ok) {
        this.toast(res.message || '账号已成功录入', 'success');
        this.closeModal('platform_add_modal');
        authEl.value = '';
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '录入失败', 'error');
      }
    } catch (e) {
      this.toast(`录入失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async editAlias(email) {
    const tab = this.navTab;
    const cur = ((this.accountsData && this.accountsData.accounts) || []).find(a => a.email === email);
    const val = await this.promptDialog({
      title: '修改备注别名',
      message: `为 ${email} 设置备注别名：`,
      defaultValue: cur ? (cur.alias || '') : '',
      placeholder: '输入备注名称（留空则清除）',
      confirmText: '保存',
    });
    if (val == null) return;
    try {
      let aliasUrl = '/api/alias';
      if (tab === 'kiro') aliasUrl = '/api/kiro/alias';
      else if (tab !== 'antigravity') aliasUrl = `/api/platform/${tab}/alias`;
      const res = await this.api(aliasUrl, 'POST', { email, alias: val.trim() });
      if (res.ok) {
        this.toast(res.message || '备注已更新', 'success');
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '更新失败', 'error');
      }
    } catch (e) {
      this.toast(`修改失败: ${e.message}`, 'error');
    }
  },

  async triggerSwitch(email, el) {
    const ok = await this.confirmDialog({
      title: '切换生效账号',
      message: `确认切换到 ${email}？\n将替换当前凭证并重载 ACP 进程。`,
      confirmText: '立即切换',
    });
    if (!ok) return;
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      let switchEndpoint = '/api/switch';
      if (tab === 'kiro') switchEndpoint = '/api/kiro/switch';
      else if (tab !== 'antigravity') switchEndpoint = `/api/platform/${tab}/switch`;

      const res = await this.api(switchEndpoint, 'POST', { email, clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '切换成功', 'success', 3500);
        // Fast instant render from response!
        if (res.active_email && this.accountsData && this.navTab === tab) {
          this.accountsData.active_email = res.active_email;
          (this.accountsData.accounts || []).forEach(a => {
            a.is_active = (a.email === res.active_email);
          });
          this.render();
        }
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '切换失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`切换失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async autoSwitch(el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/auto-switch', 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已自动切换下一账号', 'success', 4500);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '自动切号失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`自动切号失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async rollback(el) {
    const ok = await this.confirmDialog({
      title: '回滚凭证备份',
      message: '确认回滚到上一次使用的账号凭证？',
      confirmText: '确认回滚',
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/rollback', 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已回滚上一凭证', 'success', 4500);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '回滚失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`回滚失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async autoSwitchPlatform(el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/auto-switch`, 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已自动切换下一账号', 'success', 4500);
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '自动切号失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`自动切号失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async rollbackPlatform(el) {
    const ok = await this.confirmDialog({
      title: '回滚凭证备份',
      message: '确认回滚到上一次使用的账号凭证？',
      confirmText: '确认回滚',
    });
    if (!ok) return;
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const res = await this.api(`/api/platform/${tab}/rollback`, 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已回滚上一凭证', 'success', 4500);
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '回滚失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`回滚失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async inspectQuota(email, el) {
    this.setActionBusy(el, true);
    try {
      const diag = await this.api('/api/quota', 'POST', { email });
      if (diag.ok || diag.valid) {
        this.openQuotaModal(diag);
        await this.refreshData(true);
      } else {
        this.toast(`检测失败: ${diag.error || diag.status_text || diag.message || '未知错误'}`, 'error');
      }
    } catch (e) {
      this.toast(`检测失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async refreshOne(email, el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      if (tab === 'antigravity') {
        const res = await this.api('/api/verify', 'POST', { emails: [email] });
        if (res.ok) {
          this.toast(`${email} 额度已刷新`, 'success');
          if (this.navTab === tab) await this.refreshData(true);
        } else {
          this.toast(res.error || res.message || '刷新失败', 'error');
        }
      } else if (tab === 'kiro') {
        const res = await this.api('/api/kiro/quota', 'POST', { email, force: true });
        if (res.ok) {
          this.toast(`${email} 额度已刷新`, 'success');
          if (this.navTab === tab) await this.refreshData(true);
        } else {
          this.toast(res.error || res.message || '刷新失败', 'error');
        }
      } else {
        const res = await this.api(`/api/platform/${tab}/refresh`, 'POST', { email });
        if (res.ok) {
          this.toast(res.message || `${email} 额度已刷新`, 'success');
          if (this.navTab === tab) await this.refreshData(true);
        } else {
          this.toast(res.error || res.message || '刷新失败', 'error');
        }
      }
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async cleanAcp(el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      const name = this.TAB_NAMES[tab] || tab;
      const endpoint = tab === 'kiro' ? '/api/kiro/processes/kill' : '/api/processes/kill';
      const res = await this.api(endpoint, 'POST', { category: tab });
      const killed = res.killed_count != null ? res.killed_count : (res.pids ? res.pids.length : 0);
      if (killed > 0) {
        this.toast(res.message || `已清理 ${killed} 个 ${name} 智能体进程`, 'success', 4500);
      } else if (res.message) {
        this.toast(res.message, 'info', 4500);
      } else {
        this.toast(`当前无运行中的 ${name} 进程，状态干净`, 'info', 3500);
      }
      if (this.navTab === tab) await this.refreshData(true);
    } catch (e) {
      this.toast(`清理失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async openProcessModal() {
    this.openModal('process_modal');
    await this.renderProcessModal();
  },

  async renderProcessModal() {
    const body = document.getElementById('process_modal_body');
    if (!body) return;
    body.innerHTML = `
      <div style="text-align: center; padding: 32px; color: var(--text-muted);">
        <i data-lucide="loader-2" class="spin lucide-icon-lg" style="margin-bottom: 8px;"></i>
        <div>正在获取各类别智能体进程状态...</div>
      </div>
    `;
    this.renderIcons(body);

    try {
      const data = await this.api('/api/processes');
      const groups = [
        ['antigravity', 'Antigravity', 'agy_acp_server.par、localharness_external'],
        ['kiro', 'Kiro', 'kiro-cli acp、kiro-cli-chat acp'],
        ['codex', 'Codex', 'codex acp'],
        ['claude', 'Claude', 'claude acp'],
        ['cursor', 'Cursor', 'cursor-agent'],
        ['grok', 'Grok', '.grok/bin/grok acp'],
      ];

      const renderTable = (procs) => {
        if (!procs.length) {
          return `<div class="proc-empty-state"><i data-lucide="check-circle-2" class="lucide-icon-sm" style="color: var(--emerald-400); margin-right: 4px;"></i> 当前无运行中的进程，会话干净</div>`;
        }
        return `
          <div class="proc-table-container">
            <table class="proc-table">
              <thead>
                <tr>
                  <th>PID</th>
                  <th>PPID</th>
                  <th>状态</th>
                  <th>CPU</th>
                  <th>内存</th>
                  <th>运行时长</th>
                  <th>命令行</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                ${procs.map(p => {
                  const pidNum = Number(p.pid) || 0;
                  return `
                  <tr>
                    <td style="font-weight: 700; color: var(--text-pure);">${this.escapeHtml(String(p.pid ?? ''))}</td>
                    <td>${this.escapeHtml(String(p.ppid ?? ''))}</td>
                    <td>
                      ${p.is_active ?
                        `<span style="color: var(--emerald-400); font-weight: 600; font-size: 11px;" title="${this.escapeHtml(p.status_desc || '')}">● 活跃</span>` :
                        `<span style="color: var(--text-muted); font-size: 11px;" title="${this.escapeHtml(p.status_desc || '')}">○ 空闲/挂起</span>`
                      }
                    </td>
                    <td style="color: ${parseFloat(p.cpu) > 5 ? '#d97706' : 'inherit'};">${this.escapeHtml(String(p.cpu ?? '—'))}</td>
                    <td>${this.escapeHtml(String(p.mem ?? '—'))}</td>
                    <td>${this.escapeHtml(p.etime || '—')}</td>
                    <td style="max-width: 250px; overflow: hidden; text-overflow: ellipsis; font-family: var(--font-mono); font-size: 10.5px;" title="${this.escapeHtml(p.cmd || p.command || '')}">
                      ${this.escapeHtml(p.cmd || p.command || '—')}
                    </td>
                    <td>
                      <button type="button" style="background: rgba(239, 68, 68, 0.12); color: var(--rose-400); border: 1px solid rgba(239, 68, 68, 0.3); padding: 2px 7px; border-radius: 4px; font-size: 11px; cursor: pointer; white-space: nowrap;" onclick="Cockpit.killSingleProc(${pidNum}, this)">终止</button>
                    </td>
                  </tr>
                `;
                }).join('')}
              </tbody>
            </table>
          </div>
        `;
      };

      body.innerHTML = `
        ${groups.map(([key, title, targets]) => {
          const procs = data[key] || [];
          return `
        <div class="proc-category-card">
          <div class="proc-category-header">
            <div class="proc-category-title">
              <span>${this.escapeHtml(title)} 进程组</span>
              <span class="proc-badge">${procs.length} 个进程</span>
            </div>
            <div>
              <button type="button" class="btn-cockpit-secondary" style="padding: 3px 9px; font-size: 11.5px; display: inline-flex; align-items: center; gap: 4px;" onclick="Cockpit.cleanCategoryProc('${key}', this)">
                <i data-lucide="zap" class="lucide-icon-xs"></i> 智能清理卡死
              </button>
            </div>
          </div>
          <div style="font-size: 12px; color: var(--text-muted); margin-bottom: 10px;">
            目标进程：<code>${this.escapeHtml(targets)}</code>
          </div>
          ${renderTable(procs)}
        </div>`;
        }).join('')}

        <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--border-hairline); flex-wrap: wrap; gap: 10px;">
          <div style="font-size: 12px; color: var(--text-muted);">
            只列出各自的工作进程。Serena、grok2api 和已退出的僵尸进程不算在内。
          </div>
          <button type="button" class="btn-cockpit-secondary" onclick="Cockpit.renderProcessModal()">
            <i data-lucide="refresh-cw" class="lucide-icon-xs"></i> 刷新列表
          </button>
        </div>
      `;
      this.renderIcons(body);
    } catch (e) {
      body.innerHTML = `<div class="proc-empty-state" style="color: var(--rose-400);">获取进程列表失败: ${this.escapeHtml(e.message)}</div>`;
    }
  },

  async killSingleProc(pid, el) {
    const ok = await this.confirmDialog({
      title: '终止进程',
      message: `确定终止进程 PID ${pid} 吗？\n终止卡死进程后，在会话中重新发送消息会自动拉起健康的智能体。`,
      confirmText: '确认终止',
      danger: true,
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/processes/kill', 'POST', { pid });
      this.toast(res.message || `已终止 PID ${pid}`, res.ok !== false ? 'success' : 'error', 4500);
      await this.renderProcessModal();
      await this.refreshData(true);
    } catch (e) {
      this.toast(`终止失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async cleanCategoryProc(category, el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/processes/kill', 'POST', { category });
      this.toast(res.message || '进程已清理', res.ok !== false ? 'success' : 'error', 4500);
      await this.renderProcessModal();
      await this.refreshData(true);
    } catch (e) {
      this.toast(`清理失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchVerify(all, el) {
    const emails = all ? null : this.selectedList();
    if (!all && !emails.length) {
      this.toast('请先勾选账号', 'error');
      return;
    }
    const btn = el || document.getElementById('btn_refresh_all');
    this.setActionBusy(btn, true);
    try {
      const res = await this.api('/api/verify', 'POST', all ? {} : { emails });
      if (res.ok) {
        this.toast(res.message || '额度已刷新', 'success');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '刷新失败', 'error');
      }
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async exportAccounts(all, el) {
    const emails = all ? null : this.selectedList();
    if (!all && !emails.length) {
      this.toast('请先勾选要导出的账号', 'error');
      return;
    }
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/export', 'POST', all ? {} : { emails });
      const blob = new Blob([JSON.stringify(res, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `antigravity_accounts_export_${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(url);
      this.toast(`已导出 ${res.count || 0} 个账号凭证`, 'success');
    } catch (e) {
      this.toast(`导出失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async exportSingle(email, el) {
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      let exportUrl = '/api/export';
      if (tab === 'kiro') exportUrl = '/api/kiro/export';
      else if (tab !== 'antigravity') exportUrl = `/api/platform/${tab}/export`;
      const res = await this.api(exportUrl, 'POST', { emails: [email] });
      const blob = new Blob([JSON.stringify(res, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${tab}_${email}_export_${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(url);
      this.toast(`已导出 ${email} 凭证`, 'success');
    } catch (e) {
      this.toast(`导出失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  exportOne(email, el) {
    return this.exportSingle(email, el);
  },

  async deleteAccount(email, el) {
    const ok = await this.confirmDialog({
      title: '删除账号',
      message: `确认删除账号 ${email}？删除后无法恢复。`,
      confirmText: '确认删除',
      danger: true,
    });
    if (!ok) return;
    const tab = this.navTab;
    this.setActionBusy(el, true);
    try {
      let deleteUrl = '/api/delete';
      if (tab === 'kiro') deleteUrl = '/api/kiro/delete';
      else if (tab !== 'antigravity') deleteUrl = `/api/platform/${tab}/delete`;
      const res = await this.api(deleteUrl, 'POST', { email });
      if (res.ok) {
        this.toast(res.message || '账号已删除', 'success');
        this.selected.delete(email);
        if (this.navTab === tab) await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '删除失败', 'error');
      }
    } catch (e) {
      this.toast(`删除失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchDelete(el) {
    const emails = this.selectedList();
    if (!emails.length) {
      this.toast('请先勾选账号', 'error');
      return;
    }
    const ok = await this.confirmDialog({
      title: '批量删除账号',
      message: `确认批量删除已选的 ${emails.length} 个账号？此操作不可逆。`,
      confirmText: `删除 ${emails.length} 个`,
      danger: true,
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/delete', 'POST', { emails });
      if (res.ok !== false) {
        this.toast(res.message || `已删除 ${res.count || emails.length} 个账号`, 'success');
        this.clearSelection();
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '批量删除失败', 'error');
      }
    } catch (e) {
      this.toast(`批量删除失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  // ============ Kiro Specific Actions ============

  switchKiroAddTab(tab) {
    this.currentKiroAddTab = tab;
    ['sync', 'token', 'import'].forEach(t => {
      const btn = document.getElementById(`ktab_btn_${t}`);
      const pane = document.getElementById(`ktab_content_${t}`);
      if (btn) btn.classList.toggle('active', t === tab);
      if (pane) pane.style.display = t === tab ? 'block' : 'none';
    });
    const modal = document.getElementById('kiro_add_modal');
    if (modal) this.renderIcons(modal);
  },

  async syncLocalKiro(el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/sync-local', 'POST', {});
      if (res.ok !== false) {
        this.toast(res.message || `已同步 ${res.count || 0} 个 Kiro 账号`, 'success', 5000);
        this.closeModal('kiro_add_modal');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '本地同步失败', 'error');
      }
    } catch (e) {
      this.toast(`本地同步失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async submitKiroTokenJson(el) {
    const textarea = document.getElementById('kiro_token_json_input');
    const content = (textarea ? textarea.value : '').trim();
    if (!content) {
      this.toast('请输入 Kiro Token 或 JSON 数据', 'error');
      return;
    }
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/import', 'POST', { content });
      if (res && res.ok && res.count > 0) {
        this.toast(res.message || `成功导入 ${res.count} 个 Kiro 账号`, 'success', 5000);
        if (textarea) textarea.value = '';
        this.closeModal('kiro_add_modal');
        await this.refreshData(true);
      } else {
        this.toast((res && (res.message || res.error || (res.errors && res.errors.join('; ')))) || '导入失败', 'error', 6000);
      }
    } catch (e) {
      this.toast(`导入失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async switchKiroAccount(email, el) {
    const ok = await this.confirmDialog({
      title: '切换 Kiro 账号',
      message: `确认切换到 Kiro 账号 ${email}？\n将同步 ~/.aws/sso/cache/kiro-auth-token.json 并热启 Kiro ACP。`,
      confirmText: '立即切换',
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/switch', 'POST', { email, clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || 'Kiro 账号切换成功！', 'success', 4500);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || 'Kiro 切号失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`Kiro 切号失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async autoSwitchKiro(el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/auto-switch', 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已自动切换至下一 Kiro 账号', 'success', 4500);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '自动切号失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`自动切号失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async rollbackKiro(el) {
    const ok = await this.confirmDialog({
      title: '回滚 Kiro 凭证',
      message: '确认回滚到上一个 Kiro 活跃凭证？',
      confirmText: '确认回滚',
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/rollback', 'POST', { clean_old_proc: true });
      if (res.ok) {
        this.toast(res.message || '已回滚 Kiro 凭证', 'success', 4500);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '回滚失败', 'error', 5000);
      }
    } catch (e) {
      this.toast(`回滚失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async verifyKiroAccount(email, el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/verify', 'POST', { email });
      if (res.ok) {
        this.toast(`${email} 额度已刷新`, 'success');
        await this.refreshData(true);
      } else {
        this.toast(`刷新失败: ${res.error || res.message || '未知错误'}`, 'error');
      }
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async quotaKiroAccount(email, el) {
    this.setActionBusy(el, true);
    try {
      const diag = await this.api('/api/kiro/quota', 'POST', { email, force: true });
      if (diag.ok) {
        this.toast(`${email} 额度与 Token 刷新成功！`, 'success');
        await this.refreshData(true);
      } else {
        this.toast(`Kiro 额度查询失败: ${diag.error || diag.status_text || diag.message || '未知错误'}`, 'error');
      }
    } catch (e) {
      this.toast(`额度查询失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async toggleEnableKiroAccount(email, next, el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/enable', 'POST', { email, enabled: next });
      if (res.ok) {
        this.toast(res.message || (next ? 'Kiro 账号已启用' : 'Kiro 账号已停用'), 'success');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '操作失败', 'error');
      }
    } catch (e) {
      this.toast(`操作失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async editKiroAlias(email) {
    const cur = ((this.accountsData && this.accountsData.accounts) || []).find(a => a.email === email);
    const val = await this.promptDialog({
      title: '修改 Kiro 备注别名',
      message: `为 Kiro 账号 ${email} 设置备注别名：`,
      defaultValue: cur ? (cur.alias || '') : '',
      placeholder: '输入备注名称（留空则清除）',
      confirmText: '保存',
    });
    if (val == null) return;
    try {
      const res = await this.api('/api/kiro/alias', 'POST', { email, alias: val.trim() });
      if (res.ok) {
        this.toast(res.message || '备注已更新', 'success');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '更新失败', 'error');
      }
    } catch (e) {
      this.toast(`修改备注失败: ${e.message}`, 'error');
    }
  },

  async exportSingleKiroAccount(email, el) {
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/export', 'POST', { emails: [email] });
      const blob = new Blob([JSON.stringify(res, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `kiro_${email}_export_${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(url);
      this.toast(`已导出 Kiro 账号 ${email} 凭证`, 'success');
    } catch (e) {
      this.toast(`导出失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async deleteKiroAccount(email, el) {
    const ok = await this.confirmDialog({
      title: '删除 Kiro 账号',
      message: `确认删除 Kiro 账号 ${email}？此操作不可逆。`,
      confirmText: '确认删除',
      danger: true,
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/delete', 'POST', { email });
      if (res.ok) {
        this.toast(res.message || 'Kiro 账号已删除', 'success');
        this.selected.delete(email);
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '删除失败', 'error');
      }
    } catch (e) {
      this.toast(`删除失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async verifyKiro(all, el) {
    const emails = all ? null : this.selectedList();
    if (!all && !emails.length) {
      this.toast('请先勾选 Kiro 账号', 'error');
      return;
    }
    const btn = el || document.getElementById('btn_refresh_all');
    this.setActionBusy(btn, true);
    try {
      const res = await this.api('/api/kiro/verify', 'POST', all ? {} : { emails });
      if (res.ok) {
        this.toast(res.message || 'Kiro 额度已刷新', 'success');
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '刷新失败', 'error');
      }
    } catch (e) {
      this.toast(`刷新失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(btn, false);
    }
  },

  async batchEnableKiro(enabled, el) {
    const emails = this.selectedList();
    if (!emails.length) {
      this.toast('请先勾选账号', 'error');
      return;
    }
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/enable', 'POST', { emails, enabled: !!enabled });
      if (res && (res.updated || res.ok)) {
        this.toast(`已${enabled ? '启用' : '停用'} ${res.count || emails.length} 个 Kiro 账号`, 'success');
        await this.refreshData(true);
      } else {
        this.toast((res && (res.error || res.message)) || '批量操作失败', 'error');
      }
    } catch (e) {
      this.toast(`批量操作失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async exportKiro(all, el) {
    const emails = all ? null : this.selectedList();
    if (!all && !emails.length) {
      this.toast('请先勾选要导出的 Kiro 账号', 'error');
      return;
    }
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/export', 'POST', all ? {} : { emails });
      const blob = new Blob([JSON.stringify(res, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `kiro_accounts_export_${Date.now()}.json`;
      a.click();
      URL.revokeObjectURL(url);
      this.toast(`已导出 ${res.count || 0} 个 Kiro 账号凭证`, 'success');
    } catch (e) {
      this.toast(`导出失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  async batchDeleteKiro(el) {
    const emails = this.selectedList();
    if (!emails.length) {
      this.toast('请先勾选 Kiro 账号', 'error');
      return;
    }
    const ok = await this.confirmDialog({
      title: '批量删除 Kiro 账号',
      message: `确认批量删除已选的 ${emails.length} 个 Kiro 账号？此操作不可逆。`,
      confirmText: `删除 ${emails.length} 个`,
      danger: true,
    });
    if (!ok) return;
    this.setActionBusy(el, true);
    try {
      const res = await this.api('/api/kiro/delete', 'POST', { emails });
      if (res.ok !== false) {
        this.toast(res.message || `已删除 ${res.count || emails.length} 个 Kiro 账号`, 'success');
        this.clearSelection();
        await this.refreshData(true);
      } else {
        this.toast(res.error || res.message || '批量删除失败', 'error');
      }
    } catch (e) {
      this.toast(`批量删除失败: ${e.message}`, 'error');
    } finally {
      this.setActionBusy(el, false);
    }
  },

  // ============ Quota Modal ============

  openQuotaModal(diag) {
    const modal = document.getElementById('quota_modal');
    const body = document.getElementById('quota_modal_body');
    if (!modal || !body) return;

    const email = diag.email || '';
    const tier = diag.tier || (diag.quota && diag.quota.tier) || 'FREE';
    const tierClass = String(tier).toLowerCase().replace(/[^a-z0-9_-]/g, '');
    const proj = diag.project_id || '—';
    const rateLimited = (diag.quota && diag.quota.rate_limited) || diag.status_code === 'RATE_LIMITED';

    const claudeQ = (diag.quota && diag.quota.claude) || {};
    const geminiQ = (diag.quota && diag.quota.gemini) || {};
    const gptQ = (diag.quota && diag.quota.gpt) || {};

    const claude5hPct = this.quotaPct(claudeQ.five_hour_pct, claudeQ.pct);
    const claudeWeeklyPct = this.quotaPct(claudeQ.weekly_pct);
    const gemini5hPct = this.quotaPct(geminiQ.five_hour_pct, geminiQ.pct);
    const geminiWeeklyPct = this.quotaPct(geminiQ.weekly_pct);
    const gptPct = this.quotaPct(gptQ.five_hour_pct, gptQ.pct);

    const scopes = (diag.scopes || []).map(s => `<span class="badge-scope">${this.escapeHtml(s)}</span>`).join('');
    const modelsList = (diag.models_full || (diag.quota && diag.quota.models) || []);
    const modelsRows = modelsList.map(m => {
      const name = m.name || m.model || '—';
      const origin = m.origin || m.family || '—';
      const rem = m.remaining != null ? `${m.remaining}%` : '—';
      const resetTime = m.reset_time || m.resetTime || '';
      const cd = this.formatShanghaiCountdown(resetTime, '—');
      return `
        <tr style="border-bottom:1px solid var(--border-hairline); font-size:12px;">
          <td style="padding:6px 8px; font-weight:600; color:var(--text-main);">${this.escapeHtml(name)}</td>
          <td style="padding:6px 8px; color:var(--text-muted);">${this.escapeHtml(origin)}</td>
          <td style="padding:6px 8px; font-weight:700; color:var(--emerald-400);">${this.escapeHtml(rem)}</td>
          <td style="padding:6px 8px; font-size:11px; color:var(--text-faint);">${this.escapeHtml(resetTime ? String(resetTime).replace('T', ' ').slice(0, 19) : '—')}</td>
          <td style="padding:6px 8px; font-size:11px; color:var(--text-gold);"${resetTime ? ` data-reset-time="${this.escapeHtml(String(resetTime))}" data-fallback="—"` : ''}>${this.escapeHtml(cd)}</td>
        </tr>
      `;
    }).join('');

    const c5hText = this.formatShanghaiCountdown(claudeQ.reset_time, claudeQ.five_hour_desc || '—');
    const cWkText = this.formatShanghaiCountdown(claudeQ.weekly_reset_time, claudeQ.weekly_desc || '—');
    const g5hText = this.formatShanghaiCountdown(geminiQ.reset_time, geminiQ.five_hour_desc || '—');
    const gWkText = this.formatShanghaiCountdown(geminiQ.weekly_reset_time, geminiQ.weekly_desc || '—');

    body.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:16px;">
        <div>
          <div style="font-size:16px; font-weight:700; color:var(--text-pure);">${this.escapeHtml(email)}</div>
          <div style="font-size:12px; color:var(--text-muted); margin-top:2px;">
            <span>Project: ${this.escapeHtml(proj)}</span>
            <span style="margin:0 6px;">·</span>
            <span>RTT: ${diag.latency_total_ms != null ? `${this.escapeHtml(String(diag.latency_total_ms))}ms` : '—'}</span>
          </div>
        </div>
        <div>
          <span class="badge-tier badge-${tierClass}">${this.escapeHtml(tier)}</span>
        </div>
      </div>

      <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap:10px; margin-bottom:16px;">
        <div style="background:var(--surface-subtle); padding:10px; border-radius:8px; border:1px solid var(--border-hairline);">
          <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Claude (5h / Weekly)</div>
          <div style="font-weight:700; font-size:14px; color:${(claude5hPct != null && claude5hPct < 50) ? '#d97706' : 'var(--emerald-400)'};">${this.quotaLabel(claude5hPct, rateLimited)} / ${this.quotaLabel(claudeWeeklyPct, rateLimited)}</div>
          <div style="font-size:10px; color:var(--text-faint); margin-top:2px;" data-reset-time="${this.escapeHtml(claudeQ.reset_time || '')}" data-reset-prefix="5h " data-fallback="—">5h ${this.escapeHtml(c5hText)}</div>
          <div style="font-size:10px; color:var(--text-faint); margin-top:2px;" data-reset-time="${this.escapeHtml(claudeQ.weekly_reset_time || '')}" data-reset-prefix="Weekly " data-fallback="—">Weekly ${this.escapeHtml(cWkText)}</div>
        </div>
        <div style="background:var(--surface-subtle); padding:10px; border-radius:8px; border:1px solid var(--border-hairline);">
          <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Gemini (5h / Weekly)</div>
          <div style="font-weight:700; font-size:14px; color:${(gemini5hPct != null && gemini5hPct < 50) ? '#d97706' : 'var(--emerald-400)'};">${this.quotaLabel(gemini5hPct, rateLimited)} / ${this.quotaLabel(geminiWeeklyPct, rateLimited)}</div>
          <div style="font-size:10px; color:var(--text-faint); margin-top:2px;" data-reset-time="${this.escapeHtml(geminiQ.reset_time || '')}" data-reset-prefix="5h " data-fallback="—">5h ${this.escapeHtml(g5hText)}</div>
          <div style="font-size:10px; color:var(--text-faint); margin-top:2px;" data-reset-time="${this.escapeHtml(geminiQ.weekly_reset_time || '')}" data-reset-prefix="Weekly " data-fallback="—">Weekly ${this.escapeHtml(gWkText)}</div>
        </div>
        <div style="background:var(--surface-subtle); padding:10px; border-radius:8px; border:1px solid var(--border-hairline);">
          <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">GPT-OSS</div>
          <div style="font-weight:700; font-size:14px; color:var(--emerald-400);">${this.quotaLabel(gptPct, rateLimited)}</div>
          <div style="font-size:10px; color:var(--text-faint); margin-top:2px;">${this.escapeHtml(gptQ.reset_desc || '官方直连')}</div>
        </div>
      </div>

      ${modelsList.length ? `
        <div style="margin-bottom:16px;">
          <div style="font-size:11px; font-weight:700; color:var(--text-pure); margin-bottom:6px;">官方模型明细（上海时区）</div>
          <div style="max-height:240px; overflow-y:auto; border:1px solid var(--border-hairline); border-radius:6px;">
            <table style="width:100%; border-collapse:collapse; text-align:left;">
              <thead>
                <tr style="background:var(--surface-subtle); font-size:11px; color:var(--text-muted); padding:6px 8px;">
                  <th style="padding:6px 8px;">模型</th>
                  <th style="padding:6px 8px;">来源</th>
                  <th style="padding:6px 8px;">剩余</th>
                  <th style="padding:6px 8px;">重置时间</th>
                  <th style="padding:6px 8px;">倒计时</th>
                </tr>
              </thead>
              <tbody>${modelsRows}</tbody>
            </table>
          </div>
        </div>
      ` : ''}

      ${scopes ? `<div style="margin-bottom:16px;"><div style="font-size:11px; font-weight:600; color:var(--text-muted); margin-bottom:6px;">Scopes</div><div style="display:flex; flex-wrap:wrap; gap:6px;">${scopes}</div></div>` : ''}

      <div style="text-align:right;">
        <button type="button" class="btn-cockpit-secondary" onclick="Cockpit.closeModal('quota_modal')">关闭</button>
      </div>
    `;

    modal.classList.add('active');
    this.renderIcons(modal);
  },

  actionLabel(action) {
    const map = {
      import_account: '导入账号',
      import_batch: '批量导入',
      delete_account: '删除账号',
      delete_batch: '批量删除',
      export_accounts: '导出凭证',
      set_alias: '修改备注',
      enable_account: '启用账号',
      disable_account: '停用账号',
      switch_account: '切换账号',
      rollback: '回滚凭证',
      verify_accounts: '刷新额度',
      inspect_quota: '查看额度',
      keep_alive: '额度保活',
      clean_acp: '清理 ACP 进程',
      login_start: '开始授权',
      login_callback: '授权回调',
      login_cancel: '取消授权',
      SWITCH: 'Kiro 切换账号',
      ROLLBACK: 'Kiro 回滚凭证',
      SAVE: 'Kiro 保存账号',
      DELETE: 'Kiro 删除账号',
    };
    return map[action] || action || '操作';
  },

  statusLabel(status) {
    const map = { success: '成功', SUCCESS: '成功', failed: '失败', FAILED: '失败', warning: '警告', error: '失败' };
    return map[status] || status || '-';
  },

  renderHistory(history) {
    const logsBox = document.getElementById('sop_modal_logs');
    if (!logsBox) return;
    if (!history || !history.length) {
      logsBox.innerHTML = '<div style="color:var(--text-muted); font-size:13px; padding:12px 0;">暂无日志</div>';
      return;
    }
    logsBox.innerHTML = history.map(h => {
      const isSuccess = h.status === 'success' || h.status === 'SUCCESS';
      const isWarn = h.status === 'warning' || h.status === 'WARN';
      const color = isSuccess ? 'var(--emerald-400)' : (isWarn ? '#d97706' : 'var(--rose-400)');
      const details = h.details ? `<div class="log-details">${this.escapeHtml(h.details)}</div>` : '';
      return `
        <div class="log-row">
          <div class="log-main">
            <span class="log-time">${this.escapeHtml(h.timestamp || h.time || '')}</span>
            <strong class="log-action">${this.escapeHtml(this.actionLabel(h.action))}</strong>
            <span class="log-email">${this.escapeHtml(h.email || '-')}</span>
            <span class="log-status" style="color:${color};">${this.escapeHtml(this.statusLabel(h.status))}</span>
          </div>
          ${details}
        </div>
      `;
    }).join('');
  },

  async openModal(id) {
    const m = document.getElementById(id);
    if (!m) return;
    if (id === 'login_modal') this.switchAddTab(this.currentAddTab || 'oauth');
    if (id === 'kiro_add_modal') this.switchKiroAddTab(this.currentKiroAddTab || 'sync');
    if (id === 'sop_modal') {
      const scopeBadge = document.getElementById('sop_modal_scope_badge');
      if (scopeBadge) {
        scopeBadge.textContent = this.navTab === 'kiro' ? 'Kiro 专属' : 'Antigravity / 全局';
      }
      const endpoint = this.navTab === 'kiro' ? '/api/kiro/history' : '/api/history';
      try {
        const res = await this.api(endpoint);
        if (res && res.history) this.renderHistory(res.history);
      } catch (e) {
        this.renderHistory((this.accountsData && this.accountsData.history) || []);
      }
    }
    m.classList.add('active');
    this.renderIcons(m);
  },

  closeModal(id) {
    const m = document.getElementById(id);
    if (m) m.classList.remove('active');
    if (id === 'platform_add_modal') this.stopPlatformOAuthPoll();
    if (id === 'login_modal') this.stopLoginPolling();
    if (id === 'cockpit_dialog_modal' && this._dialogResolver) {
      const cb = this._dialogResolver;
      const mode = this._dialogMode;
      this._dialogResolver = null;
      cb(mode === 'prompt' ? null : false);
    }
  },

  async copyText(txt, evt) {
    if (evt && evt.stopPropagation) evt.stopPropagation();
    if (!txt) return;
    try {
      await navigator.clipboard.writeText(txt);
      this.toast(`已复制: ${txt}`, 'success', 2500);
    } catch {
      const input = document.createElement('textarea');
      input.value = txt;
      document.body.appendChild(input);
      input.select();
      document.execCommand('copy');
      document.body.removeChild(input);
      this.toast(`已复制: ${txt}`, 'success', 2500);
    }
  },

  async copyEl(id) {
    const el = document.getElementById(id);
    if (!el) return;
    const txt = el.value || el.textContent;
    try {
      await navigator.clipboard.writeText(txt);
      this.toast('已复制', 'success');
    } catch {
      if (el.select) el.select();
      document.execCommand('copy');
      this.toast('已复制', 'success');
    }
  },

  toggleMoreMenu(evt) {
    if (evt) evt.stopPropagation();
    const panel = document.getElementById('more_dropdown_panel');
    if (!panel) return;
    panel.classList.toggle('show');
    this.renderIcons(panel);
  },

  closeMoreMenu() {
    const panel = document.getElementById('more_dropdown_panel');
    if (panel) panel.classList.remove('show');
  },

  bindEvents() {
    document.addEventListener('click', (e) => {
      const container = document.getElementById('more_menu_container');
      if (container && !container.contains(e.target)) {
        this.closeMoreMenu();
      }
    });

    // Event delegation for account cards (eliminates inline JS string escaping risks)
    const grid = document.getElementById('accounts_grid');
    if (grid) {
      grid.addEventListener('change', (e) => {
        const target = e.target;
        if (target && target.matches && target.matches('input[data-action="select"]')) {
          this.toggleSelect(target.dataset.email || '', target.checked);
        }
      });
      grid.addEventListener('click', (e) => {
        const actionEl = e.target && e.target.closest ? e.target.closest('[data-action]') : null;
        if (!actionEl) return;
        const action = actionEl.dataset.action;
        if (!action || action === 'select') return;
        const email = actionEl.dataset.email || '';
        switch (action) {
          case 'copy-email':
            this.copyText(email, e);
            break;
          case 'switch':
            this.triggerSwitch(email, actionEl);
            break;
          case 'switch-kiro':
            this.switchKiroAccount(email, actionEl);
            break;
          case 'inspect-quota':
            this.inspectQuota(email, actionEl);
            break;
          case 'edit-alias':
            this.editAlias(email);
            break;
          case 'edit-kiro-alias':
            this.editKiroAlias(email);
            break;
          case 'refresh-cursor':
            this.refreshCursor(email, actionEl);
            break;
          case 'refresh-one':
            this.refreshOne(email, actionEl);
            break;
          case 'toggle-enable':
            this.toggleEnableAccount(email, actionEl.dataset.next === 'true', actionEl);
            break;
          case 'toggle-enable-kiro':
            this.toggleEnableKiroAccount(email, actionEl.dataset.next === 'true', actionEl);
            break;
          case 'export-one':
            this.exportOne(email, actionEl);
            break;
          case 'export-kiro-one':
            this.exportSingleKiroAccount(email, actionEl);
            break;
          case 'delete':
            this.deleteAccount(email, actionEl);
            break;
          case 'delete-kiro':
            this.deleteKiroAccount(email, actionEl);
            break;
          case 'quota-kiro':
            this.quotaKiroAccount(email, actionEl);
            break;
          case 'verify-kiro':
            this.verifyKiroAccount(email, actionEl);
            break;
          default:
            break;
        }
      });
    }

    const searchInp = document.getElementById('search_input');
    const searchClearBtn = document.getElementById('search_clear_btn');
    if (searchInp) {
      searchInp.addEventListener('input', (e) => {
        const val = e.target.value;
        this.searchQuery = val;
        if (searchClearBtn) searchClearBtn.hidden = !val;
        clearTimeout(this._searchDebounceTimer);
        this._searchDebounceTimer = setTimeout(() => {
          this.render();
        }, 150);
      });
    }

    document.querySelectorAll('.modal-backdrop').forEach(el => {
      el.addEventListener('click', (e) => {
        if (e.target === el) this.closeModal(el.id);
      });
    });

    const drop = document.getElementById('file_dropzone');
    const fileInp = document.getElementById('file_upload_input');
    if (drop && fileInp) {
      drop.addEventListener('click', () => fileInp.click());
      fileInp.addEventListener('change', (e) => {
        this.handleFiles(e.target.files);
        e.target.value = '';
      });
      ['dragenter', 'dragover'].forEach(evt => {
        drop.addEventListener(evt, (e) => {
          e.preventDefault();
          drop.style.borderColor = 'var(--gold-500)';
        });
      });
      ['dragleave', 'drop'].forEach(evt => {
        drop.addEventListener(evt, (e) => {
          e.preventDefault();
          drop.style.borderColor = '';
        });
      });
      drop.addEventListener('drop', (e) => {
        this.handleFiles(e.dataTransfer && e.dataTransfer.files);
      });
    }

    // Drag-and-drop for multi-platform batch dropzone
    const platDrop = document.getElementById('plat_file_dropzone');
    if (platDrop) {
      ['dragenter', 'dragover'].forEach(evt => {
        platDrop.addEventListener(evt, (e) => {
          e.preventDefault();
          platDrop.style.borderColor = 'var(--gold-500)';
        });
      });
      ['dragleave', 'drop'].forEach(evt => {
        platDrop.addEventListener(evt, (e) => {
          e.preventDefault();
          platDrop.style.borderColor = '';
        });
      });
      platDrop.addEventListener('drop', (e) => {
        this.handlePlatformBatchFiles(e.dataTransfer && e.dataTransfer.files);
      });
    }

    // Enter-to-submit on OAuth callback inputs
    const cbInput = document.getElementById('cb_input_box');
    if (cbInput) {
      cbInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          this.submitCallbackRelay(document.getElementById('cb_submit_btn'));
        }
      });
    }
    const platCbInput = document.getElementById('plat_oauth_callback');
    if (platCbInput) {
      platCbInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          this.submitPlatformOAuthCallback(document.getElementById('plat_oauth_cb_submit'));
        }
      });
    }

    // Global keyboard shortcuts: '/' focuses search, 'Escape' closes dropdown -> modal -> selection -> search
    document.addEventListener('keydown', (e) => {
      if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const ae = document.activeElement;
        const inEditable = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT' || ae.isContentEditable);
        const anyModal = document.querySelector('.modal-backdrop.active');
        if (!inEditable && !anyModal && searchInp) {
          e.preventDefault();
          searchInp.focus();
          searchInp.select();
        }
        return;
      }
      if (e.key === 'Escape') {
        const morePanel = document.getElementById('more_dropdown_panel');
        if (morePanel && morePanel.classList.contains('show')) {
          this.closeMoreMenu();
          return;
        }
        const activeModals = Array.from(document.querySelectorAll('.modal-backdrop.active'));
        if (activeModals.length) {
          const topModal = activeModals[activeModals.length - 1];
          this.closeModal(topModal.id);
          return;
        }
        if (this.selected.size > 0) {
          this.clearSelection();
          return;
        }
        if (this.searchQuery) {
          this.clearSearch();
        }
      }
    });

    // Gentle refresh & SSE recovery when returning to a backgrounded tab
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) return;
      if (!this._eventSource) this.connectEvents();
      if (this._pendingVisibleRefresh || Date.now() - this._lastRefreshTs > 5000) {
        this._pendingVisibleRefresh = false;
        this.refreshData(true);
        this.updateOverviewCounts(false);
      }
      this.updateLiveCountdowns();
    });
  },

  bindKiroEvents() {
    const kdrop = document.getElementById('kiro_file_dropzone');
    const kfileInp = document.getElementById('kiro_file_upload_input');
    const importKiroFiles = async (fileList) => {
      const files = Array.from(fileList || []);
      if (!files.length) return;
      this.setActionBusy(kdrop, true);
      let imported = 0;
      let lastErr = '';
      try {
        for (const file of files) {
          const text = await file.text();
          try {
            const res = await this.api('/api/kiro/import', 'POST', { content: text });
            if (res.ok && res.count > 0) {
              imported += res.count;
            } else {
              lastErr = res.message || res.error || lastErr;
            }
          } catch (err) {
            lastErr = err.message;
          }
        }
        if (imported > 0) {
          this.toast(`成功导入 ${imported} 个 Kiro 账号`, 'success');
          this.closeModal('kiro_add_modal');
          await this.refreshData(true);
        } else {
          this.toast(lastErr || '导入失败', 'error');
        }
      } finally {
        this.setActionBusy(kdrop, false);
      }
    };

    if (kdrop && kfileInp) {
      kdrop.addEventListener('click', () => kfileInp.click());
      kfileInp.addEventListener('change', async (e) => {
        const files = e.target.files;
        await importKiroFiles(files);
        e.target.value = '';
      });
      ['dragenter', 'dragover'].forEach(evt => {
        kdrop.addEventListener(evt, (e) => {
          e.preventDefault();
          kdrop.style.borderColor = 'var(--gold-500)';
        });
      });
      ['dragleave', 'drop'].forEach(evt => {
        kdrop.addEventListener(evt, (e) => {
          e.preventDefault();
          kdrop.style.borderColor = '';
        });
      });
      kdrop.addEventListener('drop', async (e) => {
        e.preventDefault();
        kdrop.style.borderColor = '';
        await importKiroFiles(e.dataTransfer && e.dataTransfer.files);
      });
    }
  }
};

window.addEventListener('DOMContentLoaded', () => Cockpit.init());
