"""Exercise the demand scheduler and actual PDF reader without live vendor data."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from PIL import Image
import pytest

from contract_evaluation_ai import pipeline, criteria
from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.guide import DOCUMENTS, SEPARATE
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.quick_checks import SINGLE, single_proof
from contract_evaluation_ai.run_store import RunOwnershipLost, _snapshot_settings, run_claim, _active_claim
from test_contract_evidence import make_pdf


DAY = "2026-12-17"
CERT = "안전보건경영시스템 인증서 ISO 45001 유효기간 2025-01-02 ~ 2028-10-28"
SPECIAL = "예시병원 특수건강진단 결과표 실시인원 8명"
POLICY = ["근로자 생명 보호와 안전 최우선", "위험 통제에 인력과 예산 지원", "협력사도 안전 방침을 준수"]
GOALS = ["활동 목표 지표 담당", "정기 위험성평가 연 1회", "TBM 매일", "안전보건 예산 집행률 95%", "경영자 검토 반기별"]


def key(n):
    return f"EHS-{n:02d}"


def unit(text, i=1, **kw):
    return dict(dict(text=text, location=f"{i}쪽", file_name="첨부.pdf", file_id="1",
                     unit_key=f"page-{i}-body-0", status="ok", kind="text"), **kw)


class FakeAI:
    mode = "internal"

    def __init__(self):
        self.calls = []
        self.scores = []

    def read_facts(self, prompt, payload):
        rows = json.loads(payload)
        self.calls.append(rows)
        if "평가 업체: " in prompt:
            return dict(rows=[])
        return dict(facts=[dict(quote=r["text"], source=r["source"], role="other",
                                met=[POLICY.index(r["text"])+1] if r["text"] in POLICY else []) for r in rows])

    def score_item(self, item, meta, rows, prompt):
        self.scores.append(item["item_id"])
        return dict(item_id=item["item_id"], status="review_required", score=None,
                    reason="판정 보류", evidence=[dict(file_id=r["file_id"]) for r in rows])


@pytest.fixture
def cases():
    settings = _snapshot_settings(ConfigParser())
    settings.update(execution_mode="internal", _item_first=True, routing_prompt="")
    sheet = {i["item_id"]: i for i in parse_active_manual_items(settings["manual_text"])}
    return settings, sheet


def grade(cases, n, rows, model, **kw):
    cfg, sheet = cases
    return evaluate_item(sheet[key(n)], rows, model, dict(cfg, **kw), 16000,
                         False, metadata=dict(assessment_date=DAY))


def test_all_items_have_a_plan(cases):
    _, sheet = cases
    assert set(sheet) == {key(i) for i in DOCUMENTS} == set(criteria.CHECKS) | SINGLE | {key(9)}
    assert set(sheet) | SEPARATE == {key(n) for n in range(1, 26)}
    assert not set(sheet) & SEPARATE


@pytest.mark.parametrize("n,text,points", [
    (1, CERT, 5),
    (19, SPECIAL, 1),
])
def test_sufficient_finding_never_opens_next_file(cases, n, text, points):
    def unexpected():
        pytest.fail("unnecessary extra search")
    ai = FakeAI()
    result = grade(cases, n, [unit(text)], ai, _supplement=unexpected)
    assert not ai.calls and not ai.scores
    assert result["score"] == points and result["evidence"][0]["location"] == "1쪽"


@pytest.mark.parametrize("n,text", [
    (1, "교육 자료 ISO45001 만료일 2030-02-01"), (1, "인증서 ISO45001 발급일 2027-01-01"),
    (11, "관리감독자 현장점검 점검일 2026-06-16 점검결과 양호"),
    (18, "건강보험공단 2025년 일반건강검진 수검률 90%"),
    (18, "건강보험공단 2025년 일반건강검진 수검률 89.99%"),
    (18, "건강보험공단 2024년 일반건강검진 수검률 100%"),
    (19, "특수건강진단 결과표"), (19, SPECIAL + " 미실시"), (19, "작성예시 " + SPECIAL)
])
def test_no_shortcut_from_invalid_values(cases, n, text):
    assert not single_proof(key(n), text, "첨부.pdf", DAY)
    expected = None if n == 18 else 1 if n == 11 else 0
    assert grade(cases, n, [unit(text)], FakeAI())["score"] == expected


def test_policy_single_round_and_missing_condition(cases):
    ai = FakeAI()
    decision = grade(cases, 2, [unit(t, i) for i,t in enumerate(POLICY)], ai)
    assert decision["score"] == 1 and len(decision["evidence"]) == 3
    assert len(ai.calls) == 1 and not ai.scores
    assert grade(cases, 2, [unit(t) for t in POLICY[:2]], ai)["score"] == 0


def test_plan_collects_all_rows_without_inventing_a_target(cases):
    rows = [unit(t, i, context=GOALS[0]) for i,t in enumerate(GOALS[1:], 1)]
    ai = FakeAI()
    decision = grade(cases, 3, rows, ai)
    assert decision["score"] == 1 and not ai.calls
    assert [e["location"] for e in decision["evidence"]] == ["1쪽", "2쪽", "3쪽", "4쪽"]
    rows[-1]["text"] = "경영자 검토"
    assert grade(cases, 3, rows, ai)["score"] == 0


@pytest.mark.parametrize("last,deaths,score", [(1,0,0), (2,0,-5), (1,1,-10)])
def test_accident_arithmetic(cases, last, deaths, score):
    text = "안전보건공단 산업재해율 확인서\n" + "\n".join(
        f"{y}년 업체 재해율 {last if y==2025 else 1}% 동종 평균 2% 사망 {deaths}명"
        for y in range(2023, 2026))
    ai = FakeAI()
    assert grade(cases, 23, [unit(text)], ai)["score"] == score and not ai.calls


@pytest.mark.parametrize("company, deaths, score", [
    ("0.12 | 0 | 0.02", "0 | 0 | 0", 0),
    ("0.12 | 0.20 | 0.02", "0 | 0 | 0", -5),
    ("0.12 | 0.21 | 0.40", "0 | 0 | 0", -10),
    ("0.12 | 0 | 0.02", "1 | 0 | 0", -10),
    ("0.12 | 0 | 0.02", "0 | 0 | 1", 0),
])
def test_accident_table_years_across(cases, company, deaths, score):
    text = ("한국산업안전보건공단 산업재해율 확인서\n"
            "| 구분 | 2025년 | 2024년 | 2023년 |\n"
            "| 동종·동규모 평균(%) | 0.13 | 0.20 | 0.30 |\n"
            f"| 기업(%) | {company} |\n| 사망자수(명) | {deaths} |")
    ai = FakeAI()
    r = grade(cases, 23, [unit(text), unit(text, kind="image")], ai)
    assert r["score"] == score and not ai.calls and r["evidence"]


def test_accident_years_down_reversed_columns(cases):
    text = ("산업안전보건공단 산업재해율 확인서\n"
            "연도 | 동종동규모 평균 | 기업 | 사망자\n"
            "2023 | 0.4% | 0.7% | 0명\n2024 | 0.5% | 0.1% | 0명\n2025 | 0.1% | 0% | 0명")
    assert grade(cases, 23, [unit(text)], FakeAI())["score"] == -5


KOSHA_TABLE = """사업장 산업재해율 조회 결과
① 사고사망만인율
기간 | 기업 | 동종동규모 평균
2021년01월~2022년12월(2년 평균) | 0.00 | 0.70
2021년01월~2021년12월 | 0.00 | 1.05
2022년01월~2022년12월 | 0.00 | 0.53
2023년01월~2023년09월 | 0.00 | 1.04
② 재해율
기간 | 전체 | 사고 | 질병
기업 | 동종동규모 평균 | 기업 | 동종동규모 평균 | 기업 | 동종동규모 평균
2021년01월~2022년12월(2년 평균) | 0.00 | 0.64 | 0.00 | 0.56 | 0.00 | 0.08
2021년01월~2021년12월 | 0.00 | 0.84 | 0.00 | 0.75 | 0.00 | 0.09
2022년01월~2022년12월 | 0.00 | 0.54 | 0.00 | 0.47 | 0.00 | 0.07
2023년01월~2023년09월 | 0.00 | 0.88 | 0.00 | 0.74 | 0.00 | 0.13"""


@pytest.mark.parametrize("old,new,expected", [
    ("", "", 0), ("0.00 | 0.64", "9.99 | 0.64", 0),
    ("0.00 | 0.74", "2.00 | 0.74", 0), ("0.00 | 0.88", "0.88 | 0.88", -5),
    ("0.00 | 1.04", "1.00 | 1.04", -10), ("0.00 | 1.05", "1.00 | 1.05", 0),
])
def test_kosha_form(cases, old, new, expected):
    cfg, sheet = cases
    model = FakeAI()
    result = evaluate_item(sheet[key(23)], [unit(KOSHA_TABLE.replace(old, new))],
                           model, cfg, 16000, False, metadata={"assessment_date":"2024-02-14"})
    assert result["score"] == expected and not model.calls, result


@pytest.mark.parametrize("line", [
    "2024년01월~2024년12월 | 0.61 | 0.59",
    "2024년01월~2024년12월\n0.61 | 0.59",
    "2024년01월~2024년12월 | 0.61 |\n0.59",
    "2024년01월~2024년12월\n0.61\n0.59",
])
def test_kosha_wrapped_values_exclude_three_year_mean_and_current_half(cases, line):
    table = f"""사업장 산업재해율 조회 결과
