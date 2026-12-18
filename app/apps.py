"""Приложения для ключей: Happ (iOS) и SyS-VPN (Android)."""
from __future__ import annotations

import re
from typing import Optional

from app.config import settings

HAPP = "happ"
SYS = "sys"

APPS = {
    HAPP: {"title": "Happ", "platform": "iPhone (iOS)", "icon": "🍏"},
    SYS: {"title": "SyS-VPN", "platform": "Android", "icon": "🤖"},
}


def app_code(code: Optional[str]) -> str:
    return code if code in APPS else HAPP


def app_icon(code: Optional[str]) -> str:
    return APPS[app_code(code)]["icon"]


def app_label(code: Optional[str]) -> str:
    """«🤖 SyS-VPN (Android)»."""
    a = APPS[app_code(code)]
    return f"{a['icon']} {a['title']} ({a['platform']})"


def app_short(code: Optional[str]) -> str:
    """«🤖 SyS-VPN»."""
    a = APPS[app_code(code)]
    return f"{a['icon']} {a['title']}"


APP_TAG = {HAPP: "Happ", SYS: "SyS"}


def uid_str(obj_or_uid, app: Optional[str] = None) -> str:
    """USERID для показа. У SyS-VPN он всегда 6-значный с ведущими нулями (000001),
    в базе хранится числом — поэтому нули добавляем при выводе."""
    if hasattr(obj_or_uid, "user_id"):
        uid, app = obj_or_uid.user_id, getattr(obj_or_uid, "app", None)
    else:
        uid = obj_or_uid
    s = str(uid)
    return s.zfill(6) if app_code(app) == SYS else s


def guess_app_by_uid(uid) -> Optional[str]:
    """USERID как ВВЕЛИ (строкой, с нулями): у Happ 4 цифры, у SyS-VPN 6. Иначе — не знаем."""
    n = len(str(uid).strip().lstrip("+-"))
    if n == 4:
        return HAPP
    if n == 6:
        return SYS
    return None


def normalize_sys_code(text: str) -> Optional[str]:
    """«f4szj rf5z3», «F4SZJRF5Z3», «F4SZJ-RF5Z3» → «F4SZJ-RF5Z3». Неверный формат → None."""
    raw = re.sub(r"[\s\-_]", "", (text or "").upper())
    if not re.fullmatch(r"[A-Z0-9]{10}", raw):
        return None
    return f"{raw[:5]}-{raw[5:]}"


def sys_download_url() -> str:
    return settings.SYS_DOWNLOAD_URL
