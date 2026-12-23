"""A mixed submission may support several items without a run-wide rescan."""
import json
from unittest.mock import Mock

import pytest
from requests.exceptions import ReadTimeout

from contract_evaluation_ai import pipeline, routing
from contract_evaluation_ai.guide import filename_ids, guide_ids
from contract_evaluation_ai.item_plan import image_profile
from contract_evaluation_ai.run_store import RunOwnershipLost
from test_contract_item_first import cases, key, setup_run
from test_contract_montage import Vision, scan
from test_contract_retry import gateway
from test_contract_worksheet import Facts


CONTACT = "비상연락망 안전담당 000-1111-2222"
DRILL = "비상대피훈련 결과 시나리오, 연간 실시, 연락체계 및 담당자, 절차와 사후 조치"


class Reader(Facts):
    def __init__(self, reply=None):
        super().__init__({CONTACT: [1], DRILL: [1, 2, 3, 4, 5, 6]})
        self.requests = []
        self.checks = []
        self.reply = reply

    def read_facts(self, prompt, payload):
        self.requests.append((prompt, json.loads(payload)))
        return super().read_facts(prompt, payload)

    def recheck_filenames(self, prompt, payload):
        self.checks.append(json.loads(payload))
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        return {"routes": [dict(source=r["source"], items=r["candidates"]) for r in json.loads(payload)]}


@pytest.mark.parametrize("name", ["비상훈련_연락망.pdf", "11 비상대응시나리오 비상훈련 연락망.pdf",
                                  "연락망 + 화재 훈련.pdf", "비상훈련_비상연락망.pdf",
                                  "비상훈련_기관별 연락처.pdf", "비상훈련 연 락.pdf"])
def test_shared_file_is_not_a_filename_llm_task(name):
    assert filename_ids(name) == {key(20), key(21)}
    assert image_profile(name)[0] == key(21)
    assert filename_ids("비상훈련.pdf") == {key(20)}
    assert key(21) not in guide_ids("정기교육 참석자 연락처")


@pytest.mark.parametrize("name", ["연락.pdf", "현장연락처.pdf", "정기교육_연락처.pdf", "훈련_연 락.pdf"])
def test_contact_filename_opens_directly_without_classifier(monkeypatch, tmp_path, cases, name):
    cases[0]["routing_prompt"] = "test"
    ai = Reader(ReadTimeout())
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases,
        [(name, [CONTACT]), ("산업재해율.pdf", ["기업"])], [21], model=ai)
    run()
    assert calls == {0: 1} and not ai.checks
    assert saved[key(21)]["score"] == 1


@pytest.mark.parametrize("selected", [[20, 21], [21]])
def test_shared_drill_and_contacts_one_file_and_relevant_pages_only(monkeypatch, tmp_path, cases, selected):
    cases[0]["routing_prompt"] = "test"
    ai = Reader()
    names = [("비상훈련_연락망.pdf", ["훈련 사진"] * 30 + [DRILL, CONTACT])]
    names += [(f"정기교육{i}.pdf", ["정기교육일지"]) for i in range(34)]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, selected, model=ai)
    pipeline.load_run_inputs(None)[1][0]["previous_routes"] = {
        "unit_candidates": {key(20): 32}, "unclassified_units": 0}
    assert run() == "completed"
    assert calls == {0: 1} and not ai.checks
    assert saved[key(21)]["score"] == 1
    assert saved[key(21)]["evidence"][0]["location"] == "32쪽"
    if 20 in selected:
        assert saved[key(20)]["score"] == 3
    contacts = [row["text"] for prompt, rows in ai.requests if "11-3 비상연락망" in prompt for row in rows]
    assert contacts == [CONTACT]


def test_extension_list_without_heading_is_relevant(monkeypatch, tmp_path, cases):
    text = "안전담당 내선 1234, 방재센터 내선 5678"
    ai = Reader()
    ai.tags[text] = [1]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases,
        [("비상훈련_연락.pdf", ["대피 훈련 사진", text, "경보 발령"])], [21], model=ai)
    run()
    assert calls == {0: 1} and not ai.checks
    assert saved[key(21)]["score"] == 1
    assert [r["location"] for r in saved[key(21)]["evidence"]] == ["2쪽"]


def test_dedicated_contact_sheet_can_finish_without_opening_drill(monkeypatch, tmp_path, cases):
    names = [("비상훈련_연락망.pdf", [DRILL]), ("비상 연락망.pdf", [CONTACT])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [21], model=Reader())
    run()
    assert calls == {1: 1} and saved[key(21)]["score"] == 1


def test_drill_filename_is_never_proof(monkeypatch, tmp_path, cases):
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases,
        [("비상훈련_연락망.pdf", ["대피 훈련 사진", "경보 발령"])], [21], model=Reader())
    run()
    assert calls == {0: 1}
    assert saved[key(21)]["score"] == 0 and saved[key(21)]["reason"] != "미제출"
    assert not saved[key(21)]["evidence"]


def test_shared_filename_recheck_only_before_absence(monkeypatch, tmp_path, cases):
    cases[0]["routing_prompt"] = "test"
    ai = Reader()
    policy = "안전보건경영방침 근로자 보호, 자원 제공, 협력사 준수"
    ai.tags[policy] = [1, 2, 3]
    names = [("비상훈련_기관별 전화번호.pdf", ["훈련 사진", CONTACT]),
             ("정기교육_방침.pdf", ["정기교육 일지", policy])]
    names += [(f"정기교육{i}.pdf", ["교육"]) for i in range(33)]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, names, [2, 13, 21], model=ai)
    run()
    assert len(ai.checks) == 1
    assert [r["text"] for r in ai.checks[0]] == [name for name, _ in names[:2]]
    assert calls == {0: 1, 1: 1}
    assert saved[key(2)]["score"] == saved[key(21)]["score"] == 1
    assert saved[key(13)]["score"] == 0
    assert sorted(r["text"] for _, rows in ai.requests for r in rows) == sorted([CONTACT, policy])


@pytest.mark.parametrize("reply", [ReadTimeout(), {"routes":[]}, {"routes":[{"source":"0","items":[13]}]}])
def test_bad_recheck_does_not_fan_out(monkeypatch, tmp_path, cases, reply):
    cases[0]["routing_prompt"] = "test"
    ai = Reader(reply)
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases,
        [("비상훈련_담당자 전화번호.pdf", ["훈련 결과"])], [21], model=ai)
    run()
    assert len(ai.checks) == 1 and not calls and not ai.requests
    assert saved[key(21)]["score"] == 0


def test_filename_recovery_has_one_transport_attempt(gateway):
    client, post, sleep = gateway
    post.side_effect = ReadTimeout()
    args = (client, {"1": {"file_name": "비상훈련_담당자 전화번호.pdf"}}, {"1": {key(21)}}, "test", 16000)
    assert routing.recheck_filenames(*args) == {}
    assert post.call_count == 1
    sleep.assert_not_called()
    client.recheck_filenames = Mock(side_effect=RunOwnershipLost())
    with pytest.raises(RunOwnershipLost):
        routing.recheck_filenames(*args)


def test_combined_emergency_scan_keeps_montage_and_contact_focus(tmp_path):
    model = Vision()
    model.select_pages = Mock(wraps=model.select_pages)
    calls, doc, rows = scan(tmp_path / "비상훈련_연락망.pdf", 9, model)
    assert calls == 3 and doc["montage"]["skipped"] == 7
    assert "연락망" in model.select_pages.call_args.args[3]
    assert len(rows) == 2
