"""一次性登录：python -m zhihu_mcp.login

弹出的浏览器窗口里扫码或短信登录，登录态会存在本机 profile 目录里，
之后所有工具复用这份登录态，不需要再登。
"""

from __future__ import annotations

import sys
import time

from .browser import with_page
from .config import settings

LOGIN_URL = "https://www.zhihu.com/signin"


def _logged_in(page) -> bool:
    cookies = page.context.cookies()
    return any(c.get("name") == "z_c0" and c.get("value") for c in cookies)


def main() -> int:
    if settings.headless:
        print("[zhihu-mcp] 登录必须有人看着，请先 unset ZHIHU_MCP_HEADLESS")
        return 2

    def work(page) -> bool:
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        print("[zhihu-mcp] 浏览器已打开，请在窗口里完成登录（扫码 / 短信都可以）…")
        deadline = time.time() + 300
        while time.time() < deadline:
            if _logged_in(page):
                print(f"[zhihu-mcp] 登录成功，登录态已保存到 {settings.browser_profile}")
                page.wait_for_timeout(1500)
                return True
            page.wait_for_timeout(1500)
        print("[zhihu-mcp] 5 分钟内没检测到登录成功，请重试")
        return False

    return 0 if with_page(work) else 1


if __name__ == "__main__":
    sys.exit(main())