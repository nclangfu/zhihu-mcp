"""浏览器层：用本机已登录的 Chrome 操作知乎编辑器。

刻意不用 Selenium/ChromeDriver（版本地狱）。写操作全部发生在真实页面上，
改版时只需要更新 config.Settings 里的选择器。

唯一的例外是**只读**：判断一个问题是不是已经被别人答完了，用 page.request
带登录 cookie 打知乎的公开读接口（questions/{id}/answers）。原因是投稿列表
只给标题和计数，不给回答正文，靠 DOM 只能逐条开问题页——25 条候选就是 25 次
页面跳转。写操作的接口一律不碰，仍然走页面。
"""

from __future__ import annotations

import atexit
import base64
import concurrent.futures
import html as html_lib
import json
import os
import queue
import re
import shutil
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


def _pin_temp_dir() -> Path:
    """把 Chromium 的临时目录钉在本项目自己的目录里。

    Playwright 每起一次浏览器，都会在系统 `%TEMP%` 下建 `scoped_dir*`、
    `playwright_chromiumdev_profile-*` 这类目录。正常退出它会自己删，但**进程被
    强杀时这些目录就留在那儿**（用 zhihu_close_browser 关的是正常路径，任务管理器
    结束进程、客户端重启、断电都不是），系统盘于是凭空多出一堆 TMP。

    改法是把 `TMP`/`TEMP`/`TMPDIR` 一起指到 `~/.zhihu-mcp/tmp`，Chromium 是子进程，
    继承这三个变量，于是它所有临时文件都落在项目自己的目录里：
      - 退出时能一次清干净，不用去系统 %TEMP% 里翻；
      - 不混进别人扫 %TEMP% 的清理规则，也就不会被整批"移到回收站"；
      - 每个用户只在自己的 home 下有一份，卸载时删目录即可。

    必须在 `sync_playwright().start()` 之前调用——环境变量是子进程继承的，
    起来之后再改就不生效了。
    """
    root = settings.tmp_dir
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return root
    for key in ("TMP", "TEMP", "TMPDIR"):
        os.environ[key] = str(root)
    return root


