(function () {
  'use strict';
  const root = document.querySelector('[data-printer-inventory]');
  if (!root) return;
  const refresh = root.querySelector('[data-printer-refresh]');
  const message = root.querySelector('[data-printer-message]');
  const rows = root.querySelector('[data-printer-rows]');
  const empty = root.querySelector('[data-printer-empty]');
  const facts = root.querySelector('[data-printer-facts]');
  const apiUrl = root.dataset.apiUrl;
  const canRefresh = root.dataset.canRefresh === 'yes';
  const errors = {
    collection_disabled: 'A consulta de impressoras está desativada no backend.',
    endpoint_inactive: 'O endpoint não está ativo para novas coletas.',
    endpoint_offline: 'O agente está offline.',
    identity_unavailable: 'A identidade atual do endpoint não está confirmada como única.',
    capability_unconfirmed: 'O agente não anunciou a capacidade de inventário de impressoras; pode ser necessária uma nova versão assinada.',
    job_conflict: 'Há outro job ativo neste endpoint.',
    internal_job_disabled: 'A consulta de impressoras está desativada no backend.',
    printer_inventory_forbidden: 'Seu usuário não tem permissão para solicitar a coleta.'
  };
  const csrf = () => document.cookie.split('; ').find(x => x.startsWith('csrftoken='))?.split('=').slice(1).join('=') || '';
  const setMessage = text => { if (message) message.textContent = text; };
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = text == null || text === '' ? 'Indisponível' : String(text);
    return node;
  };
  const queueTypeLabel = value => ({
    local: 'Fila local', shared: 'Compartilhamento (origem legada não especificada)',
    local_shared: 'Fila local compartilhada', remote_connection: 'Conexão com servidor remoto',
    unknown: 'Origem indisponível'
  }[value] || 'Origem indisponível');
  const small = (text) => el('small', text);
  function renderInventory(data, collectedAt) {
    if (!data || !rows) return;
    rows.replaceChildren();
    const list = Array.isArray(data.printers) ? data.printers : [];
    for (const printer of list) {
      const tr = document.createElement('tr');
      const name = document.createElement('td'); name.append(el('strong', printer.name));
      if (printer.share_name) name.append(small('Compartilhamento: ' + printer.share_name));
      const origin = document.createElement('td'); origin.append(document.createTextNode(queueTypeLabel(printer.queue_type)));
      if (printer.server) origin.append(small('Servidor: ' + printer.server));
      const driver = document.createElement('td'); driver.append(document.createTextNode(printer.driver?.name || 'Indisponível'));
      driver.append(small('Versão: ' + (printer.driver?.version || 'indisponível') + ' · ' + (printer.driver?.architecture || 'arquitetura indisponível')));
      const port = document.createElement('td'); port.append(document.createTextNode(printer.port?.name || 'Indisponível'));
      port.append(small((printer.port?.protocol || 'Protocolo indisponível') + ' · ' + (printer.port?.address || 'Endereço indisponível')));
      const state = el('td', printer.queue_status || 'desconhecido');
      const source = el('td', 'Máquina · GPO: ' + (printer.gpo_origin === 'available' ? 'comprovada' : 'não comprovada'));
      tr.append(name, origin, driver, port, state, source); rows.append(tr);
    }
    if (empty) empty.hidden = list.length > 0;
    if (facts) {
      facts.replaceChildren();
      facts.append(el('span', 'Spooler: ' + (data.spooler?.status || 'desconhecido')),
        el('span', 'Contexto: máquina'), el('span', 'Impressora padrão: indisponível no contexto de serviço'));
    }
    const statusText = {
      available: list.length + ' filas coletadas.',
      identity_mismatch: 'A identidade do endpoint mudou. O inventário da identidade anterior não é apresentado como atual; solicite nova coleta.',
      not_present: 'Coleta concluída: nenhuma fila de impressão configurada.',
      unavailable: 'A fonte de inventário estava indisponível na última coleta.',
      failed: 'A última coleta falhou (' + (data.error_code || 'sem código detalhado') + ').',
      partial: 'Coleta parcial: ' + list.length + ' de ' + data.total_printers + ' filas. ' + (data.error_code || 'informações incompletas.')
    }[data.collection_status] || 'Estado do inventário desconhecido.';
    const ageMs = collectedAt ? Date.now() - new Date(collectedAt).getTime() : 0;
    const stale = collectedAt && Number.isFinite(ageMs) && ageMs > 7 * 24 * 60 * 60 * 1000;
    setMessage(statusText + (collectedAt ? ' Última coleta: ' + new Date(collectedAt).toLocaleString() +
      (stale ? ' · Dados antigos (mais de 7 dias).' : ' · Dados recentes.') : ''));
  }
  async function json(url, options) {
    const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errors[body.error] || 'Não foi possível concluir a consulta (' + response.status + ').');
    return body;
  }
  async function checkAvailability() {
    if (!canRefresh || !refresh) return;
    try {
      const data = await json(apiUrl, { method: 'GET' });
      if (data.inventory) renderInventory(data.inventory, data.collected_at);
      refresh.disabled = !data.available;
      refresh.title = data.available ? 'Solicitar coleta somente leitura' : (errors[data.reason_code] || 'Consulta indisponível.');
      if (!data.available && data.reason_code) setMessage(errors[data.reason_code] || 'Consulta indisponível (' + data.reason_code + ').');
    } catch (error) {
      refresh.disabled = true;
      refresh.title = error.message;
    }
  }
  async function waitForJob(jobId) {
    const statusUrl = apiUrl + 'jobs/' + encodeURIComponent(jobId) + '/';
    const deadline = Date.now() + 95000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1500));
      const state = await json(statusUrl, { method: 'GET' });
      if (state.inventory) { renderInventory(state.inventory, state.inventory.collected_at); return; }
      if (['failed','expired','cancelled','timed_out','unsupported','invalid_parameters','interrupted'].includes(state.status)) {
        setMessage('Coleta não concluída: ' + (state.error_code || state.status) + '.'); return;
      }
      setMessage('Coleta em andamento (' + state.status + ').');
    }
    setMessage('A solicitação continua sem resultado confirmado. Consulte o histórico de Jobs antes de solicitar outra coleta.');
  }
  if (refresh) {
    refresh.addEventListener('click', async () => {
      if (refresh.disabled) return;
      refresh.disabled = true;
      setMessage('Enviando solicitação de inventário somente leitura…');
      try {
        const submitted = await json(apiUrl, { method: 'POST', headers: {
          'Content-Type': 'application/json', 'X-CSRFToken': csrf()
        }, body: JSON.stringify({ request_id: crypto.randomUUID() }) });
        setMessage('Solicitação aceita; aguardando o agente.');
        await waitForJob(submitted.job_id);
      } catch (error) {
        setMessage(error.message);
      } finally {
        await checkAvailability();
      }
    });
    checkAvailability();
  }
})();
