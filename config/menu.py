# 상단 대메뉴/소메뉴는 여기서만 관리
MENU_CONFIG = [
    {
        "title": "협력사 정보",
        "submenu": [
            {"title": "협력사 기준정보", "url": "partner-standards"},
            {"title": "기준정보 변경요청", "url": "partner-change-request"},
            {"title": "협력사 실시간 출입정보", "url": "partner-access"},
            {"title": "AI 조회 도우미", "url": "ai-assistant", "hidden_in_topbar": True},
            {"title": "AI 학습자료 업로드", "url": "ai-training-materials"},
            {"title": "계약EHS평가", "url": "contract-evaluation"},
        ],
    },
    {
        "title": "사고예방",
        "submenu": [
            {"title": "협력사 사고", "url": "accident"},
            {"title": "환경안전 지시서", "url": "safety-instruction"},
        ],
    },
    {
        "title": "작업안전",
        "submenu": [
            {"title": "Follow SOP", "url": "follow-sop"},
            {"title": "FullProcess", "url": "full-process"},
            {"title": "안전한 일터", "url": "safe-workplace"},
        ],
    },
    {
        "title": "인허가",
        "hidden_in_topbar": True,
        "submenu": [
            {"title": "산안법 도급승인", "url": "subcontract-approval"},
            {"title": "화관법 도급신고", "url": "subcontract-report"},
        ],
    },
    {
        "title": "AX EHS Navigator",
        "submenu": [
            {"title": "대시보드", "url": "ax-ehs-navigator", "permission_title": "AX EHS Navigator"},
        ],
    },
]
