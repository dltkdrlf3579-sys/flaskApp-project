// Local Edge only. Render the actual templates. Intercept every network request.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');
const fs = require('node:fs');
const channel = process.env.EHS_TEST_BROWSER;
const root = path.resolve(__dirname, '..');
const fixture = `
import json, sys
sys.path.insert(0, 'tests')
from test_portal_shared import render_form
print(json.dumps({f"/{name}/{popup}":render_form(name,popup)
                  for name in ('accident-register','safety-instruction-register','full-process-register','follow-sop-register','safe-workplace-register','partner-detail')
                  for popup in (True, False)}))
`;

test('common board scripts run once per document and accident submit makes one POST', {skip: !channel}, async t => {
    const {chromium} = require('playwright');
    const pages = JSON.parse(execFileSync('python', ['-X','utf8','-B','-c',fixture], {
        cwd:root, encoding:'utf8', maxBuffer:8*1024*1024
    }));
    const browser = await chromium.launch({channel, headless:true});
    t.after(() => browser.close());
    const page = await browser.newPage();
    const origin = 'http://127.0.0.1:59508';
    const errors = [], posts = [], edits = [];
    page.setDefaultTimeout(5000);
    page.on('pageerror', err => errors.push(err.message));
    const accepted = new WeakMap();
    page.on('dialog', dialog => accepted.set(dialog, dialog.accept()));
    async function submitAndWait(endpoint, handler) {
        // Finish handling the mock response alert before navigating or closing the page.
        const [, alert] = await Promise.all([
            page.waitForResponse(r => r.url() === origin + endpoint),
            page.waitForEvent('dialog', d => d.message().includes('local test')),
            page.locator('button.btn-save[onclick="' + handler + '()"]').click(),
        ]);
        await accepted.get(alert);
    }
    await page.route('**/*', route => {
        const req = route.request();
        const {origin:host,pathname} = new URL(req.url());
        // Keep the test offline. Stub only the external CKEditor CDN script.
        if (host === 'https://cdn.ckeditor.com' && pathname.endsWith('/ckeditor.js')) {
            return route.fulfill({contentType:'application/javascript',body:`
                window.editorStarts = 0;
                window.ClassicEditor = {create: async el => {
                    window.editorStarts++;
                    return {
                    setData(value){el.value=value;}, getData(){return el.value || '';},
                    editing:{view:{document:{on(){}}}}
                }; }};
            `});
        }
        if (host !== origin) return route.abort();
        if (pages[pathname]) return route.fulfill({contentType:'text/html; charset=utf-8',body:pages[pathname]});
        if (pathname.startsWith('/static/')) {
            const file = path.join(root, pathname);
            if (!fs.existsSync(file)) return route.abort();
            if (pathname.endsWith('.js')) {
                const prefix = 'window.loaded ??= []; window.loaded.push(' + JSON.stringify(path.basename(file)) + ');\n';
                return route.fulfill({contentType:'application/javascript',body:prefix + fs.readFileSync(file,'utf8')});
            }
            return route.fulfill({path:file});
        }
        if (pathname === '/update-partner' && req.method() === 'POST') edits.push(req.postDataBuffer().toString('latin1'));
        if (pathname === '/register-accident' && req.method() === 'POST') posts.push(req.postDataBuffer().toString('latin1'));
        return route.fulfill({json:{success:false, message:'local test'}});
    });
    for (const url of Object.keys(pages)) {
        await page.goto(origin + url);
        // base.html also attempts editor setup after 100 ms.
        await page.waitForTimeout(160);
        const loaded = await page.evaluate(() => window.loaded);
        const editors = await page.locator('#detailed-content[data-ckeditor="true"]').count();
        if (editors) assert.equal(await page.evaluate(() => window.editorStarts),1,url);
        const expected = ['board-form.js','board-detail.js'];
        if (!url.includes('safe-workplace') || url.endsWith('/True')) expected.push('ckeditor-simple.js');
        if (!url.includes('accident') && !url.includes('partner')) expected.push('scoring-system.js');
        for (const asset of expected) assert.equal(loaded.filter(v => v === asset).length, 1, url+' '+asset);
        assert.ok(await page.evaluate(() => !!(window.BoardForm && window.BoardDetail)));
        assert.deepEqual(errors, [], url+' '+errors.join(', '));
        assert.equal(await page.evaluate(() => typeof window.handleFileUpload), 'function');
        if (url.includes('follow-sop')) {
            assert.deepEqual(await page.evaluate(() => {
                const input = document.createElement('input');
                return ['integer','float'].map(kind => {
                    input.setAttribute('data-number-type',kind);
                    input.value = '1a2.3';
                    window.validateNumberInput(input);
                    return [input.value,window.isNumberKey({which:46},input)];
                });
            }), [['123',false],['12.3',true]]);
        }
        if (url.includes('partner')) {
            assert.equal(await page.locator('#file-size').textContent(), '1.00');
            await page.locator('#attachments-tbody .btn-delete').click();
            assert.equal(await page.locator('#file-size').textContent(), '0.00');
            await page.locator('#file-input').setInputFiles({
                name:'replacement.pdf', mimeType:'application/pdf', buffer:Buffer.from('local')
            });
            await submitAndWait('/update-partner', 'saveChanges');
            assert.match(edits.at(-1), /name="deleted_attachments"\s+\[31\]/);
            assert.deepEqual(edits.at(-1).match(/filename="[^"]+"/g), ['filename="replacement.pdf"']);
        }
        if (url.includes('accident')) {
            const files = ['first.pdf','middle.pdf','last.pdf'].map(name => ({
                name, mimeType:'application/pdf', buffer:Buffer.alloc(1024 * 1024)
            }));
            await page.locator('#file-input').setInputFiles(files);
            assert.equal(await page.locator('#file-size').textContent(), '3.00');
            const buttons = page.locator('#attachments-tbody .btn-delete');
            await buttons.first().click();
            await buttons.first().click();
            assert.equal(await page.locator('#file-count').textContent(), '1');
            assert.equal(await page.locator('#file-size').textContent(), '1.00');
            assert.equal(await page.locator('#attachments-tbody .file-link').textContent(), 'last.pdf');
            const before = posts.length;
            await submitAndWait('/register-accident', 'registerAccident');
            assert.equal(posts.length,before+1);
            assert.deepEqual(posts.at(-1).match(/filename="[^"]+"/g), ['filename="last.pdf"']);
            assert.match(posts.at(-1), /name="submission_id"\s+demo/);
        }
    }
    assert.equal(posts.length,2);
    assert.equal(edits.length,2);
    assert.deepEqual(errors, []);
});
