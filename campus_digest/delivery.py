import logging
import re
from hashlib import sha256
from time import monotonic, sleep

import requests


MAX_ATTEMPTS = 3
MAX_CHUNK_BYTES = 1900
HEADER_RESERVE_BYTES = 12  # 预留 "(99/99)\n" 的 UTF-8 字节开销
CHUNK_INTERVAL_SECONDS = 0.8
WECOM_WEBHOOK_PATTERN = re.compile(
    r"^https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9_-]+$"
)
URL_TOKEN_PATTERN = re.compile(r"(https?://\S+)")


def _omitted_link(url: str) -> str:
    reference = sha256(url.encode()).hexdigest()[:16]
    return f"（链接超长已省略 [{reference}]，请查看本地 out 报告文件获取完整原链）"


def valid_webhook(url: str) -> bool:
    return bool(url) and WECOM_WEBHOOK_PATTERN.fullmatch(url.strip()) is not None


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _split_plain_segment_utf8(segment: str, limit: int) -> list[str]:
    """仅对不含 URL 的普通超长文本按 UTF-8 字符边界切分。"""
    parts = []
    current = []
    current_bytes = 0
    for ch in segment:
        ch_bytes = _utf8_len(ch)
        if current and current_bytes + ch_bytes > limit:
            parts.append("".join(current))
            current = [ch]
            current_bytes = ch_bytes
        else:
            current.append(ch)
            current_bytes += ch_bytes
    if current:
        parts.append("".join(current))
    return parts


def _split_line_preserving_urls(line: str, limit: int) -> list[str]:
    """将超长行按 URL 不可拆分的原则切分；单条 URL 本身超限时隔离该 URL，绝不阻断同单其他通知。"""
    tokens = [tok for tok in URL_TOKEN_PATTERN.split(line) if tok]
    pieces: list[str] = []
    buf = ""

    for tok in tokens:
        is_url = bool(URL_TOKEN_PATTERN.fullmatch(tok))
        if is_url and _utf8_len(tok) > limit:
            logging.warning("单条 URL 超过企微 %d 字节上限，已隔离省略以保障其余通知投递", limit)
            tok = _omitted_link(tok)
            is_url = False
        if not buf:
            if _utf8_len(tok) <= limit:
                buf = tok
            else:
                split_parts = _split_plain_segment_utf8(tok, limit)
                pieces.extend(split_parts[:-1])
                buf = split_parts[-1]
            continue

        if _utf8_len(buf + tok) <= limit:
            buf += tok
        else:
            pieces.append(buf.rstrip())
            if is_url:
                buf = tok
            elif _utf8_len(tok.lstrip()) <= limit:
                buf = tok.lstrip()
            else:
                split_parts = _split_plain_segment_utf8(tok.lstrip(), limit)
                pieces.extend(split_parts[:-1])
                buf = split_parts[-1]

    if buf.strip():
        pieces.append(buf.strip())
    return pieces


def split_utf8_chunks(text: str, max_bytes: int = MAX_CHUNK_BYTES) -> list[str]:
    """按 UTF-8 字节数安全切分文本，优先按段落/换行符切分，绝不截断 URL，且严格计入分段序号字节数。"""
    text = text.strip()
    if not text:
        return []
    if _utf8_len(text) <= max_bytes:
        return [text]

    body_limit = max_bytes - HEADER_RESERVE_BYTES
    if body_limit < 200:
        raise ValueError("max_bytes 过小，无法容纳分段正文")

    chunks: list[str] = []
    current = ""

    def flush():
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
        current = ""

    for paragraph in text.split("\n\n"):
        para = paragraph.strip()
        if not para:
            continue
        candidate = f"{current}\n\n{para}" if current else para
        if _utf8_len(candidate) <= body_limit:
            current = candidate
            continue

        flush()
        if _utf8_len(para) <= body_limit:
            current = para
            continue

        for line in para.splitlines():
            line_candidate = f"{current}\n{line}" if current else line
            if _utf8_len(line_candidate) <= body_limit:
                current = line_candidate
                continue
            flush()
            if _utf8_len(line) <= body_limit:
                current = line
            else:
                for piece in _split_line_preserving_urls(line, body_limit):
                    chunks.append(piece)

    flush()
    if len(chunks) > 1:
        total = len(chunks)
        return [f"({idx}/{total})\n{chunk}" for idx, chunk in enumerate(chunks, 1)]
    return chunks


