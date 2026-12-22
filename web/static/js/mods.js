// --- ARK Server Manager: Módulo de Mods de Steam Workshop ---
(function (global) {
    "use strict";

    let activeModsList = [];

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (msg, type) => U().notify(msg, type);
    const getEl = (id) => U().getEl(id);
    const askConfirm = (opts) => U().askConfirm(opts);

    function renderMods(mods) {
        const list = Array.isArray(mods) ? mods.map((m) => String(m)) : [];
        activeModsList = list;

        const countEl = getEl("mods-count-val");
        if (countEl) countEl.textContent = String(list.length);

        const listContainer = getEl("active-mods-list");
        if (!listContainer) return;

        if (list.length === 0) {
            listContainer.innerHTML = `
                <div style="text-align: center; padding: 24px; color: var(--text-dim); font-size: 0.85rem;">
                    ${esc(t("mods.empty_line1", null, "No hay mods configurados en el servidor actualmente."))}<br>
                    ${esc(t("mods.empty_line2", null, "Puedes añadir uno manualmente arriba o seleccionar uno del catálogo recomendado."))}
                </div>`;
            return;
        }

        listContainer.innerHTML = "";
        list.forEach((modId, index) => {
            const safeModId = esc(modId);
            const encodedModId = encodeURIComponent(modId);
            const card = document.createElement("div");
            card.className = "mod-card";
            card.style.cssText = "display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; background: var(--bg-subtle); border: 1px solid var(--border-color); border-radius: 6px;";
            card.innerHTML = `
                <div style="display: flex; align-items: center; gap: 10px;">
                    <span style="font-size: 0.8rem; font-weight: 700; color: var(--text-dim); width: 20px;">#${index + 1}</span>
                    <div>
                        <div style="font-weight: 600; font-size: 0.9rem; color: #79c0ff; font-family: var(--font-mono);">
                            Mod ID: ${safeModId}
                        </div>
                        <a href="https://steamcommunity.com/sharedfiles/filedetails/?id=${encodedModId}" target="_blank" rel="noopener noreferrer" style="font-size: 0.75rem; color: #58a6ff; text-decoration: none; display: inline-flex; align-items: center; gap: 4px;">
                            <span>${esc(t("mods.view_workshop", null, "Ver en Steam Workshop"))}</span>
                            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
                        </a>
                    </div>
                </div>
                <button type="button" class="btn btn-outline" data-mod-action="remove" data-mod-id="${safeModId}" title="${esc(t("mods.remove_title", null, "Quitar mod"))}" style="padding: 4px 10px; font-size: 0.78rem; border-color: #f85149; color: #ff7b72;">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
                    <span>${esc(t("mods.remove", null, "Quitar"))}</span>
                </button>
            `;

            if (typeof card.querySelector === "function") {
                const removeBtn = card.querySelector('[data-mod-action="remove"]');
                if (removeBtn && typeof removeBtn.addEventListener === "function") {
                    removeBtn.addEventListener("click", () => removeMod(modId));
                }
            }

            listContainer.appendChild(card);
        });
    }

    async function loadMods() {
        try {
            if (typeof global.fetch !== "function") return [];
            const res = await global.fetch("/api/mods");
            const data = await res.json();
            const list = data && Array.isArray(data.mods) ? data.mods : [];
            renderMods(list);
            return list;
        } catch (e) {
            if (typeof console !== "undefined" && console.error) {
                console.error("Error cargando mods:", e);
            }
            return [];
        }
    }

    async function addModManual() {
        const input = getEl("new-mod-id");
        if (!input) return;
        const modId = String(input.value || "").trim();
        if (!modId || !/^[0-9]+$/.test(modId)) {
            notify(t("mods.invalid_id", null, "Por favor ingresa un Mod ID numérico válido de Steam."), "error");
            return;
        }
        if (activeModsList.includes(modId)) {
            notify(t("mods.already_added", { id: modId }, `El mod ${modId} ya se encuentra en la lista.`), "warning");
            return;
        }
        activeModsList.push(modId);
        await saveModsList();
        input.value = "";
    }

    async function addPresetMod(modId, modName) {
        const idStr = String(modId || "").trim();
        const nameStr = String(modName || idStr);
        if (!idStr || !/^[0-9]+$/.test(idStr)) {
            notify(t("mods.invalid_id", null, "Por favor ingresa un Mod ID numérico válido de Steam."), "error");
            return;
        }
        if (activeModsList.includes(idStr)) {
            notify(t("mods.preset_already_added", { name: nameStr }, `El mod ${nameStr} ya está añadido.`), "warning");
            return;
        }
        activeModsList.push(idStr);
        await saveModsList();
        notify(t("mods.preset_added", { name: nameStr }, `Mod "${nameStr}" añadido correctamente.`), "success");
    }

    async function removeMod(modId) {
        const idStr = String(modId || "");
        const ok = await askConfirm({
            title: t("mods.remove_confirm_title", null, "Quitar Mod"),
            message: t("mods.remove_confirm_message", { id: idStr }, `¿Deseas quitar el Mod ID ${idStr} de la lista activa del servidor?`),
            confirmText: t("mods.remove_confirm_btn", null, "Quitar Mod"),
            warning: true
        });
        if (!ok) return;
        activeModsList = activeModsList.filter((id) => id !== idStr);
        await saveModsList();
        notify(t("mods.removed", { id: idStr }, `Mod ${idStr} eliminado.`), "info");
    }

    async function saveModsList() {
        try {
            const rawIds = activeModsList.join(",");
            const res = await global.fetch("/api/mods", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ mod_ids: rawIds })
            });
            const data = await res.json();
            if (data && data.success) {
                loadMods();
            } else {
                const errMsg = U().formatApiError(data, "");
                notify(
                    errMsg
                        ? t("mods.save_error_detail", { error: errMsg }, `Error al guardar la lista de mods: ${errMsg}`)
                        : t("mods.save_error", null, "Error al guardar la lista de mods."),
                    "error"
                );
            }
            return data;
        } catch (e) {
            notify(t("mods.save_conn_error", null, "Error de conexión al guardar mods."), "error");
            return null;
        }
    }

    async function updateModsNow() {
        notify(t("mods.updating", null, "Iniciando actualización de mods en segundo plano..."), "info");
        try {
            const res = await global.fetch("/api/mods/update", { method: "POST" });
            const data = await res.json();
            if (data && data.success) {
                notify(t("mods.update_started", null, "Comprobando actualizaciones de mods. Revisa la consola en vivo."), "success");
            } else {
                notify(t("mods.update_failed", null, "No se pudo iniciar la actualización de mods."), "error");
            }
            return data;
        } catch (e) {
            notify(t("mods.update_conn_error", null, "Error de conexión al solicitar actualización."), "error");
            return null;
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            renderMods(activeModsList);
        });
    }

    const ArkMods = {
        loadMods,
        renderMods,
        addModManual,
        addPresetMod,
        removeMod,
        saveModsList,
        updateModsNow,
        getActiveMods: () => activeModsList.slice()
    };

    global.ArkMods = ArkMods;
    global.loadMods = loadMods;
    global.addModManual = addModManual;
    global.addPresetMod = addPresetMod;
    global.removeMod = removeMod;
    global.saveModsList = saveModsList;
    global.updateModsNow = updateModsNow;
})(typeof window !== "undefined" ? window : globalThis);
