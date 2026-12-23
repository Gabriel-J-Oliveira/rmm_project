const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const cases = [
    ['static/js/jobs.js', '    function jobResult(job) {', '    function jobType(job) {'],
    ['static/js/endpoint_detail.js', '    function jobResultLabel(job) {', '    function lastUpdateJob(detail) {']
];
for (const [file, startMarker, endMarker] of cases) {
    const source = fs.readFileSync(file, 'utf8');
    const start = source.indexOf(startMarker);
    const end = source.indexOf(endMarker, start);
    assert(start >= 0 && end > start, `${file} result formatter is locatable`);
    const context = {};
    const name = file.includes('jobs.js') ? 'jobResult' : 'jobResultLabel';
    vm.runInNewContext(source.slice(start, end) + `;this.render=${name};`, context);
    const message = context.render({status: 'failed', type: 'operational_action',
        resultJson: {error_code: 'admin_native_outcome_unconfirmed', native_diagnostic: {
            stage: 'launch_protection_query', code: 'win32_failure', native_error_code: 5
        }}});
    assert.equal(message, 'Falha nativa na etapa launch_protection_query (Win32 5)');
}
console.log('Sanitized native service failure stage and Win32 code render in endpoint and jobs history.');
