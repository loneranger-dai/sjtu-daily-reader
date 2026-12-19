from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timezone
from io import BytesIO
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import json
import os
from pathlib import Path
import random
import re
import socket
from time import monotonic, sleep
from urllib.parse import quote_plus, urlsplit
from zipfile import ZipFile

from bs4 import BeautifulSoup
import feedparser
import requests

from .types import DATE_PATTERN, Item, public_link


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ATTACHMENT_SUFFIXES = {".pdf", ".docx", ".doc", ".xls", ".xlsx", ".zip", ".rar", ".ppt", ".pptx"}
POSTER_KEYWORDS = re.compile(r"海报|长图|扫码|二维码|报名|一图读懂|预告|抢票|讲座|招募")
FEED_COVER_ONLY = "仅标题和封面，正文待补抓"


DIRECT_PROXIES = {"http": None, "https": None}
_FAKE_IP_RANGE = ip_network("198.18.0.0/15")
_DNS_NAME = re.compile(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", re.IGNORECASE)
_request_deadline = ContextVar("collection_deadline", default=None)


@contextmanager
def request_budget(deadline):
    """Share one monotonic deadline across detail, iframe, attachment and redirect requests."""
    token = _request_deadline.set(deadline)
    try:
        yield
    finally:
        _request_deadline.reset(token)


def _direct_session() -> requests.Session:
    """强制绕过 .env 中的海外代理（HTTP_PROXY/HTTPS_PROXY），保证本机与交大/微信国内直连。"""
    session = requests.Session()
    session.trust_env = False
    return session


def _resolve_poster_fake_ip(hostname: str) -> list[IPv4Address | IPv6Address]:
    """Ask a public resolver for the hostname only when the OS returned a Fake-IP address."""
    name = hostname.rstrip(".")
    if not _DNS_NAME.fullmatch(name) or name.lower().endswith((".local", ".lan", ".internal", ".localhost", ".arpa")):
        raise requests.exceptions.InvalidURL("海报地址不是公网域名")
    deadline = monotonic() + 8
    if _request_deadline.get() is not None:
        deadline = min(deadline, _request_deadline.get())
    with _direct_session() as session:
        for record_type in (1, 28):  # A, then AAAA if the host has no IPv4 record.
            remaining = min(4.0, deadline - monotonic())
            if remaining <= 0:
                raise requests.Timeout("海报解析时间预算已用尽")
            with session.get("https://223.5.5.5/resolve", params={"name": name, "type": record_type},
                             timeout=(remaining / 2, remaining / 2), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise requests.ConnectionError("海报公网域名解析失败")
                payload = bytearray()
                for chunk in response.iter_content(8192):
                    payload.extend(chunk)
                    if len(payload) > 32_768 or monotonic() >= deadline:
                        raise ValueError("海报解析超出大小或时间限制")
            result = json.loads(payload)
            if not isinstance(result, dict) or result.get("Status") != 0:
                raise requests.ConnectionError("海报公网域名解析失败")
            addresses = [ip_address(record.get("data")) for record in (result.get("Answer") or [])
                         if isinstance(record, dict) and record.get("type") == record_type]
            if addresses:
                return addresses
    return []


class _PublicPosterAdapter(requests.adapters.HTTPAdapter):
    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        origin = urlsplit(request.url)
        port = origin.port or (443 if origin.scheme == "https" else 80)
        try:
            endpoints = socket.getaddrinfo(origin.hostname, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise requests.ConnectionError("海报域名解析失败") from error

        candidates = [ip_address(endpoint[4][0]) for endpoint in endpoints]
        if candidates and all(address in _FAKE_IP_RANGE for address in candidates):
            candidates = _resolve_poster_fake_ip(origin.hostname)

        addresses = []
        for address in candidates:
            if isinstance(address, IPv6Address):
                if address.scope_id or address.is_site_local:
                    raise requests.exceptions.InvalidURL("海报地址不是公网地址")
                address = address.ipv4_mapped or address
            if not address.is_global or address.is_reserved or address.is_multicast:
                raise requests.exceptions.InvalidURL("海报地址不是公网地址")
            addresses.append(address)
        if not addresses:
            raise requests.ConnectionError("海报域名没有可用地址")

        hosts, tls = self.build_connection_pool_key_attributes(request, verify, cert)
        # Use the checked address for the socket and the original hostname for HTTP and TLS.
        hosts["host"] = str(min(addresses, key=lambda address: address.version))
        request.headers["Host"] = origin.netloc
        if origin.scheme == "https":
            tls.update(server_hostname=origin.hostname, assert_hostname=origin.hostname)
        return self.poolmanager.connection_from_host(**hosts, pool_kwargs=tls)


def describe_error(error: Exception) -> str:
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"HTTP {error.response.status_code}"
    if isinstance(error, requests.Timeout):
        return "网络超时"
    if isinstance(error, requests.ConnectionError):
        return "连接失败或域名不可达"
    if isinstance(error, ValueError):
        return str(error) if type(error) is ValueError else "数据格式无效"
    return type(error).__name__


def fetch_with_meta(url: str, limit: int = 4_000_000, same_host: bool = True,
                    headers: dict | None = None, *, public_only: bool = False) -> tuple[bytes, str, str]:
    host = urlsplit(url).hostname if same_host else None
    url = public_link(url, url, host)
    req_headers = {"User-Agent": "SJTU-CampusDigest/0.2"}
    if headers:
        req_headers.update(headers)
    deadline = monotonic() + 20
    if _request_deadline.get() is not None:
        deadline = min(deadline, _request_deadline.get())
    with _direct_session() as session:
        if public_only:
            for prefix in ("http://", "https://"):
                session.mount(prefix, _PublicPosterAdapter())
        for _ in range(4):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise requests.Timeout("采集时间预算已用尽")
            with session.get(url, timeout=(min(4, remaining/2), min(8, remaining/2)), stream=True, allow_redirects=False,
                             headers=req_headers, proxies=DIRECT_PROXIES) as response:
                if response.is_redirect:
                    url = public_link(url, response.headers["Location"], host)
                    continue
                response.raise_for_status()
                ctype = (response.headers.get("Content-Type") or "").strip()
                data = bytearray()
                for chunk in response.iter_content(32_768):
                    data.extend(chunk)
                    if len(data) > limit or monotonic() > deadline:
                        raise ValueError("下载超出大小或时间限制")
                return bytes(data), url, ctype
    raise ValueError("重定向次数过多")


def fetch(url: str, limit: int = 4_000_000, same_host: bool = True,
          headers: dict | None = None) -> tuple[bytes, str]:
    data, final_url, _ = fetch_with_meta(url, limit=limit, same_host=same_host, headers=headers)
    return data, final_url


def clean(node) -> str:
    return " ".join(node.get_text(" ", strip=True).split()) if node is not None else ""


def field_text(row, selector: str | None) -> str:
    return clean(row.select_one(selector)) if selector else ""


def read_date(text: str, style: str = "") -> str | None:
    if style == "day_ym":
        text = re.sub(r"^(\d{1,2})\s+(20\d{2})[-.](\d{1,2})$", r"\2-\3-\1", text)
    if style == "md_year":
        text = re.sub(r"^(\d{1,2})/(\d{1,2})\s+(20\d{2})$", r"\3-\1-\2", text)
    match = DATE_PATTERN.search(text)
    if match is None:
        return None
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return None


def parse_website(data: bytes, source: dict, base: str, now: datetime) -> list[Item]:
    soup = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
    items = {}
    for row in soup.select(source["row"]):
        if source.get("label") and field_text(row, source["label_selector"]) != source["label"]:
            continue
        anchor = row if row.name == "a" else row.select_one("a[href]")
        title = field_text(row, source["title"])
        if not title or anchor is None or not anchor.get("href"):
            continue
        try:
            url = public_link(base, anchor["href"], urlsplit(base).hostname)
        except ValueError:
            continue
        label = field_text(row, source["date"])
        event = label if source.get("event_date") else ""
        # The lecture URL has a CMS archive date, which can differ from publication.
        published = None if event else read_date(label, source.get("date_style", ""))
        items[url] = Item(
            source["id"], url, title, published, now.isoformat(),
            excerpt=field_text(row, source.get("excerpt")),
            event_at=event, location=field_text(row, source.get("location")),
        )
    if not items:
        raise ValueError("未找到预期栏目条目，请核对网页或登录提示")
    return list(items.values())


def find_next_page_url(data: bytes, base: str, source: dict) -> str | None:
    """识别官网列表页的“下一页”链接（仅限同域且非当前页），用于休眠/集中发文后的翻页补漏。"""
    soup = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
    host = urlsplit(base).hostname
    selectors = []
    if source.get("next_page"):
        selectors.append(source["next_page"])
    selectors.extend(["a.Next", "a.next", "a[rel='next']", "a[href]"])
    for sel in selectors:
        for anchor in soup.select(sel):
            href = (anchor.get("href") or "").strip()
            if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                continue
            text = clean(anchor)
            if sel == "a[href]" and text not in ("下一页", "下页", "下頁", "Next", ">", "»"):
                continue
            try:
                candidate = public_link(base, href, host)
                if candidate != base:
                    return candidate
            except ValueError:
                continue
    return None


def read_attachment(url: str, label: str, suffix: str) -> dict:
    evidence = {"url": url, "name": label, "status": "附件待核实", "text": ""}
    if suffix not in {".pdf", ".docx"}:
        evidence["status"] = "已提取附件名"
        return evidence
    try:
        data, _ = fetch(url, limit=5_000_000)
        if suffix == ".pdf":
            from pypdf import PdfReader

            pages = PdfReader(BytesIO(data)).pages
            text = "\n".join(
                f"第 {i} 页 {page_text}"
                for i, page in enumerate(pages[:10], 1)
                if (page_text := (page.extract_text() or "").strip()[:3500])
            )
        else:
            from docx import Document

            with ZipFile(BytesIO(data)) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > 20_000_000:
                    return evidence
            document = Document(BytesIO(data))
            lines = [paragraph.text for paragraph in document.paragraphs]
            for table in document.tables:
                lines.extend(" | ".join(cell.text for cell in row.cells) for row in table.rows)
            text = "\n".join(lines).strip()
        if text:
            evidence.update(status="已提取部分文字", text=text[:10_000])
    except Exception:
        pass
    return evidence


def read_detail(item: Item, source: dict) -> Item:
    try:
        data, base = fetch(item.url)
        soup = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
        if "请切换到校内IP访问" in clean(soup):
            return replace(item, detail_status="正文受限，需校内 IP")
        if source.get("iframe"):
            frame = soup.select_one(source["iframe"])
            if frame and frame.get("src"):
                url = public_link(base, frame["src"], urlsplit(base).hostname)
                if urlsplit(url).path == "/f/content/content.shtml":
                    data, base = fetch(url)
                    soup = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
        node = soup.select_one(source["detail"])
        if node is None:
            return replace(item, detail_status="正文区域未匹配")
        for unwanted in node.select("script, style, nav, iframe, form"):
            unwanted.decompose()
        host = urlsplit(base).hostname
        attachments = []
        seen = set()
        for anchor in node.select("a[href]"):
            try:
                url = public_link(base, anchor["href"], host)
            except ValueError:
                continue
            label = clean(anchor) or Path(urlsplit(url).path).name
            suffix = Path(urlsplit(url).path).suffix.lower()
            if suffix not in ATTACHMENT_SUFFIXES:
                suffix = Path(label).suffix.lower()
            if suffix in ATTACHMENT_SUFFIXES and url not in seen:
                seen.add(url)
                if len(attachments) < 2 and suffix in {".pdf", ".docx"}:
                    attachments.append(read_attachment(url, label, suffix))
                else:
                    attachments.append({"url": url, "name": label, "status": "已提取附件名", "text": ""})
        images = []
        seen_imgs = set()
        for image in node.select("img"):
            raw_src = image.get("data-src") or image.get("src") or ""
            if not raw_src or raw_src.startswith("data:"):
                continue
            try:
                # 允许官网正文嵌入跨域 CDN 海报图
                img_url = public_link(base, raw_src)
                if img_url not in seen_imgs:
                    seen_imgs.add(img_url)
                    images.append(img_url)
            except ValueError:
                continue
        lines = (re.sub(r"\s+", " ", line).strip() for line in node.get_text("\n", strip=True).splitlines())
        body = "\n".join(line for line in lines if line)[:25_000]
        return replace(
            item, body_text=body, attachments=attachments, images=images,
            detail_status="已取正文" if body else "无正文文字，请查看原文",
        )
    except Exception as error:
        return replace(item, detail_status=f"正文未核实（{describe_error(error)}）")


def clean_wechat_html(html: str, base: str = "https://mp.weixin.qq.com") -> tuple[str, list[str]]:
    """剥离秀米/135 编辑器冗余 HTML 标签，提取纯文本与有效正文图片 URL。"""
    if not html:
        return "", []
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, svg, iframe, mpvoice, mp-miniprogram, .js_audio_frame"):
        tag.decompose()
    images = []
    seen = set()
    for img in soup.select("img"):
        raw = (img.get("data-src") or img.get("src") or "").strip()
        if not raw or raw.startswith("data:"):
            continue
        lower = raw.lower()
        if any(skip in lower for skip in (".svg", "wx_fmt=svg", "wx_fmt=gif", "emoji", "res.wx.qq.com")):
            continue
        # 过滤显式标注极小尺寸的秀米装饰图标
        try:
            w = int(str(img.get("data-w") or img.get("width") or "0").replace("px", "").strip() or 0)
            if 0 < w < 120:
                continue
        except ValueError:
            pass
        try:
            url = public_link(base, raw)
            if url not in seen:
                seen.add(url)
                images.append(url)
        except ValueError:
            continue
    lines = (re.sub(r"\s+", " ", line).strip() for line in soup.get_text("\n", strip=True).splitlines())
    text = "\n".join(line for line in lines if line)[:25_000]
    return text, images


def is_poster_candidate(item: Item, text_threshold: int = 150) -> bool:
    """判断是否属于“海报党”条目（纯文本过短或疑似纯图活动海报）。"""
    if not item.images or item.detail_status == FEED_COVER_ONLY:
        return False
    plain = re.sub(r"\s+", "", item.body_text or item.excerpt or "")
    if len(plain) < max(text_threshold, 220):
        return True
    if len(plain) < text_threshold * 2 and POSTER_KEYWORDS.search(item.title):
        return True
    return False


def _detect_image_mime(raw: bytes) -> str | None:
    """通过文件头魔数严格校验真实图片格式，杜绝把 HTML 错误页当成 JPEG。"""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def download_poster_images(
    urls: list[str],
    max_images: int = 2,
    max_single_bytes: int = 2_500_000,
    max_batch_bytes: int = 4_000_000,
    *,
    deadline: float | None = None,
) -> list[tuple[str, bytes]]:
    """带 Referer: "" 请求头本地下载前 1~2 张真实海报图片字节流，魔数校验并控制总字节预算。"""
    downloaded: list[tuple[str, bytes]] = []
    total_bytes = 0
    headers = {"User-Agent": BROWSER_UA, "Referer": ""}
    with request_budget(deadline):
        for url in urls[:6]:
            if (len(downloaded) >= max_images or total_bytes >= max_batch_bytes
                    or (deadline is not None and monotonic() >= deadline)):
                break
            try:
                limit = min(max_single_bytes, max_batch_bytes - total_bytes)
                raw, _, _ = fetch_with_meta(url, limit=limit, same_host=False, headers=headers, public_only=True)
            except (ValueError, requests.RequestException):
                continue
            # 小于 12KB 的分隔线或装饰图片不占用识图配额。
            mime = _detect_image_mime(raw) if len(raw) >= 12_000 else None
            if mime:
                downloaded.append((mime, raw))
                total_bytes += len(raw)
    return downloaded


def collect_feed(source: dict, now: datetime) -> tuple[list[Item], str, str]:
    feed_url = os.getenv(source["feed_env"])
    if not feed_url:
        return [], "missing", "未配置 Feed"
    data, base, content_type = fetch_with_meta(feed_url, same_host=False)
    head = data.lstrip()[:64].lower()
    if not content_type and (head.startswith(b"<?xml") or b"<rss" in head or b"<feed" in head):
        content_type = "application/xml; charset=utf-8"
    resp_headers = {"content-location": base}
    if content_type:
        resp_headers["content-type"] = content_type
    feed = feedparser.parse(data, response_headers=resp_headers)
    if not feed.version:
        raise ValueError("响应不是可解析的 RSS / Atom")
    if feed.bozo and not feed.entries:
        # 若结构确实损坏（而非合法空 RSS），则报错
        exc_name = type(feed.get("bozo_exception")).__name__
        if exc_name != "NonXMLContentType":
            raise ValueError(f"RSS / Atom 结构异常（{exc_name}）")
    feed_host = urlsplit(base).hostname
    items = []
    for entry in feed.entries:
        if not entry.get("link") or not entry.get("title"):
            continue
        url = None
        is_local_preview = False
        for allowed_host in ("mp.weixin.qq.com", feed_host):
            try:
                url = public_link(base, entry.link, allowed_host)
                is_local_preview = allowed_host != "mp.weixin.qq.com" and allowed_host in ("127.0.0.1", "localhost")
                break
            except ValueError:
                continue
        if not url:
            continue
        timestamp = entry.get("published_parsed")
        published = (datetime(*timestamp[:6], tzinfo=timezone.utc).astimezone(now.tzinfo).date().isoformat()
                     if timestamp else None)
        summary_text, summary_imgs = clean_wechat_html(entry.get("summary", ""), base)
        body_parts, body_imgs = [], []
        for content in entry.get("content", []):
            if content.get("value"):
                text, imgs = clean_wechat_html(content.value, base)
                if text:
                    body_parts.append(text)
                body_imgs.extend(imgs)
        body = "\n".join(body_parts).strip()[:25_000]
        enclosure_imgs = []
        if not body_imgs:
            for enc in entry.get("enclosures", []) or []:
                href = (enc.get("href") or enc.get("url") or "").strip()
                etype = (enc.get("type") or "").lower()
                if href and (not etype or etype.startswith("image/")):
                    try:
                        enclosure_imgs.append(public_link(base, href))
                    except ValueError:
                        continue
        images = list(dict.fromkeys(body_imgs + summary_imgs + enclosure_imgs))
        title = clean(BeautifulSoup(entry.title, "html.parser"))
        if is_local_preview:
            status_note = "仅本地预览链，请查原文"
        elif body:
            status_note = "Feed 提供正文"
        elif (feed.feed.get("generator") == "Mp-We-Rss" and enclosure_imgs and not summary_imgs
              and summary_text in ("", title)):
            # WeRSS 先同步标题和封面，正文及内文图片会由上游稍后补齐。
            status_note = FEED_COVER_ONLY
        elif images:
            status_note = "疑似海报图"
        else:
            status_note = "仅摘要" if summary_text else "正文字段缺失"
        items.append(Item(
            source["id"], url, title, published, now.isoformat(),
            body_text=body, excerpt=summary_text[:500], images=images,
            detail_status=status_note,
        ))
    if not feed.entries:
        return [], "ok", "Feed 可读取，当前 0 条（合法空 Feed）"
    covers = sum(item.detail_status == FEED_COVER_ONLY for item in items)
    detail = f"Feed 可读取，共 {len(items)}/{len(feed.entries)} 条"
    return items, "ok", detail + (f"，仅标题和封面 {covers} 条" if covers else "")


def collect_manual(path: Path, source_ids: set[str], now: datetime) -> list[Item]:
    if not path.is_file():
        return []
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("手动导入文件应为 JSON 数组")
    result = []
    for index, entry in enumerate(rows, 1):
        try:
            source, title = entry["source_id"], entry["title"].strip()
            if source not in source_ids or not title:
                raise ValueError
            url = public_link("", entry["url"], "mp.weixin.qq.com")
            published = date.fromisoformat(entry["published_at"]).isoformat() if entry.get("published_at") else None
            body = entry.get("body_text", "").strip()
            excerpt = entry.get("excerpt", "").strip()
            images = entry.get("images", []) if isinstance(entry.get("images"), list) else []
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ValueError(f"手动导入第 {index} 条账号、标题、原文或日期有误") from None
        result.append(Item(source, url, title, published, now.isoformat(), body, excerpt,
                           images=images, detail_status="手动导入正文" if body else "正文未核实"))
    return result


def collect_shuiyuan(now: datetime, max_topics: int = 12,
                     deadline: float | None = None) -> tuple[list[dict], str, str]:
    """使用 Discourse 原生只读 User-Api-Key 拉取水源今日爆贴及前 10~15 帖详情（间隔 2~3 秒礼貌限速，服从整轮硬预算）。"""
    api_key = os.getenv("SHUIYUAN_USER_API_KEY", "").strip()
    if not api_key:
        return [], "missing", "未配置 SHUIYUAN_USER_API_KEY，保留站内日榜入口"
    if deadline and monotonic() > deadline:
        return [], "partial", "达到整轮时间预算，跳过水源拉取"
    headers = {
        "User-Api-Key": api_key,
        "Accept": "application/json",
        "User-Agent": "SJTU-CampusDigest/0.2",
    }
    client_id = os.getenv("SHUIYUAN_USER_API_CLIENT_ID", "").strip()
    if client_id:
        headers["User-Api-Client-Id"] = client_id
    try:
        with request_budget(deadline):
            raw, _ = fetch("https://shuiyuan.sjtu.edu.cn/top.json?period=daily", headers=headers)
            payload = json.loads(raw)
            raw_topics = payload.get("topic_list", {}).get("topics", [])[:max_topics]
            results = []
            for idx, topic in enumerate(raw_topics):
                if deadline is not None and monotonic() >= deadline:
                    return results, "partial", f"达到时间预算，已拉取水源热帖 {len(results)} 条"
                tid = topic.get("id")
                title = topic.get("title", "").strip()
                if not tid or not title:
                    continue
                if idx > 0:
                    delay = random.uniform(2.0, 3.0)
                    if deadline is not None and monotonic() + delay >= deadline:
                        return results, "partial", f"达到时间预算，已拉取水源热帖 {len(results)} 条"
                    sleep(delay)
                snippet, replies = "", []
                try:
                    raw, _ = fetch(f"https://shuiyuan.sjtu.edu.cn/t/{tid}.json", headers=headers)
                    posts = json.loads(raw).get("post_stream", {}).get("posts", [])
                    if posts:
                        snippet = clean(BeautifulSoup(posts[0].get("cooked", ""), "html.parser"))[:700]
                        for reply in posts[1:4]:
                            rtext = clean(BeautifulSoup(reply.get("cooked", ""), "html.parser"))[:220]
                            if rtext:
                                replies.append(rtext)
                except Exception:
                    pass
                results.append({
                    "id": tid,
                    "title": title,
                    "url": f"https://shuiyuan.sjtu.edu.cn/t/topic/{tid}",
                    "category_id": topic.get("category_id"),
                    "tags": topic.get("tags") or [],
                    "views": topic.get("views", 0),
                    "like_count": topic.get("like_count", 0),
                    "posts_count": topic.get("posts_count", 0),
                    "snippet": snippet,
                    "top_replies": replies,
                })
            return results, "ok", f"已拉取水源今日热帖 {len(results)} 条"
    except Exception as error:
        return [], "failed", f"水源拉取失败（{describe_error(error)}）"


def collect_sogou_discovery(keywords: list[str], known_accounts: set[str],
                            deadline: float | None = None) -> tuple[list[dict], str, str]:
    """搜狗微信 24 小时关键词泛扫（tsn=1），发现未收录高频好号；遇验证码或达到时间预算优雅跳过。"""
    if not keywords:
        return [], "missing", "未配置搜狗泛扫关键词"
    if deadline and monotonic() > deadline:
        return [], "partial", "达到整轮时间预算，跳过搜狗泛扫"
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://weixin.sogou.com/",
    }
    discovered = []
    seen = set()
    with request_budget(deadline):
        for idx, kw in enumerate(keywords[:4]):
            if deadline is not None and monotonic() >= deadline:
                return discovered, "partial", f"达到时间预算，已扫 {idx} 组搜狗关键词"
            if idx > 0:
                delay = random.uniform(2.0, 3.0)
                if deadline is not None and monotonic() + delay >= deadline:
                    return discovered, "partial", f"达到时间预算，已扫 {idx} 组搜狗关键词"
                sleep(delay)
            url = f"https://weixin.sogou.com/weixin?type=2&tsn=1&ie=utf8&query={quote_plus(kw)}"
            try:
                raw, final_url = fetch(url, headers=headers, same_host=False)
                try:
                    html_text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    html_text = raw.decode("gb18030", errors="replace")
                soup = BeautifulSoup(html_text, "html.parser")
                if "antispider" in final_url or "验证码" in soup.get_text():
                    return discovered, "blocked", f"搜狗触发验证码限流（已扫 {idx}/{len(keywords[:4])} 组，已跳过）"
                for li in soup.select("ul.news-list > li")[:6]:
                    title_el = li.select_one("h3 a")
                    account_el = li.select_one(".s-p a, .all-time-y2")
                    summary_el = li.select_one("p.txt-info")
                    title = clean(title_el)
                    account = clean(account_el)
                    summary = clean(summary_el)
                    if not title or not account:
                        continue
                    if account in known_accounts:
                        continue
                    key = (account, title)
                    if key in seen:
                        continue
                    seen.add(key)
                    href = (title_el.get("href") or "").strip() if title_el else ""
                    lead_url = f"https://weixin.sogou.com{href}" if href.startswith("/") else href
                    discovered.append({
                        "keyword": kw,
                        "account": account,
                        "title": title,
                        "summary": summary[:160],
                        "url": lead_url,
                    })
            except Exception as error:
                return discovered, "failed", f"搜狗泛扫失败（{describe_error(error)}）"
    return discovered, "ok", f"搜狗 24h 泛扫完成，发现白名单外线索 {len(discovered)} 条"
