// --- Utilidades Compartidas Globales (window.ArkUtils) ---
(function (global) {
    "use strict";

    function escapeHtml(str) {
        if (str === null || str === undefined) return "";
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    function t(key, vars, fallback) {
        if (global.I18n && typeof global.I18n.t === "function") {
            return global.I18n.t(key, vars, fallback);
        }
        if (global.App && typeof global.App.t === "function") {
            return global.App.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function notify(msg, type) {
        const text = msg === null || msg === undefined ? "" : String(msg);
        if (global.App && typeof global.App.showToast === "function") {
            global.App.showToast(text, type || "info");
        } else if (typeof global.showToast === "function") {
            global.showToast(text, type || "info");
        }
    }

    function getEl(id) {
        if (typeof document === "undefined" || !document.getElementById) return null;
        return document.getElementById(id);
    }

    function getVal(id, fallback = "") {
        const el = getEl(id);
        return el ? el.value : fallback;
    }

    function setVal(id, val) {
        const el = getEl(id);
        if (el) el.value = val;
    }

    function formatApiError(payload, fallback) {
        if (payload && typeof payload === "object") {
            if (typeof payload.detail === "string" && payload.detail.trim()) {
                return payload.detail.trim();
            }
            if (Array.isArray(payload.detail) && payload.detail.length > 0) {
                const parts = payload.detail.map((item) => {
                    if (typeof item === "string") return item;
                    if (item && typeof item === "object") {
                        const loc = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
                        const msg = item.msg || item.message || String(item);
                        return loc ? `${loc}: ${msg}` : String(msg);
                    }
                    return String(item);
                }).filter(Boolean);
                if (parts.length > 0) return parts.join("; ");
            }
            if (typeof payload.error === "string" && payload.error.trim()) {
                return payload.error.trim();
            }
            if (typeof payload.message === "string" && payload.message.trim()) {
                return payload.message.trim();
            }
        } else if (typeof payload === "string" && payload.trim()) {
            return payload.trim();
        }
        if (typeof fallback === "number") {
            return `Error HTTP ${fallback || 0}`;
        }
        return fallback !== undefined ? fallback : "Error HTTP 0";
    }

    function hasControlChars(str) {
        const text = str === null || str === undefined ? "" : String(str);
        for (let i = 0; i < text.length; i++) {
            const code = text.charCodeAt(i);
            if (code < 32 || code === 127) return true;
        }
        return false;
    }

    function validateCommand(val, { maxLen = 512, label = "Comando", i18nPrefix = "" } = {}) {
        const raw = val === null || val === undefined ? "" : String(val);
        if (hasControlChars(raw)) {
            const key = i18nPrefix ? `${i18nPrefix}.cmd_control_chars` : "common.cmd_control_chars";
            return {
                ok: false,
                error: t(key, { label }, `${label} no puede contener saltos de línea ni caracteres de control.`)
            };
        }
        const trimmed = raw.trim();
        if (trimmed.length > maxLen) {
            const key = i18nPrefix ? `${i18nPrefix}.cmd_too_long` : "common.cmd_too_long";
            return {
                ok: false,
                error: t(key, { label, maxLen }, `${label} no puede superar los ${maxLen} caracteres.`)
            };
        }
        return { ok: true, value: trimmed };
    }

    function validateStrictInt(raw, { min, max, label = "Valor", i18nPrefix = "" } = {}) {
        if (typeof raw === "boolean" || raw === null || raw === undefined) {
            const key = i18nPrefix ? `${i18nPrefix}.int_invalid` : "common.int_invalid";
            return {
                ok: false,
                error: t(key, { label, min, max }, `${label} debe ser un número entero entre ${min} y ${max}.`)
            };
        }
        const cleaned = String(raw).trim();
        if (!/^\d+$/.test(cleaned)) {
            const key = i18nPrefix ? `${i18nPrefix}.int_invalid` : "common.int_invalid";
            return {
                ok: false,
                error: t(key, { label, min, max }, `${label} debe ser un número entero entre ${min} y ${max}.`)
            };
        }
        const num = Number(cleaned);
        if (!Number.isSafeInteger(num) || num < min || num > max) {
            const key = i18nPrefix ? `${i18nPrefix}.int_range` : "common.int_range";
            return {
                ok: false,
                error: t(key, { label, min, max }, `${label} debe estar entre ${min} y ${max}.`)
            };
        }
        return { ok: true, value: num };
    }

    function askConfirm(opts) {
        if (global.App && typeof global.App.confirm === "function") {
            return Promise.resolve(global.App.confirm(opts)).then(Boolean);
        }
        if (typeof global.confirm === "function") {
            const promptText = (opts && typeof opts === "object")
                ? (opts.message || opts.title || "¿Confirmar acción?")
                : String(opts || "¿Confirmar acción?");
            return Promise.resolve(Boolean(global.confirm(promptText)));
        }
        return Promise.resolve(false);
    }

    global.ArkUtils = {
        escapeHtml,
        t,
        notify,
        getEl,
        getVal,
        setVal,
        formatApiError,
        hasControlChars,
        validateCommand,
        validateStrictInt,
        askConfirm
    };
})(typeof window !== "undefined" ? window : globalThis);

function escapeHtml(str) {
    return (typeof window !== "undefined" ? window : globalThis).ArkUtils.escapeHtml(str);
}

// ARK Server Manager Main Client Script
let currentInstanceId = (typeof localStorage !== "undefined" && localStorage.getItem("ark_active_instance")) || "main";
let clusterData = null;

function syncInstanceCookie(instanceId) {
    if (typeof document === "undefined") return;
    const cleaned = (typeof instanceId === "string") ? instanceId.trim() : "";
    const safeId = /^[a-zA-Z0-9_-]{1,64}$/.test(cleaned) ? cleaned : "main";
    document.cookie = `ark_instance=${encodeURIComponent(safeId)}; path=/; SameSite=Lax`;
}

function resolveActiveInstanceId() {
    if (typeof window !== "undefined" && window.App && typeof window.App.getInstanceId === "function") {
        const fromApp = window.App.getInstanceId();
        if (typeof fromApp === "string" && fromApp.trim()) return fromApp.trim();
    }
    if (typeof currentInstanceId === "string" && currentInstanceId.trim()) {
        return currentInstanceId.trim();
    }
    if (typeof document !== "undefined") {
        const shell = document.getElementById("app-shell");
        const attr = shell ? shell.getAttribute("data-active-instance") : null;
        if (attr && attr.trim()) return attr.trim();
    }
    return "main";
}

function isSameOriginUrl(rawUrl) {
    if (rawUrl === undefined || rawUrl === null || rawUrl === "") return true;
    const urlStr = typeof rawUrl === "string"
        ? rawUrl
        : (typeof rawUrl === "object" && typeof rawUrl.url === "string" ? rawUrl.url : String(rawUrl));
    const trimmed = urlStr.trim();
    if (!trimmed) return true;

    const baseOrigin = (typeof window !== "undefined" && window.location && window.location.origin)
        ? window.location.origin
        : null;

    if (!baseOrigin || baseOrigin === "null") {
        return trimmed.startsWith("/") && !trimmed.startsWith("//");
    }

    try {
        const parsed = new URL(trimmed, baseOrigin);
        return parsed.origin === baseOrigin;
    } catch (_) {
        return false;
    }
}

function buildHeadersWithInstance(headersInit, instanceId) {
    if (typeof Headers !== "undefined") {
        const headers = new Headers(headersInit || undefined);
        if (!headers.has("X-Ark-Instance")) {
            headers.set("X-Ark-Instance", instanceId);
        }
        return headers;
    }
    const result = {};
    let hasInstance = false;
    if (Array.isArray(headersInit)) {
        for (const pair of headersInit) {
            if (!Array.isArray(pair) || pair.length < 2) continue;
            const k = String(pair[0]);
            if (k.toLowerCase() === "x-ark-instance") hasInstance = true;
            result[k] = pair[1];
        }
    } else if (headersInit && typeof headersInit === "object") {
        for (const k of Object.keys(headersInit)) {
            if (k.toLowerCase() === "x-ark-instance") hasInstance = true;
            result[k] = headersInit[k];
        }
    }
    if (!hasInstance) {
        result["X-Ark-Instance"] = instanceId;
    }
    return result;
}

(function installInstanceHttpInterceptor() {
    const root = typeof window !== "undefined" ? window : globalThis;
    if (!root || root.__arkInstanceHttpWrapped) return;
    root.__arkInstanceHttpWrapped = true;

    syncInstanceCookie(currentInstanceId);

    if (typeof root.fetch === "function") {
        const originalFetch = root.fetch;
        root.fetch = function wrappedArkFetch(input, init) {
            const isRequestObj = Boolean(input && typeof input === "object" && typeof input.url === "string");
            const targetUrl = isRequestObj ? input.url : input;
            if (!isSameOriginUrl(targetUrl)) {
                return originalFetch.call(this, input, init);
            }

            const instanceId = resolveActiveInstanceId();
            const hasInitHeaders = Boolean(init && init.headers !== undefined);

            if (isRequestObj && typeof Request !== "undefined" && input instanceof Request) {
                if (hasInitHeaders) {
                    const nextInit = Object.assign({}, init, {
                        headers: buildHeadersWithInstance(init.headers, instanceId)
                    });
                    return originalFetch.call(this, input, nextInit);
                }
                const nextReq = new Request(input, {
                    headers: buildHeadersWithInstance(input.headers, instanceId)
                });
                return originalFetch.call(this, nextReq, init);
            }

            const baseHeaders = hasInitHeaders
                ? init.headers
                : (isRequestObj ? input.headers : undefined);
            const nextInit = Object.assign({}, init || {}, {
                headers: buildHeadersWithInstance(baseHeaders, instanceId)
            });
            return originalFetch.call(this, input, nextInit);
        };
    }

    if (typeof XMLHttpRequest !== "undefined" && XMLHttpRequest.prototype) {
        const origOpen = XMLHttpRequest.prototype.open;
        const origSetRequestHeader = XMLHttpRequest.prototype.setRequestHeader;
        const origSend = XMLHttpRequest.prototype.send;

        XMLHttpRequest.prototype.open = function wrappedArkXhrOpen(method, url) {
            this.__arkTargetUrl = url;
            this.__arkHasInstanceHeader = false;
            return origOpen.apply(this, arguments);
        };

        XMLHttpRequest.prototype.setRequestHeader = function wrappedArkXhrSetHeader(name, value) {
            if (typeof name === "string" && name.toLowerCase() === "x-ark-instance") {
                this.__arkHasInstanceHeader = true;
            }
            return origSetRequestHeader.apply(this, arguments);
        };

        XMLHttpRequest.prototype.send = function wrappedArkXhrSend() {
            if (!this.__arkHasInstanceHeader && isSameOriginUrl(this.__arkTargetUrl)) {
                origSetRequestHeader.call(this, "X-Ark-Instance", resolveActiveInstanceId());
                this.__arkHasInstanceHeader = true;
            }
            return origSend.apply(this, arguments);
        };
    }
})();

// --- Lazy Tab Loading & SSR Hydration ---
const _loadedTabsByInstance = new Map();

function getLoadedTabSet(instanceId) {
    const key = instanceId || currentInstanceId || "main";
    if (!_loadedTabsByInstance.has(key)) {
        _loadedTabsByInstance.set(key, new Set());
    }
    return _loadedTabsByInstance.get(key);
}

function isTabLoaded(tabId, instanceId) {
    return getLoadedTabSet(instanceId).has(tabId);
}

function markTabLoaded(tabId, instanceId) {
    getLoadedTabSet(instanceId).add(tabId);
}

function resetTabLoadCache(instanceId) {
    if (instanceId) {
        _loadedTabsByInstance.delete(instanceId);
    } else {
        _loadedTabsByInstance.clear();
    }
}

function getActiveTabId() {
    if (typeof document === "undefined") return "console";
    const activePane = document.querySelector(".tab-pane.active");
    if (activePane && activePane.id && activePane.id.startsWith("tab-")) {
        return activePane.id.substring(4);
    }
    const shell = document.getElementById("app-shell");
    const viewMode = shell ? shell.getAttribute("data-view-mode") : "hub";
    return viewMode === "hub" ? "cluster" : "console";
}

function readSsrJson(elementId) {
    if (typeof document === "undefined") return null;
    const el = document.getElementById(elementId);
    if (!el || !el.textContent) return null;
    const raw = el.textContent.trim();
    if (!raw) return null;
    try {
        return JSON.parse(raw);
    } catch (_) {
        return null;
    }
}

function hydrateFromSsrPayloads() {
    const root = typeof window !== "undefined" ? window : globalThis;
    const stats = readSsrJson("initial-stats-json");
    const cfg = readSsrJson("initial-cfg-json");
    const ctx = readSsrJson("initial-ark-ctx-json");
    root.ArkInitialData = { stats, cfg, ctx };

    if (typeof document === "undefined") return;
    if (stats && typeof stats === "object") {
        const setTxt = (id, val) => {
            if (val === undefined || val === null || val === "") return;
            const el = document.getElementById(id);
            if (el) el.textContent = String(val);
        };
        if (stats.metrics && typeof stats.metrics === "object") {
            if (stats.metrics.uptime_formatted) setTxt("top-server-uptime", stats.metrics.uptime_formatted);
            if (stats.metrics.cpu_percent !== undefined) setTxt("top-server-cpu", `${stats.metrics.cpu_percent} %`);
            if (stats.metrics.ark_ram_gb !== undefined) {
                const ramTot = stats.metrics.ram_total_gb;
                setTxt("top-server-ark-memory", ramTot ? `${stats.metrics.ark_ram_gb} / ${ramTot} GB` : `${stats.metrics.ark_ram_gb} GB`);
            }
            const appDisk = stats.metrics.app_disk_used_gb;
            const diskQuota = Number(stats.metrics.disk_quota_gb || 0);
            if (appDisk !== undefined && diskQuota > 0) {
                setTxt("top-server-disk", `${appDisk} / ${diskQuota} GB`);
            } else if (appDisk !== undefined) {
                setTxt("top-server-disk", `${appDisk} GB`);
            } else if (stats.metrics.disk_used_gb !== undefined && stats.metrics.disk_total_gb !== undefined) {
                setTxt("top-server-disk", `${stats.metrics.disk_used_gb} / ${stats.metrics.disk_total_gb} GB`);
            }
        }
        if (stats.session_name) setTxt("top-server-name", stats.session_name);
        if (stats.world) setTxt("top-server-map", stats.world);
        if (stats.server_port) setTxt("top-server-port", `${stats.server_port} (UDP)`);
        if (stats.rcon_port) setTxt("top-server-rcon", `:${stats.rcon_port}`);
    }
}

// Inicialización
document.addEventListener("DOMContentLoaded", () => {
    if (window.I18n && typeof window.I18n.init === "function") {
        window.I18n.init();
    }

    // Scroll horizontal con la rueda del ratón en la barra de pestañas
    const navTabsContainer = document.querySelector(".nav-tabs");
    if (navTabsContainer) {
        navTabsContainer.addEventListener("wheel", (e) => {
            if (e.deltaY !== 0) {
                e.preventDefault();
                navTabsContainer.scrollLeft += e.deltaY;
            }
        }, { passive: false });
    }

    initTabs();
    hydrateFromSsrPayloads();

    // Determinar vista inicial y pestaña activa visible
    const shell = document.getElementById("app-shell");
    const viewMode = shell ? shell.getAttribute("data-view-mode") : "hub";
    const hash = window.location.hash ? window.location.hash.substring(1) : "";
    const savedTab = hash || localStorage.getItem("ark_active_tab");
    const initialTab = viewMode === "hub"
        ? "cluster"
        : ((savedTab && savedTab !== "console" && document.getElementById(`tab-${savedTab}`)) ? savedTab : "console");

    if (viewMode === "server") {
        if (window.ArkConsole && typeof window.ArkConsole.init === "function") {
            window.ArkConsole.init();
        } else if (typeof initWebSocket === "function") {
            initWebSocket();
            if (typeof initConsoleHistory === "function") initConsoleHistory();
        }
        if (window.ArkMetrics && typeof window.ArkMetrics.initPolling === "function") {
            window.ArkMetrics.initPolling();
        } else if (typeof initMetricsPolling === "function") {
            initMetricsPolling();
        }
        if (initialTab === "metrics") {
            if (window.ArkMetrics && typeof window.ArkMetrics.initChart === "function") {
                window.ArkMetrics.initChart();
            } else if (typeof initChart === "function") {
                initChart();
            }
        }
    }

    // Iniciar/detener el polling de métricas de servidor al entrar o salir desde el Hub
    window.addEventListener("ark:view-mode-change", (ev) => {
        const nextMode = ev && ev.detail ? ev.detail.mode : "";
        if (nextMode === "server") {
            if (!window.__arkConsoleInitialized) {
                window.__arkConsoleInitialized = true;
                if (window.ArkConsole && typeof window.ArkConsole.init === "function") {
                    window.ArkConsole.init();
                } else if (typeof initWebSocket === "function") {
                    initWebSocket();
                    if (typeof initConsoleHistory === "function") initConsoleHistory();
                }
            }
            if (window.ArkMetrics && typeof window.ArkMetrics.initPolling === "function") {
                window.ArkMetrics.initPolling();
            } else if (typeof initMetricsPolling === "function") {
                initMetricsPolling();
            }
        } else if (nextMode === "hub") {
            if (window.ArkMetrics && typeof window.ArkMetrics.stopPolling === "function") {
                window.ArkMetrics.stopPolling();
            }
        }
    });

    // Única llamada inicial a /api/cluster/instances (delegada a ArkHub si está disponible)
    loadClusterInstances();

    // Activar pestaña visible y cargar SOLO sus datos (el resto se carga en switchTab)
    switchTab(initialTab);
});

// --- Pestañas ---
function initTabs() {
    const navItems = document.querySelectorAll(".nav-btn, .nav-item");
    navItems.forEach(item => {
        item.addEventListener("click", (e) => {
            const tabId = item.getAttribute("data-tab");
            if (!tabId) return;
            e.preventDefault();
            switchTab(tabId);
        });
    });
}

function loadTabData(tabId, options) {
    if (!tabId) return;
    const opts = options || {};
    const force = Boolean(opts.force);
    const shouldLoad = force || !isTabLoaded(tabId, currentInstanceId);

    if (tabId === "metrics") {
        if (window.ArkMetrics) {
            if (typeof window.ArkMetrics.getChart === "function" && !window.ArkMetrics.getChart()) {
                if (typeof window.ArkMetrics.initChart === "function") window.ArkMetrics.initChart();
            } else if (typeof window.ArkMetrics.resize === "function") {
                window.ArkMetrics.resize();
            }
            if (shouldLoad && typeof window.ArkMetrics.fetchOnce === "function") {
                markTabLoaded(tabId, currentInstanceId);
                window.ArkMetrics.fetchOnce();
            }
        } else {
            if (typeof initChart === "function") initChart();
            if (shouldLoad && typeof fetchMetricsOnce === "function") {
                markTabLoaded(tabId, currentInstanceId);
                fetchMetricsOnce();
            }
        }
    }

    if (tabId === "players" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkPlayers && typeof window.ArkPlayers.loadPlayers === "function") {
            window.ArkPlayers.loadPlayers();
        } else if (typeof loadPlayers === "function") {
            loadPlayers();
        }
    }

    if (tabId === "tasks" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkTasks && typeof window.ArkTasks.loadTaskSettings === "function") {
            window.ArkTasks.loadTaskSettings();
        } else if (typeof loadTaskSettings === "function") {
            loadTaskSettings();
        }
    }

    if (tabId === "backups" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkBackups && typeof window.ArkBackups.loadBackups === "function") {
            window.ArkBackups.loadBackups();
        } else if (typeof loadBackups === "function") {
            loadBackups();
        }
    }

    if (tabId === "webhooks" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkWebhooks && typeof window.ArkWebhooks.loadWebhookSettings === "function") {
            window.ArkWebhooks.loadWebhookSettings();
        } else if (typeof loadWebhookSettings === "function") {
            loadWebhookSettings();
        }
    }

    if (tabId === "cluster") {
        if (force || !isTabLoaded("cluster:instances", currentInstanceId)) {
            loadClusterInstances();
        }
        if (force || !isTabLoaded("cluster:tributes", currentInstanceId)) {
            markTabLoaded("cluster:tributes", currentInstanceId);
            loadClusterTributes();
        }
    }

    if (tabId === "mods" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkMods && typeof window.ArkMods.loadMods === "function") {
            window.ArkMods.loadMods();
        } else if (typeof loadMods === "function") {
            loadMods();
        }
    }

    if (tabId === "console" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        loadActivityLogs();
    }

    if (tabId === "logs" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkLogs && typeof window.ArkLogs.loadLogs === "function") {
            window.ArkLogs.loadLogs();
        }
    }

    if (tabId === "users" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        window.ArkUsers && typeof window.ArkUsers.loadUsersTab === "function" && window.ArkUsers.loadUsersTab();
    }

    if (tabId === "notifications" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        window.ArkNotifications && typeof window.ArkNotifications.load === "function" && window.ArkNotifications.load();
    }

    if (window.ArkMonitor) {
        if (tabId === "monitor" && typeof window.ArkMonitor.start === "function") {
            window.ArkMonitor.start();
        } else if (typeof window.ArkMonitor.stop === "function") {
            window.ArkMonitor.stop();
        }
    }

    if (tabId === "settings" && shouldLoad) {
        markTabLoaded(tabId, currentInstanceId);
        if (window.ArkSettings && typeof window.ArkSettings.loadSettings === "function") {
            window.ArkSettings.loadSettings();
        } else if (typeof loadSettings === "function") {
            loadSettings();
        }
    }

    if (tabId === "files") {
        if (typeof Files !== "undefined") {
            if (typeof Files.init === "function") Files.init();
            if (shouldLoad) {
                markTabLoaded(tabId, currentInstanceId);
                Files.loadDirectory(Files.currentPath || "");
            }
        }
    } else {
        if (typeof Files !== "undefined" && Files.hideContextMenu) {
            Files.hideContextMenu();
        }
    }
}

