"""Contract scoring with synthetic workbooks and deterministic AI replies."""
from decimal import Decimal
import json

import pytest

from contract_evaluation_ai.quick_checks import training_cues
from test_contract_item_first import cases, grade, unit, FakeAI
from test_contract_aggregation import Model, row, sheet, risk_records, grade as risk_grade


class Attendance(FakeAI):
    def __init__(self, score=3, linked=False):
        super().__init__()
        self.score, self.linked = score, linked

    def read_facts(self, prompt, payload):
        assert "분할교육" in prompt
        assert "사번" not in prompt and "employee_id" not in prompt
        assert len((prompt + payload).encode()) <= 16000
        if "same_trainee" in prompt:
            return dict(same_trainee=[], training_set=[r["id"] for r in json.loads(payload)] if self.linked else [])
        facts = super().read_facts(prompt, payload)["facts"]
        for fact in facts:
            quote = fact["quote"]
            fact["met"] = [2 if "시험지" in quote else 3 if "교안" in quote else 1]
        return dict(facts=facts)

    def score_item(self, *args):
        pytest.fail("Python must calculate training points")


def lesson(day, hours=4, who="성명: 가나연", **kw):
    return unit(f"신규채용교육 안전교육일지 {who} 2026-09-{day} {hours}시간 이수", day, **kw)


EXTRAS = [unit("실제 시험지 채점 95점", 41), unit("현장 맞춤 교안 제작", 42)]


@pytest.mark.parametrize("hours", [[4, 4], [2]*4])
@pytest.mark.parametrize("bonus", [0, 1, 2])
def test_split_across_files_with_repeated_scan(cases, hours, bonus):
    rows = [lesson(21+i, h, file_id=str(i+1)) for i, h in enumerate(hours)]
    rows.insert(1, dict(rows[0], kind="image", file_id="99"))
    model = Attendance()
    r = grade(cases, 13, rows + EXTRAS[:bonus], model)
    assert r["score"] == 1+bonus and not model.scores
    assert "가나연" not in r["reason"]
    if bonus == 2:
        assert "= 8시간" in r["reason"]
    else:
        expected = "채점한 시험지·현장 맞춤 교안" if not bonus else "현장 맞춤 교안"
        assert r["reason"] == expected + " 미확인"
    assert len(r["evidence"]) == len(hours)+bonus


def test_similar_name_without_cohort_or_sequence(cases):
    r = grade(cases, 13, [lesson(21), lesson(26, who="성명: 가나다")] + EXTRAS, Attendance(0))
    assert r["score"] == 3 and "유사 성명" not in r["reason"] and "8시간" in r["reason"]


@pytest.mark.parametrize("second,expected", [
    ("김민정", 3),    # one changed syllable needs no model confirmation
    ("김민청", 3),    # one initial consonant changed in each given-name syllable
    ("김동수", 0),
    ("최정현", 0),
])
def test_model_links_only_close_original_names(cases, second, expected):
    class CompareNames(Attendance):
        def read_facts(self, prompt, payload):
            if "same_trainee" in prompt:
                return dict(same_trainee=[r["id"] for r in json.loads(payload)], training_set=[])
            return super().read_facts(prompt, payload)

    rows = [lesson(21, who="성명: 김빈정"), lesson(22, who="성명: " + second)]
    r = grade(cases, 13, rows + EXTRAS, CompareNames(0))
    assert r["score"] == expected
    if expected:
        assert "유사 성명" not in r["reason"] and "8시간" in r["reason"]


def test_no_two_syllable_merge_from_spelling_alone(cases):
    rows = [lesson(21, who="성명: 김빈정"), lesson(22, who="성명: 김민청")]
    assert grade(cases, 13, rows + EXTRAS, Attendance(3))["score"] == 0


def test_name_alone_links_across_partial_class_labels(cases):
    rows = [lesson(21, who="A반 성명: 김민정"), lesson(22, who="성명: 김민정")]
    r = grade(cases, 13, rows + EXTRAS, Attendance(0))
    assert r["score"] == 3 and "8시간" in r["reason"]


def test_unknown_completion_is_not_a_failure(cases):
    r = grade(cases, 13, [unit("신규교육 미이수 여부 확인 불가")], Attendance(0))
    assert r["score"] is None


def test_iso_typo_does_not_replace_expiry_check(cases):
    class HolderMismatch(FakeAI):
        def score_item(self, item, meta, rows, prompt):
            return dict(super().score_item(item, meta, rows, prompt), reason="인증조직 상호 불일치")
    model = HolderMismatch()
    cert = "안전보건경영시스템 인증서 ISO45001 인증조직 가상기업(주) "
    r = grade(cases, 1, [unit(cert + "유효기간 2028-10-28")], model)
    assert r["score"] == 5 and not model.calls
    r = grade(cases, 1, [unit(cert + "만료일 판독 불가")], model)
    assert r["score"] is None and "만료일" in r["reason"] and "상호" not in r["reason"]


