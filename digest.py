import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import requests

from campus_digest.collect import (
    collect_feed,
    collect_manual,
    collect_shuiyuan,
    collect_sogou_discovery,
    describe_error,
    fetch,
    find_next_page_url,
    parse_website,
    read_detail,
    request_budget,
)
from campus_digest.delivery import deliver, deliver_ics_file, send_alert, valid_webhook
from campus_digest.report import (
    deadlines_fingerprint, export_deadlines_ics, is_ai_configured, order_items, publication_evidence, render,
)
from campus_digest.state import State, enqueue_slot, is_slot_done, run_lock


ROOT = Path(__file__).resolve().parent
DELIVERY_LABELS = {"missing": "无待发记录", "pending": "待发", "submitted": "已受理", "uncertain": "待核对"}
COLLECTION_BUDGET_SECONDS = 480  # 采集阶段总硬预算 8 分钟，为 AI 与推送预留充足时间
RUN_BUDGET_SECONDS = 900.0
MIN_NEW_SLOT_SECONDS = 180.0  # 给晚班官网、Feed、水源、搜狗和投递保留最小可用时间
RECENT_CACHE_TTL_SECONDS = 12 * 3600  # 近 7 天内的通知正文缓存 12 小时后复检，防同 URL 同标题修订漏抓
MAX_PAGINATE_PAGES = 5


def resolve_slot(slot_arg: str, now: datetime) -> str:
    if slot_arg in ("noon", "evening"):
        return slot_arg
    return "noon" if now.hour < 16 else "evening"


def _can_reuse_cached_detail(row, cached, now: datetime, check=None) -> bool:
    """仅当列表元数据未变、无待补附件且未超近期复检 TTL 时才复用缓存详情。"""
    if cached is None or (check and check["needs_retry"]):
        return False
    if cached.detail_status.startswith(("正文未核实", "正文区域未匹配", "正文受限")):
        return False
    if not (cached.body_text or cached.images):
        return False
    # 标题、发布日或摘要变化 -> 立即重抓详情，绝不挡住真实更正
    if row.title != cached.title:
        return False
    if row.published_at and row.published_at != cached.published_at:
        return False
    if (row.excerpt, row.location, row.event_at) != (cached.excerpt, cached.location, cached.event_at):
        return False
    # 若曾有附件提取失败，允许复抓补齐附件文本
    if any(att.get("status") == "附件待核实" for att in cached.attachments):
        return False
    # 近 7 天内的新通知，超过 12 小时复检一次，捕获同标题同 URL 的正文修订
    recent_cutoff = (now - timedelta(days=7)).date().isoformat()
    pub = cached.published_at or cached.fetched_at[:10]
    if pub >= recent_cutoff:
        last_ts = datetime.fromisoformat((check and check["checked_at"]) or cached.updated_at or cached.fetched_at)
        if (now - last_ts).total_seconds() >= RECENT_CACHE_TTL_SECONDS:
            return False
    return True


def _source_deadline(deadline, remaining_sources):
    if deadline is None:
        return None
    start = monotonic()
    return start + max(0, deadline - start) / remaining_sources


def _out_of_time(deadline):
    return deadline is not None and monotonic() >= deadline


