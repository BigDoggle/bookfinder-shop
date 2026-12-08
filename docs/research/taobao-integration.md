# 淘宝 / 千牛客服接入调研

日期：2026-10-27。范围：公开官方资料、14 个 GitHub 仓库目录及重点收发源码的静态检查，以及通道 SDK / 商业产品自述。当前只比较技术可行性、部署依赖与无人值守条件。尚未在本店当前千牛版本上验证消息收发，未安装第三方程序、修改客户端、发送客户消息或申请付费服务。仓库版本摘要见[来源证据](evidence/taobao-repositories.json)。

## 结论

优先核查本店实际可申请的官方聊天权限；不能简单断言淘宝完全没有官方能力。个人店铺如暂时拿不到完整收发权限，下一候选是 Windows 千牛连接器，将消息转发给现有云端 Agent，再将 outbox 中的文字与图片发送到指定买家。连接器可以先在本机验证，再运行于独立 Windows 云主机 / 云桌面，不要求店主的个人电脑一直开机。Agent、找书、网盘发布及业务事实仍由现有系统拥有，不搬进第三方客服软件。

优先对当前客户端做只读 UI Automation / 可用调试入口探测，再用专门测试会话验证；不预设所有千牛版本都能加 CDP 参数。CDP / SDK 取消息、程序化填写和 GUI 发送可以组合，不要求全部依赖鼠标坐标。修改客户端资源的项目需要另行验证对版本、升级与恢复的影响，不直接在正在接待客户的实例上运行。

## 无人值守与服务器运行形态

当前正式环境按部署记录为 Ubuntu 24.04 LTS、Linux systemd 服务，没有配置千牛或图形桌面。给 Linux 安装桌面不会自动具备 Windows 千牛的运行条件；Wine、安卓模拟器和 Windows 虚拟化都未验证，不作为直接可用结论。

| 形态 | 与当前 Linux 服务的关系 | 当前判断 |
| --- | --- | --- |
| 官方 / 服务商提供的真实云端消息通道 | 原服务通过 API 接收并发送，不依赖自有桌面 | 形态最接近理想目标，但本店准入与完整收发尚未确认。 |
| 直接实现淘宝聊天协议 | Linux 程序自行登录、心跳、收发及重连 | 本次没有找到已核验、可直接接入本店的完整实现；闲鱼和拼多多 WebSocket 代码不能证明淘宝可用。 |
| Linux 浏览器 / headless | 原服务旁运行浏览器并持久保存会话 | 需先证明真正的卖家聊天页面在普通浏览器可用；卖家中心能打开不等于能接待买家。未验证。 |
| Windows 云主机中的千牛 + 通道桥接 | 原 Linux 服务保留，增加云端客户端运行环境 | 有较具体代码与 SDK 依据，优先验证；可摆脱个人电脑常开，但桌面会话和登录恢复仍需测试。 |
| Windows GUI 自动化 | 同上，发送依赖 UIA / 窗口 / 剪贴板 | 是可实施候选，但必须验证断开远程桌面、锁屏、重启后的行为，不能等同普通后台服务。 |
| Android / 云手机千牛 | 手机 Worker 连接原服务 | 有实际代码；已查样本不支持图片发送，暂不作为完整封面确认路线。 |

“千牛需常驻”不等于“需有人操作”。客户端和连接器可以自动接收、调用云端并发送；人主要处理首次登录、身份验证或无法自动恢复的异常。现阶段不能承诺永不重登，也没有长期无人值守实测。云端部署不等于必须只用一台机器。

