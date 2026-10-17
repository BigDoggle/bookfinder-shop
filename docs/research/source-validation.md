# 书源验证结论

截至 2026-10-17 的本机实测；用于确定适配器优先级，不保证站点今后持续可用。书目命中、链接解析、收到文件和内容验收分别判断。

## 样本结果

| 样本 | 实际结果 | 文件位置（相对项目根） |
| --- | --- | --- |
| 天津大学《化工原理》第四版上册 | 账号 EAPI 取链接，requests 下载并核验，440 页 | `var/artifacts/pdf/化工原理_第四版_上册.pdf` |
| 同书下册 | 相同链路，393 页 | `var/artifacts/pdf/化工原理_第四版_下册.pdf` |
| Advanced Introduction to Legal Reasoning | Anna 免费浏览器路线、libgen-mcp 均下载成功；同一 MD5，196 页 | `var/artifacts/pdf/Advanced_Introduction_to_Legal_Reasoning.pdf` |
| Artificial Intelligence: Legal Issues, Policy, and Practical Strategies | 已下载并检查完整 EPUB（37 个 spine 资源），未验证到原生完整 PDF | `var/artifacts/epub/Artificial_Intelligence_Legal_Issues_Policy_and_Practical_Strategies.epub` |
| Research Handbook on Intellectual Property Licensing, Second Edition | 未验证到目标第二版完整文件；2013 年旧版、导言和章节均不算成功 | 无交付文件 |
| 马工程《国际组织》第二版 | Z-Library 账号路线下载，285 页，用户已阅读验收通过 | `var/artifacts/pdf/国际组织_第二版.pdf` |

出版与电子版标识分别核对：《化工原理》上册 ISBN 9787040592849，下册 9787040604245；《国际组织》第二版 ISBN 9787040500974。下载文件的 SHA-256 与体积清单见 [artifacts.json](evidence/artifacts.json)。

## 可用入口与边界

| 入口 | 已验证的方式 | 限制与定位 |
| --- | --- | --- |
| Z-Library | 独立 Python 原型调用账号 EAPI，获得临时地址后由 requests 传文件 | 非官方稳定性承诺；本次观测账号日额度 10，未证明能支持每天 50 个不同文件；不能把成功归功于原版 zlibrary-mcp |
| Anna 免费慢速 | 浏览器匿名同源检索，沿正常页面等待后获取地址，再 HTTP 下载 | Legal Reasoning 完整成功；独立脚本检索曾 403。《国际组织》该路线两次中断，未算下载成功 |
| libgen-mcp | 官方 v2.2.1 二进制，经 stdio 列工具、搜索、下载 | Legal Reasoning 完整下载成功；不是 Z-Library 独立适配器；Anna 的 IPFS/会员接口与免费慢速网页不同 |
| 高教社书目 | 浏览器同源查询与详情解析 | 搜索、分页、详情可用，只证实书目元数据，未证实全文 |

Z-Library 的 503 曾返回浏览器验证页；匿名查询可用不代表匿名文件配额可用。账号链路中还观察到 416、临时地址 410 和传输中断。HTTP 200 也可能是 HTML 限额页，必须验文件，不能只判断状态码。

Anna 曾宣称 `Accept-Ranges: bytes`，实际续传返回 200。实验明确拒绝将完整响应追加到旧片段；该失败不意味着没有书，也不意味着另一条路线已成功。无可靠续传契约时重新获取链接并完整重传。

同 MD5 的跨渠道文件是下载路线备份，不是独立版本证据。配额、排队和签名链接时效需在每次任务中处理，禁止用历史成功推断实时可用。

## 未成立或仅部分成立的渠道

- CNOA：非目标对照文件仅核验到 PDF 响应头，搜索稳定性不足，未跑通完整目标文件。
- WeLib：搜索验证未完成；夸克：合集线索需登录，按用户选择暂未继续。
- Internet Archive：本次目标精确查询未命中，不扩大为整个站点无该书。
- OAPEN、DOAB：本机请求曾 403；Google Books 曾 429；Open Library 只有书目证据。
- 出版社、大学存储库中找到的试读、导言和章节是排除样本，未计入整书成功数。

## 复核入口

关键证据：[化工原理账号下载](evidence/pdf-tests/chemical-authenticated-download.json)、[英文书内容检查](evidence/pdf-tests/english-book-content-review.json)、[Anna 下载](evidence/pdf-tests/reasoning-anna-download.json)、[国际组织最终验收](evidence/pdf-tests/international-organizations-content-review.json)、[MCP 下载](evidence/open-source-tests/libgen-mcp-download.json)。更早失败尝试保留于同目录，当前判断以本报告和最终验收为准。

浏览器和文件缓存不是服务接口。正式实现应提炼统一适配器、任务和文件记录，不能直接把实验脚本当成商铺后台。
