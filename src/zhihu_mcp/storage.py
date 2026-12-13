"""草稿记录与删除授权票。

草稿记录只存「本工具经手过哪些草稿、草稿地址是什么、当前处于什么状态」，
不存任何发布凭证。发布这一步不由工具执行，所以也不需要令牌、时效、二次校验。

删除草稿不一样：它不可逆，所以单独一张「授权票」——第一次只登记待删清单并发票，
票里绑死了具体是哪几条草稿，十分钟内有效、只能用一次。第二次带着票回来才真删。
票是发给人的，不是发给程序的：拿到票的人可以选择不用。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .config import settings


@dataclass
class Draft:
    draft_id: str
    title: str
    url: str = ""
    status: str = "draft"          # draft | handed_off（设置已填好，交回人工发布）
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


def _load() -> dict[str, Any]:
    path = settings.draft_store
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save(data: dict[str, Any]) -> None:
    settings.draft_store.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def create_draft(title: str, url: str = "") -> Draft:
    draft = Draft(draft_id=secrets.token_hex(4), title=title, url=url)
    data = _load()
    data[draft.draft_id] = asdict(draft)
    _save(data)
    return draft


def get_draft(draft_id: str) -> Draft | None:
    raw = _load().get(draft_id)
    return Draft(**_known_fields(raw)) if raw else None


def update_draft(draft_id: str, **changes: Any) -> Draft | None:
    data = _load()
    if draft_id not in data:
        return None
    data[draft_id].update(changes)
    data[draft_id]["updated_at"] = time.time()
    _save(data)
    return Draft(**_known_fields(data[draft_id]))


def list_drafts(limit: int = 20) -> list[Draft]:
    items = [Draft(**_known_fields(v)) for v in _load().values()]
    items.sort(key=lambda d: d.updated_at, reverse=True)
    return items[:limit]


def update_status_by_url(url: str, status: str) -> None:
    """按草稿地址改状态（删除后把记录标成 deleted，方便日后对账）。"""
    data = _load()
    changed = False
    for raw in data.values():
        if raw.get("url") == url:
            raw["status"] = status
            raw["updated_at"] = time.time()
            changed = True
    if changed:
        _save(data)


def _known_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """丢掉旧版本留下、现在已不用的字段（比如当年的 token），免得读旧文件报错。"""
    allowed = set(Draft.__dataclass_fields__)
    return {k: v for k, v in raw.items() if k in allowed}


# ---------------------------------------------------------------- 删除授权票

@dataclass
class DeleteTicket:
    token: str
    urls: list[str]
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    used_at: float | None = None


def _fingerprint(urls: list[str]) -> str:
    joined = "\n".join(sorted(u.strip() for u in urls))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def _load_tickets() -> dict[str, Any]:
    path = settings.delete_store
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_tickets(data: dict[str, Any]) -> None:
    settings.delete_store.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def issue_delete_ticket(urls: list[str], ttl_seconds: int | None = None) -> DeleteTicket:
    """登记待删清单并发一张一次性票（默认十分钟有效）。"""
    ttl = settings.confirm_ttl_seconds if ttl_seconds is None else ttl_seconds
    ticket = DeleteTicket(
        token=secrets.token_urlsafe(9),
        urls=[u.strip() for u in urls],
        expires_at=time.time() + ttl,
    )
    data = _load_tickets()
    # 顺手清掉过期或已用的旧票，文件不会越滚越大
    now = time.time()
    data = {k: v for k, v in data.items()
            if v.get("expires_at", 0) > now and not v.get("used_at")}
    data[ticket.token] = {**asdict(ticket), "fingerprint": _fingerprint(ticket.urls)}
    _save_tickets(data)
    return ticket


def redeem_delete_ticket(token: str, urls: list[str]) -> tuple[bool, str, DeleteTicket | None]:
    """核销票据。返回 (是否通过, 原因, 票据)。通过即标记为已用，不能重放。"""
    data = _load_tickets()
    raw = data.get(token.strip())
    if not raw:
        return False, "这张票不存在或已经用过（票据是一次性的）", None
    ticket = DeleteTicket(**{k: raw[k] for k in ("token", "urls", "created_at",
                                                 "expires_at", "used_at") if k in raw})
    if ticket.used_at:
        return False, "这张票已经用过一次，不能重放；重新发起会拿到新票", ticket
    if ticket.expires_at <= time.time():
        return False, "票已过期（十分钟内有效）；重新发起会拿到新票", ticket
    if _fingerprint(urls) != raw.get("fingerprint"):
        return False, "票里登记的不是这批草稿（清单对不上），拒绝执行", ticket

    ticket.used_at = time.time()
    data[token.strip()] = {**asdict(ticket), "fingerprint": raw.get("fingerprint")}
    _save_tickets(data)
    return True, "票据有效", ticket