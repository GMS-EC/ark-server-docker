// --- ARK Server Manager: Módulo de Webhooks de Discord ---
(function (global) {
    "use strict";

    function t(key, vars, fallback) {
        if (global.I18n && typeof global.I18n.t === "function") {
            return global.I18n.t(key, vars, fallback);
        }
        if (global.App && typeof global.App.t === "function") {
            return global.App.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function notify(message, type) {
        if (global.App && typeof global.App.showToast === "function") {
            global.App.showToast(message, type || "info");
        } else if (typeof global.showToast === "function") {
            global.showToast(message, type || "info");
        }
    }

    function getEl(id) {
        if (typeof document === "undefined" || !document.getElementById) return null;
        return document.getElementById(id);
    }

    function setCheck(id, val) {
        const el = getEl(id);
        if (el) el.checked = val !== false;
    }

    function getCheck(id, fallback) {
        const el = getEl(id);
        return el ? Boolean(el.checked) : Boolean(fallback);
    }

    function applyWebhookData(data) {
        const cfg = data && typeof data === "object" ? data : {};
        const input = getEl("webhook-url");
        if (input) input.value = cfg.url ? String(cfg.url) : "";

        const langSelect = getEl("webhook-lang");
        if (langSelect && cfg.language) {
            langSelect.value = String(cfg.language);
        }

        const ev = cfg.events && typeof cfg.events === "object" ? cfg.events : {};
        setCheck("wh-evt-start", ev.start);
        setCheck("wh-evt-starting", ev.starting);
        setCheck("wh-evt-shutdown", ev.shutdown);
        setCheck("wh-evt-shutdown-warn", ev.shutdown_warn);
        setCheck("wh-evt-backup", ev.backup);
        setCheck("wh-evt-dino-wipe", ev.dino_wipe);
        setCheck("wh-evt-restart", ev.restart);

        const elPlayers = getEl("wh-evt-players");
        if (elPlayers) elPlayers.checked = Boolean(ev.players);
    }

    function collectWebhookPayload() {
        const input = getEl("webhook-url");
        const url = input ? String(input.value || "").trim() : "";
        const langEl = getEl("webhook-lang");
        const language = langEl && langEl.value ? String(langEl.value) : "es";

        return {
            url,
            language,
            events: {
                start: getCheck("wh-evt-start", true),
                starting: getCheck("wh-evt-starting", true),
                shutdown: getCheck("wh-evt-shutdown", true),
                shutdown_warn: getCheck("wh-evt-shutdown-warn", true),
                backup: getCheck("wh-evt-backup", true),
                dino_wipe: getCheck("wh-evt-dino-wipe", true),
                restart: getCheck("wh-evt-restart", true),
                players: getCheck("wh-evt-players", false)
            }
        };
    }

    async function loadWebhookSettings() {
        try {
            if (typeof global.fetch !== "function") return null;
            const res = await global.fetch("/api/webhooks");
            const data = await res.json();
            applyWebhookData(data);
            return data;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error al cargar webhook:", e);
            }
            return null;
        }
    }

    async function saveWebhookSettings() {
        const payload = collectWebhookPayload();
        try {
            const res = await global.fetch("/api/webhooks", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (data && data.success) {
                notify(t("webhooks.saved", null, "Configuración de Webhook guardada exitosamente."), "success");
            } else {
                const errMsg = data && data.error ? String(data.error) : "";
                notify(
                    errMsg
                        ? t("webhooks.save_error_detail", { error: errMsg }, `Error al guardar webhook: ${errMsg}`)
                        : t("webhooks.save_error", null, "Error al guardar webhook."),
                    "error"
                );
            }
            return data;
        } catch (e) {
            notify(t("webhooks.save_conn_error", null, "Error de conexión al guardar webhook."), "error");
            return null;
        }
    }

    async function testWebhookNotification() {
        const payload = collectWebhookPayload();
        if (!payload.url) {
            notify(t("webhooks.url_required", null, "Por favor ingresa primero la URL del Webhook."), "error");
            return null;
        }
        notify(t("webhooks.testing", null, "Enviando notificación de prueba a Discord..."), "info");
        try {
            const res = await global.fetch("/api/webhooks/test", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    url: payload.url,
                    language: payload.language
                })
            });
            const data = await res.json();
            if (data && data.success) {
                notify(t("webhooks.test_success", null, "¡Notificación entregada con éxito a tu canal de Discord!"), "success");
            } else {
                const errMsg = data && data.error
                    ? String(data.error)
                    : t("webhooks.test_failed", null, "No se pudo entregar la notificación a Discord.");
                notify(errMsg, "error");
            }
            return data;
        } catch (e) {
            notify(t("webhooks.test_conn_error", null, "Error al probar notificación de Discord."), "error");
            return null;
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            if (global.I18n && typeof global.I18n.apply === "function" && typeof document !== "undefined") {
                const pane = document.getElementById("tab-webhooks");
                if (pane) global.I18n.apply(pane, false);
            }
        });
    }

    const ArkWebhooks = {
        loadWebhookSettings,
        saveWebhookSettings,
        testWebhookNotification,
        applyWebhookData,
        collectWebhookPayload
    };

    global.ArkWebhooks = ArkWebhooks;
    global.loadWebhookSettings = loadWebhookSettings;
    global.saveWebhookSettings = saveWebhookSettings;
    global.testWebhookNotification = testWebhookNotification;
})(typeof window !== "undefined" ? window : globalThis);
