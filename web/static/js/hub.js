// Hub de mapas y navegación dual
(function (window, document) {
  "use strict";

  const STORAGE_KEY_INSTANCE = "ark_active_instance";
  const STORAGE_KEY_VIEW = "ark_view_mode";

  const state = {
    instances: [],
    maps: [],
    clusterId: "ArkCluster",
    activeInstanceId: "main",
    viewMode: "server",
    isSyncingMode: false,
    pollTimer: null
  };

  const U = () => window.ArkUtils;
  const esc = (v) => U().escapeHtml(v);
  const tr = (k, v, fb) => U().t(k, v, fb);
  const notify = (m, t) => U().notify(m, t);

  function getShell() {
    return document.getElementById("app-shell");
  }

  function getHost() {
    return window.location.hostname || "127.0.0.1";
  }

  function findInstance(instanceId) {
    return state.instances.find(function (inst) {
      return inst.id === instanceId;
    }) || null;
  }

  function normalizeStatus(rawStatus) {
    const upper = String(rawStatus || "OFFLINE").toUpperCase();
    if (upper === "RUNNING" || upper === "ONLINE") return "RUNNING";
    if (upper === "STARTING") return "STARTING";
    if (upper === "STOPPING") return "STOPPING";
    return "OFFLINE";
  }

  function statusLabel(status) {
    if (status === "RUNNING") return tr("hub.status_running", null, "En línea");
    if (status === "STARTING") return tr("hub.status_starting", null, "Iniciando");
    if (status === "STOPPING") return tr("hub.status_stopping", null, "Deteniendo");
    return tr("hub.status_offline", null, "Apagado");
  }

  function statusDotClass(status) {
    if (status === "RUNNING") return "running";
    if (status === "STARTING" || status === "STOPPING") return "starting";
    return "offline";
  }

  function updateNavGroupsVisibility(mode) {
    const hubGroup = document.getElementById("nav-hub-group");
    const serverGroup = document.getElementById("nav-server-group");
    const backBtn = document.getElementById("btn-back-to-hub");

    if (hubGroup) {
      hubGroup.setAttribute("aria-hidden", mode === "hub" ? "false" : "true");
    }
    if (serverGroup) {
      serverGroup.setAttribute("aria-hidden", mode === "server" ? "false" : "true");
    }
    if (backBtn) {
      backBtn.style.display = mode === "server" ? "" : "none";
    }
  }

  function updateHeaderAndBannerForInstance(inst) {
    if (!inst) return;

    const mapName = inst.map || inst.world || "TheIsland";
    const serverPort = inst.server_port || inst.game_port || 7777;
    const queryPort = inst.query_port || 27015;
    const rconPort = inst.rcon_port || 27020;

    const topMap = document.getElementById("top-server-map");
    if (topMap) topMap.textContent = mapName;

    const topRcon = document.getElementById("top-server-rcon");
    if (topRcon) topRcon.textContent = ":" + rconPort;

    const topPort = document.getElementById("top-server-port");
    if (topPort) topPort.textContent = serverPort + " (UDP)";

    const mobMap = document.getElementById("banner-mob-map");
    if (mobMap) mobMap.textContent = mapName;

    const singleMapName = document.getElementById("cluster-single-map-name");
    if (singleMapName) singleMapName.textContent = mapName;

    const select = document.getElementById("cluster-server-select");
    if (select && select.value !== inst.id) {
      select.value = inst.id;
    }

    const publicAddr = (inst.public_address || "").trim();
    const displayAddr = publicAddr || (getHost() + ":" + queryPort);

    const connectBox = document.getElementById("header-connect-box");
    if (connectBox) {
      connectBox.setAttribute("data-query-port", String(queryPort));
      connectBox.setAttribute("data-server-port", String(serverPort));
      connectBox.setAttribute("data-public-address", publicAddr);
    }

    const connectAddr = document.getElementById("header-connect-addr");
    if (connectAddr) {
      connectAddr.textContent = displayAddr;
      connectAddr.setAttribute("title", "steam://connect/" + displayAddr);
    }
  }

  function syncInstanceSelectOptions() {
    const select = document.getElementById("cluster-server-select");
    const singleBadge = document.getElementById("cluster-single-badge");
    if (!select) return;

    if (state.instances.length > 1) {
      if (singleBadge) singleBadge.style.display = "none";
      select.style.display = "";
      select.innerHTML = state.instances.map(function (inst) {
        const selected = inst.id === state.activeInstanceId ? " selected" : "";
        const label = inst.name || inst.map || inst.id;
        return '<option value="' + esc(inst.id) + '"' + selected + ">" + esc(label) + "</option>";
      }).join("");
    } else {
      select.style.display = "none";
      if (singleBadge) singleBadge.style.display = "inline-flex";
    }
  }

  function syncSummaryKpis(payload) {
    const instances = state.instances;
    const onlineNodes = instances.filter(function (i) {
      return normalizeStatus(i.status) === "RUNNING";
    }).length;
    const totalPlayers = instances.reduce(function (acc, i) {
      return acc + (Number(i.players_online) || 0);
    }, 0);
    const totalRamGb = instances.reduce(function (acc, i) {
      return acc + (Number(i.ram_gb) || 0);
    }, 0);

    const summaryId = document.getElementById("cluster-summary-id");
    if (summaryId) summaryId.textContent = state.clusterId;

    const summaryNodes = document.getElementById("cluster-summary-nodes");
    if (summaryNodes) summaryNodes.textContent = tr("hub.nodes_val", { online: onlineNodes, total: instances.length }, onlineNodes + " / " + instances.length + " Online");

    const summaryPlayers = document.getElementById("cluster-summary-players");
    if (summaryPlayers) summaryPlayers.textContent = tr("hub.players_val", { count: totalPlayers }, totalPlayers + " online");

    const summaryRam = document.getElementById("cluster-summary-ram");
    if (summaryRam) summaryRam.textContent = totalRamGb.toFixed(2) + " GB";

    if (payload && typeof payload.tributes_count === "number") {
      state.lastTributesCount = payload.tributes_count;
    }
    if (typeof state.lastTributesCount === "number") {
      const summaryTributes = document.getElementById("cluster-summary-tributes");
      if (summaryTributes) summaryTributes.textContent = tr("hub.kpi_items", { count: state.lastTributesCount }, state.lastTributesCount + " elementos");
    }

    const updatedEl = document.getElementById("hub-last-updated");
    if (updatedEl) {
      const timeStr = (payload && payload._updatedAt) || new Date().toLocaleTimeString();
      state.lastUpdatedTime = timeStr;
      updatedEl.textContent = tr("hub.updated_at", { time: timeStr }, "Actualizado: " + timeStr);
    }
  }

  function renderHubCards() {
    const grid = document.getElementById("cluster-instances-grid");
    if (!grid) return;

    if (!state.instances.length) {
      grid.innerHTML =
        '<div style="text-align: center; padding: 32px; color: var(--text-dim); grid-column: 1 / -1;">' +
        esc(tr("hub.empty_cards", null, "No hay mapas registrados en el clúster. Pulsa Nuevo Mapa para añadir el primero.")) +
        "</div>";
      return;
    }

    const host = getHost();
    grid.innerHTML = state.instances.map(function (inst) {
      const status = normalizeStatus(inst.status);
      const isRunning = status === "RUNNING";
      const isActive = inst.id === state.activeInstanceId;
      const mapName = inst.map || inst.world || "TheIsland";
      const displayName = inst.name || mapName;
      const serverPort = inst.server_port || inst.game_port || 7777;
      const queryPort = inst.query_port || 27015;
      const rconPort = inst.rcon_port || 27020;
      const maxPlayers = inst.max_players || 20;
      const playersOnline = Number(inst.players_online) || 0;
      const ramGb = Number(inst.ram_gb) || 0;
      const publicAddr = (inst.public_address || "").trim();
      const connectStr = publicAddr || (host + ":" + queryPort);
      const safeId = esc(inst.id);
      const safeName = esc(displayName);
      const safeMap = esc(mapName);
      const primaryBadge = "";
      const activeBorder = isActive ? " border-color: rgba(60, 163, 116, 0.55);" : "";

      const powerButtons = isRunning
        ? '<button type="button" class="btn btn-outline" data-hub-action="stop" data-instance-id="' + safeId + '" style="padding: 6px 10px; font-size: 0.78rem; color: var(--status-offline); border-color: rgba(248, 81, 73, 0.4);">' + esc(tr("btn.stop", null, "Detener")) + "</button>" +
          '<button type="button" class="btn btn-secondary" data-hub-action="restart" data-instance-id="' + safeId + '" style="padding: 6px 10px; font-size: 0.78rem;">' + esc(tr("btn.restart", null, "Reiniciar")) + "</button>"
        : '<button type="button" class="btn btn-primary" data-hub-action="start" data-instance-id="' + safeId + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("btn.start", null, "Iniciar")) + "</button>";

      const deleteButton =
        '<button type="button" class="action-icon-btn" data-hub-action="delete" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" title="' + esc(tr("hub.delete_node_title", null, "Eliminar nodo del clúster")) + '" aria-label="' + esc(tr("hub.delete_node_aria", { name: displayName }, "Eliminar " + displayName)) + '">✕</button>';

      return (
        '<article class="hub-server-card" data-instance-card="' + safeId + '" style="' + activeBorder + '">' +
          '<div class="hub-card-top">' +
            '<div style="display: flex; align-items: center; gap: 9px; min-width: 0;">' +
              '<span class="hub-status-dot ' + statusDotClass(status) + '" title="' + esc(statusLabel(status)) + '"></span>' +
              '<div style="min-width: 0;">' +
                '<h4 class="hub-card-title" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">' + safeName + "</h4>" +
                '<div class="hub-card-sub">' + safeMap + " · " + esc(statusLabel(status)) + "</div>" +
              "</div>" +
            "</div>" +
            '<div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">' +
              primaryBadge +
              deleteButton +
            "</div>" +
          "</div>" +

          '<div class="hub-card-addr" style="display: flex; align-items: center; justify-content: space-between; gap: 8px;">' +
            '<span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">' + esc(connectStr) + "</span>" +
            '<button type="button" class="btn btn-outline" data-hub-action="copy" data-query-port="' + esc(queryPort) + '" data-public-address="' + esc(publicAddr) + '" style="padding: 2px 7px; font-size: 0.68rem;">' + esc(tr("btn.copy", null, "Copiar")) + "</button>" +
          "</div>" +

          '<div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; font-size: 0.76rem; color: var(--text-muted);">' +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_players", null, "Jugadores")) + "</div>" +
              '<div style="font-weight: 700; color: var(--text-main); margin-top: 2px;">' + playersOnline + " / " + esc(maxPlayers) + "</div>" +
            "</div>" +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_ram", null, "RAM")) + "</div>" +
              '<div style="font-weight: 700; color: var(--text-main); margin-top: 2px;">' + ramGb.toFixed(2) + " GB</div>" +
            "</div>" +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_ports", null, "Puertos")) + "</div>" +
              '<div style="font-weight: 700; color: var(--accent-info); font-family: var(--font-mono); margin-top: 2px;">' + esc(serverPort) + "/" + esc(rconPort) + "</div>" +
            "</div>" +
          "</div>" +

          '<div class="hub-card-actions">' +
            powerButtons +
            '<button type="button" class="btn btn-secondary" data-hub-action="open" data-instance-id="' + safeId + '" style="margin-left: auto; padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("hub.open_panel", null, "Abrir Panel →")) + "</button>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  async function loadHubCards(silent) {
    try {
      const res = await fetch("/api/cluster/instances", { cache: "no-store" });
      if (!res.ok) {
        if (!silent) notify("No se pudo cargar la lista de mapas (" + res.status + ").", "error");
        return state.instances;
      }
      const data = await res.json();
      state.instances = Array.isArray(data.instances) ? data.instances : [];
      state.maps = Array.isArray(data.maps) ? data.maps : [];
      if (data.cluster_id) state.clusterId = data.cluster_id;

      // Sincronizar variable global clusterData usada por app.js
      window.clusterData = data;

      if (!state.instances.length) {
        state.activeInstanceId = "";
        if (state.viewMode === "server") {
          enterHubView();
        }
      } else if (!findInstance(state.activeInstanceId)) {
        state.activeInstanceId = state.instances[0].id;
      }

      syncInstanceSelectOptions();
      syncSummaryKpis(data);
      renderHubCards();

      const activeInst = findInstance(state.activeInstanceId);
      if (activeInst) updateHeaderAndBannerForInstance(activeInst);

      return state.instances;
    } catch (err) {
      if (!silent) notify("Error de red al cargar el Hub de mapas.", "error");
      return state.instances;
    }
  }

  async function runInstanceAction(instanceId, action) {
    if (!instanceId) return;
    try {
      const res = await fetch("/api/cluster/instances/" + encodeURIComponent(instanceId) + "/" + action, {
        method: "POST"
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.error || ("No se pudo ejecutar '" + action + "' en " + instanceId), "error");
      } else {
        const label = action === "start" ? "Iniciando" : action === "stop" ? "Deteniendo" : "Reiniciando";
        notify(label + " mapa " + instanceId + "...", "success");
      }
      await loadHubCards(true);
    } catch (err) {
      notify("Error al comunicarse con el servidor para '" + action + "'.", "error");
    }
  }

  async function deleteInstanceFromHub(instanceId, instanceName) {
    if (!instanceId) return;
    const confirmed = await U().askConfirm({
      message: '¿Seguro que deseas eliminar el nodo "' + (instanceName || instanceId) + '" del clúster?'
    });
    if (!confirmed) return;

    try {
      const res = await fetch("/api/cluster/instances/" + encodeURIComponent(instanceId), {
        method: "DELETE"
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.error || "No se pudo eliminar el nodo.", "error");
        return;
      }
      notify("Nodo " + instanceId + " eliminado del clúster.", "success");
      if (state.activeInstanceId === instanceId) {
        state.activeInstanceId = "main";
      }
      await loadHubCards(true);
    } catch (err) {
      notify("Error de red al eliminar el nodo.", "error");
    }
  }

  function enterHubView() {
    const shell = getShell();
    state.viewMode = "hub";
    try {
      localStorage.setItem(STORAGE_KEY_VIEW, "hub");
    } catch (e) {}

    if (shell) {
      shell.setAttribute("data-view-mode", "hub");
    }
    updateNavGroupsVisibility("hub");

    if (window.ArkShell && typeof window.ArkShell.setViewMode === "function" && !state.isSyncingMode) {
      state.isSyncingMode = true;
      try {
        window.ArkShell.setViewMode("hub");
      } finally {
        state.isSyncingMode = false;
      }
    }

    loadHubCards(true);
  }

  function enterServerView(instanceId) {
    const shell = getShell();
    const targetId = instanceId || state.activeInstanceId || (shell && shell.getAttribute("data-active-instance")) || "main";
    state.activeInstanceId = targetId;
    state.viewMode = "server";

    try {
      localStorage.setItem(STORAGE_KEY_INSTANCE, targetId);
      localStorage.setItem(STORAGE_KEY_VIEW, "server");
    } catch (e) {}

    if (shell) {
      shell.setAttribute("data-active-instance", targetId);
      shell.setAttribute("data-view-mode", "server");
    }
    updateNavGroupsVisibility("server");

    const inst = findInstance(targetId);
    if (inst) {
      updateHeaderAndBannerForInstance(inst);
    } else {
      const select = document.getElementById("cluster-server-select");
      if (select) select.value = targetId;
    }

    if (typeof window.onSwitchClusterServer === "function") {
      window.onSwitchClusterServer(targetId);
    }

    if (window.ArkShell && typeof window.ArkShell.setViewMode === "function" && !state.isSyncingMode) {
      state.isSyncingMode = true;
      try {
        window.ArkShell.setViewMode("server");
      } finally {
        state.isSyncingMode = false;
      }
    }
  }

  function copySteamConnectLink(portOverride, publicAddrOverride) {
    const connectBox = document.getElementById("header-connect-box");
    const activeInst = findInstance(state.activeInstanceId);
    const pubAddr =
      (publicAddrOverride && String(publicAddrOverride).trim()) ||
      (activeInst && activeInst.public_address && String(activeInst.public_address).trim()) ||
      (connectBox && (connectBox.getAttribute("data-public-address") || "").trim()) ||
      "";
    const qPort =
      portOverride ||
      (activeInst && activeInst.query_port) ||
      (connectBox && connectBox.getAttribute("data-query-port")) ||
      "27015";
    const link = pubAddr
      ? (/^steam:\/\//i.test(pubAddr) ? pubAddr : "steam://connect/" + pubAddr)
      : "steam://connect/" + getHost() + ":" + qPort;

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(link).then(function () {
        notify("Enlace copiado: " + link, "success");
      }).catch(function () {
        notify("Enlace listo: " + link, "info");
      });
    } else if (window.ArkShell && typeof window.ArkShell.copyConnectLink === "function") {
      window.ArkShell.copyConnectLink();
      notify("Enlace copiado: " + link, "success");
    } else {
      notify("Enlace: " + link, "info");
    }
    return link;
  }

  function bindGridEvents() {
    const grid = document.getElementById("cluster-instances-grid");
    if (!grid || grid.dataset.hubBound === "1") return;
    grid.dataset.hubBound = "1";

    grid.addEventListener("click", function (ev) {
      const btn = ev.target.closest("[data-hub-action]");
      if (!btn) return;
      const action = btn.getAttribute("data-hub-action");
      const instId = btn.getAttribute("data-instance-id");

      if (action === "open") {
        enterServerView(instId);
      } else if (action === "start" || action === "stop" || action === "restart") {
        runInstanceAction(instId, action);
      } else if (action === "delete") {
        deleteInstanceFromHub(instId, btn.getAttribute("data-instance-name"));
      } else if (action === "copy") {
        copySteamConnectLink(btn.getAttribute("data-query-port"), btn.getAttribute("data-public-address"));
      }
    });
  }

  function hydrateInitialState() {
    const shell = getShell();
    if (shell) {
      state.activeInstanceId = shell.getAttribute("data-active-instance") || "";
      state.viewMode = shell.getAttribute("data-view-mode") || "hub";
    }

    const savedInstance = (function () {
      try { return localStorage.getItem(STORAGE_KEY_INSTANCE); } catch (e) { return null; }
    })();
    if (savedInstance) {
      state.activeInstanceId = savedInstance;
      if (shell) shell.setAttribute("data-active-instance", savedInstance);
    }

    updateNavGroupsVisibility(state.viewMode);
  }

  function initHub() {
    hydrateInitialState();
    bindGridEvents();

    const backBtn = document.getElementById("btn-back-to-hub");
    if (backBtn && backBtn.dataset.hubBound !== "1") {
      backBtn.dataset.hubBound = "1";
      backBtn.addEventListener("click", function (ev) {
        ev.preventDefault();
        enterHubView();
      });
    }

    const select = document.getElementById("cluster-server-select");
    if (select && select.dataset.hubBound !== "1") {
      select.dataset.hubBound = "1";
      select.addEventListener("change", function () {
        if (this.value) enterServerView(this.value);
      });
    }

    window.addEventListener("ark:view-mode-change", function (ev) {
      const nextMode = (ev && ev.detail && ev.detail.mode === "hub") ? "hub" : "server";
      state.viewMode = nextMode;
      updateNavGroupsVisibility(nextMode);
      if (nextMode === "hub") {
        loadHubCards(true);
      }
    });

    window.addEventListener("ark:language_changed", function () {
      syncSummaryKpis(state.lastUpdatedTime ? { _updatedAt: state.lastUpdatedTime } : null);
      renderHubCards();
    });

    // Cuando app.js está presente, app.js coordina la carga inicial única de /api/cluster/instances
    if (!window.App) {
      loadHubCards(true);
    }
  }

  // API global expuesta
  window.enterHubView = enterHubView;
  window.enterServerView = enterServerView;
  window.copySteamConnectLink = copySteamConnectLink;
  window.ArkHub = {
    init: initHub,
    loadHubCards: loadHubCards,
    enterHubView: enterHubView,
    enterServerView: enterServerView,
    copySteamConnectLink: copySteamConnectLink,
    startInstance: function (id) { return runInstanceAction(id, "start"); },
    stopInstance: function (id) { return runInstanceAction(id, "stop"); },
    restartInstance: function (id) { return runInstanceAction(id, "restart"); },
    deleteInstance: deleteInstanceFromHub,
    getActiveInstanceId: function () { return state.activeInstanceId; },
    getInstances: function () { return state.instances.slice(); },
    setInstancesForTest: function (list) { state.instances = Array.isArray(list) ? list : []; },
    rerenderFromState: function () {
      syncSummaryKpis(state.lastUpdatedTime ? { _updatedAt: state.lastUpdatedTime } : null);
      renderHubCards();
    }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initHub);
  } else {
    initHub();
  }
})(window, document);
