# zhihu-mcp

<!-- mcp-name: io.github.nclangfu/zhihu-mcp -->

[![PyPI version](https://img.shields.io/pypi/v/zhihu-mcp-mao)](https://pypi.org/project/zhihu-mcp-mao/)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/zhihu-mcp-mao)](https://pypi.org/project/zhihu-mcp-mao/)
[![License: Apache-2.0](https://img.shields.io/pypi/l/zhihu-mcp-mao)](https://pypi.org/project/zhihu-mcp-mao/)

把 Markdown **长文连图片一起保真发**到知乎专栏的 MCP 服务器。草稿、封面、图片位置、问题投稿、话题、创作声明、来源标注、发布前体检，一条链走完，**但就是不替你点发布**。写给所有"让 AI 写完文章，再手动去知乎重新排一遍版"的人。

> 🐱 一只猫负责把 Markdown 连图片搬进草稿箱，**但它不会替你点发布**——最后一下，永远由你来按。

核心只有两件事：

1. **排版不散**。标题、加粗、行内代码、代码块、表格、引用、嵌套列表，粘进知乎编辑器后是什么样，发布出来就是什么样；四张图各就各位，不会挤成一团或凭空消失。
2. **发布这一步不代替人**。工具只负责填草稿、填发布设置、做发布前体检，代码里没有任何点「发布」的路径，最后那一下必须你自己在浏览器里点。

> 状态：V1.1.0 已发布到 PyPI（[zhihu-mcp-mao](https://pypi.org/project/zhihu-mcp-mao/)）。V1.2.0 新增 `zhihu_fix_layout`：把「发布 / 预览 / 回到顶部」从底部那条被挤压的操作栏搬到页面左侧中部常驻可见（打开编辑器时自动执行，1.2 秒自愈抗 React 重渲染），并移除已失效的 `zhihu_ai_image`。V1.1.0 引入常驻浏览器会话（工具返回后窗口停留草稿页、下次调用复用免冷启动）与 `zhihu_close_browser`/`zhihu_browser_status` 两个工具，`zhihu_save_draft` 默认追加 Mao 署名。渲染层 22 个 + 服务层纯逻辑 6 个单元测试覆盖；浏览器层需要在你自己机器上跑一次 `selfcheck` 校准（知乎改版频繁，选择器可能变）。见 [docs/适配指南.md](docs/适配指南.md)。

## 它解决的具体问题

知乎编辑器不吃 Markdown。你从任意 AI 对话框里复制一段带 `##`、`**`、``` 的内容粘进去，得到的是：

- `**重点**` 原样留在正文里，星号不去掉
- 表格变成一堆竖线
- 代码块丢缩进，语法高亮全没了
- 知乎自己会弹一个「识别到特殊格式，是否解析」，点了也经常解析不全

本项目把 Markdown 先在本地转成知乎认识的语义 HTML，再以富文本方式粘进编辑器，绕开上面所有坑。

## 安装

> ⚠️ **安装前必读：PyPI 包名与模块名**
>
> - 本项目的 **PyPI 发行包名是 `zhihu-mcp-mao`**（已发布，`pip install zhihu-mcp-mao`）；安装后的 Python import 模块名仍是 `zhihu_mcp`，命令行入口为 `zhihu-mcp`。
> - PyPI 上另有第三方包 **`zhihu-mcp`**（作者 KrisTHL181，仓库 [`KrisTHL181/zhihu-toolkit`](https://github.com/KrisTHL181/zhihu-toolkit)，是 `zhihu-toolkit[mcp]` 的别名），它同样提供 `zhihu_mcp` 模块。**请勿在同一个 Python 环境中同时安装本包 `zhihu-mcp-mao` 与第三方 `zhihu-mcp`**，否则 `import zhihu_mcp` 会因模块文件同名而互相覆盖、行为不确定。
> - 本项目（[`nclangfu/zhihu-mcp`](https://github.com/nclangfu/zhihu-mcp)，南昌浪芙科技有限公司）与该第三方包**无关联、非其官方版本**。

### 方式一：PyPI 安装（推荐，V1.1.0 已发布）

```powershell
pip install zhihu-mcp-mao
```

安装后 `python -c "import zhihu_mcp; print(zhihu_mcp.__version__)"` 应输出 `1.1.0`。`zhihu-mcp` 是 stdio MCP 服务入口，由 AI 客户端拉起；直接在终端运行会等待 stdin，没有交互式 `--help` 输出属正常。

### 方式二：源码安装（开发 / 国内 Gitee）

```powershell
# 国内推荐 Gitee；海外访问或需要 GitHub 镜像时改用下一行
git clone https://gitee.com/nclangfu/zhihu-mcp.git
# git clone https://github.com/nclangfu/zhihu-mcp.git
cd zhihu-mcp
pip install -e .
python -m playwright install chromium   # 只用系统 Chrome 的话可以跳过
```

源码安装与 PyPI 安装都提供 `zhihu-mcp` 入口；**不要**与第三方 `zhihu-mcp` 装在同一 Python 环境（见上方警示）。完整发布记录与 token 踩坑见 [docs/发布清单.md](docs/发布清单.md)。

要求 Python 3.10+，Windows / macOS / Linux 均可（Windows 上验证最充分）。

## 一次性登录

```powershell
python -m zhihu_mcp.login
```

弹出浏览器，扫码或短信登录，登录态存在 `~/.zhihu-mcp/profile`，之后不用再登。**本工具不上传、不落库你的任何凭据。**

## 接到 AI 客户端

Claude Desktop / Cherry Studio / Cline 等任何支持 MCP 的客户端，配置里加：

```json
{
  "mcpServers": {
    "zhihu": {
      "command": "python",
      "args": ["-m", "zhihu_mcp"],
      "env": { "PYTHONPATH": "C:\\path\\to\\zhihu-mcp\\src" }
    }
  }
}
```

装成包之后 `args` 可以直接用 `["-m", "zhihu_mcp"]`，不需要 `PYTHONPATH`。

## 十二个工具

| 工具 | 作用 | 会碰浏览器吗 |
|---|---|---|
| `zhihu_render_preview` | Markdown 转知乎 HTML，落一份本地预览 | 不会 |
| `zhihu_save_draft` | 写入知乎草稿，正文图片就地插入、封面一起传，返回 `draft_id`；写之前会查同名草稿 | 会 |
| `zhihu_prepublish` | 填好封面/投稿问题/创作声明/话题/内容来源，返回发布前体检（不点发布） | 会 |
| `zhihu_set_publish_options` | 给已有草稿补发布设置（不用重写正文） | 会 |
| `zhihu_source_options` | 列出「内容来源」可选类型 | 会 |
| `zhihu_fix_layout` | 把发布/预览/回到顶部搬到页面左侧中部常驻可见（打开编辑器时自动执行） | 会 |
| `zhihu_upload_image` | 单张本地图插到当前草稿 | 会 |
| `zhihu_upload_images` | 批量插图，单张失败重试 | 会 |
| `zhihu_list_drafts` | 查本工具经手过的草稿记录 | 不会 |
| `zhihu_delete_draft` | 删草稿。两步：第一步只出清单发票，第二步带票才真删 | 会 |
| `zhihu_close_browser` | 关闭常驻浏览器会话、释放登录 profile 锁（不影响已保存草稿），下次调用自动重启 | 不会（仅本地进程） |
| `zhihu_browser_status` | 查看常驻浏览器是否存活、当前停在哪个页面（不主动启动浏览器） | 不会（只读会话状态） |

### 常驻浏览器：用完不关、下次复用

默认开启**常驻会话**（`ZHIHU_MCP_KEEP_OPEN=1`）：第一次调用浏览器工具时冷启动本机 Chrome（约几秒），工具执行完**不会关闭浏览器**，窗口停在最后操作的草稿编辑页——你可以直接在那个窗口里核对并手动点「发布」；下一次调用复用同一窗口和登录态，省去每次冷启动与重新加载 profile 的时间。

- `zhihu_browser_status`：查看会话是否存活、当前页面 URL/标题（不会主动启动浏览器）。
- `zhihu_close_browser`：显式关闭常驻 Chrome 并释放 `~/.zhihu-mcp/profile` 锁；已保存的草稿不受影响，下次调用浏览器工具会自动重启。
- 想退回旧的「每次工具调用完即关浏览器」行为，在 MCP 客户端环境变量里设 `ZHIHU_MCP_KEEP_OPEN=0`。
- 常驻期间该 profile 被占用，**不要同时**另跑 `python -m zhihu_mcp.login` 或 `selfcheck`（它们共用同一 profile）；需要重新登录时先调 `zhihu_close_browser` 或重启 MCP。若浏览器被手动关掉或崩溃，调一次 `zhihu_close_browser` 复位后再重试。

常驻只改变浏览器进程的生命周期与复用方式，**安全边界不变**：代码里依然没有任何点击「发布」的路径，最后一下永远由人在浏览器里点。

### 插图怎么写

不需要先上传、再手填地址。正文里直接写本地路径即可：

```markdown
![图 4 排查流程，八步速览](C:\Users\me\发布素材\图4-排查流程.jpg)
```

`zhihu_save_draft` 会做三件事：

1. 扫出正文里所有本地图片（`http(s)://` 的跳过），把位置换成占位符再转 HTML
2. 转到对应占位符处，把图片文件当剪贴板内容 `paste` 进编辑器 —— 由知乎自己上传落位，实测 2~5 秒一张、不串位置、不留空图块
3. 插完核对图片数量，失败的记在 `failed_images` 里，不阻塞其余图片

> 2026-12 实测：知乎插图有三条路（工具栏弹层、拖动、粘贴）。只有粘贴这条路成功率稳定；弹层那条要点「本地图片上传」再用隐藏 file input，最后还得点一次「插入图片」，约 1/4 概率点了没反应。

封面单独传：`zhihu_save_draft(..., cover="C:\\...\\封面.jpg")`。封面是会存进草稿的（重开还在），落点是发布设置里的 `input.UploadPicture-input`。

### 发布前设置：这几项存不进草稿

投稿至问题、创作声明、文章话题、内容来源，在知乎里是**发布时才提交**的字段 —— 在面板上选完当场生效，但刷新草稿就回退。所以它们放在 `zhihu_prepublish` 里传，在你点发布之前统一补一遍：

```python
zhihu_prepublish(
    draft_url="https://zhuanlan.zhihu.com/p/123456/edit",
    question="回收站 删不掉；回收站 无法清空；文件 无法删除",
    declaration="包含 AI 辅助创作",
    topics=["回收站", "Windows 10"],
    source="官方网站",
)
```

**它不会替你按发布。** 填完只返回页面的真实读数（标题、字数、图数、有没有封面、选了哪个问题、哪条声明、挂了哪些话题、来源），外加一句「确认无误后请自己点页面右下角的发布」。发布是不可逆的对外动作，这一步留在人手里，是代码强制的，不是文案提醒。

返回里还有个 `checklist`：

```json
{"title": "…", "body_chars": 7697, "images": 4, "cover": true,
 "question": "已选 1 个问题", "declaration": "包含 AI 辅助创作 作者对内容负责",
 "topics_row": "文章话题 回收站 Windows 10", "ready": false,
 "blockers": ["没有选投稿问题"], "提醒": "自动填写到此为止。…"}
```

`ready` 为 false 时 `blockers` 会说明缺什么（标题空、正文太短、没封面、没选问题、没选声明），这时别急着发。

`question` 是搜索词，不是问题标题。知乎的问题搜索很模糊，而且单组词容易漏，所以用「；」隔开几组症状词，工具会逐组搜、合并去重后按匹配度打分：

- 标题字面重合（二元组）为主
- 命中「删不掉 / 无法清空 / 怎么办 / 已解决」这类求助词加分
- 命中「为什么 / 如何看待 / 设计成 / 原理」这类议论文词重罚 —— 这类帖子回答数往往很高，但把排查帖挂上去答非所问
- 回答数、关注数只做轻微加权

最高分低于阈值（默认 6.0）就**不选**，把候选和分数原样返回，由人决定。实测对一篇讲「回收站删不掉」的稿子，搜「回收站」出来的前几条是「暂时删除，等待解决？」这种无关问题（1.86 分），多组词加权后才选到「【已解决】Windows10 无法清空回收站怎么办？」。

### 自定义声明只能写进正文

知乎的「创作声明」只有 6 个固定选项（剧透 / 医疗建议 / 虚构创作 / 理财 / 包含 AI 辅助创作 作者对内容负责 / 无声明），没有自定义文案入口。所以「本文由某工具辅助排版」这类说明，只能用 `zhihu_save_draft(..., footer="…")` 追加到正文末尾（工具会加一条分割线再插入一段文字）。

**默认就会加 Mao 署名**：`zhihu_save_draft` 在未显式传 `footer` 时，会自动追加内置中性署名（含 Mao、Apache-2.0 与仓库链接）。优先级为：显式 `footer` > 自动默认署名 > 不追加。传 `auto_footer=False` 可关闭；显式 `footer` 永远优先；也可用本机 `~/.zhihu-mcp/default_footer.txt` 或环境变量 `ZHIHU_MCP_DEFAULT_FOOTER` 覆盖默认文案。署名插入失败不会让草稿保存失败，但会在返回的 `footer_status.error` 与顶层 `warnings` 里明确告警，之后可用 `zhihu_prepublish(..., footer="…")` 补插。

显式自定义示例：

```python
zhihu_save_draft(
    title="…",
    markdown=md,
    footer="本文由 AI 助手协助整理排查记录、校对排版，"
           "成稿经开源的 zhihu-mcp 工具提交（Mao，Apache-2.0，"
           "https://gitee.com/nclangfu/zhihu-mcp）；"
           "问题定位、判断与结论均由作者本人确认。",
)
```

建议同时把 `declaration` 设成「包含 AI 辅助创作」—— 那句话管的是合规口径，footer 管的是工具来源说明，两者不冲突。

`zhihu_prepublish` 也支持可选 `footer`：草稿已保存但当时没加署名时，可在发布设置阶段补插（默认不补，保持该工具只填发布设置）。

### 话题怎么选：对不上宁可不挂

话题是别人找到这篇文章的入口，挂错的代价比不挂大 —— 一篇讲「回收站删不掉」的稿子挂上「数据恢复」，来的读者全是要找回文件的，答非所问。

所以规则是两条：

- **建议阶段看标题**。`suggest_topics(markdown, title=…)` 优先取标题里出现过的词；只靠正文词频冒出来的词最多占三分之一名额。正文里"恢复""还原"再高频，也进不了前排。同时会丢掉「回收」「收站」这类被更长的词包住的碎片（`topic_candidates` 把每个词的分数、频次、是否在标题里都列出来，方便人工复核）。
- **落库阶段只认对得上的**。在知乎话题库里先找完全同名，再找「以该词开头、且没长出三个字」的近似话题；两个字的话题只认同名（「电脑」的近似候选是「电脑游戏」，退一步就挂错）。两条都不满足就**跳过**，不拿第一条凑数，并在返回里告诉你哪些词没找到：

```json
{"topics": "回收站",
 "topics_missing": "话题库里没找到：量子纠缠xyz不存在（不凑数，跳过）"}
```

内容来源只有四类：官方网站 / 新闻报道 / 电视媒体 / 纸质媒体。这些设置项都是传了才动，不传不改。

一次典型对话：

```
你：把 article.md 发到知乎，标题用《回收站删不掉排查实录》
AI：调用 zhihu_render_preview（看排版）→ zhihu_save_draft
    → 返回 draft_id=d3f1a2b4, 草稿链接
AI：调用 zhihu_prepublish(草稿链接, declaration="包含 AI 辅助创作", topics=[...],
        question="回收站 删不掉；回收站 无法清空")
    → 返回 checklist：标题/字数/图数/封面/问题/声明/话题/来源，ready=true
AI：告诉你去点发布
你：在浏览器里看一眼，自己点「发布」
```

最后那一下永远是人做的：本项目没有任何代码路径会去点发布按钮。

## 一次真实的发布前体检

2026-12-12，用本项目把一篇 8445 字、4 张图的技术长文铺进知乎草稿并做完发布前设置，全程自动的是"填"和"查"，发布由作者自己点：

| 环节 | 结果 |
|---|---|
| `zhihu_save_draft` | 草稿写入成功，4 张图全部落位，封面一起上传 |
| `zhihu_prepublish` | 封面、投稿问题、创作声明、话题、内容来源全部填好，返回体检读数 |
| 投稿至问题 | 按匹配度选中「【已解决】Windows10 无法清空回收站怎么办？」而非搜索结果第一条 |
| 创作声明 | 包含 AI 辅助创作 作者对内容负责 |
| 话题 | 回收站、Windows 10 等标准名生效 |
| 内容来源 | 来源于官方网站 |

`checklist` 的实测输出（对一条未配齐的草稿）：

```json
{"title": "…", "body_chars": 7697, "images": 0, "cover": false,
 "question": "未选择", "declaration": "无声明", "ready": false,
 "blockers": ["没有封面", "没有选投稿问题"]}
```

读数是直接从页面 DOM 取的，不是把入参回显一遍，所以能发现"填了但没生效"的情况。

## 删草稿：票是发给人的，不是发给程序的

先说你为什么会需要这一节。长文改三五版很正常，每次 `zhihu_save_draft` 都会新开一条草稿，攒到二三十条时人对数量是没感觉的——实测就是这么堆出来的。

所以 `zhihu_save_draft` 现在**写之前先扫一眼草稿箱**，同名稿有几条、是哪几条，都写在返回里：

```json
"草稿箱同类": {"同名条数": 3, "扫描条数": 30,
              "同名草稿": ["2115190189501044563", "2115189306180514995", "2115187873150522734"]},
"提醒": "草稿箱里原来就有 3 条同名草稿，连同这条共 4 条。定稿后可以用 zhihu_delete_draft 清掉多余的（两步式，需要你确认）"
```

它只滚前几轮（约十秒，扫到 30 条左右），不做全量遍历——同名稿基本就是最近改的那几版，都排在列表最前面。不需要这条提示时传 `check_duplicates=False` 关掉；参数传 `None`（默认）时走配置，可用环境变量 `ZHIHU_MCP_CHECK_DUPLICATES=0` 改默认开关。

真正要删的时候，就是下面这套流程。

```
第一步  zhihu_delete_draft(draft_urls=[...])
        → 不删任何东西
        → 去草稿箱逐条核对，返回「将要删除」的清单（标题 + 编辑时间）
        → 给一张 confirm_token：绑定这批地址、十分钟有效、只能用一次

第二步  zhihu_delete_draft(draft_urls=[...], confirm_token="...", confirm_text="确认删除")
        → 三个条件缺一不可：票有效、清单对得上、确认语句一字不差
        → 才逐条删除，每条都点知乎自己的确认弹窗
```

几处刻意的设计：

- **票绑清单**。票里存了这批地址的指纹。换了清单（比如多塞一条进去）直接拒绝：`票里登记的不是这批草稿（清单对不上），拒绝执行`。
- **票一次性 + 十分钟过期**。用过即作废，重放会报 `这张票已经用过一次`。
- **第二步要写「确认删除」四个字**。防的是"顺手又调一次"的误触，不是防坏人——谁都拿得到票，这层门槛的作用是让人真的看一眼再点。
- **工具里没有"清空草稿箱"这种入口**。必须逐条给出地址，不允许"全删"这种一句话毁灭的调用。

对 AI 客户端的期待写在工具说明里：第一步之后，把清单和票**原样交给用户**，等用户自己说删。不要让模型替用户把第二步补上，那样"确认"就成了摆设。

## 为什么不用 Selenium

同类工具普遍卡在 ChromeDriver 版本上：Chrome 一升级就报 `session not created`。本项目用 Playwright 的 `launch_persistent_context` 直接复用本机 Chrome 的配置目录，登录态和版本都自己管，升级 Chrome 不受影响。

## 已知边界

- **不点发布**。发布是不可逆的对外动作，工具不碰：设置填好、体检做完，最后那一下留给人自己按
- **删草稿必须人确认**。两步式 + 一次性票据，详见上一节；工具不会"顺手"清草稿，也没有批量清空入口
- 不处理知乎的付费专栏、盐选、视频、想法，只做专栏文章
- 数学公式按纯文本处理（`$...$` 不转），需要公式请自行转成图片
- 图片必须能被浏览器访问；`file://` 本地路径需要走 `zhihu_upload_image` 先上传
- 知乎风控触发时会返回验证页，此时工具会明确报错并截图，不会假装成功

## 安全与隐私

- **本地运行、无遥测**：本地 stdio MCP server，不含统计、埋点或崩溃上报，不把正文、Cookie、草稿上传到任何作者服务器。
- **登录态只在本机**：知乎 Cookie 存于 `~/.zhihu-mcp/profile`，等同账号凭据，勿提交仓库或共享；`drafts.json` 只存标题、链接与状态。
- **最后一步永远是人**：代码没有点「发布」的路径；删草稿走一次性票据 + 精确确认，`zhihu_delete_draft` 是唯一标记为 `destructive` 的工具。
- **不做风控绕过**：不破解签名、不代答验证码、不伪造指纹、不做代理池或多账号并发。

详见 [SECURITY.md](SECURITY.md)、[PRIVACY.md](PRIVACY.md) 与 [DISCLAIMER.md](DISCLAIMER.md)。

## 免责声明（务必读）

本项目是**非官方**工具，与知乎及其关联公司没有任何隶属、授权或合作关系。使用前请阅读 [DISCLAIMER.md](DISCLAIMER.md)。要点：

- 仅用于发布你本人拥有权利的内容
- 账号风险（包括但不限于风控、限流、封禁）由使用者自行承担
- 本项目不提供绕开风控、批量养号、刷量等能力，也禁止用于此类用途
- 因知乎改版导致的功能失效，作者不承担赔偿责任，但欢迎提 Issue

## 许可证与署名

代码以 **Apache License 2.0** 发布，见 [LICENSE](LICENSE)；署名信息见 [NOTICE](NOTICE)。

**作者**：毛远明（Mao）。**软件著作权人**：南昌浪芙科技有限公司（软著名称：知乎文章发布助手软件，简称 zhihu-mcp）。技术文章文末署名「Mao」为作者个人创作署名，与软件著作权归属互不冲突。

Apache-2.0 的要求很明确：**你可以自由使用、修改、商用、再分发，但必须保留版权声明与 NOTICE 文件**。换句话说：

- 拿去改、拿去集成进你的产品：可以
- 抹掉作者信息重新发布：不行
- 在公司内部用：可以，不需要额外授权

如果这个工具帮你省了时间，欢迎在文章或项目里提一句出处，这对独立开发者是最大的实际支持。

## 开发

```powershell
pip install -e ".[dev]"
pytest                       # 28 个用例（22 渲染 + 6 服务层纯逻辑）
python -m zhihu_mcp.selfcheck  # 校准知乎选择器
```

代码结构：

```
src/zhihu_mcp/
  render.py      # Markdown → 知乎 HTML（自研，零依赖，纯函数，好测）
  browser.py     # Playwright 操作知乎编辑器
  storage.py     # 草稿记录（不含发布凭证，发布不由工具执行）
  server.py      # MCP 工具定义
  config.py      # 选择器与路径，改版只改这里
  login.py       # 一次性登录
  selfcheck.py   # 选择器体检
```

## 致谢

排版思路参考了 `niudai/vscode-zhihu`、`md2zhihu`、`zhihu-cli` 等前辈项目公开的经验（未复制其代码）。两阶段确认的设计灵感来自 `zhihu-cli`。
