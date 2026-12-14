"""server.py 纯逻辑单测：不启动浏览器、不连知乎。

兼容两种跑法：
  python -m pytest tests/test_server_logic.py
  python tests/test_server_logic.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from zhihu_mcp.server import resolve_check_duplicates, resolve_footer  # noqa: E402


def test_footer_explicit_wins_over_default():
    assert resolve_footer("我自己的署名", True, "默认署名") == "我自己的署名"
    # 即使 auto_footer=False，显式传入也必须生效
    assert resolve_footer("显式", False, "默认") == "显式"


def test_footer_blank_explicit_falls_back_to_default_when_auto():
    assert resolve_footer("   ", True, "默认署名") == "默认署名"
    assert resolve_footer("", True, "默认署名") == "默认署名"


def test_footer_auto_disabled_returns_empty():
    assert resolve_footer("", False, "默认署名") == ""
    assert resolve_footer("   ", False, "默认署名") == ""


def test_footer_empty_default_returns_empty():
    assert resolve_footer("", True, "") == ""
    assert resolve_footer("", True, "   ") == ""


def test_check_duplicates_none_uses_config_default():
    assert resolve_check_duplicates(None, True) is True
    assert resolve_check_duplicates(None, False) is False


def test_check_duplicates_explicit_overrides_default():
    assert resolve_check_duplicates(True, False) is True
    assert resolve_check_duplicates(False, True) is False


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
