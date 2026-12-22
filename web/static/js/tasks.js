// --- ARK Server Manager: Módulo de Tareas Programadas, Horarios & Watchdog RAM ---
(function (global) {
    "use strict";

    let lastTaskConfig = null;

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (message, type) => U().notify(message, type);
    const getEl = (id) => U().getEl(id);
    const setVal = (id, val) => U().setVal(id, val);
    const getVal = (id, fallback) => U().getVal(id, fallback);
    const formatApiError = (data, fallback) => U().formatApiError(data, fallback);
    const validateCommand = (rawValue, label) => U().validateCommand(rawValue, { maxLen: 512, label, i18nPrefix: "tasks" });
    const validateStrictInt = (rawValue, min, max, label) => U().validateStrictInt(rawValue, { min, max, label, i18nPrefix: "tasks" });

    function showError(msg) {
        const errEl = getEl("task-command-error");
        if (!errEl) return;
        const text = msg ? String(msg) : "";
        errEl.textContent = text;
        errEl.style.display = text ? "block" : "none";
    }

    function renderWatchdogStatus(cfg) {
        const data = cfg || lastTaskConfig || {};
        const enabled = data.watchdog_enabled !== undefined
            ? Boolean(data.watchdog_enabled)
            : (data.oom_watchdog_enabled !== undefined ? Boolean(data.oom_watchdog_enabled) : true);
        const threshold = Number(
            data.watchdog_ram_threshold_percent !== undefined
                ? data.watchdog_ram_threshold_percent
                : (global.ArkMetrics ? global.ArkMetrics.RAM_ALERT_THRESHOLD_PERCENT : 85)
        );
        const statusText = data.watchdog_status
            ? String(data.watchdog_status)
            : (enabled
                ? t("tasks.watchdog.active", { threshold: threshold }, `Protección anti-OOM activa (umbral ${threshold}%)`)
                : t("tasks.watchdog.disabled", null, "Watchdog RAM desactivado"));

        const badgeEl = getEl("task-watchdog-badge");
        if (badgeEl) {
            badgeEl.textContent = enabled
                ? t("tasks.watchdog.badge_on", null, "Activo")
                : t("tasks.watchdog.badge_off", null, "Inactivo");
            badgeEl.className = enabled ? "status-pill running" : "status-pill offline";
        }

        const statusEl = getEl("task-watchdog-status");
        if (statusEl) {
            statusEl.textContent = statusText;
        }

        const detailEl = getEl("task-watchdog-detail");
        if (detailEl) {
            const detailMsg = data.watchdog_detail ? String(data.watchdog_detail) : "";
            detailEl.innerHTML = detailMsg ? esc(detailMsg) : "";
        }

        setVal("task-watchdog-enabled", String(enabled));
        setVal("task-watchdog-threshold", String(Number.isFinite(threshold) ? threshold : 85));
    }

    async function loadTaskSettings() {
        try {
            if (typeof global.fetch !== "function") return null;
            const res = await global.fetch("/api/tasks/config");
            const cfg = await res.json();
            lastTaskConfig = cfg || {};

            setVal("task-schedule-enabled", String(Boolean(cfg.schedule_enabled)));
            setVal("task-schedule-start", cfg.schedule_start || "20:00");
            setVal("task-schedule-stop", cfg.schedule_stop || "00:00");
            setVal("task-schedule-warn", String(cfg.schedule_warn_mins || 10));
            setVal("task-backup-enabled", String(cfg.auto_backup_enabled !== false));
            setVal("task-backup-hours", String(cfg.auto_backup_interval_hours || 6));
            setVal("task-backup-max-count", String(cfg.backup_max_count || 10));
            setVal("task-dino-wipe-enabled", String(Boolean(cfg.auto_dino_wipe_enabled)));
            setVal("task-dino-wipe-hours", String(cfg.auto_dino_wipe_hours || 24));
            setVal("task-restart-hours", String(cfg.auto_restart_hours || 0));
            setVal("task-pre-command", cfg.pre_command !== undefined && cfg.pre_command !== null ? String(cfg.pre_command) : "");
            setVal("task-pre-command-delay", String(cfg.pre_command_delay_seconds !== undefined ? cfg.pre_command_delay_seconds : 0));
            setVal("task-post-command", cfg.post_command !== undefined && cfg.post_command !== null ? String(cfg.post_command) : "");
            showError("");

            renderWatchdogStatus(cfg);
            return cfg;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error al cargar configuración de tareas:", e);
            }
            return null;
        }
    }

    async function saveTaskSettings() {
        showError("");

        const preCmdCheck = validateCommand(
            getVal("task-pre-command", ""),
            t("tasks.pre_cmd_label", null, "Comando previo")
        );
        if (!preCmdCheck.ok) {
            showError(preCmdCheck.error);
            notify(preCmdCheck.error, "error");
            return { success: false, error: preCmdCheck.error };
        }

        const preDelayCheck = validateStrictInt(
            getVal("task-pre-command-delay", "0"),
            0,
            3600,
            t("tasks.pre_delay_label", null, "Espera tras pre-comando")
        );
        if (!preDelayCheck.ok) {
            showError(preDelayCheck.error);
            notify(preDelayCheck.error, "error");
            return { success: false, error: preDelayCheck.error };
        }

        const postCmdCheck = validateCommand(
            getVal("task-post-command", ""),
            t("tasks.post_cmd_label", null, "Comando posterior")
        );
        if (!postCmdCheck.ok) {
            showError(postCmdCheck.error);
            notify(postCmdCheck.error, "error");
            return { success: false, error: postCmdCheck.error };
        }

        const payload = {
            schedule_enabled: getVal("task-schedule-enabled", "false") === "true",
            schedule_start: getVal("task-schedule-start", "20:00"),
            schedule_stop: getVal("task-schedule-stop", "00:00"),
            schedule_warn_mins: parseInt(getVal("task-schedule-warn", "10"), 10) || 10,
            auto_backup_enabled: getVal("task-backup-enabled", "true") === "true",
            auto_backup_interval_hours: parseInt(getVal("task-backup-hours", "6"), 10) || 6,
            backup_max_count: parseInt(getVal("task-backup-max-count", "10"), 10) || 10,
            auto_dino_wipe_enabled: getVal("task-dino-wipe-enabled", "false") === "true",
            auto_dino_wipe_hours: parseInt(getVal("task-dino-wipe-hours", "24"), 10) || 24,
            auto_restart_hours: parseInt(getVal("task-restart-hours", "0"), 10) || 0,
            pre_command: preCmdCheck.value,
            pre_command_delay_seconds: preDelayCheck.value,
            post_command: postCmdCheck.value
        };

        // Incluir configuración del watchdog RAM solo si los campos existen en la vista
        if (getEl("task-watchdog-enabled")) {
            payload.watchdog_enabled = getVal("task-watchdog-enabled", "true") === "true";
        }
        if (getEl("task-watchdog-threshold")) {
            const rawThreshold = parseInt(getVal("task-watchdog-threshold", "85"), 10);
            payload.watchdog_ram_threshold_percent = Number.isFinite(rawThreshold)
                ? Math.min(Math.max(rawThreshold, 50), 99)
                : 85;
        }

        try {
            const res = await global.fetch("/api/tasks/config", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            let data = null;
            try {
                data = await res.json();
            } catch (_) {
                data = null;
            }
            if (res.ok && data && data.success) {
                lastTaskConfig = Object.assign({}, lastTaskConfig, data.config || payload);
                setVal("task-pre-command", lastTaskConfig.pre_command !== undefined && lastTaskConfig.pre_command !== null ? String(lastTaskConfig.pre_command) : "");
                setVal("task-pre-command-delay", String(lastTaskConfig.pre_command_delay_seconds !== undefined ? lastTaskConfig.pre_command_delay_seconds : 0));
                setVal("task-post-command", lastTaskConfig.post_command !== undefined && lastTaskConfig.post_command !== null ? String(lastTaskConfig.post_command) : "");
                showError("");
                renderWatchdogStatus(lastTaskConfig);
                notify(t("tasks.save_ok", null, "Horarios y automatizaciones guardados con éxito"), "success");
            } else {
                const errMsg = formatApiError(data, t("tasks.save_error", null, "Error al guardar tareas programadas."));
                showError(errMsg);
                notify(errMsg, "error");
            }
            return data || { success: false };
        } catch (e) {
            const errMsg = t("tasks.save_conn_error", null, "Error de conexión al guardar tareas.");
            showError(errMsg);
            notify(errMsg, "error");
            return { success: false };
        }
    }

    async function triggerRestartSafeModal() {
        if (!global.App || typeof global.App.confirm !== "function") return;
        const confirmed = await global.App.confirm({
            title: t("tasks.restart_safe_title", null, "Reinicio Seguro de Servidor"),
            message: t(
                "tasks.restart_safe_msg",
                null,
                "¿Iniciar reinicio programado con cuenta regresiva de 5 minutos y avisos globales en el chat in-game?"
            ),
            confirmText: t("tasks.restart_safe_confirm", null, "Iniciar Reinicio"),
            warning: true
        });
        if (!confirmed) return;

        try {
            notify(t("tasks.restart_safe_starting", null, "Iniciando cuenta regresiva de reinicio (5 min)..."), "info");
            const res = await global.fetch("/api/server/restart_safe", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ minutes: 5 })
            });
            const data = await res.json();
            if (data.success) {
                notify(data.message || t("tasks.restart_safe_ok", null, "Reinicio seguro iniciado."), "success");
            } else {
                notify(t("tasks.restart_safe_error", null, "Error al iniciar reinicio seguro."), "error");
            }
        } catch (e) {
            notify(t("tasks.restart_safe_conn_error", null, "Error de conexión al solicitar reinicio."), "error");
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            if (lastTaskConfig) renderWatchdogStatus(lastTaskConfig);
        });
    }

    const ArkTasks = {
        loadTaskSettings,
        saveTaskSettings,
        triggerRestartSafeModal,
        renderWatchdogStatus,
        getConfig: () => lastTaskConfig
    };

    global.ArkTasks = ArkTasks;
    global.loadTaskSettings = loadTaskSettings;
    global.saveTaskSettings = saveTaskSettings;
    global.triggerRestartSafeModal = triggerRestartSafeModal;
})(typeof window !== "undefined" ? window : globalThis);
