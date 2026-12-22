// Notificaciones globales SMTP / Telegram
(function (global) {
    "use strict";

    let bound = false;
    let lastConfig = null;
    let lastLogs = null;

    function tr(key, vars, fallback) {
        if (global.ArkUtils && typeof global.ArkUtils.t === "function") {
            return global.ArkUtils.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function byId(id) {
        return typeof document !== "undefined" ? document.getElementById(id) : null;
    }

    function notify(msg, type) {
        if (global.App && typeof global.App.showToast === "function") {
            global.App.showToast(String(msg || ""), type || "info");
        }
    }

    function showError(msg) {
        const box = byId("notif-error-box");
        if (!box) return;
        if (!msg) {
            box.textContent = "";
            box.style.display = "none";
            return;
        }
        box.textContent = String(msg);
        box.style.display = "block";
    }

    async function apiJson(url, opts) {
        const res = await global.fetch(url, opts || {});
        let data = null;
        try {
            data = await res.json();
        } catch (_) {}
        return { ok: res.ok, status: res.status, data };
    }

    function applyBadgesAndHints(data) {
        const smtp = (data && data.smtp) || {};
        const tg = (data && data.telegram) || {};

        const smtpBadge = byId("notif-smtp-status-badge");
        if (smtpBadge) {
            smtpBadge.textContent = smtp.enabled
                ? tr("notifications.status_active", null, "Activo")
                : tr("notifications.status_disabled", null, "Deshabilitado");
            smtpBadge.style.color = smtp.enabled ? "#4ab885" : "var(--text-dim)";
        }
        if (byId("smtp-pwd-hint")) {
            byId("smtp-pwd-hint").textContent = smtp.has_password
                ? tr("notifications.smtp_password_saved", null, "(guardada)")
                : "";
        }

        const tgBadge = byId("notif-tg-status-badge");
        if (tgBadge) {
            tgBadge.textContent = tg.enabled
                ? tr("notifications.status_active", null, "Activo")
                : tr("notifications.status_disabled", null, "Deshabilitado");
            tgBadge.style.color = tg.enabled ? "#4ab885" : "var(--text-dim)";
        }
        if (byId("tg-token-hint")) {
            byId("tg-token-hint").textContent = tg.has_bot_token
                ? tr("notifications.tg_bot_token_saved", null, "(guardado)")
                : "";
        }
    }

    function applyConfigToUi(data) {
        lastConfig = data || null;
        const smtp = (data && data.smtp) || {};
        const tg = (data && data.telegram) || {};

        applyBadgesAndHints(data);
        if (byId("smtp-enabled")) byId("smtp-enabled").checked = Boolean(smtp.enabled);
        if (byId("smtp-host")) byId("smtp-host").value = smtp.host || "";
        if (byId("smtp-port")) byId("smtp-port").value = smtp.port || 587;
        if (byId("smtp-username")) byId("smtp-username").value = smtp.username || "";
        if (byId("smtp-password")) byId("smtp-password").value = "";
        if (byId("smtp-from")) byId("smtp-from").value = smtp.from_email || "";
        if (byId("smtp-to")) byId("smtp-to").value = smtp.to_email || "";
        if (byId("smtp-use-tls")) byId("smtp-use-tls").checked = smtp.use_tls !== false;
        if (byId("smtp-use-ssl")) byId("smtp-use-ssl").checked = Boolean(smtp.use_ssl);

        if (byId("tg-enabled")) byId("tg-enabled").checked = Boolean(tg.enabled);
        if (byId("tg-bot-token")) byId("tg-bot-token").value = "";
        if (byId("tg-chat-id")) byId("tg-chat-id").value = tg.chat_id || "";
        if (byId("tg-notify-crashes")) byId("tg-notify-crashes").checked = tg.notify_crashes !== false;
        if (byId("tg-notify-security")) byId("tg-notify-security").checked = tg.notify_security !== false;
    }

    function renderLogs(logs) {
        const list = Array.isArray(logs) ? logs : [];
        lastLogs = list;
        const tbody = byId("notif-logs-tbody");
        const countEl = byId("notif-logs-count");
        if (countEl) countEl.textContent = String(list.length);
        if (!tbody) return;
        tbody.innerHTML = "";
        if (list.length === 0) {
            const trEl = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.style.cssText = "padding: 20px; text-align: center; color: var(--text-dim);";
            td.textContent = tr("notifications.logs_empty", null, "Sin envíos registrados.");
            trEl.appendChild(td);
            tbody.appendChild(trEl);
            return;
        }
        list.forEach((item) => {
            const trEl = document.createElement("tr");
            trEl.style.borderBottom = "1px solid var(--border-color)";
            const detail = item.error ? `${item.subject || ""} — ${item.error}` : (item.subject || item.message || "");
            const statusText = item.status === "sent"
                ? tr("notifications.log_status_sent", null, "Enviado")
                : tr("notifications.log_status_error", null, "Error");
            const cells = [
                (item.created_at || "").replace("T", " ").slice(0, 19),
                (item.channel || "").toUpperCase(),
                item.recipient || "-",
                detail,
                statusText
            ];
            cells.forEach((val, idx) => {
                const td = document.createElement("td");
                td.style.cssText = "padding: 8px 12px; color: var(--text-main);";
                if (idx === 0) td.style.fontFamily = "var(--font-mono)";
                if (idx === 4) td.style.color = item.status === "sent" ? "#4ab885" : "#f8a5a5";
                td.textContent = val;
                trEl.appendChild(td);
            });
            tbody.appendChild(trEl);
        });
    }

    function rerenderFromState() {
        if (lastConfig) {
            applyBadgesAndHints(lastConfig);
        }
        if (lastLogs !== null) {
            renderLogs(lastLogs);
        }
    }

    async function loadLogs() {
        const res = await apiJson("/api/notifications/logs");
        if (res.ok && res.data) {
            renderLogs(res.data.logs || []);
        }
    }

    async function load() {
        bindOnce();
        showError("");
        const res = await apiJson("/api/notifications/config");
        if (!res.ok) {
            showError((res.data && res.data.detail) || tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`));
            return;
        }
        applyConfigToUi(res.data);
        await loadLogs();
    }

    async function saveSmtp(ev) {
        if (ev && ev.preventDefault) ev.preventDefault();
        showError("");
        const payload = {
            enabled: Boolean(byId("smtp-enabled")?.checked),
            host: (byId("smtp-host")?.value || "").trim(),
            port: parseInt(byId("smtp-port")?.value || "587", 10) || 587,
            username: (byId("smtp-username")?.value || "").trim(),
            password: byId("smtp-password")?.value || "",
            from_email: (byId("smtp-from")?.value || "").trim(),
            to_email: (byId("smtp-to")?.value || "").trim(),
            use_tls: Boolean(byId("smtp-use-tls")?.checked),
            use_ssl: Boolean(byId("smtp-use-ssl")?.checked)
        };
        const res = await apiJson("/api/notifications/smtp", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        if (!res.ok) {
            showError((res.data && res.data.detail) || tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`));
            return;
        }
        notify(tr("notifications.smtp_saved_toast", null, "Configuración SMTP guardada."), "success");
        await load();
    }

    async function testSmtp() {
        showError("");
        const recipient = (byId("smtp-to")?.value || "").trim();
        const res = await apiJson("/api/notifications/smtp/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ recipient })
        });
        await loadLogs();
        if (res.ok && res.data && res.data.success) {
            notify(tr("notifications.smtp_test_ok", null, "Correo de prueba SMTP enviado."), "success");
        } else {
            const err = (res.data && (res.data.error || res.data.detail)) || tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`);
            showError(err);
            notify(err, "error");
        }
    }

    async function saveTelegram(ev) {
        if (ev && ev.preventDefault) ev.preventDefault();
        showError("");
        const payload = {
            enabled: Boolean(byId("tg-enabled")?.checked),
            bot_token: (byId("tg-bot-token")?.value || "").trim(),
            chat_id: (byId("tg-chat-id")?.value || "").trim(),
            notify_crashes: Boolean(byId("tg-notify-crashes")?.checked),
            notify_security: Boolean(byId("tg-notify-security")?.checked)
        };
        const res = await apiJson("/api/notifications/telegram", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        if (!res.ok) {
            showError((res.data && res.data.detail) || tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`));
            return;
        }
        notify(tr("notifications.tg_saved_toast", null, "Configuración de Telegram guardada."), "success");
        await load();
    }

    async function testTelegram() {
        showError("");
        const res = await apiJson("/api/notifications/telegram/test", { method: "POST" });
        await loadLogs();
        if (res.ok && res.data && res.data.success) {
            notify(tr("notifications.tg_test_ok", null, "Mensaje de prueba enviado por Telegram."), "success");
        } else {
            const err = (res.data && (res.data.error || res.data.detail)) || tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`);
            showError(err);
            notify(err, "error");
        }
    }

    async function clearLogs() {
        const res = await apiJson("/api/notifications/logs", { method: "DELETE" });
        if (res.ok) {
            notify(tr("notifications.logs_cleared_toast", null, "Historial de notificaciones limpiado."), "info");
            await loadLogs();
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", rerenderFromState);
    }

    function bindOnce() {
        if (bound || typeof document === "undefined") return;
        bound = true;
        const on = (id, ev, fn) => {
            const el = byId(id);
            if (el) el.addEventListener(ev, fn);
        };
        on("notif-smtp-form", "submit", saveSmtp);
        on("btn-smtp-test", "click", testSmtp);
        on("notif-tg-form", "submit", saveTelegram);
        on("btn-tg-test", "click", testTelegram);
        on("btn-notif-logs-refresh", "click", loadLogs);
        on("btn-notif-logs-clear", "click", clearLogs);
    }

    global.ArkNotifications = {
        load,
        loadLogs,
        saveSmtp,
        testSmtp,
        saveTelegram,
        testTelegram,
        clearLogs,
        rerenderFromState
    };
})(typeof window !== "undefined" ? window : globalThis);
