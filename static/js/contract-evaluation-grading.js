(() => {
    const config = document.currentScript.dataset;
    const dialog = document.getElementById('grading-dialog');
    const feedback = document.getElementById('grading-feedback');
    const panel = () => document.getElementById('grading-panel');
    let requestKey = config.key;
    let submitting = false;
    let timer;

    function announce(message) {
        feedback.textContent = message;
        feedback.hidden = !message;
    }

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
            panel().outerHTML = result.html;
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