def _map_items_to_chunks(chunks: list[str], digest_items: list, *, legacy_markdown: str = "") -> list[list]:
    """构建“段—条目版本”映射：把每条 digest_items 绑定到包含其 URL 的具体段。"""
    mapping: list[list] = [[] for _ in chunks]
    links = [set(URL_TOKEN_PATTERN.findall(chunk)) for chunk in chunks]
    legacy_marker = "（链接超长已省略，请查看本地 out 报告文件获取完整原链）"
    if legacy_markdown and legacy_marker not in legacy_markdown:
        positions = [i for i, chunk in enumerate(chunks) for _ in range(chunk.count(legacy_marker))]
        omitted = [url for url in URL_TOKEN_PATTERN.findall(legacy_markdown)
                   if _utf8_len(url) > MAX_CHUNK_BYTES - HEADER_RESERVE_BYTES
                   and not any(url in tokens for tokens in links)]
        if len(positions) == len(omitted):
            for index, url in zip(positions, omitted):
                links[index].add(url)
    for row in digest_items:
        source_id, url, version = row["source_id"], row["url"], row["version"]
        for idx, chunk in enumerate(chunks):
            if url in links[idx] or (_utf8_len(url) > MAX_CHUNK_BYTES - HEADER_RESERVE_BYTES and _omitted_link(url) in chunk):
                mapping[idx].append([source_id, url, version])
    return mapping


def _sogou_entry(line: str) -> str:
    line = " ".join(line.split())
    return re.sub(r"^\d+\.\s+", "", line) if " · " in line else ""


def _sogou_refs(meta: dict, markdown: str) -> dict:
    """旧单仅有原始键，按完整条目及紧随其后的线索行恢复关联。"""
    if isinstance(meta.get("sogou_refs"), dict):
        return meta["sogou_refs"]
    if not isinstance(meta.get("sogou"), list) or not meta["sogou"]:
        return {}
    from .report import sanitize_plain_text

    labels = {}
    for key in meta["sogou"]:
        if not isinstance(key, str):
            continue
        label = sanitize_plain_text(" ".join(key.replace("::", " · ", 1).split()))
        labels.setdefault(label, []).append(key)
    refs = {}
    lines = markdown.splitlines()
    for i, line in enumerate(lines):
        entry = _sogou_entry(line)
        if not entry:
            continue
        # 旧单可在条目末尾附加全角括号备注，先匹配完整标题。
        candidates = labels.get(entry) or [
            key for label, keys in labels.items() for key in keys
            if entry.startswith(label + "（") and entry.endswith("）")
        ]
        if len(candidates) != 1:
            continue
        link = re.fullmatch(r"\s*线索：\s*(https?://\S+)\s*", lines[i + 1]) if i + 1 < len(lines) else None
        refs[candidates[0]] = {"entry": entry, "url": link[1] if link else ""}
    return refs


def _map_meta_to_chunks(chunks: list[str], meta: dict | None, *, legacy_markdown: str = "") -> list[list]:
    """构建“段—元数据(水源/搜狗)”映射，支持部分分段成功时的分片级去重。"""
    mapping: list[list] = [[] for _ in chunks]
    if not chunks or not isinstance(meta, dict):
        return mapping
    links = [set(URL_TOKEN_PATTERN.findall(chunk)) for chunk in chunks]
    legacy_marker = "（链接超长已省略，请查看本地 out 报告文件获取完整原链）"
    if legacy_markdown and legacy_marker not in legacy_markdown:
        positions = [i for i, chunk in enumerate(chunks) for _ in range(chunk.count(legacy_marker))]
        omitted = [url for url in URL_TOKEN_PATTERN.findall(legacy_markdown)
                   if _utf8_len(url) > MAX_CHUNK_BYTES - HEADER_RESERVE_BYTES
                   and not any(url in tokens for tokens in links)]
        if len(positions) == len(omitted):
            for index, url in zip(positions, omitted):
                links[index].add(url)
    refs = _sogou_refs(meta, legacy_markdown or "\n".join(chunks))
    entries = [set(map(_sogou_entry, chunk.splitlines())) for chunk in chunks] if refs else []

    for tid in meta.get("shuiyuan") or []:
        tid_str = str(tid).strip()
        if not tid_str:
            continue
        url_pat = re.compile(rf"https?://[^\s]*shuiyuan[^\s]*/t/(?:[^/\s]+/)?{re.escape(tid_str)}(?:[/?#]|$)")
        line_pat = re.compile(rf"原帖：\s*https?://[^\s]*/{re.escape(tid_str)}(?=[/?#\s]|$)")
        entry = ["shuiyuan", tid_str]
        for idx, chunk in enumerate(chunks):
            matched = any(url_pat.search(u) for u in links[idx]) or bool(line_pat.search(chunk))
            if matched and entry not in mapping[idx]:
                mapping[idx].append(entry)

    for sg_key in meta.get("sogou") or []:
        ref = refs.get(sg_key) if isinstance(sg_key, str) else None
        if not ref:
            continue
        url = ref["url"]
        omitted = _omitted_link(url) if url else ""
        entry = ["sogou", sg_key]
        for idx, chunk in enumerate(chunks):
            if url:
                matched = url in links[idx] or omitted in chunk
            else:
                matched = ref["entry"] in entries[idx]
            if matched and entry not in mapping[idx]:
                mapping[idx].append(entry)

    return mapping


