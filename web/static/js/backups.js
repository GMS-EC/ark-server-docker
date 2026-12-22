// --- ARK Server Manager: Módulo de Respaldos (SavedArks) ---
(function (global) {
    "use strict";

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (message, type) => U().notify(message, type);
    const getEl = (id) => U().getEl(id);
    const getVal = (id, fallback) => U().getVal(id, fallback);
    const setVal = (id, val) => U().setVal(id, val);
    const askConfirm = (options) => U().askConfirm(options);
    const formatApiError = (data, fallback) => U().formatApiError(data, fallback);
    const validateCommand = (rawValue, label) => U().validateCommand(rawValue, { maxLen: 512, label, i18nPrefix: "backups" });
    const validateStrictInt = (rawValue, min, max, label) => U().validateStrictInt(rawValue, { min, max, label, i18nPrefix: "backups" });

    function askPrompt(options) {
        if (global.App && typeof global.App.prompt === "function") {
            return global.App.prompt(options);
        }
        return Promise.resolve("");
    }

    let lastPolicy = null;
    let lastBackups = null;

    function showPolicyError(msg) {
        const errEl = getEl("backup-policy-error");
        if (!errEl) return;
        const text = msg ? String(msg) : "";
        errEl.textContent = text;
        errEl.style.display = text ? "block" : "none";
    }

    function renderBackupPolicy(policy) {
        const p = policy && typeof policy === "object" ? policy : {};
        lastPolicy = p;
        setVal("backup-policy-enabled", String(p.auto_backup_enabled !== false));
        setVal("backup-policy-interval", String(p.auto_backup_interval_hours !== undefined ? p.auto_backup_interval_hours : 6));
        setVal("backup-policy-max-count", String(p.backup_max_count !== undefined ? p.backup_max_count : 10));
        setVal("backup-policy-pre-command", p.pre_command !== undefined && p.pre_command !== null ? String(p.pre_command) : "");
        setVal("backup-policy-pre-delay", String(p.pre_command_delay_seconds !== undefined ? p.pre_command_delay_seconds : 0));
        setVal("backup-policy-post-command", p.post_command !== undefined && p.post_command !== null ? String(p.post_command) : "");
    }

    async function loadBackupPolicy() {
        try {
            if (typeof global.fetch !== "function") return null;
            const res = await global.fetch("/api/backups/policy");
            const data = await res.json();
            if (!res.ok) {
                const msg = formatApiError(data, t("backups.policy_load_error", null, "Error cargando la política de respaldos."));
                showPolicyError(msg);
                return null;
            }
            showPolicyError("");
            renderBackupPolicy(data);
            return data;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error cargando política de respaldos:", e);
            }
            showPolicyError(t("backups.policy_load_conn_error", null, "Error de conexión al cargar la política de respaldos."));
            return null;
        }
    }

    async function saveBackupPolicy() {
        showPolicyError("");

        const intervalCheck = validateStrictInt(
            getVal("backup-policy-interval", "6"),
            1,
            168,
            t("backups.policy_interval_label", null, "Intervalo de respaldos")
        );
        if (!intervalCheck.ok) {
            showPolicyError(intervalCheck.error);
            notify(intervalCheck.error, "error");
            return { success: false, error: intervalCheck.error };
        }

        const maxCountCheck = validateStrictInt(
            getVal("backup-policy-max-count", "10"),
            1,
            500,
            t("backups.policy_max_count_label", null, "Copias máximas")
        );
        if (!maxCountCheck.ok) {
            showPolicyError(maxCountCheck.error);
            notify(maxCountCheck.error, "error");
            return { success: false, error: maxCountCheck.error };
        }

        const preCmdCheck = validateCommand(
            getVal("backup-policy-pre-command", ""),
            t("backups.pre_cmd_label", null, "Comando previo")
        );
        if (!preCmdCheck.ok) {
            showPolicyError(preCmdCheck.error);
            notify(preCmdCheck.error, "error");
            return { success: false, error: preCmdCheck.error };
        }

        const preDelayCheck = validateStrictInt(
            getVal("backup-policy-pre-delay", "0"),
            0,
            3600,
            t("backups.pre_delay_label", null, "Espera tras pre-comando")
        );
        if (!preDelayCheck.ok) {
            showPolicyError(preDelayCheck.error);
            notify(preDelayCheck.error, "error");
            return { success: false, error: preDelayCheck.error };
        }

        const postCmdCheck = validateCommand(
            getVal("backup-policy-post-command", ""),
            t("backups.post_cmd_label", null, "Comando posterior")
        );
        if (!postCmdCheck.ok) {
            showPolicyError(postCmdCheck.error);
            notify(postCmdCheck.error, "error");
            return { success: false, error: postCmdCheck.error };
        }

        const payload = {
            auto_backup_enabled: getVal("backup-policy-enabled", "true") === "true",
            auto_backup_interval_hours: intervalCheck.value,
            backup_max_count: maxCountCheck.value,
            pre_command: preCmdCheck.value,
            pre_command_delay_seconds: preDelayCheck.value,
            post_command: postCmdCheck.value
        };

        try {
            const res = await global.fetch("/api/backups/policy", {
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
            if (!res.ok || !(data && data.success)) {
                const errMsg = formatApiError(data, t("backups.policy_save_error", null, "Error al guardar la política de respaldos."));
                showPolicyError(errMsg);
                notify(errMsg, "error");
                return data || { success: false, detail: errMsg };
            }
            showPolicyError("");
            renderBackupPolicy(data.policy || payload);
            notify(t("backups.policy_save_ok", null, "Política de respaldos guardada con éxito."), "success");
            return data;
        } catch (e) {
            const errMsg = t("backups.policy_save_conn_error", null, "Error de conexión al guardar la política de respaldos.");
            showPolicyError(errMsg);
            notify(errMsg, "error");
            return { success: false, error: errMsg };
        }
    }

    function renderBackups(backups) {
        const tbody = getEl("backups-table-body");
        if (!tbody) return;
        tbody.innerHTML = "";

        const list = Array.isArray(backups) ? backups : [];
        lastBackups = list;
        if (list.length === 0) {
            tbody.innerHTML = `<tr><td colspan="4" style="text-align:center; color: var(--text-dim);">${esc(t("backups.empty", null, "No existen copias de seguridad aún."))}</td></tr>`;
            return;
        }

        list.forEach((b) => {
            const filename = b && b.filename !== undefined ? String(b.filename) : "";
            const sizeMb = b && b.size_mb !== undefined ? String(b.size_mb) : "0";
            const createdAt = b && b.created_at !== undefined ? String(b.created_at) : "";
            const safeFilename = esc(filename);
            const encodedFilename = encodeURIComponent(filename);

            const tr = document.createElement("tr");
            tr.innerHTML = `
                <td><strong>${safeFilename}</strong></td>
                <td>${esc(sizeMb)} MB</td>
                <td>${esc(createdAt)}</td>
                <td>
                    <div style="display: inline-flex; align-items: center; gap: 6px;">
                        <a href="/api/backups/download/${encodedFilename}" class="btn btn-outline" title="${esc(t("backups.download_title", null, "Descargar copia de seguridad"))}" download style="padding: 4px 8px; font-size: 11px; display: inline-flex; align-items: center; justify-content: center; color: #58a6ff; border-color: rgba(56, 189, 248, 0.4); background: rgba(56, 189, 248, 0.08); text-decoration: none; border-radius: 6px;">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                        </a>
                        <button type="button" class="btn btn-warning" data-backup-action="restore" data-filename="${safeFilename}" style="padding: 4px 10px; font-size: 11px;">${esc(t("backups.restore", null, "Restaurar"))}</button>
                        <button type="button" class="btn btn-danger" data-backup-action="delete" data-filename="${safeFilename}" style="padding: 4px 10px; font-size: 11px;">${esc(t("backups.delete", null, "Eliminar"))}</button>
                    </div>
                </td>
            `;

            if (typeof tr.querySelector === "function") {
                const restoreBtn = tr.querySelector('[data-backup-action="restore"]');
                if (restoreBtn && typeof restoreBtn.addEventListener === "function") {
                    restoreBtn.addEventListener("click", () => restoreBackup(filename));
                }
                const deleteBtn = tr.querySelector('[data-backup-action="delete"]');
                if (deleteBtn && typeof deleteBtn.addEventListener === "function") {
                    deleteBtn.addEventListener("click", () => deleteBackup(filename));
                }
            }

            tbody.appendChild(tr);
        });
    }

    async function loadBackups() {
        try {
            if (typeof global.fetch !== "function") return [];
            const res = await global.fetch("/api/backups");
            const data = await res.json();
            const list = data && Array.isArray(data.backups) ? data.backups : [];
            renderBackups(list);
            if (data && data.policy && typeof data.policy === "object") {
                showPolicyError("");
                renderBackupPolicy(data.policy);
            }
            return list;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error cargando copias de seguridad:", e);
            }
            return [];
        }
    }

    async function createBackupNow() {
        const name = await askPrompt({
            title: t("backups.create_title", null, "Crear Copia de Seguridad"),
            message: t("backups.create_message", null, "Nombre descriptivo para identificar este respaldo (opcional):"),
            placeholder: t("backups.create_placeholder", null, "ej: antes_del_boss"),
            confirmText: t("backups.create_confirm", null, "Crear Copia")
        });
        if (name === null) return null;
        notify(t("backups.creating", null, "Comprimiendo mundo guardado..."), "info");
        try {
            const res = await global.fetch("/api/backups/create", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name || null })
            });
            const data = await res.json();
            if (data && data.success) {
                notify(t("backups.created", null, "Copia de seguridad generada con éxito."), "success");
                loadBackups();
            } else {
                const errMsg = data && data.error ? String(data.error) : "Error desconocido";
                notify(t("backups.create_error", { error: errMsg }, `Error creando backup: ${errMsg}`), "error");
            }
            return data;
        } catch (e) {
            notify(t("backups.create_conn_error", null, "Error de conexión al crear copia de seguridad."), "error");
            return null;
        }
    }

    async function restoreBackup(filename) {
        const safeName = String(filename || "");
        const ok = await askConfirm({
            title: t("backups.restore_title", null, "Restaurar Copia de Seguridad"),
            message: t(
                "backups.restore_message",
                { filename: safeName },
                `¿Restaurar '${safeName}'?\n\nLos datos actuales del mundo serán reemplazados (se creará una salvaguarda automática antes) y el servidor se reiniciará.`
            ),
            confirmText: t("backups.restore_confirm", null, "Restaurar Respaldo"),
            danger: true
        });
        if (!ok) return null;
        notify(t("backups.restoring", null, "Restaurando copia..."), "info");
        try {
            const res = await global.fetch("/api/backups/restore", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ filename: safeName })
            });
            const data = await res.json();
            if (data && data.success) {
                notify(t("backups.restored", null, "Mundo restaurado con éxito."), "success");
            } else {
                const errMsg = data && data.error ? String(data.error) : "Error desconocido";
                notify(t("backups.restore_error", { error: errMsg }, `Error al restaurar: ${errMsg}`), "error");
            }
            return data;
        } catch (e) {
            notify(t("backups.restore_conn_error", null, "Error de conexión al restaurar copia."), "error");
            return null;
        }
    }

    async function deleteBackup(filename) {
        const safeName = String(filename || "");
        const ok = await askConfirm({
            title: t("backups.delete_title", null, "Eliminar Copia de Seguridad"),
            message: t(
                "backups.delete_message",
                { filename: safeName },
                `¿Estás seguro de eliminar permanentemente la copia '${safeName}'?`
            ),
            confirmText: t("backups.delete_confirm", null, "Eliminar"),
            danger: true
        });
        if (!ok) return null;
        try {
            const res = await global.fetch("/api/backups/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ filename: safeName })
            });
            notify(t("backups.deleted", null, "Copia eliminada."), "info");
            loadBackups();
            return res;
        } catch (e) {
            notify(t("backups.delete_conn_error", null, "Error de conexión al eliminar copia."), "error");
            return null;
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            if (lastBackups !== null) renderBackups(lastBackups);
        });
    }

    const ArkBackups = {
        loadBackups,
        renderBackups,
        loadBackupPolicy,
        saveBackupPolicy,
        renderBackupPolicy,
        getPolicy: () => lastPolicy,
        createBackupNow,
        restoreBackup,
        deleteBackup
    };

    global.ArkBackups = ArkBackups;
    global.loadBackups = loadBackups;
    global.createBackupNow = createBackupNow;
    global.restoreBackup = restoreBackup;
    global.deleteBackup = deleteBackup;
})(typeof window !== "undefined" ? window : globalThis);
