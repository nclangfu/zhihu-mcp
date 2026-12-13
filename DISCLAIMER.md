# 免责声明 / Disclaimer

**生效日期：2026-12-12**
**适用版本：zhihu-mcp V1.0.0 及以后版本**
**著作权人：南昌浪芙科技有限公司**

---

## 一、非官方声明与商标

本项目（zhihu-mcp，含源代码、文档、示例）是由个人开发者独立编写的第三方工具，**与知乎（北京智者天下科技有限公司及其关联公司）没有任何隶属、授权、代理、合作或背书关系**，也未获得其任何形式的认可。

“知乎”、知乎 Logo 等商标及界面设计的权利归其权利人所有。本项目名称与说明中使用“zhihu”字样，仅为客观描述工具的适用平台，属于指示性使用，不构成商标许可，也不代表官方身份。本项目**不使用知乎 Logo 作为项目标识**，不以“官方”“认证”“合作版”等措辞宣传。

## 二、与平台规则的关系（请务必先读这一条）

1. 知乎的用户协议与社区规范通常**限制使用脚本、机器人或其他自动化手段操作账号**。本工具属于此类自动化工具，**使用它可能被平台认定为违反服务条款**，进而导致内容被删除、账号被限流或封禁。
2. 本项目不对此作出任何“合规使用”的承诺。是否使用、如何在平台规则范围内使用，由使用者自行判断并自行承担后果。
3. 自动化操作可能触发平台风控，包括但不限于：滑块验证、短信验证、发布频率限制、内容审核延迟、账号限流，极端情况下导致账号功能受限或封禁。
4. 平台前端改版可能导致部分功能失效。作者会尽力跟进，但不承诺任何服务等级，也不对功能失效造成的损失承担赔偿责任。
5. 本项目不提供、也不建议任何“绕过平台检测”的方法。使用者不应将本声明理解为对其规避平台规则行为的许可。

## 三、技术边界（本项目不做什么）

本项目的所有操作均通过 Playwright 驱动使用者本人电脑上、使用者本人**已登录**的浏览器页面完成，模拟人工点击与输入。明确地：

1. **不进行接口逆向**，不构造、不伪造、不重放平台私有请求，不破解接口签名。
2. **不绕过、不破解、不代答任何验证码**（滑块、点选、短信、图形验证均需使用者本人完成）。
3. **不伪造浏览器指纹**，不做 User-Agent / Canvas / WebGL 等特征伪装，不模拟多设备多环境。
4. **不内置代理池、IP 轮换、多账号并发调度**等规避性能力。
5. **不执行“点击发布”**。发布不可逆，工具只负责把正文、图片、封面与发布设置写好，并把页面状态读回来供核对，最终点击由使用者本人完成。
6. **删除草稿必须由使用者本人二次确认**：第一步只列出“将要删除哪些草稿”并签发一次性票据（绑定具体地址、十分钟有效），第二步须带回该票据并显式写明确认语句才执行。不存在“清空草稿箱”这类一键入口，误删后果由使用者承担。

**上述边界是本项目的设计前提。任何人对本项目进行二次开发、修改或封装时，不得加入上述被明确排除的能力；一旦加入，其行为与本项目作者无关，法律与平台责任由修改者自行承担。**

## 四、使用范围限制

使用者承诺**不将本工具用于**下列用途：

- 发布违反中华人民共和国法律法规，或侵犯他人著作权、名誉权、隐私权、肖像权的内容
- 批量注册、批量养号、批量发布，刷量、刷赞、刷评等破坏平台生态的行为
- 抓取、囤积、转卖平台或其他用户的非公开数据
- 规避、破解、伪造平台风控与安全机制
- 冒充他人或机构身份发布内容
- 商业代运营、按次收费代发等经营性用途（本项目为个人创作辅助工具，不面向此类场景）
- 任何形式的垃圾信息（Spam）或未经请求的商业推广

违反上述限制所产生的一切后果由使用者自行承担。

## 五、凭据、数据与隐私

