// Offline browser regression. Render Jinja, substitute only external assets and HTTP results.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');
const fs = require('node:fs');
const root = path.resolve(__dirname, '..');
const fixture = `
from flask import Flask, render_template
from jinja2 import ChainableUndefined
import json
from pathlib import Path
import sys
sys.path.insert(0, 'tests')
from test_portal_shared import render_form
a=Flask('stage7',root_path=str(Path.cwd()))
a.secret_key='test'
a.jinja_env.undefined=ChainableUndefined
a.jinja_env.filters.update(date_only=str, list_summary=str)
a.jinja_env.globals['url_for']=lambda name,**kw:'/static/'+kw['filename'] if name=='static' else '/'+name
names=['safe-workplace','follow-sop','subcontract-approval','subcontract-report','admin-accident-basic-codes','admin-accident-codes',
       'admin-safety-instruction-codes','admin-subcontract-approval-columns','admin-subcontract-report-columns']
pages={}
rows=[dict(no=1,work_req_no="FS1",approval_number="SA1",report_number="SR1",safeplace_no="SP1",created_at="2026-01-01")]
for name in names:
    with a.test_request_context('/'+name):
        for can_write in [True,False] if not name.startswith('admin') else [True]:
            pages['/'+name+('' if can_write else '-read')]=render_template(name+'.html',menu=[],sections=[],board_type=name.replace('-','_'),
                records=rows,workplaces=rows,total_count=1,display_columns=[],pagination=dict(pages=1),can_write=can_write)
for name in ['follow-sop-register','safety-instruction-register','safe-workplace-register']:
    pages['/'+name]=render_form(name, True)
from test_portal_stage7 import dropdown_page, DROPDOWN_BOARDS
for board in DROPDOWN_BOARDS:
    for mode in ["register","detail"]:
        name=board+"-"+mode
        pages["/choices-"+name]=dropdown_page(name)
print(json.dumps(pages))
`;
const channel=process.env.EHS_TEST_BROWSER;
test('board controls, edit submission and admin endpoints', {skip:!channel}, async t=>{
    const {chromium}=require('playwright');
    const pages=JSON.parse(execFileSync('python',['-B','-X','utf8','-c',fixture],{cwd:root,encoding:'utf8',maxBuffer:10*1024*1024}));
    const browser=await chromium.launch({channel,headless:true});
    t.after(()=>browser.close());
    const page=await browser.newPage({viewport:{width:1320,height:700}});
    page.setDefaultTimeout(4000);
    const base='http://127.0.0.1:59508';
    const requests=[], errors=[], alerts=[];
    page.on('pageerror',e=>errors.push(e.message));
    page.on('dialog',async d=>{alerts.push(d.message());await d.accept().catch(e=>{if(!page.isClosed())errors.push(e.message)})});
    await page.addInitScript(()=>{window.opened=[];window.open=url=>{window.opened.push(url);return {focus(){}}}});
    await page.route('**/*',route=>{
        const req=route.request(),{origin,pathname}=new URL(req.url());
        if (origin === 'https://cdn.ckeditor.com' && pathname.endsWith('/ckeditor.js')) {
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
        if(origin!==base)return route.abort();
        if(pages[pathname])return route.fulfill({contentType:'text/html',body:pages[pathname]});
        if(pathname.startsWith('/static/')){
            const f=path.join(root,pathname);
            return fs.existsSync(f)?route.fulfill({path:f}):route.abort();
        }
        requests.push([req.method(),pathname,req.postDataBuffer()?.toString('utf8')]);
        if(pathname.endsWith('columns'))return route.fulfill({json:[{id:1,column_type:"dropdown",column_key:"test_key",column_name:"Test",tab:"basic_info",column_span:1,is_active:1}]});
        if(pathname.endsWith('dropdown-codes')&&req.method()==='GET')return route.fulfill({json:[{option_code:"A",option_value:"Shown"}]});
        return route.fulfill({json:{success:false,message:'Mock response'}});
    });
    for(const url of Object.keys(pages)){
        t.diagnostic(url);
        requests.length=0;
        await page.goto(base+url);
        await page.waitForLoadState('networkidle');
        if(process.env.PORTAL_SNAPSHOTS){
            const out=path.join(process.env.PORTAL_SNAPSHOTS,url.slice(1));
            fs.writeFileSync(out+'.html',pages[url]);
            await page.screenshot({path:out+'.png',animations:'disabled'});
        }
        if(url.startsWith('/choices-')){
            const detail=url.endsWith('-detail');
            const teams=page.locator('[data-multi-key=teams]');
            const payload=()=>page.evaluate(()=>BoardForm.collectDynamicFields({
                sections:[{section_key:'basic_info'}],strict:true
            }).teams);
            assert.equal(await teams.count(),3,url);
            assert.deepEqual(await payload(),detail?['T1','T2']:[],url);
            assert.equal(await page.locator('[data-multi-key=teams]:checked').count(),detail?2:0);
            if(detail){
                await teams.nth(0).uncheck();
                await teams.nth(1).uncheck();
                assert.deepEqual(await payload(),[]);
            }
            await teams.nth(2).check();
            assert.deepEqual(await payload(),['T3']);
            if(url==='/choices-follow-sop-detail'){
                const before=alerts.length;
                const [reads,empty]=await page.evaluate(()=>{
                    const sections=[{section_key:'basic_info'}];
                    const options={sections,strict:true};
                    const input=document.createElement('input');
                    input.type='hidden';
                    Object.assign(input.dataset,{field:'people',section:'basic_info',fieldType:'list'});
                    document.body.appendChild(input);
                    input.value='[{"name":"Old"}]';
                    let calls=0;
                    window.__LIST_FIELD_STATE__={people:{getRows(){calls++;return [];}}};
                    const cleared=BoardForm.collectDynamicFields(options).people;
                    const submit=BoardDetail.createUpdater({endpoint:'/invalid',sections});
                    window.__LIST_FIELD_STATE__.people.getRows=()=>{throw Error('broken list')};
                    submit();
                    window.__LIST_FIELD_STATE__={};
                    input.value='{';
                    submit();
                    input.remove();
                    document.querySelector('.dropdown-multi-hidden-value').value='{}';
                    submit();
                    return [calls,cleared];
                });
                assert.equal(reads,1);
                assert.deepEqual(empty,[]);
                assert.equal(alerts.length,before+3);
                assert.equal(requests.some(([,p])=>p==='/invalid'),false);
            }
        }else if(url.endsWith('-register')){
            const before=alerts.length;
            await page.evaluate(()=>{
                const old=BoardForm.collectDynamicFields;
                BoardForm.collectDynamicFields=()=>({invalid:1n});
                BoardDetail.createUpdater({endpoint:'/never'})();
                BoardForm.collectDynamicFields=old;
            });
            assert.equal(alerts.length,before+1);
            assert.equal(requests.some(([,p])=>p==='/never'),false);
            const sent=page.waitForRequest(req=>req.method()==='POST');
            await page.locator('button.btn-save').last().click();
            const payload=(await sent).postDataBuffer().toString('utf8');
            assert.equal((payload.match(/name="custom_data"/g)||[]).length,1);
            assert.match(payload,/name="attachment_data"/);
        }
        if(/^\/(follow-sop|subcontract-approval|subcontract-report)(-read)?$/.test(url)){
            const slug=url.slice(1).replace(/-read$/,'');
            const id={'follow-sop':'FS1','subcontract-approval':'SA1','subcontract-report':'SR1'}[slug];
            const write=!url.endsWith('-read');
            const remove=page.locator('.btn-delete');
            assert.equal(await remove.count(),Number(write),url);
            assert.equal(await page.locator('.btn-register').count(),Number(write),url);
            assert.equal(await page.locator('.btn-final-check').count(),Number(write&&slug==='follow-sop'),url);
            await page.locator('.company-link').click();
            assert.equal(await page.evaluate(()=>opened.pop()),'/'+slug+'-detail/'+id+'?popup=1');
            if(write){
                await page.locator('.btn-register').click();
                assert.equal(await page.evaluate(()=>opened.pop()),'/'+slug+'-register?popup=1');
                assert.equal(await remove.isVisible(),false);
                await page.check('#selectAll');
                assert.equal(await page.isChecked('.board-checkbox'),true);
                assert.equal(await remove.isVisible(),true);
                assert.match(await remove.innerText(),/1건/);
                await page.uncheck('#selectAll');
                assert.equal(await remove.isVisible(),false);
                await page.check('.board-checkbox');
                const deleted=page.waitForRequest(req=>req.method()==='POST');
                await remove.click();
                const del=await deleted;
                assert.equal(new URL(del.url()).pathname,'/api/'+slug+'/delete');
                assert.deepEqual(del.postDataJSON(),{ids:[id]});
            }
            await page.fill('.search-form [name=company_name]','testCo');
            await Promise.all([page.waitForURL(/company_name=testCo/),page.click('.btn-search')]);
            assert.equal(new URL(page.url()).pathname,url);
            const exported=page.waitForRequest(req=>req.url().includes('/export?'));
            await page.click('.btn-excel-download');
            const exportedUrl=new URL((await exported).url());
            assert.equal(exportedUrl.pathname,'/api/'+slug+'/export');
            assert.equal(exportedUrl.searchParams.get('company_name'),'testCo');
        }
        if(url.endsWith('-codes')){
            const slug=url.includes('accident')?'accident':'safety-instruction';
            assert.ok(requests.some(([,p])=>p==='/api/'+slug+'-columns'),url);
            await page.locator('.column-item').first().click();
            await page.waitForSelector('#currentColumnKey:text("test_key")');
            const edited=page.locator('input.code-input:not(.code-readonly)').first();
            await edited.fill('Changed');
            await edited.blur();
            const saved=page.waitForRequest(req=>req.method()==='POST');
            await page.click('#saveButton');
            const sent=await saved;
            assert.equal(sent.url(),base+'/api/'+slug+'/dropdown-codes?column_key=test_key');
            assert.deepEqual(sent.postDataJSON(),[{code:'A',value:'Changed',order:1}]);
        }
        if(url.endsWith('-columns')){
            const slug=url.slice(7,-8);
            assert.ok(requests.some(([,p])=>p==='/api/'+slug+'-columns'),url);
            await page.evaluate(async()=>{
                document.querySelector('#columnKey').value='test_key';
                openCodeEditor();
                sectionChanges={2:{section_name:'Renamed'}};
                pendingColumns=[{id:1,column_key:'test_key',column_name:'Edited',column_type:'text',
                                 tab:'basic_info',column_span:1,is_active:1,_modified:true}];
                await saveAllChanges();
            });
            assert.equal(await page.evaluate(()=>opened.pop()),'/admin/'+slug+'-codes?column_key=test_key&embedded=true');
            const edits=requests.filter(([m])=>m==='PUT');
            assert.deepEqual(edits.map(([,p])=>p),['/api/'+slug+'-sections/2','/api/'+slug+'-columns/1']);
            assert.equal(JSON.parse(edits[0][2]).section_name,'Renamed');
            assert.equal(JSON.parse(edits[1][2]).column_name,'Edited');
        }
        assert.deepEqual(errors,[],url+' '+errors);
    }
});
