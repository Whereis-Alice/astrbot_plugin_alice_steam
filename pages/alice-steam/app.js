(() => {
  "use strict";

  const bridge = window.AstrBotPluginView;
  const byId = (id) => document.getElementById(id);

  const PAGE_META = {
    overview: {
      title: "运行概览",
      subtitle: "实时掌握 Steam 公告、创意工坊与分会话推送状态",
    },
    subscriptions: {
      title: "订阅管理",
      subtitle: "按群聊与私聊独立编排 Steam 游戏、创意工坊与消息格式",
    },
    library: {
      title: "游戏库与封面",
      subtitle: "管理自定义游戏译名覆盖与本地游戏头图缓存",
    },
    settings: {
      title: "插件配置",
      subtitle: "全局推送策略、代理网络、大模型摘要与高级参数",
    },
  };

  const SECRET_KEYS = new Set(["steam_web_api_key", "proxy_url"]);

  const state = {
    page: "overview",
    dashboard: null,
    settings: null,
    games: [],
    gamesLanguage: "schinese",
    gameNameMap: Object.create(null),
    workshopMeta: Object.create(null),
    coverCache: new Map(), // appid -> dataURL | null
    coverLoading: new Set(),
    wsCoverCache: new Map(), // itemId -> dataURL | null
    wsCoverLoading: new Set(),
    autoHydratedSessions: new Set(),
    refreshingMeta: false,
    // Subscriptions UI state
    subFilter: { query: "", type: "all", platform: "all", status: "all" },
    selectedIndex: null,
    subSaving: false,
    drawerOpen: false,
    // Library UI state
    libraryQuery: "",
    // Settings UI state
    activeSettingsGroup: "basic_settings",
    settingsDraft: null,
    secretDraft: new Map(),
    clearSecrets: new Set(),
    dirty: false,
    savingSettings: false,
  };

  /* ==================== NETWORK & TOAST ==================== */
  function unwrap(res) {
    if (res && typeof res === "object" && "data" in res && res.data && typeof res.data === "object") {
      return res.data;
    }
    return res;
  }

  async function apiGet(path) {
    if (!bridge) throw new Error("AstrBot Plugin Page Bridge 尚未就绪");
    return unwrap(await bridge.apiGet(path));
  }

  async function apiPost(path, body = {}) {
    if (!bridge) throw new Error("AstrBot Plugin Page Bridge 尚未就绪");
    return unwrap(await bridge.apiPost(path, body));
  }

  function toast(message, type = "info") {
    if (!message) return;
    const stack = byId("toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = String(message);
    stack.append(el);
    window.setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      window.setTimeout(() => el.remove(), 220);
    }, 4200);
  }

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else if (key === "dataset" && typeof value === "object") {
        Object.assign(node.dataset, value);
      } else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === "checked" || key === "disabled" || key === "selected") {
        node[key] = Boolean(value);
      } else {
        node.setAttribute(key, String(value));
      }
    }
    for (const child of children) {
      if (child === null || child === undefined || child === false) continue;
      node.append(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function setChildren(parent, ...children) {
    parent.replaceChildren(...children.filter((c) => c !== null && c !== undefined && c !== false));
  }

  function firstChar(text, fallback = "S") {
    const s = String(text || "").trim();
    return s ? Array.from(s)[0].toUpperCase() : fallback;
  }

  function fmtDateTime(value) {
    if (!value) return "暂无记录";
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(d);
  }

  function fmtCalDate(dateStr) {
    const d = new Date(`${dateStr}T12:00:00`);
    if (Number.isNaN(d.getTime())) return dateStr;
    return new Intl.DateTimeFormat("zh-CN", {
      month: "numeric",
      day: "numeric",
      weekday: "short",
    }).format(d);
  }

  function newBaselineToken() {
    if (window.crypto?.randomUUID) return window.crypto.randomUUID().replaceAll("-", "");
    return `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}`;
  }

  function parseBatchSteamInputs(raw, kind) {
    const tokens = String(raw || "")
      .split(/[\s,，;；\n\r]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const ids = [];
    const invalid = [];
    for (const token of tokens) {
      let id = "";
      if (/^[0-9]{1,12}$/.test(token) && Number(token) > 0) {
        id = token;
      } else {
        try {
          const u = new URL(token);
          const host = u.hostname.toLowerCase();
          if (kind === "game" && (host === "store.steampowered.com" || host === "steampowered.com")) {
            const m = u.pathname.match(/^\/app\/([0-9]{1,12})(?:\/|$)/);
            if (m) id = m[1];
          } else if (kind === "workshop" && (host === "steamcommunity.com" || host === "www.steamcommunity.com")) {
            const p = u.pathname.replace(/\/+$/, "");
            if (p === "/sharedfiles/filedetails" || p === "/workshop/filedetails") {
              const qid = u.searchParams.get("id") || "";
              if (/^[0-9]{1,12}$/.test(qid) && Number(qid) > 0) id = qid;
            }
          }
        } catch (_) {
          // ignore parse error
        }
      }
      if (id) {
        if (!ids.includes(id)) ids.push(id);
      } else {
        invalid.push(token);
      }
    }
    return { ids, invalid };
  }

  /* ==================== COVER LAZY LOADER ==================== */
  async function loadCoverDataUrl(appid) {
    if (state.coverCache.has(appid)) return state.coverCache.get(appid);
    if (state.coverLoading.has(appid)) return null;
    state.coverLoading.add(appid);
    try {
      const data = await apiGet(`/covers/${encodeURIComponent(appid)}`);
      if (data?.base64) {
        const url = `data:${data.content_type || "image/jpeg"};base64,${data.base64}`;
        state.coverCache.set(appid, url);
        return url;
      }
      state.coverCache.set(appid, null);
      return null;
    } catch (_) {
      state.coverCache.set(appid, null);
      return null;
    } finally {
      state.coverLoading.delete(appid);
    }
  }

  function hydrateCover(container, appid, fallbackText) {
    if (!appid) return;
    if (state.coverCache.has(appid)) {
      const cached = state.coverCache.get(appid);
      if (cached) {
        container.replaceChildren(el("img", { src: cached, alt: fallbackText || appid, loading: "lazy" }));
      }
      return;
    }
    loadCoverDataUrl(appid).then((url) => {
      if (url && container.isConnected) {
        container.replaceChildren(el("img", { src: url, alt: fallbackText || appid, loading: "lazy" }));
      }
    });
  }

  async function loadWorkshopCoverDataUrl(itemId) {
    if (state.wsCoverCache.has(itemId)) return state.wsCoverCache.get(itemId);
    if (state.wsCoverLoading.has(itemId)) return null;
    state.wsCoverLoading.add(itemId);
    try {
      const data = await apiGet(`/workshop-covers/${encodeURIComponent(itemId)}`);
      if (data?.base64) {
        const url = `data:${data.content_type || "image/jpeg"};base64,${data.base64}`;
        state.wsCoverCache.set(itemId, url);
        return url;
      }
      state.wsCoverCache.set(itemId, null);
      return null;
    } catch (_) {
      state.wsCoverCache.set(itemId, null);
      return null;
    } finally {
      state.wsCoverLoading.delete(itemId);
    }
  }

  function hydrateWorkshopCover(container, itemId, fallbackText) {
    if (!itemId) return;
    if (state.wsCoverCache.has(itemId)) {
      const cached = state.wsCoverCache.get(itemId);
      if (cached) {
        container.replaceChildren(el("img", { src: cached, alt: fallbackText || itemId, loading: "lazy" }));
      }
      return;
    }
    loadWorkshopCoverDataUrl(itemId).then((url) => {
      if (url && container.isConnected) {
        container.replaceChildren(el("img", { src: url, alt: fallbackText || itemId, loading: "lazy" }));
      }
    });
  }

  /* ==================== NAVIGATION ==================== */
  function setPage(name) {
    const target = PAGE_META[name] ? name : "overview";
    state.page = target;
    for (const key of Object.keys(PAGE_META)) {
      byId(`page-${key}`).classList.toggle("hidden", key !== target);
    }
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.page === target);
    });
    byId("page-title").textContent = PAGE_META[target].title;
    byId("page-subtitle").textContent = PAGE_META[target].subtitle;

    if (target === "subscriptions") renderSubscriptionsPage();
    if (target === "library") renderLibraryPage();
    if (target === "settings") renderSettingsPage();
  }

  /* ==================== DATA LOADING ==================== */
  async function loadAllData(silent = false) {
    try {
      const [dashRes, setRes, gamesRes] = await Promise.all([
        apiGet("/dashboard"),
        apiGet("/settings"),
        apiGet("/games").catch(() => ({ items: [], language: "schinese" })),
      ]);
      state.dashboard = dashRes || null;
      state.workshopMeta = Object.assign(Object.create(null), dashRes?.workshop_meta || {});
      applySettingsResponse(setRes || null);
      applyGamesResponse(gamesRes || { items: [], language: "schinese" });
      renderGlobalStatus();
      renderOverviewPage();
      if (state.page === "subscriptions") renderSubscriptionsPage();
      if (state.page === "library") renderLibraryPage();
      if (state.page === "settings") renderSettingsPage();
    } catch (error) {
      if (!silent) toast(error?.message || "加载插件数据失败", "error");
      byId("status-pill").textContent = "连接失败";
      byId("status-pill").className = "status-pill err";
    }
  }

  function applySettingsResponse(data) {
    if (!data) return;
    state.settings = data;
    state.settingsDraft = structuredClone(data.groups || {});
    state.secretDraft.clear();
    state.clearSecrets.clear();
    setDirty(false);
  }

  function applyGamesResponse(data) {
    state.games = Array.isArray(data?.items) ? data.items : [];
    state.gamesLanguage = data?.language || "schinese";
    const map = Object.create(null);
    for (const item of state.games) {
      if (item?.appid && item?.name) map[item.appid] = item.name;
    }
    state.gameNameMap = map;
    const langInput = document.querySelector('#library-name-form input[name="language"]');
    if (langInput && !langInput.value) langInput.value = state.gamesLanguage;
  }

  function renderGlobalStatus() {
    const d = state.dashboard;
    if (!d) return;
    const pill = byId("status-pill");
    const dot = byId("sidebar-live-dot");
    const txt = byId("sidebar-live-text");
    const badge = byId("nav-session-badge");
    badge.textContent = String(d.session_count || 0);

    if (!d.enabled) {
      pill.textContent = "插件已停用";
      pill.className = "status-pill warn";
      dot.className = "live-dot warn";
      txt.textContent = "插件已停用";
      return;
    }
    const status = d.runtime?.status || "waiting";
    if (status === "running") {
      pill.textContent = "轮询执行中";
      pill.className = "status-pill ok";
      dot.className = "live-dot ok";
      txt.textContent = "轮询执行中";
    } else if (status === "failed") {
      pill.textContent = "最近轮询异常";
      pill.className = "status-pill err";
      dot.className = "live-dot err";
      txt.textContent = "最近轮询异常";
    } else {
      pill.textContent = d.uses_global ? "全局模式运行中" : `分会话运行 · ${d.enabled_session_count}/${d.session_count}`;
      pill.className = "status-pill ok";
      dot.className = "live-dot ok";
      txt.textContent = "运行正常";
    }
  }

  /* ==================== 1. OVERVIEW PAGE ==================== */
  function renderOverviewPage() {
    const d = state.dashboard;
    if (!d) return;

    // Calculate unique games/workshop across enabled sessions or global
    const sessions = sessionModels();
    const activeSessions = sessions.filter((s) => s.enabled);
    const uniqueGames = new Set();
    const uniqueWorkshop = new Set();
    if (d.uses_global) {
      (state.settings?.groups?.game_updates?.values?.steam_appids || []).forEach((id) => uniqueGames.add(id));
      if (d.global?.workshop_enabled) {
        (state.settings?.groups?.workshop_updates?.values?.workshop_item_ids || []).forEach((id) => uniqueWorkshop.add(id));
      }
    } else {
      for (const s of activeSessions) {
        s.games.forEach((id) => uniqueGames.add(id));
        if (d.global?.workshop_enabled) s.workshop.forEach((id) => uniqueWorkshop.add(id));
      }
    }

    const kpiGrid = byId("kpi-grid");
    kpiGrid.replaceChildren(
      kpiCard(
        "运行模式",
        d.enabled ? (d.uses_global ? "全局推送" : "分会话分发") : "已停用",
        d.uses_global ? "未配置独立会话卡片" : "仅向已启用的会话卡片推送",
        d.enabled ? "ok" : "warn"
      ),
      kpiCard(
        "订阅会话",
        `${d.enabled_session_count} / ${d.session_count}`,
        d.session_count ? `${d.session_count - d.enabled_session_count} 个已暂停` : "点击「订阅管理」添加会话",
        "info"
      ),
      kpiCard(
        "活跃监控来源",
        `${uniqueGames.size} 游戏 · ${uniqueWorkshop.size} 工坊`,
        `限免推送：${d.free_games_enabled ? "全局开启" : "全局关闭"}`,
        "info"
      ),
      kpiCard(
        "轮询计划",
        `每 ${Math.round((d.global?.poll_interval_sec || 600) / 60)} 分钟`,
        `起始 ${d.global?.poll_start_time || "06:00"} · 代理 ${d.global?.proxy_mode || "system"}`,
        "info"
      )
    );

    // Runtime card
    const rt = d.runtime || {};
    const statusMap = {
      waiting: ["等待下次轮询", "info"],
      running: ["正在巡检中", "ok"],
      success: ["上次巡检成功", "ok"],
      failed: ["上次巡检失败", "err"],
    };
    const [badgeText, badgeCls] = statusMap[rt.status] || ["未知状态", ""];
    const pollBadge = byId("poll-status-badge");
    pollBadge.textContent = badgeText;
    pollBadge.className = `badge ${badgeCls}`;

    byId("runtime-grid").replaceChildren(
      runtimeBox("上次开始", fmtDateTime(rt.last_started)),
      runtimeBox("上次完成", fmtDateTime(rt.last_finished)),
      runtimeBox("下次计划", fmtDateTime(rt.next_run)),
      runtimeBox("创意工坊监控", d.global?.workshop_enabled ? "已开启" : "已关闭")
    );

    const errBox = byId("runtime-error");
    if (rt.last_error) {
      errBox.textContent = rt.last_error;
      errBox.classList.remove("hidden");
    } else {
      errBox.classList.add("hidden");
    }

    // Active sessions preview
    const ovList = byId("overview-sessions");
    const modeHint = byId("overview-mode-hint");
    if (!sessions.length) {
      modeHint.textContent = "当前使用全局配置，尚未创建分会话订阅";
      ovList.replaceChildren(
        el(
          "div",
          { class: "empty-state", style: "padding: 20px 12px;" },
          el("p", { class: "muted", text: "添加群聊或私聊后，可在这里快速预览每个会话的关注清单。" }),
          el("button", {
            class: "btn btn-primary btn-sm",
            type: "button",
            text: "前往添加会话",
            onClick: () => {
              setPage("subscriptions");
              openAddSessionDialog();
            },
          })
        )
      );
    } else {
      modeHint.textContent = `共 ${sessions.length} 个会话，点击任意项直接管理`;
      const preview = [...sessions]
        .sort((a, b) => Number(b.enabled) - Number(a.enabled) || (a.conversation_type === "group" ? -1 : 1))
        .slice(0, 5);
      ovList.replaceChildren(
        ...preview.map((s) =>
          el(
            "div",
            {
              class: "ov-session-row",
              onClick: () => {
                state.selectedIndex = s.index;
                setPage("subscriptions");
              },
            },
            el(
              "div",
              { class: "ov-session-main" },
              el("span", { class: `live-dot ${!s.valid ? "err" : s.enabled ? "ok" : ""}` }),
              el(
                "div",
                { style: "min-width:0" },
                el("strong", { text: s.displayName }),
                el("small", { text: `${s.conversation_label} · ${s.platform}` })
              )
            ),
            el(
              "div",
              { class: "ov-session-counts" },
              el("span", { class: "tag", text: `${s.games.length} 游戏` }),
              s.workshop.length ? el("span", { class: "tag", text: `${s.workshop.length} 工坊` }) : null
            )
          )
        )
      );
    }

    // 7-day free games calendar
    const cal = Array.isArray(d.calendar) ? d.calendar : [];
    const calGrid = byId("calendar-grid");
    const todayStr = new Date().toISOString().slice(0, 10);
    let totalFree = 0;
    calGrid.replaceChildren(
      ...cal.map((day) => {
        const items = Array.isArray(day.items) ? day.items : [];
        totalFree += items.length;
        const isToday = day.date === todayStr;
        const itemNodes = items.length
          ? items.map((item) =>
              item.url
                ? el("a", {
                    class: "cal-item",
                    href: item.url,
                    target: "_blank",
                    rel: "noopener noreferrer",
                    title: item.title || "Steam 限免活动",
                    text: item.title || "Steam 限免活动",
                  })
                : el("span", { class: "cal-item", text: item.title || "Steam 限免活动" })
            )
          : [el("div", { class: "cal-empty", text: day.observed ? "当日无限免" : "暂无记录" })];

        return el(
          "div",
          { class: `cal-day${isToday ? " today" : ""}` },
          el(
            "div",
            { class: "cal-day-head" },
            el("span", { text: fmtCalDate(day.date) }),
            isToday ? el("span", { class: "badge info", style: "padding:1px 6px;font-size:10px;", text: "今天" }) : null
          ),
          el("div", { class: "cal-items" }, ...itemNodes)
        );
      })
    );
    byId("calendar-badge").textContent = totalFree ? `近 7 天共 ${totalFree} 项` : "近 7 天暂无活动";
  }

  function kpiCard(label, value, sub, tone) {
    return el(
      "div",
      { class: "kpi-card" },
      el("div", { class: "kpi-label" }, el("span", { text: label }), el("span", { class: `live-dot ${tone || ""}` })),
      el("div", { class: "kpi-value", text: value }),
      el("div", { class: "kpi-sub", text: sub })
    );
  }

  function runtimeBox(label, value) {
    return el("div", { class: "runtime-item" }, el("span", { text: label }), el("strong", { text: value }));
  }

  /* ==================== 2. SUBSCRIPTIONS MASTER-DETAIL ==================== */
  function rawSessionEntries() {
    const list = state.settings?.groups?.subscription_settings?.values?.sessions;
    return Array.isArray(list) ? list : [];
  }

  function sessionModels() {
    const summaries = Array.isArray(state.dashboard?.sessions) ? state.dashboard.sessions : [];
    const entries = rawSessionEntries();
    return summaries.map((sum) => {
      const entry = entries[sum.entry_index] || {};
      const games = Array.isArray(entry.steam_appids) ? entry.steam_appids.map(String) : [];
      const workshop = Array.isArray(entry.workshop_item_ids) ? entry.workshop_item_ids.map(String) : [];
      const label = String(sum.label || entry.label || "").trim();
      const groupName = String(sum.group_name || "").trim();
      const fallbackName = `${sum.conversation_label || "会话"} · ${sum.platform || "unknown"}`;
      const displayName = label || groupName || fallbackName;
      const secondaryName = label && groupName && label !== groupName ? groupName : "";
      return {
        index: sum.entry_index,
        entry,
        label,
        groupName,
        displayName,
        secondaryName,
        target: sum.target || "会话标识无效",
        platform: sum.platform || "unknown",
        conversation_type: sum.conversation_type || "other",
        conversation_label: sum.conversation_label || "其他会话",
        enabled: Boolean(sum.enabled),
        valid: Boolean(sum.valid),
        free_games_mode: sum.free_games_mode || entry.free_games_mode || "inherit",
        message_mode: sum.message_mode || entry.message_mode || "inherit",
        games,
        workshop,
      };
    });
  }

  function cloneEntries(entries) {
    return entries.map((e) => ({
      ...e,
      steam_appids: Array.isArray(e?.steam_appids) ? [...e.steam_appids] : [],
      workshop_item_ids: Array.isArray(e?.workshop_item_ids) ? [...e.workshop_item_ids] : [],
    }));
  }

  async function saveSubscriptionEntries(nextEntries, successMsg, nextSelectedIndex = state.selectedIndex) {
    if (state.subSaving) return false;
    if (state.dirty) {
      toast("「插件配置」页有未保存修改，请先保存或放弃后再编辑订阅。", "error");
      return false;
    }
    const revision = state.settings?.revision;
    if (!revision) {
      toast("配置版本尚未就绪，请先刷新页面。", "error");
      return false;
    }
    state.subSaving = true;
    try {
      await apiPost("/settings", {
        revision,
        groups: { subscription_settings: { sessions: nextEntries } },
      });
      state.selectedIndex = nextSelectedIndex;
      await loadAllData(true);
      toast(successMsg, "success");
      return true;
    } catch (error) {
      if (/配置已被其他页面或指令修改/.test(error?.message || "")) {
        await loadAllData(true);
        toast("配置刚刚在其他位置更新，已自动刷新，请核对后再操作。", "error");
      } else {
        toast(error?.message || "保存订阅失败", "error");
      }
      return false;
    } finally {
      state.subSaving = false;
      if (state.page === "subscriptions") renderSubscriptionsPage();
    }
  }

  function setSessionDrawerOpen(open) {
    state.drawerOpen = Boolean(open);
    byId("session-drawer").classList.toggle("hidden", !state.drawerOpen);
    byId("session-drawer-backdrop").classList.toggle("hidden", !state.drawerOpen);
    byId("btn-open-session-drawer")?.setAttribute("aria-expanded", String(state.drawerOpen));
    if (state.drawerOpen) {
      window.setTimeout(() => byId("sub-search")?.focus(), 40);
    }
  }

  function renderSessionTopbar(selected, allSessions) {
    const avatar = byId("switcher-avatar");
    const nameEl = byId("switcher-name");
    const metaEl = byId("switcher-meta");
    const countPill = byId("switcher-count-pill");
    const quickPills = byId("sub-quick-pills");

    const enabledCount = allSessions.filter((s) => s.enabled).length;
    countPill.textContent = allSessions.length ? `${enabledCount}/${allSessions.length} 运行` : "0 会话";

    if (selected) {
      avatar.className = `session-avatar sm${selected.conversation_type === "private" ? " private" : ""}${!selected.enabled ? " paused" : ""}`;
      avatar.textContent = firstChar(selected.displayName, selected.conversation_type === "group" ? "群" : "私");
      nameEl.textContent = selected.displayName;
      metaEl.textContent = `${selected.conversation_label} · ${selected.platform} · ${selected.games.length} 游戏 / ${selected.workshop.length} 工坊`;
    } else {
      avatar.className = "session-avatar sm";
      avatar.textContent = "S";
      nameEl.textContent = allSessions.length ? "选择会话" : "暂无独立会话";
      metaEl.textContent = allSessions.length ? "点击打开会话抽屉筛选或切换" : "当前使用全局配置";
    }

    // Show up to 5 quick-switch pills right on the top bar when there are multiple sessions
    if (allSessions.length > 1) {
      const quickList = allSessions.slice(0, 5);
      setChildren(
        quickPills,
        ...quickList.map((s) =>
          el(
            "button",
            {
              type: "button",
              class: `quick-session-pill${selected && s.index === selected.index ? " active" : ""}`,
              title: s.displayName,
              onClick: () => {
                state.selectedIndex = s.index;
                renderSubscriptionsPage();
              },
            },
            el("span", { class: `live-dot ${!s.valid ? "err" : s.enabled ? "ok" : ""}` }),
            el("span", { text: s.displayName })
          )
        ),
        allSessions.length > 5
          ? el("button", {
              type: "button",
              class: "quick-session-pill",
              text: `+${allSessions.length - 5} 更多…`,
              onClick: () => setSessionDrawerOpen(true),
            })
          : null
      );
    } else {
      quickPills.replaceChildren();
    }
  }

  function renderSubscriptionsPage() {
    const all = sessionModels();
    byId("sub-count-label").textContent = `共 ${all.length} 个会话`;

    // Sync platform dropdown options
    const platformSel = byId("sub-platform-filter");
    const platforms = [...new Set(all.map((s) => s.platform).filter(Boolean))].sort();
    const curPlatform = state.subFilter.platform;
    platformSel.replaceChildren(
      el("option", { value: "all", text: "全部平台" }),
      ...platforms.map((p) => el("option", { value: p, text: p, selected: p === curPlatform }))
    );
    if (curPlatform !== "all" && !platforms.includes(curPlatform)) {
      state.subFilter.platform = "all";
      platformSel.value = "all";
    }

    // Global banner
    const banner = byId("sub-global-banner");
    if (!all.length) {
      banner.textContent = "当前未配置分会话卡片，插件正使用「全局配置」向推送 UMO 列表发送更新。添加任意会话后将切换为分会话独占模式。";
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }

    // Filter sessions
    const q = state.subFilter.query.trim().toLowerCase();
    const filtered = all.filter((s) => {
      if (state.subFilter.type !== "all" && s.conversation_type !== state.subFilter.type) return false;
      if (state.subFilter.platform !== "all" && s.platform !== state.subFilter.platform) return false;
      if (state.subFilter.status === "enabled" && (!s.enabled || !s.valid)) return false;
      if (state.subFilter.status === "paused" && (s.enabled || !s.valid)) return false;
      if (state.subFilter.status === "invalid" && s.valid) return false;
      if (q) {
        const hay = [
          s.displayName,
          s.groupName,
          s.platform,
          s.target,
          ...s.games,
          ...s.games.map((id) => state.gameNameMap[id] || ""),
          ...s.workshop,
          ...s.workshop.map((id) => state.workshopMeta[id]?.title || ""),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    // Ensure valid selection
    let selected = all.find((s) => s.index === state.selectedIndex) || null;
    if (!selected && filtered.length) {
      selected = filtered[0];
      state.selectedIndex = selected.index;
    } else if (!selected && all.length) {
      selected = all[0];
      state.selectedIndex = selected.index;
    }

    renderSessionTopbar(selected, all);

    // Render left master list
    const listEl = byId("sub-session-list");
    if (!filtered.length) {
      listEl.replaceChildren(
        el(
          "div",
          { class: "empty-state", style: "padding: 28px 10px;" },
          el("p", {
            class: "muted",
            text: all.length ? "没有匹配的会话，请调整筛选条件。" : "还没有独立订阅会话。",
          })
        )
      );
    } else {
      listEl.replaceChildren(
        ...filtered.map((s) => {
          const isActive = selected && s.index === selected.index;
          const toggle = el(
            "label",
            {
              class: "switch",
              title: s.enabled ? "点击暂停推送" : "点击恢复推送",
              onClick: (ev) => ev.stopPropagation(),
            },
            el("input", {
              type: "checkbox",
              checked: s.enabled,
              disabled: !s.valid || state.subSaving,
              onChange: (ev) => toggleSessionEnabled(s.index, ev.target.checked),
            }),
            el("span", { class: "switch-track" })
          );

          const typeCls = s.conversation_type === "group" ? "group" : s.conversation_type === "private" ? "private" : "";
          const freeActive = state.dashboard?.free_games_enabled && s.free_games_mode !== "off";
          const avatarCls = `session-avatar${s.conversation_type === "private" ? " private" : ""}${!s.enabled ? " paused" : ""}`;

          return el(
            "div",
            {
              class: `sub-item${isActive ? " active" : ""}`,
              role: "option",
              "aria-selected": String(Boolean(isActive)),
              onClick: () => {
                state.selectedIndex = s.index;
                setSessionDrawerOpen(false);
                renderSubscriptionsPage();
              },
            },
            el(
              "div",
              { class: "sub-item-top" },
              el(
                "div",
                { class: "sub-item-head-left" },
                el(
                  "div",
                  { class: avatarCls },
                  firstChar(s.displayName, s.conversation_type === "group" ? "群" : "私"),
                  el("span", { class: `avatar-dot ${!s.valid ? "err" : s.enabled ? "ok" : ""}` })
                ),
                el(
                  "div",
                  { class: "sub-item-title-col" },
                  el("strong", { text: s.displayName, title: s.displayName }),
                  el("small", {
                    text: s.secondaryName || (s.groupName ? `${s.conversation_label} · ${s.platform}` : `${s.platform} · ${s.target}`),
                  })
                )
              ),
              toggle
            ),
            el(
              "div",
              { class: "sub-item-meta" },
              el("span", { class: `tag ${typeCls}`, text: s.conversation_label }),
              el("span", { class: "tag", text: `${s.games.length} 游戏` }),
              s.workshop.length ? el("span", { class: "tag", text: `${s.workshop.length} 工坊` }) : null,
              freeActive ? el("span", { class: "tag free", text: "限免" }) : null,
              !s.valid ? el("span", { class: "badge err", style: "padding:1px 6px;font-size:10.5px;", text: "格式异常" }) : null
            )
          );
        })
      );
    }

    renderSubscriptionDetail(selected, all);
    if (selected) maybeAutoHydrateSession(selected);
  }

  function maybeAutoHydrateSession(session) {
    const key = `${session.index}:${session.games.join(",")}:${session.workshop.join(",")}:${session.groupName}`;
    if (state.autoHydratedSessions.has(key) || state.refreshingMeta) return;
    const missingGames = session.games.filter((id) => !state.gameNameMap[id] || state.gameNameMap[id].startsWith("AppID "));
    const missingWs = session.workshop.filter(
      (id) => !state.workshopMeta[id]?.title || !state.workshopMeta[id]?.has_cover
    );
    const missingGroup = session.conversation_type === "group" && !session.groupName;
    if (!missingGames.length && !missingWs.length && !missingGroup) return;
    state.autoHydratedSessions.add(key);
    refreshMetadata({
      session_index: session.index,
      appids: missingGames,
      workshop_ids: missingWs,
      refresh_groups: missingGroup,
      refresh_covers: true,
      force: false,
      silent: true,
    });
  }

  async function refreshMetadata(opts = {}) {
    if (state.refreshingMeta) return;
    state.refreshingMeta = true;
    if (!opts.silent) toast(opts.loadingText || "正在重新获取名称与封面…", "info");
    try {
      const payload = {
        force: Boolean(opts.force),
        refresh_covers: opts.refresh_covers !== false,
        refresh_groups: Boolean(opts.refresh_groups),
        refresh_all: Boolean(opts.refresh_all),
      };
      if (typeof opts.session_index === "number") payload.session_index = opts.session_index;
      if (Array.isArray(opts.appids) && opts.appids.length) payload.appids = opts.appids;
      if (Array.isArray(opts.workshop_ids) && opts.workshop_ids.length) payload.workshop_ids = opts.workshop_ids;

      const res = await apiPost("/metadata/refresh", payload);
      if (opts.force && Array.isArray(opts.appids)) {
        opts.appids.forEach((id) => state.coverCache.delete(String(id)));
      } else if (opts.force) {
        state.coverCache.clear();
      }
      if (res?.covers && typeof res.covers === "object") {
        for (const [id, ok] of Object.entries(res.covers)) {
          if (ok) state.coverCache.delete(String(id));
        }
      }
      if (res?.games) {
        for (const [id, name] of Object.entries(res.games)) {
          if (name && !String(name).startsWith("AppID ")) state.gameNameMap[id] = name;
        }
      }
      if (opts.force && Array.isArray(opts.workshop_ids)) {
        opts.workshop_ids.forEach((id) => state.wsCoverCache.delete(String(id)));
      } else if (opts.force) {
        state.wsCoverCache.clear();
      }
      if (res?.workshop) {
        Object.assign(state.workshopMeta, res.workshop);
        for (const [wid, meta] of Object.entries(res.workshop)) {
          if (meta?.has_cover) state.wsCoverCache.delete(String(wid));
        }
      }
      await loadAllData(true);
      if (!opts.silent) toast(opts.successText || "名称与封面已更新", "success");
    } catch (error) {
      if (!opts.silent) toast(error?.message || "获取资料失败", "error");
    } finally {
      state.refreshingMeta = false;
      if (state.page === "subscriptions") renderSubscriptionsPage();
    }
  }

  function renderSubscriptionDetail(session, allSessions) {
    const host = byId("sub-detail");
    if (!session) {
      setChildren(
        host,
        el(
          "div",
          { class: "empty-state" },
          el("h3", { text: allSessions.length ? "选择一个会话开始管理" : "开始配置分会话订阅" }),
          el("p", {
            class: "muted",
            text: allSessions.length
              ? "在左侧列表中点击任意群聊或私聊，即可编辑其关注的游戏、创意工坊与推送样式。"
              : "点击下方按钮添加第一个群聊或私聊 UMO，为其定制独立的 Steam 动态推送。",
          }),
          el("button", {
            class: "btn btn-primary",
            type: "button",
            text: "＋ 添加会话",
            onClick: openAddSessionDialog,
          })
        )
      );
      return;
    }

    const idx = session.index;
    const canWrite = Boolean(session.valid && state.settings?.revision && !state.subSaving);
    const avatarCls = `session-avatar lg${session.conversation_type === "private" ? " private" : ""}${!session.enabled ? " paused" : ""}`;

    // 1. Hero Header with real group name, editable remark & actions
    const labelInput = el("input", {
      type: "text",
      class: "label-input",
      value: session.label,
      maxlength: "80",
      placeholder: session.groupName ? `默认使用群名「${session.groupName}」，可填自定义备注` : "输入自定义备注名称…",
      disabled: !canWrite,
      onBlur: () => {
        const nextVal = labelInput.value.trim();
        if (nextVal !== session.label) updateSessionField(idx, { label: nextVal }, "会话备注已更新");
      },
      onKeydown: (ev) => {
        if (ev.key === "Enter") labelInput.blur();
      },
    });

    const hero = el(
      "div",
      { class: "detail-hero" },
      el(
        "div",
        { class: "detail-hero-top" },
        el(
          "div",
          { class: "detail-identity" },
          el(
            "div",
            { class: avatarCls },
            firstChar(session.displayName, session.conversation_type === "group" ? "群" : "私"),
            el("span", { class: `avatar-dot ${!session.valid ? "err" : session.enabled ? "ok" : ""}` })
          ),
          el(
            "div",
            { class: "detail-title-stack" },
            el(
              "div",
              { class: "detail-primary-name" },
              el("h2", { text: session.displayName }),
              session.secondaryName ? el("span", { class: "badge info", text: `群名：${session.secondaryName}` }) : null
            ),
            el(
              "div",
              { class: "detail-meta-tags" },
              el("span", {
                class: `tag ${session.conversation_type === "group" ? "group" : "private"}`,
                text: session.conversation_label,
              }),
              el("span", { class: "tag", text: session.platform }),
              el("code", { text: session.target, title: "列表已自动隐藏群号与用户 ID" })
            ),
            el("div", { class: "label-edit-row" }, el("span", { text: "备注：" }), labelInput)
          )
        ),
        el(
          "div",
          { class: "detail-right-col" },
          el(
            "div",
            { class: "detail-actions" },
            el(
              "label",
              { class: "switch-pill" },
              el("span", { text: session.enabled ? "推送运行中" : "推送已暂停" }),
              el(
                "span",
                { class: "switch" },
                el("input", {
                  type: "checkbox",
                  checked: session.enabled,
                  disabled: !canWrite,
                  onChange: (ev) => toggleSessionEnabled(idx, ev.target.checked),
                }),
                el("span", { class: "switch-track" })
              )
            ),
            el("button", {
              class: "btn btn-secondary btn-sm",
              type: "button",
              disabled: state.refreshingMeta,
              text: state.refreshingMeta ? "获取中…" : "↻ 刷新名称与封面",
              onClick: () =>
                refreshMetadata({
                  session_index: idx,
                  refresh_groups: true,
                  refresh_covers: true,
                  force: true,
                  loadingText: "正在重新获取群名、游戏封面与工坊标题…",
                  successText: "本会话的群名、游戏与工坊资料已刷新",
                }),
            }),
            allSessions.length > 1
              ? el("button", {
                  class: "btn btn-secondary btn-sm",
                  type: "button",
                  disabled: !canWrite,
                  text: "复制配置",
                  onClick: () => openCloneSessionDialog(session, allSessions),
                })
              : null,
            el("button", {
              class: "btn btn-danger btn-sm",
              type: "button",
              disabled: state.subSaving,
              text: "删除",
              onClick: () => deleteSession(idx, session.displayName),
            })
          ),
          el(
            "div",
            { class: "hero-prefs-inline" },
            el(
              "div",
              { class: "hero-pref-item" },
              el("span", { text: "消息样式" }),
              buildSegmented(
                [
                  { value: "inherit", label: "继承" },
                  { value: "card", label: "图片" },
                  { value: "text", label: "文字" },
                ],
                session.message_mode,
                !canWrite,
                (val) => updateSessionField(idx, { message_mode: val }, "消息样式已更新")
              )
            ),
            el(
              "div",
              { class: "hero-pref-item" },
              el("span", { text: "限免通知" }),
              buildSegmented(
                [
                  { value: "inherit", label: "继承" },
                  { value: "on", label: "开启" },
                  { value: "off", label: "关闭" },
                ],
                session.free_games_mode,
                !canWrite,
                (val) => updateSessionField(idx, { free_games_mode: val }, "限免通知设置已更新")
              )
            )
          )
        )
      )
    );

    const freeWarn =
      !state.dashboard?.free_games_enabled && session.free_games_mode === "on"
        ? el(
            "div",
            { class: "inline-alert warn" },
            el("span", { text: "全局「限时免费领取活动」总开关当前关闭，此会话暂不会收到限免推送。" }),
            el("button", {
              class: "btn btn-secondary btn-sm",
              type: "button",
              text: "去开启",
              onClick: () => {
                state.activeSettingsGroup = "free_games";
                setPage("settings");
              },
            })
          )
        : null;

    // 3. Games Section with smart quick-add + autocomplete + Steam gallery cards
    const gameAddInput = el("input", {
      type: "text",
      placeholder: "输入游戏名搜索，或粘贴一个/多个 AppID 或 Steam 商店链接…",
      disabled: !canWrite,
      autocomplete: "off",
    });
    const suggestBox = el("div", { class: "suggest-dropdown hidden" });

    const refreshSuggest = () => {
      const term = gameAddInput.value.trim().toLowerCase();
      if (!term || term.includes("http") || term.includes(" ") || term.includes(",")) {
        suggestBox.classList.add("hidden");
        return;
      }
      const matches = state.games
        .filter(
          (g) =>
            !session.games.includes(g.appid) &&
            (g.appid.includes(term) || String(g.name || "").toLowerCase().includes(term))
        )
        .slice(0, 6);
      if (!matches.length) {
        suggestBox.classList.add("hidden");
        return;
      }
      setChildren(
        suggestBox,
        ...matches.map((g) =>
          el(
            "button",
            {
              type: "button",
              class: "suggest-item",
              onMouseDown: (ev) => {
                ev.preventDefault();
                gameAddInput.value = "";
                suggestBox.classList.add("hidden");
                addIdsToSession(idx, "steam_appids", [g.appid]);
              },
            },
            el("strong", { text: g.name || `App ${g.appid}` }),
            el("code", { text: g.appid })
          )
        )
      );
      suggestBox.classList.remove("hidden");
    };

    gameAddInput.addEventListener("input", refreshSuggest);
    gameAddInput.addEventListener("blur", () => window.setTimeout(() => suggestBox.classList.add("hidden"), 150));

    const handleAddGames = async (ev) => {
      ev.preventDefault();
      const { ids, invalid } = parseBatchSteamInputs(gameAddInput.value, "game");
      if (invalid.length && !ids.length) {
        toast(`无法识别有效的 Steam AppID 或商店链接：${invalid[0]}`, "error");
        return;
      }
      if (!ids.length) return;
      gameAddInput.value = "";
      suggestBox.classList.add("hidden");
      const ok = await addIdsToSession(idx, "steam_appids", ids);
      if (ok) {
        if (invalid.length) toast(`已忽略 ${invalid.length} 项无效输入`, "info");
        refreshMetadata({
          appids: ids,
          refresh_covers: true,
          force: false,
          loadingText: "正在获取新订阅游戏的名称与封面…",
          successText: "已自动获取游戏名称与封面",
        });
      }
    };

    const gamesGrid = session.games.length
      ? el(
          "div",
          { class: "game-cards-grid" },
          ...session.games.map((appid) => buildGameCard(idx, appid, canWrite))
        )
      : el(
          "div",
          { class: "inline-alert info" },
          el("span", { text: "该会话暂未订阅任何 Steam 游戏。在上方粘贴 AppID 或商店链接即可添加，系统会自动获取名称与封面。" })
        );

    const gamesSection = el(
      "div",
      { class: "resource-block" },
      el(
        "div",
        { class: "resource-head" },
        el("h3", {}, "订阅的 Steam 游戏", el("span", { class: "badge info", text: `${session.games.length} / 100` })),
        el(
          "div",
          { class: "resource-head-actions" },
          session.games.length
            ? el("button", {
                class: "btn btn-ghost btn-sm",
                type: "button",
                disabled: state.refreshingMeta,
                text: "↻ 重拉全部游戏信息",
                onClick: () =>
                  refreshMetadata({
                    appids: session.games,
                    refresh_covers: true,
                    force: true,
                    loadingText: "正在重新获取游戏名称与封面…",
                    successText: "游戏名称与封面已刷新",
                  }),
              })
            : null,
          session.games.length
            ? el("button", {
                class: "btn btn-ghost btn-sm",
                type: "button",
                disabled: !canWrite,
                text: "清空游戏",
                onClick: () => {
                  if (window.confirm(`确定清空「${session.displayName}」的所有游戏订阅？`)) {
                    updateSessionField(idx, { steam_appids: [] }, "已清空该会话的游戏订阅");
                  }
                },
              })
            : null
        )
      ),
      el(
        "form",
        { class: "quick-add-wrap", onSubmit: handleAddGames },
        el(
          "div",
          { class: "quick-add-bar" },
          gameAddInput,
          el("button", { class: "btn btn-primary", type: "submit", disabled: !canWrite, text: "添加游戏" })
        ),
        suggestBox
      ),
      gamesGrid
    );

    // 4. Rich Workshop Section
    const wsInput = el("input", {
      type: "text",
      placeholder: "粘贴一个或多个创意工坊条目 ID 或 Steam 社区详情链接…",
      disabled: !canWrite,
      autocomplete: "off",
    });

    const handleAddWorkshop = async (ev) => {
      ev.preventDefault();
      const { ids, invalid } = parseBatchSteamInputs(wsInput.value, "workshop");
      if (invalid.length && !ids.length) {
        toast(`无法识别有效的创意工坊 ID 或社区链接：${invalid[0]}`, "error");
        return;
      }
      if (!ids.length) return;
      wsInput.value = "";
      const ok = await addIdsToSession(idx, "workshop_item_ids", ids);
      if (ok) {
        if (invalid.length) toast(`已忽略 ${invalid.length} 项无效输入`, "info");
        refreshMetadata({
          workshop_ids: ids,
          refresh_covers: false,
          force: false,
          loadingText: "正在获取新订阅创意工坊的名称…",
          successText: "已自动获取创意工坊名称",
        });
      }
    };

    const wsWarn = !state.dashboard?.global?.workshop_enabled
      ? el(
          "div",
          { class: "inline-alert warn" },
          el("span", { text: "全局「创意工坊订阅监控」总开关当前关闭，开启后才会自动轮询工坊更新。" }),
          el("button", {
            class: "btn btn-secondary btn-sm",
            type: "button",
            text: "去开启",
            onClick: () => {
              state.activeSettingsGroup = "workshop_updates";
              setPage("settings");
            },
          })
        )
      : null;

    const wsList = session.workshop.length
      ? el(
          "div",
          { class: "workshop-grid" },
          ...session.workshop.map((itemId) => buildWorkshopCard(idx, itemId, canWrite))
        )
      : el("p", { class: "muted", text: "暂未订阅创意工坊条目。添加后会自动获取工坊模组名称。" });

    const workshopSection = el(
      "div",
      { class: "resource-block" },
      el(
        "div",
        { class: "resource-head" },
        el("h3", {}, "订阅的创意工坊条目", el("span", { class: "badge", text: `${session.workshop.length} / 100` })),
        el(
          "div",
          { class: "resource-head-actions" },
          session.workshop.length
            ? el("button", {
                class: "btn btn-ghost btn-sm",
                type: "button",
                disabled: state.refreshingMeta,
                text: "↻ 重拉全部工坊名称",
                onClick: () =>
                  refreshMetadata({
                    workshop_ids: session.workshop,
                    refresh_covers: false,
                    force: true,
                    loadingText: "正在重新获取创意工坊标题…",
                    successText: "创意工坊标题已刷新",
                  }),
              })
            : null,
          session.workshop.length
            ? el("button", {
                class: "btn btn-ghost btn-sm",
                type: "button",
                disabled: !canWrite,
                text: "清空工坊",
                onClick: () => {
                  if (window.confirm(`确定清空「${session.displayName}」的所有创意工坊订阅？`)) {
                    updateSessionField(idx, { workshop_item_ids: [] }, "已清空该会话的创意工坊订阅");
                  }
                },
              })
            : null
        )
      ),
      wsWarn,
      el(
        "form",
        { class: "quick-add-bar", onSubmit: handleAddWorkshop },
        wsInput,
        el("button", { class: "btn btn-secondary", type: "submit", disabled: !canWrite, text: "添加工坊" })
      ),
      wsList
    );

    const body = el("div", { class: "detail-body" }, freeWarn, gamesSection, workshopSection);
    setChildren(host, hero, body);
  }

  function buildGameCard(sessionIdx, appid, canWrite) {
    const mapped = state.gameNameMap[appid];
    const name = mapped && !mapped.startsWith("AppID ") ? mapped : `Steam App ${appid}`;
    const coverWrap = el(
      "div",
      { class: "game-cover-wrap" },
      el("div", { class: "game-cover-placeholder" }, el("span", { text: `AppID ${appid}` }))
    );
    hydrateCover(coverWrap, appid, name);

    return el(
      "article",
      { class: "game-card" },
      coverWrap,
      el(
        "div",
        { class: "game-card-body" },
        el("div", { class: "game-info" }, el("strong", { text: name, title: name }), el("span", { text: `AppID ${appid}` })),
        el(
          "div",
          { class: "game-card-actions" },
          el("button", {
            type: "button",
            class: "mini-icon-btn",
            disabled: state.refreshingMeta,
            title: "重新获取游戏名称与封面",
            "aria-label": `刷新 ${appid}`,
            text: "↻",
            onClick: () =>
              refreshMetadata({
                appids: [appid],
                refresh_covers: true,
                force: true,
                loadingText: `正在重新获取 ${appid} 的名称与封面…`,
                successText: `已刷新 ${appid} 的名称与封面`,
              }),
          }),
          el(
            "a",
            {
              class: "mini-icon-btn",
              href: `https://store.steampowered.com/app/${encodeURIComponent(appid)}/`,
              target: "_blank",
              rel: "noopener noreferrer",
              title: "打开 Steam 商店页",
            },
            "↗"
          ),
          el("button", {
            type: "button",
            class: "mini-icon-btn danger",
            disabled: !canWrite,
            title: "移除此游戏",
            "aria-label": `移除 ${name}`,
            text: "×",
            onClick: () => removeIdFromSession(sessionIdx, "steam_appids", appid),
          })
        )
      )
    );
  }

  function buildWorkshopCard(sessionIdx, itemId, canWrite) {
    const meta = state.workshopMeta[itemId] || {};
    const title = meta.title || `创意工坊 #${itemId}`;
    const appId = meta.consumer_app_id || "";
    const appName = appId ? state.gameNameMap[appId] || `AppID ${appId}` : "";
    const subText = appName ? `#${itemId} · ${appName}` : `PublishedFileID #${itemId}`;

    const thumb = el("div", { class: "workshop-thumb", "aria-hidden": "true" }, "🛠");
    hydrateWorkshopCover(thumb, itemId, title);

    return el(
      "article",
      { class: "workshop-card" },
      thumb,
      el("div", { class: "workshop-info" }, el("strong", { text: title, title }), el("small", { text: subText, title: subText })),
      el(
        "div",
        { class: "game-card-actions" },
        el("button", {
          type: "button",
          class: "mini-icon-btn",
          disabled: state.refreshingMeta,
          title: "重新获取创意工坊名称与封面",
          "aria-label": `刷新工坊 ${itemId}`,
          text: "↻",
          onClick: () =>
            refreshMetadata({
              workshop_ids: [itemId],
              refresh_covers: false,
              force: true,
              loadingText: `正在获取工坊 #${itemId} 的标题与封面…`,
              successText: `已刷新工坊 #${itemId} 的标题与封面`,
            }),
        }),
        el(
          "a",
          {
            class: "mini-icon-btn",
            href: `https://steamcommunity.com/sharedfiles/filedetails/?id=${encodeURIComponent(itemId)}`,
            target: "_blank",
            rel: "noopener noreferrer",
            title: "在 Steam 创意工坊中查看",
          },
          "↗"
        ),
        el("button", {
          type: "button",
          class: "mini-icon-btn danger",
          disabled: !canWrite,
          title: "移除此创意工坊条目",
          "aria-label": `移除 ${itemId}`,
          text: "×",
          onClick: () => removeIdFromSession(sessionIdx, "workshop_item_ids", itemId),
        })
      )
    );
  }

  function buildSegmented(options, current, disabled, onSelect) {
    return el(
      "div",
      { class: "segmented" },
      ...options.map((opt) =>
        el("button", {
          type: "button",
          class: `seg-btn${opt.value === current ? " active" : ""}`,
          disabled,
          text: opt.label,
          onClick: () => {
            if (opt.value !== current) onSelect(opt.value);
          },
        })
      )
    );
  }

  async function toggleSessionEnabled(index, enabled) {
    const entries = cloneEntries(rawSessionEntries());
    if (!entries[index]) return;
    const wasEnabled = entries[index].enabled !== false;
    entries[index].enabled = Boolean(enabled);
    if (enabled && !wasEnabled) {
      entries[index].baseline_token = newBaselineToken();
    }
    await saveSubscriptionEntries(entries, enabled ? "已恢复该会话推送" : "已暂停该会话推送", index);
  }

  async function updateSessionField(index, patch, message) {
    const entries = cloneEntries(rawSessionEntries());
    if (!entries[index]) return;
    Object.assign(entries[index], patch);
    await saveSubscriptionEntries(entries, message, index);
  }

  async function addIdsToSession(index, field, newIds) {
    const entries = cloneEntries(rawSessionEntries());
    if (!entries[index]) return false;
    const existing = Array.isArray(entries[index][field]) ? entries[index][field].map(String) : [];
    const added = newIds.filter((id) => !existing.includes(id));
    if (!added.length) {
      toast("所填项目已在当前会话订阅列表中", "info");
      return false;
    }
    entries[index][field] = [...existing, ...added];
    const kindName = field === "steam_appids" ? "游戏" : "创意工坊条目";
    return saveSubscriptionEntries(entries, `已添加 ${added.length} 个${kindName}`, index);
  }

  async function removeIdFromSession(index, field, targetId) {
    const entries = cloneEntries(rawSessionEntries());
    if (!entries[index]) return;
    const existing = Array.isArray(entries[index][field]) ? entries[index][field].map(String) : [];
    entries[index][field] = existing.filter((id) => id !== String(targetId));
    await saveSubscriptionEntries(entries, "已移除订阅项", index);
  }

  async function deleteSession(index, displayName) {
    if (!window.confirm(`确定删除会话「${displayName}」的独立订阅配置？`)) return;
    const entries = cloneEntries(rawSessionEntries());
    entries.splice(index, 1);
    const nextIdx = entries.length ? Math.min(index, entries.length - 1) : null;
    await saveSubscriptionEntries(entries, `已删除会话「${displayName}」`, nextIdx);
  }

  async function resolveAndRefreshNames(appids) {
    try {
      const res = await apiPost("/resolve-names", { appids });
      const names = res?.names || {};
      let updated = false;
      for (const [id, name] of Object.entries(names)) {
        if (name) {
          state.gameNameMap[id] = name;
          updated = true;
        }
      }
      if (updated && state.page === "subscriptions") renderSubscriptionsPage();
    } catch (_) {
      // non-fatal background enhancement
    }
  }

  function openAddSessionDialog() {
    const dialog = byId("dialog-add-session");
    const form = byId("form-add-session");
    form.reset();
    const seed = byId("add-session-seed");
    const sessions = sessionModels();
    seed.replaceChildren(
      el("option", { value: "empty", text: "空白清单（稍后手动添加）" }),
      el("option", { value: "global", text: "复制当前全局游戏与工坊列表" }),
      ...sessions.map((s) => el("option", { value: `clone:${s.index}`, text: `克隆自：${s.displayName}` }))
    );
    dialog.showModal();
  }

  function openCloneSessionDialog(source, allSessions) {
    const dialog = byId("dialog-clone-session");
    byId("clone-source-desc").textContent = `将「${source.displayName}」的订阅同步到另一个会话`;
    const select = byId("clone-target-select");
    const targets = allSessions.filter((s) => s.index !== source.index);
    select.replaceChildren(...targets.map((s) => el("option", { value: String(s.index), text: s.displayName })));
    dialog.dataset.sourceIndex = String(source.index);
    dialog.showModal();
  }

  /* ==================== 3. LIBRARY PAGE ==================== */
  function renderLibraryPage() {
    const q = state.libraryQuery.trim().toLowerCase();
    const filtered = state.games.filter((item) => {
      if (!q) return true;
      return (
        String(item.appid).includes(q) ||
        String(item.name || "").toLowerCase().includes(q) ||
        Object.values(item.manual_names || {}).some((v) => String(v).toLowerCase().includes(q))
      );
    });

    const coverCount = state.games.filter((g) => g.has_cover).length;
    byId("library-stats").textContent = `共 ${state.games.length} 款游戏 · ${coverCount} 张已缓存封面`;

    const grid = byId("library-grid");
    if (!filtered.length) {
      grid.replaceChildren(
        el("div", { class: "empty-state", style: "grid-column: 1 / -1;" }, el("p", { class: "muted", text: "暂无匹配的游戏资料。" }))
      );
      return;
    }

    grid.replaceChildren(
      ...filtered.map((item) => {
        const coverBox = el("div", { class: "lib-cover", text: item.has_cover ? "加载封面中…" : `AppID ${item.appid}` });
        if (item.has_cover) hydrateCover(coverBox, item.appid, item.name);

        const overrides = Object.entries(item.manual_names || {});
        const overrideNodes = overrides.map(([lang, name]) =>
          el(
            "span",
            { class: "override-pill" },
            el("span", { text: `${lang}: ${name}` }),
            el("button", {
              type: "button",
              title: "删除手工覆盖",
              text: "×",
              onClick: () => deleteManualGameName(item.appid, lang),
            })
          )
        );

        return el(
          "article",
          { class: "lib-card" },
          coverBox,
          el(
            "div",
            { class: "lib-body" },
            el(
              "div",
              { class: "lib-title-row" },
              el("strong", { text: item.name || `App ${item.appid}`, title: item.name }),
              el("code", { text: item.appid })
            ),
            overrides.length ? el("div", { class: "lib-overrides" }, ...overrideNodes) : null,
            el(
              "div",
              { class: "lib-actions" },
              el("button", {
                class: "btn btn-secondary btn-sm",
                type: "button",
                text: "编辑名称",
                onClick: () => {
                  const form = byId("library-name-form");
                  form.elements.appid.value = item.appid;
                  form.elements.language.value = state.gamesLanguage;
                  form.elements.name.value = item.name || "";
                  form.elements.name.focus();
                  form.scrollIntoView({ behavior: "smooth", block: "center" });
                },
              }),
              item.has_cover
                ? el("button", {
                    class: "btn btn-ghost btn-sm",
                    type: "button",
                    text: "清除封面",
                    onClick: () => deleteCover(item.appid),
                  })
                : null
            )
          )
        );
      })
    );
  }

  async function deleteManualGameName(appid, language) {
    try {
      await apiPost("/games", { appid, language, delete: true });
      const gamesRes = await apiGet("/games");
      applyGamesResponse(gamesRes);
      renderLibraryPage();
      toast(`已删除 ${appid} (${language}) 的手工名称覆盖`, "success");
    } catch (error) {
      toast(error?.message || "删除失败", "error");
    }
  }

  async function deleteCover(appid) {
    try {
      await apiPost(`/covers/${encodeURIComponent(appid)}/delete`, {});
      state.coverCache.delete(appid);
      const gamesRes = await apiGet("/games");
      applyGamesResponse(gamesRes);
      renderLibraryPage();
      toast(`已清除 ${appid} 的本地封面缓存`, "success");
    } catch (error) {
      toast(error?.message || "清除封面失败", "error");
    }
  }

  /* ==================== 4. SETTINGS PAGE ==================== */
  function setDirty(flag) {
    state.dirty = Boolean(flag);
    byId("unsaved-bar").classList.toggle("hidden", !state.dirty);
  }

  function renderSettingsPage() {
    if (!state.settings || !state.settingsDraft) return;
    const groups = state.settings.groups || {};
    const groupKeys = Object.keys(groups).filter((k) => k !== "subscription_settings");
    if (!groupKeys.includes(state.activeSettingsGroup)) {
      state.activeSettingsGroup = groupKeys[0] || "";
    }

    const tabsEl = byId("settings-tabs");
    tabsEl.replaceChildren(
      ...groupKeys.map((key) =>
        el("button", {
          type: "button",
          class: `settings-tab-btn${key === state.activeSettingsGroup ? " active" : ""}`,
          role: "tab",
          "aria-selected": String(key === state.activeSettingsGroup),
          text: groups[key]?.description || key,
          onClick: () => {
            state.activeSettingsGroup = key;
            renderSettingsPage();
          },
        })
      ),
      el("button", {
        type: "button",
        class: "settings-tab-btn",
        text: "↗ 分会话订阅管理",
        onClick: () => setPage("subscriptions"),
      })
    );

    const panel = byId("settings-panel");
    const groupKey = state.activeSettingsGroup;
    const group = groups[groupKey];
    if (!group) {
      panel.replaceChildren(el("p", { class: "muted", text: "暂无可配置项。" }));
      return;
    }

    const draftValues = state.settingsDraft[groupKey]?.values || {};
    const fields = [];
    for (const [key, schema] of Object.entries(group.items || {})) {
      if (!schema || schema.invisible) continue;
      fields.push(buildSettingRow(groupKey, key, schema, draftValues[key]));
    }

    panel.replaceChildren(
      el(
        "div",
        { class: "card-header" },
        el(
          "div",
          {},
          el("h2", { text: group.description || groupKey }),
          group.hint ? el("p", { class: "muted", text: group.hint }) : null
        )
      ),
      el("div", { class: "settings-fields" }, ...fields)
    );
  }

  function buildSettingRow(groupKey, key, schema, currentValue) {
    const updateVal = (val) => {
      state.settingsDraft[groupKey].values[key] = val;
      setDirty(true);
    };

    let control;
    if (SECRET_KEYS.has(key)) {
      const hasSecret = Boolean(state.settings?.secrets?.[key]);
      const isClearing = state.clearSecrets.has(key);
      const input = el("input", {
        type: "password",
        value: state.secretDraft.get(key) || "",
        placeholder: isClearing
          ? "保存时将清除此凭据"
          : hasSecret
          ? "已保存凭据（留空保持不变，输入新值可覆盖）"
          : "未设置，输入后保存",
        autocomplete: "off",
        onInput: (ev) => {
          const v = ev.target.value;
          state.secretDraft.set(key, v);
          if (v) state.clearSecrets.delete(key);
          setDirty(true);
        },
      });
      const clearBtn = hasSecret
        ? el("button", {
            type: "button",
            class: `btn btn-sm ${isClearing ? "btn-danger" : "btn-secondary"}`,
            text: isClearing ? "将清除（点此撤销）" : "清除已存凭据",
            onClick: () => {
              if (state.clearSecrets.has(key)) {
                state.clearSecrets.delete(key);
              } else {
                state.clearSecrets.add(key);
                state.secretDraft.delete(key);
              }
              setDirty(true);
              renderSettingsPage();
            },
          })
        : null;
      control = el("div", { class: "secret-control" }, el("div", { class: "secret-row" }, input, clearBtn));
    } else if (schema.type === "bool") {
      control = el(
        "label",
        { class: "switch-pill" },
        el(
          "span",
          { class: "switch" },
          el("input", {
            type: "checkbox",
            checked: Boolean(currentValue),
            onChange: (ev) => updateVal(ev.target.checked),
          }),
          el("span", { class: "switch-track" })
        ),
        el("span", { text: currentValue ? "已开启" : "已关闭" })
      );
      const inputEl = control.querySelector("input");
      const labelEl = control.lastChild;
      inputEl.addEventListener("change", () => {
        labelEl.textContent = inputEl.checked ? "已开启" : "已关闭";
      });
    } else if (schema.type === "int") {
      control = el("input", {
        type: "number",
        step: "1",
        value: currentValue ?? schema.default ?? 0,
        onInput: (ev) => {
          const n = Number.parseInt(ev.target.value, 10);
          if (!Number.isNaN(n)) updateVal(n);
        },
      });
    } else if (Array.isArray(schema.options) && schema.options.length) {
      const labels = Array.isArray(schema.labels) ? schema.labels : [];
      control = el(
        "select",
        {
          onChange: (ev) => updateVal(ev.target.value),
        },
        ...schema.options.map((opt, i) =>
          el("option", {
            value: opt,
            text: labels[i] ? `${labels[i]} (${opt})` : opt,
            selected: opt === currentValue,
          })
        )
      );
    } else if (schema.type === "text") {
      control = el("textarea", {
        rows: "5",
        onInput: (ev) => updateVal(ev.target.value),
      });
      control.value = String(currentValue ?? "");
    } else if (schema.type === "list") {
      const arr = Array.isArray(currentValue) ? currentValue : [];
      control = el("textarea", {
        rows: "3",
        placeholder: "每行填写一项（也支持直接粘贴 Steam 链接）",
        onInput: (ev) => {
          const items = ev.target.value
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter(Boolean);
          updateVal(items);
        },
      });
      control.value = arr.join("\n");
    } else {
      control = el("input", {
        type: "text",
        value: String(currentValue ?? ""),
        onInput: (ev) => updateVal(ev.target.value),
      });
    }

    return el(
      "div",
      { class: "setting-row" },
      el(
        "div",
        { class: "setting-meta" },
        el("strong", { text: schema.description || key }),
        schema.hint ? el("p", { text: schema.hint }) : null
      ),
      el("div", {}, control)
    );
  }

  async function saveAllSettings() {
    if (state.savingSettings || !state.settingsDraft) return;
    state.savingSettings = true;
    byId("btn-save-settings").disabled = true;
    try {
      const groupsPayload = {};
      for (const [groupKey, groupObj] of Object.entries(state.settingsDraft)) {
        if (groupKey === "subscription_settings") continue;
        const values = { ...(groupObj?.values || {}) };
        for (const secretKey of SECRET_KEYS) {
          if (secretKey in values) {
            values[secretKey] = state.secretDraft.get(secretKey) || "";
          }
        }
        groupsPayload[groupKey] = values;
      }
      await apiPost("/settings", {
        revision: state.settings?.revision,
        groups: groupsPayload,
        clear_secrets: [...state.clearSecrets],
      });
      await loadAllData(true);
      toast("插件配置已保存", "success");
    } catch (error) {
      if (/配置已被其他页面或指令修改/.test(error?.message || "")) {
        await loadAllData(true);
        toast("配置已被其他页面或指令更新，已重新载入最新配置。", "error");
      } else {
        toast(error?.message || "保存配置失败", "error");
      }
    } finally {
      state.savingSettings = false;
      byId("btn-save-settings").disabled = false;
    }
  }

  /* ==================== EVENT WIRING ==================== */
  function wireEvents() {
    // Sidebar navigation
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => setPage(btn.dataset.page));
    });
    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => setPage(btn.dataset.goto));
    });

    // Sidebar collapse
    byId("sidebar-toggle").addEventListener("click", () => {
      const collapsed = document.body.classList.toggle("sidebar-collapsed");
      byId("sidebar-toggle").setAttribute("aria-expanded", String(!collapsed));
    });

    // Refresh & trigger poll
    byId("btn-refresh-all").addEventListener("click", async () => {
      await loadAllData(false);
      toast("数据已刷新", "info");
    });
    byId("btn-trigger-poll").addEventListener("click", async () => {
      const btn = byId("btn-trigger-poll");
      btn.disabled = true;
      try {
        const res = await apiPost("/poll/trigger", {});
        toast(res?.message || "已触发一次立即轮询", "success");
        window.setTimeout(() => loadAllData(true), 1200);
        window.setTimeout(() => loadAllData(true), 4500);
      } catch (error) {
        toast(error?.message || "触发轮询失败", "error");
      } finally {
        btn.disabled = false;
      }
    });

    // Subscriptions filters
    byId("sub-search").addEventListener("input", (ev) => {
      state.subFilter.query = ev.target.value;
      renderSubscriptionsPage();
    });
    document.querySelectorAll("[data-sub-type]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.subFilter.type = btn.dataset.subType;
        document.querySelectorAll("[data-sub-type]").forEach((b) => b.classList.toggle("active", b === btn));
        renderSubscriptionsPage();
      });
    });
    byId("sub-platform-filter").addEventListener("change", (ev) => {
      state.subFilter.platform = ev.target.value;
      renderSubscriptionsPage();
    });
    byId("sub-status-filter").addEventListener("change", (ev) => {
      state.subFilter.status = ev.target.value;
      renderSubscriptionsPage();
    });
    byId("btn-open-session-drawer").addEventListener("click", () => setSessionDrawerOpen(!state.drawerOpen));
    byId("btn-close-session-drawer").addEventListener("click", () => setSessionDrawerOpen(false));
    byId("session-drawer-backdrop").addEventListener("click", () => setSessionDrawerOpen(false));
    byId("btn-drawer-add-session").addEventListener("click", () => {
      setSessionDrawerOpen(false);
      openAddSessionDialog();
    });
    window.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && state.drawerOpen) setSessionDrawerOpen(false);
    });
    byId("btn-add-session").addEventListener("click", openAddSessionDialog);
    byId("btn-refresh-all-meta").addEventListener("click", () =>
      refreshMetadata({
        refresh_all: true,
        refresh_groups: true,
        refresh_covers: true,
        force: true,
        loadingText: "正在重新获取全部群名、游戏封面与工坊标题…",
        successText: "全部群名、游戏与创意工坊资料已刷新",
      })
    );

    // Modal close buttons
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => btn.closest("dialog")?.close());
    });

    // Add session submit
    byId("form-add-session").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const form = ev.target;
      const umo = String(form.elements.umo.value || "").trim();
      const label = String(form.elements.label.value || "").trim();
      const seedMode = String(form.elements.seed_mode.value || "empty");
      if (umo.split(":").length < 3) {
        toast("请填写 /sid 返回的完整 UMO（包含两处冒号）", "error");
        return;
      }
      const entries = cloneEntries(rawSessionEntries());
      let games = [];
      let workshop = [];
      let freeMode = "inherit";
      let msgMode = "inherit";

      if (seedMode === "global") {
        games = [...(state.settings?.groups?.game_updates?.values?.steam_appids || [])];
        workshop = [...(state.settings?.groups?.workshop_updates?.values?.workshop_item_ids || [])];
      } else if (seedMode.startsWith("clone:")) {
        const srcIdx = Number(seedMode.slice(6));
        const src = entries[srcIdx];
        if (src) {
          games = [...(src.steam_appids || [])];
          workshop = [...(src.workshop_item_ids || [])];
          freeMode = src.free_games_mode || "inherit";
          msgMode = src.message_mode || "inherit";
        }
      }

      entries.push({
        __template_key: "session",
        label,
        umo,
        enabled: true,
        steam_appids: games,
        workshop_item_ids: workshop,
        free_games_mode: freeMode,
        message_mode: msgMode,
        baseline_token: "",
      });
      const ok = await saveSubscriptionEntries(entries, `已添加会话「${label || umo.split(":")[0]}」`, entries.length - 1);
      if (ok) {
        byId("dialog-add-session").close();
        refreshMetadata({
          session_index: entries.length - 1,
          refresh_groups: true,
          refresh_covers: true,
          force: false,
          silent: true,
        });
      }
    });

    // Clone session submit
    byId("form-clone-session").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const dialog = byId("dialog-clone-session");
      const form = ev.target;
      const srcIdx = Number(dialog.dataset.sourceIndex);
      const dstIdx = Number(form.elements.target_index.value);
      const entries = cloneEntries(rawSessionEntries());
      const src = entries[srcIdx];
      const dst = entries[dstIdx];
      if (!src || !dst) return;
      if (form.elements.copy_games.checked) {
        dst.steam_appids = [...new Set([...(dst.steam_appids || []), ...(src.steam_appids || [])])];
      }
      if (form.elements.copy_workshop.checked) {
        dst.workshop_item_ids = [...new Set([...(dst.workshop_item_ids || []), ...(src.workshop_item_ids || [])])];
      }
      if (form.elements.copy_prefs.checked) {
        dst.message_mode = src.message_mode || "inherit";
        dst.free_games_mode = src.free_games_mode || "inherit";
      }
      const ok = await saveSubscriptionEntries(entries, "已复制订阅配置到目标会话", dstIdx);
      if (ok) dialog.close();
    });

    // Library form & search
    byId("library-search").addEventListener("input", (ev) => {
      state.libraryQuery = ev.target.value;
      renderLibraryPage();
    });
    byId("btn-reload-library").addEventListener("click", async () => {
      try {
        const res = await apiGet("/games");
        applyGamesResponse(res);
        renderLibraryPage();
        toast("游戏库已刷新", "info");
      } catch (error) {
        toast(error?.message || "刷新失败", "error");
      }
    });
    byId("library-name-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const form = ev.target;
      const appid = form.elements.appid.value.trim();
      const language = form.elements.language.value.trim();
      const name = form.elements.name.value.trim();
      try {
        await apiPost("/games", { appid, language, name });
        const res = await apiGet("/games");
        applyGamesResponse(res);
        renderLibraryPage();
        form.elements.appid.value = "";
        form.elements.name.value = "";
        toast(`已保存 ${appid} 的自定义名称`, "success");
      } catch (error) {
        toast(error?.message || "保存游戏名称失败", "error");
      }
    });

    // Settings save / discard
    byId("btn-save-settings").addEventListener("click", saveAllSettings);
    byId("btn-discard-settings").addEventListener("click", () => {
      if (!state.settings) return;
      applySettingsResponse(state.settings);
      renderSettingsPage();
      toast("已放弃未保存的更改", "info");
    });
  }

  /* ==================== BOOT ==================== */
  wireEvents();
  loadAllData(false);
})();
