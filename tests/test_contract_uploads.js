// Run with node --test tests/test_contract_uploads.js
const test = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');

const template = readFileSync(join(__dirname, '../templates/contract-evaluation-register.html'), 'utf8');
const source = template.slice(template.indexOf('async function uploadAttachments('),
                              template.indexOf('function showErrors('));

test('five active uploads, ordered IDs and retry only failed attachments', async () => {
    const items = Array.from({length: 14}, (_, i) => ({file: {name: 'same.pdf'}, i}));
    items[2].uploadId = 'id2';
    const calls = [];
    const active = new Map();
    const messages = [];
    let saved = 0;
    const upload = vm.runInNewContext(source + '\nuploadAttachments', {
        saveButton: {},
        saveDraft() { saved++; },
        showErrors(errors) { messages.push(...errors); },
        uploadAttachment({i}) {
            calls.push(i);
            return new Promise((resolve, reject) => active.set(i, {resolve, reject}));
        }
    });
    async function finish(i, fail = false) {
        const request = active.get(i);
        active.delete(i);
        if (fail) request.reject(new Error('failed-' + i));
        else request.resolve('id' + i);
        await new Promise(resolve => setImmediate(resolve));
    }
    const body = new FormData();
    const first = upload(items, body);
    assert.equal(active.size, 5);
    for (const i of [5, 1, 4, 8, 7, 6, 10, 11]) {
        await finish(i, i === 5 || i === 1);
        assert.equal(active.size, 5);
    }
    assert.equal(messages.length, 0);
    for (const i of [...active.keys()].reverse()) await finish(i);
    assert.equal(await first, false);
    assert.deepEqual(messages.slice(0, 2), ['failed-1', 'failed-5']);
    assert.equal(saved, 11);
    assert.equal(calls.length, 13);
    assert.equal(body.has('upload_ids'), false);
    const retry = upload(items, body);
    assert.deepEqual(calls.slice(13), [1, 5]);
    await finish(5);
    await finish(1);
    assert.equal(await retry, true);
    assert.deepEqual(body.getAll('upload_ids'), items.map(item => 'id' + item.i));
    assert.equal(await upload([], new FormData()), true);
});
