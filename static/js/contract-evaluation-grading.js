(() => {
    const config = document.currentScript.dataset;
    const dialog = document.getElementById('grading-dialog');
    const feedback = document.getElementById('grading-feedback');
    const panel = () => document.getElementById('grading-panel');
    const expanded = new Set();
    let requestKey = config.key;
    let submitting = false;
    let timer;

    function announce(message) {
        feedback.textContent = message;
        feedback.hidden = !message;
    }

    function replacePanel(html) {
        const current = panel();
        const template = document.createElement('template');
        template.innerHTML = html;
        const next = template.content.querySelector('#grading-panel');
        if (!next) throw new Error();

        // A regrade can temporarily omit an item's evidence. Remember the user's last choice.
        const selector = 'details[data-detail-key]';
        for (const detail of current.querySelectorAll(selector)) {
            if (detail.open) expanded.add(detail.dataset.detailKey);
            else expanded.delete(detail.dataset.detailKey);
        }
        let restoreFocus;
        const focused = document.activeElement;
        for (const detail of next.querySelectorAll(selector)) {
            detail.open = expanded.has(detail.dataset.detailKey);
            if (focused.matches('summary') && focused.parentElement.dataset.detailKey === detail.dataset.detailKey) {
                restoreFocus = detail.querySelector('summary');
            }
        }
        const scrollLeft = current.querySelector('.result-table-wrapper').scrollLeft;
        current.replaceWith(next);
        next.querySelector('.result-table-wrapper').scrollLeft = scrollLeft;
        restoreFocus?.focus({preventScroll: true});
    }

    document.addEventListener('click', event => {
        const link = event.target.closest('#grading-panel a[data-evidence-popup]');
        if (!link || event.defaultPrevented || event.button !== 0 ||
            event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const width = Math.min(1100, screen.availWidth);
        const height = Math.min(850, screen.availHeight);
        const options = [
            'popup=yes', 'resizable=yes', 'scrollbars=yes', `width=${width}`, `height=${height}`,
            `left=${Math.round((screen.availWidth - width) / 2)}`,
            `top=${Math.round((screen.availHeight - height) / 2)}`
        ].join(',');
        const child = window.open('', '_blank', options);
        if (!child) return; // Retain the link's native new-tab behavior if popups are blocked.
        event.preventDefault();
        child.opener = null;
        child.location.replace(link.href);
        child.focus();
    });

    let version = 'initial';
    let sequence = 0;
    let stopped = false;

    function schedule(delay) {
        clearTimeout(timer);
        timer = setTimeout(refresh, document.hidden ? 30000 : delay);
    }

    function updateActivity(html) {
        const area = panel().querySelector('[data-grading-progress]');
        if (!area) {
            version = 'initial';
            throw new Error();
        }
        const previous = area.querySelector('details');
        const open = previous?.open;
        const focused = previous?.querySelector('summary') === document.activeElement;
        area.innerHTML = html;
        const current = area.querySelector('details');
        if (current && open) current.open = true;
        if (focused) current?.querySelector('summary')?.focus({preventScroll: true});
    }

    async function refresh() {
        clearTimeout(timer);
        const current = ++sequence;
        try {
            const response = await fetch(config.panelUrl, {
                cache: 'no-store', headers: {'X-Grading-Version': version}
            });
            if (current !== sequence) return;
            if ([401, 403, 404].includes(response.status) || response.redirected) {
                stopped = true;
                announce('평가 결과 조회 권한과 로그인 상태를 확인해 주세요.');
                return;
            }
            if (!response.ok) throw new Error();
            const result = await response.json();
            if (current !== sequence) return;
            if (typeof result.activity === 'string') {
                updateActivity(result.activity);
            } else {
                replacePanel(result.html);
                requestKey = result.grading_key;
                for (const file of result.files) {
                    const status = document.querySelector('[data-existing-id="' + file.id + '"] .assessment-status');
                    if (status) {
                        status.textContent = file.status;
                        status.title = file.note || '';
                    }
                }
            }
            version = result.version || 'initial';
            announce('');
            if (panel().dataset.active === '1') schedule(2500);
        } catch (_) {
            if (current !== sequence) return;
            announce('진행 상태를 다시 불러오는 중입니다.');
            schedule(5000);
        }
    }

    document.addEventListener('visibilitychange', () => {
        if (stopped || panel().dataset.active !== '1') return;
        if (document.hidden) schedule(30000);
        else refresh();
    });
    if (panel().dataset.active === '1') schedule(1500);
    if (!dialog) return;

    const control = id => document.getElementById('grading-' + id);
    const confirm = control('confirm');
    const error = control('error');
    const filter = control('state');
    const term = control('term');
    const master = control('master');
    const tabs = dialog.querySelectorAll('[data-mode]');
    const list = dialog.querySelector('.pick-list');
    const states = {
        not_evaluated: '미평가', review_required: '검토 필요', grading_failed: '평가 실패',
        scored: '평가 완료', not_applicable: '해당 없음'
    };
    const normalize = text => text.toLowerCase().replace(/\s+/g, '');
    const items = Array.from(list.querySelectorAll('label.pick-row'), row => ({
        row, input: row.querySelector('input'),
        number: row.querySelector('.pick-no').textContent,
        name: normalize(row.querySelector('.pick-name span').textContent)
    }));
    const needed = item => item.stale || !['scored', 'not_applicable'].includes(item.state);
    const selected = () => items.filter(item => item.input.checked);
    let mode, action;

    function readResults() {
        const previous = new Map(Array.from(panel().querySelectorAll('[data-pick-id]'),
            el => [el.dataset.pickId, el.dataset]));
        const repeat = panel().dataset.hasJob === '1';
        action = repeat ? '재평가' : '평가';
        control('dialog-title').querySelector('span').textContent = action + ' 항목 선택';
        control('hint').textContent = repeat
            ? '선택한 항목만 다시 평가합니다. 나머지 항목은 기존 결과를 유지합니다.'
            : '저장된 업체와 첨부파일을 기준으로 선택한 항목만 평가합니다.';
        for (const item of items) {
            const result = previous.get(item.input.value);
            item.input.checked = false;
            item.state = Object.hasOwn(states, result?.status) ? result.status : 'not_evaluated';
            item.stale = result?.stale === '1' && item.state !== 'not_evaluated';
            item.row.dataset.state = item.state;
            item.row.querySelector('.pick-tag').textContent = states[item.state];
            const points = result?.score;
            item.row.querySelector('.pick-points').textContent = item.state === 'not_applicable' ? 'NA'
                : points && Number.isFinite(Number(points)) ? Number(Number(points).toFixed(6)) + '점' : '—';
            const note = item.row.querySelector('small');
            note.textContent = [item.stale ? '이전 자료 기준' : '', item.state === 'scored' ? '' : result?.note]
                .filter(Boolean).join(' · ');
            note.title = note.textContent;
        }
    }

    function render() {
        const search = normalize(term.value);
        const count = selected().length;
        const counts = {all: items.length, needed: items.filter(needed).length, chosen: count};
        for (const tab of tabs) {
            tab.setAttribute('aria-pressed', String(tab.dataset.mode === mode));
            tab.querySelector('span').textContent = counts[tab.dataset.mode];
        }
        let shown = 0, checked = 0;
        for (const item of items) {
            const matches = mode === 'all' || (mode === 'needed' ? needed(item) : item.input.checked);
            item.row.hidden = !matches || (filter.value !== '' && filter.value !== item.state)
                || (search !== '' && !item.name.includes(search) && Number(search) !== Number(item.number));
            if (!item.row.hidden) {
                shown++;
                if (item.input.checked) checked++;
            }
        }
        const empty = list.querySelector('.pick-empty');
        empty.hidden = shown > 0;
        empty.textContent = !items.length ? '평가 가능한 항목이 없습니다. 평가 기준 설정을 확인해 주세요.'
            : mode === 'chosen' && !count ? '선택한 항목이 없습니다.' : '조건에 맞는 항목이 없습니다.';
        master.disabled = !shown;
        master.checked = shown > 0 && shown === checked;
        master.indeterminate = checked > 0 && checked < shown;
        control('all').disabled = shown === checked;
        control('all').textContent = '전체 선택 (' + shown + ')';
        control('reset').disabled = !count;
        control('count').textContent = count;
        confirm.disabled = submitting || !count;
        confirm.textContent = submitting ? '접수 중…' : count ? count + '개 항목 ' + action : action + ' 시작';
    }

    function switchMode(next) {
        mode = next;
        term.value = '';
        filter.replaceChildren(new Option('모든 상태', ''));
        for (const [key, label] of Object.entries(states)) {
            if (mode !== 'needed' || items.some(item => needed(item) && item.state === key)) {
                filter.add(new Option(label, key));
            }
        }
        list.scrollTop = 0;
        render();
    }
    function bulk(checked, includeHidden = false) {
        for (const item of items) {
            if (includeHidden || !item.row.hidden) item.input.checked = checked;
        }
        render();
    }
    document.addEventListener('click', event => {
        if (!event.target.closest('#regrade-button') || submitting || document.getElementById('save-button').disabled) return;
        error.textContent = '';
        readResults();
        switchMode(items.some(needed) ? 'needed' : 'all');
        dialog.showModal();
    });
    tabs.forEach(tab => tab.addEventListener('click', () => switchMode(tab.dataset.mode)));
    for (const element of [filter, term]) {
        element.addEventListener('input', () => { list.scrollTop = 0; render(); });
    }
    list.addEventListener('change', event => {
        if (event.target === master) bulk(master.checked);
        else render();
    });
    control('all').addEventListener('click', () => bulk(true));
    control('reset').addEventListener('click', () => bulk(false, true));
    for (const button of [control('cancel'), control('close')]) button.addEventListener('click', () => {
        if (!submitting) dialog.close();
    });
    dialog.addEventListener('cancel', event => { if (submitting) event.preventDefault(); });
    confirm.addEventListener('click', async () => {
        const ids = selected().map(item => item.input.value);
        if (submitting || !ids.length) return;
        submitting = true;
        dialog.inert = true;
        render();
        error.textContent = '';
        try {
            const response = await fetch(config.runUrl, {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({request_key: requestKey, expected_revision: Number(config.revision), item_ids: ids})
            });
            const result = await response.json();
            if (!response.ok || !result.success) throw new Error(result.message || '평가 접수에 실패했습니다.');
            dialog.close();
            document.getElementById('regrade-button').disabled = true;
            announce('선택한 항목의 평가를 접수했습니다.');
            await refresh();
        } catch (err) {
            error.textContent = err.message || '접수 여부를 확인할 수 없습니다. 다시 시도해 주세요.';
        } finally {
            submitting = false;
            dialog.inert = false;
            render();
        }
    });
})();