1. 本工具**不收集、不上传、不回传**任何数据到作者或第三方服务器，**不含任何遥测、统计埋点、崩溃上报**。
2. 登录态（Cookie）仅保存在使用者本机的 `~/.zhihu-mcp/profile` 目录。该目录等同于账号凭据，**请勿提交到任何代码仓库、勿共享、勿放置于公共设备**。使用者应自行保管与删除。
3. 草稿索引保存在本机 `~/.zhihu-mcp/drafts.json`，仅含标题、链接、状态，不含正文与凭证。
4. 调试截图、错误日志默认写入本机 `~/.zhihu-mcp/` 下，可能包含页面内容，对外分享前请自行检查与打码。
5. 若使用者将本工具部署在共享设备或服务器上，应自行做好目录与账号隔离，作者不承担由此产生的泄露责任。

## 六、内容责任

使用者通过本工具处理、发布的一切内容，其著作权、真实性、合法性与合规性由使用者本人独立负责。作者不参与内容创作，不做内容审核，也不对发布结果（包括但不限于审核不通过、被删除、被限流、被投诉）承担任何责任。

若内容由 AI 辅助生成，使用者应遵守平台关于 AI 生成内容的标注要求，并对其准确性负责。

## 七、第三方滥用与本项目被投诉的处理

1. 本项目以开源方式提供，作者**无法控制、也不对第三方的使用方式负责**。他人以本项目（或其修改版）实施违法违规行为，责任由行为人自负。
2. 但作者**反对**任何违反本声明的用法。若发现本项目被用于批量刷量、代运营、数据抓取等场景，作者保留在项目文档中公开声明、限制分发或停止维护的权利。
3. 若权利人认为本项目存在侵权，请通过仓库 Issue 或项目邮箱联系。作者将在核实后及时处理，包括修改、下架相关内容或停止分发。本项目托管于第三方平台，平台依其规则对投诉作出的处置（包括下架仓库），作者不持异议。

## 八、无担保

本软件按“现状”提供，不附带任何明示或默示的担保，包括但不限于适销性、特定用途适用性和非侵权担保。在适用法律允许的最大范围内，作者不对任何直接、间接、偶然、特殊或后果性损害承担责任，包括但不限于利润损失、数据丢失、内容丢失、账号受限或封禁。

## 九、许可证关系

本免责声明是 [Apache License 2.0](LICENSE) 的补充说明，用于澄清使用场景与风险分配，**不改变、不限制、不额外增加** Apache-2.0 授予使用者的任何权利。两者冲突时，以 Apache-2.0 为准。Apache-2.0 第 7、8 条关于担保与责任的排除同样适用于本项目。

## 十、责任主体

本项目由个人开发者独立开发与维护并以开源方式发布；软件著作权登记的权利人为**南昌浪芙科技有限公司**（软著名称：知乎文章发布助手软件，简称 zhihu-mcp）。著作权登记不改变本声明的风险分配，也不代表著作权人对使用者的使用行为作出任何担保或承诺。

## 十一、其他

- 使用本工具即视为已阅读并理解本声明。
- 本声明可能随版本更新调整，以仓库内最新版本为准。
- 本声明不构成法律意见。使用者所在法域如有强制性规定，以该规定为准。

---

## English Summary (non-binding)

zhihu-mcp is an unofficial, independently developed tool. It is **not affiliated with, authorized by, or endorsed by Zhihu Inc.**, and the “zhihu” string in its name is descriptive use only.

The tool may **violate the platform's terms of service**, which commonly restrict automated account operation; account-level consequences (rate limiting, captcha challenges, content removal, suspension) are borne by the user.

It drives the user's **own logged-in browser** via Playwright, simulating human interaction. It does **not** reverse-engineer private APIs, forge requests, solve or bypass captchas, spoof browser fingerprints, rotate proxies, or run multi-account concurrency. It does **not** click the final publish button, and deleting drafts requires an explicit two-step human confirmation with a one-time ticket. These boundaries are a design premise: **downstream modifications must not add such capabilities**, and responsibility for any such modification rests solely with its author.

No telemetry, no data collection, no transmission to the author. Login cookies stay in the local `~/.zhihu-mcp/profile` directory and are the user's responsibility. Content published through the tool is the user's sole responsibility. The software is provided **“AS IS”**, without warranty of any kind.

This notice supplements, and does not modify, the Apache License 2.0.