function switchTab(tabId, options) {
    if (!tabId) return;
    const targetPane = document.getElementById(`tab-${tabId}`);
    if (!targetPane) return;

    document.querySelectorAll(".nav-btn, .nav-item").forEach(el => el.classList.remove("active"));
    document.querySelectorAll(".tab-pane").forEach(el => el.classList.remove("active"));

    const navLink = document.querySelector(`.nav-btn[data-tab="${tabId}"], .nav-item[data-tab="${tabId}"]`);

    if (navLink) navLink.classList.add("active");
    if (tabId === "cluster") {
        const hubServersBtn = document.getElementById("hub-nav-servers");
        if (hubServersBtn) hubServersBtn.classList.add("active");
    }
    targetPane.classList.add("active");

    localStorage.setItem("ark_active_tab", tabId);
    if (window.history.replaceState) {
        window.history.replaceState(null, null, `#${tabId}`);
    }

    loadTabData(tabId, options);
}

// --- Controles de Servidor ---
function _lockConsolePowerButtons(startDisabled, stopDisabled, restartDisabled) {
    const apply = (id, dis) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.disabled = Boolean(dis);
        el.style.opacity = dis ? "0.45" : "";
        el.style.cursor = dis ? "not-allowed" : "";
    };
    apply("btn-server-start", startDisabled);
    apply("btn-server-stop", stopDisabled);
    apply("btn-server-restart", restartDisabled);
}

