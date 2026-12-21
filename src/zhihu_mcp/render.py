"""Markdown -> 知乎可粘贴 HTML 的转换器（自研，零第三方依赖）。

设计目标只有一个：粘进知乎编辑器后，标题、加粗、代码块、表格、引用、
列表的排版不能散。所有规则都是针对知乎编辑器实测行为写的，见 docs/渲染规则.md。
"""

from __future__ import annotations

import html as _html
import re

__all__ = [
    "to_html", "to_document", "render_inline", "apply_image_urls",
    "local_image_paths", "extract_images", "suggest_topics",
]

_FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([\w+#.-]*)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_TASK = re.compile(r"^\[([ xX])\]\s+(.*)$")
_HR = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")

_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_STRIKE = re.compile(r"~~(.+?)~~")
_CODE_FENCE = re.compile(r"```.*?```", re.S)


def _escape(text: str) -> str:
    return _html.escape(text, quote=False)


def _mask_code(markdown: str) -> tuple[str, list[str]]:
    """把围栏代码块和行内代码临时摘出来，留 \x01n\x01 占位。

    代码块里出现的 ![图注](路径) 多半是在举例子、写文档，不是真的插图。
    不摘掉的话，extract_images 会把它当成真图片去上传，报"图片不存在"。
    """
    stashed: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        stashed.append(m.group(0))
        return f"\x01{len(stashed) - 1}\x01"

    masked = _CODE_FENCE.sub(_stash, markdown)
    masked = _INLINE_CODE.sub(_stash, masked)
    return masked, stashed


def _unmask(text: str, stashed: list[str]) -> str:
    return re.sub(r"\x01(\d+)\x01", lambda m: stashed[int(m.group(1))], text)


def render_inline(text: str) -> str:
    """渲染行内元素。先摘出行内代码，避免其中的符号被当成语法。"""
    stashed: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        stashed.append(f"<code>{_escape(m.group(1).strip())}</code>")
        return f"\x01{len(stashed) - 1}\x01"

    out = _INLINE_CODE.sub(_stash, text)
    out = _escape(out)
    out = _IMAGE.sub(lambda m: f'<img src="{m.group(2)}" alt="{m.group(1)}">', out)
    out = _LINK.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', out)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _ITALIC.sub(r"<em>\1</em>", out)
    out = _STRIKE.sub(r"<del>\1</del>", out)
    return re.sub(r"\x01(\d+)\x01", lambda m: stashed[int(m.group(1))], out)


def _render_table(rows: list[str]) -> str:
    def cells(line: str) -> list[str]:
        line = line.strip()
        if line.startswith("|"):
            line = line[1:]
        if line.endswith("|"):
            line = line[:-1]
        return [c.strip() for c in line.split("|")]

    header: list[str] | None = None
    body: list[list[str]] = []
    for idx, raw in enumerate(rows):
        if idx == 1 and _TABLE_SEP.match(raw):
            continue
        parsed = cells(raw)
        if header is None:
            header = parsed
        else:
            body.append(parsed)

    width = max([len(header or [])] + [len(r) for r in body]) if (header or body) else 0
    parts = ["<table>"]
    if header:
        padded = header + [""] * (width - len(header))
        parts.append("<tr>" + "".join(f"<th>{render_inline(c)}</th>" for c in padded) + "</tr>")
    for row in body:
        padded = row + [""] * (width - len(row))
        parts.append("<tr>" + "".join(f"<td>{render_inline(c)}</td>" for c in padded) + "</tr>")
    parts.append("</table>")
    return "".join(parts)


def to_html(markdown: str) -> str:
    """把 Markdown 正文转换成 HTML 片段（不含 <html> 外壳）。"""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    total = len(lines)
    paragraph: list[str] = []
    list_stack: list[tuple[int, str]] = []  # (缩进, "ul"/"ol")

    def flush_paragraph() -> None:
        if paragraph:
            out.append("<p>" + "<br>".join(render_inline(l.strip()) for l in paragraph) + "</p>")
            paragraph.clear()

    def close_lists(depth: int = 0) -> None:
        while len(list_stack) > depth:
            out.append(f"</{list_stack.pop()[1]}>")

    while i < total:
        line = lines[i]
        stripped = line.strip()

        fence = _FENCE.match(line)
        if fence:
            flush_paragraph()
            close_lists()
            marker = fence.group(2)[0] * 3
            lang = fence.group(3) or ""
            i += 1
            buf: list[str] = []
            while i < total and not lines[i].strip().startswith(marker):
                buf.append(lines[i])
                i += 1
            i += 1  # 跳过收尾围栏
            cls = f' class="language-{lang}"' if lang else ""
            out.append(f"<pre><code{cls}>{_escape(chr(10).join(buf))}</code></pre>")
            continue

        if not stripped:
            flush_paragraph()
            close_lists()
            i += 1
            continue

        if _HR.match(line):
            flush_paragraph()
            close_lists()
            out.append("<hr>")
            i += 1
            continue

        heading = _HEADING.match(stripped)
        if heading:
            flush_paragraph()
            close_lists()
            level = min(len(heading.group(1)), 6)
            out.append(f"<h{level}>{render_inline(heading.group(2).strip())}</h{level}>")
            i += 1
            continue

        if stripped.startswith("|") and "|" in stripped[1:]:
            nxt = lines[i + 1] if i + 1 < total else ""
            if _TABLE_SEP.match(nxt):
                flush_paragraph()
                close_lists()
                block: list[str] = []
                while i < total and lines[i].strip().startswith("|"):
                    block.append(lines[i])
                    i += 1
                out.append(_render_table(block))
                continue

        if stripped.startswith(">"):
            flush_paragraph()
            close_lists()
            quoted: list[str] = []
            while i < total and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append("<blockquote><p>" + "<br>".join(render_inline(q) for q in quoted) + "</p></blockquote>")
            continue

        item = _LIST_ITEM.match(line)
        if item:
            flush_paragraph()
            indent = len(item.group(1).expandtabs(4))
            kind = "ol" if item.group(2)[0].isdigit() else "ul"
            while list_stack and indent < list_stack[-1][0]:
                out.append(f"</{list_stack.pop()[1]}>")
            if not list_stack or indent > list_stack[-1][0]:
                out.append(f"<{kind}>")
                list_stack.append((indent, kind))
            elif list_stack[-1][1] != kind:
                out.append(f"</{list_stack.pop()[1]}>")
                out.append(f"<{kind}>")
                list_stack.append((indent, kind))
            content = item.group(3)
            task = _TASK.match(content)
            if task:
                box = "☑" if task.group(1).lower() == "x" else "☐"
                content = f"{box} {task.group(2)}"
            out.append(f"<li>{render_inline(content)}</li>")
            i += 1
            continue

        close_lists()

        # 独占一段的图片：单独成块，alt 当图注，避免图片和图注挤在同一段里
        solo_image = re.fullmatch(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", stripped)
        if solo_image:
            flush_paragraph()
            alt, src = solo_image.group(1), solo_image.group(2)
            out.append(f'<p><img src="{_escape(src)}" alt="{_escape(alt)}"></p>')
            if alt.strip():
                out.append(f"<p><em>{render_inline(alt)}</em></p>")
            i += 1
            continue

        paragraph.append(line)
        i += 1

    flush_paragraph()
    close_lists()
    return "\n".join(out)


def local_image_paths(markdown: str) -> list[str]:
    """按出现顺序取出正文里所有本地图片路径（http/https 除外）。

    代码块和行内代码里提到的图片语法不算，那是示例文本。
    """
    masked, _stashed = _mask_code(markdown)
    seen: list[str] = []
    for m in _IMAGE.finditer(masked):
        src = m.group(2).strip("<>")
        if src.startswith(("http://", "https://", "data:")):
            continue
        if src not in seen:
            seen.append(src)
    return seen


def extract_images(markdown: str) -> tuple[str, list[dict[str, str]]]:
    """把本地图片从正文里摘出来，原位换成占位符。

    知乎的图片必须走它自己的上传通道，而上传接口返回的是带 auth_key 的
    私链（约一小时失效），拿不到可长期使用的公网地址。所以正文先粘进去、
    图片位置留占位符，粘完再按占位符逐张就地插入——图片地址由知乎自己写，
    我们完全不碰。返回 (去掉图片的 markdown, [{token, alt, src}])。
    """
    images: list[dict[str, str]] = []
    masked, stashed = _mask_code(markdown)

    def repl(m: re.Match[str]) -> str:
        src = m.group(2).strip("<>")
        if src.startswith(("http://", "https://", "data:")):
            return m.group(0)
        idx = len(images)
        images.append({"token": f"[[zhihu-img-{idx}]]", "alt": m.group(1).strip(), "src": src})
        return f"[[zhihu-img-{idx}]]"

    return _unmask(_IMAGE.sub(repl, masked), stashed), images


_TOPIC_SPLIT = re.compile(r"[，、。；：！？,.;:!?（）()\[\]「」《》\s/]+")
_TOPIC_NOISE = re.compile(r"^[一二三四五六七八九十\d.、#\s]+")
_TOPIC_BAD = re.compile(r"[，。；：！？,.;:!?（）()\[\]「」《》\"'“”‘’…—/]")
_TOPIC_STOP = {
    "现象", "原因", "结论", "背景", "流程", "原因分析", "问题", "总结", "前言",
    "现象一", "第一步", "第二步", "注意事项", "任务清单", "几句提醒", "怎么处理",
    "怎么自查", "写在前面", "复盘", "影响面",
}


def _article_title(markdown: str) -> str:
    """猜文章标题：跳过空行和以 `>` 开头的导语引用，取第一行正文/标题。"""
    for line in markdown.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        return stripped
    return ""


def topic_candidates(markdown: str, limit: int = 8, title: str = "") -> list[dict]:
    """给出可审阅的话题候选：每个词带分数、频次、是否出现在标题里。

    话题挂错比不挂更糟——一篇讲"回收站删不掉"的文章挂上"数据恢复"，会吸来
    一批要找回文件的读者，答非所问。所以这里不只给结论，把依据一起摊开：
    标题里的词权重最高，纯靠正文词频挤进来的词排在后面，人可以一眼看出
    "这个词凭什么出现"。
    """
    title = (title or _article_title(markdown)).strip()
    scored: dict[str, int] = {}

    def push(word: str, weight: int) -> None:
        word = _TOPIC_NOISE.sub("", word).strip(" 　·-—`")
        if len(word) < 2 or len(word) > 8:
            return
        if _TOPIC_BAD.search(word) or word in _TOPIC_STOP:
            return
        scored[word] = scored.get(word, 0) + weight

    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            push(stripped.lstrip("#").strip(), 3 if level <= 2 else 1)
    for bold in _BOLD.findall(markdown):
        push(bold, 2)

    freq = {word: hits for word, hits in _frequency_counts(markdown).items() if hits >= 4}
    words = list(dict.fromkeys([*scored, *freq]))

    out: list[dict] = []
    for word in words:
        in_title = word in title
        score = scored.get(word, 0) * 3 + freq.get(word, 0)
        if in_title:
            score += 20
        out.append({
            "topic": word,
            "score": score,
            "in_title": in_title,
            "freq": freq.get(word, 0),
            "from_heading": word in scored,
        })
    text = title + "\n" + markdown
    out = [c for c in out
           if not _MEASURE.match(c["topic"]) and not _is_slice(text, c["topic"])]
    out = _drop_fragments(out)
    out.sort(key=lambda c: (-c["score"], len(c["topic"])))
    return out[:limit]


_MEASURE = re.compile(r"^[0-9一二三四五六七八九十百千万亿]+(级|个|条|次|种|倍|年|月|天)?$")


def _is_slice(text: str, word: str) -> bool:
    """word 是不是某个更长词被切下来的一片。

    判据很直接：它在全文里每次出现，左边都是同一个字（或右边都是同一个字），
    说明那个字本来属于这个词——「滤驱动」的左邻永远是「过」，它就是「过滤驱动」
    被切出来的碎片；「回收站」的左右邻一直在变，说明它是独立的词。
    """
    idxs = [m.start() for m in re.finditer(re.escape(word), text)]
    if len(idxs) < 2:
        return False

    def solid(ch: str) -> bool:
        return bool(ch.strip()) and not re.match(r"[\s，。、：；！？（）《》,.:;!?()\-—0-9]", ch)

    lefts = {text[i - 1] for i in idxs if i > 0}
    rights = {text[i + len(word)] for i in idxs if i + len(word) < len(text)}
    if len(lefts) == 1 and solid(next(iter(lefts))):
        return True
    if len(rights) == 1 and solid(next(iter(rights))):
        return True
    return False


def _drop_fragments(candidates: list[dict]) -> list[dict]:
    """丢掉被更长候选"包住"的碎片词。

    中文没分词时会产生这种噪声：标题里有「回收站」，n-gram 同时会产出「回收」
    和「收站」，三者频次往往一样。这类碎片挂上去既不是话题也不通顺，判据是
    "被更长的候选包含、且分数没比它低"。
    """
    kept: list[dict] = []
    for item in candidates:
        word = item["topic"]
        swallowed = any(
            len(other["topic"]) > len(word)
            and word in other["topic"]
            and other["score"] >= item["score"] * 0.9
            for other in candidates
        )
        if not swallowed:
            kept.append(item)
    return kept


def suggest_topics(markdown: str, limit: int = 5, title: str = "") -> list[str]:
    """提炼候选话题，优先用标题里出现过的词。

    话题是别人找文章的入口，标准是"这词能不能准确概括文章"。标题是作者自己
    定的主题，出现在标题里的词才算强信号；只靠正文词频冒出来的词（比如一篇
    讲"删不掉"的文章里高频出现的"恢复"）容易把话题挂偏，所以排在后面，并且
    最多占三分之一名额。

    给了 title 就按它判"在不在标题里"，没给就跳过导语引用猜一个。
    """
    candidates = topic_candidates(markdown, limit * 4, title=title)
    picked: list[str] = []

    def take(item: dict) -> None:
        word = item["topic"]
        if any(word in p or p in word for p in picked):
            return
        picked.append(word)

    for item in candidates:
        if len(picked) >= limit:
            break
        if item["in_title"]:
            take(item)

    off_title = [c for c in candidates if not c["in_title"]]
    quota = max(1, limit // 3)
    for item in off_title[:quota]:
        if len(picked) >= limit:
            break
        take(item)
    return picked[:limit]


def _frequency_counts(markdown: str) -> dict[str, int]:
    """同一分句内 2~6 字词组的出现次数，用来近似"这篇文章反复在说哪个词"。"""
    text = _TOPIC_STRIP.sub(" ", markdown)
    counts: dict[str, int] = {}
    for chunk in _TOPIC_CUT.split(text):
        if len(chunk) < 2:
            continue
        for size in (2, 3, 4, 5, 6):
            for i in range(len(chunk) - size + 1):
                gram = chunk[i:i + size]
                if not all("\u4e00" <= ch <= "\u9fff" for ch in gram):
                    continue
                if set(gram) & _NGRAM_BAD_CHARS:
                    continue
                counts[gram] = counts.get(gram, 0) + 1
    return counts


_NGRAM_BAD_CHARS = set("的了是在和与就不没我你他她它这那什么一个也都还很更把被让给对从到为以而及或但如果所以因为可以会要能说着过地得之其")
_TOPIC_STRIP = re.compile(r"[`*#>|\-—_=~\[\]()（）【】「」《》\"'“”‘’]")
_TOPIC_CUT = re.compile(r"[，。；：！？,.;:!?\s、…—|/]+")


def topics_by_frequency(markdown: str, limit: int = 5) -> list[str]:
    """按重复出现的词组提炼话题。

    中文没有分词依赖，这里用「同一分句内 2~6 字词组出现次数」来代替：
    一篇文章反复提到的名词，出现频次一定显著高于其他词。含虚词的字组
    直接丢掉，再按次数降序、长词组优先去重叠。
    """
    # 次数够、且长词组优先：短词若是长词的一部分就不重复收
    counts = _frequency_counts(markdown)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1] * len(kv[0]), -kv[1]))
    picked: list[str] = []
    for word, hits in ranked:
        if hits < 4:
            continue
        if any(word in p or p in word for p in picked):
            continue
        picked.append(word)
        if len(picked) >= limit:
            break
    return picked


def apply_image_urls(fragment: str, mapping: dict[str, str]) -> str:
    r"""把 HTML 里的本地图片路径替换成上传后的 CDN 地址。

    同时匹配原样路径和斜杠方向相反的写法——Windows 上 Markdown 里
    写 `![](.\img\a.png)` 还是 `![](./img/a.png)` 都得能对上。
    """
    out = fragment
    for local, cdn in mapping.items():
        variants = {local, local.replace("\\", "/"), local.replace("/", "\\")}
        for variant in variants:
            out = out.replace(f'src="{variant}"', f'src="{cdn}"')
    return out


_PREVIEW_CSS = """
:root{color-scheme:light}
body{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:16px;
line-height:1.85;color:#1a1a1a;max-width:720px;margin:36px auto 80px;padding:0 22px;}
h1{font-size:26px;line-height:1.5;margin:0 0 24px;}
h2{font-size:21px;margin:32px 0 14px;padding-left:10px;border-left:4px solid #0084ff;}
h3{font-size:18px;margin:22px 0 10px;color:#0b63c5;}
p{margin:14px 0;}
blockquote{margin:18px 0;padding:10px 16px;background:#f5f7fa;border-left:3px solid #c6ccd6;color:#545d6b;}
pre{background:#f6f8fa;border:1px solid #e3e8ef;border-radius:6px;padding:14px 16px;
overflow:auto;font-size:13.5px;line-height:1.65;}
code{font-family:Consolas,"Courier New",monospace;}
p code,li code,td code{background:#f0f2f5;padding:1px 5px;border-radius:3px;font-size:14px;}
pre code{background:none;padding:0;}
table{border-collapse:collapse;width:100%;margin:16px 0;font-size:14.5px;}
th,td{border:1px solid #dcdfe6;padding:7px 11px;text-align:left;vertical-align:top;}
th{background:#f3f6fa;}
ul,ol{margin:14px 0 14px 24px;}
li{margin:7px 0;}
hr{border:none;border-top:1px solid #e3e8ef;margin:26px 0;}
img{max-width:100%;}
a{color:#0084ff;}
.zhihu-mcp-preview-note{max-width:720px;margin:20px auto -10px;padding:8px 14px;border-radius:6px;
background:#fff8e6;border:1px solid #ffe1a8;color:#7a5b00;font-size:13px;}
"""


def to_document(markdown: str, title: str = "") -> str:
    """生成用于本地预览的完整 HTML 文档。"""
    head = f"<h1>{_escape(title)}</h1>\n" if title else ""
    note = '<div class="zhihu-mcp-preview-note">本地预览 · 用 zhihu-mcp 渲染，实际效果以知乎编辑器为准</div>'
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>{_escape(title or '预览')}</title><style>{_PREVIEW_CSS}</style></head><body>"
        f"{note}{head}{to_html(markdown)}</body></html>"
    )