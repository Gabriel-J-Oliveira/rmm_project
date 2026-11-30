const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
    const rootDir = path.resolve(__dirname, '../..');
    const partial = fs.readFileSync(path.join(rootDir, 'templates/dashboard/stable_coverage_panel.html'), 'utf8');
    const html = `<!doctype html><html data-theme="dark"><head><meta charset="utf-8"><base href="http://fleet.test/"></head><body>
      <main><section id="rollout-operations" data-can-change="true">
        <div role="tablist"><button id="tab-campaigns" role="tab" aria-controls="campaigns-panel" aria-selected="true">Campanhas</button>
        <button id="tab-stable-coverage" role="tab" aria-controls="stable-coverage-panel" aria-selected="false" tabindex="-1">Cobertura Stable</button></div>
        <section id="campaigns-panel" role="tabpanel"><select id="rollout-campaign"><option value="${'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'}">Original</option></select>
          <form id="rollout-control-form"><input name="csrfmiddlewaretoken" value="test"></form><p id="rollout-message"></p>
          <dl id="rollout-summary"></dl><div id="rollout-actions"></div><table><tbody id="rollout-waves"></tbody></table><table><tbody id="rollout-targets"></tbody></table></section>
        ${partial}</section></main></body></html>`;
    const releaseId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
    const campaignId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
    const counts = {updated: 1, already_current: 0, running: 1, awaiting_dispatch: 0, offline_before: 0,
        offline_after: 0, retry: 0, condition: 0, reconciliation: 0, failed: 0, rollback: 0, cancelled: 0, excluded: 1};
    const requests = [];
    const browser = await chromium.launch({headless: true,
        ...(process.env.NIGHTOWL_TEST_CHROME ? {executablePath: process.env.NIGHTOWL_TEST_CHROME} : {}),
        ...(!process.env.NIGHTOWL_TEST_CHROME && process.env.NIGHTOWL_BROWSER_CHANNEL ? {channel: process.env.NIGHTOWL_BROWSER_CHANNEL} : {})});
    try {
        const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
        const errors = []; page.on('pageerror', error => errors.push(error.message));
        await page.route('**/api/agent/stable-coverage/**', route => {
            const url = new URL(route.request().url()); requests.push(url.pathname + url.search);
            if (url.pathname.endsWith('/rounds/')) return route.fulfill({json: {items: [{sequence: 1, purpose: 'catch_up', evaluated_at: '2026-11-30T10:00:00Z', eligible: 1, excluded: 0, already_current: 0, execution_campaign: {id: campaignId, state: 'running'}, cohort_hash: 'a'.repeat(64)}], pagination: {page: 1, pages: 1, total: 1, page_size: 10}}});
            if (url.pathname.endsWith('/attempts/')) return route.fulfill({json: {items: [{ordinal: 1, job_id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc', outcome: 'succeeded', reason_code: '', evidence: {health_confirmed: true}, reconciled_at: '2026-11-30T10:01:00Z'}]}});
            const selected = url.searchParams.get('release') || releaseId;
            return route.fulfill({json: {release: {id: selected, version: '1.0.0', status: 'published', paused: false, revoked: false},
                releases: [{id: releaseId, version: '1.0.0', status: 'published', paused: false, revoked: false, current: true}],
                summary: {eligible: 2, covered: 1, observed: 3, percentage: 50, counts}, scope: 'observed_only',
                last_evaluated_at: '2026-11-30T10:00:00Z', campaign: {id: campaignId, state: 'completed'},
                active_campaign: {id: campaignId, state: 'running'},
                filters: {states: Object.keys(counts), reasons: [{code: 'synthetic_reason', count: 1}], selected: Object.fromEntries(['q','state','reason','version','heartbeat'].map(key => [key, url.searchParams.get(key) || '']))},
                pagination: {page: Number(url.searchParams.get('page') || 1), page_size: 25, total: 2, pages: 1},
                items: [{id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', target_id: 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee', campaign_id: campaignId, hostname: 'DESKTOP-01', state: 'updated', reason: '', observed_version: '1.0.0', current_version: '1.0.0', heartbeat: 'offline', last_seen_at: '2026-11-30T09:00:00Z'},
                    {id: 'ffffffff-ffff-4fff-8fff-ffffffffffff', target_id: null, campaign_id: campaignId, hostname: 'DESKTOP-02', state: 'excluded', reason: 'synthetic_reason', observed_version: '0.9.0', current_version: '0.9.0', heartbeat: 'online'}]}});
        });
        await page.setContent(html);
        await page.addStyleTag({path: path.join(rootDir, 'static/css/nightowl.css')});
        await page.addStyleTag({path: path.join(rootDir, 'static/css/rollout_operations.css')});
        await page.addStyleTag({path: path.join(rootDir, 'static/css/stable_coverage.css')});
        await page.addScriptTag({path: path.join(rootDir, 'static/js/stable_coverage.js')});
        await page.locator('#tab-stable-coverage').click();
        await page.keyboard.press('ArrowLeft');
        assert.equal(await page.locator('#tab-campaigns').getAttribute('aria-selected'), 'true');
        await page.keyboard.press('ArrowRight');
        await page.waitForFunction(() => document.querySelector('[data-stable-items] tr'));
        assert.match(await page.locator('[data-stable-summary]').innerText(), /50%/);
        assert.match(await page.locator('[data-stable-items]').innerText(), /offline/);
        const filteredResponse = page.waitForResponse(response => new URL(response.url()).searchParams.get('state') === 'running');
        await page.locator('[data-stable-facets] button').filter({hasText: 'Em execução'}).click();
        await filteredResponse;
        assert.ok(requests.some(url => url.includes('state=running')));
        await page.locator('[data-stable-items] button').filter({hasText: 'Tentativas'}).click();
        await page.locator('[data-attempt-dialog]').waitFor({state: 'visible'});
        assert.match(await page.locator('[data-attempt-items]').innerText(), /succeeded/);
        await page.keyboard.press('Escape');
        await page.locator('.stable-rounds summary').click();
        await page.locator('[data-stable-rounds] button').click();
        await page.waitForFunction(() => document.querySelector('#tab-campaigns').getAttribute('aria-selected') === 'true');
        assert.equal(await page.locator('#rollout-campaign').inputValue(), campaignId);
        await page.locator('#tab-stable-coverage').click();
        await page.setViewportSize({width: 1440, height: 900});
        const out = path.join(rootDir, 'artifacts/stable-coverage'); fs.mkdirSync(out, {recursive: true});
        await page.screenshot({path: path.join(out, 'coverage-desktop.png'), fullPage: true});
        await page.setViewportSize({width: 400, height: 844});
        const layout = await page.evaluate(() => ({width: innerWidth, scrollWidth: document.documentElement.scrollWidth,
            panelWidth: document.querySelector('#stable-coverage-panel').getBoundingClientRect().width}));
        assert.ok(layout.panelWidth <= 400 && layout.scrollWidth <= layout.width, JSON.stringify(layout));
        await page.screenshot({path: path.join(out, 'coverage-mobile.png'), fullPage: true});
        await page.locator('[data-filter-query]').fill('DESKTOP-01');
        await page.locator('[data-filter-version]').fill('1.0');
        await page.locator('[data-filter-heartbeat]').selectOption('offline');
        await page.locator('[data-filter-reason]').selectOption('synthetic_reason');
        await page.locator('[data-filter-apply]').click();
        assert.ok(requests.some(url => url.includes('q=DESKTOP-01') && url.includes('version=1.0')
            && url.includes('heartbeat=offline') && url.includes('reason=synthetic_reason')));
        assert.deepEqual(errors, []);
        console.log('Stable coverage browser PASS: tabs, summary, offline history, filters, attempts drawer, linked campaign, desktop/mobile.');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
