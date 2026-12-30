// Set EHS_TEST_BROWSER=msedge. No server, database or external requests are used.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');
const channel = process.env.EHS_TEST_BROWSER;

const fixture = `
from flask import Flask, g, render_template
from jinja2 import DictLoader, ChoiceLoader
from pathlib import Path
import ast, json
app = Flask("fixture", root_path=str(Path.cwd()))
app.jinja_loader = ChoiceLoader([DictLoader({"base.html":"{% block content %}{% endblock %}"}), app.jinja_loader])
tree = ast.parse(Path("app.py").read_text(encoding="utf-8-sig"))
for node in tree.body:
    if isinstance(node,ast.FunctionDef) and node.name in (
        'get_change_request_columns','get_change_request_dropdown_codes','permission_request_page'):
        app.add_url_rule(node.decorator_list[0].args[0].value,node.name,lambda: "")
app.add_url_rule("/api/permission-requests","create_permission_request",lambda: "",methods=["POST"])
with app.test_request_context("/"):
    pages = {"admin":render_template("admin-change-request-columns.html"),
             "unknown":render_template("errors/403.html")}
    g.required_menu = "ACCIDENT_MGT"
    g.required_action = "write"
    pages["known"] = render_template("errors/403.html")
    print(json.dumps(pages))
`;

test('admin column requests and permission requests use the registered endpoints', {skip: !channel}, async t => {
    const {chromium} = require('playwright');
    const pages = JSON.parse(execFileSync('python', ['-c', fixture], {
        cwd:path.resolve(__dirname,'..'), encoding:'utf8'
    }));
    const browser = await chromium.launch({channel, headless:true});
    t.after(() => browser.close());
    const page = await browser.newPage();
    const errors = [], calls = [];
    const origin = 'http://127.0.0.1:59506';
    page.setDefaultTimeout(6000);
    page.on('pageerror', err => errors.push(err.message));
    page.on('dialog', dialog => dialog.accept('request access for testing'));
    await page.route('**/*', route => {
        const req = route.request();
        const url = new URL(req.url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === '/static/js/Sortable.min.js') {
            return route.fulfill({path:path.resolve(__dirname, '..', 'static/js/Sortable.min.js')});
        }
        const body = pages[url.pathname.slice(1)];
        if (body) return route.fulfill({contentType:'text/html; charset=utf-8', body});
        if (url.pathname === '/permission-request') return route.fulfill({body:'ok'});
        calls.push([req.method(), url.pathname, req.postDataJSON()]);
        if (req.method() === 'GET') {
            return route.fulfill({json:[1,2].map(id => ({id, column_key:'key'+id,
                column_name:'Test'+id, column_type:'text', is_active:1}))});
        }
        return route.fulfill({json:{success:true, status:'success'}});
    });
    await page.goto(origin+'/admin');
    assert.deepEqual(errors, []);
    await page.waitForSelector('.column-card').catch(err => { throw new Error(JSON.stringify({errors, calls, reason:err.message})); });
    assert(await page.evaluate(() => !!Sortable.get(document.getElementById('columnList'))));
    await page.locator('.column-card[data-id="1"] .btn-delete').click();
    await page.evaluate(() => {
        toggleActive(2, false);
        pendingColumns.push({_isNew:true, column_name:'New',column_key:'test',column_type:'text'});
    });
    await page.locator('button[onclick="saveAllChanges()"]').click();
    await page.waitForSelector('.column-card[data-id="1"]:not(.to-delete)');
    const api = '/api/change-request/columns';
    assert.deepEqual(calls.map(r => r.slice(0,2)), [
        ['GET',api],['DELETE',api+'/1'],['PUT',api+'/2'],['POST',api],['GET',api]
    ]);
    await page.goto(origin+'/known');
    await Promise.all([page.waitForResponse(origin+'/api/permission-requests'),
        page.locator('button[onclick="requestPermission()"]').click()]);
    assert.deepEqual(calls.at(-1), ['POST','/api/permission-requests',{
        menu_code:'ACCIDENT_MGT', permission_type:'read_write', reason:'request access for testing'
    }]);
    await page.goto(origin+'/unknown');
    await page.locator('button[onclick="requestPermission()"]').click();
    await page.waitForURL(origin+'/permission-request');
    assert.deepEqual(errors, []);
});
