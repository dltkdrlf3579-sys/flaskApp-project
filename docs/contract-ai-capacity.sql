-- 읽기 전용. 여러 게시글을 평가 중일 때 실행합니다. 업체·파일명·본문은 조회하지 않습니다.
-- 워커 통계는 게시글별로 약 5초마다 표본을 저장합니다. 각 행의 측정 시점은 다를 수 있습니다.
-- 최근 60초 호출 수는 동일 한도를 쓰는 게시글 전체의 요청 시작 건수입니다.
-- 한도 그룹이 여럿이라면 집계값을 특정 게시글에 귀속할 수 없어 NULL로 표시합니다.
-- 이전 워커의 rate_wait에는 HTTP 429 대기도 포함됩니다. 새 워커에서는 gateway_wait로 분리합니다.
-- configured_cap은 설정 상한, effective_cap은 해당 워커가 적용하는 현재 한도입니다.
WITH per_group AS (
    SELECT quota_key, COUNT(*) AS used
    FROM contract_evaluation_api_calls
    WHERE started_at > statement_timestamp() - interval '60 seconds'
    GROUP BY quota_key
), quota AS (
    SELECT COUNT(*) AS groups_seen,
           CASE WHEN COUNT(*) <= 1 THEN COALESCE(MAX(used), 0) END AS last_60s
    FROM per_group
), jobs AS (
    SELECT id, status, stage, heartbeat_at, updated_at,
           progress_message LIKE '%접수%' AS receipt,
           to_jsonb(j)->'api_metrics' AS m
    FROM contract_evaluation_jobs AS j
    WHERE status IN ('running','queued')
), snap AS (
    SELECT j.*, ROUND(EXTRACT(epoch FROM statement_timestamp()) - (m->>'sampled_at')::numeric) AS age_s
    FROM jobs j
)
SELECT id AS job_id, status, stage,
       CASE
           WHEN status = 'queued' THEN '게시글 대기'
           WHEN receipt THEN '작업 배정 후 첫 진행 보고 전'
           WHEN age_s IS NULL THEN '호출 통계 없음'
           WHEN age_s > 20 OR age_s < -5 THEN '통계 시각 확인'
           WHEN (m->>'gateway_wait')::int > 0 THEN '429 공통 대기 있음'
           WHEN (m->>'rate_wait')::int > 0 AND m->>'gateway_wait' IS NULL THEN '분당 한도 또는 429 대기 있음'
           WHEN (m->>'rate_wait')::int > 0 THEN '분당 한도 대기 있음'
           WHEN (m->>'slot_wait')::int > 0 THEN '동시 한도 대기 있음'
           WHEN (m->>'fair_wait')::int > 0 THEN '게시글 순서 대기 있음'
           WHEN (m->>'waiting')::int > 0 THEN '호출 준비 중'
           WHEN (m->>'backoff')::int > 0 THEN '재시도 대기 있음'
           WHEN (m->>'queued')::int > 0 THEN '텍스트 작업 대기 있음'
           WHEN (m->>'active')::int > 0 THEN 'AI 호출 중'
           WHEN (m->>'files')::int > 0 THEN '파일 처리 중'
           ELSE '기타 단계'
       END AS observed,
       age_s AS sample_age_s, m->>'active' AS active, m->>'limit' AS configured_cap,
       m->>'image' AS image, m->>'text' AS text, m->>'rate_wait' AS rate_wait,
       m->>'slot_wait' AS slot_wait, m->>'waiting' AS waiting_total,
       m->>'queued' AS text_queued, m->>'backoff' AS retry_wait,
       m->>'files' AS files, m->>'file_limit' AS file_limit,
       m->>'timeout' AS timeouts, m->>'retries' AS retries,
       groups_seen, last_60s AS shared_calls_last_60s,
       ROUND(EXTRACT(epoch FROM statement_timestamp() - heartbeat_at)) AS heartbeat_age_s,
       ROUND(EXTRACT(epoch FROM statement_timestamp() - updated_at)) AS progress_age_s,
       m->>'effective_limit' AS effective_cap, m->>'gateway_wait' AS gateway_wait,
       m->>'cooldown_s' AS cooldown_s, m->>'fair_wait' AS fair_wait
FROM snap CROSS JOIN quota
ORDER BY id;
