const assert = require('node:assert/strict');
const fs = require('node:fs');

const js = fs.readFileSync('static/js/printer_campaigns.js', 'utf8');
const css = fs.readFileSync('static/css/printer_campaigns.css', 'utf8');
const template = fs.readFileSync('templates/dashboard/software_inventory.html', 'utf8');

assert.match(template, /data-printer-campaign-root/);
assert.match(template, /data-printer-campaign-preview/);
assert.match(template, /data-campaign-confirm-check/);
assert.match(template, /data-campaign-create disabled/);
assert.match(template, /<input type="datetime-local" name="scheduled_at">/);
assert.match(template, /data-campaign-endpoint-prev/);
assert.match(template, /data-campaign-endpoint-next/);
assert.match(template, /data-can-verify-printer-campaigns=/);
assert.match(js, /credentials:\s*'same-origin'/);
assert.match(js, /X-CSRFToken/);
assert.match(js, /preflight_token/);
assert.match(js, /preflight_snapshot_sha256/);
assert.match(js, /data-campaign-detail-page/);
assert.match(js, /Pendente de logon não é sucesso/);
assert.match(js, /A prévia não materializa jobs/);
assert.match(js, /scheduled: 'Agendada'/);
assert.match(js, /install: 'Instalar'/);
assert.match(js, /Campanha · '\s*\+ statusLabel\(c\.operation\)/);
assert.match(js, /item\.origin\.kind === 'execution_policy'/);
assert.match(js, /page\.dataset\.canVerifyPrinterCampaigns === 'true'/);
assert.match(js, /'expired'\]\.indexOf\(target\.state\)/);
assert.match(js, /Campanha manual/);
assert.match(js, /Origem: <strong>/);
assert.match(js, /data-label="Histórico"/);
assert.doesNotMatch(js, /Math\.random|setInterval|setTimeout/);
assert.match(css, /\.printer-campaign-list\{display:grid;grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
assert.match(css, /@media\(max-width:760px\).*?\.printer-campaign-list\{grid-template-columns:1fr\}/s);
assert.match(css, /\.printer-campaign-table-wrap td::before\{content:attr\(data-label\)/);

console.log('Printer campaign UI contract passed.');