def _purge_temp_dir(force: bool = False) -> int:
    """清掉 `.zhihu-mcp/tmp` 里上一轮留下的残渣，返回清掉几项。

    只在浏览器**没起来**的时候调（启动前、关闭后）——运行中清会把 Chrome 正在用的
    文件删掉。删除走 `shutil.rmtree`/`unlink`，是直接删，**不经过回收站**。
    还被占用的项留着，下一次启动再清。

    `force=False`（默认）时会先看有没有活着的常驻会话：有就一个都不动。这是
    `python -m zhihu_mcp.login` / `selfcheck` 那条路径的保护——它们走 with_page，
    进来就想清一遍 tmp，可那时用户可能正开着常驻 Chrome 在看草稿，
    清下去等于把活动浏览器的临时文件删了。
    """
    if not force:
        sess = globals().get("_session")
        try:
            if sess is not None and sess.is_alive():
                return 0
        except Exception:  # noqa: BLE001 - 判断不了就按"没在跑"处理
            pass
    root = settings.tmp_dir
    if not root.exists():
        return 0
    removed = 0
    for item in list(root.iterdir()):
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def with_page(fn: Callable[[Any], Any]) -> Any:
    """在持久化配置里开一个页面并执行 fn(page)，用完即关。"""
    from playwright.sync_api import sync_playwright

    _pin_temp_dir()
    _purge_temp_dir()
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
            _purge_temp_dir()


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
            # 先把临时目录挪到自己家里，再起浏览器：环境变量只在子进程创建时
            # 被继承一次，起来之后再改就晚了
            _pin_temp_dir()
            _purge_temp_dir(force=True)  # 此刻浏览器还没起，没有活动会话要避让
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
        # 浏览器进程都退干净了才清，否则删的是正在用的文件
        try:
            _purge_temp_dir(force=True)
        except Exception:  # noqa: BLE001 - 清临时文件失败不能影响关闭流程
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
    const norm = s => (s || '').replace(/\s+/g, '');
    // 三级定位：完全匹配 → 短文本包含 → 语义类名。知乎改版时按钮文案/标签名
    // 常变（发布↔更新、加"文章"后缀、换成 a/role=button），任何一级命中都算成功。
    const findBtn = (t) => {
        const cands = Array.from(document.querySelectorAll('button,[role="button"],a'));
        const exact = cands.find(b => norm(b.innerText) === t);
        if (exact) return exact;
        const near = cands.find(b => {
            const s = norm(b.innerText);
            return s.length <= 4 && s.includes(t) && !/设置|定时|草稿|列表/.test(s);
        });
        if (near) return near;
        const cls = cands.find(b => new RegExp(t === '预览' ? 'Preview' : 'Publish', 'i')
            .test(String(b.className || '')));
        return cls || null;
    };
    // 找不到时把页面上所有可见按钮列出来，交给上层（AI）自行判断该点哪个
    const btnInventory = () => Array.from(document.querySelectorAll('button,[role="button"],a'))
        .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
        .map(b => ({ text: (b.innerText || '').trim().slice(0, 16),
                     cls: String(b.className || '').slice(0, 70) }))
        .filter(x => x.text)
        .slice(0, 40);
    const wordEl = () => Array.from(document.querySelectorAll('div'))
        .find(d => /^字数：\d+/.test((d.innerText || '').trim()));

    const buildBar = () => {
        if (document.getElementById('zh-tools')) return;
        const box = document.createElement('div');
        box.id = 'zh-tools';
        Object.assign(box.style, {
            position: 'fixed', left: '16px', top: '50%', width: '168px',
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
        const OV = window.__zhLayoutOverride || {};
        const p2 = (OV.preview && findBtn(OV.preview)) || findBtn('预览'),
              p1 = (OV.publish && findBtn(OV.publish)) || findBtn('发布') || findBtn('更新');
        const topY = 'calc(50% + 56px)';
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
        if (we && ws) {
            // 168px 的框放不下 6 位以上数字：实测「字数 1,214」就贴边，
            // 「字数 1,200,000」直接撑破容器（scrollWidth 171 > 168）。
            // 按知乎自己的习惯简写成万/亿，完整数字留在 title 里可悬停查看。
            const raw = (we.innerText || '').replace(/[^\d]/g, '');
            const n = parseInt(raw, 10) || 0;
            const txt = n >= 1e8
                ? `字数 ${(n / 1e8).toFixed(1).replace(/\.0$/, '')} 亿`
                : n >= 1e4
                    // 万级超过 99 就不再带小数：'1234.6 万' 又会撑破 168px
                    ? `字数 ${n / 1e4 >= 100 ? Math.round(n / 1e4) : (n / 1e4).toFixed(1).replace(/\.0$/, '')} 万`
                    : `字数 ${n}`;
            if (ws.textContent !== txt) ws.textContent = txt;
            ws.title = `完整字数：${n.toLocaleString()}`;
        }
        const box = dock;
        const R = el => { const r = el && el.getBoundingClientRect();
            return r ? [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] : null; };
        const inView = el => { const r = el && el.getBoundingClientRect();
            return !!r && r.left >= 0 && r.top >= 0
                && r.right <= window.innerWidth && r.bottom <= window.innerHeight; };
        const res = {
            dock: R(box), preview: R(p2), publish: R(p1),
            publishLabel: p1 ? (p1.innerText || '').trim() : null,
            previewLabel: p2 ? (p2.innerText || '').trim() : null,
            allInView: inView(box) && inView(p1) && inView(p2),
            cornerLifted: !!corner
        };
        // 任一按钮没找到：把可见按钮清单交出去，让 AI 自己认领，而不是静默失败
        if (!p1 || !p2) {
            res.missing = [!p1 ? 'publish' : null, !p2 ? 'preview' : null].filter(Boolean);
            res.buttons = btnInventory();
            res.hint = '知乎可能改版了按钮文案/标签。请从 buttons 里找到发布(或更新)与预览按钮，'
                     + '把它的 text 或 class 关键词反馈给 zhihu_fix_layout 的 override 参数。';
        }
        return res;
    };
    if (window.__zhihuPinTimer) clearInterval(window.__zhihuPinTimer);
    window.__zhihuPinTimer = setInterval(window.__zhihuLayout, 1200);
    return window.__zhihuLayout();
}"""


def apply_layout(page: Any, override: dict | None = None) -> dict:
    """把发布/预览/回到顶部从底部那条被挤压的 bar 里搬到左侧空白区。

    知乎编辑页底部 bar 距视口底只剩十来像素，浏览器窗口一变窄、任务栏一压就
    点不到；它自身 z-index 又只有 1，很容易被正文盖住。这里做成常驻注入
    （1.2 秒自愈一次，抗 React 重渲染），把操作搬到左侧中部，并顺手把右下角
    .CornerButtons（回到顶部圆形按钮 + 知乎 AI 助手）上移，避免被任务栏吃掉。

    override: 可选 {"publish": "文案", "preview": "文案"}。知乎改版后按钮文案
    或标签变了、内置的三级匹配都没命中时，把返回结果里 buttons 中的实际文案
    传进来，下一次注入就按它定位。
    """
    try:
        if override:
            page.evaluate("o => { window.__zhLayoutOverride = o; }", override)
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


def gift_status(page: Any) -> bool | None:
    """送礼物开关当前是否开启。只读。"""
    try:
        return page.evaluate("""() => {
            const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
            const row = [...document.querySelectorAll('div')]
                .filter(d => clean(d.innerText).startsWith('送礼物') && clean(d.innerText).length < 60)
                .pop();
            if (!row) return null;
            const radios = [...row.querySelectorAll("input[type=radio]")];
            // 两个 radio：第 1 个「开启送礼物」、第 2 个「关闭送礼物」
            return radios.length ? !!radios[0].checked : null;
        }""")
    except Exception:  # noqa: BLE001
        return None


GIFT_AGREEMENT_NOTE = (
    "已开启赞赏，同时代表接受《知乎赞赏功能使用协议》(zhihu.com/terms/tipjar)。要点："
    "① 所得经微信支付/支付宝结算，10 个自然日周期，税费代扣代缴，账号需绑定本人微信支付；"
    "② 非原创内容禁止开通，募捐/众筹/诱导赞赏会冻结金额并永久关闭；"
    "③ 协议明确「账号行为（含功能设置、资金操作）视为用户本人行为」，责任由账号本人承担。"
)


def set_gift(page: Any, on: bool) -> str:
    """开 / 关「送礼物」。

    这是**读者送、作者收**的收益开关：开启后读者才有地方给作者送礼物，
    不影响正文，也不涉及作者花钱。

    开启时知乎要求同意《知乎赞赏功能使用协议》。已读过原文（zhihu.com/terms/tipjar）：
    它是平台功能条款——结算走第三方支付、10 个自然日、税费代扣、非原创禁止开通、
    滥用会冻结金额并永久关闭；并明确「账号下的功能设置视同用户本人操作」。
    也就是说代点「确定」在法律上就是账号本人在操作，责任不因是谁点的而转移，
    因此这里允许点确定，但会把要点一并返回，让人知道开了意味着什么。
    """
    open_settings(page)
    if on:
        if gift_status(page) is True:
            return "送礼物已是开启状态。" + GIFT_AGREEMENT_NOTE
        target = page.get_by_text("开启送礼物", exact=True)
        if not target.count():
            raise ZhihuError("发布设置里没找到「开启送礼物」")
        target.first.click()
        page.wait_for_timeout(1500)

        # 协议确认框：这是知乎要求的一次确认，点确定即接受协议
        has_modal = page.evaluate("""() => !!([...document.querySelectorAll('div')]
            .filter(d => (d.innerText || '').includes('赞赏功能使用协议')
                         && (d.innerText || '').length < 300).pop())""")
        if has_modal:
            confirm = page.get_by_role("button", name="确定")
            if not confirm.count():
                confirm = page.get_by_text("确定", exact=True)
            if confirm.count():
                confirm.first.click()
                page.wait_for_timeout(1500)

        if gift_status(page) is True:
            return "送礼物已开启（读者可送）。" + GIFT_AGREEMENT_NOTE
        raise ZhihuError(
            "点了开启但状态没变——常见原因是账号还没绑定本人微信支付账户（协议第 10 条要求），"
            "或该账号尚未满足开通条件。"
        )

    target = page.get_by_text("关闭送礼物", exact=True)
    if not target.count():
        raise ZhihuError("发布设置里没找到「关闭送礼物」")
    target.first.click()
    page.wait_for_timeout(900)
    now = gift_status(page)
    if now is not None and now is not False:
        raise ZhihuError("点了「关闭送礼物」但状态没变")
    return "送礼物已关闭"


def set_cover(page: Any, file_path: str) -> str:
    """上传/替换文章封面。

    封面是发布设置面板里的一块虚线区域，真实的 file input 就是
    `input.UploadPicture-input`（accept 只有 jpeg/jpg/png）。

    已有封面时必须先点它自带的「删除」按钮再上传：知乎的 React 不会因为
    同一个 file input 被再次 set_input_files 就触发 change，旧封面会一直留着，
    而"封面块里有 img"这个判据本来就一直成立，会导致假成功。所以这里改成
    删旧图 + 比对 `img[alt="封面图"]` 的 src 前后变化，两者都满足才算成功。
    """
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise ZhihuError(f"封面图片不存在：{path}")
    open_settings(page)

    old_src = page.evaluate("""() => {
        const im = document.querySelector('img[alt="封面图"]');
        return im ? im.src : '';
    }""")

    if old_src:
        removed = page.evaluate("""() => {
            const b = document.querySelector('button[title="删除"]');
            if (!b) return false;
            b.click();
            return true;
        }""")
        if not removed:
            raise ZhihuError("已有封面但找不到「删除」按钮，无法替换。请手动删掉旧封面。")
        deadline = time.time() + 15
        while time.time() < deadline:
            if not page.evaluate("() => !!document.querySelector('img[alt=\"封面图\"]')"):
                break
            page.wait_for_timeout(400)
        else:
            raise ZhihuError("点「删除」后旧封面 15 秒仍未消失。")

    box = page.locator("input.UploadPicture-input")
    if box.count() == 0:
        shot = _fail_shot(page, "cover-no-input")
        raise ZhihuError(f"没找到封面文件入口。截图：{shot or '无'}")

    # 走真实用户路径：点那块虚线区域，让知乎自己弹出文件选择框。
    # 直接对 file input 调 set_input_files 在"草稿原本没有封面"时不可靠：
    # 此时 input 还处于未初始化状态，React 上传组件的 onChange 没挂上，
    # change 事件派发了也不会上传。有旧封面时能成，是因为前面点了「删除」，
    # 面板被真正激活过一次——所以这个坑只在"第一次设封面"时出现。
    chooser = None
    try:
        with page.expect_file_chooser(timeout=15000) as fc_info:
            box.first.evaluate(
                """el => {
                    const area = el.closest('.UploadPicture') || el.parentElement || el;
                    area.click();
                }"""
            )
        chooser = fc_info.value
    except Exception:  # noqa: BLE001
        chooser = None

    if chooser is not None:
        chooser.set_files(str(path))
    else:
        # 兜底：个别版本不弹选择框，退回直接塞 input
        box.first.set_input_files(str(path), timeout=15000)

    # 判据：出现 `img[alt="封面图"]` 即成功。因为旧封面在上一步已经删干净了，
    # 这时出现缩略图只可能是本次上传的结果；不能再要求 src 变化——知乎图床对
    # 同一张图会去重返回同一个 URL，比对 src 会把"重复上传同一张"误判成失败。
    deadline = time.time() + 60
    while time.time() < deadline:
        src = page.evaluate("""() => {
            const im = document.querySelector('img[alt="封面图"]');
            return im ? im.src : '';
        }""")
        if src:
            page.wait_for_timeout(1200)
            return "封面已替换" if old_src else "封面已设置"
        page.wait_for_timeout(1000)
    shot = _fail_shot(page, "cover-timeout")
    raise ZhihuError(f"封面等 60 秒没换成新图。截图：{shot or '无'}")


def open_settings(page: Any) -> None:
    """展开发布设置。已经是展开状态就什么都不做。

    判据必须是「可见」，不能是「DOM 里有没有这段文字」：知乎把发布设置面板的
    节点常驻在页面上、只用 CSS 收起。重开一份已保存的草稿时，`添加文章封面`
    这几个字一直躺在 DOM 里，按 count() 判会认为面板早就开着，于是从头到尾
    没点过「发布设置」，set_cover 拿着一堆隐藏节点上传，等满 60 秒报
    "封面没换成"。新建草稿时面板默认展开，所以只有"重开草稿"这一路会踩到。
    """
    hint = page.get_by_text("添加文章封面", exact=True)
    if hint.count() and hint.first.is_visible():
        return
    # 底部那条操作栏是 React 后渲染的，open_draft 刚回来时还不一定在。
    # 页面上同时有个常驻 DIV 也写着"发布设置"（面板本体藏在里面），点它无效，
    # 必须点那个真正的 BUTTON；而且浮层常把按钮盖住，用 JS 触发 click 最稳。
    try:
        page.wait_for_selector("button:has-text('发布设置')", timeout=15000)
    except Exception:  # noqa: BLE001 - 兜底继续往下点
        pass
    page.evaluate("""() => {
        const bs = Array.from(document.querySelectorAll('button'))
            .filter(b => (b.textContent || '').trim() === '发布设置');
        const b = bs[bs.length - 1];
        if (b) b.click();
    }""")
    # 不能用 wait_for_selector("text=添加文章封面", state="visible") 收口：
    # 这个文本命中的是一个零尺寸包裹层，Playwright 永远判它不可见，会白等超时。
    page.wait_for_timeout(1500)


def require_question_entry(page: Any) -> None:
    """确认「投稿至问题」这一项真的在，不在就把原因说清楚。

    实测：一篇**没有标题、也没有正文**的空文章，发布设置里照样有「添加文章封面」
    「创作声明」「文章话题」，唯独没有投稿问题——知乎认为空文章没什么可投的。
    这时候直接去点 combobox 会干等 30 秒，抛出来是一句
    `Locator.click: Timeout 30000ms exceeded`，看的人完全不知道哪里错了。
    所以先查一眼，早失败、说人话。
    """
    if page.locator("button[role='combobox']").count() and \
            page.get_by_text("投稿至问题", exact=True).count():
        return
    # 已发布文章的编辑页给的是同一套面板（封面 / 声明 / 话题 / 来源 / 送礼物），
    # 唯独没有「投稿至问题」——发布之后再投稿，知乎本来就不允许。
    # 这一条必须先查：创作声明自己也是个 combobox，光数 combobox 会被它蒙过去
    if not page.get_by_text("投稿至问题", exact=True).count():
        if page.get_by_text("更新", exact=True).count():
            raise ZhihuError("这是已发布文章的编辑页，知乎不允许发布之后再投稿问题，"
                             "只能改正文和设置。要投稿得新建一篇草稿再发")
        raise ZhihuError("发布设置里没有「投稿至问题」这一项——页面可能还没加载完，"
                         "或者知乎改版了，稍后重试一次")
    title_len = 0
    box = page.locator("textarea[placeholder*='标题'], input[placeholder*='标题']").first
    try:
        if box.count():
            title_len = len((box.input_value() or "").strip())
    except Exception:  # noqa: BLE001 - 读不到标题不影响判断方向
        title_len = 0
    chars = body_text_length(page)
    if chars:
        # 空稿的正文容器里还留着「请输入正文」这句 placeholder，innerText 不是 0，
        # 光看长度会把空文章判成"有正文"
        try:
            raw = page.eval_on_selector(settings.sel_body,
                                        "el => (el.innerText || '').trim()")
        except Exception:  # noqa: BLE001
            raw = ""
        if not raw or raw == "请输入正文":
            chars = 0
    missing = []
    if not title_len:
        missing.append("标题")
    if chars < 1:
        missing.append("正文")
    if not missing:
        # 标题正文都有还没有入口，是另一种异常（页面没加载完 / 知乎又改版），
        # 别硬说成空文章
        raise ZhihuError("发布设置里没有「投稿至问题」这一项，但文章标题和正文都在"
                         "——多半是面板没展开完或知乎改版了，稍后重试一次")
    raise ZhihuError(f"这篇文章还没有{'和'.join(missing)}，知乎在这种情况下不会给出"
                     "「投稿至问题」入口。先把标题和正文填进去、存成草稿，再投保稿")


_JS_QUESTION_ROWS = """() => {
  const btns = Array.from(document.querySelectorAll('button'))
      .filter(b => (b.innerText || '').trim() === '选择');
  return btns.map((b, i) => {
    let row = b;
    for (let k = 0; k < 4 && row.parentElement; k++) row = row.parentElement;
    const text = (row.innerText || '').trim();
    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
    const m = text.match(/(\\d+)\\s*回答\\s*·\\s*(\\d+)\\s*关注/);
    // 描述摘要：把标题行和"选择"去掉，剩下原样留着。
    // 不做精细切分——知乎这里还夹着点赞/评论计数（"0 共 47"这种），按行过滤
    // 很容易把真正的描述一起切掉；整段留给读的人判断更可靠。
    const rest = lines.slice(1).filter(s => s !== '选择').join(' ').trim();
    // 问题链接：拿去开原帖看已有回答，判断这问题是不是已经被别人答完了
    let url = '';
    const a = row.querySelector('a[href*="/question/"]');
    if (a) url = a.href.split('?')[0];
    if (!url) {
      const any = Array.from(row.querySelectorAll('a[href]'))
          .find(x => /\\/question\\/\\d+/.test(x.href));
      if (any) url = any.href.split('?')[0];
    }
    return {
      i,
      title: (lines[0] || '').slice(0, 120),
      excerpt: rest.slice(0, 300),
      url,
      answers: m ? parseInt(m[1], 10) : 0,
      followers: m ? parseInt(m[2], 10) : 0,
    };
  });
}"""


def _bigrams(text: str) -> set[str]:
    clean = "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


# 核心实体词：文章讲的那个"东西"。它比泛症状词更硬——真正对口的问题里必然出现它，
# 而"占用""文件""电脑"这种词到处都是，用它筛等于没筛（实测 76 条候选里含
# "文件"的 19 条、"电脑"的 17 条，全是噪声）。
_CORE_ENTITIES = ("回收站", "系统盘", "C盘", "c盘", "磁盘", "硬盘", "桌面", "文件夹")

# 细分症状，只用于给候选打标签、让人一眼分辨"是哪一类问题"，不参与算分
_SYMPTOM_TAGS = (
    ("清空不了", ("无法清空", "清不空", "清空不了", "清不了", "清空失败", "不能清空")),
    ("清空慢", ("清空", "特别慢", "很慢", "太慢")),
    ("占空间", ("占空间", "占容量", "占硬盘", "占内存", "释放", "占据")),
    ("误删找回", ("找回", "恢复", "误删")),
    ("删不掉", ("删不掉", "无法删除", "删不了", "删除失败")),
)


def _core_words(hint: str) -> list[str]:
    """从文章标题/话题里挑出最具体的那个实体词。取最长的，回收站优先于 C盘。"""
    hits = [w for w in _CORE_ENTITIES if w in hint]
    return sorted(hits, key=len, reverse=True)


# 判"文章/提示语处在哪一层"。命中两个以上说明作者已经走到了常规手段之外。
_LEVEL_L3_WORDS = (
    "安全模式", "命令行", "命令提示符", "cmd", "pe系统", "pe工具", "pe下",
    "拒绝访问", "重启后又", "重启复原", "删了又回来", "删不掉", "无法删除",
    "防护软件", "拦截", "被占用", "占用中", "碎片", "权限不足", "顽固",
)

# L3-L4 层用来筛候选的症状词。这里**故意不含对象名**（回收站/C盘）：
# 走到这一步的人往往已经不知道问题出在哪个对象上了，只会说"这个文件删不掉"。
_SYMPTOM_FILTER = (
    "删不掉", "删不了", "无法删除", "删除失败", "不能删除", "无法移入",
    "清不掉", "清空不了", "无法清空", "清不了",
    "拒绝访问", "权限", "安全模式", "命令行", "cmd", "顽固", "占用",
)


# 候选池能查多大：宁可慢，也要把池子看全——不在眼前的那条，等于不存在。
# 知乎投稿搜索一页 20 条、两页 40 条上下，这里直接放到 40，
# 等于"只要搜索给得出，就一条不落地查完"。每条 2 个请求、间隔 0.4 秒，
# 最坏一整轮约 80 个请求、70 秒，还在风控容忍范围内。
PROBE_LIMIT = 40
DESC_LIMIT = 40


def _symptom_hits(title: str) -> int:
    """标题里命中了几个症状词。L3 层用它做次级排序。

    同为 1.0 分时，"C盘 文件夹里删不掉的顽固文件"（命中 2）比"有个文件怎么都
    删不掉"（命中 1）更贴题；只按回答数升序会把这层信息浪费掉。
    """
    return sum(1 for w in _SYMPTOM_FILTER if w in title)


def _date_ord(created: str) -> int:
    """把 "2025-04-19" 压成 20250419，取不到日期的返回 0（排到最后）。"""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", (created or "").strip())
    if not m:
        return 0
    return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))


def _sort_by_recency(cands: list[dict]) -> None:
    """按提问日期从近到远重排，取不到日期的沉底。

    这一步必须放在体检之后——`created` 是第二遍请求才拿到的，建候选时还是空的。
    日期是这里最强的信号：2016 年提问的人早就不在知乎上等答案了，而他那条
    1 答 8 关注的老帖会因为 value 高，长期压住 2025 年的新帖。实测 33 条里
    唯一 2025 年的提问排第 6，前面压着 4 条 2016~2021 年的。
    同一天（几乎不存在）才回落到症状命中数和 value。
    """
    cands.sort(key=lambda c: (-_date_ord(c.get("created")),
                              -_symptom_hits(c["title"]),
                              -float(c.get("value") or 0),
                              c["answers"]))
    for i, c in enumerate(cands):
        c["index"] = i


def article_level(text: str) -> str:
    """L3-L4 = 常规手段已经失效（安全模式/命令行/PE 都试过），L1-L2 = 普通排障。

    实测依据：一篇讲「回收站 33 万碎片、命令行都被安全软件拦住」的稿子，
    用「回收站」这类对象词去搜，捞回来的全是"手机相册回收站怎么恢复"；
    换成「删不掉 / 安全模式也不行」这类症状词，才搜到真正卡住的人。
    反过来，普通排障文章的读者一定会说出对象名，用症状词反而搜不到他。
    """
    t = (text or "").lower()
    hits = sum(1 for w in _LEVEL_L3_WORDS if w.lower() in t)
    return "L3-L4" if hits >= 2 else "L1-L2"


def _symptom_tags(title: str) -> list[str]:
    return [name for name, words in _SYMPTOM_TAGS if any(w in title for w in words)]


def _question_value(row: dict) -> float:
    """价值分（0~1.8）：只在"已确认相关"的候选之间比谁更值得占这个位置。

    只由两件事决定，不含任何文字匹配项——相关性是上一阶段的二值判断，
    在这里再算一遍只会让泛词偏多的候选白捡分（1.1.0 就这么把 C盘泛问排到第一）：
      关注数 0~0.9：有多少人在等答案。每翻 10 倍加 0.3，1 万关注满分。
      回答数 0~0.9：已经有多少人答过。0 答满分，50 答以上归零——楼层太深没人看。
    """
    import math

    answers = row.get("answers", 0) or 0
    followers = row.get("followers", 0) or 0
    competition = 0.9 * max(0.0, 1 - answers / 50.0)
    traffic = 0.9 * min(1.0, math.log10(max(followers, 1)) / 4.0)
    return round(competition + traffic, 1)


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


def _build_candidates(rows, hint: str, level: str = "L1-L2") -> list[dict]:
    """把搜到的原始行变成候选列表：硬筛 → 打标签 → 算价值分 → 排序。

    分两步走，因为这是两件不同的事：
      1. 相关性是"留不留"：见下面按层级分的两种筛法，只要命中，就留下来，
         一条不截断——1.1.0 用总分截断，把真正对口、排在第七第八的问题
         直接扔了，这才是错投的根源。
      2. 价值分是"谁更值"：只由关注数、回答数决定，在留下来的里面比高低。
    相关性本身（这篇文章到底答不答得了这个问题）工具判断不了，交给读标题的人。

    筛选口径按文章层级切换，这是实测出来的：
      L1-L2：提问者会明确说出对象名（"回收站""C盘"），用实体词硬筛最准。
      L3-L4：常规手段全失效的人，往往已经不知道问题出在哪个对象上了——
             实测一条《C盘 windows 文件夹里删不掉的顽固文件》通篇没写
             "回收站"，可它就是最对口的那条。拿实体词筛他们，等于把最该
             找的人筛掉，所以改按症状词筛。
    """
    rows = list(rows)

    if level == "L3-L4":
        hit = [r for r in rows if any(w in r.get("title", "")
                                      for w in _SYMPTOM_FILTER)]
        # L3 的候选本来就稀少，有一两条就用，不强求凑够数
        pool = hit or rows
    else:
        core = _core_words(hint)
        if core:
            key = core[0]
            strict = [r for r in rows if key in r.get("title", "")]
            # 太窄会漏（比如文章既讲回收站又讲C盘），放宽到任一实体词
            pool = strict if len(strict) >= 8 else [
                r for r in rows if any(w in r.get("title", "") for w in core)]
            pool = pool or rows
        else:
            pool = rows

    out = []
    for r in pool:
        out.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "answers": r.get("answers", 0),
            "followers": r.get("followers", 0),
            "tags": _symptom_tags(r.get("title", "")),
            # topics / desc / created 要等体检第二遍才填得上，先占位成空值，
            # 免得第一遍就被答完排除的条目在返回里是 null，下游还得判两种空
            "topics": [],
            "_value": _question_value(r),
        })
    out.sort(key=lambda c: (-c["_value"], c["answers"]))
    if level == "L3-L4":
        # L3 层同分很常见（都是一两个回答），这时"症状贴得多紧"比"谁答得少"更有用
        out.sort(key=lambda c: (-c["_value"], -_symptom_hits(c["title"]),
                                c["answers"]))
    for i, c in enumerate(out):
        c["index"] = i
        c["value"] = c.pop("_value")
    return out


# 只读接口用到的字段。少要一个字段就少一份被风控盯上的概率
_ANSWER_INCLUDE = ("data[*].content,data[*].voteup_count,data[*].comment_count,"
                   "data[*].author.name,data[*].thanks_count,data[*].is_collapsed")


def question_id_of(url: str) -> str:
    m = re.search(r"/question/(\d+)", url or "")
    return m.group(1) if m else ""


def _html_text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


# 意图方向：同一个"回收站"话题下有两拨完全相反的人——想把东西删干净的，
# 和想把误删的东西找回来的。文章教删除，投到"求恢复"的问题上就是答非所问。
# 这三个词表只做计数比较，不做硬判断，判断结果和原文都摆出来让人复核。
_RECOVER_WORDS = ("找回", "恢复", "还原", "误删", "不见了", "找不到", "丢失",
                  "怎么救", "救回", "支个招", "被删除了", "没被删除", "还能找",
                  "复原", "找回来")
_CLEAN_WORDS = ("彻底删除", "删干净", "清理", "清空", "清干净", "释放", "占空间",
                "占满", "腾出", "腾空", "磁盘空间", "空间不足", "碎片")


def _intent_of(text: str) -> str:
    """判一段话是"想删干净"还是"想找回来"。词数打平就返回 unknown。"""
    r = sum(1 for w in _RECOVER_WORDS if w in text)
    c = sum(1 for w in _CLEAN_WORDS if w in text)
    if r > c:
        return "recover"
    if c > r:
        return "clean"
    return "unknown"


_QUESTION_CREATED_RE = re.compile(r'dateCreated"\s+content="(\d{4}-\d{2}-\d{2})')


def _question_created(html: str) -> str:
    """问题发布日（YYYY-MM-DD），取 HTML 里的 dateCreated meta。

    这个日期决定"还值不值得投"：实测一条 2017-04-18 的问题，9 年过去只有
    2 个回答、5 个关注——确实没人答，可提问者多半早就不上知乎了，写进去也
    拿不到他的赞同。新问题才有"他还在等答案"这回事。
    """
    m = _QUESTION_CREATED_RE.search(html)
    return m.group(1) if m else ""


def _question_topics(html: str) -> list[str]:
    """从问题页 HTML 里抠出这个问题自带的话题标签。

    这是挂文章话题最靠谱的依据——比从正文词频猜准得多。实测同一篇讲「回收站
    碎片删不掉」的稿子：正文词频出来的候选是「条目」「文件」「目录」「判断」，
    全是碎词；而它要投的那个问题自带的话题是「Microsoft Windows」「电脑知识」
    「桌面文件删不掉」——一眼就知道该挂什么。
    HTML 里有两处，优先用 data-zop-question 那个属性（一串 HTML 转义过的 JSON），
    取不到再退回服务端渲染的 topics 数组。
    """
    names: list[str] = []
    m = re.search(r'data-zop-question="([^"]+)"', html)
    if m:
        try:
            blob = json.loads(html_lib.unescape(m.group(1)))
            for t in blob.get("topics") or []:
                name = (t.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        except Exception:  # noqa: BLE001 - 抽不到就走下面的退路
            pass
    if not names:
        m = re.search(r'"topics"\s*:\s*(\[.*?\])\s*,\s*"(?:excerpt|detail|answer)', html)
        if m:
            try:
                for t in json.loads(m.group(1)):
                    name = (t.get("name") or "").strip()
                    if name and name not in names:
                        names.append(name)
            except Exception:  # noqa: BLE001
                pass
    return names[:10]


def fetch_question_desc(page: Any, url: str) -> dict:
    """从问题页 HTML 里抠出问题描述。

    详情接口 /api/v4/questions/{id} 要签名，直接请求会 403；但问题页 HTML 的
    初始数据里带着完整 detail，正则就能取。这段描述是判意图的唯一可靠依据——
    标题常常只有一句现象（"清空到一半点了取消"），看不出他是想留还是想删。

    顺带把话题标签和提问日期一起带回来：同一份 HTML，不多花一个请求。
    """
    qid = question_id_of(url)
    if not qid:
        return {"desc": "", "error": "URL 里没有 question id", "topics": [],
                "created": ""}
    try:
        resp = page.request.get(f"https://www.zhihu.com/question/{qid}",
                                timeout=20000)
    except Exception as exc:  # noqa: BLE001
        return {"desc": "", "error": f"请求失败：{exc}", "topics": [],
                "created": ""}
    if resp.status != 200:
        return {"desc": "", "error": f"HTTP {resp.status}", "topics": [],
                "created": ""}

    html = resp.text()
    created = _question_created(html)
    topics = _question_topics(html)
    m = re.search(r'"detail"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
    if not m:
        return {"desc": "", "error": "HTML 里没有 detail 字段",
                "topics": topics, "created": created}
    try:
        raw = json.loads('"' + m.group(1) + '"')
    except Exception:  # noqa: BLE001  转义不标准时退回原文
        raw = m.group(1)
    return {"desc": _html_text(raw)[:400], "error": "", "topics": topics,
            "created": created}


def inspect_question(page: Any, url: str, limit: int = 3,
                     title: str = "", with_desc: bool = True) -> dict:
    """不开页面，用登录 cookie 直接读接口：这问题是不是已经被人答完了？

    投稿列表只给标题和计数，回答正文拿不到。而"值不值得投"恰恰取决于已有的
    回答写到了哪一步：一张图一句话的高赞答案，投进去还能有个位置；已经有人
    手把手写完整流程的，再写一遍没人看，提问者也早就不来了。

    只读，不碰任何写接口。返回 verdict 三档 + Top 回答的摘要，判断依据摆在明面上：
      no_answers       没人答过，投进去就是第一个答案
      weak_answers     有回答，但最高赞很低，问题没解决
      likely_answered  最高赞 50 以上、或 10 赞以上且正文够长，大概率已解决

    with_desc=False 时只打回答接口（1 个请求），跳过问题页 HTML。批量体检时
    先用这个跑全量，再给通过的回答补描述——池子要大，请求数要省。
    """
    qid = question_id_of(url)
    if not qid:
        return {"verdict": "unknown", "note": "URL 里没有 question id",
                "top": [], "desc": "", "created": "", "topics": [],
                "intent": "unknown", "desc_error": "无链接"}

    try:
        resp = page.request.get(
            f"https://www.zhihu.com/api/v4/questions/{qid}/answers",
            params={"include": _ANSWER_INCLUDE, "limit": limit,
                    "offset": 0, "sort_by": "voteups"},
            timeout=15000,
        )
    except Exception as exc:  # noqa: BLE001  接口异常不能挡住投稿
        return {"verdict": "unknown", "note": f"读接口失败：{exc}", "top": [],
                "desc": "", "created": "", "topics": [], "intent": "unknown",
                "desc_error": "读接口失败"}

    if resp.status != 200:
        return {"verdict": "unknown", "note": f"读接口返回 {resp.status}",
                "top": [], "desc": "", "created": "", "topics": [],
                "intent": "unknown", "desc_error": f"HTTP {resp.status}"}

    try:
        data = (resp.json() or {}).get("data") or []
    except Exception:  # noqa: BLE001
        return {"verdict": "unknown", "note": "接口返回不是 JSON", "top": [],
                "desc": "", "created": "", "topics": [], "intent": "unknown",
                "desc_error": "非 JSON"}

    top = []
    for a in data:
        body = _html_text(a.get("content", ""))
        top.append({
            "author": (a.get("author") or {}).get("name", ""),
            "votes": a.get("voteup_count", 0) or 0,
            "comments": a.get("comment_count", 0) or 0,
            "chars": len(body),
            "collapsed": bool(a.get("is_collapsed")),
            "excerpt": body[:160],
        })

    live = [t for t in top if not t["collapsed"]]
    if not live:
        verdict, note = "no_answers", "没有可用的回答，投进去就是第一个答案"
    else:
        best = max(live, key=lambda t: t["votes"])
        byline = f"最高赞 {best['votes']}（{best['author'] or '匿名'}）：{best['excerpt'][:70]}"
        # 字数不是可靠信号：一条 9 赞、一百来字、直接给出文件夹路径的回答，
        # 价值远高于三千字科普。所以赞数是主判据，字数只救"低赞但内容厚"的。
        if best["votes"] >= 10 or (best["votes"] >= 3 and best["chars"] >= 150):
            verdict = "likely_answered"
            note = f"已经有人答完，再投很难被看到。{byline}"
        else:
            verdict = "weak_answers"
            note = f"现有回答没解决问题。{byline}"

    time.sleep(0.4)  # 连续打接口容易被风控，逐条之间留一点间隔

    if not with_desc:
        return {"verdict": verdict, "note": note, "top": top,
                "desc": "", "desc_error": "跳过了（批量第一遍）",
                "created": "", "topics": [], "intent": "unknown"}

    # 顺手把问题描述也拿下来：标题看不出他想删还是想找回，描述里写着。
    desc_info = fetch_question_desc(page, url)
    desc = desc_info.get("desc", "")
    intent = _intent_of(desc + " " + title)

    return {"verdict": verdict, "note": note, "top": top,
            "desc": desc, "desc_error": desc_info.get("error", ""),
            "created": desc_info.get("created", ""),
            "topics": desc_info.get("topics", []),
            "intent": intent}


def probe_descriptions(page: Any, items: list[dict],
                       limit: int = 20) -> None:
    """给已经过了一遍 verdict 的候选补描述 / 日期 / 意图。

    单独拆出来是因为请求数：全量判 verdict 每条 1 个请求，补描述再加 1 个。
    候选多的时候（实测 33 条）不能两条都跑满 66 次，那样既慢又容易触发风控。
    这里只给"还没被排除"的前 limit 条补——已经答完的不必再判方向。
    """
    alive = [c for c in items if c.get("verdict") != "likely_answered"]
    for c in alive[:limit]:
        if not c.get("url"):
            continue
        info = fetch_question_desc(page, c["url"])
        c["desc"] = info.get("desc", "")
        c["created"] = info.get("created", "")
        c["desc_error"] = info.get("error", "")
        c["topics"] = info.get("topics", [])
        c["intent"] = _intent_of(c["desc"] + " " + c.get("title", ""))
        time.sleep(0.4)


def set_question(
    page: Any,
    keyword: str,
    hint: str = "",
    related: list[int] | None = None,
    level: str = "auto",
) -> dict:
    """搜问题 → 列出候选 → 在"调用方认定相关"的那几条里挑一条投。

    keyword 用「；」或「|」分隔多组词（「回收站 删不掉；C盘 占用」），逐组搜索、
    合并去重，单组词太窄容易漏。

    level 决定用哪套筛法，默认 auto 按 hint 里的措辞判断（命中"安全模式/命令行/
    碎片/拒绝访问"等两个以上算 L3-L4）。调用方更清楚自己这篇有多深，可以直接
    传 "L3-L4" 或 "L1-L2" 覆盖。

    hint 一般是文章标题 + 话题。L1-L2 时用来挑核心实体词（回收站 / C盘）做硬筛；
    L3-L4 时不看实体词，改按症状词（删不掉 / 拒绝访问 / 安全模式）筛。

    流程两步：
      1. 只传 keyword + hint，不传 related → 工具按分数取前 8 条，逐条读原帖的
         现有回答，返回带 verdict 的完整候选清单，**一条都不投**。
      2. 看过清单（每条都标了有没有被答完），把"能回答且没被答完"的下标放进
         related 再调一次 → 工具在它们中间排除已答完的，取 value 最高的投。

    为什么第 1 步要查 8 条而不是 1 条：排第一的往往已经被人答完了，答案常常
    藏在第二第三名。只查一条等于把真正该投的位置漏掉。

    **不传 related 一律不投。** 相关性没人能替调用方判断。

    返回 {"picked": 标题, "candidates": [{index, title, answers, followers,
    value, tags, verdict, verdict_note, top_answers}, ...], "checked": [...]}。
    """
    import re

    queries = [q.strip() for q in re.split(r"[;；|]", keyword) if q.strip()]
    open_settings(page)
    require_question_entry(page)
    combo = page.locator("button[role='combobox']").first
    combo.click(force=True, timeout=8000)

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

    lv = article_level(hint or keyword) if level == "auto" else level
    cands = _build_candidates(merged.values(), hint or keyword, lv)
    art_intent = _intent_of(hint or keyword)

    def _probe(items: list[dict]) -> int:
        """逐条读原帖，把判定写回候选本身，返回实际查了多少条。

        两件事缺一不可：
          - 回答写到哪一步（verdict）：已有人答完的，投进去没人看
          - 他想删还是想找回（intent）：标题看不出来，描述里写着。文章教删除，
            投到求恢复的问题上，写得再好也是答非所问

        分两遍打，为了在"查得全"和"别触发风控"之间取平衡：
          第一遍：每条 1 个请求（回答接口），把候选全过一遍 verdict
          第二遍：只给没被排除的补描述/日期（每条 +1 请求），判方向
        实测 33 条候选：第一遍约 25 秒，第二遍视存活数 10~20 秒。
        """
        batch = items[:PROBE_LIMIT]
        for c in batch:
            if c.get("url"):
                info = inspect_question(page, c["url"], title=c.get("title", ""),
                                        with_desc=False)
            else:
                info = {"verdict": "unknown", "note": "候选里没有拿到问题链接",
                        "top": []}
            c["verdict"] = info["verdict"]
            c["verdict_note"] = info["note"]
            c["top_answers"] = info["top"][:2]
            c["desc"] = ""
            c["created"] = ""
            c["desc_error"] = info.get("desc_error", "")
            c["intent"] = "unknown"
            c["reverse"] = False

        probe_descriptions(page, batch, limit=DESC_LIMIT)

        for c in batch:
            c["reverse"] = bool(
                art_intent in ("clean", "recover")
                and c.get("intent") in ("clean", "recover")
                and c["intent"] != art_intent)
        return len(batch)

    def _rows(items) -> list[dict]:
        return [{k: c.get(k) for k in ("index", "title", "url", "answers",
                                       "followers", "value", "tags", "verdict",
                                       "verdict_note", "intent", "reverse",
                                       "created", "desc", "topics")}
                for c in items]

    # 没指定 related：把候选池整个查一遍，再交给人定。
    # 只查前几条不够——池子越大，真正对口的那条越可能排在中间（实测 33 条时
    # 最对口的一条在第 15）。宁可慢一点，也要把池子看全，否则它不在你眼前，
    # 你根本不知道该投给谁。
    if not related:
        page.keyboard.press("Escape")
        n = _probe(cands)
        # 日期只有体检第二遍才拿得到，排完再出表：越近的越靠前
        _sort_by_recency(cands)
        return {"picked": "", "candidates": _rows(cands), "count": len(cands),
                "probed": n, "article_intent": art_intent,
                "level": lv,
                "need": ("上面每条都带了 verdict（有没有被答完）、intent（他想删还是"
                         "想找回）和 created（提问日期，越新的越靠前）。reverse=true "
                         "的是方向和你相反，别投。挑好后把下标放进 related 再调一次；"
                         "不传 related 不会投稿")}

    pool = [cands[i] for i in related if 0 <= i < len(cands)]
    if not pool:
        page.keyboard.press("Escape")
        return {"picked": "", "candidates": _rows(cands),
                "reason": f"related={related} 没有一条落在 0~{len(cands) - 1} 范围内"}

    _probe(pool)
    _sort_by_recency(cands)
    checked = pool
    full = _rows(cands)

    usable = [c for c in checked
              if c["verdict"] != "likely_answered" and not c.get("reverse")]
    if not usable:
        page.keyboard.press("Escape")
        reasons = []
        if any(c["verdict"] == "likely_answered" for c in checked):
            reasons.append("已经有人答完")
        if any(c.get("reverse") for c in checked):
            reasons.append("方向相反（他要的是找回文件，你教的是彻底删除）")
        return {"picked": "", "candidates": full, "checked": checked,
                "reason": ("指认的这几个问题都投不了：" + "；".join(reasons)
                           + "。换一批候选，或者干脆不投")}
    best = max(usable, key=lambda c: c["value"])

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
        return {"picked": "", "candidates": full,
                "reason": f"选中「{best['title']}」但列表里没找到它的「选择」按钮"}
    page.wait_for_timeout(800)
    confirm = page.get_by_role("button", name="确定", exact=True)
    if confirm.count():
        confirm.last.click(force=True)
        page.wait_for_timeout(1500)
    return {"picked": best["title"], "value": best["value"],
            "answers": best["answers"], "followers": best["followers"],
            "verdict": best["verdict"], "verdict_note": best["verdict_note"],
            "topics": best.get("topics") or [],
            "candidates": full, "checked": checked}


DECLARATION_ALIASES = {
    # 知乎实际有 6 个选项，"完全不选"是第 7 种状态（见下），不是选项
    "ai": "包含 AI 辅助创作",
    "ai-assisted": "包含 AI 辅助创作",
    "spoiler": "包含剧透",
    "medical": "包含医疗建议",
    "fiction": "虚构创作",
    "finance": "包含理财内容",
    "none": "无声明",
}
# 第 7 种状态：完全不碰这一栏。传空 / keep / unset 都走这里，
# 注意它和"无声明"不同——"无声明"是主动选中一个选项，
# "完全不选"是停留在知乎的初始空状态，两者在页面上长得不一样。
DECLARATION_KEEP = {"", "keep", "unset", "skip"}


def set_declaration(page: Any, option: str = "包含 AI 辅助创作") -> str:
    """选创作声明。知乎一共 7 种状态：

    6 个可选项（语义别名 → 知乎文案）：
      - "ai"      → 包含 AI 辅助创作 作者对内容负责（内容有 AI 参与时用，
                    这项全称已含"作者对内容负责"，责任归属不用另说）
      - "spoiler" → 包含剧透
      - "medical" → 包含医疗建议
      - "fiction" → 虚构创作
      - "finance" → 包含理财内容
      - "none"    → 无声明（主动选中"无声明"这一项）
    第 7 种：完全不选。传 ""/None/"keep"，工具不碰这一栏，返回当前状态。
    纯自己写的内容用"完全不选"或"无声明"都行，**但不要挂 AI 声明**。
    """
    open_settings(page)
    combo = page.locator("button[role='combobox']").nth(1)
    key = (option or "").strip().lower()
    if key in DECLARATION_KEEP:
        return combo.inner_text().strip()

    target = DECLARATION_ALIASES.get(key, option)
    combo.click()
    page.wait_for_timeout(800)
    item = page.locator(f"button[role='option']:has-text('{target}')")
    if item.count() == 0:
        options = page.locator("button[role='option']").all_inner_texts()
        page.keyboard.press("Escape")
        raise ZhihuError(f"没有「{target}」这个声明，可选：{'、'.join(options)}")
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


def column_status(page: Any) -> dict:
    """「专栏收录」的当前状态——**只读，不代为设置**。

    这一项**不是每个人、每篇稿子都有**：账号没自建过专栏时，知乎干脆不渲染
    这一整行（面板从「文章话题」直接跳到「定时发布」）。自己建过专栏之后才会
    出现，并且给两个 radio：
        #PublishPanel-columnLabel-1  发布到专栏
        #PublishPanel-columnLabel-0  不发布到专栏（＝发到个人主页的「文章」栏目下）
    「将发布到个人主页的「文章」栏目下」是第二个 radio 的说明文字，不是第三个选项。

    为什么不封装设置：这条决定文章最终挂在哪个专栏下，是作者的运营决策，
    跟正文无关；而且选「发布到专栏」之后可能还要指定是哪一个专栏，越界了。
    工具只负责在体检里把当前状态摊开——否则人点了发布，不知道文章会去哪儿。
    """
    try:
        return page.evaluate("""() => {
            const panel = document.querySelector('div[class*="css-13mrzb0"]');
            const rows = panel ? [...panel.children] : [...document.querySelectorAll('div')];
            const row = rows.find(c => {
                const t = (c.innerText || '').replace(/\\s+/g, ' ').trim();
                return t.startsWith('专栏收录') && t.length < 80;
            });
            if (!row) return {present: false, current: '', selected: ''};
            const on = document.querySelector('#PublishPanel-columnLabel-1');
            const off = document.querySelector('#PublishPanel-columnLabel-0');
            let selected = '';
            if (on && on.checked) selected = 'on';
            else if (off && off.checked) selected = 'off';
            // 选了「发布到专栏」之后，这一行会多出作者自建专栏的名字
            // （实测：`专栏收录 发布到专栏 不发布到专栏 AI日常自动化解决方案`）
            const fixed = ['专栏收录', '发布到专栏', '不发布到专栏'];
            const own = (row.innerText || '').split('\\n').map(s => s.trim())
                .filter(t => t && !fixed.includes(t) && !t.startsWith('将发布到'));
            const names = {on: '发布到专栏', off: '不发布到专栏'};
            return {present: true, selected,
                    current: names[selected] || '未选择',
                    columns: own,
                    hint: (row.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 80)};
        }""") or {}
    except Exception:  # noqa: BLE001
        return {}


def sensitive_switches(page: Any) -> dict:
    """「定时发布 / 送礼物」的当前状态——**只读，永不代为设置**。

    两者的性质并不相同，分开说：
    - 定时发布是红线：等于把「什么时候发出去」交给平台在无人值守时执行，
      比让工具点一下发布更彻底地绕过「最后一步由人来按」。永不设置，只读。
    - 送礼物是收益开关，不是支出：开启后是**读者**可以给作者送礼物，
      作者是收的一方。它不涉及工具替作者花钱，也不影响内容本身，
      所以这里同样只读、不代为开关——开不开是作者的商业选择，
      而且知乎要求发满一定篇数才开放，工具没必要替人做这个决定。
    """
    try:
        return page.evaluate("""() => {
            const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
            const row = (kw, maxLen) => [...document.querySelectorAll('div')]
                .filter(d => clean(d.innerText).startsWith(kw) && clean(d.innerText).length < maxLen)
                .pop();
            const s = row('定时发布', 30);
            const cb = s && s.querySelector("input[type=checkbox]");
            const g = row('送礼物', 60);
            const radios = g ? [...g.querySelectorAll("input[type=radio]")] : [];
            // 送礼物两个 radio：第 1 个「开启」、第 2 个「关闭」
            return {
                schedule_on: cb ? !!cb.checked : null,
                gift_on: radios.length ? !!radios[0].checked : null,
            };
        }""") or {}
    except Exception:  # noqa: BLE001
        return {}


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
    # 创作声明不做阻塞项：纯自己写的内容本来就该是「无声明」，
    # 把它当阻塞会逼着人给原创内容挂一条 AI 声明，等于误标。
    # 只在确实写过声明时给出、且作为提示而非阻塞。

    data["ready"] = not blockers
    data["blockers"] = blockers
    if data.get("declaration", "") in ("", "未选择", "无声明"):
        data["声明提示"] = "当前为无声明：纯自己写的内容不用选；有 AI 参与再调 set_publish_options(declaration='ai')"

    sw = sensitive_switches(page)
    try:
        slots = topic_slots(page)
    except Exception:  # noqa: BLE001 - 读不到话题栏不影响体检主体
        slots = {}
    if slots.get("names"):
        data["话题"] = f"{len(slots['names'])}/3 " + " / ".join(slots["names"])
    else:
        data.setdefault("提示", []).append(
            "还没有挂话题：话题是别人找到这篇文章的入口。"
            "最准的来源是你要投稿的那个问题的自带话题，在候选表的 topics 字段里。")
    if sw.get("schedule_on"):
        data.setdefault("注意", []).append(
            "定时发布处于开启状态：到点平台会自己发出去，人不在场。本工具不代为设置，请自行确认是否真的要定时。")
    if sw.get("gift_on") is False:
        data.setdefault("提示", []).append(
            "送礼物当前是关闭的：这是读者给作者送礼物的入口，开启只影响你的收益，不影响正文。")

    col = column_status(page)
    if col.get("present"):
        cols = col.get("columns") or []
        if col.get("selected") == "on":
            data["专栏收录"] = "发布到专栏" + (f" · {'、'.join(cols)}" if cols else "")
            data.setdefault("注意", []).append(
                "专栏收录选了「发布到专栏」" + (f"（{'、'.join(cols)}）" if cols else "")
                + "：这篇会进你的专栏，而不是个人主页的「文章」栏目。"
                "工具不代为设置这一项，确认一下是不是真要进专栏。")
        elif col.get("selected") == "off":
            data["专栏收录"] = "不发布到专栏（发到个人主页的「文章」栏目）"
        else:
            data["专栏收录"] = "未选择"
    else:
        data.setdefault("提示", []).append(
            "账号名下没有自建专栏，知乎不显示「专栏收录」这一项，文章会发到个人主页的"
            "「文章」栏目下。想进专栏得先自己去建一个。")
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

            # 知乎话题搜索按关键词匹配，整词太长会一条都不给：问题自带的话题
            # 「桌面文件删不掉」整词搜是空的，搜尾巴三个字「删不掉」第一条就是它。
            # 所以整词搜不到就退到前后短片段，命中即停。
            label = ""
            tried = ""
            for w in _topic_search_variants(topic):
                box.fill(w)
                page.wait_for_timeout(2200)
                label = _pick_topic_candidate(page, topic)
                tried = w
                if label:
                    break

            if not label:
                reason = ("两个字的话题必须完全同名，话题库里没有这个词"
                          if len(topic.strip()) < 3 else "候选列表里没有能对上的话题")
                if tried and tried != topic:
                    reason += f"（整词搜不到，已退到「{tried}」再搜也没对上）"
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


def _topic_search_variants(topic: str) -> list[str]:
    """一个话题该拿哪些词去搜，整词优先，搜不到再往前后退。

    知乎话题搜索是按关键词匹配的，**整词太长反而搜不到**。实测：问题自带的话题
    叫「桌面文件删不掉」，拿整词去搜，话题库一条都不给（note 是"话题库无匹配"）；
    换成尾巴三个字「删不掉」，候选第一条就是「桌面文件删不掉」。
    这不是候选里没这个词，是搜索这一步就没走到它面前。

    短词（4 个字以内）不拆：本来就能搜到，拆了反而引入噪音。
    """
    topic = topic.strip()
    out = [topic]
    # 只拆中文词：英文/混合话题（Microsoft Windows）拆出来就是半截单词，
    # 反而把候选搞脏。
    if len(topic) >= 5 and re.fullmatch(r"[\u4e00-\u9fff（）()]+", topic):
        # 顺序有讲究：中文话题多是「对象 + 状态」，判别性通常落在尾巴上
        # （「桌面文件删不掉」→「删不掉」），所以尾巴优先，头其次；
        # 每个词只多花一次搜索，命中就停。
        for piece in (topic[-3:], topic[:4], topic[-4:], topic[:3]):
            if piece not in out:
                out.append(piece)
    return out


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
            raw: list[str] = []
            used = word
            for w in _topic_search_variants(word):
                box.fill(w)
                page.wait_for_timeout(2200)
                raw = [t.strip() for t in page.locator("button.css-gfrh4c").all_inner_texts()]
                used = w
                if any(t for t in raw):
                    break
            if used != word:
                item["searched_as"] = used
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
                if used != word:
                    item["note"] += f"（整词搜不到，这是按「{used}」搜的结果）"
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
