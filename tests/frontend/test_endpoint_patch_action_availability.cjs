const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.resolve(__dirname, '../../static/js/endpoint_detail.js'), 'utf8');
const helperStart = source.indexOf('    function nativeActionButton(');
const helperEnd = source.indexOf('    function isEndpointUninstalled(', helperStart);
const patchStart = source.indexOf('    function renderPatches(detail) {');
const patchEnd = source.indexOf('    function renderActivity(detail) {', patchStart);
assert(helperStart >= 0 && helperEnd > helperStart && patchStart >= 0 && patchEnd > patchStart,
    'Native action renderer and Patches panel must be extractable for focused tests');

const context = {
    asObject: value => value && typeof value === 'object' && !Array.isArray(value) ? value : {},
    escapeHtml: value => String(value == null ? '' : value).replace(/[&<>"']/g, char =>
        ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char])),
    icon: name => `<i data-icon="${name}"></i>`,
    healthClass: () => 'health-good',
    factList: () => '<dl></dl>',
    formatDate: value => String(value || '-'),
    emptyState: () => '<p>empty</p>',
    labels: {}
};
vm.runInNewContext(source.slice(helperStart, helperEnd) + source.slice(patchStart, patchEnd) +
    '\nthis.renderPatches = renderPatches;', context);

function render(scanEnabled, installEnabled) {
    return context.renderPatches({
        collectionState: {patches: true},
        patches: {pending: [], history: []},
        nativeActions: {
            windows_update_scan: {availability: {enabled: scanEnabled, reason: 'jobs_v2_capability_unconfirmed'}},
            windows_update_install: {availability: {enabled: installEnabled, reason: 'action_capability_unconfirmed'}}
        }
    });
}

const unavailable = render(false, false);
assert.match(unavailable, /data-endpoint-action="windows_update_scan" disabled title="jobs_v2_capability_unconfirmed"/);
assert.match(unavailable, /data-windows-update-open disabled title="action_capability_unconfirmed"/);
assert.match(unavailable, /jobs_v2_capability_unconfirmed/);
assert.match(unavailable, /action_capability_unconfirmed/);

const available = render(true, true);
assert.match(available, /data-endpoint-action="windows_update_scan"(?:(?!disabled)[^>])*?>/);
assert.match(available, /data-windows-update-open(?:(?!disabled)[^>])*?>/);
assert.doesNotMatch(available, /Ação indisponível/);

console.log('endpoint Patches actions follow native API availability and expose exact disabled reasons');
