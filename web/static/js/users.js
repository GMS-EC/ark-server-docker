// Usuarios, roles y permisos (RBAC) — window.ArkUsers
(function (global) {
    "use strict";

    const state = {
        initialized: false,
        authContext: null,
        permissionsCatalog: [],
        roles: [],
        users: [],
        instances: [],
        activeSubtab: "users",
        autoSwitchGuard: false,
        editingUserId: null,
        editingRoleId: null,
        last2faStatus: null,
        lastPasskeys: null,
        lastWebauthnAvailable: true,
        lastSessions: null
    };

    const U = () => global.ArkUtils;
    const escapeHtml = (str) => U().escapeHtml(str);
    const tr = (key, vars, fallback) => U().t(key, vars, fallback);
    const notify = (message, type) => U().notify(message, type);
    const confirmAction = (opts) => U().askConfirm(opts);
    const formatApiError = (payload, status) => U().formatApiError(payload, status);

    function translateRoleName(role) {
        if (!role) return "-";
        const id = String(role.id || role.role_id || "");
        const rawName = role.name || role.role_name || id || "-";
        if (role.is_system === true && id) {
            return tr(`rbac.role.${id}.name`, null, rawName);
        }
        return rawName;
    }

    function translateRoleDesc(role) {
        if (!role || !role.description) return "";
        const id = String(role.id || "");
        if (role.is_system === true && id) {
            return tr(`rbac.role.${id}.desc`, null, role.description);
        }
        return role.description;
    }

    function translateUserRoleLabel(user) {
        if (!user) return "-";
        if (user.is_owner) return tr("rbac.role.owner.name", null, "Owner");
        const roleId = String(user.role_id || "");
        const matched = roleId ? state.roles.find((r) => r && r.id === roleId) : null;
        if (matched) return translateRoleName(matched);
        if (user.role_is_system === true && roleId) {
            return tr(`rbac.role.${roleId}.name`, null, user.role_name || roleId || "-");
        }
        return user.role_name || roleId || "-";
    }

    function translatePermLabel(perm) {
        if (!perm || !perm.key) return "";
        return tr(`rbac.perm.${perm.key}.label`, null, perm.label || perm.key);
    }

    function translatePermDesc(perm) {
        if (!perm || !perm.key) return "";
        return tr(`rbac.perm.${perm.key}.desc`, null, perm.description || "");
    }

    function translatePermGroup(groupName) {
        const g = String(groupName || "general");
        return tr(`rbac.group.${g.toLowerCase()}`, null, groupName || "General");
    }

    function setBoxError(id, message) {
        const el = U().getEl(id);
        if (!el) return;
        if (!message) {
            el.textContent = "";
            el.style.display = "none";
            return;
        }
        el.textContent = String(message);
        el.style.display = "block";
    }

    function getEffectivePermissions() {
        const ctx = state.authContext;
        if (!ctx || !Array.isArray(ctx.effective_permissions)) return [];
        return ctx.effective_permissions;
    }

    function isOwnerActor() {
        const ctx = state.authContext;
        if (!ctx) return false;
        if (ctx.user && ctx.user.is_owner) return true;
        return getEffectivePermissions().includes("*");
    }

    function hasPermission(permKey) {
        if (!permKey) return true;
        if (isOwnerActor()) return true;
        const perms = getEffectivePermissions();
        if (perms.includes("*")) return true;
        return perms.includes(permKey);
    }

    function hasAnyPermission(spec) {
        if (!spec) return true;
        const keys = Array.isArray(spec)
            ? spec
            : String(spec).split(",").map((s) => s.trim()).filter(Boolean);
        if (keys.length === 0) return true;
        return keys.some((k) => hasPermission(k));
    }

    function canManageUsers() {
        return isOwnerActor() || hasPermission("users.manage");
    }

    function canManageRoles() {
        return isOwnerActor() || hasPermission("roles.manage");
    }

    function syncInstanceFallback(instanceId) {
        const cleaned = (typeof instanceId === "string" && /^[a-zA-Z0-9_-]{1,64}$/.test(instanceId.trim()))
            ? instanceId.trim()
            : "main";
        try {
            if (typeof global.localStorage !== "undefined" && global.localStorage) {
                global.localStorage.setItem("ark_active_instance", cleaned);
            }
        } catch (_) {}
        if (typeof document !== "undefined") {
            document.cookie = `ark_instance=${encodeURIComponent(cleaned)}; path=/; SameSite=Lax`;
            const shell = document.getElementById("app-shell");
            if (shell) shell.setAttribute("data-active-instance", cleaned);
        }
        try {
            global.currentInstanceId = cleaned;
        } catch (_) {}
    }

    function getCurrentInstanceValue(fallbackFromApi) {
        if (global.App && typeof global.App.getInstanceId === "function") {
            const val = global.App.getInstanceId();
            if (val) return val;
        }
        if (typeof global.currentInstanceId === "string" && global.currentInstanceId.trim()) {
            return global.currentInstanceId.trim();
        }
        if (fallbackFromApi) return fallbackFromApi;
        try {
            if (typeof global.localStorage !== "undefined" && global.localStorage) {
                const stored = global.localStorage.getItem("ark_active_instance");
                if (stored) return stored;
            }
        } catch (_) {}
        return "main";
    }

    function maybeAutoSelectInstance(data) {
        if (!data || !Array.isArray(data.accessible_instances)) return null;
        const accessible = data.accessible_instances.filter((id) => typeof id === "string" && id.trim());
        if (accessible.includes("*") || accessible.length === 0) return null;

        const currentActive = getCurrentInstanceValue(data.instance_id);
        if (accessible.includes(currentActive)) return null;

        const firstId = accessible[0];
        if (state.autoSwitchGuard) return firstId;

        state.autoSwitchGuard = true;
        try {
            syncInstanceFallback(firstId);
            if (typeof global.onSwitchClusterServer === "function") {
                global.onSwitchClusterServer(firstId, {
                    skipAuthRefresh: true,
                    skipClusterReload: true,
                    isAutoSwitch: true
                });
            }
        } finally {
            state.autoSwitchGuard = false;
        }
        return firstId;
    }

    function updateHeaderIdentity(data) {
        if (typeof document === "undefined") return;
        const userEl = document.getElementById("header-current-user");
        const roleEl = document.getElementById("header-current-role");
        const user = data && data.user ? data.user : null;
        if (userEl) {
            userEl.textContent = user ? (user.display_name || user.username || "-") : "-";
        }
        if (roleEl) {
            roleEl.textContent = user ? translateUserRoleLabel(user) : "-";
        }
    }

    function findFirstAllowedTabId() {
        if (typeof document === "undefined") return null;
        const buttons = document.querySelectorAll("#nav-server-group .nav-btn[data-tab], .nav-btn[data-tab]");
        for (let i = 0; i < buttons.length; i++) {
            const btn = buttons[i];
            const tabId = btn.getAttribute("data-tab");
            if (!tabId) continue;
            if (btn.style && btn.style.display === "none") continue;
            return tabId;
        }
        return null;
    }

    function applyHeaderRbac() {
        if (typeof document === "undefined") return;
        const ctx = state.authContext;
        if (!ctx) return;

        updateHeaderIdentity(ctx);

        // #tab-btn-users visible only if owner / users.manage / roles.manage
        const usersBtn = document.getElementById("tab-btn-users");
        const canOpenUsersTab = canManageUsers() || canManageRoles();
        if (usersBtn) {
            usersBtn.style.display = canOpenUsersTab ? "" : "none";
        }

        // Apply data-rbac-perm on all navigation buttons
        const rbacButtons = document.querySelectorAll("[data-rbac-perm]");
        let activeTabHidden = false;
        let currentActiveTab = null;

        const activePane = document.querySelector(".tab-pane.active");
        if (activePane && activePane.id && activePane.id.startsWith("tab-")) {
            currentActiveTab = activePane.id.substring(4);
        }

        for (let i = 0; i < rbacButtons.length; i++) {
            const btn = rbacButtons[i];
            const permSpec = btn.getAttribute("data-rbac-perm");
            const allowed = hasAnyPermission(permSpec);
            btn.style.display = allowed ? "" : "none";
            if (!allowed && currentActiveTab && btn.getAttribute("data-tab") === currentActiveTab) {
                activeTabHidden = true;
            }
        }

        // Compact self password card visibility
        const myPwdSection = document.getElementById("my-password-section");
        if (myPwdSection) {
            myPwdSection.style.display = ctx.user && ctx.user.id ? "" : "none";
        }

        if (currentActiveTab === "users" && !canOpenUsersTab) {
            activeTabHidden = true;
        }

        if (activeTabHidden) {
            const fallbackTab = findFirstAllowedTabId();
            if (fallbackTab && fallbackTab !== currentActiveTab) {
                if (typeof global.switchTab === "function") {
                    global.switchTab(fallbackTab);
                } else {
                    const panes = document.querySelectorAll(".tab-pane");
                    for (let j = 0; j < panes.length; j++) {
                        panes[j].classList.remove("active");
                    }
                    const nextPane = document.getElementById(`tab-${fallbackTab}`);
                    if (nextPane) nextPane.classList.add("active");
                }
            }
        }
    }

    async function apiRequest(url, options) {
        const opts = Object.assign({ method: "GET" }, options || {});
        const headers = Object.assign({}, opts.headers || {});
        if (opts.body && typeof opts.body !== "string") {
            headers["Content-Type"] = "application/json";
            opts.body = JSON.stringify(opts.body);
        }
        opts.headers = headers;

        const res = await global.fetch(url, opts);
        let data = null;
        try {
            data = await res.json();
        } catch (_) {
            data = null;
        }
        return { ok: res.ok, status: res.status, data };
    }

    async function refreshAuthContext(instanceId) {
        if (state.autoSwitchGuard) return state.authContext;
        try {
            const headers = {};
            if (instanceId && typeof instanceId === "string" && instanceId.trim()) {
                headers["X-Ark-Instance"] = instanceId.trim();
            }
            const res = await apiRequest("/api/auth/me", { headers });
            if (!res.ok || !res.data) {
                return null;
            }
            state.authContext = res.data;
            if (Array.isArray(res.data.permission_catalog) && res.data.permission_catalog.length > 0) {
                state.permissionsCatalog = res.data.permission_catalog;
            }

            const switchedTo = maybeAutoSelectInstance(res.data);
            if (switchedTo) {
                // Reload context once for the newly selected accessible instance
                const nextRes = await apiRequest("/api/auth/me", {
                    headers: { "X-Ark-Instance": switchedTo }
                });
                if (nextRes.ok && nextRes.data) {
                    state.authContext = nextRes.data;
                    if (Array.isArray(nextRes.data.permission_catalog) && nextRes.data.permission_catalog.length > 0) {
                        state.permissionsCatalog = nextRes.data.permission_catalog;
                    }
                }
            }

            applyHeaderRbac();
            return state.authContext;
        } catch (_) {
            return null;
        }
    }

    function switchSubtab(subtab) {
        const allowUsers = canManageUsers();
        const allowRoles = canManageRoles();
        let target = subtab === "roles" ? "roles" : "users";
        if (target === "users" && !allowUsers && allowRoles) target = "roles";
        if (target === "roles" && !allowRoles && allowUsers) target = "users";
        state.activeSubtab = target;

        if (typeof document === "undefined") return;
        const usersSec = document.getElementById("users-section-users");
        const rolesSec = document.getElementById("users-section-roles");
        const usersBtn = document.getElementById("users-subtab-btn-users");
        const rolesBtn = document.getElementById("users-subtab-btn-roles");

        if (usersSec) usersSec.style.display = (target === "users" && allowUsers) ? "" : "none";
        if (rolesSec) rolesSec.style.display = (target === "roles" && allowRoles) ? "" : "none";

        if (usersBtn) {
            usersBtn.style.display = allowUsers ? "" : "none";
            usersBtn.setAttribute("aria-selected", target === "users" ? "true" : "false");
            usersBtn.className = target === "users" ? "btn btn-secondary" : "btn btn-outline";
            usersBtn.style.borderColor = target === "users" ? "var(--accent-primary)" : "";
            usersBtn.style.background = target === "users" ? "rgba(60, 163, 116, 0.16)" : "";
        }
        if (rolesBtn) {
            rolesBtn.style.display = allowRoles ? "" : "none";
            rolesBtn.setAttribute("aria-selected", target === "roles" ? "true" : "false");
            rolesBtn.className = target === "roles" ? "btn btn-secondary" : "btn btn-outline";
            rolesBtn.style.borderColor = target === "roles" ? "var(--accent-primary)" : "";
            rolesBtn.style.background = target === "roles" ? "rgba(60, 163, 116, 0.16)" : "";
        }
    }

    async function loadPermissions() {
        if (!canManageUsers() && !canManageRoles()) return [];
        const res = await apiRequest("/api/permissions");
        if (res.ok && res.data && Array.isArray(res.data.permissions)) {
            state.permissionsCatalog = res.data.permissions;
        }
        return state.permissionsCatalog;
    }

    async function loadRoles() {
        if (!canManageUsers() && !canManageRoles()) return [];
        setBoxError("roles-error-box", "");
        const res = await apiRequest("/api/roles");
        if (!res.ok) {
            setBoxError("roles-error-box", formatApiError(res.data, res.status));
            return [];
        }
        state.roles = (res.data && Array.isArray(res.data.roles)) ? res.data.roles : [];
        renderRolesList();
        return state.roles;
    }

    async function loadUsers() {
        if (!canManageUsers()) return [];
        setBoxError("users-error-box", "");
        const res = await apiRequest("/api/users");
        if (!res.ok) {
            setBoxError("users-error-box", formatApiError(res.data, res.status));
            return [];
        }
        state.users = (res.data && Array.isArray(res.data.users)) ? res.data.users : [];
        renderUsersTable();
        return state.users;
    }

    async function loadInstances() {
        if (!canManageUsers()) return [];
        const res = await apiRequest("/api/cluster/instances");
        if (res.ok && res.data && Array.isArray(res.data.instances)) {
            state.instances = res.data.instances;
        }
        return state.instances;
    }

    async function loadUsersTab() {
        bindEventsOnce();
        if (!state.authContext) {
            await refreshAuthContext();
        } else {
            applyHeaderRbac();
        }

        const allowUsers = canManageUsers();
        const allowRoles = canManageRoles();

        const subtabsBar = document.getElementById("users-subtabs-bar");
        if (subtabsBar) {
            subtabsBar.style.display = (allowUsers || allowRoles) ? "flex" : "none";
        }

        if (!allowUsers && allowRoles) {
            switchSubtab("roles");
            await loadPermissions();
            await loadRoles();
            return;
        }

        if (!allowUsers && !allowRoles) {
            const usersSec = document.getElementById("users-section-users");
            const rolesSec = document.getElementById("users-section-roles");
            if (usersSec) usersSec.style.display = "none";
            if (rolesSec) rolesSec.style.display = "none";
            return;
        }

        switchSubtab(state.activeSubtab || "users");
        await Promise.all([
            loadPermissions(),
            loadRoles(),
            allowUsers ? loadUsers() : Promise.resolve([]),
            allowUsers ? loadInstances() : Promise.resolve([])
        ]);
    }

    function formatUserScope(user) {
        const allLabel = tr("users.scope_all", null, "Todos (*)");
        const unassignedLabel = tr("users.scope_unassigned", null, "Sin asignar");
        if (user.is_owner) return allLabel;
        const list = Array.isArray(user.instances) ? user.instances : [];
        if (list.includes("*") || list.length === 0) {
            if (Array.isArray(user.memberships) && user.memberships.length > 0) {
                const ids = user.memberships.map((m) => m.instance_id).filter(Boolean);
                if (ids.includes("*")) return allLabel;
                if (ids.length > 0) return ids.join(", ");
            }
            return list.includes("*") ? allLabel : unassignedLabel;
        }
        return list.join(", ");
    }

    function hasPermissionOverride(user) {
        if (!user) return false;
        if (Array.isArray(user.permissions_override)) return true;
        if (Array.isArray(user.memberships)) {
            return user.memberships.some((m) => Array.isArray(m.permissions_override));
        }
        return false;
    }

    function renderUsersTable() {
        if (typeof document === "undefined") return;
        const tbody = document.getElementById("users-table-body");
        const countEl = document.getElementById("users-summary-count");
        if (countEl) {
            countEl.textContent = state.users.length === 1
                ? tr("users.count_one", { count: state.users.length }, "1 usuario")
                : tr("users.count_many", { count: state.users.length }, `${state.users.length} usuarios`);
        }
        if (!tbody) return;
        tbody.innerHTML = "";

        if (state.users.length === 0) {
            const trEl = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 7;
            td.style.cssText = "padding: 24px; text-align: center; color: var(--text-dim);";
            td.textContent = tr("users.empty_users", null, "No hay usuarios registrados.");
            trEl.appendChild(td);
            tbody.appendChild(trEl);
            return;
        }

        const actorIsOwner = isOwnerActor();

        state.users.forEach((user) => {
            const trEl = document.createElement("tr");
            trEl.style.borderBottom = "1px solid var(--border-color)";

            const tdUser = document.createElement("td");
            tdUser.style.cssText = "padding: 10px 14px; color: var(--text-main); font-weight: 600; font-family: var(--font-mono); font-size: 0.82rem;";
            tdUser.textContent = user.username || "";
            trEl.appendChild(tdUser);

            const tdName = document.createElement("td");
            tdName.style.cssText = "padding: 10px 14px; color: var(--text-muted);";
            tdName.textContent = user.display_name || "-";
            trEl.appendChild(tdName);

            const tdRole = document.createElement("td");
            tdRole.style.cssText = "padding: 10px 14px;";
            const roleBadge = document.createElement("span");
            roleBadge.className = "badge";
            roleBadge.style.cssText = user.is_owner
                ? "font-size: 0.72rem; padding: 2px 8px; border-radius: 4px; background: rgba(217, 155, 56, 0.16); color: #f0c068; border: 1px solid rgba(217, 155, 56, 0.35);"
                : "font-size: 0.72rem; padding: 2px 8px; border-radius: 4px; background: var(--bg-subtle); color: var(--text-main); border: 1px solid var(--border-color);";
            roleBadge.textContent = translateUserRoleLabel(user);
            tdRole.appendChild(roleBadge);
            trEl.appendChild(tdRole);

            const tdStatus = document.createElement("td");
            tdStatus.style.cssText = "padding: 10px 14px;";
            const statusBadge = document.createElement("span");
            statusBadge.style.cssText = user.is_active
                ? "font-size: 0.72rem; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: rgba(60, 163, 116, 0.16); color: #4ab885; border: 1px solid rgba(60, 163, 116, 0.35);"
                : "font-size: 0.72rem; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: rgba(212, 91, 91, 0.14); color: #f8a5a5; border: 1px solid rgba(212, 91, 91, 0.35);";
            statusBadge.textContent = user.is_active
                ? tr("users.status_active", null, "Activo")
                : tr("users.status_inactive", null, "Inactivo");
            tdStatus.appendChild(statusBadge);
            trEl.appendChild(tdStatus);

            const tdScope = document.createElement("td");
            tdScope.style.cssText = "padding: 10px 14px; color: var(--text-muted); font-size: 0.8rem;";
            tdScope.textContent = formatUserScope(user);
            trEl.appendChild(tdScope);

            const tdMode = document.createElement("td");
            tdMode.style.cssText = "padding: 10px 14px; font-size: 0.8rem;";
            const modeSpan = document.createElement("span");
            const isCustom = hasPermissionOverride(user);
            modeSpan.style.color = isCustom ? "var(--accent-info)" : "var(--text-dim)";
            modeSpan.textContent = isCustom
                ? tr("users.mode_custom", null, "Personalizado")
                : tr("users.mode_inherited", null, "Hereda del rol");
            tdMode.appendChild(modeSpan);
            trEl.appendChild(tdMode);

            const tdActions = document.createElement("td");
            tdActions.style.cssText = "padding: 10px 14px; text-align: right; white-space: nowrap;";
            const actWrap = document.createElement("div");
            actWrap.style.cssText = "display: inline-flex; gap: 6px; flex-wrap: nowrap; justify-content: flex-end;";

            const targetIsProtectedOwner = Boolean(user.is_owner) && !actorIsOwner;

            const makeBtn = (label, cls, onClick, disabled) => {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = cls;
                btn.textContent = label;
                btn.style.cssText = "padding: 4px 8px; font-size: 0.74rem;";
                if (disabled) {
                    btn.disabled = true;
                    btn.title = tr("users.owner_only_title", null, "Solo un propietario puede gestionar esta cuenta");
                    btn.style.opacity = "0.45";
                    btn.style.cursor = "not-allowed";
                } else {
                    btn.addEventListener("click", onClick);
                }
                return btn;
            };

            actWrap.appendChild(makeBtn(tr("users.action_edit", null, "Editar"), "btn btn-outline", () => openEditUserModal(user), targetIsProtectedOwner));
            actWrap.appendChild(makeBtn(tr("users.action_password", null, "Contraseña"), "btn btn-outline", () => openPasswordModal(user, false), targetIsProtectedOwner));
            actWrap.appendChild(makeBtn(tr("users.action_revoke", null, "Revocar sesiones"), "btn btn-outline", () => revokeUserSessions(user), targetIsProtectedOwner));
            actWrap.appendChild(makeBtn(user.is_active ? tr("users.action_deactivate", null, "Desactivar") : tr("users.action_activate", null, "Activar"), "btn btn-outline", () => toggleUserActive(user), targetIsProtectedOwner));
            actWrap.appendChild(makeBtn(tr("users.action_delete", null, "Borrar"), "btn btn-danger", () => deleteUser(user), targetIsProtectedOwner));

            tdActions.appendChild(actWrap);
            trEl.appendChild(tdActions);
            tbody.appendChild(trEl);
        });
    }

    function renderRolesList() {
        if (typeof document === "undefined") return;
        const container = document.getElementById("roles-list-container");
        const countEl = document.getElementById("roles-summary-count");
        if (countEl) {
            countEl.textContent = state.roles.length === 1
                ? tr("users.roles_count_one", { count: state.roles.length }, "1 rol")
                : tr("users.roles_count_many", { count: state.roles.length }, `${state.roles.length} roles`);
        }
        if (!container) return;
        container.innerHTML = "";

        if (state.roles.length === 0) {
            const empty = document.createElement("div");
            empty.style.cssText = "padding: 24px; text-align: center; color: var(--text-dim); border: 1px dashed var(--border-color); border-radius: var(--radius-md);";
            empty.textContent = tr("users.empty_roles", null, "No hay roles disponibles.");
            container.appendChild(empty);
            return;
        }

        state.roles.forEach((role) => {
            const card = document.createElement("div");
            card.style.cssText = "padding: 16px; border: 1px solid var(--border-color); border-radius: var(--radius-md); background: var(--bg-input); display: flex; flex-direction: column; gap: 10px;";

            const header = document.createElement("div");
            header.style.cssText = "display: flex; justify-content: space-between; align-items: flex-start; gap: 8px;";

            const titleWrap = document.createElement("div");
            const nameEl = document.createElement("div");
            nameEl.style.cssText = "font-size: 0.96rem; font-weight: 700; color: var(--text-main); display: flex; align-items: center; gap: 8px; flex-wrap: wrap;";
            nameEl.textContent = translateRoleName(role);
            if (role.is_system) {
                const sysBadge = document.createElement("span");
                sysBadge.style.cssText = "font-size: 0.68rem; font-weight: 600; padding: 2px 7px; border-radius: 4px; background: rgba(110, 168, 216, 0.16); color: var(--accent-info); border: 1px solid rgba(110, 168, 216, 0.35);";
                sysBadge.textContent = tr("users.badge_system", null, "Sistema");
                nameEl.appendChild(sysBadge);
            }
            titleWrap.appendChild(nameEl);

            const idEl = document.createElement("div");
            idEl.style.cssText = "font-size: 0.74rem; color: var(--text-dim); font-family: var(--font-mono); margin-top: 2px;";
            idEl.textContent = `${role.id || ""} · ${tr("users.role_user_count", { count: Number(role.user_count || 0) }, `${Number(role.user_count || 0)} usuarios`)}`;
            titleWrap.appendChild(idEl);

            header.appendChild(titleWrap);

            const actions = document.createElement("div");
            actions.style.cssText = "display: flex; gap: 6px; flex-shrink: 0;";
            const editBtn = document.createElement("button");
            editBtn.type = "button";
            editBtn.className = "btn btn-outline";
            editBtn.textContent = tr("users.action_edit", null, "Editar");
            editBtn.style.cssText = "padding: 4px 8px; font-size: 0.72rem;";
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn btn-danger";
            delBtn.textContent = tr("users.action_delete", null, "Borrar");
            delBtn.style.cssText = "padding: 4px 8px; font-size: 0.72rem;";

            if (role.is_system) {
                editBtn.disabled = true;
                delBtn.disabled = true;
                editBtn.title = tr("users.system_role_no_edit", null, "Los roles del sistema no se pueden editar");
                delBtn.title = tr("users.system_role_no_delete", null, "Los roles del sistema no se pueden eliminar");
                editBtn.style.opacity = "0.45";
                delBtn.style.opacity = "0.45";
                editBtn.style.cursor = "not-allowed";
                delBtn.style.cursor = "not-allowed";
            } else {
                editBtn.addEventListener("click", () => openEditRoleModal(role));
                delBtn.addEventListener("click", () => deleteRole(role));
            }
            actions.appendChild(editBtn);
            actions.appendChild(delBtn);
            header.appendChild(actions);
            card.appendChild(header);

            const descText = translateRoleDesc(role);
            if (descText) {
                const desc = document.createElement("div");
                desc.style.cssText = "font-size: 0.8rem; color: var(--text-muted); line-height: 1.4;";
                desc.textContent = descText;
                card.appendChild(desc);
            }

            const permsWrap = document.createElement("div");
            permsWrap.style.cssText = "display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px;";
            const perms = Array.isArray(role.permissions) ? role.permissions : [];
            if (perms.length === 0) {
                const none = document.createElement("span");
                none.style.cssText = "font-size: 0.74rem; color: var(--text-dim);";
                none.textContent = tr("users.role_no_perms", null, "Sin permisos activos");
                permsWrap.appendChild(none);
            } else {
                perms.forEach((p) => {
                    const chip = document.createElement("span");
                    chip.style.cssText = "font-size: 0.7rem; padding: 2px 7px; border-radius: 4px; background: var(--bg-subtle); color: var(--text-muted); border: 1px solid var(--border-color); font-family: var(--font-mono);";
                    chip.textContent = p === "*" ? tr("users.perms_all", null, "* (todos)") : String(p);
                    permsWrap.appendChild(chip);
                });
            }
            card.appendChild(permsWrap);
            container.appendChild(card);
        });
    }

    function renderPermissionCheckboxes(containerId, selectedList, options) {
        if (typeof document === "undefined") return;
        const container = document.getElementById(containerId);
        if (!container) return;
        container.innerHTML = "";

        const opts = options || {};
        const forceDisabled = Boolean(opts.disabled);
        const selected = new Set(Array.isArray(selectedList) ? selectedList : []);
        const actorIsOwner = isOwnerActor();

        const groups = {};
        state.permissionsCatalog.forEach((perm) => {
            if (!perm || !perm.key) return;
            const groupName = perm.group || "General";
            if (!groups[groupName]) groups[groupName] = [];
            groups[groupName].push(perm);
        });

        const groupNames = Object.keys(groups);
        if (groupNames.length === 0) {
            const empty = document.createElement("div");
            empty.style.cssText = "font-size: 0.8rem; color: var(--text-dim);";
            empty.textContent = tr("users.perms_empty_catalog", null, "No hay catálogo de permisos disponible.");
            container.appendChild(empty);
            return;
        }

        groupNames.forEach((groupName) => {
            const groupDiv = document.createElement("div");
            const groupTitle = document.createElement("div");
            groupTitle.style.cssText = "font-size: 0.74rem; font-weight: 700; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px;";
            groupTitle.textContent = translatePermGroup(groupName);
            groupDiv.appendChild(groupTitle);

            const itemsWrap = document.createElement("div");
            itemsWrap.style.cssText = "display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 6px;";

            groups[groupName].forEach((perm) => {
                const label = document.createElement("label");
                label.style.cssText = "display: flex; align-items: flex-start; gap: 7px; font-size: 0.8rem; color: var(--text-main); padding: 6px 8px; border-radius: 5px; background: var(--bg-subtle); border: 1px solid var(--border-color); cursor: pointer;";
                const descText = translatePermDesc(perm);
                if (descText) label.title = descText;

                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = perm.key;
                cb.setAttribute("data-perm-key", perm.key);
                cb.checked = selected.has(perm.key) || selected.has("*");
                cb.style.accentColor = "var(--accent-primary)";

                const actorLacks = !actorIsOwner && !hasPermission(perm.key);
                if (forceDisabled || actorLacks) {
                    cb.disabled = true;
                    label.style.opacity = "0.55";
                    label.style.cursor = "not-allowed";
                    if (actorLacks && !forceDisabled) {
                        label.title = tr("users.perm_cannot_grant", null, "No puedes otorgar un permiso que no posees");
                    }
                }

                const textWrap = document.createElement("span");
                const titleLine = document.createElement("span");
                titleLine.style.cssText = "display: block; font-weight: 600;";
                titleLine.textContent = translatePermLabel(perm);
                const keyLine = document.createElement("span");
                keyLine.style.cssText = "display: block; font-size: 0.7rem; color: var(--text-dim); font-family: var(--font-mono);";
                keyLine.textContent = perm.key;
                textWrap.appendChild(titleLine);
                textWrap.appendChild(keyLine);

                label.appendChild(cb);
                label.appendChild(textWrap);
                itemsWrap.appendChild(label);
            });

            groupDiv.appendChild(itemsWrap);
            container.appendChild(groupDiv);
        });
    }

    function readCheckedPermissions(containerId) {
        if (typeof document === "undefined") return [];
        const container = document.getElementById(containerId);
        if (!container) return [];
        const cbs = container.querySelectorAll("input[type='checkbox'][data-perm-key]");
        const out = [];
        for (let i = 0; i < cbs.length; i++) {
            if (cbs[i].checked) out.push(cbs[i].value);
        }
        return out;
    }

    function populateRoleSelect(selectedRoleId) {
        if (typeof document === "undefined") return;
        const select = document.getElementById("user-form-role");
        if (!select) return;
        select.innerHTML = "";
        const actorIsOwner = isOwnerActor();

        state.roles.forEach((role) => {
            const opt = document.createElement("option");
            opt.value = role.id;
            const roleLabel = translateRoleName(role);
            opt.textContent = roleLabel;
            if (role.id === "owner" && !actorIsOwner) {
                opt.disabled = true;
                opt.hidden = true;
                opt.textContent = tr("users.owner_only_option", { role: roleLabel }, `${roleLabel} (solo Owner)`);
            }
            if (role.id === selectedRoleId) {
                opt.selected = true;
            }
            select.appendChild(opt);
        });
    }

    function renderInstanceCheckboxes(selectedInstances) {
        if (typeof document === "undefined") return;
        const list = document.getElementById("user-scope-instances-list");
        if (!list) return;
        list.innerHTML = "";
        const selected = new Set(Array.isArray(selectedInstances) ? selectedInstances : []);

        if (state.instances.length === 0) {
            const empty = document.createElement("span");
            empty.style.cssText = "font-size: 0.78rem; color: var(--text-dim);";
            empty.textContent = tr("users.no_maps", null, "No hay mapas disponibles.");
            list.appendChild(empty);
            return;
        }

        state.instances.forEach((inst) => {
            const label = document.createElement("label");
            label.style.cssText = "display: inline-flex; align-items: center; gap: 6px; font-size: 0.8rem; color: var(--text-main); padding: 5px 10px; border-radius: 5px; background: var(--bg-subtle); border: 1px solid var(--border-color); cursor: pointer;";
            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.value = inst.id;
            cb.setAttribute("data-instance-id", inst.id);
            cb.checked = selected.has(inst.id);
            cb.style.accentColor = "var(--accent-primary)";
            const text = document.createElement("span");
            text.textContent = `${inst.name || inst.id} (${inst.id})`;
            label.appendChild(cb);
            label.appendChild(text);
            list.appendChild(label);
        });
    }

    function updateScopeVisibility() {
        if (typeof document === "undefined") return;
        const specificRadio = document.getElementById("user-scope-specific");
        const wrap = document.getElementById("user-scope-instances-wrap");
        if (wrap) {
            wrap.style.display = (specificRadio && specificRadio.checked) ? "" : "none";
        }
    }

    function updateOverrideCheckboxesState() {
        if (typeof document === "undefined") return;
        const toggle = document.getElementById("user-form-override-toggle");
        const list = document.getElementById("user-form-permissions-list");
        const enabled = Boolean(toggle && toggle.checked);
        if (list) {
            list.style.opacity = enabled ? "1" : "0.55";
            const actorIsOwner = isOwnerActor();
            const cbs = list.querySelectorAll("input[type='checkbox'][data-perm-key]");
            for (let i = 0; i < cbs.length; i++) {
                const cb = cbs[i];
                const key = cb.getAttribute("data-perm-key");
                const actorLacks = !actorIsOwner && !hasPermission(key);
                cb.disabled = !enabled || actorLacks;
            }
        }
    }

    function openModal(id) {
        const el = typeof document !== "undefined" ? document.getElementById(id) : null;
        if (el) {
            el.style.display = "flex";
            el.classList.add("open");
        }
    }

    function closeModal(id) {
        const el = typeof document !== "undefined" ? document.getElementById(id) : null;
        if (el) {
            el.style.display = "none";
            el.classList.remove("open");
        }
    }

    function openCreateUserModal() {
        state.editingUserId = null;
        setBoxError("user-form-error", "");
        const title = document.getElementById("user-form-title");
        if (title) title.textContent = tr("users.modal_user_new", null, "Nuevo Usuario");

        const idInput = document.getElementById("user-form-id");
        if (idInput) idInput.value = "";
        const usernameInput = document.getElementById("user-form-username");
        if (usernameInput) {
            usernameInput.value = "";
            usernameInput.disabled = false;
        }
        const displayInput = document.getElementById("user-form-display-name");
        if (displayInput) displayInput.value = "";
        const pwdWrap = document.getElementById("user-form-password-wrap");
        const pwdInput = document.getElementById("user-form-password");
        if (pwdWrap) pwdWrap.style.display = "";
        if (pwdInput) {
            pwdInput.value = "";
            pwdInput.required = true;
        }

        const defaultRole = state.roles.find((r) => r.id !== "owner") || state.roles[0];
        populateRoleSelect(defaultRole ? defaultRole.id : "viewer");

        const activeCb = document.getElementById("user-form-is-active");
        if (activeCb) activeCb.checked = true;

        const ownerWrap = document.getElementById("user-form-is-owner-wrap");
        const ownerCb = document.getElementById("user-form-is-owner");
        if (ownerWrap) ownerWrap.style.display = isOwnerActor() ? "inline-flex" : "none";
        if (ownerCb) {
            ownerCb.checked = false;
            ownerCb.disabled = !isOwnerActor();
        }

        const scopeAll = document.getElementById("user-scope-all");
        const scopeSpec = document.getElementById("user-scope-specific");
        if (scopeAll) scopeAll.checked = true;
        if (scopeSpec) scopeSpec.checked = false;
        renderInstanceCheckboxes([]);
        updateScopeVisibility();

        const overrideToggle = document.getElementById("user-form-override-toggle");
        if (overrideToggle) overrideToggle.checked = false;
        renderPermissionCheckboxes("user-form-permissions-list", [], { disabled: true });
        updateOverrideCheckboxesState();

        openModal("modal-user-form");
    }

    function openEditUserModal(user) {
        if (!user) return;
        if (user.is_owner && !isOwnerActor()) {
            notify(tr("users.err_owner_edit", null, "Solo un propietario puede editar una cuenta Owner."), "error");
            return;
        }
        state.editingUserId = user.id;
        setBoxError("user-form-error", "");

        const title = document.getElementById("user-form-title");
        if (title) title.textContent = tr("users.modal_user_edit", { username: user.username || "" }, `Editar Usuario: ${user.username || ""}`);

        const idInput = document.getElementById("user-form-id");
        if (idInput) idInput.value = user.id || "";
        const usernameInput = document.getElementById("user-form-username");
        if (usernameInput) {
            usernameInput.value = user.username || "";
            usernameInput.disabled = true;
        }
        const displayInput = document.getElementById("user-form-display-name");
        if (displayInput) displayInput.value = user.display_name || "";

        const pwdWrap = document.getElementById("user-form-password-wrap");
        const pwdInput = document.getElementById("user-form-password");
        if (pwdWrap) pwdWrap.style.display = "none";
        if (pwdInput) {
            pwdInput.value = "";
            pwdInput.required = false;
        }

        populateRoleSelect(user.role_id || "viewer");

        const activeCb = document.getElementById("user-form-is-active");
        if (activeCb) activeCb.checked = Boolean(user.is_active);

        const ownerWrap = document.getElementById("user-form-is-owner-wrap");
        const ownerCb = document.getElementById("user-form-is-owner");
        if (ownerWrap) ownerWrap.style.display = isOwnerActor() ? "inline-flex" : "none";
        if (ownerCb) {
            ownerCb.checked = Boolean(user.is_owner);
            ownerCb.disabled = !isOwnerActor();
        }

        const rawInstances = Array.isArray(user.instances) ? user.instances : ["*"];
        const isAll = rawInstances.includes("*") || rawInstances.length === 0;
        const scopeAll = document.getElementById("user-scope-all");
        const scopeSpec = document.getElementById("user-scope-specific");
        if (scopeAll) scopeAll.checked = isAll;
        if (scopeSpec) scopeSpec.checked = !isAll;
        renderInstanceCheckboxes(isAll ? [] : rawInstances);
        updateScopeVisibility();

        let overrideList = null;
        if (Array.isArray(user.permissions_override)) {
            overrideList = user.permissions_override;
        } else if (Array.isArray(user.memberships)) {
            const memWithOverride = user.memberships.find((m) => Array.isArray(m.permissions_override));
            if (memWithOverride) overrideList = memWithOverride.permissions_override;
        }

        const overrideToggle = document.getElementById("user-form-override-toggle");
        if (overrideToggle) overrideToggle.checked = Array.isArray(overrideList);
        renderPermissionCheckboxes(
            "user-form-permissions-list",
            Array.isArray(overrideList) ? overrideList : [],
            { disabled: !Array.isArray(overrideList) }
        );
        updateOverrideCheckboxesState();

        openModal("modal-user-form");
    }

    async function submitUserForm(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("user-form-error", "");

        const username = (document.getElementById("user-form-username")?.value || "").trim();
        const displayName = (document.getElementById("user-form-display-name")?.value || "").trim();
        const roleId = document.getElementById("user-form-role")?.value || "";
        const password = document.getElementById("user-form-password")?.value || "";
        const isActive = Boolean(document.getElementById("user-form-is-active")?.checked);
        const isOwner = isOwnerActor() ? Boolean(document.getElementById("user-form-is-owner")?.checked) : false;

        const isSpecific = Boolean(document.getElementById("user-scope-specific")?.checked);
        let instances = ["*"];
        if (isSpecific) {
            const listEl = document.getElementById("user-scope-instances-list");
            const checked = listEl ? listEl.querySelectorAll("input[type='checkbox'][data-instance-id]:checked") : [];
            instances = [];
            for (let i = 0; i < checked.length; i++) {
                instances.push(checked[i].value);
            }
            if (instances.length === 0) {
                setBoxError("user-form-error", tr("users.err_select_map", null, "Selecciona al menos un mapa específico o elige Todos los mapas (*)."));
                return false;
            }
        }

        const overrideEnabled = Boolean(document.getElementById("user-form-override-toggle")?.checked);
        const permissionsOverride = overrideEnabled
            ? readCheckedPermissions("user-form-permissions-list")
            : null;

        let res;
        if (state.editingUserId) {
            const payload = {
                display_name: displayName,
                role_id: roleId,
                is_active: isActive,
                instances,
                permissions_override: permissionsOverride
            };
            if (isOwnerActor()) payload.is_owner = isOwner;
            res = await apiRequest(`/api/users/${encodeURIComponent(state.editingUserId)}`, {
                method: "PUT",
                body: payload
            });
        } else {
            if (!username) {
                setBoxError("user-form-error", tr("users.err_username_required", null, "El nombre de usuario es obligatorio."));
                return false;
            }
            if (!password || password.length < 8) {
                setBoxError("user-form-error", tr("users.err_password_min", null, "La contraseña debe tener al menos 8 caracteres."));
                return false;
            }
            const payload = {
                username,
                password,
                role_id: roleId,
                display_name: displayName,
                is_owner: isOwner,
                is_active: isActive,
                instances,
                permissions_override: permissionsOverride
            };
            res = await apiRequest("/api/users", {
                method: "POST",
                body: payload
            });
        }

        if (!res.ok) {
            setBoxError("user-form-error", formatApiError(res.data, res.status));
            return false;
        }

        closeModal("modal-user-form");
        notify(state.editingUserId
            ? tr("users.toast_user_updated", null, "Usuario actualizado.")
            : tr("users.toast_user_created", null, "Usuario creado."), "success");
        await Promise.all([loadUsers(), loadRoles()]);
        return true;
    }

    async function toggleUserActive(user) {
        if (!user) return;
        if (user.is_owner && !isOwnerActor()) {
            notify(tr("users.err_owner_modify", null, "Solo un propietario puede modificar una cuenta Owner."), "error");
            return;
        }
        const nextActive = !user.is_active;
        const res = await apiRequest(`/api/users/${encodeURIComponent(user.id)}`, {
            method: "PUT",
            body: { is_active: nextActive }
        });
        if (!res.ok) {
            setBoxError("users-error-box", formatApiError(res.data, res.status));
            return false;
        }
        notify(nextActive
            ? tr("users.toast_user_activated", null, "Usuario activado.")
            : tr("users.toast_user_deactivated", null, "Usuario desactivado."), "success");
        await loadUsers();
        return true;
    }

    async function revokeUserSessions(user) {
        if (!user) return;
        if (user.is_owner && !isOwnerActor()) {
            notify(tr("users.err_owner_revoke", null, "Solo un propietario puede revocar sesiones de un Owner."), "error");
            return;
        }
        const ok = await confirmAction({
            title: tr("users.confirm_revoke_title", null, "Revocar sesiones"),
            message: tr("users.confirm_revoke_msg", { username: user.username }, `¿Cerrar todas las sesiones activas de "${user.username}"?`),
            confirmText: tr("users.action_revoke", null, "Revocar sesiones"),
            warning: true
        });
        if (!ok) return false;
        const res = await apiRequest(`/api/users/${encodeURIComponent(user.id)}/revoke-sessions`, {
            method: "POST"
        });
        if (!res.ok) {
            setBoxError("users-error-box", formatApiError(res.data, res.status));
            return false;
        }
        notify(tr("users.toast_sessions_revoked", { username: user.username }, `Sesiones revocadas para ${user.username}.`), "success");
        await loadUsers();
        return true;
    }

    async function deleteUser(user) {
        if (!user) return;
        if (user.is_owner && !isOwnerActor()) {
            notify(tr("users.err_owner_delete", null, "Solo un propietario puede eliminar una cuenta Owner."), "error");
            return false;
        }
        const ok = await confirmAction({
            title: tr("users.confirm_delete_user_title", null, "Eliminar usuario"),
            message: tr("users.confirm_delete_user_msg", { username: user.username }, `¿Eliminar permanentemente al usuario "${user.username}"?`),
            confirmText: tr("modal.delete", null, "Eliminar"),
            danger: true
        });
        if (!ok) return false;
        const res = await apiRequest(`/api/users/${encodeURIComponent(user.id)}`, {
            method: "DELETE"
        });
        if (!res.ok) {
            setBoxError("users-error-box", formatApiError(res.data, res.status));
            return false;
        }
        notify(tr("users.toast_user_deleted", null, "Usuario eliminado."), "success");
        await Promise.all([loadUsers(), loadRoles()]);
        return true;
    }

    function openPasswordModal(user, requireCurrent) {
        if (!user) return;
        if (user.is_owner && !isOwnerActor()) {
            notify(tr("users.err_owner_pwd", null, "Solo un propietario puede cambiar la contraseña de un Owner."), "error");
            return;
        }
        setBoxError("pwd-modal-error", "");
        const idEl = document.getElementById("pwd-modal-user-id");
        const nameEl = document.getElementById("pwd-modal-username");
        const curWrap = document.getElementById("pwd-modal-current-wrap");
        const curInput = document.getElementById("pwd-modal-current");
        const newInput = document.getElementById("pwd-modal-new");

        if (idEl) idEl.value = user.id || "";
        if (nameEl) nameEl.textContent = user.username || "";
        if (curWrap) curWrap.style.display = requireCurrent ? "" : "none";
        if (curInput) {
            curInput.value = "";
            curInput.required = Boolean(requireCurrent);
        }
        if (newInput) newInput.value = "";

        openModal("modal-user-password");
    }

    async function submitPasswordModal(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("pwd-modal-error", "");
        const userId = document.getElementById("pwd-modal-user-id")?.value || "";
        const curWrap = document.getElementById("pwd-modal-current-wrap");
        const requireCurrent = Boolean(curWrap && curWrap.style.display !== "none");
        const currentPassword = document.getElementById("pwd-modal-current")?.value || "";
        const newPassword = document.getElementById("pwd-modal-new")?.value || "";

        if (!newPassword || newPassword.length < 8) {
            setBoxError("pwd-modal-error", tr("users.err_new_password_min", null, "La nueva contraseña debe tener al menos 8 caracteres."));
            return false;
        }
        const body = { new_password: newPassword };
        if (requireCurrent) {
            body.current_password = currentPassword;
        }

        const res = await apiRequest(`/api/users/${encodeURIComponent(userId)}/password`, {
            method: "POST",
            body
        });
        if (!res.ok) {
            setBoxError("pwd-modal-error", formatApiError(res.data, res.status));
            return false;
        }
        closeModal("modal-user-password");
        notify(tr("users.toast_pwd_updated", null, "Contraseña actualizada."), "success");
        return true;
    }

    async function submitMyPassword(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("my-pwd-error", "");
        const myId = state.authContext && state.authContext.user ? state.authContext.user.id : null;
        if (!myId) {
            setBoxError("my-pwd-error", tr("users.err_identify_user", null, "No se pudo identificar tu usuario actual."));
            return false;
        }
        const currentPassword = document.getElementById("my-pwd-current")?.value || "";
        const newPassword = document.getElementById("my-pwd-new")?.value || "";
        const confirmPassword = document.getElementById("my-pwd-confirm")?.value || "";

        if (newPassword.length < 8) {
            setBoxError("my-pwd-error", tr("users.err_new_password_min", null, "La nueva contraseña debe tener al menos 8 caracteres."));
            return false;
        }
        if (newPassword !== confirmPassword) {
            setBoxError("my-pwd-error", tr("users.err_passwords_mismatch", null, "Las contraseñas nuevas no coinciden."));
            return false;
        }

        const res = await apiRequest(`/api/users/${encodeURIComponent(myId)}/password`, {
            method: "POST",
            body: {
                current_password: currentPassword,
                new_password: newPassword
            }
        });
        if (!res.ok) {
            setBoxError("my-pwd-error", formatApiError(res.data, res.status));
            return false;
        }

        const curEl = document.getElementById("my-pwd-current");
        const newEl = document.getElementById("my-pwd-new");
        const confEl = document.getElementById("my-pwd-confirm");
        if (curEl) curEl.value = "";
        if (newEl) newEl.value = "";
        if (confEl) confEl.value = "";
        notify(tr("users.toast_my_pwd_updated", null, "Tu contraseña ha sido actualizada."), "success");
        return true;
    }

    function openCreateRoleModal() {
        state.editingRoleId = null;
        setBoxError("role-form-error", "");
        const title = document.getElementById("role-form-title");
        if (title) title.textContent = tr("users.modal_role_new_custom", null, "Nuevo Rol Personalizado");
        const hiddenId = document.getElementById("role-form-id-hidden");
        if (hiddenId) hiddenId.value = "";
        const slugInput = document.getElementById("role-form-slug");
        if (slugInput) {
            slugInput.value = "";
            slugInput.disabled = false;
        }
        const nameInput = document.getElementById("role-form-name");
        if (nameInput) nameInput.value = "";
        const descInput = document.getElementById("role-form-description");
        if (descInput) descInput.value = "";

        renderPermissionCheckboxes("role-form-permissions-list", [], { disabled: false });
        openModal("modal-role-form");
    }

    function openEditRoleModal(role) {
        if (!role) return;
        if (role.is_system) {
            notify(tr("users.system_role_no_edit", null, "Los roles del sistema no se pueden editar."), "error");
            return false;
        }
        state.editingRoleId = role.id;
        setBoxError("role-form-error", "");
        const title = document.getElementById("role-form-title");
        if (title) title.textContent = tr("users.modal_role_edit", { name: role.name || role.id || "" }, `Editar Rol: ${role.name || role.id || ""}`);
        const hiddenId = document.getElementById("role-form-id-hidden");
        if (hiddenId) hiddenId.value = role.id || "";
        const slugInput = document.getElementById("role-form-slug");
        if (slugInput) {
            slugInput.value = role.id || "";
            slugInput.disabled = true;
        }
        const nameInput = document.getElementById("role-form-name");
        if (nameInput) nameInput.value = role.name || "";
        const descInput = document.getElementById("role-form-description");
        if (descInput) descInput.value = role.description || "";

        renderPermissionCheckboxes("role-form-permissions-list", role.permissions || [], { disabled: false });
        openModal("modal-role-form");
        return true;
    }

    async function submitRoleForm(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("role-form-error", "");

        const name = (document.getElementById("role-form-name")?.value || "").trim();
        const slug = (document.getElementById("role-form-slug")?.value || "").trim();
        const description = (document.getElementById("role-form-description")?.value || "").trim();
        const permissions = readCheckedPermissions("role-form-permissions-list");

        if (!name) {
            setBoxError("role-form-error", tr("users.err_role_name_required", null, "El nombre del rol es obligatorio."));
            return false;
        }

        let res;
        if (state.editingRoleId) {
            const existing = state.roles.find((r) => r.id === state.editingRoleId);
            if (existing && existing.is_system) {
                setBoxError("role-form-error", tr("users.system_role_no_edit", null, "Los roles del sistema no se pueden editar."));
                return false;
            }
            res = await apiRequest(`/api/roles/${encodeURIComponent(state.editingRoleId)}`, {
                method: "PUT",
                body: { name, description, permissions }
            });
        } else {
            const body = { name, description, permissions };
            if (slug) body.id = slug;
            res = await apiRequest("/api/roles", {
                method: "POST",
                body
            });
        }

        if (!res.ok) {
            setBoxError("role-form-error", formatApiError(res.data, res.status));
            return false;
        }

        closeModal("modal-role-form");
        notify(state.editingRoleId
            ? tr("users.toast_role_updated", null, "Rol actualizado.")
            : tr("users.toast_role_created", null, "Rol creado."), "success");
        await loadRoles();
        return true;
    }

    async function deleteRole(role) {
        if (!role) return false;
        if (role.is_system) {
            notify(tr("users.system_role_no_delete", null, "Los roles del sistema no se pueden eliminar."), "error");
            return false;
        }
        const ok = await confirmAction({
            title: tr("users.confirm_delete_role_title", null, "Eliminar rol"),
            message: tr("users.confirm_delete_role_msg", { name: role.name || role.id }, `¿Eliminar el rol personalizado "${role.name || role.id}"?`),
            confirmText: tr("modal.delete", null, "Eliminar"),
            danger: true
        });
        if (!ok) return false;
        const res = await apiRequest(`/api/roles/${encodeURIComponent(role.id)}`, {
            method: "DELETE"
        });
        if (!res.ok) {
            setBoxError("roles-error-box", formatApiError(res.data, res.status));
            return false;
        }
        notify(tr("users.toast_role_deleted", null, "Rol eliminado."), "success");
        await loadRoles();
        return true;
    }

    function bindEventsOnce() {
        if (state.initialized || typeof document === "undefined") return;
        state.initialized = true;

        const on = (id, ev, handler) => {
            const el = document.getElementById(id);
            if (el) el.addEventListener(ev, handler);
        };

        on("btn-users-refresh", "click", () => loadUsersTab());
        on("users-subtab-btn-users", "click", () => switchSubtab("users"));
        on("users-subtab-btn-roles", "click", () => switchSubtab("roles"));
        on("btn-create-user", "click", () => openCreateUserModal());
        on("btn-create-role", "click", () => openCreateRoleModal());

        on("user-form", "submit", submitUserForm);
        on("btn-user-form-close", "click", () => closeModal("modal-user-form"));
        on("btn-user-form-cancel", "click", () => closeModal("modal-user-form"));
        on("user-scope-all", "change", updateScopeVisibility);
        on("user-scope-specific", "change", updateScopeVisibility);
        on("user-form-override-toggle", "change", updateOverrideCheckboxesState);

        on("pwd-modal-form", "submit", submitPasswordModal);
        on("btn-pwd-modal-close", "click", () => closeModal("modal-user-password"));
        on("btn-pwd-modal-cancel", "click", () => closeModal("modal-user-password"));

        on("my-pwd-form", "submit", submitMyPassword);
        on("my-account-profile-form", "submit", submitMyAccountProfile);
        on("my-account-pwd-form", "submit", submitMyAccountPassword);
        on("btn-my-account-2fa-start", "click", startMyAccount2faSetup);
        on("btn-my-account-2fa-confirm", "click", confirmMyAccount2faSetup);
        on("btn-my-account-2fa-disable", "click", disableMyAccount2fa);
        on("btn-my-account-passkey-register", "click", registerMyAccountPasskey);
        on("btn-my-account-clear-revoked", "click", clearRevokedMySessions);
        on("btn-my-account-revoke-others", "click", revokeOtherMySessions);
        on("btn-my-account-close", "click", () => closeModal("modal-my-account"));
        on("btn-my-account-cancel", "click", () => closeModal("modal-my-account"));

        on("role-form", "submit", submitRoleForm);
        on("btn-role-form-close", "click", () => closeModal("modal-role-form"));
        on("btn-role-form-cancel", "click", () => closeModal("modal-role-form"));
    }

    function b64uToUint8Array(b64u) {
        const clean = String(b64u || "").replace(/-/g, "+").replace(/_/g, "/");
        const pad = "=".repeat((4 - (clean.length % 4)) % 4);
        const raw = atob(clean + pad);
        const arr = new Uint8Array(raw.length);
        for (let i = 0; i < raw.length; i++) arr[i] = raw.charCodeAt(i);
        return arr;
    }

    function uint8ArrayToB64u(buf) {
        const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
        let bin = "";
        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
        return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
    }

    function formatShortIso(iso) {
        if (!iso) return "";
        return String(iso).replace("T", " ").slice(0, 16);
    }

    async function loadMyAccountSecurityData() {
        const [stRes, pkRes, sessRes] = await Promise.all([
            apiRequest("/api/auth/2fa/status"),
            apiRequest("/api/auth/passkeys"),
            apiRequest("/api/auth/sessions")
        ]);

        if (stRes.ok && stRes.data) {
            renderMyAccount2faState(stRes.data);
        }
        if (pkRes.ok && pkRes.data) {
            renderMyAccountPasskeys(pkRes.data.passkeys || [], pkRes.data.webauthn_available !== false);
        }
        if (sessRes.ok && sessRes.data) {
            renderMyAccountSessions(sessRes.data.sessions || []);
        }
    }

    function renderMyAccount2faState(data) {
        state.last2faStatus = data || null;
        if (typeof document === "undefined") return;
        const enabled = Boolean(data && data.totp_enabled);
        const remaining = Number(data && data.backup_codes_remaining || 0);
        const statusEl = document.getElementById("my-account-2fa-status");
        const idleBox = document.getElementById("my-account-2fa-idle");
        const setupBox = document.getElementById("my-account-2fa-setup-box");
        const activeBox = document.getElementById("my-account-2fa-active-box");
        const remEl = document.getElementById("my-account-2fa-backup-remaining");

        if (statusEl) {
            statusEl.textContent = enabled
                ? tr("my_account.2fa_enabled", null, "Activado")
                : tr("my_account.2fa_disabled", null, "Desactivado");
            statusEl.style.color = enabled ? "#3fb950" : "var(--text-muted)";
        }
        if (idleBox) idleBox.style.display = enabled ? "none" : "flex";
        if (setupBox) setupBox.style.display = "none";
        if (activeBox) activeBox.style.display = enabled ? "flex" : "none";
        if (remEl) {
            remEl.textContent = tr("my_account.2fa_active_msg", { remaining }, `2FA activo. Códigos de recuperación disponibles: ${remaining}.`);
        }
    }

    function renderMyAccountPasskeys(passkeys, webauthnAvailable) {
        state.lastPasskeys = Array.isArray(passkeys) ? passkeys : [];
        state.lastWebauthnAvailable = webauthnAvailable !== false;
        if (typeof document === "undefined") return;
        const list = document.getElementById("my-account-passkeys-list");
        const regBtn = document.getElementById("btn-my-account-passkey-register");
        if (regBtn) {
            regBtn.disabled = !state.lastWebauthnAvailable;
            regBtn.title = state.lastWebauthnAvailable ? "" : tr("my_account.passkey_unavailable", null, "Instala 'webauthn' en el servidor para habilitar Passkeys");
        }
        if (!list) return;
        list.innerHTML = "";
        if (state.lastPasskeys.length === 0) {
            const empty = document.createElement("div");
            empty.style.cssText = "font-size: 0.78rem; color: var(--text-dim); padding: 4px 2px;";
            empty.textContent = tr("my_account.passkey_empty", null, "No tienes Passkeys registrados todavía.");
            list.appendChild(empty);
            return;
        }
        state.lastPasskeys.forEach((pk) => {
            const row = document.createElement("div");
            row.style.cssText = "display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-subtle);";
            const info = document.createElement("div");
            info.style.cssText = "min-width: 0;";
            const title = document.createElement("div");
            title.style.cssText = "font-size: 0.82rem; font-weight: 600; color: var(--text-main);";
            title.textContent = pk.name || "Passkey";
            const meta = document.createElement("div");
            meta.style.cssText = "font-size: 0.72rem; color: var(--text-dim);";
            const created = formatShortIso(pk.created_at).slice(0, 10);
            meta.textContent = pk.last_used_at
                ? tr("my_account.passkey_meta_used", { created, lastUsed: formatShortIso(pk.last_used_at) }, `Registrado: ${created} · Último uso: ${formatShortIso(pk.last_used_at)}`)
                : tr("my_account.passkey_meta", { created }, `Registrado: ${created}`);
            info.appendChild(title);
            info.appendChild(meta);

            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn btn-danger";
            delBtn.style.cssText = "padding: 4px 10px; font-size: 0.74rem;";
            delBtn.textContent = tr("modal.delete", null, "Eliminar");
            delBtn.addEventListener("click", () => deleteMyAccountPasskey(pk.id, pk.name));

            row.appendChild(info);
            row.appendChild(delBtn);
            list.appendChild(row);
        });
    }

    function renderMyAccountSessions(sessions) {
        state.lastSessions = Array.isArray(sessions) ? sessions : [];
        if (typeof document === "undefined") return;
        const list = document.getElementById("my-account-sessions-list");
        if (!list) return;
        list.innerHTML = "";
        if (state.lastSessions.length === 0) {
            const empty = document.createElement("div");
            empty.style.cssText = "font-size: 0.78rem; color: var(--text-dim); padding: 4px 2px;";
            empty.textContent = tr("my_account.sessions_empty", null, "Sin sesiones registradas aún.");
            list.appendChild(empty);
            return;
        }
        const methodLabels = {
            password: tr("my_account.method_password", null, "Contraseña"),
            "2fa": tr("my_account.method_2fa", null, "2FA (TOTP)"),
            passkey: tr("my_account.method_passkey", null, "Passkey")
        };
        state.lastSessions.forEach((s) => {
            const row = document.createElement("div");
            row.style.cssText = "display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 9px 11px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-subtle);";
            const info = document.createElement("div");
            info.style.cssText = "min-width: 0;";
            const head = document.createElement("div");
            head.style.cssText = "font-size: 0.82rem; font-weight: 600; color: var(--text-main); display: flex; align-items: center; gap: 6px; flex-wrap: wrap;";
            const devSpan = document.createElement("span");
            devSpan.textContent = s.device || tr("my_account.session_browser", null, "Navegador");
            const stSpan = document.createElement("span");
            stSpan.style.cssText = "font-size: 0.72rem; font-weight: 500; color: " + (s.is_current ? "#3fb950" : (s.revoked ? "var(--text-dim)" : "var(--accent-info)"));
            stSpan.textContent = s.is_current
                ? tr("my_account.session_current", null, "Sesión actual")
                : (s.revoked
                    ? tr("my_account.session_revoked", null, "Revocada")
                    : tr("my_account.session_active", null, "Activa"));
            head.appendChild(devSpan);
            head.appendChild(stSpan);

            const meta = document.createElement("div");
            meta.style.cssText = "font-size: 0.72rem; color: var(--text-dim); margin-top: 2px;";
            const mLabel = methodLabels[s.method] || s.method || tr("my_account.method_password", null, "Contraseña");
            meta.textContent = `${mLabel} · IP: ${s.ip_address || "-"} · ${formatShortIso(s.created_at)}`;
            info.appendChild(head);
            info.appendChild(meta);
            row.appendChild(info);

            if (!s.revoked) {
                const revBtn = document.createElement("button");
                revBtn.type = "button";
                revBtn.className = "btn btn-danger";
                revBtn.style.cssText = "padding: 4px 10px; font-size: 0.74rem; white-space: nowrap;";
                revBtn.textContent = tr("my_account.session_close", null, "Cerrar sesión");
                revBtn.addEventListener("click", () => revokeMySingleSession(s.id, s.is_current));
                row.appendChild(revBtn);
            }
            list.appendChild(row);
        });
    }

    async function openMyAccountModal() {
        bindEventsOnce();
        await refreshAuthContext();
        setBoxError("my-account-profile-error", "");
        setBoxError("my-account-pwd-error", "");
        setBoxError("my-account-2fa-error", "");
        setBoxError("my-account-passkey-error", "");

        const backupBox = document.getElementById("my-account-2fa-backup-box");
        if (backupBox) backupBox.style.display = "none";

        const user = state.authContext && state.authContext.user ? state.authContext.user : null;
        const unameEl = document.getElementById("my-account-username");
        if (unameEl) unameEl.textContent = user ? (user.username || "-") : "-";

        const dispEl = document.getElementById("my-account-display-name");
        if (dispEl) dispEl.value = user ? (user.display_name || "") : "";
        const emailEl = document.getElementById("my-account-email");
        if (emailEl) emailEl.value = user ? (user.email || "") : "";
        const contactEl = document.getElementById("my-account-contact");
        if (contactEl) contactEl.value = user ? (user.contact || "") : "";

        [
            "my-account-pwd-current",
            "my-account-pwd-new",
            "my-account-pwd-confirm",
            "my-account-2fa-code",
            "my-account-2fa-disable-pwd",
            "my-account-passkey-name"
        ].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.value = "";
        });

        openModal("modal-my-account");
        await loadMyAccountSecurityData();
    }

    async function submitMyAccountProfile(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("my-account-profile-error", "");
        const display_name = (document.getElementById("my-account-display-name")?.value || "").trim();
        const email = (document.getElementById("my-account-email")?.value || "").trim();
        const contact = (document.getElementById("my-account-contact")?.value || "").trim();
        const res = await apiRequest("/api/auth/me", {
            method: "PUT",
            body: { display_name, email, contact }
        });
        if (!res.ok) {
            setBoxError("my-account-profile-error", formatApiError(res.data, res.status));
            return false;
        }
        notify(tr("my_account.profile_saved", null, "Perfil actualizado correctamente."), "success");
        await refreshAuthContext();
        return true;
    }

    async function submitMyAccountPassword(event) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        setBoxError("my-account-pwd-error", "");
        const myId = state.authContext && state.authContext.user ? state.authContext.user.id : null;
        if (!myId) {
            setBoxError("my-account-pwd-error", tr("users.err_identify_user", null, "No se pudo identificar tu usuario actual."));
            return false;
        }
        const currentPassword = document.getElementById("my-account-pwd-current")?.value || "";
        const newPassword = document.getElementById("my-account-pwd-new")?.value || "";
        const confirmPassword = document.getElementById("my-account-pwd-confirm")?.value || "";

        if (newPassword.length < 8) {
            setBoxError("my-account-pwd-error", tr("users.err_new_password_min", null, "La nueva contraseña debe tener al menos 8 caracteres."));
            return false;
        }
        if (newPassword !== confirmPassword) {
            setBoxError("my-account-pwd-error", tr("users.err_passwords_mismatch", null, "Las contraseñas nuevas no coinciden."));
            return false;
        }
        const res = await apiRequest(`/api/users/${encodeURIComponent(myId)}/password`, {
            method: "POST",
            body: { current_password: currentPassword, new_password: newPassword }
        });
        if (!res.ok) {
            setBoxError("my-account-pwd-error", formatApiError(res.data, res.status));
            return false;
        }
        closeModal("modal-my-account");
        notify(tr("users.toast_my_pwd_updated", null, "Tu contraseña ha sido actualizada."), "success");
        return true;
    }

    async function startMyAccount2faSetup() {
        setBoxError("my-account-2fa-error", "");
        const res = await apiRequest("/api/auth/2fa/setup", { method: "POST" });
        if (!res.ok || !res.data) {
            setBoxError("my-account-2fa-error", formatApiError(res.data, res.status));
            return false;
        }
        const setupBox = document.getElementById("my-account-2fa-setup-box");
        const qrImg = document.getElementById("my-account-2fa-qr");
        const secEl = document.getElementById("my-account-2fa-secret");
        const codeEl = document.getElementById("my-account-2fa-code");
        if (setupBox) setupBox.style.display = "flex";
        if (secEl) secEl.textContent = res.data.secret || "-";
        if (qrImg) {
            if (res.data.qr_data_uri) {
                qrImg.src = res.data.qr_data_uri;
                qrImg.style.display = "block";
            } else {
                qrImg.style.display = "none";
            }
        }
        if (codeEl) {
            codeEl.value = "";
            codeEl.focus();
        }
        return true;
    }

    async function confirmMyAccount2faSetup() {
        setBoxError("my-account-2fa-error", "");
        const code = (document.getElementById("my-account-2fa-code")?.value || "").trim();
        if (code.length < 6) {
            setBoxError("my-account-2fa-error", tr("my_account.2fa_code_required", null, "Ingresa el código de 6 dígitos generado por tu app autenticadora."));
            return false;
        }
        const res = await apiRequest("/api/auth/2fa/confirm", {
            method: "POST",
            body: { code }
        });
        if (!res.ok || !res.data) {
            setBoxError("my-account-2fa-error", formatApiError(res.data, res.status));
            return false;
        }
        const backupBox = document.getElementById("my-account-2fa-backup-box");
        const backupList = document.getElementById("my-account-2fa-backup-list");
        if (backupBox && backupList && Array.isArray(res.data.backup_codes)) {
            backupList.innerHTML = "";
            res.data.backup_codes.forEach((c) => {
                const span = document.createElement("code");
                span.style.cssText = "padding: 4px 6px; border-radius: 4px; background: var(--bg-input); border: 1px solid var(--border-color); text-align: center;";
                span.textContent = c;
                backupList.appendChild(span);
            });
            backupBox.style.display = "flex";
        }
        notify(tr("my_account.2fa_enabled_toast", null, "Autenticación 2FA activada correctamente."), "success");
        await loadMyAccountSecurityData();
        return true;
    }

    async function disableMyAccount2fa() {
        setBoxError("my-account-2fa-error", "");
        const val = (document.getElementById("my-account-2fa-disable-pwd")?.value || "").trim();
        if (!val) {
            setBoxError("my-account-2fa-error", tr("my_account.2fa_disable_required", null, "Ingresa tu contraseña actual o un código 2FA para desactivar."));
            return false;
        }
        const res = await apiRequest("/api/auth/2fa/disable", {
            method: "POST",
            body: { password: val, code: val }
        });
        if (!res.ok) {
            setBoxError("my-account-2fa-error", formatApiError(res.data, res.status));
            return false;
        }
        const input = document.getElementById("my-account-2fa-disable-pwd");
        if (input) input.value = "";
        notify(tr("my_account.2fa_disabled_toast", null, "Autenticación 2FA desactivada."), "info");
        await loadMyAccountSecurityData();
        return true;
    }

    async function registerMyAccountPasskey() {
        setBoxError("my-account-passkey-error", "");
        if (typeof window === "undefined" || !window.PublicKeyCredential || !navigator.credentials) {
            setBoxError("my-account-passkey-error", tr("my_account.passkey_unsupported", null, "Tu navegador o contexto actual (requiere HTTPS o localhost) no soporta Passkeys."));
            return false;
        }
        const name = (document.getElementById("my-account-passkey-name")?.value || "").trim() || "Passkey";
        const optRes = await apiRequest("/api/auth/passkeys/register/options", { method: "POST" });
        if (!optRes.ok || !optRes.data || !optRes.data.options) {
            setBoxError("my-account-passkey-error", formatApiError(optRes.data, optRes.status));
            return false;
        }
        try {
            const opts = optRes.data.options;
            opts.challenge = b64uToUint8Array(opts.challenge);
            if (opts.user && opts.user.id) {
                opts.user.id = b64uToUint8Array(opts.user.id);
            }
            if (Array.isArray(opts.excludeCredentials)) {
                opts.excludeCredentials = opts.excludeCredentials.map((c) => ({
                    ...c,
                    id: b64uToUint8Array(c.id)
                }));
            }
            const cred = await navigator.credentials.create({ publicKey: opts });
            if (!cred) {
                setBoxError("my-account-passkey-error", tr("my_account.passkey_cancelled", null, "Registro de Passkey cancelado."));
                return false;
            }
            const payload = {
                id: cred.id,
                rawId: uint8ArrayToB64u(cred.rawId),
                type: cred.type,
                response: {
                    attestationObject: uint8ArrayToB64u(cred.response.attestationObject),
                    clientDataJSON: uint8ArrayToB64u(cred.response.clientDataJSON),
                    transports: typeof cred.response.getTransports === "function" ? cred.response.getTransports() : []
                }
            };
            const verRes = await apiRequest("/api/auth/passkeys/register/verify", {
                method: "POST",
                body: { challenge_id: optRes.data.challenge_id, credential: payload, name }
            });
            if (!verRes.ok) {
                setBoxError("my-account-passkey-error", formatApiError(verRes.data, verRes.status));
                return false;
            }
            const nameInput = document.getElementById("my-account-passkey-name");
            if (nameInput) nameInput.value = "";
            notify(tr("my_account.passkey_registered", null, "Passkey registrado correctamente."), "success");
            await loadMyAccountSecurityData();
            return true;
        } catch (err) {
            setBoxError("my-account-passkey-error", (err && err.message) ? err.message : tr("my_account.passkey_error", null, "No se pudo registrar el Passkey."));
            return false;
        }
    }

    async function deleteMyAccountPasskey(passkeyId, name) {
        const ok = await confirmAction({
            title: tr("my_account.passkey_delete_title", null, "Eliminar Passkey"),
            message: tr("my_account.passkey_delete_msg", { name: name || passkeyId }, `¿Eliminar el Passkey "${name || passkeyId}"?`),
            confirmText: tr("modal.delete", null, "Eliminar"),
            danger: true
        });
        if (!ok) return false;
        const res = await apiRequest(`/api/auth/passkeys/${encodeURIComponent(passkeyId)}`, { method: "DELETE" });
        if (!res.ok) {
            setBoxError("my-account-passkey-error", formatApiError(res.data, res.status));
            return false;
        }
        notify(tr("my_account.passkey_deleted", null, "Passkey eliminado."), "success");
        await loadMyAccountSecurityData();
        return true;
    }

    async function revokeMySingleSession(sessionId, isCurrent) {
        const res = await apiRequest(`/api/auth/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
        if (!res.ok) {
            notify(formatApiError(res.data, res.status), "error");
            return false;
        }
        if (isCurrent || (res.data && res.data.was_current)) {
            window.location.href = "/login";
            return true;
        }
        notify(tr("my_account.session_revoked_toast", null, "Sesión revocada correctamente."), "success");
        await loadMyAccountSecurityData();
        return true;
    }

    async function revokeOtherMySessions() {
        const res = await apiRequest("/api/auth/sessions/revoke-others", { method: "POST" });
        if (!res.ok) {
            notify(formatApiError(res.data, res.status), "error");
            return false;
        }
        const count = res.data ? Number(res.data.revoked_count || 0) : 0;
        notify(tr("my_account.sessions_revoked_others_toast", { count }, `Se cerraron ${count} otra(s) sesión(es).`), "success");
        await loadMyAccountSecurityData();
        return true;
    }

    async function clearRevokedMySessions() {
        const res = await apiRequest("/api/auth/sessions/clear-revoked", { method: "POST" });
        if (!res.ok) {
            notify(formatApiError(res.data, res.status), "error");
            return false;
        }
        const count = res.data ? Number(res.data.deleted_count || 0) : 0;
        notify(tr("my_account.sessions_cleared_revoked_toast", { count }, `Se eliminaron ${count} sesión(es) cerrada(s).`), "success");
        await loadMyAccountSecurityData();
        return true;
    }

    function rerenderFromState() {
        if (state.authContext) {
            updateHeaderIdentity(state.authContext);
        }
        renderUsersTable();
        renderRolesList();
        const userModal = typeof document !== "undefined" ? document.getElementById("modal-user-form") : null;
        if (userModal && userModal.classList && userModal.classList.contains("open")) {
            const title = document.getElementById("user-form-title");
            const curRole = document.getElementById("user-form-role")?.value || "";
            if (curRole) populateRoleSelect(curRole);
            if (title) {
                if (state.editingUserId) {
                    const uname = document.getElementById("user-form-username")?.value || "";
                    title.textContent = tr("users.modal_user_edit", { username: uname }, `Editar Usuario: ${uname}`);
                } else {
                    title.textContent = tr("users.modal_user_new", null, "Nuevo Usuario");
                }
            }
            const overrideEnabled = Boolean(document.getElementById("user-form-override-toggle")?.checked);
            const checkedPerms = readCheckedPermissions("user-form-permissions-list");
            renderPermissionCheckboxes("user-form-permissions-list", checkedPerms, { disabled: !overrideEnabled });
            updateOverrideCheckboxesState();
        }
        const roleModal = typeof document !== "undefined" ? document.getElementById("modal-role-form") : null;
        if (roleModal && roleModal.classList && roleModal.classList.contains("open")) {
            const title = document.getElementById("role-form-title");
            if (title) {
                if (state.editingRoleId) {
                    const r = state.roles.find((x) => x.id === state.editingRoleId);
                    const rname = r ? r.name : state.editingRoleId;
                    title.textContent = tr("users.modal_role_edit", { name: rname }, `Editar Rol: ${rname}`);
                } else {
                    title.textContent = tr("users.modal_role_new_custom", null, "Nuevo Rol Personalizado");
                }
            }
            const checkedRolePerms = readCheckedPermissions("role-form-permissions-list");
            renderPermissionCheckboxes("role-form-permissions-list", checkedRolePerms, { disabled: false });
        }
        const qrImg = typeof document !== "undefined" ? document.getElementById("my-account-2fa-qr") : null;
        if (qrImg) qrImg.setAttribute("alt", tr("my_account.qr_alt", null, "Código QR 2FA"));
        if (state.last2faStatus) renderMyAccount2faState(state.last2faStatus);
        if (state.lastPasskeys !== null) renderMyAccountPasskeys(state.lastPasskeys, state.lastWebauthnAvailable);
        if (state.lastSessions !== null) renderMyAccountSessions(state.lastSessions);
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("ark:language_changed", rerenderFromState);
    }

    function init() {
        bindEventsOnce();
        return refreshAuthContext();
    }

    const ArkUsers = {
        init,
        refreshAuthContext,
        applyHeaderRbac,
        loadUsersTab,
        switchSubtab,
        loadUsers,
        loadRoles,
        loadPermissions,
        loadInstances,
        renderUsersTable,
        renderRolesList,
        rerenderFromState,
        openCreateUserModal,
        openEditUserModal,
        submitUserForm,
        toggleUserActive,
        revokeUserSessions,
        deleteUser,
        openPasswordModal,
        submitPasswordModal,
        submitMyPassword,
        openMyAccountModal,
        submitMyAccountProfile,
        submitMyAccountPassword,
        startMyAccount2faSetup,
        confirmMyAccount2faSetup,
        disableMyAccount2fa,
        registerMyAccountPasskey,
        deleteMyAccountPasskey,
        revokeMySingleSession,
        revokeOtherMySessions,
        openCreateRoleModal,
        openEditRoleModal,
        submitRoleForm,
        deleteRole,
        formatApiError,
        escapeHtml,
        hasPermission,
        canManageUsers,
        canManageRoles,
        getState() {
            return state;
        }
    };

    global.ArkUsers = ArkUsers;

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
        document.addEventListener("DOMContentLoaded", () => {
            init();
        });
    }
})(typeof window !== "undefined" ? window : globalThis);