② 재해율
기간 | 전체 기업 | 전체 동종동규모 평균
2023년01월~2025년12월(3년 평균) | 7.89 | 0.54
2023년01월~2023년12월 | 0.00 | 0.56
{line}
2025년01월~2025년12월 | 0.00 | 0.73
2026년01월~2026년06월 | 1.01 | 0.62"""
    out = grade(cases, 23, [unit(table)], FakeAI())
    assert out["score"] == -5 and "1개년" in out["reason"]


@pytest.mark.parametrize("omit_middle", [False, True])
def test_kosha_pdf_cells_written_by_column(cases, tmp_path, omit_middle):
    pymupdf = pytest.importorskip("pymupdf")
    from contract_evaluation_ai.pdf_process import local_pages
    path = tmp_path / "사업장 산업재해율 조회결과.pdf"
    rows = [("기간","기업","동종동규모 평균"),
            ("2023년01월~2025년12월(3년 평균)","7.89","0.54"),
            ("2023년01월~2023년12월","0.00","0.56"),
            ("2024년01월~2024년12월","0.61","0.59"),
            ("2025년01월~2025년12월","0.00","0.73"),
            ("2026년01월~2026년06월","1.01","0.62")]
    with pymupdf.open() as doc:
        page = doc.new_page()
        def put(x, y, text):
            page.insert_text((x,y), text, fontname="korea", fontsize=10)
        put(40,60,"사업장 산업재해율 조회 결과")
        put(40,90,"② 재해율(%)")
        put(310,110,"전체")
        for col, x in enumerate((40,310,390)):
            for i, values in enumerate(rows):
                if not (omit_middle and i == 3 and col == 2):
                    put(x,130+i*16,values[col])
        doc.save(path)
    options = dict(slides=False, sheets=None, order=None, item_first=True, target=key(23),
                   persistent=False, assessment_date=DAY)
    with local_pages(str(path), options) as (_,_,render):
        text, _, visual, image = render(0)
        if image:
            image.close()
    assert visual == omit_middle and (image is not None) == omit_middle
    if not omit_middle:
        out = grade(cases, 23, [unit(text, file_name=path.name)], FakeAI())
        assert out["score"] == -5


def test_no_death_column_is_not_a_reason_to_defer(cases):
    text = ("한국산업안전보건공단 산업재해율 확인서\n기간|기업|동종동규모 평균\n"
            "2023년|0|0.10\n2024년|0.21|0.20\n2025년|0.33|0.30")
    assert grade(cases, 23, [unit(text)], FakeAI())["score"] == -10
    assert grade(cases, 23, [unit(text.replace("0.21", "0"))], FakeAI())["score"] == -5
    assert grade(cases, 23, [unit(text.replace("0.21", "0").replace("0.33", "0"))], FakeAI())["score"] == 0


def setup_run(monkeypatch, tmp_path, cases, names, selected, before=None, model=None):
    settings = dict(cases[0], selected_ids=[key(i) for i in selected])
    cfg = ConfigParser()
    cfg["CONTRACT_LLM"] = dict(parallelism="80", calls_per_minute="200")
    cfg["CONTRACT_TEXT_EXTRACTOR"] = dict(file_parallelism="8")
    inputs = [dict(file_name=name, id=i, file_sha256=f"{i:064x}") for i, (name, _) in enumerate(names)]
    calls, saved, events = Counter(), {}, {}
    model = model or FakeAI()

    def prepare(reader, a, *args):
        assert _active_claim.get() == (8, "owner")
        i = a["id"]
        calls[i] += 1
        if before:
            before(i)
        texts = names[i][1]
        path = tmp_path / f"{i}.jsonl"
        path.write_text("\n".join(json.dumps(unit(t,n)) for n,t in enumerate(texts,1)), encoding="utf-8")
        return dict(a, file_id=str(i), extracted_text_path=str(path), extracted_char_count=20, counts={"ok":1})

    def save(j, e, r):
        assert _active_claim.get() == (8, "owner")
        saved[r["item_id"]] = r
        events.setdefault(r["item_id"], Event()).set()

    for name, fn in dict(load_contract_ai_config=lambda:cfg, load_run_inputs=lambda *a:(
            {"assessment_date":DAY}, inputs, settings), create_text_extractor=lambda _:SimpleNamespace(),
            create_llm_client=lambda _:model, image_call_reserver=lambda _:None, prepare_document=prepare,
            _upsert_document_success=lambda *a:None, _upsert_document_failure=lambda *a:None,
            _update_progress=lambda *a:None, _save_item_result=save, finish_run=lambda *a, **kw:None).items():
        monkeypatch.setattr(pipeline, name, fn)

    def run():
        with run_claim(8, "owner"):
            return pipeline.run_contract_evaluation_job(8, "sample")
    return run, calls, saved, events


def test_35_files_selected_iso_reads_only_one(monkeypatch, tmp_path, cases):
    names = [("ISO45001.pdf", [CERT])] + [(f"첨부{i}.pdf", ["교육"]) for i in range(34)]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [1])
    assert run() == "completed"
    assert calls == {0:1} and saved[key(1)]["score"] == 5


def test_item_is_saved_before_slow_unrelated_file(monkeypatch, tmp_path, cases):
    gate, waiting = Event(), Event()
    def delay(i):
        if i == 34:
            waiting.set()
            assert gate.wait(8)
    names = [("ISO45001.pdf", [CERT])] + [(f"정기교육{i}.pdf", ["교육"]) for i in range(33)]
    names += [("안전보건방침.pdf", POLICY)]
    run, calls, saved, events = setup_run(monkeypatch, tmp_path, cases, names, [1,2], delay)
    signal = events.setdefault(key(1), Event())
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(run)
        try:
            assert waiting.wait(4) and signal.wait(4)
            assert saved[key(1)]["score"] == 5 and not result.done()
        finally:
            gate.set()
        assert result.result(5) == "completed"
    assert calls == {0:1, 34:1}


def test_one_read_for_shared_document(monkeypatch, tmp_path, cases):
    names = [("안전보건방침 및 안전보건목표 합본.pdf", POLICY + GOALS)]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [2,3])
    run()
    assert calls == {0:1} and len(saved) == 2


def test_cancel_during_read_propagates(monkeypatch, tmp_path, cases):
    def stop(_):
        raise RunOwnershipLost()
    run, _, saved, _ = setup_run(monkeypatch, tmp_path, cases, [("ISO45001.pdf",[CERT])], [1], stop)
    with pytest.raises(RunOwnershipLost):
        run()
    assert not saved


def test_legal_exemption_does_not_open_dependent_files(monkeypatch, tmp_path, cases):
    names = [("법적 대상 여부 확인서.pdf",["법적 대상 여부 확인서\n하도사 비대상"]),
             ("하도사평가.pdf",["제외"]), ("합동점검.pdf",["제외"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [16,17])
    assert run() == "completed"
    assert calls == {0:1}
    assert all(saved[key(n)]["status"] == "not_applicable" for n in (16,17))


def test_real_47_page_pdf_stops_and_does_not_cache_a_full_read(tmp_path):
    class Vision:
        mode = "internal"
        calls = []
        def analyze(self, path, name, mime, context):
            self.calls.append(context["location"])
            return dict(markdown=SPECIAL if context["location"]=="3쪽" else "표지",status="ok")

    path = tmp_path / "특수건강진단 결과표.pdf"
    pages = [Image.new("RGB", (70,60), (i*5, 40, 140)) for i in range(47)]
    pages[0].save(path, "PDF", save_all=True, append_images=pages[1:])
    api = Vision()
    reader = HybridDocumentTextExtractor(ConfigParser(), api)
    reader.item_first, reader.assessment_date = True, DAY
    a = dict(id=1, file_path=str(path), file_name=path.name)
    doc = prepare_document(reader, a, "e", {}, lambda n: None)
    assert api.calls == ["1쪽","2쪽","3쪽"] and doc["sampled"]
    assert not Path(doc["extracted_text_path"]).with_name("complete.json").exists()
    assert list(evidence_records([doc]))[-1]["text"] == SPECIAL
    again = prepare_document(reader, a, "e", {}, lambda n: None)
    assert again["sampled"] and api.calls == ["1쪽", "2쪽", "3쪽"]
    # A full transcription must not reuse the reduced hospital-only summaries.
    api.calls.clear()
    reader.item_first = False
    doc2 = prepare_document(reader, a, "e", {}, lambda n: None)
    assert len(api.calls) == 47 and len(list(evidence_records([doc2]))) == 47


def test_native_certificate_requires_no_visual_request(tmp_path):
    path = tmp_path / "ISO45001.pdf"
    make_pdf(path, ["ISO 45001 Valid until 2030-01-02", "other"])
    reader = HybridDocumentTextExtractor(ConfigParser(), FakeAI())
    reader.item_first, reader.assessment_date = True, DAY
    doc = prepare_document(reader, dict(id=1,file_path=str(path), file_name=path.name), "e", {}, lambda _:None)
    assert list(evidence_records([doc]))[0]["kind"] == "text"
    assert doc["counts"].keys() == {"ok"} and doc["sampled"]


class Labelled(FakeAI):
    def read_facts(self, prompt, payload):
        facts = super().read_facts(prompt, payload)["facts"]
        for f in facts:
            f.update(met=[int(f["source"])+1])
        return dict(facts=facts)


@pytest.mark.parametrize("number,quotes,score", [
    (4, ["대표이사 및 경영책임자 서명 확인", "상반기 관리실적 3건 개선, 하반기 관리실적 4건 개선"], 3),
    (5, ["안전보건조직도 관리책임자 및 관리감독자 배치"], 1),
    (6, ["안전보건관리책임자 선임증 성명: 시험가", "안전보건관리책임자 교육수료증 성명: 시험가"], 1),
    (7, ["관리감독자 선임장 성명: 시험가", "관리감독자 교육수료증 성명 흐림"], 1),
    (13, ["신규채용교육 2026년 명단 8시간 이수", "시험지 채점 95점", "현장 맞춤 교안 제작"], 3),
    (14, ["정기교육 2026년 하반기 교육일지 12시간 이수"], 1),
    (15, ["특별교육 2026년 16시간 이수율 100%", "시험지 채점 90점", "현장 맞춤형 교안"], 3),
    (16, ["수의계약 재하도사 역량 평가 후 선정", "매뉴얼 기반 평가표 확인"], 3),
    (17, ["수의계약 도급협의체 회의록", "합동점검 실적 10회"], 1),
    (20, ["유형별 시나리오", "매년 훈련", "소방서·병원 연락처", "책임과 권한", "대응 절차", "사후평가"], 3),
    (21, ["비상연락망 관리담당 000-1111-2222"], 1),
])
def test_complete_cited_conditions_do_not_need_final_model(cases, number, quotes, score):
    ai = Labelled()
    rows = [unit(t, i) for i, t in enumerate(quotes, 1)]
    result = grade(cases, number, rows, ai)
    assert not ai.scores and len(ai.calls) == 1
    assert result["score"] == score and len(result["evidence"]) == len(quotes)
    rows[0]["reference_only"] = True
    # Without the first condition, only a valid remaining role certificate earns partial credit.
    assert grade(cases, number, rows, ai)["score"] == (0.5 if number in (6, 7) else 0)


@pytest.mark.parametrize("number,quotes", [
    (4, ["대표이사 및 경영책임자 서명 확인", "Y/N Y Y N"]),
    (6, ["안전보건관리책임자 선임증 성명: 시험가", "안전보건관리책임자 교육수료증 성명: 시험나"]),
    (15, ["특별교육 2026년 16시간 이수율 75%", "시험지 채점 90점", "현장 맞춤형 교안"]),
    (17, ["입찰 협의체 회의록", "합동점검"]),
])
def test_incomplete_tagged_evidence_uses_worksheet(cases, number, quotes):
    ai = Labelled()
    result = grade(cases, number, [unit(t,i) for i,t in enumerate(quotes)], ai)
    assert result["score"] == {4:2, 6:0.5, 15:0, 17:None}[number] and not ai.scores
    if number == 17:
        assert result["status"] == "not_applicable"


def test_roles_not_automatically_equivalent_and_delegation_is_dated():
    from contract_evaluation_ai.cross_checks import inspection_reason
    claim = dict(organization_person="가상인", inspector_person="테스터")
    docs = [dict(role="other", evidence_summary=t) for t in [
        "조직도 안전보건관리책임자 가상인", "점검자 테스터 점검일 2026-07-16",
        "현장점검 위임장 위임자 가상인 수임자 테스터 위임기간 2026-01-01~2026-12-31"]]
    assert inspection_reason(claim, docs, docs, 1)[0]
    assert not inspection_reason(claim, docs, docs[:2], 1)[0]
    docs[1].update(evidence_summary="점검자 테스터 점검일 2025-07-16")
    assert not inspection_reason(claim, docs, docs, 1)[0]
    docs[0].update(evidence_summary="조직도 안전보건총괄관리책임자 가상인")
    assert not inspection_reason(claim, docs, docs, 1)[0]


def test_8_is_independent_for_each_role(monkeypatch, tmp_path, cases):
    names = [("법적 대상 여부 확인서.pdf",["법적 대상 여부 확인서"]),
             ("보건관리자 선임증.pdf",["보건관리자 선임증"])]
    run, calls, results, _ = setup_run(monkeypatch, tmp_path, cases, names, [8])
    proof = dict(file_id="0", unit_key="form", location="하단", condition="확인서")
    rows = {2:[("no", (), proof)], 3:[("yes", (), proof)]}
    monkeypatch.setattr(pipeline, "read_declaration", lambda *a:rows)
    run()
    assert results[key(8)]["score"] == 0.5 and calls[1] == 1
    rows[3] = [("no", (), proof)]
    run()
    assert results[key(8)]["status"] == "not_applicable" and calls[1] == 1


def test_unreadable_document_is_not_absence(monkeypatch, tmp_path, cases):
    def missing(i):
        if i == 1:
            raise OSError("unreadable")
    run, _, results, _ = setup_run(monkeypatch, tmp_path, cases,
        [("안전보건방침.pdf", POLICY), ("첨부01.pdf", ["unknown"])], [1,11,23], missing)
    assert run() == "review_required"
    assert all(r["status"] == "review_required" and r["score"] is None for r in results.values())


def test_selective_run_does_not_open_unrelated_files_to_prove_absence(monkeypatch, tmp_path, cases):
    run, calls, results, _ = setup_run(monkeypatch, tmp_path, cases,
        [("안전보건방침.pdf", POLICY)], [1,11,23])
    assert run() == "completed"
    assert not calls
    assert [results[key(i)]["score"] for i in (1,11,23)] == [0,0,-10]


def test_sheet_continuation_keeps_header_and_last_metric(monkeypatch, tmp_path, cases):
    names = [("안전보건 추진계획.pdf", [GOALS[0]+"\n"+GOALS[1], *GOALS[2:]])]
    run, _, results, _ = setup_run(monkeypatch, tmp_path, cases, names, [3])
    assert run() == "completed"
    assert results[key(3)]["score"] == 1
    assert {e["location"] for e in results[key(3)]["evidence"]} == {f"{i}쪽" for i in range(1,5)}


def test_slow_declaration_does_not_block_non_scope_item(monkeypatch, tmp_path, cases):
    started, gate = Event(), Event()
    def delayed(i):
        if not i:
            started.set()
            assert gate.wait(8)
    names = [("법적 대상 여부 확인서.pdf", ["하도사 비대상"]), ("안전보건방침.pdf", POLICY)]
    run, calls, saved, events = setup_run(monkeypatch, tmp_path, cases, names, [2,16], delayed)
    ready = events.setdefault(key(2), Event())
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(run)
        try:
            assert started.wait(3) and ready.wait(4)
            assert saved[key(2)]["score"] == 1 and key(16) not in saved
        finally:
            gate.set()
        task.result(timeout=5)
    assert calls == {0:1,1:1} and saved[key(16)]["status"] == "not_applicable"


def test_training_stops_only_after_answer_sheet_and_custom_course(tmp_path):
    class Vision:
        mode = "internal"
        calls = []
        def analyze(self, path, name, mime, context):
            self.calls.append(context["location"])
            reply = {"8쪽": "시험지 채점 85점", "12쪽":"현장 맞춤 교안 자체 제작"}
            return dict(markdown=reply.get(context["location"], "2026년 신규채용 교육일지 8시간 이수"),
                        status="ok")

    api = Vision()
    reader = HybridDocumentTextExtractor(ConfigParser(), api)
    reader.item_first = True
    path = tmp_path / "신규채용자 교육.pdf"
    pages = [Image.new("RGB", (72,60), (i*6, 10, 100)) for i in range(30)]
    pages[0].save(path, "PDF", save_all=True, append_images=pages[1:])
    doc = prepare_document(reader, dict(id=1,file_path=str(path),file_name=path.name), "e", {}, lambda _:None)
    assert 12 <= len(api.calls) <= 15 and doc["sampled"]
    assert {"8쪽", "12쪽"} <= {r["location"] for r in evidence_records([doc])}


def exam(year, total, done, **kw):
    base = f"국민건강보험공단 {year}년도 사업장 일반건강검진 대상자명단"
    if total is not None:
        base += f" 총검진대상자 {total}명"
    if done is not None:
        base += f" 수검완료 {done}명"
    return unit(base, file_id=str(year), **kw)


@pytest.mark.parametrize("pop1,pop2,done1,done2,expected", [
    (10,20,9,5,0), (10,20,9,9,1), (40,40,20,16,1), (40,40,20,15,0),
    (20,10,8,1,1), (20,0,10,0,None),
    (None,40,18,18,1), (None,40,17,18,0), (40,None,24,12,1), (0,0,0,0,None),
    (40,40,None,17,None), (40,40,20,None,None), (40,40,42,5,None),
    (40,40,30,20,1), (10,10,9,0,1), (10,10,8,0,0),
])
def test_general_exam_combines_years(cases, pop1, pop2, done1, done2, expected):
    ai = FakeAI()
    result = grade(cases, 18, [exam(2025,pop1,done1),exam(2026,pop2,done2)], ai)
    assert result["score"] == expected, result
    assert not ai.scores
    if expected is not None:
        assert "2025" in result["reason"] and "2026" in result["reason"]


def test_general_exam_reads_second_year_even_if_first_exceeds_threshold(cases):
    calls = []
    def more():
        calls.append(True)
        return [exam(2026,40,0)]
    result = grade(cases, 18, [exam(2025,10,10)], FakeAI(), _supplement=more)
    assert calls and result["score"] == 0 and "40명" in result["reason"]


def test_roster_general_column_only_and_masked_names_are_not_matched(cases):
    records = []
    for y in (2025,2026):
        a = exam(y,4,None)
        a["text"] += "\n성명 | 일반검진 실시여부 | 위암\n김** | 수검완료 | 미수검\n김** | 수검완료 | 미수검\n김** | 미수검 | 수검완료\n김** | 미수검 | 수검완료"
        records.extend([a, dict(a, kind="image")])
    result = grade(cases, 18, records, FakeAI())
    assert result["score"] == 1 and "총 4건" in result["reason"], result
    assert "김**" not in str(result)


def test_general_exam_does_not_double_count_duplicates_and_requires_public_data(cases):
    one = exam(2025,40,18,file_sha256="same")
    two = exam(2026,40,17,file_sha256="different")
    third = dict(one,file_id="copy")
    assert grade(cases,18,[one,two,third],FakeAI())["score"] == 0
    assert grade(cases,18,[unit("병원 일반건강검진 2026년 대상40명 수검완료40명")],FakeAI())["score"] is None
    assert grade(cases,18,[one,two,unit("공단 미반영 병원 검진결과 20건")],FakeAI())["score"] == 0
    two["text"] += "\n공단 미반영 병원 결과확인 수검완료 1명"
    assert grade(cases,18,[one,two],FakeAI())["score"] == 1


def test_health_counts_on_two_pdf_pages_use_original_worker_and_no_text_call(monkeypatch, tmp_path, cases):
    names = [
        ("전년도 일반건강검진 명단.pdf", ["국민건강보험공단 2025년 일반건강검진 대상자 4명",
                                 "일반검진 실시여부: 수검완료,미수검,수검완료,미수검"]),
        ("올해 일반건강검진 명단.pdf", ["국민건강보험공단 2026년도 일반건강검진 대상자 4명",
                                  "일반검진 실시여부: 수검완료,미수검,수검완료,미수검"]),
        ("특수건강진단 결과표.pdf", [SPECIAL]),
    ]
    model = FakeAI()
    run, calls, results, _ = setup_run(monkeypatch, tmp_path, cases, names, [18], model=model)
    assert run() == "completed"
    assert results[key(18)]["score"] == 1 and "총 4건" in results[key(18)]["reason"]
    assert calls == {0:1,1:1} and model.calls == []


def test_same_year_repeated_annual_totals_and_both_years_in_one_report(cases):
    rows = [unit("국민건강보험공단 2025년 일반건강검진 대상 10명 수검완료 9명\n"
                 "2026년 일반건강검진 대상 20명 수검완료 5명")]
    decision = grade(cases,18,rows,FakeAI())
    assert decision["score"] == 0 and "70.00%" in decision["reason"]


def test_uncertain_exam_column_does_not_lower_a_score(cases):
    rows = [exam(2025,4,1),exam(2026,4,None)]
    rows[1]["text"] += "\n일반검진 실시여부: 수검완료,수검완료,불명,미수검"
    result = grade(cases,18,rows,FakeAI())
    assert result["status"] == "review_required" and result["score"] is None
    rows[0] = exam(2025,4,2)
    assert grade(cases,18,rows,FakeAI())["score"] == 1


@pytest.mark.parametrize("detail,expected", [
    ("공단 미반영 병원 결과확인 수검완료 1명",1),
    ("공단 미반영 병원 결과 미확인 수검완료 1명",0),
    ("공단 미반영 병원 결과확인 암검진 수검완료 1명",0),
    ("병원 결과확인 수검완료 1명",0),
])
def test_general_exam_separate_hospital_evidence(cases, detail, expected):
    supplement = unit("2026년 일반검진 " + detail + "\n검진대상자 5명", file_id="hospital")
    rows = [exam(2025,40,18), exam(2026,40,17), supplement]
    decision = grade(cases,18,rows,FakeAI())
    assert decision["score"] == expected, decision
    assert ("병원 보완 1건" in decision["reason"]) == bool(expected)
    assert (decision["evidence"][-1]["file_id"] == "hospital") == bool(expected)
    assert "2026년 명단 기준 40명" in decision["reason"]


@pytest.mark.parametrize("reverse", [True,False])
@pytest.mark.parametrize("earlier,later", [
    ("기준일 2026-01-05 발급일 2026-12-10","기준일 2026-11-15 발급일 2026-11-15"),
    ("발급일자 2026년 1월 5일", "발급일 2026.11.15"),
    ("2026년 1월 5일 기준", "2026년 11월 15일 기준"),
])
def test_general_exam_uses_newest_roster_in_any_order(cases, reverse, earlier, later):
    prior = exam(2025,10,9)
    prior["text"] += "\n출력일 2026-12-14"
    old = exam(2026,12,2)
    old.update(file_id="old", text=old["text"] + "\n" + earlier)
    latest = exam(2026,20,8)
    latest["text"] += "\n" + later + "\n개별 검진일 2026-12-12"
    rows = [prior,old,latest]
    result = grade(cases,18,rows[::-1] if reverse else rows,FakeAI())
    assert result["score"] == 0 and "85.00%" in result["reason"], result
    assert "2026-11-15" in result["reason"] and "총 17건" in result["reason"]
    assert all(r["file_id"] != "old" for r in result["evidence"])


def test_general_exam_caps_display_but_preserves_completion_count(cases):
    result = grade(cases,18,[exam(2025,30,15),exam(2026,20,13)],FakeAI())
    assert result["score"] == 1 and "100.00%" in result["reason"]
    assert "총 28건" in result["reason"] and "상한 적용" in result["reason"]


def test_current_roster_rows_take_priority_over_old_explicit_total(cases):
    current = exam(2026,None,None)
    current["text"] += "\n일반검진 실시여부: 수검완료,수검완료,미수검,미수검"
    result = grade(cases,18,[exam(2025,10,2),current],FakeAI())
    assert result["score"] == 1 and "2026년 명단 기준 4명" in result["reason"], result


def test_general_exam_conflicting_counts_on_same_day_require_review(cases):
    a, b = exam(2026,10,7), exam(2026,20,7)
    b["file_id"] = "same-day"
    for record in (a,b):
        record["text"] += "\n기준일 2026-11-15"
    assert grade(cases,18,[a,b,exam(2025,10,4)],FakeAI())["score"] is None


def test_general_exam_uses_native_heading_and_visual_column_only(cases):
    current = exam(2026,4,None)
    current["text"] += "\n일반검진 암검진\n미수검 수검완료\n미수검 수검완료"
    marks = dict(current, kind="image", text="일반검진 실시여부: 수검완료,미수검,수검완료,미수검")
    rows = [exam(2025,4,2), current]
    assert grade(cases,18,rows,FakeAI())["score"] is None
    assert grade(cases,18,rows + [marks],FakeAI())["score"] == 1
    marks["text"] = "일반검진 실시여부: 미수검,미수검,미수검,미수검"
    assert grade(cases,18,rows + [marks],FakeAI())["score"] == 0


@pytest.mark.parametrize("values", ["수검완료, 대상아님", "\n1. 수검완료\n2. 대상아님"])
def test_general_reading_survives_flattened_mixed_pdf(cases, values):
    native = unit("국민건강보험공단 2026년 일반검진 실시여부 | 암검진\n1 대상 수검완료 미수검\n2 대상아님 미수검")
    visual = dict(native, kind="image", text="일반검진 실시여부: " + values)
    r = grade(cases, 18, [native, visual], FakeAI())
    assert r["score"] == 1 and "기준 1명" in r["reason"] and "대상아님 1명 제외" in r["reason"]


def test_markdown_border_does_not_shift_general_column(cases):
    row = unit("국민건강보험공단 2026년 일반검진\n성명 | 일반검진 실시여부 | 위암\n| 가** | 수검완료 | 미수검 |")
    assert grade(cases, 18, [row], FakeAI())["score"] == 1


def test_general_list_does_not_count_adjacent_exam():
    from contract_evaluation_ai.general_exam import _status_list
    assert not _status_list("일반검진 실시여부 | 위암\n미수검 | 수검완료")
    assert not _status_list("일반검진 실시여부: 수검완료 10명")


def test_rev4_p26_nhis_roster_year_and_only_the_general_column(cases):
    # Guide p.26. Deliberately change oral exam values, which must have no effect.
    content = """받은일자 2022.12.29 출력일자 2023.09.13
