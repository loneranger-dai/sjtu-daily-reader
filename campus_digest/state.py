from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

from .types import Item, deadline_expired
from .collect import FEED_COVER_ONLY, is_poster_candidate
from .report import publication_evidence
from .delivery import URL_TOKEN_PATTERN, _map_items_to_chunks, _map_meta_to_chunks, _sogou_refs


@contextmanager
def run_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "run-lock.sqlite", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                yield False
                return
            raise
        yield True


def enqueue_slot(directory: Path, digest_id: str, slot: str, now: datetime):
    """在争抢运行锁前将班次写入持久待办队列，防止休眠补跑双班冲突时丢班。"""
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "digest.sqlite", timeout=5)) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS slot_queue (
                digest_id TEXT PRIMARY KEY,
                slot TEXT NOT NULL,
                enqueued_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            )"""
        )
        with db:
            db.execute(
                """INSERT INTO slot_queue(digest_id, slot, enqueued_at, status)
                   VALUES (?, ?, ?, 'pending')
                   ON CONFLICT(digest_id) DO UPDATE SET status='pending', enqueued_at=excluded.enqueued_at
                   WHERE slot_queue.status != 'done'""",
                (digest_id, slot, now.isoformat()),
            )


def is_slot_done(directory: Path, digest_id: str) -> bool:
    db_path = directory / "digest.sqlite"
    if not db_path.is_file():
        return False
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        try:
            row = db.execute("SELECT status FROM slot_queue WHERE digest_id=?", (digest_id,)).fetchone()
            return bool(row and row[0] == "done")
        except sqlite3.OperationalError:
            return False


class State:
    def __init__(self, directory: Path, *, poster_text_threshold: int = 150):
        self.poster_text_threshold = poster_text_threshold
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "digest.sqlite", timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS source_runs (
                id INTEGER PRIMARY KEY,
                source_id TEXT NOT NULL, attempted_at TEXT NOT NULL,
                status TEXT NOT NULL, detail TEXT NOT NULL, count INTEGER NOT NULL,
                requested_since TEXT,
                auto_new_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS source_runs_source ON source_runs(source_id, id);
            CREATE TABLE IF NOT EXISTS page_checkpoints (
                source_id TEXT PRIMARY KEY, next_url TEXT NOT NULL, since TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS detail_checks (
                source_id TEXT NOT NULL, url TEXT NOT NULL, attempted_at TEXT NOT NULL,
                checked_at TEXT, needs_retry INTEGER NOT NULL, PRIMARY KEY(source_id, url)
            );
            CREATE TABLE IF NOT EXISTS manual_only_items (
                source_id TEXT NOT NULL, url TEXT NOT NULL, PRIMARY KEY(source_id, url)
            );
            CREATE TABLE IF NOT EXISTS items (
                source_id TEXT NOT NULL, url TEXT NOT NULL, version TEXT NOT NULL,
                article TEXT NOT NULL, PRIMARY KEY (source_id, url)
            );
            CREATE TABLE IF NOT EXISTS digests (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, markdown TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                digest_id TEXT PRIMARY KEY REFERENCES digests(id),
                status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS digest_items (
                digest_id TEXT REFERENCES digests(id),
                source_id TEXT NOT NULL, url TEXT NOT NULL, version TEXT NOT NULL,
                PRIMARY KEY (digest_id, source_id, url)
            );
            CREATE TABLE IF NOT EXISTS outbox_chunks (
                digest_id TEXT NOT NULL REFERENCES digests(id),
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                detail TEXT NOT NULL DEFAULT '',
                item_keys TEXT NOT NULL DEFAULT '[]',
                meta_keys TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (digest_id, chunk_index)
            );
            CREATE TABLE IF NOT EXISTS slot_queue (
                digest_id TEXT PRIMARY KEY,
                slot TEXT NOT NULL,
                enqueued_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE TABLE IF NOT EXISTS seen_meta (
                kind TEXT NOT NULL,
                item_key TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                PRIMARY KEY (kind, item_key)
            );
            CREATE TABLE IF NOT EXISTS deadlines (
                deadline_key TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                due_date TEXT NOT NULL,
                due_display TEXT NOT NULL,
                url TEXT NOT NULL,
                source_name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deadline_receipts (
                deadline_key TEXT PRIMARY KEY,
                outbox_sequence INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS digest_meta (
                digest_id TEXT PRIMARY KEY REFERENCES digests(id),
                meta_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS poster_pending (
                source_id TEXT NOT NULL,
                url TEXT NOT NULL,
                version TEXT NOT NULL,
                marked_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_tried_at TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY (source_id, url)
            );
            CREATE TABLE IF NOT EXISTS poster_receipts (
                source_id TEXT NOT NULL, url TEXT NOT NULL, outbox_sequence INTEGER NOT NULL,
                PRIMARY KEY (source_id, url)
            );
            CREATE TABLE IF NOT EXISTS runtime_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reported_snapshots (
                digest_id TEXT NOT NULL REFERENCES digests(id),
                source_id TEXT NOT NULL,
                url TEXT NOT NULL,
                version TEXT NOT NULL,
                title TEXT NOT NULL,
                published_at TEXT NOT NULL DEFAULT '',
                submitted_at TEXT,
                PRIMARY KEY (digest_id, source_id, url)
            );
            CREATE INDEX IF NOT EXISTS reported_snapshots_sub ON reported_snapshots(submitted_at);
        """)
        self._migrate()

    def _migrate(self):
        """平滑迁移旧库缺列，确保线上已有 digest.sqlite 无缝升级。"""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            sr_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(source_runs)")}
            if "requested_since" not in sr_cols:
                self.db.execute("ALTER TABLE source_runs ADD COLUMN requested_since TEXT")
            if "auto_new_count" not in sr_cols:
                self.db.execute("ALTER TABLE source_runs ADD COLUMN auto_new_count INTEGER NOT NULL DEFAULT 0")
            oc_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(outbox_chunks)")}
            if "item_keys" not in oc_cols:
                self.db.execute("ALTER TABLE outbox_chunks ADD COLUMN item_keys TEXT NOT NULL DEFAULT '[]'")
            if "meta_keys" not in oc_cols:
                self.db.execute("ALTER TABLE outbox_chunks ADD COLUMN meta_keys TEXT NOT NULL DEFAULT '[]'")
            user_ver = self.db.execute("PRAGMA user_version").fetchone()[0]
            if "item_keys" not in oc_cols or user_ver < 1:
                for digest_id, markdown in self.db.execute(
                    "SELECT id, markdown FROM digests WHERE id IN (SELECT digest_id FROM outbox_chunks)"
                ):
                    chunks = self.get_chunks(digest_id)
                    mapping = _map_items_to_chunks(
                        [r["content"] for r in chunks], self.digest_items_list(digest_id), legacy_markdown=markdown
                    )
                    self.db.executemany(
                        "UPDATE outbox_chunks SET item_keys=? WHERE digest_id=? AND chunk_index=?",
                        ((json.dumps(keys), digest_id, row["chunk_index"]) for row, keys in zip(chunks, mapping)),
                    )
            # v2 的搜狗子串匹配可能误绑分片。按原始正文重算，保留每段回执。
            if "meta_keys" not in oc_cols or user_ver < 3:
                for digest_id, markdown in self.db.execute(
                    "SELECT id, markdown FROM digests WHERE id IN (SELECT digest_id FROM outbox_chunks)"
                ):
                    meta_dict = self.digest_meta_dict(digest_id)
                    chunks = self.get_chunks(digest_id)
                    meta_mapping = _map_meta_to_chunks(
                        [r["content"] for r in chunks], meta_dict, legacy_markdown=markdown
                    )
                    self.db.executemany(
                        "UPDATE outbox_chunks SET meta_keys=? WHERE digest_id=? AND chunk_index=?",
                        ((json.dumps(keys, ensure_ascii=False), digest_id, row["chunk_index"])
                         for row, keys in zip(chunks, meta_mapping)),
                    )
                if user_ver < 3:
                    self.db.execute("PRAGMA user_version=3")
            pp_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(poster_pending)")}
            if "attempts" not in pp_cols:
                self.db.execute("ALTER TABLE poster_pending ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "last_tried_at" not in pp_cols:
                self.db.execute("ALTER TABLE poster_pending ADD COLUMN last_tried_at TEXT")
            if "status" not in pp_cols:
                self.db.execute("ALTER TABLE poster_pending ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            meta_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(digest_meta)")}
            if "poster_json" not in meta_cols:
                self.db.execute("ALTER TABLE digest_meta ADD COLUMN poster_json TEXT NOT NULL DEFAULT '{}'")
            if "applied" not in meta_cols:
                self.db.execute("ALTER TABLE digest_meta ADD COLUMN applied INTEGER NOT NULL DEFAULT 0")
            for digest_id, in self.db.execute(
                """SELECT m.digest_id FROM digest_meta m JOIN outbox o USING(digest_id)
                   WHERE o.status='submitted' AND m.applied=0 ORDER BY o.rowid"""
            ).fetchall():
                self._apply_digest_meta(digest_id, datetime.now().astimezone())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def get_cached_item(self, source_id: str, url: str) -> Item | None:
        row = self.db.execute(
            "SELECT article FROM items WHERE source_id=? AND url=?", (source_id, url)
        ).fetchone()
        return Item(**json.loads(row["article"])) if row else None

    def pending_detail_items(self, source_id: str, exclude_urls: set[str] | None = None, limit: int = 3) -> list[Item]:
        """先排除本轮已处理 URL，再按最早尝试优先取出可恢复的正文失败条目进行独立补抓。"""
        exclude_urls = exclude_urls or set()
        params: list = [source_id]
        exclude_sql = ""
        if exclude_urls:
            placeholders = ",".join("?" for _ in exclude_urls)
            exclude_sql = f" AND i.url NOT IN ({placeholders})"
            params.extend(exclude_urls)
        params.append(limit)
        rows = self.db.execute(
            f"""SELECT article FROM items i LEFT JOIN detail_checks c USING(source_id,url)
                WHERE i.source_id=?
                  AND (
                      c.needs_retry = 1
                      OR json_extract(article, '$.detail_status') LIKE '正文未核实%'
                      OR json_extract(article, '$.detail_status') LIKE '正文区域未匹配%'
                      OR json_extract(article, '$.detail_status') LIKE '正文受限%'
                      OR EXISTS (SELECT 1 FROM json_each(article, '$.attachments') a
                                 WHERE json_extract(a.value, '$.status') = '附件待核实')
                  ){exclude_sql}
                ORDER BY COALESCE(c.attempted_at, json_extract(article, '$.fetched_at')), i.url
                LIMIT ?""",
            params,
        ).fetchall()
        return [Item(**json.loads(r["article"])) for r in rows]

    def page_checkpoint(self, source):
        return self.db.execute("SELECT next_url, since FROM page_checkpoints WHERE source_id=?", (source,)).fetchone()

    def detail_check(self, source, url):
        return self.db.execute("SELECT attempted_at, checked_at, needs_retry FROM detail_checks WHERE source_id=? AND url=?",
                               (source, url)).fetchone()

    def record(self, source: str, now: datetime, status: str, detail: str,
               items: list[Item], since: str | None = None, auto_urls: set[str] | None = None,
               detail_results: dict[str, bool] | None = None, next_page: str | None = None):
        auto_new = 0
        with self.db:
            if detail_results is not None:
                if next_page:
                    self.db.execute("INSERT OR REPLACE INTO page_checkpoints VALUES (?,?,?)", (source, next_page, since))
                else:
                    self.db.execute("DELETE FROM page_checkpoints WHERE source_id=?", (source,))
                for url, success in detail_results.items():
                    self.db.execute(
                        """INSERT INTO detail_checks VALUES(?,?,?,?,?) ON CONFLICT(source_id,url)
                           DO UPDATE SET attempted_at=excluded.attempted_at, needs_retry=excluded.needs_retry,
                             checked_at=COALESCE(excluded.checked_at, detail_checks.checked_at)""",
                        (source, url, now.isoformat(), now.isoformat() if success else None, int(not success)))
            for item in items:
                previous = self.db.execute(
                    "SELECT * FROM items WHERE source_id=? AND url=?", (item.source_id, item.url)
                ).fetchone()
                is_auto = (auto_urls is None) or (item.url in auto_urls)
                if is_auto:
                    manual_only = (auto_urls is not None and self.db.execute(
                        "DELETE FROM manual_only_items WHERE source_id=? AND url=?", (source, item.url)
                    ).rowcount > 0)
                    auto_new += int(previous is None or manual_only)
                elif previous is None:
                    self.db.execute("INSERT OR IGNORE INTO manual_only_items VALUES(?,?)", (source, item.url))
                if previous:
                    old = Item(**json.loads(previous["article"]))
                    item.fetched_at = old.fetched_at
                    item.published_at = item.published_at or old.published_at
                    if (item.detail_status == FEED_COVER_ONLY and old.body_text
                            and (item.title, item.published_at) == (old.title, old.published_at)):
                        item = old
                    incomplete = auto_urls is not None or item.detail_status.startswith(
                        ("正文未核实", "正文区域未匹配", "正文受限"))
                    if (old.body_text or old.images) and not item.body_text and not item.images and incomplete:
                        item.body_text = old.body_text
                        item.attachments = old.attachments
                        item.images = old.images
                        item.detail_status += "，使用缓存正文"
                    elif old.attachments and item.attachments:
                        old_att_map = {a.get("url"): a for a in old.attachments if a.get("url")}
                        for att in item.attachments:
                            cached = old_att_map.get(att.get("url"))
                            if cached and cached.get("text") and not att.get("text"):
                                att["text"] = cached["text"]
                                att["status"] = cached.get("status", "已提取部分文字")
                    item.updated_at = old.updated_at if previous["version"] == item.hash else now.isoformat()
                self.db.execute(
                    "INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?)",
                    (item.source_id, item.url, item.hash, json.dumps(asdict(item), ensure_ascii=False)),
                )
                if not is_poster_candidate(item, self.poster_text_threshold):
                    self.db.execute(
                        "DELETE FROM poster_pending WHERE source_id=? AND url=?",
                        (item.source_id, item.url),
                    )
            self.db.execute(
                """INSERT INTO source_runs(source_id, attempted_at, status, detail, count, requested_since, auto_new_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (source, now.isoformat(), status, detail, len(items), since, auto_new),
            )

    def last_success(self, source: str) -> datetime | None:
        row = self.db.execute(
            """SELECT attempted_at FROM source_runs
               WHERE source_id=? AND status='ok' ORDER BY id DESC LIMIT 1""", (source,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def latest_run(self, source: str):
        return self.db.execute(
            "SELECT * FROM source_runs WHERE source_id=? ORDER BY id DESC LIMIT 1", (source,)
        ).fetchone()

    def items(self) -> list[Item]:
        return [Item(**json.loads(row[0])) for row in self.db.execute("SELECT article FROM items")]

    def has_reported(self, item: Item, any_version: bool = False) -> bool:
        """按条目实际所在段判断已报状态：整单已受理，或条目所属具体段为 submitted/uncertain 时视为已处理；
        若条目仅落在从未发出的 pending 段，则不被错误排除。"""
        rows = self.db.execute(
            """SELECT d.digest_id, d.version, o.status AS outbox_status
               FROM digest_items d JOIN outbox o ON d.digest_id=o.digest_id
               WHERE d.source_id=? AND d.url=?
               ORDER BY d.rowid DESC""",
            (item.source_id, item.url),
        ).fetchall()
        for row in rows:
            status = row["outbox_status"]
            effective = False
            if status == "submitted":
                effective = True
            elif status in ("pending", "uncertain"):
                chunks = self.db.execute(
                    "SELECT status, item_keys FROM outbox_chunks WHERE digest_id=?",
                    (row["digest_id"],),
                ).fetchall()
                # 老版整条推送没有分段回执，未知结果同样需要人工核对。
                effective = status == "uncertain" and not chunks
                for c in chunks:
                    if c["status"] not in ("submitted", "uncertain"):
                        continue
                    try:
                        keys = json.loads(c["item_keys"] or "[]")
                    except ValueError:
                        keys = []
                    if [item.source_id, item.url, row["version"]] in keys:
                        effective = True
                        break
            if effective:
                return True if any_version else (row["version"] == item.hash)
        return False

    def save_digest(self, digest_id: str, title: str, markdown: str, items: list[Item],
                    queue: bool, meta_seen: dict | None = None, *, poster_pending=(), ocr_done=(),
                    published_items=None):
        with self.db:
            self.db.execute(
                """INSERT INTO digests VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE
                   SET title=excluded.title, markdown=excluded.markdown""", (digest_id, title, markdown)
            )
            if meta_seen is not None or poster_pending or ocr_done:
                poster = {key: [[it.source_id, it.url, it.hash] for it in items_to_apply]
                          for key, items_to_apply in (("pending", poster_pending), ("done", ocr_done))}
                self.db.execute(
                    """INSERT INTO digest_meta(digest_id, meta_json, poster_json) VALUES (?, ?, ?)
                       ON CONFLICT(digest_id) DO UPDATE SET meta_json=excluded.meta_json, poster_json=excluded.poster_json""",
                    (digest_id, json.dumps(meta_seen or {}, ensure_ascii=False), json.dumps(poster)),
                )
            if queue:
                self.db.execute("INSERT OR IGNORE INTO outbox(digest_id,status) VALUES (?, 'pending')", (digest_id,))
                self.db.executemany(
                    "INSERT OR REPLACE INTO digest_items VALUES (?, ?, ?, ?)",
                    ((digest_id, item.source_id, item.url, item.hash) for item in items),
                )
                if published_items is not None:
                    self.db.execute("DELETE FROM reported_snapshots WHERE digest_id=?", (digest_id,))
                    self.db.executemany(
                        """INSERT OR REPLACE INTO reported_snapshots(
                               digest_id, source_id, url, version, title, published_at, submitted_at
                           ) VALUES (?, ?, ?, ?, ?, ?, NULL)""",
                        (
                            (digest_id, it.source_id, it.url, it.hash, it.title, it.published_at or "")
                            for it in published_items
                        ),
                    )

    def digest_items_list(self, digest_id: str):
        return self.db.execute(
            "SELECT source_id, url, version FROM digest_items WHERE digest_id=?", (digest_id,)
        ).fetchall()

    def digest_meta_dict(self, digest_id: str) -> dict:
        row = self.db.execute("SELECT meta_json FROM digest_meta WHERE digest_id=?", (digest_id,)).fetchone()
        if not row or not row["meta_json"]:
            return {}
        try:
            parsed = json.loads(row["meta_json"])
            if not isinstance(parsed, dict):
                return {}
            if parsed.get("sogou") and "sogou_refs" not in parsed:
                digest = self.db.execute("SELECT markdown FROM digests WHERE id=?", (digest_id,)).fetchone()
                if digest:
                    parsed["sogou_refs"] = _sogou_refs(parsed, digest["markdown"])
            return parsed
        except ValueError:
            return {}

    def commit_digest_meta(self, digest_id: str, now: datetime):
        with self.db:
            self._apply_digest_meta(digest_id, now)

    def _apply_digest_meta(self, digest_id: str, now: datetime):
        row = self.db.execute(
            """SELECT m.*, o.rowid AS sequence FROM digest_meta m JOIN outbox o USING(digest_id)
               WHERE digest_id=? AND status='submitted' AND applied=0""", (digest_id,)
        ).fetchone()
        if not row:
            return
        meta = json.loads(row["meta_json"])
        for kind, keys in meta.items():
            if kind == "deadlines":
                if isinstance(keys, list):
                    self._upsert_deadlines_in_tx(keys, now, sequence=row["sequence"])
            elif kind in ("shuiyuan", "sogou") and isinstance(keys, list) and keys:
                self.db.executemany(
                    "INSERT OR IGNORE INTO seen_meta VALUES (?, ?, ?)",
                    ((kind, str(key), now.isoformat()) for key in keys),
                )
        poster = json.loads(row["poster_json"])
        for action in ("pending", "done"):
            for source, url, version in poster.get(action, []):
                changed = self.db.execute(
                    """INSERT INTO poster_receipts VALUES (?, ?, ?)
                       ON CONFLICT(source_id,url) DO UPDATE SET outbox_sequence=excluded.outbox_sequence
                       WHERE poster_receipts.outbox_sequence<=excluded.outbox_sequence""",
                    (source, url, row["sequence"]),
                )
                if not changed.rowcount:
                    continue
                if action == "pending":
                    self.db.execute(
                        """INSERT INTO poster_pending(source_id, url, version, marked_at, attempts, last_tried_at, status)
                           VALUES (?, ?, ?, ?, 0, NULL, 'pending')
                           ON CONFLICT(source_id, url) DO UPDATE SET
                             version=excluded.version,
                             marked_at=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.marked_at ELSE excluded.marked_at END,
                             attempts=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.attempts ELSE 0 END,
                             last_tried_at=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.last_tried_at ELSE NULL END,
                             status=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.status ELSE 'pending' END""",
                        (source, url, version, now.isoformat()),
                    )
                else:
                    self.db.execute(
                        "DELETE FROM poster_pending WHERE source_id=? AND url=? AND version=?",
                        (source, url, version),
                    )
        self.db.execute("UPDATE digest_meta SET applied=1 WHERE digest_id=?", (digest_id,))

    def mark_poster_pending(self, items: list[Item], now: datetime):
        if not items:
            return
        with self.db:
            self.db.executemany(
                """INSERT INTO poster_pending(source_id, url, version, marked_at, attempts, last_tried_at, status)
                   VALUES (?, ?, ?, ?, 0, NULL, 'pending')
                   ON CONFLICT(source_id, url) DO UPDATE SET
                     version=excluded.version,
                     marked_at=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.marked_at ELSE excluded.marked_at END,
                     attempts=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.attempts ELSE 0 END,
                     last_tried_at=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.last_tried_at ELSE NULL END,
                     status=CASE WHEN poster_pending.version=excluded.version THEN poster_pending.status ELSE 'pending' END""",
                ((it.source_id, it.url, it.hash, now.isoformat()) for it in items),
            )

    def record_poster_attempts(self, items: list[Item], now: datetime):
        """对已向模型送图但仍未提取出有效事实的挂起海报累计重试次数，防止装饰封面图无限烧 Token。"""
        if not items:
            return
        with self.db:
            self.db.executemany(
                """UPDATE poster_pending
                   SET attempts = attempts + 1, last_tried_at = ?
                   WHERE source_id=? AND url=? AND version=? AND status='pending'""",
                ((now.isoformat(), it.source_id, it.url, it.hash) for it in items),
            )

    def dismiss_poster_pending(self, items: list[Item], now: datetime):
        """对模型已成功识图但明确判定丢弃（未刊发）的挂起海报单独标记为 dismissed，既不消耗失败重试次数也不造成无限空循环。"""
        if not items:
            return
        with self.db:
            self.db.executemany(
                """UPDATE poster_pending
                   SET status = 'dismissed', last_tried_at = ?
                   WHERE source_id=? AND url=? AND version=?""",
                ((now.isoformat(), it.source_id, it.url, it.hash) for it in items),
            )

    def clear_poster_pending(self, items: list[Item]):
        if not items:
            return
        with self.db:
            self.db.executemany(
                "DELETE FROM poster_pending WHERE source_id=? AND url=? AND version=?",
                ((it.source_id, it.url, it.hash) for it in items),
            )

    def is_poster_pending(
        self,
        item: Item,
        *,
        now: datetime | None = None,
        max_attempts: int = 3,
        ttl_days: int = 5,
    ) -> bool:
        row = self.db.execute(
            "SELECT marked_at, attempts, status FROM poster_pending WHERE source_id=? AND url=? AND version=? LIMIT 1",
            (item.source_id, item.url, item.hash),
        ).fetchone()
        if not row or row["status"] != "pending":
            return False
        if (row["attempts"] or 0) >= max_attempts:
            return False
        if now is not None and row["marked_at"]:
            try:
                marked = datetime.fromisoformat(row["marked_at"])
                ref_now = now
                if marked.tzinfo is None and ref_now.tzinfo is not None:
                    ref_now = ref_now.replace(tzinfo=None)
                elif marked.tzinfo is not None and ref_now.tzinfo is None:
                    marked = marked.replace(tzinfo=None)
                if (ref_now - marked).total_seconds() > ttl_days * 86400:
                    return False
            except ValueError:
                pass
        return True

    def _upsert_deadlines_in_tx(self, entries: list[dict], now: datetime, *, sequence: int | None = None) -> int:
        if not entries:
            return 0
        saved = 0
        for entry in entries:
            title = str(entry.get("title") or "").strip()
            due_date = str(entry.get("due_date") or "").strip()
            if not title or len(due_date) != 10:
                continue
            try:
                datetime.strptime(due_date, "%Y-%m-%d")
            except ValueError:
                continue
            due_display = str(entry.get("due_display") or due_date).strip()
            url = str(entry.get("url") or "").strip()
            source_name = str(entry.get("source_name") or "").strip()
            key = str(entry.get("deadline_key") or "").strip() or (
                f"{source_name}::{url}" if url else f"{source_name}::{title}"
            )
            # A grounded entry supersedes the legacy per-article entry for the same source.
            if url:
                if key.startswith("ddl:v2:"):
                    self.db.execute(
                        "DELETE FROM deadlines WHERE url=? AND source_name=? AND deadline_key NOT LIKE 'ddl:v2:%'",
                        (url, source_name),
                    )
                elif self.db.execute(
                    "SELECT 1 FROM deadlines WHERE url=? AND source_name=? AND deadline_key LIKE 'ddl:v2:%' LIMIT 1",
                    (url, source_name),
                ).fetchone():
                    continue
            if sequence is not None:
                # Older receipts may arrive after a later digest has already corrected the date.
                changed = self.db.execute(
                    """INSERT INTO deadline_receipts VALUES (?, ?)
                       ON CONFLICT(deadline_key) DO UPDATE SET outbox_sequence=excluded.outbox_sequence
                       WHERE deadline_receipts.outbox_sequence<=excluded.outbox_sequence""",
                    (key, sequence),
                )
                if not changed.rowcount:
                    continue
            self.db.execute(
                """INSERT INTO deadlines(deadline_key, title, due_date, due_display, url, source_name, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(deadline_key) DO UPDATE SET
                     title=excluded.title,
                     due_date=excluded.due_date,
                     due_display=excluded.due_display,
                     url=CASE WHEN excluded.url != '' THEN excluded.url ELSE deadlines.url END,
                     source_name=CASE WHEN excluded.source_name != '' THEN excluded.source_name ELSE deadlines.source_name END,
                     updated_at=excluded.updated_at""",
                (key, title, due_date, due_display, url, source_name, now.isoformat()),
            )
            saved += 1
        return saved

    def upsert_deadlines(self, entries: list[dict], now: datetime) -> int:
        if not entries:
            return 0
        with self.db:
            return self._upsert_deadlines_in_tx(entries, now)

    def upcoming_deadlines(self, today: str | datetime, *, window_days: int = 7, limit: int = 5) -> list[dict]:
        now_dt = today if isinstance(today, datetime) else None
        today_str = now_dt.date().isoformat() if now_dt else str(today)
        base = datetime.strptime(today_str, "%Y-%m-%d").date()
        end = (base + timedelta(days=window_days)).isoformat()
        rows = self.db.execute(
            """SELECT deadline_key, title, due_date, due_display, url, source_name
               FROM deadlines
               WHERE due_date >= ? AND due_date <= ?
               ORDER BY due_date ASC, title ASC""",
            (today_str, end),
        ).fetchall()
        result = []
        for row in rows:
            if deadline_expired(row["due_date"], row["due_display"], now_dt):
                continue
            due = datetime.strptime(row["due_date"], "%Y-%m-%d").date()
            result.append({
                "deadline_key": row["deadline_key"],
                "title": row["title"],
                "due_date": row["due_date"],
                "due_display": row["due_display"],
                "url": row["url"],
                "source_name": row["source_name"],
                "days_left": (due - base).days,
            })
            if len(result) >= limit:
                break
        return result

    def future_deadlines(self, today: str | datetime, *, limit: int = 50) -> list[dict]:
        now_dt = today if isinstance(today, datetime) else None
        today_str = now_dt.date().isoformat() if now_dt else str(today)
        rows = self.db.execute(
            """SELECT deadline_key, title, due_date, due_display, url, source_name
               FROM deadlines
               WHERE due_date >= ?
               ORDER BY due_date ASC, title ASC""",
            (today_str,),
        ).fetchall()
        out = []
        for row in rows:
            if deadline_expired(row["due_date"], row["due_display"], now_dt):
                continue
            out.append(dict(row))
            if len(out) >= limit:
                break
        return out

    def delivery(self, digest_id: str):
        return self.db.execute(
            "SELECT * FROM outbox JOIN digests ON digest_id=id WHERE digest_id=?", (digest_id,)
        ).fetchone()

    def _stamp_chunk_snapshots(self, digest_id: str, item_keys: str, when: datetime):
        """仅在对应分片实际受理或人工确认的事务中记录首次回执。"""
        self.db.executemany(
            """UPDATE reported_snapshots SET submitted_at=?
               WHERE digest_id=? AND source_id=? AND url=? AND version=? AND submitted_at IS NULL""",
            ((when.isoformat(), digest_id, source, url, version)
             for source, url, version in json.loads(item_keys)),
        )

    def _finish_submission(self, digest_id: str, when: datetime):
        # 只有未分片的整单能用整单时间。已覆盖分片不能刷新历史标题。
        self.db.execute(
            """UPDATE reported_snapshots SET submitted_at=?
               WHERE digest_id=? AND submitted_at IS NULL
                 AND NOT EXISTS (SELECT 1 FROM outbox_chunks WHERE digest_id=?)""",
            (when.isoformat(), digest_id, digest_id),
        )
        self._apply_digest_meta(digest_id, when)

    def update_delivery(
        self, digest_id: str, status: str, detail: str, increment: bool = False, *, submitted_at: datetime | None = None
    ):
        with self.db:
            self.db.execute("UPDATE outbox SET status=?, detail=?, attempts=attempts+? WHERE digest_id=?",
                            (status, detail, increment, digest_id))
            if status == "submitted":
                self._finish_submission(digest_id, submitted_at or datetime.now().astimezone())

    def resolve(self, digest_id: str, status: str, *, submitted_at: datetime | None = None):
        """人工核对待确认状态：确认 submitted 时仅标记 uncertain 段为已受理，绝不误标未发出的 pending 段。"""
        with self.db:
            current = self.db.execute(
                "SELECT status FROM outbox WHERE digest_id=? AND status='uncertain'", (digest_id,)
            ).fetchone()
            if current is None:
                raise ValueError("该日期没有待核对的日报")
            if status == "pending":
                self.db.execute(
                    "UPDATE outbox_chunks SET status='pending', detail='人工置回待发' WHERE digest_id=? AND status='uncertain'",
                    (digest_id,),
                )
                self.db.execute(
                    "UPDATE outbox SET status='pending', detail='人工核对置回待发', attempts=0 WHERE digest_id=?",
                    (digest_id,),
                )
            elif status == "submitted":
                ts = submitted_at or datetime.now().astimezone()
                for chunk in self.db.execute(
                    "SELECT item_keys FROM outbox_chunks WHERE digest_id=? AND status='uncertain'", (digest_id,)
                ):
                    self._stamp_chunk_snapshots(digest_id, chunk["item_keys"], ts)
                self.db.execute(
                    "UPDATE outbox_chunks SET status='submitted', detail='人工核对已受理' WHERE digest_id=? AND status='uncertain'",
                    (digest_id,),
                )
                remaining = self.db.execute(
                    "SELECT COUNT(*) FROM outbox_chunks WHERE digest_id=? AND status NOT IN ('submitted','superseded')",
                    (digest_id,),
                ).fetchone()[0]
                if remaining > 0:
                    self.db.execute(
                        "UPDATE outbox SET status='pending', detail='已核对待确认段，尚有未发段待续传', attempts=0 WHERE digest_id=?",
                        (digest_id,),
                    )
                else:
                    self.db.execute(
                        "UPDATE outbox SET status='submitted', detail='人工核对全部已受理', attempts=0 WHERE digest_id=?",
                        (digest_id,),
                    )
                    self._finish_submission(digest_id, ts)

    def later_chunk_coverage(self, digest_id: str, chunk) -> str:
        """后单已有确切版本/元数据回执才能取代旧单中完全重合的待发段。"""
        keys = json.loads(chunk["item_keys"] or "[]")
        mkeys = json.loads(chunk["meta_keys"] or "[]") if "meta_keys" in chunk.keys() else []
        if not keys and not mkeys:
            return "none"
        chunk_links = set(URL_TOKEN_PATTERN.findall(chunk["content"]))
        accounted_links = {key[1] for key in keys}
        meta = self.digest_meta_dict(digest_id)
        mapped_meta_all = set()
        for c in self.get_chunks(digest_id):
            for entry in json.loads(c["meta_keys"] or "[]"):
                if isinstance(entry, list) and len(entry) == 2:
                    mapped_meta_all.add((entry[0], str(entry[1])))
        has_unmapped_meta = any(
            (kind, str(k)) not in mapped_meta_all
            for kind in ("shuiyuan", "sogou")
            for k in (meta.get(kind) or [])
        ) or bool(meta.get("deadlines"))

        covered = 0
        for source, url, version in keys:
            later = self.db.execute(
                """SELECT c.item_keys, COALESCE(c.status, o.status) AS status
                   FROM digest_items d JOIN outbox o USING(digest_id)
                   LEFT JOIN outbox_chunks c USING(digest_id)
                   WHERE o.rowid>(SELECT rowid FROM outbox WHERE digest_id=?)
                     AND d.source_id=? AND d.url=? AND d.version=?
                     AND COALESCE(c.status, o.status) IN ('submitted','uncertain')""",
                (digest_id, source, url, version),
            )
            statuses = {row["status"] for row in later if row["item_keys"] is None
                        or [source, url, version] in json.loads(row["item_keys"])}
            if "submitted" in statuses:
                covered += 1
            elif "uncertain" in statuses:
                return "uncertain"

        covered_meta = 0
        for entry in mkeys:
            if not (isinstance(entry, list) and len(entry) == 2):
                continue
            kind, key_str = entry[0], str(entry[1])
            later_meta = self.db.execute(
                """SELECT m.digest_id, m.meta_json, c.meta_keys, COALESCE(c.status, o.status) AS status
                   FROM digest_meta m JOIN outbox o USING(digest_id)
                   LEFT JOIN outbox_chunks c USING(digest_id)
                   WHERE o.rowid>(SELECT rowid FROM outbox WHERE digest_id=?)
                     AND COALESCE(c.status, o.status) IN ('submitted','uncertain')""",
                (digest_id,),
            )
            statuses = set()
            sg_url = meta.get("sogou_refs", {}).get(key_str, {}).get("url") if kind == "sogou" else None
            for row in later_meta:
                if row["meta_keys"] is None:
                    try:
                        m = json.loads(row["meta_json"] or "{}")
                    except ValueError:
                        m = {}
                    if key_str not in [str(x) for x in (m.get(kind) or [])]:
                        continue
                elif [kind, key_str] not in json.loads(row["meta_keys"] or "[]"):
                    continue
                statuses.add(row["status"])
                if sg_url and row["status"] == "submitted":
                    refs = self.digest_meta_dict(row["digest_id"]).get("sogou_refs", {})
                    if refs.get(key_str, {}).get("url") == sg_url:
                        accounted_links.add(sg_url)
            if "submitted" in statuses:
                covered_meta += 1
                if kind == "shuiyuan":
                    for u in chunk_links:
                        if u.rstrip("/").endswith(f"/{key_str}"):
                            accounted_links.add(u)
            elif "uncertain" in statuses:
                return "uncertain"

        extra_links = chunk_links - accounted_links
        total_units = len(keys) + len(mkeys)
        covered_units = covered + covered_meta
        if covered_units == total_units and not extra_links and not has_unmapped_meta:
            return "full"
        return "partial" if covered_units else "none"

    def init_chunks(
        self,
        digest_id: str,
        chunks: list[str],
        chunk_item_keys: list[list] | None = None,
        chunk_meta_keys: list[list] | None = None,
    ):
        if chunk_item_keys is None:
            chunk_item_keys = _map_items_to_chunks(chunks, self.digest_items_list(digest_id))
        if chunk_meta_keys is None:
            chunk_meta_keys = _map_meta_to_chunks(chunks, self.digest_meta_dict(digest_id))
        with self.db:
            self.db.executemany(
                """INSERT OR IGNORE INTO outbox_chunks(digest_id, chunk_index, content, status, detail, item_keys, meta_keys)
                   VALUES (?, ?, ?, 'pending', '', ?, ?)""",
                (
                    (
                        digest_id,
                        idx,
                        content,
                        json.dumps(chunk_item_keys[idx], ensure_ascii=False),
                        json.dumps(chunk_meta_keys[idx], ensure_ascii=False),
                    )
                    for idx, content in enumerate(chunks)
                ),
            )

    def get_chunks(self, digest_id: str):
        return self.db.execute(
            "SELECT chunk_index, content, status, detail, item_keys, meta_keys FROM outbox_chunks WHERE digest_id=? ORDER BY chunk_index ASC",
            (digest_id,),
        ).fetchall()

    def update_chunk(self, digest_id: str, chunk_index: int, status: str, detail: str,
                     *, submitted_at: datetime | None = None):
        with self.db:
            self.db.execute(
                "UPDATE outbox_chunks SET status=?, detail=? WHERE digest_id=? AND chunk_index=?",
                (status, detail, digest_id, chunk_index),
            )
            if status == "submitted":
                chunk = self.db.execute(
                    "SELECT item_keys FROM outbox_chunks WHERE digest_id=? AND chunk_index=?",
                    (digest_id, chunk_index),
                ).fetchone()
                if chunk:
                    self._stamp_chunk_snapshots(digest_id, chunk["item_keys"], submitted_at or datetime.now().astimezone())

    def pending_slots(self):
        return self.db.execute(
            "SELECT digest_id, slot, enqueued_at FROM slot_queue WHERE status='pending' ORDER BY enqueued_at ASC"
        ).fetchall()

    def complete_slot(self, digest_id: str):
        with self.db:
            self.db.execute("UPDATE slot_queue SET status='done' WHERE digest_id=?", (digest_id,))

    def is_seen(self, kind: str, item_key: str) -> bool:
        """按分片级回执判断水源/搜狗是否已受理或待核对：submitted/uncertain 分片防重，pending 保留恢复机会。"""
        key_str = str(item_key)
        if self.db.execute(
            "SELECT 1 FROM seen_meta WHERE kind=? AND item_key=? LIMIT 1", (kind, key_str)
        ).fetchone() is not None:
            return True
        if kind not in ("shuiyuan", "sogou"):
            return False
        rows = self.db.execute(
            """SELECT m.digest_id, m.meta_json, o.status AS outbox_status
               FROM digest_meta m JOIN outbox o ON m.digest_id=o.digest_id
               WHERE o.status IN ('submitted', 'pending', 'uncertain')
               ORDER BY o.rowid DESC"""
        ).fetchall()
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except ValueError:
                continue
            keys_in_meta = meta.get(kind)
            if not isinstance(keys_in_meta, list) or key_str not in [str(k) for k in keys_in_meta]:
                continue
            status = row["outbox_status"]
            if status == "submitted":
                return True
            chunks = self.db.execute(
                "SELECT status, meta_keys FROM outbox_chunks WHERE digest_id=?",
                (row["digest_id"],),
            ).fetchall()
            if status == "uncertain" and not chunks:
                return True
            for c in chunks:
                if c["status"] not in ("submitted", "uncertain"):
                    continue
                try:
                    mkeys = json.loads(c["meta_keys"] or "[]")
                except ValueError:
                    mkeys = []
                if [kind, key_str] in mkeys:
                    return True
        return False

    def mark_seen(self, kind: str, keys: list[str], now: datetime):
        if not keys:
            return
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO seen_meta(kind, item_key, seen_at) VALUES (?, ?, ?)",
                ((kind, str(k), now.isoformat()) for k in keys),
            )

    def get_kv(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM runtime_kv WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str, now: datetime):
        with self.db:
            self.db.execute(
                """INSERT INTO runtime_kv(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, str(value), now.isoformat()),
            )

    def record_ai_result(self, digest_id: str, ok: bool, now: datetime) -> int:
        """连续降级期间每个班次只计一次，成功时原子清空本周期。"""
        with self.db:
            if ok:
                self.db.execute("DELETE FROM runtime_kv WHERE key GLOB 'ai_failed:*' OR key='ai_last_failed_digest_id'")
                streak = 0
            else:
                # 升级前仅记录了最近失败的班次，保留该班次及已有计数。
                self.db.execute(
                    """INSERT OR IGNORE INTO runtime_kv
                       SELECT 'ai_failed:' || value, '1', updated_at FROM runtime_kv
                       WHERE key='ai_last_failed_digest_id' AND value<>''"""
                )
                self.db.execute("DELETE FROM runtime_kv WHERE key='ai_last_failed_digest_id'")
                added = self.db.execute(
                    "INSERT OR IGNORE INTO runtime_kv VALUES (?, '1', ?)",
                    ("ai_failed:" + digest_id, now.isoformat()),
                ).rowcount
                try:
                    streak = int(self.get_kv("ai_fail_streak", "0")) + added
                except ValueError:
                    streak = 1
            self.db.execute(
                "INSERT OR REPLACE INTO runtime_kv VALUES ('ai_fail_streak', ?, ?)",
                (str(streak), now.isoformat()),
            )
            return streak

    def recent_published_keys(self, now: datetime, hours: int = 48, *, evidence=None) -> set[tuple[str, str]]:
        """近窗内真实刊发的全部来源键。传入指纹时仅返回最近一次刊发后证据未变的键。"""
        rows = self.db.execute(
            """SELECT s.digest_id, s.source_id, s.url, s.title, s.published_at
               FROM reported_snapshots s JOIN outbox o USING(digest_id)
               WHERE o.status='submitted' AND s.source_id!='shuiyuan'
                 AND julianday(s.submitted_at) BETWEEN julianday(?) AND julianday(?)
               ORDER BY julianday(s.submitted_at) DESC, s.rowid DESC""",
            ((now - timedelta(hours=hours)).isoformat(), now.isoformat()),
        )
        seen, result = set(), set()
        snapshots = {}
        for row in rows:
            sid, url = row["source_id"], row["url"]
            key = (sid, url)
            if key in seen:
                continue
            seen.add(key)
            if evidence is not None:
                digest_id = row["digest_id"]
                if digest_id not in snapshots:
                    snapshots[digest_id] = self.digest_meta_dict(digest_id).get("publication_evidence", {})
                previous = snapshots[digest_id].get(sid, {}).get(url)
                current = evidence.get(sid, {}).get(url)
                if previous is None and current and row["published_at"]:
                    # 旧版只有标题和原发布日期。只认能从它们独立还原的日期，不推断旧正文或附件。
                    old = Item(sid, url, row["title"], row["published_at"], "")
                    previous = publication_evidence([old], now).get(sid, {}).get(url)
                if previous != current:
                    continue
            result.add(key)
        return result

    def recent_reported_titles(
        self,
        now: datetime,
        *,
        allowed_sources: set[str] | None = None,
        hours: int = 48,
        limit: int = 25,
    ) -> list[dict]:
        """按真实受理时间戳与实际刊发快照返回近 N 小时已推送的官网/公众号标题（严格遵循来源白名单，不含水源与丢弃条目）。"""
        if not allowed_sources or limit <= 0:
            return []
        rows = self.db.execute(
            """SELECT s.source_id, s.url, s.title, s.published_at, s.submitted_at
               FROM reported_snapshots s
               JOIN outbox o ON s.digest_id = o.digest_id
               WHERE o.status = 'submitted' AND s.submitted_at IS NOT NULL
               ORDER BY julianday(s.submitted_at) DESC, s.rowid DESC"""
        )
        results: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        max_age_sec = hours * 3600.0
        for row in rows:
            sid = str(row["source_id"] or "")
            if not sid or sid == "shuiyuan":
                continue
            if sid not in allowed_sources:
                continue
            key_pair = (sid, str(row["url"] or ""))
            if key_pair in seen_keys:
                continue
            try:
                sub_dt = datetime.fromisoformat(row["submitted_at"])
            except ValueError:
                continue
            ref_now = now
            if sub_dt.tzinfo is None and ref_now.tzinfo is not None:
                ref_now = ref_now.replace(tzinfo=None)
            elif sub_dt.tzinfo is not None and ref_now.tzinfo is None:
                sub_dt = sub_dt.replace(tzinfo=None)
            age_sec = (ref_now - sub_dt).total_seconds()
            if age_sec > max_age_sec or age_sec < -300.0:
                continue
            title = str(row["title"] or "").strip()
            if not title:
                continue
            seen_keys.add(key_pair)
            results.append({
                "source_id": sid,
                "title": title[:80],
                "published_at": str(row["published_at"] or ""),
            })
            if len(results) >= limit:
                break
        return results

    def outstanding(self):
        return self.db.execute(
            "SELECT digest_id, status, detail, attempts FROM outbox ORDER BY digest_id DESC LIMIT 10"
        ).fetchall()

    def wechat_health_issue(self, configured_ids: list[str], now: datetime, alert_days: int = 2) -> str | None:
        """检查已配置公众号是否全部接口报错，或最近连续 N 个采集自然日内自动新增均为 0（彻底不受手动导入与长休眠干扰）。"""
        if not configured_ids:
            return None
        placeholders = ",".join("?" for _ in configured_ids)
        latest_runs = [self.latest_run(sid) for sid in configured_ids]
        if all(r and r["attempted_at"] == now.isoformat() and r["status"] == "failed" for r in latest_runs):
            details = "; ".join(f"{r['source_id']}: {r['detail']}" for r in latest_runs[:3])
            return f"已配置的 {len(latest_runs)} 个公众号 Feed 全部抓取失败（{details}），请检查本地 we-mp-rss 服务或 Cookie 状态。"

        # 仅考察最近 alert_days 个自然日窗口内的自动同步记录，避免“6天前跑过一次+今天空”误报
        window_start = (now.date() - timedelta(days=alert_days - 1)).isoformat()
        rows = self.db.execute(
            f"""SELECT substr(attempted_at, 1, 10) AS run_day, SUM(auto_new_count) AS day_new
                FROM source_runs
                WHERE source_id IN ({placeholders})
                  AND status IN ('ok','failed')
                  AND substr(attempted_at, 1, 10) BETWEEN ? AND ?
                GROUP BY run_day HAVING COUNT(DISTINCT source_id) = ?""",
            [*configured_ids, window_start, now.date().isoformat(), len(configured_ids)],
        ).fetchall()
        if len(rows) < alert_days:
            return None
        if all((r["day_new"] or 0) == 0 for r in rows):
            return (
                f"已配置的 {len(configured_ids)} 个公众号近连续 {len(rows)} 个采集日自动新增均为 0，"
                f"we-mp-rss Cookie 可能已静默过期，请登录后台检查。"
            )
        return None
