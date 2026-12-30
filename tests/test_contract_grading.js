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
            job=dict(id=1, status="running", attempt=1, retained={}, api_metrics=dict(
                age=1, active=7, limit=80, peak=20, image=2, text=5, waiting=13, queued=4, files=8,
                completed=8, total=21, elapsed=1214, avg_image=12.3, avg_text=125.5, timeout=3,
                retries=3, recovered=2, calls={"text":41,"image":117}, rate_wait=0, slot_wait=4, backoff=0)),
            evidence_inputs={1:[dict(id=3, download_url="/original", file_name="example.pdf")]},
            attachments=[], item_results=[item, dict(item_id="EHS-16", max_score=3, score=None, status="not_applicable"),
                dict(item_id="EHS-02", max_score=1, score=1, status="scored", evidence=["Policy"])])
pages = {}
with app.test_request_context("/"):
    pages["register"] = render_template("contract-evaluation-register.html", is_popup=True, can_edit=True,
        evaluation={}, evaluator=dict(name="TEST"), job=None, attachments=[], today_date="2026-12-26",
        draft_scope="new", save_request_key="new-key", max_upload_size_mb=10, allowed_extensions=["pdf"])
    for mode in ("view", "edit"):
        args["can_edit"] = mode == "edit"
        args["job"]["status"] = "running"
        pages[mode] = render_template("contract-evaluation-register.html", **args,
            is_popup=True, grading_choices=[item], draft_scope="demo", save_request_key="a",
            max_upload_size_mb=10, allowed_extensions=["pdf"])
        pages["activity"] = render_template("includes/contract_evaluation_activity.html", active=True, **args)
        for stage in ("running", "completed"):
            args["job"]["status"] = stage
            pages[mode + stage] = render_template("includes/contract_evaluation_results.html", **args)
    names = {9:"위험성평가 수행 수준 검증결과",10:"안전보건관리책임자 현장점검일지",
             13:"신규 입사자 안전보건교육",18:"일반건강검진",20:"비상시 대피 및 피해 최소화 대책"}
    states = {9:("review_required","근로자 참여 서명 확인 필요"),
              10:("review_required","위임장과 현장점검일지 대조 필요"),
              13:("not_evaluated",""),18:("not_evaluated",""),20:("grading_failed","평가 응답 시간 초과"),
              16:("not_applicable","하도사 비대상"),17:("not_applicable","하도사 비대상")}
    items = []
    for i in range(1,26):
        if i in (12,22,24,25): continue
        state,note = states.get(i,("scored",""))
        items.append(dict(item_id=f"EHS-{i:02}", item_name=names.get(i,f"항목 {i}"), status=state,
                          score=(0 if i==11 else 1) if state=="scored" else None, reason=note, max_score=3))
    args.update(can_edit=True, item_results=items)
    pages["picker"] = render_template("contract-evaluation-register.html", **args, is_popup=True,
        grading_choices=items,draft_scope="demo",save_request_key="a",grading_key="picker-key",
        max_upload_size_mb=10,allowed_extensions=["pdf"])
    items[8].update(status="scored",score=12.5,reason="완료")
    args["job"]["retained"]={"EHS-01":dict(revision=0,job_id=1)}
    pages["refreshed"] = render_template("includes/contract_evaluation_results.html", **args)