Windows 交互会话是单独的运行依赖。[pywinauto 官方远程执行说明](https://pywinauto.readthedocs.io/en/latest/remote_execution.html)列出 RDP 最小化/断开及锁屏对部分 GUI 操作的影响；部分控件方法与物理键鼠行为不同，不能统一假设后台都能操作。[微软无人值守桌面流](https://learn.microsoft.com/en-us/power-automate/desktop-flows/run-unattended-desktop-flows)通过运行层管理 Windows 会话，说明桌面自动化可在无人操作时执行，但不证明我们的脚本默认拥有这些恢复能力。没有在千牛上验证 Power Automate，也不将其作为本次既定依赖。

验收必须包含：真实买家消息触发、延迟定向发图、远程连接完全断开后仍可收发、进程崩溃恢复、系统重启恢复，以及登录失效时停止错误发送并通知店主。不能只在开发者远程看着屏幕时验证一次文字发送。

## 官方能力与容易混淆的接口

- 官方[技术服务费规则](https://developer.alibaba.com/docs/doc.htm?articleId=104559&docType=1&treeId=23)仍列出瓦力旺旺聊天消息服务与客服 MCP 计费项。这证明有相关产品体系，不证明本店具备开通资格，更不等于已有可调用的通用买家聊天发送接口。
- [AI 应用开发商接入指南](https://developer.alibaba.com/docs/doc.htm?articleId=121743&docType=1&treeId=840)描述企业身份入驻与认证。它是该类开发商的入驻条件，不外推为所有自用接口都必须企业，也不能据此认定外部 Deep Agents 可直接接管店铺。
- [my.qn.openChat](https://developer.alibaba.com/docs/doc.htm?articleId=120962&docType=1&treeId=1)打开聊天并填入待发送文字，不是云端买家消息订阅与发送闭环。
- [taobao.jindoucloud.message.get](https://developer.alibaba.com/docs/api.htm?apiId=21639)描述卖家工作平台消息；[message.send](https://developer.alibaba.com/docs/api.htm?apiId=22542)是千牛通知消息，并有内部调试中的提示，不能因名称含 message 就作为客服对话接口。

下一次官方核查需要实际确认：本店开发者身份与可创建的应用类型、聊天接收与发送分别需要的权限、图片能力、授权期限、订单付款查询，以及部署位置要求。公开文档仍不足以确认本店准入；未登录控制台进行核验。

## 11 个候选的检查结果

| 项目 | 查到的实际内容 | 对本项目的取舍 |
| --- | --- | --- |
| [tmwgsicp/dify-on-qianniu](https://github.com/tmwgsicp/dify-on-qianniu) | Python + Clicknium；读取控件/截图，调用 Dify，再通过剪贴板和发送按钮回复。仓库 MIT。 | 适合借鉴最小桥接。但只围绕当前窗口同步回复，身份读不到时用时间戳兜底，发送缺少独立送达验证；不能原样接入多买家后台交付。Clicknium 另有授权配置，其权益需单独核查。 |
| [automation9417/qianniu](https://github.com/automation9417/qianniu) | Clicknium 千牛桌面操作教学与定位器，目录中有实际操作样例。 | 可以帮助了解控件定位；最近推送为 2022 年，未发现仓库许可证，不能当当前版本适配或可商用复用证明。 |
| [b8vipvip/qnbot](https://github.com/b8vipvip/qnbot) | Windows / C#；脚本/WebSocket 接收、CDP/原生/UIA 发送，以及目标身份、精确草稿和送达核验代码。 | 当前优先深入的技术参考，收发与异常处理较完整；但不是纯 Linux / 无桌面协议，且仍有 UIA / 物理操作回退，需另测无人值守。其现场成功与 PARTIAL 记录不等于本店实测。 |
| [renchengxiaoqiang/openbot](https://github.com/renchengxiaoqiang/openbot) | C# / FlaUI；本地 JS 监听内部 imsdk 事件，WebSocket 桥接，文字与图片发送方法。 | 有真实方向的代码，但修改 webui.zip、替换脚本并处理签名文件；未发现许可证，不作为默认实施路线。 |
| [tai769/qianniu-agent](https://github.com/tai769/qianniu-agent) | Python CDP + MutationObserver + DOM 填写发送原型。 | 不宜直接使用：CDP evaluate 是 async，读写工具却按同步方式调用；选择器泛化、未以稳定买家身份定向发送，点击后即报告成功，未发现许可证。 |
| [cs-lazy-tools/ChatGPT-On-CS](https://github.com/cs-lazy-tools/ChatGPT-On-CS) | AGPL-3.0；Electron、消息路由、自定义插件及 Socket.IO 协调代码。平台驱动经独立后端的 strategyService 提供。 | 可研究插件/分层，但本次未从仓库定位出可独立复用的完整千牛驱动；需继续核查后端来源与异步主动发信能力，不按 stars 或宣传判为可直接接通。 |
| [whichmen/dxl-commerce-agent](https://github.com/whichmen/dxl-commerce-agent) | MIT；Appium + UiAutomator2，以及原生 Android AccessibilityService；入站、决策 API 与 ack 有源码。 | 可作手机备用方案。千牛 Worker 能力声明明确 send_image=false，不能直接满足封面图发送；也需补独立延迟出站通道。 |
| [CyanBukkit/qianniu-cli-macos](https://github.com/CyanBukkit/qianniu-cli-macos) | AppleScript、cliclick、剪贴板，包含回复前再次核对当前会话的逻辑。 | 不适合当前 Windows；部分捕获实验显式 simulated、存在开发机路径，未发现许可证。不把全部方法视为已实现。 |
| [liufeng1976/douyin-taobao-cs](https://github.com/liufeng1976/douyin-taobao-cs) | 有消息归一化与防重复的参考代码；README 明确 Demo 使用合成消息，没有淘宝生产权限或真实发送。 | 可看协议边界，不能解决本店真实消息接入。社区源码许可另有限制，不归类为通用可商用开源驱动。 |
| [AIjiaKeFu/AI-Customer-Service](https://github.com/AIjiaKeFu/AI-Customer-Service) | 本次版本只有 README，宣称 AI + RPA 多平台能力。 | 产品线索，不是可复用源码。尚未验证自定义后端与主动发送接口。 |
| [wss7750/shanhui-ai-kefu](https://github.com/wss7750/shanhui-ai-kefu) | 少量介绍和媒体文件，描述接管现有千牛客户端。 | 产品线索，不是完整连接器源码。尚未验证是否允许只使用通道接入自有 Agent。 |

“有源码”与“获得复用许可”分别判断。表中未发现许可证只描述本次版本，不能推断作者永远不会授权。未运行这些仓库的脚本、安装包或测试，因此以上属于代码/文档检查，不是本店可用性验收。

## 可借鉴的具体代码位置

- dify-on-qianniu：`qianniu_bot.py` 中的 `send_reply`、`extract_customer_id`、`handle_customer`。前者证明 UI 填写发送的思路，后两者暴露稳定身份与长任务处理的不足。
- qnbot：`src/Bot/ChromeNs/QNRpa.NativeSend.cs`、`QNRpa.ReliableSend.cs` 与 `docs/QIANNIU_SEND_RELIABILITY_INCIDENTS.md`。只阅读其身份、发送阶段和不确定结果分类，不复制受限代码。
- openbot：`src/Bin/inject.js`、`src/Bot/Common/QNInject.cs`、`src/Bot/ChromeNs/QNRpa.cs`，分别对应事件、客户端资源修改、文字与图片发送。
- ChatGPT-On-CS：`src/main/backend/services/dispatchService.ts` 的 messageService-getMessages 回调和 strategyService-* 调用；自定义回复接口不自动提供“用户没发新消息时再发一条”的能力。
- dxl-commerce-agent：`workers/qianniu_mobile_worker.py` 的 CHANNEL_CAPABILITIES，以及 Android `QianNiuAccessibilityService.kt` 的相同能力声明。

上述版本固定到证据中的 commit；完整公开文件仅存本机 `var/runs/taobao-research/sources` 作只读比较，不混入正式代码。

## 新增的云端候选与通道 SDK

- [SaiNiuApi 作者介绍](https://www.cnblogs.com/SaiNiu/p/18594164)、[消息收发说明](https://www.cnblogs.com/SaiNiu/p/18911206)及[HTTP 文档](https://www.showdoc.com.cn/sainiu)提供 DLL / HTTP 方式、GetNewNews 与消息事件格式，描述通过现有千牛调用原生能力。它更接近可外接现有 Agent 的通道层，而不是另一个客服智能体；作者描述可以运行于 Windows 或服务器。这仍依赖千牛客户端，未证明能直接在 Linux 无桌面环境运行。图片发送、具体版本、无需前台焦点和断开远程后的行为仍需实测；不采信“不封号、永不掉线”等承诺。
- [UniversalECommerceBot](https://github.com/yelinyuan798-commits/UniversalECommerceBot)的能力表明确淘宝为模板 / API 对接中，已跑通的是闲鱼。目录中实际渠道也是闲鱼，不能作为淘宝纯服务器聊天实现。
- [Customer-Agent](https://github.com/JC0v0/Customer-Agent)当前 README 和渠道目录实际覆盖拼多多。其协议与队列设计可参考，但不是淘宝接入完成证据。
- [autochat](https://github.com/ghhghhghh/autochat)采用 Electron BrowserView + Python / Playwright，配置了淘宝卖家中心网址。这个配置不证明买家聊天在普通无头浏览器中可用；本次未取得真实淘宝收发或无桌面运行证据。

新增三个仓库的版本也记录在来源证据中，不执行其程序。下一阶段优先比较 qnbot 的混合收发路径与 SaiNiuApi 的通道接口，验证目标为“云端 Windows 客户端 + 现有 Linux Agent”，同时保留官方纯 API / 浏览器路线的资格与能力核查。

## 商业产品与其他网站

[感尊淘宝客服产品页](https://www.ganzun.cn/ai-kefu/taobao/)自述能读取买家/商品/订单、发送图片并在后台接待，可作为“本地客户端连接云端智能”的产品例子，未独立验收。ChatGPT-On-CS、闪回、爱嘉也提供产品/演示线索。

若选付费桥接，需要实际核对：是否能将原始买家消息与图片转发到自有 HTTPS 服务，是否有指定会话的 send_text/send_image，是否支持分钟后主动发送与消息回执，能否保留现有 Agent 而不被迫使用其同步问答引擎。仅支持自定义模型 API 地址不够。价格与授权未取得可靠报价，本次不猜测。

部分开发者社区文章将“所有电商均无官方 API”或“CDP 永不受风控影响”作为结论；未找到足够官方依据，不采纳。AI PAAS 和客服 MCP 文档存在也不能反推已经开放整套外部 Agent 消息通道。

## 接入形态与下一步

```mermaid
flowchart LR
    B[淘宝买家] <--> Q[已登录的千牛客户端]
    Q <--> L[本地连接器：身份、收发、回执]
    L <-->|出站 HTTPS 连接| S[现有云服务：inbox / outbox]
    S --> A[客服 Agent 与后台找书任务]
    A --> S
```

本地连接器只负责渠道，不理解找书业务，也不直接调用模型。它主动连接云端，避免要求家庭电脑开放公网端口。云端找书继续并行；单个客户端的切换会话、剪贴板和发送动作串行执行。相同文字的两条消息不能按正文合并；同一发送结果未知时先核对而非盲目重发。

特别验证异步出站：买家发消息 → Agent 先答复 → 切换到另一位买家 → 后台完成 → 正确定位原买家 → 发真实确认图。只测试当前窗口的即时文字回复，无法证明找书闭环可用。

验证顺序：

1. 核查官方控制台的当前身份和权限，不提交申请或购买。
2. 本机千牛只读探测版本、无障碍树、稳定店铺/买家/消息标识与可用调试入口。
3. 用明确测试买家先验证文字、图片和切换会话后的定向发送，确认真实送达与回显去重。
4. 接上已有 inbox/outbox，验证两位买家并发、延迟通知、断线重连、历史重放、重复消息与人工输入不被覆盖。
5. 再接真实付款核验。客服通道不自动授予订单查询权限，客户文字“已付款”和客户端通知均须按可信程度核查；实际付款关联到本店订单与事项后才能交付链接。

本地千牛必须保持可用的登录和交互会话；桌面锁屏、睡眠、升级与登录失效的行为需要实测。现有 Linux 云服务可以保留，但不等于能原样承载 Windows 千牛 GUI。没有额外付费或电脑常开承诺前，不把此路线描述为零成本全天候部署。
