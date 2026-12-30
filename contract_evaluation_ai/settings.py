from __future__ import annotations

import configparser
from pathlib import Path


MAIL_EXTENSIONS = ("eml", "mht", "mhtml")
ALLOWED_EXTENSIONS = ("pdf", "docx", "pptx", "xlsx", "jpg", "jpeg", "png", *MAIL_EXTENSIONS)
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def load_contract_ai_config() -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.read([PROJECT_ROOT / "config" / "contract-evaluation.defaults.ini", PROJECT_ROOT / "config.ini"], encoding="utf-8")
    return config


def storage_settings(config):
    upload = config.get("DEFAULT", "upload_folder", fallback="uploads").strip() or "uploads"
    vm = config.get("CONTRACT_EVALUATION", "vm_upload_folder", fallback="").strip()
    render = config.get("CONTRACT_EVALUATION", "render_output_folder", fallback="").strip()
    return {
        "upload_root": PROJECT_ROOT / upload,
        "vm_folder": (PROJECT_ROOT / vm).resolve() if vm else None,
        "render_folder": (PROJECT_ROOT / render).resolve() if render else None,
    }


def project_path(config: configparser.ConfigParser, option: str, fallback: str) -> Path:
    raw_path = config.get(
        "CONTRACT_EVALUATION_AI",
        option,
        fallback=fallback,
    ).strip()
    path = Path(raw_path or fallback)
    return path if path.is_absolute() else PROJECT_ROOT / path


def positive_int(
    config: configparser.ConfigParser,
    section: str,
    option: str,
    fallback: int,
) -> int:
    return max(1, config.getint(section, option, fallback=fallback))


def nonnegative_float(
    config: configparser.ConfigParser,
    section: str,
    option: str,
    fallback: float,
) -> float:
    return max(0.0, config.getfloat(section, option, fallback=fallback))
