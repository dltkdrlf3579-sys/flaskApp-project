"""Extraction cues only. Eligibility, points and fixed NA come from the active manual."""
import re
from .guide import DOCUMENTS
from .certificates import period


FIELDS = {
    "EHS-01": "제출 인증서의 ISO45001 또는 KOSHA-MS, 유효기간 시작일과 만료일 (발급일 제외). 상호 오독으로 보류하지 않는다",
    "EHS-02": "생명·작업환경 우선, 위험 통제 자원 지원, 협력사 준수 방침의 의미가 담긴 문장",
    "EHS-03": "목표·측정 지표, 법규, 인력·물자, 위험성평가·TBM·예산·경영검토 계획",
    "EHS-04": "최근 2개 반기별 대표이사·경영책임자 결재·서명 유무, 항목별 실적과 단순 Y/N 구분",
    "EHS-05": "업체명, 안전보건 조직도와 역할 배치",
    "EHS-06": "안전보건관리책임자 선임증과 교육수료증 각각의 직책·성명·과정",
    "EHS-07": "관리감독자 선임증과 교육수료증 각각의 직책·성명·과정",
    "EHS-08": "안전·보건관리자 및 담당자별 선임·위탁과 교육 수료, 직책·성명",
    "EHS-09": "공정, 교육·규정, 사전조사, 참여 서명, 위험유형·대책, 현장사진, 점검결과, 전파·보존, 하도 검토",
    "EHS-10": "조직도상 책임자와 점검일지 작성자·직책, 점검일·결과",
    "EHS-11": "관리감독자 직책, 현장점검 날짜·기록",
    "EHS-13": "신규 채용 여부, 대상·이수 기록, 작성 답안과 채점 흔적, 작업 현장 맞춤 교안",
    "EHS-14": "정기교육 기간별 대상·참석 인원, 교육일과 시간",
    "EHS-15": "특별교육 대상 작업과 호수별 이수자·시간, 작성 답안과 채점 흔적, 현장 맞춤 교안",
    "EHS-16": "계약 유형, 재위탁 여부, 선정 명단, 역량평가 실적·양식",
    "EHS-17": "계약 유형, 하도 운영, 협의체 회의록과 합동점검 각각의 실적",
    "EHS-18": "올해와 전년도 각각의 공단 일반검진 대상 인원·수검완료 인원·기간, 공단 미반영 보완 근거",
    "EHS-19": "병원 발급 특수·배치 전 건강진단 결과표의 실제 실시 사실. 개인 진단값은 제외",
    "EHS-20": "사고 유형, 시나리오, 훈련일·범위, 연락체계, 역할·절차·후속조치",
    "EHS-21": "비상연락망 구성, 역할·연락처 유무, 실제 오류 근거",
    "EHS-23": "연도별 업체 재해율 및 동종업종 평균, 사망재해 여부",
}


def prompt_section(template, name):
    """Read one named section of the classification prompt saved with this job."""
    section = template.partition("### " + name + "\n")[2]
    return section.partition("\n##")[0].strip()


def image_instructions(template):
    return {name: prompt_section(template, name) for name in ("image", "declaration_recheck")}


def focus(item_id, template=""):
    fields = FIELDS.get(item_id)
    if not fields:
        return ""
    note = "\n준비 가이드 " + DOCUMENTS[int(item_id[-2:])][0] + "."
    note += "\n우선 확인할 값: " + fields + ". 동일 요건은 여러 쪽의 원문에서 합쳐 확인한다."
    if item_id == "EHS-02":
        note += " 세 가지 의미가 있으면 문구가 달라도 인정한다."
    extra = prompt_section(template, item_id)
    if extra:
        note += " " + extra
    if item_id in {"EHS-04", "EHS-09", "EHS-14", "EHS-15", "EHS-18", "EHS-20", "EHS-23"}:
        note += " 요구되는 기간·인원·범위는 모두 대조한다. 일부 사례만으로 전체 충족을 추정하지 않는다."
    if item_id in {"EHS-06", "EHS-07", "EHS-08"}:
        note += (" 직책이 맞는 두 서류에서 이름만 흐리면 동일인으로 본다. 이름을 추정하지 않는다."
                 " 명확히 다른 사람·직책은 합치지 않는다.")
    return note


def incidental_blur(text, reason):
    """Discard only peripheral warnings. Never supply an unreadable value."""
    if not text or not isinstance(reason, str):
        return False
    details = "".join(reason.split())
    body = "".join(text.split())
    if (re.search(r"업체명|상호|인증조직|회사명", details) and
            not re.search(r"유효|만료|날짜|일자|기간|규격", details) and period(text)):
        return True
    if re.search(r"만료|유효|기간|날짜|일자|업체|회사|규격|인증명|직책|직위|과정|시간|대상|"
                 r"서명|실적|점검|인원|수검|재해율|교육일|선임일|호수|이수여부|수료여부|체크|선택", details):
        return False
    if re.search(r"성명|이름", details):
        return bool(re.search(r"선임|지정서|수료|이수", body) and
                    re.search(r"안전보건관리책임자|관리감독자|안전관리자|보건관리자|안전보건관리담당자", body))
    return bool(re.search(r"직인|도장|연번|일련번호|문서번호|발급번호|로고|워터마크|장식|테두리|페이지번호", details))