def _post_wecom_text(webhook_url: str, content: str, *, timeout: tuple[float, float] = (5, 10)) -> tuple[bool | None, str]:
    """显式绕过本地代理直连企微群机器人，严格校验 HTTP 2xx 且 errcode 为整数 0。"""
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            webhook_url.strip(),
            json={"msgtype": "text", "text": {"content": content}},
            proxies={"http": None, "https": None},
            timeout=timeout,
            allow_redirects=False,
        )
    finally:
        session.close()

    if response.status_code in (400, 401, 403, 404, 429):
        return False, f"HTTP {response.status_code}"
    if not (200 <= response.status_code < 300):
        raise ValueError(f"非 2xx 响应 HTTP {response.status_code}")
    result = response.json()
    if not isinstance(result, dict) or "errcode" not in result:
        raise ValueError("企微接口返回格式异常")
    errcode = result.get("errcode")
    if type(errcode) is not int:
        return None, "企微回执 errcode 类型异常"
    errmsg = result.get("errmsg", "")
    if errcode == 0:
        return True, "ok"
    return False, f"errcode={errcode}, errmsg={errmsg}"


def deliver(state, digest_id: str, webhook_url: str, *, manual_retry: bool = False, deadline: float | None = None) -> str:
    pending = state.delivery(digest_id)
    if pending is None:
        return "missing"
    existing_chunks = state.get_chunks(digest_id)
    if pending["status"] == "uncertain" and existing_chunks and all(
        row["status"] != "uncertain" for row in existing_chunks
    ):
        # A stopped process can leave the envelope in flight between two durable chunk updates.
        state.update_delivery(digest_id, "pending", "从已保存的分段状态恢复")
        pending = state.delivery(digest_id)
    if pending["status"] != "pending":
        return pending["status"]
    if not valid_webhook(webhook_url):
        return "pending"

    if not existing_chunks:
        pieces = split_utf8_chunks(pending["markdown"], MAX_CHUNK_BYTES)
        if not pieces:
            state.update_delivery(digest_id, "pending", "消息内容为空")
            return "pending"
        item_mapping = _map_items_to_chunks(pieces, state.digest_items_list(digest_id))
        meta_mapping = _map_meta_to_chunks(pieces, state.digest_meta_dict(digest_id))
        state.init_chunks(digest_id, pieces, item_mapping, meta_mapping)
        existing_chunks = state.get_chunks(digest_id)

    total = len(existing_chunks)
    sent_now = 0
    final_status = "submitted"
    final_detail = f"企微已受理（共 {total} 段）"

    for row in existing_chunks:
        idx = row["chunk_index"]
        if row["status"] in ("submitted", "superseded"):
            continue
        if row["status"] == "uncertain":
            final_status = "uncertain"
            final_detail = f"第 {idx + 1}/{total} 段待核对，已暂停续传"
            break
        overlap = state.later_chunk_coverage(digest_id, row)
        if overlap == "full":
            state.update_chunk(digest_id, idx, "superseded", "本段条目已由后续班次受理")
            continue
        if overlap == "uncertain":
            final_status = "pending"
            final_detail = f"第 {idx + 1}/{total} 段与后续班次待核对段重合，请先核对后单"
            break
        if overlap == "partial" and not manual_retry:
            final_status = "pending"
            final_detail = f"第 {idx + 1}/{total} 段部分内容已由后续班次受理，如需整段补发请使用 --retry-delivery"
            break
        delay = CHUNK_INTERVAL_SECONDS if sent_now > 0 else 0
        remaining = 15.0 if deadline is None else deadline - monotonic() - delay
        if remaining < 1.0:
            final_status = "pending"
            final_detail = f"运行预算不足，保留第 {idx + 1}/{total} 段待发"
            break
        if delay:
            sleep(delay)
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining < 1.0:
                final_status = "pending"
                final_detail = f"运行预算不足，保留第 {idx + 1}/{total} 段待发"
                break
        if sent_now == 0:
            if pending["attempts"] >= MAX_ATTEMPTS and not manual_retry:
                final_status = "pending"
                final_detail = f"已达自动重试上限，请检查后使用 --retry-delivery；{pending['detail']}"
                if pending["detail"].startswith("已达自动重试上限"):
                    final_detail = pending["detail"]
                break
            state.update_delivery(digest_id, "uncertain", "分段推送进行中", increment=True)
        state.update_chunk(digest_id, idx, "uncertain", "发送中")
        try:
            limits = {} if deadline is None else {"timeout": (min(5, remaining / 3), min(10, remaining * 2 / 3))}
            ok, msg = _post_wecom_text(webhook_url, row["content"], **limits)
            if ok is None:
                state.update_chunk(digest_id, idx, "uncertain", msg)
                final_status = "uncertain"
                final_detail = f"第 {idx + 1}/{total} 段回执异常（{msg}），请核对微信群"
                break
            if ok:
                state.update_chunk(digest_id, idx, "submitted", "ok")
                sent_now += 1
            else:
                state.update_chunk(digest_id, idx, "pending", msg)
                final_status = "pending"
                final_detail = f"第 {idx + 1}/{total} 段推送失败（{msg}），已保留断点"
                break
        except (requests.RequestException, ValueError) as error:
            err_name = type(error).__name__
            state.update_chunk(digest_id, idx, "uncertain", err_name)
            final_status = "uncertain"
            final_detail = f"第 {idx + 1}/{total} 段推送异常（{err_name}），请核对微信群"
            break

    if final_status == "submitted":
        replaced = sum(row["status"] == "superseded" for row in state.get_chunks(digest_id))
        if replaced:
            final_detail = f"共 {total} 段已完成，其中 {replaced} 段已由后续班次受理"
    state.update_delivery(digest_id, final_status, final_detail)
    return final_status


