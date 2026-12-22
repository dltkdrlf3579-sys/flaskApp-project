"""Synthetic cases matching the four supplier runs. No supplier data or live calls."""
from decimal import Decimal

import pytest

from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.risk_facts import observed
from test_contract_item_first import cases, key, DAY, grade, setup_run, unit
from test_contract_worksheet import Facts
from test_contract_applicability import MissingRow, _form


def assess(cases, n, rows, model, incomplete=False):
    cfg, sheet = cases
    return evaluate_item(sheet[key(n)], rows, model, cfg, 16000, incomplete, metadata={"assessment_date": DAY})


@pytest.mark.parametrize("text,points", [
    ("관리감독자 선임장 성명 가나연", .5),
    ("관리감독자 교육 수료증 성명 가나연", .5),
    ("관리감독자 선임증 확인, 교육수료증 미확인", .5),
    ("관리감독자 선임증 없음, 교육수료증 확인", .5),
    ("관리감독자 선임증 미확인, 수료증 미제출", 0),
])
def test_supervisor_partial_document(cases, text, points):
    out = assess(cases, 7, [unit(text)], Facts({}), incomplete=bool(points))
    assert out["status"] == "scored" and out["score"] == points, out
    assert "잠정" not in out["reason"]
    assert assess(cases, 7, [], Facts({}))["score"] == 0
    assert assess(cases, 7, [], Facts({}), incomplete=True)["score"] is None


@pytest.mark.parametrize("letter,points", [
    ("안전관리감독자 선임계 성명 가나연", 1),
    ("관리감독자 선임 성명 가나연", 1),
    ("성명 가나연 위 사람을 안전 관리감독자로 선임함", 1),
    ("관리감독자 선임통보 성명 가나연", 1),
    ("관리감독자 미선임", .5),
    ("관리감독자 선임 예정 성명 가나연", .5),
    ("관리감독자 선임 여부", .5),
    ("안전 관리 감독자 선임계 성명 가나연", 1),
    ("관리감독자 선임계 성명 나다연", .5),
    ("안전관리자 선임계 성명 가나연", .5),
    ("관리감독자 선임계획서 성명 가나연", .5),
    ("관리감독자 선임계 미제출", .5),
    ("관리감독자 선임계 양식", .5),
])
def test_supervisor_appointment_and_certificate(cases, letter, points):
    rows = [unit(letter, file_name="안전관리감독자 선임계.pdf"),
            unit("관리감독자 교육수료증 성명 가나연", file_id="2", file_name="관리감독자 교육수료증.pdf")]
    out = assess(cases, 7, rows, Facts({}))
    assert out["score"] == points, out
    if points == 1:
        assert {r["file_id"] for r in out["evidence"]} == {"1", "2"}


def test_supervisor_alias_survives_failed_fact_extraction(cases):
    rows = [unit("안전관리감독자 선임계 성명 가나연", file_name="안전관리감독자 선임계.pdf"),
            unit("관리감독자 교육수료증 성명 가나연", file_id="2", file_name="관리감독자 교육수료증.pdf")]
    assert assess(cases, 7, rows, Facts({}, broken=True))["score"] == 1
    rows[0]["text"] = "안전관리자 선임계 성명 가나연"
    assert assess(cases, 7, rows, Facts({rows[0]["text"]: [1]}))["score"] == .5


