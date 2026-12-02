"""Prepare ordered image occurrences and safe rich-text clipboard content."""
from __future__ import annotations

from dataclasses import dataclass, asdict
import hashlib
import html
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from markdown_it import MarkdownIt

from .md_images import _find_bracket_end, _inline_destination, find_images, local_path, rewrite

URL_PREFIX = "https://feishu-md-helper.invalid/"
_TAGS = {"a", "p", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "em", "i",
         "s", "del", "u", "ul", "ol", "li", "blockquote", "pre", "code", "table", "thead", "tbody",
         "tr", "th", "td", "br", "hr"}
_BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "tr"}


class PlanError(Exception):
    pass


def normalize_code_language(language):
    language = (language or "").strip().lower()
    return {"mysql": "sql"}.get(language, language)


@dataclass
class Occurrence:
    index: int
    line: int
    source: str
    source_url: str
    local_path: str
    remote: bool
    original_syntax: str
    marker: str
    status: str = "PENDING"
    error: str = ""
    sha256: str = ""
    size: int = 0
    format: str = ""
    name: str = ""

    def image_spec(self):
        return {"source": self.source, "url": self.source_url, "local_path": self.local_path, "remote": self.remote}


@dataclass
class MarkdownPlan:
    source_path: str
    source_sha256: str
    nonce: str
    rich_html: str
    plain_text: str
    images: list[Occurrence]
    warnings: list[str]

    def to_dict(self):
        return asdict(self)


def _original_syntax(text, ref):
    if ref.reference_alt is not None:
        return text[ref.start:ref.end]
    if ref.placeholder_at is not None:
        start = ref.placeholder_at - 1
        if text[start:start + 2] == "![":
            closing = _find_bracket_end(text, start + 2)
            if closing >= 0 and text[closing + 1:closing + 2] == "(":
                dest = _inline_destination(text, closing + 2)
                if dest:
                    return text[start:dest[2]]
    # For HTML images, find the containing tag without interpreting unrelated text.
    start = text.rfind("<", 0, ref.start + 1)
    end = text.find(">", ref.end)
    if start >= 0 and end >= 0 and re.match(r"<\s*img\b", text[start:end + 1], re.I):
        return text[start:end + 1]
    return ""


class _Sanitizer(HTMLParser):
    def __init__(self, nonce, count):
        super().__init__(convert_charrefs=True)
        self.nonce, self.count = nonce, count
        self.parts = []
        self.text_parts = []
        self.emitted = []
        self.omit = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object"):
            self.omit += 1
            return
        if self.omit:
            return
        if tag == "img":
            source = dict(attrs).get("src") or ""
            match = re.fullmatch(re.escape(URL_PREFIX) + re.escape(self.nonce) + r"/(\d+)", source)
            if not match or int(match.group(1)) >= self.count:
                raise PlanError("有图片无法与原文位置对应，已停止导入。")
            index = int(match.group(1))
            marker = marker_for(self.nonce, index)
            self.emitted.append(index)
            self.parts.append(f"<span>{marker}</span>")
            self.text_parts.append(marker)
            return
        if tag not in _TAGS:
            return
        attributes = ""
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if urlsplit(href).scheme.lower() in ("http", "https", "mailto"):
                attributes = f' href="{html.escape(href, quote=True)}"'
        elif tag == "ol":
            start = dict(attrs).get("start", "")
            if str(start).isdigit():
                attributes = f' start="{start}"'
        elif tag == "code":
            # Preserve only a safe language class from fenced Markdown.
            # Feishu supports SQL but does not recognize the MySQL alias.
            for value in (dict(attrs).get("class") or "").split():
                match = re.fullmatch(r"language-([A-Za-z0-9][A-Za-z0-9_+.-]{0,39})", value)
                if match:
                    language = normalize_code_language(match.group(1))
                    attributes = f' class="language-{language}"'
                    break
        self.parts.append(f"<{tag}{attributes}>")
        if tag in ("br", "hr"):
            self.text_parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object"):
            self.omit = max(0, self.omit - 1)
            return
        if self.omit:
            return
        if tag in _TAGS and tag not in ("br", "hr"):
            self.parts.append(f"</{tag}>")
            if tag in _BLOCKS:
                self.text_parts.append("\n")

    def handle_data(self, data):
        if not self.omit:
            self.parts.append(html.escape(data))
            self.text_parts.append(data)


def marker_for(nonce, index):
    return f"FMH_{nonce}_{index:05d}_END"


def read_markdown(path):
    path = Path(path)
    if path.suffix.lower() != ".md" or not path.is_file():
        raise PlanError("请选择存在的 .md 文件。")
    try:
        raw = path.read_bytes()
        return raw.decode("utf-8-sig"), hashlib.sha256(raw).hexdigest()
    except (OSError, UnicodeError) as exc:
        raise PlanError(f"无法以 UTF-8 读取 Markdown：{exc}") from exc


def build_plan(path, *, nonce=None):
    path = Path(path).resolve()
    text, digest = read_markdown(path)
    nonce = nonce or uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise PlanError("任务标识无效。")
    refs = find_images(text)
    occurrences = []
    for index, ref in enumerate(refs):
        source = ref.source
        normalized = html.unescape(source.strip())
        scheme = urlsplit(normalized).scheme.lower()
        remote = scheme in ("http", "https")
        if remote:
            for char in ("(", ")", "&"):
                normalized = normalized.replace("\\" + char, char)
        resolved = None if remote else local_path(source, path)
        occurrences.append(Occurrence(index, text.count("\n", 0, ref.start) + 1, source,
                         normalized if remote else "", str(resolved) if resolved else "", remote,
                         _original_syntax(text, ref), marker_for(nonce, index)))
    changed = rewrite(text, [(ref, f"{URL_PREFIX}{nonce}/{i}") for i, ref in enumerate(refs)])
    renderer = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    sanitizer = _Sanitizer(nonce, len(refs))
    try:
        sanitizer.feed(renderer.render(changed))
        sanitizer.close()
    except Exception as exc:
        if isinstance(exc, PlanError):
            raise
        raise PlanError(f"Markdown 转换失败：{exc}") from exc
    if sanitizer.emitted != list(range(len(refs))):
        raise PlanError("图片出现顺序无法确认，已停止导入；请检查文档中的图片语法。")
    warnings = []
    if re.search(r"<(?!/?(?:img)\b)[a-z][^>]*>", text, re.I):
        warnings.append("原文 HTML 的自定义属性和不安全标签不会导入。")
    return MarkdownPlan(str(path), digest, nonce, "".join(sanitizer.parts), "".join(sanitizer.text_parts), occurrences, warnings)