def deliver_ics_file(
    webhook_url: str,
    ics_bytes: bytes,
    *,
    filename: str = "sjtu-deadlines.ics",
    deadline: float | None = None,
) -> tuple[bool, str]:
    """通过企业微信群机器人上传临时素材并推送 .ics 日历文件卡片（显式直连，失败仅返回原因不抛异常）。"""
    if not valid_webhook(webhook_url):
        return False, "Webhook 格式无效"
    if not ics_bytes:
        return False, "日历内容为空"
    remaining = 15.0 if deadline is None else deadline - monotonic()
    if remaining < 3.0:
        return False, "剩余预算不足，延后推送日历文件"

    key = webhook_url.strip().split("key=", 1)[1]
    upload_url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media?key={key}&type=file"
    timeout = (min(5.0, remaining / 3.0), min(10.0, remaining * 2.0 / 3.0))

    session = requests.Session()
    session.trust_env = False
    try:
        up_resp = session.post(
            upload_url,
            files={"media": (filename, ics_bytes, "text/calendar; charset=utf-8")},
            proxies={"http": None, "https": None},
            timeout=timeout,
            allow_redirects=False,
        )
        if not (200 <= up_resp.status_code < 300):
            return False, f"上传日历失败 HTTP {up_resp.status_code}"
        up_data = up_resp.json()
        if not isinstance(up_data, dict) or type(up_data.get("errcode")) is not int or up_data.get("errcode") != 0:
            return False, f"上传日历回执异常 errcode={up_data.get('errcode') if isinstance(up_data, dict) else 'invalid'}"
        media_id = str(up_data.get("media_id") or "").strip()
        if not media_id:
            return False, "上传日历缺少 media_id"

        send_remaining = 15.0 if deadline is None else deadline - monotonic()
        if send_remaining < 2.0:
            return False, "上传后剩余预算不足，延后发送日历卡片"
        send_timeout = (min(5.0, send_remaining / 3.0), min(10.0, send_remaining * 2.0 / 3.0))
        send_resp = session.post(
            webhook_url.strip(),
            json={"msgtype": "file", "file": {"media_id": media_id}},
            proxies={"http": None, "https": None},
            timeout=send_timeout,
            allow_redirects=False,
        )
        if not (200 <= send_resp.status_code < 300):
            return False, f"发送日历卡片失败 HTTP {send_resp.status_code}"
        send_data = send_resp.json()
        if not isinstance(send_data, dict) or type(send_data.get("errcode")) is not int or send_data.get("errcode") != 0:
            return False, f"发送日历卡片回执异常 errcode={send_data.get('errcode') if isinstance(send_data, dict) else 'invalid'}"
        return True, "ok"
    except (requests.RequestException, ValueError) as exc:
        return False, f"推送日历文件异常（{type(exc).__name__}）"
    finally:
        session.close()


def send_alert(state, alert_id: str, title: str, content: str, webhook_url: str, *, deadline: float | None = None) -> str:
    """发送去重后的运维告警（如 we-mp-rss Cookie 过期告警），同日仅推送一次。"""
    existing = state.delivery(alert_id)
    if existing and existing["status"] == "submitted":
        return "submitted"
    if not existing:
        state.save_digest(alert_id, title, content, [], queue=True)
    return deliver(state, alert_id, webhook_url, deadline=deadline)
