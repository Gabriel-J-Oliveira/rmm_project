(function () {
  'use strict';
  const root = document.querySelector('[data-printer-operations]');
  if (!root) return;
  const apiUrl = root.dataset.apiUrl;
  const endpointId = root.dataset.endpointId;
  const machineId = root.dataset.machineId;
  const profileSelect = root.querySelector('[data-printer-profile]');
  const operationSelect = root.querySelector('[data-printer-operation]');
  const submit = root.querySelector('[data-printer-operate]');
  const status = root.querySelector('[data-printer-operation-status]');
  const labels = {install:'instalar', update:'atualizar', repair:'reparar', remove:'remover', verify:'verificar'};
  let operationAvailable = false;
  let hasEligibleProfile = false;
  let reconciliationRequired = false;
  const errors = {
    printer_operations_disabled:'As operações de impressão estão desativadas no backend.',
    printer_endpoint_not_allowed:'Este endpoint não está autorizado para o piloto de operações de impressão.',
    printer_endpoint_offline:'O agente está offline.',
    printer_identity_ambiguous:'A identidade do endpoint não é única; nenhuma operação foi enviada.',
    printer_operation_capability_unconfirmed:'O agente não anunciou o executor de impressoras compatível.',
    printer_user_scope_unsupported:'Este perfil é de escopo de usuário; o serviço não simula a sessão interativa.',
    printer_driver_package_execution_not_supported:'A instalação de pacote de driver exige um incremento próprio.',
    printer_tcp_driver_must_be_preinstalled:'O perfil TCP/IP precisa de driver preinstalado.',
    printer_operation_reconciliation_required:'Existe uma operação anterior sem resultado reconciliado. Use Verificar; novas mutações ficam bloqueadas até a reconciliação.',
    printer_not_owned_by_nightowl:'A remoção, atualização ou reparo só pode alterar uma fila cujo vínculo de propriedade local esteja comprovado.',
    printer_external_management_conflict:'A fila já existe e não foi criada pelo NightOwl; nenhuma alteração foi aplicada.',
    printer_gpo_managed_conflict:'A fila aparece como administrada por política. O NightOwl não substitui nem contorna essa configuração.',
    printer_policy_inspection_incomplete:'Não foi possível verificar as políticas de impressão com segurança; a operação foi bloqueada.',
    printer_profile_state_mismatch:'A fila existe, mas o driver ou a porta diverge do perfil aprovado. Nenhum sucesso foi declarado.',
    printer_port_configuration_conflict:'A porta já existe com configuração diferente do perfil aprovado; ela não foi reutilizada nem alterada.',
    printer_operation_timeout_reconciliation_required:'A operação excedeu o prazo e seu resultado pode ser ambíguo. Reconcilie antes de tentar novamente.',
    job_conflict:'Há outro job ativo neste endpoint.',
    printer_profile_authorization_revoked:'O perfil foi revogado ou deixou de estar aprovado.',
    printer_profile_snapshot_changed:'A revisão aprovada mudou; recarregue a página.'
  };
  const csrf = () => document.cookie.split('; ').find(x => x.startsWith('csrftoken='))?.split('=').slice(1).join('=') || '';
  const say = text => { status.textContent = text; };
  async function json(url, options) {
    const response = await fetch(url, { credentials:'same-origin', cache:'no-store', ...options });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errors[body.error] || 'A operação não foi aceita (' + (body.error || response.status) + ').');
    return body;
  }
  function updateSubmitState() {
    submit.disabled = !operationAvailable || !hasEligibleProfile ||
      (reconciliationRequired && operationSelect.value !== 'verify');
  }
  function renderProfiles(data) {
    profileSelect.replaceChildren();
    const eligible = (data.profiles || []).filter(item => item.configuration?.connection?.scope === 'machine'
      && item.configuration?.driver?.strategy !== 'approved_package');
    operationAvailable = data.available === true;
    hasEligibleProfile = eligible.length > 0;
    reconciliationRequired = data.reconciliation_required === true;
    for (const profile of eligible) {
      const option = document.createElement('option');
      option.value = profile.profile_id + '|' + profile.revision;
      option.textContent = profile.friendly_name + ' · revisão ' + profile.revision;
      option.dataset.snapshot = JSON.stringify(profile);
      profileSelect.append(option);
    }
    if (!eligible.length) {
      const option = document.createElement('option'); option.value = '';
      option.textContent = 'Nenhum perfil aprovado compatível'; profileSelect.append(option);
    }
    operationSelect.querySelector('option[value="verify"]')?.toggleAttribute('disabled', !data.reconciliation_verify_allowed);
    updateSubmitState();
    if (data.reconciliation_required) say('Uma tentativa anterior aguarda reconciliação. Use Verificar para consultar o estado; alterações permanecem bloqueadas.');
    else if (!data.available) say(errors[data.reason_code] || 'Operações indisponíveis (' + (data.reason_code || 'indisponível') + ').');
    else if (!eligible.length) say('Nenhum perfil aprovado com escopo de máquina e estratégia de driver compatível.');
    else say('Agente autorizado. Cada solicitação será confirmada para este endpoint e perfil.');
    const history = data.history || [];
    if (history.length) {
      const list = document.createElement('ul'); list.className = 'printer-operations__history';
      for (const item of history.slice(0, 10)) {
        const li = document.createElement('li');
        li.textContent = (labels[item.operation] || item.operation || 'Operação') + ' · ' + item.status +
          (item.error_code ? ' · ' + item.error_code : '') + ' · ' + new Date(item.created_at).toLocaleString();
        list.append(li);
      }
      root.querySelector('[data-printer-operation-history]')?.replaceWith(list);
      list.dataset.printerOperationHistory = '';
    }
  }
  async function load() {
    try { renderProfiles(await json(apiUrl)); }
    catch (error) {
      operationAvailable = false;
      hasEligibleProfile = false;
      reconciliationRequired = false;
      updateSubmitState();
      say(error.message);
    }
  }
  operationSelect.addEventListener('change', updateSubmitState);
  profileSelect.addEventListener('change', updateSubmitState);
  async function watch(jobId) {
    const deadline = Date.now() + 130000;
    submit.disabled = true;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1800));
      const job = await json(apiUrl + 'jobs/' + encodeURIComponent(jobId) + '/');
      if (job.status === 'completed') {
        const output = job.result?.output || job.result?.result?.output;
        const completionMessage = output?.state === 'pending_install'
          ? 'A conexão por máquina foi registrada. A efetividade na sessão interativa depende do próximo logon.'
          : output?.state === 'pending_remove'
            ? 'A remoção da conexão por máquina foi solicitada. A sessão interativa poderá mantê-la até o próximo logon.'
          : output?.state === 'removed'
            ? 'A remoção foi confirmada pelo agente.'
            : output?.state === 'not_present'
              ? 'A fila não está presente no contexto de máquina consultado; isso não descreve sessões de usuário.'
              : output?.state === 'divergent'
                ? 'A configuração observada diverge do perfil aprovado. Nenhuma nova mutação será tentada automaticamente.'
                : output?.state === 'partial' || output?.state === 'inconclusive'
                  ? 'O resultado não pode ser confirmado (' + (output?.error_code || output.state) + '). Reconciliação necessária.'
              : 'O agente confirmou o estado da fila: ' + (output?.state || 'resultado recebido') + '.';
        await load();
        say(completionMessage);
        return;
      }
      if (['failed','expired','cancelled','timed_out','unsupported','invalid_parameters','interrupted'].includes(job.status)) {
        say('Operação sem confirmação de sucesso: ' + (job.error_code || job.status) +
          (job.reconciliation_required ? '. Reconciliação manual necessária; não repita automaticamente.' : '.'));
        await load(); return;
      }
      say('Job ' + job.status + ' · despacho ' + (job.dispatched_at ? 'confirmado' : 'aguardando agente') + '.');
    }
    say('Ainda sem resultado final. O job permanece no histórico; consulte antes de repetir.');
  }
  submit.addEventListener('click', async () => {
    const option = profileSelect.selectedOptions[0];
    if (!option?.dataset.snapshot || submit.disabled) return;
    const profile = JSON.parse(option.dataset.snapshot);
    const operation = operationSelect.value;
    const confirmation = 'Confirma ' + labels[operation] + ' a fila do perfil “' + profile.friendly_name +
      '” (revisão ' + profile.revision + ') somente no endpoint ' + endpointId + ' / machine_id ' + machineId + '?';
    if (!window.confirm(confirmation)) return;
    submit.disabled = true; say('Registrando solicitação autorizada…');
    try {
      const body = await json(apiUrl, { method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':csrf()},
        body:JSON.stringify({profile_id:profile.profile_id, revision:profile.revision, operation,
          request_id:crypto.randomUUID(), confirmed_endpoint_id:endpointId}) });
      say('Job criado. Aguardando confirmação real do endpoint…'); await watch(body.job_id);
    } catch (error) { say(error.message); await load(); }
  });
  operationSelect.dispatchEvent(new Event('change'));
  load();
})();
