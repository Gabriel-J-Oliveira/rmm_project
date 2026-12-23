const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const jobsSource = fs.readFileSync('static/js/jobs.js', 'utf8');
const jobResultStart = jobsSource.indexOf('    function jobResult(job) {');
const jobResultEnd = jobsSource.indexOf('    function jobType(job) {', jobResultStart);
assert(jobResultStart >= 0 && jobResultEnd > jobResultStart, 'jobs result renderer is locatable');
const jobsContext = {};
vm.runInNewContext(jobsSource.slice(jobResultStart, jobResultEnd) + ';this.render=jobResult;', jobsContext);
const nonzeroOutput = { process_exit_code: 5, processing_confirmed: false };
assert.equal(jobsContext.render({ type: 'operational_action', payload: { action_id: 'gpupdate' }, status: 'completed', resultJson: { output: nonzeroOutput } }),
  'gpupdate terminou com código 5; aplicação da política não confirmada');
assert.equal(jobsContext.render({ type: 'operational_action', payload: { action_id: 'gpupdate' }, status: 'completed', result: JSON.stringify({ output: nonzeroOutput }) }),
  'gpupdate terminou com código 5; aplicação da política não confirmada');

const detailSource = fs.readFileSync('static/js/endpoint_detail.js', 'utf8');
const detailStart = detailSource.indexOf('    function jobResultLabel(job) {');
const detailEnd = detailSource.indexOf('    function ', detailStart + 15);
assert(detailStart >= 0 && detailEnd > detailStart, 'endpoint GPUpdate renderer is locatable');
const detailContext = {};
vm.runInNewContext(detailSource.slice(detailStart, detailEnd) + ';this.render=jobResultLabel;', detailContext);
assert.equal(detailContext.render({ type: 'operational_action', payload: { action_id: 'gpupdate' }, status: 'completed',
  resultJson: { output: nonzeroOutput } }), 'gpupdate terminou com código 5; aplicação da política não confirmada');
console.log('GPUpdate non-zero exit is visible in jobs and endpoint history.');