@pytest.mark.parametrize("name", ["선임계획.pdf", "안전관리감독자 선임계획.pdf"])
@pytest.mark.parametrize("pages", [
    ["관리감독자 선임계획", "안전관리감독자 선임증 성명 가나연"],
    ["관리감독자 선임계획\n성명 가나연 위 사람을 관리감독자로 선임함"],
])
def test_planned_filename_does_not_hide_actual_appointment(cases, monkeypatch, tmp_path, name, pages):
    names = [(name, pages), ("관리감독자 수료증.pdf", ["관리감독자 교육수료증 성명 가나연"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [7], model=Facts({}))
    assert run() == "completed"
    out = saved[key(7)]
    assert calls == {0:1, 1:1} and out["score"] == 1, out
    assert any(e["file_name"] == name and e["location"] == f"{len(pages)}쪽" for e in out["evidence"])


def test_named_emergency_proof_precedes_previous_sop_match(cases, monkeypatch, tmp_path):
    from contract_evaluation_ai import pipeline
    text = "비상연락망 화재 시나리오 및 훈련실시"
    names = [("SOP.pdf", ["비상대응 절차"]), ("11 비상대응시나리오 비상훈련 연락망.pdf", [text])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [20],
                                     model=Facts({text: [1,2,3,4,5,6]}))
    inputs = pipeline.load_run_inputs(None)
    inputs[1][0]["previous_routes"] = {"unit_candidates": {key(20):1}, "unclassified_units": 0}
    assert run() == "completed"
    assert saved[key(20)]["score"] == 3 and calls == {1:1}
    assert saved[key(20)]["evidence"][0]["file_name"] == names[1][0]


def log(month, who="가나다", year=2026):
    return f"관리감독자 현장점검일지 점검자 {who} 점검일 {year}-{month:02d}-05 점검결과 양호"


@pytest.mark.parametrize("months,score", [
    ([], 0), ([10], 1), ([6,7,8,9,10,11], 3), ([7,8,9,10,11,12], 3),
    ([7,7,7,8,9,10,11], 1), ([6,7,8,9,11,12], 1), ([1,2,3,4,5,6], 1),
])
def test_inspections_distinct_recent_months(cases, months, score):
    data = [unit(log(m), i, file_id=str(i)) for i,m in enumerate(months,1)]
    out = assess(cases, 11, data, Facts({},broken=True), incomplete=bool(months))
    assert out["status"] == "scored" and out["score"] == score, out
    if score == 3:
        assert "6/6" in out["reason"] and len(out["evidence"]) >= 6


def test_supervisor_spans_year_and_excludes_plans_examples_and_future(cases):
    cfg, sheet = cases
    rows = [unit(log(m, year=y), i) for i, (y,m) in enumerate(
        [(2025,10), (2025,11), (2025,12), (2026,1), (2026,2), (2026,3)])]
    def run():
        return evaluate_item(sheet[key(11)], rows, Facts({}), cfg, 16000, False,
                             metadata={"assessment_date":"2026-03-10"})
    assert run()["score"] == 3
    rows[-1]["reference_only"] = True
    rows.extend([unit(log(3).replace("03-05","03-20"),7), unit("점검계획 "+log(3),8)])
    assert run()["score"] == 1


def test_worker_opens_six_files_and_chart_has_no_score_effect(cases, monkeypatch, tmp_path):
    files = [(f"관리감독자 점검일지 {m}월.pdf", [log(m)]) for m in range(6,12)]
    files.append(("환경안전 조직도.pdf",["안전보건 조직도\n관리감독자 나다라\n관리감독자 라마바"]))
    run, calls, results, _ = setup_run(monkeypatch,tmp_path,cases,files,[5,11],model=Facts({}))
    run()
    result = results[key(11)]
    assert result["score"] == 3 and len(calls) == 7
    assert any("표본 2명 중 점검자 성명 일치 0명" in e["evidence_summary"] for e in result["evidence"])
    run, calls, results, _ = setup_run(monkeypatch,tmp_path,cases,files,[11],model=Facts({}))
    run()
    assert results[key(11)]["score"] == 3 and 6 not in calls


@pytest.mark.parametrize("source,confirmation,points", [
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 이수",1),
    ("2","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 다라마 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육일지 성명: 가나다 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 4시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 미이수",0),
])
def test_hire_confirmation_title_with_original_cover(cases,source,confirmation,points):
    rows = [unit("신규채용교육 교육생 명단 성명: 가나다"),unit(confirmation,3,file_id=source)]
    out = grade(cases,13,rows,Facts({}))
    assert out["status"] == "scored" and out["score"] == points, out
    if points:
        assert {f["location"] for f in out["evidence"]} == {"1쪽","3쪽"}
        assert any("정기교육" in f["evidence_summary"] for f in out["evidence"])


@pytest.mark.parametrize("detail,state", [
    ("하도사 운영하나 DS와의 계약과 무관함", "not_applicable"),
    ("삼성전자 DS 부문 계약과는 관련이 없음", "not_applicable"),
    ("하도사 운영하나 DS와 계약과 무관함", "not_applicable"),
    ("DS와의 계약과 무관하지 않음", "applicable"),
    ("다른 고객 계약과 무관함", "applicable"),
    ("", "applicable"),
    ("하도사 운영 중\n6 | 특수건강진단 | 대상 | DS와의 계약과 무관함", "applicable"),
])
def test_ds_specific_scope_for_shared_row(tmp_path, detail, state):
    text = "5 | 하도사 재해예방 적격성 평가 여부 및 도급협의체 회의록/합동점검\n하도사 운영 여부 | 대상 | " + detail
    rows = read_declaration([_form(tmp_path,text)],MissingRow(),"확인",16000,{})
    for item in (key(16),key(17),"EHS-09:R10"):
        actual, why, proof = item_scope(item, rows)
        assert actual == state, (why, proof)
        if state == "not_applicable":
            assert "DS 계약" in why and detail in proof[0]["evidence_summary"]


def test_risk_keeps_supported_codes_and_partial_score(cases):
    assert observed({"observed":["R7.1", "R9.99", "r7-2", "R7.1", None]}) == ("R7.1","R7.2")
    assert observed({"observed":"R10.N/A"}) == ("R10.na",)
    rows = [unit("공학적 대책"),unit("기타",2)]
    model = Facts({"공학적 대책":dict(observed=["R7.1","R7.2","R20.1"]),"기타":dict(observed=["R2.90"])})
    out = assess(cases, 9, rows, model, True)
    assert out["status"] == "scored" and Decimal(0) < out["score"] < 15
    assert "잠정" not in out["reason"] and "총 감점" in out["reason"]
    assert all(line.startswith("R") for line in out["satisfied_requirements"])
    assert any("범위 오류" in e for e in out["missing_requirements"])
    assert out["evidence"][0]["evidence_summary"] == "공학적 대책"
    assert assess(cases,9,rows[1:],model)["score"] is None


def test_ds_scope_overrides_same_page_short_answer_and_excludes_only_r10(tmp_path,cases):
    class Short(MissingRow):
        def read_facts(self, prompt, payload):
            return dict(rows=[dict(id="0",row=5,state="yes",selection="대상",quote="하도사 운영 여부 | 대상")])
    rows = read_declaration([_form(tmp_path, "하도사 운영 여부 | 대상 | DS와의 계약과 무관함")],
                            Short(),"확인",16000,{})
    scope = item_scope("EHS-09:R10",rows)
    assert scope[0] == "not_applicable"
    model = Facts({"개선대책":dict(observed=["R7.1"])})
    out = grade(cases,9,[unit("개선대책")],model,_r10_scope=scope)
    assert "적용 배점 90" in out["reason"] and out["score"] == Decimal("1.25")


@pytest.mark.parametrize("code", ["", "제3호, 제12호", "제3~5호"])
def test_form_single_choice_needs_no_details_or_model(tmp_path, code):
    class NoModel:
        def read_facts(self, *a):
            pytest.fail("unnecessary model call")
    text = ("4 | 특별안전보건교육 | 산업안전보건법시행규칙 (별표5) | 대상 | " + code +
            "\n6 | 특수건강검진 | 산업안전보건법시행규칙 별표22 | 대상 |")
    rows = read_declaration([_form(tmp_path, text)], NoModel(), "", 16000, {}, wanted={4, 6})
    for n in (15, 19):
        state, reason, links = item_scope(key(n), rows)
        assert state == "applicable" and links[0]["evidence_summary"] in text
        assert ("제3호" in reason) == (n == 15 and bool(code))
    if "~" in code:
        assert "제4호" in item_scope(key(15), rows)[1]


def test_unselected_training_choices_are_not_an_answer(tmp_path):
    for row in ("대상(00호, 00호) /비대상", "□ 대상 □ 비대상", "대상 / 비대상"):
        rows = read_declaration([_form(tmp_path, "특별안전보건교육 | " + row)],
                                MissingRow(), "", 16000, {}, wanted={4})
        assert item_scope(key(15), rows)[0] == "review_required"


def test_recheck_special_education_and_health_in_one_image(tmp_path):
    from configparser import ConfigParser
    from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
    class Vision:
        mode = "internal"
        def analyze(self, path, name, mime, context):
            assert context["source"] == "role_recheck"
            context["_before_attempt"]()
            return dict(status="ok", markdown="4 | 특별안전보건교육 | 대상 |\n6 | 특수건강진단 | 비대상 |")
    folder = tmp_path / "previews"
    folder.mkdir()
    (folder/"page-2.png").write_bytes(b"test")
    ex = HybridDocumentTextExtractor(ConfigParser(), Vision())
    doc = _form(tmp_path, "검토 결과", preview="page-2.png")
    rows = read_declaration([doc], MissingRow(), "", 16000, {}, ex, {4, 6})
    assert ex.run_image_calls == 1
    assert item_scope(key(15), rows)[0] == "applicable"
    assert item_scope(key(19), rows)[0] == "not_applicable"


@pytest.mark.parametrize("n,q,tags,points", [
    (2, "안전 최우선", [1], 0),
    (4, "대표자 날인 점검결과 Y", ["1", 3, 66], 2),
    (6, "안전보건관리책임자 선임장", "1", .5),
    (8, "안전관리자 교육수료증", [2], .5),
    (10, "조직도상 책임자", [1], 0),
    (11, "관리감독자 점검 계획", [], 0),
    (15, "특별안전보건교육 16시간 이수", 1, 1),
    (16, "적격수급업체 선정 실적", [1], 1),
    (17, "합동점검 완료", [2], 0),
    (20, "화재 시나리오 대피훈련 실적", [1,7], 1),
])
def test_any_confirmed_deduction_survives_partial_file(cases,n,q,tags,points):
    out = assess(cases, n, [unit(q)], Facts({q:tags}), incomplete=True)
    assert out["status"] == "scored" and out["score"] == points and "잠정" not in out["reason"], out


@pytest.mark.parametrize("form", ["특별안전보건교육 대상\n특수건강검진 대상", "법적 대상 여부 확인서"])
def test_unclear_scope_does_not_veto_actual_submissions(monkeypatch, tmp_path, cases, form):
    q = "특별안전보건교육 16시간 이수"
    names = [("법적대상확인서.pdf",[form]),("특별안전보건교육.pdf",[q]),
             ("특수건강검진.pdf",["예시병원 특수건강진단 결과표 실시인원 8명"])]
    run, _, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [15,19], model=Facts({q:[1]}))
    assert run() == "completed"
    for n in (15,19):
        assert saved[key(n)]["score"] == 1
        assert "잠정" not in saved[key(n)]["reason"]
        if "법적" in form:
            assert saved[key(n)]["missing_requirements"]


def test_three_stalled_files_do_not_hold_results_or_overwrite_on_return(monkeypatch, tmp_path, cases):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from contract_evaluation_ai import pipeline
    from test_contract_item_first import POLICY

    gate = Event()
    released = [Event() for _ in range(3)]
    def block(i):
        if i < 3:
            try:
                assert gate.wait(10)
            finally:
                released[i].set()
    names = [(f"첨부{i}.pdf", ["unknown"]) for i in range(3)] + [
        ("안전보건경영방침.pdf", POLICY), ("관리감독자 선임증.pdf", ["관리감독자 선임증"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [2,7,11,20], before=block)
    cfg = pipeline.load_contract_ai_config()
    cfg["CONTRACT_EVALUATION_AI"] = {"file_idle_seconds":"1", "file_retry_count":"0"}
    failed, written = [], []
    monkeypatch.setattr(pipeline, "_upsert_document_failure", lambda j,e,a,msg: failed.append(a["id"]))
    monkeypatch.setattr(pipeline, "_upsert_document_success", lambda j,e,d: written.append(d["id"]))
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run)
        try:
            assert job.result(timeout=6) == "review_required"
            assert saved[key(2)]["score"] == 1 and saved[key(7)]["score"] == .5
            assert saved[key(11)]["score"] is None and saved[key(20)]["score"] is None
            assert sorted(failed) == [0,1,2] and not gate.is_set()
        finally:
            gate.set()
        assert all(e.wait(2) for e in released)
    assert sorted(written) == [3,4] and all(c == 1 for c in calls.values())


@pytest.mark.parametrize("blocked", [1, 2])
def test_only_stalled_attachment_retries_with_one_worker(monkeypatch, tmp_path, cases, blocked):
    from threading import Event
    from contract_evaluation_ai import pipeline
    from test_contract_item_first import POLICY
    release = Event()
    late = [Event() for _ in range(blocked)]
    written = []
    def block(i):
        attempt = calls[i]
        if i == 1 and attempt <= blocked:
            try:
                assert release.wait(12)
            finally:
                late[attempt - 1].set()
    names = [("안전보건경영방침.pdf", POLICY), ("관리감독자 선임증.pdf", ["관리감독자 선임증"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [2,7], before=block)
    cfg = pipeline.load_contract_ai_config()
    cfg["CONTRACT_EVALUATION_AI"] = {"file_idle_seconds":"1"}
    cfg["CONTRACT_TEXT_EXTRACTOR"]["file_parallelism"] = "1"
    monkeypatch.setattr(pipeline, "_upsert_document_success", lambda j,e,d: written.append(d["id"]))
    try:
        run()
        assert calls == {0:1, 1:blocked + 1}
        assert saved[key(2)]["score"] == 1 and saved[key(7)]["score"] == .5
    finally:
        release.set()
    assert all(e.wait(2) for e in late)
    assert sorted(written) == [0,1]


def test_same_file_waiters_share_retry_and_late_writer_is_cancelled():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    from contract_evaluation_ai.item_plan import DocumentBank
    from contract_evaluation_ai.run_store import RunOwnershipLost, file_progress
    from contract_evaluation_ai.shared_pool import SharedPool
    from contract_evaluation_ai.timing import RequestTimes

    metrics = RequestTimes()
    start = Barrier(5, timeout=5)
    release, rejected = Event(), Event()
    attempts = []
    def read(attachment, progress):
        with metrics.file(progress):
            file_progress("render")
            attempts.append(progress.retry)
            if not progress.retry:
                assert release.wait(6)
                try:
                    file_progress("save")
                except RunOwnershipLost:
                    rejected.set()
                    raise
            return "current"

    with SharedPool("test-file", 1) as pool, SharedPool("test-retry", 1) as retry:
        bank = DocumentBank([dict(id=1, file_name="test.pdf")], pool, read, None, selective=True,
                            idle_seconds=.1, retry_count=2, retry_pool=lambda _: retry,
                            on_stall=lambda *args: pytest.fail("unexpected fallback"))
        def lookup():
            start.wait()
            return bank.get(["1"])
        with ThreadPoolExecutor(5) as readers:
            try:
                tasks = [readers.submit(lookup) for _ in range(5)]
                assert all(task.result(4) == {"1":"current"} for task in tasks)
            finally:
                release.set()
        assert rejected.wait(2)
        assert attempts == [0,1] and bank.ready() == {"1":"current"}


def test_dead_classifier_reuses_extracted_document(monkeypatch, tmp_path, cases):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from contract_evaluation_ai import pipeline
    from test_contract_item_first import POLICY
    gate = Event()
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, [("안전보건방침.pdf", POLICY)], [2])
    pipeline.load_contract_ai_config()["CONTRACT_EVALUATION_AI"] = {"file_idle_seconds":"1","file_retry_count":"1"}
    attempts = []
    monkeypatch.setattr(pipeline,"index_document",lambda *a: attempts.append(1) or gate.wait(10))
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run)
        try:
            assert job.result(timeout=6) == "completed"
            assert len(attempts) == 2 and calls == {0:1}
            assert saved[key(2)]["score"] == 1
        finally:
            gate.set()


def test_file_activity_and_requests_protect_long_jobs(monkeypatch):
    from contract_evaluation_ai import timing
    from contract_evaluation_ai.run_store import file_request, file_progress, check_cancelled, RunOwnershipLost
    tick = [0]
    monkeypatch.setattr(timing, "monotonic", lambda: tick[0])
    metrics = timing.RequestTimes(80,8,21)
    progress = timing.FileProgress(52)
    with metrics.file(progress):
        file_progress("pdf")
        with file_request():
            tick[0] += 1200
            assert not progress.expire(300)
        for _ in range(20):
            tick[0] += 280
            assert not progress.expire(300)
            file_progress("extract")
        tick[0] += 301
        assert metrics.summary()["file_steps"]["52"] == {"step":"extract","idle":301,"busy":0}
        assert progress.expire(300)
        assert metrics.summary()["files"] == 0
        with pytest.raises(RunOwnershipLost):
            check_cancelled()
    check_cancelled()


def test_expired_file_does_not_hold_nested_image_pool():
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    from contract_evaluation_ai.shared_pool import SharedPool
    from contract_evaluation_ai.timing import FileProgress
    from contract_evaluation_ai.run_store import file_scope
    release, started = Event(), Event()
    def image():
        started.set()
        release.wait(6)
    def run():
        progress = FileProgress(1)
        with SharedPool("test-late-image", 1) as shared:
            with file_scope(progress):
                shared.submit(image)
                assert started.wait(2)
                progress.expired.set()
    with ThreadPoolExecutor(1) as jobs:
        try:
            jobs.submit(run).result(timeout=4)
        finally:
            release.set()
