// --- ARK Server Manager: Módulo del Asistente Inicial & Presets de Mods ---
(function (global) {
    "use strict";

    const MOD_PRESETS = {
        qol: {
            label: "Calidad de Vida (S+, Awesome Spyglass, Dino Storage v2)",
            ids: ["731604991", "1404697612", "1999447172"]
        },
        builder: {
            label: "Construcción y Utilidad (S+, CKF, Ultra Stacks)",
            ids: ["731604991", "764755314", "761535755"]
        },
        travel: {
            label: "Exploración y Movilidad (Awesome Spyglass, Teleporters, Dino Storage v2)",
            ids: ["1404697612", "889745138", "1999447172"]
        }
    };

    const U = () => global.ArkUtils;
    const esc = (str) => U().escapeHtml(str);
    const t = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (msg, type) => U().notify(msg, type);
    const getEl = (id) => U().getEl(id);
    const askConfirm = (opts) => U().askConfirm(opts);

    function sanitizeModId(rawId) {
        return String(rawId == null ? "" : rawId).replace(/[^0-9]/g, "");
    }

    function selectMap(mapName, element) {
        const hiddenInput = getEl("wizard-map");
        if (hiddenInput) hiddenInput.value = String(mapName || "TheIsland");
        if (typeof document !== "undefined" && document.querySelectorAll) {
            document.querySelectorAll(".map-card").forEach((c) => c.classList.remove("selected"));
        }
        if (element && element.classList) {
            element.classList.add("selected");
        }
    }

    function updateModCardVisual(cardElem, isAdded) {
        if (!cardElem) return;
        const tag = cardElem.querySelector ? cardElem.querySelector(".mod-status-tag") : null;
        if (isAdded) {
            if (cardElem.style) {
                cardElem.style.borderColor = "#3fb950";
                cardElem.style.background = "rgba(63, 185, 80, 0.08)";
            }
            if (tag) {
                tag.textContent = t("installer.mod_added", null, "✓ Añadido");
                if (tag.style) {
                    tag.style.background = "#238636";
                    tag.style.color = "#ffffff";
                }
            }
        } else {
            if (cardElem.style) {
                cardElem.style.borderColor = "var(--border-color)";
                cardElem.style.background = "var(--bg-subtle)";
            }
            if (tag) {
                tag.textContent = t("installer.mod_add", null, "+ Añadir");
                if (tag.style) {
                    tag.style.background = "rgba(56, 139, 253, 0.1)";
                    tag.style.color = "#58a6ff";
                }
            }
        }
    }

    function toggleWizardMod(modId, cardElem) {
        const input = getEl("wizard-mods");
        if (!input) return;
        const cleanId = sanitizeModId(modId);
        if (!cleanId) return;

        let ids = String(input.value || "")
            .split(",")
            .map((s) => sanitizeModId(s.trim()))
            .filter(Boolean);

        const exists = ids.includes(cleanId);
        if (exists) {
            ids = ids.filter((id) => id !== cleanId);
            updateModCardVisual(cardElem, false);
        } else {
            ids.push(cleanId);
            updateModCardVisual(cardElem, true);
        }
        input.value = ids.join(",");
    }

    function applyModPreset(presetKey) {
        const preset = MOD_PRESETS[presetKey];
        if (!preset) return [];
        const input = getEl("wizard-mods");
        const cleanIds = preset.ids.map(sanitizeModId).filter(Boolean);
        if (input) {
            input.value = cleanIds.join(",");
        }
        if (typeof document !== "undefined" && document.querySelectorAll) {
            document.querySelectorAll(".mod-wizard-card").forEach((card) => {
                const cardId = sanitizeModId((card.id || "").replace("mod-card-", ""));
                updateModCardVisual(card, cleanIds.includes(cardId));
            });
        }
        notify(
            t("installer.preset_applied", null, "Preset aplicado: ") + esc(preset.label),
            "info"
        );
        return cleanIds;
    }

    function collectInstallerPayload() {
        const val = (id, fallback) => U().getVal(id, fallback);
        const maxPlayersRaw = parseInt(val("wizard-max-players", "20"), 10);
        const modIdsClean = val("wizard-mods", "")
            .split(",")
            .map((s) => sanitizeModId(s.trim()))
            .filter(Boolean)
            .join(",");

        return {
            world: val("wizard-map", "TheIsland") || "TheIsland",
            session_name: val("wizard-session-name", "ARK Server") || "ARK Server",
            server_password: val("wizard-server-pass", ""),
            admin_password: val("wizard-admin-pass", "adminpass") || "adminpass",
            max_players: Number.isFinite(maxPlayersRaw) && maxPlayersRaw > 0 ? maxPlayersRaw : 20,
            server_pve: val("wizard-mode", "pvp") === "pve",
            xp_multiplier: val("wizard-xp", "1.0") || "1.0",
            taming_multiplier: val("wizard-taming", "1.0") || "1.0",
            harvest_multiplier: val("wizard-harvest", "1.0") || "1.0",
            hatch_multiplier: val("wizard-hatch", "1.0") || "1.0",
            mature_multiplier: val("wizard-mature", "1.0") || "1.0",
            mod_ids: modIdsClean
        };
    }

    function renderPresetSummaryHtml(presetKey) {
        const preset = MOD_PRESETS[presetKey];
        if (!preset) return "";
        const safeLabel = esc(preset.label);
        const safeIds = preset.ids.map((id) => esc(sanitizeModId(id))).filter(Boolean).join(", ");
        return `<div class="preset-summary"><strong>${safeLabel}</strong> <code>${safeIds}</code></div>`;
    }

    async function startServerInstallation(e) {
        if (e && typeof e.preventDefault === "function") e.preventDefault();
        const ok = await askConfirm({
            title: t("installer.confirm_title", null, "Instalación del Servidor ARK"),
            message: t(
                "installer.confirm_msg",
                null,
                "¿Deseas guardar estas configuraciones e iniciar la descarga del servidor de ARK con SteamCMD?"
            ),
            confirmText: t("installer.confirm_btn", null, "Instalar Servidor")
        });
        if (!ok) return false;

        const payload = collectInstallerPayload();
        notify(t("installer.starting", null, "Iniciando descarga con SteamCMD..."), "info");
        try {
            const res = await fetch("/api/server/install", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json().catch(() => ({}));
            if (res.ok && data && data.success) {
                notify(
                    t("installer.started", null, "Descarga iniciada. Redirigiendo a la consola..."),
                    "success"
                );
                if (typeof global.switchTab === "function") {
                    global.switchTab("console");
                }
                return true;
            }
            const errMsg = (data && data.error)
                ? esc(String(data.error))
                : t("installer.error", null, "Error al iniciar la instalación.");
            notify(errMsg, "error");
            return false;
        } catch (err) {
            notify(
                t("installer.conn_error", null, "Error de conexión al iniciar instalación."),
                "error"
            );
            return false;
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", () => {
            if (typeof document === "undefined" || !document.querySelectorAll) return;
            const input = getEl("wizard-mods");
            const currentIds = String((input && input.value) || "")
                .split(",")
                .map((s) => sanitizeModId(s.trim()))
                .filter(Boolean);
            document.querySelectorAll(".mod-wizard-card").forEach((card) => {
                const cardId = sanitizeModId((card.id || "").replace("mod-card-", ""));
                updateModCardVisual(card, currentIds.includes(cardId));
            });
        });
    }

    const ArkInstaller = {
        MOD_PRESETS,
        escapeHtml: esc,
        selectMap,
        toggleWizardMod,
        applyModPreset,
        collectInstallerPayload,
        renderPresetSummaryHtml,
        startServerInstallation
    };

    global.ArkInstaller = ArkInstaller;
    global.selectMap = selectMap;
    global.startServerInstallation = startServerInstallation;
    if (typeof global.toggleWizardMod !== "function") {
        global.toggleWizardMod = toggleWizardMod;
    }
})(typeof window !== "undefined" ? window : globalThis);
