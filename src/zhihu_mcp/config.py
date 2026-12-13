"""运行配置。全部通过环境变量覆盖，不写死在代码里。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _home() -> Path:
    return Path(os.environ.get("ZHIHU_MCP_HOME", Path.home() / ".zhihu-mcp")).expanduser()


@dataclass(frozen=True)
class Settings:
    home: Path = field(default_factory=_home)
    headless: bool = False
    channel: str = "chrome"          # 用本机 Chrome，避免额外下载 Chromium
    browser_profile: Path = field(init=False)
    draft_store: Path = field(init=False)
    delete_store: Path = field(init=False)
    preview_dir: Path = field(init=False)
    editor_url: str = "https://zhuanlan.zhihu.com/write"
    draft_list_url: str = "https://www.zhihu.com/creator/manage/creation/draft"
    confirm_ttl_seconds: int = 600   # 删除授权票有效期（十分钟）
    slow_mo_ms: int = 60

    # 选择器集中在这里，知乎改版时只改这一处，不必翻代码
    sel_title: str = "textarea[placeholder*='标题']"
    sel_body: str = "div[contenteditable='true']"
    # 发布按钮：只用来确认"页面已经处于可发布状态"（体检/自检），
    # 代码里没有任何点击它的路径 —— 发布必须由人自己做
    sel_publish: str = "button:has-text('发布')"
    sel_image_button: str = "button[aria-label='图片']"
    # 图片弹层里的隐藏 file input（accept=image/*）。知乎没给它稳定类名，
    # 只能按 accept 属性定位；同时匹配输入框和上传卡片，后者用于兜底点击。
    sel_file_input: str = "input[type='file'][accept='image/*']"
    sel_local_upload: str = "text=本地图片上传"
    # 选完文件不会立刻插入，弹层右下角要再点一次「插入图片」
    sel_insert_button: str = "text=插入图片"
    sel_cover_button: str = "text=发布设置"
    sel_login_hint: str = "text=扫码登录"

    def __post_init__(self) -> None:
        home = self.home
        object.__setattr__(self, "browser_profile", home / "profile")
        object.__setattr__(self, "draft_store", home / "drafts.json")
        object.__setattr__(self, "delete_store", home / "delete_tickets.json")
        object.__setattr__(self, "preview_dir", home / "previews")
        home.mkdir(parents=True, exist_ok=True)
        self.preview_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "Settings":
        base = cls(
            headless=os.environ.get("ZHIHU_MCP_HEADLESS", "0") == "1",
            channel=os.environ.get("ZHIHU_MCP_CHANNEL", "chrome"),
        )
        overrides = {
            "sel_title": "ZHIHU_MCP_SEL_TITLE",
            "sel_body": "ZHIHU_MCP_SEL_BODY",
            "sel_publish": "ZHIHU_MCP_SEL_PUBLISH",
        }
        for attr, env in overrides.items():
            val = os.environ.get(env)
            if val:
                object.__setattr__(base, attr, val)
        return base


settings = Settings.from_env()