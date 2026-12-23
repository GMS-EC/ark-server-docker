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
    searchQuery: "",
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
    if (summaryNodes) summaryNodes.textContent = tr("hub.nodes_val_compact", { total: instances.length, online: onlineNodes }, instances.length + " (" + onlineNodes + " online)");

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
    refreshHubGlobalMetrics();
  }

  function fmtNetRate(bps) {
    const v = Number(bps) || 0;
    if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + " MB/s";
    if (v >= 1024) return (v / 1024).toFixed(1) + " KB/s";
    return v.toFixed(0) + " B/s";
  }

  async function refreshHubGlobalMetrics() {
    if (typeof window.fetch !== "function") return;
    try {
      const res = await window.fetch("/api/metrics/global", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) return;
      const data = await res.json();
      const cur = data.current || {};
      const net = data.network || {};
      const ramEl = document.getElementById("hub-kpi-ram");
      if (ramEl) {
        const ramUsed = Number(cur.app_ram_gb !== undefined ? cur.app_ram_gb : cur.ark_ram_gb) || 0;
        const ramTotal = Number(cur.ram_total_gb) || 0;
        ramEl.textContent = ramUsed.toFixed(2) + " / " + ramTotal + " GB";
      }
      const cpuEl = document.getElementById("hub-kpi-cpu");
      if (cpuEl) {
        const cpuPct = Number(cur.app_cpu_percent !== undefined ? cur.app_cpu_percent : cur.cpu_percent) || 0;
        const cores = cur.cpu_limit_cores || cur.num_cores || "-";
        cpuEl.textContent = cores + " vCPU (" + cpuPct.toFixed(1) + "%)";
      }
      const diskEl = document.getElementById("hub-kpi-disk");
      if (diskEl) {
        const diskUsed = Number(cur.app_disk_used_gb) || 0;
        const diskQuota = Number(cur.disk_quota_gb) || 0;
        diskEl.textContent = diskQuota > 0
          ? diskUsed.toFixed(2) + " / " + diskQuota.toFixed(1) + " GB"
          : diskUsed.toFixed(2) + " GB";
      }
      const netEl = document.getElementById("hub-kpi-net");
      if (netEl) {
        netEl.textContent = "↓ " + fmtNetRate(net.rx_bps) + " · ↑ " + fmtNetRate(net.tx_bps);
      }
    } catch (_) {}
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

    const q = (state.searchQuery || "").trim().toLowerCase();
    const visibleInstances = q
      ? state.instances.filter(function (inst) {
          const hay = [inst.name, inst.map, inst.world, inst.id, inst.public_address, inst.public_game_address].join(" ").toLowerCase();
          return hay.indexOf(q) !== -1;
        })
      : state.instances;

    if (!visibleInstances.length) {
      grid.innerHTML =
        '<div style="text-align: center; padding: 32px; color: var(--text-dim); grid-column: 1 / -1;">' +
        esc(tr("hub.empty_search", null, "No se encontraron servidores con ese filtro.")) +
        "</div>";
      return;
    }

    const host = getHost();
    grid.innerHTML = visibleInstances.map(function (inst) {
      const status = normalizeStatus(inst.status);
      const isRunning = status === "RUNNING";
      const isStarting = status === "STARTING";
      const isStopping = status === "STOPPING";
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
      const publicGameAddr = (inst.public_game_address || "").trim();
      const connectStr = publicAddr || (host + ":" + queryPort);
      const safeId = esc(inst.id);
      const safeName = esc(displayName);
      const safeMap = esc(mapName);
      const primaryBadge = "";
      const activeBorder = isActive ? " border-color: rgba(60, 163, 116, 0.55);" : "";

      const powerButtons = isStopping
        ? '<button type="button" class="btn btn-outline" disabled style="padding: 6px 10px; font-size: 0.78rem; opacity: 0.55; cursor: not-allowed;">' + esc(tr("hub.status_stopping", null, "Deteniendo...")) + "</button>"
        : (isRunning || isStarting)
        ? '<button type="button" class="btn btn-outline" data-hub-action="stop" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 10px; font-size: 0.78rem; color: var(--status-offline); border-color: rgba(248, 81, 73, 0.4);">' + esc(tr("btn.stop", null, "Detener")) + "</button>" +
          (isRunning ? '<button type="button" class="btn btn-secondary" data-hub-action="restart" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 10px; font-size: 0.78rem;">' + esc(tr("btn.restart", null, "Reiniciar")) + "</button>" : "")
        : '<button type="button" class="btn btn-secondary" data-hub-action="start" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("btn.start", null, "Iniciar")) + "</button>";

      const editButton =
        '<button type="button" class="btn btn-secondary" data-hub-action="edit" data-instance-id="' + safeId + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("btn.edit", null, "Editar")) + "</button>";

      const deleteButton =
        '<button type="button" class="btn btn-danger" data-hub-action="delete" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 12px; font-size: 0.78rem;" title="' + esc(tr("hub.delete_node_title", null, "Eliminar nodo del clúster")) + '">' + esc(tr("btn.delete", null, "Eliminar")) + "</button>";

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
              '<span class="badge" style="font-size: 0.68rem; text-transform: uppercase;">' + esc(statusLabel(status)) + "</span>" +
            "</div>" +
          "</div>" +

          '<div class="hub-card-addr" style="display: flex; flex-direction: column; gap: 4px;">' +
            '<div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; width: 100%;">' +
              '<span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="Query / Steam">' + esc(connectStr) + "</span>" +
              '<button type="button" class="btn btn-outline" data-hub-action="copy" data-query-port="' + esc(queryPort) + '" data-public-address="' + esc(publicAddr) + '" style="padding: 2px 7px; font-size: 0.68rem;">' + esc(tr("btn.copy", null, "Copiar")) + "</button>" +
            "</div>" +
            (publicGameAddr
              ? '<div style="font-size: 0.69rem; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="Game Port (UDP)">Juego: ' + esc(publicGameAddr) + "</div>"
              : "") +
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

          '<div class="hub-card-actions" style="flex-wrap: wrap; gap: 6px;">' +
            '<button type="button" class="btn btn-primary" data-hub-action="open" data-instance-id="' + safeId + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("hub.open_panel", null, "Abrir Panel →")) + "</button>" +
            powerButtons +
            editButton +
            deleteButton +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  async function loadHubCards(silent) {
    try {
      const res = await fetch("/api/cluster/instances", { cache: "no-store", credentials: "same-origin" });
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

  async function runInstanceAction(instanceId, action, triggerBtn, instanceName) {
    if (!instanceId) return;
    const displayName = instanceName || instanceId;
    if (action === "stop" || action === "restart") {
      const confirmed = await U().askConfirm({
        title: action === "stop" ? "Detener Servidor" : "Reiniciar Servidor",
        message: action === "stop"
          ? '¿Deseas detener "' + displayName + '"? Se guardará el mundo (SaveWorld) antes de apagar.'
          : '¿Deseas reiniciar "' + displayName + '" ahora? Se guardará el progreso antes del reinicio.',
        confirmText: action === "stop" ? "Detener Servidor" : "Reiniciar Ahora",
        danger: action === "stop",
        warning: action === "restart"
      });
      if (!confirmed) return;
    }

    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.style.opacity = "0.55";
      triggerBtn.style.cursor = "not-allowed";
    }
    const startLabel = action === "start" ? "Iniciando" : action === "stop" ? "Deteniendo" : "Reiniciando";
    notify(startLabel + " " + displayName + "...", "info");

    try {
      const res = await fetch("/api/cluster/instances/" + encodeURIComponent(instanceId) + "/" + action, {
        method: "POST",
        credentials: "same-origin"
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.error || data.detail || ("No se pudo ejecutar '" + action + "' en " + displayName), "error");
      } else {
        const doneLabel = action === "start" ? "iniciado" : action === "stop" ? "detenido" : "reiniciándose";
        notify("Servidor " + displayName + " " + doneLabel + ".", "success");
      }
    } catch (err) {
      notify("Error al comunicarse con el servidor para '" + action + "'.", "error");
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.style.opacity = "";
        triggerBtn.style.cursor = "";
      }
      await loadHubCards(true);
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
        runInstanceAction(instId, action, btn, btn.getAttribute("data-instance-name"));
      } else if (action === "edit") {
        openEditModal(instId);
      } else if (action === "delete") {
        deleteInstanceFromHub(instId, btn.getAttribute("data-instance-name"));
      } else if (action === "copy") {
        copySteamConnectLink(btn.getAttribute("data-query-port"), btn.getAttribute("data-public-address"));
      }
    });
  }

  function updatePlayitPortCheck() {
    const box = document.getElementById("edit-playit-port-check");
    const gamePortEl = document.getElementById("edit-inst-server-port");
    const queryPortEl = document.getElementById("edit-inst-query-port");
    const rconPortEl = document.getElementById("edit-inst-rcon-port");
    const gameAddrEl = document.getElementById("edit-inst-public-game-address");
    const snippetEl = document.getElementById("edit-playit-compose-snippet");

    const currentPort = Number((gamePortEl && gamePortEl.value) || 7777);
    const currentQuery = Number((queryPortEl && queryPortEl.value) || 27015);
    const currentRcon = Number((rconPortEl && rconPortEl.value) || 27020);
    if (snippetEl && currentPort > 0 && currentPort < 65535) {
      snippetEl.textContent =
        `- "${currentPort}:${currentPort}/udp"     # Juego ARK\n` +
        `- "${currentPort + 1}:${currentPort + 1}/udp"     # Raw UDP (Juego+1)\n` +
        `- "${currentQuery}:${currentQuery}/udp"     # Query Steam\n` +
        `- "${currentRcon}:${currentRcon}/tcp"     # RCON (opcional)`;
    }

    if (!box || !gamePortEl || !gameAddrEl) return;

    const rawAddr = (gameAddrEl.value || "").trim();
    const m = rawAddr.match(/:(\d{2,5})$/);
    if (!m) {
      box.style.display = "none";
      box.innerHTML = "";
      return;
    }
    const tunnelPort = Number(m[1]);
    if (!tunnelPort || tunnelPort < 1 || tunnelPort > 65535) {
      box.style.display = "none";
      return;
    }

    box.style.display = "flex";
    if (currentPort === tunnelPort) {
      box.style.background = "rgba(60, 163, 116, 0.12)";
      box.style.border = "1px solid rgba(60, 163, 116, 0.35)";
      box.style.color = "#52c791";
      box.innerHTML =
        '<span>✓ Puerto Juego (<strong>' + tunnelPort + '</strong>) coincide con tu túnel Playit. En modo bridge expón <code>' +
        tunnelPort + '</code> y <code>' + (tunnelPort + 1) + '</code> (UDP).</span>';
    } else {
      box.style.background = "rgba(210, 153, 34, 0.12)";
      box.style.border = "1px solid rgba(210, 153, 34, 0.4)";
      box.style.color = "#e3b341";
      box.innerHTML =
        '<span>⚠ Tu túnel de juego usa el puerto <strong>' + tunnelPort + '</strong>, pero Puerto Juego está en <strong>' +
        (currentPort || "-") + '</strong>. En ARK deben coincidir para entrar desde Steam.</span>' +
        '<button type="button" class="btn btn-outline" id="btn-sync-playit-port" style="padding: 3px 10px; font-size: 0.74rem; color: #e3b341; border-color: rgba(210, 153, 34, 0.5);">Usar puerto ' +
        tunnelPort + '</button>';
      const syncBtn = document.getElementById("btn-sync-playit-port");
      if (syncBtn) {
        syncBtn.addEventListener("click", function () {
          gamePortEl.value = String(tunnelPort);
          updatePlayitPortCheck();
        });
      }
    }
  }

  function openEditModal(instanceId) {
    const inst = findInstance(instanceId);
    const modal = document.getElementById("modal-edit-instance");
    if (!inst || !modal) return;
    document.getElementById("edit-inst-id").value = inst.id;
    document.getElementById("edit-inst-name").value = inst.name || "";
    document.getElementById("edit-inst-session-name").value = inst.session_name || "";
    document.getElementById("edit-inst-server-port").value = inst.server_port || inst.game_port || 7777;
    document.getElementById("edit-inst-query-port").value = inst.query_port || 27015;
    document.getElementById("edit-inst-rcon-port").value = inst.rcon_port || 27020;
    document.getElementById("edit-inst-public-address").value = inst.public_address || "";
    const gameAddrEl = document.getElementById("edit-inst-public-game-address");
    if (gameAddrEl) gameAddrEl.value = inst.public_game_address || "";
    document.getElementById("edit-inst-max-players").value = inst.max_players || 20;
    document.getElementById("edit-inst-server-pwd").value = "";
    document.getElementById("edit-inst-rcon-pwd").value = "";
    updatePlayitPortCheck();
    modal.style.display = "flex";
  }

  function closeEditModal() {
    const modal = document.getElementById("modal-edit-instance");
    if (modal) modal.style.display = "none";
  }

  async function submitEditForm(ev) {
    ev.preventDefault();
    const id = (document.getElementById("edit-inst-id").value || "").trim();
    if (!id) return;
    const orig = findInstance(id) || {};
    const payload = {
      name: (document.getElementById("edit-inst-name").value || "").trim(),
      session_name: (document.getElementById("edit-inst-session-name").value || "").trim(),
      public_address: (document.getElementById("edit-inst-public-address").value || "").trim(),
      public_game_address: (document.getElementById("edit-inst-public-game-address")?.value || "").trim(),
      max_players: Number(document.getElementById("edit-inst-max-players").value)
    };
    const nextGamePort = Number(document.getElementById("edit-inst-server-port").value);
    const nextQueryPort = Number(document.getElementById("edit-inst-query-port").value);
    const nextRconPort = Number(document.getElementById("edit-inst-rcon-port").value);
    const origGamePort = Number(orig.server_port || orig.game_port || 7777);
    const origQueryPort = Number(orig.query_port || 27015);
    const origRconPort = Number(orig.rcon_port || 27020);
    if (nextGamePort !== origGamePort) payload.server_port = nextGamePort;
    if (nextQueryPort !== origQueryPort) payload.query_port = nextQueryPort;
    if (nextRconPort !== origRconPort) payload.rcon_port = nextRconPort;

    const srvPwd = document.getElementById("edit-inst-server-pwd").value;
    const rconPwd = document.getElementById("edit-inst-rcon-pwd").value;
    if (srvPwd) payload.server_password = srvPwd;
    if (rconPwd) payload.rcon_password = rconPwd;

    const btn = document.getElementById("btn-edit-inst-save");
    if (btn) btn.disabled = true;
    try {
      const res = await window.fetch("/api/cluster/instances/" + encodeURIComponent(id), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.detail || data.error || "No se pudo guardar la instancia.", "error");
        return;
      }
      notify(tr("hub.edit_saved", null, "Instancia actualizada correctamente."), "success");
      closeEditModal();
      await loadHubCards(true);
    } catch (_) {
      notify("Error de red al guardar la instancia.", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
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

  function startHubPolling() {
    if (state.pollTimer) return;
    state.pollTimer = window.setInterval(function () {
      if (document.hidden || state.viewMode !== "hub") return;
      const clusterPane = document.getElementById("tab-cluster");
      if (clusterPane && !clusterPane.classList.contains("active")) return;
      loadHubCards(true);
    }, 4000);
  }

  function stopHubPolling() {
    if (state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function initHub() {
    hydrateInitialState();
    bindGridEvents();

    const editForm = document.getElementById("form-edit-instance");
    if (editForm && editForm.dataset.hubBound !== "1") {
      editForm.dataset.hubBound = "1";
      editForm.addEventListener("submit", submitEditForm);
      const gp = document.getElementById("edit-inst-server-port");
      const qp = document.getElementById("edit-inst-query-port");
      const rp = document.getElementById("edit-inst-rcon-port");
      const ga = document.getElementById("edit-inst-public-game-address");
      if (gp) gp.addEventListener("input", updatePlayitPortCheck);
      if (qp) qp.addEventListener("input", updatePlayitPortCheck);
      if (rp) rp.addEventListener("input", updatePlayitPortCheck);
      if (ga) ga.addEventListener("input", updatePlayitPortCheck);
      const copyPortsBtn = document.getElementById("btn-copy-playit-ports");
      if (copyPortsBtn && copyPortsBtn.dataset.hubBound !== "1") {
        copyPortsBtn.dataset.hubBound = "1";
        copyPortsBtn.addEventListener("click", function () {
          const snippetEl = document.getElementById("edit-playit-compose-snippet");
          const txt = snippetEl ? snippetEl.textContent : "";
          if (!txt) return;
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(txt).then(function () {
              toast("Puertos copiados al portapapeles.", "success");
            }).catch(function () {});
          }
        });
      }
    }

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
        startHubPolling();
      } else {
        stopHubPolling();
      }
    });

    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && state.viewMode === "hub") {
        const clusterPane = document.getElementById("tab-cluster");
        if (!clusterPane || clusterPane.classList.contains("active")) {
          loadHubCards(true);
        }
      }
    });

    if (state.viewMode === "hub") {
      startHubPolling();
    }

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
    openEditModal: openEditModal,
    closeEditModal: closeEditModal,
    syncFromPayload: function (data) {
      if (!data) return;
      state.instances = Array.isArray(data.instances) ? data.instances : [];
      if (Array.isArray(data.maps)) state.maps = data.maps;
      if (data.cluster_id) state.clusterId = data.cluster_id;
      syncInstanceSelectOptions();
      syncSummaryKpis(data);
      renderHubCards();
    },
    setSearchQuery: function (q) {
      state.searchQuery = String(q || "");
      renderHubCards();
    },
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
