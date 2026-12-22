// --- ARK Server Manager: Módulo de Configuración (GameUserSettings.ini / Game.ini) ---
(function (global) {
    "use strict";

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (message, type) => U().notify(message, type);
    const getEl = (id) => U().getEl(id);
    const extractErrorMessage = (data, fallback) => U().formatApiError(data, fallback);

    const CRASH_LOOP_RULES = [
        {
            key: "crash_max_retries",
            id: "cfg-crash-max-retries",
            min: 1,
            max: 20,
            defaultValue: 3,
            label: "Máximo de reintentos"
        },
        {
            key: "crash_window_seconds",
            id: "cfg-crash-window-seconds",
            min: 30,
            max: 3600,
            defaultValue: 300,
            label: "Ventana de detección (segundos)"
        },
        {
            key: "crash_restart_delay_seconds",
            id: "cfg-crash-restart-delay-seconds",
            min: 5,
            max: 600,
            defaultValue: 15,
            label: "Espera antes de reiniciar (segundos)"
        }
    ];

    function validateCrashLoopFields() {
        const result = {};
        for (const rule of CRASH_LOOP_RULES) {
            const el = getEl(rule.id);
            if (!el) {
                result[rule.key] = rule.defaultValue;
                continue;
            }
            const check = U().validateStrictInt(el.value, { min: rule.min, max: rule.max, label: rule.label });
            if (!check.ok) {
                return { valid: false, error: check.error, field: rule.id };
            }
            result[rule.key] = check.value;
        }
        return { valid: true, values: result };
    }

    function applySettingsData(data) {
        const s = data && typeof data === "object" ? data : {};
        const server = s.server && typeof s.server === "object" ? s.server : {};
        const multipliers = s.multipliers && typeof s.multipliers === "object" ? s.multipliers : {};
        const rules = s.rules && typeof s.rules === "object" ? s.rules : {};
        const crashLoop = s.crash_loop && typeof s.crash_loop === "object" ? s.crash_loop : {};

        // Servidor (identidad, acceso y parámetros del panel)
        const sessionNameEl = getEl("cfg-session-name");
        if (sessionNameEl) {
            sessionNameEl.value = server.session_name != null ? String(server.session_name) : "";
            const worldEl = getEl("cfg-world");
            if (worldEl) worldEl.value = server.world ? String(server.world) : "TheIsland";
            const serverPassEl = getEl("cfg-server-pass");
            if (serverPassEl) serverPassEl.value = server.server_password != null ? String(server.server_password) : "";
            const adminPassEl = getEl("cfg-admin-pass");
            if (adminPassEl) adminPassEl.value = server.admin_password != null ? String(server.admin_password) : "";
            const maxPlayersEl = getEl("cfg-max-players");
            if (maxPlayersEl) maxPlayersEl.value = server.max_players != null ? String(server.max_players) : "20";
            const clusterIdEl = getEl("cfg-cluster-id");
            if (clusterIdEl) clusterIdEl.value = server.cluster_id != null ? String(server.cluster_id) : "";
            const modsEl = getEl("cfg-mods");
            if (modsEl) modsEl.value = server.mod_ids != null ? String(server.mod_ids) : "";
            const addArgsEl = getEl("cfg-additional-args");
            if (addArgsEl) addArgsEl.value = server.additional_args != null ? String(server.additional_args) : "";
            const battleEyeEl = getEl("cfg-battleeye");
            if (battleEyeEl) battleEyeEl.value = String(Boolean(server.battleeye));
            const updateOnStartEl = getEl("cfg-update-on-start");
            if (updateOnStartEl) updateOnStartEl.value = String(server.update_on_start !== false);
            const autostartEl = getEl("cfg-autostart-server");
            if (autostartEl) autostartEl.value = String(server.autostart_server !== false);
        }

        // Multiplicadores
        const xpEl = getEl("cfg-xp");
        if (xpEl) {
            xpEl.value = multipliers.xp != null && multipliers.xp !== "" ? String(multipliers.xp) : "1.0";
            const tamingEl = getEl("cfg-taming");
            if (tamingEl) tamingEl.value = multipliers.taming != null && multipliers.taming !== "" ? String(multipliers.taming) : "1.0";
            const harvestEl = getEl("cfg-harvest");
            if (harvestEl) harvestEl.value = multipliers.harvest != null && multipliers.harvest !== "" ? String(multipliers.harvest) : "1.0";
            const matingEl = getEl("cfg-mating");
            if (matingEl) matingEl.value = multipliers.mating != null && multipliers.mating !== "" ? String(multipliers.mating) : "1.0";
            const hatchEl = getEl("cfg-hatch");
            if (hatchEl) hatchEl.value = multipliers.hatch != null && multipliers.hatch !== "" ? String(multipliers.hatch) : "1.0";
            const matureEl = getEl("cfg-mature");
            if (matureEl) matureEl.value = multipliers.mature != null && multipliers.mature !== "" ? String(multipliers.mature) : "1.0";
            const craftingEl = getEl("cfg-crafting");
            if (craftingEl) craftingEl.value = multipliers.crafting != null && multipliers.crafting !== "" ? String(multipliers.crafting) : "1.0";
            const dayCycleEl = getEl("cfg-day-cycle");
            if (dayCycleEl) dayCycleEl.value = multipliers.day_cycle != null && multipliers.day_cycle !== "" ? String(multipliers.day_cycle) : "1.0";
            const dayTimeEl = getEl("cfg-day-time");
            if (dayTimeEl) dayTimeEl.value = multipliers.day_time != null && multipliers.day_time !== "" ? String(multipliers.day_time) : "1.0";
            const nightTimeEl = getEl("cfg-night-time");
            if (nightTimeEl) nightTimeEl.value = multipliers.night_time != null && multipliers.night_time !== "" ? String(multipliers.night_time) : "1.0";
        }

        // Reglas
        const modeEl = getEl("cfg-mode");
        if (modeEl) modeEl.value = rules.pve_mode ? "pve" : "pvp";
        const showMapEl = getEl("cfg-show-map-player");
        if (showMapEl) showMapEl.value = String(rules.show_map_player !== false);
        const thirdPersonEl = getEl("cfg-third-person");
        if (thirdPersonEl) thirdPersonEl.value = String(rules.third_person !== false);
        const crosshairEl = getEl("cfg-crosshair");
        if (crosshairEl) crosshairEl.value = String(rules.crosshair !== false);
        const pvpGammaEl = getEl("cfg-pvp-gamma");
        if (pvpGammaEl) pvpGammaEl.value = String(rules.pvp_gamma !== false);

        // Protección Crash-Loop
        for (const rule of CRASH_LOOP_RULES) {
            const el = getEl(rule.id);
            if (!el) continue;
            const rawVal = crashLoop[rule.key] !== undefined
                ? crashLoop[rule.key]
                : (server[rule.key] !== undefined ? server[rule.key] : rule.defaultValue);
            el.value = rawVal != null && rawVal !== "" ? String(rawVal) : String(rule.defaultValue);
        }
    }

    function collectSettingsPayload() {
        const val = (id, fallback) => {
            const el = getEl(id);
            return el && el.value !== undefined && el.value !== null ? String(el.value) : fallback;
        };
        const maxPlayersRaw = parseInt(val("cfg-max-players", "20"), 10);
        const crashLoopPayload = {};
        for (const rule of CRASH_LOOP_RULES) {
            const el = getEl(rule.id);
            if (!el) {
                crashLoopPayload[rule.key] = rule.defaultValue;
                continue;
            }
            const check = U().validateStrictInt(el.value, { min: rule.min, max: rule.max, label: rule.label });
            crashLoopPayload[rule.key] = check.ok ? check.value : String(el.value).trim();
        }
        return {
            server: {
                session_name: val("cfg-session-name", ""),
                world: val("cfg-world", "TheIsland") || "TheIsland",
                server_password: val("cfg-server-pass", ""),
                admin_password: val("cfg-admin-pass", ""),
                max_players: Number.isFinite(maxPlayersRaw) && maxPlayersRaw > 0 ? maxPlayersRaw : 20,
                cluster_id: val("cfg-cluster-id", ""),
                mod_ids: val("cfg-mods", ""),
                additional_args: val("cfg-additional-args", ""),
                battleeye: val("cfg-battleeye", "false") === "true",
                update_on_start: val("cfg-update-on-start", "true") === "true",
                autostart_server: val("cfg-autostart-server", "true") === "true"
            },
            multipliers: {
                xp: val("cfg-xp", "1.0") || "1.0",
                taming: val("cfg-taming", "1.0") || "1.0",
                harvest: val("cfg-harvest", "1.0") || "1.0",
                mating: val("cfg-mating", "1.0") || "1.0",
                hatch: val("cfg-hatch", "1.0") || "1.0",
                mature: val("cfg-mature", "1.0") || "1.0",
                crafting: val("cfg-crafting", "1.0") || "1.0",
                day_cycle: val("cfg-day-cycle", "1.0") || "1.0",
                day_time: val("cfg-day-time", "1.0") || "1.0",
                night_time: val("cfg-night-time", "1.0") || "1.0"
            },
            rules: {
                pve_mode: val("cfg-mode", "pvp") === "pve",
                show_map_player: val("cfg-show-map-player", "true") === "true",
                third_person: val("cfg-third-person", "true") === "true",
                crosshair: val("cfg-crosshair", "true") === "true",
                pvp_gamma: val("cfg-pvp-gamma", "true") === "true"
            },
            crash_loop: crashLoopPayload
        };
    }

    function renderSettingsError(errMsg) {
        const plain = String(errMsg || t("settings.load_error", null, "Error al cargar configuraciones."));
        notify(plain, "error");
    }

    async function loadSettings() {
        try {
            const res = await fetch("/api/settings");
            if (!res.ok) {
                throw new Error("HTTP " + res.status);
            }
            const s = await res.json();
            applySettingsData(s);
            return s;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error al cargar configuraciones:", e);
            }
            return null;
        }
    }

    async function saveSettings(e) {
        if (e && typeof e.preventDefault === "function") e.preventDefault();
        const validation = validateCrashLoopFields();
        if (!validation.valid) {
            notify(String(validation.error), "error");
            return false;
        }
        const payload = collectSettingsPayload();

        try {
            const res = await fetch("/api/settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json().catch(() => ({}));
            if (res.ok && data && data.success) {
                notify(
                    t("settings.saved", null, "Configuración guardada en GameUserSettings.ini y Game.ini"),
                    "success"
                );
                return true;
            }
            const errText = extractErrorMessage(
                data,
                t("settings.save_error", null, "Error al guardar configuraciones.")
            );
            notify(String(errText), "error");
            return false;
        } catch (err) {
            notify(
                t("settings.conn_error", null, "Error de conexión al guardar configuraciones."),
                "error"
            );
            return false;
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            if (global.I18n && typeof global.I18n.apply === "function" && typeof document !== "undefined") {
                const pane = document.getElementById("tab-settings");
                if (pane) global.I18n.apply(pane, false);
            }
        });
    }

    const ArkSettings = {
        escapeHtml: esc,
        applySettingsData,
        collectSettingsPayload,
        validateCrashLoopFields,
        renderSettingsError,
        loadSettings,
        saveSettings
    };

    global.ArkSettings = ArkSettings;
    global.loadSettings = loadSettings;
    global.saveSettings = saveSettings;
})(typeof window !== "undefined" ? window : globalThis);
