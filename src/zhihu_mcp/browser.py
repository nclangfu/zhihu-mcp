"""浏览器层：用本机已登录的 Chrome 操作知乎编辑器。

刻意不用 Selenium/ChromeDriver（版本地狱），也不猜测知乎的内部接口：
所有动作都发生在真实页面上，改版时只需要更新 config.Settings 里的选择器。

注意：这一层必须在真实登录态下校准。首次使用请按 docs/适配指南.md 跑一次
`python -m zhihu_mcp.selfcheck`，确认标题框、正文框、发布按钮三个选择器命中。
"""

from __future__ import annotations

import atexit
import base64
import concurrent.futures
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import settings


class ZhihuError(RuntimeError):
    """可预期的失败：未登录、选择器失效、风控拦截等。"""


class LoginRequired(ZhihuError):
    pass


_PASTE_JS = """
async ({html, text}) => {
  const item = new ClipboardItem({
    'text/html': new Blob([html], {type: 'text/html'}),
    'text/plain': new Blob([text], {type: 'text/plain'}),
  });
  await navigator.clipboard.write([item]);
  return true;
}
"""

_SYNTHETIC_PASTE_JS = """
({selector, html}) => {
  const el = document.querySelector(selector);
  if (!el) return false;
  el.focus();
  const dt = new DataTransfer();
  dt.setData('text/html', html);
  dt.setData('text/plain', html.replace(/<[^>]+>/g, ''));
  const event = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
  el.dispatchEvent(event);
  return true;
}
"""


def _fail_shot(page: Any, name: str) -> str:
    target = settings.home / "errors"
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{name}-{int(time.time())}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
    except Exception:  # noqa: BLE001 - 截图失败不能掩盖原始异常
        return ""
    return str(path)


def with_page(fn: Callable[[Any], Any]) -> Any:
    """在持久化配置里开一个页面并执行 fn(page)，用完即关。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(settings.browser_profile),
            channel=settings.channel,
            headless=settings.headless,
            slow_mo=settings.slow_mo_ms,
            viewport={"width": 1440, "height": 900},
            permissions=["clipboard-read", "clipboard-write"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            return fn(page)
        finally:
            context.close()


# ------------------------------------------------------------ 常驻浏览器会话
# Playwright 同步 API 有线程亲和性：sync_playwright().start() 与它创建的
# context/page 只能在同一个线程里使用。server 每次工具调用都在 anyio 工作线程里
# 跑、线程不固定，无法跨调用复用 with_page 里的对象。这里用一个专用后台线程持有
# 唯一的 sync_playwright + 持久 context，所有页面操作经队列投递到该线程执行；
# 工具返回后不关闭 context，Chrome 窗口停在最后一个草稿页供人手动点发布，
# 下一次调用复用同一窗口与登录态，省去每次冷启动。

class BrowserSession:
    """专用线程内持有 Playwright 持久上下文的常驻浏览器会话（单例由模块函数管理）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._queue: queue.Queue[tuple] | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._closing = False
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, timeout_s: float = 60.0) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if self._closing:
                raise ZhihuError("常驻浏览器正在关闭，请稍后重试。")
            self._ready.clear()
            self._start_error = None
            self._queue = queue.Queue()
            self._thread = threading.Thread(
                target=self._run, name="zhihu-browser-session", daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout_s):
            raise ZhihuError("常驻浏览器启动超时（60 秒）。请检查是否有残留 Chrome 占用登录 profile，"
                             "或调用 zhihu_close_browser 后重试。")
        if self._start_error is not None:
            raise ZhihuError(
                f"常驻浏览器启动失败：{self._start_error}。若提示 profile 被占用，"
                "请在任务管理器结束使用 ~/.zhihu-mcp/profile 的残留 Chrome，或重启 MCP。")

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(settings.browser_profile),
                channel=settings.channel,
                headless=settings.headless,
                slow_mo=settings.slow_mo_ms,
                viewport={"width": 1440, "height": 900},
                permissions=["clipboard-read", "clipboard-write"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._ready.set()
        except BaseException as exc:  # noqa: BLE001 - 启动失败要回传给调用方
            self._start_error = exc
            self._ready.set()
            return

        while True:
            task = self._queue.get() if self._queue is not None else None
            if task is None:
                break
            fn, args, kwargs, fut = task
            try:
                if self._page is None or self._page.is_closed():
                    self._page = self._context.new_page()
                result = fn(self._page, *args, **kwargs)
                fut.set_result(result)
            except BaseException as exc:  # noqa: BLE001 - 异常经 Future 回传，不能杀掉会话线程
                msg = str(exc)
                if any(k in msg for k in ("Target closed", "Browser closed",
                                          "Connection closed", "closed")):
                    exc = ZhihuError(
                        f"浏览器窗口/会话已关闭（可能被手动关掉或崩溃）。"
                        f"请调用 zhihu_close_browser 后重试，或重启 MCP。原始错误：{msg}")
                fut.set_exception(exc)
        self._cleanup()

    def _cleanup(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass

    def run(self, fn: Callable[..., Any], *args: Any,
            timeout_s: float = 600.0, **kwargs: Any) -> Any:
        if self._closing:
            raise ZhihuError("常驻浏览器正在关闭，请稍后重试。")
        self.start()
        if self._closing or self._queue is None:
            raise ZhihuError("常驻浏览器会话不可用，请调用 zhihu_close_browser 后重试。")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, args, kwargs, fut))
        return fut.result(timeout=timeout_s)

    def close(self, timeout_s: float = 30.0) -> None:
        with self._lock:
            if self._closing:
                return
            self._closing = True
            q = self._queue
            t = self._thread
            self._thread = None
        if q is not None:
            q.put(None)  # 哨兵排在已入队任务之后，先把手上的活做完再退出
        if t is not None:
            t.join(timeout=timeout_s)

    def status(self) -> dict:
        if not self.is_alive():
            return {"alive": False, "mode": "session"}
        try:
            info = self.run(lambda p: {"url": p.url, "title": p.title()}, timeout_s=15)
            return {"alive": True, "mode": "session", **info}
        except Exception as exc:  # noqa: BLE001
            return {"alive": True, "mode": "session", "error": f"{type(exc).__name__}: {exc}"}


_session: BrowserSession | None = None
_session_lock = threading.Lock()


def get_session() -> BrowserSession:
    global _session
    with _session_lock:
        if _session is None:
            _session = BrowserSession()
        return _session


