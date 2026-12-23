const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/js/endpoint_detail.js', 'utf8');
const start = source.indexOf('    function renderQuickActions() {');
const end = source.indexOf('    function jobResultLabel(job) {', start);
assert(start >= 0 && end > start);
const context = {
    endpointDetail: {nativeActions: {windows_restart: {
        id: 'windows_restart', name: 'Gerenciar reinicialização', icon: 'power', display_in_quick_actions: true,
        availability: {enabled: true}
    }}},
    asObject: value => value && typeof value === 'object' ? value : {},
    escapeHtml: value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char])),
    emptyState: () => '<p>Sem ações</p>'
};
vm.runInNewContext(source.slice(start, end) + '; this.renderQuickActions = renderQuickActions;', context);
const html = context.renderQuickActions();
assert.doesNotMatch(html, /Gerenciar reinicialização/, 'restart must not appear in generic quick actions');

const tasksStart = source.indexOf('    function renderTasks(detail) {');
const tasksEnd = source.indexOf('    function renderDiagnostics(detail) {', tasksStart);
assert(tasksStart >= 0 && tasksEnd > tasksStart);
const taskContext = {
    agentLifecycleActionButtons: () => ['<button data-lifecycle>Encerrar</button>'],
    agentManagementActionButtons: () => ['<button data-management>Gerenciar</button>'],
    renderTaskCategory: (name, icon, buttons, options) => `<section data-category="${options.id}">${buttons.join('')}</section>`,
    actionButton: (id, name) => `<button data-endpoint-action="${id}">${name}</button>`,
    asObject: value => value && typeof value === 'object' ? value : {},
    escapeHtml: value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]))
};
vm.runInNewContext(source.slice(tasksStart, tasksEnd) + ';this.renderTasks = renderTasks;', taskContext);
const categories = taskContext.renderTasks({nativeActions: {windows_restart: context.endpointDetail.nativeActions.windows_restart}});
assert.match(categories.critical, /data-endpoint-action="windows_restart"/, 'restart belongs in Ações Críticas');
assert.doesNotMatch(categories.critical, /data-endpoint-action="windows_restart" disabled/, 'enabled specialized availability must leave the action enabled');
assert.doesNotMatch(categories.maintenance, /windows_restart/, 'restart is not duplicated under maintenance');
const unavailable = taskContext.renderTasks({nativeActions: {windows_restart: {
    ...context.endpointDetail.nativeActions.windows_restart,
    availability: {enabled: false, reason: 'restart_capability_unconfirmed'}
}}});
assert.match(unavailable.critical, /data-endpoint-action="windows_restart" disabled title="restart_capability_unconfirmed"/,
  'specialized restart availability reason remains visible');
console.log('endpoint restart action: specialized availability is rendered under Ações Críticas only');