2022년도 사업장 건강검진 대상자명단(일반/암 검진)
건강검진 대상인원 | 총검진대상자 | 5명 | 사무직 | 1명 | 비사무직 | 2명
연번|부서명|증번호|가입자명|주민등록번호|근무구분|일반검진 실시여부|구강검진 실시여부|위암|대장암|유방암|자궁경부암
1|||||비사무직|수검완료|미수검|대상아님|대상아님|대상아님|대상아님
2||||||수검완료|미수검|대상아님|대상아님|대상아님|대상아님
3|||||사무직|대상아님|수검완료|대상아님|본인부담없음2|대상아님|대상아님
4||||||대상아님|수검완료|대상아님|본인부담없음2|대상아님|대상아님
5|||||비사무직|수검완료|미수검|수검완료|대상아님|대상아님|대상아님"""
    cfg, sheet = cases
    result = evaluate_item(sheet[key(18)], [unit(content)], FakeAI(), cfg, 16000, False,
                           metadata={"assessment_date": "2023-09-14"})
    assert result["score"] == 1 and "대상아님 2명 제외" in result["reason"], result
    assert "기준 3명" in result["reason"] and "2022년 3건" in result["reason"]


def test_p26_flattened_oral_column_needs_separate_general_reading(cases):
    text = "2026년도 사업장 건강검진 대상자명단\n일반검진 실시여부 구강검진 실시여부\n1 미수검 수검완료"
    row = unit(text)
    assert grade(cases, 18, [row], FakeAI())["score"] is None
    image = dict(row, kind="image", text="검진연도 2026\n일반검진\n실시여부: 수검완료, 대상아님")
    assert grade(cases, 18, [row, image], FakeAI())["score"] == 1


def test_rev4_p27_special_exam_table_not_total_headcount(cases):
    text = """특수 건강진단 결과표