def _collect_website(state, source, now, since, initial, deadline):
    sid = source["id"]
    checkpoint = state.page_checkpoint(sid)
    if checkpoint:
        since = min(since, checkpoint["since"])
    resume = checkpoint["next_url"] if checkpoint else None
    page_url = source["url"]
    pages = set()
    rows = {}
    problem = ""
    next_page = resume
    gap = False
    while page_url and len(pages) < MAX_PAGINATE_PAGES:
        if _out_of_time(deadline):
            problem = "达到本站时间预算"
            next_page = next_page or page_url
            break
        try:
            try:
                data, base = fetch(page_url)
            except (requests.Timeout, requests.ConnectionError):
                if deadline is not None and deadline - monotonic() < 1:
                    raise
                data, base = fetch(page_url)
            page_rows = parse_website(data, source, base, now)
        except Exception as error:
            problem = "列表读取失败，" + describe_error(error)
            next_page = next_page or page_url
            break
        pages.add(page_url)
        for row in page_rows:
            rows.setdefault(row.url, row)
        dates = [r.published_at for r in page_rows if r.published_at]
        # A pinned older announcement cannot establish the lower bound of a whole page.
        covered = bool(dates and len(dates) == len(page_rows) and max(dates) < since)
        next_page = find_next_page_url(data, base, source) if source.get("paginate") and not covered else None
        if resume and page_url == source["url"] and resume != page_url:
            next_page = resume
        if next_page in pages:
            problem = "列表翻页链接循环"
            next_page = None
        if not next_page:
            gap = bool(dates and min(dates) > since)
        page_url = next_page

    candidates = [r for r in rows.values()
                  if (not r.published_at or r.published_at >= min(since, initial))
                  and (not r.event_at or r.event_at[:10] >= now.date().isoformat())
                  and not re.search(source.get("ignore_title", r"(?!)"), r.title)]
    retries = state.pending_detail_items(sid, {r.url for r in candidates}, limit=3)
    items = []
    results = {}
    reused = pending = 0
    work = retries + candidates
    checks = {row.url: state.detail_check(sid, row.url) for row in work}
    work.sort(key=lambda row: checks[row.url]["attempted_at"] if checks[row.url] else "")
    retry_urls = {row.url for row in retries}
    for row in work:
        cached = state.get_cached_item(sid, row.url)
        if row.url not in retry_urls and _can_reuse_cached_detail(row, cached, now, checks[row.url]):
            items.append(cached)
            reused += 1
            continue
        if _out_of_time(deadline):
            pending += 1
            if row.url not in retry_urls:
                items.append(row)
            continue
        fresh = replace(row, body_text="", images=[], attachments=[], detail_status="正文未核实")
        fetched = read_detail(fresh, source)
        success = (not fetched.detail_status.startswith(("正文未核实", "正文区域未匹配", "正文受限"))
                   and not any(a.get("status") == "附件待核实" for a in fetched.attachments))
        results[row.url] = success
        pending += int(not success)
        items.append(fetched)

    status = "partial" if problem or gap or next_page or pending else "ok"
    if not pages:
        status = "deferred" if _out_of_time(deadline) and "失败" not in problem else "failed"
    detail = (f"列表可读({len(pages)}页)，共 {len(rows)} 条，候选 {len(candidates)} 条"
              f"（复用缓存 {reused}），已取正文 {sum(bool(r.body_text) for r in items)} 条")
    if problem:
        detail += "，" + problem
    if next_page or gap:
        detail += "，未覆盖到目标起点" + ("，已保存翻页断点" if next_page else "，未找到更早列表页")
    if pending:
        detail += f"，正文或附件待补抓 {pending} 条"
    state.record(sid, now, status, detail, items, since, detail_results=results, next_page=next_page)
    logging.info("%s · %s", source["name"], detail)
    return status


def collect_websites(state: State, config: dict, now: datetime, deadline: float | None = None):
    stats = Counter()
    initial = (now - timedelta(days=config["initial_lookback_days"])).date().isoformat()
    sources = config["websites"]
    for index, source in enumerate(sources):
        last = state.last_success(source["id"])
        since = (last - timedelta(hours=config["overlap_hours"])).date().isoformat() if last else initial
        end = _source_deadline(deadline, len(sources) - index)
        if end is not None:
            end = min(end, monotonic() + 45.0)
        with request_budget(end):
            status = _collect_website(state, source, now, since, initial, end)
        stats[status] += 1
    return stats


