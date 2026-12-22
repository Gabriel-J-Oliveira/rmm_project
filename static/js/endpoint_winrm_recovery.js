(() => {
    'use strict';
    const root = document.querySelector('[data-endpoint-detail]');
    const context = document.querySelector('[data-winrm-context]');
    if (!root || !context) return;

    const indicator = root.querySelector('[data-winrm-indicator]');
    const compactAgent = root.querySelector('[data-winrm-compact-agent]');
    const compactLastTest = root.querySelector('[data-winrm-compact-last-test]');
    const summary = root.querySelector('[data-winrm-recovery-summary]');
    const historyList = root.querySelector('[data-winrm-history]');
    const reason = root.querySelector('[data-winrm-recovery-reason]');
    const openButton = root.querySelector('[data-winrm-recovery-open]');
    const diagnoseButton = root.querySelector('[data-winrm-diagnose-open]');
    const followButton = root.querySelector('[data-winrm-recovery-follow]');
    const form = root.querySelector('[data-winrm-recovery]');
    const modal = root.querySelector('[data-recovery-modal]');
    const key = `nightowl.terminal.accounts.${context.dataset.user}.${context.dataset.endpoint}`;
    let remote = {}, latest = null, latestDiagnostic = null, trackedId = null, trackedKind = 'recovery', trackedOperation = null, allowed = false, diagnosticAllowed = false, recoveryNeedsReconciliation = false, mode = 'recovery';
    let statusReceived = false, pending = false, checkingWinrm = false, timer = null, deadline = 0;
    try { remote = JSON.parse(document.getElementById('winrm-last-check').textContent); } catch (_) {}

    const make = (tag, text, className) => {
        const element = document.createElement(tag);
        if (text !== undefined) element.textContent = text;
        if (className) element.className = className;
        return element;
    };

    function diagnosticLabel(code) {
        const labels = {
            agent_service_running: 'Serviço NightOwl está em execução.',
            agent_service_missing: 'Serviço NightOwl não foi encontrado.',
            agent_service_stopped: 'Serviço NightOwl está parado.',
            agent_configuration_missing: 'Arquivo de configuração do agente não encontrado.',
            agent_configuration_invalid: 'Configuração local inválida ou incompleta.',
            local_machine_identity_mismatch: 'O Machine ID configurado não corresponde ao endpoint.',
            local_identity_file_missing: 'Arquivo local de identidade não encontrado.',
            local_identity_file_invalid_or_mismatched: 'O arquivo de identidade local está inválido ou divergente.',
            backend_tls_validation_failed: 'A validação TLS para o backend falhou.',
            backend_https_unreachable: 'O endpoint não conseguiu alcançar o backend por HTTPS.',
            backend_dns_resolution_failed: 'O nome do backend não foi resolvido pelo DNS do endpoint.',
            scm_recorded_unexpected_service_termination: 'O SCM registrou encerramento inesperado do serviço.',
            agent_service_reported_nonzero_exit_code: 'O serviço do agente reportou código de saída diferente de zero.',
            agent_log_contains_heartbeat_timeout: 'O log recente do agente contém timeout de heartbeat.',
            agent_binary_missing: 'Executável do agente ausente.',
            updater_binary_missing: 'Executável updater ausente.',
            agent_signature_not_valid: 'Assinatura Authenticode do agente não é válida.',
            updater_signature_not_valid: 'Assinatura Authenticode do updater não é válida.',
            no_definitive_failure_observed: 'A coleta não confirmou uma falha definitiva.',
            service_exit_or_startup_failure: 'Falha de saída ou inicialização do serviço.',
            agent_service_removed_or_installation_incomplete: 'Possível remoção do serviço ou instalação incompleta.',
            network_policy_dns_or_backend_availability: 'Possível bloqueio de rede, DNS ou indisponibilidade do backend.',
            endpoint_dns_configuration_or_name_resolution: 'Possível falha de configuração ou resolução DNS.',
            agent_process_crash_or_unhandled_failure: 'Possível encerramento inesperado ou falha não tratada do processo.',
            windows_service_start_or_runtime_failure: 'Possível falha de inicialização ou execução do serviço Windows.',
            agent_to_backend_network_or_authentication_path: 'Possível falha de rede ou autenticação entre agente e backend.',
            available_evidence_did_not_confirm_a_root_cause: 'As evidências coletadas não confirmam a causa raiz.',
            review_service_exit_codes_and_recent_events: 'Revisar os códigos de saída e eventos recentes do serviço.',
            inspect_configuration_integrity_without_exposing_credentials: 'Verificar a integridade da configuração sem expor credenciais.',
            stop_recovery_and_resolve_identity_binding: 'Interromper recuperação e resolver o vínculo de identidade.',
            resolve_local_identity_file_before_agent_reenrollment: 'Corrigir o arquivo de identidade antes de novo vínculo do agente.',
            verify_signed_installer_and_installed_file_inventory: 'Verificar o instalador assinado e os arquivos instalados.',
            verify_agent_configuration_presence_without_exposing_credentials: 'Verificar se o arquivo de configuração existe, sem expor credenciais.',
            verify_local_identity_file_before_agent_reenrollment: 'Verificar a presença do arquivo de identidade antes de qualquer novo vínculo.',
            verify_binary_provenance_before_recovery: 'Confirmar a procedência do binário antes de qualquer recuperação.',
            review_backend_certificate_trust_and_hostname: 'Revisar cadeia de confiança e hostname do certificado do backend.',
            review_remote_dns_route_firewall_and_backend_health: 'Revisar DNS, rota, firewall e saúde do backend.',
            review_endpoint_dns_configuration_and_resolution: 'Revisar DNS do endpoint e sua resolução.',
            correlate_service_termination_with_dotnet_events_and_agent_log: 'Correlacionar o encerramento com eventos .NET e log do agente.',
            review_agent_service_exit_codes_and_correlated_event_timestamps: 'Revisar exit codes e horários dos eventos correlatos.',
            compare_backend_dns_tls_and_recent_agent_error_timestamps: 'Comparar DNS/TLS do backend com os horários dos erros recentes.'
        };
        return labels[code] || String(code || '').replaceAll('_', ' ');
    }

    function renderDiagnostic(parent, diagnostic) {
        [['Fatos confirmados', diagnostic.facts], ['Causas prováveis (hipóteses)', diagnostic.hypotheses], ['Ações recomendadas', diagnostic.recommendations]].forEach(([title, values]) => {
            const section = make('section'); section.append(make('strong', title));
            const list = make('ul'); (Array.isArray(values) ? values : []).forEach(value => list.append(make('li', diagnosticLabel(value))));
            if (!list.childElementCount) list.append(make('li', 'Nenhum item registrado.'));
            section.append(list); parent.append(section);
        });
        const categories = [
            ['Identidade Windows', diagnostic.identity], ['Versão do agente', diagnostic.agent_version],
            ['Execução do PowerShell', diagnostic.execution],
            ['Serviço do agente', diagnostic.services], ['Updater sob demanda e tarefa do Tray', {execution_model:diagnostic.updater_service_model,processes:diagnostic.updater_processes,tray_task:diagnostic.tray_task}],
            ['Estado das coletas', diagnostic.collection_status],
            ['Binários e integridade', diagnostic.binaries], ['Configuração e identidade local', diagnostic.configuration],
            ['DNS, HTTPS e TLS do backend', diagnostic.backend], ['Eventos do SCM', diagnostic.scm_events],
            ['Eventos .NET', diagnostic.dotnet_events], ['Logs recentes sanitizados', diagnostic.logs]
        ];
        categories.forEach(([title, value]) => {
            const details = make('details');
            details.append(make('summary', title));
            details.append(make('pre', JSON.stringify(value ?? null, null, 2)));
            parent.append(details);
        });
    }

    function renderDiagnosticFailure(parent, failure) {
        const labels = {
            PYTHON_ENVIRONMENT: 'Ambiente Python local',
            DJANGO_SETUP: 'Inicialização Django',
            PYTHON_CONFIGURATION: 'Configuração local',
            IMPLEMENTATION_IMPORT: 'Importação do diagnóstico',
            AD_IDENTITY: 'Validação da identidade no AD',
            TLS: 'Validação TLS',
            AUTHENTICATION: 'Autenticação WinRM',
            AUTHORIZATION: 'Autorização da conta',
            IDENTITY: 'Validação da identidade remota',
            REMOTE_PARSE: 'Análise sintática do PowerShell',
            REMOTE_DEPENDENCY: 'Dependência remota',
            REMOTE_COLLECTION: 'Coleta remota',
            REMOTE_EXECUTION: 'Execução remota',
            RESULT_PROCESSING: 'Processamento do resultado'
        };
        const section = make('section');
        section.append(make('strong', 'Falha no diagnóstico'));
        const list = make('ul');
        list.append(make('li', `Etapa: ${labels[failure.stage] || failure.stage || 'não informada'}`));
        if (failure.category) list.append(make('li', `Categoria: ${failure.category}`));
        if (Number.isInteger(failure.remote_exit_code)) list.append(make('li', `Exit code remoto: ${failure.remote_exit_code}`));
        if (failure.code) list.append(make('li', `Código: ${failure.code}`));
        if (failure.stderr) list.append(make('li', `Detalhe sanitizado: ${failure.stderr}`));
        section.append(list);
        parent.append(section);
    }

    function winrmLabel() {
        if (checkingWinrm) return 'Verificando';
        if (remote.wsman === 'reachable') return 'WS-Man acessível';
        if (remote.tcp === 'unavailable' || remote.wsman === 'unavailable') return 'Indisponível';
        return 'Não verificado';
    }

    function resultLabel(job) {
        if (!job) return 'Nenhuma tentativa registrada';
        if (job.heartbeat_confirmed === true && job.status !== 'COMPLETED') return 'Heartbeat posterior confirmado; resultado reconciliado';
        if (job.status === 'COMPLETED') return 'Recuperação concluída; heartbeat novo confirmado';
        if (job.status === 'OUTCOME_UNKNOWN' || job.error_code === 'HEARTBEAT_TIMEOUT') return 'Comando executado; serviço/heartbeat sem confirmação completa';
        if (job.status === 'FAILED' || job.status === 'INTERRUPTED') return 'Falhou';
        return 'Em andamento';
    }

    function errorLabel(code) {
        const labels = {
            AUTHENTICATION_FAILED: 'Credenciais Windows rejeitadas.',
            ADMIN_REQUIRED: 'A conta autenticada não tem privilégios administrativos efetivos.',
            REMOTE_IDENTITY_MISMATCH: 'A identidade remota não corresponde ao endpoint selecionado.',
            RECOVERY_IDENTITY_CONFLICT: 'A identidade do endpoint mudou ou está conflitante; nenhuma ação foi autorizada.',
            WINRM_UNAVAILABLE: 'WinRM não está disponível no endpoint.',
            TLS_VALIDATION_FAILED: 'A validação TLS do WinRM falhou.',
            RECOVERY_RESTART_CONFIRMATION_REQUIRED: 'O serviço já está em execução. Marque a confirmação explícita para reiniciá-lo.',
            RECOVERY_RECONCILIATION_REQUIRED: 'A tentativa anterior não teve resultado confirmado. Uma nova recuperação está bloqueada até um heartbeat válido; use Diagnosticar agente para coletar evidências sem repetir o comando.',
            INSTALL_ALREADY_RUNNING: 'Outra operação remota está em andamento.',
            AGENT_DIAGNOSTIC_FAILED: 'A coleta remota não foi concluída.',
            AGENT_DIAGNOSTIC_UNAVAILABLE: 'O serviço de diagnóstico está temporariamente indisponível.'
        };
        return labels[code] || 'A operação não foi aceita. Consulte o código e o histórico técnico.';
    }

    function historyStatus(item) {
        if (item.operation === 'winrm_connectivity') {
            const tcp = item.tcp === 'reachable' ? 'alcançável' : item.tcp === 'unavailable' ? 'indisponível' : 'não verificado';
            const wsman = item.wsman === 'reachable' ? 'alcançável' : item.wsman === 'unavailable' ? 'indisponível' : item.wsman === 'not_verified' ? 'desafiou autenticação' : 'não verificado';
            const auth = item.authentication === 'validated' ? 'validada' : 'não verificada';
            return `TCP ${tcp}; WS-Man ${wsman}; autenticação ${auth}${item.error_code ? `; código ${item.error_code}` : ''}`;
        }
        if (item.operation === 'agent_diagnostic') return item.status === 'COMPLETED' ? 'Diagnóstico concluído' : item.status === 'RUNNING' ? 'Diagnóstico em andamento' : `Diagnóstico falhou${item.error_code ? `: ${item.error_code}` : ''}`;
        if (item.heartbeat_confirmed === true && item.status !== 'COMPLETED') return 'Heartbeat posterior confirmado; resultado reconciliado';
        if (item.status === 'COMPLETED') return 'Recuperado; heartbeat novo confirmado';
        if (item.status === 'OUTCOME_UNKNOWN' || item.error_code === 'HEARTBEAT_TIMEOUT') return 'Sem confirmação';
        if (item.status === 'FAILED' || item.status === 'INTERRUPTED') return `Falhou${item.error_code ? `: ${item.error_code}` : ''}`;
        return 'Em andamento';
    }

    function renderHistory(items) {
        if (!historyList) return;
        historyList.replaceChildren();
        if (items === null) {
            historyList.append(make('li', 'Histórico indisponível no momento.'));
            return;
        }
        if (!Array.isArray(items) || items.length === 0) {
            historyList.append(make('li', 'Nenhuma operação WinRM registrada para este endpoint.'));
            return;
        }
        items.forEach(item => {
            const operation = item.operation === 'winrm_connectivity' ? 'Verificação de conectividade' : item.operation === 'agent_diagnostic' ? 'Diagnóstico do agente' : 'Recuperação do agente';
            const timestamp = item.created_at ? new Date(item.created_at).toLocaleString() : 'horário não informado';
            const actor = item.requested_by ? ` · operador ${item.requested_by}` : '';
            const stage = item.stage && item.stage !== 'UNKNOWN' ? ` · etapa ${item.stage}` : '';
            const row = make('li', `${timestamp} · ${operation}: ${historyStatus(item)}${stage}${actor}`);
            if (item.operation === 'agent_diagnostic' && item.diagnostic) {
                const details = make('details');
                details.append(make('summary', 'Ver fatos, hipóteses e recomendações'));
                renderDiagnostic(details, item.diagnostic); row.append(details);
            } else if (item.operation === 'offline_recovery') {
                row.append(make('small', `Comando: ${item.command_executed === true ? 'executado' : item.command_executed === false ? 'não executado' : 'não confirmado'} · serviço: ${item.service_state || 'não verificado'} · heartbeat: ${item.heartbeat_confirmed === true ? 'confirmado' : item.heartbeat_confirmed === false ? 'aguardando/não confirmado' : 'não verificado'}`));
            }
            historyList.append(row);
        });
    }

    function disabledReason() {
        if (pending) return 'Solicitação de recuperação em andamento.';
        if (!statusReceived) return 'Aguardando validação de elegibilidade pelo backend.';
        if (recoveryNeedsReconciliation) return 'A recuperação anterior permanece inconclusiva. Uma nova tentativa está bloqueada; diagnóstico somente leitura continua disponível.';
        if (allowed) return '';
        if (String(context.dataset.agentStatus || '').toLowerCase() === 'online') return 'O agente está online; recuperação via WinRM só é permitida para endpoint offline elegível.';
        return 'Não elegível: identidade única, credencial válida, heartbeat antigo e ausência de operação conflitante são obrigatórios.';
    }

    function updateSummary() {
        if (compactAgent) compactAgent.textContent = `Agente: ${context.dataset.agentStatus || 'Não verificado'}`;
        if (compactLastTest) compactLastTest.textContent = remote.checked_at ? `Último teste: ${remote.checked_at}` : 'Último teste: não realizado';
        if (indicator) {
            indicator.textContent = `WinRM: ${winrmLabel()}`;
            indicator.title = `Última verificação: ${remote.checked_at || 'não informada'}; transporte HTTPS/${remote.port || 5986}; TCP: ${remote.tcp || 'não verificado'}; WS-Man: ${remote.wsman || 'não verificado'}; autenticação: ${remote.authentication || 'não verificada'}; ${remote.error || ''}`;
        }
        if (summary) {
            const checked = remote.checked_at ? `Último teste: ${remote.checked_at}.` : 'Teste remoto ainda não executado.';
            summary.textContent = `Agente: ${context.dataset.agentStatus}. WinRM: ${winrmLabel()}. ${checked} Recuperação: ${resultLabel(latest)}${latest && latest.created_at ? ` (${latest.created_at})` : ''}.`;
        }
        const why = disabledReason();
        if (openButton) {
            openButton.disabled = !form || !allowed || pending;
            openButton.title = why;
        }
        if (diagnoseButton) {
            diagnoseButton.disabled = !form || !diagnosticAllowed || pending;
            diagnoseButton.title = pending ? 'Há uma operação WinRM em andamento.' : diagnosticAllowed ? 'Coleta remota somente leitura.' : 'Aguardando validação de elegibilidade pelo backend.';
        }
        if (reason) {
            reason.textContent = why;
            reason.hidden = !why;
        }
        if (followButton) {
            const newest = latestDiagnostic && (!latest || Date.parse(latestDiagnostic.created_at) > Date.parse(latest.created_at)) ? latestDiagnostic : latest;
            followButton.disabled = !newest;
            followButton.textContent = newest && ['RUNNING', 'QUEUED'].includes(newest.status) ? 'Acompanhar operação' : 'Ver última operação';
        }
    }

    function accounts() {
        try {
            const stored = JSON.parse(localStorage.getItem(key) || '[]');
            return Array.isArray(stored) ? stored.filter(value => typeof value === 'string' && value.length <= 256).slice(0, 10) : [];
        } catch (_) { return []; }
    }

    function remember(value) {
        if (!value) return;
        try { localStorage.setItem(key, JSON.stringify([value, ...accounts().filter(item => item.toLowerCase() !== value.toLowerCase())].slice(0, 10))); } catch (_) {}
    }

    const shade = make('div', undefined, 'winrm-drawer-shade');
    const drawer = make('aside', undefined, 'winrm-recovery-drawer');
    shade.hidden = drawer.hidden = true;
    drawer.setAttribute('aria-label', 'Acompanhamento da recuperação');
    const head = make('header'), heading = make('h2', 'Operação WinRM'), close = make('button', 'Fechar');
    close.type = 'button';
    const content = make('div');
    head.append(heading, close);
    drawer.append(head, content);
    document.body.append(shade, drawer);

    function hideDrawer() {
        drawer.hidden = shade.hidden = true;
        if (timer) { clearTimeout(timer); timer = null; }
    }

    function renderDrawer(timedOut = false) {
        content.replaceChildren();
        const current = trackedId ? trackedOperation : trackedKind === 'diagnostic' ? latestDiagnostic : latest;
        content.append(make('p', timedOut ? 'Prazo de acompanhamento encerrado; consulte o histórico para o estado mais recente.' : trackedKind === 'diagnostic' ? historyStatus(current || {}) : resultLabel(current)));
        if (!current || (trackedId && current.id !== trackedId)) {
            content.append(make('p', 'Registro desta operação não está disponível na consulta mais recente.'));
            return;
        }
        const finished = current.finished_at || new Date().toISOString();
        const seconds = current.started_at ? Math.max(0, Math.floor((Date.parse(finished) - Date.parse(current.started_at)) / 1000)) : 0;
        content.append(make('p', `Etapa registrada: ${current.stage || 'não informada'} · tempo decorrido: ${Number.isFinite(seconds) ? seconds : 0}s`));
        if (trackedKind === 'diagnostic' && current.failure) {
            renderDiagnosticFailure(content, current.failure);
            return;
        }
        if (trackedKind === 'diagnostic' && current.diagnostic) {
            renderDiagnostic(content, current.diagnostic);
            return;
        }
        const stages = make('ol');
        const labels = ['Identificação do computador', 'Conexão e autenticação WinRM', 'Verificação do serviço NightOwl', 'Recuperação do serviço', 'Confirmação de novo heartbeat'];
        const hasRecoveryEvidence = ['WAITING_HEARTBEAT', 'COMPLETED'].includes(current.stage);
        labels.forEach((label, index) => {
            let state = 'não informada';
            if (hasRecoveryEvidence && index < 4) state = 'confirmada';
            if (index === 4 && current.stage === 'WAITING_HEARTBEAT') state = 'aguardando ou sem confirmação';
            if (index === 4 && current.status === 'COMPLETED') state = 'confirmada';
            stages.append(make('li', `${label}: ${state}`));
        });
        content.append(stages);
        if (current.error_code) content.append(make('p', `Código: ${current.error_code}`));
    }

    async function refresh(operationId = null) {
        const statusUrl = new URL(context.dataset.statusUrl, window.location.href);
        if (operationId) statusUrl.searchParams.set('operation_id', operationId);
        const response = await fetch(statusUrl, {
            credentials: 'same-origin', cache: 'no-store', headers: {Accept: 'application/json'}
        });
        if (!response.ok) throw new Error('status_unavailable');
        const data = await response.json();
        if (operationId) {
            trackedOperation = data.followed_operation && data.followed_operation.id === operationId
                ? data.followed_operation : null;
        }
        latest = data.latest_recovery;
        latestDiagnostic = data.latest_diagnostic;
        recoveryNeedsReconciliation = data.recovery_requires_reconciliation === true;
        renderHistory(Array.isArray(data.history) ? data.history : null);
        allowed = data.can_recover === true;
        diagnosticAllowed = data.can_diagnose === true;
        statusReceived = true;
        if (data.agent_status) context.dataset.agentStatus = ({online: 'Online', offline: 'Offline', unknown: 'Não verificado'})[data.agent_status] || data.agent_status;
        updateSummary();
        return data;
    }

    function follow() {
        if (drawer.hidden) return;
        refresh(trackedId).then(() => {
            renderDrawer();
            const current = trackedId ? trackedOperation : trackedKind === 'diagnostic' ? latestDiagnostic : latest;
            if (current && ['RUNNING', 'QUEUED'].includes(current.status)) {
                if (Date.now() >= deadline) { renderDrawer(true); return; }
                timer = setTimeout(follow, 3000);
            }
        }).catch(() => renderDrawer(true));
    }

    function openDrawer(id = null, kind = 'recovery') {
        trackedId = id;
        trackedKind = kind;
        trackedOperation = null;
        drawer.hidden = shade.hidden = false;
        deadline = Date.now() + 660000;
        renderDrawer();
        follow();
    }

    close.addEventListener('click', hideDrawer);
    shade.addEventListener('click', hideDrawer);
    followButton?.addEventListener('click', () => {
        const useDiagnostic = latestDiagnostic && (!latest || Date.parse(latestDiagnostic.created_at) > Date.parse(latest.created_at));
        openDrawer(useDiagnostic ? latestDiagnostic.id : latest && latest.id, useDiagnostic ? 'diagnostic' : 'recovery');
    });
    function showCredentials(nextMode) {
        mode = nextMode;
        if (!form || (mode === 'recovery' ? !allowed : !diagnosticAllowed) || !modal) return;
        const known = form.querySelector('[data-recovery-known]');
        known.replaceChildren();
        const other = make('option', 'Usar outra conta');
        other.value = '';
        known.append(other);
        accounts().forEach(name => { const option = make('option', name); option.value = name; known.append(option); });
        form.elements.username.value = '';
        form.elements.password.value = '';
        form.action = mode === 'diagnostic' ? form.dataset.diagnoseUrl : form.dataset.recoveryUrl;
        root.querySelector('[data-winrm-modal-title]').textContent = mode === 'diagnostic' ? 'Diagnosticar agente' : 'Recuperar agente';
        root.querySelector('[data-winrm-submit]').textContent = mode === 'diagnostic' ? 'Iniciar diagnóstico' : 'Recuperar agente';
        root.querySelector('[data-winrm-restart-option]').hidden = mode === 'diagnostic';
        form.querySelector('[data-winrm-recovery-status]').textContent = '';
        modal.hidden = false;
        form.elements.username.focus();
    }
    openButton?.addEventListener('click', () => showCredentials('recovery'));
    diagnoseButton?.addEventListener('click', () => showCredentials('diagnostic'));

    if (form) {
        const username = form.elements.username, password = form.elements.password;
        const submit = form.querySelector('button[type="submit"]');
        const feedback = form.querySelector('[data-winrm-recovery-status]');
        form.querySelector('[data-recovery-known]').addEventListener('change', event => { username.value = event.target.value; });
        form.querySelector('[data-recovery-cancel]').addEventListener('click', () => { password.value = ''; modal.hidden = true; });
        window.addEventListener('pagehide', () => { password.value = ''; });
        form.addEventListener('submit', async event => {
            event.preventDefault();
            const requestMode = mode;
            if (pending || (requestMode === 'recovery' ? !allowed : !diagnosticAllowed) || location.protocol !== 'https:') { password.value = ''; return; }
            pending = true;
            submit.disabled = true;
            feedback.textContent = 'Solicitação em andamento; aguarde o backend.';
            updateSummary();
            const used = username.value.trim();
            const controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 30000);
            const bodyData = {username: used, password: password.value};
            if (requestMode === 'recovery') bodyData.restart_running = form.elements.restart_running.checked;
            let body = JSON.stringify(bodyData);
            password.value = '';
            try {
                const request = fetch(form.action, {
                    method: 'POST', credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
                    headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.elements.csrfmiddlewaretoken.value}, body
                });
                body = null;
                const response = await request, data = await response.json();
                if (data.job_id) remember(used);
                modal.hidden = true;
                if (!response.ok && data.error_code) {
                    await refresh();
                    openDrawer();
                    content.prepend(make('p', errorLabel(data.error_code)));
                    feedback.textContent = errorLabel(data.error_code);
                    return;
                }
                await refresh();
                if (response.ok && data.job_id) openDrawer(data.job_id, requestMode === 'diagnostic' ? 'diagnostic' : 'recovery');
                else openDrawer();
            } catch (_) {
                body = null;
                modal.hidden = true;
                try { await refresh(); } catch (_) {}
                openDrawer();
                content.prepend(make('p', 'Sem confirmação da solicitação; consulte o registro antes de tentar novamente.'));
            } finally {
                clearTimeout(timeout);
                password.value = '';
                pending = false;
                submit.disabled = false;
                updateSummary();
            }
        });
    }

    document.addEventListener('nightowl:winrm-checking', () => { checkingWinrm = true; updateSummary(); });
    document.addEventListener('nightowl:winrm-checked', event => {
        checkingWinrm = false;
        if (event.detail) remote = event.detail;
        updateSummary();
        refresh().catch(() => renderHistory(null));
    });
    updateSummary();
    refresh().catch(() => { statusReceived = false; updateSummary(); });
})();