@pytest.mark.parametrize("rows", [
    [lesson(21), lesson(21)],
    [lesson(21), lesson(22, who="성명: 나다라")],
    [lesson(21), lesson(22, who="성명: 가나다"), lesson(23, who="성명: 가나호")],
    [lesson(21), lesson(21, who="성명: 가나다")],
    [lesson(21), dict(lesson(22, who="성명: 가나다"), location="21쪽")],
    [lesson(21, who="A반"), lesson(22, who="B반")],
    [lesson(21, who="김**"), lesson(22, who="김**")],
    [lesson(21), dict(lesson(22), text="정기교육 교육일지 성명: 가나연 2026-09-22 4시간 이수")],
    [lesson(21), lesson(22, reference_only=True)],
    [lesson(21), dict(lesson(22), text=lesson(22)["text"].replace("2026-09-22","2027-09-22"))],
])
@pytest.mark.parametrize("model_score", [0, 3])
def test_unlinked_sessions_do_not_establish_sufficient_hours(cases, rows, model_score):
    r = grade(cases, 13, rows + EXTRAS, Attendance(model_score))
    assert r["score"] == 0 and r["status"] == "scored", r


def test_missing_name_use_roster_or_independent_completed_sample(cases):
    a, b = lesson(21, who="교육 참석 명단"), lesson(22, who="교육 참석 명단")
    r = grade(cases, 13, [a,b], Attendance(1, linked=True))
    assert r["score"] == 1 and r["reason"] == "채점한 시험지·현장 맞춤 교안 미확인"
    assert len(r["evidence"]) == 2
    rows = [lesson(21), lesson(22, who="성명: 나다라"), lesson(24, 8, who="성명: 다다호")]
    r = grade(cases, 13, rows + EXTRAS, Attendance(0))
    assert r["score"] == 3 and "8시간" in r["reason"] and "연결 불명" not in r["reason"]


def test_session_and_cohort_without_name(cases):
    rows = [lesson(21, who=f"A반 {s}회차") for s in [1,2]]
    r = grade(cases, 13, rows + EXTRAS, Attendance())
    assert r["score"] == 3 and "8시간" in r["reason"]
    assert "attendance" not in training_cues(lesson(21)["text"])
    assert "attendance" in training_cues(lesson(21,8)["text"])


def test_zero_if_only_four_hours_after_all_files(cases):
    short = unit("신규채용교육 성명: 가나연 2026년 최종 이수시간 4시간")
    assert grade(cases,13,[short],Attendance(0))["score"] == 0
    assert grade(cases,13,[lesson(21)],Attendance(0))["score"] == 0


@pytest.mark.parametrize("hours,count", [(4, 2), (2, 4)])
def test_p20_multi_day_log_with_printed_course_options(cases, hours, count):
    record = ("안전보건교육일지 교육구분 ☑ 신규채용교육 □ 정기교육 □ 특별교육\n"
              "교육내용: 설비 방호장치 확인 및 비상정지\n성명: 가나연\n" +
              "\n".join(f"2026-09-{21+i} 교육시간 ({hours}시간) 참석서명" for i in range(count))
              + "\n미이수자 0명")
    result = grade(cases, 13, [unit(record)] + EXTRAS, Attendance())
    assert result["score"] == 3 and "8시간" in result["reason"]


def test_unrelated_training_fragment_does_not_cancel_dated_hire_session(cases):
    other = unit("정기교육 교육일지 성명: 가나연 2026-09-22 4시간 이수", 2)
    assert grade(cases, 13, [lesson(21, 8), other] + EXTRAS, Attendance())["score"] == 3


def test_hours_from_separate_people_in_one_quote_do_not_add_up(cases):
    row = unit("신규교육 교육일지\n성명: 가나연 2026-09-21 4시간 참석\n성명: 다라미 2026-09-22 4시간 참석")
    assert grade(cases, 13, [row] + EXTRAS, Attendance())["score"] == 0


class Deductions(Model):
    def __init__(self, changes):
        super().__init__()
        self.changes = changes

    def read_facts(self, prompt, payload):
        reply = super().read_facts(prompt, payload)
        change = self.changes.get(prompt.split()[0])
        if change == "timeout":
            raise TimeoutError()
        if change:
            status, reason, quote = change
            reply.update(grade=status, reason=reason, deduction_quote=quote)
        return reply


def test_deduct_only_confirmed_and_compact_reason(sheet):
    model = Deductions({"R2": "timeout", "R3": ("review", "판단 보류"*100, ""),
                        "R4": ("partial", "일부 공정 미참여", "공정 2 미참여"),
                        "R7": ("fail", "원문에 없는 감점", "존재하지 않는 문구"),
                        "R9": ("fail", "전파 미실시", "전파 미실시")})
    rows = risk_records() + [row(3,"공정 2 미참여, 전파 미실시")]
    r = risk_grade(sheet, 9, model, rows)
    assert r["score"] == Decimal("13.125") and r["status"] == "scored"
    assert "총 감점 12.5점" in r["reason"] and "전파 미실시" in r["reason"]
    assert "R4" in r["reason"] and "R7" not in r["reason"] and len(r["reason"]) < 180
    assert all(key in r["missing_requirements"][0] for key in ("R3", "R7"))
    assert "AI 판독 오류 · R2" in r["missing_requirements"][1]
    assert any("R9 감점 근거" in f["condition"] for f in r["evidence"])


def test_no_full_marks_when_all_evaluations_fail(sheet):
    model = Deductions({f"R{i}": "timeout" for i in range(1,11)})
    r = risk_grade(sheet, 9, model, risk_records())
    assert r["score"] is None and r["status"] == "review_required"
