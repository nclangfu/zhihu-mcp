"""选择器校准：python -m zhihu_mcp.selfcheck

知乎编辑器只要改版，选择器就可能失效。这个脚本不发布任何东西，
只打开编辑器、逐个验证三个关键选择器是否命中，并把截图存到 ~/.zhihu-mcp/errors。
"""

from __future__ import annotations

import sys
import time

from . import browser
from .config import settings


def main() -> int:
    def work(page) -> int:
        browser.open_editor(page)
        checks = [
            ("标题框", settings.sel_title),
            ("正文框", settings.sel_body),
            ("发布按钮", settings.sel_publish),
        ]
        failed = 0
        for name, selector in checks:
            try:
                page.wait_for_selector(selector, timeout=6000)
                print(f"  [OK]   {name}: {selector}")
            except Exception:  # noqa: BLE001
                failed += 1
                print(f"  [FAIL] {name}: {selector}")

        stamp = time.strftime("%H%M%S")
        out = settings.home / f"selfcheck-{stamp}.png"
        page.screenshot(path=str(out))
        print(f"\n截图：{out}")
        if failed:
            print(f"\n有 {failed} 个选择器没命中。改法见 docs/适配指南.md，")
            print("一般只需要更新 src/zhihu_mcp/config.py 里的 sel_* 字符串，或用环境变量覆盖。")
        return failed

    try:
        return 0 if browser.with_page(work) == 0 else 1
    except browser.LoginRequired as exc:
        print(f"[zhihu-mcp] {exc}")
        return 2
    except browser.ZhihuError as exc:
        print(f"[zhihu-mcp] {exc}")
        return 3


if __name__ == "__main__":
    sys.exit(main())