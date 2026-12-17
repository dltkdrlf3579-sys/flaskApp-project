// With Playwright available, set EHS_TEST_BROWSER=msedge and run node --test tests/test_contract_grading.js.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const channel = process.env.EHS_TEST_BROWSER;

// Render the production form and polling responses without importing app.py or connecting to a DB.
const fixture = `
import json
from pathlib import Path
from flask import Flask, render_template
from contract_evaluation import contract_evaluation_bp

app = Flask("fixture", root_path=str(Path.cwd()))
app.register_blueprint(contract_evaluation_bp)
app.jinja_env.filters["date_only"] = lambda value: str(value or "")[:10]
item = dict(item_id="EHS-09", item_name="Risk", score=1, status="scored", max_score=15,
            evidence=[dict(file_id=3, unit_key="page1"), dict(file_id=3)],
            satisfied_requirements=["Review"])
args = dict(evaluation=dict(evaluation_id="CE-test", revision=1, edit_revision=1),
            job=dict(id=1, status="running", attempt=1, retained={}),
            evidence_inputs={1:[dict(id=3, download_url="/original", file_name="example.pdf")]},
            attachments=[], item_results=[item, dict(item_id="EHS-16", max_score=3, score=None, status="not_applicable")])
pages = {}
with app.test_request_context("/"):
    for mode in ("view", "edit"):
        args["can_edit"] = mode == "edit"
        args["job"]["status"] = "running"
        pages[mode] = render_template("contract-evaluation-register.html", **args,
            is_popup=True, grading_choices=[item], draft_scope="demo", save_request_key="a",
            max_upload_size_mb=10, allowed_extensions=["pdf"])
        for stage in ("running", "completed"):
            args["job"]["status"] = stage
            pages[mode + stage] = render_template("includes/contract_evaluation_results.html", **args)
print(json.dumps(pages, ensure_ascii=True))
`;

test('grading polls preserve details and evidence opens without replacing the evaluation',
    {skip: !channel}, async t => {
        const {chromium} = require('playwright');
        const pages = JSON.parse(execFileSync('python', ['-c', fixture], {cwd: root, encoding: 'utf8'}));
        const browser = await chromium.launch({channel, headless: true});
        t.after(() => browser.close());
        for (const mode of ['edit', 'view']) {
            const context = await browser.newContext();
            const origin = 'http://127.0.0.1:59432';
            let poll = 0;
            await context.route('**/*', route => {
                const url = new URL(route.request().url());
                if (url.origin !== origin) return route.abort();
                if (url.pathname === '/static/js/contract-evaluation-grading.js') {
                    return route.fulfill({path: path.join(root, url.pathname)});
                }
                if (url.searchParams.get('panel') === 'grading') {
                    const html = pages[mode + (++poll === 2 ? 'completed' : 'running')];
                    return route.fulfill({json: {html, grading_key: 'test', files: []}});
                }
                if (url.pathname === '/form') return route.fulfill({contentType: 'text/html', body: pages[mode]});
                if (url.pathname.startsWith('/static/')) return route.abort();
                return route.fulfill({contentType: 'text/plain', body: 'source'});
            });
            const page = await context.newPage();
            page.setDefaultTimeout(6000);
            await page.goto(origin + '/form');
            const evidence = page.locator('[data-detail-key="EHS-09:evidence"]');
            const risk = page.locator('[data-detail-key="EHS-09:risk"]');
            const previous = await evidence.elementHandle();
            await evidence.locator('summary').click();
            await risk.locator('summary').click();
            await previous.waitForElementState('hidden');
            assert(await evidence.evaluate(e => e.open));
            assert(await risk.evaluate(e => e.open));
            await risk.locator('summary').click();
            await page.waitForSelector('#grading-panel[data-active="0"]');
            assert.equal(await page.locator('.separate-check').count(), 4);
            for (const n of [12, 22, 24, 25]) {
                const row = page.locator('[data-item-id="EHS-' + n + '"]');
                assert.equal(await row.locator('.sheet-score').innerText(), '별도확인');
                assert.equal(await row.locator('.sheet-reason').innerText(), '대시보드 등에서 별도로 확인 필요');
                assert(await row.locator('.sheet-score').evaluate(e => e.scrollWidth <= e.clientWidth));
            }
            assert.equal(await page.locator('[data-item-id="EHS-16"] .sheet-score').innerText(), 'NA');
            assert(await evidence.evaluate(e => e.open));
            assert(!await risk.evaluate(e => e.open));
            for (const link of await evidence.locator('a').all()) {
                const url = await link.evaluate(a => a.href);
                const [child] = await Promise.all([context.waitForEvent('page', {timeout: 6000}), link.click()]);
                await child.waitForURL(url, {timeout: 6000});
                assert(await child.evaluate(() => window.opener === null));
                await child.close();
                assert.equal(page.url(), origin + '/form');
                assert(await evidence.evaluate(e => e.open));
            }
            await context.close();
        }
    });
