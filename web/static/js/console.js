// --- ARK Server Manager: Módulo de Consola & Autocompletado RCON ---
(function (global) {
    "use strict";

    let ws = null;
    let isAutoScroll = true;
    let commandHistory = [];
    let cmdHistoryIndex = -1;
    let cmdDraft = "";

    let cachedCommands = [];
    let cachedPlayers = [];
    let commandsLoaded = false;
    let commandsLoading = false;

    let autocompleteItems = [];
    let autocompleteIndex = -1;
    let autocompleteOpen = false;

    const FALLBACK_COMMANDS = [
        { name: "SaveWorld", usage: "SaveWorld", description: "Guarda el estado actual del mundo en disco.", category: "server", accepts_player: false },
        { name: "DestroyWildDinos", usage: "DestroyWildDinos", description: "Elimina todos los dinosaurios salvajes.", category: "world", accepts_player: false },
        { name: "Broadcast", usage: "Broadcast <mensaje>", description: "Envía un mensaje flotante a todos los jugadores.", category: "chat", accepts_player: false },
        { name: "ServerChat", usage: "ServerChat <mensaje>", description: "Envía un mensaje global en el chat.", category: "chat", accepts_player: false },
        { name: "ServerChatTo", usage: "ServerChatTo <SteamID> <mensaje>", description: "Envía un mensaje privado por SteamID.", category: "chat", accepts_player: true },
        { name: "ServerChatToPlayer", usage: "ServerChatToPlayer <PlayerName> <mensaje>", description: "Envía un mensaje privado por nombre.", category: "chat", accepts_player: true },
        { name: "ListPlayers", usage: "ListPlayers", description: "Lista los supervivientes conectados.", category: "players", accepts_player: false },
        { name: "KickPlayer", usage: "KickPlayer <SteamID>", description: "Expulsa a un jugador conectado.", category: "moderation", accepts_player: true },
        { name: "BanPlayer", usage: "BanPlayer <SteamID>", description: "Banea permanentemente a un jugador.", category: "moderation", accepts_player: true },
        { name: "UnbanPlayer", usage: "UnbanPlayer <SteamID>", description: "Desbanea a un jugador.", category: "moderation", accepts_player: true },
        { name: "DoExit", usage: "DoExit", description: "Detiene el servidor de ARK de forma ordenada.", category: "server", accepts_player: false },
        { name: "SetTimeOfDay", usage: "SetTimeOfDay <HH:MM>", description: "Cambia la hora del mundo.", category: "world", accepts_player: false },
        { name: "GiveItemNumToPlayer", usage: "GiveItemNumToPlayer <PlayerID> <ItemNum> <Qty> <Quality> <ForceBP>", description: "Entrega un ítem por ID numérico.", category: "items", accepts_player: true },
        { name: "Slomo", usage: "Slomo <velocidad>", description: "Ajusta la velocidad de simulación.", category: "world", accepts_player: false },
        { name: "GetChat", usage: "GetChat", description: "Muestra los últimos mensajes del chat.", category: "chat", accepts_player: false }
    ];

    const STATIC_ARG_SUGGESTIONS = {
        settimeofday: ["08:00", "12:00", "18:00", "22:00"],
        slomo: ["0", "1", "2", "5"],
        destroyunconnectedwaterpipes: ["true"]
    };

    function t(key, vars, fallback) {
        if (global.I18n && typeof global.I18n.t === "function") {
            return global.I18n.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function escapeConsoleHtml(str) {
        if (typeof global.escapeHtml === "function") {
            return global.escapeHtml(str);
        }
        if (str === null || str === undefined) return "";
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    function readCommandHistory() {
        try {
            if (global.localStorage) {
                const raw = global.localStorage.getItem("ark_cmd_history") || "[]";
                const parsed = JSON.parse(raw);
                return Array.isArray(parsed) ? parsed : [];
            }
        } catch (e) {}
        return [];
    }

    function saveCommandHistory() {
        try {
            if (global.localStorage) {
                global.localStorage.setItem("ark_cmd_history", JSON.stringify(commandHistory));
            }
        } catch (e) {}
    }

    commandHistory = readCommandHistory();

    function getActiveInstanceId() {
        if (typeof global.currentInstanceId !== "undefined" && global.currentInstanceId) {
            return global.currentInstanceId;
        }
        try {
            if (global.localStorage) {
                return global.localStorage.getItem("ark_active_instance") || "main";
            }
        } catch (e) {}
        return "main";
    }

    function notify(message, type) {
        if (typeof global.showToast === "function") {
            global.showToast(message, type || "info");
        }
    }

    function deduplicateCommands(list) {
        const seen = new Set();
        const result = [];
        const src = Array.isArray(list) ? list : [];
        for (let i = 0; i < src.length; i++) {
            const item = src[i];
            if (!item) continue;
            const obj = typeof item === "string"
                ? { name: item, usage: item, description: "", category: "rcon", accepts_player: false }
                : item;
            const name = String(obj.name || "").trim();
            const key = name.toLowerCase();
            if (!key || seen.has(key)) continue;
            seen.add(key);
            result.push({
                name: name,
                usage: String(obj.usage || name),
                description: String(obj.description || ""),
                category: String(obj.category || "rcon"),
                accepts_player: Boolean(obj.accepts_player)
            });
        }
        return result;
    }

    cachedCommands = deduplicateCommands(FALLBACK_COMMANDS);

    function getAutocompleteSuggestions(rawValue, commands, players) {
        const text = rawValue === null || rawValue === undefined ? "" : String(rawValue);
        const cmdCatalog = deduplicateCommands(
            Array.isArray(commands) && commands.length > 0 ? commands : cachedCommands
        );
        const playerList = Array.isArray(players) ? players : cachedPlayers;

        const hasLeadingTrim = text.replace(/^\s+/, "");
        const firstSpaceIdx = hasLeadingTrim.search(/\s/);

        // Modo 1: completando nombre del comando RCON
        if (firstSpaceIdx === -1) {
            const query = hasLeadingTrim.toLowerCase();
            const prefixMatches = [];
            const containsMatches = [];

            for (let i = 0; i < cmdCatalog.length; i++) {
                const cmd = cmdCatalog[i];
                const lname = cmd.name.toLowerCase();
                if (!query || lname.startsWith(query)) {
                    prefixMatches.push(cmd);
                } else if (lname.indexOf(query) !== -1) {
                    containsMatches.push(cmd);
                }
            }

            return prefixMatches.concat(containsMatches).slice(0, 12).map((cmd) => ({
                kind: "command",
                label: cmd.name,
                insertText: cmd.name,
                meta: cmd.usage !== cmd.name ? cmd.usage : cmd.description
            }));
        }

        // Modo 2: completando argumento (ej. SteamID / jugadores online o presets)
        const cmdName = hasLeadingTrim.slice(0, firstSpaceIdx);
        const cmdLower = cmdName.toLowerCase();
        const rest = hasLeadingTrim.slice(firstSpaceIdx + 1);
        const parts = rest.split(/\s+/);
        const trailingSpace = /\s$/.test(text);
        const argQuery = trailingSpace ? "" : (parts[parts.length - 1] || "").toLowerCase();

        const matchedCmd = cmdCatalog.find((c) => c.name.toLowerCase() === cmdLower);
        const argPosition = trailingSpace ? parts.filter(Boolean).length : Math.max(0, parts.length - 1);

        if (matchedCmd && matchedCmd.accepts_player && argPosition === 0) {
            const seenPlayers = new Set();
            const suggestions = [];
            for (let i = 0; i < playerList.length; i++) {
                const p = playerList[i];
                if (!p) continue;
                const pName = String(p.name || "").trim();
                const steamId = String(p.steam_id || "").trim();
                if (!pName && !steamId) continue;
                const hasSteam = steamId && steamId !== "Desconocido" && steamId !== "N/A";
                const token = hasSteam ? steamId : pName;
                const key = token.toLowerCase() + "|" + pName.toLowerCase();
                if (seenPlayers.has(key)) continue;

                if (
                    !argQuery ||
                    pName.toLowerCase().indexOf(argQuery) !== -1 ||
                    steamId.toLowerCase().indexOf(argQuery) !== -1
                ) {
                    seenPlayers.add(key);
                    suggestions.push({
                        kind: "player",
                        label: hasSteam ? `${pName} (${steamId})` : pName,
                        insertText: token,
                        meta: hasSteam ? `SteamID: ${steamId}` : "Jugador online"
                    });
                }
            }
            return suggestions.slice(0, 12);
        }

        if (argPosition === 0 && STATIC_ARG_SUGGESTIONS[cmdLower]) {
            return STATIC_ARG_SUGGESTIONS[cmdLower]
                .filter((val) => !argQuery || val.toLowerCase().startsWith(argQuery))
                .map((val) => ({
                    kind: "arg",
                    label: val,
                    insertText: val,
                    meta: `${cmdName} ${val}`
                }));
        }

        return [];
    }

    function applyAutocompleteSuggestion(rawValue, suggestion) {
        if (!suggestion) return rawValue || "";
        const text = rawValue === null || rawValue === undefined ? "" : String(rawValue);
        const insert = String(suggestion.insertText || suggestion.label || "").trim();
        if (!insert) return text;

        if (suggestion.kind === "command") {
            return insert;
        }

        const trailingSpace = /\s$/.test(text);
        if (trailingSpace) {
            return text + insert;
        }

        const lastSpace = text.search(/\s+[^\s]*$/);
        if (lastSpace === -1) {
            return insert;
        }
        const match = text.match(/^([\s\S]*\s+)[^\s]*$/);
        return match ? match[1] + insert : text + " " + insert;
    }

    function formatAutocompleteItemHtml(item, isActive) {
        const safeLabel = escapeConsoleHtml(item && item.label ? item.label : "");
        const safeMeta = escapeConsoleHtml(item && item.meta ? item.meta : "");
        const activeClass = isActive ? " active" : "";
        return `<div class="terminal-autocomplete-item${activeClass}" role="option" aria-selected="${isActive ? "true" : "false"}">`
            + `<span class="terminal-autocomplete-label">${safeLabel}</span>`
            + (safeMeta ? `<span class="terminal-autocomplete-meta">${safeMeta}</span>` : "")
            + `</div>`;
    }

    function hideAutocompleteBox() {
        autocompleteOpen = false;
        autocompleteIndex = -1;
        autocompleteItems = [];
        const box = document.getElementById("console-autocomplete-box");
        if (box) {
            box.hidden = true;
            box.innerHTML = "";
        }
    }

    function renderAutocompleteBox(items, activeIdx) {
        const box = document.getElementById("console-autocomplete-box");
        if (!box) return;
        if (!items || items.length === 0) {
            hideAutocompleteBox();
            return;
        }

        autocompleteItems = items;
        autocompleteIndex = (activeIdx >= 0 && activeIdx < items.length) ? activeIdx : 0;
        autocompleteOpen = true;

        box.innerHTML = "";
        items.forEach((item, idx) => {
            const row = document.createElement("div");
            row.className = "terminal-autocomplete-item" + (idx === autocompleteIndex ? " active" : "");
            row.setAttribute("role", "option");
            row.setAttribute("aria-selected", idx === autocompleteIndex ? "true" : "false");

            const labelEl = document.createElement("span");
            labelEl.className = "terminal-autocomplete-label";
            labelEl.textContent = item.label || "";
            row.appendChild(labelEl);

            if (item.meta) {
                const metaEl = document.createElement("span");
                metaEl.className = "terminal-autocomplete-meta";
                metaEl.textContent = item.meta;
                row.appendChild(metaEl);
            }

            row.addEventListener("mousedown", (e) => {
                e.preventDefault();
                acceptAutocompleteSuggestion(idx);
            });

            box.appendChild(row);
        });

        box.hidden = false;
        const activeEl = box.children[autocompleteIndex];
        if (activeEl && typeof activeEl.scrollIntoView === "function") {
            activeEl.scrollIntoView({ block: "nearest" });
        }
    }

    function acceptAutocompleteSuggestion(index) {
        const input = document.getElementById("console-input");
        if (!input || !autocompleteItems.length) return;
        const idx = (typeof index === "number" && index >= 0 && index < autocompleteItems.length)
            ? index
            : (autocompleteIndex >= 0 ? autocompleteIndex : 0);
        const chosen = autocompleteItems[idx];
        input.value = applyAutocompleteSuggestion(input.value, chosen);
        if (chosen.kind === "command") {
            const matched = cachedCommands.find((c) => c.name.toLowerCase() === chosen.insertText.toLowerCase());
            if (matched && matched.usage && matched.usage !== matched.name) {
                input.value = input.value + " ";
            }
        }
        if (typeof input.setSelectionRange === "function") {
            const len = input.value.length;
            input.setSelectionRange(len, len);
        }
        hideAutocompleteBox();
        input.focus();
    }

    async function loadConsoleCommands(force) {
        if (commandsLoading) return;
        if (commandsLoaded && !force) return;
        commandsLoading = true;
        try {
            const res = await fetch("/api/server/commands");
            if (!res.ok) return;
            const data = await res.json();
            if (Array.isArray(data.commands) && data.commands.length > 0) {
                cachedCommands = deduplicateCommands(data.commands);
            }
            if (Array.isArray(data.players)) {
                cachedPlayers = data.players;
            }
            commandsLoaded = true;
        } catch (e) {
            // Degradación limpia: mantener catálogo fallback local
        } finally {
            commandsLoading = false;
        }
    }

    function appendConsoleLine(text, color) {
        const consoleOutput = document.getElementById("console-output");
        if (!consoleOutput) return;
        const line = document.createElement("div");
        if (color) line.style.color = color;
        line.textContent = text;
        consoleOutput.appendChild(line);

        // Optimización: Limitar el DOM a un máximo de 1.000 líneas visibles
        while (consoleOutput.children.length > 1000) {
            consoleOutput.removeChild(consoleOutput.firstChild);
        }

        if (isAutoScroll) {
            consoleOutput.scrollTop = consoleOutput.scrollHeight;
        }

        inspectConsoleLineForCrash(text);
    }

    // Diagnóstico de ShooterGame.log y aviso de caída
    const SEVERITY_STYLES = {
        critical: {
            label: "CRÍTICO",
            bg: "rgba(248, 81, 73, 0.16)",
            border: "rgba(248, 81, 73, 0.45)",
            color: "#ff7b72"
        },
        warning: {
            label: "ADVERTENCIA",
            bg: "rgba(210, 153, 34, 0.16)",
            border: "rgba(210, 153, 34, 0.45)",
            color: "#e3b341"
        },
        ok: {
            label: "SALUDABLE",
            bg: "rgba(63, 185, 80, 0.16)",
            border: "rgba(63, 185, 80, 0.45)",
            color: "#3fb950"
        },
        info: {
            label: "INFO",
            bg: "rgba(56, 139, 253, 0.16)",
            border: "rgba(56, 139, 253, 0.45)",
            color: "#79c0ff"
        }
    };

    function inspectConsoleLineForCrash(lineText) {
        if (!lineText || typeof lineText !== "string") return;
        const lower = lineText.toLowerCase();
        if (
            lower.indexOf("alerta crash-loop") !== -1 ||
            lower.indexOf("crash_loop_stopped") !== -1
        ) {
            showCrashQuickBanner(
                t(
                    "console.diag_crash_loop_banner",
                    {},
                    "Se detuvo el reinicio automático por bucle de caídas (CRASH_LOOP_STOPPED). Ejecuta el diagnóstico para ver la causa."
                ),
                "critical"
            );
            return;
        }
        if (
            lower.indexOf("[crash-loop]") !== -1 ||
            lower.indexOf("el servidor de ark se ha detenido.") !== -1 ||
            lower.indexOf("fatal error!") !== -1 ||
            lower.indexOf("lowlevelfatalerror") !== -1 ||
            lower.indexOf("assertion failed:") !== -1 ||
            lower.indexOf("out of memory") !== -1
        ) {
            showCrashQuickBanner(
                t(
                    "console.diag_unexpected_stop_banner",
                    {},
                    "Se detectó una caída o error crítico en el servidor. Abre el diagnóstico de ShooterGame.log."
                ),
                "warning"
            );
        }
    }

    function ensureDiagnosticsControls() {
        if (typeof document === "undefined") return;

        // 1. Botón "Diagnóstico" en la cabecera de la terminal (sin modificar console.html)
        if (!document.getElementById("btn-console-diagnostics")) {
            const autoScrollBtn = document.getElementById("btn-autoscroll");
            const toolbar = autoScrollBtn ? autoScrollBtn.parentElement : null;
            if (toolbar) {
                const diagBtn = document.createElement("button");
                diagBtn.type = "button";
                diagBtn.id = "btn-console-diagnostics";
                diagBtn.className = "btn btn-outline";
                diagBtn.title = t("console.diag_btn_title", {}, "Analizar ShooterGame.log de la instancia activa");
                diagBtn.style.padding = "4px 10px";
                diagBtn.style.fontSize = "0.78rem";
                diagBtn.style.borderColor = "#d29922";
                diagBtn.style.color = "#e3b341";
                diagBtn.textContent = t("console.diag_btn_label", {}, "Diagnóstico");
                diagBtn.addEventListener("click", () => {
                    openDiagnosticsModal();
                });
                toolbar.insertBefore(diagBtn, autoScrollBtn);
            }
        }

        // 2. Banner rápido de aviso ante caída inesperada / CRASH_LOOP_STOPPED
        if (!document.getElementById("console-crash-quick-banner")) {
            const consoleOutput = document.getElementById("console-output");
            const wrapper = consoleOutput ? consoleOutput.parentElement : null;
            if (wrapper && consoleOutput) {
                const banner = document.createElement("div");
                banner.id = "console-crash-quick-banner";
                banner.style.display = "none";
                banner.style.padding = "10px 14px";
                banner.style.borderBottom = "1px solid rgba(248, 81, 73, 0.45)";
                banner.style.background = "rgba(248, 81, 73, 0.12)";
                banner.style.color = "#f0f6fc";
                banner.style.alignItems = "center";
                banner.style.justifyContent = "space-between";
                banner.style.gap = "10px";
                banner.style.flexWrap = "wrap";
                banner.style.fontSize = "0.82rem";

                const textEl = document.createElement("span");
                textEl.id = "console-crash-quick-banner-text";
                textEl.style.flex = "1";
                textEl.style.minWidth = "200px";
                banner.appendChild(textEl);

                const actions = document.createElement("div");
                actions.style.display = "flex";
                actions.style.alignItems = "center";
                actions.style.gap = "8px";

                const openBtn = document.createElement("button");
                openBtn.type = "button";
                openBtn.id = "console-crash-quick-banner-open";
                openBtn.className = "btn btn-danger";
                openBtn.style.padding = "4px 10px";
                openBtn.style.fontSize = "0.78rem";
                openBtn.textContent = t("console.diag_quick_open", {}, "Ver Diagnóstico");
                openBtn.addEventListener("click", () => {
                    openDiagnosticsModal();
                });

                const dismissBtn = document.createElement("button");
                dismissBtn.type = "button";
                dismissBtn.id = "console-crash-quick-banner-dismiss";
                dismissBtn.className = "btn btn-outline";
                dismissBtn.style.padding = "4px 8px";
                dismissBtn.style.fontSize = "0.76rem";
                dismissBtn.textContent = t("console.diag_quick_dismiss", {}, "Ocultar");
                dismissBtn.addEventListener("click", () => {
                    hideCrashQuickBanner();
                });

                actions.appendChild(openBtn);
                actions.appendChild(dismissBtn);
                banner.appendChild(actions);

                wrapper.insertBefore(banner, consoleOutput);
            }
        }

        // 3. Vincular botones del modal #modal-diagnostics una sola vez
        const modal = document.getElementById("modal-diagnostics");
        if (modal && !modal.dataset.diagBound) {
            modal.dataset.diagBound = "true";
            const closeBtn = document.getElementById("modal-diagnostics-btn-close");
            const okBtn = document.getElementById("modal-diagnostics-btn-ok");
            const refreshBtn = document.getElementById("modal-diagnostics-btn-refresh");

            if (closeBtn) closeBtn.addEventListener("click", closeDiagnosticsModal);
            if (okBtn) okBtn.addEventListener("click", closeDiagnosticsModal);
            if (refreshBtn) refreshBtn.addEventListener("click", () => openDiagnosticsModal(true));

            modal.addEventListener("click", (e) => {
                if (e.target === modal) closeDiagnosticsModal();
            });
        }
    }

    function showCrashQuickBanner(message, severity) {
        ensureDiagnosticsControls();
        const banner = document.getElementById("console-crash-quick-banner");
        const textEl = document.getElementById("console-crash-quick-banner-text");
        if (!banner || !textEl) return;

        const isCritical = severity === "critical";
        banner.style.background = isCritical
            ? "rgba(248, 81, 73, 0.16)"
            : "rgba(210, 153, 34, 0.14)";
        banner.style.borderBottomColor = isCritical
            ? "rgba(248, 81, 73, 0.5)"
            : "rgba(210, 153, 34, 0.45)";
        // Siempre textContent para neutralizar cualquier payload XSS
        textEl.textContent = String(message || "");
        banner.style.display = "flex";
    }

    function hideCrashQuickBanner() {
        const banner = document.getElementById("console-crash-quick-banner");
        if (banner) {
            banner.style.display = "none";
        }
    }

    function updateDiagnosticBannerForStatus(serverStatus) {
        const st = String(serverStatus || "").toUpperCase();
        if (st === "CRASH_LOOP_STOPPED") {
            showCrashQuickBanner(
                t(
                    "console.diag_crash_loop_banner",
                    {},
                    "Se detuvo el reinicio automático por bucle de caídas (CRASH_LOOP_STOPPED). Ejecuta el diagnóstico para ver la causa."
                ),
                "critical"
            );
        } else if (st === "RUNNING" || st === "STARTING") {
            hideCrashQuickBanner();
        }
    }

    function renderDiagnosticsModal(report) {
        ensureDiagnosticsControls();
        const modal = document.getElementById("modal-diagnostics");
        if (!modal) return;

        const data = report && typeof report === "object" ? report : {};
        const severityKey = String(data.severity || "info").toLowerCase();
        const sevStyle = SEVERITY_STYLES[severityKey] || SEVERITY_STYLES.info;

        const titleEl = document.getElementById("modal-diagnostics-title");
        const metaEl = document.getElementById("modal-diagnostics-meta");
        const sevEl = document.getElementById("modal-diagnostics-severity");
        const catEl = document.getElementById("modal-diagnostics-category");
        const missingEl = document.getElementById("modal-diagnostics-missing-notice");
        const causeTitleEl = document.getElementById("modal-diagnostics-cause-title");
        const causeTextEl = document.getElementById("modal-diagnostics-cause-text");
        const suggestionEl = document.getElementById("modal-diagnostics-suggestion");
        const excerptWrap = document.getElementById("modal-diagnostics-excerpt-wrap");
        const excerptEl = document.getElementById("modal-diagnostics-excerpt");

        const instanceId = String(data.instance_id || getActiveInstanceId());
        const logRel = String(data.log_relative_path || data.log_name || "ShooterGame.log");
        const linesAnalyzed = Number(data.lines_analyzed || 0);

        if (titleEl) {
            titleEl.textContent = t("console.diag_modal_title", {}, "Diagnóstico de ShooterGame.log");
        }
        if (metaEl) {
            metaEl.textContent = `Instancia: ${instanceId} · Archivo: ${logRel} · Líneas analizadas: ${linesAnalyzed}`;
        }
        if (sevEl) {
            sevEl.textContent = sevStyle.label;
            sevEl.style.background = sevStyle.bg;
            sevEl.style.border = `1px solid ${sevStyle.border}`;
            sevEl.style.color = sevStyle.color;
        }
        if (catEl) {
            catEl.textContent = String(data.category || "general");
        }

        const isMissingLog = data.status === "no_log" || data.log_exists === false;
        if (missingEl) {
            if (isMissingLog) {
                missingEl.textContent = data.status === "invalid_path"
                    ? "La ruta de ShooterGame.log fue rechazada por validación de seguridad."
                    : "ShooterGame.log todavía no existe para esta instancia. Inicia el servidor para generar registros.";
                missingEl.style.display = "block";
            } else {
                missingEl.textContent = "";
                missingEl.style.display = "none";
            }
        }

        if (causeTitleEl) {
            causeTitleEl.textContent = String(data.title || "Diagnóstico completado");
        }
        if (causeTextEl) {
            causeTextEl.textContent = String(data.cause || "");
        }
        if (suggestionEl) {
            suggestionEl.textContent = String(data.suggestion || data.recommendation || "");
        }

        const excerptText = typeof data.excerpt === "string" ? data.excerpt.trim() : "";
        if (excerptWrap && excerptEl) {
            if (excerptText) {
                excerptEl.textContent = excerptText;
                excerptWrap.style.display = "block";
            } else {
                excerptEl.textContent = "";
                excerptWrap.style.display = "none";
            }
        }

        if (data.crash_loop_stopped || String(data.server_status || "").toUpperCase() === "CRASH_LOOP_STOPPED") {
            updateDiagnosticBannerForStatus("CRASH_LOOP_STOPPED");
        }

        modal.style.display = "flex";
    }

    function closeDiagnosticsModal() {
        const modal = document.getElementById("modal-diagnostics");
        if (modal) {
            modal.style.display = "none";
        }
    }

    async function openDiagnosticsModal() {
        ensureDiagnosticsControls();
        const modal = document.getElementById("modal-diagnostics");
        const causeTitleEl = document.getElementById("modal-diagnostics-cause-title");
        const causeTextEl = document.getElementById("modal-diagnostics-cause-text");
        const suggestionEl = document.getElementById("modal-diagnostics-suggestion");
        const excerptWrap = document.getElementById("modal-diagnostics-excerpt-wrap");

        if (modal) {
            if (causeTitleEl) causeTitleEl.textContent = t("console.diag_loading", {}, "Analizando ShooterGame.log...");
            if (causeTextEl) causeTextEl.textContent = "";
            if (suggestionEl) suggestionEl.textContent = "";
            if (excerptWrap) excerptWrap.style.display = "none";
            modal.style.display = "flex";
        }

        try {
            const appRef = typeof global.App !== "undefined" ? global.App : null;
            const res = await fetch("/api/diagnostics/latest", {
                headers: { "Accept": "application/json" }
            });
            if (!res.ok) {
                throw new Error(`HTTP ${res.status}`);
            }
            const data = await res.json();
            renderDiagnosticsModal(data);
            if (appRef && typeof appRef.refreshStatus === "function" && data.server_status === "CRASH_LOOP_STOPPED") {
                updateDiagnosticBannerForStatus("CRASH_LOOP_STOPPED");
            }
            return data;
        } catch (err) {
            const fallbackReport = {
                status: "error",
                instance_id: getActiveInstanceId(),
                has_issue: false,
                category: "error",
                severity: "warning",
                title: t("console.diag_fetch_error_title", {}, "No se pudo obtener el diagnóstico"),
                cause: t("console.diag_fetch_error_cause", {}, "Ocurrió un error al consultar /api/diagnostics/latest."),
                suggestion: t("console.diag_fetch_error_suggestion", {}, "Verifica tu sesión e inténtalo nuevamente."),
                log_exists: false,
                log_name: "ShooterGame.log",
                log_relative_path: "ShooterGame.log",
                lines_analyzed: 0,
                excerpt: ""
            };
            renderDiagnosticsModal(fallbackReport);
            notify(fallbackReport.title, "error");
            return fallbackReport;
        }
    }

    function clearConsoleOutput() {
        const consoleOutput = document.getElementById("console-output");
        if (consoleOutput) {
            consoleOutput.innerHTML = "";
        }
    }

    // --- WebSocket de Consola ---
    function initWebSocket() {
        const protocol = global.location.protocol === "https:" ? "wss:" : "ws:";
        const instParam = encodeURIComponent(getActiveInstanceId());
        const wsUrl = `${protocol}//${global.location.host}/ws/console?instance=${instParam}`;
        const consoleOutput = document.getElementById("console-output");

        ws = new WebSocket(wsUrl);
        global.ws = ws;

        ws.onmessage = (event) => {
            appendConsoleLine(event.data);
        };

        if (consoleOutput && !consoleOutput.dataset.scrollBound) {
            consoleOutput.dataset.scrollBound = "true";
            consoleOutput.addEventListener("scroll", () => {
                const distanceFromBottom = consoleOutput.scrollHeight - consoleOutput.scrollTop - consoleOutput.clientHeight;
                const btn = document.getElementById("btn-autoscroll");
                const text = document.getElementById("autoscroll-text");
                if (distanceFromBottom > 40) {
                    isAutoScroll = false;
                    if (btn) {
                        btn.style.borderColor = "#d29922";
                        btn.style.color = "#e3b341";
                    }
                    if (text) text.textContent = t("console.autoscroll_paused", {}, "Auto-scroll: PAUSADO");
                } else {
                    isAutoScroll = true;
                    if (btn) {
                        btn.style.borderColor = "#238636";
                        btn.style.color = "#3fb950";
                    }
                    if (text) text.textContent = t("console.autoscroll_on", {}, "Auto-scroll: ON");
                }
            });
        }

        ws.onclose = () => {
            setTimeout(initWebSocket, 3000);
        };
    }

    function reconnect(instanceId, nodeTitle) {
        if (ws) {
            try { ws.onclose = null; ws.close(); } catch (e) {}
            ws = null;
            global.ws = null;
        }
        const consoleOut = document.getElementById("console-output");
        if (consoleOut) {
            consoleOut.innerHTML = "";
            const line = document.createElement("div");
            line.className = "log-line info";
            line.style.color = "#58a6ff";
            line.style.fontWeight = "600";
            line.textContent = `[ARK Server Manager] Conectando consola a nodo: ${nodeTitle || instanceId}...`;
            consoleOut.appendChild(line);
        }
        initWebSocket();
        loadConsoleCommands(true);
    }

    function toggleAutoScroll() {
        const consoleOutput = document.getElementById("console-output");
        isAutoScroll = !isAutoScroll;
        const btn = document.getElementById("btn-autoscroll");
        const text = document.getElementById("autoscroll-text");
        if (isAutoScroll) {
            if (btn) {
                btn.style.borderColor = "#238636";
                btn.style.color = "#3fb950";
            }
            if (text) text.textContent = t("console.autoscroll_on", {}, "Auto-scroll: ON");
            if (consoleOutput) consoleOutput.scrollTop = consoleOutput.scrollHeight;
        } else {
            if (btn) {
                btn.style.borderColor = "#d29922";
                btn.style.color = "#e3b341";
            }
            if (text) text.textContent = t("console.autoscroll_paused", {}, "Auto-scroll: PAUSADO");
        }
    }

    function initConsoleHistory() {
        const input = document.getElementById("console-input");
        if (!input || input.dataset.historyBound) return;
        input.dataset.historyBound = "true";

        input.addEventListener("focus", () => {
            loadConsoleCommands(false);
        });

        input.addEventListener("input", () => {
            if (autocompleteOpen) {
                const suggestions = getAutocompleteSuggestions(input.value, cachedCommands, cachedPlayers);
                renderAutocompleteBox(suggestions, 0);
            }
        });

        input.addEventListener("blur", () => {
            setTimeout(hideAutocompleteBox, 120);
        });

        input.addEventListener("keydown", (e) => {
            if (e.key === "Tab") {
                e.preventDefault();
                if (!commandsLoaded) {
                    loadConsoleCommands(false);
                }
                if (autocompleteOpen && autocompleteItems.length > 0) {
                    const step = e.shiftKey ? -1 : 1;
                    const nextIdx = (autocompleteIndex + step + autocompleteItems.length) % autocompleteItems.length;
                    renderAutocompleteBox(autocompleteItems, nextIdx);
                } else {
                    const suggestions = getAutocompleteSuggestions(input.value, cachedCommands, cachedPlayers);
                    if (suggestions.length === 1) {
                        autocompleteItems = suggestions;
                        acceptAutocompleteSuggestion(0);
                    } else if (suggestions.length > 1) {
                        renderAutocompleteBox(suggestions, e.shiftKey ? suggestions.length - 1 : 0);
                    }
                }
                return;
            }

            if (e.key === "Escape") {
                if (autocompleteOpen) {
                    e.preventDefault();
                    hideAutocompleteBox();
                }
                return;
            }

            if (autocompleteOpen && autocompleteItems.length > 0) {
                if (e.key === "ArrowDown") {
                    e.preventDefault();
                    const nextIdx = (autocompleteIndex + 1) % autocompleteItems.length;
                    renderAutocompleteBox(autocompleteItems, nextIdx);
                    return;
                }
                if (e.key === "ArrowUp") {
                    e.preventDefault();
                    const prevIdx = (autocompleteIndex - 1 + autocompleteItems.length) % autocompleteItems.length;
                    renderAutocompleteBox(autocompleteItems, prevIdx);
                    return;
                }
                if (e.key === "Enter") {
                    e.preventDefault();
                    e.stopPropagation();
                    acceptAutocompleteSuggestion(autocompleteIndex);
                    return;
                }
            }

            if (e.key === "ArrowUp") {
                if (commandHistory.length === 0) return;
                e.preventDefault();
                if (cmdHistoryIndex === -1) {
                    cmdDraft = input.value;
                }
                if (cmdHistoryIndex < commandHistory.length - 1) {
                    cmdHistoryIndex++;
                    input.value = commandHistory[commandHistory.length - 1 - cmdHistoryIndex];
                    if (typeof input.setSelectionRange === "function") {
                        input.setSelectionRange(input.value.length, input.value.length);
                    }
                }
            } else if (e.key === "ArrowDown") {
                if (cmdHistoryIndex > 0) {
                    e.preventDefault();
                    cmdHistoryIndex--;
                    input.value = commandHistory[commandHistory.length - 1 - cmdHistoryIndex];
                    if (typeof input.setSelectionRange === "function") {
                        input.setSelectionRange(input.value.length, input.value.length);
                    }
                } else if (cmdHistoryIndex === 0) {
                    e.preventDefault();
                    cmdHistoryIndex = -1;
                    input.value = cmdDraft;
                }
            }
        }, true);
    }

    function sendConsoleCommand() {
        const input = document.getElementById("console-input");
        if (!input || !input.value.trim()) return;
        const cmd = input.value.trim();
        hideAutocompleteBox();

        // Guardar comando en historial
        if (commandHistory.length === 0 || commandHistory[commandHistory.length - 1] !== cmd) {
            commandHistory.push(cmd);
            if (commandHistory.length > 50) commandHistory.shift();
            saveCommandHistory();
        }
        cmdHistoryIndex = -1;
        cmdDraft = "";

        const instanceId = getActiveInstanceId();
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(cmd);
        } else {
            const url = (instanceId && instanceId !== "main")
                ? `/api/cluster/instances/${encodeURIComponent(instanceId)}/command`
                : "/api/server/command";
            fetch(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ command: cmd })
            }).catch(() => {});
        }
        input.value = "";
    }

    // --- COMANDOS RCON RÁPIDOS ---
    async function sendQuickRcon(command) {
        if (!command) return;
        notify(t("console.rcon_executing", { command }, `Ejecutando: ${command}...`), "info");
        try {
            const instanceId = getActiveInstanceId();
            const url = (instanceId && instanceId !== "main")
                ? `/api/cluster/instances/${encodeURIComponent(instanceId)}/command`
                : "/api/server/command";
            const res = await fetch(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ command })
            });
            const data = await res.json();
            const respText = data.response ? `[RCON] ${data.response}` : `[RCON] Comando '${command}' ejecutado.`;
            appendConsoleLine(respText, "#58a6ff");
            notify(t("console.rcon_success", {}, "Comando RCON ejecutado con éxito."), "success");
            if (typeof global.loadActivityLogs === "function") {
                global.loadActivityLogs();
            }
        } catch (e) {
            notify(t("console.rcon_error", {}, "Error al enviar comando RCON."), "error");
        }
    }

    // --- FILTRO DE CONSOLA EN VIVO ---
    function filterConsoleLogs(term) {
        const consoleOutput = document.getElementById("console-output");
        if (!consoleOutput) return;
        const cleanTerm = (term || "").toLowerCase().trim();
        const lines = consoleOutput.children;
        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            if (!cleanTerm) {
                line.style.display = "";
            } else {
                const matches = (line.textContent || "").toLowerCase().indexOf(cleanTerm) !== -1;
                line.style.display = matches ? "" : "none";
            }
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            const diagBtn = typeof document !== "undefined" ? document.getElementById("btn-console-diagnostics") : null;
            if (diagBtn) {
                diagBtn.title = t("console.diag_btn_title", {}, "Analizar ShooterGame.log de la instancia activa");
                diagBtn.textContent = t("console.diag_btn_label", {}, "Diagnóstico");
            }
            const openBtn = typeof document !== "undefined" ? document.getElementById("console-crash-quick-banner-open") : null;
            if (openBtn) openBtn.textContent = t("console.diag_quick_open", {}, "Ver Diagnóstico");
            const dismissBtn = typeof document !== "undefined" ? document.getElementById("console-crash-quick-banner-dismiss") : null;
            if (dismissBtn) dismissBtn.textContent = t("console.diag_quick_dismiss", {}, "Ocultar");
            const autoTxt = typeof document !== "undefined" ? document.getElementById("autoscroll-text") : null;
            if (autoTxt) {
                autoTxt.textContent = isAutoScroll
                    ? t("console.autoscroll_on", {}, "Auto-scroll: ON")
                    : t("console.autoscroll_paused", {}, "Auto-scroll: PAUSADO");
            }
        });
    }

    const ArkConsole = {
        init: function () {
            ensureDiagnosticsControls();
            initWebSocket();
            initConsoleHistory();
            loadConsoleCommands(false);
        },
        initWebSocket,
        reconnect,
        initConsoleHistory,
        sendConsoleCommand,
        sendQuickRcon,
        toggleAutoScroll,
        filterConsoleLogs,
        clearConsoleOutput,
        appendConsoleLine,
        loadConsoleCommands,
        getAutocompleteSuggestions,
        applyAutocompleteSuggestion,
        formatAutocompleteItemHtml,
        escapeConsoleHtml,
        hideAutocompleteBox,
        ensureDiagnosticsControls,
        openDiagnosticsModal,
        closeDiagnosticsModal,
        renderDiagnosticsModal,
        showCrashQuickBanner,
        hideCrashQuickBanner,
        updateDiagnosticBannerForStatus,
        inspectConsoleLineForCrash,
        getSocket: function () { return ws; },
        getCommands: function () { return cachedCommands.slice(); },
        getPlayers: function () { return cachedPlayers.slice(); }
    };

    global.ArkConsole = ArkConsole;
    global.initWebSocket = initWebSocket;
    global.initConsoleHistory = initConsoleHistory;
    global.sendConsoleCommand = sendConsoleCommand;
    global.sendQuickRcon = sendQuickRcon;
    global.toggleAutoScroll = toggleAutoScroll;
    global.filterConsoleLogs = filterConsoleLogs;
    global.clearConsoleOutput = clearConsoleOutput;
    global.loadConsoleCommands = loadConsoleCommands;
    global.openDiagnosticsModal = openDiagnosticsModal;
    global.closeDiagnosticsModal = closeDiagnosticsModal;
})(typeof window !== "undefined" ? window : globalThis);
