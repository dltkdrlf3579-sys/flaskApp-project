"""Rev4 preparation guide -> Rev2.5 worksheet. A route is never proof of compliance."""
import re
import unicodedata


# Guide section numbers and worksheet row numbers are different. Never use a bare
# numeric prefix as identity: suppliers renumber submissions and combine PDFs.
SEPARATE = {"EHS-12", "EHS-22", "EHS-24", "EHS-25"}
DOCUMENTS = {
    1: ("2 인증서", r"iso45001|koshams|안전보건경영(?:시스템|체제)인증"),
    2: ("3-1 경영방침", r"(?:안전보건|환경안전|안전환경|ehs)(?:경영)?방침|안전보건경영정책"),
    3: ("3-2 경영계획서", r"(?:안전보건|환경안전|ehs)(?:경영|이행|활동|추진|경영이행)?(?:계획|목표)|목표및추진계획"),
    4: ("4 최근 두 반기 의무이행 점검표와 결재본", r"(?:경영책임자|안전보건|중대재해).{0,18}의무이행|중대재해처벌법.{0,12}점검|의무이행(?:여부|점검|확인)"),
    5: ("5-1 최신 환경안전 조직도", r"조직도|환경안전조직|안전보건(?:관리)?조직"),
    6: ("5-2 안전보건관리책임자 선임증·교육수료증", r"안전보건(?:총괄)?관리책임자|안전보건총괄책임자"),
    7: ("5-3 관리감독자 선임증·교육수료증", r"관리감독자"),
    8: ("5-4 안전·보건관리자 또는 담당자 선임·수료·위탁 자료", r"안전관리자|보건관리자|안전보건관리담당자|(?:안전|보건)관리(?:위탁|대행)"),
    9: ("6 위험성평가 실시규정·교육·사전조사·평가서·개선사진·점검·전파·하도 검토", r"위험성평가|유해위험요인|감소대책|고위험(?:항목|작업)|위험요인.{0,8}(?:개선|조치)|안전정보조사서|ssra|kras"),
    10: ("7-1 책임자 현장점검일지와 조직도·선임·위임 자료", r"위임장|대리점검|위임범위|대리서명"),
    11: ("7-2 관리감독자 현장점검일지", r"관리감독자.{0,8}(?:점검|순회|순시)"),
    13: ("8-1 채용·작업변경 교육일지, 서명지, 시험지, 교안", r"(?:신규|신입|채용|작업내용변경|작업변경|입사자).{0,12}(?:교육|교안|시험|이수|채용자|입사자)"),
    14: ("8-2 정기교육계획과 기간별 교육대장·서명지", r"정기(?:안전보건|안전|보건|근로자)?교육|안전보건정기교육|연간교육계획"),
    15: ("8-3 특별교육 대상작업 조사표 및 호수별 일지·서명지·시험지·교안", r"특별(?:안전보건|안전|보건)?교육|특별교육대상작업"),
    16: ("9-1·9-2 하도사 목록 및 선정·평가 이력", r"하도(?:급)?(?:사|업체|인).{0,10}(?:목록|리스트|평가|명단|선정)|적격수급|수급인선정|협력사선정"),
    17: ("9-3 도급협의체 회의록·합동점검", r"협의체|합동(?:안전보건|안전)?점검"),
    18: ("10-1 올해·전년도 공단 일반검진 대상·수검 현황", r"일반(?:건강)?(?:검진|진단)|건강검진대상|건강검진명단|건강보험공단|일반암검진|공단미반영|수검률"),
    19: ("10-2 병원 특수·배치 전후 건강진단 결과표와 총인원", r"특수(?:건강)?(?:검진|진단)|배치(?:전|후).{0,10}(?:검진|진단)"),
    20: ("11-1·11-2 비상 시나리오와 대피훈련 결과·서명지", r"비상(?:대응|대피|조치|시나리오|훈련|사태)|(?:소방|재난|대피|화재)훈련|대피시나리오"),
    21: ("11-3 비상연락망", r"비상(?:연락|시연락)|긴급연락망"),
    23: ("12 공단 산업재해율 확인서 최근 3년", r"산업재해율|산재율|재해율확인|동종업종평균"),
}
PATTERNS = {n: re.compile(pattern) for n, (_, pattern) in DOCUMENTS.items()}


def compact(text):
    return re.sub(r"[^a-z0-9가-힣]", "", unicodedata.normalize("NFKC", text).lower())


def guide_ids(text):
    value = compact(text)
    if not value:
        return set()
    matches = {n for n, pattern in PATTERNS.items() if pattern.search(value)}
    if "위험성평가조직" in value and "안전보건조직" not in value:
        matches.discard(5)
    if 5 in matches:
        matches.update((6, 7, 8, 10))
    # A job title alone in a checklist does not make it an appointment letter.
    check = re.search(r"현장점검|점검일지|순회점검|순시|점검표", value)
    if check and 5 not in matches:
        roles = matches & {6, 7}
        if 6 in roles or "책임자" in value or not roles:
            matches.add(10)
        if 7 in roles or (not roles and "책임자" not in value):
            matches.add(11)
        if not re.search(r"선임|수료|이수증", value):
            matches.difference_update(roles)
    if 6 in matches and "선임" in value:
        matches.add(10)
    if 9 in matches and not re.search(r"실시규정|위험성평가표|위험성평가결과|위험성평가교육", value):
        if matches & {2, 3, 4}:
            matches.remove(9)
    if 19 in matches and "일반" not in value:
        matches.discard(18)
    return {f"EHS-{n:02d}" for n in matches}


def filename_ids(name):
    """A broad title cue must not classify every page with a contact footer."""
    ids = guide_ids(name)
    if "연락" in compact(name):
        ids.add("EHS-21")
    return ids


def supplementary_ids(text, *, covered=()):
    """Weak cues are only used if primary evidence is insufficient."""
    value = compact(text)
    groups = (
        (r"인증서|인증조직|certificateofregistration", (1,)),
        (r"방침|생명보호", (2,)), (r"성과지표|추진계획|예산집행", (3,)),
        (r"반기점검|관리실적", (4,)), (r"조직구성", (5,)),
        (r"선임|이수증|수료증|지정서", (6, 7, 8)),
        (r"개선완료|조치사진|공정정보|사고이력|참여서명|개선전후|현장사진|점검기록|sop|표준작업절차", (9,)),
        (r"순회|순시|점검|현장확인|순찰|패트롤|patrol", (10, 11)),
        (r"교육|교안|시험지|채점|출석", (13, 14, 15)),
        (r"재위탁|하도|수급", (16, 17)), (r"건강검진|건강진단", (18, 19)),
        (r"시나리오|훈련결과", (20,)), (r"연락망", (21,)), (r"재해율", (23,)),
    )
    found = set()
    for pattern, ids in groups:
        if re.search(pattern, value):
            group = {f"EHS-{n:02d}" for n in ids}
            # A generic word such as 교육 in 정기교육 is already explained by
            # the primary title. It is not a clue for two more training items.
            if not group.intersection(covered):
                found.update(group)
    if "EHS-20" in covered and "EHS-21" not in covered and "전화번호" in value:
        found.add("EHS-21")
    return found
