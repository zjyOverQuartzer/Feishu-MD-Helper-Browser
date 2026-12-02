"""Crash-safe per-document task journal, with exclusive process locking."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit, urlunsplit

from .planner import PlanError, build_plan, read_markdown


class JournalError(Exception):
    pass


def document_identity(url, *, allow_local_test=False):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    allowed = host == "feishu.cn" or host.endswith(".feishu.cn") or host == "larksuite.com" or host.endswith(".larksuite.com")
    local = allow_local_test and host in ("127.0.0.1", "localhost")
    if (parsed.scheme != "https" and not local) or not (allowed or local):
        raise JournalError("请选择飞书网页版文档。")
    if not local and not (parsed.path.startswith("/docx/") or parsed.path.startswith("/wiki/")):
        raise JournalError("请先在浏览器打开一个飞书文档。")
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def locked(self):
        with self.path.with_suffix(".lock").open("a+b") as f:
            f.seek(0, os.SEEK_END)
            if not f.tell():
                f.write(b"0")
                f.flush()
            f.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise JournalError("此任务正被另一个助手窗口使用。") from exc
            try:
                yield
            finally:
                f.seek(0)
                if os.name == "nt":
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f, fcntl.LOCK_UN)

    def read(self):
        try:
            result = json.loads(self.path.read_text(encoding="utf-8"))
            if result.get("version") != 1:
                raise JournalError("不支持此任务清单版本。")
            return result
        except (OSError, ValueError) as exc:
            raise JournalError(f"无法读取任务清单：{exc}") from exc

    def write(self, record):
        fd, tmp = tempfile.mkstemp(prefix=".fmh-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _journal_path(directory, source, mode, document):
    if mode not in ("import", "repair"):
        raise JournalError("处理模式无效。")
    key = json.dumps([str(source).casefold(), document, mode], ensure_ascii=False)
    return Path(directory) / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".json")


def existing_journal(directory, markdown_path, mode, document_url, *, allow_local_test=False):
    """Read a matching task if present, without creating a new task."""
    source = Path(markdown_path).resolve()
    _, digest = read_markdown(source)
    document = document_identity(document_url, allow_local_test=allow_local_test)
    path = _journal_path(directory, source, mode, document)
    if not path.is_file():
        return None
    record = Journal(path).read()
    return record if record.get("source_sha256") == digest else None


def open_journal(directory, markdown_path, mode, document_url, *, allow_local_test=False):
    source = Path(markdown_path).resolve()
    _, digest = read_markdown(source)
    document = document_identity(document_url, allow_local_test=allow_local_test)
    journal = Journal(_journal_path(directory, source, mode, document))
    with journal.locked():
        if journal.path.exists():
            record = journal.read()
            if record["source_sha256"] != digest:
                raise JournalError("Markdown 文件已变化，无法继续原任务。请恢复原文件或选择其他测试文档。")
            plan = build_plan(source, nonce=record["nonce"])
            return journal, record, plan, False
        plan = build_plan(source)
        record = {"version": 1, "source_path": str(source), "source_sha256": digest,
                  "nonce": plan.nonce, "mode": mode, "document": document,
                  "body_state": "PENDING" if mode == "import" else "EXISTING", "last_error": "",
                  "images": [{**vars(item), "placement": ""} for item in plan.images]}
        journal.write(record)
        return journal, record, plan, True