총근로자수 | 계 | 12 | 남 | 10 | 여 | 2
실시 기간 | 2022-06-13 ~ 2022-06-13
대상 근로자 | 2
건강진단을 받은 근로자 | 계 | 2
검진기관명 | 시험의료원"""
    model = FakeAI()
    assert grade(cases, 19, [unit(text)], model)["score"] == 1 and not model.calls
    assert grade(cases, 19, [unit(text.replace("계 | 2", "계 | 0"))], model)["score"] == 0
    table = text.split("대상 근로자")[0] + """구분 | 대상 근로자 | 건강진단을 받은 근로자 | 질병 유소견자
계 | 남 | 여 | 계 | 남 | 여
계 | 실인원 | 2 | 2 | | 2 | 2 | |
검진기관명 | 시험의료원"""
    direct = FakeAI()
    assert grade(cases, 19, [unit(table)], direct)["score"] == 1 and not direct.calls
    assert grade(cases, 19, [unit(table.replace("| | 2 |", "| | 0 |"))], model)["score"] == 0


def test_rev4_p31_annual_overall_comparisons_not_multiyear_or_ytd(cases):
    text = """사업장 산업재해율 조회 결과
① 사고사망만인율
기간 | 기업 | 동종동규모 평균
2020년01월~2022년12월(3년 평균) | 1.00 | 0.17
2022년01월~2022년12월 | 0.00 | 0.14
② 재해율
기간 | 전체 | 사고 | 질병
기업 | 동종동규모 평균 | 기업 | 동종동규모 평균 | 기업 | 동종동규모 평균
2020년01월~2022년12월(3년 평균) | 1.00 | 0.63 | 0.00 | 0.58 | 0.00 | 0.06
2020년01월~2020년12월 | 0.00 | 0.65 | 0.00 | 0.60 | 0.00 | 0.06
2021년01월~2021년12월 | 0.00 | 0.63 | 0.00 | 0.57 | 0.00 | 0.06
2022년01월~2022년12월 | 0.00 | 0.61 | 0.00 | 0.56 | 0.00 | 0.05
2023년01월~2023년06월 | 2.00 | 0.30 | 0.00 | 0.28 | 0.00 | 0.02"""
    cfg, sheet = cases
    model = FakeAI()
    result = evaluate_item(sheet[key(23)], [unit(text)], model, cfg, 16000, False,
                           metadata={"assessment_date":"2023-09-14"})
    assert result["score"] == 0 and not model.calls, result


def test_structured_exam_column_precedes_incomplete_visual(cases):
    native = unit("건강보험공단 2026년\n성명|일반검진 실시여부|위암\n가**|수검완료|미수검\n나**|미수검|수검완료")
    visual = dict(native, kind="image", text="일반검진 실시여부: 수검완료")
    r = grade(cases, 18, [native, visual], FakeAI())
    assert r["score"] == 0 and "기준 2명" in r["reason"] and "잠정" not in r["reason"]


def test_job_prompt_sections_are_isolated(tmp_path):
    from contract_evaluation_ai.clients import InternalContractLlmClient
    from contract_evaluation_ai.key_fields import prompt_section, focus, image_instructions
    template = _snapshot_settings(ConfigParser())["classification_prompt"]
    sections = image_instructions(template)
    assert all(sections.values()) and len(set(sections.values())) == 2
    assert prompt_section(template, "EHS-13") in focus("EHS-13", template)
    assert prompt_section(template, "EHS-13") not in focus("EHS-15", template)
    assert prompt_section(template, "met") and prompt_section(template, "training_sample")
    assert not prompt_section(template, "EHS-99")
    client = object.__new__(InternalContractLlmClient)
    client.image_instructions = sections
    observed = []
    def respond(system, *args):
        observed.append(system)
        return dict(text="sample", unreadable=False)
    client._invoke_json = respond
    image = tmp_path / "sample.png"
    image.write_bytes(b"mock")
    for source in sections:
        client.analyze(image, image.name, "image/png", {"source":source})
    assert observed[0] == sections["image"]
    assert observed[1].startswith(sections["declaration_recheck"]) and "DS 계약" in observed[1]
