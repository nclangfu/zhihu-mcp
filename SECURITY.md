# 安全策略 / Security Policy

**适用版本**：zhihu-mcp V1.0.0 及以后
**最后更新**：2026-12-13
**著作权人**：南昌浪芙科技有限公司

---

## 1. 安全设计原则

zhihu-mcp 是一个**本地运行的 stdio MCP 服务器**，通过 Playwright 驱动使用者本人电脑上、本人已登录的浏览器操作知乎草稿。设计上遵循：

1. **最小权限**：只做“把 Markdown 填进本人草稿”所需的操作，不读取无关文件、不访问无关接口。
2. **人在回路（Human-in-the-loop）**：工具只负责“填”和“查”，代码中**没有任何点击发布的路径**；删除草稿必须两步确认（一次性票据 + 精确确认语句）。
3. **数据不出本机**：无遥测、无统计、无崩溃上报，不向作者或第三方服务器上传正文、Cookie 或草稿。
4. **不做风控绕过**：不破解接口签名、不代答验证码、不伪造浏览器指纹、不内置代理池 / IP 轮换 / 多账号并发。
5. **默认安全**：登录态、草稿索引、日志均落在本机 `~/.zhihu-mcp/`，并被 `.gitignore` 排除，不会进入公开仓库。

## 2. 工具注解（MCP Tool Annotations）

服务器为 10 个工具声明了 MCP 规范定义的注解，供客户端决定是否弹出确认 / 权限提示：

| 工具 | readOnly | destructive | idempotent | openWorld | 说明 |
|---|---|---|---|---|---|
| `zhihu_render_preview` | true | - | true | false | 本地渲染并写预览文件，不碰知乎 |
| `zhihu_list_drafts` | true | - | true | false | 只读本机草稿索引 |
| `zhihu_source_options` | true | - | true | true | 只读知乎来源选项 |
| `zhihu_save_draft` | false | false | false | true | 新建知乎草稿、上传图片 |
| `zhihu_set_publish_options` | false | false | false | true | 修改已有草稿发布设置 |
| `zhihu_upload_images` | false | false | false | true | 批量插图到草稿 |
| `zhihu_upload_image` | false | false | false | true | 单张插图到草稿 |
| `zhihu_prepublish` | false | false | false | true | 填发布设置并体检，**不点发布** |
| `zhihu_ai_image` | false | false | false | true | 调用知乎 AI 配图并插入 |
| `zhihu_delete_draft` | false | **true** | false | true | 不可逆删除，唯一 destructive 工具 |

口径：`destructive_hint=true` 仅用于**不可逆删除**；创建 / 填充 / 可改回的写操作标 `false`，避免稀释删除操作的警示。客户端是否强制确认由各 MCP 宿主决定，注解只是提示，不能替代工具内部的二次确认（删除票据在服务端代码中强制）。

## 3. 威胁模型与已采取的缓解

- **提示注入 / 工具投毒（Tool Poisoning）**：工具描述与参数 schema 由开发者维护，不把知乎页面抓取的不可信文本拼接进工具描述；工具返回给模型的页面读数与用户内容分离。使用者仍应警惕模型被网页或正文内容诱导执行越权操作，危险工具（写草稿、删除）应在客户端确认后调用。
- **过度权限（Excessive Agency）**：最小权限 + 危险操作人工确认；`zhihu_delete_draft` 采用一次性票据（绑定地址指纹、十分钟过期、单次有效）+ 精确确认语句「确认删除」，并拒绝“清空草稿箱”式批量入口。
- **令牌透传 / 混淆代理（Confused Deputy）**：当前为本地 stdio 架构，不实现远程 OAuth 授权面，不存在令牌透传；若未来提供远程托管版，将按 OAuth 2.1（RFC 8707 audience 绑定、禁止 token passthrough、state 防 CSRF）实现并更新本文件。
- **供应链 / 静默变更（Silent Change）**：依赖来自 PyPI 官方包（mcp、playwright 等）；`requirements-lock.txt` 记录本机验证过的精确版本，发布产物在 `dist/` 生成 SHA256 校验和；建议使用者固定版本、校验后再安装，不要运行来源不明的 fork。
- **本地凭据泄露**：`~/.zhihu-mcp/profile` 等同于知乎账号凭据，工具不加密存储（依赖本机用户目录权限）；请勿提交仓库、共享或放在公共设备，用完可删除该目录或在知乎退出登录。

## 4. 明确不做的事

见 [DISCLAIMER.md](DISCLAIMER.md) 第三节「技术边界」与第四节「使用范围限制」。任何二次开发 / 封装不得加入验证码绕过、指纹伪造、代理池、批量养号、数据抓取、自动发布等能力；加入后责任由修改者承担。

## 5. 漏洞报告

- 优先通过 **GitHub Issues**（https://github.com/nclangfu/zhihu-mcp/issues）或 **Gitee Issues**（https://gitee.com/nclangfu/zhihu-mcp/issues）报告，标题建议以 `[安全]` 开头。
- 报告请包含：影响版本、复现步骤、最小 PoC、影响评估；**请勿在公开 Issue 中粘贴可直接利用的完整攻击代码或他人凭据**，可在 Issue 中说明并请求私密沟通。
- 作者会在合理时间内确认、评估并修复；修复通常以 patch 版本发布并在 Release Notes 说明。
- 本项目为个人 / 小团队维护，不承诺固定响应时限；严重漏洞请同时通过仓库提供的其他渠道联系。

## 6. 安全更新

- 知乎前端改版可能导致选择器失效（功能问题，非安全漏洞），通过 `python -m zhihu_mcp.selfcheck` 校准并在新版本修复。
- 安全修复以语义化版本的 patch / minor 发布；建议关注 GitHub Releases 与 Gitee 发布页。

## 7. 免责

本安全策略是 [DISCLAIMER.md](DISCLAIMER.md) 的补充，不改变 Apache-2.0 许可与免责条款；本文件不构成法律意见。
