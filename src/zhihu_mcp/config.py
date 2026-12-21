"""运行配置。全部通过环境变量覆盖，不写死在代码里。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _home() -> Path:
    return Path(os.environ.get("ZHIHU_MCP_HOME", Path.home() / ".zhihu-mcp")).expanduser()


def _env_bool(name: str, default: bool) -> bool:
    """读布尔型环境变量；未设置或为空时回落到 default。"""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


# 开源包内置的中性文末署名（不硬编码特定助手名）。作者本机可在
# ~/.zhihu-mcp/default_footer.txt 放完整版覆盖，或用 ZHIHU_MCP_DEFAULT_FOOTER 覆盖。
DEFAULT_FOOTER_TEXT = (
    "本文由 AI 助手协助整理、校对排版，成稿经开源的 zhihu-mcp 工具提交"
    "（Mao，Apache-2.0，https://gitee.com/nclangfu/zhihu-mcp）；"
    "问题定位、判断与结论均由作者本人确认。"
)


@dataclass(frozen=True)
class Settings:
    home: Path = field(default_factory=_home)
    headless: bool = False
    channel: str = "chrome"          # 用本机 Chrome，避免额外下载 Chromium
    browser_profile: Path = field(init=False)
    draft_store: Path = field(init=False)
    delete_store: Path = field(init=False)
    preview_dir: Path = field(init=False)
    # 浏览器临时目录：Chromium 的 scoped_dir*、下载中转文件都落在这里，
    # 不往系统 %TEMP% 里扔。进程被强杀留下的残渣也在这个目录内，下次启动清掉。
    tmp_dir: Path = field(init=False)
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

    # save_draft 默认是否自动追加文末署名（显式传 footer 时永远优先）。
    auto_footer_default: bool = True
    # 写入草稿前是否默认扫一遍同名草稿（调试高频保存时可用环境变量关掉省约十秒）。
    check_duplicates_default: bool = True
    # 浏览器是否常驻复用：True=工具执行完不关闭 Chrome、窗口停在草稿页，下次调用复用
    # （免冷启动、便于人工点发布）；False=每次调用用完即关（旧行为，ZHIHU_MCP_KEEP_OPEN=0）。
    keep_open_default: bool = True
    # 默认文末署名；优先级：环境变量 ZHIHU_MCP_DEFAULT_FOOTER > 本机 default_footer.txt > 内置常量。
    default_footer: str = DEFAULT_FOOTER_TEXT

    def __post_init__(self) -> None:
        home = self.home
        object.__setattr__(self, "browser_profile", home / "profile")
        object.__setattr__(self, "draft_store", home / "drafts.json")
        object.__setattr__(self, "delete_store", home / "delete_tickets.json")
        object.__setattr__(self, "preview_dir", home / "previews")
        object.__setattr__(self, "tmp_dir", home / "tmp")
        home.mkdir(parents=True, exist_ok=True)
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        object.__setattr__(self, "auto_footer_default",
                           _env_bool("ZHIHU_MCP_AUTO_FOOTER", self.auto_footer_default))
        object.__setattr__(self, "check_duplicates_default",
                           _env_bool("ZHIHU_MCP_CHECK_DUPLICATES", self.check_duplicates_default))
        object.__setattr__(self, "keep_open_default",
                           _env_bool("ZHIHU_MCP_KEEP_OPEN", self.keep_open_default))

        env_footer = os.environ.get("ZHIHU_MCP_DEFAULT_FOOTER", "").strip()
        if env_footer:
            object.__setattr__(self, "default_footer", env_footer)
        else:
            footer_file = home / "default_footer.txt"
            if footer_file.exists():
                file_footer = footer_file.read_text(encoding="utf-8").strip()
                if file_footer:
                    object.__setattr__(self, "default_footer", file_footer)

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