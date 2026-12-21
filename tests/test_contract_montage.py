"""Exercise page selection with actual raster PDFs and a local stand-in gateway."""
from configparser import ConfigParser
from io import BytesIO
from pathlib import Path
import json

import pytest
from PIL import Image

from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
from contract_evaluation_ai.clients import InternalContractLlmClient
from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
from contract_evaluation_ai.risk_score import deduction_lines
from contract_evaluation_ai.run_store import RunOwnershipLost


class Vision:
    mode = "internal"

    def __init__(self, reply=None):
        self.groups = []
        self.originals = []
        self.reply = reply

    def select_pages(self, jpeg, grid, count, focus, reserve):
        reserve()
        with Image.open(BytesIO(jpeg)) as im:
            self.groups.append((grid, count, im.size))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if self.reply is not None else dict(keep=[1,count],skip=list(range(2,count)))

    def analyze(self, path, name, mime, context):
        context["_before_attempt"]()
        self.originals.append(context["location"])
        return dict(markdown="판독 " + context["location"], status="ok")


def scan(path, n, api, mode="auto", **options):
    if not path.exists():
        pages = [Image.new("RGB",(90,120),(i*2,i*3%255,80)) for i in range(n)]
        pages[0].save(path,"PDF",save_all=True,append_images=pages[1:])
    config = ConfigParser()
    config["CONTRACT_TEXT_EXTRACTOR"] = dict(image_montage_mode=mode,image_parallelism="8", **options)
    reader = HybridDocumentTextExtractor(config, api)
    reader.item_first = True
    doc = prepare_document(reader,dict(id=1,file_path=str(path),file_name=path.name),"e",{},lambda _:None)
    return reader.run_image_calls, doc, list(evidence_records([doc]))


@pytest.mark.parametrize("title,grid", [
    ("위험성평가표",(3,3)),("비상대응훈련",(3,3)),("신규입사자 교육",(2,2)),
    ("관리감독자 현장점검일지",(2,2)), ("특별안전보건교육",(2,2)), ("정기교육",(2,2))])
def test_named_files_pick_originals_and_off_recovers_the_rest(tmp_path,title,grid):
    n=grid[0]*grid[1]
    path=tmp_path/(title+".pdf")
    v=Vision()
    calls,doc,rows=scan(path,n,v)
    assert v.groups == [(grid,n,(1920,1920))]
    assert calls == 3 and doc["sampled"] and doc["montage"]["skipped"] == n-2
    assert [r["location"] for r in rows] == ["1쪽",f"{n}쪽"]
    assert all(r["preview"] and r["kind"]=="image" for r in rows)
    assert not Path(doc["extracted_text_path"]).with_name("complete.json").exists()
    calls,doc,rows=scan(path,n,Vision(),"off")
    assert not doc["sampled"] and len(rows)==n and calls==n-2
    calls,doc,rows=scan(path,n,Vision())
    assert calls == 0 and doc["reused"] and len(rows)==n


@pytest.mark.parametrize("reply", [
    TimeoutError(), {}, dict(keep=[],skip=[1,2,3,4]), dict(keep=[1],skip=[2,3]),
    dict(keep=[1,2],skip=[2,3,4]), dict(keep=[True],skip=[2,3,4]),
    dict(keep=[9],skip=[2,3,4])])
def test_invalid_selection_falls_back_without_dropping_pages(tmp_path,reply):
    calls,doc,rows=scan(tmp_path/"신규채용자교육.pdf",4,Vision(reply))
    assert calls==5 and len(rows)==4 and not doc["sampled"] and doc["montage"]["fallback"]==1


def test_3x2_remainder_and_global_page_numbers(tmp_path):
    calls,doc,rows=scan(tmp_path/"위험성평가.pdf",14,Vision(),risk_grid="3x2")
    assert [r["location"] for r in rows]==[f"{n}쪽" for n in [1,6,7,12,13,14]]
    assert doc["montage"]==dict(grid="3x2",batches=2,pages=12,skipped=8,fallback=0)
    assert calls==8


@pytest.mark.parametrize("name",["일반건강검진","ISO45001","법적대상여부확인서","첨부01","신규교육 합본"])
def test_non_targets_remain_original(tmp_path,name):
    v=Vision()
    calls,doc,rows=scan(tmp_path/(name+".pdf"),6,v)
    assert not v.groups and len(rows)==6 and calls==6


def test_one_image_gateway_and_cancellation(tmp_path):
    client=object.__new__(InternalContractLlmClient)
    def fake(system,content,reserve):
        assert len(content)==2 and content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        return json.dumps({"keep":[1,2],"skip":[3,4]})
    client._invoke_text=fake
    assert client.select_pages(b"fake",(2,2),4,"test",lambda:None)["keep"]==[1,2]
    with pytest.raises(RunOwnershipLost):
        scan(tmp_path/"신규교육.pdf",4,Vision(RunOwnershipLost()))


def test_current_and_legacy_risk_records_are_compact():
    assert deduction_lines(["R1 교육 −5점 · 관리감독자 수료증만 제출","R2 규정 · 적합",
                            "R3 조사 · 감점 미적용 · 확인 필요","R4 참여 · N/A · 비대상",
                            "R5 위험요인 · 5/10점 — 레이저 작업 누락 (평가표.pdf 3쪽)",
                            "R6 대책 · 10/10점 — 적합"]) == [
                                "교육 · 관리감독자 수료증만 제출","위험요인 · 레이저 작업 누락"]
