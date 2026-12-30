(() => {
    function openPopup(url, name) {
        const width = Math.min(1400, window.screen.availWidth);
        const height = Math.min(900, window.screen.availHeight);
        const left = Math.max(0, (window.screen.availWidth - width) / 2);
        const top = Math.max(0, (window.screen.availHeight - height) / 2);
        const popup = window.open(url, name, `width=${width},height=${height},left=${left},top=${top},scrollbars=yes,resizable=yes`);
        if (popup) popup.focus();
        else window.location.assign(url);
    }

    const listing = document.querySelector('.training-list');
    if (listing) {
        document.getElementById('training-part-filter').addEventListener('change', event => {
            event.target.form.requestSubmit();
        });
        window.showRegisterModal = () => openPopup(listing.dataset.registerUrl, 'aiTrainingRegister');
        listing.querySelectorAll('[data-training-popup]').forEach(link => {
            link.addEventListener('click', event => {
                event.preventDefault();
                openPopup(link.href, 'aiTrainingDetail');
            });
        });
    }

    const form = document.getElementById('training-form');
    if (!form) return;
    const errorBox = document.getElementById('training-error');
    const fileInput = document.getElementById('training-files');
    const fileBody = document.getElementById('training-file-body');
    const pending = new Map();
    let counter = 0;
    let saving = false;

    function showError(message) {
        errorBox.textContent = message;
        errorBox.hidden = false;
        errorBox.scrollIntoView({block: 'nearest'});
    }

    function updateCount() {
        const count = fileBody.rows.length;
        document.getElementById('training-file-count').textContent = count;
        document.getElementById('training-empty').hidden = count > 0;
    }

    function finish(result) {
        const message = form.elements.version.value ? '수정이 완료되었습니다.' : '등록이 완료되었습니다.';
        window.alert(result.warning ? `${message}\n\n${result.warning}` : message);
        if (window.opener && !window.opener.closed) {
            try {
                window.opener.location.reload();
            } catch (error) {
                console.warn('목록 창을 새로고침하지 못했습니다.', error);
            }
        }
        const detailUrl = new URL(result.detail_url, window.location.origin);
        if (new URLSearchParams(window.location.search).get('popup') === '1') detailUrl.searchParams.set('popup', '1');
        detailUrl.searchParams.set('t', Date.now());
        window.location.replace(detailUrl.toString());
    }

    document.getElementById('training-close').addEventListener('click', () => {
        if (saving) return;
        if (window.opener && !window.opener.closed) window.close();
        else window.location.assign(form.dataset.listUrl);
    });

    const deleteButton = document.getElementById('training-delete');
    if (deleteButton) deleteButton.addEventListener('click', async () => {
        if (saving) return;
        if (!window.confirm('이 게시글과 첨부파일을 모두 삭제하시겠습니까?\n삭제 후 복구할 수 없으며, 저장하지 않은 변경사항은 반영되지 않습니다.')) return;
        const data = new FormData();
        data.set('version', form.elements.version.value);
        saving = true;
        errorBox.hidden = true;
        const disabledStates = [...form.querySelectorAll('button, input, select')].map(element => [element, element.disabled]);
        disabledStates.forEach(([element]) => { element.disabled = true; });
        deleteButton.textContent = '삭제 중...';
        try {
            const response = await fetch(deleteButton.dataset.deleteUrl, {method: 'POST', body: data});
            const result = await response.json().catch(() => ({message: `서버 응답 오류 (${response.status})`}));
            if (!response.ok || !result.success) throw new Error(result.message || '삭제에 실패했습니다.');
            const message = '게시글이 삭제되었습니다.';
            window.alert(result.warning ? `${message}\n\n${result.warning}` : message);
            if (window.opener && !window.opener.closed) {
                try {
                    window.opener.location.reload();
                    window.close();
                } catch (error) {
                    console.warn('목록 창을 새로고침하지 못했습니다.', error);
                }
            }
            window.location.replace(form.dataset.listUrl);
        } catch (error) {
            showError(error.message);
        } finally {
            saving = false;
            deleteButton.textContent = '게시글 삭제';
            disabledStates.forEach(([element, disabled]) => { element.disabled = disabled; });
        }
    });

    if (!fileInput) return;
    document.getElementById('training-add').addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
        errorBox.hidden = true;
        const extensions = new Set(form.dataset.extensions.split(','));
        for (const file of fileInput.files) {
            if (file.size > Number(form.dataset.maxMb) * 1024 * 1024) {
                showError(`파일당 ${form.dataset.maxMb}MB를 초과했습니다: ${file.name}`);
                continue;
            }
            if (!extensions.has(file.name.split('.').pop().toLowerCase())) {
                showError(`허용되지 않은 파일 형식입니다: ${file.name}`);
                continue;
            }
            if ([...pending.values()].some(existing => existing.name === file.name && existing.size === file.size && existing.lastModified === file.lastModified)) continue;
            counter += 1;
            const key = String(counter);
            pending.set(key, file);
            const row = fileBody.insertRow();
            row.dataset.pendingKey = key;
            const nameCell = row.insertCell();
            nameCell.textContent = file.name;
            const uploadedAt = document.createElement('small');
            uploadedAt.className = 'training-file-date';
            uploadedAt.textContent = '첨부일: 저장 시 기록';
            nameCell.append(uploadedAt);
            const uploadedBy = document.createElement('small');
            uploadedBy.className = 'training-file-date';
            uploadedBy.textContent = '업로드자·부서: 저장 시 기록';
            nameCell.append(uploadedBy);
            const descriptionCell = row.insertCell();
            descriptionCell.className = 'training-description-cell';
            const description = document.createElement('input');
            description.type = 'text';
            description.className = 'attachment-desc';
            description.maxLength = 1000;
            description.placeholder = '설명을 입력하세요 (선택)';
            description.setAttribute('aria-label', `${file.name} 설명`);
            descriptionCell.append(description);
            const sizeCell = row.insertCell();
            sizeCell.className = 'training-size-cell';
            sizeCell.textContent = `${(file.size / 1024 / 1024).toFixed(2)} MB`;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn btn-outline-danger btn-sm training-remove';
            button.textContent = '삭제';
            const actionCell = row.insertCell();
            actionCell.className = 'training-action-cell';
            actionCell.append(button);
        }
        fileInput.value = '';
        updateCount();
    });

    fileBody.addEventListener('click', event => {
        const button = event.target.closest('.training-remove');
        if (!button || saving) return;
        const row = button.closest('tr');
        if (row.dataset.pendingKey) pending.delete(row.dataset.pendingKey);
        row.remove();
        updateCount();
    });

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (saving) return;
        if (!fileBody.rows.length) {
            showError('첨부파일을 1개 이상 추가해 주세요.');
            return;
        }
        const data = new FormData(form);
        data.set('keep_file_ids', JSON.stringify([...fileBody.querySelectorAll('[data-file-id]')].map(row => Number(row.dataset.fileId))));
        const descriptions = {};
        fileBody.querySelectorAll('[data-file-id]').forEach(row => {
            descriptions[row.dataset.fileId] = row.querySelector('.attachment-desc').value;
        });
        const newDescriptions = [];
        fileBody.querySelectorAll('[data-pending-key]').forEach(row => {
            data.append('files', pending.get(row.dataset.pendingKey));
            newDescriptions.push(row.querySelector('.attachment-desc').value);
        });
        data.set('attachment_descriptions', JSON.stringify(descriptions));
        data.set('new_file_descriptions', JSON.stringify(newDescriptions));
        saving = true;
        errorBox.hidden = true;
        const saveButton = document.getElementById('training-save');
        const label = saveButton.textContent;
        saveButton.textContent = '저장 중...';
        form.querySelectorAll('button, input, select').forEach(element => { element.disabled = true; });
        try {
            const response = await fetch(form.action, {method: 'POST', body: data});
            const result = await response.json().catch(() => ({message: `서버 응답 오류 (${response.status})`}));
            if (!response.ok || !result.success) throw new Error(result.message || result.error || '저장에 실패했습니다.');
            finish(result);
        } catch (error) {
            showError(error.message);
        } finally {
            saving = false;
            saveButton.textContent = label;
            form.querySelectorAll('button, input, select').forEach(element => { element.disabled = false; });
        }
    });
})();
