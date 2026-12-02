"""Restore fenced-code languages through Feishu's existing editor controls."""
from __future__ import annotations

from dataclasses import dataclass
import re
import threading
import time

from markdown_it import MarkdownIt
from playwright.sync_api import Error as PlaywrightError

from .editor import EditorError, RichEditor, UncertainResult, compact_text
from .journal import document_identity
from .planner import normalize_code_language, read_markdown


CODE_LOAD_TIMEOUT_SECONDS = 40


@dataclass(frozen=True)
class CodeSpec:
    index: int
    line: int
    language: str
    content: str


def read_code_specs(path):
    source, digest = read_markdown(path)
    parser = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    specs = []
    for token in parser.parse(source):
        if token.type not in ("fence", "code_block"):
            continue
        language = (token.info.strip().split() or [""])[0] if token.type == "fence" else ""
        specs.append(CodeSpec(len(specs), (token.map or [0])[0] + 1,
                              normalize_code_language(language), compact_text(token.content)))
    return specs, digest


def match_code_blocks(specs, observed):
    """Require a one-to-one match from rendered code fragments to source blocks."""
    if len(observed) != len(specs):
        raise EditorError(f"文档检测到 {len(observed)} 个代码块，Markdown 中有 {len(specs)} 个，无法安全自动匹配。")
    if any(not spec.content for spec in specs):
        raise EditorError("存在空代码块，无法安全自动匹配。")
    matches = []
    for spec in specs:
        minimum = min(12, len(spec.content))
        candidates = [record_id for record_id, fragments in observed.items()
                      if any(len(fragment) >= minimum and fragment in spec.content for fragment in fragments)]
        if len(candidates) != 1:
            raise EditorError(f"Markdown 第 {spec.line} 行的代码块无法唯一匹配，已停止。")
        matches.append(candidates[0])
    if len(set(matches)) != len(matches):
        raise EditorError("多个代码块匹配到同一位置，已停止。")
    return matches


