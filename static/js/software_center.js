(function () {
    "use strict";

    var root = document.querySelector("[data-software-root]");
    if (!root) return;

    var inventory = [];
    var packages = [];
    var packageDetailsCurrent = null;
    var summary = {};
    var activeTab = "inventory";
    var inventoryLoaded = false;
    var packagesLoaded = false;
    var publishersLoaded = false;
    var inventoryState = root.querySelector("[data-software-inventory-state]");
    var packagesState = root.querySelector("[data-software-packages-state]");
    var inventoryList = root.querySelector("[data-software-inventory]");
    var packageList = root.querySelector("[data-software-packages]");
    var publisherList = root.querySelector("[data-publishers-list]");
    var publisherState = root.querySelector("[data-publishers-state]");
    var publisherData = null;
    var drawer = root.querySelector("[data-software-drawer]");
    var drawerBackdrop = root.querySelector("[data-software-drawer-backdrop]");
    var operationOptions = null;
    var operationRequestId = '';
    var manualOperationsInitialized = false;
    var operationOptionsRequestSequence = 0;

    function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (char) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char];
        });
    }

    function date(value) {
        if (!value) return "Não informado";
        var parsed = new Date(value);
        return Number.isNaN(parsed.getTime()) ? "Não informado" : parsed.toLocaleString("pt-BR");
    }

    function size(value) {
        if (value == null) return "Não informado";
        var units = ["B", "KB", "MB", "GB", "TB"];
        var amount = Number(value);
        var index = 0;
        while (amount >= 1024 && index < units.length - 1) { amount /= 1024; index += 1; }
        return amount.toLocaleString("pt-BR", { maximumFractionDigits: 1 }) + " " + units[index];
    }

    function icon(name) { return '<i data-lucide="' + esc(name) + '"></i>'; }
    function icons() { if (window.lucide && window.lucide.createIcons) window.lucide.createIcons(); }

    function setState(node, message, kind) {
        if (!node) return;
        node.textContent = message;
        node.dataset.state = kind || "info";
        node.hidden = !message;
    }

    function summaryCards() {
        var node = root.querySelector("[data-software-summary]");
        if (!node) return;
        node.innerHTML = [
            ["Aplicativos encontrados", summary.software_count || 0, "boxes"],
            ["Instalações observadas", summary.install_count || 0, "monitor"],
            ["Endpoints sem inventário", summary.without_inventory_count || 0, "database-zap"],
            ["Endpoints com dados antigos", summary.stale_endpoint_count || 0, "clock-3"]
        ].map(function (item) {
            return '<article class="software-summary-card"><span>' + icon(item[2]) + esc(item[0]) + '</span><strong>' + esc(item[1]) + '</strong></article>';
        }).join("");
        icons();
    }

    function filteredInventory() {
        var query = (root.querySelector("[data-software-search]").value || "").trim().toLocaleLowerCase("pt-BR");
        var freshness = root.querySelector("[data-software-freshness]").value;
        return inventory.filter(function (item) {
            var text = [item.name, item.publisher, (item.versions || []).join(" "), (item.endpoints || []).map(function (entry) { return entry.hostname; }).join(" ")].join(" ").toLocaleLowerCase("pt-BR");
            if (query && !text.includes(query)) return false;
            if (freshness === "current" && !item.current_count) return false;
            if (freshness === "stale" && !item.stale_count) return false;
            if (freshness === "unknown" && !item.unknown_count) return false;
            return true;
        });
    }

    function renderInventory() {
        if (!inventoryLoaded) return;
        var rows = filteredInventory();
        if (!rows.length) {
            setState(inventoryState, inventory.length ? "Nenhum software corresponde aos filtros." : "Ainda não há inventário de software recebido dos endpoints.", "empty");
            inventoryList.innerHTML = "";
            return;
        }
        setState(inventoryState, "", "");
        inventoryList.innerHTML = rows.map(function (item, index) {
            var versions = item.versions && item.versions.length ? item.versions.map(esc).join(", ") : "Versão não informada";
            return '<article class="software-collected-card" data-inventory-index="' + index + '">' +
                '<div class="software-collected-main"><div><h2>' + esc(item.name) + '</h2><p>' + esc(item.publisher || "Fabricante não informado") + '</p></div><button type="button" class="software-details-link" data-software-details="' + index + '">Ver endpoints ' + icon("arrow-up-right") + '</button></div>' +
                '<dl class="software-collected-facts"><div><dt>Versões</dt><dd>' + versions + '</dd></div><div><dt>Máquinas</dt><dd>' + esc(item.endpoint_count) + '</dd></div><div><dt>Inventário</dt><dd><span class="freshness-pill current">' + esc(item.current_count || 0) + ' atual(is)</span> <span class="freshness-pill stale">' + esc(item.stale_count || 0) + ' antigo(s)</span>' + (item.unknown_count ? ' <span class="freshness-pill unknown">' + esc(item.unknown_count) + ' desconhecido(s)</span>' : '') + '</dd></div></dl>' +
                '<p class="software-collected-date">Coletado em: ' + esc(date(item.latest_collected_at)) + ' · Recebido em: ' + esc(date(item.latest_seen_at)) + '</p>' +
                '</article>';
        }).join("");
        icons();
    }

    function statusLabel(value) {
        return { draft: "Rascunho", approved: "Aprovado", revoked: "Revogado", unknown: "Não verificada", valid: "Válida", invalid: "Inválida" }[value] || "Não informado";
    }

    function can(name) { return root.dataset["can" + name] === "true"; }
    function csrfToken() {
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : (root.querySelector("[name=csrfmiddlewaretoken]") || {}).value || "";
    }
    function packageUrl(id, suffix) {
        var marker = "00000000-0000-0000-0000-000000000000";
        return root.dataset.packageDetailBase.replace(marker, encodeURIComponent(id)) + (suffix || "");
    }
    function packageProfileUrl(id, approve) {
        var marker = "00000000-0000-0000-0000-000000000000";
        var base = approve ? root.dataset.packageProfileApproveBase : root.dataset.packageProfileBase;
        return base.replace(marker, encodeURIComponent(id));
    }
    var apiErrors = {
        forbidden: "Seu usuário não tem permissão para esta operação.", file_required: "Selecione um instalador MSI ou EXE.",
        friendly_name_required: "Informe o nome amigável.", upload_too_large: "O arquivo excede o limite configurado.",
        unsupported_extension: "Selecione um arquivo MSI ou EXE.", unrecognized_binary_format: "O conteúdo não corresponde a um MSI/EXE reconhecido.",
        extension_content_mismatch: "A extensão do arquivo não corresponde ao conteúdo detectado.", invalid_executable_header: "O arquivo EXE não contém um cabeçalho PE válido.",
        empty_file: "O arquivo está vazio.", invalid_filename: "O nome original do arquivo é inválido.",
        invalid_msi_compound_file: "O arquivo não contém a estrutura de diretório esperada para um MSI.",
        stale_revision: "Este cadastro foi alterado por outra pessoa. Recarregue os dados antes de tentar novamente.",
        package_in_use_by_active_operation: "O instalador está referenciado por uma operação ativa e não pode ser substituído ou removido.",
        package_has_operational_history: "O cadastro já foi utilizado. Ele não pode ser excluído; revogue-o para retirá-lo de uso.",
        artifact_missing_or_integrity_failed: "O arquivo armazenado está ausente ou não corresponde ao hash registrado.",
        artifact_approval_required: "Aprove primeiro o arquivo do pacote.", profile_binding_stale: "O perfil pertence a outro hash ou revisão do instalador; salve novamente antes de aprovar.",
        profile_or_artifact_integrity_failed: "O perfil ou o arquivo não passou na validação de integridade.",
        expected_version_required_or_invalid: "Informe uma versão esperada válida.", msi_arguments_not_supported: "MSI usa parâmetros fixos do Windows Installer neste incremento; argumentos arbitrários não são aceitos.",
        detection_product_code_mismatch: "A detecção MSI deve usar o ProductCode configurado na instalação.", registry_detection_invalid: "Informe a chave e o nome exato do aplicativo no registro de desinstalação.",
        detection_path_invalid: "O caminho de detecção deve estar sob uma pasta Windows permitida, sem traversal.", uninstall_path_invalid: "O caminho do desinstalador EXE deve usar uma raiz Windows permitida, sem traversal.",
        exe_profile_reapproval_required: "Atualize o perfil EXE para o contrato atual e aprove novamente antes de habilitar operações.",
        operation_profile_empty: "Configure pelo menos uma operação independente para salvar o perfil.",
        update_version_unverifiable: "A detecção por serviço não informa versão. Use Registro ou versão de arquivo para configurar atualização.",
        install_timeout_invalid: "O timeout de instalação deve estar entre 30 e 1800 segundos.", update_timeout_invalid: "O timeout de atualização deve estar entre 30 e 1800 segundos.", uninstall_timeout_invalid: "O timeout de desinstalação deve estar entre 30 e 1800 segundos.",
        service_detection_invalid: "Informe o nome interno do serviço e o estado esperado.", registry_detection_invalid: "Informe a chave exata HKLM, a visão e o nome do valor de versão.",
        agent_capability_unconfirmed: "O agente ainda não anuncia a capability versionada necessária; nenhum job foi criado.",
        software_dispatch_not_enabled: "Despacho de software permanece desabilitado neste incremento.",
        storage_unconfigured: "O armazenamento privado de instaladores ainda não foi configurado neste ambiente.", upload_limit_invalid: "O limite de upload não está configurado corretamente.",
        package_storage_failed: "Não foi possível armazenar o instalador. Tente novamente ou contate um administrador."
    };
    Object.assign(apiErrors, {
        endpoint_identity_invalid: 'A identidade do endpoint não passou na validação; nenhum job foi criado.',
        endpoint_offline: 'O endpoint está offline ou seu heartbeat está antigo; nenhum job foi criado.',
        endpoint_job_conflict: 'Já há um job ativo neste endpoint; aguarde a conclusão antes de iniciar outra operação.',
        package_not_approved: 'O pacote deixou de estar aprovado; nenhum job foi criado.',
        execution_profile_not_approved_for_artifact: 'O perfil aprovado não corresponde ao binário atual; nenhum job foi criado.',
        operation_not_configured: 'Esta operação não está configurada no perfil aprovado.',
        publisher_policy_not_current: 'A política de publishers do endpoint não está atual ou autorizada.',
        publisher_not_authorized_for_operation: 'O publisher não está autorizado para esta operação e endpoint.',
        artifact_integrity_failed: 'O hash ou tamanho do instalador não corresponde ao cadastro.',
        software_operation_global_capacity_reached: 'O limite de operações de software simultâneas foi atingido.',
        software_dispatch_not_enabled: 'O despacho individual de software está desabilitado por configuração.',
        agent_executor_not_supported: 'O agente não tem um executor compatível com este pacote.',
        request_id_conflict: 'Esta solicitação já foi usada para outra operação. Revise os dados e tente novamente.'
    });
    function requestJson(url, options) {
        options = options || {};
        var headers = Object.assign({ Accept: "application/json" }, options.headers || {});
        if (options.method && options.method !== "GET") headers["X-CSRFToken"] = csrfToken();
        var fetchOptions = Object.assign({}, options, { credentials: "same-origin", headers: headers });
        return fetch(url, fetchOptions).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (payload) {
                if (!response.ok) {
                    var error = new Error(apiErrors[payload.error] || (response.status === 403 ? "Acesso não autorizado." : "Falha ao processar a solicitação."));
                    error.status = response.status;
                    error.code = payload.error;
                    throw error;
                }
                return payload;
            });
        });
    }

    function publisherUrl(id, action) { return "/software/publishers/" + encodeURIComponent(id) + "/" + action + "/"; }
    function renderPublishers() {
        if (!publisherData || !publisherList) return;
        var replacementSelect = root.querySelector('[data-publisher-replacement]');
        if (replacementSelect) {
            var selectedReplacement = replacementSelect.value;
            replacementSelect.innerHTML = '<option value="">Cadastro inicial</option>' +
                (publisherData.publishers || []).map(function (item) {
                    return '<option value="' + esc(item.id) + '">' + esc(item.friendly_name) + ' · ' +
                        esc(item.fingerprint_sha256) + ' · ' + esc(item.status) + '</option>';
                }).join('');
            if ((publisherData.publishers || []).some(function (item) { return item.id === selectedReplacement; }))
                replacementSelect.value = selectedReplacement;
        }
        var canApprove = publisherData.permissions.can_approve;
        var canRevoke = publisherData.permissions.can_revoke;
        var canAssign = publisherData.permissions.can_assign;
        var canSync = publisherData.permissions.can_sync;
        publisherList.innerHTML = (publisherData.publishers || []).map(function (p) {
            var grants = (publisherData.grants || []).filter(function (g) { return g.publisher_id === p.id; });
            var grantIds = grants.map(function (g) { return g.id; });
            var audit = (publisherData.audit || []).filter(function (event) {
                var metadata = event.metadata || {};
                return metadata.publisher_id === p.id || grantIds.indexOf(metadata.grant_id) >= 0 ||
                    (Array.isArray(metadata.revoked_grant_ids) && metadata.revoked_grant_ids.some(function (id) { return grantIds.indexOf(id) >= 0; }));
            }).slice(0, 30).map(function (event) {
                return '<li><strong>' + esc(event.title) + '</strong><span>' + esc(event.actor || 'Sistema') + ' · ' + esc(date(event.created_at)) + '</span><small>' + esc(event.reason || 'Sem motivo registrado.') + '</small></li>';
            }).join('');
            var actionButtons = '';
            if (canApprove && p.status === 'draft') actionButtons += '<button class="refresh-button" data-publisher-action="approve" data-id="' + esc(p.id) + '">Aprovar certificado</button>';
            if (canRevoke && p.status !== 'revoked') actionButtons += '<button class="software-danger-button" data-publisher-action="revoke" data-id="' + esc(p.id) + '">Revogar</button>';
            var grantHtml = grants.map(function (g) {
                var scope = g.scope === 'global' ? 'Global' : 'Endpoint ' + (g.hostname || g.endpoint_uuid);
                var buttons = '';
                if (canApprove && g.status === 'draft') buttons += '<button class="refresh-button" data-grant-action="approve" data-id="' + esc(g.id) + '">Aprovar escopo</button>';
                if (canRevoke && g.status !== 'revoked') buttons += '<button class="software-danger-button" data-grant-action="revoke" data-id="' + esc(g.id) + '">Revogar escopo</button>';
                return '<li><span>' + esc(scope) + ' · ' + esc(g.operation_scopes.join(', ')) + ' · ' + esc(g.status) + '</span>' + buttons + '</li>';
            }).join('');
            var grantForm = canAssign && p.status === 'approved' ? '<form class="software-grant-form" data-grant-form="' + esc(p.id) + '"><label>Escopo <select name="scope"><option value="endpoint">Endpoints selecionados</option><option value="global">Global</option></select></label><label>Endpoints <select name="endpoint_ids" multiple>' + (publisherData.endpoints || []).map(function (e) { return '<option value="' + esc(e.id) + '">' + esc(e.hostname) + ' · ' + esc(e.machine_id) + '</option>'; }).join('') + '</select></label><fieldset><legend>Operações autorizadas</legend>' + ['msi:install','msi:update','msi:uninstall','exe:install','exe:update','exe:uninstall'].map(function (op) { return '<label><input type="checkbox" name="operation_scopes" value="' + op + '"> ' + op + '</label>'; }).join('') + '</fieldset><label>Motivo <input name="reason" maxlength="500" required></label><button class="refresh-button" type="submit">Criar escopo para aprovação</button></form>' : '';
            return '<article class="software-publisher-card"><header><div><h3>' + esc(p.friendly_name) + '</h3><span class="software-approval ' + esc(p.status) + '">' + esc(p.status) + '</span></div></header><dl class="software-detail-grid"><div><dt>Subject</dt><dd>' + esc(p.subject) + '</dd></div><div><dt>Issuer</dt><dd>' + esc(p.issuer) + '</dd></div><div><dt>Serial</dt><dd class="software-mono">' + esc(p.serial_number) + '</dd></div><div><dt>SHA-256</dt><dd class="software-mono">' + esc(p.fingerprint_sha256) + '</dd></div><div><dt>Validade</dt><dd>' + esc(date(p.not_before)) + ' – ' + esc(date(p.not_after)) + '</dd></div><div><dt>Revisão</dt><dd>' + (p.replaces_id ? 'Renova ' + esc(p.replaces_id) : 'Cadastro inicial') + '</dd></div><div><dt>Última alteração</dt><dd>' + esc(p.created_by || '—') + ' · ' + esc(p.reason || '—') + '</dd></div><div><dt>Aprovação</dt><dd>' + esc(p.approved_by || '—') + ' · ' + esc(date(p.approved_at)) + '</dd></div><div><dt>Revogação</dt><dd>' + esc(p.revoked_by || '—') + ' · ' + esc(date(p.revoked_at)) + '</dd></div></dl><div class="software-governance-actions">' + actionButtons + '</div><details><summary>Escopos e operações</summary><ul class="software-publisher-grants">' + (grantHtml || '<li>Nenhum escopo cadastrado.</li>') + '</ul>' + grantForm + '</details><details><summary>Histórico de alterações</summary><ul class="software-publisher-grants">' + (audit || '<li>Nenhuma alteração auditada.</li>') + '</ul></details></article>';
        }).join('') || '<div class="software-data-state">Nenhum publisher cadastrado. Não há dados demonstrativos.</div>';
        var endpointHtml = (publisherData.endpoints || []).map(function (e) {
            var s = e.policy_sync || {};
            var sync;
            if (!publisherData.permissions.can_sync) sync = '<span>Sem permissão de sincronização</span>';
            else if (!publisherData.policy_sync_enabled) sync = '<span>Sincronização desabilitada por configuração</span>';
            else if (!s.sync_capability_confirmed) sync = '<span>Capability do agente ausente, divergente ou expirada</span>';
            else sync = '<button class="refresh-button" data-sync-endpoint="' + esc(e.id) + '">Sincronizar</button>';
            return '<li><strong>' + esc(e.hostname) + '</strong><span>' + esc(e.machine_id) + '</span><span>Política: ' +
                esc(s.state || 'desconhecida') + ' · rev. ' + esc(s.sequence || '—') + '</span>' + sync + '</li>';
        }).join('');
        var history = (publisherData.revisions || []).map(function (revision) { return '<li><strong>' + esc(revision.hostname || revision.endpoint_uuid) + ' · revisão ' + esc(revision.sequence) + '</strong><span>' + esc(revision.status) + ' · SHA-256 ' + esc(revision.policy_sha256) + '</span><small>' + esc(date(revision.created_at)) + ' · expira ' + esc(date(revision.expires_at)) + (revision.failure_code ? ' · ' + esc(revision.failure_code) : '') + '</small></li>'; }).join('');
        publisherList.insertAdjacentHTML('beforeend', '<section class="software-publisher-sync"><h3>Sincronização por endpoint</h3><ul class="software-endpoint-list">' + (endpointHtml || '<li>Nenhum endpoint elegível.</li>') + '</ul><p class="software-readonly-note">Reconciliação pelo timer de manutenção existente: ' + (publisherData.policy_sync_enabled ? 'habilitada por configuração' : 'desabilitada; padrão seguro') + '. A política assinada não habilita operações MSI/EXE.</p><h3>Histórico de revisões de política</h3><ul class="software-publisher-grants">' + (history || '<li>Nenhuma revisão persistida.</li>') + '</ul></section>');
        setState(publisherState, '', ''); icons();
    }
    function loadPublishers() {
        if (!publisherList) return Promise.resolve();
        setState(publisherState, 'Carregando publishers, escopos e estado real dos endpoints…', 'loading');
        return requestJson(root.dataset.publishersUrl).then(function (data) { publisherData = data; publishersLoaded = true; renderPublishers(); })
            .catch(function (error) { setState(publisherState, error.message, 'error'); });
    }
    function publisherMutation(url, body) {
        return requestJson(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(loadPublishers);
    }

    function renderPackages() {
        if (!packagesLoaded) return;
        var count = root.querySelector("[data-software-package-count]");
        count.textContent = packages.length + (packages.length === 1 ? " pacote" : " pacotes");
        if (!packages.length) {
            setState(packagesState, "Nenhum instalador cadastrado. Use Adicionar arquivo de instalação para criar o primeiro rascunho.", "empty");
            packageList.innerHTML = "";
            return;
        }
        setState(packagesState, "", "");
        packageList.innerHTML = packages.map(function (pkg) {
            var label = pkg.approval_status === "approved" ? "Aprovado" : pkg.approval_status === "revoked" ? "Revogado" : "Rascunho";
            var profileLabel = { unconfigured: 'Perfil não configurado', draft: 'Perfil pendente de aprovação', approved: 'Perfil aprovado' }[pkg.execution_profile_status] || 'Perfil desconhecido';
            return '<article class="software-upload-card"><div class="software-upload-card-top">' + icon(pkg.package_type === "msi" ? "package-check" : "package") + '<span class="software-package-type">' + esc(String(pkg.package_type || "").toUpperCase()) + '</span><span class="software-approval ' + esc(pkg.approval_status) + '">' + esc(label) + '</span></div>' +
                '<h3><a href="/software/?tab=uploads&amp;package_id=' + encodeURIComponent(pkg.id) + '" data-package-details="' + esc(pkg.id) + '">' + esc(pkg.friendly_name) + '</a></h3>' +
                '<p class="software-original-name" title="' + esc(pkg.original_filename) + '">' + esc(pkg.original_filename || "Nome original não informado") + '</p>' +
                '<div class="software-upload-card-meta"><span>Versão: ' + esc(pkg.version || "Não informada") + '</span><span>Tamanho: ' + esc(size(pkg.size_bytes)) + '</span><span>' + esc(profileLabel) + '</span></div>' +
                (!pkg.has_file ? '<p class="software-package-warning">Cadastro antigo sem arquivo associado; substitua/anexe um arquivo antes de aprovar.</p>' : '') + '</article>';
        }).join("");
        icons();
    }

    function loadInventory() {
        setState(inventoryState, "Carregando inventário real…", "loading");
        return requestJson(root.dataset.inventoryUrl).then(function (payload) {
            inventory = Array.isArray(payload.items) ? payload.items : [];
            summary = payload.summary || {};
            inventoryLoaded = true;
            summaryCards();
            renderInventory();
        }).catch(function (error) {
            setState(inventoryState, error.message + " Tente novamente.", "error");
        });
    }

    function loadPackages() {
        setState(packagesState, "Carregando cadastros…", "loading");
        return requestJson(root.dataset.packagesUrl).then(function (payload) {
            packages = Array.isArray(payload.items) ? payload.items : [];
            packagesLoaded = true;
            renderPackages();
        }).catch(function (error) {
            setState(packagesState, error.message + " Tente novamente.", "error");
        });
    }

    function field(label, value, extra) {
        return '<div class="software-detail-field"><dt>' + esc(label) + '</dt><dd' + (extra ? ' class="' + extra + '"' : '') + '>' + esc(value || "Não informado") + '</dd></div>';
    }

    function showDrawer(kicker, title, subtitle, content) {
        root.querySelector("[data-software-drawer-kicker]").textContent = kicker;
        root.querySelector("[data-software-drawer-title]").textContent = title;
        root.querySelector("[data-software-drawer-subtitle]").textContent = subtitle;
        root.querySelector("[data-software-drawer-body]").innerHTML = content;
        drawer.hidden = false;
        drawer.setAttribute("aria-hidden", "false");
        drawer.classList.add("is-open");
        drawerBackdrop.hidden = false;
        document.body.classList.add("drawer-open");
        root.querySelector("[data-software-drawer-close]").focus();
        icons();
    }

    function closeDrawer() {
        drawer.setAttribute("aria-hidden", "true");
        drawer.hidden = true;
        drawer.classList.remove("is-open");
        drawerBackdrop.hidden = true;
        document.body.classList.remove("drawer-open");
    }

    function showInventoryDetails(index) {
        var item = filteredInventory()[index];
        if (!item) return;
        var endpoints = item.endpoints || [];
        var body = '<section class="software-detail-section"><h3>Informações coletadas</h3><dl class="software-detail-grid">' +
            field("Fabricante", item.publisher) + field("Versões encontradas", (item.versions || []).join(", ")) + field("Máquinas", item.endpoint_count) + field("Coleta mais recente", date(item.latest_collected_at)) + field("Recebido mais recentemente", date(item.latest_seen_at)) + '</dl></section>' +
            '<section class="software-detail-section"><h3>Endpoints relacionados (' + endpoints.length + ')</h3>' +
            (endpoints.length ? '<ul class="software-endpoint-list">' + endpoints.map(function (endpoint) {
                return '<li><a href="/endpoints/' + encodeURIComponent(endpoint.id) + '/">' + esc(endpoint.hostname) + '</a><span>' + esc(endpoint.version || "Versão não informada") + '</span><span class="freshness-pill ' + esc(endpoint.inventory_state) + '">' + (endpoint.inventory_state === "stale" ? "Antigo" : endpoint.inventory_state === "current" ? "Atual" : "Desconhecido") + '</span></li>';
            }).join("") + '</ul>' : '<p>Não há endpoints relacionados.</p>') + '</section>';
        showDrawer("Software coletado", item.name, item.publisher || "Fabricante não informado", body);
    }

    function formField(label, name, value, type, required, hint) {
        return '<label class="software-form-field"><span>' + esc(label) + (required ? ' <b>*</b>' : '') + '</span>' +
            (type === 'textarea' ? '<textarea name="' + esc(name) + '" maxlength="10000">' + esc(value || '') + '</textarea>' :
                '<input name="' + esc(name) + '" type="' + esc(type || 'text') + '" value="' + esc(value || '') + '"' + (required ? ' required' : '') + (type === 'file' ? ' accept=".msi,.exe,application/octet-stream"' : '') + '>') +
            (hint ? '<small>' + esc(hint) + '</small>' : '') + '</label>';
    }

    function selectField(label, name, value, choices, hint) {
        return '<label class="software-form-field"><span>' + esc(label) + '</span><select name="' + esc(name) + '">' + choices.map(function (choice) {
            return '<option value="' + esc(choice[0]) + '"' + (choice[0] === value ? ' selected' : '') + '>' + esc(choice[1]) + '</option>';
        }).join('') + '</select>' + (hint ? '<small>' + esc(hint) + '</small>' : '') + '</label>';
    }

    function profileArray(profile, section, field) {
        var value = profile && profile[section] && profile[section][field];
        return JSON.stringify(Array.isArray(value) ? value : [], null, 2);
    }

    function exeOperationFields(label, name, profile, uninstall) {
        profile = profile || {};
        var prefix = name + '_';
        var path = uninstall ? formField('Executável de desinstalação (raiz de máquina)', prefix + 'executable_path', profile.executable_path || '', 'text', false,
            'Caminho explícito sob ProgramFiles, ProgramFiles(x86) ou ProgramData; nunca usa UninstallString do inventário.') : '';
        return '<fieldset class="software-exe-operation"><legend><label class="software-profile-toggle"><input type="checkbox" name="' + name + '_enabled"' + (profile.method ? ' checked' : '') + '> Configurar ' + esc(label) + '</label></legend>' +
            path + formField('Argumentos documentados pelo fabricante (array JSON)', prefix + 'arguments', JSON.stringify(profile.arguments || [], null, 2), 'textarea', false,
                'Cada elemento é passado como argumento separado; não existe flag silenciosa universal.') +
            formField('Timeout (segundos)', prefix + 'timeout_seconds', profile.timeout_seconds || 600, 'number', false, 'Limite validado: 30 a 1800 segundos.') +
            formField('Códigos de saída aceitos (array JSON)', prefix + 'accepted_exit_codes', JSON.stringify(profile.accepted_exit_codes || [0], null, 2), 'textarea', false,
                'O código não comprova sucesso; a detecção pós-execução também precisa confirmar o estado.') +
            formField('Códigos que indicam reboot pendente (array JSON)', prefix + 'reboot_exit_codes', JSON.stringify(profile.reboot_exit_codes || [], null, 2), 'textarea', false,
                'Devem ser subconjunto dos códigos aceitos. O agente nunca reinicia automaticamente.') + '</fieldset>';
    }

    function legacyDetectionChecks(profile, packageType) {
        var detection = profile && profile.detection || {};
        if (profile && profile.schema_version === 3 && detection.mode === 'all' && Array.isArray(detection.checks))
            return detection.checks.slice(0, 4);
        if (profile && profile.schema_version === 2) {
            if (detection.method === 'registry_value') return [{method:'registry_value', hive:detection.hive || 'HKLM', view:detection.view || 'registry64', key:detection.key || '', value_name:detection.value_name || ''}];
            if (detection.method === 'file_version') return [{method:'file_version', path:detection.path || '', version_field:detection.version_field || 'product_version'}];
            if (detection.method === 'windows_service') return [{method:'windows_service', service_name:detection.service_name || '', expected_status:detection.expected_status || 'any'}];
        }
        if (detection.method === 'msi_product_code') return [{method:'msi_product_code', product_code:detection.product_code || (profile.install || {}).product_code || ''}];
        if (detection.method === 'registry_uninstall') return [{method:'registry_uninstall', registry_key:detection.registry_key || '', display_name:detection.display_name || ''}];
        if (detection.method === 'file_version') return [{method:'file_version', path:detection.path || '', version_field:'product_version'}];
        if (packageType === 'msi' && (profile.install || {}).product_code)
            return [{method:'msi_product_code', product_code:profile.install.product_code}];
        return [];
    }

    function profileForForm(pkg) {
        var current = pkg.execution_profile && typeof pkg.execution_profile === 'object' ? pkg.execution_profile : {};
        var profile = Object.assign({}, current);
        var checks = legacyDetectionChecks(current, pkg.package_type);
        var supportedDetectionMethods = pkg.package_type === 'msi'
            ? ['msi_product_code', 'registry_uninstall', 'registry_value', 'file_version']
            : ['registry_uninstall', 'registry_value', 'file_version', 'windows_service'];
        profile.detection = {mode:'all', checks:checks.filter(function (check) {
            return supportedDetectionMethods.includes(check.method);
        })};
        var expectedMethods = pkg.package_type === 'msi'
            ? {install:'msi', update:'msi_upgrade', uninstall:'msi_product_code'}
            : {install:'exe', update:'vendor_exe', uninstall:'vendor_exe'};
        var savedOperations = ['install', 'update', 'uninstall'];
        profile.incompatible_saved_methods = false;
        savedOperations.forEach(function (operation) {
            var saved = current[operation];
            if (!saved) return;
            if (saved.method !== expectedMethods[operation]) {
                profile[operation] = null;
                profile.incompatible_saved_methods = true;
            }
        });
        if (current.schema_version !== 3) profile.schema_version = 3;
        if (!Object.prototype.hasOwnProperty.call(current, 'install')) profile.install = pkg.package_type === 'msi' ? {method:'msi', arguments:[], product_code:''} : null;
        return profile;
    }

    function detectionCheckRow(check, packageType, index) {
        check = check || {};
        var methods = packageType === 'msi' ? [
            ['msi_product_code', 'ProductCode MSI'], ['registry_uninstall', 'Registro de desinstalação'],
            ['registry_value', 'Valor exato no Registro'], ['file_version', 'Versão de arquivo']
        ] : [
            ['registry_uninstall', 'Registro de desinstalação'], ['registry_value', 'Valor exato no Registro'],
            ['file_version', 'Versão de arquivo'], ['windows_service', 'Serviço Windows']
        ];
        var method = methods.some(function (option) { return option[0] === check.method; }) ? check.method : methods[0][0];
        var controls = '';
        if (method === 'msi_product_code') {
            controls = formField('ProductCode exato', 'check_product_code', check.product_code || '', 'text', true, 'GUID do produto MSI; não é inferido de hostname ou versão.');
        } else if (method === 'registry_uninstall') {
            controls = formField('Subchave exata em Uninstall', 'check_registry_key', check.registry_key || '', 'text', true, 'Subchave sob SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall; sem curingas.') +
                formField('Nome de exibição exato', 'check_display_name', check.display_name || '', 'text', true, '') +
                formField('Publisher (opcional)', 'check_publisher', check.publisher || '', 'text', false, 'Quando preenchido, também precisa corresponder.');
        } else if (method === 'registry_value') {
            controls = selectField('Visão do Registro', 'check_view', check.view || 'registry64', [['registry64','64 bits'],['registry32','32 bits']], '') +
                formField('Chave HKLM exata', 'check_key', check.key || '', 'text', true, 'Sem curingas.') +
                formField('Nome do valor', 'check_value_name', check.value_name || '', 'text', true, 'O valor precisa ser string.');
        } else if (method === 'file_version') {
            controls = formField('Caminho do executável', 'check_path', check.path || '', 'text', true, 'Use uma raiz de máquina permitida; sem traversal.') +
                selectField('Campo de versão', 'check_version_field', check.version_field || 'product_version', [['product_version','ProductVersion'],['file_version','FileVersion']], 'Escolha o campo efetivamente publicado pelo fornecedor.');
        } else {
            controls = formField('Nome interno do serviço', 'check_service_name', check.service_name || '', 'text', true, 'Nome SCM exato; não use nome de exibição.') +
                selectField('Estado esperado', 'check_expected_status', check.expected_status || 'any', [['any','Presente em estado estável'],['running','Em execução'],['stopped','Parado']], 'Não comprova versão.');
        }
        return '<fieldset class="software-profile-evidence-row" data-detection-check-row><legend>Evidência ' + (index + 1) + '</legend>' +
            selectField('Tipo de evidência', 'check_method', method, methods, '') + controls +
            (index > 0 ? '<button class="software-danger-button" type="button" data-remove-detection-check>Remover evidência</button>' : '') + '</fieldset>';
    }

    function detectionChecksEditor(profile, packageType) {
        var checks = profile.detection && Array.isArray(profile.detection.checks) ? profile.detection.checks : [];
        var html = '<section class="software-profile-detection"><h4>Identidade e detecção do instalado</h4>' +
            '<p class="software-readonly-note">Todas as evidências cadastradas precisam corresponder. Use de uma a quatro regras exatas; não são executados scripts nem UninstallString do inventário.</p>' +
            '<div data-detection-check-list>' + (checks.length ? checks.map(function (check, index) { return detectionCheckRow(check, packageType, index); }).join('') :
                detectionCheckRow({method:packageType === 'msi' ? 'msi_product_code' : 'registry_uninstall'}, packageType, 0)) + '</div>' +
            '<button class="refresh-button" type="button" data-add-detection-check>Adicionar evidência</button></section>';
        return html;
    }

    function commonProfileTail(pkg, profile) {
        return detectionChecksEditor(profile, pkg.package_type) +
            formField('Versão esperada do produto instalado (opcional)', 'expected_version', profile.expected_version || '', 'text', false,
                'Deixe vazia para software sem versão ou para instalação/remoção verificada por identidade e presença. Atualização exige alvo. Versões numéricas como 6.7.2 e 6.7.2.0 são equivalentes; sufixos permanecem exatos.') +
            selectField('Comportamento se exigir reinicialização', 'reboot_behavior', profile.reboot_behavior || 'defer_to_policy', [['report_only', 'Registrar como pendente; não reiniciar'], ['defer_to_policy', 'Delegar à política de reboot'], ['require_operator', 'Aguardar decisão do operador']], '') +
            formField('Motivo da alteração', 'reason', '', 'text', true, 'Obrigatório para auditoria e nova aprovação.') +
            '<p class="software-package-warning">Salvar cria um rascunho v3 e invalida a aprovação anterior. Revise cada evidência e aprove o perfil novamente antes de uma operação futura.</p>' +
            '<div class="software-form-message" data-form-message role="status"></div><button class="refresh-button" type="submit">Salvar perfil v3 como rascunho</button>';
    }

    function exeProfileForm(pkg, profile) {
        var install = profile.install || {};
        var update = profile.update || {};
        var uninstall = profile.uninstall || {};
        return '<form class="software-editor-form" data-package-form="profile">' +
            '<input type="hidden" name="revision" value="' + esc(pkg.revision) + '">' +
            exeOperationFields('instalação', 'install', install, false) +
            exeOperationFields('atualização', 'update', update, false) +
            exeOperationFields('desinstalação', 'uninstall', uninstall, true) +
            commonProfileTail(pkg, profile) + '</form>';
    }

    function executionProfileSection(pkg) {
        var savedProfile = pkg.execution_profile || {};
        var profile = profileForForm(pkg);
        var msi = pkg.package_type === 'msi';
        var state = pkg.execution_profile_status || 'unconfigured';
        var stateText = { unconfigured: 'Não configurado', draft: 'Rascunho — requer aprovação do perfil', approved: 'Aprovado' }[state] || 'Desconhecido';
        var readiness = pkg.operation_readiness || {};
        var operations = [['install', 'Instalação'], ['update', 'Atualização'], ['uninstall', 'Desinstalação']].map(function (item) {
            var configured = !!readiness[item[0]];
            return '<li><strong>' + item[1] + ':</strong> ' + (configured ? 'Perfil aprovado' : 'Não configurada ou requer aprovação') + '</li>';
        }).join('');
        var body = '<section class="software-detail-section software-execution-profile"><h3>Configuração de execução</h3>' +
            '<p class="software-profile-state" data-profile-state="' + esc(state) + '">' + esc(stateText) +
            (pkg.profile_binding_current === false && pkg.execution_profile_sha256 ? ' · Perfil vinculado a outro arquivo/revisão' : '') + '</p>' +
            (profile.incompatible_saved_methods ? '<p class="software-package-warning">O perfil histórico contém operações de outro tipo de instalador. O histórico foi preservado; configure e salve um novo rascunho compatível antes de aprovar.</p>' : '') +
            (savedProfile.schema_version ? '<p class="software-readonly-note">Contrato salvo: perfil v' + esc(savedProfile.schema_version) + (savedProfile.schema_version < 3 ? ' · compatível; ao editar e salvar, será criado rascunho v3' : '') + '</p>' : '') +
            '<dl class="software-profile-operations"><div><dt>Operações preparadas</dt><dd><ul>' + operations + '</ul></dd></div></dl>' +
            '<p class="software-package-warning">Operações manuais autorizadas ficam na aba Operação manual e nas ações do endpoint. A disponibilidade depende da capability atual, publisher vigente, identidade e validação final do servidor.</p>';
        if (!pkg.has_file) {
            body += '<p class="software-readonly-note">Anexe primeiro um instalador válido. O perfil deve ser vinculado ao hash e à revisão do binário atual.</p>';
        } else if (can('ConfigureProfile')) {
            if (!msi) body += exeProfileForm(pkg, profile);
            else {
            var install = profile.install || {};
            var update = profile.update || {};
            var uninstall = profile.uninstall || {};
            body += '<form class="software-editor-form" data-package-form="profile">' +
                '<input type="hidden" name="revision" value="' + esc(pkg.revision) + '">' +
                '<fieldset class="software-exe-operation"><legend><label class="software-profile-toggle"><input type="checkbox" name="install_enabled"' + (install.method || !savedProfile.schema_version ? ' checked' : '') + '> Configurar instalação</label></legend>' +
                formField('ProductCode MSI', 'product_code', install.product_code || '', 'text', false, 'GUID detectado no pacote pode ser copiado como sugestão. Revise antes de salvar.') + '</fieldset>' +
                '<label class="software-profile-toggle"><input type="checkbox" name="update_enabled"' + (update ? ' checked' : '') + '> Configurar atualização MSI</label><p class="software-readonly-note">A atualização exige uma versão alvo e permanece limitada ao MSI aprovado.</p>' +
                '<label class="software-profile-toggle"><input type="checkbox" name="uninstall_enabled"' + (uninstall ? ' checked' : '') + '> Configurar remoção MSI</label>' +
                formField('ProductCode MSI para remover', 'uninstall_product_code', uninstall.product_code || install.product_code || '', 'text', false, 'Não executa strings UninstallString do inventário.') +
                commonProfileTail(pkg, profile) + '</form>';
            }
        } else {
            body += '<p class="software-readonly-note">Seu usuário pode consultar o perfil, mas não configurá-lo.</p>';
        }
        if (pkg.has_file && can('ApproveProfile') && state !== 'approved' && pkg.execution_profile_sha256) {
            body += '<button type="button" class="refresh-button" data-package-action="approve-profile">Aprovar perfil operacional</button>';
        }
        body += '<p class="software-readonly-note">Aprovação do arquivo e aprovação do perfil são independentes. Alterar perfil ou substituir o binário invalida a aprovação operacional.</p></section>';
        return body;
    }

    function packageAnalysisSection(pkg) {
        var analysis = pkg.metadata && pkg.metadata.analysis;
        var labels = {
            product_name: 'Nome do produto', manufacturer: 'Fabricante',
            product_version: 'ProductVersion do pacote', file_version: 'FileVersion do executável',
            architecture: 'Arquitetura declarada', technology: 'Tecnologia do instalador',
            product_code: 'ProductCode', upgrade_code: 'UpgradeCode',
            original_filename: 'Nome original PE', file_description: 'Descrição PE', internal_name: 'Nome interno PE'
        };
        var fields = analysis && analysis.fields ? analysis.fields : {};
        var fieldHtml = Object.keys(labels).map(function (key) {
            var item = fields[key] || {};
            var value = item.value == null ? 'Desconhecido' : item.value;
            var state = item.state === 'detected' ? 'Detectado' : 'Desconhecido';
            return '<div class="software-analysis-fact"><dt>' + esc(labels[key]) + '</dt><dd>' + esc(value) +
                '<small>' + esc(state) + (item.source ? ' · Origem: ' + esc(item.source) : '') + '</small>' +
                (item.interpretation ? '<small>' + esc(item.interpretation) + '</small>' : '') + '</dd></div>';
        }).join('');
        var suggestions = analysis && analysis.profile_suggestions && analysis.profile_suggestions.operations
            ? analysis.profile_suggestions.operations : {};
        var suggestionLabels = {install:'Instalação', update:'Atualização', uninstall:'Desinstalação', detection:'Detecção'};
        var suggestionHtml = Object.keys(suggestionLabels).map(function (key) {
            var suggestion = key === 'detection' && analysis && analysis.profile_suggestions
                ? analysis.profile_suggestions.detection : suggestions[key];
            return '<li><strong>' + esc(suggestionLabels[key]) + ':</strong> ' +
                (suggestion ? 'sugestão disponível · ' + esc(suggestion.source || 'metadado estático') : 'sem sugestão confiável; requer configuração do operador') + '</li>';
        }).join('');
        var detectedVersionSuggestion = analysis && analysis.profile_suggestions && analysis.profile_suggestions.expected_installed_version;
        var versionSuggestionHtml = detectedVersionSuggestion && detectedVersionSuggestion.status === 'candidate'
            ? '<p class="software-readonly-note">Versão candidata para o alvo do perfil: ' + esc(detectedVersionSuggestion.raw_value || detectedVersionSuggestion.value) +
                (detectedVersionSuggestion.normalized_value ? ' · normalizada como ' + esc(detectedVersionSuggestion.normalized_value) : '') +
                ' · origem: ' + esc(detectedVersionSuggestion.source || 'metadado do pacote') + '. Revise: isso não comprova a versão instalada e requer evidência de versão no perfil.</p>'
            : '<p class="software-readonly-note">A análise não determinou uma versão instalada. O instalador EXE e softwares sem versão podem usar detecção exata sem versão; atualização exige um alvo conhecido.</p>';
        var signature = analysis && analysis.signature || {};
        var status = analysis ? ({complete:'Concluída',partial:'Parcial',unknown:'Sem metadados reconhecidos'})[analysis.status] || 'Desconhecida' : 'Ainda não analisado';
        var controls = '';
        if (can('Edit') && pkg.has_file) {
            controls += '<button type="button" class="refresh-button" data-package-analyze>Reanalisar arquivo atual</button>';
        }
        if (can('Edit') && fields.product_name && fields.product_name.value) {
            controls += '<button type="button" class="refresh-button" data-use-detected-name>Usar nome do produto detectado</button>';
        }
        if (can('ConfigureProfile') && Object.keys(suggestions).length && pkg.has_file) {
            controls += '<button type="button" class="refresh-button" data-use-profile-suggestions>Aplicar sugestões ao formulário</button>';
        }
        return '<section class="software-detail-section software-analysis"><h3>Análise estática do instalador</h3>' +
            '<p class="software-analysis-status">' + esc(status) + (analysis ? ' · arquivo ' + esc(analysis.artifact_sha256 || pkg.sha256 || '') + ' · artefato r' + esc(analysis.artifact_revision || pkg.artifact_revision || '') + ' · ' + esc(date(analysis.analyzed_at)) : '') + '</p>' +
            '<dl class="software-analysis-grid">' + fieldHtml + '</dl>' +
            '<h4>Sugestões de perfil</h4><ul class="software-analysis-suggestions">' + suggestionHtml + '</ul>' +
            versionSuggestionHtml +
            '<p class="software-readonly-note">Itens detectados vêm da origem indicada. Sugestões não são configuração aprovada: revise, salve como rascunho e aprove explicitamente. Versões extraídas pertencem ao pacote/arquivo e não comprovam a versão instalada.</p>' +
            '<p class="software-readonly-note">Assinatura: ' + (signature.metadata_present ? 'há metadados de certificado extraídos' : 'nenhum metadado de certificado reconhecido') + '; validação Authenticode: não executada por esta análise.</p>' +
            (analysis && analysis.warnings && analysis.warnings.length ? '<p class="software-package-warning">Análise parcial: ' + esc(analysis.warnings.join(', ')) + '</p>' : '') +
            '<div class="software-analysis-actions">' + controls + '<span data-analysis-action-message role="status"></span></div></section>';
    }

    function openCreateDrawer() {
        var max = Number(root.dataset.packageMaxUploadBytes || 0);
        var body = '<form class="software-editor-form" data-package-form="create" enctype="multipart/form-data">' +
            formField('Nome amigável', 'friendly_name', '', 'text', true, 'Identificação exibida na Central. Ao escolher o arquivo, sugerimos o nome do arquivo; o nome de produto detectado poderá ser adotado após a análise.') +
            formField('Arquivo MSI ou EXE', 'file', '', 'file', true, 'Limite por arquivo: ' + size(max) + '. Tipo e hash são verificados no servidor.') +
            formField('Versão informada manualmente', 'version', '', 'text', false, 'Opcional. A análise mostra separadamente as versões declaradas no arquivo; elas não são copiadas para este campo nem comprovam a versão instalada.') +
            formField('Descrição', 'description', '', 'textarea', false, '') +
            '<div class="software-form-message" data-form-message role="status"></div><div class="software-form-actions"><button class="refresh-button" type="submit">Enviar e salvar como rascunho</button></div>' +
            '<p class="software-readonly-note">O upload não instala o software. A aprovação manual não equivale a análise antimalware nem autoriza distribuição.</p></form>';
        showDrawer('Novo instalador', 'Adicionar arquivo de instalação', 'Cadastro privado · aprovação pendente', body);
    }

    function operationHistorySection(operations) {
        var labels = {install:'Instalação', update:'Atualização', uninstall:'Desinstalação'};
        var statuses = {queued:'Na fila', sent:'Enviado', running:'Em execução', completed:'Concluído', failed:'Falhou',
            expired:'Expirado', timed_out:'Tempo esgotado', cancelled:'Cancelado', interrupted:'Interrompido',
            unsupported:'Não suportado', invalid_parameters:'Parâmetros inválidos', rolled_back:'Revertido', rollback_failed:'Falha na reversão'};
        function reconciliation(record) {
            var evidence = record.evidence || {};
            var observed = evidence.observed || {};
            var outcome = record.outcome === 'target_state_reached' ? 'Estado desejado confirmado' : 'Estado desejado não confirmado';
            return '<li class="software-reconciliation-record"><strong>' + esc(outcome) + '</strong><span>' + esc(record.actor || 'Operador removido') + ' · ' + esc(date(record.created_at)) + '</span>' +
                '<small>Fonte ' + esc(evidence.source || 'inventário autenticado') + ' · snapshot ' + esc(evidence.inventory_snapshot_id || '—') + ' · identidade ' + esc(evidence.identity_method || '—') + '</small>' +
                '<small>' + (observed.present === true ? 'Encontrado: ' + esc(observed.identity || 'software') + (observed.version ? ' · versão ' + esc(observed.version) : '') :
                    observed.present === false ? 'Ausência confirmada para a identidade congelada: ' + esc(observed.identity || 'software') : 'Evidência registrada') + '</small>' +
                '<small>SHA-256 da evidência: <span class="software-mono">' + esc(record.evidence_sha256 || '') + '</span></small></li>';
        }
        return '<section class="software-detail-section software-operation-history"><h3>Histórico de operações</h3>' + ((operations || []).length ? '<ol class="software-audit-list">' + operations.map(function (operation) {
            var outcome = operation.reconciliations || [];
            return '<li class="software-operation-history-item"><strong>' + esc(labels[operation.operation] || operation.operation) + ' · ' + esc(statuses[operation.job_status] || operation.job_status) + '</strong>' +
                '<span>Endpoint UUID ' + esc(operation.endpoint_uuid) + ' · Machine ID ' + esc(operation.machine_id) + '</span>' +
                '<small>Job ' + esc(operation.job_id) + ' · solicitação ' + esc(operation.request_id) + ' · ' + esc(date(operation.created_at)) +
                (operation.job_finished_at ? ' · encerrado ' + esc(date(operation.job_finished_at)) : '') + '</small>' +
                (operation.job_error_code ? '<small>Erro original: ' + esc(operation.job_error_code) + '</small>' : '') +
                (operation.job_exit_code !== null ? '<small>Código original do instalador/processo: ' + esc(operation.job_exit_code) + '</small>' : '') +
                (operation.reconciliation_available ? '<button class="refresh-button" type="button" data-reconcile-operation="' + esc(operation.id) + '">' + (outcome.length ? 'Reconciliar novamente com inventário atual' : 'Reconciliar com inventário atual') + '</button>' : '') +
                (outcome.length ? '<div><strong>Reconciliações registradas (histórico original preservado)</strong><ol class="software-reconciliation-list">' + outcome.map(reconciliation).join('') + '</ol></div>' :
                    operation.reconciliation_available ? '<p class="software-readonly-note">A reconciliação consulta inventário autenticado posterior à tentativa e registra uma evidência separada; não altera o job original nem inicia outra instalação.</p>' : '') +
                '</li>';
        }).join('') + '</ol>' : '<p class="software-readonly-note">Ainda não há operações registradas para este pacote.</p>') +
            '<div class="software-form-message" data-reconcile-message role="status"></div></section>';
    }

    function packageEditor(pkg, audit, operations) {
        var editable = can('Edit');
        var signerCandidates = pkg.metadata && Array.isArray(pkg.metadata.signer_candidates) ? pkg.metadata.signer_candidates : [];
        var candidateHtml = signerCandidates.map(function (candidate, index) {
            return '<li><strong>' + esc(candidate.subject || 'Certificado sem subject') + '</strong><span>SHA-256 ' + esc(candidate.fingerprint_sha256) + '</span><small>Extração de metadados PE; assinatura não validada · serial ' + esc(candidate.serial_number) + ' · validade ' + esc(date(candidate.not_before)) + ' a ' + esc(date(candidate.not_after)) + '</small>' +
                (root.dataset.canManagePublishers === 'true' ? '<button type="button" class="refresh-button" data-publisher-candidate="' + index + '">Cadastrar candidato para aprovação</button>' : '') + '</li>';
        }).join('');
        var body = '<section class="software-detail-section"><h3>Arquivo e metadados</h3><dl class="software-detail-grid">' +
            field('Nome amigável', pkg.friendly_name) + field('Nome original', pkg.original_filename) + field('Tipo', String(pkg.package_type || '').toUpperCase()) +
            field('Versão cadastrada', pkg.version) + field('Descrição', pkg.description) + field('Tamanho', size(pkg.size_bytes)) + field('SHA-256 atual', pkg.sha256, 'software-mono') +
            field('Formato detectado', pkg.metadata && pkg.metadata.detected_format) + field('Assinatura digital', statusLabel(pkg.signature_status)) +
            field('Aprovação', statusLabel(pkg.approval_status)) + field('Enviado por', pkg.uploaded_by) + field('Enviado em', date(pkg.artifact_uploaded_at)) +
            field('Criado por', pkg.created_by) + field('Criado em', date(pkg.created_at)) + field('Última alteração', date(pkg.updated_at)) +
            field('Revisão', pkg.revision) + '</dl>' + (pkg.has_file && can('Download') ? '<p><a class="software-download-link" href="' + esc(pkg.download_url) + '">Baixar arquivo (acesso autenticado)</a></p>' : '') +
            (!pkg.has_file ? '<p class="software-package-warning">Este registro não tem binário associado e não pode ser aprovado.</p>' : '') +
            '<p class="software-readonly-note">A assinatura permanece não verificada automaticamente. A aprovação é uma decisão operacional, não uma análise antimalware.</p>' +
            (signerCandidates.length ? '<h4>Certificados candidatos extraídos</h4><ul class="software-publisher-grants">' + candidateHtml + '</ul>' : '') + '</section>';
        if (editable) {
            body += '<section class="software-detail-section"><h3>Editar cadastro</h3><form class="software-editor-form" data-package-form="update">' +
                '<input type="hidden" name="revision" value="' + esc(pkg.revision) + '">' +
                formField('Nome amigável', 'friendly_name', pkg.friendly_name, 'text', true, '') +
                formField('Versão cadastrada manualmente', 'version', pkg.version, 'text', false, 'Não é preenchida automaticamente pela versão declarada no instalador.') +
                formField('Descrição', 'description', pkg.description, 'textarea', false, '') +
                '<div class="software-form-message" data-form-message role="status"></div><button class="refresh-button" type="submit">Salvar metadados</button></form></section>' +
                '<section class="software-detail-section"><h3>' + (pkg.has_file ? 'Substituir instalador' : 'Anexar instalador') + '</h3><form class="software-editor-form" data-package-form="replace" enctype="multipart/form-data">' +
                '<input type="hidden" name="revision" value="' + esc(pkg.revision) + '">' +
                formField('Novo arquivo MSI ou EXE', 'file', '', 'file', true, 'A aprovação atual será invalidada e o pacote retornará a Rascunho.') +
                formField('Motivo da substituição', 'reason', '', 'text', true, 'Obrigatório para auditoria.') +
                '<div class="software-form-message" data-form-message role="status"></div><button class="refresh-button" type="submit"' + (pkg.active_operations ? ' disabled title="Há operação ativa usando este pacote"' : '') + '>Substituir arquivo</button></form></section>';
        }
        body += executionProfileSection(pkg);
        body += operationHistorySection(operations || []);
        body += '<section class="software-detail-section"><h3>Governança</h3><div class="software-governance-actions">';
        if (can('Approve') && pkg.approval_status !== 'approved') body += '<button type="button" class="refresh-button" data-package-action="approve">Aprovar</button>';
        if (can('Revoke') && pkg.approval_status !== 'revoked') body += '<button type="button" class="refresh-button" data-package-action="revoke">Revogar</button>';
        if (can('Delete') && !pkg.used && !pkg.active_operations) body += '<button type="button" class="software-danger-button" data-package-action="delete">Excluir cadastro</button>';
        if (!pkg.used && pkg.active_operations) body += '<p class="software-package-warning">Uma operação está usando o arquivo; substituição e exclusão ficam bloqueadas.</p>';
        if (pkg.used) body += '<p class="software-package-warning">Há histórico operacional. O cadastro deve ser revogado para retirada de uso, sem apagar o histórico.</p>';
        body += '</div><label class="software-form-field"><span>Motivo da ação</span><input type="text" maxlength="500" data-package-reason placeholder="Informe o motivo para aprovação, revogação ou exclusão"></label><div class="software-form-message" data-package-action-message role="status"></div></section>';
        body += '<section class="software-detail-section"><h3>Auditoria recente</h3>' + ((audit || []).length ? '<ol class="software-audit-list">' + audit.map(function (event) {
            return '<li><strong>' + esc(event.title) + '</strong><span>' + esc(event.actor || 'Operador removido') + ' · ' + esc(date(event.created_at)) + '</span>' + (event.reason ? '<p>' + esc(event.reason) + '</p>' : '') +
                (event.before && event.before.sha256 ? '<small>Hash anterior: ' + esc(event.before.sha256) + '</small>' : '') +
                (event.after && event.after.sha256 ? '<small>Hash atual: ' + esc(event.after.sha256) + '</small>' : '') + '</li>';
        }).join('') + '</ol>' : '<p class="software-readonly-note">Sem eventos de auditoria para este cadastro.</p>') + '</section>';
        return body;
    }

    function showPackageDetails(id) {
        setState(packagesState, '', '');
        return requestJson(packageUrl(id)).then(function (payload) {
            var pkg = payload.item;
            packageDetailsCurrent = pkg;
            showDrawer('Cadastro de instalador', pkg.friendly_name, pkg.original_filename || String(pkg.package_type).toUpperCase(), packageEditor(pkg, payload.audit, payload.operations));
            var detailSection = drawer.querySelector('.software-detail-section');
            if (detailSection) detailSection.insertAdjacentHTML('afterend', packageAnalysisSection(pkg));
            drawer.dataset.packageId = pkg.id;
            drawer.dataset.packageRevision = String(pkg.revision);
            syncPackageMutationControls();
        }).catch(function (error) {
            showDrawer('Cadastro de instalador', 'Não foi possível abrir', '', '<p class="software-data-state" data-state="error">' + esc(error.message) + '</p>');
        });
    }

    function packageAnalyzeUrl(id) {
        return root.dataset.packageAnalyzeBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(id));
    }

    function operationReconcileUrl(id) {
        return root.dataset.packageOperationReconcileBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(id));
    }

    function operationOptionsUrl(endpointId) {
        return root.dataset.softwareOperationOptionsBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(endpointId));
    }
    function operationCreateUrl(packageId, endpointId) {
        return root.dataset.softwareOperationCreateBase
            .replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(packageId))
            .replace('11111111-1111-1111-1111-111111111111', encodeURIComponent(endpointId));
    }
    function operationLabel(value) {
        return {install:'Instalar', update:'Atualizar', uninstall:'Desinstalar'}[value] || 'Operação';
    }
    function operationReasonLabel(value) {
        return ({endpoint_identity_invalid:'identidade exige revisão', endpoint_offline:'endpoint offline/heartbeat antigo',
            endpoint_job_conflict:'job ativo no endpoint', operation_not_configured:'operação ausente no perfil aprovado',
            agent_capability_unconfirmed:'capability não confirmada', publisher_policy_not_current:'política de publishers não atual',
            publisher_not_authorized_for_operation:'publisher sem grant para esta operação'}[value] || value || 'indisponível');
    }
    function selectedManualPackage() {
        if (!operationOptions) return null;
        var id = (root.querySelector('[data-operation-package]') || {}).value;
        return (operationOptions.items || []).find(function (item) { return item.id === id; }) || null;
    }
    function refreshManualOperationPackages() {
        var packageSelect = root.querySelector('[data-operation-package]');
        var operationSelect = root.querySelector('[data-operation-kind]');
        var profileSelect = root.querySelector('[data-operation-profile-select]');
        var profileNode = root.querySelector('[data-operation-profile]');
        var eligibilityNode = root.querySelector('[data-operation-eligibility]');
        var submit = root.querySelector('[data-operation-submit]');
        if (!packageSelect || !operationSelect) return;
        var kind = operationSelect.value;
        var previous = packageSelect.value;
        var items = operationOptions ? operationOptions.items || [] : [];
        var compatible = items.filter(function (item) { return item.operations && item.operations[kind] && item.operations[kind].available; });
        packageSelect.innerHTML = '<option value="">' + (compatible.length ? 'Selecione um pacote compatível' : 'Nenhum pacote compatível com esta operação') + '</option>' +
            compatible.map(function (item) { return '<option value="' + esc(item.id) + '">' + esc(item.friendly_name) + ' · ' + esc(String(item.package_type).toUpperCase()) + (item.version ? ' · v' + esc(item.version) : '') + '</option>'; }).join('');
        if (compatible.some(function (item) { return item.id === previous; })) packageSelect.value = previous;
        var selected = selectedManualPackage();
        if (selected) {
            var profileBinding = String(selected.profile_revision) + ':' + String(selected.profile_sha256);
            profileSelect.innerHTML = '<option value="' + esc(profileBinding) + '">Revisão ' + esc(selected.profile_revision) + ' · SHA-256 ' + esc(selected.profile_sha256) + '</option>';
            profileSelect.disabled = false;
            profileSelect.value = profileBinding;
            profileNode.textContent = 'Perfil aprovado rev. ' + selected.profile_revision + ' · SHA-256 ' + selected.profile_sha256 + ' · artefato rev. ' + selected.artifact_revision + ' · ' + selected.artifact_sha256;
            eligibilityNode.textContent = 'Compatibilidade informativa confirmada para ' + operationLabel(kind) + '. O servidor revalidará todas as autorizações e a integridade ao confirmar.';
            eligibilityNode.dataset.state = 'success';
        } else {
            profileSelect.innerHTML = '<option value="">Selecione um pacote aprovado</option>';
            profileSelect.disabled = true;
            profileNode.textContent = 'O perfil aprovado do pacote selecionado será usado como snapshot imutável.';
            var blocked = items.map(function (item) {
                var operation = item.operations && item.operations[kind];
                return operation && !operation.available ? item.friendly_name + ': ' + operationReasonLabel(operation.reason) : '';
            }).filter(Boolean);
            eligibilityNode.textContent = blocked.length ? 'Pacotes não elegíveis: ' + blocked.join(' · ') : 'Selecione endpoint e operação para consultar compatibilidade.';
            eligibilityNode.dataset.state = blocked.length ? 'warning' : 'info';
        }
        submit.disabled = !selected || root.dataset.manualOperationDispatchEnabled !== 'true';
        if (root.dataset.manualOperationDispatchEnabled !== 'true') {
            eligibilityNode.textContent = 'Despacho individual desabilitado por configuração; nenhuma operação pode ser criada.';
            eligibilityNode.dataset.state = 'warning';
        }
    }
    function loadManualOperationOptions(endpointId) {
        var requestSequence = ++operationOptionsRequestSequence;
        var requestedEndpointId = String(endpointId || '');
        operationOptions = null;
        var identityNode = root.querySelector('[data-operation-endpoint-identity]');
        var resultNode = root.querySelector('[data-operation-result]');
        var submit = root.querySelector('[data-operation-submit]');
        if (resultNode) resultNode.hidden = true;
        submit.disabled = true;
        operationRequestId = '';
        if (!requestedEndpointId) { identityNode.textContent = 'Escolha o endpoint exato; hostname não é usado como identidade.'; refreshManualOperationPackages(); return Promise.resolve(); }
        identityNode.textContent = 'Validando identidade, heartbeat e capabilities…';
        return requestJson(operationOptionsUrl(requestedEndpointId)).then(function (payload) {
            if (requestSequence !== operationOptionsRequestSequence || String(payload.endpoint && payload.endpoint.id) !== requestedEndpointId) return;
            operationOptions = payload;
            var endpoint = payload.endpoint || {};
            identityNode.textContent = endpoint.hostname + ' · UUID ' + endpoint.id + ' · Machine ID ' + (endpoint.machine_id || 'ausente') +
                (endpoint.online ? ' · Online' : ' · Offline') + (endpoint.identity_valid ? ' · identidade íntegra' : ' · identidade inválida') +
                (endpoint.agent_version_matches === false ? ' · versão do heartbeat difere (registrada ' + (endpoint.registered_agent_version || 'desconhecida') + ', heartbeat ' + (endpoint.heartbeat_agent_version || 'desconhecida') + ')' : '') +
                (endpoint.active_job ? ' · já existe job ativo' : '');
            root.dataset.operationEndpointHostname = endpoint.hostname || '';
            root.dataset.operationEndpointMachineId = endpoint.machine_id || '';
            refreshManualOperationPackages();
        }).catch(function (error) {
            if (requestSequence !== operationOptionsRequestSequence) return;
            operationOptions = null;
            identityNode.textContent = 'Não foi possível validar este endpoint: ' + error.message;
            refreshManualOperationPackages();
        });
    }
    function manualJobStatusLabel(status) {
        return ({queued:'Na fila', sent:'Despachado ao agente', running:'Em execução', completed:'Concluído', failed:'Falhou',
            timed_out:'Tempo esgotado', expired:'Expirado', cancelled:'Cancelado', canceled:'Cancelado', pending:'Pendente'}[status] || status || 'Aguardando estado');
    }
    function renderManualOperationResult(job, operation, packageName, endpointName) {
        var node = root.querySelector('[data-operation-result]');
        node.hidden = false;
        node.replaceChildren();
        var heading = document.createElement('h3');
        heading.textContent = operationLabel(operation) + ' · ' + packageName + ' · ' + endpointName;
        var status = document.createElement('p');
        status.dataset.jobStatus = job.status || job.rawStatus || 'queued';
        status.textContent = 'Estado real do job: ' + manualJobStatusLabel(job.status || job.rawStatus);
        var id = document.createElement('p');
        id.textContent = 'Job ' + (job.id || job.jobId || 'não informado');
        node.append(heading, status, id);
        if (job.progressMessage || job.progress_message) {
            var progress = document.createElement('p'); progress.textContent = job.progressMessage || job.progress_message; node.append(progress);
        }
        if (job.result) { var result = document.createElement('p'); result.textContent = 'Resultado: ' + job.result; node.append(result); }
        if (job.errorCode || job.error_code) { var error = document.createElement('p'); error.textContent = 'Código de erro: ' + (job.errorCode || job.error_code); node.append(error); }
        var output = job.resultJson && job.resultJson.output;
        if (output && output.schema_version === 2 && typeof output.phase === 'string') {
            var exit = document.createElement('p');
            if (['profile', 'download', 'signature', 'precondition', 'uninstall_signature'].indexOf(output.phase) >= 0) {
                exit.textContent = 'Falha antes da execução do instalador; não há código de saída do processo.';
            } else if (output.phase === 'verification' || output.error_code === 'SOFTWARE_EXE_EXIT_NOT_ACCEPTED' || output.error_code === 'SOFTWARE_MSI_EXIT_FAILED') {
                exit.textContent = 'Código de saída do instalador: ' + output.exit_code + (output.phase === 'verification' ? ' · verificação posterior não confirmada.' : '');
            } else if (output.phase === 'verified') {
                exit.textContent = 'Código informado pelo agente: ' + output.exit_code + ' · o contrato não distingue execução de estado já atendido.';
            } else {
                exit.textContent = 'Execução interrompida ou sem retorno comprovado do instalador.';
            }
            node.append(exit);
        } else if (job.exitCode != null || job.exit_code != null) { var exit = document.createElement('p'); exit.textContent = 'Exit code informado pelo agente: ' + (job.exitCode != null ? job.exitCode : job.exit_code); node.append(exit); }
        var terminal = ['completed','failed','timed_out','expired','cancelled','canceled'].indexOf(job.rawStatus || job.status) >= 0;
        var newOperation = root.querySelector('[data-operation-new]');
        if (newOperation) newOperation.hidden = !terminal;
    }
    function pollManualSoftwareJob(endpointId, jobId, operation, packageName, endpointName, attempts) {
        attempts = attempts || 0;
        if (attempts >= 100) return;
        window.setTimeout(function () {
            requestJson(root.dataset.endpointDetailBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(endpointId)) + '?_=' + Date.now(), {cache:'no-store'}).then(function (payload) {
                var jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
                var job = jobs.find(function (item) { return String(item.id) === String(jobId); });
                if (!job) {
                    if (attempts < 99) pollManualSoftwareJob(endpointId, jobId, operation, packageName, endpointName, attempts + 1);
                    return;
                }
                renderManualOperationResult(job, operation, packageName, endpointName);
                var state = job.rawStatus || job.status;
                if (['completed','failed','timed_out','expired','cancelled','canceled'].indexOf(state) < 0 && attempts < 99) {
                    pollManualSoftwareJob(endpointId, jobId, operation, packageName, endpointName, attempts + 1);
                }
            }).catch(function () {
                var node = root.querySelector('[data-operation-result]');
                if (attempts < 99) {
                    var note = document.createElement('p'); note.textContent = 'Job criado. Consulta de estado temporariamente indisponível; nova tentativa automática em 3 segundos.'; node.append(note);
                    pollManualSoftwareJob(endpointId, jobId, operation, packageName, endpointName, attempts + 1);
                } else {
                    var exhausted = document.createElement('p'); exhausted.textContent = 'Job criado, mas o estado continua indisponível. Reabra a Central de Software e consulte o histórico do endpoint.'; node.append(exhausted);
                }
            });
        }, 3000);
    }
    function initManualOperations() {
        var form = root.querySelector('[data-manual-operation-form]');
        if (!form || manualOperationsInitialized) return;
        manualOperationsInitialized = true;
        var endpointSelect = form.querySelector('[data-operation-endpoint]');
        var endpointQuery = form.querySelector('[data-operation-endpoint-query]');
        var searchButton = form.querySelector('[data-operation-endpoint-search]');
        var pageParams = new URLSearchParams(window.location.search);
        var requestedOperation = pageParams.get('operation');
        var requestedPackageId = pageParams.get('package_id');
        if (['install', 'update', 'uninstall'].indexOf(requestedOperation) >= 0) {
            form.querySelector('[data-operation-kind]').value = requestedOperation;
        }
        function searchEndpoints() {
            var url = root.dataset.softwareOperationEndpointsUrl + '?q=' + encodeURIComponent(endpointQuery.value || '') + '&page=1';
            requestJson(url).then(function (payload) {
                var retained = endpointSelect.value;
                endpointSelect.innerHTML = '<option value="">Selecione um endpoint</option>' + (payload.items || []).map(function (item) {
                    return '<option value="' + esc(item.id) + '">' + esc(item.hostname) + ' · ' + esc(item.machine_id || 'sem Machine ID') + ' · ' + esc(item.status) + '</option>';
                }).join('');
                if ((payload.items || []).some(function (item) { return item.id === retained; })) {
                    endpointSelect.value = retained;
                    // A repeated search is also an explicit refresh. Heartbeat
                    // and capability eligibility can change while the form is open.
                    loadManualOperationOptions(retained);
                }
                else if (retained) loadManualOperationOptions('');
            }).catch(function (error) { root.querySelector('[data-operation-eligibility]').textContent = error.message; });
        }
        searchButton.addEventListener('click', searchEndpoints);
        endpointQuery.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); searchEndpoints(); } });
        endpointSelect.addEventListener('change', function () { loadManualOperationOptions(endpointSelect.value); });
        form.querySelector('[data-operation-kind]').addEventListener('change', function () { operationRequestId = ''; refreshManualOperationPackages(); });
        form.querySelector('[data-operation-package]').addEventListener('change', function () { operationRequestId = ''; refreshManualOperationPackages(); });
        form.querySelector('[data-operation-profile-select]').addEventListener('change', function () { operationRequestId = ''; });
        form.querySelector('[data-operation-new]').addEventListener('click', function () {
            operationRequestId = '';
            form.querySelector('[data-operation-result]').hidden = true;
            refreshManualOperationPackages();
        });
        form.addEventListener('submit', function (event) {
            event.preventDefault();
            var endpointId = endpointSelect.value;
            var packageItem = selectedManualPackage();
            var operation = form.querySelector('[data-operation-kind]').value;
            var selectedProfile = form.querySelector('[data-operation-profile-select]').value;
            if (!endpointId || !packageItem || !packageItem.operations[operation].available
                    || !operationOptions || String(operationOptions.endpoint.id) !== String(endpointId)
                    || selectedProfile !== String(packageItem.profile_revision) + ':' + String(packageItem.profile_sha256)) return;
            var identity = operationOptions.endpoint;
            var confirmedEndpointId = String(identity.id);
            var confirmation = 'Confirmar ' + operationLabel(operation).toLowerCase() + ' do pacote "' + packageItem.friendly_name + '" no endpoint "' + identity.hostname + '"?\n\nUUID: ' + identity.id + '\nMachine ID: ' + identity.machine_id + '\nPerfil aprovado: revisão ' + packageItem.profile_revision + ' · SHA-256 ' + packageItem.profile_sha256 + '\nArtefato: revisão ' + packageItem.artifact_revision + ' · SHA-256 ' + packageItem.artifact_sha256 + '\n\nO backend revalidará autorização e integridade. Esta confirmação não cria campanha.';
            if (!window.confirm(confirmation)) return;
            if (!operationRequestId) operationRequestId = window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : String(Date.now()) + '-' + Math.random().toString(16).slice(2);
            var submit = form.querySelector('[data-operation-submit]');
            submit.disabled = true;
            var result = form.querySelector('[data-operation-result]'); result.hidden = false; result.textContent = 'Enviando solicitação autorizada…';
            requestJson(operationCreateUrl(packageItem.id, confirmedEndpointId), {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({request_id:operationRequestId, operation:operation})})
                .then(function (created) {
                    if (!created.job_id) throw new Error('A API não retornou um job persistido.');
                    renderManualOperationResult({id:created.job_id, status:created.status || 'queued'}, operation, packageItem.friendly_name, identity.hostname);
                    pollManualSoftwareJob(endpointId, created.job_id, operation, packageItem.friendly_name, identity.hostname, 0);
                }).catch(function (error) {
                    result.hidden = false; result.textContent = 'Nenhum job confirmado: ' + error.message;
                    submit.disabled = false;
                });
        });
        var initialEndpoint = new URLSearchParams(window.location.search).get('endpoint_id');
        if (initialEndpoint) {
            loadManualOperationOptions(initialEndpoint).then(function () {
                var endpoint = operationOptions && operationOptions.endpoint;
                if (!endpoint) return;
                endpointSelect.innerHTML = '<option value="">Selecione um endpoint</option><option value="' + esc(endpoint.id) + '">' + esc(endpoint.hostname) + ' · ' + esc(endpoint.machine_id) + ' · ' + esc(endpoint.status) + '</option>';
                endpointSelect.value = endpoint.id;
                refreshManualOperationPackages();
                if (requestedPackageId && Array.isArray(operationOptions.items) && operationOptions.items.some(function (item) { return item.id === requestedPackageId && item.operations && item.operations[form.querySelector('[data-operation-kind]').value] && item.operations[form.querySelector('[data-operation-kind]').value].available; })) {
                    form.querySelector('[data-operation-package]').value = requestedPackageId;
                    refreshManualOperationPackages();
                }
            });
        } else searchEndpoints();
    }

    function setFormMessage(form, message, kind) {
        var node = form.querySelector('[data-form-message]');
        if (node) { node.textContent = message; node.dataset.state = kind || 'info'; }
    }

    function parseArguments(form, name, optional) {
        var raw = (new FormData(form).get(name) || '').trim();
        if (!raw && optional) return [];
        try {
            var parsed = JSON.parse(raw);
            if (!Array.isArray(parsed) || parsed.some(function (value) { return typeof value !== 'string'; })) throw new Error('invalid');
            return parsed;
        } catch (_) {
            throw new Error('Informe os argumentos como um array JSON de strings, por exemplo ["/quiet"].');
        }
    }

    function parseNumberArray(form, name, required) {
        var raw = (new FormData(form).get(name) || '').trim();
        if (!raw && !required) return [];
        try {
            var values = JSON.parse(raw);
            if (!Array.isArray(values) || values.some(function (value) { return !Number.isInteger(value) || value < 0 || value > 65535; })) throw new Error('invalid');
            return values;
        } catch (_) {
            throw new Error('Informe códigos de saída como array JSON de inteiros.');
        }
    }

    function executionProfilePayload(form, pkg) {
        var data = new FormData(form);
        var msi = pkg.package_type === 'msi';
        var evidenceRows = Array.from(form.querySelectorAll('[data-detection-check-row]'));
        var checks = evidenceRows.map(function (row) {
            function value(name) { return String(row.querySelector('[name="' + name + '"]')?.value || '').trim(); }
            var method = value('check_method');
            if (method === 'msi_product_code') return {method:method, product_code:value('check_product_code')};
            if (method === 'registry_uninstall') {
                var publisher = value('check_publisher');
                var check = {method:method, registry_key:value('check_registry_key'), display_name:value('check_display_name')};
                if (publisher) check.publisher = publisher;
                return check;
            }
            if (method === 'registry_value') return {method:method, hive:'HKLM', view:value('check_view'), key:value('check_key'), value_name:value('check_value_name')};
            if (method === 'file_version') return {method:method, path:value('check_path'), version_field:value('check_version_field')};
            if (method === 'windows_service') return {method:method, service_name:value('check_service_name'), expected_status:value('check_expected_status')};
            throw new Error('Selecione um método de evidência reconhecido.');
        });
        if (!checks.length || checks.length > 4) throw new Error('Configure de uma a quatro evidências de detecção.');
        var expectedVersion = String(data.get('expected_version') || '').trim();
        if (data.get('update_enabled') && !expectedVersion)
            throw new Error('Informe a versão alvo para atualização. Instalação e remoção podem ser configuradas sem versão.');
        if (!msi) {
            function exeOperation(name, method, uninstall) {
                if (!data.get(name + '_enabled')) return null;
                var timeout = Number(data.get(name + '_timeout_seconds'));
                if (!Number.isInteger(timeout) || timeout < 30 || timeout > 1800) throw new Error('O timeout de cada operação deve estar entre 30 e 1800 segundos.');
                var result = {
                    method: method,
                    arguments: parseArguments(form, name + '_arguments', true),
                    timeout_seconds: timeout,
                    accepted_exit_codes: parseNumberArray(form, name + '_accepted_exit_codes', true),
                    reboot_exit_codes: parseNumberArray(form, name + '_reboot_exit_codes', false)
                };
                if (uninstall) result.executable_path = String(data.get('uninstall_executable_path') || '').trim();
                return result;
            }
            return {
                revision: Number(data.get('revision')), reason: String(data.get('reason') || '').trim(),
                execution_profile: {
                    schema_version: 3,
                    install: exeOperation('install', 'exe', false),
                    update: exeOperation('update', 'vendor_exe', false),
                    uninstall: exeOperation('uninstall', 'vendor_exe', true),
                    detection: {mode:'all', checks:checks},
                    expected_version: expectedVersion,
                    reboot_behavior: String(data.get('reboot_behavior') || 'defer_to_policy')
                }
            };
        }
        var product = String(data.get('product_code') || '').trim();
        var install = data.get('install_enabled') ? {method:'msi', arguments:[], product_code:product} : null;
        var update = data.get('update_enabled') ? {method:'msi_upgrade', arguments:[]} : null;
        var uninstallCode = String(data.get('uninstall_product_code') || '').trim();
        var uninstall = data.get('uninstall_enabled') ? {method:'msi_product_code', product_code:uninstallCode} : null;
        return {
            revision: Number(data.get('revision')),
            reason: String(data.get('reason') || '').trim(),
            execution_profile: {
                schema_version: 3, install: install, update: update, uninstall: uninstall,
                detection: {mode:'all', checks:checks}, expected_version: expectedVersion,
                reboot_behavior: String(data.get('reboot_behavior') || 'defer_to_policy')
            }
        };
    }

    function reloadPackageDrawer(id) {
        return loadPackages().then(function () { return showPackageDetails(id); });
    }

    function setPackageMutationPending(pending) {
        if (pending) drawer.dataset.packageMutationPending = 'true';
        else delete drawer.dataset.packageMutationPending;
        syncPackageMutationControls();
    }

    function syncPackageMutationControls() {
        var pending = drawer.dataset.packageMutationPending === 'true';
        drawer.querySelectorAll('[data-use-profile-suggestions], [data-software-drawer-close]').forEach(function (button) {
            button.disabled = pending;
            button.setAttribute('aria-disabled', pending ? 'true' : 'false');
        });
    }

    function handlePackageForm(event) {
        var form = event.target.closest('[data-package-form]');
        if (!form) return;
        event.preventDefault();
        if (drawer.dataset.packageMutationPending === 'true') return;
        setPackageMutationPending(true);
        var kind = form.dataset.packageForm;
        var submit = form.querySelector('[type=submit]');
        var fileInput = form.querySelector('input[type=file]');
        var max = Number(root.dataset.packageMaxUploadBytes || 0);
        if (fileInput && fileInput.files[0] && fileInput.files[0].size > max) {
            setFormMessage(form, 'O arquivo excede o limite de ' + size(max) + '.', 'error');
            setPackageMutationPending(false);
            return;
        }
        if (submit) submit.disabled = true;
        var operation;
        var id = drawer.dataset.packageId;
        if (kind === 'create') {
            operation = requestJson(root.dataset.packageCreateUrl, { method: 'POST', body: new FormData(form) });
        } else if (kind === 'replace') {
            operation = requestJson(packageUrl(id, 'replace/'), { method: 'POST', body: new FormData(form) });
        } else if (kind === 'profile') {
            var pkg = packages.find(function (item) { return item.id === id; });
            try {
                if (!pkg) throw new Error('Recarregue o cadastro antes de configurar o perfil.');
                operation = requestJson(packageProfileUrl(id, false), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(executionProfilePayload(form, pkg)) });
            } catch (error) {
                setFormMessage(form, error.message, 'error');
                if (submit) submit.disabled = false;
                setPackageMutationPending(false);
                return;
            }
        } else {
            var payload = Object.fromEntries(new FormData(form).entries());
            payload.revision = Number(payload.revision);
            operation = requestJson(packageUrl(id, 'update/'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        }
        operation.then(function (payload) {
            var saved = kind === 'create' ? payload.item : payload.item;
            return loadPackages().then(function () {
                return showPackageDetails(saved.id);
            });
        }).catch(function (error) {
            setFormMessage(form, error.message, 'error');
        }).finally(function () {
            setPackageMutationPending(false);
            if (submit && submit.isConnected) submit.disabled = false;
        });
    }

    function handlePackageAction(event) {
        var addEvidenceButton = event.target.closest('[data-add-detection-check]');
        if (addEvidenceButton) {
            var checkList = addEvidenceButton.parentElement.querySelector('[data-detection-check-list]');
            var evidenceCount = checkList ? checkList.querySelectorAll('[data-detection-check-row]').length : 0;
            if (evidenceCount >= 4) {
                var addMessage = root.querySelector('[data-analysis-action-message]') || drawer.querySelector('[data-form-message]');
                if (addMessage) { addMessage.textContent = 'O contrato aceita no máximo quatro evidências.'; addMessage.dataset.state = 'error'; }
                return;
            }
            var packageType = packageDetailsCurrent && packageDetailsCurrent.package_type;
            checkList.insertAdjacentHTML('beforeend', detectionCheckRow({method: packageType === 'msi' ? 'msi_product_code' : 'registry_uninstall'}, packageType || 'exe', evidenceCount));
            return;
        }
        var removeEvidenceButton = event.target.closest('[data-remove-detection-check]');
        if (removeEvidenceButton) {
            removeEvidenceButton.closest('[data-detection-check-row]').remove();
            Array.from(drawer.querySelectorAll('[data-detection-check-row]')).forEach(function (row, index) {
                var legend = row.querySelector('legend');
                if (legend) legend.textContent = 'Evidência ' + (index + 1);
                var remove = row.querySelector('[data-remove-detection-check]');
                if (index === 0 && remove) remove.remove();
            });
            return;
        }
        var analyzeButton = event.target.closest('[data-package-analyze]');
        if (analyzeButton) {
            var analysisMessage = root.querySelector('[data-analysis-action-message]');
            if (!packageDetailsCurrent || drawer.dataset.packageMutationPending === 'true') return;
            var analyzePackageId = packageDetailsCurrent.id;
            analyzeButton.disabled = true;
            setPackageMutationPending(true);
            if (analysisMessage) { analysisMessage.textContent = 'Analisando o arquivo privado, sem executá-lo…'; analysisMessage.dataset.state = 'info'; }
            requestJson(packageAnalyzeUrl(analyzePackageId), {
                method: 'POST', headers: {'Content-Type':'application/json'},
                body: JSON.stringify({revision: Number(drawer.dataset.packageRevision)})
            }).then(function () {
                if (drawer.dataset.packageId === analyzePackageId) return reloadPackageDrawer(analyzePackageId);
            }).catch(function (error) {
                if (analysisMessage && drawer.dataset.packageId === analyzePackageId) { analysisMessage.textContent = error.message; analysisMessage.dataset.state = 'error'; }
            }).finally(function () {
                setPackageMutationPending(false);
                if (analyzeButton.isConnected) analyzeButton.disabled = false;
            });
            return;
        }
        var nameButton = event.target.closest('[data-use-detected-name]');
        if (nameButton) {
            var detectedName = packageDetailsCurrent && packageDetailsCurrent.metadata && packageDetailsCurrent.metadata.analysis &&
                packageDetailsCurrent.metadata.analysis.fields && packageDetailsCurrent.metadata.analysis.fields.product_name &&
                packageDetailsCurrent.metadata.analysis.fields.product_name.value;
            var nameInput = root.querySelector('[data-package-form="update"] input[name="friendly_name"]');
            if (detectedName && nameInput) { nameInput.value = detectedName; nameInput.focus(); }
            return;
        }
        var suggestionButton = event.target.closest('[data-use-profile-suggestions]');
        if (suggestionButton) {
            if (drawer.dataset.packageMutationPending === 'true') return;
            var detail = packageDetailsCurrent;
            var analysis = detail && detail.metadata && detail.metadata.analysis;
            var suggestions = analysis && analysis.profile_suggestions && analysis.profile_suggestions.operations;
            var profileForm = root.querySelector('[data-package-form="profile"]');
            if (!detail || !profileForm || !suggestions) return;
            function setValue(name, value) { var input = profileForm.elements.namedItem(name); if (input && value != null) input.value = value; }
            function setChecked(name, value) { var input = profileForm.elements.namedItem(name); if (input && value) input.checked = true; }
            var profileSuggestions = analysis.profile_suggestions || {};
            var versionCandidate = profileSuggestions.expected_installed_version;
            var detection = profileSuggestions.detection;
            if (detection && detection.status === 'suggested' && Array.isArray(detection.checks) && detection.checks.length) {
                var checkList = profileForm.querySelector('[data-detection-check-list]');
                if (checkList) checkList.innerHTML = detection.checks.slice(0, 4).map(function (check, index) {
                    return detectionCheckRow(check, detail.package_type, index);
                }).join('');
                var hasVersionEvidence = detection.checks.some(function (check) {
                    return ['registry_uninstall', 'registry_value', 'file_version'].includes(check.method);
                });
                if (versionCandidate && versionCandidate.status === 'candidate' && hasVersionEvidence)
                    setValue('expected_version', versionCandidate.value || '');
            }
            if (detail.package_type === 'msi' && suggestions.install) {
                setValue('product_code', suggestions.install.product_code);
                setValue('uninstall_product_code', suggestions.uninstall && suggestions.uninstall.product_code);
                setChecked('install_enabled', true);
                setChecked('update_enabled', !!suggestions.update);
                setChecked('uninstall_enabled', !!suggestions.uninstall);
            } else if (detail.package_type === 'exe' && suggestions.install) {
                setChecked('install_enabled', true);
                setValue('install_arguments', JSON.stringify(suggestions.install.arguments || [], null, 2));
            }
            var message = root.querySelector('[data-analysis-action-message]');
            if (message) { message.textContent = 'Sugestões copiadas para o formulário. Revise os campos, complete as informações desconhecidas e salve como rascunho.'; message.dataset.state = 'info'; }
            profileForm.scrollIntoView({behavior:'smooth', block:'start'});
            return;
        }
        var reconcileButton = event.target.closest('[data-reconcile-operation]');
        if (reconcileButton) {
            if (drawer.dataset.packageMutationPending === 'true') return;
            var operationId = reconcileButton.dataset.reconcileOperation;
            var reconcileMessage = drawer.querySelector('[data-reconcile-message]');
            reconcileButton.disabled = true;
            setPackageMutationPending(true);
            if (reconcileMessage) { reconcileMessage.textContent = 'Solicitando reconciliação com inventário autenticado posterior à operação…'; reconcileMessage.dataset.state = 'info'; }
            requestJson(operationReconcileUrl(operationId), {
                method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
            }).then(function (result) {
                if (reconcileMessage && drawer.dataset.packageId === (packageDetailsCurrent && packageDetailsCurrent.id)) {
                    reconcileMessage.textContent = result.outcome === 'target_state_reached'
                        ? 'O inventário confirmou o estado desejado. A evidência foi anexada ao histórico; o resultado original do job permanece intacto.'
                        : 'O inventário não confirmou o estado desejado. A evidência foi registrada; o resultado original do job permanece intacto.';
                    reconcileMessage.dataset.state = result.outcome === 'target_state_reached' ? 'success' : 'warning';
                }
                var id = packageDetailsCurrent && packageDetailsCurrent.id;
                return id ? reloadPackageDrawer(id) : null;
            }).catch(function (error) {
                if (reconcileMessage) {
                    var messages = {
                        software_operation_not_inconclusive: 'Este job não está elegível para reconciliação.',
                        software_reconciliation_inventory_missing: 'Não há inventário autenticado posterior à tentativa.',
                        software_reconciliation_inventory_incomplete: 'O inventário mais recente não contém uma coleção completa posterior à tentativa.',
                        software_reconciliation_inventory_invalid: 'A evidência de inventário não corresponde à identidade congelada do job.',
                        software_operation_identity_mismatch: 'A identidade atual do endpoint não corresponde ao snapshot do job.',
                        software_reconciliation_identity_insufficient: 'O perfil congelado não contém identidade suficiente para reconciliar com segurança.',
                        software_reconciliation_identity_ambiguous: 'A evidência encontrou mais de um produto compatível; nenhuma conclusão foi registrada.',
                        software_reconciliation_publisher_conflict: 'O publisher observado diverge do publisher aprovado.',
                        software_reconciliation_version_unknown: 'O inventário não informou a versão necessária para confirmar a operação.',
                        software_reconciliation_target_version_unknown: 'O job não contém uma versão alvo imutável para essa atualização.',
                        software_reconciliation_evidence_conflict: 'A evidência conflita com um recibo anterior e não foi aplicada.'
                    };
                    reconcileMessage.textContent = messages[error.code] || error.message;
                    reconcileMessage.dataset.state = 'error';
                }
            }).finally(function () {
                setPackageMutationPending(false);
                if (reconcileButton.isConnected) reconcileButton.disabled = false;
            });
            return;
        }
        var candidateButton = event.target.closest('[data-publisher-candidate]');
        if (candidateButton) {
            var pkg = packageDetailsCurrent && packageDetailsCurrent.id === drawer.dataset.packageId ? packageDetailsCurrent : null;
            var candidate = pkg && pkg.metadata && pkg.metadata.signer_candidates
                ? pkg.metadata.signer_candidates[Number(candidateButton.dataset.publisherCandidate)] : null;
            if (!candidate) return;
            activeTab = 'publishers';
            root.querySelectorAll('[data-software-tab]').forEach(function (tab) {
                var selected = tab.dataset.softwareTab === 'publishers';
                tab.classList.toggle('is-active', selected); tab.setAttribute('aria-selected', selected ? 'true' : 'false');
            });
            root.querySelectorAll('[data-software-panel]').forEach(function (panel) {
                var selected = panel.dataset.softwarePanel === 'publishers'; panel.hidden = !selected; panel.classList.toggle('is-active', selected);
            });
            var createPanel = root.querySelector('[data-publisher-create-panel]');
            createPanel.hidden = false;
            createPanel.querySelector('input[name="friendly_name"]').value = candidate.subject || '';
            createPanel.querySelector('textarea[name="certificate_pem"]').value = candidate.certificate_pem || '';
            createPanel.querySelector('input[name="reason"]').focus();
            if (!publishersLoaded) loadPublishers();
            return;
        }
        var button = event.target.closest('[data-package-action]');
        if (!button) return;
        var action = button.dataset.packageAction;
        var id = drawer.dataset.packageId;
        var revision = Number(drawer.dataset.packageRevision);
        var message = root.querySelector('[data-package-action-message]');
        if (drawer.dataset.packageMutationPending === 'true') {
            if (message) { message.textContent = 'Aguarde a atualização atual do cadastro antes de iniciar outra ação.'; message.dataset.state = 'info'; }
            return;
        }
        if (!id || !Number.isInteger(revision) || revision < 1) {
            if (message) { message.textContent = 'Não foi possível confirmar a revisão atual do cadastro. Reabra o drawer antes de tentar novamente.'; message.dataset.state = 'error'; }
            return;
        }
        if (action === 'delete' && !window.confirm('Excluir definitivamente este cadastro não utilizado e seu arquivo privado? O evento de auditoria será preservado.')) return;
        var reason = (root.querySelector('[data-package-reason]') || {}).value || '';
        if (!reason.trim()) { if (message) { message.textContent = 'Informe o motivo antes de continuar.'; message.dataset.state = 'error'; } return; }
        button.disabled = true;
        setPackageMutationPending(true);
        var payload = { revision: revision, reason: reason.trim() };
        var url = action === 'approve-profile' ? packageProfileUrl(id, true) : packageUrl(id, action === 'delete' ? 'delete/' : action + '/');
        requestJson(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }).then(function () {
            if (action === 'delete') { closeDrawer(); return loadPackages(); }
            return reloadPackageDrawer(id);
        }).catch(function (error) {
            if (message) { message.textContent = error.message; message.dataset.state = 'error'; }
            button.disabled = false;
        }).finally(function () {
            setPackageMutationPending(false);
        });
    }

    root.querySelectorAll("[data-software-tab]").forEach(function (button) {
        button.addEventListener("click", function () {
            activeTab = button.dataset.softwareTab;
            root.querySelectorAll("[data-software-tab]").forEach(function (tab) {
                var selected = tab === button;
                tab.classList.toggle("is-active", selected);
                tab.setAttribute("aria-selected", selected ? "true" : "false");
            });
            root.querySelectorAll("[data-software-panel]").forEach(function (panel) {
                var selected = panel.dataset.softwarePanel === activeTab;
                panel.hidden = !selected;
                panel.classList.toggle("is-active", selected);
            });
            if (activeTab === "uploads" && !packagesLoaded) loadPackages();
            if (activeTab === "publishers" && !publishersLoaded) loadPublishers();
            if (activeTab === "operations") initManualOperations();
        });
    });

    var publisherCreateForm = root.querySelector('[data-publisher-create-form]');
    if (publisherCreateForm) publisherCreateForm.addEventListener('submit', function (event) {
        event.preventDefault();
        var message = root.querySelector('[data-publisher-create-message]');
        var formData = new FormData(publisherCreateForm);
        if (!formData.get('certificate') && !String(formData.get('certificate_pem') || '').trim()) { if (message) { message.textContent='Selecione um certificado público ou use um candidato extraído.'; message.dataset.state='error'; } return; }
        fetch(root.dataset.publisherCreateUrl, {method:'POST', body:formData, credentials:'same-origin', headers:{'X-CSRFToken':csrfToken(), Accept:'application/json'}})
            .then(function (response) { return response.json().then(function (data) { if (!response.ok) throw new Error(data.error || 'Cadastro recusado.'); return data; }); })
            .then(function () { publisherCreateForm.reset(); if (message) { message.textContent='Certificado cadastrado como rascunho; nenhuma confiança foi aprovada.'; message.dataset.state='success'; } publishersLoaded=false; return loadPublishers(); })
            .catch(function (error) { if (message) { message.textContent=error.message; message.dataset.state='error'; } });
    });
    var publisherRefresh = root.querySelector('[data-publisher-refresh]');
    if (publisherRefresh) publisherRefresh.addEventListener('click', function () { publishersLoaded=false; loadPublishers(); });
    var publisherAdd = root.querySelector('[data-publisher-add]');
    if (publisherAdd) publisherAdd.addEventListener('click', function () { var panel=root.querySelector('[data-publisher-create-panel]'); panel.hidden=!panel.hidden; if (!panel.hidden) panel.querySelector('input[name="friendly_name"]').focus(); });
    if (publisherList) publisherList.addEventListener('click', function (event) {
        var button = event.target.closest('button[data-publisher-action],button[data-grant-action]');
        var syncButton = event.target.closest('button[data-sync-endpoint]');
        if (syncButton) {
            var syncReason=window.prompt('Motivo para sincronizar a política assinada neste endpoint:');
            if (!syncReason || !syncReason.trim()) return;
            var syncUrl=root.dataset.publisherSyncBase.replace('00000000-0000-0000-0000-000000000000',encodeURIComponent(syncButton.dataset.syncEndpoint));
            syncButton.disabled=true; publisherMutation(syncUrl,{reason:syncReason.trim()}).catch(function(error){window.alert(error.message);}).finally(function(){syncButton.disabled=false;});
            return;
        }
        if (!button) return;
        var reason = window.prompt('Informe o motivo auditável da operação:');
        if (!reason || !reason.trim()) return;
        var url = button.dataset.publisherAction ? publisherUrl(button.dataset.id, button.dataset.publisherAction) : '/software/publisher-grants/' + encodeURIComponent(button.dataset.id) + '/' + button.dataset.grantAction + '/';
        button.disabled=true; publisherMutation(url,{reason:reason.trim()}).catch(function(error){ window.alert(error.message); }).finally(function(){button.disabled=false;});
    });
    if (publisherList) publisherList.addEventListener('submit', function (event) {
        var form = event.target.closest('[data-grant-form]'); if (!form) return; event.preventDefault();
        var data=new FormData(form); var operations=data.getAll('operation_scopes'); var scope=data.get('scope');
        var endpoints=scope==='global'?[]:data.getAll('endpoint_ids');
        if (!operations.length || (scope==='endpoint' && !endpoints.length)) { window.alert('Selecione endpoints e operações.'); return; }
        publisherMutation(publisherUrl(form.dataset.grantForm,'grants'),{scope:scope,endpoint_ids:endpoints,operation_scopes:operations,reason:data.get('reason')})
            .then(function(){window.alert('Escopo criado como rascunho. Aprove-o separadamente.');})
            .catch(function(error){window.alert(error.message);});
    });

    root.querySelector("[data-software-search]").addEventListener("input", renderInventory);
    root.querySelector("[data-software-freshness]").addEventListener("change", renderInventory);
    root.querySelector("[data-software-search-clear]").addEventListener("click", function () {
        root.querySelector("[data-software-search]").value = "";
        root.querySelector("[data-software-freshness]").value = "all";
        renderInventory();
    });
    root.querySelector("[data-software-refresh]").addEventListener("click", function () {
        loadInventory();
        if (activeTab === "uploads" || packagesLoaded) loadPackages();
    });
    inventoryList.addEventListener("click", function (event) {
        var button = event.target.closest("[data-software-details]");
        if (button) showInventoryDetails(Number(button.dataset.softwareDetails));
    });
    packageList.addEventListener("click", function (event) {
        var link = event.target.closest("[data-package-details]");
        if (!link) return;
        event.preventDefault();
        showPackageDetails(link.dataset.packageDetails);
    });
    root.querySelector('[data-software-add-upload]').addEventListener('click', function () {
        if (can('Upload')) openCreateDrawer();
    });
    root.querySelector('[data-software-drawer-body]').addEventListener('submit', handlePackageForm);
    root.querySelector('[data-software-drawer-body]').addEventListener('click', handlePackageAction);
    root.querySelector('[data-software-drawer-body]').addEventListener('change', function (event) {
        var methodSelect = event.target.closest('[data-detection-check-row] select[name="check_method"]');
        if (methodSelect && packageDetailsCurrent) {
            var checkRow = methodSelect.closest('[data-detection-check-row]');
            var checkIndex = Array.from(checkRow.parentElement.querySelectorAll('[data-detection-check-row]')).indexOf(checkRow);
            checkRow.outerHTML = detectionCheckRow({method: methodSelect.value}, packageDetailsCurrent.package_type, checkIndex);
            return;
        }
        var input = event.target.closest('[data-package-form="create"] input[type="file"]');
        if (!input || !input.files || !input.files[0]) return;
        var form = input.closest('[data-package-form="create"]');
        var name = form && form.elements.namedItem('friendly_name');
        if (name && !name.value.trim()) {
            name.value = input.files[0].name.replace(/\.(?:msi|exe)$/i, '').replace(/[._-]+/g, ' ').trim();
            var message = form.querySelector('[data-form-message]');
            if (message) { message.textContent = 'Nome sugerido pelo arquivo. A análise do conteúdo poderá identificar outro nome de produto; revise antes de salvar.'; message.dataset.state = 'info'; }
        }
    });
    root.querySelector("[data-software-drawer-close]").addEventListener("click", closeDrawer);
    drawerBackdrop.addEventListener("click", closeDrawer);
    document.addEventListener("keydown", function (event) { if (event.key === "Escape" && !drawer.hidden) closeDrawer(); });

    var requestedTab = new URLSearchParams(window.location.search).get('tab');
    if (requestedTab) {
        var requestedButton = root.querySelector('[data-software-tab="' + CSS.escape(requestedTab) + '"]');
        if (requestedButton) requestedButton.click();
    }
    var requestedPackage = new URLSearchParams(window.location.search).get('package_id');
    if (requestedPackage && requestedTab !== 'operations') {
        var uploadTab = root.querySelector('[data-software-tab="uploads"]');
        if (uploadTab) uploadTab.click();
        loadPackages().then(function () { return showPackageDetails(requestedPackage); });
    }
    loadInventory();
})();
