from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import re
from urllib.parse import urljoin, urlsplit, urlunsplit


DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})(?!\d)")


def public_link(base: str, address: str, host: str | None = None) -> str:
    parts = urlsplit(urljoin(base, address))
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or (host is not None and parts.hostname != host)
    ):
        raise ValueError("链接地址不符合来源规则")
    return urlunsplit(parts._replace(fragment=""))


@dataclass
class Item:
    source_id: str
    url: str
    title: str
    published_at: str | None
    fetched_at: str
    body_text: str = ""
    excerpt: str = ""
    event_at: str = ""
    location: str = ""
    detail_status: str = "正文未核实"
    attachments: list[dict] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    updated_at: str | None = None

    @property
    def hash(self) -> str:
        fields = asdict(self)
        for key in ("fetched_at", "detail_status", "updated_at"):
            fields.pop(key)
        # 剥离附件瞬态下载状态，避免附件偶发超时制造虚假“内容更新”
        fields["attachments"] = [
            {"url": a.get("url", ""), "name": a.get("name", ""), "text": a.get("text", "")}
            for a in fields.get("attachments", [])
        ]
        return sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
