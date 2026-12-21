"""渲染器单元测试：这些用例就是「排版不能散」的验收清单。"""

from __future__ import annotations

from zhihu_mcp.render import (
    apply_image_urls,
    extract_images,
    local_image_paths,
    to_html,
    render_inline,
)


def test_heading_levels():
    html = to_html("# 一级\n\n## 二级\n\n### 三级")
    assert "<h1>一级</h1>" in html
    assert "<h2>二级</h2>" in html
    assert "<h3>三级</h3>" in html


def test_paragraph_merge_and_line_break():
    html = to_html("第一行\n第二行\n\n新段落")
    assert html.count("<p>") == 2
    assert "<br>" in html


def test_bold_italic_strike():
    html = render_inline("**粗** *斜* ~~删~~")
    assert "<strong>粗</strong>" in html
    assert "<em>斜</em>" in html
    assert "<del>删</del>" in html


def test_inline_code_protects_markdown():
    html = render_inline("用 `**not bold**` 表示字面星号")
    assert "<code>**not bold**</code>" in html
    assert "<strong>" not in html


def test_inline_code_is_escaped():
    html = render_inline("写 `a < b && c` 这样的表达式")
    assert "<code>a &lt; b &amp;&amp; c</code>" in html


def test_fenced_code_with_language():
    md = "```powershell\nGet-ChildItem $dir\n```"
    html = to_html(md)
    assert '<pre><code class="language-powershell">' in html
    assert "Get-ChildItem $dir" in html
    assert "```" not in html


def test_code_block_keeps_angle_brackets():
    html = to_html("```\n<div>a</div>\n```")
    assert "&lt;div&gt;a&lt;/div&gt;" in html


def test_table_with_header_and_align_row():
    md = "| 方法 | 结果 |\n|---|---|\n| `rd /s /q` | 空转 |\n| robocopy | 有效 |"
    html = to_html(md)
    assert html.count("<table>") == 1
    assert "<th>方法</th>" in html
    assert "<td>空转</td>" in html or "<td><code>rd /s /q</code></td>" in html
    assert "---" not in html


def test_unordered_and_ordered_lists():
    html = to_html("- 甲\n- 乙\n\n1. 一\n2. 二")
    assert html.count("<ul>") == 1
    assert html.count("<ol>") == 1
    assert html.count("<li>") == 4


def test_nested_list_opens_child_ul():
    html = to_html("- 父\n  - 子")
    assert html.count("<ul>") == 2
    assert "<li>子</li>" in html


def test_task_list_marks_state():
    html = to_html("- [x] 已完成\n- [ ] 未完成")
    assert "☑ 已完成" in html
    assert "☐ 未完成" in html


def test_blockquote():
    html = to_html("> 适用：Windows 11\n> 只讲思路")
    assert html.startswith("<blockquote>")
    assert "只讲思路" in html


def test_hr_between_sections():
    html = to_html("上面\n\n---\n\n下面")
    assert "<hr>" in html


def test_image_and_link():
    html = render_inline("![封面](https://pic1.zhimg.com/a.jpg) 见 [文档](https://example.com)")
    assert '<img src="https://pic1.zhimg.com/a.jpg" alt="封面">' in html
    assert '<a href="https://example.com">文档</a>' in html


def test_html_injection_is_escaped():
    html = render_inline("<script>alert(1)</script>")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_windows_line_endings():
    html = to_html("第一段\r\n\r\n# 标题\r\n正文")
    assert "<h1>标题</h1>" in html
    assert "\r" not in html


def test_table_cells_render_markdown():
    md = "| 项 | 说明 |\n|---|---|\n| **重点** | 见 `S-1-5-21` |"
    html = to_html(md)
    assert "<strong>重点</strong>" in html
    assert "<code>S-1-5-21</code>" in html


def test_solo_image_becomes_block_with_caption():
    html = to_html("![图1 系统防护页](C:/pic/a.jpg)\n\n下一段")
    assert '<p><img src="C:/pic/a.jpg" alt="图1 系统防护页"></p>' in html
    assert "<p><em>图1 系统防护页</em></p>" in html


def test_image_without_alt_has_no_caption():
    html = to_html("![](C:/pic/a.jpg)")
    assert "<em>" not in html
    assert "<img" in html


def test_local_image_paths_skips_urls():
    md = "![](C:/a.png)\n\n![](https://pic1.zhimg.com/b.jpg)\n\n![](./c/d.png)\n\n![](C:/a.png)"
    assert local_image_paths(md) == ["C:/a.png", "./c/d.png"]


def test_apply_image_urls_replaces_both_slash_styles():
    fragment = '<p><img src=".\\img\\a.png"></p><p><img src="./img/b.png"></p>'
    out = apply_image_urls(fragment, {".\\img\\a.png": "https://cdn/1.jpg",
                                      "./img/b.png": "https://cdn/2.jpg"})
    assert "https://cdn/1.jpg" in out
    assert "https://cdn/2.jpg" in out
    assert ".png" not in out


def test_apply_image_urls_keeps_unmapped_src():
    fragment = '<p><img src="https://pic1.zhimg.com/x.jpg"></p>'
    assert apply_image_urls(fragment, {"other.png": "https://cdn/1.jpg"}) == fragment


def test_extract_images_skips_code_examples():
    """代码块和行内代码里的图片语法是示例，不能被当成真图片去上传。"""
    md = (
        "正文第一段\n\n"
        "比如这样写 `![图注](本地路径)` 就是示例\n\n"
        "```markdown\n![x](a.png)\n```\n\n"
        "![真图](real.png)\n"
    )
    out, images = extract_images(md)
    assert len(images) == 1, f"应只认出 1 张真图，实际 {len(images)}"
    assert images[0]["src"] == "real.png", images[0]
    assert "![图注](本地路径)" in out, "行内代码里的示例被吞掉了"
    assert "![x](a.png)" in out, "代码块里的示例被吞掉了"
    assert "[[zhihu-img-0]]" in out


def test_local_image_paths_skips_code_examples():
    md = "`![a](fake.png)`\n\n```\n![b](also-fake.png)\n```\n\n![c](real.png)\n"
    assert local_image_paths(md) == ["real.png"]


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {name}: {exc}")
    print(f"\n{'全部通过' if not failed else str(failed) + ' 个失败'}")
    raise SystemExit(1 if failed else 0)