// --- ARK Server Manager: Módulo de Supervivientes, Tribus & Moderación ---
(function (global) {
    "use strict";

    let playersCache = { online: [], history: [] };
    let activePlayerTab = "online";
    let playerSearchQuery = "";

    const AVATAR_GRADIENTS = [
        "linear-gradient(135deg, #4f46e5, #06b6d4)",
        "linear-gradient(135deg, #10b981, #059669)",
        "linear-gradient(135deg, #f59e0b, #d97706)",
        "linear-gradient(135deg, #ec4899, #8b5cf6)",
        "linear-gradient(135deg, #3b82f6, #1d4ed8)",
        "linear-gradient(135deg, #8b5cf6, #6366f1)"
    ];

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (msg, type) => U().notify(msg, type);
    const getEl = (id) => U().getEl(id);

    function getAvatarGradient(name) {
        let hash = 0;
        const s = String(name || "");
        for (let i = 0; i < s.length; i++) {
            hash = s.charCodeAt(i) + ((hash << 5) - hash);
        }
        const idx = Math.abs(hash) % AVATAR_GRADIENTS.length;
        return AVATAR_GRADIENTS[idx];
    }

    function getMaxPlayersHint() {
        if (global.ArkMetrics && typeof global.ArkMetrics.getLastMetrics === "function") {
            const m = global.ArkMetrics.getLastMetrics();
            if (m && m.current && m.current.max_players) {
                return m.current.max_players;
            }
        }
        return null;
    }

    async function loadPlayers() {
        try {
            if (typeof global.fetch !== "function") return playersCache;
            const res = await global.fetch("/api/players");
            const data = await res.json();
            playersCache = {
                online: Array.isArray(data.online) ? data.online : [],
                history: Array.isArray(data.history) ? data.history : []
            };

            const statOnline = getEl("players-online-stat");
            if (statOnline) {
                const maxP = data.max_players || getMaxPlayersHint();
                statOnline.textContent = maxP
                    ? `${playersCache.online.length} / ${maxP}`
                    : `${playersCache.online.length}`;
            }

            const statHist = getEl("players-history-stat");
            if (statHist) statHist.textContent = String(playersCache.history.length);

            const bannedCount = playersCache.history.filter(p => p && p.banned).length;
            const statBanned = getEl("players-banned-stat");
            if (statBanned) statBanned.textContent = String(bannedCount);

            const countOnline = getEl("count-tab-online");
            if (countOnline) countOnline.textContent = String(playersCache.online.length);
            const countHist = getEl("count-tab-history");
            if (countHist) countHist.textContent = String(playersCache.history.length);

            renderPlayersList();
            return playersCache;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error cargando jugadores:", e);
            }
            return playersCache;
        }
    }

    function switchPlayerTab(tab) {
        activePlayerTab = tab === "history" ? "history" : "online";
        if (typeof document !== "undefined" && document.querySelectorAll) {
            document.querySelectorAll(".player-seg-btn").forEach(btn => {
                if (btn.classList) btn.classList.remove("active");
            });
        }
        const activeBtn = getEl(`btn-tab-players-${activePlayerTab}`);
        if (activeBtn && activeBtn.classList) activeBtn.classList.add("active");
        renderPlayersList();
    }

    function filterPlayers(query) {
        playerSearchQuery = String(query || "").toLowerCase().trim();
        renderPlayersList();
    }

    function bindActionButton(container, selector, handler) {
        if (!container || typeof container.querySelector !== "function") return;
        const btn = container.querySelector(selector);
        if (btn && typeof btn.addEventListener === "function") {
            btn.addEventListener("click", handler);
        }
    }

    function renderPlayersList() {
        const tbody = getEl("players-table-body");
        if (!tbody) return;

        let list = [];
        if (activePlayerTab === "online") {
            list = playersCache.online.map(p => ({
                name: String((p && p.name) || ""),
                steam_id: String((p && p.steam_id) || ""),
                tribe: String((p && (p.tribe || p.tribe_name)) || ""),
                is_online: true,
                banned: false,
                last_seen: String((p && p.last_seen) || t("players.now_playing", null, "En juego ahora"))
            }));
        } else {
            const onlineSteamIds = new Set(playersCache.online.map(p => String((p && p.steam_id) || "")));
            list = playersCache.history.map(p => ({
                name: String((p && p.name) || ""),
                steam_id: String((p && p.steam_id) || ""),
                tribe: String((p && (p.tribe || p.tribe_name)) || ""),
                is_online: onlineSteamIds.has(String((p && p.steam_id) || "")),
                banned: Boolean(p && p.banned),
                last_seen: String((p && (p.last_seen || p.first_seen)) || "-")
            }));
        }

        if (playerSearchQuery) {
            list = list.filter(p =>
                p.name.toLowerCase().includes(playerSearchQuery) ||
                p.steam_id.toLowerCase().includes(playerSearchQuery) ||
                (p.tribe && p.tribe.toLowerCase().includes(playerSearchQuery))
            );
        }

        tbody.innerHTML = "";

        if (list.length === 0) {
            const emptyMsg = playerSearchQuery
                ? t(
                    "players.empty_search",
                    { query: esc(playerSearchQuery) },
                    `No se encontraron supervivientes que coincidan con "${esc(playerSearchQuery)}".`
                )
                : (activePlayerTab === "online"
                    ? t("players.empty_online", null, "No hay supervivientes conectados actualmente en este servidor.")
                    : t("players.empty_history", null, "No hay historial registrado de supervivientes."));

            tbody.innerHTML = `
                <tr>
                    <td colspan="5" style="text-align: center; color: var(--text-dim); padding: 40px 20px;">
                        <div style="display: flex; flex-direction: column; align-items: center; gap: 8px;">
                            <svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="#484f58" stroke-width="1.6"><circle cx="12" cy="12" r="10"/><path d="M16 16s-1.5-2-4-2-4 2-4 2"/><line x1="9" y1="9" x2="9.01" y2="9"/><line x1="15" y1="9" x2="15.01" y2="9"/></svg>
                            <span style="font-size: 0.88rem; color: #8b949e;">${emptyMsg}</span>
                        </div>
                    </td>
                </tr>
            `;
            return;
        }

        list.forEach(p => {
            const tr = document.createElement("tr");
            const initial = (p.name || "?").charAt(0).toUpperCase();
            const gradient = getAvatarGradient(p.name);
            const hasValidSteamId = p.steam_id && p.steam_id !== "N/A" && p.steam_id !== "Desconocido";
            const safeSteamId = esc(p.steam_id);
            const safeName = esc(p.name);
            const safeTribe = esc(p.tribe);
            const safeLastSeen = esc(p.last_seen);
            const steamUrlId = encodeURIComponent(p.steam_id);

            let statusBadge = "";
            if (p.banned) {
                statusBadge = `<span class="status-pill offline" style="font-size: 0.72rem; padding: 2px 8px; border-color: #f85149; color: #ff7b72;">${esc(t("players.status.banned", null, "🔴 Baneado"))}</span>`;
            } else if (p.is_online) {
                statusBadge = `<span class="status-pill running" style="font-size: 0.72rem; padding: 2px 8px;">${esc(t("players.status.online", null, "🟢 En línea"))}</span>`;
            } else {
                statusBadge = `<span class="status-pill offline" style="font-size: 0.72rem; padding: 2px 8px; color: #8b949e;">${esc(t("players.status.offline", null, "⚪ Desconectado"))}</span>`;
            }

            const tribeBadgeHtml = p.tribe
                ? `<span style="font-size: 0.71rem; color: #a371f7; background: rgba(137, 87, 229, 0.14); border: 1px solid rgba(137, 87, 229, 0.28); padding: 1px 6px; border-radius: 4px; margin-left: 6px;">${safeTribe}</span>`
                : "";

            tr.innerHTML = `
                <td>
                    <div class="player-info-cell">
                        <div class="player-avatar-badge" style="background: ${gradient};">
                            ${esc(initial)}
                        </div>
                        <div>
                            <div class="player-name-text">
                                <span>${safeName}</span>
                                ${p.is_online ? '<span style="width: 6px; height: 6px; border-radius: 50%; background: #3fb950; display: inline-block;" title="Actualmente jugando"></span>' : ''}
                                ${tribeBadgeHtml}
                            </div>
                            ${hasValidSteamId ? `
                                <a href="https://steamcommunity.com/profiles/${esc(steamUrlId)}" target="_blank" rel="noopener noreferrer" class="player-steam-link" title="Ver perfil público en Steam">
                                    <span>${esc(t("players.steam_profile", null, "Perfil de Steam"))}</span>
                                    <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
                                </a>
                            ` : `<span style="font-size: 0.72rem; color: var(--text-dim);">${esc(t("players.local_query", null, "Consulta local"))}</span>`}
                        </div>
                    </div>
                </td>
                <td>
                    <div class="steam-id-pill">
                        <span>${safeSteamId}</span>
                        ${hasValidSteamId ? `
                            <button type="button" class="btn-copy-steam" data-player-action="copy" title="Copiar SteamID al portapapeles">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                            </button>
                        ` : ''}
                    </div>
                </td>
                <td>
                    <div style="font-size: 0.8rem; color: #8b949e; display: flex; align-items: center; gap: 5px;">
                        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
                        <span>${safeLastSeen}</span>
                    </div>
                </td>
                <td>${statusBadge}</td>
                <td style="text-align: right;">
                    <div style="display: inline-flex; gap: 6px; align-items: center; justify-content: flex-end;">
                        ${p.is_online && hasValidSteamId ? `
                            <button type="button" class="btn btn-outline" data-player-action="message" style="padding: 4px 10px; font-size: 0.76rem; border-color: #58a6ff; color: #79c0ff;">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
                                <span>${esc(t("players.action.message", null, "Mensaje"))}</span>
                            </button>
                        ` : ''}
                        ${p.is_online && hasValidSteamId ? `
                            <button type="button" class="btn btn-danger" data-player-action="kick" style="padding: 4px 10px; font-size: 0.76rem;">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/></svg>
                                <span>${esc(t("players.action.kick", null, "Expulsar"))}</span>
                            </button>
                        ` : ''}
                        ${!p.banned && hasValidSteamId ? `
                            <button type="button" class="btn btn-secondary" data-player-action="ban" style="padding: 4px 10px; font-size: 0.76rem;">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
                                <span>${esc(t("players.action.ban", null, "Banear"))}</span>
                            </button>
                        ` : ''}
                        ${p.banned && hasValidSteamId ? `
                            <button type="button" class="btn btn-success" data-player-action="unban" style="padding: 4px 10px; font-size: 0.76rem;">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/></svg>
                                <span>${esc(t("players.action.unban", null, "Desbanear"))}</span>
                            </button>
                        ` : ''}
                    </div>
                </td>
            `;

            if (hasValidSteamId) {
                bindActionButton(tr, '[data-player-action="copy"]', () => copySteamId(p.steam_id));
                bindActionButton(tr, '[data-player-action="message"]', () => messagePlayer(p.steam_id, p.name));
                bindActionButton(tr, '[data-player-action="kick"]', () => kickPlayer(p.steam_id, p.name));
                bindActionButton(tr, '[data-player-action="ban"]', () => banPlayer(p.steam_id, p.name));
                bindActionButton(tr, '[data-player-action="unban"]', () => unbanPlayer(p.steam_id, p.name));
            }

            tbody.appendChild(tr);
        });
    }

    function copySteamId(steamId) {
        if (!steamId) return;
        if (global.App && typeof global.App.copyToClipboard === "function") {
            global.App.copyToClipboard(steamId, `SteamID ${steamId} copiado al portapapeles.`);
            return;
        }
        if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(steamId).then(() => {
                notify(`SteamID ${steamId} copiado al portapapeles.`, "success");
            }).catch(() => {
                notify(`SteamID: ${steamId}`, "info");
            });
        } else {
            notify(`SteamID: ${steamId}`, "info");
        }
    }

    async function messagePlayer(steamId, name) {
        if (!global.App || typeof global.App.prompt !== "function") return;
        const msg = await global.App.prompt({
            title: t("players.msg_title", { name: name }, `Mensaje a ${name}`),
            message: t("players.msg_desc", null, "Escribe el mensaje privado in-game que se enviará en vivo a este jugador:"),
            placeholder: t("players.msg_placeholder", null, "ej: Hola, por favor mueve tu base del obelisco..."),
            confirmText: t("players.msg_confirm", null, "Enviar Mensaje")
        });
        if (!msg || !msg.trim()) return;

        try {
            const res = await global.fetch("/api/players/message", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ steam_id: steamId, message: msg.trim() })
            });
            const data = await res.json();
            if (data.success) {
                notify(`Mensaje enviado a ${name}.`, "success");
            } else {
                notify("Error enviando mensaje privado.", "error");
            }
        } catch (e) {
            notify("Error de conexión al enviar mensaje.", "error");
        }
    }

    async function kickPlayer(steamId, name) {
        const ok = await U().askConfirm({
            title: t("players.kick_title", null, "Expulsar Superviviente"),
            message: t(
                "players.kick_confirm",
                { name: name, steamId: steamId },
                `¿Expulsar del servidor al superviviente "${name}" (SteamID: ${steamId})?`
            ),
            confirmText: t("players.action.kick", null, "Expulsar"),
            danger: true
        });
        if (!ok) return;
        try {
            await global.fetch("/api/players/kick", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ steam_id: steamId })
            });
            notify(`Superviviente ${name} expulsado.`, "info");
            loadPlayers();
        } catch (e) {
            notify("Error al expulsar superviviente.", "error");
        }
    }

    async function banPlayer(steamId, name) {
        const ok = await U().askConfirm({
            title: t("players.ban_title", null, "Banear Superviviente"),
            message: t(
                "players.ban_confirm",
                { name: name, steamId: steamId },
                `¿Banear permanentemente del servidor al superviviente "${name}" (SteamID: ${steamId})?`
            ),
            confirmText: t("players.action.ban", null, "Banear"),
            danger: true
        });
        if (!ok) return;
        try {
            await global.fetch("/api/players/ban", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ steam_id: steamId })
            });
            notify(`Superviviente ${name} baneado.`, "error");
            loadPlayers();
        } catch (e) {
            notify("Error al banear superviviente.", "error");
        }
    }

    async function unbanPlayer(steamId, name) {
        const ok = await U().askConfirm({
            title: t("players.unban_title", null, "Desbanear Superviviente"),
            message: t(
                "players.unban_confirm",
                { name: name, steamId: steamId },
                `¿Remover la sanción y permitir que "${name}" (SteamID: ${steamId}) vuelva a ingresar al servidor?`
            ),
            confirmText: t("players.action.unban", null, "Desbanear")
        });
        if (!ok) return;
        try {
            await global.fetch("/api/players/unban", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ steam_id: steamId })
            });
            notify(`Sanción removida para ${name}.`, "success");
            loadPlayers();
        } catch (e) {
            notify("Error al desbanear superviviente.", "error");
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            renderPlayersList();
        });
    }

    const ArkPlayers = {
        loadPlayers,
        switchPlayerTab,
        filterPlayers,
        renderPlayersList,
        copySteamId,
        messagePlayer,
        kickPlayer,
        banPlayer,
        unbanPlayer,
        getCache: () => playersCache,
        setCache: (next) => {
            playersCache = {
                online: Array.isArray(next && next.online) ? next.online : [],
                history: Array.isArray(next && next.history) ? next.history : []
            };
        },
        getActiveTab: () => activePlayerTab,
        getSearchQuery: () => playerSearchQuery
    };

    global.ArkPlayers = ArkPlayers;
    global.loadPlayers = loadPlayers;
    global.switchPlayerTab = switchPlayerTab;
    global.filterPlayers = filterPlayers;
    global.copySteamId = copySteamId;
    global.messagePlayer = messagePlayer;
    global.kickPlayer = kickPlayer;
    global.banPlayer = banPlayer;
    global.unbanPlayer = unbanPlayer;
})(typeof window !== "undefined" ? window : globalThis);
