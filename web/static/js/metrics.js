// --- ARK Server Manager: Módulo de Métricas, Telemetría y Watchdog Anti-OOM ---
(function (global) {
    "use strict";

    let metricsChart = null;
    let metricsPollTimer = null;
    let visibilityListenerBound = false;
    let ramAlertCloseBound = false;
    let dismissedRamAlertLevel = null;
    let lastMetricsData = null;

    const RAM_ALERT_THRESHOLD_PERCENT = 85;
    const RAM_CRITICAL_THRESHOLD_PERCENT = 92;

    function t(key, vars, fallback) {
        if (global.I18n && typeof global.I18n.t === "function") {
            return global.I18n.t(key, vars, fallback);
        }
        if (global.App && typeof global.App.t === "function") {
            return global.App.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function getEl(id) {
        if (typeof document === "undefined" || !document.getElementById) return null;
        return document.getElementById(id);
    }

    function setText(id, text) {
        const el = getEl(id);
        if (el) el.textContent = text;
        return el;
    }

    function initChart() {
        const ctx = getEl("metrics-chart");
        if (!ctx) return null;
        if (typeof global.Chart !== "function") return null;

        if (metricsChart && typeof metricsChart.destroy === "function") {
            metricsChart.destroy();
        }

        metricsChart = new global.Chart(ctx, {
            type: "line",
            data: {
                labels: [],
                datasets: [
                    {
                        label: t("metrics.chart.cpu", null, "CPU (%)"),
                        borderColor: "#10b981",
                        backgroundColor: "rgba(16, 185, 129, 0.1)",
                        data: [],
                        tension: 0.3,
                        fill: true,
                        pointRadius: 2,
                        pointHoverRadius: 4
                    },
                    {
                        label: t("metrics.chart.ram", null, "RAM Servidor (GB)"),
                        borderColor: "#06b6d4",
                        backgroundColor: "rgba(6, 182, 212, 0.1)",
                        data: [],
                        tension: 0.3,
                        fill: true,
                        pointRadius: 2,
                        pointHoverRadius: 4
                    }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: { beginAtZero: true, grid: { color: "rgba(255,255,255,0.05)" } },
                    x: { grid: { display: false } }
                },
                plugins: {
                    legend: { labels: { color: "#94a3b8" } }
                }
            }
        });

        return metricsChart;
    }

    function updateRamAlertBanner(curr) {
        const banner = getEl("ram-alert-banner");
        if (!banner || !curr || typeof curr !== "object") {
            return { active: false, level: "none", present: !!banner };
        }

        const statusStr = String(curr.status || "").toUpperCase();
        const isOffline = statusStr === "OFFLINE";
        const ramPct = Number(curr.ram_percent);
        const hasRamPct = Number.isFinite(ramPct);
        const ramUsed = curr.ram_used_gb !== undefined ? curr.ram_used_gb : curr.ark_ram_gb;
        const ramTotal = curr.ram_total_gb !== undefined ? curr.ram_total_gb : null;

        const explicitAlert = Boolean(curr.oom_warning || curr.ram_alert || curr.oom_risk);
        const explicitLevel = curr.ram_alert_level ? String(curr.ram_alert_level).toLowerCase() : "";

        let level = "none";
        if (explicitAlert && explicitLevel === "critical") {
            level = "critical";
        } else if (explicitAlert && explicitLevel === "warning") {
            level = "warning";
        } else if (explicitAlert) {
            level = hasRamPct && ramPct >= RAM_CRITICAL_THRESHOLD_PERCENT ? "critical" : "warning";
        } else if (!isOffline && hasRamPct) {
            if (ramPct >= RAM_CRITICAL_THRESHOLD_PERCENT) {
                level = "critical";
            } else if (ramPct >= RAM_ALERT_THRESHOLD_PERCENT) {
                level = "warning";
            }
        }

        const isActive = level !== "none";

        if (!isActive) {
            dismissedRamAlertLevel = null;
        }

        const isDismissed = isActive && (
            dismissedRamAlertLevel === level ||
            (dismissedRamAlertLevel === "critical" && level === "warning")
        );

        const closeBtn = getEl("ram-alert-close");
        if (closeBtn && !ramAlertCloseBound && typeof closeBtn.addEventListener === "function") {
            ramAlertCloseBound = true;
            closeBtn.addEventListener("click", () => {
                dismissedRamAlertLevel = banner.dataset ? (banner.dataset.level || "warning") : "warning";
                banner.style.display = "none";
                if (banner.classList) {
                    banner.classList.remove("active");
                    banner.classList.add("hidden");
                }
                if (banner.setAttribute) {
                    banner.setAttribute("aria-hidden", "true");
                }
            });
        }

        if (isActive && !isDismissed) {
            banner.style.display = "";
            if (banner.classList) {
                banner.classList.remove("hidden", "warning", "critical");
                banner.classList.add("active", level);
            }
            if (banner.setAttribute) {
                banner.setAttribute("aria-hidden", "false");
                banner.setAttribute("data-level", level);
            }
            if (banner.dataset) {
                banner.dataset.level = level;
                banner.dataset.ramAlertActive = "true";
            }

            const pctLabel = hasRamPct ? `${ramPct.toFixed(1)}%` : "";
            const usageLabel = (ramUsed !== undefined && ramTotal !== null && ramTotal !== undefined)
                ? `${ramUsed} / ${ramTotal} GB`
                : (ramUsed !== undefined ? `${ramUsed} GB` : "");

            const defaultMsg = level === "critical"
                ? t(
                    "metrics.oom_critical",
                    { pct: pctLabel, usage: usageLabel },
                    `Alerta crítica anti-OOM: uso de memoria muy alto${pctLabel ? ` (${pctLabel})` : ""}${usageLabel ? ` — ${usageLabel}` : ""}.`
                )
                : t(
                    "metrics.oom_warning",
                    { pct: pctLabel, usage: usageLabel },
                    `Advertencia anti-OOM: memoria RAM elevada${pctLabel ? ` (${pctLabel})` : ""}${usageLabel ? ` — ${usageLabel}` : ""}.`
                );

            const msgText = curr.ram_alert_message ? String(curr.ram_alert_message) : defaultMsg;
            const textEl = getEl("ram-alert-text") || getEl("ram-alert-message");
            if (textEl) {
                textEl.textContent = msgText;
            }
            const pctEl = getEl("ram-alert-pct");
            if (pctEl) pctEl.textContent = pctLabel;
            const usageEl = getEl("ram-alert-usage");
            if (usageEl) usageEl.textContent = usageLabel;

            if (banner.dataset) banner.dataset.message = msgText;
        } else {
            banner.style.display = "none";
            if (banner.classList) {
                banner.classList.remove("active", "warning", "critical");
                banner.classList.add("hidden");
            }
            if (banner.setAttribute) {
                banner.setAttribute("aria-hidden", "true");
                banner.setAttribute("data-level", "none");
            }
            if (banner.dataset) {
                banner.dataset.level = "none";
                banner.dataset.ramAlertActive = "false";
                banner.dataset.message = "";
            }
        }

        return { active: isActive, level: level, present: true };
    }

    function applyMetrics(data) {
        if (!data || !data.current) return;
        lastMetricsData = data;
        const curr = data.current;
        const statusStr = String(curr.status || "OFFLINE");
        const statusLower = statusStr.toLowerCase();
        const isOffline = statusStr.toUpperCase() === "OFFLINE";

        // Formateo usando cuotas/límites configurados (CPU_LIMIT, MEM_LIMIT, DISK_QUOTA_GB)
        const ramTotal = curr.ram_total_gb !== undefined ? curr.ram_total_gb : 0;
        const arkRam = curr.ark_ram_gb !== undefined ? curr.ark_ram_gb : 0;
        const ramPct = curr.app_ram_percent !== undefined ? curr.app_ram_percent : (curr.ram_percent !== undefined ? curr.ram_percent : 0);
        const diskQuota = Number(curr.disk_quota_gb || 0);
        const diskUsed = curr.app_disk_used_gb !== undefined ? curr.app_disk_used_gb : (curr.disk_used_gb !== undefined ? curr.disk_used_gb : 0);
        const diskText = diskQuota > 0 ? `${diskUsed} / ${diskQuota} GB` : `${diskUsed} GB`;
        const diskPct = diskQuota > 0
            ? (curr.app_disk_percent !== undefined ? Number(curr.app_disk_percent) : 0)
            : (curr.disk_percent !== undefined ? Number(curr.disk_percent) : 0);

        // Actualizar Tarjetas de Métricas
        setText("val-cpu", `${curr.cpu_percent !== undefined ? curr.cpu_percent : 0}%`);
        setText("val-ram", `${curr.app_ram_gb !== undefined ? curr.app_ram_gb : (curr.ram_used_gb || 0)} / ${ramTotal} GB`);
        setText("val-ark-ram", ramTotal ? `${arkRam} / ${ramTotal} GB` : `${arkRam} GB`);
        setText("val-disk", diskText);

        const valDiskPct = getEl("val-disk-pct");
        if (valDiskPct) {
            valDiskPct.textContent = diskQuota > 0 ? `${diskPct.toFixed(1)}%` : "";
        }
        const valRamPct = getEl("val-ram-pct");
        if (valRamPct) {
            valRamPct.textContent = `${Number(ramPct).toFixed(1)}%`;
        }

        // Actualizar Tarjeta de Supervivientes en Métricas
        const pOnline = curr.players_online !== undefined ? curr.players_online : 0;
        const pMax = curr.max_players || 20;
        setText("val-players-metric", `${pOnline} / ${pMax}`);

        // Actualizar Banner Superior
        const topStatus = getEl("top-server-status");
        if (topStatus) {
            topStatus.textContent = statusStr;
            topStatus.className = `overview-val status-text-inline ${statusLower}`;
        }
        const rawUptime = curr.uptime_formatted;
        const uptimeText = (curr.uptime_seconds !== undefined && Number(curr.uptime_seconds) <= 0) ||
            rawUptime === "Inactivo" || rawUptime === "Inactive" || rawUptime === "Idle"
            ? t("banner.uptime_idle", null, "Inactivo")
            : (rawUptime || "-");
        setText("top-server-uptime", uptimeText);
        setText("top-server-cpu", `${isOffline ? 0.0 : (curr.cpu_percent !== undefined ? curr.cpu_percent : 0)} %`);
        setText("top-server-ark-memory", ramTotal ? `${arkRam} / ${ramTotal} GB` : `${arkRam} GB`);
        setText("top-server-disk", diskText);
        setText("top-server-players", `${pOnline} / ${pMax}`);

        // Header Status Pill (opcional / heredado)
        const statusPill = getEl("status-pill");
        if (statusPill) statusPill.className = `status-pill ${statusLower}`;
        setText("status-text", statusStr);

        // Stat Boxes de Consola
        const cpuValToDisplay = isOffline ? 0.0 : Number(curr.cpu_percent || 0);
        setText("stat-cpu-val", `${cpuValToDisplay}%`);
        const statCpuBar = getEl("stat-cpu-bar");
        if (statCpuBar && statCpuBar.style) {
            statCpuBar.style.width = `${Math.min(Math.max(cpuValToDisplay, 0), 100)}%`;
        }

        const cpuLimitTxt = curr.cpu_limit_cores ? `Límite ${curr.cpu_limit_cores} vCPU` : `${curr.num_cores || "-"} vCPU`;
        const cpuSubtext = isOffline
            ? t("metrics.cpu_idle_limit", { limit: cpuLimitTxt }, `Servidor inactivo (${cpuLimitTxt})`)
            : t(
                "metrics.cpu_active_limit",
                { limit: cpuLimitTxt },
                `Carga Servidor ARK (${cpuLimitTxt})`
            );
        setText("stat-cpu-subtext", cpuSubtext);
        setText("val-cpu-subtext", cpuSubtext);

        setText("stat-mem-val", ramTotal ? `${arkRam} / ${ramTotal} GB` : `${arkRam} GB`);
        const statMemBar = getEl("stat-mem-bar");
        if (statMemBar && statMemBar.style) {
            statMemBar.style.width = `${Math.min(Math.max(Number(ramPct) || 0, 0), 100)}%`;
        }

        setText("stat-disk-val", diskText);
        const statDiskBar = getEl("stat-disk-bar");
        if (statDiskBar && statDiskBar.style) {
            statDiskBar.style.width = `${Math.min(Math.max(diskQuota > 0 ? diskPct : 0, 0), 100)}%`;
        }

        // Sincronizar bloqueo de botones de energía en Consola según estado real
        const stUpper = statusStr.toUpperCase();
        const isRunning = stUpper === "RUNNING" || stUpper === "ONLINE";
        const isStarting = stUpper === "STARTING";
        const isStopping = stUpper === "STOPPING";
        const setPowerBtn = (id, disabled) => {
            const btn = getEl(id);
            if (!btn) return;
            btn.disabled = Boolean(disabled);
            if (btn.style) {
                btn.style.opacity = disabled ? "0.45" : "";
                btn.style.cursor = disabled ? "not-allowed" : "";
            }
        };
        setPowerBtn("btn-server-start", isRunning || isStarting || isStopping);
        setPowerBtn("btn-server-stop", (!isRunning && !isStarting) || isStopping);
        setPowerBtn("btn-server-restart", !isRunning || isStopping);

        // Banner anti-OOM (#ram-alert-banner)
        updateRamAlertBanner(curr);

        // Actualizar Gráfico Chart.js
        if (metricsChart && Array.isArray(data.history)) {
            metricsChart.data.labels = data.history.map(h => h.timestamp);
            metricsChart.data.datasets[0].data = data.history.map(h => h.cpu_percent);
            metricsChart.data.datasets[1].data = data.history.map(h => h.ark_ram_gb);
            if (typeof metricsChart.update === "function") {
                metricsChart.update("none");
            }
        }
    }

    async function fetchMetricsOnce() {
        try {
            if (typeof global.fetch !== "function") return null;
            const res = await global.fetch("/api/metrics", {
                cache: "no-store",
                credentials: "same-origin"
            });
            if (res && res.status === 401) {
                stopPolling();
                if (typeof global.location !== "undefined" && global.location.pathname !== "/login") {
                    global.location.href = "/login";
                }
                return null;
            }
            if (!res || !res.ok || typeof res.json !== "function") return null;
            const data = await res.json();
            applyMetrics(data);
            return data;
        } catch (e) {
            return null;
        }
    }

    function scheduleNextMetricsPoll() {
        if (metricsPollTimer) {
            clearTimeout(metricsPollTimer);
            metricsPollTimer = null;
        }
        const delay = (typeof document !== "undefined" && document.hidden) ? 10000 : 2500;
        metricsPollTimer = setTimeout(async () => {
            await fetchMetricsOnce();
            scheduleNextMetricsPoll();
        }, delay);
    }

    function initMetricsPolling() {
        fetchMetricsOnce();
        scheduleNextMetricsPoll();

        if (!visibilityListenerBound && typeof document !== "undefined" && document.addEventListener) {
            visibilityListenerBound = true;
            document.addEventListener("visibilitychange", () => {
                if (!document.hidden) {
                    fetchMetricsOnce();
                    scheduleNextMetricsPoll();
                }
            });
        }
    }

    function stopPolling() {
        if (metricsPollTimer) {
            clearTimeout(metricsPollTimer);
            metricsPollTimer = null;
        }
    }

    function resize() {
        if (metricsChart && typeof metricsChart.resize === "function") {
            metricsChart.resize();
        }
    }

    function rerenderFromState() {
        if (metricsChart && metricsChart.data && Array.isArray(metricsChart.data.datasets)) {
            if (metricsChart.data.datasets[0]) {
                metricsChart.data.datasets[0].label = t("metrics.chart.cpu", null, "CPU (%)");
            }
            if (metricsChart.data.datasets[1]) {
                metricsChart.data.datasets[1].label = t("metrics.chart.ram", null, "RAM Servidor (GB)");
            }
            if (typeof metricsChart.update === "function") {
                metricsChart.update("none");
            }
        }
        if (lastMetricsData) {
            applyMetrics(lastMetricsData);
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", rerenderFromState);
    }

    const ArkMetrics = {
        RAM_ALERT_THRESHOLD_PERCENT,
        RAM_CRITICAL_THRESHOLD_PERCENT,
        initChart,
        initPolling: initMetricsPolling,
        initMetricsPolling,
        fetchOnce: fetchMetricsOnce,
        fetchMetricsOnce,
        applyMetrics,
        updateRamAlertBanner,
        rerenderFromState,
        resize,
        stopPolling,
        getChart: () => metricsChart,
        getLastMetrics: () => lastMetricsData
    };

    global.ArkMetrics = ArkMetrics;
    global.initChart = initChart;
    global.initMetricsPolling = initMetricsPolling;
    global.fetchMetricsOnce = fetchMetricsOnce;
})(typeof window !== "undefined" ? window : globalThis);