class CodeLanguageRepair:
    def __init__(self, page, source_path, *, cancel=None, progress=None, allow_local_test=False):
        self.page = page
        self.source_path = source_path
        self.cancel = cancel or threading.Event()
        self.progress = progress or (lambda _: None)
        self.allow_local_test = allow_local_test
        self.document = document_identity(page.url, allow_local_test=allow_local_test)
        self.specs, self.digest = read_code_specs(source_path)

    def _check(self, editor=None):
        if self.cancel.is_set():
            raise EditorError("已停止代码块语言处理。")
        if document_identity(self.page.url, allow_local_test=self.allow_local_test) != self.document:
            raise EditorError("目标文档已变化，已停止。")
        if read_markdown(self.source_path)[1] != self.digest:
            raise EditorError("Markdown 文件已变化，已停止。")
        if editor and editor.guard_changed():
            raise EditorError("检测到文档操作，已停止代码块语言处理。")

    def _stable_text(self, editor):
        previous = None
        attempts = 0
        deadline = time.monotonic() + CODE_LOAD_TIMEOUT_SECONDS
        while True:
            self._check(editor)
            attempts += 1
            try:
                text = editor.scan_document_text(cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
            except UncertainResult:
                previous = None
            else:
                complete = all(not spec.content or spec.content in text for spec in self.specs)
                if complete and previous is not None and text == previous:
                    return text
                previous = text if complete else None
            if attempts >= 2 and time.monotonic() >= deadline:
                raise EditorError("无法完整核对文档和代码块内容，未继续修改代码块。")
            if attempts == 1 or attempts % 5 == 0:
                self.progress("正在等待文档及代码块完整加载。")
            self.page.wait_for_timeout(750)

    def _observe(self, editor):
        observed = {}
        for _ in range(3):
            self._check(editor)
            try:
                for _window in editor.image_windows(cancelled=lambda: self.cancel.is_set() or editor.guard_changed()):
                    blocks = editor.root.evaluate("""root => [...root.querySelectorAll('[data-block-type="code"][data-record-id]')]
                      .map(b => ({id:b.getAttribute('data-record-id'),
                                  text:b.querySelector('.code-block-zone-container')?.innerText || ''}))""")
                    for block in blocks:
                        fragment = compact_text(block["text"])
                        fragments = observed.setdefault(block["id"], set())
                        if fragment:
                            fragments.add(fragment)
                try:
                    return match_code_blocks(self.specs, observed)
                except EditorError:
                    pass  # Late-rendered blocks may be available in another pass.
            except UncertainResult:
                pass
            self.page.wait_for_timeout(500)
        return match_code_blocks(self.specs, observed)

    def _reveal(self, editor, record_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
            raise EditorError("代码块标识无效，已停止。")
        initial = editor._scroll()
        start = initial["top"] if initial else 0
        wanted, bottom_hits, wrapped = start, 0, False
        for _ in range(500):
            self._check(editor)
            node = editor.root.locator(f'[data-record-id="{record_id}"]')
            if node.count() == 1:
                try:
                    node.scroll_into_view_if_needed(timeout=3000)
                    for _ in range(20):
                        self._check(editor)
                        block = editor.root.locator(f'[data-block-type="code"][data-record-id="{record_id}"]')
                        if block.count() == 1 and block.locator(".code-block-header-btn").count():
                            return block
                        self.page.wait_for_timeout(250)
                except PlaywrightError:
                    pass
            if not initial:
                break
            editor._scroll(wanted)
            self.page.wait_for_timeout(250)
            metrics = editor._scroll()
            if not metrics:
                break
            limit = max(0, metrics["height"] - metrics["client"])
            bottom_hits = bottom_hits + 1 if metrics["top"] >= limit - 2 else 0
            if bottom_hits >= 2:
                if wrapped or start < 1:
                    break
                wanted, bottom_hits, wrapped = 0, 0, True
                continue
            if wrapped and metrics["top"] >= start:
                break
            wanted = metrics["top"] + max(200, metrics["client"] * 0.6)
        raise EditorError("无法重新定位代码块，已停止。")

    def run(self):
        if not self.specs or not any(spec.language for spec in self.specs):
            raise EditorError("Markdown 中没有声明语言的代码块。")
        self._check()
        deadline = time.monotonic() + 15
        while True:
            self._check()
            try:
                editor = RichEditor(self.page, allow_data_images=self.allow_local_test)
                break
            except EditorError:
                if time.monotonic() >= deadline:
                    raise
                self.page.wait_for_timeout(500)
        editor.start_guard()
        changed = already = skipped = 0
        try:
            self.progress("正在核对正文和代码块内容，请勿操作文档。")
            baseline = self._stable_text(editor)
            record_ids = self._observe(editor)
            self.progress(f"已唯一匹配 {len(record_ids)} 个代码块。")
            for spec, record_id in zip(self.specs, record_ids):
                self._check(editor)
                if not spec.language:
                    skipped += 1
                    continue
                block = self._reveal(editor, record_id)
                button = block.locator(".code-block-header-btn").first
                current = button.inner_text().strip()
                if normalize_code_language(current) == spec.language:
                    already += 1
                    continue
                if current.casefold() not in ("plain text", "plaintext", "text"):
                    skipped += 1
                    self.progress(f"第 {spec.index + 1} 个代码块已设置为 {current}，保留现有设置。")
                    continue
                before = compact_text(block.locator(".code-block-zone-container").inner_text())
                button.evaluate("button => button.click()")
                self.page.wait_for_timeout(250)
                menu = self.page.get_by_role("menuitem", name=re.compile(r"^" + re.escape(spec.language) + r"\s*$", re.I))
                if menu.count() != 1:
                    button.evaluate("button => button.click()")
                    skipped += 1
                    self.progress(f"第 {spec.index + 1} 个代码块的语言 {spec.language} 不受飞书支持，已跳过。")
                    continue
                self._check(editor)
                menu.evaluate("item => item.click()")
                self.page.wait_for_timeout(500)
                self._check(editor)
                label = block.locator(".code-block-header-btn").first.inner_text().strip()
                after = compact_text(block.locator(".code-block-zone-container").inner_text())
                if normalize_code_language(label) != spec.language:
                    raise UncertainResult(f"第 {spec.index + 1} 个代码块的语言结果无法确认，已停止。")
                if before != after and self._stable_text(editor) != baseline:
                    raise UncertainResult(f"第 {spec.index + 1} 个代码块附近内容发生变化，已停止。")
                changed += 1
                self.progress(f"第 {spec.index + 1}/{len(self.specs)} 个代码块已设置为 {label}。")
            self._check(editor)
            if self._stable_text(editor) != baseline:
                raise UncertainResult("文档正文与处理前不同，请检查文档。")
            self.progress(f"代码语言处理完成：已恢复 {changed}，原本正确 {already}，跳过 {skipped}；正文核对一致。")
            return {"changed": changed, "already": already, "skipped": skipped}
        finally:
            editor.stop_guard()
