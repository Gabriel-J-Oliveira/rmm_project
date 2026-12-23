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
assert.match(html, /data-endpoint-action="windows_restart"/);
assert.match(html, /Gerenciar reinicialização/);
assert.doesNotMatch(html, /data-endpoint-action="windows_restart" disabled/);
console.log('endpoint restart quick action: visible and enabled when backend availability permits');
