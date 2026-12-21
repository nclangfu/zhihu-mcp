"""MCP 服务器入口：把 Markdown 保真写进知乎草稿，并做发布前设置与体检。

工具一览：
  zhihu_render_preview  — 只渲染，不碰浏览器，随时可调
  zhihu_save_draft      — 写入知乎草稿（正文、图片、封面、文末声明）
  zhihu_prepublish      — 填发布设置 + 返回发布前体检，**不点发布**
  zhihu_upload_image    — 本地图片上传知乎，返回 CDN 地址
  zhihu_list_drafts     — 查本工具经手过的草稿记录

边界：发布与删除草稿都不由本工具执行。两者都是不可逆动作，代码里没有对应路径。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import anyio

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except Exception:  # noqa: BLE001 - mcp 2.x 把 FastMCP 改名为 MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServer

try:  # 工具注解：mcp 1.x / 2.x 均在 mcp.types
    from mcp.types import ToolAnnotations
except Exception:  # noqa: BLE001
    ToolAnnotations = None

from . import browser, storage
from .config import settings
from .render import extract_images, suggest_topics, to_document, to_html

mcp = _MCPServer("zhihu-mcp")


def _ann(**kwargs):
    """构造 MCP 工具注解；SDK 不支持时返回 None，不影响工具注册。

    口径：read_only_hint 表示不修改外部环境；destructive_hint 仅用于不可逆删除；
    idempotent_hint 表示重复同参调用结果一致；open_world_hint 表示会访问知乎等外部实体。
    """
    if ToolAnnotations is None:
        return None
    return ToolAnnotations(**kwargs)


async def _in_browser(fn, *args):
    """Playwright 同步 API 不能跑在事件循环线程里，丢到工作线程执行。

    keep_open=True（默认）走常驻会话：专用线程持有 Chrome，工具返回不关闭，窗口停在
    草稿页、下次调用复用免冷启动；keep_open=False 退回“每次用完即关”的 with_page。
    """
    if settings.keep_open_default:
        return await anyio.to_thread.run_sync(lambda: browser.run_in_session(fn, *args))
    return await anyio.to_thread.run_sync(lambda: browser.with_page(lambda page: fn(page, *args)))


def _preview_path(title: str) -> Path:
    safe = "".join(c for c in title if c not in '\\/:*?"<>|').strip()[:40] or "untitled"
    return settings.preview_dir / f"{safe}-{int(time.time())}.html"


def resolve_footer(explicit: str, auto_footer: bool, default_footer: str) -> str:
    """决定本次写入用哪段文末署名。

    优先级：调用方显式传入的非空 footer > 自动默认署名 > 空（不追加）。
    显式传了就永远用显式值，即使 auto_footer=True；auto_footer=False 且未显式传则不追加。
    """
    explicit = (explicit or "").strip()
    if explicit:
        return explicit
    if auto_footer and (default_footer or "").strip():
        return default_footer.strip()
    return ""


def resolve_check_duplicates(explicit: bool | None, default: bool) -> bool:
    """check_duplicates=None 时回落配置默认；显式 True/False 永远优先。"""
    return default if explicit is None else bool(explicit)


@mcp.tool(annotations=_ann(read_only_hint=True, idempotent_hint=True, open_world_hint=False))
def zhihu_render_preview(title: str, markdown: str) -> dict:
    """把 Markdown 渲染成知乎可用的 HTML，并写一份本地预览文件。

    Args:
        title: 文章标题
        markdown: 正文 Markdown
    """
    html = to_html(markdown)
    path = _preview_path(title)
    path.write_text(to_document(markdown, title), encoding="utf-8")
    return {
        "ok": True,
        "title": title,
        "html_chars": len(html),
        "markdown_chars": len(markdown),
        "blocks": html.count("<"),
        "preview_file": str(path),
        "提示": "预览是本地渲染，最终效果以知乎编辑器为准；确认没问题再调 zhihu_save_draft",
    }


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def zhihu_save_draft(
    title: str,
    markdown: str,
    images: list[str] | None = None,
    cover: str = "",
    footer: str = "",
    auto_footer: bool = True,
    check_duplicates: bool | None = None,
) -> dict:
    """写入知乎草稿（不发布）。

    正文里的本地图片会就地插入，封面会一起传上去（封面是会存进草稿的）。
    投稿问题、创作声明、话题、内容来源不随草稿保存，必须由 zhihu_prepublish
    在你点发布之前再填一遍。

    写入前会先扫一眼草稿箱，看看已经躺了几条同名草稿——长文改几版就容易攒出
    一堆，攒到几十条时人往往没感觉。这条提示不影响写入，只是让你知道。

    Args:
        title: 文章标题，最多 100 字
        markdown: 正文 Markdown；图片写 ![图注](本地路径或 https 地址)
        images: 可选，正文里没引用但要追加到末尾的图片
        cover: 可选，封面图本地路径
        footer: 可选，文末署名/声明；显式传非空时优先于默认署名。知乎自带的创作
                声明只有 6 个固定选项，自定义文案只能落在正文末尾。
        auto_footer: 可选，默认 True：未显式传 footer 时自动追加内置 Mao 署名
                （settings.default_footer，可用环境变量或本机 default_footer.txt 覆盖）；
                传 False 且未传 footer 则不追加。
        check_duplicates: 可选，写入前查同名草稿；None 表示用配置默认（默认开，
                多花约十秒），显式 True/False 覆盖。
    """
    if not title.strip():
        return {"ok": False, "error": "标题不能为空"}
    if len(title) > 100:
        return {"ok": False, "error": f"知乎标题上限 100 字，当前 {len(title)} 字"}

    fragment = to_html(extract_images(markdown)[0])
    _, placeholders = extract_images(markdown)
    suggested = suggest_topics(markdown, title=title)

    footer_text = resolve_footer(footer, auto_footer, settings.default_footer)
    footer_source = "explicit" if (footer or "").strip() else ("default" if footer_text else "none")
    check_dup = resolve_check_duplicates(check_duplicates, settings.check_duplicates_default)

    def work(page) -> dict:
        # 先看一眼草稿箱里有没有同名稿。放在最前面：一旦进了编辑器，页面就被
        # 覆盖成空白稿，再想去列表页核对就得另开页面
        duplicates: dict = {"count": 0, "ids": [], "scanned": 0}
        if check_dup:
            try:
                browser.open_draft_list(page)
                duplicates = browser.count_same_title(page, title)
            except Exception:  # noqa: BLE001 - 查重失败不能挡住写入
                duplicates = {"count": 0, "ids": [], "scanned": 0, "error": "查重没跑起来"}

        browser.open_editor(page)
        browser.set_title(page, title)
        browser.clear_body(page)
        browser.insert_html(page, fragment)
        inserted: list[str] = []
        failed: dict[str, str] = {}
        for item in placeholders:
            try:
                browser.insert_image_at_marker(page, item["token"], item["src"])
                inserted.append(item["src"])
            except browser.ZhihuError as exc:
                failed[item["src"]] = str(exc)
        # 正文里没引用、只在 images 参数里给的图，追加到末尾
        for extra in images or []:
            try:
                browser.append_image(page, extra)
                inserted.append(extra)
            except browser.ZhihuError as exc:
                failed[extra] = str(exc)

        publish_state: dict[str, str] = {}
        footer_error: str | None = None
        if footer_text:
            try:
                browser.append_footer(page, footer_text)
                publish_state["footer"] = "文末署名已插入"
            except browser.ZhihuError as exc:
                footer_error = str(exc)
                publish_state["footer"] = f"文末署名未插入：{exc}"
        if cover:
            try:
                publish_state["cover"] = browser.set_cover(page, cover)
            except browser.ZhihuError as exc:
                publish_state["cover"] = f"封面未设置：{exc}"
        publish_state["source"] = browser.source_status(page)

        draft_url = browser.current_draft_url(page)
        try:
            # 关浏览器前等正文长度稳定，给知乎异步自动保存留出时间，避免最后一段（含署名）没存上
            browser.wait_draft_settled(page)
        except Exception:  # noqa: BLE001 - 等待失败不影响已写入的草稿
            pass
        return {"url": draft_url, "inserted": inserted,
                "failed": failed, "publish": publish_state,
                "duplicates": duplicates,
                "footer_error": footer_error, "footer_source": footer_source}

    try:
        result = await _in_browser(work)
    except browser.LoginRequired as exc:
        return {"ok": False, "error": str(exc), "action": "运行 python -m zhihu_mcp.login 登录后重试"}
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    draft = storage.create_draft(title, result["url"])
    dup = result.get("duplicates") or {}
    dup_count = int(dup.get("count") or 0)
    out = {
        "ok": True,
        "draft_id": draft.draft_id,
        "draft_url": draft.url,
        "uploaded_images": result["inserted"],
        "failed_images": result["failed"],
        "publish_settings": result["publish"],
        "建议话题": suggested,
        "草稿箱同类": {
            "同名条数": dup_count,
            "扫描条数": dup.get("scanned", 0),
            "同名草稿": dup.get("ids", []),
        },
        "下一步": "用 zhihu_prepublish 把封面/问题/声明/话题/来源填好并体检；发布由你自己在页面上点",
    }
    footer_error = result.get("footer_error")
    out["footer_status"] = {
        "applied": bool(footer_text) and not footer_error,
        "source": result.get("footer_source", "none"),
        "error": footer_error,
    }
    if footer_error:
        out.setdefault("warnings", []).append(
            f"文末署名没插进去：{footer_error}。草稿已保存，可在页面手动补，"
            "或对该草稿调用 zhihu_prepublish(footer=...) 补插。"
        )
    if dup_count:
        out["提醒"] = (f"草稿箱里原来就有 {dup_count} 条同名草稿，连同这条共 {dup_count + 1} 条。"
                       f"定稿后可以用 zhihu_delete_draft 清掉多余的（两步式，需要你确认）")
    return out


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def zhihu_set_publish_options(
    draft_url: str,
    markdown: str = "",
    cover: str = "",
    question: str = "",
    question_related: list[int] | None = None,
    question_level: str = "auto",
    declaration: str = "",
    topics: list[str] | None = None,
    source: str = "",
    gift: bool | None = None,
) -> dict:
    """给已有草稿补发布设置：封面、投稿问题、创作声明、话题、内容来源。

    每项都是传了才动，不传就跳过；一条都不用重写正文。

    Args:
        draft_url: 草稿地址，/p/<id>/edit 那个
        markdown: 可选，正文 Markdown；只用来自动提炼话题，不写入
        cover: 可选，封面图本地路径
        question: 可选，投稿问题的搜索词（不是问题标题）。可以用「；」隔开多组，
                  比如「回收站 删不掉；回收站 无法清空」，工具会逐组搜索、合并去重。
                  **第一次调用只返回候选不投稿**，看过标题再用 question_related 指认
        question_related: 可选，候选下标列表。只把这篇文章真能回答的那几条的下标
                  放进来（如 [1, 4, 7]），工具会在里面按"关注多、回答少"取最高的投。
                  不传就一条都不投——相关性工具判断不了，别指望它替你猜
        question_level: 可选，这篇稿子处在哪一层，决定用什么筛候选：
                  - `L3-L4`：常规手段已经失效（安全模式、命令行、PE 都试过）
                  - `L1-L2`：普通排障，读者会直接说"回收站清不空"
                  - `auto`（默认）：按话题里的措辞猜
                  区别在筛法：L3-L4 的人往往已经不知道问题出在哪个对象上，只会说
                  "这个文件删不掉"，这时用对象词（回收站/C盘）筛等于把最该找的人
                  筛掉，所以改按症状词（删不掉/拒绝访问/安全模式）筛。
        declaration: 可选，创作声明。**优先传语义值，不要写全称**：
                  - `ai`   → 内容由 AI 参与撰写时用。知乎那项全称是
                             「包含 AI 辅助创作 作者对内容负责」，本身已经包含
                             "作者对内容负责"，不用再单独声明责任。
                  - `none` → 纯自己写的内容用它，或干脆不传这个参数。
                  - 其余按原文匹配：包含剧透 / 包含医疗建议 / 虚构创作 / 包含理财内容。
                  要点：**自己写的内容不要挂 AI 声明**，挂了等于误标成 AI 生成。
        topics: 可选，话题列表；留空且给了 markdown 就自动提炼
        source: 可选，内容来源类型；留空只做校验提示
        gift: 可选，送礼物开关。**这是读者送、作者收的收益入口**，不是作者花钱；
              True 开启（读者可送）、False 关闭、不传就不碰。读者觉得文章不行
              自然不会送，开关本身没副作用，所以这里不做自动判断，由调用方决定。
    """
    topic_list = topics or (suggest_topics(markdown) if markdown else [])

    def work(page) -> dict:
        browser.open_draft(page, draft_url)
        state: dict[str, Any] = {}
        if cover:
            try:
                state["cover"] = browser.set_cover(page, cover)
            except browser.ZhihuError as exc:
                state["cover"] = f"封面未设置：{exc}"
        if question:
            try:
                hint = " ".join(topic_list or []) or question
                picked = browser.set_question(page, question, hint=hint,
                                              related=question_related,
                                              level=question_level)
                if picked.get("picked"):
                    state["question"] = (f"已投稿：{picked['picked']}"
                                         f"（{picked['answers']}答/{picked['followers']}关注，"
                                         f"{picked.get('verdict', '')}）")
                    if picked.get("topics"):
                        state["question_topics"] = picked["topics"]
                        state["question_topics_hint"] = (
                            "这个问题自带的话题。想挂的话直接把词传给 topics 参数，"
                            "比自己猜准——实测同一篇稿子，正文词频出来的是「条目」"
                            "「文件」「目录」，而问题自带的是「Microsoft Windows」"
                            "「电脑知识」「桌面文件删不掉」")
                else:
                    state["question"] = f"未投稿：{picked.get('need') or picked.get('reason', '')}"
                # 整张表原样交出去，不缩成一句话：
                # 上游 AI 拿着自己的正文来匹配，靠的正是日期、方向、是否已被答完、
                # 问题描述这些证据。拼成"[5] 标题（5答/5关注）"等于把证据删了。
                state["question_candidates"] = picked.get("candidates", [])
                state["question_level"] = picked.get("level", "")
                state["article_intent"] = picked.get("article_intent", "")
            except browser.ZhihuError as exc:
                state["question"] = f"投稿未设置：{exc}"
        if declaration:
            try:
                state["declaration"] = browser.set_declaration(page, declaration)
            except browser.ZhihuError as exc:
                state["declaration"] = f"声明未设置：{exc}"
        if topic_list:
            added = browser.add_topics(page, topic_list)
            missing = [t for t in topic_list if t not in added]
            state["topics"] = "、".join(added) if added else "话题没加上"
            if missing:
                state["topics_missing"] = (
                    f"话题库里没找到：{'、'.join(missing)}（不凑数，跳过）")
        if source:
            try:
                state["source"] = browser.add_source(page, source)
            except browser.ZhihuError as exc:
                state["source"] = f"来源未标注：{exc}"
        else:
            state["source"] = browser.source_status(page)
        if gift is not None:
            try:
                state["gift"] = browser.set_gift(page, gift)
            except browser.ZhihuError as exc:
                state["gift"] = f"送礼物未设置：{exc}"
        return state

    try:
        state = await _in_browser(work)
    except browser.LoginRequired as exc:
        return {"ok": False, "error": str(exc), "action": "运行 python -m zhihu_mcp.login 登录后重试"}
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "draft_url": draft_url, "publish_settings": state,
            "建议话题": topic_list}


@mcp.tool(annotations=_ann(read_only_hint=True, idempotent_hint=True, open_world_hint=True))
async def zhihu_source_options() -> dict:
    """列一下知乎内容来源里到底有哪些可选类型，加来源前先看一眼。"""
    try:
        options = await _in_browser(browser.list_source_options)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "options": options}


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def zhihu_fix_layout(draft_url: str = "", publish_label: str = "", preview_label: str = "") -> dict:
    """把「发布 / 预览 / 回到顶部」从底部操作栏搬到页面左侧中部，常驻可见。

    知乎编辑页底部那条栏距视口底只有十来像素，窗口一变窄、任务栏一压就点不到；
    它自身 z-index 只有 1，也很容易被正文盖住。这个工具做三件事：
    1) 在左侧中部生成常驻小工具条：回到顶部 + 实时字数；
    2) 把原生「预览」「发布」按钮 fixed 到工具条下方并排（预览的下拉菜单会跟着锚点）；
    3) 把右下角 .CornerButtons（回到顶部圆形按钮 + 知乎 AI 助手）整体上移 170px，
       避免下面那个被任务栏吃掉。样式由 1.2 秒定时器自愈，抗 React 重渲染。

    open_editor / open_draft 打开编辑页时会自动调用一次，一般不用手动调；
    手动调用于页面被人为改乱后恢复。

    **知乎改版时的自愈约定**：按钮定位是三级匹配——完全一致 → 短文本包含
    （≤4 字且不含"设置/定时/草稿"）→ class 含 Publish/Preview。三级都没命中时，
    返回结果里会带 `missing`、`buttons`（页面上所有可见按钮的文案与 class）和
    `hint`。此时请从 buttons 里挑出真正的发布(或更新)与预览按钮，把它们的文案
    填进 publish_label / preview_label 再调一次本工具，注入逻辑就会按新文案定位，
    不需要改代码。

    Args:
        draft_url: 可选，要摆的草稿；留空就用当前打开着的编辑页
        publish_label: 可选，发布按钮的实际文案（改版后从返回的 buttons 里取）
        preview_label: 可选，预览按钮的实际文案（同上）
    """
    def work(page) -> dict:
        if draft_url:
            browser.open_draft(page, draft_url)
        override = {k: v for k, v in
                    (("publish", publish_label), ("preview", preview_label)) if v}
        return browser.apply_layout(page, override or None)

    try:
        data = await _in_browser(work)
    except browser.LoginRequired as exc:
        return {"ok": False, "error": str(exc), "action": "运行 python -m zhihu_mcp.login 登录后重试"}
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if isinstance(data, dict) and data.get("error"):
        return {"ok": False, "error": data["error"]}
    return {
        "ok": True,
        "layout": data,
        "说明": "发布/预览在左侧中部，预览下拉跟着锚点走；右下角两个原生按钮已上移。",
    }


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def zhihu_upload_images(file_paths: list[str]) -> dict:
    """把本地图片逐张插入当前打开的草稿正文末尾（单张失败重试一次）。

    Args:
        file_paths: 本地图片路径列表
    """
    def work(page) -> dict:
        browser.open_editor(page)
        ok, failed = browser.upload_images(page, file_paths)
        return {"inserted": ok, "failed": failed}

    try:
        result = await _in_browser(work)
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": not result["failed"],
        "inserted": result["inserted"],
        "failed": result["failed"],
        "说明": "图片已插入草稿末尾。想让图跟在某段话后面，写进 Markdown 正文用 zhihu_save_draft 一并处理更省事",
    }


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def zhihu_prepublish(
    draft_url: str,
    markdown: str = "",
    cover: str = "",
    question: str = "",
    question_related: list[int] | None = None,
    question_level: str = "auto",
    declaration: str = "",
    topics: list[str] | None = None,
    source: str = "",
    footer: str = "",
    gift: bool | None = None,
) -> dict:
    """把发布设置全部填好，做一次发布前体检，然后停下来等你自己点发布。

    这个工具**不会**替你按下发布键。发布是不可逆的对外动作，工具只把封面、投稿
    问题、创作声明、话题、内容来源填到位，再把页面上的真实状态读数返回给你核对，
    最后那一下由人在浏览器里点。

    Args:
        draft_url: 草稿地址（/p/<id>/edit 那个）
        markdown: 可选，正文 Markdown；只用来自动提炼话题，不写入
        cover: 可选，封面图本地路径
        question: 可选，投稿问题的搜索词（不是问题标题）。可用「；」隔开多组，
                  如「回收站 删不掉；回收站 无法清空」，工具会逐组搜索、合并去重。
                  **第一次调用只返回候选，不投稿**
        question_related: 可选，候选下标列表（如 [1, 4, 7]）。看过候选标题后，只把
                  这篇文章真能回答的那几条放进来，工具在它们中间按"关注多、回答少"
                  挑价值最高的投。不传就一条都不投——相关性工具判断不了
        question_level: 可选，这篇稿子处在哪一层（`L3-L4` = 安全模式/命令行/PE
                  都试过，`L1-L2` = 普通排障，`auto` = 按话题猜）。L3-L4 时不用
                  对象词（回收站/C盘）筛候选，改按症状词（删不掉/拒绝访问/安全模式）
        declaration: 可选，创作声明。用语义值：`ai` = 有 AI 参与撰写（对应知乎
                  「包含 AI 辅助创作 作者对内容负责」，已含责任声明）；`none` =
                  纯自己写，或直接不传。自己写的内容别挂 AI 声明，那是误标。
        topics: 可选，话题列表（要知乎话题库里的标准名）
        source: 可选，内容来源：官方网站 / 新闻报道 / 电视媒体 / 纸质媒体
        footer: 可选，显式补插一段文末署名/声明到正文末尾（默认不补，保持本工具只填发布设置）
        gift: 可选，送礼物开关（读者送、作者收）；True 开、False 关、不传不碰
    """
    topic_list = topics or (suggest_topics(markdown) if markdown else [])

    def work(page) -> dict:
        browser.open_draft(page, draft_url)
        state: dict[str, Any] = {}
        if footer.strip():
            try:
                browser.append_footer(page, footer.strip())
                state["footer"] = "文末署名已补插"
            except browser.ZhihuError as exc:
                state["footer"] = f"文末署名未插入：{exc}"
        if cover:
            try:
                state["cover"] = browser.set_cover(page, cover)
            except browser.ZhihuError as exc:
                state["cover"] = f"封面未设置：{exc}"
        if question:
            try:
                hint = " ".join(topic_list or []) or question
                picked = browser.set_question(page, question, hint=hint,
                                              related=question_related,
                                              level=question_level)
                if picked.get("picked"):
                    state["question"] = (f"已选：{picked['picked']}"
                                         f"（{picked['answers']}答/{picked['followers']}关注，"
                                         f"{picked.get('verdict', '')}）")
                    if picked.get("topics"):
                        state["question_topics"] = picked["topics"]
                        state["question_topics_hint"] = (
                            "这个问题自带的话题。想挂的话直接把词传给 topics 参数，"
                            "比自己猜准——实测同一篇稿子，正文词频出来的是「条目」"
                            "「文件」「目录」，而问题自带的是「Microsoft Windows」"
                            "「电脑知识」「桌面文件删不掉」")
                else:
                    state["question"] = f"没选：{picked.get('need') or picked.get('reason', '')}"
                # 整张表原样交出去，见 zhihu_set_publish_options 里的说明
                state["question_candidates"] = picked.get("candidates", [])
                state["question_level"] = picked.get("level", "")
                state["article_intent"] = picked.get("article_intent", "")
            except browser.ZhihuError as exc:
                state["question"] = f"投稿未设置：{exc}"
        if declaration:
            try:
                state["declaration"] = browser.set_declaration(page, declaration)
            except browser.ZhihuError as exc:
                state["declaration"] = f"声明未设置：{exc}"
        if topic_list:
            added = browser.add_topics(page, topic_list)
            missing = [t for t in topic_list if t not in added]
            state["topics"] = "、".join(added) if added else "话题没加上"
            if missing:
                state["topics_missing"] = (
                    f"话题库里没找到：{'、'.join(missing)}（不凑数，跳过）")
        if source:
            try:
                state["source"] = browser.add_source(page, source)
            except browser.ZhihuError as exc:
                state["source"] = f"来源未标注：{exc}"
        if gift is not None:
            try:
                state["gift"] = browser.set_gift(page, gift)
            except browser.ZhihuError as exc:
                state["gift"] = f"送礼物未设置：{exc}"

        return {"settings": state, "checklist": browser.prepublish_checklist(page),
                "url": page.url.split("?")[0]}

    try:
        result = await _in_browser(work)
    except browser.LoginRequired as exc:
        return {"ok": False, "error": str(exc),
                "action": "运行 python -m zhihu_mcp.login 登录后重试"}
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {
        "ok": True,
        "published": False,
        "draft_url": result["url"] or draft_url,
        "publish_settings": result["settings"],
        "checklist": result["checklist"],
        "下一步": "核对 checklist；没问题就自己点页面左侧的「发布」。工具不会代按",
    }


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def zhihu_upload_image(file_path: str) -> dict:
    """上传单张本地图片到知乎，返回可直接在 Markdown 里引用的地址。

    Args:
        file_path: 本地图片绝对路径
    """
    def work(page) -> dict:
        browser.open_editor(page)
        return {"url": browser.upload_image(page, file_path)}

    try:
        result = await _in_browser(work)
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **result, "用法": f"在 Markdown 里写 ![](<{result['url']}>)"}


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def zhihu_close_browser() -> dict:
    """关闭常驻浏览器会话并释放登录 profile 锁（不影响已保存的草稿）。

    默认常驻模式下，工具执行完 Chrome 不会关闭、窗口停在草稿编辑页，方便你手动点
    「发布」；调用本工具会显式关掉它。下次再调任意浏览器工具时会自动重新启动并复用
    本机登录态。若浏览器被手动关掉或提示 profile 被占用，也用本工具复位。
    """
    try:
        await anyio.to_thread.run_sync(browser.close_session)
        return {"ok": True, "closed": True,
                "说明": "常驻浏览器已关闭；下次调用浏览器工具会自动重启并复用登录态。"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@mcp.tool(annotations=_ann(read_only_hint=True, idempotent_hint=True, open_world_hint=False))
async def zhihu_browser_status() -> dict:
    """查看常驻浏览器会话状态：是否存活、当前停在哪个页面（不会主动启动浏览器）。"""
    try:
        return await anyio.to_thread.run_sync(browser.session_status)
    except Exception as exc:  # noqa: BLE001
        return {"alive": False, "error": f"{type(exc).__name__}: {exc}"}


@mcp.tool(annotations=_ann(read_only_hint=True, idempotent_hint=True, open_world_hint=False))
async def zhihu_list_drafts(limit: int = 20) -> dict:
    """列出最近保存的草稿及发布状态。"""
    items = storage.list_drafts(limit)
    return {
        "ok": True,
        "count": len(items),
        "drafts": [
            {
                "draft_id": d.draft_id,
                "title": d.title,
                "status": d.status,
                "url": d.url,
            }
            for d in items
        ],
    }


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True))
async def zhihu_delete_draft(
    draft_urls: list[str],
    confirm_token: str = "",
    confirm_text: str = "",
) -> dict:
    """删除草稿箱里的文章草稿。不可逆，所以必须两步，且票据是发给人用的。

    这个工具被设计成"人点两下、程序只跑腿"：

    第一步，只传 `draft_urls`。工具**不会删任何东西**，只去草稿箱核对这几条
    在不在、标题是什么，返一份清单，再给一张一次性 **confirm_token**（十分钟
    有效、绑死这批地址、只能用一次）。

    第二步，把 token 原样带回来，并且 `confirm_text` 必须正好是「确认删除」，
    才真正执行。缺一个都只返回待确认状态。

    调用方在这两步之间应该做的事：把清单和 token 原样给用户，等用户自己说删。
    不要自己替用户把第二步补上——那样"确认"就成了摆设。

    Args:
        draft_urls: 要删的草稿地址列表（1~20 条，`/p/<id>` 或 `.../edit` 都行）
        confirm_token: 第一步返回的票；留空表示"我只要清单，先别删"
        confirm_text: 第二步必须传「确认删除」
    """
    urls = [u.strip() for u in (draft_urls or []) if u.strip()]
    if not urls:
        return {"ok": False, "error": "draft_urls 不能为空"}
    if len(urls) > 20:
        return {"ok": False, "error": f"一次最多 20 条，当前 {len(urls)} 条"}

    bad = [u for u in urls if not browser.pid_of(u)]
    if bad:
        return {"ok": False, "error": f"这些地址里没有 /p/<id>：{bad}"}

    # ---- 第一步：只核对、只发票，不动手
    if not confirm_token.strip():
        def check(page) -> list[dict]:
            browser.open_draft_list(page)
            # 草稿箱是懒加载的，一路滚到底再核对，免得把深处的老草稿误判成"不存在"
            return browser.list_all_draft_cards(page)

        try:
            cards = await _in_browser(check)
        except browser.LoginRequired as exc:
            return {"ok": False, "error": str(exc), "action": "运行 python -m zhihu_mcp.login 登录后重试"}
        except browser.ZhihuError as exc:
            return {"ok": False, "error": str(exc)}

        by_id = {c["id"]: c for c in cards}
        will, missing = [], []
        for url in urls:
            pid = browser.pid_of(url)
            card = by_id.get(pid)
            if card:
                will.append({"title": card["title"], "url": url, "meta": card.get("meta", "")})
            else:
                missing.append(url)

        if not will:
            return {"ok": False,
                    "error": "这几条都不在草稿箱第一屏里（可能已删，或在更下面的分页里）",
                    "not_found": missing}

        ticket = storage.issue_delete_ticket(urls)
        return {
            "ok": True,
            "deleted": False,
            "will_delete": will,
            "not_found": missing,
            "confirm_token": ticket.token,
            "expires_in": f"{settings.confirm_ttl_seconds // 60} 分钟",
            "怎么确认": ("把 will_delete 清单和 confirm_token 原样交给用户核对；"
                         "用户本人明确同意后，再带同一个 confirm_token 和 "
                         "confirm_text='确认删除' 调一次"),
            "注意": "这一步什么都没删。票是发给人用的，用户不看就不用，十分钟后自动作废。",
        }

    # ---- 第二步：带票执行
    if confirm_text.strip() != "确认删除":
        return {"ok": False, "deleted": False,
                "error": "第二步需要 confirm_text 正好是「确认删除」",
                "提示": "这是防止误触的一道门槛，不是流程装饰"}

    passed, reason, _ = storage.redeem_delete_ticket(confirm_token, urls)
    if not passed:
        return {"ok": False, "deleted": False, "error": reason}

    try:
        results = await _in_browser(browser.delete_drafts, urls)
    except browser.LoginRequired as exc:
        return {"ok": False, "error": str(exc), "action": "运行 python -m zhihu_mcp.login 登录后重试"}
    except browser.ZhihuError as exc:
        return {"ok": False, "error": str(exc)}

    done = [r for r in results if r.get("ok")]
    failed = [r for r in results if not r.get("ok")]
    for item in done:
        storage.update_status_by_url(item["url"], "deleted")

    return {
        "ok": bool(done),
        "deleted": bool(done),
        "deleted_count": len(done),
        "deleted_items": done,
        "failed": failed,
        "error": None if done else "一条都没删成功，看 failed 里的原因",
        "注意": "删除不可恢复；票已作废，想再删要重新发起第一步",
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()