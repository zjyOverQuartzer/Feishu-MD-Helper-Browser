from pathlib import Path

import pytest

from app.planner import PlanError, build_plan


def test_interleaved_markdown_html_reference_and_code(tmp_path):
    path = tmp_path / "中文 文档.md"
    path.write_text("""文字 A

![甲](./图片/甲.png)

文字 B

![乙][ref]

<img src="https://example.org/c.png?x=1&amp;y=2">

`![示例](ignored.png)`

[ref]: <./图片/乙 图.png>
""", encoding="utf-8")
    plan = build_plan(path, nonce="a" * 32)
    assert [item.source for item in plan.images] == ["./图片/甲.png", "./图片/乙 图.png", "https://example.org/c.png?x=1&amp;y=2"]
    assert plan.images[2].source_url == "https://example.org/c.png?x=1&y=2"
    assert plan.images[0].local_path == str((tmp_path / "图片" / "甲.png").resolve())
    assert plan.images[0].original_syntax == "![甲](./图片/甲.png)"
    assert plan.images[1].original_syntax == "![乙][ref]"
    assert [plan.plain_text.index(i.marker) for i in plan.images] == sorted(plan.plain_text.index(i.marker) for i in plan.images)
    assert "<img" not in plan.rich_html and "ignored.png" in plan.plain_text


@pytest.mark.parametrize("title", ['(标题)', '"标题"', "'标题'"])
def test_title_is_not_part_of_image_source(tmp_path, title):
    path = tmp_path / "test.md"
    path.write_text(f"![x](image.png {title})", encoding="utf-8")
    assert build_plan(path).images[0].source == "image.png"


def test_tables_and_formatting_remain_in_html(tmp_path):
    path = tmp_path / "test.md"
    path.write_text("# 标题\n\n**粗体**\n\n| A | B |\n|---|---|\n|文字|![x](x.png)|", encoding="utf-8")
    plan = build_plan(path)
    assert "<h1>" in plan.rich_html and "<strong>" in plan.rich_html and "<table>" in plan.rich_html
    assert plan.images[0].marker in plan.rich_html


@pytest.mark.parametrize("language,expected", [
    ("java", "java"), ("JAVA", "java"), ("mysql", "sql"), ("xml", "xml"), ("properties", "properties"),
])
def test_fenced_code_preserves_a_safe_feishu_language_class(tmp_path, language, expected):
    path = tmp_path / "code.md"
    path.write_text(f"```{language}\nexample code\n```\n", encoding="utf-8")
    plan = build_plan(path)
    assert f'<pre><code class="language-{expected}">' in plan.rich_html
    assert "example code" in plan.plain_text


def test_code_language_sanitization_drops_other_attributes(tmp_path):
    path = tmp_path / "code.md"
    path.write_text('<pre><code class="language-java other" onclick="run()">x</code></pre>', encoding="utf-8")
    result = build_plan(path).rich_html
    assert '<code class="language-java">' in result
    assert "onclick" not in result and "other" not in result


def test_source_change_changes_sha_but_not_fixed_marker(tmp_path):
    path = tmp_path / "test.md"
    path.write_text("![x](x.png)", encoding="utf-8")
    first = build_plan(path, nonce="a" * 32)
    path.write_text("改动\n\n![x](x.png)", encoding="utf-8")
    second = build_plan(path, nonce="a" * 32)
    assert first.source_sha256 != second.source_sha256
    assert first.images[0].marker == second.images[0].marker
