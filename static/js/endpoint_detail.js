(function () {
    "use strict";

    const root = document.querySelector("[data-endpoint-detail]");
    if (!root) {
        return;
    }

    const operational = window.NightOwlOperational;
    const toast = document.querySelector("[data-endpoint-toast]");
    const drawer = document.querySelector("[data-endpoint-drawer]");
    const drawerBackdrop = document.querySelector("[data-endpoint-drawer-backdrop]");
    const drawerTitle = document.querySelector("[data-endpoint-drawer-title]");
    const drawerSubtitle = document.querySelector("[data-endpoint-drawer-subtitle]");
    const drawerKicker = document.querySelector("[data-endpoint-drawer-kicker]");
    const drawerBody = document.querySelector("[data-endpoint-drawer-body]");
    const sourceBadge = document.querySelector("[data-endpoint-source-badge]");
    const realPayloadScript = document.getElementById("endpoint-detail-real-payload");

    let endpointDetail = null;
    let drawerReturnFocus = null;
    let drawerScrollPosition = 0;
    let realEndpointPayload = null;
    let activeTab = "overview";
    let softwareSearch = "";
    let softwareCategory = "all";
    let softwareRisk = "all";
    let selectedSoftwareIndex = -1;
    let selectedSoftwareKey = "";
    let activityCategory = "all";
    let reloadTimer = null;
    let lastPollingAt = 0;
    let pollingUntil = 0;
    let endpointPoliciesLoaded = false;
    let endpointPoliciesLoading = false;
    let endpointPoliciesRequest = 0;

    const labels = {
        online: "Online",
        offline: "Offline",
        uninstalled: "Desinstalado",
        purged: "Purgado",
        unknown: "Unknown",
        critical: "Critico",
        success: "OK",
        warning: "Atencao",
        info: "Info",
        security: "Seguranca",
        open: "Novo",
        acknowledged: "Reconhecido",
        muted: "Silenciado",
        resolved: "Resolvido",
        queued: "Pendente",
        pending: "Pendente",
        sent: "Despachado",
        dispatched: "Despachado",
        waiting_agent: "Aguardando agente",
        running: "Em execucao",
        completed: "Concluido",
        failed: "Falha",
        timed_out: "Timeout",
        expired: "Expirado",
        duplicate: "Duplicado",
        unsupported: "Nao suportado",
        invalid_parameters: "Parametros invalidos",
        interrupted: "Interrompido",
        rolled_back: "Rollback aplicado",
        rollback_failed: "Rollback falhou",
        cancelled: "Cancelado",
        canceled: "Cancelado",
        force_inventory: "Forcar inventario",
        defender_check: "Verificar Defender",
        disk_check: "Verificar disco",
        collect_disks: "Coletar discos",
        collect_security: "Verificar seguranca",
        collect_software: "Coletar software",
        collect_logs: "Coletar logs",
        ping: "Ping",
        cleanup_temp: "Limpeza temporaria",
        run_script: "Executar script",
        windows_update_scan: "Windows Update Scan",
        install_software: "Instalar software",
        update_agent: "Atualizar agente",
        update_trusted_release_keys: "Sincronizar chaves de confianca",
        repair_agent: "Reparar agente",
        uninstall_agent: "Desinstalar agente",
        restart_agent: "Reiniciar agente",
        configure_telemetry: "Configurar telemetria"
    };

    if (realPayloadScript && realPayloadScript.textContent) {
        try {
            realEndpointPayload = JSON.parse(realPayloadScript.textContent);
        } catch (error) {
            realEndpointPayload = null;
        }
    }

    function escapeHtml(value) {
        return String(value == null ? "" : value)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    function icon(name) {
        return '<i data-lucide="' + escapeHtml(name) + '"></i>';
    }

    function showToast(message) {
        if (operational && typeof operational.showToast === "function") {
            operational.showToast(message, { target: toast, timeout: 3000 });
            return;
        }
        if (!toast) return;
        toast.textContent = message || "Acao registrada.";
        toast.hidden = false;
        toast.classList.add("is-visible");
        window.clearTimeout(toast.__endpointToastTimer);
        toast.__endpointToastTimer = window.setTimeout(function () {
            toast.classList.remove("is-visible");
            toast.hidden = true;
        }, 2800);
    }

    function getCookie(name) {
        const parts = document.cookie ? document.cookie.split(";") : [];
        for (let i = 0; i < parts.length; i += 1) {
            const part = parts[i].trim();
            if (part.substring(0, name.length + 1) === name + "=") {
                return decodeURIComponent(part.substring(name.length + 1));
            }
        }
        return "";
    }

    function formatDate(value) {
        if (!value) return "-";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return value;
        return date.toLocaleDateString("pt-BR") + " " + date.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
    }

    function formatDuration(ms) {
        if (!ms) return "-";
        if (ms < 60000) return Math.round(ms / 1000) + "s";
        return Math.round(ms / 60000) + "min";
    }

    function normalizeVersion(value) {
        const match = String(value || "").trim().match(/\d+(?:\.\d+){1,3}(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?/);
        return match ? match[0] : "";
    }

    function parseVersion(value) {
        const normalized = normalizeVersion(value);
        if (!normalized) return null;
        const split = normalized.split("-");
        const core = split[0];
        const prerelease = split.length > 1 ? split.slice(1).join("-").split(".") : [];
        const parts = core.split(".");
        if (!parts.length || parts.some(function (part) { return !/^\d+$/.test(part); })) return null;
        while (parts.length < 4) parts.push("0");
        return {
            numbers: parts.slice(0, 4).map(function (part) { return Number(part); }),
            prerelease: prerelease
        };
    }

    function comparePrerelease(left, right) {
        if (!left.length && !right.length) return 0;
        if (!left.length) return 1;
        if (!right.length) return -1;
        const length = Math.max(left.length, right.length);
        for (let index = 0; index < length; index += 1) {
            if (left[index] == null) return -1;
            if (right[index] == null) return 1;
            const comparison = comparePrereleaseIdentifier(left[index], right[index]);
            if (comparison !== 0) return comparison;
        }
        return 0;
    }

    function prereleaseTokens(value) {
        const matches = String(value || "").match(/\d+|[A-Za-z]+|[^A-Za-z0-9]+/g) || [];
        return matches.map(function (part) {
            return /^\d+$/.test(part) ? Number(part) : part.toLowerCase();
        });
    }

    function comparePrereleaseIdentifier(left, right) {
        const leftNumeric = /^\d+$/.test(left);
        const rightNumeric = /^\d+$/.test(right);
        if (leftNumeric && rightNumeric) {
            const leftNumber = Number(left);
            const rightNumber = Number(right);
            if (leftNumber < rightNumber) return -1;
            if (leftNumber > rightNumber) return 1;
            return 0;
        }
        if (leftNumeric) return -1;
        if (rightNumeric) return 1;
        const leftTokens = prereleaseTokens(left);
        const rightTokens = prereleaseTokens(right);
        const length = Math.max(leftTokens.length, rightTokens.length);
        for (let index = 0; index < length; index += 1) {
            if (leftTokens[index] == null) return -1;
            if (rightTokens[index] == null) return 1;
            const leftToken = leftTokens[index];
            const rightToken = rightTokens[index];
            if (typeof leftToken === "number" && typeof rightToken !== "number") return -1;
            if (typeof leftToken !== "number" && typeof rightToken === "number") return 1;
            if (leftToken < rightToken) return -1;
            if (leftToken > rightToken) return 1;
        }
        return 0;
    }

    function compareVersions(left, right) {
        const a = parseVersion(left);
        const b = parseVersion(right);
        if (!a || !b) return null;
        for (let index = 0; index < 4; index += 1) {
            if (a.numbers[index] < b.numbers[index]) return -1;
            if (a.numbers[index] > b.numbers[index]) return 1;
        }
        return comparePrerelease(a.prerelease, b.prerelease);
    }

    function agentState(installed, latest, fallback) {
        if (!installed || installed === "-") return "unknown";
        const comparison = latest && latest !== "-" ? compareVersions(installed, latest) : null;
        if (comparison == null) return fallback || "current";
        return comparison < 0 ? "outdated" : "current";
    }

    function badge(kind, value, customLabel) {
        const label = customLabel || labels[value] || value || "-";
        return '<span class="' + escapeHtml(kind) + ' ' + escapeHtml(kind + "-" + (value || "info")) + '">' + escapeHtml(label) + "</span>";
    }

    function severityBadge(value, text) {
        return '<span class="severity-badge severity-' + escapeHtml(value || "info") + '">' + escapeHtml(text || labels[value] || value || "Info") + "</span>";
    }

    function statusBadge(value, text) {
        return '<span class="alert-status alert-status-' + escapeHtml(value || "open") + '">' + escapeHtml(text || labels[value] || value || "Novo") + "</span>";
    }

    function jobBadge(value, text) {
        return '<span class="job-status-badge job-status-' + escapeHtml(value || "queued") + '">' + escapeHtml(text || labels[value] || value || "Em fila") + "</span>";
    }

    function jobProgress(job) {
        return window.NightOwlJobDisplay.measuredProgress(job);
    }

    function jobType(value, job) {
        return '<span class="job-type-chip">' + icon(jobTypeIcon(value)) + escapeHtml(jobTypeLabel(value, job) || labels[value] || value || "Tarefa") + "</span>";
    }

    function jobTypeLabel(value, job) {
        const payload = job && job.payload && typeof job.payload === "object" ? job.payload : {};
        if (value === "operational_action" && payload.action_id === "run_approved_script") return "Script aprovado: " + (payload.parameters && payload.parameters.script_id || "script");
        if (value === "operational_action") {
            const action = endpointDetail && endpointDetail.nativeActions && endpointDetail.nativeActions[payload.action_id];
            return action && action.name || "Ação operacional";
        }
        const result = job && job.resultJson && typeof job.resultJson === "object" ? job.resultJson : {};
        const mode = String(payload.mode || result.mode || "").toLowerCase();
        if (value === "uninstall_agent" && mode === "purge") return "Purge do agente";
        return labels[value] || value || "Tarefa";
    }

    function jobTypeIcon(value) {
        return {
            force_inventory: "package-search",
            defender_check: "shield-check",
            collect_security: "shield-check",
            disk_check: "hard-drive",
            collect_disks: "hard-drive",
            collect_software: "package-search",
            collect_logs: "file-search",
            ping: "activity",
            cleanup_temp: "sparkles",
            run_script: "code-2",
            install_software: "package-plus",
            windows_update_scan: "badge-check",
            update_agent: "download-cloud",
            update_trusted_release_keys: "key-round",
            repair_agent: "wrench",
            uninstall_agent: "trash-2",
            restart_agent: "rotate-ccw"
        }[value] || "terminal";
    }

    function eventIcon(category) {
        return {
            agent: "radio",
            alerts: "alert-triangle",
            jobs: "briefcase-business",
            security: "shield",
            inventory: "package-search",
            maintenance: "wrench",
            system: "activity"
        }[category] || "activity";
    }

    function emptyState(title, text, iconName) {
        return '<div class="endpoint-empty-state">' + icon(iconName || "inbox") + '<strong>' + escapeHtml(title) + '</strong><p>' + escapeHtml(text || "") + "</p></div>";
    }

    function setSourceBadge(label) {
        if (!sourceBadge || !label) return;
        sourceBadge.textContent = label;
    }

    function asObject(value) {
        return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    }

    function asArray(value) {
        if (Array.isArray(value)) return value;
        if (value == null) return [];
        return [value];
    }

    function maybeObject(value) {
        return value && typeof value === "object" && !Array.isArray(value) ? value : null;
    }

    function normalizeRealEndpointPayload(payload) {
        if (!payload || !payload.endpoint) return null;
        const endpoint = asObject(payload.endpoint);
        const agentHealth = asObject(payload.agent_health);
        const latestAgentVersion = payload.latest_agent_version || payload.recommended_agent_version || endpoint.latest_agent_version || agentHealth.latest_agent_version || "-";
        const currentAgentState = agentState(endpoint.agent_version, latestAgentVersion, endpoint.agent_version_state || "current");
        const inventory = maybeObject(payload.inventory);
        const health = asObject(payload.health);
        const attention = asObject(payload.attention);
        const collectionState = asObject(payload.collection_state);
        const agentDiagnostic = asObject(payload.agent_diagnostic);
        const agentUpdatePolicy = asObject(payload.agent_update_policy);
        const agentUpdateReleases = asArray(payload.agent_update_releases).map(function (item) { return asObject(item); });
        const trustBundle = maybeObject(payload.trusted_release_keys_bundle);
        const activeJob = maybeObject(payload.active_job);
        const activeUpdateJob = maybeObject(payload.active_update_job);
        const patches = maybeObject(payload.patches);
        const patchPending = patches && Array.isArray(patches.pending_updates_sample) ? patches.pending_updates_sample.map(function (item) {
            item = asObject(item);
            return { title: item.title || "Atualizacao pendente", severity: item.reboot_required ? "warning" : "info", kb: item.kb || "WU" };
        }) : [];
        const hotfixHistory = patches && Array.isArray(patches.installed_hotfixes) ? patches.installed_hotfixes.slice(0, 8).map(function (item) {
            item = asObject(item);
            return {
                title: item.hotfix_id || item.description || "Hotfix",
                status: "instalado",
                when: item.installed_on || "-"
            };
        }) : [];
        const security = maybeObject(payload.security);

        return {
            id: endpoint.id,
            hostname: endpoint.hostname || root.dataset.endpoint || "Endpoint",
            status: endpoint.status || "unknown",
            ip: endpoint.ip || root.dataset.ip || "",
            user: endpoint.user || "-",
            sector: endpoint.sector || "-",
            os: endpoint.os || "-",
            domain: endpoint.domain || "-",
            type: endpoint.type || "-",
            healthScore: health.score == null ? 0 : health.score,
            attention: attention.label || "Dados parciais",
            source: "real",
            dataSource: payload.data_source || "real",
            collectionState: collectionState,
            agent: {
                machineId: endpoint.machine_id || endpoint.id || "",
                version: endpoint.agent_version || "-",
                recommendedVersion: latestAgentVersion || "-",
                state: currentAgentState,
                mode: agentHealth.agent_mode || agentHealth.install_mode || "-",
                installMode: agentHealth.install_mode || "-",
                runtime: agentHealth.service_name ? "Servico Windows" : "-",
                lastRun: agentHealth.last_heartbeat_at ? formatDate(agentHealth.last_heartbeat_at) : "-",
                nextHeartbeat: "~5 min",
                serviceName: agentHealth.service_name || "NightOwlAgent",
                serviceStatus: agentHealth.service_status || "-",
                serviceStartType: agentHealth.service_start_type || "-",
                serviceAccount: agentHealth.service_account || "-",
                installPath: agentHealth.install_path || "-",
                legacyInstallPath: agentHealth.legacy_install_path || "-",
                configPath: agentHealth.config_path || "-",
                logPath: agentHealth.log_path || "-",
                logFile: agentHealth.log_file || "C:\\ProgramData\\NightOwl\\Logs\\agent-service.jsonl",
                heartbeatUrl: agentHealth.heartbeat_url || "-",
                jobsPullUrl: agentHealth.jobs_pull_url || "-",
                jobsResultUrl: agentHealth.jobs_result_url || "-",
                collectionEndpoints: agentHealth.collection_endpoints || {},
                lastHeartbeatAt: agentHealth.last_heartbeat_at || "",
                lastInventoryAt: agentHealth.last_inventory_at || "",
                lastSoftwareInventoryAt: agentHealth.last_software_inventory_at || "",
                lastSecurityInventoryAt: agentHealth.last_security_inventory_at || "",
                lastDiskInventoryAt: agentHealth.last_disk_inventory_at || "",
                lastPatchScanAt: agentHealth.last_patch_scan_at || "",
                lastJobResultAt: collectionState.last_job_result_at || "",
                lastError: agentHealth.last_error || "-",
                updateChannel: agentUpdatePolicy.channel || endpoint.update_channel || "stable",
                updatePolicy: agentUpdatePolicy.update_policy || endpoint.update_policy || "manual",
                canChangeChannel: !!payload.can_change_update_policy,
                autoUpdateEnabled: !!agentUpdatePolicy.auto_update_enabled,
                maintenanceWindowStart: agentUpdatePolicy.maintenance_window_start || "",
                maintenanceWindowEnd: agentUpdatePolicy.maintenance_window_end || "",
                updateReason: agentUpdatePolicy.reason_code || "",
                updateReleases: agentUpdateReleases,
                trustBundle: trustBundle,
                lifecycleStatus: endpoint.agent_lifecycle_status || "",
                uninstalledAt: endpoint.agent_uninstalled_at || "",
                uninstalledBy: endpoint.agent_uninstalled_by || "",
                uninstallSource: endpoint.agent_uninstall_source || "",
                lastInstalledVersion: endpoint.last_installed_agent_version || "",
                rolloutPercentage: agentUpdatePolicy.rollout_percentage,
                rolloutBucket: agentUpdatePolicy.rollout_bucket,
                pinnedVersion: agentUpdatePolicy.pinned_version || endpoint.pinned_agent_version || "",
                updatePaused: !!(agentUpdatePolicy.update_paused || endpoint.update_paused)
            },
            agentDiagnostic: agentDiagnostic,
            operationalActions: asObject(payload.operational_actions),
            nativeActions: asArray(payload.native_actions).reduce(function (result, action) {
                if (action && action.id) {
                    result[action.id] = action;
                    asArray(action.aliases).forEach(function (alias) { result[alias] = action; });
                }
                return result;
            }, {}),
            activeJob: activeJob,
            activeUpdateJob: activeUpdateJob,
            uninstallRequest: maybeObject(payload.uninstall_request),
            agentRemoval: maybeObject(payload.agent_removal),
            inventory: inventory,
            hardware: maybeObject(payload.hardware),
            network: maybeObject(payload.network) || { interfaces: [] },
            disks: asArray(payload.disks).filter(function (item) { return item && typeof item === "object"; }),
            software: asArray(payload.software).filter(function (item) { return item && typeof item === "object"; }),
            security: security,
            patches: patches ? {
                compliance: patches.pending_updates_count ? 70 : 100,
                lastScan: patches.last_windows_update_check || patches.collected_at || "-",
                criticalPending: patches.pending_updates_count || 0,
                importantPending: patches.pending_updates_count || 0,
                rebootPending: !!patches.reboot_pending,
                rebootReasons: asArray(patches.reboot_pending_reasons),
                installedHotfixCount: patches.installed_hotfix_count || 0,
                lastInstall: patches.last_windows_update_install || "-",
                windowsBuild: patches.windows_build || "",
                pending: patchPending,
                history: hotfixHistory,
                raw: patches
            } : null,
            events: asArray(payload.events).filter(function (item) { return item && typeof item === "object"; }),
            terminal_sessions: asArray(payload.terminal_sessions).filter(function (item) { return item && typeof item === "object"; }),
            jobs: asArray(payload.jobs).filter(function (item) { return item && typeof item === "object"; }).map(function (event) {
                if (event.type || event.status || event.createdAt) {
                    event.progress = jobProgress(event);
                    return event;
                }
                return {
                    id: event.id,
                    name: event.title,
                    type: event.metadata && event.metadata.job_type || "collect_logs",
                    command: event.eventType,
                    status: event.metadata && event.metadata.status || "completed",
                    createdBy: event.actor || "NightOwlAgent",
                    createdAt: event.timestamp,
                    startedAt: event.timestamp,
                    finishedAt: event.timestamp,
                    durationMs: event.metadata && event.metadata.duration_seconds ? event.metadata.duration_seconds * 1000 : 0,
                    result: event.description,
                    stdout: JSON.stringify(event.metadata || {}, null, 2),
                    stderr: event.metadata && event.metadata.error_message || "",
                    exitCode: event.metadata && event.metadata.exit_code,
                    payload: event.metadata || {},
                    resultJson: event.metadata || {},
                    timeline: [event.eventType]
                };
            }),
            alerts: asArray(payload.alerts).filter(function (item) {
                if (!item || typeof item !== "object") return false;
                const title = String(item.title || "").toLowerCase();
                const type = String(item.alertType || item.alert_type || item.type || "").toLowerCase();
                return !(currentAgentState === "current" && (type === "agent_outdated" || title.indexOf("agente desatualizado") >= 0));
            }),
            tickets: asArray(payload.tickets).filter(function (item) { return item && typeof item === "object"; }),
            localAdmins: security && Array.isArray(security.localAdmins) ? security.localAdmins :
                security && security.raw && Array.isArray(security.raw.local_admins) ? security.raw.local_admins.map(function (item) { return typeof item === "string" ? item : asObject(item).name; }).filter(Boolean) :
                    security && security.raw && Array.isArray(security.raw.local_administrators) ? security.raw.local_administrators.map(function (item) { return asObject(item).name; }).filter(Boolean) : [],
            policyViolations: []
        };
    }

    function factList(items) {
        return '<dl class="endpoint-fact-list rmm-info-grid">' + items.map(function (item) {
            const rawValue = item.value == null || item.value === "" ? "-" : item.value;
            const renderedValue = item.html ? rawValue : escapeHtml(rawValue);
            const title = item.html ? "" : ' title="' + escapeHtml(rawValue) + '"';
            const tileClass = ["rmm-info-tile", item.className || ""].filter(Boolean).join(" ");
            return '<div class="' + escapeHtml(tileClass) + '"><dt>' + escapeHtml(item.label) + '</dt><dd class="' + (item.mono ? "mono" : "") + '"' + title + '>' + renderedValue + "</dd></div>";
        }).join("") + "</dl>";
    }

    function actionButton(action, label, iconName) {
        return '<button type="button" class="endpoint-quick-action-button" data-endpoint-action="' + escapeHtml(action) + '">' + icon(iconName || "play") + '<span>' + escapeHtml(label) + "</span></button>";
    }

    function nativeActionButton(detail, action, label, iconName, hook) {
        const item = asObject(asObject(detail.nativeActions)[action]);
        const availability = asObject(item.availability);
        const enabled = availability.enabled === true;
        const reason = availability.reason || "Disponibilidade não confirmada pela API.";
        const actionHook = hook || 'data-endpoint-action="' + escapeHtml(action) + '"';
        const button = '<button type="button" class="endpoint-quick-action-button" ' + actionHook +
            (enabled ? '' : ' disabled title="' + escapeHtml(reason) + '"') + '>' + icon(iconName || "play") +
            '<span>' + escapeHtml(label) + '</span></button>';
        return enabled ? button : '<div class="endpoint-action-availability">' + button + '<small>' + escapeHtml(reason) + '</small></div>';
    }

    function isEndpointUninstalled(detail) {
        const lifecycle = detail && detail.agent && detail.agent.lifecycleStatus ? String(detail.agent.lifecycleStatus).toLowerCase() : "";
        return lifecycle === "uninstalled" || lifecycle === "purged";
    }

    function pendingUninstallRequest(detail) {
        const uninstallRequest = detail && detail.uninstallRequest;
        return uninstallRequest && uninstallRequest.id && uninstallRequest.status === "waiting_for_agent" ? uninstallRequest : null;
    }

    function cancelUninstallButton(uninstallRequest) {
        const mode = String(uninstallRequest.mode || "uninstall").toLowerCase();
        const label = "Cancelar remoção";
        return '<button type="button" class="endpoint-quick-action-button" data-cancel-uninstall="' + escapeHtml(uninstallRequest.id) + '" data-cancel-uninstall-mode="' + escapeHtml(mode) + '">' + icon("ban") + '<span>' + escapeHtml(label) + "</span></button>";
    }

    function agentLifecycleActionButtons(detail) {
        if (isEndpointUninstalled(detail)) return [];
        const uninstallRequest = pendingUninstallRequest(detail);
        if (uninstallRequest) return [cancelUninstallButton(uninstallRequest)];
        const availability = detail.agentRemoval || {};
        if (availability.reason === "forbidden") return [];
        if (!availability.allowed) {
            const reason = availability.reason === "endpoint_in_live_rollout"
                ? "Endpoint em campanha de atualização"
                : availability.reason === "endpoint_identity_conflict"
                    ? "Identidade do endpoint em revisão" : "Agente sem suporte à remoção verificada";
            return ['<button type="button" class="endpoint-quick-action-button" disabled title="' +
                escapeHtml(reason) + '"><span>Remover agente</span></button>'];
        }
        if (detail.uninstallRequest && ["requested", "dispatched", "running"].includes(detail.uninstallRequest.status)) {
            return ['<button type="button" class="endpoint-quick-action-button" disabled><span>Remoção em andamento</span></button>'];
        }
        return [actionButton("remove_agent", "Remover agente", "trash-2")];
    }

    function agentManagementActionButtons(detail) {
        if (isEndpointUninstalled(detail)) return [];
        return [
            actionButton("update_agent", "Atualizar agente", "download-cloud"),
            actionButton("repair_agent", "Reparar agente", "wrench"),
            actionButton("update_trusted_release_keys", "Sincronizar chaves de confianca", "key-round"),
            actionButton("restart_agent", "Reiniciar agente", "rotate-ccw")
        ];
    }

    function cancelUninstallJobButton(job) {
        const uninstallRequest = pendingUninstallRequest(endpointDetail);
        if (!uninstallRequest || !job || job.type !== "uninstall_agent") return "";
        const jobStatus = String(job.status || "").toLowerCase();
        if (jobStatus !== "queued" && jobStatus !== "pending") return "";
        if (uninstallRequest.job_id && String(uninstallRequest.job_id) !== String(job.id)) return "";
        const mode = String(uninstallRequest.mode || (job.payload && job.payload.mode) || "uninstall").toLowerCase();
        const label = mode === "purge" ? "Cancelar purge" : "Cancelar desinstalacao";
        return '<button class="endpoint-job-action-button endpoint-job-action-danger" type="button" data-cancel-uninstall="' + escapeHtml(uninstallRequest.id) + '" data-cancel-uninstall-mode="' + escapeHtml(mode) + '">' + escapeHtml(label) + "</button>";
    }

    function healthClass(score) {
        if (score == null) return "health-unknown";
        if (score < 50) return "health-critical";
        if (score < 75) return "health-warning";
        return "health-good";
    }

    function agentVersionMarkup(agent) {
        return agentVersionDisplay(agent);
        const installed = agent.version || "-";
        const latest = agent.recommendedVersion || "-";
        if (agent.state === "outdated" && latest && latest !== "-") {
            return '<span class="agent-version-compare"><strong class="agent-installed-outdated">' + escapeHtml(installed) + '</strong><i>→</i><strong class="agent-latest-version">' + escapeHtml(latest) + '</strong></span>';
        }
        return '<span class="agent-version-compare"><strong class="agent-installed-current">' + escapeHtml(installed) + '</strong></span>';
    }

    function agentVersionDisplay(agent) {
        const installed = agent.version || "-";
        const latest = agent.recommendedVersion || "-";
        if (agent.state === "outdated" && latest && latest !== "-") {
            return '<span class="agent-version-compare"><strong class="agent-installed-outdated">' + escapeHtml(installed) + '</strong><i>&rarr;</i><strong class="agent-latest-version">' + escapeHtml(latest) + '</strong></span>';
        }
        return '<span class="agent-version-compare"><strong class="agent-installed-current">' + escapeHtml(installed) + '</strong></span>';
    }

    function healthParts(detail) {
        const diskRows = diskDisplayRows(detail.disks || []);
        const diskScore = !diskRows.some(function (disk) { return diskUsedPercent(disk) !== null; }) ? 40 : diskRows.some(function (disk) { return diskUsedPercent(disk) >= 90; }) ? 35 : diskRows.some(function (disk) { return diskUsedPercent(disk) >= 80; }) ? 70 : 95;
        const securityScore = detail.security && detail.security.status === "critical" ? 25 : detail.security && detail.security.status === "attention" ? 70 : detail.security && detail.security.status === "unknown" ? 55 : 95;
        const alertScore = (detail.alerts || []).some(function (alert) { return alert.severity === "critical" && alert.status !== "resolved"; }) ? 35 : (detail.alerts || []).length ? 70 : 95;
        return [
            { label: "Conectividade", score: detail.status === "online" ? 96 : detail.status === "offline" ? 15 : 50 },
            { label: "Agente", score: detail.agent && detail.agent.state === "current" ? 95 : detail.agent && detail.agent.state === "outdated" ? 62 : 42 },
            { label: "Seguranca", score: securityScore },
            { label: "Disco", score: diskScore },
            { label: "Inventario", score: detail.attention && detail.attention.toLowerCase().indexOf("inventario") >= 0 ? 45 : 88 },
            { label: "Alertas", score: alertScore }
        ];
    }

    function renderHealth(detail) {
        return '<article class="panel endpoint-dense-card endpoint-health-dense">' +
            '<header><h2>' + icon("activity") + 'Saude do endpoint</h2><span class="endpoint-health-pill ' + healthClass(detail.healthScore) + '">' + escapeHtml(detail.healthScore || 0) + "/100</span></header>" +
            renderHealthBody(detail) + "</article>";
    }

    function renderHealthBody(detail) {
        const parts = healthParts(detail);
        return '<div class="endpoint-health-body"><div class="endpoint-score-block"><strong>' + escapeHtml(detail.healthScore || 0) + '</strong><span>/100</span></div>' +
            '<div class="health-bar"><span class="health-fill ' + healthClass(detail.healthScore) + '" style="width:' + escapeHtml(detail.healthScore || 0) + '%"></span></div>' +
            '<div class="health-breakdown">' + parts.map(function (part) {
                const cls = part.score < 50 ? "critical" : part.score < 75 ? "warning" : "good";
                return '<div class="health-component"><div><span>' + escapeHtml(part.label) + '</span><strong class="health-part-' + cls + '">' + part.score + '</strong></div><em><i class="health-part-' + cls + '" style="width:' + part.score + '%"></i></em></div>';
            }).join("") + "</div></div>";
    }

    function firstDiskValue(disk, keys, fallback) {
        disk = asObject(disk);
        for (let index = 0; index < keys.length; index += 1) {
            const value = disk[keys[index]];
            if (value !== undefined && value !== null && value !== "") return value;
        }
        return fallback;
    }

    function diskGbValue(disk, gbKeys, byteKeys) {
        const gbValue = firstDiskValue(disk, gbKeys, null);
        if (gbValue !== null) return gbValue;
        const byteValue = Number(firstDiskValue(disk, byteKeys, NaN));
        if (!Number.isNaN(byteValue)) return (byteValue / 1073741824).toFixed(1);
        return "-";
    }

    function diskUsedPercent(disk) {
        const value = firstDiskValue(disk, ["usedPercent", "used_percent", "usedPercentage", "used_percentage"], null);
        if (value === null) return null;
        const raw = Number(value);
        return Number.isFinite(raw) && raw >= 0 && raw <= 100 ? Math.round(raw) : null;
    }

    function diskSeverity(disk, usedPercent) {
        const severity = firstDiskValue(disk, ["severity", "status"], "");
        if (usedPercent === null) return "unknown";
        if (severity) return severity;
        if (usedPercent >= 90) return "critical";
        if (usedPercent >= 80) return "warning";
        return "good";
    }

    function diskDisplayName(disk, fallback) {
        return firstDiskValue(disk, ["name", "letter", "drive_letter", "mount_point", "device_id", "volume", "path"], fallback || "-");
    }

    function diskDisplayRows(disks) {
        const rows = [];
        asArray(disks).forEach(function (item) {
            const disk = asObject(item);
            if (!Object.keys(disk).length) return;
            const nested = asArray(disk.partitions || disk.volumes || disk.logical_drives || disk.logicalDrives || disk.children);
            if (!nested.length) {
                rows.push(disk);
                return;
            }
            nested.forEach(function (partition) {
                partition = asObject(partition);
                if (!Object.keys(partition).length) return;
                rows.push(Object.assign({}, disk, partition, {
                    name: diskDisplayName(partition, diskDisplayName(disk)),
                    filesystem: firstDiskValue(partition, ["filesystem", "file_system"], firstDiskValue(disk, ["filesystem", "file_system"], "-")),
                    severity: firstDiskValue(partition, ["severity", "status"], firstDiskValue(disk, ["severity", "status"], ""))
                }));
            });
        });
        return rows;
    }

    function renderDiskUsageRow(disk, compact) {
        const usedPercent = diskUsedPercent(disk);
        const severity = diskSeverity(disk, usedPercent);
        const name = diskDisplayName(disk);
        const freeGb = diskGbValue(disk, ["freeGb", "free_gb"], ["freeBytes", "free_bytes"]);
        const totalGb = diskGbValue(disk, ["totalGb", "total_gb"], ["totalBytes", "total_bytes"]);
        const filesystem = firstDiskValue(disk, ["filesystem", "file_system"], "-");
        const bitlockerStatus = firstDiskValue(disk, ["bitlockerStatus", "bitlocker_status"], "-");
        const healthStatus = firstDiskValue(disk, ["healthStatus", "health_status"], "-");
        if (usedPercent === null) {
            return '<article class="disk-row"><strong>' + escapeHtml(name) + '</strong><span>Uso desconhecido</span><div class="disk-meta">Total: ' + escapeHtml(totalGb) + ' GiB · Livre: ' + escapeHtml(freeGb) + ' GiB</div></article>';
        }
        if (compact) {
            const diskTitle = freeGb + " GiB livres de " + totalGb + " GiB - " + filesystem;
            return '<div><strong class="mono" title="' + escapeHtml(name) + '">' + escapeHtml(name) + '</strong><span>' + escapeHtml(usedPercent) + '%</span><em><i class="disk-' + escapeHtml(severity) + '" style="width:' + escapeHtml(usedPercent) + '%"></i></em><small title="' + escapeHtml(diskTitle) + '">' + escapeHtml(freeGb) + ' GiB livres de ' + escapeHtml(totalGb) + ' GiB - ' + escapeHtml(filesystem) + "</small></div>";
        }
        return '<article class="disk-row"><div class="disk-row-header"><strong class="mono">' + escapeHtml(name) + '</strong><span class="disk-pill disk-pill-' + escapeHtml(severity) + '">' + escapeHtml(usedPercent) + '% usado</span></div>' +
            '<div class="disk-meta"><span>Total: ' + escapeHtml(totalGb) + ' GiB</span><span>Livre: ' + escapeHtml(freeGb) + ' GiB</span><span>FS: ' + escapeHtml(filesystem) + '</span><span>BitLocker: ' + escapeHtml(bitlockerStatus) + '</span><span>Saude: ' + escapeHtml(healthStatus) + '</span></div>' +
            '<div class="disk-bar"><span class="disk-fill disk-' + escapeHtml(severity) + '" style="width:' + escapeHtml(usedPercent) + '%"></span></div></article>';
    }

    function renderDiskList(disks, compact) {
        const rows = diskDisplayRows(disks);
        if (!rows.length) return emptyState("Nenhum disco coletado", "O proximo inventario deve preencher esta secao.", "hard-drive");
        if (compact) {
            return '<div class="endpoint-mini-disk-list">' + rows.map(function (disk) {
                return renderDiskUsageRow(disk, true);
            }).join("") + "</div>";
        }
        return '<div class="endpoint-disk-table">' + rows.map(function (disk) {
            return renderDiskUsageRow(disk, false);
        }).join("") + "</div>";
    }

    function renderAlerts(alerts, limit) {
        const severityOrder = { critical: 0, warning: 1, security: 2, info: 3, success: 4 };
        const rows = (alerts || []).slice().sort(function (left, right) {
            const leftOrder = severityOrder[left.severity] == null ? 9 : severityOrder[left.severity];
            const rightOrder = severityOrder[right.severity] == null ? 9 : severityOrder[right.severity];
            return leftOrder - rightOrder;
        }).slice(0, limit || alerts.length);
        if (!rows.length) return emptyState("Sem alertas ativos", "Nada pendente para este endpoint.", "check-circle");
        return '<div class="endpoint-alert-list">' + rows.map(function (alert) {
            return '<article class="endpoint-alert-item severity-border-' + escapeHtml(alert.severity) + '" data-alert-card data-alert-id="' + escapeHtml(alert.id) + '" data-endpoint="' + escapeHtml(alert.endpoint) + '">' +
                severityBadge(alert.severity) + '<div><strong>' + escapeHtml(alert.title) + '</strong><p>' + escapeHtml(alert.description || alert.age || "") + '</p></div><span>' + statusBadge(alert.status) + "</span></article>";
        }).join("") + "</div>";
    }

    function renderTickets(tickets) {
        if (!tickets || !tickets.length) return emptyState("Sem chamados relacionados", "Crie um chamado se a acao operacional exigir acompanhamento.", "ticket");
        return '<div class="endpoint-task-list">' + tickets.map(function (ticket) {
            return '<article><span class="agent-version-pill agent-current">' + escapeHtml(ticket.number) + '</span><div><strong>' + escapeHtml(ticket.title) + '</strong><p>' + escapeHtml(ticket.status) + ' · ' + escapeHtml(ticket.priority) + "</p></div></article>";
        }).join("") + "</div>";
    }

    function renderEvents(events, limit, applyFilter) {
        const rows = (events || []).filter(function (event) {
            const type = String(event.eventType || "").toLowerCase();
            const title = String(event.title || "").toLowerCase();
            if (!applyFilter && (type === "job.pull_requested" || type === "job.pull" || (title.indexOf("pull") >= 0 && title.indexOf("job") >= 0))) return false;
            return !applyFilter || activityCategory === "all" || event.category === activityCategory;
        }).slice(0, limit || events.length);
        if (!rows.length) return emptyState("Nenhum evento encontrado", "Eventos de heartbeat, inventario, jobs e alertas aparecem aqui.", "history");
        return '<div class="endpoint-event-timeline">' + rows.map(function (event) {
            return '<article class="endpoint-event-row severity-border-' + escapeHtml(event.severity) + '" data-open-event="' + escapeHtml(event.id) + '">' +
                '<div class="event-icon severity-' + escapeHtml(event.severity || "info") + '">' + icon(eventIcon(event.category)) + '</div>' +
                '<div><div class="event-title-line"><code class="event-type-badge event-type-' + escapeHtml(event.category || "system") + '">' + escapeHtml(event.eventType || "system.event") + '</code><strong>' + escapeHtml(event.title) + '</strong></div>' +
                '<p>' + escapeHtml(event.description || "") + '</p><small>' + escapeHtml(formatDate(event.timestamp)) + ' · ' + escapeHtml(event.source || "System") + ' · ' + escapeHtml(event.actor || "-") + '</small></div></article>';
        }).join("") + "</div>";
    }

    function renderJobs(jobs, limit, terminalSessions) {
        const sourceRows = (jobs || []);
        const activeJob = endpointDetail && endpointDetail.activeJob ? endpointDetail.activeJob : null;
        const rows = sourceRows.filter(function (job) {
            return !activeJob || String(job.id) !== String(activeJob.id);
        }).slice(0, limit || sourceRows.length);
        const sessionRows = asArray(terminalSessions);
        if (!rows.length && !activeJob && !sessionRows.length) return emptyState("Nenhum job registrado neste endpoint", "As execuções reais aparecerão aqui quando forem solicitadas.", "list-checks");
        const activeMarkup = activeJob ? '<section class="endpoint-active-job"><h3>Em andamento</h3>' + renderJobItem(activeJob, true) + '</section>' : "";
        const historyRows = rows.map(function (job) {
            return {time: Date.parse(job.createdAt || job.created_at || 0) || 0, markup: renderJobItem(job, false)};
        }).concat(sessionRows.map(function (item) {
            return {time: Date.parse(item.createdAt || 0) || 0, markup: renderTerminalSessionItem(item)};
        })).sort(function (left, right) { return right.time - left.time; })
            .slice(0, limit || undefined).map(function (item) { return item.markup; });
        const historyMarkup = historyRows.length ? '<section class="endpoint-job-history">' + historyRows.join("") + '</section>' : "";
        return '<div class="endpoint-job-list">' + activeMarkup + historyMarkup + "</div>";
    }

    function renderTerminalSessionItem(item) {
        return '<article class="endpoint-job-item endpoint-job-item-' + escapeHtml(item.badgeStatus || 'failed') + '">' +
            '<div class="endpoint-job-card-content"><div class="endpoint-job-card-heading">' +
            jobBadge(item.badgeStatus || 'failed', item.statusLabel || item.status) +
            '<span class="job-type-chip">' + icon("terminal") + 'Terminal ' + escapeHtml(item.modeLabel || 'remoto') + '</span></div>' +
            '<div class="endpoint-job-card-meta"><time>' + escapeHtml(formatDate(item.createdAt)) + '</time><span>' +
            escapeHtml(item.operator || 'Operador não identificado') + '</span><span>' +
            escapeHtml(formatDuration((Number(item.durationSeconds) || 0) * 1000)) + '</span></div></div>' +
            '<div class="endpoint-job-actions"><button class="endpoint-job-action-button" type="button" data-open-terminal-session="' +
            escapeHtml(item.sessionId || item.id) + '">Detalhes</button></div></article>';
    }

    function openTerminalSessionDrawer(id) {
        const item = asArray(endpointDetail && endpointDetail.terminal_sessions).find(function (row) {
            return String(row.sessionId || row.id) === String(id);
        });
        if (!item) return;
        const timeline = asArray(item.timeline).map(function (event) {
            return '<li><time>' + escapeHtml(formatDate(event.timestamp)) + '</time><strong>' + escapeHtml(event.event || 'Evento') +
                '</strong><span>' + escapeHtml(event.actor || 'Sistema') + '</span>' +
                (event.reason ? '<small>' + escapeHtml(event.reason) + '</small>' : '') + '</li>';
        }).join('');
        const identity = item.windowsDisplayName && item.windowsDisplayName !== 'Não identificado' ?
            item.windowsDisplayName + (item.windowsAccount && item.windowsAccount !== item.windowsDisplayName ? ' (' + item.windowsAccount + ')' : '') :
            item.windowsAccount || 'Não identificado';
        const technical = [item.sid ? 'SID ' + item.sid : '', item.integrity ? 'Integridade ' + item.integrity : '',
            item.windowsSessionId != null ? 'Sessão Windows ' + item.windowsSessionId : ''].filter(Boolean).join(' · ');
        const body = '<section class="endpoint-terminal-history-body">' +
            '<dl><dt>Operador NightOwl</dt><dd>' + escapeHtml(item.operator || 'Não identificado') + '</dd><dt>Solicitação</dt><dd>' + escapeHtml(formatDate(item.createdAt)) +
            '</dd><dt>ID da sessão</dt><dd>' + escapeHtml(item.sessionId || item.id) + '</dd><dt>Machine ID</dt><dd>' + escapeHtml(item.machineId || 'Não informado') +
            '</dd><dt>Identidade Windows</dt><dd>' + escapeHtml(identity) + '</dd>' + (technical ? '<dt>Identidade técnica</dt><dd>' + escapeHtml(technical) + '</dd>' : '') +
            '<dt>Autenticação/consentimento</dt><dd>' + escapeHtml(item.authentication || 'Não identificado') + '</dd><dt>Conexão</dt><dd>' + escapeHtml(formatDate(item.connectedAt)) +
            '</dd><dt>Encerramento</dt><dd>' + escapeHtml(formatDate(item.closedAt)) + ' · ' + escapeHtml(formatDuration((Number(item.durationSeconds) || 0) * 1000)) +
            '</dd><dt>Motivo</dt><dd>' + escapeHtml(item.reason || 'Não informado') + '</dd><dt>Autorização temporária</dt><dd>' + escapeHtml(item.authorizationState || 'Não aplicável') +
            (item.authorizationEndedAt ? ' · encerrada ' + escapeHtml(formatDate(item.authorizationEndedAt)) : '') + '</dd></dl>' +
            '<h3>Linha do tempo</h3>' + (timeline ? '<ol class="endpoint-terminal-history-timeline">' + timeline + '</ol>' : '<p>Sem eventos de auditoria vinculados.</p>') + '</section>';
        openDrawer("Terminal", "Terminal " + (item.modeLabel || 'remoto'), item.statusLabel || item.status, body);
    }

    function latestOverviewJobs(jobs, activeJob, limit) {
        const activeId = activeJob && activeJob.id != null ? String(activeJob.id) : "";
        return asArray(jobs).filter(function (job) {
            return !activeId || String(job.id) !== activeId;
        }).slice().sort(function (left, right) {
            function timestamp(job) {
                const value = job.createdAt || job.created_at || job.dispatchedAt || job.dispatched_at || job.startedAt || job.started_at;
                const parsed = value ? Date.parse(value) : 0;
                return Number.isNaN(parsed) ? 0 : parsed;
            }
            return timestamp(right) - timestamp(left);
        }).slice(0, limit);
    }

    function renderJobItem(job, isActive) {
            const progress = jobProgress(job);
            const result = jobResultLabel(job);
            const primaryTime = job.finishedAt || job.startedAt || job.dispatchedAt || job.createdAt;
            const progressMarkup = isActive && progress != null ? '<div class="endpoint-job-progressline"><div class="endpoint-job-progress"><span style="width:' + escapeHtml(progress) + '%"></span></div><strong>' + escapeHtml(progress) + '%</strong></div>' : "";
            const stale = job.isStale || job.is_stale;
            const staleText = stale ? '<div class="endpoint-job-stale">Possivelmente travado - ' + escapeHtml(staleReasonLabel(job.staleReason || job.stale_reason)) + '</div>' : "";
            const versionLine = job.targetVersion || job.previousVersion ? '<small class="endpoint-job-version">' + escapeHtml([job.previousVersion, job.targetVersion].filter(Boolean).join(" -> ")) + '</small>' : "";
            const hasOutput = Boolean(job.stdout || job.stderr || job.errorMessage || job.output);
            const stage = job.stage && String(job.stage).toLowerCase() !== String(job.status || "").toLowerCase()
                ? '<small class="endpoint-job-stage">' + escapeHtml(job.stage) + '</small>' : "";
            const resultLine = result ? '<span class="endpoint-job-result" title="' + escapeHtml(result) + '">' + escapeHtml(result) + '</span>' : "";
            return '<article class="endpoint-job-item ' + (isActive ? "is-active " : "") + 'endpoint-job-item-' + escapeHtml(job.status || "pending") + (stale ? " is-stale" : "") + '">' +
                '<div class="endpoint-job-card-content">' +
                    '<div class="endpoint-job-card-heading">' + jobBadge(job.status, window.NightOwlJobDisplay.status(job)) + jobType(job.type, job) + versionLine + '</div>' +
                    '<div class="endpoint-job-card-meta"><time>' + escapeHtml(formatDate(primaryTime)) + '</time><span>' + escapeHtml(formatDuration(job.durationMs)) + '</span>' + resultLine + '</div>' +
                    progressMarkup + stage +
                    (window.NightOwlJobDisplay.unconfirmed(job) ? '<small class="endpoint-job-unconfirmed">Resultado n&atilde;o confirmado</small>' : '') + staleText +
                '</div>' +
                '<div class="endpoint-job-actions">' +
                    '<button class="endpoint-job-action-button" type="button" data-open-job="' + escapeHtml(job.id) + '">Detalhes</button>' +
                    (hasOutput ? '<button class="endpoint-job-action-button" type="button" data-copy-job="' + escapeHtml(job.id) + '">Copiar</button>' : '') +
                    cancelUninstallJobButton(job) +
                    (stale ? '<button class="endpoint-job-action-button endpoint-job-action-danger" type="button" data-mark-job-failed="' + escapeHtml(job.id) + '">Marcar falha</button>' : "") +
                '</div>' +
            '</article>';
    }

    function staleReasonLabel(value) {
        return {
            queued_too_long: "aguardando ha mais de 5 minutos",
            dispatched_too_long: "entregue sem inicio ha mais de 5 minutos",
            running_without_update: "sem atualizacao recente",
            waiting_health_check_too_long: "health check sem confirmacao",
            timeout_exceeded: "tempo limite excedido"
        }[value] || "sem atualizacao recente";
    }

    function renderQuickActions() {
        const items = Object.values(asObject(endpointDetail && endpointDetail.nativeActions)).filter(function (item) {
            return item && item.display_in_quick_actions && item.id !== 'windows_restart';
        });
        if (!items.length) return emptyState("Nenhuma ação disponível", "As ações autorizadas aparecerão quando houver suporte e elegibilidade confirmados.", "lock");
        return '<div class="endpoint-action-groups"><section class="endpoint-action-group"><h3>Ações disponíveis</h3><div>' + items.map(function (item) {
            const available = asObject(item.availability);
            const reason = available.reason || "Ação indisponível";
            return '<div class="endpoint-action-availability"><button type="button" class="endpoint-quick-action-button" data-endpoint-action="' + escapeHtml(item.id) + '"' + (available.enabled ? "" : ' disabled title="' + escapeHtml(reason) + '"') + '><i data-lucide="' + escapeHtml(item.icon || "circle") + '"></i><span>' + escapeHtml(item.name) + '</span></button>' + (available.enabled ? "" : "<small>" + escapeHtml(reason) + "</small>") + "</div>";
        }).join("") + "</div></section></div>";
    }

    function jobResultLabel(job) {
        const result = job.resultJson || {};
        if (job.status === "failed" && result.error_code === "admin_native_outcome_unconfirmed" && result.native_diagnostic) {
            const diagnostic = result.native_diagnostic;
            const nativeCode = Number.isInteger(diagnostic.native_error_code) ? " (Win32 " + diagnostic.native_error_code + ")" : "";
            return "Falha nativa na etapa " + String(diagnostic.stage || "desconhecida") + nativeCode;
        }
        if (job.type === "operational_action" && job.payload && job.payload.action_id === "gpupdate" && job.status === "completed") {
            const policyOutput = result.output || result;
            return policyOutput.processing_confirmed === true && policyOutput.scope === "computer"
                ? "Processamento das políticas do computador concluído (gpupdate confirmou código 0)"
                : Number.isInteger(policyOutput.process_exit_code) && policyOutput.process_exit_code !== 0
                    ? "gpupdate terminou com código " + policyOutput.process_exit_code + "; aplicação da política não confirmada"
                : "Solicitação aceita; aplicação da política não confirmada";
        }
        if (job.progressMessage || job.progress_message) return job.progressMessage || job.progress_message;
        if (job.type === "update_agent") {
            const updateStatus = result.update_status || (result.details && result.details.reason);
            const details = result.details || {};
            const installedVersion = result.installed_version || result.installedVersion || details.installed_version || details.installedVersion || result.version || "";
            const targetVersion = job.targetVersion || result.target_version || result.targetVersion || details.target_version || details.targetVersion || "";
            if (job.errorCode === "UPDATE_TARGET_NOT_INSTALLED" || result.error_code === "UPDATE_TARGET_NOT_INSTALLED") return "Atualizacao nao aplicada";
            if (updateStatus === "no_update_available" || result.already_up_to_date || (result.details && result.details.reason === "already_current")) {
                if (targetVersion && installedVersion && targetVersion !== installedVersion) return "Atualizacao nao aplicada";
                return "Agente ja atualizado";
            }
            if (updateStatus === "success" || job.status === "completed") {
                if (targetVersion && installedVersion && targetVersion !== installedVersion) return "Atualizacao nao aplicada";
                return installedVersion ? "Atualizado para " + installedVersion : "Atualizado com sucesso";
            }
            if (job.status === "failed") return job.errorMessage || result.message || "Falha na atualizacao";
        }
        if (job.type === "update_trusted_release_keys") {
            const version = result.installed_bundle_version || result.bundle_version || result.expected_bundle_version || "";
            if (job.status === "completed") return version ? "Chaves de confianca sincronizadas para bundle v" + version : "Chaves de confianca sincronizadas";
            if (job.status === "failed") return job.errorMessage || result.error_message || result.message || "Falha ao sincronizar chaves de confianca";
            return version ? "Sincronizando bundle v" + version : "Sincronizando chaves de confianca";
        }
        if (job.type === "repair_agent") {
            const version = result.installed_version || result.target_version || "";
            if (job.status === "completed") return version ? "Agente reparado em " + version : "Agente reparado com sucesso";
            if (job.status === "failed") return job.errorMessage || result.error_message || result.message || "Falha no reparo do agente";
            return version ? "Reparando agente " + version : "Reparando agente";
        }
        if (job.type === "uninstall_agent") {
            const payload = job.payload && typeof job.payload === "object" ? job.payload : {};
            if (payload.verified_removal) {
                if (job.status === "failed") return "Limpeza não confirmada. O cadastro do endpoint foi preservado.";
                if (job.status === "expired") return "O agente não recebeu a solicitação a tempo.";
                if (job.status === "timed_out") return "Nenhum receipt de limpeza foi confirmado.";
                if (job.status === "cancelled") return "Remoção cancelada";
                return "Aguardando confirmação de limpeza";
            }
            const mode = String(result.mode || payload.mode || "").toLowerCase();
            if (mode === "purge") {
                if (job.status === "completed") return "Agente purgado";
                if (job.status === "failed") return job.errorMessage || result.error_message || result.message || "Falha no purge do agente";
                if (job.status === "expired") return "Purge do agente expirado";
                if (job.status === "cancelled") return "Purge do agente cancelado";
                return "Purgando agente";
            }
            if (job.status === "completed") return "Agente desinstalado";
            if (job.status === "failed") return job.errorMessage || result.error_message || result.message || "Falha na desinstalacao do agente";
            if (job.status === "expired") return "Desinstalacao expirada";
            if (job.status === "cancelled") return "Desinstalacao cancelada";
            return "Desinstalando agente";
        }
        return job.result || job.errorMessage || "-";
    }

    function lastUpdateJob(detail) {
        return (detail.jobs || []).find(function (job) { return job.type === "update_agent"; }) || null;
    }

    function lastAgentUpdate(detail) {
        const job = lastUpdateJob(detail);
        if (!job || job.status !== "completed") return "-";
        return formatDate(job.finishedAt);
    }

    function lastUpdateJobLabel(detail) {
        const job = lastUpdateJob(detail);
        if (!job) return "Nenhum";
        return (labels[job.status] || job.status) + " - " + jobResultLabel(job);
    }

    function overviewSlot(name) {
        return root.querySelector('[data-overview-slot="' + name + '"]');
    }

    function setSlot(name, html) {
        const target = overviewSlot(name);
        if (target) target.innerHTML = html;
    }

    function setSlotBadge(name, className, html) {
        const target = overviewSlot(name);
        if (!target) return;
        target.className = className;
        target.innerHTML = html;
    }

    function renderOverviewSlots(detail) {
        const inv = detail.inventory || {};
        const security = detail.security || {};
        const agent = detail.agent || {};
        const healthScore = detail.healthScore || 0;

        setSlotBadge("health-badge", "endpoint-health-pill " + healthClass(healthScore), escapeHtml(healthScore) + "/100");
        setSlot("health-body", renderHealthBody(detail));

        setSlotBadge("agent-badge", "agent-version-pill agent-" + escapeHtml(agent.state || "unknown"), escapeHtml(agent.state === "current" ? "Atual" : labels[agent.state] || agent.state || "Sem informacao"));
        setSlot("agent-body",
            '<div class="endpoint-agent-body"><div class="agent-version-panel">' + agentVersionDisplay(agent) + (agent.state === "outdated" ? '<small>Atualizacao disponivel</small>' : '<small>Versao atual</small>') + '</div>' +
            '<div class="endpoint-agent-facts">' + factList([
                { label: "Serviço/status informado pelo agente", value: (agent.serviceName || "-") + " / " + (agent.serviceStatus || "Não informado") },
                { label: "Modo/runtime", value: (agent.mode || "-") + " / " + (agent.runtime || "-") },
                { label: "Ultima comunicacao", value: agent.lastRun },
                { label: "Canal/politica", value: (agent.updateChannel || "stable") + " / " + (agent.updatePolicy || "manual") },
                { label: "Lifecycle", value: agent.lifecycleStatus === "purged" ? "Purgado por " + (agent.uninstalledBy || "-") + " em " + formatDate(agent.uninstalledAt) : agent.lifecycleStatus === "uninstalled" ? "Desinstalado por " + (agent.uninstalledBy || "-") + " em " + formatDate(agent.uninstalledAt) : "Instalado" },
                { label: "Ultimo job update", value: lastUpdateJobLabel(detail), className: "endpoint-agent-last-update" },
                { label: "Log atual", value: agent.logFile, mono: true, className: "endpoint-fact-wide" }
            ]) + '</div></div>'
        );

        setSlotBadge("security-badge", "severity-badge severity-" + escapeHtml(security.status === "critical" ? "critical" : security.status === "attention" ? "warning" : security.status === "ok" ? "success" : "info"), escapeHtml(security.status || "unknown"));
        setSlot("security-body", '<div class="endpoint-security-body">' + factList([
            { label: "Defender/AV", value: security.antivirus },
            { label: "Assinatura", value: security.signature, mono: true },
            { label: "Firewall", value: security.firewall },
            { label: "BitLocker", value: security.bitlocker },
            { label: "Ultima seguranca", value: formatDate(agent.lastSecurityInventoryAt), className: "endpoint-fact-wide" }
        ]) + '</div>');

        setSlot("summary-body", '<div class="endpoint-overview-facts">' + factList([
            { label: "Hostname", value: detail.hostname, mono: true },
            { label: "IP principal", value: detail.ip, mono: true },
            { label: "Usuario", value: detail.user },
            { label: "Setor/tag", value: detail.sector },
            { label: "Sistema", value: detail.os },
            { label: "Dominio", value: detail.domain }
        ]) + '</div>');

        const board = asObject(inv.baseboardDetails);
        const cpu = asObject(inv.cpuDetails);
        const primaryDisk = asArray(detail.disks).find(function (disk) {
            disk = asObject(disk);
            return disk.isSystemDrive === true || String(disk.name || "").toUpperCase().startsWith("C:");
        }) || asArray(detail.disks)[0] || {};
        const primaryDiskCapacity = primaryDisk.totalGb != null && primaryDisk.totalGb !== ""
            ? primaryDisk.totalGb + " GiB"
            : "Não informado";
        const inventorySyncAt = inv.lastFullInventory || agent.lastInventoryAt;
        const clockMhz = Number(cpu.max_clock_mhz);
        const cpuClock = Number.isFinite(clockMhz) && clockMhz > 0
            ? (clockMhz / 1000).toFixed(2) + " GHz (máx. reportado)"
            : "Não informado";
        const motherboard = (typeof inv.motherboard === "string" ? inv.motherboard : "") || [board.manufacturer, board.product].filter(Boolean).join(" ") || "Não informado";
        setSlot("inventory-body", '<div class="endpoint-overview-facts">' + factList([
            { label: "Fabricante / modelo", value: [inv.manufacturer, inv.model].filter(Boolean).join(" / ") || "Não informado" },
            { label: "Serial", value: inv.serial || "Não informado", mono: true },
            { label: "Sistema operacional", value: detail.os || "Não informado" },
            { label: "Versão / build", value: [inv.osVersion, inv.build].filter(Boolean).join(" / ") || "Não informado" },
            { label: "Processador", value: inv.cpu || "Não informado" },
            { label: "Clock máximo da CPU", value: cpuClock },
            { label: "Memória RAM", value: inv.memoryGb ? inv.memoryGb + " GiB" : "Não informado" },
            { label: "Memória disponível", value: inv.availableMemoryGb ? inv.availableMemoryGb + " GiB" : "Não informado" },
            { label: "Placa-mãe", value: motherboard },
            { label: "Modelo do disco principal", value: "Não informado" },
            { label: "Capacidade do disco principal", value: primaryDiskCapacity, className: "endpoint-inventory-primary-capacity" },
            { label: "Última sincronização do inventário", value: inventorySyncAt ? formatDate(inventorySyncAt) : "Não informado", className: "endpoint-inventory-sync-fact" }
        ]) + '</div>');

        setSlot("disks-body", renderDiskList(detail.disks, true));
        const overviewJobLimit = detail.activeJob ? 5 : 6;
        setSlot("jobs-body", renderJobs(latestOverviewJobs(detail.jobs, detail.activeJob, overviewJobLimit), overviewJobLimit, detail.terminal_sessions));
        setSlot("actions-body", renderQuickActions());
        setSlot("alerts-body", renderAlerts(detail.alerts, 4));
        setSlot("events-body", renderEvents(detail.events, 6, false));
        setSlot("tickets-body", renderTickets(detail.tickets));
    }

    function renderHardwareEvidence(inv) {
        const cpu = asObject(inv.cpuDetails);
        const board = asObject(inv.baseboardDetails);
        const memory = asObject(inv.memoryDetails);
        const battery = asObject(inv.batteryDetails);
        const product = asObject(inv.oemProduct);
        const states = asObject(inv.sectionStates);
        function bytes(value) { return value > 0 ? (value / 1073741824).toFixed(2) + " GiB" : "Desconhecido"; }
        function known(value) { return value == null || value === "" ? "Desconhecido" : value; }
        function state(name) {
            const observation = asObject(states[name]);
            return known(observation.status) + (observation.last_attempt_at ? " / " + formatDate(observation.last_attempt_at) : "");
        }
        return {
            identification: '<article class="panel endpoint-dense-card endpoint-hardware-evidence"><header><h2>' + icon("cpu") + 'Identificacao tecnica</h2></header>' + factList([
                { label: "CPU maxima reportada (nao instantanea)", value: cpu.max_clock_mhz > 0 ? (cpu.max_clock_mhz / 1000).toFixed(3) + " GHz / " + cpu.max_clock_mhz + " MHz" : "Desconhecido" },
                { label: "Socket / ID CPU", value: known(cpu.socket) + " / " + known(cpu.processor_id), mono: true },
                { label: "CPU coletada / ultima tentativa", value: formatDate(cpu.collected_at) + " / " + state("cpu") },
                { label: "SKU OEM / familia", value: known(inv.systemSku) + " / " + known(inv.systemFamily) },
                { label: "Referencia OEM / versao / SKU", value: known(product.name) + " / " + known(product.version) + " / " + known(product.sku) },
                { label: "Placa-mae fabricante / produto", value: known(board.manufacturer) + " / " + known(board.product) },
                { label: "Placa-mae revisao / serial", value: known(board.version) + " / " + known(board.serial_number), mono: true },
                { label: "Hardware detalhado coletado", value: formatDate(inv.hardwareCollectedAt) },
                { label: "Ultima tentativa detalhada", value: state("hardware_details") }
            ]) + '</article>',
            memory: '<article class="panel endpoint-dense-card endpoint-hardware-evidence"><header><h2>' + icon("memory-stick") + 'Memoria fisica</h2></header>' + factList([
                { label: "Instalada", value: bytes(memory.total_bytes) },
                { label: "Slots reportados pelo firmware: totais / usados / livres", value: known(memory.slots_total) + " / " + known(memory.slots_used) + " / " + known(memory.slots_free) },
                { label: "Maximo reportado pelo firmware", value: bytes(memory.maximum_supported_bytes) },
                { label: "Fonte do limite (nao garante compatibilidade)", value: known(memory.maximum_source) },
                { label: "Ultima coleta / tentativa", value: formatDate(memory.collected_at) + " / " + state("memory") }
            ]) + (Array.isArray(memory.modules) ? memory.modules.map(function (module) {
                module = asObject(module);
                return '<div class="endpoint-overview-facts">' + factList([
                    { label: "Modulo / banco", value: known(module.device_locator) + " / " + known(module.bank_label) },
                    { label: "Capacidade / tecnologia", value: bytes(module.capacity_bytes) + " / " + known(module.memory_type) },
                    { label: "Fabricante / Part Number", value: known(module.manufacturer) + " / " + known(module.part_number) },
                    { label: "Serial", value: known(module.serial_number), mono: true },
                    { label: "Speed bruto do Windows (unidade nao normalizada)", value: known(module.speed_reported_value == null ? module.speed_mhz : module.speed_reported_value) },
                    { label: "Clock configurado reportado (nao medido)", value: known(module.configured_clock_mhz == null ? module.configured_speed_mhz : module.configured_clock_mhz) + " MHz" }
                ]) + '</div>';
            }).join("") : '') + '</article>',
            battery: '<article class="panel endpoint-dense-card endpoint-hardware-evidence"><header><h2>' + icon("battery") + 'Bateria</h2></header>' + factList([
                { label: "Presenca", value: battery.present == null ? "Desconhecida" : battery.present ? "Presente" : "Nao presente" },
                { label: "Fabricante / modelo", value: known(battery.manufacturer) + " / " + known(battery.model) },
                { label: "Part Number / serial", value: known(battery.part_number) + " / " + known(battery.serial_number), mono: true },
                { label: "Capacidade original / carga completa", value: known(battery.design_capacity_mwh) + " / " + known(battery.full_charge_capacity_mwh) + " mWh" },
                { label: "Saude / ciclos", value: known(battery.health_percent) + " % / " + known(battery.cycle_count) },
                { label: "Ultima coleta / tentativa", value: formatDate(battery.collected_at) + " / " + state("battery") }
            ]) + '</article>'
        };
    }

    function renderInventory(detail) {
        if (detail.collectionState && !detail.collectionState.inventory) {
            return '<section class="panel endpoint-dense-card">' + emptyState("Inventario ainda nao coletado", "O agente ja comunicou heartbeat, mas a coleta completa de sistema/hardware/rede ainda nao chegou.", "cpu") + "</section>";
        }
        const inv = detail.inventory || {};
        const evidence = renderHardwareEvidence(inv);
        const networkCard = '<article class="panel endpoint-dense-card endpoint-inventory-network-card"><header><h2>' + icon("network") + 'Rede e coleta</h2></header>' + factList([
            { label: "IP principal", value: inv.primaryIp || detail.ip, mono: true },
            { label: "MAC principal", value: inv.primaryMac, mono: true },
            { label: "Gateway", value: inv.defaultGateway, mono: true },
            { label: "DNS", value: (inv.dnsServers || []).join(", "), mono: true },
            { label: "MACs", value: (inv.macs || []).join(", "), mono: true },
            { label: "Último inventário completo", value: formatDate(inv.lastFullInventory) },
            { label: "Última coleta de rede", value: formatDate(inv.networkCollectedAt) },
            { label: "Agente", value: detail.agent && detail.agent.version, mono: true }
        ]) + ((inv.adapters || []).length ? '<div class="endpoint-task-list">' + inv.adapters.map(function (adapter) {
            adapter = asObject(adapter);
            return '<article><span class="severity-badge severity-info">' + escapeHtml(adapter.adapter_type || adapter.type || "NIC") + '</span><div><strong>' + escapeHtml(adapter.name || adapter.description || "Adaptador") + '</strong>' + factList([
                { label: "IPv4 / IPv6", value: (adapter.ipv4_addresses || adapter.ips || []).concat(adapter.ipv6_addresses || []).join(", "), mono: true },
                { label: "MAC / gateway", value: (adapter.mac_address || adapter.mac || "-") + " / " + (adapter.gateway || "-"), mono: true },
                { label: "DNS configurado na interface", value: (adapter.dns_servers || adapter.dns || []).join(", ") || "Desconhecido", mono: true },
                { label: "Estado / velocidade do enlace", value: (adapter.status || "Desconhecido") + " / " + (adapter.link_speed > 0 ? (adapter.link_speed / 1000000) + " Mbps" : "Desconhecida") }
            ]) + '</div></article>';
        }).join("") + '</div>' : '') + '</article>';
        return '<div class="endpoint-inventory-grid">' +
            '<div class="endpoint-inventory-column">' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("monitor") + 'Sistema operacional</h2></header>' + factList([
                { label: "Sistema", value: detail.os },
                { label: "Versao", value: inv.osVersion, mono: true },
                { label: "Build", value: inv.build, mono: true },
                { label: "Arquitetura", value: inv.architecture },
                { label: "Dominio", value: detail.domain },
                { label: "Último usuário informado", value: detail.user || "Não informado" },
                { label: "Tipo", value: inv.machineType },
                { label: "Instalacao", value: formatDate(inv.installDate) },
                { label: "Ultimo boot", value: formatDate(inv.lastBootTime) },
                { label: "Timezone", value: inv.timezone },
                { label: "Locale", value: inv.locale },
                { label: "Uptime Windows no último heartbeat", value: inv.uptime },
                { label: "Heartbeat do uptime", value: formatDate(inv.uptimeObservedAt) }
            ]) + '</article>' + evidence.battery +
            '<section class="panel endpoint-dense-card endpoint-disk-panel"><header><h2>' + icon("hard-drive") + 'Discos</h2></header>' + renderDiskList(detail.disks, false) + "</section>" + evidence.memory + '</div>' +
            '<div class="endpoint-inventory-column">' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("cpu") + 'Hardware</h2></header>' + factList([
                { label: "Fabricante", value: inv.manufacturer },
                { label: "Modelo", value: inv.model },
                { label: "Serial", value: inv.serial, mono: true },
                { label: "CPU", value: inv.cpu },
                { label: "Fabricante CPU", value: inv.cpuManufacturer },
                { label: "Cores fisicos", value: inv.physicalCores },
                { label: "Processadores logicos", value: inv.logicalProcessors },
                { label: "Memoria", value: inv.memoryGb ? inv.memoryGb + " GiB" : "-" },
                { label: "Memoria disponivel na coleta de hardware", value: inv.availableMemoryGb ? inv.availableMemoryGb + " GiB" : "-" },
                { label: "BIOS/UEFI", value: inv.bios },
                { label: "BIOS data", value: formatDate(inv.biosReleaseDate) },
                { label: "Placa-mae", value: inv.motherboard },
                { label: "TPM", value: inv.tpmPresent == null ? "-" : inv.tpmPresent ? (inv.tpmEnabled ? "Presente/ativo" : "Presente/inativo") : "Ausente" },
                { label: "Bateria", value: inv.batteryPresent == null ? "Desconhecida" : inv.batteryPresent ? ("Presente · " + (inv.batteryStatus || "-")) : "Nao presente" }
            ]) + '</article>' + evidence.identification + networkCard + '</div></div>';
    }

    function softwareCounters(items) {
        return [
            { label: "Total", value: items.length },
            { label: "Seguranca", value: items.filter(function (s) { return s.category === "security"; }).length },
            { label: "Acesso remoto", value: items.filter(function (s) { return s.category === "remote"; }).length },
            { label: "Microsoft", value: items.filter(function (s) { return s.category === "microsoft"; }).length },
            { label: "Sensiveis", value: items.filter(function (s) { return ["high", "medium"].indexOf(s.risk) >= 0; }).length }
        ];
    }

    function estimatedSoftwareSize(kilobytes) {
        if (kilobytes === null || kilobytes === undefined || kilobytes === "") return "Não informado";
        const value = Number(kilobytes);
        if (!Number.isFinite(value) || value < 0) return "Não informado";
        if (value === 0) return "0 KB";
        return value >= 1024 ? (value / 1024).toLocaleString("pt-BR", { maximumFractionDigits: 1 }) + " MB" : Math.round(value) + " KB";
    }

    function softwareOperationLabel(operation) {
        return ({install:"Instalação", update:"Atualização", uninstall:"Desinstalação", reconcile:"Reconciliação"})[String(operation || "").toLowerCase()] || operation || "Operação";
    }

    function softwareOperationStatusLabel(entry) {
        if (entry.status_label) return String(entry.status_label);
        const state = String(entry.status || "").toLowerCase();
        return ({queued:"Na fila", sent:"Enviado", running:"Em execução", completed:"Concluído", succeeded:"Concluído",
            failed:"Falhou", canceled:"Cancelado", cancelled:"Cancelado", expired:"Expirado", inconclusive:"Inconclusivo",
            reconciliation_required:"Reconciliação necessária"})[state] || state || "Resultado não informado";
    }

    function softwareOperationReason(operation) {
        const value = asObject(operation);
        if (value.reason_label) return String(value.reason_label);
        const reasons = {
            endpoint_offline: "Endpoint offline ou sem heartbeat recente.",
            endpoint_identity_invalid: "Identidade do endpoint exige revisão.",
            endpoint_job_conflict: "Há outro job ativo neste endpoint.",
            inventory_stale: "O inventário está desatualizado; atualize antes de operar.",
            inventory_item_ambiguous: "Este item não possui identidade única no inventário.",
            agent_capability_unconfirmed: "O agente não confirmou a capability necessária.",
            operation_not_configured: "A operação não está configurada para este item.",
            authorization_required: "Seu perfil não autoriza esta operação.",
            api_unavailable: "O executor por inventário ainda não está conectado nesta tela."
        };
        return reasons[value.reason] || value.reason || "A API não confirmou a disponibilidade desta operação.";
    }

    function softwareSelectionKey(item) {
        const management = asObject(item && item.management);
        const target = management.target || item && item.inventory_item_id;
        if (target) return "target:" + JSON.stringify(target);
        return "facts:" + JSON.stringify([item && item.name, item && item.publisher, item && item.version,
            item && item.architecture, item && item.source, item && item.installedAt, item && item.installLocation]);
    }

    function exactEndpointMachineId(detail) {
        const rawEndpoint = asObject(realEndpointPayload && realEndpointPayload.endpoint);
        return String(rawEndpoint.machine_id || (detail && detail.machineId) || "");
    }

    function installedSoftwareDetails(item, index, detail) {
        const management = asObject(item.management);
        const operations = asObject(management.operations || item.operations);
        const uninstall = asObject(operations.uninstall);
        const update = asObject(operations.update);
        const provider = window.NightOwlInstalledSoftwareOperations;
        const canRequest = Boolean(provider && typeof provider.request === "function" && typeof provider.watch === "function");
        const endpointId = String(root.dataset.endpointId || detail.id || "");
        const endpointName = String(detail.hostname || root.dataset.endpoint || "Endpoint");
        const machineId = String(detail.agent && detail.agent.machineId || "");
        const uninstallReady = uninstall.available === true && canRequest;
        const updatePackageId = update.package_id || update.packageId || "";
        const updateReady = update.available === true && Boolean(updatePackageId);
        const history = Array.isArray(management.history || item.operationHistory) ? (management.history || item.operationHistory) : [];
        const historyMarkup = history.length ? '<ol class="endpoint-installed-software__history">' + history.map(function (entry) {
            entry = asObject(entry);
            const reconciliation = asObject(entry.reconciliation);
            const state = softwareOperationStatusLabel(entry);
            const jobId = entry.job_id || entry.jobId || "";
            const unresolved = entry.reconciliation_required === true || entry.reconciliationRequired === true;
            const completed = entry.success === true || ["completed", "succeeded"].includes(String(entry.status || "").toLowerCase());
            const failed = entry.success === false || ["failed", "expired"].includes(String(entry.status || "").toLowerCase());
            return '<li><div><strong>' + escapeHtml(entry.operation_label || softwareOperationLabel(entry.operation)) + '</strong><span class="software-badge ' + (completed ? 'risk-low' : unresolved || !failed ? 'risk-medium' : 'risk-high') + '">' + escapeHtml(state) + '</span></div>' +
                '<small>' + escapeHtml(formatDate(entry.finished_at || entry.updated_at || entry.created_at)) + (jobId ? ' · Job ' + escapeHtml(jobId) : '') + '</small>' +
                (entry.result_label || entry.error_message || entry.error_code ? '<p>' + escapeHtml(entry.result_label || entry.error_message || entry.error_code) + '</p>' : '') +
                (reconciliation.outcome ? '<p class="endpoint-installed-software__reconciliation">Reconciliação: ' + escapeHtml(reconciliation.outcome_label || reconciliation.outcome) + (reconciliation.created_at ? ' · ' + escapeHtml(formatDate(reconciliation.created_at)) : '') + '</p>' : '') +
                (unresolved && entry.operation_id && provider && typeof provider.reconcile === "function" ? '<button type="button" class="endpoint-installed-software__secondary" data-software-reconcile="' + escapeHtml(entry.operation_id) + '" data-software-index="' + index + '">Reconciliar com inventário atual</button>' : '') + '</li>';
        }).join("") + '</ol>' : '<p class="endpoint-installed-software__muted">Nenhuma operação registrada para este item.</p>';
        const updateLink = updateReady ? '<a class="endpoint-installed-software__action" data-software-library-update href="/software/?tab=operations&amp;endpoint_id=' + encodeURIComponent(endpointId) + '&amp;package_id=' + encodeURIComponent(updatePackageId) + '&amp;operation=update">Atualizar pela biblioteca: ' + escapeHtml(update.package_name || update.packageName || "pacote compatível") + '</a>' : '<button class="endpoint-installed-software__action" type="button" disabled title="' + escapeHtml(softwareOperationReason(update)) + '">Atualizar pela biblioteca</button>';
        const blockedReason = !canRequest ? softwareOperationReason({reason:"api_unavailable"}) : softwareOperationReason(uninstall);
        return '<aside class="endpoint-installed-software__details" aria-label="Detalhes e operações do software selecionado">' +
            '<div class="endpoint-installed-software__detail-heading"><div><span>Software selecionado</span><h3>' + escapeHtml(item.name || "Programa sem nome") + '</h3></div><button type="button" class="endpoint-installed-software__close" data-software-clear aria-label="Fechar detalhes">Fechar</button></div>' +
            '<dl class="endpoint-installed-software__facts"><div><dt>Fabricante</dt><dd>' + escapeHtml(item.publisher || "Não informado") + '</dd></div><div><dt>Versão</dt><dd>' + escapeHtml(item.version || "Sem versão informada") + '</dd></div><div><dt>Tamanho estimado</dt><dd>' + escapeHtml(estimatedSoftwareSize(item.estimatedSizeKb)) + '</dd></div><div><dt>Data de instalação</dt><dd>' + escapeHtml(item.installedAt ? formatDate(item.installedAt) : "Não informada") + '</dd></div><div><dt>Arquitetura</dt><dd>' + escapeHtml(item.architecture || "Não informada") + '</dd></div><div><dt>Origem</dt><dd>' + escapeHtml(item.source || "Não informada") + '</dd></div></dl>' +
            '<section class="endpoint-installed-software__actions"><h4>Operações</h4><div class="endpoint-installed-software__action-row">' +
            '<button type="button" class="endpoint-installed-software__action endpoint-installed-software__action--danger" data-software-operation="uninstall" data-software-index="' + index + '"' + (uninstallReady ? '' : ' disabled title="' + escapeHtml(blockedReason) + '"') + '>Desinstalar deste endpoint</button>' + updateLink + '</div>' +
            '<p class="endpoint-installed-software__muted">' + escapeHtml(uninstallReady ? "A elegibilidade e a identidade serão revalidadas pelo servidor antes do despacho." : blockedReason) + '</p>' +
            '<p data-software-operation-result class="endpoint-installed-software__result" role="status" aria-live="polite"></p></section>' +
            '<section class="endpoint-installed-software__history-section"><h4>Histórico de operações</h4>' + historyMarkup + '</section>' +
            '<small class="endpoint-installed-software__identity">Confirmação vinculada a ' + escapeHtml(endpointName) + ' · UUID ' + escapeHtml(endpointId) + (machineId ? ' · Machine ID ' + escapeHtml(machineId) : '') + '</small></aside>';
    }

    function renderSoftware(detail) {
        if (detail.collectionState && !detail.collectionState.software) {
            return '<section class="panel endpoint-dense-card software-panel">' + emptyState("Inventário de software ainda não coletado", "O painel mostrará os programas após o agente enviar uma coleta completa.", "package") + "</section>";
        }
        const items = detail.software || [];
        const term = softwareSearch.toLowerCase();
        const filtered = items.map(function (item, index) { return { item:item, index:index }; }).filter(function (entry) {
            const item = entry.item;
            const text = [item.name, item.version, item.publisher, item.architecture, item.source].join(" ").toLowerCase();
            if (term && text.indexOf(term) < 0) return false;
            if (softwareCategory !== "all" && item.category !== softwareCategory) return false;
            if (softwareRisk !== "all" && item.risk !== softwareRisk) return false;
            return true;
        });
        const counters = softwareCounters(items);
        selectedSoftwareIndex = selectedSoftwareKey ? items.findIndex(function (item) {
            return softwareSelectionKey(item) === selectedSoftwareKey;
        }) : -1;
        if (selectedSoftwareIndex < 0) selectedSoftwareKey = "";
        const selected = selectedSoftwareIndex >= 0 ? items[selectedSoftwareIndex] : null;
        return '<section class="panel endpoint-dense-card software-panel endpoint-installed-software">' +
            '<div class="panel-header software-header"><div><h2><span class="section-icon">' + icon("package") + '</span>Softwares instalados</h2><p>Inventário real reportado pelo endpoint.</p></div>' +
            '<label class="software-search"><span>Pesquisar programas</span><input data-software-search type="search" value="' + escapeHtml(softwareSearch) + '" placeholder="Nome, fabricante ou versão" autocomplete="off"></label></div>' +
            '<div class="endpoint-inline-metrics">' + counters.map(function (counter) { return '<div><span>' + escapeHtml(counter.label) + '</span><strong>' + counter.value + '</strong></div>'; }).join("") + '</div>' +
            '<div class="software-chip-row" role="group" aria-label="Categorias">' + ["all", "microsoft", "security", "remote", "admin", "other"].map(function (cat) {
                return '<button class="software-chip ' + (softwareCategory === cat ? "active" : "") + '" type="button" data-software-category="' + cat + '">' + escapeHtml(cat === "all" ? "Todos" : cat) + "</button>";
            }).join("") + '</div>' +
            '<div class="software-chip-row" role="group" aria-label="Risco">' + ["all", "low", "medium", "high"].map(function (risk) {
                return '<button class="software-chip ' + (softwareRisk === risk ? "active" : "") + '" type="button" data-software-risk="' + risk + '">' + escapeHtml(risk === "all" ? "Todos os riscos" : risk) + "</button>";
            }).join("") + '</div>' +
            '<div class="endpoint-installed-software__layout">' +
            (filtered.length ? '<div class="endpoint-installed-software__list"><div class="table-wrap software-table-wrap"><table class="endpoint-table software-table"><thead><tr><th>Programa</th><th>Fabricante</th><th>Versão</th><th>Tamanho estimado</th><th>Instalado em</th></tr></thead><tbody>' + filtered.map(function (entry) {
                const software = entry.item;
                const active = selectedSoftwareIndex === entry.index;
                return '<tr class="endpoint-installed-software__row ' + (active ? 'is-selected' : '') + '"><td><button type="button" class="endpoint-installed-software__select" data-select-software="' + entry.index + '" aria-pressed="' + (active ? 'true' : 'false') + '"><strong>' + escapeHtml(software.name || "Programa sem nome") + '</strong></button></td><td>' + escapeHtml(software.publisher || "Não informado") + '</td><td class="mono">' + escapeHtml(software.version || "Sem versão") + '</td><td>' + escapeHtml(estimatedSoftwareSize(software.estimatedSizeKb)) + '</td><td>' + escapeHtml(software.installedAt ? formatDate(software.installedAt) : "Não informada") + '</td></tr>';
            }).join("") + '</tbody></table></div><p class="endpoint-installed-software__count">' + filtered.length + ' de ' + items.length + ' programa(s)</p></div>' : emptyState("Nenhum programa corresponde à pesquisa", "Limpe ou ajuste a pesquisa para consultar este inventário.", "package")) +
            (selected ? installedSoftwareDetails(selected, selectedSoftwareIndex, detail) : '<aside class="endpoint-installed-software__details endpoint-installed-software__details--empty"><i data-lucide="mouse-pointer-click"></i><strong>Selecione um programa</strong><span>Os detalhes e a disponibilidade das operações aparecerão aqui.</span></aside>') +
            '</div></section>';
    }

    function renderSecurity(detail) {
        if (detail.collectionState && !detail.collectionState.security) {
            return '<section class="panel endpoint-dense-card">' + emptyState("Seguranca ainda nao coletada", "Defender, firewall, BitLocker e administradores locais aparecerao apos a coleta de seguranca.", "shield") + "</section>";
        }
        const security = detail.security || {};
        const admins = detail.localAdmins || [];
        const violations = detail.policyViolations || [];
        const securityEvents = (detail.events || []).filter(function (event) { return event.category === "security" || event.eventType.indexOf("security") >= 0 || event.eventType.indexOf("policy") >= 0; });
        return '<div class="endpoint-compact-grid security-grid endpoint-security-layout">' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("shield") + 'Protecao local</h2>' + severityBadge(security.status === "critical" ? "critical" : security.status === "attention" ? "warning" : security.status === "ok" ? "success" : "info", security.status || "unknown") + '</header>' + factList([
                { label: "Antivirus", value: security.antivirus },
                { label: "Estado do Defender", value: security.defenderStatus || "Desconhecido" },
                { label: "Defender ativo", value: security.defenderEnabled == null ? "-" : security.defenderEnabled ? "Sim" : "Nao" },
                { label: "Tempo real", value: security.realtimeEnabled == null ? "-" : security.realtimeEnabled ? "Sim" : "Nao" },
                { label: "Assinatura", value: security.signature, mono: true },
                { label: "Assinatura atualizada", value: formatDate(security.signatureUpdatedAt) },
                { label: "Ultimo quick scan", value: formatDate(security.lastQuickScan) },
                { label: "Ultimo full scan", value: formatDate(security.lastFullScan) },
                { label: "Firewall", value: security.firewall },
                { label: "BitLocker", value: security.bitlocker },
                { label: "RDP", value: security.rdpEnabled == null ? "-" : security.rdpEnabled ? "Habilitado" : "Desabilitado" },
                { label: "UAC", value: security.uacEnabled == null ? "-" : security.uacEnabled ? "Habilitado" : "Desabilitado" }
            ]) + '</article>' +
            '<article class="panel endpoint-dense-card endpoint-security-events"><header><h2>' + icon("history") + 'Ultimos eventos de seguranca</h2></header>' + renderEvents(securityEvents, 5, false) + '</article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("radio-tower") + 'Acesso remoto</h2></header>' + ((security.remoteTools || []).length ? '<div class="endpoint-task-list">' + security.remoteTools.map(function (tool) { return '<article><span class="severity-badge severity-security">Risco</span><div><strong>' + escapeHtml(tool) + '</strong><p>Ferramenta de acesso remoto detectada.</p></div></article>'; }).join("") + '</div>' : emptyState("Sem acesso remoto de risco", "Nenhuma ferramenta sensivel listada.", "check-circle")) + '</article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("users") + 'Administradores locais</h2></header>' + (admins.length ? '<div class="endpoint-task-list">' + admins.map(function (admin) { return '<article><span class="severity-badge severity-info">Admin</span><div><strong class="mono">' + escapeHtml(admin) + '</strong><p>Membro local detectado pelo agente.</p></div></article>'; }).join("") + '</div>' : emptyState("Sem administradores coletados", "A coleta ainda nao retornou membros locais.", "users")) + '</article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("shield-alert") + 'Politicas violadas</h2></header>' + (violations.length ? '<div class="endpoint-task-list">' + violations.map(function (item) { return '<article><span class="severity-badge severity-' + escapeHtml(item.severity) + '">' + escapeHtml(item.severity) + '</span><div><strong>' + escapeHtml(item.policy) + '</strong><p>' + escapeHtml(item.item) + '</p></div></article>'; }).join("") + '</div>' : emptyState("Sem violacoes de politica", "Nada pendente para este endpoint.", "check-circle")) + '</article>' +
            '<article class="panel endpoint-dense-card endpoint-security-products"><header><h2>' + icon("shield-check") + 'Produtos AV detectados</h2></header>' + ((security.antivirusProducts || []).length ? '<div class="endpoint-task-list">' + security.antivirusProducts.map(function (item) { item = asObject(item); return '<article><span class="severity-badge severity-info">AV</span><div><strong>' + escapeHtml(item.name || "Antivirus") + '</strong><p class="mono">' + escapeHtml(item.product_state || item.instance_guid || "-") + '</p></div></article>'; }).join("") + '</div>' : emptyState("Nenhum AV via SecurityCenter2", "Servidores podem nao expor essa classe WMI.", "shield")) + '</article></div>';
    }

    function renderPatches(detail) {
        if (detail.collectionState && !detail.collectionState.patches) {
            return '<section class="panel endpoint-dense-card">' + emptyState("Patches ainda nao coletados", "A rotina de Windows Update ainda nao enviou status para este endpoint.", "badge-check") + "</section>";
        }
        const patches = detail.patches || {};
        const pending = patches.pending || [];
        const history = patches.history || [];
        return '<div class="endpoint-compact-grid security-grid">' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("badge-check") + 'Compliance</h2><span class="endpoint-health-pill ' + healthClass(patches.compliance) + '">' + escapeHtml(patches.compliance || 0) + '%</span></header>' +
            '<div class="endpoint-score-block"><strong>' + escapeHtml(patches.compliance || 0) + '</strong><span>%</span></div><div class="health-bar"><span class="health-fill ' + healthClass(patches.compliance) + '" style="width:' + escapeHtml(patches.compliance || 0) + '%"></span></div>' +
            factList([{ label: "Ultima verificacao", value: formatDate(patches.lastScan) }, { label: "Ultima instalacao", value: formatDate(patches.lastInstall) }, { label: "Pendentes", value: patches.criticalPending }, { label: "Hotfixes instalados", value: patches.installedHotfixCount }, { label: "Build Windows", value: patches.windowsBuild, mono: true }, { label: "Reboot pendente", value: patches.rebootPending == null ? "Indeterminado" : patches.rebootPending ? "Sim" : "Não" }, { label: "Motivos reboot", value: (patches.rebootReasons || []).join(", ") || "-" }]) +
            '<div class="endpoint-remote-actions-grid">' +
                nativeActionButton(detail, "windows_update_scan", "Verificar atualizações", "search-check") +
                nativeActionButton(detail, "windows_update_install", "Instalar atualizações autorizadas", "download-cloud", "data-windows-update-open") +
            '</div></article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("download") + 'Patches pendentes</h2></header>' + (pending.length ? '<div class="endpoint-task-list">' + pending.map(function (patch) { return '<article><span class="severity-badge severity-' + escapeHtml(patch.severity || "info") + '">' + escapeHtml(patch.kb || "KB") + '</span><div><strong>' + escapeHtml(patch.title) + '</strong><p>' + escapeHtml(labels[patch.severity] || patch.severity || "Info") + '</p></div></article>'; }).join("") + '</div>' : emptyState("Sem patches pendentes", "A coleta read-only nao retornou atualizacoes pendentes.", "check-circle")) + '</article>' +
            '<article class="panel endpoint-dense-card endpoint-span-2"><header><h2>' + icon("history") + 'Historico recente</h2></header>' + (history.length ? '<div class="endpoint-task-list">' + history.map(function (item) { return '<article><span class="agent-version-pill agent-current">' + escapeHtml(item.status || "ok") + '</span><div><strong>' + escapeHtml(item.title) + '</strong><p>' + escapeHtml(item.when || "-") + '</p></div></article>'; }).join("") + '</div>' : emptyState("Sem historico de patches", "Nenhuma execucao registrada.", "history")) + '</article></div>';
    }

    function renderActivity(detail) {
        const categories = ["all", "agent", "inventory", "alerts", "jobs", "security", "system"];
        return '<section class="panel endpoint-dense-card"><header><h2>' + icon("history") + 'Timeline do endpoint</h2><a href="/events/?q=' + encodeURIComponent(detail.hostname) + '">Ver todos os eventos deste endpoint</a></header>' +
            '<div class="software-chip-row">' + categories.map(function (cat) { return '<button type="button" class="software-chip ' + (activityCategory === cat ? "active" : "") + '" data-activity-category="' + cat + '">' + escapeHtml(cat === "all" ? "Todos" : cat) + "</button>"; }).join("") + '</div>' +
            renderEvents(detail.events, 30, true) + "</section>";
    }

    function renderTaskCategory(title, iconName, buttons, options) {
        options = options || {};
        if (!buttons.length) return "";
        return '<section class="endpoint-action-category' + (options.danger ? ' endpoint-actions-danger' : '') + '" data-action-category="' + escapeHtml(options.id || '') + '">' +
            '<h3 class="endpoint-category-heading">' + icon(iconName) + escapeHtml(title) + '</h3>' +
            '<div class="endpoint-action-grid" data-action-grid="' + escapeHtml(options.grid || 'default') + '">' + buttons.join("") + '</div></section>';
    }

    const endpointPolicyStatusLabels = {
        active: "Ativa", paused: "Pausada", cancelled: "Cancelada", finished: "Finalizada",
        pending: "Pendente", enqueued: "Enfileirado", queued: "Em fila", sent: "Entregue ao agente",
        running: "Executando", completed: "Concluída", failed: "Falhou", expired: "Expirada",
        skipped: "Ignorada", blocked: "Bloqueada", cancelled_job: "Cancelada"
    };
    const endpointPolicyScheduleLabels = {
        once: 'Execução única', daily: 'Recorrente · diária', weekly: 'Recorrente · semanal',
        monthly: 'Recorrente · mensal', interval: 'Recorrente · intervalo'
    };
    const endpointPolicyReasonLabels = {
        permission_required: "Seu usuário não tem permissão para executar esta política.",
        policy_not_active: "A política precisa estar ativa.",
        endpoint_identity_unavailable: "A identidade deste endpoint exige revisão.",
        endpoint_identity_changed: "A identidade do endpoint mudou desde a atribuição.",
        jobs_v2_capability_unconfirmed: "O agente não confirmou a capacidade de jobs v2.",
        endpoint_offline: "O endpoint está offline e a política não permite aguardar a reconexão.",
        overlap_blocked: "Já existe um job ativo neste endpoint.",
        endpoint_not_assigned: "Esta política não está atribuída a este endpoint."
    };

    function renderEndpointPolicyHistory(history) {
        if (!history || !history.length) return '<p class="endpoint-policy-history-empty">Histórico ainda não disponível para este endpoint.</p>';
        return '<ul class="endpoint-policy-history">' + history.map(function (row) {
            const status = endpointPolicyStatusLabels[row.status] || row.status || "Desconhecido";
            const reason = row.reason ? '<small>' + escapeHtml(row.reason) + '</small>' : '';
            return '<li><span class="agent-version-pill">' + escapeHtml(status) + '</span><time datetime="' + escapeHtml(row.scheduled_for || row.created_at || '') + '">' + escapeHtml(formatDate(row.scheduled_for || row.created_at)) + '</time>' + reason + '</li>';
        }).join('') + '</ul>';
    }

    function renderEndpointPolicies(payload) {
        const host = root.querySelector('[data-endpoint-automation-policies]');
        const schedulerNote = root.querySelector('[data-endpoint-policy-scheduler]');
        if (!host) return;
        if (schedulerNote) schedulerNote.hidden = !!payload.scheduler_enabled;
        if (!Array.isArray(payload.policies) || payload.policies.length === 0) {
            host.innerHTML = '<div class="endpoint-empty-state"><strong>Nenhuma política atribuída</strong><p>Este endpoint não aparece como alvo nas políticas cadastradas.</p></div>';
            return;
        }
        const endpoint = payload.endpoint || {};
        host.innerHTML = '<div class="endpoint-policy-list">' + payload.policies.map(function (policy) {
            const state = endpointPolicyStatusLabels[policy.state] || policy.state || "Desconhecido";
            const scheduleKind = policy.schedule && policy.schedule.kind;
            const scheduleLabel = endpointPolicyScheduleLabels[scheduleKind] || "Agendamento não informado";
            const latest = policy.history && policy.history.length ? policy.history[0] : null;
            const blockedReason = policy.run_block_reason ? (endpointPolicyReasonLabels[policy.run_block_reason] || "Execução indisponível: " + policy.run_block_reason) : '';
            const latestBlock = policy.last_error ? '<p class="endpoint-policy-reason"><strong>Último erro da política:</strong> ' + escapeHtml(policy.last_error) + '</p>' : '';
            const runButton = '<button type="button" class="endpoint-quick-action-button" data-endpoint-policy-run="' + escapeHtml(policy.id) + '" data-policy-revision="' + escapeHtml(policy.revision) + '"' + (policy.can_run_now ? '' : ' disabled') + '>Executar agora neste endpoint</button>';
            return '<article class="endpoint-policy-card" data-endpoint-policy-id="' + escapeHtml(policy.id) + '">' +
                '<header><div><h3>' + escapeHtml(policy.name) + '</h3><span class="agent-version-pill">' + escapeHtml(policy.job_type) + '</span> <span class="agent-version-pill">' + escapeHtml(state) + '</span></div><a href="/jobs/?tab=automations">Abrir política</a></header>' +
                '<dl class="endpoint-policy-facts"><div><dt>Execução</dt><dd>' + escapeHtml(scheduleLabel) + '</dd></div><div><dt>Próxima execução</dt><dd>' + escapeHtml(policy.next_due_at ? formatDate(policy.next_due_at) : "Sem próxima execução") + '</dd></div><div><dt>Último resultado neste endpoint</dt><dd>' + escapeHtml(latest ? (endpointPolicyStatusLabels[latest.status] || latest.status || "Desconhecido") : "Sem histórico") + '</dd></div>' +
                (latest && latest.reason ? '<div><dt>Motivo do último resultado</dt><dd>' + escapeHtml(latest.reason) + '</dd></div>' : '') + '</dl>' +
                renderEndpointPolicyHistory(policy.history) + latestBlock +
                (blockedReason ? '<p class="endpoint-policy-reason" role="note">' + escapeHtml(blockedReason) + '</p>' : '') +
                '<footer>' + runButton + '<small>Destino confirmado: ' + escapeHtml(endpoint.hostname || root.dataset.endpoint || 'endpoint') + ' · ' + escapeHtml(endpoint.id || root.dataset.endpointId || '') + '</small></footer></article>';
        }).join('') + '</div>';
        if (window.lucide && typeof window.lucide.createIcons === 'function') window.lucide.createIcons();
    }

    function loadEndpointAutomationPolicies(force) {
        const id = root.dataset.endpointId || '';
        const host = root.querySelector('[data-endpoint-automation-policies]');
        if (!id || !host || endpointPoliciesLoading || (endpointPoliciesLoaded && !force)) return Promise.resolve();
        endpointPoliciesLoading = true;
        const request = ++endpointPoliciesRequest;
        return fetch('/api/endpoints/' + encodeURIComponent(id) + '/automation-policies/', {
            method: 'GET', credentials: 'same-origin', cache: 'no-store',
            headers: {'Accept': 'application/json', 'Cache-Control': 'no-cache'}
        }).then(function (response) {
            return response.json().then(function (body) {
                if (!response.ok) {
                    const error = new Error(body.error || 'policy_list_failed');
                    error.status = response.status;
                    throw error;
                }
                return body;
            });
        }).then(function (payload) {
            if (request !== endpointPoliciesRequest) return;
            endpointPoliciesLoaded = true;
            renderEndpointPolicies(payload);
        }).catch(function (error) {
            if (request !== endpointPoliciesRequest) return;
            endpointPoliciesLoaded = false;
            const message = error.status === 403 ? 'Você não tem permissão para consultar políticas atribuídas.' : error.status === 404 ? 'Endpoint não encontrado.' : 'Não foi possível carregar as políticas deste endpoint.';
            host.innerHTML = '<div class="endpoint-empty-state"><strong>' + escapeHtml(message) + '</strong><p>Os dados não foram presumidos nem substituídos por exemplos.</p></div>';
        }).finally(function () {
            if (request === endpointPoliciesRequest) endpointPoliciesLoading = false;
        });
    }

    function runEndpointPolicy(policyId, button) {
        const policy = (root.querySelector('[data-endpoint-policy-id="' + CSS.escape(policyId) + '"] h3') || {}).textContent || 'Política selecionada';
        const hostname = endpointDetail && endpointDetail.hostname || root.dataset.endpoint || 'endpoint';
        const endpointId = root.dataset.endpointId || '';
        const revision = Number(button.dataset.policyRevision);
        if (!endpointId || !Number.isInteger(revision) || !window.crypto || !window.crypto.randomUUID) {
            showToast('Não foi possível iniciar a execução autorizada desta política.');
            return;
        }
        if (!window.confirm('Executar a política "' + policy + '" somente no endpoint "' + hostname + '" (' + endpointId + ')? Esta ação criará uma ocorrência direcionada apenas a este computador.')) return;
        button.disabled = true;
        fetch('/api/endpoints/' + encodeURIComponent(endpointId) + '/automation-policies/' + encodeURIComponent(policyId) + '/run/', {
            method: 'POST', credentials: 'same-origin', headers: {
                'Content-Type': 'application/json', 'Accept': 'application/json',
                'X-CSRFToken': getCookie('csrftoken')
            }, body: JSON.stringify({revision: revision, request_id: window.crypto.randomUUID()})
        }).then(function (response) {
            return response.json().then(function (body) {
                if (!response.ok) throw new Error(body.error || 'policy_run_failed');
                return body;
            });
        }).then(function (body) {
            const occurrence = body.occurrence || {};
            showToast('Ocorrência ' + (endpointPolicyStatusLabels[occurrence.status] || occurrence.status || 'registrada') + ' somente para ' + hostname + '.');
            endpointPoliciesLoaded = false;
            return loadEndpointAutomationPolicies(true);
        }).then(function () {
            schedulePolling();
            return reloadEndpoint(false);
        }).catch(function (error) {
            showToast('Não foi possível executar a política neste endpoint: ' + (error.message || 'falha'));
            endpointPoliciesLoaded = false;
            loadEndpointAutomationPolicies(true);
        }).finally(function () {
            button.disabled = false;
        });
    }

    function renderTasks(detail) {
        const lifecycleButtons = agentLifecycleActionButtons(detail);
        const agentManagementButtons = agentManagementActionButtons(detail);
        const actions = Object.values(detail.nativeActions || {}).filter(function (item) {
            return item && item.display_in_quick_actions;
        });
        const diagnosticButtons = actions.filter(function (item) {
            return item.category !== 'operations' && item.id !== 'windows_restart';
        }).map(function (item) {
            const available = asObject(item.availability);
            const button = actionButton(item.id, item.name, item.icon);
            if (available.enabled) return button;
            return button.replace('<button ', '<button disabled title="' + escapeHtml(available.reason || 'Ação indisponível') + '" ');
        });
        const operationalButtons = actions.filter(function (item) {
            return item.category === 'operations';
        }).map(function (item) {
            const available = asObject(item.availability);
            const reason = available.reason || 'Ação indisponível para este operador ou endpoint';
            return '<div class="endpoint-action-availability"><button type="button" class="endpoint-quick-action-button" data-endpoint-action="' + escapeHtml(item.id) + '"' + (available.enabled ? '' : ' disabled title="' + escapeHtml(reason) + '"') + '><i data-lucide="' + escapeHtml(item.icon || 'circle') + '"></i><span>' + escapeHtml(item.name) + '</span></button>' + (available.enabled ? '' : '<small>' + escapeHtml(reason) + '</small>') + '</div>';
        });
        const restartButtons = actions.filter(function (item) {
            return item.id === 'windows_restart';
        }).map(function (item) {
            const available = asObject(item.availability);
            const reason = available.reason || 'Ação indisponível para este operador ou endpoint';
            return '<div class="endpoint-action-availability"><button type="button" class="endpoint-quick-action-button" data-endpoint-action="' + escapeHtml(item.id) + '"' + (available.enabled ? '' : ' disabled title="' + escapeHtml(reason) + '"') + '><i data-lucide="' + escapeHtml(item.icon || 'power') + '"></i><span>' + escapeHtml(item.name) + '</span></button>' + (available.enabled ? '' : '<small>' + escapeHtml(reason) + '</small>') + '</div>';
        });
        return {
            core: renderTaskCategory("Diagnósticos", "stethoscope", diagnosticButtons, {id:"diagnostics",grid:"four"}) +
                renderTaskCategory("Operações", "settings-2", operationalButtons, {id:"operations",grid:"three"}),
            maintenance: renderTaskCategory("Manutenção", "wrench", agentManagementButtons, {id:"maintenance",grid:"four"}),
            critical: renderTaskCategory("Ações críticas", "shield-alert", lifecycleButtons.concat(restartButtons), {id:"critical",grid:"three",danger:true})
        };
    }

    function renderDiagnostics(detail) {
        const diagnostic = asObject(detail.agentDiagnostic);
        if (!diagnostic.visible) {
            return '<section class="panel endpoint-dense-card">' + emptyState("Diagnostico restrito", "Somente tecnicos autorizados podem ver estado operacional detalhado do agente.", "lock") + "</section>";
        }
        const summary = asObject(diagnostic.summary);
        const lastError = asObject(diagnostic.last_error);
        const updater = asObject(diagnostic.updater);
        const queue = asObject(diagnostic.queue);
        const indicator = diagnostic.indicator || "unknown";
        const uptime = summary.agent_uptime_seconds == null ? "Não informado" : summary.agent_uptime_seconds === 0 ? "0s" : formatDuration(summary.agent_uptime_seconds * 1000);
        return '<div class="endpoint-compact-grid security-grid endpoint-diagnostics-grid">' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("stethoscope") + 'Resumo operacional</h2>' + severityBadge(indicator === "critical" || indicator === "offline" ? "critical" : indicator === "attention" || indicator === "unknown" ? "warning" : "success", indicator) + '</header>' +
            factList([
                { label: "Versao instalada", value: summary.installed_version || "-" },
                { label: "Versao disponivel", value: summary.available_version || "-" },
                { label: "Último heartbeat aceito", value: formatDate(summary.last_heartbeat_at) },
                { label: "Última comunicação", value: formatDate(summary.last_communication_at) },
                { label: "Último diagnóstico", value: formatDate(summary.diagnostic_reported_at) },
                { label: "Ultimo inventario", value: formatDate(summary.last_inventory_at) },
                { label: "Serviço reportado", value: summary.service_status || "Não informado" },
                { label: "Uptime agente", value: uptime },
                { label: "Jobs ativos", value: summary.running_job_count == null ? "-" : summary.running_job_count },
                { label: "Resultados pendentes", value: summary.pending_result_count == null ? "-" : summary.pending_result_count },
                { label: "Último usuário informado", value: summary.current_user || "Não informado" },
                { label: "IP atual", value: summary.current_ip || "-", mono: true }
            ]) + '</article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("alert-triangle") + 'Ultimo erro</h2></header>' +
            factList([
                { label: "Componente", value: lastError.component || "-" },
                { label: "Codigo", value: lastError.code || "-", mono: true },
                { label: "Data", value: formatDate(lastError.at) },
                { label: "Mensagem", value: lastError.message || "-", className: "endpoint-fact-wide" }
            ]) + '</article>' +
            '<article class="panel endpoint-dense-card endpoint-span-2"><header><h2>' + icon("download-cloud") + 'Updater e rollback</h2></header>' +
            factList([
                { label: "Update ID", value: updater.update_id || "-", mono: true },
                { label: "Job ID", value: updater.job_id || "-", mono: true },
                { label: "Versao anterior", value: updater.from_version || "-" },
                { label: "Versao alvo", value: updater.target_version || "-" },
                { label: "Etapa", value: updater.current_stage || "-", mono: true },
                { label: "Resultado", value: updater.status || "-" },
                { label: "Health check", value: updater.health_check_confirmed ? "Confirmado" : "Pendente/nao informado" },
                { label: "Rollback", value: (updater.rollback_status || "-") + " / tentativa " + (updater.rollback_attempt == null ? "não informada" : updater.rollback_attempt) },
                { label: "Erro original", value: [updater.error_code, updater.error_message].filter(Boolean).join(" - ") || "-", className: "endpoint-fact-wide" },
                { label: "Erro rollback", value: [updater.rollback_error_code, updater.rollback_error_message].filter(Boolean).join(" - ") || "-", className: "endpoint-fact-wide" },
                { label: "Package URL", value: updater.package_url || "-", mono: true, className: "endpoint-fact-wide" }
            ]) + '</article>' +
            '<article class="panel endpoint-dense-card"><header><h2>' + icon("database") + 'Fila de resultados</h2></header>' +
            factList([
                { label: "Pendentes", value: queue.pending_count == null ? "-" : queue.pending_count },
                { label: "Mais antigo", value: formatDate(queue.oldest_pending_at) },
                { label: "Em retry", value: queue.retrying_count == null ? "-" : queue.retrying_count },
                { label: "Quarentena", value: queue.quarantined_count == null ? "-" : queue.quarantined_count },
                { label: "Fila cheia", value: queue.queue_full == null ? "Não informado" : queue.queue_full ? "Sim" : "Não" },
                { label: "Ultimo erro envio", value: queue.last_send_error || "-", className: "endpoint-fact-wide" }
            ]) + '</article>' +
        '</div>';
    }

    function panel(name) {
        return root.querySelector('[data-endpoint-tab-panel="' + name + '"]');
    }

    function renderTaskPanel(detail) {
        const target = panel("tasks");
        if (!target) return;
        const slots = renderTasks(detail);
        const core = target.querySelector("[data-endpoint-actions-core]");
        const maintenance = target.querySelector("[data-endpoint-actions-maintenance]");
        const critical = target.querySelector("[data-endpoint-actions-critical]");
        const signature = JSON.stringify({
            operationalActions: detail.operationalActions || {},
            nativeActions: detail.nativeActions || {},
            lifecycleStatus: detail.agent && detail.agent.lifecycleStatus,
            uninstallRequest: detail.uninstallRequest || null
        });
        if (core && core.dataset.actionSignature !== signature) {
            core.innerHTML = slots.core;
            if (maintenance) maintenance.innerHTML = slots.maintenance;
            if (critical) critical.innerHTML = slots.critical;
            core.dataset.actionSignature = signature;
        }
        const scroll = target.querySelector("[data-endpoint-jobs-scroll]");
        const content = target.querySelector("[data-endpoint-jobs-content]");
        if (content) {
            const scrollTop = scroll ? scroll.scrollTop : 0;
            content.innerHTML = renderJobs(detail.jobs, 80, detail.terminal_sessions);
            if (scroll) scroll.scrollTop = scrollTop;
        }
    }

    function renderActivePanel() {
        if (!endpointDetail) return;
        renderOverviewSlots(endpointDetail);
        const monitoring = panel("monitoring");
        if (monitoring && window.NightOwlMonitoring) {
            const live = monitoring.querySelector('.endpoint-live');
            if (live) live.remove();
            monitoring.innerHTML = window.NightOwlMonitoring.render(realEndpointPayload && realEndpointPayload.monitoring);
            if (live) monitoring.querySelector('[data-live-placement]').appendChild(live);
        }
        const renderers = {
            inventory: renderInventory,
            software: renderSoftware,
            security: renderSecurity,
            patches: renderPatches,
            activity: renderActivity,
            diagnostics: renderDiagnostics
        };
        Object.keys(renderers).forEach(function (name) {
            const target = panel(name);
            if (target) {
                // The printer inventory section is server-rendered for its
                // permission and persisted-snapshot context. Keep the live
                // controller node while refreshing the rest of this panel.
                const printerInventory = name === "inventory" ? target.querySelector("[data-printer-inventory]") : null;
                target.innerHTML = renderers[name](endpointDetail);
                if (printerInventory) target.appendChild(printerInventory);
            }
        });
        renderTaskPanel(endpointDetail);
        if (window.lucide && typeof window.lucide.createIcons === "function") {
            window.lucide.createIcons();
        }
    }

    function activateTab(name) {
        activeTab = name || activeTab;
        root.querySelectorAll("[data-endpoint-tab]").forEach(function (button) {
            button.classList.toggle("is-active", button.dataset.endpointTab === activeTab);
        });
        root.querySelectorAll("[data-endpoint-tab-panel]").forEach(function (target) {
            const active = target.dataset.endpointTabPanel === activeTab;
            target.hidden = !active;
            target.classList.toggle("is-active", active);
        });
        if (window.lucide && typeof window.lucide.createIcons === "function") {
            window.lucide.createIcons();
        }
        if (activeTab === 'tasks') {
            loadEndpointAutomationPolicies(true);
            loadRestartHistory();
        }
    }

    function loadRestartHistory() {
        const list = root.querySelector('[data-restart-history-list]');
        if (!list) return Promise.resolve();
        const endpointId = root.dataset.endpointId || '';
        if (!endpointId) return Promise.resolve();
        list.replaceChildren(Object.assign(document.createElement('li'), {textContent:'Carregando histórico…'}));
        return fetch('/api/agent/restart-management/' + encodeURIComponent(endpointId) + '/', {
            credentials:'same-origin', headers:{'Accept':'application/json','Cache-Control':'no-cache'}, cache:'no-store'
        }).then(async response => {
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'restart_history_unavailable');
            list.replaceChildren();
            const intents = Array.isArray(data.intents) ? data.intents : [];
            if (!intents.length) {
                list.append(Object.assign(document.createElement('li'), {textContent:'Nenhuma solicitação de reinicialização registrada.'}));
                return;
            }
            intents.forEach(intent => {
                const item = document.createElement('li');
                item.className = 'endpoint-restart-history__item';
                const heading = document.createElement('h3');
                heading.textContent = (intent.status || 'estado desconhecido') + ' · ' + (intent.mode || 'modalidade não informada');
                const reason = document.createElement('p');
                reason.textContent = intent.status_reason || intent.reason || '';
                const expiry = document.createElement('small');
                expiry.textContent = intent.expires_at ? 'Prazo: ' + new Date(intent.expires_at).toLocaleString() : '';
                item.append(heading, reason, expiry);
                const attempts = Array.isArray(intent.attempts) ? intent.attempts : [];
                if (attempts.length) {
                    const details = document.createElement('details');
                    const summary = document.createElement('summary');
                    summary.textContent = 'Tentativas (' + attempts.length + ')';
                    const rows = document.createElement('ol');
                    attempts.forEach(attempt => {
                        const row = document.createElement('li');
                        const when = attempt.completed_at || attempt.created_at;
                        row.textContent = '#' + attempt.sequence + ' · ' + attempt.phase + ' · ' + attempt.outcome
                            + (when ? ' · ' + new Date(when).toLocaleString() : '')
                            + ' · job ' + String(attempt.job_id || '').slice(0, 8);
                        rows.append(row);
                    });
                    details.append(summary, rows);
                    item.append(details);
                }
                if ((intent.status === 'pending_approval' && data.can_approve) ||
                    (['pending_approval','queued','notified','deferred','waiting_window','approved'].includes(intent.status) && data.can_cancel)) {
                    const form = document.createElement('form');
                    form.className = 'endpoint-restart-history__controls';
                    const input = document.createElement('textarea');
                    input.required = true;
                    input.minLength = 5;
                    input.maxLength = 500;
                    input.rows = 2;
                    input.placeholder = 'Motivo obrigatório';
                    input.setAttribute('aria-label','Motivo da decisão');
                    form.append(input);
                    if (intent.status === 'pending_approval' && data.can_approve) {
                        const approve = document.createElement('button');
                        approve.type = 'button'; approve.textContent = 'Aprovar';
                        approve.addEventListener('click', () => submitRestartDecision(form, intent.intent_id, 'approve'));
                        form.append(approve);
                    }
                    if (data.can_cancel && ['pending_approval','queued','notified','deferred','waiting_window','approved'].includes(intent.status)) {
                        const cancel = document.createElement('button');
                        cancel.type = 'button'; cancel.textContent = 'Cancelar solicitação';
                        cancel.addEventListener('click', () => submitRestartDecision(form, intent.intent_id, 'cancel'));
                        form.append(cancel);
                    }
                    item.append(form);
                }
                list.append(item);
            });
        }).catch(error => {
            list.replaceChildren(Object.assign(document.createElement('li'), {
                textContent: error.message === 'restart_forbidden' ? 'Histórico indisponível para este operador.' : 'Não foi possível carregar o histórico.'
            }));
        });
    }

    function submitRestartDecision(form, intentId, action) {
        if (!form.reportValidity()) return;
        const reason = form.querySelector('textarea').value.trim();
        const label = action === 'approve' ? 'aprovar esta solicitação' : 'cancelar esta solicitação';
        if (!window.confirm('Confirma ' + label + ' de reinicialização?')) return;
        const endpoint = action === 'approve' ? '/approve/' : '/cancel/';
        fetch('/api/agent/restart-management/intents/' + encodeURIComponent(intentId) + endpoint, {
            method:'POST', credentials:'same-origin',
            headers:{'Content-Type':'application/json','X-CSRFToken':getCookie('csrftoken'),'Accept':'application/json'},
            body:JSON.stringify({reason})
        }).then(async response => {
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'restart_decision_failed');
            showToast(action === 'approve' ? 'Aprovação registrada e auditada.' : 'Solicitação cancelada e auditada.');
            return loadRestartHistory();
        }).catch(error => showToast('Não foi possível concluir: ' + error.message));
    }

    const restartHistoryRefresh = root.querySelector('[data-restart-history-refresh]');
    if (restartHistoryRefresh) restartHistoryRefresh.addEventListener('click', loadRestartHistory);

    function fetchRealEndpointPayload() {
        const id = root.dataset.endpointId || "";
        if (!id) return Promise.resolve(realEndpointPayload);
        return fetch("/api/endpoints/" + encodeURIComponent(id) + "/?_=" + encodeURIComponent(Date.now()), {
            headers: {
                "Accept": "application/json",
                "Cache-Control": "no-cache"
            },
            cache: "no-store",
            credentials: "same-origin"
        }).then(function (response) {
            if (response.status === 404 && endpointDetail && endpointDetail.uninstallRequest &&
                    endpointDetail.uninstallRequest.mode === "purge") {
                return fetch("/api/endpoints/" + encodeURIComponent(id) + "/remove-status/", {
                    headers: {Accept: "application/json"}, cache: "no-store", credentials: "same-origin"
                }).then(function (statusResponse) {
                    if (!statusResponse.ok) throw new Error("endpoint_fetch_failed");
                    return statusResponse.json();
                }).then(function (result) {
                    if (result.outcome === "removed") window.location.assign("/endpoints/");
                    throw new Error("endpoint_fetch_failed");
                });
            }
            if (!response.ok) throw new Error("endpoint_fetch_failed");
            return response.json();
        }).then(function (payload) {
            realEndpointPayload = payload;
            return payload;
        });
    }

    function reloadEndpoint(skipFetch) {
        const fetchPromise = skipFetch ? Promise.resolve(realEndpointPayload) : fetchRealEndpointPayload().catch(function () {
            return realEndpointPayload;
        });
        return fetchPromise.then(function () {
            const detail = normalizeRealEndpointPayload(realEndpointPayload);
            if (!detail) {
                root.querySelectorAll("[data-dynamic-endpoint-panel]").forEach(function (target) {
                    target.innerHTML = emptyState("Dados do endpoint indisponíveis", "Não foi possível carregar uma resposta válida da API do NightOwl.", "monitor-x");
                });
                setSourceBadge("Indisponível");
                return null;
            }
            endpointDetail = detail;
            setSourceBadge("Dados reais");
            renderActivePanel();
            activateTab(activeTab);
            return detail;
        });
    }

    function schedulePolling() {
        pollingUntil = Date.now() + 90000;
        if (reloadTimer) return;
        reloadTimer = window.setInterval(function () {
            if (Date.now() > pollingUntil) {
                window.clearInterval(reloadTimer);
                reloadTimer = null;
                return;
            }
            const now = Date.now();
            if (document.hidden && now - lastPollingAt < 15000) {
                return;
            }
            lastPollingAt = now;
            reloadEndpoint(false).then(function (detail) {
                if (activeTab === 'tasks') loadEndpointAutomationPolicies(true);
                const running = !!(detail && detail.activeJob) || (detail && (detail.jobs || []).some(function (job) {
                    return ["queued", "pending", "sent", "dispatched", "waiting_agent", "running"].indexOf(job.status) >= 0;
                }));
                if (!running && reloadTimer) {
                    showToast("Dados do endpoint atualizados.");
                    window.clearInterval(reloadTimer);
                    reloadTimer = null;
                }
            }).catch(function () {
                showToast("Falha temporaria ao atualizar lista de jobs.");
            });
        }, 3500);
    }

    root.addEventListener('nightowl:approved-script-queued', function () {
        schedulePolling();
        reloadEndpoint(false);
    });

    function openNativeActionForm(action, availability) {
        if (!window.NightOwlNativeActionForm) {
            showToast('Formulário de ação indisponível. Atualize a página.');
            return;
        }
        const schema = JSON.parse(JSON.stringify(action.parameter_schema || {type:'object',properties:{}}));
        if (availability && Array.isArray(availability.services) && schema.properties.service_name) {
            schema.properties.service_name = {type:'enum',title:schema.properties.service_name.title || 'Serviço autorizado',
                choices:availability.services};
            schema.required = Array.from(new Set([...(schema.required || []),'service_name']));
        }
        const dialog = document.createElement('dialog');
        dialog.className = 'endpoint-native-action-dialog';
        dialog.setAttribute('aria-labelledby','endpoint-native-action-title');
        const title = document.createElement('h2');
        title.id = 'endpoint-native-action-title';
        title.textContent = action.name;
        const description = document.createElement('p');
        description.textContent = action.description || '';
        const form = document.createElement('form');
        form.method = 'dialog';
        const fields = document.createElement('div');
        fields.className = 'endpoint-native-action-fields';
        window.NightOwlNativeActionForm.render(fields,schema,{});
        form.append(fields);
        const footer = document.createElement('div');
        footer.className = 'endpoint-native-action-footer';
        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.textContent = 'Cancelar';
        const submit = document.createElement('button');
        submit.type = 'submit';
        submit.textContent = action.confirmation_required ? 'Confirmar ação' : 'Continuar';
        footer.append(cancel,submit);
        form.append(footer);
        dialog.append(title,description,form);
        document.body.append(dialog);
        const close = () => { if (dialog.open) dialog.close(); dialog.remove(); };
        cancel.addEventListener('click',close);
        dialog.addEventListener('cancel',event=>{event.preventDefault();close();});
        form.addEventListener('submit',event=>{
            event.preventDefault();
            if (!form.reportValidity()) return;
            const parameters = window.NightOwlNativeActionForm.read(fields,schema);
            submit.disabled = true;
            if (action.category === 'operations' || action.id === 'windows_restart') {
                const requestBody = {action_id:action.id,action_version:action.version,parameters:parameters};
                if (action.id === 'windows_restart') requestBody.request_id = window.crypto.randomUUID();
                fetch('/api/agent/operational-actions/' + encodeURIComponent(root.dataset.endpointId) + '/', {
                    method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json',
                        'X-CSRFToken':getCookie('csrftoken'),'Accept':'application/json'},
                    body:JSON.stringify(requestBody)
                }).then(async response=>{
                    const data=await response.json();
                    if(!response.ok)throw new Error(data.error||'action_failed');
                    close();
                    showToast(action.id==='gpupdate' ? 'Solicitação enfileirada; aplicação da política ainda não confirmada.'
                        : action.id==='windows_restart' ? 'Solicitação registrada ('+data.status+'). O reboot só será confirmado após novo boot autenticado.'
                        : 'Ação enfileirada para o agente.');
                    schedulePolling();
                    return reloadEndpoint(false);
                }).catch(error=>{submit.disabled=false;showToast('Não foi possível enfileirar a ação: '+error.message);});
            } else {
                createRealJob(action.id,{parameters:parameters}).then(payload=>{
                    close();
                    showToast((action.name||'Ação')+' enfileirada para o endpoint.');
                    if(!endpointDetail.jobs)endpointDetail.jobs=[];
                    if(payload.job&&!endpointDetail.jobs.some(job=>job.id===payload.job.id))endpointDetail.jobs.unshift(payload.job);
                    renderActivePanel();schedulePolling();return reloadEndpoint(false);
                }).catch(error=>{submit.disabled=false;showToast(error.message||'Não foi possível criar o job.');});
            }
        });
        dialog.showModal();
        cancel.focus();
    }

    function createRealJob(action, options) {
        options = options || {};
        const id = root.dataset.endpointId || "";
        const body = new URLSearchParams();
        body.set("action", action || "");
        if (options.configuration) body.set("configuration", JSON.stringify(options.configuration));
        if (options.parameters) body.set("parameters", JSON.stringify(options.parameters));
        if (options.releaseId) {
            body.set("release_id", options.releaseId);
        }
        if (options.force !== undefined) {
            body.set("force", options.force ? "true" : "false");
        }
        if (action === "ping" && endpointDetail && endpointDetail.ip) {
            body.set("target", endpointDetail.ip);
        }
        return fetch("/api/endpoints/" + encodeURIComponent(id) + "/jobs/", {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-CSRFToken": getCookie("csrftoken"),
                "Accept": "application/json"
            },
            body: body.toString()
        }).then(function (response) {
            return response.text().then(function (text) {
                let payload = {};
                try {
                    payload = text ? JSON.parse(text) : {};
                } catch (error) {
                    payload = { detail: text || response.statusText || "job_create_failed" };
                }
                if (!response.ok) {
                    if (payload && payload.error === "update_job_already_pending" && payload.job) {
                        payload.status = "already_pending";
                        return payload;
                    }
                    const reason = payload.reason_code || (payload.policy && payload.policy.reason_code) || "";
                    const message = [payload.detail || payload.error || response.statusText || "job_create_failed", reason ? "Motivo: " + reason : ""].filter(Boolean).join(" ");
                    const error = new Error(message);
                    error.payload = payload;
                    throw error;
                }
                return payload;
            });
        });
    }

    function createUninstallRequest(username, password, options) {
        options = options || {};
        const id = root.dataset.endpointId || "";
        const body = new URLSearchParams();
        body.set("username", username || "");
        body.set("password", password || "");
        if (options.mode) body.set("mode", options.mode);
        if (options.machineId) body.set("machine_id", options.machineId);
        if (options.hostnameConfirmation) body.set("hostname_confirmation", options.hostnameConfirmation);
        return fetch("/api/endpoints/" + encodeURIComponent(id) + "/uninstall/", {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-CSRFToken": getCookie("csrftoken"),
                "Accept": "application/json"
            },
            body: body.toString()
        }).then(function (response) {
            return response.json().then(function (payload) {
                if (!response.ok) {
                    const error = new Error(payload.detail || payload.error || "Nao foi possivel autorizar a desinstalacao.");
                    error.payload = payload;
                    throw error;
                }
                return payload;
            });
        });
    }

    function cancelUninstallRequest(requestId) {
        const id = root.dataset.endpointId || "";
        return fetch("/api/endpoints/" + encodeURIComponent(id) + "/uninstall/" + encodeURIComponent(requestId) + "/cancel/", {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "X-CSRFToken": getCookie("csrftoken"),
                "Accept": "application/json"
            }
        }).then(function (response) {
            return response.json().then(function (payload) {
                if (!response.ok) throw new Error(payload.detail || payload.error || "Nao foi possivel cancelar a desinstalacao.");
                return payload;
            });
        });
    }

    function openRemoveAgentModal() {
        const endpoint = endpointDetail.hostname || root.dataset.endpoint;
        const machineId = endpointDetail.agent.machineId;
        const modes = endpointDetail.agentRemoval.modes || [];
        if (!modes.length) return;
        const labels = {
            remove: "Limpeza verificada e exclusão do endpoint",
            purge: "Limpeza local legada, mantendo o endpoint no histórico",
            uninstall: "Desinstalação local, preservando dados e histórico"
        };
        window.NightOwlInstallBatch.modal({
            title: "Remover agente",
            description: endpoint + " · " + (modes.length === 1 ? labels[modes[0]] :
                "Selecione a operação. Apenas a limpeza verificada remove o cadastro do endpoint."),
            submitLabel: "Autorizar remoção",
            usernameLabel: "Usuário administrativo NightOwl",
            usernamePlaceholder: "",
            confirmationText: endpoint,
            operationChoices: modes.map(value => ({value, label: labels[value]})),
            progressLabel: "Autorizando a remoção...",
            perform: (credentials, confirmation, mode) => createUninstallRequest(credentials.username, credentials.password, {
                mode, machineId: machineId, hostnameConfirmation: confirmation
            }),
            validate: result => result.status === "ok" && Boolean(result.uninstall_request?.id),
            resultValue: result => result,
            accepted: function (result) {
                showToast(result.message || "Remoção solicitada.");
                schedulePolling();
                reloadEndpoint(false);
            }
        });
    }

    const updateModal = {
        backdrop: null,
        dialog: null,
        origin: null,
        selectedRelease: null,
        sending: false,
        savingChannel: false,
        refreshingReleases: false,
        releasesSynchronized: false,
        releaseOptionsChannel: null
    };

    function appendText(parent, tag, text, className) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        element.textContent = text == null || text === "" ? "-" : String(text);
        parent.appendChild(element);
        return element;
    }

    function appendButton(parent, text, className, type) {
        const button = document.createElement("button");
        button.type = type || "button";
        if (className) button.className = className;
        button.textContent = text;
        parent.appendChild(button);
        return button;
    }

    function formatPackageSize(value) {
        const size = Number(value || 0);
        if (!size || Number.isNaN(size)) return "-";
        if (size >= 1073741824) return (size / 1073741824).toFixed(1).replace(".", ",") + " GiB";
        if (size >= 1048576) return (size / 1048576).toFixed(1).replace(".", ",") + " MB";
        if (size >= 1024) return (size / 1024).toFixed(1).replace(".", ",") + " KB";
        return size + " B";
    }

    function releaseStatusText(release) {
        if (!release) return "-";
        if (release.revoked || release.status === "revoked") return "Revogada";
        if (release.status === "superseded" || release.superseded) return "Substituida";
        if (release.status === "paused" || release.rollout_paused) return "Pausada (rollout)";
        if (release.status === "published" || release.status === "available" || release.status === "active") return "Publicada";
        return release.status_label || release.status || "-";
    }

    function getManualUpdateReleases() {
        const agent = endpointDetail && endpointDetail.agent ? endpointDetail.agent : {};
        const channel = agent.updateChannel || "stable";
        return ((agent.updateReleases || [])).filter(function (release) {
            return release && release.id && release.channel === channel;
        }).sort(function (left, right) {
            const comparison = compareVersions(right.version, left.version);
            if (comparison != null && comparison !== 0) return comparison;
            return String(right.released_at || "").localeCompare(String(left.released_at || ""));
        });
    }

    function findActiveUpdateJob() {
        const activeStatuses = ["queued", "pending", "sent", "dispatched", "waiting_agent", "running"];
        if (endpointDetail && endpointDetail.activeUpdateJob && activeStatuses.indexOf(endpointDetail.activeUpdateJob.status) >= 0) {
            return endpointDetail.activeUpdateJob;
        }
        return ((endpointDetail && endpointDetail.jobs) || []).find(function (job) {
            return job.type === "update_agent" && activeStatuses.indexOf(job.status) >= 0;
        }) || null;
    }

    function setModalError(message) {
        if (!updateModal.dialog) return;
        const errorBox = updateModal.dialog.querySelector("[data-update-modal-error]");
        if (!errorBox) return;
        errorBox.textContent = message || "";
        errorBox.hidden = !message;
    }

    function updateModalSubmitState() {
        if (!updateModal.dialog) return;
        const submit = updateModal.dialog.querySelector("[data-update-submit]");
        if (!submit) return;
        const selectionIsValid = updateModal.releasesSynchronized &&
            !updateChannelIsPending() &&
            !!validateUpdateSelection(false);
        submit.disabled = updateModal.sending || updateModal.savingChannel || updateModal.refreshingReleases || !selectionIsValid;
        submit.textContent = updateModal.sending ? "Enviando..." : "Atualizar agente";
    }

    function updateChannelIsPending() {
        if (!updateModal.dialog) return false;
        const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
        if (!channelSelect) return false;
        const persistedChannel = channelSelect.dataset.persistedChannel || "stable";
        return channelSelect.value !== persistedChannel;
    }

    function updateChannelSaveState() {
        if (!updateModal.dialog) return;
        const save = updateModal.dialog.querySelector("[data-update-channel-save]");
        if (!save) return;
        const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
        const persistedChannel = channelSelect ? channelSelect.dataset.persistedChannel || "stable" : "stable";
        const agent = endpointDetail && endpointDetail.agent ? endpointDetail.agent : {};
        if (channelSelect) channelSelect.disabled = updateModal.savingChannel || updateModal.refreshingReleases || updateModal.sending || !updateModal.releasesSynchronized || !agent.canChangeChannel;
        save.disabled = updateModal.savingChannel || updateModal.refreshingReleases || updateModal.sending || !updateModal.releasesSynchronized || !channelSelect || channelSelect.value === persistedChannel;
        save.textContent = updateModal.savingChannel ? "Salvando..." : "Salvar canal";
    }

    function selectedUpdateRelease() {
        if (!updateModal.dialog) return null;
        const select = updateModal.dialog.querySelector("[data-update-release-select]");
        if (!select || !select.value) return null;
        return getManualUpdateReleases().find(function (release) {
            return String(release.id) === String(select.value);
        }) || null;
    }

    function populateUpdateReleaseOptions(suggestedReleaseId, forceEmpty) {
        if (!updateModal.dialog) return [];
        const select = updateModal.dialog.querySelector("[data-update-release-select]");
        if (!select) return [];
        select.textContent = "";
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "Selecione uma release";
        select.appendChild(placeholder);
        const releases = !forceEmpty && updateModal.releasesSynchronized ? getManualUpdateReleases() : [];
        releases.forEach(function (release, index) {
            const option = document.createElement("option");
            option.value = release.id;
            const eligibility = isDowngradeRelease(release)
                ? (release.eligible_with_downgrade === true ? " / exige confirmação de downgrade" : " / bloqueada")
                : (release.eligible ? "" : " / bloqueada");
            option.textContent = release.version + " / " + releaseStatusText(release) + eligibility + (index === 0 ? " / mais recente" : "");
            select.appendChild(option);
        });
        select.value = suggestedReleaseId || "";
        return releases;
    }

    function handleUpdateChannelSelectionChange() {
        if (!updateModal.dialog) return;
        const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
        const channelStatus = updateModal.dialog.querySelector("[data-update-channel-status]");
        const reloadButton = updateModal.dialog.querySelector("[data-update-channel-reload]");
        if (!channelSelect) return;
        const pending = updateChannelIsPending();
        if (channelStatus) {
            channelStatus.textContent = pending ? "Salve o canal selecionado para consultar as releases disponíveis." : "";
            channelStatus.hidden = !pending;
            channelStatus.classList.remove("is-success");
            channelStatus.classList.toggle("is-warning", pending);
        }
        if (reloadButton) reloadButton.hidden = true;
        populateUpdateReleaseOptions("", pending);
        renderReleaseDetails(null);
        setModalError("");
        updateChannelSaveState();
        updateModalSubmitState();
    }

    function isDowngradeRelease(release) {
        const installed = endpointDetail && endpointDetail.agent ? endpointDetail.agent.version : "";
        const comparison = compareVersions(installed, release && release.version);
        return !!release && (release.requires_force === true || (comparison != null && comparison > 0));
    }

    function releaseEligibilityText(release) {
        if (isDowngradeRelease(release)) {
            if (release.eligible_with_downgrade === true) return "Elegível após confirmação de downgrade";
            return release.downgrade_eligibility_detail || release.downgrade_reason_code ||
                release.eligibility_detail || release.reason_code || "Downgrade não autorizado.";
        }
        return release.eligible ? "Elegível para atualização manual" :
            (release.eligibility_detail || release.reason_code || "Esta release não está elegível para este endpoint.");
    }

    function validateUpdateSelection(showMessage) {
        const release = selectedUpdateRelease();
        const activeJob = findActiveUpdateJob();
        const installed = endpointDetail && endpointDetail.agent ? endpointDetail.agent.version : "-";
        if (activeJob) {
            if (showMessage) setModalError("Ja existe uma atualizacao em execucao para este endpoint.");
            return null;
        }
        if (!release) {
            if (showMessage) setModalError("Nenhuma release foi selecionada.");
            return null;
        }
        if (release.revoked || release.status === "revoked") {
            if (showMessage) setModalError("Esta release foi revogada e nao pode ser instalada.");
            return null;
        }
        const downgrade = isDowngradeRelease(release);
        if (downgrade ? release.eligible_with_downgrade !== true : !release.eligible) {
            if (showMessage) setModalError(releaseEligibilityText(release));
            return null;
        }
        if (!release.metadata_complete || !release.size || !release.minimum_updater_version) {
            if (showMessage) setModalError("Os dados da release estao incompletos.");
            return null;
        }
        const comparison = compareVersions(installed, release.version);
        if (comparison === 0 || release.same_version) {
            if (showMessage) setModalError("O endpoint ja esta na versao " + (release.version || installed) + ".");
            return null;
        }
        const forceDowngrade = !!updateModal.dialog.querySelector("[data-force-downgrade]") && updateModal.dialog.querySelector("[data-force-downgrade]").checked;
        const confirmDowngrade = !!updateModal.dialog.querySelector("[data-confirm-downgrade]") && updateModal.dialog.querySelector("[data-confirm-downgrade]").checked;
        if (downgrade && (!forceDowngrade || !confirmDowngrade)) {
            if (showMessage) setModalError("Downgrade exige abrir Opcoes avancadas, marcar Forcar downgrade e confirmar a acao.");
            return null;
        }
        if (showMessage) setModalError("");
        return {
            release: release,
            force: downgrade
        };
    }

    function renderReleaseDetails(release) {
        if (!updateModal.dialog) return;
        updateModal.selectedRelease = release || null;
        const details = updateModal.dialog.querySelector("[data-update-release-details]");
        const advanced = updateModal.dialog.querySelector("[data-update-advanced]");
        const downgradeAlert = updateModal.dialog.querySelector("[data-update-downgrade-alert]");
        if (!details) return;
        details.textContent = "";
        if (!release) {
            details.classList.add("is-empty");
            appendText(details, "p", "Selecione uma release para ver os detalhes antes de enviar o job.", "endpoint-update-modal__hint");
            if (advanced) advanced.hidden = true;
            setModalError("");
            updateModalSubmitState();
            return;
        }
        details.classList.remove("is-empty");
        const grid = document.createElement("dl");
        grid.className = "endpoint-update-release-grid";
        [
            ["Status", releaseStatusText(release)],
            ["Versao", release.version || "-"],
            ["Canal da politica", release.channel || "-"],
            ["Canal assinado do pacote", release.source_channel || release.channel || "-"],
            ["Elegibilidade", releaseEligibilityText(release)],
            ["Publicada em", formatDate(release.released_at)],
            ["Tamanho", formatPackageSize(release.size)],
            ["Updater minimo", release.minimum_updater_version || "-"],
            ["Assinatura", release.signature_valid ? "Valida (" + (release.signature_key_id || "-") + ")" : (release.legacy_unsigned ? "Legacy unsigned" : "Nao validada")],
            ["Substituta", release.replacement_version || "-"],
            ["Rollout", (release.rollout_percentage == null ? "-" : release.rollout_percentage + "%") + (release.rollout_paused ? " / pausado" : "")]
        ].forEach(function (item) {
            const tile = document.createElement("div");
            appendText(tile, "dt", item[0]);
            appendText(tile, "dd", item[1]);
            grid.appendChild(tile);
        });
        details.appendChild(grid);
        const notes = document.createElement("section");
        notes.className = "endpoint-update-release-notes";
        appendText(notes, "h3", "Release notes");
        appendText(notes, "p", release.release_notes || "Sem notas de release cadastradas.");
        details.appendChild(notes);

        const downgrade = isDowngradeRelease(release);
        if (advanced) {
            advanced.hidden = !downgrade || release.eligible_with_downgrade !== true;
            advanced.open = false;
            advanced.querySelectorAll("input").forEach(function (input) { input.checked = false; });
        }
        if (downgradeAlert) {
            downgradeAlert.hidden = !downgrade;
            downgradeAlert.textContent = downgrade ? "A versao alvo e anterior a instalada. Use somente para recuperacao controlada." : "";
        }
        validateUpdateSelection(false);
        updateModalSubmitState();
    }

    function createUpdateModal() {
        if (updateModal.dialog) return updateModal.dialog;
        const backdrop = document.createElement("div");
        backdrop.className = "endpoint-update-modal-backdrop";
        backdrop.hidden = true;
        backdrop.dataset.updateModalBackdrop = "";

        const dialog = document.createElement("section");
        dialog.className = "endpoint-update-modal";
        dialog.setAttribute("role", "dialog");
        dialog.setAttribute("aria-modal", "true");
        dialog.setAttribute("aria-labelledby", "endpoint-update-modal-title");
        dialog.hidden = true;
        dialog.tabIndex = -1;

        const header = document.createElement("header");
        appendText(header, "h2", "Atualizar agente").id = "endpoint-update-modal-title";
        appendButton(header, "Fechar", "endpoint-update-modal__close").setAttribute("data-update-close", "");
        dialog.appendChild(header);

        const body = document.createElement("div");
        body.className = "endpoint-update-modal__body";
        const summary = document.createElement("dl");
        summary.className = "endpoint-update-summary";
        [
            ["Endpoint", "endpoint"],
            ["Versao atual", "version"],
            ["Canal", "channel"],
            ["Politica", "policy"]
        ].forEach(function (item) {
            const tile = document.createElement("div");
            appendText(tile, "dt", item[0]);
            const value = appendText(tile, "dd", "-");
            value.dataset.updateSummary = item[1];
            summary.appendChild(tile);
        });
        body.appendChild(summary);

        const channelField = document.createElement("label");
        channelField.className = "endpoint-update-release-field";
        appendText(channelField, "span", "Canal de atualização");
        const channelControls = document.createElement("div");
        channelControls.className = "endpoint-update-channel-controls";
        const channelSelect = document.createElement("select");
        channelSelect.dataset.updateChannelSelect = "";
        channelSelect.setAttribute("aria-label", "Canal de atualização");
        [
            ["stable", "Stable"],
            ["pilot", "Pilot"],
            ["development", "Development"]
        ].forEach(function (item) {
            const option = document.createElement("option");
            option.value = item[0];
            option.textContent = item[1];
            channelSelect.appendChild(option);
        });
        channelControls.appendChild(channelSelect);
        const saveChannel = appendButton(channelControls, "Salvar canal", "endpoint-update-modal__channel-save");
        saveChannel.dataset.updateChannelSave = "";
        channelField.appendChild(channelControls);
        body.appendChild(channelField);

        const channelStatus = document.createElement("div");
        channelStatus.className = "endpoint-update-modal__channel-status";
        channelStatus.dataset.updateChannelStatus = "";
        channelStatus.setAttribute("role", "status");
        channelStatus.setAttribute("aria-live", "polite");
        channelStatus.hidden = true;
        body.appendChild(channelStatus);
        const reloadReleases = appendButton(body, "Recarregar releases", "endpoint-update-modal__channel-reload");
        reloadReleases.dataset.updateChannelReload = "";
        reloadReleases.hidden = true;

        const field = document.createElement("label");
        field.className = "endpoint-update-release-field";
        appendText(field, "span", "Release alvo");
        const select = document.createElement("select");
        select.dataset.updateReleaseSelect = "";
        field.appendChild(select);
        body.appendChild(field);

        const errorBox = document.createElement("div");
        errorBox.className = "endpoint-update-modal__error";
        errorBox.dataset.updateModalError = "";
        errorBox.hidden = true;
        body.appendChild(errorBox);

        const downgradeAlert = document.createElement("div");
        downgradeAlert.className = "endpoint-update-modal__warning";
        downgradeAlert.dataset.updateDowngradeAlert = "";
        downgradeAlert.hidden = true;
        body.appendChild(downgradeAlert);

        const details = document.createElement("div");
        details.className = "endpoint-update-release-details is-empty";
        details.dataset.updateReleaseDetails = "";
        body.appendChild(details);

        const advanced = document.createElement("details");
        advanced.className = "endpoint-update-advanced";
        advanced.dataset.updateAdvanced = "";
        advanced.hidden = true;
        appendText(advanced, "summary", "Opcoes avancadas");
        const forceLabel = document.createElement("label");
        forceLabel.className = "endpoint-update-check";
        const force = document.createElement("input");
        force.type = "checkbox";
        force.dataset.forceDowngrade = "";
        forceLabel.appendChild(force);
        appendText(forceLabel, "span", "Forcar downgrade");
        advanced.appendChild(forceLabel);
        const confirmLabel = document.createElement("label");
        confirmLabel.className = "endpoint-update-check";
        const confirm = document.createElement("input");
        confirm.type = "checkbox";
        confirm.dataset.confirmDowngrade = "";
        confirmLabel.appendChild(confirm);
        appendText(confirmLabel, "span", "Confirmo que esta acao e uma recuperacao administrativa.");
        advanced.appendChild(confirmLabel);
        body.appendChild(advanced);
        dialog.appendChild(body);

        const footer = document.createElement("footer");
        appendButton(footer, "Cancelar", "endpoint-update-modal__cancel").setAttribute("data-update-close", "");
        const submit = appendButton(footer, "Atualizar agente", "endpoint-update-modal__submit");
        submit.dataset.updateSubmit = "";
        dialog.appendChild(footer);

        document.body.appendChild(backdrop);
        document.body.appendChild(dialog);
        updateModal.backdrop = backdrop;
        updateModal.dialog = dialog;

        select.addEventListener("change", function () {
            renderReleaseDetails(selectedUpdateRelease());
        });
        channelSelect.addEventListener("change", function () {
            handleUpdateChannelSelectionChange();
        });
        advanced.addEventListener("change", updateModalSubmitState);
        dialog.addEventListener("click", function (event) {
            if (event.target.closest("[data-update-close]")) {
                closeUpdateModal();
                return;
            }
            if (event.target.closest("[data-update-submit]")) {
                submitUpdateFromModal();
            }
            if (event.target.closest("[data-update-channel-save]")) {
                saveUpdateChannel();
            }
            if (event.target.closest("[data-update-channel-reload]")) {
                reloadUpdateChannelReleases().catch(function () {});
            }
        });
        backdrop.addEventListener("click", closeUpdateModal);
        dialog.addEventListener("keydown", function (event) {
            if (event.key === "Escape") {
                event.preventDefault();
                closeUpdateModal();
                return;
            }
            if (event.key !== "Tab") return;
            const focusable = Array.prototype.slice.call(dialog.querySelectorAll('button, select, input, summary, [href], [tabindex]:not([tabindex="-1"])')).filter(function (item) {
                return !item.disabled && !item.hidden && item.offsetParent !== null;
            });
            if (!focusable.length) return;
            const first = focusable[0];
            const last = focusable[focusable.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        });
        return dialog;
    }

    function openUpdateModal(origin, suggestedReleaseId) {
        createUpdateModal();
        updateModal.origin = origin || document.activeElement;
        updateModal.sending = false;
        const agent = endpointDetail && endpointDetail.agent ? endpointDetail.agent : {};
        const persistedChannel = agent.updateChannel || "stable";
        if (updateModal.releaseOptionsChannel === null) updateModal.releaseOptionsChannel = persistedChannel;
        updateModal.releasesSynchronized = updateModal.releaseOptionsChannel === persistedChannel;
        updateModal.dialog.querySelector('[data-update-summary="endpoint"]').textContent = endpointDetail.hostname || "-";
        updateModal.dialog.querySelector('[data-update-summary="version"]').textContent = agent.version || "-";
        updateModal.dialog.querySelector('[data-update-summary="channel"]').textContent = persistedChannel;
        updateModal.dialog.querySelector('[data-update-summary="policy"]').textContent = agent.updatePolicy || "manual";
        const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
        const channelSave = updateModal.dialog.querySelector("[data-update-channel-save]");
        const channelStatus = updateModal.dialog.querySelector("[data-update-channel-status]");
        const reloadButton = updateModal.dialog.querySelector("[data-update-channel-reload]");
        if (channelSelect) {
            channelSelect.value = persistedChannel;
            channelSelect.dataset.persistedChannel = persistedChannel;
            channelSelect.disabled = !agent.canChangeChannel || !updateModal.releasesSynchronized;
        }
        if (channelSave) channelSave.hidden = !agent.canChangeChannel;
        if (channelStatus) {
            channelStatus.textContent = updateModal.releasesSynchronized ? "" : "O canal foi salvo, mas as releases ainda precisam ser recarregadas.";
            channelStatus.hidden = updateModal.releasesSynchronized;
            channelStatus.classList.remove("is-success");
            channelStatus.classList.toggle("is-warning", !updateModal.releasesSynchronized);
        }
        if (reloadButton) reloadButton.hidden = updateModal.releasesSynchronized;
        const releases = populateUpdateReleaseOptions(updateModal.releasesSynchronized ? (suggestedReleaseId || "") : "", !updateModal.releasesSynchronized);
        const select = updateModal.dialog.querySelector("[data-update-release-select]");
        updateModal.backdrop.hidden = false;
        updateModal.dialog.hidden = false;
        updateModal.dialog.classList.add("is-open");
        renderReleaseDetails(selectedUpdateRelease());
        const activeJob = findActiveUpdateJob();
        if (activeJob) {
            setModalError("Ja existe uma atualizacao em execucao para este endpoint.");
        } else if (!updateModal.releasesSynchronized) {
            setModalError("");
        } else if (!releases.length) {
            setModalError("Nao ha release disponivel para o canal persistido deste endpoint.");
        }
        updateChannelSaveState();
        window.setTimeout(function () {
            select.focus();
        }, 0);
    }

    function closeUpdateModal() {
        if (!updateModal.dialog) return;
        if (updateModal.savingChannel || updateModal.refreshingReleases) return;
        updateModal.dialog.classList.remove("is-open");
        updateModal.dialog.hidden = true;
        if (updateModal.backdrop) updateModal.backdrop.hidden = true;
        updateModal.sending = false;
        updateModal.savingChannel = false;
        updateModalSubmitState();
        if (updateModal.origin && typeof updateModal.origin.focus === "function") {
            updateModal.origin.focus();
        }
    }

    function reloadUpdateChannelReleases() {
        if (!updateModal.dialog || updateModal.refreshingReleases) return Promise.resolve();
        updateModal.refreshingReleases = true;
        updateModal.releasesSynchronized = false;
        const channelStatus = updateModal.dialog.querySelector("[data-update-channel-status]");
        const reloadButton = updateModal.dialog.querySelector("[data-update-channel-reload]");
        if (channelStatus) {
            channelStatus.textContent = "Recarregando releases elegíveis...";
            channelStatus.hidden = false;
            channelStatus.classList.remove("is-success");
            channelStatus.classList.remove("is-warning");
        }
        if (reloadButton) reloadButton.hidden = true;
        populateUpdateReleaseOptions("", true);
        renderReleaseDetails(null);
        updateChannelSaveState();
        updateModalSubmitState();
        return fetchRealEndpointPayload().then(function () {
            const refreshed = normalizeRealEndpointPayload(realEndpointPayload);
            if (!refreshed || !refreshed.agent) throw new Error("endpoint_payload_invalid");
            endpointDetail = refreshed;
            const currentAgent = refreshed.agent;
            const persistedChannel = currentAgent.updateChannel || "stable";
            const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
            if (channelSelect) {
                channelSelect.value = persistedChannel;
                channelSelect.dataset.persistedChannel = persistedChannel;
            }
            updateModal.dialog.querySelector('[data-update-summary="channel"]').textContent = persistedChannel;
            updateModal.releaseOptionsChannel = persistedChannel;
            updateModal.releasesSynchronized = true;
            populateUpdateReleaseOptions("");
            renderReleaseDetails(null);
            if (channelStatus) {
                channelStatus.textContent = "Canal salvo. Releases do canal " + persistedChannel + " carregadas. Selecione uma release para continuar.";
                channelStatus.hidden = false;
                channelStatus.classList.add("is-success");
                channelStatus.classList.remove("is-warning");
            }
            if (reloadButton) reloadButton.hidden = true;
        }).catch(function (error) {
            updateModal.releasesSynchronized = false;
            populateUpdateReleaseOptions("", true);
            renderReleaseDetails(null);
            if (channelStatus) {
                channelStatus.textContent = "Não foi possível recarregar as releases. A configuração do canal foi salva; tente recarregar os dados.";
                channelStatus.hidden = false;
                channelStatus.classList.remove("is-success");
                channelStatus.classList.add("is-warning");
            }
            if (reloadButton) reloadButton.hidden = false;
            throw error;
        }).finally(function () {
            updateModal.refreshingReleases = false;
            updateChannelSaveState();
            updateModalSubmitState();
        });
    }

    function saveUpdateChannel() {
        if (updateModal.savingChannel || updateModal.sending || !updateModal.dialog) return;
        const agent = endpointDetail && endpointDetail.agent ? endpointDetail.agent : {};
        const channelSelect = updateModal.dialog.querySelector("[data-update-channel-select]");
        const channelStatus = updateModal.dialog.querySelector("[data-update-channel-status]");
        const selectedChannel = channelSelect ? channelSelect.value : "";
        const persistedChannel = agent.updateChannel || "stable";
        if (!agent.canChangeChannel || !["stable", "pilot", "development"].includes(selectedChannel)) {
            if (channelSelect) channelSelect.value = persistedChannel;
            setModalError("Voce nao tem permissao para alterar o canal ou o canal informado e invalido.");
            return;
        }
        if (selectedChannel === persistedChannel) {
            if (channelStatus) { channelStatus.textContent = "Este canal ja esta salvo."; channelStatus.hidden = false; }
            return;
        }
        updateModal.savingChannel = true;
        updateChannelSaveState();
        updateModalSubmitState();
        setModalError("");
        const body = new URLSearchParams();
        body.set("update_channel", selectedChannel);
        body.set("reason", "Solicitacao explicita de alteracao de canal pelo modal de atualizacao manual.");
        let channelSaved = false;
        fetch("/api/endpoints/" + encodeURIComponent(root.dataset.endpointId || "") + "/update-policy/", {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-CSRFToken": getCookie("csrftoken"),
                "Accept": "application/json"
            },
            body: body.toString()
        }).then(function (response) {
            const contentType = response.headers && response.headers.get ? response.headers.get("content-type") || "" : "";
            if (response.redirected || !contentType.includes("application/json")) {
                throw new Error("Sessao expirada ou permissao insuficiente para alterar o canal.");
            }
            return response.json().then(function (payload) {
                if (!response.ok) throw new Error(payload.detail || payload.error || "Nao foi possivel salvar o canal.");
                return payload;
            });
        }).then(function () {
            channelSaved = true;
            agent.updateChannel = selectedChannel;
            updateModal.dialog.querySelector('[data-update-summary="channel"]').textContent = selectedChannel;
            if (channelSelect) channelSelect.dataset.persistedChannel = selectedChannel;
            updateModal.releasesSynchronized = false;
            populateUpdateReleaseOptions("", true);
            renderReleaseDetails(null);
            if (channelStatus) {
                channelStatus.textContent = "Canal salvo. Atualizando releases elegiveis...";
                channelStatus.hidden = false;
                channelStatus.classList.add("is-success");
                channelStatus.classList.remove("is-warning");
            }
            return reloadUpdateChannelReleases();
        }).catch(function (error) {
            if (channelSaved) {
                agent.updateChannel = selectedChannel;
                if (channelSelect) {
                    channelSelect.value = selectedChannel;
                    channelSelect.dataset.persistedChannel = selectedChannel;
                }
                updateModal.dialog.querySelector('[data-update-summary="channel"]').textContent = selectedChannel;
                if (channelStatus) {
                    channelStatus.classList.remove("is-success");
                    channelStatus.classList.add("is-warning");
                    channelStatus.textContent = "Canal salvo, mas nao foi possivel atualizar a lista de releases. Recarregue os dados antes de atualizar o agente.";
                    channelStatus.hidden = false;
                }
                const reloadButton = updateModal.dialog.querySelector("[data-update-channel-reload]");
                if (reloadButton) reloadButton.hidden = false;
                updateModal.releasesSynchronized = false;
                populateUpdateReleaseOptions("", true);
                setModalError("");
            } else {
                if (channelSelect) channelSelect.value = persistedChannel;
                updateModal.releasesSynchronized = updateModal.releaseOptionsChannel === persistedChannel;
                populateUpdateReleaseOptions("", !updateModal.releasesSynchronized);
                renderReleaseDetails(null);
                if (channelStatus) { channelStatus.textContent = ""; channelStatus.hidden = true; channelStatus.classList.remove("is-success"); channelStatus.classList.remove("is-warning"); }
                const reloadButton = updateModal.dialog.querySelector("[data-update-channel-reload]");
                if (reloadButton) reloadButton.hidden = true;
                setModalError(error.message || "Nao foi possivel salvar o canal.");
            }
        }).finally(function () {
            updateModal.savingChannel = false;
            updateChannelSaveState();
            updateModalSubmitState();
        });
    }

    function submitUpdateFromModal() {
        if (updateModal.sending) return;
        const selection = validateUpdateSelection(true);
        if (!selection) return;
        updateModal.sending = true;
        updateModalSubmitState();
        createRealJob("update_agent", {
            releaseId: selection.release.id,
            force: selection.force
        }).then(function (payload) {
            if (payload.status === "already_pending") {
                updateModal.sending = false;
                updateModalSubmitState();
                setModalError("Ja existe uma atualizacao em execucao para este endpoint.");
                return;
            }
            if (!endpointDetail.jobs) endpointDetail.jobs = [];
            if (payload.job && !endpointDetail.jobs.some(function (job) { return job.id === payload.job.id; })) {
                endpointDetail.jobs.unshift(payload.job);
            }
            showToast("Atualizacao para " + (selection.release.version || "-") + " enviada ao endpoint " + (endpointDetail.hostname || "-") + ".");
            closeUpdateModal();
            renderActivePanel();
            activateTab("tasks");
            schedulePolling();
            return reloadEndpoint(false);
        }).catch(function (error) {
            updateModal.sending = false;
            updateModalSubmitState();
            const payload = error.payload || {};
            const reason = payload.reason_code || (payload.policy && payload.policy.reason_code) || "";
            const detail = payload.detail || payload.error || error.message || "Nao foi possivel criar o job de atualizacao.";
            setModalError(detail + (reason ? " Motivo: " + reason : ""));
        });
    }

    function runEndpointAction(action, origin) {
        if (!endpointDetail) return;
        if (action === "copy_summary") {
            copyText(buildEndpointSummary(endpointDetail)).then(function () { showToast("Resumo copiado."); })
                .catch(function () { showToast("Não foi possível copiar o resumo."); });
            return;
        }
        if (action === "create_ticket") {
            window.location.assign("/tickets/create/?endpoint=" + encodeURIComponent(root.dataset.endpointId || endpointDetail.id || ""));
            return;
        }
        const nativeAction = asObject(endpointDetail.nativeActions)[action];
        if (nativeAction && nativeAction.category === 'operations') {
            const availability = asObject(nativeAction.availability);
            if (!availability.enabled) { showToast(availability.reason || 'Ação indisponível.'); return; }
            openNativeActionForm(nativeAction,availability);
            return;
        }
        const lifecycleActions = ["update_agent", "update_trusted_release_keys", "repair_agent", "restart_agent", "remove_agent"];
        if (nativeAction) {
            const availability = asObject(nativeAction.availability);
            if (!availability.enabled) { showToast(availability.reason || 'Ação indisponível.'); return; }
            if (Object.keys(asObject(nativeAction.parameter_schema).properties).length) {
                openNativeActionForm(nativeAction,availability);
                return;
            }
        }
        if (nativeAction || lifecycleActions.indexOf(action) >= 0) {
            let jobOptions = {};
            if (nativeAction) jobOptions.parameters = {};
            if (isEndpointUninstalled(endpointDetail) && ["update_agent", "repair_agent", "remove_agent"].indexOf(action) >= 0) {
                showToast("Endpoint ja esta marcado como desinstalado.");
                return;
            }
            if (action === "update_agent") {
                openUpdateModal(origin);
                return;
            } else if (action === "remove_agent") {
                if (!endpointDetail.agentRemoval || !endpointDetail.agentRemoval.allowed ||
                        pendingUninstallRequest(endpointDetail)) {
                    showToast("A remoção não está disponível para este endpoint.");
                    return;
                }
                openRemoveAgentModal();
                return;
            } else if (action === "update_trusted_release_keys") {
                const bundle = endpointDetail.agent && endpointDetail.agent.trustBundle;
                const suffix = bundle && bundle.bundle_version ? " v" + bundle.bundle_version : "";
                const confirmed = window.confirm("Deseja sincronizar as chaves de confianca" + suffix + " neste endpoint?");
                if (!confirmed) return;
                showToast("Enviando job de sincronizacao das chaves de confianca...");
            } else if (action === "restart_agent") {
                const confirmed = window.confirm("Deseja enviar um comando para reiniciar o agente neste endpoint?");
                if (!confirmed) return;
                showToast("Enviando job de reinicio para o agente...");
            } else if (action === "repair_agent") {
                const version = endpointDetail.agent && endpointDetail.agent.version ? endpointDetail.agent.version : "atual";
                const confirmed = window.confirm("Deseja reparar o agente neste endpoint usando a release instalada " + version + "? O servico pode reiniciar durante o processo.");
                if (!confirmed) return;
                showToast("Enviando job de reparo para o agente...");
            }
            createRealJob(action, jobOptions).then(function (payload) {
                const isPendingUpdate = payload.status === "already_pending";
                showToast(nativeAction ? nativeAction.name + ' enfileirada para o agente.' : action === "update_agent"
                    ? (isPendingUpdate ? "Ja existe um job de atualizacao pendente para este endpoint." : "Job enviado com sucesso.")
                    : action === "restart_agent"
                        ? "Job enviado com sucesso."
                    : action === "repair_agent"
                        ? "Job de reparo do agente enfileirado."
                    : action === "update_trusted_release_keys"
                        ? "Job de sincronizacao das chaves de confianca enfileirado."
                    : "Job " + (labels[payload.job.type] || payload.job.type) + " enfileirado para o agente.");
                if (!endpointDetail.jobs) endpointDetail.jobs = [];
                if (payload.job && !endpointDetail.jobs.some(function (job) { return job.id === payload.job.id; })) {
                    endpointDetail.jobs.unshift(payload.job);
                }
                renderActivePanel();
                activateTab(action === "update_agent" || action === "restart_agent" || action === "update_trusted_release_keys" || action === "repair_agent" ? "tasks" : activeTab);
                schedulePolling();
                return reloadEndpoint(false);
            }).catch(function (error) {
                showToast(error.message || "Nao foi possivel criar o job tecnico.");
            });
            return;
        }
        showToast("Esta ação não está disponível para o endpoint. Nenhum job foi criado.");
    }

    function buildEndpointSummary(detail) {
        return [
            "Endpoint: " + detail.hostname,
            "Status: " + (labels[detail.status] || detail.status),
            "IP: " + detail.ip,
            "Usuario/Setor: " + detail.user + " / " + detail.sector,
            "Atencao: " + detail.attention,
            "Saude: " + detail.healthScore + "/100"
        ].join("\n");
    }

    function findEvent(id) {
        return (endpointDetail && endpointDetail.events || []).find(function (item) { return item.id === id; });
    }

    function findJob(id) {
        if (endpointDetail && endpointDetail.activeJob && String(endpointDetail.activeJob.id) === String(id)) {
            return endpointDetail.activeJob;
        }
        return (endpointDetail && endpointDetail.jobs || []).find(function (item) { return item.id === id; });
    }

    function openDrawer(kind, title, subtitle, body) {
        if (!drawer || !drawerBody) return;
        const wasOpen = drawer.classList.contains("is-open");
        if (!wasOpen) {
            drawerReturnFocus = document.activeElement;
            drawerScrollPosition = window.scrollY || window.pageYOffset || 0;
        }
        drawerKicker.textContent = kind || "Detalhe";
        drawerTitle.textContent = title || "Detalhe";
        drawerSubtitle.textContent = subtitle || "Contexto operacional";
        drawerBody.innerHTML = body || "";
        drawer.classList.add("is-open");
        drawer.setAttribute("aria-hidden", "false");
        document.body.classList.add("endpoint-drawer-open");
        if (drawerBackdrop) drawerBackdrop.hidden = false;
        if (window.lucide && typeof window.lucide.createIcons === "function") {
            window.lucide.createIcons();
        }
        const closeButton = drawer.querySelector("[data-endpoint-drawer-close]");
        if (closeButton && typeof closeButton.focus === "function") closeButton.focus({ preventScroll: true });
    }

    function closeDrawer() {
        if (!drawer || !drawer.classList.contains("is-open")) return;
        drawer.classList.remove("is-open");
        drawer.setAttribute("aria-hidden", "true");
        document.body.classList.remove("endpoint-drawer-open");
        if (drawerBackdrop) drawerBackdrop.hidden = true;
        if (typeof window.scrollTo === "function") window.scrollTo(0, drawerScrollPosition);
        if (drawerReturnFocus && drawerReturnFocus.isConnected && typeof drawerReturnFocus.focus === "function") {
            drawerReturnFocus.focus({ preventScroll: true });
        }
        drawerReturnFocus = null;
    }

    function trapDrawerFocus(event) {
        if (event.key !== "Tab") return;
        const focusable = Array.from(drawer.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'))
            .filter(function (element) {
                return !element.hidden && element.getAttribute("aria-hidden") !== "true" &&
                    (typeof element.getClientRects !== "function" || element.getClientRects().length > 0);
            });
        if (!focusable.length) {
            event.preventDefault();
            drawer.focus({ preventScroll: true });
            return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (!drawer.contains(document.activeElement)) {
            event.preventDefault();
            (event.shiftKey ? last : first).focus({ preventScroll: true });
        } else if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus({ preventScroll: true });
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus({ preventScroll: true });
        }
    }

    function hasMeaningfulJobData(value) {
        if (value == null) return false;
        if (typeof value === "string") return value.trim() !== "" && value.trim() !== "-";
        if (Array.isArray(value)) return value.some(hasMeaningfulJobData);
        if (typeof value === "object") return Object.keys(value).some(function (key) { return hasMeaningfulJobData(value[key]); });
        return true;
    }

    function jobFactsMarkup(items) {
        return factList(items.filter(function (item) { return hasMeaningfulJobData(item.value); }));
    }

    function jobJsonSection(title, value) {
        if (!hasMeaningfulJobData(value)) return "";
        return '<details class="endpoint-job-drawer-section"><summary>' + escapeHtml(title) + '</summary><pre>' + escapeHtml(JSON.stringify(value, null, 2)) + '</pre></details>';
    }

    function openEventDrawer(id) {
        const event = findEvent(id);
        if (!event) return;
        openDrawer("Evento", event.title, event.eventType, '<section><h3>Resumo</h3>' + factList([
            { label: "Timestamp", value: formatDate(event.timestamp) },
            { label: "Origem", value: event.source },
            { label: "Ator", value: event.actor },
            { label: "Endpoint", value: event.endpoint },
            { label: "Severidade", value: event.severity }
        ]) + '<p>' + escapeHtml(event.description || "") + '</p></section><section><h3>Payload tecnico</h3><pre>' + escapeHtml(JSON.stringify(event, null, 2)) + '</pre></section><div class="event-drawer-actions"><button type="button" data-copy-drawer>Copiar detalhes</button><a href="/events/?q=' + encodeURIComponent(event.endpoint || "") + '">Abrir em Eventos</a></div>');
    }

    function openJobDrawer(id) {
        const job = findJob(id);
        if (!job) return;
        const result = job.resultJson || {};
        const technicalDetails = {
            job_id: job.jobId || job.id,
            result_id: job.resultId || "",
            correlation_id: job.correlationId || "",
            endpoint: job.endpoint || (endpointDetail && endpointDetail.hostname) || "",
            job_type: job.type,
            status: job.status,
            raw_status: job.rawStatus,
            stage: job.stage,
            progress_percentage: jobProgress(job),
            progress_message: job.progressMessage || job.progress_message || jobResultLabel(job),
            attempt: job.attempt,
            timeout_seconds: job.timeoutSeconds,
            created_at: job.createdAt,
            dispatched_at: job.dispatchedAt,
            started_at: job.startedAt,
            finished_at: job.finishedAt,
            last_update_at: job.lastUpdateAt,
            duration_seconds: job.durationSeconds,
            error_code: job.errorCode,
            error_message: job.errorMessage,
            target_version: job.targetVersion,
            previous_version: job.previousVersion,
            installed_version: job.installedVersion,
            rollback_status: job.rollbackStatus,
            is_stale: job.isStale,
            stale_reason: job.staleReason,
            payload: job.payload || {},
            result: job.resultJson || {},
            stdout: job.stdout || "",
            stderr: job.stderr || ""
        };
        job.__technicalDetails = technicalDetails;
        const staleAction = job.isStale || job.is_stale ? '<button type="button" class="danger" data-mark-job-failed="' + escapeHtml(job.id) + '">Marcar como falha</button>' : "";
        const resultSummary = jobResultLabel(job);
        const errorMessage = job.errorMessage || result.error_message || result.message;
        const jobTypeName = String(job.type || "").toLowerCase();
        const softwareOutput = jobTypeName === "install_software" && result.output && result.output.schema_version === 2 ? result.output : null;
        let softwareExit = null;
        if (softwareOutput) {
            if (["profile", "download", "signature", "precondition", "uninstall_signature"].includes(softwareOutput.phase)) softwareExit = "Falha antes da execução; sem código do instalador";
            else if (softwareOutput.phase === "verification" || ["SOFTWARE_EXE_EXIT_NOT_ACCEPTED", "SOFTWARE_MSI_EXIT_FAILED"].includes(softwareOutput.error_code)) softwareExit = String(softwareOutput.exit_code) + (softwareOutput.phase === "verification" ? " — verificação posterior não confirmada" : "");
            else if (softwareOutput.phase === "verified") softwareExit = "Código informado pelo agente: " + softwareOutput.exit_code + " — execução ou estado já atendido não distinguido";
            else softwareExit = "Retorno do instalador não comprovado";
        }
        const versionRelevant = ["update_agent", "agent_offline_recovery", "recover_agent"].indexOf(jobTypeName) >= 0;
        const rollbackRelevant = hasMeaningfulJobData(job.rollbackStatus) || Object.prototype.hasOwnProperty.call(result, "rollback_confirmed") || result.update_status === "rolled_back";
        const versionFacts = versionRelevant ? [
            { label: "Versao anterior", value: job.previousVersion || result.previous_version || result.previousVersion || (result.details && (result.details.previous_version || result.details.previousVersion)) },
            { label: "Versao alvo", value: job.targetVersion || result.target_version || result.targetVersion },
            { label: "Versao instalada", value: job.installedVersion || result.installed_version || result.installedVersion || (result.details && (result.details.installed_version || result.details.installedVersion)) || result.version }
        ] : [];
        const rollbackFacts = rollbackRelevant ? [{ label: "Rollback", value: job.rollbackStatus || (result.rollback_confirmed === true ? "Confirmado" : result.update_status === "rolled_back" ? "Aplicado" : result.rollback_confirmed === false ? "Nao confirmado" : null) }] : [];
        const executionFacts = [
            { label: "Job ID", value: job.jobId || job.id, mono: true },
            { label: "Status", value: window.NightOwlJobDisplay.status(job) },
            { label: "Tipo", value: labels[job.type] || job.type },
            { label: "Etapa", value: job.stage },
            { label: "Progresso", value: jobProgress(job) == null ? null : jobProgress(job) + "%" },
            { label: "Criado por", value: job.createdBy },
            { label: "Data/hora de execucao", value: formatDate(job.startedAt || job.finishedAt || job.createdAt) },
            { label: "Duracao", value: formatDuration(job.durationMs) },
            { label: softwareOutput ? "Código de saída do instalador" : "Exit code", value: softwareOutput ? softwareExit : job.exitCode },
            { label: "Codigo de erro", value: job.errorCode || result.error_code || result.original_error_code, mono: true },
            { label: "Mensagem de erro", value: errorMessage },
            { label: "Resultado", value: resultSummary },
            ...versionFacts,
            ...rollbackFacts
        ];
        const technicalFacts = [
            { label: "Result ID", value: job.resultId, mono: true },
            { label: "Correlation ID", value: job.correlationId, mono: true },
            { label: "Endpoint", value: job.endpoint || (endpointDetail && endpointDetail.hostname) },
            { label: "Status original", value: job.rawStatus },
            { label: "Tentativa", value: job.attempt },
            { label: "Timeout", value: job.timeoutSeconds == null ? null : job.timeoutSeconds + "s" },
            { label: "Criado em", value: formatDate(job.createdAt) },
            { label: "Despachado em", value: formatDate(job.dispatchedAt) },
            { label: "Iniciado em", value: formatDate(job.startedAt) },
            { label: "Finalizado em", value: formatDate(job.finishedAt) },
            { label: "Ultima atualizacao", value: formatDate(job.lastUpdateAt) },
            { label: "Recebido pelo backend", value: formatDate(job.receivedAt) },
            { label: "Output truncado", value: job.outputTruncated ? "Sim" : null },
            { label: "Update ID", value: result.update_id || result.updateId, mono: true },
            { label: "From/Target", value: [job.previousVersion || result.from_version, job.targetVersion || result.target_version].filter(Boolean).join(" -> ") },
            { label: "Falha em", value: result.failure_stage },
            { label: "Motivo de stale", value: job.isStale || job.is_stale ? staleReasonLabel(job.staleReason || job.stale_reason) : null }
        ];
        const timeline = Array.isArray(job.timeline) ? job.timeline.filter(hasMeaningfulJobData).map(function (item) {
            return typeof item === "string" ? item : JSON.stringify(item);
        }) : [];
        const technicalSection = jobFactsMarkup(technicalFacts);
        openDrawer("Tarefa", job.name, job.command, '<section><h3>Execucao</h3>' + jobFactsMarkup(executionFacts) + '</section>' +
            (technicalFacts.some(function (item) { return hasMeaningfulJobData(item.value); }) || timeline.length ? '<details class="endpoint-job-drawer-section"><summary>Identificacao tecnica e diagnostico</summary>' + technicalSection + (timeline.length ? '<h4>Timeline</h4><p>' + escapeHtml(timeline.join(" -> ")) + '</p>' : '') + '</details>' : '') +
            jobJsonSection("Payload sanitizado", job.payload) +
            jobJsonSection("Resultado sanitizado", job.resultJson) +
            (hasMeaningfulJobData(job.stdout) ? '<details class="endpoint-job-drawer-section"><summary>Stdout</summary><pre>' + escapeHtml(job.stdout) + '</pre></details>' : '') +
            (hasMeaningfulJobData(job.stderr) ? '<details class="endpoint-job-drawer-section"><summary>Stderr</summary><pre>' + escapeHtml(job.stderr) + '</pre></details>' : '') +
            '<div class="event-drawer-actions"><button type="button" data-copy-job-details="' + escapeHtml(job.id) + '">Copiar detalhes tecnicos</button>' + staleAction + '<button type="button" data-refresh-endpoint>Atualizar lista</button></div>');
    }

    function copyText(value) {
        if (operational && typeof operational.copyText === "function") {
            return operational.copyText(value);
        }
        return navigator.clipboard.writeText(value);
    }

    function handleJobCopy(id) {
        const job = findJob(id);
        if (!job) return;
        copyText([job.name, job.command, job.stdout, job.stderr].filter(Boolean).join("\n")).then(function () {
            showToast("Saida da tarefa copiada.");
        }).catch(function () {
            showToast("Nao foi possivel copiar a saida.");
        });
    }

    function handleJobDetailsCopy(id) {
        const job = findJob(id);
        if (!job) return;
        const details = job.__technicalDetails || {
            job_id: job.jobId || job.id,
            type: job.type,
            status: job.status,
            stage: job.stage,
            progress: jobProgress(job),
            payload: job.payload || {},
            result: job.resultJson || {},
            stdout: job.stdout || "",
            stderr: job.stderr || ""
        };
        copyText(JSON.stringify(details, null, 2)).then(function () {
            showToast("Detalhes tecnicos copiados.");
        }).catch(function () {
            showToast("Nao foi possivel copiar os detalhes.");
        });
    }

    function markJobFailed(id) {
        const job = findJob(id);
        if (!job) return;
        if (!window.confirm("Marcar este job como falha? O historico sera preservado e nenhuma acao sera enviada ao endpoint.")) return;
        const endpointId = root.dataset.endpointId || "";
        const body = new URLSearchParams();
        body.set("reason", "Marcado manualmente como falha pelo painel.");
        fetch("/api/endpoints/" + encodeURIComponent(endpointId) + "/jobs/" + encodeURIComponent(id) + "/mark-failed/", {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-CSRFToken": getCookie("csrftoken"),
                "Accept": "application/json"
            },
            body: body.toString()
        }).then(function (response) {
            return response.json().then(function (payload) {
                if (!response.ok) throw new Error(payload.detail || payload.error || "Nao foi possivel marcar o job como falha.");
                return payload;
            });
        }).then(function (payload) {
            showToast("Job marcado como falha.");
            if (payload.job && endpointDetail && endpointDetail.jobs) {
                endpointDetail.jobs = endpointDetail.jobs.map(function (item) {
                    return String(item.id) === String(payload.job.id) ? payload.job : item;
                });
                if (endpointDetail.activeJob && String(endpointDetail.activeJob.id) === String(payload.job.id)) endpointDetail.activeJob = null;
            }
            renderActivePanel();
            return reloadEndpoint(false);
        }).catch(function (error) {
            showToast(error.message || "Nao foi possivel marcar o job como falha.");
        });
    }

    root.addEventListener("submit", function (event) {
        const form = event.target.closest("[data-telemetry-form]");
        if (!form) return;
        event.preventDefault();
        const state = realEndpointPayload && realEndpointPayload.monitoring;
        if (!state || !state.compatible || !form.reportValidity()) return;
        if (!window.confirm("Aplicar esta configuracao de telemetria pelo agente?")) return;
        const fields = form.elements;
        const configuration = {
            telemetryEnabled: fields.telemetryEnabled.checked,
            telemetrySampleSeconds: Number(fields.telemetrySampleSeconds.value),
            telemetryFlushSeconds: Number(fields.telemetryFlushSeconds.value)
        };
        const submit = form.querySelector('[type="submit"]');
        submit.disabled = true;
        createRealJob("configure_telemetry", { configuration: configuration }).then(function () {
            showToast("Configuracao enfileirada. Aguardando confirmacao do agente.");
            schedulePolling();
            return reloadEndpoint(false);
        }).catch(function (error) {
            showToast(error.message);
            submit.disabled = false;
        });
    });

    root.addEventListener("click", function (event) {
        const tab = event.target.closest("[data-endpoint-tab]");
        if (tab) {
            activateTab(tab.dataset.endpointTab);
            return;
        }

        const policyRun = event.target.closest('[data-endpoint-policy-run]');
        if (policyRun) {
            event.preventDefault();
            runEndpointPolicy(policyRun.dataset.endpointPolicyRun || '', policyRun);
            return;
        }

        const tabJump = event.target.closest("[data-endpoint-tab-jump]");
        if (tabJump) {
            activateTab(tabJump.dataset.endpointTabJump);
            return;
        }

        const menuToggle = event.target.closest("[data-remote-menu-toggle]");
        if (menuToggle) {
            event.stopPropagation();
            const menu = menuToggle.parentElement.querySelector(".endpoint-remote-popover");
            if (!menu) return;
            const willOpen = menu.hidden;
            root.querySelectorAll(".endpoint-remote-popover").forEach(function (item) { item.hidden = true; });
            menu.hidden = !willOpen;
            return;
        }

        const action = event.target.closest("[data-endpoint-action]");
        if (action) {
            event.preventDefault();
            runEndpointAction(action.dataset.endpointAction || "execute_check", action);
            root.querySelectorAll(".endpoint-remote-popover").forEach(function (item) { item.hidden = true; });
            return;
        }

        const cancelUninstall = event.target.closest("[data-cancel-uninstall]");
        if (cancelUninstall) {
            event.preventDefault();
            const cancelMode = String(cancelUninstall.dataset.cancelUninstallMode || "uninstall").toLowerCase();
            const confirmed = window.confirm(
                cancelMode === "purge"
                    ? "Cancelar esta solicitacao de purge?\nA operacao nao sera executada quando o endpoint voltar a ficar online."
                    : "Cancelar esta solicitacao de desinstalacao?\nO agente nao sera removido quando voltar a ficar online."
            );
            if (!confirmed) return;
            cancelUninstallRequest(cancelUninstall.dataset.cancelUninstall).then(function () {
                showToast(cancelMode === "purge" ? "Purge cancelado." : "Desinstalacao cancelada.");
                return reloadEndpoint(false);
            }).catch(function (error) {
                showToast(error.message || "Nao foi possivel cancelar a desinstalacao.");
            });
            return;
        }

        const refresh = event.target.closest("[data-refresh-endpoint]");
        if (refresh) {
            reloadEndpoint(false).then(function () {
                showToast("Dados atualizados.");
            });
            return;
        }

        const softwareSelect = event.target.closest("[data-select-software]");
        if (softwareSelect) {
            selectedSoftwareIndex = Number(softwareSelect.dataset.selectSoftware);
            selectedSoftwareKey = softwareSelectionKey((endpointDetail && endpointDetail.software || [])[selectedSoftwareIndex]);
            renderActivePanel();
            activateTab(activeTab);
            const selectedButton = root.querySelector('[data-select-software="' + selectedSoftwareIndex + '"]');
            if (selectedButton) selectedButton.focus();
            return;
        }

        if (event.target.closest("[data-software-clear]")) {
            selectedSoftwareIndex = -1;
            selectedSoftwareKey = "";
            renderActivePanel();
            activateTab(activeTab);
            return;
        }

        const softwareReconcile = event.target.closest("[data-software-reconcile]");
        if (softwareReconcile) {
            const provider = window.NightOwlInstalledSoftwareOperations;
            const detail = endpointDetail || {};
            const endpointUuid = String(root.dataset.endpointId || detail.id || "");
            const machineId = exactEndpointMachineId(detail.agent);
            if (!provider || typeof provider.reconcile !== "function" || !endpointUuid) {
                showToast("Reconciliação indisponível: o serviço de operações por inventário ainda não foi integrado.");
                return;
            }
            const operationId = softwareReconcile.dataset.softwareReconcile;
            if (!operationId || !window.confirm("Reconciliar o resultado desta operação usando o inventário atual de " + (detail.hostname || "este endpoint") + "?\n\nUUID: " + endpointUuid + "\nMachine ID: " + (machineId || "não informado") + "\n\nA reconciliação é somente leitura.")) return;
            softwareReconcile.disabled = true;
            Promise.resolve(provider.reconcile({endpointUuid:endpointUuid, machineId:machineId, operationId:operationId}))
                .then(function () { return reloadEndpoint(false); })
                .then(function () { showToast("Reconciliação registrada. Consulte o histórico da operação."); })
                .catch(function (error) { softwareReconcile.disabled = false; showToast(error.message || "Não foi possível reconciliar a operação."); });
            return;
        }

        const softwareOperation = event.target.closest("[data-software-operation]");
        if (softwareOperation) {
            const detail = endpointDetail || {};
            const endpointUuid = String(root.dataset.endpointId || detail.id || "");
            const machineId = exactEndpointMachineId(detail.agent);
            const provider = window.NightOwlInstalledSoftwareOperations;
            const item = (detail.software || [])[Number(softwareOperation.dataset.softwareIndex)];
            const management = asObject(item && item.management);
            const operation = String(softwareOperation.dataset.softwareOperation || "");
            const operationInfo = asObject(asObject(management.operations || (item && item.operations))[operation]);
            if (!item || !endpointUuid || operationInfo.available !== true || !provider || typeof provider.request !== "function" || typeof provider.watch !== "function") {
                showToast("Operação indisponível: o servidor ainda não fornece autorização e despacho para este item do inventário.");
                return;
            }
            if (String(detail.id || endpointUuid) !== endpointUuid) {
                showToast("A identidade do endpoint mudou. Atualize a tela antes de solicitar a operação.");
                return;
            }
            const target = operationInfo.target || management.target || null;
            if (!target) {
                showToast("O servidor não forneceu uma referência inequívoca do item instalado.");
                return;
            }
            const confirmation = "Desinstalar “" + (item.name || "programa sem nome") + "” de “" + (detail.hostname || "endpoint") + "”?\n\nUUID: " + endpointUuid + "\nMachine ID: " + (machineId || "não informado") + "\nVersão inventariada: " + (item.version || "não informada") + "\n\nO NightOwl enviará somente a referência tipada do item. Comandos de desinstalação coletados do inventário não serão executados.";
            if (!window.confirm(confirmation)) return;
            const requestId = window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : "sw-" + Date.now() + "-" + Math.random().toString(16).slice(2);
            softwareOperation.disabled = true;
            const resultNode = root.querySelector("[data-software-operation-result]");
            if (resultNode) resultNode.textContent = "Solicitando confirmação do servidor…";
            Promise.resolve(provider.request({operation:operation, endpointUuid:endpointUuid, machineId:machineId, target:target, requestId:requestId}))
                .then(function (result) {
                    if (!result || !result.job_id) throw new Error("O servidor não confirmou um job persistido.");
                    if (resultNode) resultNode.textContent = "Job " + result.job_id + " · " + (result.status_label || result.status || "aguardando agente");
                    return Promise.resolve(provider.watch({endpointUuid:endpointUuid, jobId:result.job_id, onUpdate:function (state) {
                        if (resultNode) resultNode.textContent = "Job " + result.job_id + " · " + (state.status_label || state.status || "em acompanhamento") + (state.result_label ? " · " + state.result_label : "");
                    }})).then(function () { return reloadEndpoint(false); });
                })
                .then(function () { showToast("Solicitação registrada; o resultado será confirmado pelo job e pelo inventário atualizado."); })
                .catch(function (error) { softwareOperation.disabled = false; if (resultNode) resultNode.textContent = error.message || "A solicitação não foi confirmada."; });
            return;
        }

        const softwareCat = event.target.closest("[data-software-category]");
        if (softwareCat) {
            softwareCategory = softwareCat.dataset.softwareCategory || "all";
            selectedSoftwareIndex = -1;
            selectedSoftwareKey = "";
            renderActivePanel();
            activateTab(activeTab);
            return;
        }

        const softwareRiskButton = event.target.closest("[data-software-risk]");
        if (softwareRiskButton) {
            softwareRisk = softwareRiskButton.dataset.softwareRisk || "all";
            selectedSoftwareIndex = -1;
            selectedSoftwareKey = "";
            renderActivePanel();
            activateTab(activeTab);
            return;
        }

        const activityButton = event.target.closest("[data-activity-category]");
        if (activityButton) {
            activityCategory = activityButton.dataset.activityCategory || "all";
            renderActivePanel();
            activateTab(activeTab);
            return;
        }

        const eventRow = event.target.closest("[data-open-event]");
        if (eventRow) {
            openEventDrawer(eventRow.dataset.openEvent);
            return;
        }

        const terminalOpen = event.target.closest("[data-open-terminal-session]");
        if (terminalOpen) {
            openTerminalSessionDrawer(terminalOpen.dataset.openTerminalSession);
            return;
        }

        const jobOpen = event.target.closest("[data-open-job]");
        if (jobOpen) {
            openJobDrawer(jobOpen.dataset.openJob);
            return;
        }

        const jobCopy = event.target.closest("[data-copy-job]");
        if (jobCopy) {
            handleJobCopy(jobCopy.dataset.copyJob);
            return;
        }

        const jobDetailsCopy = event.target.closest("[data-copy-job-details]");
        if (jobDetailsCopy) {
            handleJobDetailsCopy(jobDetailsCopy.dataset.copyJobDetails);
            return;
        }

        const markFailed = event.target.closest("[data-mark-job-failed]");
        if (markFailed) {
            markJobFailed(markFailed.dataset.markJobFailed);
            return;
        }

    });

    root.addEventListener("input", function (event) {
        const input = event.target.closest("[data-software-search]");
        if (!input) return;
        softwareSearch = input.value || "";
        selectedSoftwareIndex = -1;
        selectedSoftwareKey = "";
        renderActivePanel();
        activateTab(activeTab);
        const next = root.querySelector("[data-software-search]");
        if (next) {
            next.focus();
            next.setSelectionRange(next.value.length, next.value.length);
        }
    });

    document.addEventListener("click", function (event) {
        if (!event.target.closest(".endpoint-remote-menu")) {
            root.querySelectorAll(".endpoint-remote-popover").forEach(function (item) { item.hidden = true; });
        }
        if (drawer && drawer.classList.contains("is-open") && !event.target.closest("[data-endpoint-drawer]") && !event.target.closest("[data-open-event]") && !event.target.closest("[data-open-job]") && !event.target.closest("[data-open-terminal-session]")) {
            closeDrawer();
        }
    });

    document.addEventListener("keydown", function (event) {
        if (!drawer || !drawer.classList.contains("is-open")) return;
        if (event.key === "Escape") {
            closeDrawer();
            return;
        }
        trapDrawerFocus(event);
    });

    document.querySelectorAll("[data-copy]").forEach(function (button) {
        button.addEventListener("click", function () {
            const value = button.getAttribute("data-copy") || "";
            if (!value.trim()) {
                showToast("Valor indisponivel para copia.");
                return;
            }
            copyText(value).then(function () {
                showToast("Valor copiado.");
            }).catch(function () {
                showToast("Nao foi possivel copiar.");
            });
        });
    });

    document.querySelectorAll("[data-endpoint-drawer-close], [data-endpoint-drawer-backdrop]").forEach(function (button) {
        button.addEventListener("click", closeDrawer);
    });

    document.addEventListener("click", function (event) {
        const copyDrawer = event.target.closest("[data-copy-drawer]");
        if (!copyDrawer || !drawerBody) return;
        copyText(drawerBody.textContent || "").then(function () {
            showToast("Detalhes copiados.");
        }).catch(function () {
            showToast("Nao foi possivel copiar.");
        });
    });

    document.addEventListener("click", function (event) {
        const jobDetailsCopy = event.target.closest("[data-copy-job-details]");
        if (jobDetailsCopy && !root.contains(jobDetailsCopy)) {
            handleJobDetailsCopy(jobDetailsCopy.dataset.copyJobDetails);
        }
        const markFailed = event.target.closest("[data-mark-job-failed]");
        if (markFailed && !root.contains(markFailed)) {
            markJobFailed(markFailed.dataset.markJobFailed);
        }
    });

    document.addEventListener("click", function (event) {
        const refresh = event.target.closest("[data-refresh-endpoint]");
        if (!refresh || root.contains(refresh)) return;
        reloadEndpoint(false).then(function () {
            showToast("Dados atualizados.");
        });
    });

    document.addEventListener("click", function (event) {
        if (root.contains(event.target)) return;
        const jobCopy = event.target.closest("[data-copy-job]");
        if (jobCopy) {
            handleJobCopy(jobCopy.dataset.copyJob);
            return;
        }
    });

    root.querySelectorAll("a[href*='tickets']").forEach(function (link) {
        link.addEventListener("click", function (event) {
            event.preventDefault();
            runEndpointAction("create_ticket");
        });
    });

    ["nightowl:job-created", "nightowl:job-updated", "nightowl:event-created", "nightowl:alert-updated"].forEach(function (eventName) {
        window.addEventListener(eventName, function () {
            window.setTimeout(reloadEndpoint, 140);
        });
    });

    reloadEndpoint(false);
}());
