"""用户需求反馈与本地截图副本的独立 SQLite 持久化存储。"""

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading

from app.infrastructure.middleware import MiddlewareFeedbackItem, MiddlewareFeedbackResultMessage
from app.schema.feedback import (
    ALLOWED_FEEDBACK_EXTENSIONS,
    FEEDBACK_MEDIA_TYPES,
    FeedbackCategory,
    FeedbackFileView,
    FeedbackListResponse,
    FeedbackReadResponse,
    FeedbackRecordView,
    FeedbackResultStatus,
)

_SAFE_FILE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')


class FeedbackConflictError(ValueError):
    """幂等冲突、状态冲突或跨消息内容冲突。"""


class FeedbackFileError(ValueError):
    """本地反馈截图缺失、路径非法或摘要校验失败。"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedbacks (
    feedback_id TEXT PRIMARY KEY NOT NULL,
    batch_id TEXT NOT NULL,
    userid TEXT NOT NULL CHECK(length(trim(userid)) > 0),
    page_url TEXT NOT NULL,
    page_title TEXT,
    category TEXT NOT NULL CHECK(category IN ('bug', 'feature', 'data_issue')),
    description TEXT NOT NULL,
    suggestion TEXT,
    request_id TEXT,
    result_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(result_status IN ('pending', 'resolved', 'rejected', 'deferred')),
    result_message_id TEXT UNIQUE,
    result_description TEXT,
    result_received_at TEXT,
    result_read_at TEXT,
    orphan_result INTEGER NOT NULL DEFAULT 0 CHECK(orphan_result IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedbacks_user_created
    ON feedbacks(userid, created_at DESC, feedback_id DESC);

CREATE TABLE IF NOT EXISTS feedback_files (
    file_id TEXT PRIMARY KEY NOT NULL,
    feedback_id TEXT NOT NULL REFERENCES feedbacks(feedback_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK(seq >= 0),
    file_extension TEXT NOT NULL CHECK(file_extension IN ('png', 'jpg', 'jpeg', 'webp')),
    content_type TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_files_feedback
    ON feedback_files(feedback_id, seq ASC);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _dt_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _compute_is_unread(result_status: str, result_read_at: str | None) -> bool:
    return result_status != FeedbackResultStatus.PENDING and result_read_at is None


class SQLiteFeedbackStore:
    """持久化用户提交的反馈、本地截图副本以及中间件回传的处理结果。"""

    def __init__(self, root: Path):
        raw_root = Path(root)
        if raw_root.is_symlink():
            raise FeedbackFileError('反馈存储根目录不能为符号链接')
        self.root = raw_root.resolve()
        self.files_dir = (self.root / 'files').resolve()
        self.db_path = self.root / 'feedbacks.db'
        self._lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750)
        if (self.root / 'files').is_symlink():
            raise FeedbackFileError('反馈截图目录不能为符号链接')
        self.files_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        if self.db_path.is_symlink():
            raise FeedbackFileError('反馈数据库文件不能为符号链接')
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL;')
        conn.execute('PRAGMA synchronous=FULL;')
        conn.execute('PRAGMA foreign_keys=ON;')
        try:
            yield conn
        finally:
            conn.close()

    def _safe_file_path(self, file_id: str, file_extension: str) -> tuple[str, Path]:
        if not _SAFE_FILE_ID_RE.match(file_id):
            raise FeedbackConflictError('中间件返回的截图 file_id 格式非法')
        ext = file_extension.lower()
        if ext not in ALLOWED_FEEDBACK_EXTENSIONS:
            raise FeedbackConflictError('中间件返回的截图扩展名不在允许范围内')
        relative_path = f'files/{file_id}.{ext}'
        raw_target = self.root / relative_path
        if raw_target.is_symlink():
            raise FeedbackFileError('反馈截图目标路径不能为符号链接')
        target = raw_target.resolve()
        if not target.is_relative_to(self.files_dir) or target.parent != self.files_dir:
            raise FeedbackConflictError('反馈截图路径越界')
        return relative_path, target

    def _write_file_atomic(self, target: Path, content: bytes) -> str:
        """原子写入截图副本，若目标已存在则校验摘要一致后直接复用。"""
        if target.is_symlink():
            raise FeedbackFileError('反馈截图目标路径不能为符号链接')
        digest = hashlib.sha256(content).hexdigest()
        if target.exists():
            if not target.is_file():
                raise FeedbackFileError('反馈截图目标不是普通文件')
            existing_digest = hashlib.sha256(target.read_bytes()).hexdigest()
            if existing_digest != digest:
                raise FeedbackConflictError('同一 file_id 已存在内容不一致的本地截图副本')
            return digest

        fd, tmp_name = tempfile.mkstemp(prefix='.tmp_', suffix=target.suffix, dir=self.files_dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return digest

    def _load_files_map(self, conn: sqlite3.Connection, feedback_ids: list[str]) -> dict[str, list[FeedbackFileView]]:
        if not feedback_ids:
            return {}
        placeholders = ','.join('?' for _ in feedback_ids)
        rows = conn.execute(
            f"""
            SELECT feedback_id, file_id, file_extension, content_type, size_bytes
            FROM feedback_files
            WHERE feedback_id IN ({placeholders})
            ORDER BY seq ASC
            """,
            feedback_ids,
        ).fetchall()
        result: dict[str, list[FeedbackFileView]] = {fid: [] for fid in feedback_ids}
        for row in rows:
            result.setdefault(row['feedback_id'], []).append(
                FeedbackFileView(
                    file_id=row['file_id'],
                    file_extension=row['file_extension'],
                    content_type=row['content_type'],
                    size_bytes=row['size_bytes'],
                )
            )
        return result

    def _row_to_view(self, row: sqlite3.Row, files: list[FeedbackFileView]) -> FeedbackRecordView:
        return FeedbackRecordView(
            feedback_id=row['feedback_id'],
            batch_id=row['batch_id'],
            userid=row['userid'],
            page_url=row['page_url'],
            page_title=row['page_title'],
            category=FeedbackCategory(row['category']),
            description=row['description'],
            suggestion=row['suggestion'],
            request_id=row['request_id'],
            files=files,
            result_status=FeedbackResultStatus(row['result_status']),
            result_description=row['result_description'],
            result_received_at=_parse_dt(row['result_received_at']),
            result_read_at=_parse_dt(row['result_read_at']),
            is_unread=_compute_is_unread(row['result_status'], row['result_read_at']),
            created_at=datetime.fromisoformat(row['created_at']),
            updated_at=datetime.fromisoformat(row['updated_at']),
        )

    def save_submission(
        self,
        item: MiddlewareFeedbackItem,
        *,
        file_contents: list[bytes] | None = None,
    ) -> FeedbackRecordView:
        """持久化中间件受理的反馈与本地截图副本，支持幂等重放与孤儿记录回填。"""
        uploaded = list(file_contents or [])
        prepared_files: list[tuple[int, str, str, str, str, bytes, str]] = []
        created_targets: list[Path] = []

        if item.files and len(uploaded) == len(item.files):
            for seq, (meta, content) in enumerate(zip(item.files, uploaded, strict=True)):
                ext = meta.file_extension.lower()
                relative_path, target = self._safe_file_path(meta.file_id, ext)
                content_type = FEEDBACK_MEDIA_TYPES[ext]
                if not target.exists():
                    created_targets.append(target)
                digest = self._write_file_atomic(target, content)
                prepared_files.append((seq, meta.file_id, ext, content_type, relative_path, content, digest))
        elif item.files and uploaded and len(uploaded) != len(item.files):
            raise FeedbackConflictError('中间件返回的截图数量与本地上传数量不一致')

        now_iso = _now_iso()
        created_iso = _dt_iso(item.created_at)

        try:
            with self._lock, self._connect() as conn:
                conn.execute('BEGIN IMMEDIATE;')
                existing = conn.execute(
                    'SELECT * FROM feedbacks WHERE feedback_id = ?',
                    (item.feedback_id,),
                ).fetchone()

                if existing is not None:
                    if existing['userid'] != item.userid:
                        raise FeedbackConflictError('同一 feedback_id 已归属其他用户')
                    # 若此前因结果先到产生过孤儿记录，则用完整提交信息回填主体字段，保留已收到的处理结果。
                    if existing['orphan_result'] == 1:
                        conn.execute(
                            """
                            UPDATE feedbacks
                            SET batch_id = ?, page_url = ?, page_title = ?, category = ?,
                                description = ?, suggestion = ?, request_id = ?,
                                orphan_result = 0, created_at = ?, updated_at = ?
                            WHERE feedback_id = ?
                            """,
                            (
                                item.batch_id,
                                item.page_url,
                                item.page_title,
                                item.category,
                                item.description,
                                item.suggestion,
                                item.request_id,
                                created_iso,
                                now_iso,
                                item.feedback_id,
                            ),
                        )
                    else:
                        if existing['batch_id'] != item.batch_id or existing['description'] != item.description:
                            raise FeedbackConflictError('同一 feedback_id 已存在内容不一致的本地记录')
                else:
                    conn.execute(
                        """
                        INSERT INTO feedbacks (
                            feedback_id, batch_id, userid, page_url, page_title, category,
                            description, suggestion, request_id, result_status, orphan_result,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            item.feedback_id,
                            item.batch_id,
                            item.userid,
                            item.page_url,
                            item.page_title,
                            item.category,
                            item.description,
                            item.suggestion,
                            item.request_id,
                            FeedbackResultStatus.PENDING.value,
                            created_iso,
                            now_iso,
                        ),
                    )

                for seq, file_id, ext, content_type, relative_path, content, digest in prepared_files:
                    file_row = conn.execute(
                        'SELECT feedback_id, sha256 FROM feedback_files WHERE file_id = ?',
                        (file_id,),
                    ).fetchone()
                    if file_row is not None:
                        if file_row['feedback_id'] != item.feedback_id or file_row['sha256'] != digest:
                            raise FeedbackConflictError('反馈截图记录与本地已有附件冲突')
                    else:
                        conn.execute(
                            """
                            INSERT INTO feedback_files (
                                file_id, feedback_id, seq, file_extension, content_type,
                                relative_path, sha256, size_bytes, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                file_id,
                                item.feedback_id,
                                seq,
                                ext,
                                content_type,
                                relative_path,
                                digest,
                                len(content),
                                created_iso,
                            ),
                        )

                row = conn.execute(
                    'SELECT * FROM feedbacks WHERE feedback_id = ?',
                    (item.feedback_id,),
                ).fetchone()
                files_map = self._load_files_map(conn, [item.feedback_id])
                conn.execute('COMMIT;')
                return self._row_to_view(row, files_map.get(item.feedback_id, []))
        except Exception:
            for path in created_targets:
                path.unlink(missing_ok=True)
            raise

    def receive_result(self, message: MiddlewareFeedbackResultMessage) -> FeedbackRecordView:
        """写入或更新中间件拉取到的反馈处理结果；新 message_id 覆盖旧结论并重置已读态。"""
        now_iso = _now_iso()
        received_iso = _dt_iso(message.created_at)

        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE;')
            try:
                existing = conn.execute(
                    'SELECT * FROM feedbacks WHERE feedback_id = ?',
                    (message.feedback_id,),
                ).fetchone()

                if existing is not None:
                    if existing['userid'] != message.userid:
                        raise FeedbackConflictError('反馈处理结果归属用户与本地记录不一致')
                    if existing['result_message_id'] == message.message_id:
                        if (
                            existing['result_status'] == message.status
                            and (existing['result_description'] or '') == message.description
                        ):
                            files_map = self._load_files_map(conn, [message.feedback_id])
                            conn.execute('COMMIT;')
                            return self._row_to_view(existing, files_map.get(message.feedback_id, []))
                        raise FeedbackConflictError('同一反馈处理结果消息内容冲突')

                    # 同一 feedback_id 允许接收新的 message_id 更新（如 deferred 结转修复或多点拆分二次 resolved），
                    # 并显式清空 result_read_at 使未读提醒重新生效。
                    conn.execute(
                        """
                        UPDATE feedbacks
                        SET result_status = ?,
                            result_message_id = ?,
                            result_description = ?,
                            result_received_at = ?,
                            result_read_at = NULL,
                            updated_at = ?
                        WHERE feedback_id = ?
                        """,
                        (
                            message.status,
                            message.message_id,
                            message.description,
                            received_iso,
                            now_iso,
                            message.feedback_id,
                        ),
                    )
                else:
                    # 兜底创建孤儿记录，保证即使历史提交未落库也能让用户看到中间件处理结果并正常确认 ack。
                    conn.execute(
                        """
                        INSERT INTO feedbacks (
                            feedback_id, batch_id, userid, page_url, page_title, category,
                            description, suggestion, request_id, result_status,
                            result_message_id, result_description, result_received_at,
                            result_read_at, orphan_result, created_at, updated_at
                        ) VALUES (?, '', ?, '', NULL, ?, '', NULL, NULL, ?, ?, ?, ?, NULL, 1, ?, ?)
                        """,
                        (
                            message.feedback_id,
                            message.userid,
                            FeedbackCategory.FEATURE.value,
                            message.status,
                            message.message_id,
                            message.description,
                            received_iso,
                            received_iso,
                            now_iso,
                        ),
                    )

                row = conn.execute(
                    'SELECT * FROM feedbacks WHERE feedback_id = ?',
                    (message.feedback_id,),
                ).fetchone()
                files_map = self._load_files_map(conn, [message.feedback_id])
                conn.execute('COMMIT;')
                return self._row_to_view(row, files_map.get(message.feedback_id, []))
            except sqlite3.IntegrityError as exc:
                conn.execute('ROLLBACK;')
                raise FeedbackConflictError('该处理结果消息标识已关联其他反馈记录') from exc
            except Exception:
                conn.execute('ROLLBACK;')
                raise

    def list_by_user(self, userid: str, *, limit: int = 50, offset: int = 0) -> FeedbackListResponse:
        """按时间倒序分页返回当前用户的全部反馈及未读结果统计。"""
        with self._connect() as conn:
            total = conn.execute(
                'SELECT COUNT(*) AS cnt FROM feedbacks WHERE userid = ?',
                (userid,),
            ).fetchone()['cnt']
            unread_count = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM feedbacks
                WHERE userid = ? AND result_status != 'pending' AND result_read_at IS NULL
                """,
                (userid,),
            ).fetchone()['cnt']
            rows = conn.execute(
                """
                SELECT *
                FROM feedbacks
                WHERE userid = ?
                ORDER BY created_at DESC, feedback_id DESC
                LIMIT ? OFFSET ?
                """,
                (userid, limit, offset),
            ).fetchall()
            feedback_ids = [row['feedback_id'] for row in rows]
            files_map = self._load_files_map(conn, feedback_ids)
            items = [self._row_to_view(row, files_map.get(row['feedback_id'], [])) for row in rows]
        return FeedbackListResponse(total=total, unread_count=unread_count, items=items)

    def get_by_user(self, userid: str, feedback_id: str) -> FeedbackRecordView | None:
        """读取单条反馈；非本人或不存在时统一返回 None。"""
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM feedbacks WHERE feedback_id = ? AND userid = ?',
                (feedback_id, userid),
            ).fetchone()
            if row is None:
                return None
            files_map = self._load_files_map(conn, [feedback_id])
            return self._row_to_view(row, files_map.get(feedback_id, []))

    def mark_result_read(self, userid: str, feedback_id: str) -> FeedbackReadResponse | None:
        """将当前用户已收到处理结果的反馈标记为已读。"""
        now_iso = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE;')
            row = conn.execute(
                'SELECT result_status, result_read_at FROM feedbacks WHERE feedback_id = ? AND userid = ?',
                (feedback_id, userid),
            ).fetchone()
            if row is None:
                conn.execute('COMMIT;')
                return None
            if row['result_status'] == FeedbackResultStatus.PENDING.value:
                raise FeedbackConflictError('反馈尚未收到处理结果，暂不可标记已读')
            read_at_iso = row['result_read_at']
            if read_at_iso is None:
                read_at_iso = now_iso
                conn.execute(
                    """
                    UPDATE feedbacks
                    SET result_read_at = ?, updated_at = ?
                    WHERE feedback_id = ? AND userid = ?
                    """,
                    (read_at_iso, now_iso, feedback_id, userid),
                )
            conn.execute('COMMIT;')
            return FeedbackReadResponse(
                feedback_id=feedback_id,
                result_read_at=datetime.fromisoformat(read_at_iso),
                is_unread=False,
            )

    def read_file(self, userid: str, feedback_id: str, file_id: str) -> tuple[bytes, str, str] | None:
        """仅允许反馈发起人读取本地保存的截图副本并校验 SHA-256 完整性。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT f.file_extension, f.content_type, f.relative_path, f.sha256, f.size_bytes
                FROM feedback_files AS f
                INNER JOIN feedbacks AS fb ON fb.feedback_id = f.feedback_id
                WHERE f.feedback_id = ? AND f.file_id = ? AND fb.userid = ?
                """,
                (feedback_id, file_id, userid),
            ).fetchone()
            if row is None:
                return None

        raw_target = self.root / row['relative_path']
        if raw_target.is_symlink():
            raise FeedbackFileError('反馈截图本地副本不能为符号链接')
        target = raw_target.resolve()
        if not target.is_relative_to(self.files_dir) or target.parent != self.files_dir or not target.is_file():
            raise FeedbackFileError('反馈截图本地副本缺失')
        data = target.read_bytes()
        if len(data) != row['size_bytes'] or hashlib.sha256(data).hexdigest() != row['sha256']:
            raise FeedbackFileError('反馈截图本地副本大小或摘要校验失败')
        download_name = f"{file_id}.{row['file_extension']}"
        return data, row['content_type'], download_name
