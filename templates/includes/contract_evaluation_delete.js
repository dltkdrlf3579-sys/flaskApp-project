let deletingEvaluations = false;
async function deleteEvaluations(revisions) {
    if (deletingEvaluations) return false;
    const count = Object.keys(revisions).length;
    if (!confirm(`선택한 게시글 ${count}건을 삭제하시겠습니까?\n대기 중이거나 진행 중인 채점은 중지됩니다.\n교체 전 원본을 포함한 모든 첨부파일과 판독 이미지·텍스트가 서버에서 삭제되며 복구할 수 없습니다.`)) return false;
    deletingEvaluations = true;
    try {
        const response = await fetch({{ url_for('contract_evaluation.delete_contract_evaluations', stop_grading=1)|tojson }}, {
            method: 'DELETE',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(revisions)
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            alert(data.message || '게시글을 삭제하지 못했습니다.');
            return false;
        }
        alert(data.message);
        return true;
    } catch {
        alert('삭제 결과를 확인할 수 없습니다. 목록을 새로고침해 주세요.');
        return false;
    } finally {
        deletingEvaluations = false;
    }
}
