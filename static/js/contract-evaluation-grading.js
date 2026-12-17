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

    async function refresh() {
        clearTimeout(timer);
        try {
            const response = await fetch(config.panelUrl, {cache: 'no-store'});
            if ([401, 403, 404].includes(response.status) || response.redirected) {
                announce('채점 결과 조회 권한과 로그인 상태를 확인해 주세요.');
                return;
            }
            if (!response.ok) throw new Error();
            const result = await response.json();
            replacePanel(result.html);
            requestKey = result.grading_key;
            for (const file of result.files) {
                const status = document.querySelector('[data-existing-id="' + file.id + '"] .assessment-status');
                if (status) {
                    status.textContent = file.status;
                    status.title = file.note || '';
                }
            }
            announce('');
            if (panel().dataset.active === '1') timer = setTimeout(refresh, 2500);
        } catch (_) {
            announce('진행 상태를 다시 불러오는 중입니다.');
            timer = setTimeout(refresh, 5000);
        }
    }

    if (panel().dataset.active === '1') timer = setTimeout(refresh, 1500);
    if (!dialog) return;

    const choices = dialog.querySelector('fieldset');
    const confirm = document.getElementById('grading-confirm');
    const error = document.getElementById('grading-error');
    const selected = () => Array.from(choices.querySelectorAll('input:checked'), input => input.value);
    document.addEventListener('click', event => {
        if (!event.target.closest('#regrade-button') || submitting || document.getElementById('save-button').disabled) return;
        error.textContent = '';
        confirm.disabled = !selected().length;
        dialog.showModal();
    });
    choices.addEventListener('change', () => { confirm.disabled = !selected().length; });
    document.getElementById('grading-cancel').addEventListener('click', () => {
        if (!submitting) dialog.close();
    });
    dialog.addEventListener('cancel', event => { if (submitting) event.preventDefault(); });
    confirm.addEventListener('click', async () => {
        const ids = selected();
        if (submitting || !ids.length) return;
        submitting = true;
        choices.disabled = confirm.disabled = true;
        error.textContent = '';
        try {
            const response = await fetch(config.runUrl, {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({request_key: requestKey, expected_revision: Number(config.revision), item_ids: ids})
            });
            const result = await response.json();
            if (!response.ok || !result.success) throw new Error(result.message || '채점 접수에 실패했습니다.');
            dialog.close();
            document.getElementById('regrade-button').disabled = true;
            announce('선택한 항목의 채점을 접수했습니다.');
            await refresh();
        } catch (err) {
            error.textContent = err.message || '접수 여부를 확인할 수 없습니다. 다시 시도해 주세요.';
        } finally {
            submitting = false;
            choices.disabled = false;
            confirm.disabled = !selected().length;
        }
    });
})();