async function startServer() {
    if (currentInstanceId && currentInstanceId !== "main") {
        return startClusterInstance(currentInstanceId);
    }
    _lockConsolePowerButtons(true, false, true);
    showToast("Iniciando servidor de ARK...", "info");
    try {
        const res = await fetch("/api/server/start", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("Servidor de ARK arrancado.", "success");
        } else {
            _lockConsolePowerButtons(false, true, true);
            showToast(data.error || data.detail || "No se pudo iniciar el servidor.", "error");
        }
    } catch (_) {
        _lockConsolePowerButtons(false, true, true);
        showToast("Error de red al iniciar el servidor.", "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

async function stopServer() {
    if (currentInstanceId && currentInstanceId !== "main") {
        return stopClusterInstance(currentInstanceId);
    }
    const ok = await App.confirm({
        title: "Detener Servidor",
        message: "¿Deseas detener el servidor de ARK? Se guardará el estado del mundo (SaveWorld) antes de apagar.",
        confirmText: "Detener Servidor",
        danger: true
    });
    if (!ok) return;
    _lockConsolePowerButtons(true, true, true);
    showToast("Deteniendo servidor...", "info");
    try {
        const res = await fetch("/api/server/stop", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("Servidor detenido.", "success");
            _lockConsolePowerButtons(false, true, true);
        } else {
            showToast(data.error || data.detail || "No se pudo detener el servidor.", "error");
        }
    } catch (_) {
        showToast("Error de red al detener el servidor.", "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

async function restartServer() {
    if (currentInstanceId && currentInstanceId !== "main") {
        return restartClusterInstance(currentInstanceId);
    }
    const ok = await App.confirm({
        title: "Reiniciar Servidor",
        message: "¿Deseas reiniciar el servidor de ARK inmediatamente? Se guardará el progreso antes del reinicio.",
        confirmText: "Reiniciar Ahora",
        warning: true
    });
    if (!ok) return;
    _lockConsolePowerButtons(true, true, true);
    showToast("Reiniciando servidor...", "info");
    try {
        const res = await fetch("/api/server/restart", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("Servidor reiniciándose...", "success");
        } else {
            showToast(data.error || data.detail || "No se pudo reiniciar el servidor.", "error");
        }
    } catch (_) {
        showToast("Error de red al reiniciar el servidor.", "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

// --- Acciones Rápidas de ARK ---
async function triggerDinoWipe() {
    const ok = await App.confirm({
        title: "Limpieza de Dinos (Dino Wipe)",
        message: "¿Ejecutar DestroyWildDinos? Todos los dinosaurios salvajes desaparecerán para regenerar nueva fauna.",
        confirmText: "Ejecutar Dino Wipe",
        warning: true
    });
    if (!ok) return;
    showToast("Ejecutando Dino Wipe...", "info");
    const url = (currentInstanceId && currentInstanceId !== "main")
        ? `/api/cluster/instances/${currentInstanceId}/command`
        : "/api/server/dinowipe";
    const body = (currentInstanceId && currentInstanceId !== "main")
        ? JSON.stringify({ command: "DestroyWildDinos" })
        : undefined;
    try {
        const res = await fetch(url, {
            method: "POST",
            headers: body ? { "Content-Type": "application/json" } : undefined,
            body: body
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("¡Dino Wipe completado con éxito!", "success");
        } else {
            showToast(data.error || data.detail || "No se pudo ejecutar Dino Wipe (¿servidor apagado o sin RCON?).", "error");
        }
    } catch (_) {
        showToast("Error de red al ejecutar Dino Wipe.", "error");
    }
}

async function triggerSaveWorld() {
    showToast("Guardando estado del mundo...", "info");
    const url = (currentInstanceId && currentInstanceId !== "main")
        ? `/api/cluster/instances/${currentInstanceId}/command`
        : "/api/server/saveworld";
    const body = (currentInstanceId && currentInstanceId !== "main")
        ? JSON.stringify({ command: "SaveWorld" })
        : undefined;
    try {
        const res = await fetch(url, {
            method: "POST",
            headers: body ? { "Content-Type": "application/json" } : undefined,
            body: body
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("Mundo guardado en disco.", "success");
        } else {
            showToast(data.error || data.detail || "No se pudo guardar el mundo (¿servidor apagado o sin RCON?).", "error");
        }
    } catch (_) {
        showToast("Error de red al guardar el mundo.", "error");
    }
}

async function triggerBroadcast() {
    const msg = await App.prompt({
        title: "Anuncio Broadcast In-Game",
        message: "Escribe el mensaje flotante para enviar en vivo a todos los jugadores:",
        placeholder: "ej: Reinicio en 10 minutos por mantenimiento...",
        confirmText: "Enviar Anuncio"
    });
    if (!msg || !msg.trim()) return;
    const url = (currentInstanceId && currentInstanceId !== "main")
        ? `/api/cluster/instances/${currentInstanceId}/command`
        : "/api/server/broadcast";
    const body = (currentInstanceId && currentInstanceId !== "main")
        ? JSON.stringify({ command: `ServerChat ${msg}` })
        : JSON.stringify({ message: msg });
    try {
        const res = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: body
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast("Aviso enviado a los jugadores.", "success");
        } else {
            showToast(data.error || data.detail || "No se pudo enviar el aviso (¿servidor apagado o sin RCON?).", "error");
        }
    } catch (_) {
        showToast("Error de red al enviar el aviso.", "error");
    }
}

// --- Diálogos modales y notificaciones ---
const App = {
  escapeHtml,

  t(key, vars, fallback) {
    if (window.I18n && typeof window.I18n.t === 'function') {
      return window.I18n.t(key, vars, fallback);
    }
    return fallback !== undefined ? fallback : key;
  },

  getInstanceId() {
    if (typeof currentInstanceId === 'string' && currentInstanceId.trim()) {
      return currentInstanceId.trim();
    }
    if (typeof document !== 'undefined') {
      const shell = document.getElementById('app-shell');
      const attr = shell ? shell.getAttribute('data-active-instance') : null;
      if (attr && attr.trim()) return attr.trim();
    }
    return 'main';
  },

  copyToClipboard(text, successMessage) {
    if (!text) return Promise.resolve(false);
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      return navigator.clipboard.writeText(text).then(() => {
        if (successMessage) this.showToast(successMessage, 'success');
        return true;
      }).catch(() => {
        this.showToast(String(text), 'info');
        return false;
      });
    }
    this.showToast(String(text), 'info');
    return Promise.resolve(false);
  },

  showToast(message, type = 'info') {
    let container = document.getElementById('toast-container');
    if (!container) {
      container = document.createElement('div');
      container.id = 'toast-container';
      container.className = 'toast-container';
      container.style.cssText = 'position:fixed; bottom:20px; right:20px; z-index:9999; display:flex; flex-direction:column; gap:8px;';
      document.body.appendChild(container);
    }
    while (container.children.length >= 4) {
      container.removeChild(container.firstChild);
    }
    const typeStyles = {
      success: { bg: '#238636', border: '#2ea043' },
      danger:  { bg: '#da3633', border: '#f85149' },
      error:   { bg: '#da3633', border: '#f85149' },
      warning: { bg: '#9e6a03', border: '#d29922' },
      info:    { bg: '#1f6feb', border: '#388bfd' },
    };
    const style = typeStyles[type] || typeStyles.info;
    const toast = document.createElement('div');
    toast.style.cssText = `
      background: ${style.bg};
      border: 1px solid ${style.border};
      color: white;
      padding: 10px 16px;
      border-radius: 6px;
      font-size: 0.85rem;
      font-weight: 500;
      box-shadow: 0 4px 12px rgba(0,0,0,0.5);
      animation: fadeIn 0.15s ease-out;
      max-width: 340px;
      word-break: break-word;
    `;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transition = 'opacity 0.25s ease';
      setTimeout(() => toast.remove(), 250);
    }, 3500);
  },

  ensureConfirmModal() {
    let modal = document.getElementById('modal-app-confirm');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.className = 'modal-backdrop modal-dialog-backdrop';
    modal.id = 'modal-app-confirm';
    modal.style.zIndex = '2200';
    modal.innerHTML = `
      <div class="modal-box modal-dialog-box" style="max-width: 480px;">
        <div class="modal-header" style="padding: 16px 20px; border-bottom: 1px solid #30363d;">
          <div style="display: flex; align-items: center; gap: 12px;">
            <div id="modal-confirm-icon" style="width: 36px; height: 36px; border-radius: 8px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;"></div>
            <h3 id="modal-confirm-title-text" style="font-size: 1.05rem; font-weight: 600; color: #f0f6fc; margin: 0;">Confirmación</h3>
          </div>
          <button class="action-icon-btn" id="modal-confirm-btn-close" type="button" aria-label="Cerrar">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>
        </div>
        <div class="modal-body" style="padding: 20px;">
          <div id="modal-confirm-message" style="font-size: 0.92rem; line-height: 1.6; color: #cbd5e1; white-space: pre-line; word-break: break-word;"></div>
        </div>
        <div class="modal-footer" style="padding: 14px 20px; border-top: 1px solid #30363d; display: flex; justify-content: flex-end; gap: 10px;">
          <button type="button" class="btn btn-outline" id="modal-confirm-btn-cancel">Cancelar</button>
          <button type="button" class="btn btn-danger" id="modal-confirm-btn-ok">Confirmar</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    return modal;
  },

  ensurePromptModal() {
    let modal = document.getElementById('modal-app-prompt');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.className = 'modal-backdrop modal-dialog-backdrop';
    modal.id = 'modal-app-prompt';
    modal.style.zIndex = '2200';
    modal.innerHTML = `
      <div class="modal-box modal-dialog-box" style="max-width: 480px;">
        <div class="modal-header" style="padding: 16px 20px; border-bottom: 1px solid #30363d;">
          <div style="display: flex; align-items: center; gap: 12px;">
            <div id="modal-prompt-icon" style="width: 36px; height: 36px; border-radius: 8px; background: rgba(56, 139, 253, 0.15); border: 1px solid rgba(56, 139, 253, 0.3); display: flex; align-items: center; justify-content: center; flex-shrink: 0;">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#58a6ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>
            </div>
            <h3 id="modal-prompt-title-text" style="font-size: 1.05rem; font-weight: 600; color: #f0f6fc; margin: 0;">Entrada Requerida</h3>
          </div>
          <button class="action-icon-btn" id="modal-prompt-btn-close" type="button" aria-label="Cerrar">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>
        </div>
        <div class="modal-body" style="padding: 20px;">
          <div id="modal-prompt-message" style="font-size: 0.92rem; line-height: 1.5; color: #cbd5e1; margin-bottom: 14px; white-space: pre-line; word-break: break-word;"></div>
          <div class="form-group" style="margin-bottom: 0;">
            <input type="text" class="form-input" id="modal-prompt-input" autocomplete="off" spellcheck="false" style="font-size: 0.95rem; padding: 9px 12px;">
          </div>
        </div>
        <div class="modal-footer" style="padding: 14px 20px; border-top: 1px solid #30363d; display: flex; justify-content: flex-end; gap: 10px;">
          <button type="button" class="btn btn-outline" id="modal-prompt-btn-cancel">Cancelar</button>
          <button type="button" class="btn btn-primary" id="modal-prompt-btn-ok">Aceptar</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    return modal;
  },

  confirm(options) {
    return new Promise((resolve) => {
      const modal = this.ensureConfirmModal();
      const opts = typeof options === 'string' ? { message: options } : (options || {});
      const isDanger = Boolean(opts.danger || opts.type === 'danger');
      const isWarning = Boolean(opts.warning || opts.type === 'warning');

      const titleEl = document.getElementById('modal-confirm-title-text');
      const iconEl = document.getElementById('modal-confirm-icon');
      const msgEl = document.getElementById('modal-confirm-message');
      const btnOk = document.getElementById('modal-confirm-btn-ok');
      const btnCancel = document.getElementById('modal-confirm-btn-cancel');
      const btnClose = document.getElementById('modal-confirm-btn-close');

      if (titleEl) titleEl.textContent = opts.title || (isDanger ? 'Confirmación requerida' : 'Confirmar Acción');
      if (msgEl) msgEl.textContent = opts.message || '¿Estás seguro de continuar con esta acción?';

      if (btnOk) {
        btnOk.textContent = opts.confirmText || (isDanger ? 'Eliminar' : 'Confirmar');
        btnOk.className = isDanger ? 'btn btn-danger' : (isWarning ? 'btn btn-warning' : 'btn btn-primary');
      }
      if (btnCancel) {
        btnCancel.textContent = opts.cancelText || 'Cancelar';
      }

      if (iconEl) {
        if (isDanger) {
          iconEl.style.background = 'rgba(248, 81, 73, 0.15)';
          iconEl.style.border = '1px solid rgba(248, 81, 73, 0.3)';
          iconEl.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#f85149" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>';
        } else if (isWarning) {
          iconEl.style.background = 'rgba(210, 153, 34, 0.15)';
          iconEl.style.border = '1px solid rgba(210, 153, 34, 0.3)';
          iconEl.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#d29922" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>';
        } else {
          iconEl.style.background = 'rgba(56, 139, 253, 0.15)';
          iconEl.style.border = '1px solid rgba(56, 139, 253, 0.3)';
          iconEl.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#58a6ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>';
        }
      }

      let resolved = false;
      const finish = (result) => {
        if (resolved) return;
        resolved = true;
        modal.classList.remove('open');
        window.removeEventListener('keydown', onKeyDown);
        resolve(result);
      };

      const onKeyDown = (e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          finish(false);
        } else if (e.key === 'Enter') {
          if (document.activeElement === btnCancel) {
            e.preventDefault();
            finish(false);
          } else {
            e.preventDefault();
            finish(true);
          }
        }
      };

      if (btnOk) btnOk.onclick = () => finish(true);
      if (btnCancel) btnCancel.onclick = () => finish(false);
      if (btnClose) btnClose.onclick = () => finish(false);
      modal.onclick = (e) => {
        if (e.target === modal) finish(false);
      };

      window.addEventListener('keydown', onKeyDown);
      modal.classList.add('open');

      if (isDanger && btnCancel) {
        btnCancel.focus();
      } else if (btnOk) {
        btnOk.focus();
      }
    });
  },

  prompt(options) {
    return new Promise((resolve) => {
      const modal = this.ensurePromptModal();
      const opts = typeof options === 'string' ? { message: options } : (options || {});
      const titleEl = document.getElementById('modal-prompt-title-text');
      const msgEl = document.getElementById('modal-prompt-message');
      const inputEl = document.getElementById('modal-prompt-input');
      const btnOk = document.getElementById('modal-prompt-btn-ok');
      const btnCancel = document.getElementById('modal-prompt-btn-cancel');
      const btnClose = document.getElementById('modal-prompt-btn-close');

      if (titleEl) titleEl.textContent = opts.title || 'Entrada Requerida';
      if (msgEl) msgEl.textContent = opts.message || '';
      if (inputEl) {
        inputEl.placeholder = opts.placeholder || '';
        inputEl.value = opts.defaultValue || '';
      }
      if (btnOk) btnOk.textContent = opts.confirmText || 'Aceptar';
      if (btnCancel) btnCancel.textContent = opts.cancelText || 'Cancelar';

      let resolved = false;
      const finish = (result) => {
        if (resolved) return;
        resolved = true;
        modal.classList.remove('open');
        window.removeEventListener('keydown', onKeyDown);
        resolve(result);
      };

      const onKeyDown = (e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          finish(null);
        } else if (e.key === 'Enter') {
          e.preventDefault();
          finish(inputEl ? inputEl.value : '');
        }
      };

      if (btnOk) btnOk.onclick = () => finish(inputEl ? inputEl.value : '');
      if (btnCancel) btnCancel.onclick = () => finish(null);
      if (btnClose) btnClose.onclick = () => finish(null);
      modal.onclick = (e) => {
        if (e.target === modal) finish(null);
      };

      window.addEventListener('keydown', onKeyDown);
      modal.classList.add('open');

      if (inputEl) {
        setTimeout(() => {
          inputEl.focus();
          inputEl.select();
        }, 50);
      }
    });
  }
};

window.App = App;
function showToast(message, type = "info") {
  App.showToast(message, type);
}

// --- Clúster y multi-instancia ---

async function loadClusterInstances(forceDirect) {
    markTabLoaded("cluster:instances", currentInstanceId);
    if (!forceDirect && typeof window !== "undefined" && window.ArkHub && typeof window.ArkHub.loadHubCards === "function") {
        try {
            await window.ArkHub.loadHubCards(true);
            if (window.clusterData) {
                clusterData = window.clusterData;
            }
            const mapSelect = document.getElementById("add-inst-map");
            if (mapSelect && clusterData && clusterData.maps && mapSelect.children.length === 0) {
                clusterData.maps.forEach(m => {
                    const opt = document.createElement("option");
                    opt.value = m.id;
                    opt.textContent = `${m.name} (${m.id})`;
                    mapSelect.appendChild(opt);
                });
            }
            return;
        } catch (_) {}
    }
    try {
        const res = await fetch("/api/cluster/instances");
        clusterData = await res.json();
        if (typeof window !== "undefined") window.clusterData = clusterData;
        const instances = clusterData.instances || [];

        // 1. Actualizar el selector en el Header (Condicional: badge si <= 1, selector si > 1)
        const singleBadge = document.getElementById("cluster-single-badge");
        const singleMapName = document.getElementById("cluster-single-map-name");
        const select = document.getElementById("cluster-server-select");

        if (instances.length <= 1) {
            if (singleBadge) {
                singleBadge.style.display = "inline-flex";
                if (singleMapName) {
                    singleMapName.textContent = instances[0] ? (instances[0].name || instances[0].map || instances[0].id) : "Sin servidores";
                }
            }
            if (select) select.style.display = "none";
        } else {
            if (singleBadge) singleBadge.style.display = "none";
            if (select) {
                select.style.display = "inline-block";
                select.innerHTML = "";
                instances.forEach(inst => {
                    const opt = document.createElement("option");
                    opt.value = inst.id;
                    const statusDot = inst.status === "RUNNING" ? "● " : "○ ";
                    let displayName = inst.name;
                    if (inst.is_primary && /servidor\s+prin/i.test(displayName)) {
                        displayName = displayName.replace(/Servidor\s+Prin[cd]ipal/i, "Principal").replace(/\(TheIsland\)/i, "(The Island)");
                        inst.name = displayName;
                    }
                    opt.textContent = `${statusDot}${displayName}`;
                    if (inst.id === currentInstanceId) opt.selected = true;
                    select.appendChild(opt);
                });
            }
        }

        // 2. Actualizar tarjetas de nodos en tab-cluster (delegado a ArkHub si está disponible para no pisar sus botones/KPIs)
        if (window.ArkHub && typeof window.ArkHub.syncFromPayload === "function") {
            window.ArkHub.syncFromPayload(clusterData);
        } else {
        const grid = document.getElementById("cluster-instances-grid");
        if (grid) {
            grid.innerHTML = "";
            let onlineCount = 0;

            if (instances.length === 0) {
                grid.innerHTML = `
                    <div style="text-align: center; padding: 32px; color: var(--text-dim); grid-column: 1 / -1;">
                        No hay mapas registrados en el clúster. Pulsa <strong>Nuevo Mapa</strong> para añadir el primero.
                    </div>
                `;
            }

            instances.forEach(inst => {
                const isOnline = inst.status === "RUNNING";
                if (isOnline) onlineCount++;
                const isSelected = inst.id === currentInstanceId;

                const card = document.createElement("div");
                card.className = "card";
                card.style.padding = "22px 24px";
                card.style.background = isSelected ? "rgba(56, 139, 253, 0.05)" : "var(--bg-subtle)";
                card.style.borderColor = isSelected ? "rgba(56, 139, 253, 0.4)" : "var(--border-color)";

                card.innerHTML = `
                    <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 16px; gap: 12px;">
                        <div>
                            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px;">
                                <h4 style="margin: 0; font-size: 1.05rem; font-weight: 700; color: #f0f6fc;">${escapeHtml(inst.name)}</h4>
                                ${isSelected ? '<span class="badge" style="font-size: 0.68rem; background: #1f6feb; color: #fff; padding: 2px 7px; border-radius: 4px;">Activo en Panel</span>' : ''}
                            </div>
                            <div style="font-size: 0.8rem; color: #8b949e;">
                                Mapa oficial: <code style="color: #79c0ff; background: rgba(56, 139, 253, 0.1); padding: 2px 6px; border-radius: 4px;">${escapeHtml(inst.map)}</code>
                            </div>
                        </div>
                        <span class="status-pill ${isOnline ? 'running' : 'offline'}" style="font-size: 0.74rem; padding: 3px 10px; flex-shrink: 0;">
                            <span class="status-dot"></span>
                            <span>${isOnline ? 'En línea' : 'Detenido'}</span>
                        </span>
                    </div>

                    <div style="background: rgba(13, 17, 23, 0.8); border: 1px solid #30363d; border-radius: 8px; padding: 12px 16px; margin-bottom: 18px; font-size: 0.82rem; display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
                        <div><span style="color: #8b949e;">Puerto Juego:</span> <strong style="color: #f0f6fc;">${escapeHtml(inst.server_port)}/UDP</strong></div>
                        <div><span style="color: #8b949e;">Puerto Query:</span> <strong style="color: #f0f6fc;">${escapeHtml(inst.query_port)}/UDP</strong></div>
                        <div><span style="color: #8b949e;">Puerto RCON:</span> <strong style="color: #f0f6fc;">${escapeHtml(inst.rcon_port)}/TCP</strong></div>
                        <div><span style="color: #8b949e;">Límite Slots:</span> <strong style="color: #f0f6fc;">${escapeHtml(inst.max_players)} max</strong></div>
                        ${inst.public_address ? `<div style="grid-column: 1 / -1; border-top: 1px solid #21262d; padding-top: 6px; margin-top: 2px;"><span style="color: #8b949e;">Playit / Dominio:</span> <code style="color: #4ab885;">${escapeHtml(inst.public_address)}</code></div>` : ''}
                    </div>

                    <div style="display: flex; gap: 10px; align-items: center; margin-top: 4px;">
                        ${isOnline ? `
                            <button class="btn btn-outline" onclick="stopClusterInstance('${escapeHtml(inst.id)}')" style="padding: 7px 14px; font-size: 0.82rem; color: #f85149; border-color: rgba(248, 81, 73, 0.4);">
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>
                                <span>Detener</span>
                            </button>
                            <button class="btn btn-secondary" onclick="restartClusterInstance('${escapeHtml(inst.id)}')" style="padding: 7px 14px; font-size: 0.82rem;">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 4v6h-6"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
                                <span>Reiniciar</span>
                            </button>
                        ` : `
                            <button class="btn btn-success" onclick="startClusterInstance('${escapeHtml(inst.id)}')" style="padding: 7px 16px; font-size: 0.82rem;">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>
                                <span>Iniciar</span>
                            </button>
                        `}
                        <button class="btn btn-primary" onclick="onSwitchClusterServer('${escapeHtml(inst.id)}')" style="padding: 7px 18px; font-size: 0.82rem;">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>
                            <span>Administrar</span>
                        </button>
                        <button class="action-icon-btn" onclick="deleteClusterInstance('${escapeHtml(inst.id)}', '${escapeHtml(inst.name)}')" title="Eliminar del clúster" style="padding: 7px 10px; color: #f85149; border: 1px solid rgba(248, 81, 73, 0.3); border-radius: 6px; margin-left: auto;">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
                        </button>
                    </div>
                `;
                grid.appendChild(card);
            });

            // Resumen superior
            const summaryId = document.getElementById("cluster-summary-id");
            if (summaryId && clusterData.cluster_id) summaryId.textContent = clusterData.cluster_id;
            const summaryNodes = document.getElementById("cluster-summary-nodes");
            if (summaryNodes) summaryNodes.textContent = `${instances.length} (${onlineCount} online)`;
        }
        }

        // 3. Poblador de selector de mapas en el modal
        const mapSelect = document.getElementById("add-inst-map");
        if (mapSelect && clusterData.maps && mapSelect.children.length === 0) {
            clusterData.maps.forEach(m => {
                const opt = document.createElement("option");
                opt.value = m.id;
                opt.textContent = `${m.name} (${m.id})`;
                mapSelect.appendChild(opt);
            });
        }
    } catch (e) {
        console.error("Error cargando instancias del clúster:", e);
    }
}

async function loadClusterTributes() {
    try {
        const res = await fetch("/api/cluster/tributes");
        const data = await res.json();
        const tributes = data.tributes || [];

        const summaryTributes = document.getElementById("cluster-summary-tributes");
        if (summaryTributes) summaryTributes.textContent = `${tributes.length} elementos`;

        const tbody = document.getElementById("cluster-tributes-tbody");
        if (!tbody) return;
        tbody.innerHTML = "";

        if (tributes.length === 0) {
            tbody.innerHTML = `<tr><td colspan="6" style="text-align: center; color: var(--text-dim); padding: 18px;">No hay supervivientes ni tributos en tránsito en la carpeta compartida /clusters.</td></tr>`;
            return;
        }

        tributes.forEach(t => {
            const tr = document.createElement("tr");
            tr.innerHTML = `
                <td><code>${escapeHtml(t.filename)}</code></td>
                <td><span class="badge" style="font-size: 0.72rem;">${t.data_type}</span></td>
                <td>${t.steam_id ? `<code>${t.steam_id}</code>` : '<span style="color:var(--text-dim);">-</span>'}</td>
                <td>${t.size_kb} KB</td>
                <td>${t.updated_at}</td>
                <td style="text-align: right;">
                    <button class="btn btn-danger" style="padding: 3px 8px; font-size: 0.72rem;" onclick="deleteTribute('${t.filename}')" title="Eliminar si está corrupto o atascado">
                        Eliminar
                    </button>
                </td>
            `;
            tbody.appendChild(tr);
        });
    } catch (e) {
        console.error("Error cargando tributos de clúster:", e);
    }
}

function onSwitchClusterServer(instanceId, options) {
    const opts = options || {};
    currentInstanceId = instanceId || "main";
    if (typeof localStorage !== "undefined") {
        localStorage.setItem("ark_active_instance", currentInstanceId);
    }
    syncInstanceCookie(currentInstanceId);
    const appShell = typeof document !== "undefined" ? document.getElementById("app-shell") : null;
    if (appShell) appShell.setAttribute("data-active-instance", currentInstanceId);

    // Sincronizar el select del header
    const select = document.getElementById("cluster-server-select");
    if (select) select.value = instanceId;

    let targetInst = null;
    // Actualizar datos del mapa y puertos en banner superior
    if (clusterData && clusterData.instances) {
        targetInst = clusterData.instances.find(i => i.id === instanceId);
        if (targetInst) {
            const topPort = document.getElementById("top-server-port");
            if (topPort && targetInst.game_port) topPort.textContent = `${targetInst.game_port} (UDP)`;
            const topRcon = document.getElementById("top-server-rcon");
            if (topRcon && targetInst.rcon_port) topRcon.textContent = `${targetInst.rcon_port} (Interno)`;
            const topMap = document.getElementById("top-server-map");
            if (topMap && targetInst.map) topMap.textContent = targetInst.map;
            const mobMap = document.getElementById("banner-mob-map");
            if (mobMap && targetInst.map) mobMap.textContent = targetInst.map;
            const singleMap = document.getElementById("cluster-single-map-name");
            if (singleMap && targetInst.map) singleMap.textContent = targetInst.name || targetInst.map;
            const connectBox = document.getElementById("header-connect-box");
            const connectAddr = document.getElementById("header-connect-addr");
            const pubAddr = (targetInst.public_address || "").trim();
            if (connectBox) {
                if (targetInst.query_port) connectBox.setAttribute("data-query-port", String(targetInst.query_port));
                if (targetInst.server_port) connectBox.setAttribute("data-server-port", String(targetInst.server_port));
                connectBox.setAttribute("data-public-address", pubAddr);
            }
            if (connectAddr) {
                const host = window.location.hostname || "127.0.0.1";
                connectAddr.textContent = pubAddr || `${host}:${targetInst.query_port || 27015}`;
            }
        }
    }

    // Actualizar badges en la cabecera de la terminal
    const termMap = document.getElementById("terminal-map-badge");
    const termRcon = document.getElementById("terminal-rcon-badge");
    if (termMap && targetInst) termMap.textContent = `MAPA: ${targetInst.map || targetInst.name}`;
    if (termRcon && targetInst) termRcon.textContent = `RCON: ${targetInst.rcon_port || 27020}`;

    // Reconectar la consola WebSocket al nodo seleccionado (delegado a console.js)
    const nodeTitle = targetInst ? targetInst.name : instanceId;
    if (window.ArkConsole && typeof window.ArkConsole.reconnect === "function") {
        window.ArkConsole.reconnect(instanceId, nodeTitle);
    } else if (typeof initWebSocket === "function") {
        initWebSocket();
    }

    showToast(`Cambiando contexto a nodo: ${instanceId}`, "info");

    // Invalidar caché de pestañas cargadas para la nueva instancia y recargar SOLO la pestaña activa
    resetTabLoadCache();
    const activeTab = getActiveTabId();
    if (activeTab && !(activeTab === "cluster" && opts.skipClusterReload)) {
        loadTabData(activeTab, { force: true });
    }
    if (!opts.skipAuthRefresh) {
        window.ArkUsers && typeof window.ArkUsers.refreshAuthContext === "function" && window.ArkUsers.refreshAuthContext(currentInstanceId);
    }
    if (!opts.skipClusterReload) {
        loadClusterInstances();
    }
}

async function openAddInstanceModal() {
    const modal = document.getElementById("modal-add-instance");
    if (!modal) return;

    if (!clusterData || !Array.isArray(clusterData.maps) || clusterData.maps.length === 0) {
        try {
            await loadClusterInstances();
        } catch (_) {}
    }

    const mapSelect = document.getElementById("add-inst-map");
    if (mapSelect && clusterData && clusterData.maps) {
        mapSelect.innerHTML = "";
        const existingMaps = (clusterData.instances || []).map(i => i.map);
        
        clusterData.maps.forEach(m => {
            const opt = document.createElement("option");
            opt.value = m.id;
            const inUse = existingMaps.includes(m.id);
            opt.textContent = inUse ? `${m.name} (${m.id}) - [En uso]` : `${m.name} (${m.id})`;
            mapSelect.appendChild(opt);
        });

        // Seleccionar por defecto el primer mapa oficial no agregado
        const unadded = clusterData.maps.find(m => !existingMaps.includes(m.id));
        if (unadded) {
            mapSelect.value = unadded.id;
        } else if (clusterData.maps.length > 0) {
            mapSelect.value = clusterData.maps[0].id;
        }
    }

    if (mapSelect && mapSelect.value) {
        onMapSelectionChange(mapSelect.value);
    }

    const pubAddrInput = document.getElementById("add-inst-public-address");
    if (pubAddrInput) pubAddrInput.value = "";
    const pubGameAddrInput = document.getElementById("add-inst-public-game-address");
    if (pubGameAddrInput) pubGameAddrInput.value = "";

    modal.style.display = "flex";
}

function closeAddInstanceModal() {
    const modal = document.getElementById("modal-add-instance");
    if (modal) modal.style.display = "none";
}

function onMapSelectionChange(mapId) {
    const mapObj = clusterData && clusterData.maps ? clusterData.maps.find(m => m.id === mapId) : null;
    const nameInput = document.getElementById("add-inst-name");
    const portInput = document.getElementById("add-inst-port");
    const queryInput = document.getElementById("add-inst-query");
    const rconInput = document.getElementById("add-inst-rcon");
    const altSaveInput = document.getElementById("add-inst-altsave");

    if (mapObj) {
        if (nameInput) {
            nameInput.value = mapObj.name;
            nameInput.dataset.autofilled = "true";
        }

        let servPort = mapObj.server_port || 7779;
        let qPort = mapObj.query_port || 27016;
        let rcPort = mapObj.rcon_port || 27021;

        if (clusterData && clusterData.instances) {
            const usedServ = clusterData.instances.map(i => i.server_port);
            const usedQ = clusterData.instances.map(i => i.query_port);
            const usedRc = clusterData.instances.map(i => i.rcon_port);
            if ((usedServ.includes(servPort) || usedQ.includes(qPort) || usedRc.includes(rcPort)) && clusterData.suggested_ports) {
                servPort = clusterData.suggested_ports.server_port;
                qPort = clusterData.suggested_ports.query_port;
                rcPort = clusterData.suggested_ports.rcon_port;
            }
        }

        if (portInput) portInput.value = servPort;
        if (queryInput) queryInput.value = qPort;
        if (rconInput) rconInput.value = rcPort;
        if (altSaveInput) altSaveInput.value = mapObj.alt_save_dir || mapId.replace("_P", "");
    }
}

async function submitNewInstance() {
    const name = document.getElementById("add-inst-name").value.trim();
    const map = document.getElementById("add-inst-map").value;
    const portVal = parseInt(document.getElementById("add-inst-port").value);
    const queryVal = parseInt(document.getElementById("add-inst-query").value);
    const rconVal = parseInt(document.getElementById("add-inst-rcon").value);
    const server_port = isNaN(portVal) ? undefined : portVal;
    const query_port = isNaN(queryVal) ? undefined : queryVal;
    const rcon_port = isNaN(rconVal) ? undefined : rconVal;
    const max_players = parseInt(document.getElementById("add-inst-players").value) || 20;
    const alt_save_dir = document.getElementById("add-inst-altsave").value.trim() || map;
    const public_address = (document.getElementById("add-inst-public-address")?.value || "").trim();
    const public_game_address = (document.getElementById("add-inst-public-game-address")?.value || "").trim();

    if (!name) {
        showToast("Por favor ingresa un nombre para el servidor.", "error");
        return;
    }

    const payload = {
        name: name,
        map: map,
        server_port: server_port,
        query_port: query_port,
        rcon_port: rcon_port,
        max_players: max_players,
        alt_save_dir: alt_save_dir,
        public_address: public_address,
        public_game_address: public_game_address
    };

    try {
        const res = await fetch("/api/cluster/instances", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (data.success) {
            showToast(`¡Mapa '${name}' añadido exitosamente al clúster!`, "success");
            closeAddInstanceModal();
            loadClusterInstances();
        } else {
            showToast(data.error || "Error al crear instancia en el clúster.", "error");
        }
    } catch (e) {
        showToast("Error de conexión al añadir mapa.", "error");
    }
}

async function startClusterInstance(instanceId) {
    _lockConsolePowerButtons(true, false, true);
    showToast(`Iniciando mapa ${instanceId}...`, "info");
    try {
        const res = await fetch(`/api/cluster/instances/${instanceId}/start`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast(`Servidor ${instanceId} iniciado.`, "success");
            loadClusterInstances();
        } else {
            _lockConsolePowerButtons(false, true, true);
            showToast(data.error || data.detail || `Error al iniciar ${instanceId}.`, "error");
        }
    } catch (_) {
        _lockConsolePowerButtons(false, true, true);
        showToast(`Error de red al iniciar ${instanceId}.`, "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

async function stopClusterInstance(instanceId) {
    const confirmed = await App.confirm({
        title: "Detener Servidor del Clúster",
        message: `¿Detener ${instanceId}? Se guardará el mundo antes de apagar.`,
        confirmText: "Detener Servidor",
        danger: true
    });
    if (!confirmed) return;

    _lockConsolePowerButtons(true, true, true);
    showToast(`Deteniendo ${instanceId}...`, "info");
    try {
        const res = await fetch(`/api/cluster/instances/${instanceId}/stop`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast(`Servidor ${instanceId} detenido.`, "success");
            _lockConsolePowerButtons(false, true, true);
            loadClusterInstances();
        } else {
            showToast(data.error || data.detail || `No se pudo detener ${instanceId}.`, "error");
        }
    } catch (_) {
        showToast(`Error de red al detener ${instanceId}.`, "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

async function restartClusterInstance(instanceId) {
    const confirmed = await App.confirm({
        title: "Reiniciar Servidor del Clúster",
        message: `¿Reiniciar el mapa ${instanceId} ahora?`,
        confirmText: "Reiniciar",
        warning: true
    });
    if (!confirmed) return;

    _lockConsolePowerButtons(true, true, true);
    showToast(`Reiniciando ${instanceId}...`, "info");
    try {
        const res = await fetch(`/api/cluster/instances/${instanceId}/restart`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showToast(`Reinicio enviado a ${instanceId}.`, "success");
            loadClusterInstances();
        } else {
            showToast(data.error || data.detail || `No se pudo reiniciar ${instanceId}.`, "error");
        }
    } catch (_) {
        showToast(`Error de red al reiniciar ${instanceId}.`, "error");
    } finally {
        if (window.ArkMetrics && typeof window.ArkMetrics.fetchOnce === "function") {
            window.ArkMetrics.fetchOnce();
        }
    }
}

async function deleteClusterInstance(instanceId, name) {
    const confirmed = await App.confirm({
        title: "Eliminar Mapa del Clúster",
        message: `¿Eliminar ${name || instanceId} del clúster? La configuración del nodo será removida.`,
        confirmText: "Eliminar Nodo",
        danger: true
    });
    if (!confirmed) return;

    const res = await fetch(`/api/cluster/instances/${instanceId}`, { method: "DELETE" });
    const data = await res.json();
    if (data.success) {
        showToast(`Mapa ${name || instanceId} eliminado del clúster.`, "info");
        if (currentInstanceId === instanceId) {
            onSwitchClusterServer("main");
        } else {
            loadClusterInstances();
        }
    } else {
        showToast(data.error || "No se pudo eliminar el mapa.", "error");
    }
}

async function startAllCluster() {
    const confirmed = await App.confirm({
        title: "Iniciar Todo el Clúster",
        message: "¿Deseas encender todos los mapas del clúster de forma escalonada?",
        confirmText: "Iniciar Clúster",
        warning: true
    });
    if (!confirmed) return;

    showToast("Iniciando todos los nodos del clúster...", "info");
    try {
        const res = await fetch("/api/cluster/start_all", { method: "POST" });
        if (res.ok) {
            showToast("Comando de inicio global transmitido.", "success");
        } else {
            showToast("No se pudo iniciar todo el clúster.", "error");
        }
    } catch (_) {
        showToast("Error de red al iniciar el clúster.", "error");
    }
    setTimeout(loadClusterInstances, 2000);
}

async function stopAllCluster() {
    const confirmed = await App.confirm({
        title: "Detener Todo el Clúster",
        message: "¿Detener todos los servidores del clúster? Se guardará el progreso en todos los mapas.",
        confirmText: "Detener Todo",
        danger: true
    });
    if (!confirmed) return;

    showToast("Deteniendo todos los servidores...", "info");
    try {
        const res = await fetch("/api/cluster/stop_all", { method: "POST" });
        if (res.ok) {
            showToast("Todos los mapas detenidos.", "success");
        } else {
            showToast("No se pudieron detener todos los servidores.", "error");
        }
    } catch (_) {
        showToast("Error de red al detener el clúster.", "error");
    }
    setTimeout(loadClusterInstances, 2000);
}

async function syncClusterRatesModal() {
    try {
        // 1. Obtener las tasas reales actuales configuradas en el servidor principal
        let curRates = {};
        try {
            const settingsRes = await fetch("/api/settings");
            const settingsData = await settingsRes.json();
            curRates = settingsData.multipliers || {};
        } catch (_) {}

        const xp = curRates.xp || document.getElementById("cfg-xp")?.value || "2.0";
        const taming = curRates.taming || document.getElementById("cfg-taming")?.value || "3.0";
        const harvest = curRates.harvest || document.getElementById("cfg-harvest")?.value || "2.0";

        // 2. Pedir confirmación clara mostrando las tasas exactas a replicar
        const confirmed = await App.confirm({
            title: "Sincronizar Multiplicadores del Clúster",
            message: `¿Deseas replicar las tasas del servidor principal (XP: x${xp}, Tameo: x${taming}, Cosecha: x${harvest}) a TODOS los mapas vinculados del clúster?`,
            confirmText: "Sincronizar Todo",
            warning: true
        });
        if (!confirmed) return;

        showToast("Sincronizando tasas en todos los archivos de configuración...", "info");

        const ratesPayload = {
            xp: xp,
            taming: taming,
            harvest: harvest,
            mating: curRates.mating || document.getElementById("cfg-mating")?.value || "1.0",
            hatch: curRates.hatch || document.getElementById("cfg-hatch")?.value || "3.0",
            mature: curRates.mature || document.getElementById("cfg-mature")?.value || "3.0"
        };

        const res = await fetch("/api/cluster/sync_rates", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rates: ratesPayload })
        });
        const data = await res.json();
        if (data.success) {
            showToast(`¡Multiplicadores sincronizados exitosamente en ${data.synced_nodes} mapas del clúster!`, "success");
        } else {
            showToast(data.error || "Error al sincronizar multiplicadores.", "error");
        }
    } catch (e) {
        showToast("Error de conexión al sincronizar tasas.", "error");
    }
}

async function deleteTribute(filename) {
    const confirmed = await App.confirm({
        title: "Eliminar Archivo de Obelisco",
        message: `¿Eliminar ${filename} de la carpeta compartida del clúster? Usa esto solo si el dato está huérfano o corrupto.`,
        confirmText: "Eliminar Archivo",
        danger: true
    });
    if (!confirmed) return;

    const res = await fetch(`/api/cluster/tributes/${encodeURIComponent(filename)}`, { method: "DELETE" });
    const data = await res.json();
    if (data.success) {
        showToast("Archivo de obelisco eliminado.", "info");
        loadClusterTributes();
    } else {
        showToast("No se pudo eliminar el archivo.", "error");
    }
}



// --- Historial de auditoría (delega a logs.js) ---
function loadActivityLogs() {
    if (window.ArkLogs && typeof window.ArkLogs.loadActivityLogs === "function") {
        return window.ArkLogs.loadActivityLogs();
    }
    return Promise.resolve();
}

function renderActivityLogs(logs) {
    if (window.ArkLogs && typeof window.ArkLogs.renderActivityLogs === "function") {
        return window.ArkLogs.renderActivityLogs(logs);
    }
}

function filterActivityLogs(query) {
    if (window.ArkLogs && typeof window.ArkLogs.filterActivityLogs === "function") {
        return window.ArkLogs.filterActivityLogs(query);
    }
}
