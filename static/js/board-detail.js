
(function (global) {
  'use strict';

  if (!global.BoardForm) {
    console.warn('[board-detail] BoardForm helpers are required but missing.');
  }

  function resolveActorMeta() {
    const meta = global.__BOARD_USER__ || {};
    const userName = (meta && meta.user_name) || '';
    const empId = (meta && (meta.emp_id || meta.userid || meta.user_id)) || '';
    const loginId = (meta && (meta.login_id || meta.user_id)) || '';
    let display = (meta && meta.display) || '';

    if (!display || !display.trim()) {
      if (userName && empId) {
        display = `${userName}/${empId}`;
      } else if (userName) {
        display = userName;
      } else if (empId) {
        display = empId;
      } else if (loginId) {
        display = loginId;
      } else {
        display = '';
      }
    }

    return {
      display: display.trim(),
      userName,
      empId,
      loginId,
    };
  }

  function appendUserMetadata(formData) {
    if (!(formData && typeof formData.append === 'function')) {
      return;
    }
    const actor = resolveActorMeta();
    const actorLabel = actor.display || 'SYSTEM';

    if (actorLabel && !formData.has('created_by')) {
      formData.append('created_by', actorLabel);
    }
    if (actorLabel) {
      formData.append('updated_by', actorLabel);
    }
    if (actor.empId && !formData.has('user_id')) {
      formData.append('user_id', actor.empId);
    }
    if (actor.userName && !formData.has('user_name')) {
      formData.append('user_name', actor.userName);
    }
    if (actor.loginId && !formData.has('login_id')) {
      formData.append('login_id', actor.loginId);
    }
  }

  const BoardDetail = {
    toggleSection(sectionId, toggleButton) {
      if (!sectionId) {
        return;
      }
      const content = document.getElementById(`${sectionId}-content`);
      if (!content) {
        return;
      }
      const icon = toggleButton || (global.event && global.event.target);
      const isHidden = content.style.display === 'none';
      content.style.display = isHidden ? 'block' : 'none';
      if (icon && icon.querySelector) {
        const iconSpan = icon.querySelector('.collapse-icon');
        if (iconSpan) {
          iconSpan.textContent = isHidden ? '▲' : '▼';
        }
      } else if (icon && icon.nodeType === 1) {
        icon.textContent = isHidden ? '▲' : '▼';
      }
    },

    createUpdater(config) {
      const {
        endpoint,
        idField,
        idValue,
        sections,
        attachmentsSelector = '#attachments-tbody .table-row',
        popupReload = false,
        reloadCurrent = true,
        redirectUrl = null,
        successMessage = '저장되었습니다.',
        failurePrefix = '저장 실패',
        includeDeletedAttachments = false,
        onSuccess,
        onError,
      } = config || {};

      if (!endpoint) {
        throw new Error('[board-detail] endpoint is required to build an updater.');
      }

      return function submitBoardForm() {
        const formData = new FormData();

        if (idField && typeof idValue !== 'undefined' && idValue !== null && idValue !== '') {
          formData.append(idField, idValue);
        }

        try {
          const form = global.BoardForm;
          const editor = document.getElementById('detailed-content') || document.getElementById('detailed_content');
          if (editor) {
            formData.append('detailed_content', form.getEditorContent(editor.id));
          }

          // Send one complete field map. The server still accepts older section payloads.
          const fields = form.collectDynamicFields({ sections: sections || [], strict: true });
          if (!fields || typeof fields !== 'object' || Array.isArray(fields)) {
            throw new Error('Missing board fields');
          }
          formData.append('custom_data', JSON.stringify(fields));
          form.appendPendingFiles(formData, global.pendingFiles || []);
          if (includeDeletedAttachments) {
            formData.append('deleted_attachments', JSON.stringify(global.deletedAttachments || []));
          }
          const attachments = form.buildAttachmentMeta({ rowSelector: attachmentsSelector });
          formData.append('attachment_data', JSON.stringify(attachments));
          appendUserMetadata(formData);
        } catch (error) {
          alert(failurePrefix + ' · 입력 내용과 첨부파일을 확인해주세요. 저장 요청을 보내지 않았습니다.');
          if (typeof onError === 'function') onError(error);
          return;
        }

        fetch(endpoint, {
          method: 'POST',
          body: formData,
        })
          .then((response) => {
            const contentType = response.headers.get('content-type') || '';
            if (contentType.includes('application/json')) {
              return response.json();
            }
            return response.text().then((text) => ({ success: response.ok, message: text || response.statusText }));
          })
          .then((data) => {
            const isSuccess = data && (data.success === true || typeof data.success === 'undefined');
            if (isSuccess) {
              if (successMessage) {
                alert(successMessage);
              }
              if (typeof onSuccess === 'function') {
                onSuccess(data);
                return;
              }
              if (popupReload && global.opener && !global.opener.closed) {
                try {
                  global.opener.location.reload();
                } catch (err) {
                  console.warn('[board-detail] failed to reload opener window:', err);
                }
              }
              if (reloadCurrent) {
                const url = new URL(global.location.href);
                url.searchParams.set('t', Date.now());
                global.location.href = url.toString();
              } else if (redirectUrl) {
                global.location.href = redirectUrl;
              }
            } else {
              const message = (data && (data.message || data.error || data.detail)) || '알 수 없는 오류';
              alert(`${failurePrefix}: ${message}`);
              if (typeof onError === 'function') {
                onError(data);
              }
            }
          })
          .catch((error) => {
            console.error('[board-detail] update failed:', error);
            alert(`${failurePrefix}: ${error && error.message ? error.message : error}`);
            if (typeof onError === 'function') {
              onError(error);
            }
          });
      };
    },
  };

  global.BoardDetail = BoardDetail;
})(window);