print(json.dumps(pages, ensure_ascii=True))
`;

test('registration requires a title and a file but no partner', {skip: !channel}, async t => {
    const {chromium} = require('playwright');
    const pages = JSON.parse(execFileSync('python', ['-c', fixture], {cwd: root, encoding:'utf8'}));
    const browser = await chromium.launch({channel, headless:true});
    t.after(() => browser.close());
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const origin = 'http://127.0.0.1:59432';
    const sent = [];
    await page.route('**/*', route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === '/new') return route.fulfill({contentType:'text/html', body:pages.register});
        if (url.pathname.endsWith('/uploads')) return route.fulfill({json:{success:true, upload_id:'upload-1'}});
        if (url.pathname === '/api/contract-evaluations') {
            sent.push(request.postDataBuffer().toString());
            return route.fulfill({json:{success:true, redirect_url:'/done'}});
        }
        if (url.pathname === '/done') return route.fulfill({body:'ok'});
        return route.abort();
    });
    await page.goto(origin+'/new');
    assert.equal(await page.locator('label[for="ehs-company-name"] .required-mark').count(), 0);
    await page.click('#save-button');
    assert(await page.locator('#contract-name').evaluate(el => el.validity.valueMissing));
    await page.fill('#contract-name', 'test');
    await page.click('#save-button');
    assert.match(await page.textContent('#form-error'), /첨부파일/);
    assert.equal(sent.length, 0);
    await page.setInputFiles('#contract-file-input', {name:'test.pdf',mimeType:'application/pdf',buffer:Buffer.from('sample')});
    await page.click('#save-button');
    await page.waitForURL('**/done*');
    assert.equal(sent.length, 1);
    assert.match(sent[0], /name="business_number"\r\n\r\n\r\n/);
    assert.match(sent[0], /name="upload_ids"\r\n\r\nupload-1/);
});

test('reevaluation opens empty, selects visible rows and sends only selected active IDs', {skip: !channel}, async t => {
    const {chromium} = require('playwright');
    const pages = JSON.parse(execFileSync('python', ['-c', fixture], {cwd: root, encoding:'utf8'}));
    const browser = await chromium.launch({channel, headless:true});
    t.after(() => browser.close());
    const page = await browser.newPage({viewport:{width:1240,height:860}});
    page.setDefaultTimeout(5000);
    const origin = 'http://127.0.0.1:59432';
    const sent = [];
    await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === '/form') return route.fulfill({contentType:'text/html',body:pages.picker});
        if (url.pathname.endsWith('/ai-jobs')) {
            sent.push(route.request().postDataJSON());
            return route.fulfill({json:sent.length === 1 ? {success:false,message:'다시 시도'} : {success:true}});
        }
        if (url.searchParams.get('panel') === 'grading') {
            return route.fulfill({json:{html:pages.refreshed, grading_key:'next', files:[]}});
        }
        if (url.pathname.startsWith('/static/') && /\.(css|js)$/.test(url.pathname)) {
            const file = path.join(root,url.pathname);
            if (require('node:fs').existsSync(file)) return route.fulfill({path:file});
        }
        return route.abort();
    });
    await page.goto(origin+'/form');
    const modal = page.locator('#grading-dialog');
    const visible = modal.locator('label.pick-row:visible');
    const checked = modal.locator('label.pick-row input:checked');
    await page.click('#regrade-button');
    assert.equal(await visible.count(),5);
    assert.equal(await checked.count(),0);
    assert(await page.isDisabled('#grading-confirm'));
    assert.equal(await modal.evaluate(el=>el.offsetWidth),816);
    if (process.env.EHS_PICKER_PREVIEW) await modal.screenshot({path:'.tmp/ehs-picker-opening.png'});
    await modal.locator('[value="EHS-09"]').check();
    await modal.locator('[value="EHS-20"]').check();
    if (process.env.EHS_PICKER_PREVIEW) await modal.screenshot({path:'.tmp/ehs-picker-selected.png'});
    await page.selectOption('#grading-state','not_evaluated');
    assert.equal(await visible.count(),2);
    await page.click('#grading-all');
    assert.equal(await checked.count(),4);
    await page.click('[data-mode=chosen]');
    assert.equal(await visible.count(),4);
    await page.click('[data-mode=all]');
    assert.equal(await visible.count(),21);
    assert.equal(await visible.nth(10).locator('.pick-points').textContent(),'0점');
    assert.equal(await visible.nth(14).locator('.pick-points').textContent(),'NA');
    await page.click('#grading-reset');
    await page.click('#grading-master');
    assert.equal(await checked.count(),21);
    await page.click('#grading-cancel');
    await page.click('#regrade-button');
    assert.equal(await checked.count(),0);
    await page.fill('#grading-term','건강 검진');
    assert.equal(await visible.count(),1);
    await page.click('#grading-all');
    await page.fill('#grading-term','09');
    await page.click('#grading-master');
    assert.equal(await page.textContent('#grading-confirm'),'2개 항목 재평가');
    await page.click('#grading-confirm');
    await page.waitForSelector('#grading-error:visible');
    assert.equal(await checked.count(),2);
    await page.click('#grading-confirm');
    await page.waitForSelector('#grading-dialog',{state:'hidden'});
    await page.waitForSelector('[data-pick-id="EHS-09"][data-status=scored]',{state:'attached'});
    assert.equal(sent.length,2);
    assert.deepEqual(sent[0],{request_key:'picker-key',expected_revision:1,item_ids:['EHS-09','EHS-18']});
    assert.deepEqual(sent[1],sent[0]);
    await page.setViewportSize({width:390,height:750});
    await page.click('#regrade-button');
    assert.equal(await checked.count(),0);
    assert.equal(await visible.count(),4);
    assert.equal(await modal.evaluate(el=>el.scrollWidth>el.clientWidth),false);
    await page.click('[data-mode=all]');
    assert.equal(await visible.nth(8).locator('.pick-points').textContent(),'12.5점');
    await page.keyboard.press('Escape');
    assert(!await modal.isVisible());
});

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
                    poll++;
                    if (poll === 2 && route.request().headers()['x-grading-version'] === 'v1') {
                        return route.fulfill({json: {version: 'v1', activity: pages.activity.replace('125.5', '123.5')}});
                    }
                    const html = pages[mode + (poll >= 3 ? 'completed' : 'running')];
                    return route.fulfill({json: {html, version: 'v1', grading_key: 'test', files: []}});
                }
                if (url.pathname === '/form') return route.fulfill({contentType: 'text/html', body: pages[mode]});
                if (url.pathname.startsWith('/static/')) return route.abort();
                return route.fulfill({contentType: 'text/plain', body: 'source'});
            });
            const page = await context.newPage();
            page.setDefaultTimeout(6000);
            await page.goto(origin + '/form');
            const evidence = page.locator('[data-detail-key="EHS-09:evidence"]');
            const policy = page.locator('[data-detail-key="EHS-02:evidence"]');
            const previous = await evidence.elementHandle();
            const activity = page.locator('[data-detail-key="calls-1"]');
            const metrics = await page.locator('.grading-activity').innerText();
            assert.match(metrics, /이 글 AI 동시 호출 7건/);
            assert.match(metrics, /설정 한도 80건/);
            await activity.locator('summary').click();
            await evidence.locator('summary').click();
            await policy.locator('summary').click();
            await previous.waitForElementState('hidden');
            assert(await activity.evaluate(e => e.open));
            assert.match(await activity.innerText(), /125\.5초/);
            const retained = await evidence.elementHandle();
            await page.waitForFunction(() => document.querySelector('.grading-activity').innerText.includes('123.5'));
            assert(await retained.evaluate(el => el.isConnected));
            assert(await activity.evaluate(e => e.open));
            assert(await evidence.evaluate(e => e.open));
            assert.match(await evidence.innerText(), /Review/);
            assert(await policy.evaluate(e => e.open));
            await policy.locator('summary').click();
            await page.waitForSelector('#grading-panel[data-active="0"]');
            assert(await activity.evaluate(e => e.open));
            assert.match(await page.locator('.grading-activity').innerText(), /최대 동시 호출 20건/);
            assert.equal(await page.locator('.separate-check').count(), 4);
            for (const n of [12, 22, 24, 25]) {
                const row = page.locator('[data-item-id="EHS-' + n + '"]');
                assert.equal(await row.locator('.sheet-score').innerText(), '별도확인');
                assert.equal(await row.locator('.sheet-reason').innerText(), '대시보드 등에서 별도로 확인 필요');
                assert(await row.locator('.sheet-score').evaluate(e => e.scrollWidth <= e.clientWidth));
            }
            assert.equal(await page.locator('[data-item-id="EHS-16"] .sheet-score').innerText(), 'NA');
            assert(await evidence.evaluate(e => e.open));
            assert(!await policy.evaluate(e => e.open));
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
