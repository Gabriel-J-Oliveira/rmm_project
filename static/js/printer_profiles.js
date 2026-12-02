(function () {
    "use strict";
    var root = document.querySelector('[data-software-root]');
    if (!root || !root.querySelector('[data-printer-profiles-list]')) return;

    var list = root.querySelector('[data-printer-profiles-list]');
    var state = root.querySelector('[data-printer-profiles-state]');
    var drawer = root.querySelector('[data-software-drawer]');
    var backdrop = root.querySelector('[data-software-drawer-backdrop]');
    var profiles = [];
    var packages = [];
    var loaded = false;
    var truncated = false;
    var marker = '00000000-0000-0000-0000-000000000000';
    var csrf = function () {
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : (root.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
    };
    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
            return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
        });
    }
    function setState(message, kind) {
        state.textContent = message || '';
        state.dataset.state = kind || 'info';
        state.hidden = !message;
    }
    function request(url, options) {
        options = options || {};
        var headers = Object.assign({Accept:'application/json'}, options.headers || {});
        if (options.method && options.method !== 'GET') headers['X-CSRFToken'] = csrf();
        return fetch(url, Object.assign({}, options, {headers:headers, credentials:'same-origin'})).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (body) {
                if (!response.ok) throw new Error(body.error || (response.status === 403 ? 'forbidden' : 'request_failed'));
                return body;
            });
        });
    }
    function profileUrl(base, id) { return base.replace(marker, encodeURIComponent(id)); }
    function actionUrl(base, id, revision) {
        return profileUrl(base.replace(/999999(?=\/$)/, String(revision)), id);
    }
    function drawerOpen(kicker, title, subtitle, html) {
        root.querySelector('[data-software-drawer-kicker]').textContent = kicker;
        root.querySelector('[data-software-drawer-title]').textContent = title;
        root.querySelector('[data-software-drawer-subtitle]').textContent = subtitle || '';
        root.querySelector('[data-software-drawer-body]').innerHTML = html;
        drawer.hidden = false; drawer.setAttribute('aria-hidden', 'false'); drawer.classList.add('is-open');
        backdrop.hidden = false; document.body.classList.add('drawer-open');
        var close = root.querySelector('[data-software-drawer-close]'); if (close) close.focus();
        if (window.lucide && window.lucide.createIcons) window.lucide.createIcons();
    }
    function closeDrawer() {
        drawer.setAttribute('aria-hidden', 'true'); drawer.hidden = true; drawer.classList.remove('is-open');
        backdrop.hidden = true; document.body.classList.remove('drawer-open');
    }
    function render() {
        if (!loaded) return;
        if (!profiles.length) { list.innerHTML = ''; setState('Nenhum perfil de impressão cadastrado.', 'empty'); return; }
        setState(truncated ? 'Exibindo os primeiros 500 perfis. Solicite a paginação do catálogo se o limite for atingido.' : '', truncated ? 'warning' : '');
        list.innerHTML = profiles.map(function (item) {
            var cfg = item.current && item.current.configuration || {};
            var connection = cfg.connection || {};
            var driver = cfg.driver || {};
            var endpoint = connection.type === 'shared_unc' ? connection.path : connection.address
                ? connection.address + ' · ' + (connection.queue_name || 'fila sem nome técnico') +
                    (connection.protocol ? ' · ' + connection.protocol.toUpperCase() : '')
                : 'Conexão não configurada';
            return '<article class="printer-profile-card"><div class="printer-profile-card-top"><span class="printer-profile-status status-' + esc(item.status) + '">' + esc(statusLabel(item.status)) + '</span><span>Revisão ' + esc(item.current_revision) + '</span></div>' +
                '<button type="button" class="printer-profile-name" data-printer-profile-open="' + esc(item.id) + '">' + esc(item.friendly_name) + '</button>' +
                '<p>' + esc(connection.type === 'shared_unc' ? 'Fila compartilhada UNC' : connection.type === 'tcp_ip' ? 'Impressora TCP/IP' : 'Tipo não definido') + ' · ' + esc(endpoint) + '</p>' +
                '<dl><div><dt>Contexto</dt><dd>' + esc(scopeLabel(connection.scope)) + '</dd></div><div><dt>Driver</dt><dd>' + esc(driver.strategy || 'Não definido') + (driver.name ? ' · ' + esc(driver.name) : '') + '</dd></div></dl></article>';
        }).join('');
        if (window.lucide && window.lucide.createIcons) window.lucide.createIcons();
    }
    function statusLabel(value) { return ({draft:'Rascunho', approved:'Aprovado', revoked:'Revogado'})[value] || value || 'Desconhecido'; }
    function scopeLabel(value) { return ({machine:'Máquina', user:'Usuário'})[value] || 'Não definido'; }
    function load(force) {
        if (loaded && !force) { render(); return Promise.resolve(); }
        setState('Carregando perfis…', 'loading');
        return request(root.dataset.printerProfilesUrl).then(function (data) {
            profiles = Array.isArray(data.items) ? data.items : [];
            packages = Array.isArray(data.driver_packages) ? data.driver_packages : [];
            truncated = data.truncated === true;
            loaded = true; render();
        }).catch(function (error) { setState(error.message === 'forbidden' ? 'Seu usuário não tem permissão para consultar os perfis.' : 'Não foi possível carregar os perfis. Tente novamente.', 'error'); });
    }
    function openForm(item) {
        var current = item && item.current || {};
        var cfg = current.configuration || {};
        var connection = cfg.connection || {};
        var protocolParameters = connection.protocol_parameters || {};
        var driver = cfg.driver || {};
        var packageId = driver.package && driver.package.id || '';
        var canCreate = root.dataset.canCreatePrinterProfiles === 'true';
        var canEdit = root.dataset.canEditPrinterProfiles === 'true';
        var canSave = item ? canEdit : canCreate;
        var body = '<form class="printer-profile-form" data-printer-profile-form data-profile-id="' + esc(item ? item.id : '') + '" data-current-revision="' + esc(item ? item.current_revision : '') + '">' +
            '<label>Nome amigável <b>*</b><input name="friendly_name" maxlength="180" required value="' + esc(current.friendly_name || '') + '" ' + (canSave ? '' : 'disabled') + '></label>' +
            '<label>Descrição<textarea name="description" maxlength="1000" rows="3" ' + (canSave ? '' : 'disabled') + '>' + esc(current.description || '') + '</textarea></label>' +
            (canSave ? '<label>Motivo da revisão <b>*</b><input name="reason" maxlength="500" required></label>' : '') +
            '<fieldset><legend>Conexão desejada</legend><label>Tipo<select name="connection_type" data-connection-type ' + (canSave ? '' : 'disabled') + '><option value="shared_unc" ' + (connection.type === 'shared_unc' ? 'selected' : '') + '>Fila compartilhada UNC</option><option value="tcp_ip" ' + (connection.type === 'tcp_ip' ? 'selected' : '') + '>Impressora TCP/IP direta</option></select></label>' +
            '<label>Contexto<select name="scope" ' + (canSave ? '' : 'disabled') + '><option value="machine" ' + (connection.scope === 'machine' ? 'selected' : '') + '>Máquina</option><option value="user" ' + (connection.scope === 'user' ? 'selected' : '') + '>Usuário</option></select></label>' +
            '<label data-connection-unc>Identidade técnica UNC<input name="unc_path" maxlength="512" placeholder="\\\\servidor\\fila" value="' + esc(connection.type === 'shared_unc' ? connection.path : '') + '" ' + (canSave ? '' : 'disabled') + '></label>' +
            '<div class="printer-profile-ip-fields" data-connection-ip><label>Endereço IP/DNS<input name="address" maxlength="253" value="' + esc(connection.type === 'tcp_ip' ? connection.address : '') + '" ' + (canSave ? '' : 'disabled') + '></label>' +
            '<label>Nome técnico da fila<input name="queue_name" maxlength="180" value="' + esc(connection.type === 'tcp_ip' ? connection.queue_name || '' : '') + '" ' + (canSave ? '' : 'disabled') + '></label>' +
            '<label>Protocolo<select name="protocol" data-tcp-protocol ' + (canSave ? '' : 'disabled') + '><option value="">Selecione o protocolo</option><option value="raw" ' + (connection.protocol === 'raw' ? 'selected' : '') + '>RAW</option><option value="lpr" ' + (connection.protocol === 'lpr' ? 'selected' : '') + '>LPR</option></select></label>' +
            '<div data-raw-parameters><label>Porta RAW<input name="raw_port" type="number" min="1" max="65535" placeholder="Porta definida pelo administrador" value="' + esc(connection.protocol === 'raw' ? protocolParameters.port : '') + '" ' + (canSave ? '' : 'disabled') + '></label></div>' +
            '<div data-lpr-parameters><label>Porta LPR<input name="lpr_port" type="number" min="1" max="65535" placeholder="Porta definida pelo administrador" value="' + esc(connection.protocol === 'lpr' ? protocolParameters.port : '') + '" ' + (canSave ? '' : 'disabled') + '></label><label>Fila remota LPR<input name="lpr_queue_name" maxlength="180" value="' + esc(connection.protocol === 'lpr' ? protocolParameters.remote_queue_name || '' : '') + '" ' + (canSave ? '' : 'disabled') + '></label><label class="printer-profile-checkbox"><input type="checkbox" name="lpr_byte_counting" ' + (protocolParameters.byte_counting ? 'checked' : '') + ' ' + (canSave ? '' : 'disabled') + '>Usar byte counting LPR</label></div></div></fieldset>' +
            '<fieldset><legend>Driver</legend><label>Estratégia<select name="driver_strategy" data-driver-strategy ' + (canSave ? '' : 'disabled') + '><option value="server_managed" ' + (driver.strategy === 'server_managed' ? 'selected' : '') + '>Gerenciado pelo servidor de impressão</option><option value="approved_package" ' + (driver.strategy === 'approved_package' ? 'selected' : '') + '>Pacote MSI/EXE aprovado no NightOwl</option><option value="preinstalled" ' + (driver.strategy === 'preinstalled' ? 'selected' : '') + '>Driver compatível já instalado</option></select></label>' +
            '<label>Nome técnico do driver<input name="driver_name" maxlength="180" value="' + esc(driver.name || '') + '" ' + (canSave ? '' : 'disabled') + '></label>' +
            '<label data-driver-architecture>Arquitetura declarada<select name="architecture" ' + (canSave ? '' : 'disabled') + '><option value="">Selecione a arquitetura conhecida</option><option value="x86" ' + (driver.architecture === 'x86' ? 'selected' : '') + '>x86</option><option value="x64" ' + (driver.architecture === 'x64' ? 'selected' : '') + '>x64</option><option value="arm64" ' + (driver.architecture === 'arm64' ? 'selected' : '') + '>ARM64</option></select><small>A declaração de arquitetura não comprova compatibilidade efetiva do driver com o endpoint.</small></label>' +
            '<label data-driver-package>Pacote MSI/EXE aprovado<select name="package_id" ' + (canSave ? '' : 'disabled') + '><option value="">Selecione um cadastro</option>' + packages.map(function (pkg) { return '<option value="' + esc(pkg.id) + '" ' + (pkg.id === packageId ? 'selected' : '') + '>' + esc(pkg.friendly_name) + ' · ' + esc(pkg.package_type.toUpperCase()) + ' · r' + esc(pkg.artifact_revision) + '</option>'; }).join('') + '</select><small>A aprovação do pacote e a confiança do publisher são verificações distintas; nenhum driver será instalado nesta etapa.</small></label>' +
            '<div class="printer-profile-reference" data-driver-reference><label>Referência declarativa<select name="reference_format" ' + (canSave ? '' : 'disabled') + '><option value="">Nenhuma</option><option value="inf" ' + (driver.reference_format === 'inf' ? 'selected' : '') + '>INF</option><option value="cat" ' + (driver.reference_format === 'cat' ? 'selected' : '') + '>CAT</option></select></label><label>Nome/identificador da referência<input name="reference_name" maxlength="180" value="' + esc(driver.reference_name || '') + '" ' + (canSave ? '' : 'disabled') + '><small>Referência apenas; não representa arquivo confiável nem autorização de instalação.</small></label></div></fieldset>' +
            '<p class="printer-profile-message" data-profile-form-message role="status"></p>' + (canSave ? '<div class="printer-profile-actions"><button class="refresh-button" type="submit">Salvar como nova revisão</button></div>' : '') + '</form>';
        drawerOpen(item ? 'Catálogo de impressão' : 'Novo perfil', item ? item.friendly_name : 'Cadastrar perfil de impressão', item ? 'Revisão ' + item.current_revision + ' · alterações geram revisão em rascunho' : 'Configuração desejada · sem operações remotas', body);
        var form = root.querySelector('[data-printer-profile-form]');
        if (form) {
            form.addEventListener('change', toggleConditionals);
            form.addEventListener('submit', saveForm);
            toggleConditionals.call(form);
        }
    }
    function toggleConditionals() {
        var form = this.matches && this.matches('form') ? this : this.closest('form');
        if (!form) return;
        var isUnc = form.elements.connection_type.value === 'shared_unc';
        var protocol = form.elements.protocol.value;
        var approved = form.elements.driver_strategy.value === 'approved_package';
        var preinstalled = form.elements.driver_strategy.value === 'preinstalled';
        form.querySelector('[data-connection-unc]').hidden = !isUnc;
        form.querySelector('[data-connection-ip]').hidden = isUnc;
        form.querySelector('[data-raw-parameters]').hidden = isUnc || protocol !== 'raw';
        form.querySelector('[data-lpr-parameters]').hidden = isUnc || protocol !== 'lpr';
        form.querySelector('[data-driver-package]').hidden = !approved;
        form.querySelector('[data-driver-reference]').hidden = approved;
        form.querySelector('[data-driver-architecture]').hidden = form.elements.driver_strategy.value === 'server_managed';
        form.elements.unc_path.required = isUnc;
        form.elements.address.required = !isUnc;
        form.elements.queue_name.required = !isUnc;
        form.elements.protocol.required = !isUnc;
        form.elements.raw_port.required = !isUnc && protocol === 'raw';
        form.elements.lpr_port.required = !isUnc && protocol === 'lpr';
        form.elements.lpr_queue_name.required = !isUnc && protocol === 'lpr';
        form.elements.driver_name.required = preinstalled;
        form.elements.package_id.required = approved;
        form.elements.architecture.required = form.elements.driver_strategy.value !== 'server_managed';
        if (form.elements.driver_strategy.value === 'server_managed') form.elements.architecture.value = '';
    }
    function saveForm(event) {
        event.preventDefault();
        var form = event.currentTarget;
        var message = form.querySelector('[data-profile-form-message]');
        var data = new FormData(form);
        var connection = data.get('connection_type') === 'shared_unc'
            ? {type:'shared_unc', scope:data.get('scope'), path:data.get('unc_path')}
            : {type:'tcp_ip', scope:data.get('scope'), address:data.get('address'), queue_name:data.get('queue_name'),
                protocol:data.get('protocol'), protocol_parameters:data.get('protocol') === 'raw'
                    ? {port:Number(data.get('raw_port'))}
                    : {port:Number(data.get('lpr_port')), remote_queue_name:data.get('lpr_queue_name'), byte_counting:data.get('lpr_byte_counting') === 'on'}};
        var driver = {strategy:data.get('driver_strategy'), name:data.get('driver_name'), architecture:data.get('architecture') || ''};
        if (driver.strategy === 'approved_package') driver.package_id = data.get('package_id');
        if (driver.strategy !== 'approved_package' && data.get('reference_format')) {
            driver.reference_format = data.get('reference_format'); driver.reference_name = data.get('reference_name');
        }
        var payload = {friendly_name:data.get('friendly_name'), description:data.get('description'), reason:data.get('reason'), configuration:{schema_version:2, connection:connection, driver:driver}};
        var id = form.dataset.profileId;
        if (id) payload.expected_revision = Number(form.dataset.currentRevision);
        var button = form.querySelector('[type=submit]'); button.disabled = true;
        request(id ? profileUrl(root.dataset.printerProfileReviseBase, id) : root.dataset.printerProfileCreateUrl, {
            method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
        }).then(function () { loaded = false; return load(true); }).then(function () {
            closeDrawer();
            setState('Revisão salva como rascunho; requer aprovação explícita.', 'success');
        }).catch(function (error) { message.textContent = errorLabel(error.message); message.dataset.state = 'error'; button.disabled = false; });
    }
    function errorLabel(code) {
        return ({forbidden:'Seu usuário não tem permissão para esta operação.', stale_revision:'O perfil mudou desde que foi aberto; recarregue antes de editar.',
            configuration_invalid:'A configuração possui campos ausentes ou não permitidos.', unc_path_invalid:'Informe o caminho UNC no formato \\\\servidor\\fila.',
            address_invalid:'Informe um endereço IPv4, IPv6 ou DNS válido.', tcp_port_invalid:'A porta TCP deve estar entre 1 e 65535.',
            tcp_profile_contract_incomplete:'Informe fila técnica, protocolo e parâmetros explícitos para criar nova revisão TCP/IP.',
            tcp_protocol_invalid:'Selecione RAW ou LPR.', tcp_protocol_parameters_invalid:'Informe somente os parâmetros correspondentes ao protocolo selecionado.',
            driver_architecture_required:'Selecione uma arquitetura conhecida para a estratégia de driver escolhida.',
            printer_profile_digest_mismatch:'O conteúdo da revisão não corresponde ao digest registrado; a referência foi bloqueada.',
            driver_package_not_approved:'O pacote do driver não está aprovado ou não possui artefato íntegro.',
            driver_package_snapshot_stale:'O pacote do driver mudou ou foi revogado após a criação desta revisão. Crie uma nova revisão.',
            server_managed_requires_unc:'O driver gerenciado pelo servidor exige conexão com fila compartilhada UNC.', audit_persist_failed:'A alteração não foi salva porque a auditoria não pôde ser persistida.'})[code] || 'Não foi possível salvar: ' + code;
    }
    function openDetail(id) {
        request(profileUrl(root.dataset.printerProfileDetailBase, id)).then(function (payload) {
            var item = payload.item;
            var current = item.current || {};
            var cfg = current.configuration || {};
            var conn = cfg.connection || {};
            var driver = cfg.driver || {};
            var tcpParameters = conn.protocol_parameters || {};
            var protocolSummary = conn.protocol === 'raw' ? 'RAW · porta ' + tcpParameters.port
                : conn.protocol === 'lpr' ? 'LPR · porta ' + tcpParameters.port + ' · fila remota ' + tcpParameters.remote_queue_name +
                    ' · byte counting ' + (tcpParameters.byte_counting ? 'ativado' : 'desativado') : 'protocolo pendente de atualização';
            var connectionLabel = conn.type === 'shared_unc' ? 'Fila compartilhada UNC · ' + conn.path
                : conn.type === 'tcp_ip' ? 'TCP/IP · ' + conn.address + ' · fila ' + (conn.queue_name || 'não informada') + ' · ' + protocolSummary : 'Não definida';
            var history = (item.revisions || []).map(function (revision) {
                return '<li><div><strong>Revisão ' + esc(revision.revision) + ' · ' + esc(statusLabel(revision.status)) + '</strong><span>' + esc(revision.friendly_name) + ' · ' + esc(new Date(revision.created_at).toLocaleString('pt-BR')) + '</span><code>SHA-256 configuração: ' + esc(revision.configuration_sha256) + '</code></div>' +
                    '<small>Alteração: ' + esc(revision.change_reason || 'Não informado') + '</small>' +
                    (revision.approval_reason ? '<small>Aprovação: ' + esc(revision.approval_reason) + '</small>' : '') + (revision.revocation_reason ? '<small>Revogação: ' + esc(revision.revocation_reason) + '</small>' : '') + '</li>';
            }).join('');
            var controls = '<div class="printer-profile-actions">' + (root.dataset.canEditPrinterProfiles === 'true' ? '<button type="button" class="refresh-button" data-profile-edit="' + esc(item.id) + '">Criar nova revisão</button>' : '') +
                (current.status === 'draft' && root.dataset.canApprovePrinterProfiles === 'true' ? '<button type="button" class="refresh-button" data-profile-approve="' + esc(item.id) + '" data-revision="' + esc(current.revision) + '">Aprovar revisão</button>' : '') +
                (current.status === 'approved' && root.dataset.canRevokePrinterProfiles === 'true' ? '<button type="button" class="refresh-button" data-profile-revoke="' + esc(item.id) + '" data-revision="' + esc(current.revision) + '">Revogar</button>' : '') + '</div>';
            drawerOpen('Catálogo de impressão', item.friendly_name, 'Revisão atual ' + item.current_revision + ' · ' + statusLabel(item.status),
                '<section class="software-detail-section"><h3>Configuração desejada</h3><dl class="software-detail-grid"><div><dt>Conexão</dt><dd>' + esc(connectionLabel) + '</dd></div><div><dt>Contexto</dt><dd>' + esc(scopeLabel(conn.scope)) + '</dd></div><div><dt>Driver</dt><dd>' + esc(driver.strategy || 'Não definido') + (driver.name ? ' · ' + esc(driver.name) : '') + '</dd></div><div><dt>Arquitetura declarada</dt><dd>' + esc(driver.architecture || 'Não especificada') + ' · compatibilidade: ' + esc(driver.architecture_compatibility === 'not_verified' ? 'não verificada' : driver.architecture_compatibility === 'managed_by_print_server' ? 'gerenciada pelo servidor' : 'não comprovada') + '</dd></div><div><dt>Referência INF/CAT</dt><dd>' + esc(driver.reference_name ? driver.reference_format.toUpperCase() + ' · ' + driver.reference_name + ' (somente referência)' : 'Não informada') + '</dd></div><div><dt>Pacote</dt><dd>' + esc(driver.package ? driver.package.friendly_name + ' · ' + driver.package.package_type.toUpperCase() + ' · ' + driver.package.sha256 + ' · cadastro atual: ' + (current.software_package_current_status || 'desconhecido') + (current.software_package_binding_matches === false ? ' · vínculo divergiu desde a revisão' : '') : 'Não se aplica') + '</dd></div><div><dt>Descrição</dt><dd>' + esc(current.description || 'Sem descrição') + '</dd></div></dl><p>Cadastro não instala nem aplica a configuração em endpoints. Arquitetura declarada não equivale à compatibilidade verificada.</p></section>' + controls +
                '<section class="software-detail-section"><h3>Histórico imutável</h3><ol class="printer-profile-history">' + history + '</ol></section>');
        }).catch(function (error) { drawerOpen('Catálogo de impressão', 'Não foi possível abrir', '', '<p class="printer-profile-message" data-state="error">' + esc(errorLabel(error.message)) + '</p>'); });
    }
    function action(event) {
        var open = event.target.closest('[data-printer-profile-open]');
        if (open) { openDetail(open.dataset.printerProfileOpen); return; }
        if (event.target.closest('[data-printer-profile-edit]')) { var id = event.target.closest('[data-printer-profile-edit]').dataset.profileEdit; var item = profiles.find(function (p) { return p.id === id; }); if (item) openForm(item); return; }
        var approve = event.target.closest('[data-profile-approve]');
        var revoke = event.target.closest('[data-profile-revoke]');
        if (approve || revoke) {
            var button = approve || revoke; var reason = window.prompt(approve ? 'Motivo da aprovação desta revisão:' : 'Motivo da revogação desta revisão:');
            if (!reason || !reason.trim()) return;
            var base = approve ? root.dataset.printerProfileApproveBase : root.dataset.printerProfileRevokeBase;
            request(actionUrl(base, button.dataset.profileApprove || button.dataset.profileRevoke, button.dataset.revision), {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({reason:reason.trim()})})
                .then(function () { loaded = false; return load(true); }).then(function () { openDetail(button.dataset.profileApprove || button.dataset.profileRevoke); })
                .catch(function (error) { window.alert(errorLabel(error.message)); });
        }
    }
    root.addEventListener('click', action);
    root.addEventListener('click', function (event) {
        if (event.target.closest('[data-printer-profile-add]')) openForm(null);
        if (event.target.closest('[data-printer-profile-refresh]')) load(true);
        if (event.target.closest('[data-software-tab="printer-profiles"]')) load(false);
    });
}());
