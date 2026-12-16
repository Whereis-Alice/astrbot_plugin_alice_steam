(() => {
  "use strict";

  const api = window.AstrBotPluginView;
  const state = {
    settings: null,
    dashboard: null,
    dirty: false,
    subscriptionFilters: { query: "", platform: "all", type: "all", status: "all" },
    selectedSessionIndex: null,
    subscriptionTab: "games",
    subscriptionSaving: false,
    gameNames: Object.create(null),
    clearSecrets: new Set(),
    secretDraft: new Map(),
  };
  const byId = (id) => document.getElementById(id);

  async function get(path) {
    if (!api) throw new Error("AstrBot Plugin Page Bridge 尚未就绪");
    return api.apiGet(path);
  }

  async function post(path, body) {
    if (!api) throw new Error("AstrBot Plugin Page Bridge 尚未就绪");
    return api.apiPost(path, body);
  }

  function notify(message, type = "info") {
    const node = byId("message");
    node.textContent = message || "";
    node.className = message ? `message ${type}` : "message";
    if (message) window.setTimeout(() => { if (node.textContent === message) node.textContent = ""; }, 6000);
  }

  function escapeText(value) {
    return String(value ?? "");
  }

  function setPage(name) {
    const page = ["home", "subscriptions", "settings"].includes(name) ? name : "home";
    byId("home-page").classList.toggle("hidden", page !== "home");
    byId("subscriptions-page").classList.toggle("hidden", page !== "subscriptions");
    byId("settings-page").classList.toggle("hidden", page !== "settings");
    byId("page-title").textContent = { home: "运行概览", subscriptions: "订阅管理", settings: "插件配置" }[page];
    document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.page === page));
  }

  function setSidebarCollapsed(collapsed) {
    document.body.classList.toggle("sidebar-collapsed", collapsed);
    const button = byId("sidebar-toggle");
    button.setAttribute("aria-expanded", String(!collapsed));
    button.setAttribute("aria-label", collapsed ? "展开侧栏" : "收起侧栏");
    button.title = collapsed ? "展开侧栏" : "收起侧栏";
    button.querySelector(".sidebar-toggle-icon").textContent = collapsed ? "»" : "«";
  }

  async function openSessionEditor(index) {
    if (state.dirty && !window.confirm("当前有未保存的更改。放弃更改并打开订阅设置？")) return;
    await loadSettings();
    setPage("settings");
    const group = document.querySelector('[data-group-key="subscription_settings"]');
    if (group) group.open = true;
    window.setTimeout(() => {
      const card = document.querySelector(`.session-edit-card[data-session-index="${index}"]`);
      card?.scrollIntoView({ behavior: "smooth", block: "center" });
      card?.querySelector("input,textarea,select")?.focus({ preventScroll: true });
    }, 0);
  }

  async function openSubscriptionSettings() {
    if (state.dirty && !window.confirm("当前有未保存的更改。放弃更改并打开订阅设置？")) return;
    await loadSettings();
    setPage("settings");
    const group = document.querySelector('[data-group-key="subscription_settings"]');
    if (group) {
      group.open = true;
      group.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function fmtDate(date) {
    const parsed = new Date(`${date}T12:00:00`);
    return new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", weekday: "short" }).format(parsed);
  }

  function fmtDateTime(value) {
    if (!value) return "暂无记录";
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    }).format(parsed);
  }

  function subscriptionEntries() {
    return state.settings?.groups?.subscription_settings?.values?.sessions || [];
  }

  function copySubscriptionEntries(entries) {
    return entries.map((entry) => ({
      ...entry,
      steam_appids: Array.isArray(entry?.steam_appids) ? [...entry.steam_appids] : [],
      workshop_item_ids: Array.isArray(entry?.workshop_item_ids) ? [...entry.workshop_item_ids] : [],
    }));
  }

  function newBaselineToken() {
    if (window.crypto?.randomUUID) return window.crypto.randomUUID().replaceAll("-", "");
    if (window.crypto?.getRandomValues) {
      const bytes = new Uint8Array(16);
      window.crypto.getRandomValues(bytes);
      return [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
    }
    return `${Date.now()}${Math.random().toString(16).slice(2)}`;
  }

  async function writeSubscriptionEntries(entries, successMessage, selectedIndex = state.selectedSessionIndex) {
    if (state.subscriptionSaving) return false;
    if (state.dirty) {
      notify("插件配置页有未保存的修改。请先保存或放弃这些修改，再管理订阅。", "error");
      return false;
    }
    const revision = state.settings?.revision;
    if (!revision) {
      notify("配置版本尚未载入，请重新打开订阅管理后再试。", "error");
      return false;
    }
    state.subscriptionSaving = true;
    try {
      await post("/settings", {
        revision,
        groups: { subscription_settings: { sessions: entries } },
      });
      state.selectedSessionIndex = selectedIndex;
      state.dirty = false;
      renderSettings(await get("/settings"));
      renderDashboard(await get("/dashboard"));
      notify(successMessage, "success");
      return true;
    } catch (error) {
      if (/配置已被其他页面或指令修改/.test(error.message || "")) {
        try {
          renderSettings(await get("/settings"));
          renderDashboard(await get("/dashboard"));
        } catch (_) { /* Keep the original conflict message visible. */ }
        notify("配置刚刚在其他位置更新，页面已重新载入；请核对后再操作。", "error");
      } else {
        notify(error.message || "订阅保存失败。", "error");
      }
      return false;
    } finally {
      state.subscriptionSaving = false;
      if (state.dashboard) renderSubscriptionManager(state.dashboard);
    }
  }

  function renderSelectedSession(session) {
    const host = byId("selected-session");
    host.replaceChildren();
    if (!session) {
      const empty = document.createElement("div");
      empty.className = "subscription-empty selected-session-empty";
      const heading = document.createElement("strong");
      const copy = document.createElement("p");
      const action = document.createElement("button");
      action.type = "button";
      action.className = "secondary";
      if (!(state.dashboard?.sessions || []).length) {
        heading.textContent = "还没有单独的订阅会话";
        copy.textContent = "当前推送使用全局配置。添加会话后，可以为每个群聊单独管理游戏、工坊和推送方式。";
        action.className = "primary";
        action.textContent = "添加会话";
        action.addEventListener("click", () => byId("add-session-dialog").showModal());
      } else {
        heading.textContent = "没有符合筛选条件的会话";
        copy.textContent = "可清除搜索或切换会话类型，查看其他订阅目标。";
        action.textContent = "显示全部会话";
        action.addEventListener("click", () => {
          state.subscriptionFilters = { query: "", platform: "all", type: "all", status: "all" };
          renderSubscriptionManager(state.dashboard);
        });
      }
      empty.append(heading, copy, action);
      host.append(empty);
      return;
    }

    const entryIndex = session.entry_index;
    const entry = session.entry || {};
    const type = session.conversation_type || "other";
    const typeLabel = { group: "群聊", private: "私聊", other: "其他会话" }[type];
    const canWrite = Boolean(session.valid && state.settings?.revision);
    const card = document.createElement("section");
    card.className = "selected-session-card";
    const header = document.createElement("div");
    header.className = "selected-session-header";
    const identity = document.createElement("div");
    identity.className = "selected-session-identity";
    const icon = document.createElement("span");
    icon.className = `conversation-icon icon-${type}`;
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = type === "group" ? "群" : type === "private" ? "私" : "会";
    const heading = document.createElement("div");
    const title = document.createElement("h3");
    title.textContent = session.label || `${typeLabel}订阅`;
    const subtitle = document.createElement("p");
    subtitle.textContent = `${typeLabel} · ${session.platform || "未知平台"} · ${session.target}`;
    heading.append(title, subtitle);
    identity.append(icon, heading);

    const actions = document.createElement("div");
    actions.className = "selected-session-actions";
    const enabledLabel = document.createElement("label");
    enabledLabel.className = `push-switch${entry.enabled === false ? " is-off" : ""}`;
    const enabledToggle = document.createElement("input");
    enabledToggle.id = "subscription-enabled-toggle";
    enabledToggle.type = "checkbox";
    enabledToggle.checked = entry.enabled !== false;
    enabledToggle.disabled = !canWrite;
    enabledToggle.setAttribute("aria-label", "启用此会话的自动推送");
    const switchVisual = document.createElement("span");
    switchVisual.className = "push-switch-track";
    const switchText = document.createElement("span");
    switchText.textContent = entry.enabled === false ? "推送已暂停" : "推送已启用";
    enabledLabel.append(enabledToggle, switchVisual, switchText);
    enabledToggle.addEventListener("change", () => {
      const next = copySubscriptionEntries(subscriptionEntries());
      const resuming = enabledToggle.checked && next[entryIndex]?.enabled === false;
      next[entryIndex].enabled = enabledToggle.checked;
      if (resuming) next[entryIndex].baseline_token = newBaselineToken();
      writeSubscriptionEntries(next, enabledToggle.checked ? "已恢复此会话的自动推送。" : "已暂停此会话的自动推送。");
    });
    const removeSession = document.createElement("button");
    removeSession.type = "button";
    removeSession.className = "danger-button";
    removeSession.textContent = "删除会话";
    removeSession.disabled = !canWrite;
    removeSession.addEventListener("click", async () => {
      if (!window.confirm(`删除“${session.label || typeLabel}”的订阅规则？此操作不会删除其他会话。`)) return;
      const next = copySubscriptionEntries(subscriptionEntries());
      next.splice(entryIndex, 1);
      await writeSubscriptionEntries(next, "会话订阅已删除。", null);
    });
    actions.append(enabledLabel, removeSession);
    header.append(identity, actions);

    const content = document.createElement("div");
    content.className = "selected-session-content";
    if (!session.valid) {
      const warning = document.createElement("div");
      warning.className = "subscription-edit-warning";
      warning.textContent = "这条规则的配置格式有误，无法安全保存。请先在插件配置中修复。";
      const repair = document.createElement("button");
      repair.type = "button";
      repair.className = "secondary";
      repair.textContent = "打开配置修复";
      repair.addEventListener("click", () => openSubscriptionSettings().catch((error) => notify(error.message, "error")));
      warning.append(repair);
      content.append(warning);
    }

    const preferences = document.createElement("form");
    preferences.className = "session-preferences-form";
    preferences.id = "session-preferences-form";
    const labelField = document.createElement("label");
    labelField.textContent = "会话备注";
    const labelInput = document.createElement("input");
    labelInput.name = "label";
    labelInput.maxLength = 80;
    labelInput.value = entry.label || "";
    labelInput.placeholder = "给这个群聊起个容易认的名字";
    labelInput.disabled = !canWrite;
    labelField.append(labelInput);
    const freeField = document.createElement("label");
    freeField.textContent = "免费游戏通知";
    const freeSelect = document.createElement("select");
    freeSelect.name = "free_games_mode";
    [["inherit", "继承全局"], ["on", "开启"], ["off", "关闭"]].forEach(([value, text]) => freeSelect.add(new Option(text, value)));
    freeSelect.value = entry.free_games_mode || "inherit";
    freeSelect.disabled = !canWrite;
    const freeHint = document.createElement("small");
    freeHint.className = "session-setting-hint";
    freeHint.textContent = "全局开关关闭时，本会话也不会收到免费游戏。";
    freeField.append(freeSelect, freeHint);
    const modeField = document.createElement("label");
    modeField.textContent = "消息格式";
    const modeSelect = document.createElement("select");
    modeSelect.name = "message_mode";
    [["inherit", "继承全局"], ["card", "图片卡片"], ["text", "文字"]].forEach(([value, text]) => modeSelect.add(new Option(text, value)));
    modeSelect.value = entry.message_mode || "inherit";
    modeSelect.disabled = !canWrite;
    modeField.append(modeSelect);
    const savePreferences = document.createElement("button");
    savePreferences.type = "submit";
    savePreferences.className = "secondary";
    savePreferences.textContent = "保存会话设置";
    savePreferences.disabled = !canWrite;
    preferences.append(labelField, freeField, modeField, savePreferences);
    preferences.addEventListener("submit", async (event) => {
      event.preventDefault();
      const next = copySubscriptionEntries(subscriptionEntries());
      next[entryIndex].label = labelInput.value.trim();
      next[entryIndex].free_games_mode = freeSelect.value;
      next[entryIndex].message_mode = modeSelect.value;
      await writeSubscriptionEntries(next, "会话设置已保存。");
    });
    content.append(preferences);

    const section = document.createElement("section");
    section.className = "session-subscriptions";
    const sectionHeader = document.createElement("div");
    sectionHeader.className = "session-subscriptions-heading";
    const sectionCopy = document.createElement("div");
    const sectionTitle = document.createElement("h3");
    sectionTitle.textContent = "订阅内容";
    const sectionHint = document.createElement("p");
    sectionHint.textContent = "直接在这里添加、移除这个会话关注的游戏和创意工坊项目。";
    sectionCopy.append(sectionTitle, sectionHint);
    const tabs = document.createElement("div");
    tabs.className = "subscription-content-tabs";
    [["games", "游戏公告", entry.steam_appids?.length || 0], ["workshop", "创意工坊", entry.workshop_item_ids?.length || 0]].forEach(([key, label, count]) => {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = `subscription-content-tab${state.subscriptionTab === key ? " active" : ""}`;
      tab.setAttribute("aria-pressed", String(state.subscriptionTab === key));
      tab.textContent = `${label} ${count}`;
      tab.addEventListener("click", () => {
        state.subscriptionTab = key;
        renderSelectedSession(session);
      });
      tabs.append(tab);
    });
    sectionHeader.append(sectionCopy, tabs);

    const kind = state.subscriptionTab === "workshop" ? "workshop" : "games";
    const field = kind === "games" ? "steam_appids" : "workshop_item_ids";
    const ids = Array.isArray(entry[field]) ? entry[field] : [];
    const addForm = document.createElement("form");
    addForm.className = "subscription-add-form";
    addForm.id = "subscription-add-form";
    const idInput = document.createElement("input");
    idInput.name = "steam_id";
    idInput.required = true;
    idInput.maxLength = 2048;
    idInput.placeholder = kind === "games" ? "粘贴 AppID 或 Steam 商店链接" : "粘贴项目 ID 或 Steam 社区链接";
    idInput.setAttribute("aria-label", kind === "games" ? "要添加的游戏 AppID 或链接" : "要添加的创意工坊 ID 或链接");
    idInput.disabled = !canWrite;
    const addButton = document.createElement("button");
    addButton.type = "submit";
    addButton.className = "primary";
    addButton.textContent = "添加订阅";
    addButton.disabled = !canWrite;
    addForm.append(idInput, addButton);
    addForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const value = idInput.value.trim();
      if (!value) return;
      const next = copySubscriptionEntries(subscriptionEntries());
      next[entryIndex][field] = [...(next[entryIndex][field] || []), value];
      const saved = await writeSubscriptionEntries(next, kind === "games" ? "游戏已加入此会话。" : "创意工坊项目已加入此会话。");
      if (saved) state.subscriptionTab = kind;
    });

    const list = document.createElement("div");
    list.className = "subscription-entry-list";
    if (!ids.length) {
      const empty = document.createElement("p");
      empty.className = "subscription-list-empty";
      empty.textContent = kind === "games" ? "这个会话还没有订阅游戏。" : "这个会话还没有订阅创意工坊项目。";
      list.append(empty);
    } else {
      ids.forEach((rawId) => {
        const id = String(rawId);
        const row = document.createElement("div");
        row.className = "subscription-entry-row";
        const mark = document.createElement("span");
        mark.className = `entry-mark ${kind === "workshop" ? "workshop" : "game"}`;
        mark.textContent = kind === "games" ? "S" : "W";
        const info = document.createElement("div");
        info.className = "subscription-entry-info";
        const title = document.createElement("strong");
        title.textContent = kind === "games" ? (state.gameNames[id] || `Steam 游戏 ${id}`) : `创意工坊项目 ${id}`;
        const meta = document.createElement("span");
        meta.textContent = kind === "games" ? `AppID ${id}` : `项目 ID ${id}`;
        const link = document.createElement("a");
        link.href = kind === "games"
          ? `https://store.steampowered.com/app/${encodeURIComponent(id)}/`
          : `https://steamcommunity.com/sharedfiles/filedetails/?id=${encodeURIComponent(id)}`;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "查看 Steam ↗";
        info.append(title, meta, link);
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "danger-text-button";
        remove.textContent = "移除";
        remove.disabled = !canWrite;
        remove.addEventListener("click", () => {
          const next = copySubscriptionEntries(subscriptionEntries());
          next[entryIndex][field] = next[entryIndex][field].filter((item) => String(item) !== id);
          writeSubscriptionEntries(next, kind === "games" ? "游戏订阅已移除。" : "创意工坊订阅已移除。");
        });
        row.append(mark, info, remove);
        list.append(row);
      });
    }
    section.append(sectionHeader, addForm, list);
    content.append(section);
    card.append(header, content);
    host.append(card);
  }

  function renderSubscriptionManager(data) {
    if (!data) return;
    const sessions = (data.sessions || []).map((summary, fallbackIndex) => {
      const entryIndex = Number.isInteger(summary.entry_index) ? summary.entry_index : fallbackIndex;
      return { ...summary, entry_index: entryIndex, entry: subscriptionEntries()[entryIndex] || {} };
    });
    const groupCount = sessions.filter(({ conversation_type }) => conversation_type === "group").length;
    const pausedCount = sessions.filter(({ enabled }) => enabled === false).length;
    const invalidCount = sessions.filter(({ valid }) => !valid).length;
    const stats = [
      ["订阅会话", sessions.length, "群聊和其他会话"],
      ["群聊", groupCount, "默认优先显示"],
      ["已暂停", pausedCount, "规则保留，可随时恢复"],
      ["需检查", invalidCount, "配置格式异常"],
    ];
    byId("subscription-stats").replaceChildren(...stats.map(([label, value, hint]) => {
      const item = document.createElement("div");
      item.className = "subscription-stat";
      const title = document.createElement("small");
      title.textContent = label;
      const number = document.createElement("strong");
      number.textContent = String(value);
      const detail = document.createElement("span");
      detail.textContent = hint;
      item.append(title, number, detail);
      return item;
    }));

    const filter = state.subscriptionFilters;
    const platformSelect = byId("subscription-platform");
    const platformNames = [...new Set(sessions.map(({ platform }) => platform || "unknown"))]
      .sort((a, b) => a.localeCompare(b, "zh-CN", { numeric: true }));
    const previousPlatform = filter.platform;
    platformSelect.replaceChildren(new Option("全部平台", "all"));
    platformNames.forEach((platform) => platformSelect.add(new Option(platform === "unknown" ? "未知平台" : platform, platform)));
    filter.platform = platformNames.includes(previousPlatform) ? previousPlatform : "all";
    platformSelect.value = filter.platform;
    byId("subscription-query").value = filter.query;
    document.querySelectorAll("[data-conversation-filter]").forEach((button) => {
      button.classList.toggle("active", button.dataset.conversationFilter === filter.type);
      button.setAttribute("aria-pressed", String(button.dataset.conversationFilter === filter.type));
    });
    byId("subscription-status").value = filter.status;

    const query = filter.query.trim().toLocaleLowerCase();
    const filtered = sessions.filter((session) => {
      const type = session.conversation_type || "other";
      const status = !session.valid ? "invalid" : session.enabled ? "enabled" : "paused";
      const searchable = [session.label, session.platform, session.conversation_label, session.target,
        status === "enabled" ? "已启用 未暂停" : status === "paused" ? "已暂停" : "需检查 配置待检查"]
        .join(" ").toLocaleLowerCase();
      return (!query || searchable.includes(query))
        && (filter.platform === "all" || (session.platform || "unknown") === filter.platform)
        && (filter.type === "all" || type === filter.type)
        && (filter.status === "all" || status === filter.status);
    });
    const typeOrder = { group: 0, private: 1, other: 2 };
    filtered.sort((a, b) => (typeOrder[a.conversation_type] ?? 2) - (typeOrder[b.conversation_type] ?? 2)
      || String(a.platform || "").localeCompare(String(b.platform || ""), "zh-CN", { numeric: true })
      || String(a.label || a.target).localeCompare(String(b.label || b.target), "zh-CN"));
    byId("subscription-result-count").textContent = `匹配 ${filtered.length} / ${sessions.length} 个会话`;
    const select = byId("subscription-session-select");
    select.replaceChildren();
    filtered.forEach((session) => {
      const status = !session.valid ? "需检查" : session.enabled ? "已启用" : "已暂停";
      const title = session.label || `${session.conversation_label || "会话"} · ${session.target}`;
      select.add(new Option(`${title}　·　${session.platform || "未知平台"}　·　${status}`, String(session.entry_index)));
    });
    const selected = filtered.some(({ entry_index }) => entry_index === state.selectedSessionIndex)
      ? filtered.find(({ entry_index }) => entry_index === state.selectedSessionIndex)
      : filtered[0];
    state.selectedSessionIndex = selected ? selected.entry_index : null;
    if (selected) select.value = String(selected.entry_index);
    select.disabled = !filtered.length;
    byId("subscription-session-hint").textContent = filtered.length ? "列表只展示脱敏后的会话标识。" : "没有符合筛选条件的会话。";

    const scope = byId("subscription-scope");
    scope.replaceChildren();
    const scopeCopy = document.createElement("div");
    scopeCopy.className = "subscription-scope-copy";
    const scopeTitle = document.createElement("strong");
    scopeTitle.textContent = data.uses_global ? "当前推送使用全局设置" : "当前推送按会话规则发送";
    const scopeDescription = document.createElement("p");
    scopeDescription.textContent = data.uses_global
      ? "还没有单独的会话规则；添加目标后，可分别管理每个群聊的关注内容。"
      : "配置了会话规则后，推送只发给列表中的目标；每个目标使用自己的订阅清单。";
    scopeCopy.append(scopeTitle, scopeDescription);
    const scopeButton = document.createElement("button");
    scopeButton.type = "button";
    scopeButton.className = "secondary";
    scopeButton.textContent = "全局设置";
    scopeButton.addEventListener("click", () => setPage("settings"));
    scope.append(scopeCopy, scopeButton);
    renderSelectedSession(selected || null);
  }

  function renderDashboard(data) {
    state.dashboard = data;
    const status = data.runtime?.status || "waiting";
    const statusText = { waiting: "等待首次轮询", running: "轮询中", success: "运行中", failed: "最近轮询失败" }[status] || "状态未知";
    byId("status-pill").textContent = data.enabled ? statusText : "插件已停用";
    byId("status-pill").className = `status-pill ${data.enabled ? status : "off"}`;
    byId("hero-caption").textContent = !data.enabled
      ? "插件当前已停用；启用后即可恢复游戏动态监控。"
      : status === "running"
        ? "正在检查订阅源，稍后即可查看最新状态。"
        : status === "failed"
          ? "最近一次巡检遇到问题；请查看插件日志了解详情。"
          : data.runtime?.last_finished
            ? `最近巡检于 ${fmtDateTime(data.runtime.last_finished)} 完成，订阅动态持续跟进中。`
            : "订阅概况、轮询状态与限时免费游戏，一览即知。";
    byId("hero").classList.toggle("is-running", data.enabled && status === "running");
    byId("hero").classList.toggle("is-failed", data.enabled && status === "failed");
    byId("hero").classList.toggle("is-off", !data.enabled);
    byId("hero-mode").textContent = !data.enabled
      ? "监控已暂停"
      : status === "running"
        ? "正在检查订阅内容"
        : status === "failed"
          ? "最近检查遇到问题"
          : "正在监控 Steam 动态";

    const metrics = [
      { title: "游戏订阅", value: data.global.game_count, detail: data.uses_global ? "全局推送使用" : "全局配置清单", code: "01", tone: "blue" },
      { title: "工坊订阅", value: data.global.workshop_count, detail: data.global.workshop_enabled ? "监控已开启" : "监控已关闭", code: "02", tone: "violet" },
      { title: "会话规则", value: data.session_count, detail: `${data.enabled_session_count} 个规则未暂停`, code: "03", tone: "green" },
      { title: "免费活动", value: data.global.free_games_enabled ? "开启" : "关闭", detail: `网络模式 · ${data.global.proxy_mode || "system"}`, code: "04", tone: "orange" },
    ];
    byId("metric-grid").replaceChildren(...metrics.map(({ title, value, detail, code, tone }) => {
      const card = document.createElement("article");
      card.className = `metric-card metric-${tone}`;
      const head = document.createElement("div");
      head.className = "metric-head";
      const label = document.createElement("span");
      label.className = "metric-label";
      label.textContent = title;
      const number = document.createElement("span");
      number.className = "metric-code";
      number.textContent = code;
      head.append(label, number);
      const valueNode = document.createElement("strong");
      valueNode.className = "metric-value";
      valueNode.textContent = String(value);
      const visual = document.createElement("div");
      visual.className = "metric-visual";
      visual.setAttribute("aria-hidden", "true");
      [34, 52, 41, 68, 47, 76, 57, 88, 63, 100].forEach((height, index) => {
        const bar = document.createElement("i");
        bar.style.setProperty("--bar-height", `${height}%`);
        bar.style.opacity = String(0.33 + index * 0.06);
        visual.append(bar);
      });
      const hint = document.createElement("small");
      hint.className = "metric-detail";
      hint.textContent = detail;
      card.append(head, valueNode, visual, hint);
      return card;
    }));

    const sessions = data.sessions || [];
    const groupCount = sessions.filter((session) => session.conversation_type === "group").length;
    byId("overview-subscription-copy").textContent = data.uses_global
      ? "目前没有独立会话规则，自动推送使用插件配置中的全局设置。"
      : `已添加 ${sessions.length} 个会话规则，其中 ${groupCount} 个群聊；可按群聊、平台和状态快速筛选。`;
    renderSubscriptionManager(data);

    const calendar = data.calendar || [];
    const recordedDays = calendar.filter((day) => day.status !== "unknown").length;
    const freeCount = calendar.reduce((total, day) => total + (day.items?.length || 0), 0);
    byId("calendar-notice").textContent = `${data.free_games_enabled ? "仅记录成功查询时观测到的活动" : "免费游戏采集已关闭，已有记录可能不完整"} · 已记录状态 ${recordedDays}/7 天 · 累计 ${freeCount} 项活动记录`;
    byId("calendar").replaceChildren(...calendar.map((day) => {
      const card = document.createElement("article");
      card.className = `day-card ${day.status}`;
      const dayMarker = document.createElement("span");
      dayMarker.className = "day-marker";
      dayMarker.setAttribute("aria-hidden", "true");
      const date = document.createElement("strong");
      date.textContent = fmtDate(day.date);
      const iso = document.createElement("small");
      iso.textContent = day.date;
      const top = document.createElement("div");
      top.className = "day-top";
      top.append(dayMarker, date);
      const count = document.createElement("span");
      count.className = "day-count";
      count.textContent = day.status === "failed" ? "失败" : day.status === "unknown" ? "待采集" : `${day.items?.length || 0} 项`;
      card.append(top, iso, count);
      if (day.status === "failed") {
        const empty = document.createElement("p");
        empty.textContent = "查询失败，无法确认";
        card.append(empty);
      } else if (day.status === "unknown") {
        const empty = document.createElement("p");
        empty.textContent = "暂无记录";
        card.append(empty);
      } else if (!day.items?.length) {
        const empty = document.createElement("p");
        empty.textContent = "当天未发现限时免费游戏";
        card.append(empty);
      } else {
        day.items.slice(0, 3).forEach((item) => {
          const entry = document.createElement("a");
          entry.className = "game-entry";
          entry.textContent = item.title || "未知游戏";
          entry.href = item.url || "#";
          if (item.url) {
            entry.target = "_blank";
            entry.rel = "noopener noreferrer";
          }
          card.append(entry);
        });
        if (day.items.length > 4) {
          const more = document.createElement("small");
          more.textContent = `还有 ${day.items.length - 4} 项`;
          card.append(more);
        }
      }
      return card;
    }));

    const runtime = data.runtime || {};
    const pollingBadge = byId("polling-badge");
    pollingBadge.className = `polling-badge polling-${data.enabled ? status : "off"}`;
    pollingBadge.textContent = !data.enabled
      ? "插件已停用"
      : status === "running"
        ? "巡检进行中"
        : status === "failed"
          ? "最近巡检异常"
          : status === "success"
            ? "自动巡检已运行"
            : "等待首次巡检";
    const values = [
      ["最近开始", fmtDateTime(runtime.last_started), "开始", "started"],
      ["最近结束", fmtDateTime(runtime.last_finished), "完成", "finished"],
      ["下次计划", fmtDateTime(runtime.next_run), "下次检查", "next"],
    ];
    byId("runtime").replaceChildren(...values.map(([label, value, code, key]) => {
      const item = document.createElement("div");
      item.className = `runtime-item runtime-${key}`;
      const marker = document.createElement("span");
      marker.className = "runtime-marker";
      marker.setAttribute("aria-hidden", "true");
      const copy = document.createElement("div");
      copy.className = "runtime-copy";
      const title = document.createElement("small");
      title.textContent = label;
      const text = document.createElement("span");
      text.textContent = value;
      const reference = document.createElement("i");
      reference.textContent = code;
      copy.append(title, text, reference);
      item.append(marker, copy);
      return item;
    }));
    byId("polling-track").className = `polling-track track-${data.enabled ? status : "off"}`;
    byId("polling-track").innerHTML = '<span class="track-line"></span><span class="track-node"></span><span class="track-node"></span><span class="track-node"></span>';
  }

  function inputElement(group, key, field, value, index = null) {
    const wrap = document.createElement("label");
    wrap.className = "field";
    wrap.dataset.group = group;
    wrap.dataset.key = key;
    if (index !== null) wrap.dataset.index = String(index);
    if (field.fieldKey) wrap.dataset.fieldKey = field.fieldKey;
    const title = document.createElement("span");
    title.textContent = field.description || key;
    wrap.append(title);
    let input;
    if (field.type === "bool") {
      input = document.createElement("input");
      input.type = "checkbox";
      input.checked = value === true;
      input.dataset.type = "bool";
      wrap.classList.add("toggle-field");
    } else if (field.options) {
      input = document.createElement("select");
      field.options.forEach((option, optionIndex) => {
        const choice = document.createElement("option");
        choice.value = option;
        const labels = field.labels || [];
        choice.textContent = labels[optionIndex] || option;
        input.append(choice);
      });
      input.value = value ?? field.default ?? "";
    } else if (field.type === "list") {
      input = document.createElement("textarea");
      input.rows = 3;
      input.value = Array.isArray(value) ? value.join("\n") : "";
      input.dataset.type = "list";
      input.placeholder = "每行一项";
    } else if (field.type === "int" || field.type === "float" || field.type === "number") {
      input = document.createElement("input");
      input.type = "number";
      input.value = value ?? field.default ?? 0;
      input.step = field.type === "int" ? "1" : "any";
      input.dataset.type = field.type;
    } else if (field.type === "text" || (field.type === "string" && (key.includes("prompt") || key.includes("template")))) {
      input = document.createElement("textarea");
      input.rows = 5;
      input.value = value ?? field.default ?? "";
    } else {
      input = document.createElement("input");
      input.type = "text";
      input.value = value ?? field.default ?? "";
    }
    if (field.type !== "bool") input.classList.add("control");
    input.addEventListener("input", () => { state.dirty = true; });
    input.addEventListener("change", () => { state.dirty = true; });
    wrap.append(input);
    if (field.hint) {
      const hint = document.createElement("small");
      hint.className = "field-hint";
      hint.textContent = field.hint;
      wrap.append(hint);
    }
    if (field.secret) {
      input.value = "";
      input.placeholder = field.configured ? "已配置；留空保持不变" : "未配置";
      if (state.secretDraft.has(key)) input.placeholder = "已输入；再次输入可替换";
      const clearWrap = document.createElement("span");
      clearWrap.className = "clear-secret";
      const clear = document.createElement("input");
      clear.type = "checkbox";
      clear.dataset.clearSecret = key;
      clear.checked = state.clearSecrets.has(key);
      const label = document.createElement("span");
      label.textContent = "清除已保存的值";
      clearWrap.append(clear, label);
      wrap.append(clearWrap);
    }
    return wrap;
  }

  function updateDraft(payload, mutate) {
    const draft = collectSettings();
    Object.entries(draft.groups).forEach(([groupKey, values]) => {
      payload.groups[groupKey].values = values;
    });
    state.clearSecrets = new Set(draft.clear_secrets);
    const openGroups = new Set([...document.querySelectorAll(".settings-group[open]")].map((group) => group.dataset.groupKey));
    mutate(payload.groups);
    renderSettings(payload);
    document.querySelectorAll(".settings-group").forEach((group) => {
      group.open = openGroups.has(group.dataset.groupKey);
    });
    state.dirty = true;
  }

  function renderSettings(payload) {
    state.settings = payload;
    const host = byId("settings-groups");
    host.replaceChildren();
    Object.entries(payload.groups || {}).forEach(([groupKey, group]) => {
      const section = document.createElement("details");
      section.className = "settings-group";
      section.dataset.groupKey = groupKey;
      section.open = groupKey === "basic_settings";
      const summary = document.createElement("summary");
      summary.textContent = group.description;
      section.append(summary);
      if (group.hint) {
        const hint = document.createElement("p");
        hint.className = "muted";
        hint.textContent = group.hint;
        section.append(hint);
      }
      const fields = document.createElement("div");
      fields.className = "field-grid";
      const collapsedFields = document.createElement("div");
      collapsedFields.className = "field-grid";
      const collapsed = document.createElement("details");
      collapsed.className = "advanced-fields";
      const collapsedTitle = document.createElement("summary");
      collapsedTitle.textContent = "更多选项";
      collapsed.append(collapsedTitle, collapsedFields);
      const values = group.values || {};
      Object.entries(group.items || {}).forEach(([key, field]) => {
        if (field.invisible) return;
        if (field.type === "template_list") {
          const list = document.createElement("div");
          list.className = "session-editor";
          list.dataset.group = groupKey;
          list.dataset.key = key;
          list.dataset.templateList = "true";
          (values[key] || []).forEach((entry, index) => {
            const card = document.createElement("div");
            card.className = "session-edit-card";
            card.dataset.sessionIndex = String(index);
            const title = document.createElement("div");
            title.className = "session-edit-heading";
            title.textContent = `群聊/会话 ${index + 1}`;
            card.append(title);
            const template = field.templates?.session?.items || {};
            Object.entries(template).forEach(([subKey, subField]) => {
              if (!subField.invisible) card.append(inputElement(groupKey, key, { ...subField, fieldKey: subKey }, entry[subKey], index));
            });
            list.append(card);
          });
          const add = document.createElement("button");
          add.type = "button";
          add.className = "secondary add-session";
          add.textContent = "添加群聊/会话";
          add.addEventListener("click", () => {
            updateDraft(payload, (groups) => {
              groups[groupKey].values[key].push({ __template_key: "session", label: "", umo: "", enabled: true, steam_appids: [], workshop_item_ids: [], free_games_mode: "inherit", message_mode: "inherit", baseline_token: "" });
            });
          });
          list.append(add);
          (field.collapsed ? collapsedFields : fields).append(list);
          return;
        }
        const fieldWithSecret = _SECRET_KEY_SET.has(key)
          ? { ...field, secret: true, configured: Boolean(payload.secrets?.[key]) }
          : field;
        (field.collapsed ? collapsedFields : fields).append(inputElement(groupKey, key, fieldWithSecret, values[key]));
      });
      section.append(fields);
      if (collapsedFields.childElementCount) section.append(collapsed);
      host.append(section);
    });
    host.querySelectorAll(".session-edit-card").forEach((card) => {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "danger-button remove-session";
      remove.textContent = "删除会话卡片";
      remove.addEventListener("click", () => {
        const cards = [...host.querySelectorAll(".session-edit-card")];
        const index = cards.indexOf(card);
        updateDraft(payload, (groups) => {
          groups.subscription_settings.values.sessions.splice(index, 1);
        });
      });
      card.append(remove);
    });
    state.dirty = false;
  }

  const _SECRET_KEY_SET = new Set(["steam_web_api_key", "proxy_url"]);

  function collectSettings() {
    const groups = {};
    Object.entries(state.settings.groups).forEach(([group, data]) => {
      groups[group] = structuredClone(data.values || {});
    });
    document.querySelectorAll("#settings-groups .field").forEach((field) => {
      const { group, key, index } = field.dataset;
      if (!group || !key) return;
      const input = field.querySelector("input,textarea,select");
      if (!input) return;
      if (_SECRET_KEY_SET.has(key)) {
        const isCleared = document.querySelector(`[data-clear-secret="${key}"]`)?.checked;
        if (isCleared) {
          state.secretDraft.delete(key);
          groups[group][key] = "";
        } else {
          if (input.value) state.secretDraft.set(key, input.value);
          groups[group][key] = state.secretDraft.get(key) || "";
        }
        return;
      }
      let value;
      const type = input.dataset.type;
      if (type === "bool") value = input.checked;
      else if (type === "list") value = input.value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
      else if (type === "int") value = Number.parseInt(input.value, 10);
      else if (type === "float" || type === "number") value = Number(input.value);
      else value = input.value;
      if (index !== undefined) {
        const listKey = key;
        const entries = groups[group][listKey] || [];
        const actualKey = field.dataset.fieldKey;
        if (actualKey) entries[Number(index)][actualKey] = value;
        groups[group][listKey] = entries;
      } else {
        groups[group][key] = value;
      }
    });
    const clearSecrets = [...document.querySelectorAll("[data-clear-secret]:checked")].map((item) => item.dataset.clearSecret);
    return {
      groups,
      clear_secrets: clearSecrets,
      ...(state.settings?.revision ? { revision: state.settings.revision } : {}),
    };
  }

  async function loadDashboard() {
    try {
      renderDashboard(await get("/dashboard"));
    } catch (error) {
      notify(`主页加载失败：${error.message}`, "error");
      byId("status-pill").textContent = "连接失败";
    }
  }

  async function loadSettings() {
    try {
      state.clearSecrets = new Set();
      state.secretDraft = new Map();
      renderSettings(await get("/settings"));
      if (state.dashboard) renderSubscriptionManager(state.dashboard);
    } catch (error) {
      notify(`配置加载失败（/settings）：${error.message}`, "error");
      return;
    }

    const results = await Promise.allSettled([loadGames(), loadCovers()]);
    results.forEach((result, index) => {
      if (result.status === "rejected") {
        const endpointName = index === 0 ? "游戏名称（/games）" : "封面缓存（/covers）";
        notify(`${endpointName}加载失败：${result.reason.message}`, "error");
      }
    });
  }

  async function saveSettings() {
    try {
      await post("/settings", collectSettings());
      notify("配置已保存。", "success");
      state.dirty = false;
      await Promise.all([loadDashboard(), loadSettings()]);
    } catch (error) {
      notify(`保存失败：${error.message}`, "error");
    }
  }

  async function loadGames() {
    const data = await get("/games");
    state.gameNames = Object.fromEntries((data.items || []).map((game) => [String(game.appid), String(game.name || "")]));
    if (state.dashboard) renderSubscriptionManager(state.dashboard);
    const host = byId("games-list");
    host.replaceChildren();
    (data.items || []).forEach((game) => {
      const row = document.createElement("article");
      row.className = "game-row";
      const title = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = game.name;
      const id = document.createElement("small");
      id.textContent = `AppID ${game.appid}`;
      title.append(name, id);
      const translations = document.createElement("div");
      translations.className = "translations";
      Object.entries(game.manual_names || {}).forEach(([language, value]) => {
        const entry = document.createElement("span");
        entry.className = "translation-chip";
        entry.textContent = `${language}: ${value}`;
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "×";
        remove.title = "移除此语言的手工覆盖";
        remove.addEventListener("click", async () => {
          try {
            await post("/games", { appid: game.appid, language, delete: true });
            await loadGames();
            notify("手工名称覆盖已删除。", "success");
          } catch (error) { notify(error.message, "error"); }
        });
        entry.append(remove);
        translations.append(entry);
      });
      row.append(title, translations);
      host.append(row);
    });
  }

  async function loadCovers() {
    const data = await get("/covers");
    const host = byId("covers-list");
    coverObserver?.disconnect();
    host.replaceChildren();
    if (!data.items?.length) {
      const empty = document.createElement("p");
      empty.className = "muted empty";
      empty.textContent = "尚无缓存封面。";
      host.append(empty);
      return;
    }
    data.items.forEach((cover) => {
      const card = document.createElement("article");
      card.className = "cover-card";
      const image = document.createElement("img");
      image.loading = "lazy";
      image.alt = `AppID ${cover.appid} 的缓存封面`;
      image.dataset.appid = cover.appid;
      image.src = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 460 215'%3E%3Crect width='460' height='215' fill='%230c151d'/%3E%3Cpath d='M214 94h32v27h-32zM223 83h14v11h-14z' fill='%233b5d73'/%3E%3C/svg%3E";
      image.addEventListener("error", () => {
        image.classList.add("image-unavailable");
        image.alt = `AppID ${cover.appid} 的封面暂时无法显示`;
      }, { once: true });
      const meta = document.createElement("div");
      const id = document.createElement("strong");
      id.textContent = `AppID ${cover.appid}`;
      const size = document.createElement("small");
      size.textContent = `${Math.ceil(cover.size / 1024)} KB`;
      meta.append(id, size);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "danger-button";
      remove.textContent = "删除";
      remove.addEventListener("click", async () => {
        if (!window.confirm(`删除 AppID ${cover.appid} 的封面缓存？`)) return;
        try {
          await post(`/covers/${encodeURIComponent(cover.appid)}/delete`, {});
          await loadCovers();
          notify("封面缓存已删除。", "success");
        } catch (error) { notify(error.message, "error"); }
      });
      card.append(image, meta, remove);
      host.append(card);
      if (coverObserver) coverObserver.observe(image);
      else loadCoverImage(image);
    });
  }

  async function loadCoverImage(image) {
    if (image.dataset.loading === "true" || image.dataset.loaded === "true") return;
    image.dataset.loading = "true";
    try {
      const cover = await get(`/covers/${encodeURIComponent(image.dataset.appid)}`);
      if (cover.content_type !== "image/jpeg" || typeof cover.base64 !== "string") {
        throw new Error("封面响应格式无效");
      }
      image.src = `data:${cover.content_type};base64,${cover.base64}`;
      image.dataset.loaded = "true";
    } catch (error) {
      image.classList.add("image-unavailable");
      image.alt = `AppID ${image.dataset.appid} 的封面加载失败`;
      const hint = document.createElement("small");
      hint.className = "cover-load-error";
      hint.textContent = "图片加载失败，可刷新后重试";
      image.closest(".cover-card")?.append(hint);
      image.dataset.loadError = error.message;
    } finally {
      image.dataset.loading = "false";
    }
  }

  const coverObserver = "IntersectionObserver" in window
    ? new IntersectionObserver((entries, observer) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        observer.unobserve(entry.target);
        loadCoverImage(entry.target);
      });
    }, { rootMargin: "160px" })
    : null;

  document.querySelectorAll(".nav-item").forEach((button) => button.addEventListener("click", () => setPage(button.dataset.page)));
  document.querySelectorAll("[data-open-page]").forEach((button) => button.addEventListener("click", () => setPage(button.dataset.openPage)));
  byId("sidebar-toggle").addEventListener("click", () => {
    const collapsed = !document.body.classList.contains("sidebar-collapsed");
    setSidebarCollapsed(collapsed);
    try { window.localStorage.setItem("aliceSteamSidebarCollapsed", collapsed ? "1" : "0"); } catch (_) { /* Storage may be unavailable in embedded views. */ }
  });
  try { setSidebarCollapsed(window.localStorage.getItem("aliceSteamSidebarCollapsed") === "1"); } catch (_) { setSidebarCollapsed(false); }
  byId("subscription-query").addEventListener("input", (event) => {
    state.subscriptionFilters.query = event.currentTarget.value || "";
    if (state.dashboard) renderSubscriptionManager(state.dashboard);
  });
  document.querySelectorAll("[data-conversation-filter]").forEach((button) => button.addEventListener("click", () => {
    state.subscriptionFilters.type = button.dataset.conversationFilter;
    if (state.dashboard) renderSubscriptionManager(state.dashboard);
  }));
  ["subscription-platform", "subscription-status"].forEach((id) => {
    byId(id).addEventListener("change", (event) => {
      const key = id.replace("subscription-", "");
      state.subscriptionFilters[key] = event.currentTarget.value;
      if (state.dashboard) renderSubscriptionManager(state.dashboard);
    });
  });
  byId("subscription-session-select").addEventListener("change", (event) => {
    const index = Number(event.currentTarget.value);
    state.selectedSessionIndex = Number.isInteger(index) ? index : null;
    const summary = (state.dashboard?.sessions || []).find((item, fallbackIndex) =>
      (Number.isInteger(item.entry_index) ? item.entry_index : fallbackIndex) === state.selectedSessionIndex);
    if (summary) renderSelectedSession({ ...summary, entry_index: state.selectedSessionIndex, entry: subscriptionEntries()[state.selectedSessionIndex] || {} });
  });
  byId("add-session").addEventListener("click", () => byId("add-session-dialog").showModal());
  byId("add-session-dialog").querySelectorAll("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => byId("add-session-dialog").close()));
  byId("add-session-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const formNode = event.currentTarget;
    const form = new FormData(formNode);
    const umo = String(form.get("umo") || "").trim();
    if (!umo) return;
    const next = copySubscriptionEntries(subscriptionEntries());
    next.push({
      __template_key: "session",
      label: String(form.get("label") || "").trim(),
      umo,
      enabled: true,
      steam_appids: [],
      workshop_item_ids: [],
      free_games_mode: "inherit",
      message_mode: "inherit",
      baseline_token: "",
    });
    state.subscriptionFilters = { query: "", platform: "all", type: "all", status: "all" };
    const saved = await writeSubscriptionEntries(next, "会话已添加，可以直接管理订阅内容。", next.length - 1);
    if (saved) {
      formNode.reset();
      byId("add-session-dialog").close();
    }
  });
  byId("save-settings").addEventListener("click", saveSettings);
  byId("reload-settings").addEventListener("click", () => {
    if (state.dirty && !window.confirm("放弃未保存的更改并重新载入？")) return;
    loadSettings();
  });
  byId("reload-covers").addEventListener("click", () => loadCovers().catch((error) => notify(error.message, "error")));
  byId("game-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    try {
      await post("/games", {
        appid: form.get("appid"),
        language: form.get("language"),
        name: form.get("name"),
      });
      event.currentTarget.reset();
      await loadGames();
      notify("游戏名称已保存。", "success");
    } catch (error) { notify(error.message, "error"); }
  });
  window.addEventListener("beforeunload", (event) => {
    if (state.dirty) { event.preventDefault(); event.returnValue = ""; }
  });

  if (api?.ready) {
    api.ready().then(() => Promise.all([loadDashboard(), loadSettings()]));
  } else {
    Promise.all([loadDashboard(), loadSettings()]);
  }
})();