def _werss_sync_state_file() -> Path | None:
    custom_dir = os.getenv("WERSS_APP_DIR", "").strip()
    candidates = (
        [Path(custom_dir) / "data" / "sync_state.json"]
        if custom_dir
        else [
            ROOT / "we-mp-rss" / "app" / "data" / "sync_state.json",
            ROOT / "we-mp-rss" / "data" / "sync_state.json",
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _wait_for_werss_sync_if_running(deadline: float | None):
    """若本机 we-mp-rss 正在执行休眠唤醒后的补同步，礼貌等待其完成（最多 5 分钟且服从整轮预算）。"""
    state_file = _werss_sync_state_file()
    if state_file is None:
        return
    waited = False
    max_until = monotonic() + 300.0
    if deadline is not None:
        max_until = min(max_until, deadline - 20.0)
    while monotonic() < max_until:
        try:
            info = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not info.get("running"):
            if waited:
                logging.info("we-mp-rss 公众号同步已完成，继续读取最新 Feed")
            return
        import time as _time
        if _time.time() - float(info.get("started_at") or 0) > 600:
            return
        if not waited:
            logging.info("检测到 we-mp-rss 正在同步公众号，等待其完成再拉取 Feed...")
            waited = True
        sleep(5)


def collect_wechat(state: State, config: dict, now: datetime, deadline: float | None = None) -> Counter:
    sources = config["wechat"]
    stats = Counter()
    manual_issue = ""
    try:
        imported = collect_manual(ROOT / "data" / "wechat-manual.json", {src["id"] for src in sources}, now)
    except (ValueError, OSError) as error:
        imported = []
        manual_issue = f"手动导入失败（{describe_error(error)}）"
        logging.warning("%s", manual_issue)

    for index, source in enumerate(sources):
        local = [item for item in imported if item.source_id == source["id"]]
        end = _source_deadline(deadline, len(sources) - index)
        try:
            if _out_of_time(end):
                items, status, detail = [], "deferred", "达到时间预算，跳过本轮 Feed 读取"
            else:
                with request_budget(end):
                    items, status, detail = collect_feed(source, now)
        except Exception as error:
            items, status, detail = [], "failed", "Feed 读取失败，" + describe_error(error)
        auto_urls = {item.url for item in items}
        if local:
            detail += f"，手动导入 {len(local)} 条"
        if manual_issue:
            detail += f"，{manual_issue}"
        merged = {item.url: item for item in local + items}
        state.record(source["id"], now, status, detail, list(merged.values()), auto_urls=auto_urls)
        logging.info("%s · %s", source["name"], detail)
        stats[status] += 1
    return stats


def _is_collection_degraded(web: Counter, feeds: Counter, forum_status: str) -> bool:
    total = sum(web.values())
    offline = total > 0 and web["failed"] + web["deferred"] == total and forum_status != "ok"
    return offline or any(stats["deferred"] * 2 > sum(stats.values()) for stats in (web, feeds))


def save_file(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)


def parse_args():
    parser = argparse.ArgumentParser(description="交大个人情报雷达")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--once", action="store_true", help="采集并生成日报，按配置处理推送")
    actions.add_argument("--dry-run", action="store_true", help="采集并生成本地预览（不推送微信）")
    actions.add_argument("--report-only", action="store_true", help="仅从 SQLite 生成本地预览")
    actions.add_argument("--retry-delivery", action="store_true", help="重试指定日报的待发记录")
    actions.add_argument("--delivery-status", action="store_true", help="列出最近的推送记录")
    actions.add_argument("--resolve-delivery", choices=["submitted", "pending"], help="人工核对待确认状态")
    actions.add_argument("--send-test", action="store_true", help="发送一条固定文字的微信测试消息")
    parser.add_argument("--slot", choices=["auto", "noon", "evening"], default="auto",
                        help="运行班次：noon(12:30轻量抢票) / evening(20:30全量总结) / auto(按当前时间自动判断)")
    parser.add_argument("--force", action="store_true", help="即使本轮无新增也强制调用 AI 并生成/推送")
    parser.add_argument("--date", help="处理的日报 ID（如 2026-12-05-evening 或 2026-12-05）")
    parser.add_argument("--werss-app-dir", help="覆盖本地 we-mp-rss 目录（用于定位 sync_state.json）")
    parser.add_argument("--werss-base-url", help="覆盖健康告警中的 we-mp-rss 访问地址")
    args = parser.parse_args()
    if args.date and not (args.retry_delivery or args.resolve_delivery):
        parser.error("--date 仅用于 --retry-delivery 或 --resolve-delivery")
    return args


def _refresh_deadlines_ics(
    state: State,
    now: datetime,
    *,
    webhook_url: str = "",
    push_file: bool = False,
    deadline: float | None = None,
) -> None:
    """统一在日报受理/确认后原子刷新 out/deadlines.ics（含空列表清空旧文件）；
    当 DDL 发生实质变化且允许推送时，顺手通过企微群机器人发送 .ics 文件卡片；任何失败仅告警不重发日报。"""
    ics_path = ROOT / "out" / "deadlines.ics"
    future_dls: list[dict] = []
    try:
        future_dls = state.future_deadlines(now)
        export_deadlines_ics(future_dls, ics_path, now=now)
        logging.info("已刷新日历导出 %s（共 %d 条未来 DDL）", ics_path, len(future_dls))
    except OSError as exc:
        logging.warning("导出日历文件失败（%s），下次运行可重试，不影响已推送日报", type(exc).__name__)
        return

    if not push_file or not future_dls or not valid_webhook(webhook_url):
        return
    if os.getenv("MIGRATION_FREEZE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    fp = deadlines_fingerprint(future_dls)
    if not fp or fp == state.get_kv("last_ics_fingerprint"):
        return
    try:
        ics_bytes = ics_path.read_bytes()
    except OSError as exc:
        logging.warning("读取日历文件失败（%s），跳过企微文件推送", type(exc).__name__)
        return
    ok, msg = deliver_ics_file(webhook_url, ics_bytes, deadline=deadline)
    if ok:
        state.set_kv("last_ics_fingerprint", fp, now)
        logging.info("已推送更新后的日历文件卡片到企微（共 %d 条未来 DDL）", len(future_dls))
    else:
        logging.warning("推送日历文件卡片失败（%s），下次运行可重试，不影响已推送日报", msg)


def _is_production_digest_id(digest_id: str) -> bool:
    """仅正式班次日报允许附带推送日历文件，严格排除 test-*、alert-*、preview-*。"""
    return bool(digest_id) and not digest_id.startswith(("test-", "alert-", "preview-"))


def _handle_ai_health(
    state: State,
    ai_diag: dict,
    now: datetime,
    today: str,
    webhook: str,
    publish: bool,
    deadline: float | None = None,
    *,
    digest_id: str = "",
) -> None:
    """按班次幂等跟踪 AI 连续失败次数；遇到明确鉴权/额度耗尽或连续 2 个不同班次降级时发每日去重企微告警。"""
    if not publish or not ai_diag.get("attempted"):
        return
    streak = state.record_ai_result(digest_id, bool(ai_diag.get("ok")), now)
    if ai_diag.get("ok"):
        return
    is_auth_quota = bool(ai_diag.get("auth_or_quota_error"))
    if not (is_auth_quota or streak >= 2) or not valid_webhook(webhook):
        return
    reason = (
        "鉴权失败或免费额度已用尽（请检查百炼/API 控制台 Key 与额度状态）"
        if is_auth_quota
        else f"已连续 {streak} 个班次调用失败并降级为本地简版"
    )
    engine = ai_diag.get("engine") or "LLM"
    err = ai_diag.get("error") or "unknown"
    logging.warning("AI 引擎运维告警：%s · %s · %s", engine, err, reason)
    send_alert(
        state,
        f"alert-ai-{today}",
        f"交大情报雷达 AI 告警（{today}）",
        (
            f"⚠️ 交大情报雷达 AI 引擎告警（{today}）\n\n"
            f"引擎：{engine}\n"
            f"异常：{err}\n"
            f"说明：{reason}\n\n"
            f"本轮已自动降级为本地简版推送，不影响基础校园通知送达。"
        ),
        webhook,
        deadline=deadline,
    )


def attempt(state: State, digest_id: str, webhook_url: str, now: datetime, *, manual_retry: bool = False,
            deadline: float | None = None, push_ics: bool = False) -> int:
    if not valid_webhook(webhook_url):
        logging.error("请在 .env 中填写企业微信群机器人 WECOM_WEBHOOK（https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...）")
        return 2
    result = deliver(state, digest_id, webhook_url, manual_retry=manual_retry, deadline=deadline)
    delivery = state.delivery(digest_id)
    detail = delivery["detail"] if delivery else ""
    logging.info("%s · %s · %s", digest_id, DELIVERY_LABELS[result], detail)
    if result == "submitted":
        _refresh_deadlines_ics(
            state, now,
            webhook_url=webhook_url,
            push_file=bool(push_ics and _is_production_digest_id(digest_id)),
            deadline=deadline,
        )
        return 0
    return 2


def run_slot(args, config: dict, now: datetime, state: State, slot: str, digest_id: str,
             *, deadline: float | None = None) -> int:
    slot_deadline = monotonic() + RUN_BUDGET_SECONDS if deadline is None else deadline
    today = now.date().isoformat()
    slot_cfg = config.get("slots", {}).get(slot, {})
    webhook = os.getenv("WECOM_WEBHOOK", "").strip()

    publish = args.once and config["publish_enabled"]
    push_ics = bool(publish and config.get("push_ics_file", True) and _is_production_digest_id(digest_id))
    existing = state.delivery(digest_id) if publish else None
    if existing:
        if existing["status"] == "submitted":
            state.commit_digest_meta(digest_id, now)
            _refresh_deadlines_ics(state, now, webhook_url=webhook, push_file=push_ics, deadline=slot_deadline)
            logging.info("%s 已受理，本班次跳过重复推送", digest_id)
            return 0
        return attempt(state, digest_id, webhook, now, deadline=slot_deadline, push_ics=push_ics)

    degraded = False
    shuiyuan_topics: list[dict] = []
    shuiyuan_status = ""
    sogou_leads: list[dict] = []
    sogou_status = ""

    if not args.report_only:
        deadline = min(monotonic() + COLLECTION_BUDGET_SECONDS, slot_deadline - 60.0)
        include_sy = slot_cfg.get("include_shuiyuan", slot == "evening")
        include_sg = slot_cfg.get("include_sogou", slot == "evening") and config.get("sogou_enabled", True)
        # Keep time for the local feeds and evening-only sources even when a website stalls.
        sogou_reserve = 30 if include_sg else 0
        forum_reserve = 75 if include_sy else 0
        feed_deadline = deadline - forum_reserve - sogou_reserve
        web = collect_websites(state, config, now, deadline=feed_deadline - 40)
        _wait_for_werss_sync_if_running(feed_deadline)
        feeds = collect_wechat(state, config, now, deadline=feed_deadline)
        configured_wx_ids = [s["id"] for s in config["wechat"] if os.getenv(s["feed_env"], "").strip()]

        alert_days = int(config.get("zero_wechat_alert_days", 2))
        health_issue = state.wechat_health_issue(configured_wx_ids, now, alert_days=alert_days)
        if health_issue:
            logging.warning("公众号健康告警：%s", health_issue)
            if publish and valid_webhook(webhook):
                alert_id = f"alert-{today}"
                werss_url = os.getenv("WERSS_BASE_URL", "http://127.0.0.1:8001").strip().rstrip("/") or "http://127.0.0.1:8001"
                send_alert(
                    state, alert_id,
                    f"交大情报雷达告警（{today}）",
                    f"⚠️ 交大情报雷达告警（{today}）：公众号抓取异常\n\n{health_issue}\n\n请打开 {werss_url} 检查 we-mp-rss 状态并重新扫码。",
                    webhook, deadline=feed_deadline,
                )

        forum_status = "skipped"
        if include_sy and monotonic() < deadline - sogou_reserve:
            max_topics = int(config.get("shuiyuan_max_topics", 12))
            raw_sy, forum_status, shuiyuan_status = collect_shuiyuan(now, max_topics=max_topics, deadline=deadline - sogou_reserve)
            shuiyuan_topics = [t for t in raw_sy if not state.is_seen("shuiyuan", str(t["id"]))]
            logging.info("水源今日爆贴 · %s（未报新帖 %d 条）", shuiyuan_status, len(shuiyuan_topics))

        if include_sg and monotonic() < deadline:
            known_accounts = {src["name"] for src in config["wechat"]}
            raw_sg, _, sogou_status = collect_sogou_discovery(
                config.get("sogou_keywords", []), known_accounts, deadline=deadline
            )
            sogou_leads = [l for l in raw_sg if not state.is_seen("sogou", f"{l['account']}::{l['title']}")]
            logging.info("搜狗 24h 泛扫 · %s（未报新线索 %d 条）", sogou_status, len(sogou_leads))

        # 合盖唤醒时校园网可能比本机 Feed 晚恢复。全站失败才复查，先取首站，仍离线就停。
        sites = config["websites"]
        if sites and Counter(web)["failed"] == len(sites) and deadline - monotonic() >= 15:
            retry_end = min(deadline, monotonic() + 60)
            logging.info("%s 官网全部失败，其他来源采集后复查 %s", digest_id, sites[0]["name"])
            first = collect_websites(state, dict(config, websites=sites[:1]), now,
                                     deadline=min(retry_end, monotonic() + 10))
            if first["ok"] or first["partial"]:
                web = first + collect_websites(state, dict(config, websites=sites[1:]), now, deadline=retry_end)
                logging.info("%s 官网复查完成，%s", digest_id, web)

        degraded = _is_collection_degraded(Counter(web), Counter(feeds), forum_status)
        if degraded:
            logging.warning("%s 采集降级，官网 %s，公众号 %s，水源 %s", digest_id, web, feeds, forum_status)

    def finish_empty():
        if degraded:
            logging.error("%s 采集严重异常且无可刊发内容，保留待办", digest_id)
            if publish and valid_webhook(webhook) and slot_deadline - monotonic() >= 2:
                try:
                    send_alert(state, f"alert-collect-{today}", "交大情报雷达采集异常",
                               f"{digest_id} 外部来源不可用或采集超时，暂无可刊发内容，班次已保留待补跑。",
                               webhook, deadline=slot_deadline)
                except Exception as error:
                    logging.warning("采集异常告警未送达（%s）", type(error).__name__)
            return 2
        logging.info("%s 本班次无可刊发的新内容，跳过推送", digest_id)
        if publish:
            _refresh_deadlines_ics(state, now, webhook_url=webhook, push_file=push_ics, deadline=slot_deadline)
        return 0

    ai_ready = not args.report_only and is_ai_configured(config)
    pending_groups = order_items(state, config, now, include_poster_retry=ai_ready)
    if (
        not pending_groups and not shuiyuan_topics and not sogou_leads
        and not args.dry_run and not args.report_only and not args.force
    ):
        return finish_empty()

    ocr_attempted: list = []
    ocr_dismissed: list = []
    published_items: list = []
    ai_diag: dict = {}
    title, markdown, items, meta_seen, poster_pending, ocr_done = render(
        state, config, now,
        use_model=not args.report_only,
        slot=slot,
        shuiyuan_topics=shuiyuan_topics,
        sogou_leads=sogou_leads,
        shuiyuan_status=shuiyuan_status,
        sogou_status=sogou_status,
        deadline=slot_deadline,
        ocr_attempted_out=ocr_attempted,
        ocr_dismissed_out=ocr_dismissed,
        published_items_out=published_items,
        ai_diag_out=ai_diag,
    )
    if publish and ocr_attempted:
        state.record_poster_attempts(ocr_attempted, now)
    if publish and ocr_dismissed:
        state.dismiss_poster_pending(ocr_dismissed, now)
    _handle_ai_health(state, ai_diag, now, today, webhook, publish, deadline=slot_deadline, digest_id=digest_id)
    if publish and not args.force and not (published_items or ocr_done or meta_seen.get("shuiyuan") or meta_seen.get("sogou")):
        return finish_empty()
    path = ROOT / "out" / (f"{digest_id}.txt" if publish else f"{digest_id}.preview.txt")
    save_file(path, markdown)
    if publish and published_items:
        meta_seen["publication_evidence"] = publication_evidence(published_items, now)
    state.save_digest(
        digest_id if publish else f"preview-{digest_id}",
        title, markdown, items, queue=publish, meta_seen=meta_seen,
        poster_pending=poster_pending, ocr_done=ocr_done,
        published_items=published_items if publish else None,
    )
    logging.info("本地报告 %s", path)
    if not publish:
        return 0
    return attempt(state, digest_id, webhook, now, deadline=slot_deadline, push_ics=push_ics)


def _migration_blocks(args) -> bool:
    frozen = os.getenv("MIGRATION_FREEZE", "").strip().lower() in {"1", "true", "yes", "on"}
    if frozen and (args.once or args.send_test or args.retry_delivery):
        logging.error("已启用 MIGRATION_FREEZE，禁止 --once、--send-test 与 --retry-delivery")
        return True
    return False


def run(args, config: dict, now: datetime, state: State, *, deadline: float | None = None):
    deadline = monotonic() + RUN_BUDGET_SECONDS if deadline is None else deadline
    today = now.date().isoformat()
    slot = resolve_slot(args.slot, now)
    webhook = os.getenv("WECOM_WEBHOOK", "").strip()
    digest_id = args.date if args.date else f"{today}-{slot}"

    if args.delivery_status:
        for row in state.outstanding():
            print(row["digest_id"], DELIVERY_LABELS[row["status"]], row["detail"], f"尝试 {row['attempts']} 次")
        return 0
    if args.resolve_delivery:
        state.resolve(digest_id, args.resolve_delivery, submitted_at=now)
        if args.resolve_delivery == "submitted":
            _refresh_deadlines_ics(
                state, now,
                webhook_url=webhook,
                push_file=bool(
                    _is_production_digest_id(digest_id)
                    and config.get("publish_enabled")
                    and config.get("push_ics_file", True)
                ),
                deadline=deadline,
            )
        logging.info("%s · 人工核对为%s", digest_id, DELIVERY_LABELS[args.resolve_delivery])
        return 0
    if _migration_blocks(args):
        return 2
    if args.send_test:
        probe = f"test-{today}"
        if not state.delivery(probe):
            state.save_digest(
                probe,
                "交大情报雷达测试",
                f"📡 交大个人情报雷达测试消息（{now:%Y-%m-%d %H:%M}）\n企业微信群机器人纯文本直连通道正常！",
                [],
                queue=True,
            )
        return attempt(state, probe, webhook, now, deadline=deadline, push_ics=False)
    if args.retry_delivery:
        return attempt(
            state, digest_id, webhook, now, manual_retry=True, deadline=deadline,
            push_ics=bool(
                _is_production_digest_id(digest_id)
                and config.get("publish_enabled")
                and config.get("push_ics_file", True)
            ),
        )

    if not (args.once and config["publish_enabled"]):
        return run_slot(args, config, now, state, slot, digest_id, deadline=deadline)

    # 正式班次：持续消费持久待办队列，仅在 rc == 0（投递成功或确无新增）时结单
    overall_rc = 0
    visited: set[str] = set()
    while True:
        queued = [r for r in state.pending_slots() if r["digest_id"] not in visited]
        if not queued:
            break
        for row in queued:
            q_id, q_slot = row["digest_id"], row["slot"]
            delivery = state.delivery(q_id)
            if not delivery or delivery["status"] == "submitted":
                age = now - datetime.fromisoformat(row["enqueued_at"])
                if age > timedelta(hours=36):
                    if delivery:
                        state.commit_digest_meta(q_id, now)
                    logging.warning("归档超过 36 小时且无未决投递的班次 %s", q_id)
                    state.complete_slot(q_id)
                    continue
            minimum = 20.0 if delivery else MIN_NEW_SLOT_SECONDS
            if deadline - monotonic() < minimum:
                logging.warning("本次进程时间预算不足，剩余班次继续保留待办")
                return 2
            visited.add(q_id)
            logging.info("执行班次：%s (%s)", q_id, q_slot)
            try:
                rc = run_slot(args, config, now, state, q_slot, q_id, deadline=deadline)
            except (OSError, ValueError, sqlite3.Error) as error:
                logging.error("班次 %s 保留待办（%s）", q_id, type(error).__name__)
                rc = 2
            if rc == 0:
                state.complete_slot(q_id)
            else:
                overall_rc = rc
    return overall_rc


def run_with_slot_handoff(
    directory: Path,
    digest_id: str,
    slot: str,
    now: datetime,
    execute_fn,
    *,
    is_once: bool,
    retry_interval: float = 2.0,
    max_wait: float = 180.0,
) -> int:
    """争锁前入队；若锁忙则等待并重试接手，彻底消除“前进程查空释放锁、后进程退出丢班”竞态窗口。"""
    if is_once:
        enqueue_slot(directory, digest_id, slot, now)

    wait_until = monotonic() + max_wait
    while True:
        with run_lock(directory) as acquired:
            if acquired:
                return execute_fn()
        if not is_once:
            logging.warning("运行锁忙，本次操作未执行")
            return 1
        if is_slot_done(directory, digest_id):
            logging.info("班次 %s 已由持锁进程顺序完成", digest_id)
            return 0
        if monotonic() >= wait_until:
            logging.warning("等待运行锁超时，班次 %s 保留在待办队列等待下次补跑", digest_id)
            return 1
        sleep(min(retry_interval, max(0, wait_until - monotonic())))


def main() -> int:
    deadline = monotonic() + RUN_BUDGET_SECONDS
    args = parse_args()
    load_dotenv(ROOT / ".env", interpolate=False)
    if getattr(args, "werss_app_dir", None):
        os.environ["WERSS_APP_DIR"] = args.werss_app_dir
    if getattr(args, "werss_base_url", None):
        os.environ["WERSS_BASE_URL"] = args.werss_base_url
    config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8-sig"))
    if _migration_blocks(args):
        return 2
    publish_env = os.getenv("PUBLISH_ENABLED", "").strip().lower()
    if publish_env in {"1", "true", "yes", "on"}:
        config["publish_enabled"] = True
    elif publish_env in {"0", "false", "no", "off"}:
        config["publish_enabled"] = False
    now = datetime.now(ZoneInfo(config["timezone"]))
    if sys.stdout.encoding:
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.stderr.encoding:
        sys.stderr.reconfigure(errors="backslashreplace")
    logdir = ROOT / "logs"
    logdir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(logdir / f"{now.date().isoformat()}.log", encoding="utf-8"),
        ],
    )
    directory = ROOT / "data"
    slot = resolve_slot(args.slot, now)
    digest_id = f"{now.date().isoformat()}-{slot}"

    def execute_locked() -> int:
        with State(directory, poster_text_threshold=int(config.get("poster_text_threshold", 150))) as state:
            return run(args, config, now, state, deadline=deadline)

    try:
        return run_with_slot_handoff(
            directory, digest_id, slot, now, execute_locked, is_once=args.once and config["publish_enabled"]
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.error("运行失败（%s）", type(error).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
