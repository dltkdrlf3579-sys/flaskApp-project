"""Repositories for subcontract-related dynamic boards."""

from __future__ import annotations

from repositories.boards.follow_sop_repository import DynamicBoardRepository


class SubcontractApprovalRepository(DynamicBoardRepository):
    """Repository for the 산안법 도급승인 보드."""

    board_type = "subcontract_approval"

    default_sections = [("basic_info", "기본정보", 1)]


class SubcontractReportRepository(DynamicBoardRepository):
    """Repository for the 화관법 도급신고 보드."""

    board_type = "subcontract_report"

    default_sections = [("basic_info", "기본정보", 1)]
