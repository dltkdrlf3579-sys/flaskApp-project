-- 017 적용 후 사용. 삭제 대기 중이거나 정리 이력이 있는 건만 조회한다.
-- attachment_id 0은 게시글 전체, 양수는 개별 첨부 정리 기록이다.
SELECT e.evaluation_id, e.status, c.attachment_id, c.failures,
       c.last_error, c.last_failed_at, c.resolved_at
FROM contract_evaluations e
LEFT JOIN contract_evaluation_cleanup c ON c.evaluation_id = e.evaluation_id
WHERE e.status = 'cleanup_pending' OR c.evaluation_id IS NOT NULL
ORDER BY (e.status = 'cleanup_pending') DESC, c.last_failed_at DESC NULLS LAST;
