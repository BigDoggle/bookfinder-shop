# Azure 候选地域网络初筛

测试日期：2026-10-24。范围：公开 HTTPS 入口与匿名接口；未创建 Azure 资源，未提交账号、密码、Cookie、API Key 或临时下载地址。

## 结论

优先把日本东部作为自有实例验证候选，韩国中部作为备选。这是网络初筛排序；后续已查询的虚拟机配额、规格限制和数据库能力见 [Azure 资源核查](azure-resource-check.md)。尚未验证实际实例创建、完整下载或网盘上传。

学生订阅的地域策略目前允许：`japaneast`、`koreacentral`、`malaysiawest`、`centralindia`、`uaenorth`。新加坡、香港不在白名单。

## 测试来源与方法

- 使用 Globalping 公共 API，执行 16 组测量，共 96 次探针 HTTPS 请求。
- 日本：东京 1 个探针，ASN 8075 / Microsoft，标签 `azure-japaneast`。
- 韩国：首尔 2 个探针，ASN 8075 / Microsoft，标签 `azure-koreacentral`。
- 其余样本：吉隆坡、浦那、迪拜各 1 个普通网络探针。它们不是 Azure 探针，不能代表相应 Azure 地域。
- 后续测量复用首组探针；关键入口与 EAPI 进行了两轮查询。探针记录的 HTTP 耗时不等于文件下载速度，也不代表长期稳定性。
- 探针位置和网络身份来自 Globalping 元数据，未独立核验其宿主机；没有复现我们未来实例的实际公网 IP 和网络配置。

官方 API 文档：https://github.com/jsdelivr/globalping/blob/master/public/v1/spec.yaml

## 日本与韩国的结果

| 检查项 | Azure 日本东部探针 | Azure 韩国中部探针 | 说明 |
| --- | --- | --- | --- |
| `zh.z-library.biz/` | 503，浏览器检查页 | 503，浏览器检查页 | HTTPS 连接成功；网页访问受验证限制 |
| `/eapi/user/profile` | 400，要求登录的 JSON；344–376ms | 400，要求登录的 JSON；626–650ms | 匿名请求到达 EAPI；未测试登录、搜索或下载 |
| `annas-archive.gl/` | 200；3392–3595ms | 200；1180–3400ms | 返回书库首页；不等于搜索、下载成功 |
| Anna `/search` | 302 后跟随到 403 DDoS-Guard | 302 后跟随到 403 DDoS-Guard | 搜索受验证限制；不是连接超时 |
| `pan.baidu.com/` | 200；524–564ms | 200；303–698ms | 仅网盘首页，未验证上传、分享 |
| `openapi.baidu.com/` | 200 | 200 | 返回脚本跳转页，仅证明入口有响应 |
| `github.com/`、`pypi.org/simple/` | 200 | 200 | 未测试所有发布附件、依赖文件或镜像层 |
| Docker Registry `/v2/` | 401，要求认证 | 401，要求认证 | Registry 入口可达，未完成镜像拉取 |
| OpenAI `/v1/models`、DeepSeek `/models` | 401，缺少认证 | 401，缺少认证 | 仅网络检查，未选择供应商或测试模型调用 |

Z-Library EAPI 的两轮匿名响应均为 `success: 0` 与要求登录的错误。它与首页返回 503 的访问路径不同，不能只凭首页状态否定接口的网络可达性。

## 其他地域样本

- 吉隆坡：Z-Library EAPI 可达；Anna 返回 `Private IP ranges are not allowed.`，属于探针防护限制，原因未进一步确认，不能断言整个马来西亚或 Azure 马来西亚西部不可访问。
- 浦那：Z-Library EAPI、Anna 首页可达；百度 OpenAPI 本轮出现 `ECONNRESET`，网盘首页两轮均返回 200。
- 迪拜：所测主要入口均有响应；网盘首页耗时 1561–1824ms。不是 Azure 阿联酋北部的直接测试。

## 正式选地域前仍需验证

1. 目标地域可创建免费规格虚拟机，以及免费规格托管 PostgreSQL。
2. 在自有实例上，按正式适配器验证账号登录、搜索、获取下载地址、完整文件下载和续传。
3. 验证实际文件下载域名；本次匿名检查无法取得未来使用的动态下载地址。
4. 验证百度网盘授权、真实上传和分享，以及最终选择的模型 API。
5. 实测国内使用者到应用的连接，与应用到数据库的连接；本次是出站初筛。

原始证据保存在 `var/runs/deployment-research/network/`：`probes.json`、两份 `measurements*.json`、各项 `*-result.json`。其中只有公开请求和匿名响应，未包含业务凭据。