def run_in_session(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """把 fn(page, *args) 投递到常驻浏览器会话线程执行，复用同一窗口。"""
    return get_session().run(fn, *args, **kwargs)


def close_session() -> dict:
    """显式关闭常驻会话并释放 profile 锁；下次调用浏览器工具会自动重启。"""
    global _session
    with _session_lock:
        session = _session
        _session = None
        if session is not None:
            session.close()  # 持模块锁 join，阻止 close 期间并发新建会话抢同一 profile
    return {"closed": True}


def session_status() -> dict:
    session = _session
    if session is None:
        return {"alive": False, "mode": "session"}
    return session.status()


def _atexit_close_session() -> None:
    try:
        if _session is not None:
            _session.close(timeout_s=10)
    except Exception:  # noqa: BLE001
        pass


atexit.register(_atexit_close_session)


LAYOUT_JS = r"""() => {
    const findBtn = t => Array.from(document.querySelectorAll('button'))
        .find(b => (b.innerText || '').trim() === t);
    const wordEl = () => Array.from(document.querySelectorAll('div'))
        .find(d => /^字数：\d+/.test((d.innerText || '').trim()));

    const buildBar = () => {
        if (document.getElementById('zh-tools')) return;
        const box = document.createElement('div');
        box.id = 'zh-tools';
        Object.assign(box.style, {
            position: 'fixed', left: '16px', top: '64%', width: '168px',
            zIndex: '2147483002', display: 'flex', alignItems: 'center',
            justifyContent: 'center', gap: '10px', background: '#fff',
            borderRadius: '10px', padding: '7px 10px',
            boxShadow: '0 6px 20px rgba(0,0,0,.14)', fontSize: '12px',
            color: '#8590a6', fontFamily: '-apple-system,BlinkMacSystemFont,sans-serif',
            whiteSpace: 'nowrap', boxSizing: 'border-box'
        });
        const mk = (label, fn) => {
            const b = document.createElement('button');
            b.textContent = label;
            Object.assign(b.style, {border: '1px solid #ebebeb', background: '#fff',
                borderRadius: '6px', padding: '5px 10px', fontSize: '12px',
                color: '#444', cursor: 'pointer'});
            b.onclick = fn;
            return b;
        };
        box.appendChild(mk('↑ 回到顶部', () => window.scrollTo({top: 0, behavior: 'smooth'})));
        const w = document.createElement('span');
        w.id = 'zh-word';
        w.style.color = '#8590a6';
        box.appendChild(w);
        document.body.appendChild(box);
    };

    window.__zhihuLayout = () => {
        buildBar();
        const dock = document.getElementById('zh-tools');
        const cw = dock ? dock.getBoundingClientRect() : null;
        const p1 = findBtn('发布') || findBtn('更新'), p2 = findBtn('预览');
        const topY = 'calc(64% + 56px)';
        // 预览贴工具条的左边、发布贴右边，中间自然留白，三者两端对齐
        if (p2) Object.assign(p2.style, {
            position: 'fixed', left: ((cw ? cw.left : 16) - (parseFloat(getComputedStyle(p2).marginLeft) || 0)) + 'px', top: topY,
            bottom: 'auto', right: 'auto', zIndex: '2147483001',
            background: '#fff', border: '1px solid #ebebeb',
            boxShadow: '0 4px 14px rgba(0,0,0,.10)'
        });
        if (p1) {
            const pw = p1.getBoundingClientRect().width || 60;
            const ml1 = parseFloat(getComputedStyle(p1).marginLeft) || 0;
            Object.assign(p1.style, {
                position: 'fixed', left: ((cw ? cw.right : 184) - pw - ml1) + 'px', top: topY,
                bottom: 'auto', right: 'auto', zIndex: '2147483001',
                boxShadow: '0 6px 18px rgba(0,90,255,.30)'
            });
        }
        const corner = document.querySelector('.CornerButtons');
        if (corner) Object.assign(corner.style, {bottom: '170px', top: 'auto', right: '20px'});
        const we = wordEl(), ws = document.getElementById('zh-word');
        if (we && ws) ws.textContent = we.innerText.trim().replace('字数：', '字数 ');
        const box = dock;
        const R = el => { const r = el && el.getBoundingClientRect();
            return r ? [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] : null; };
        const inView = el => { const r = el && el.getBoundingClientRect();
            return !!r && r.left >= 0 && r.top >= 0
                && r.right <= window.innerWidth && r.bottom <= window.innerHeight; };
        return {
            dock: R(box), preview: R(p2), publish: R(p1),
            allInView: inView(box) && inView(p1) && inView(p2),
            cornerLifted: !!corner
        };
    };
    if (window.__zhihuPinTimer) clearInterval(window.__zhihuPinTimer);
    window.__zhihuPinTimer = setInterval(window.__zhihuLayout, 1200);
    return window.__zhihuLayout();
}"""


def apply_layout(page: Any) -> dict:
    """把发布/预览/回到顶部从底部那条被挤压的 bar 里搬到左侧空白区。

    知乎编辑页底部 bar 距视口底只剩十来像素，浏览器窗口一变窄、任务栏一压就
    点不到；它自身 z-index 又只有 1，很容易被正文盖住。这里做成常驻注入
    （1.2 秒自愈一次，抗 React 重渲染），把操作搬到左侧中部，并顺手把右下角
    .CornerButtons（回到顶部圆形按钮 + 知乎 AI 助手）上移，避免被任务栏吃掉。
    """
    try:
        return page.evaluate(LAYOUT_JS) or {}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def open_editor(page: Any) -> None:
    page.goto(settings.editor_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(1500)
    if "signin" in page.url or "login" in page.url:
        raise LoginRequired(
            "知乎登录态失效。请重新运行一次 python -m zhihu_mcp.login 在弹出的窗口里登录。"
        )
    try:
        page.wait_for_selector(settings.sel_title, timeout=15000)
    except Exception as exc:  # noqa: BLE001
        shot = _fail_shot(page, "editor-not-ready")
        raise ZhihuError(
            f"编辑器没加载出来（可能被风控拦了或选择器变了）。截图：{shot or '无'}。"
            f"选择器：{settings.sel_title}"
        ) from exc
    apply_layout(page)


def set_title(page: Any, title: str) -> None:
    page.fill(settings.sel_title, "")
    page.type(settings.sel_title, title, delay=8)
    page.wait_for_timeout(300)


def body_text_length(page: Any) -> int:
    try:
        return int(page.eval_on_selector(settings.sel_body, "el => el.innerText.length"))
    except Exception:  # noqa: BLE001
        return 0


def insert_html(page: Any, html_fragment: str) -> None:
    """把 HTML 片段作为富文本粘进正文区。

    优先走真实剪贴板（知乎编辑器识别 text/html，格式最稳）；
    剪贴板不可用时退回合成 paste 事件。
    """
    _focus_editor(page)
    before = body_text_length(page)

    try:
        page.evaluate(_PASTE_JS, {"html": html_fragment, "text": "粘贴中"})
        page.keyboard.press("Control+V")
        page.wait_for_timeout(1200)
    except Exception:  # noqa: BLE001 - 继续走兜底
        pass

    if body_text_length(page) <= before:
        page.evaluate(_SYNTHETIC_PASTE_JS, {"selector": settings.sel_body, "html": html_fragment})
        page.wait_for_timeout(1200)

    if body_text_length(page) <= before:
        shot = _fail_shot(page, "paste-failed")
        raise ZhihuError(
            "正文没能插入编辑器。常见原因：编辑器未聚焦、页面弹窗遮挡、被风控拦。"
            f"截图：{shot or '无'}"
        )
    # 长文粘完编辑器还在做一次重排，立刻插图容易丢，先让它喘口气
    page.wait_for_timeout(1500)
    page.evaluate("() => window.scrollTo(0, 0)")


def current_draft_url(page: Any, timeout_s: int = 20) -> str:
    """拿到草稿地址。知乎是异步保存的：第一次保存后 URL 才会从 /write
    变成 /p/<id>/edit，没有这个 id 后面就没法打开草稿去发布。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        url = page.url
        if "/p/" in url:
            return url.split("?")[0]
        page.wait_for_timeout(1000)
    return ""


def wait_draft_settled(page: Any, timeout_s: int = 15, stable_ms: int = 500) -> bool:
    """关浏览器前等正文长度稳定，给知乎异步自动保存留出时间。

    不依赖知乎“已保存”文案（改版会变）：连续两次采样正文 innerText 长度不变，
    即认为粘贴/重排已完成，再补一个短等待让保存请求发出。超时只返回 False，
    不抛异常——草稿是否真的存上，应由后续打开草稿核对，而不是在这里中断主流程。
    """
    deadline = time.time() + timeout_s
    last_len = -1
    stable_since: float | None = None
    while time.time() < deadline:
        cur = body_text_length(page)
        now = time.time()
        if cur == last_len:
            if stable_since is None:
                stable_since = now
            elif now - stable_since >= stable_ms / 1000.0:
                page.wait_for_timeout(800)
                return True
        else:
            stable_since = None
            last_len = cur
        page.wait_for_timeout(300)
    return False


def open_draft(page: Any, draft_url: str) -> None:
    """打开已存在的草稿编辑页。

    直接敲 /p/<id>/edit 偶尔会吃到 404（草稿还没在列表里"登记"完，或者
    少了一次站内跳转），这时退回草稿箱列表点进去，那条路一定通。
    """
    url = draft_url.rstrip("/")
    if not url.endswith("/edit"):
        url += "/edit"
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(1500)
    if "signin" in page.url or "login" in page.url:
        raise LoginRequired("知乎登录态失效，请运行 python -m zhihu_mcp.login 重新登录。")
    try:
        page.wait_for_selector(settings.sel_title, timeout=10000)
        apply_layout(page)
        return
    except Exception:  # noqa: BLE001
        pass

    draft_id = draft_url.rstrip("/").split("/p/")[-1].split("/")[0].split("?")[0]
    page.goto("https://www.zhihu.com/creator/manage/creation/draft",
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4000)
    try:
        page.get_by_text("文章草稿").first.click()
        page.wait_for_timeout(3500)
    except Exception:  # noqa: BLE001
        pass
    link = page.locator(f"a[href*='{draft_id}']")
    if link.count() == 0:
        shot = _fail_shot(page, "draft-not-found")
        raise ZhihuError(
            f"草稿箱里没找到 {draft_id}（可能已被删除）。截图：{shot or '无'}")
    link.first.click(force=True)
    page.wait_for_timeout(2500)
    try:
        page.wait_for_selector(settings.sel_title, timeout=20000)
    except Exception as exc:  # noqa: BLE001
        shot = _fail_shot(page, "draft-not-ready")
        raise ZhihuError(f"草稿页没打开。截图：{shot or '无'}") from exc
    apply_layout(page)


def _image_count(page: Any) -> int:
    """正文里真实图片数量。

    注意不能拿 figure 计数当图片数：Markdown 表格和分割线在知乎里也是
    figure（`figure>table`、`div.Editable-divider`），数 figure 会把它们
    算成"残留的空图块"。只有 figure 里带 img 的才是图。
    """
    try:
        return int(page.evaluate(
            "() => document.querySelectorAll(\"div[contenteditable='true'] img\").length"
        ))
    except Exception:  # noqa: BLE001
        return 0


def _open_image_panel(page: Any) -> None:
    page.locator(settings.sel_image_button).first.click(force=True, timeout=8000)
    page.wait_for_selector(settings.sel_local_upload, timeout=8000)


def _upload_via_hidden_input(page: Any, path: Path) -> int:
    _open_image_panel(page)
    before = _thumb_count(page)
    page.locator(settings.sel_file_input).last.set_input_files(str(path), timeout=10000)
    return before


def _upload_via_chooser(page: Any, path: Path) -> int:
    if page.locator(settings.sel_local_upload).count() == 0:
        _open_image_panel(page)
    before = _thumb_count(page)
    with page.expect_file_chooser(timeout=12000) as chooser:
        page.locator(settings.sel_local_upload).first.click(force=True, timeout=8000)
    chooser.value.set_files(str(path))
    return before


def _thumb_count(page: Any) -> int:
    """弹层里已经渲染出来的缩略图数量（用来判断"这一张"上传完没有）。"""
    try:
        return int(page.evaluate("""() => Array.from(document.querySelectorAll('img')).filter(
            i => /zhimg|blob:|data:image/.test(i.src)
                 && i.naturalWidth > 0
                 && i.getBoundingClientRect().width > 40
        ).length"""))
    except Exception:  # noqa: BLE001
        return 0


def _panel_open(page: Any) -> bool:
    try:
        return page.locator(settings.sel_local_upload).count() > 0
    except Exception:  # noqa: BLE001
        return False


def _close_panel(page: Any) -> None:
    """把图片弹层关掉。上一张插完弹层可能还开着，不关会串到下一张。"""
    for _ in range(3):
        if not _panel_open(page):
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(600)


def _wait_thumb(page: Any, timeout_s: int = 90, expect_more_than: int = 0) -> None:
    """等缩略图数量超过参考值，代表这一次上传真的完成了。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _thumb_count(page) > expect_more_than:
            page.wait_for_timeout(800)
            return
        page.wait_for_timeout(1000)
    raise ZhihuError(f"图片上传 {timeout_s} 秒没出缩略图（文件可能太大或网络卡住）")


def _confirm_insert(page: Any, timeout_s: int = 90, expect_more_than: int = 0) -> None:
    """文件选完只是上传到弹层，还得点「插入图片」才会落到正文里。

    大图上传慢，必须等缩略图出来再点，否则点了没反应——这是之前约 1/4
    概率插入失败的真正原因。
    """
    _wait_thumb(page, timeout_s, expect_more_than)
    btn = page.locator(settings.sel_insert_button).last
    btn.wait_for(state="visible", timeout=15000)
    for _ in range(20):
        disabled = btn.evaluate("el => el.disabled || el.getAttribute('aria-disabled') === 'true'")
        if not disabled:
            break
        page.wait_for_timeout(500)
    btn.click(force=True, timeout=10000)
    page.wait_for_timeout(1200)


_PASTE_IMAGE_JS = """async ({b64, name, type, atEnd}) => {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const file = new File([bytes], name, {type});
  const dt = new DataTransfer();
  dt.items.add(file);
  const ed = document.querySelector("div[contenteditable='true']");
  ed.focus();
  const sel = window.getSelection();
  const inEditor = sel.rangeCount
    && ed.contains(sel.getRangeAt(0).startContainer);
  if (atEnd || !inEditor) {
    const range = document.createRange();
    range.selectNodeContents(ed);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);
  }
  const ev = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
  ed.dispatchEvent(ev);
  return true;
}"""


def _paste_image(page: Any, path: Path, timeout_s: int = 90, at_end: bool = False) -> str:
    """把图片文件当剪贴板内容粘进编辑器。

    这是首选方案：不用点工具栏、不用开弹层、不用再点「插入图片」，
    知乎自己的粘贴处理会完成上传和落位，实测 2~5 秒一张且不串位置。
    """
    before = _image_count(page)
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif",
            ".webp": "image/webp"}.get(path.suffix.lower(), "image/png")
    b64 = base64.b64encode(path.read_bytes()).decode()
    page.evaluate(_PASTE_IMAGE_JS,
                  {"b64": b64, "name": path.name, "type": mime, "atEnd": at_end})
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _image_count(page) > before:
            page.wait_for_timeout(600)
            return "已插入"
        page.wait_for_timeout(1000)
    raise ZhihuError("粘贴图片后 90 秒没出现图块")


def upload_image(page: Any, file_path: str, remove_after: bool = False, at_end: bool = False) -> str:
    """在当前光标处插入一张本地图片，返回 "已插入"。

    两条路：优先走「把文件当剪贴板粘贴」（快、稳、不留空图块），失败再退回
    工具栏「图片」→ 本地图片上传 → 插入图片 的老链路。

    注意：上传接口返回的是带 auth_key 的私链（约一小时失效），所以本函数
    不回传地址——图片由知乎自己插进正文，不经过我们拼 URL。
    """
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise ZhihuError(f"图片不存在：{path}")

    _close_panel(page)
    for _ in range(2):
        try:
            return _paste_image(page, path, at_end=at_end)
        except ZhihuError:
            page.wait_for_timeout(500)

    before_imgs = _image_count(page)
    before_len = _editor_len(page)
    thumbs_before = 0
    last_error = ""
    for attempt in range(3):
        # 上一张插完弹层可能还开着，先关干净，否则这一张会读到上一张的缩略图
        _close_panel(page)
        # 点工具栏会把焦点抢走，但不该动选区：只把焦点还给编辑器，
        # 这样图片才会落在光标处（实测：用 click(body) 会让图片跑到末尾）。
        page.evaluate("() => document.querySelector(\"div[contenteditable='true']\").focus()")
        page.wait_for_timeout(150)
        try:
            if attempt == 0:
                thumbs_before = _upload_via_hidden_input(page, path)
            else:
                thumbs_before = _upload_via_chooser(page, path)
        except Exception:  # noqa: BLE001
            try:
                thumbs_before = _upload_via_chooser(page, path)
            except Exception as exc:  # noqa: BLE001
                shot = _fail_shot(page, "image-upload-failed")
                raise ZhihuError(
                    f"图片上传入口没找到（工具栏：{settings.sel_image_button}，"
                    f"file input：{settings.sel_file_input}）。截图：{shot or '无'}"
                ) from exc

        try:
            # 文件塞给 input 只完成上传，还要在弹层里点一次「插入图片」。
            # 弹层里可能还有别的图的缩略图，所以只认"比进来时多了一张"。
            _confirm_insert(page, expect_more_than=thumbs_before)
        except ZhihuError as exc:
            last_error = str(exc)
            continue

        deadline = time.time() + 40
        while time.time() < deadline:
            if _image_count(page) > before_imgs or _editor_len(page) > before_len + 200:
                _close_panel(page)
                return "已插入"
            page.wait_for_timeout(1000)
        last_error = "点了插入图片，正文里没出现图"

    _close_panel(page)
    shot = _fail_shot(page, "image-timeout")
    raise ZhihuError(f"连续 3 次没插进去（{last_error}）。截图：{shot or '无'}")


def _editor_len(page: Any) -> int:
    try:
        return int(page.evaluate("() => document.querySelector(\"div[contenteditable='true']\").innerHTML.length"))
    except Exception:  # noqa: BLE001
        return 0


def insert_image_at_marker(page: Any, token: str, file_path: str) -> str:
    """把占位符所在段落变成空段，再就地插入图片。

    不能简单地"清掉占位符 → 粘到文末"：占位符紧跟在表格后面时，清空段落会被
    编辑器合并进表格 figure，图片粘进表格后会被丢掉（实测 4 张图只留下 3 张）。
    所以先给占位符所在段落打标记，清完文字后把选区显式放回该段落再粘贴。
    """
    anchored = _mark_anchor_paragraph(page, token)
    _clear_marker(page, token)
    at_end = not (anchored and _select_anchor_paragraph(page))
    result = upload_image(page, file_path, at_end=at_end)
    _clear_anchor(page)
    return result


def _mark_anchor_paragraph(page: Any, token: str) -> bool:
    """给占位符所在的最内层段落打 data 标记，供清空后重新定位。"""
    try:
        return bool(page.evaluate("""(token) => {
          const ed = document.querySelector("div[contenteditable='true']");
          if (!ed) return false;
          const hits = [...ed.querySelectorAll('p, div, h2, h3')]
              .filter(e => (e.innerText || '').includes(token));
          if (!hits.length) return false;
          // 取最内层那个，避免把整个编辑器容器当成锚点
          const inner = hits.filter(e => !hits.some(o => o !== e && e.contains(o)));
          const p = inner[inner.length - 1] || hits[hits.length - 1];
          p.setAttribute('data-img-anchor', '1');
          return true;
        }""", token))
    except Exception:  # noqa: BLE001
        return False


def _select_anchor_paragraph(page: Any) -> bool:
    """把光标放到锚点段落末尾，返回是否成功（段落被编辑器合并掉就会失败）。"""
    try:
        return bool(page.evaluate("""() => {
          const ed = document.querySelector("div[contenteditable='true']");
          if (!ed) return false;
          const p = ed.querySelector('[data-img-anchor="1"]');
          if (!p || !p.isConnected) return false;
          ed.focus();
          const range = document.createRange();
          range.selectNodeContents(p);
          range.collapse(false);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          return true;
        }"""))
    except Exception:  # noqa: BLE001
        return False


def _clear_anchor(page: Any) -> None:
    try:
        page.evaluate("""() => {
          document.querySelectorAll('[data-img-anchor="1"]')
              .forEach(e => e.removeAttribute('data-img-anchor'));
        }""")
    except Exception:  # noqa: BLE001
        pass


def _clear_marker(page: Any, token: str) -> None:
    """清掉占位符文字，留下一个空段落给图片占位。

    编辑器越往下越容易点偏（虚拟列表 + 内部滚动），所以每轮都重新定位、
    滚动到可见、点完检查一次，直到占位符真的消失。
    """
    for _ in range(3):
        loc = page.locator(f"text={token}")
        if loc.count() == 0:
            return
        el = loc.first
        try:
            el.scroll_into_view_if_needed(timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        el.click()
        page.wait_for_timeout(250)
        page.keyboard.press("End")
        page.keyboard.press("Shift+Home")
        page.keyboard.press("Delete")
        page.wait_for_timeout(300)
    if page.locator(f"text={token}").count():
        raise ZhihuError(f"清不掉图片占位符 {token}，编辑器可能没响应键盘")


def _focus_editor(page: Any) -> None:
    """把焦点交给正文，不点鼠标。

    页面上偶尔会有浮层（草稿备份提示、首次使用引导）盖住正文，`click` 会被
    判定为被拦截而超时；直接 focus 不受浮层影响。
    """
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    page.evaluate("""() => {
        const ed = document.querySelector("div[contenteditable='true']");
        ed.focus();
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(ed);
        range.collapse(false);
        sel.removeAllRanges();
        sel.addRange(range);
    }""")
    page.wait_for_timeout(150)


def append_footer(page: Any, text: str) -> str:
    """在正文末尾追加一段署名/工具声明。

    知乎的「创作声明」只有 6 个固定选项（剧透 / 医疗建议 / 虚构创作 / 理财 /
    AI 辅助创作 / 无声明），写不了自定义文案，所以「本文由 xx 工具自动排版并
    提交」这类说明只能落在正文末尾。插在正文里而不是草稿其它字段，也是因为
    正文是唯一会被知乎连同草稿一起保存的地方。
    """
    text = (text or "").strip()
    if not text:
        return ""
    esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    before = body_text_length(page)
    insert_html(page, f"<hr><p>{esc}</p>")
    after = body_text_length(page)
    if after - before < len(text) // 2:
        raise ZhihuError(f"文末声明没插进去（字数 {before} → {after}）")
    return text


def clear_body(page: Any) -> None:
    """清空正文。

    知乎的 /write 会接着上一次的草稿往下写，不清就会把新内容接在旧内容
    后面。所以每次写草稿前先清空正文，标题也会一起覆盖。
    """
    _focus_editor(page)
    for _ in range(4):
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
        page.wait_for_timeout(500)
        if body_text_length(page) <= 2 and _image_count(page) == 0:
            return
    if _image_count(page):
        raise ZhihuError(
            "正文清不干净：还残留图片。知乎会接着上次的草稿写，请先在网页里手动清空这篇草稿再重试。"
        )


def append_image(page: Any, file_path: str) -> str:
    """在正文末尾追加一张图。"""
    _focus_editor(page)
    page.keyboard.press("Control+End")
    page.wait_for_timeout(200)
    return upload_image(page, file_path, at_end=True)


def upload_images(page: Any, paths: list[str], retries: int = 3) -> tuple[list[str], dict[str, str]]:
    """逐张就地插入，单张失败重试一次。返回 (成功的路径列表, 失败映射)。"""
    ok: list[str] = []
    failed: dict[str, str] = {}
    for item in paths:
        last_error = ""
        for attempt in range(1, retries + 1):
            try:
                upload_image(page, item)
                ok.append(item)
                break
            except ZhihuError as exc:
                last_error = str(exc)
                if attempt < retries:
                    # 连续上传时知乎偶尔吞掉第二次插入：收掉可能残留的弹层再重试
                    try:
                        page.keyboard.press("Escape")
                    except Exception:  # noqa: BLE001
                        pass
                    page.wait_for_timeout(2000)
        else:
            failed[item] = last_error
        page.wait_for_timeout(1200)
    return ok, failed


def _real_figure_count(page: Any) -> int:
    """真正带图的图块数量。

    知乎草稿里会残留只有外壳、没有 img 的空 figure，数 figure 标签会把
    它们算进去，所以只数带 img 的。
    """
    try:
        return int(page.evaluate(
            "() => Array.from(document.querySelectorAll(\"div[contenteditable='true'] figure\"))"
            ".filter(f => f.querySelector('img')).length"
        ))
    except Exception:  # noqa: BLE001
        return 0


def _figure_count(page: Any) -> int:
    try:
        return int(page.evaluate("() => document.querySelectorAll(\"div[contenteditable='true'] figure\").length"))
    except Exception:  # noqa: BLE001
        return 0


def set_cover(page: Any, file_path: str) -> str:
    """上传文章封面。

    封面是发布设置面板里的一块虚线区域，真实的 file input 就是
    `input.UploadPicture-input`（accept 只有 jpeg/jpg/png）。
    """
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise ZhihuError(f"封面图片不存在：{path}")
    open_settings(page)
    box = page.locator("input.UploadPicture-input")
    if box.count() == 0:
        shot = _fail_shot(page, "cover-no-input")
        raise ZhihuError(f"没找到封面文件入口。截图：{shot or '无'}")
    box.first.set_input_files(str(path), timeout=15000)

    # 上传成功后虚线框里会出现缩略图（"＋ 添加文章封面"仍在 DOM 里但被盖住了），
    # 所以判据是封面块里出现图片，而不是那句话消失。
    deadline = time.time() + 60
    while time.time() < deadline:
        done = page.evaluate("""() => {
            const box = document.querySelector('input.UploadPicture-input');
            if (!box) return false;
            let node = box.parentElement;
            for (let i = 0; i < 8 && node; i++, node = node.parentElement) {
                if (node.querySelector && node.querySelector('img')) return true;
            }
            // 缩略图有时挂在别的容器里，上传预览常是 blob: 图，拿它兜底
            return Array.from(document.querySelectorAll('img'))
                .some(im => (im.src || '').startsWith('blob:') && im.naturalWidth > 50);
        }""")
        if done:
            page.wait_for_timeout(1200)
            return "封面已设置"
        page.wait_for_timeout(1000)
    shot = _fail_shot(page, "cover-timeout")
    raise ZhihuError(f"封面等 60 秒没出缩略图。截图：{shot or '无'}")


def open_settings(page: Any) -> None:
    """展开发布设置。已经是展开状态就什么都不做。"""
    if page.get_by_text("添加文章封面", exact=True).count():
        return
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(500)
    page.locator("button:has-text('发布设置')").last.click(force=True, timeout=8000)
    page.wait_for_selector("text=添加文章封面", timeout=8000)
    page.wait_for_timeout(400)


_JS_QUESTION_ROWS = """() => {
  const btns = Array.from(document.querySelectorAll('button'))
      .filter(b => (b.innerText || '').trim() === '选择');
  return btns.map((b, i) => {
    let row = b;
    for (let k = 0; k < 4 && row.parentElement; k++) row = row.parentElement;
    const text = (row.innerText || '').trim();
    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
    const m = text.match(/(\\d+)\\s*回答\\s*·\\s*(\\d+)\\s*关注/);
    return {
      i,
      title: (lines[0] || '').slice(0, 120),
      answers: m ? parseInt(m[1], 10) : 0,
      followers: m ? parseInt(m[2], 10) : 0,
    };
  });
}"""


def _bigrams(text: str) -> set[str]:
    clean = "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


_SYMPTOM_WORDS = ("删不掉", "无法删除", "删除失败", "清空不", "无法清空", "清不空",
                  "占用", "恢复", "误删", "卡住", "未响应", "权限")
# 求助型问题才是能挂文章的（正文是排查过程与解法），议论文型挂上去答非所问
_HELP_WORDS = ("怎么办", "如何解决", "怎么解决", "怎么恢复", "怎么删除", "求助",
               "已解决", "无法清空", "删不掉", "删除了", "打不开", "搞定")
_ESSAY_WORDS = ("为什么", "如何看待", "是什么体验", "如何评价", "设计成", "有改进方式", "原理")


def _question_score(row: dict, hint: str) -> float:
    """匹配度打分：标题字面重合为主，求助型加分、议论文型重罚，热度只轻微加权。

    知乎的搜索很模糊，搜「回收站」会冒出「联系人被删除怎么恢复」这种，所以不能
    拿第一条就用。而且「为什么 Windows 文件设计成占用无法删除」这种讨论帖字面
    重合度高、回答数还多，但它是议论文，文章挂上去答非所问；真正的目标通常是
    「无法清空回收站怎么办」这类求助帖，所以求助词要单独加分。
    """
    import math

    title = row.get("title", "")
    tb = _bigrams(title)
    overlap = len(tb & _bigrams(hint))
    ratio = overlap / max(len(tb), 1)
    symptom = sum(1.2 for w in _SYMPTOM_WORDS if w in title)
    help_bonus = sum(2.5 for w in _HELP_WORDS if w in title)
    essay = -6.0 if any(w in title for w in _ESSAY_WORDS) else 0.0
    popularity = math.log1p(row.get("answers", 0)) * 0.15 + math.log1p(row.get("followers", 0)) * 0.1
    return round(overlap * 1.0 + ratio * 2.0 + symptom + help_bonus + essay + popularity, 2)


def search_questions(page: Any, keyword: str) -> list[dict]:
    """在当前打开的投稿弹窗里搜问题，返回候选列表（含回答数、关注数、匹配分）。"""
    box = page.locator("input[placeholder*='查找问题']").first
    box.wait_for(state="visible", timeout=8000)
    # 必须逐字输入：直接 fill 只改了 value，知乎的搜索不会触发，结果会停在
    # 上一次的候选上（表现为换关键词结果一模一样）
    box.click(force=True)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.type(keyword, delay=80)
    page.wait_for_timeout(1000)
    # 回车才会真正发搜索请求；只输入的话主列表不会刷新，一直停在上一次的候选上，
    # 表现是换关键词结果一模一样（2026-12 实测）
    page.keyboard.press("Enter")
    page.wait_for_timeout(3500)
    return page.evaluate(_JS_QUESTION_ROWS) or []


def set_question(
    page: Any,
    keyword: str,
    hint: str = "",
    min_score: float = 6.0,
) -> dict:
    """按匹配度选一个投稿问题。

    keyword 可以用「；」或「|」分隔多组词，比如「回收站 删不掉；回收站 无法清空」，
    工具会逐组搜索、把候选合并去重后一起打分 —— 单组词的搜索太窄，容易漏掉对口的
    问题，多组词更稳。

    hint 用来给候选打分（一般是文章标题 + 话题）。最高分低于 min_score 就不投，
    把候选原样返回让人来定 —— 宁可空着，也不把文章挂到不相干的问题下。

    返回 {"picked": 问题标题或空, "score": 分数, "candidates": [...]}。
    """
    import re

    queries = [q.strip() for q in re.split(r"[;；|]", keyword) if q.strip()]
    open_settings(page)
    combo = page.locator("button[role='combobox']").first
    combo.click(force=True)

    merged: dict[str, dict] = {}
    for q in queries:
        for row in search_questions(page, q):
            title = row.get("title", "")
            if not title:
                continue
            if title not in merged or row.get("answers", 0) > merged[title].get("answers", 0):
                merged[title] = dict(row)
    if not merged:
        page.keyboard.press("Escape")
        raise ZhihuError(f"搜「{keyword}」没有搜到可投稿的问题")

    scored = []
    for row in merged.values():
        item = dict(row)
        item["score"] = _question_score(row, hint or keyword)
        scored.append(item)
    scored.sort(key=lambda r: -r["score"])
    best = scored[0]
    summary = [{k: r[k] for k in ("title", "answers", "followers", "score")} for r in scored[:5]]

    if best["score"] < min_score:
        page.keyboard.press("Escape")
        return {"picked": "", "score": best["score"], "candidates": summary,
                "reason": f"最高匹配分 {best['score']} 低于阈值 {min_score}，没有自动投稿"}

    # 合并多组搜索后，行下标已经对不上当前列表，所以拿选中的标题再搜一次，
    # 让它在列表里现身，然后按标题（而不是下标）去点「选择」
    search_questions(page, best["title"])
    clicked = page.evaluate("""(title) => {
        const norm = s => (s || '').replace(/\\s+/g, '');
        const t = norm(title);
        const rows = Array.from(document.querySelectorAll('div,li'))
            .filter(e => norm(e.innerText || '').startsWith(t))
            .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
        for (const row of rows) {
            const btn = Array.from(row.querySelectorAll('button'))
                .find(b => (b.innerText || '').trim() === '选择');
            if (btn) { btn.click(); return true; }
        }
        return false;
    }""", best["title"])
    if not clicked:
        page.keyboard.press("Escape")
        return {"picked": "", "score": best["score"], "candidates": summary,
                "reason": f"选中「{best['title']}」但列表里没找到它的「选择」按钮"}
    page.wait_for_timeout(800)
    confirm = page.get_by_role("button", name="确定", exact=True)
    if confirm.count():
        confirm.last.click(force=True)
        page.wait_for_timeout(1500)
    return {"picked": best["title"], "score": best["score"], "candidates": summary}


def set_declaration(page: Any, option: str = "包含 AI 辅助创作") -> str:
    """选创作声明。可选值：包含剧透 / 包含医疗建议 / 虚构创作 /
    包含理财内容 / 包含 AI 辅助创作 / 无声明。"""
    open_settings(page)
    combo = page.locator("button[role='combobox']").nth(1)
    combo.click()
    page.wait_for_timeout(800)
    item = page.locator(f"button[role='option']:has-text('{option}')")
    if item.count() == 0:
        options = page.locator("button[role='option']").all_inner_texts()
        page.keyboard.press("Escape")
        raise ZhihuError(f"没有「{option}」这个声明，可选：{'、'.join(options)}")
    item.first.click()
    page.wait_for_timeout(600)
    return combo.inner_text().strip()


def _topic_row_text(page: Any) -> str:
    """话题那一行的文字（含已加上的标签，形如「文章话题 回收站 Windows 10」）。

    不要靠输入框 value 判断是否加上：点选之后输入框会清空，但清空并不代表
    加上了，而且换话题时它本来就有值。话题行的文字才准。
    """
    return page.evaluate("""() => {
        const inp = document.querySelector("input[placeholder*='搜索话题']");
        if (!inp) return '';
        let row = inp;
        for (let i = 0; i < 4 && row.parentElement; i++) row = row.parentElement;
        return (row.innerText || '').replace(/\\s+/g, ' ');
    }""") or ""


def _topic_present(page: Any, topic: str) -> bool:
    text = _topic_row_text(page)
    return f" {topic} " in f" {text} "


def add_topics(page: Any, topics: list[str]) -> list[str]:
    """逐个添加话题，返回实际加上的话题名。

    话题候选项是下拉里一排 `<button class="css-gfrh4c">`，按钮文字就是知乎
    话题库里的标准名（搜「Windows」出来的是「Windows 10」「Microsoft Windows」
    这类）。选择规则是**只认同名或包含该词的候选**，找不到就跳过，不点第一条：
    话题挂错比不挂更糟，宁可少挂一个，也不要给文章贴一个不相干的标签。回车无效。
    """
    open_settings(page)
    added: list[str] = []
    for topic in topics:
        try:
            # 已经挂着的就跳过，免得重复点
            if _topic_present(page, topic):
                added.append(topic)
                continue
            trigger = page.get_by_text("添加话题", exact=True)
            if trigger.count():
                trigger.first.click(force=True)
                page.wait_for_timeout(600)
            box = page.locator("input[placeholder*='搜索话题']").first
            box.wait_for(state="visible", timeout=8000)
            box.fill(topic)
            page.wait_for_timeout(2200)

            label = _pick_topic_candidate(page, topic)
            if not label:
                continue
            page.get_by_role("button", name=label, exact=True).first.click(force=True)
            page.wait_for_timeout(1200)
            if _topic_present(page, label):
                added.append(label)
        except Exception:  # noqa: BLE001
            continue
    return added


def _pick_topic_candidate(page: Any, topic: str) -> str:
    """从话题候选里挑一个和目标词对得上的，挑不到返回空。

    先要完全同名；没有再要「以该词开头、且没长出几个字」的候选（搜「回收站」
    可能只给「回收站文件」这类近似话题）。两个字的话题不做这种退让——搜「电脑」
    时候选里会出现「电脑游戏」，退让会把回收站文章挂到游戏话题上，比不挂更糟。
    """
    exact = page.get_by_role("button", name=topic, exact=True)
    if exact.count():
        return exact.first.inner_text().strip()

    if len(topic.strip()) < 3:
        return ""

    texts = [t.strip() for t in page.locator("button.css-gfrh4c").all_inner_texts() if t.strip()]
    partial = sorted((t for t in texts
                      if t.startswith(topic) and len(t) <= len(topic) + 3), key=len)
    return partial[0] if partial else ""


def _js_click_text(page: Any, text: str, tag: str = "button") -> bool:
    """按元素文字在 DOM 上直接 click。

    发布设置里的这些控件经常被弹层/浮层盖住，Playwright 的鼠标点击会被判成
    "被其他元素挡住"而超时；直接派发 DOM click 不受这个限制。
    """
    return bool(page.evaluate("""([tag, text]) => {
        const els = Array.from(document.querySelectorAll(tag));
        const hit = els.find(e => (e.innerText || '').trim() === text);
        if (!hit) return false;
        hit.scrollIntoView({block: 'center'});
        hit.click();
        return true;
    }""", [tag, text]))


_SEL_SOURCE_DROPDOWN = "button:has-text('选择具体的信息来源'):visible"


def _source_option_texts(page: Any) -> list[str]:
    return page.evaluate("""() => Array.from(
        document.querySelectorAll("[class*='Select-option'], [role='option']")
    ).map(e => (e.innerText || '').trim()).filter(Boolean)""")


def list_source_options(page: Any) -> list[str]:
    """内容来源的可选项，用于在加之前先看看有哪些。

    知乎这里只给四类：官方网站 / 新闻报道 / 电视媒体 / 纸质媒体。
    """
    open_settings(page)
    page.locator("text=添加来源").last.click(force=True)
    page.wait_for_timeout(1500)
    page.locator(_SEL_SOURCE_DROPDOWN).first.click(force=True)
    page.wait_for_timeout(1500)
    options = _source_option_texts(page)
    page.locator("button:has-text('取消添加'):visible").first.click(force=True)
    page.wait_for_timeout(600)
    return options


def add_source(page: Any, option: str) -> str:
    """标注内容来源：选类型 → 确认添加。

    注意弹窗里那个下拉按钮在页面上有两个同名节点（一个隐藏），必须用
    `:visible` 限定，否则点到隐藏的那个，永远打不开下拉。
    """
    open_settings(page)
    page.locator("text=添加来源").last.click(force=True)
    page.wait_for_timeout(1500)
    page.locator(_SEL_SOURCE_DROPDOWN).first.click(force=True)
    page.wait_for_timeout(1500)
    options = _source_option_texts(page)
    if option not in options:
        page.locator("button:has-text('取消添加'):visible").first.click(force=True)
        raise ZhihuError(f"没有「{option}」这个来源类型，可选：{'、'.join(options)}")
    page.locator(f"[class*='Select-option']:text-is('{option}')").first.click(force=True)
    page.wait_for_timeout(800)
    page.locator("button:has-text('确认添加'):visible").first.click(force=True)
    page.wait_for_timeout(1500)
    return option


def source_status(page: Any) -> str:
    """内容来源校验：看面板上还需不需要补来源。"""
    open_settings(page)
    if page.get_by_text("添加来源", exact=True).count():
        return "未标注内容来源（新闻类内容必须标注，否则可能被限流）"
    return "已标注内容来源"


_AI_CARD_CLICK_JS = """() => {
  const el = Array.from(document.querySelectorAll('div,span,p'))
      .find(e => (e.innerText || '').trim() === 'AI 配图' && e.children.length === 0);
  if (!el) return false;
  let card = el;
  for (let i = 0; i < 3; i++) {
    if (!card.parentElement) break;
    card = card.parentElement;
    if (card.getBoundingClientRect().width > 100) break;
  }
  const r = card.getBoundingClientRect();
  const opts = {bubbles: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2};
  for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
    card.dispatchEvent(new MouseEvent(t, opts));
  }
  return true;
}"""


def ai_image(page: Any, prompt: str, timeout_s: int = 180) -> str:
    """用知乎自带的「AI 配图」生成一张图并插进正文。

    首次使用会弹《知乎 AI 配图功能使用条款》，那是要用户本人同意的法律文本，
    本工具不去替用户勾选 —— 检测到就直接报错，让用户手动勾一次（勾完长期有效）。

    注意：生成用的是知乎侧的模型（豆包 Seedream），图片版权与使用范围以知乎条款
    为准，本工具只负责点按钮。
    """
    _close_panel(page)
    before = _image_count(page)
    _open_image_panel(page)
    page.wait_for_timeout(1200)
    if not page.evaluate(_AI_CARD_CLICK_JS):
        raise ZhihuError("图片弹层里没找到「AI 配图」卡片（入口可能改版了）")
    page.wait_for_timeout(2500)

    if page.get_by_text("AI 配图功能使用条款", exact=False).count():
        _close_panel(page)
        raise ZhihuError(
            "首次使用 AI 配图需要你本人在页面上勾选同意《知乎 AI 配图功能使用条款》。"
            "这一步是法律同意，工具不代为勾选；手动勾一次之后就不用再勾了。"
        )

    box = page.locator("textarea").first
    box.wait_for(state="visible", timeout=10000)
    box.fill(prompt)
    page.wait_for_timeout(500)
    for label in ("生成图片", "生成", "开始生成"):
        btn = page.get_by_role("button", name=label)
        if btn.count():
            btn.first.click(force=True)
            break
    else:
        page.keyboard.press("Control+Enter")

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if page.locator(settings.sel_insert_button).count():
            page.locator(settings.sel_insert_button).last.click(force=True)
            page.wait_for_timeout(1500)
            if _image_count(page) > before:
                _close_panel(page)
                return "已插入"
        page.wait_for_timeout(2000)
    shot = _fail_shot(page, "ai-image-timeout")
    _close_panel(page)
    raise ZhihuError(f"AI 配图 {timeout_s} 秒没生成出来。截图：{shot or '无'}")


def prepublish_checklist(page: Any) -> dict:
    """发布前体检：把页面上真实的设置状态读出来，代替人做最后一次核对。

    这里故意**不点发布**。发布是不可逆的对外动作，工具只负责把该填的都填好、
    把当前状态摊开给人看，最后那一下必须由人自己在浏览器里点。这条界限写在
    代码里，而不是靠调用方自觉。
    """
    data = page.evaluate("""() => {
      const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
      const combos = [...document.querySelectorAll("button[role='combobox']")];
      const comboText = i => combos[i] ? clean(combos[i].innerText) : '';
      const title = document.querySelector("textarea[placeholder*='标题']");
      const body = document.querySelector("div[contenteditable='true']");
      const topicInput = document.querySelector("input[placeholder*='搜索话题']");
      let topicRow = '';
      if (topicInput) {
        let r = topicInput;
        for (let i = 0; i < 4 && r.parentElement; i++) r = r.parentElement;
        topicRow = clean(r.innerText);
      }
      // 封面要挂在 file input 所属的那块区域看有没有缩略图。按"添加封面"文字去
      // 找容器会误判：那行字一直在 DOM 里，就算没封面也在
      const coverInput = document.querySelector('input.UploadPicture-input');
      let coverOk = false;
      if (coverInput) {
        let box = coverInput;
        for (let i = 0; i < 3 && box.parentElement; i++) box = box.parentElement;
        coverOk = box.querySelectorAll('img').length > 0;
      }
      const sourceEl = [...document.querySelectorAll('div')]
          .find(d => clean(d.innerText).startsWith('内容来源'));
      return {
        title: title ? title.value.trim() : '',
        body_chars: body ? (body.innerText || '').length : 0,
        images: body ? body.querySelectorAll('img').length : 0,
        question: comboText(0),
        declaration: comboText(1),
        topics_row: topicRow,
        cover: coverOk,
        source: sourceEl ? clean(sourceEl.innerText).slice(0, 80) : '',
      };
    }""")

    blockers: list[str] = []
    if not data.get("title"):
        blockers.append("标题为空")
    if data.get("body_chars", 0) < 50:
        blockers.append("正文太短")
    if not data.get("cover"):
        blockers.append("没有封面")
    if data.get("question", "") in ("", "未选择"):
        blockers.append("没有选投稿问题")
    if data.get("declaration", "") in ("", "未选择"):
        blockers.append("没有选创作声明")

    data["ready"] = not blockers
    data["blockers"] = blockers
    data["提醒"] = "自动填写到此为止。确认无误后请自己点页面左侧的「发布」"
    return data


# ------------------------------------------------------------ 草稿箱（删除）

_SEL_DRAFT_CARD = "[class*='CreationCard']"


def pid_of(url: str) -> str:
    """从草稿地址里取出文章 id。"""
    match = re.search(r"/p/(\d+)", url or "")
    return match.group(1) if match else ""


def open_draft_list(page: Any) -> None:
    """打开草稿箱并切到「文章草稿」。"""
    page.goto(settings.draft_list_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3500)
    if "signin" in page.url or "login" in page.url:
        raise LoginRequired("知乎登录态失效，草稿箱打不开")
    try:
        page.get_by_text("文章草稿", exact=False).first.click(force=True)
        page.wait_for_timeout(2500)
    except Exception:  # noqa: BLE001 - 只有一个 tab 时点不到，不影响后续
        pass


def list_draft_cards(page: Any) -> list[dict]:
    """当前列表里已经渲染出来的草稿卡片（id + 标题）。"""
    return page.evaluate("""() => {
      const cards = [...document.querySelectorAll("[class*='CreationCard']")]
          .filter(e => e.querySelector('a[href*="/p/"]'));
      const inner = cards.filter(e => !cards.some(o => o !== e && e.contains(o)));
      return inner.map(c => {
        const a = c.querySelector('a[href*="/p/"]');
        const href = a ? a.getAttribute('href') : '';
        const m = (href || '').match(/\\/p\\/(\\d+)/);
        const lines = (c.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
        return {id: m ? m[1] : '', title: (lines[0] || '').slice(0, 80),
                meta: (lines[1] || '').slice(0, 40)};
      }).filter(x => x.id);
    }""")


def _draft_card(page: Any, pid: str) -> Any:
    return page.locator(_SEL_DRAFT_CARD).filter(
        has=page.locator(f'a[href*="/p/{pid}"]'))


def _js_click_modal_button(page: Any, text: str) -> bool:
    """在弹窗里按文字点按钮。

    弹窗有六层同名 `Modal` 包装，Playwright 的 role 定位会卡在"元素可见但不可
    点击"上（实测 30 秒超时）；按 `删除草稿` 文字去圈 modal 又会拿到不含按钮的
    内层节点。所以反过来找：全文里文本正好是目标文字、且祖先带 `Modal` 的按钮。
    """
    clicked = bool(page.evaluate("""(text) => {
      const btns = [...document.querySelectorAll('button')]
          .filter(b => (b.innerText || '').replace(/\\u200b/g, '').trim() === text)
          .filter(b => b.closest("[class*='Modal']"));
      const btn = btns[btns.length - 1];
      if (!btn) return false;
      btn.scrollIntoView({block: 'center'});
      btn.click();
      return true;
    }""", text))
    if clicked:
        return True
    # 兜底：JS 点不到时用 Playwright 强点
    try:
        page.locator("[class*='Modal'] button").filter(has_text=text).last.click(
            timeout=5000, force=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def close_modal(page: Any) -> None:
    """把可能还开着的弹窗关掉，免得下一条草稿点不到。"""
    if _js_click_modal_button(page, "取消"):
        page.wait_for_timeout(800)
        return
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
    except Exception:  # noqa: BLE001
        pass


def _load_more_cards(page: Any, tries: int = 6) -> None:
    """草稿箱是懒加载列表，目标在下面时先滚几次让它渲染出来。

    页面真正滚动的是内部的列表容器（不是 window），所以两头都要滚：把最后一张
    卡片 scrollIntoView 触发加载，同时把所有可滚容器推到底。
    """
    for _ in range(tries):
        try:
            page.evaluate("""() => {
              const cards = [...document.querySelectorAll("[class*='CreationCard']")];
              const last = cards[cards.length - 1];
              if (last) last.scrollIntoView({block: 'end'});
              const scrollers = [...document.querySelectorAll('*')].filter(e => {
                const s = getComputedStyle(e);
                return (s.overflowY === 'auto' || s.overflowY === 'scroll')
                    && e.scrollHeight > e.clientHeight + 100;
              });
              scrollers.forEach(e => { e.scrollTop = e.scrollHeight; });
              window.scrollTo(0, document.body.scrollHeight);
            }""")
        except Exception:  # noqa: BLE001
            return
        page.wait_for_timeout(1300)


def list_all_draft_cards(page: Any, rounds: int = 12) -> list[dict]:
    """一路往下滚，把草稿箱里能看到的卡片都收进来（去重保序）。

    懒加载会晚好几拍：滚下去之后卡片要等一两轮才进 DOM，而且中途会卡住不涨。
    所以"数量没变"要连着出现四次才认定到底，否则深处的老草稿会被漏掉。
    """
    seen: dict[str, dict] = {}
    idle = 0
    for _ in range(rounds):
        for card in list_draft_cards(page):
            seen.setdefault(card["id"], card)
        before = len(seen)
        _load_more_cards(page, tries=1)
        if len(seen) == before:
            idle += 1
            if idle >= 4:
                break
        else:
            idle = 0
    return list(seen.values())


def count_same_title(page: Any, title: str, rounds: int = 3) -> dict:
    """写入草稿前，看看草稿箱里已经躺了几条同名稿。

    只滚前几轮、不做全量遍历：同名稿基本就是最近改的那几版，都排在列表最前面，
    滚三轮足够。返回的条数是"扫到的范围内有这么多"，用来提醒已经够用，不追求
    精确到全站。标题按前 40 字比对——卡片上显示的标题本身会被截断。
    """
    want = (title or "").strip()
    if not want:
        return {"count": 0, "ids": [], "scanned": 0}

    seen: dict[str, dict] = {}
    for _ in range(rounds):
        for card in list_draft_cards(page):
            seen.setdefault(card["id"], card)
        _load_more_cards(page, tries=1)

    key = want[:40]
    same = [c["id"] for c in seen.values() if (c["title"] or "").strip()[:40] == key]
    return {"count": len(same), "ids": same, "scanned": len(seen)}


def delete_draft_by_id(page: Any, pid: str, timeout_s: int = 25) -> str:
    """删掉一篇草稿。返回它的标题。

    这是不可逆动作，函数里没有任何"自动触发"的入口：只有带票的调用方才会走到
    这里。确认弹窗里的「确定」必须点，因为那是知乎自己的最后一道确认。
    """
    card = _draft_card(page, pid)
    if not card.count():
        # 目标不在首屏时先往下滚，让懒加载把后面的卡片渲染出来
        for _ in range(6):
            _load_more_cards(page, tries=1)
            if _draft_card(page, pid).count():
                break
    if not card.count():
        raise ZhihuError(f"草稿箱里没找到 {pid}（可能已经删了，或在更下面的分页里）")
    box = card.first
    lines = [s.strip() for s in (box.inner_text() or "").split("\n") if s.strip()]
    title = (lines[0] if lines else "")[:80]

    btn = box.locator("button").filter(has_text="删除").first
    if not btn.count():
        raise ZhihuError("这张卡片上没找到「删除」按钮")
    try:
        btn.scroll_into_view_if_needed()
    except Exception:  # noqa: BLE001
        pass
    btn.click()
    page.wait_for_timeout(1500)

    modal = page.locator("[class*='Modal']").filter(has_text="删除草稿").last
    if not modal.count():
        close_modal(page)
        raise ZhihuError("点了删除但没弹出确认框，页面可能改版了")
    if not _js_click_modal_button(page, "确定"):
        close_modal(page)
        raise ZhihuError("确认弹窗里没找到「确定」按钮")

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _draft_card(page, pid).count() == 0:
            page.wait_for_timeout(800)
            return title
        page.wait_for_timeout(700)
    close_modal(page)
    raise ZhihuError("点了确定但草稿还在列表里，删除没生效")


def delete_drafts(page: Any, urls: list[str]) -> list[dict]:
    """按地址逐条删除，一条失败不影响后面的。"""
    open_draft_list(page)
    results: list[dict] = []
    for url in urls:
        pid = pid_of(url)
        if not pid:
            results.append({"url": url, "ok": False, "error": "地址里没有 /p/<id>"})
            continue
        try:
            results.append({"url": url, "ok": True, "title": delete_draft_by_id(page, pid)})
        except ZhihuError as exc:
            results.append({"url": url, "ok": False, "error": str(exc)})
        page.wait_for_timeout(1000)
        try:
            # 上一条可能把列表滚走了，回到顶部再找下一条
            page.evaluate("() => window.scrollTo(0, 0)")
            page.wait_for_timeout(600)
        except Exception:  # noqa: BLE001
            pass
    return results


# ---- 话题明细（1.2.0 从备份恢复：供 workbench / zhihu_probe_topics 使用）----

def add_topics_detail(page: Any, topics: list[str]) -> dict:
    """逐个添加话题，返回 {"added": [...], "missed": [{word, reason}]}。

    话题候选项是下拉里一排 `<button class="css-gfrh4c">`，按钮文字就是知乎
    话题库里的标准名（搜「Windows」出来的是「Windows 10」「Microsoft Windows」
    这类）。选择规则是**只认同名或包含该词的候选**，找不到就跳过，不点第一条：
    话题挂错比不挂更糟，宁可少挂一个，也不要给文章贴一个不相干的标签。回车无效。

    没挂上的会带 reason 回给调用方——静默少一个话题是最糟的体验，人只看到
    三个词进去、两个词挂上，却不知道为什么。
    """
    open_settings(page)
    slots = topic_slots(page)
    current = slots["count"]
    added: list[str] = []
    missed: list[dict] = []
    for topic in topics:
        try:
            # 已经挂着的就跳过，免得重复点
            if _topic_present(page, topic):
                added.append(topic)
                continue
            if current >= 3:
                missed.append({"word": topic,
                               "reason": f"话题已满 3 个（当前 {current}），需先删一个再挂"})
                continue
            trigger = page.get_by_text("添加话题", exact=True)
            if trigger.count():
                trigger.first.click(force=True)
                page.wait_for_timeout(600)
            box = page.locator("input[placeholder*='搜索话题']").first
            box.wait_for(state="visible", timeout=8000)
            box.fill(topic)
            page.wait_for_timeout(2200)

            label = _pick_topic_candidate(page, topic)
            if not label:
                reason = ("两个字的话题必须完全同名，话题库里没有这个词"
                          if len(topic.strip()) < 3 else "候选列表里没有能对上的话题")
                missed.append({"word": topic, "reason": reason,
                               "suggest": "用 zhihu_probe_topics 看真实候选名"})
                continue
            page.get_by_role("button", name=label, exact=True).first.click(force=True)
            page.wait_for_timeout(1200)
            if _topic_present(page, label):
                added.append(label)
                current += 1
            else:
                missed.append({"word": topic, "reason": f"点了候选「{label}」但没挂上"})
        except Exception as exc:  # noqa: BLE001
            missed.append({"word": topic, "reason": f"{type(exc).__name__}: {exc}"})
    return {"added": added, "missed": missed}


def topic_slots(page: Any) -> dict:
    """当前话题栏挂了几个、满没满。

    知乎上限 3 个；满额后「添加话题」按钮和搜索输入框都不渲染。任何要动话题的
    操作都得先看这个，否则只会等到一个 8 秒超时，人却不知道为什么。
    """
    return page.evaluate("""() => {
        const chips = Array.from(document.querySelectorAll('div.css-nut0iz'))
            .map(d => (d.innerText || '').trim()).filter(Boolean);
        const addBtn = Array.from(document.querySelectorAll('*'))
            .some(e => (e.innerText || '').trim() === '添加话题' && (e.offsetWidth || e.offsetHeight));
        return {count: chips.length, names: chips, full: chips.length >= 3, addButtonVisible: addBtn};
    }""")


def probe_topics(page: Any, words: list[str]) -> dict:
    """话题探针：给一批词，返回知乎话题库里的真实候选名。

    专治"加不上却不知道为什么"。add_topics 对两个字的话题要求完全同名——搜
    「电脑」只出「电脑游戏」「电脑配件」，于是静默跳过，人只看到少了一个话题。
    这里把每个词的候选摊开，让人或模型自己挑一个真实存在的词再挂。

    返回 {"slots": 话题栏现状, "results": 每个词的候选}。话题满额时立刻返回
    原因，不去等那 8 秒超时。
    """
    open_settings(page)
    slots = topic_slots(page)
    if slots["full"]:
        return {
            "slots": slots,
            "results": [
                {"word": w, "candidates": [], "exact": "",
                 "note": f"话题已满 {slots['count']} 个（上限 3），先删掉一个才能再搜"}
                for w in words
            ],
        }

    results: list[dict] = []
    for word in words:
        item: dict = {"word": word, "candidates": [], "exact": "", "note": ""}
        try:
            trigger = page.get_by_text("添加话题", exact=True)
            if trigger.count():
                trigger.first.click(force=True)
                page.wait_for_timeout(600)
            box = page.locator("input[placeholder*='搜索话题']").first
            box.wait_for(state="visible", timeout=8000)
            box.fill(word)
            page.wait_for_timeout(2200)

            raw = [t.strip() for t in page.locator("button.css-gfrh4c").all_inner_texts()]
            seen: set[str] = set()
            uniq: list[str] = []
            for text in raw:
                if text and text not in seen:
                    seen.add(text)
                    uniq.append(text)
            item["candidates"] = uniq[:12]
            item["exact"] = word if word in uniq else ""
            if not uniq:
                item["note"] = "话题库无匹配"
            elif not item["exact"]:
                item["note"] = "无完全同名话题，需从候选里挑一个"
            try:
                box.fill("")
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001 - 清空失败不影响结果
                pass
        except Exception as exc:  # noqa: BLE001
            item["note"] = f"{type(exc).__name__}: {exc}"
        results.append(item)
    return {"slots": slots, "results": results}


def count_blocks(page: Any) -> dict:
    """统计正文结构，给草稿体检用（代码块、标题、列表、引用、表格、图片）。"""
    return page.evaluate("""() => {
        const root = document.querySelector('.public-DraftEditor-content') || document.body;
        const txt = root.innerText || '';
        return {
            pre: root.querySelectorAll('pre').length,
            code: root.querySelectorAll('code').length,
            img: root.querySelectorAll('img').length,
            h2: root.querySelectorAll('h2').length,
            h3: root.querySelectorAll('h3').length,
            li: root.querySelectorAll('li').length,
            quote: root.querySelectorAll('blockquote').length,
            table: root.querySelectorAll('table').length,
            chars: txt.length,
        };
    }""")
