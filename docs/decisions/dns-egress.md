# 域名解析与出口

管订阅抓取的「地址从哪来、从哪个出口出去」:`kb/feeds/resolve.py`(DoH 解析)、`kb/feeds/egress.py`
(出口配置的唯一口径)、`fetching.public_addresses` / `host_for_lookup` / `open_client`、
`scripts/web_env.sh`(服务进程的环境)、设置里的「出口与解析」面板(`kb/static/js/egress.js`)。

## 硬约束

### 定位与边界

- **本机解析可以是假的,而症状会伪装成对方的问题,所以「连接超时」这句话不许当成结论。** 解析被污染时
  钉出去的 IP 是别人家的地址,TLS 握手原地超时,面板上那句「订阅连接超时,请稍后重试或修改链接」把人指
  向改链接;污染指向 `127.0.0.1` 时则报「未解析到公网地址,已拒绝连接」—— 两句提示同一个病根。同一台
  机器上人工 `curl` 打得开、服务抓不到,先怀疑解析。**只给服务配代理不够,解析必须同时是干净的**(经代理
  去连一个假 IP 通不通,取决于代理软件的嗅探行为,所以随机)。
- **换解析器只换「地址从哪来」这一步,后面那几道一个字都不动**:`is_global` 过滤、空集拒绝、
  `dict.fromkeys` 去重与顺序、调用方钉数字 IP + `Host` + `sni_hostname`。代理和钉 IP 不冲突;污染指向
  内网时 `is_global` 正是把它拒掉的东西,不许以「反正要换解析器了」为由拆掉。
- **这一层默认关**(`KB_FEED_DOH` 空):关着时一次 DoH 请求都不发、解析逐字走 `socket.getaddrinfo`,既有
  的传输层不变量(钉 IP、逐跳重校验、重定向丢验证器、连不上换下一个地址)原样有效。
  `tests/test_feed_transport.py` 是这一层的反向边界,**改它之前先问为什么**。
- **不做「哪些域名走 DoH」的名单。** 污染随时变、形态不止一种,名单会静默过期 —— 漏一个域,症状就又变
  回一句看不出原因的超时。
- **这一层只把「静默超时」换成「说得出原因」**,不治付费墙、关卡页和拒绝代理 IP 的站点。

### 解析(`resolve.py`、`fetching.host_for_lookup`)

- **DoH 这一跳刻意不过 `public_addresses`**:用**主机名**让代理去解析(CONNECT 带主机名),端点域名自己
  被污染也不受影响;出口走 `egress.client_kwargs()` —— 设置里配了代理就显式传,没配才逐字维持
  `trust_env=True`(那条路上 `NO_PROXY` 照旧管得住)。放弃这道 IP 校验没有威胁模型:端点是用户写死的
  常量,不是订阅内容带进来的地址。**反过来钉一边:订阅 URL 本身绝不许绕过 `public_addresses`。**
- **主机名规范化在进查询之前一次做完,两条路共用一份**(`fetching.host_for_lookup`);判据是**翻开关
  不改变结果**,从「能」变成「不能」是回归。**地址字面量一个解析器都不许问**(DoH 会答 NXDOMAIN),
  字面量照旧过 `is_global`。
- **问地址用的名字必须就是连接时敲的那个名字**:名字的编码问 `httpx.URL(f'https://{host}/').raw_host`
  要,不自己 `str.encode('idna')`。后者是 IDNA2003(把 ß 映射成 ss),httpx 走 UTS46/IDNA2008 —— `faß.de`
  一边成 `fass.de`、一边成 `xn--fa-hia.de`,两个不同的域名,结果是查 A 家的地址、敲 B 家的门,证书对不上
  而域名没毛病。纯 ASCII 不被收紧(63 字符以上的标签、`_dmarc` 原样放过)。
- **DoH 的答案当不可信输入解析,判不准一律抛 `Unavailable`,不许返回「确定没有」。**
  - `Status` 只认 0 和 3。
  - **`Answer` 只有「根本没出现」或 null 才算合法的空答案**;出现了但不是列表(`{}`、`""`、`0`、字符串)
    就是答得不对 —— 不许写成 `answer.get('Answer') or []`,那会把假值变成空列表、绕过 `isinstance` 判断。
    **列表里混着不是记录的东西**(`["x"]`)同理,不许逐条跳过。
  - **记录的 `type` 必须是非 bool 的 int**,否则抛;合法整数但不是 1/28(A/AAAA)才 `continue`,CNAME 等
    一律忽略而不是当地址。缺 `type`、`"1"` 会让地址记录数一直是 0、报成「无法解析」;而 `True == 1`、
    `1.0 == 1` 会反过来穿过判断被当成 A 记录。**类型过滤要独立于「data 解析不动」成立**(回归喂「非
    A/AAAA、data 却是合法 IP 串」)。
  - 每条 `data` 必过 `ipaddress.ip_address`,**畸形的那一条跳过**而不带掉整轮;但**有地址记录而每条 data
    都解析不动**是答得不对。
- **两种「答不上」分开说,面板文案各只有一个出处**;合成一档就是把「我这边坏了」说成「你的链接写错了」。
  - `Unavailable`(端点连不上、超时、代理没配、SERVFAIL、答案不是 DNS JSON、答得不对、任一族预算没跑
    完、任一族答不上、**没时间问了**)→ 「域名解析服务不可用,请到设置里的「出口与解析」检查端点与代理」。
  - `Unknown` → `_UNRESOLVED`(「无法解析订阅服务器地址」),和系统解析器报错共用同一句、同一个常量。
    **只有「两个族都拿到明确答案、里面确实没有地址」才是 `Unknown`**(NXDOMAIN;只有 CNAME 没有 A/AAAA
    是正常答案,不是故障)。
  - 顺序是**先看有没有拿到地址**:拿到了就用(哪怕只问到一个族 —— 部分成功不丢,`request` 本来就按顺序
    试、连不上换下一个),一个都没有时才谈够不够格说「没有」。**A 排在 AAAA 前面**(IPv4 可用面更大)。
- **具体原因要带回面板**:HTTP 400、HTTP 301(端点写成了 http://)、响应超限、超时、预算用尽不许长同一
  句话,否则指不到该改什么。响应体有 `MAX_BYTES` 闸。
- **`getaddrinfo` 的 `UnicodeError` 也是「这个名字解析不了」**(单个标签超过 63 字节时 C 层抛的是它,
  **不是** `OSError`),同样落 `_UNRESOLVED`;只接 `OSError` 的话「测一下」冒成 500,抓取那一侧会把一条
  订阅的失败变成整轮崩溃。
- **预算由调用方给,这一层不自带一份**(`seconds`)。只有 `fetching` 的 `remaining()` 知道这一次还剩
  多少、整轮的 `collect_deadline` 有没有更紧;自带一份的后果是单源 20 秒之外再挂上最多 6 × 2 次 HTTP
  往返。`collect_deadline` 照旧管得住它(超了抛 `CollectionBudgetExceeded`,不被包成一次订阅失败)。
- **`KB_FEED_DOH_SECONDS` 配错在用到它的时候报,不在 import 的时候崩**:写成模块级 `float(os.environ…)`
  的话,`=abc` 让 `import kb.feeds.fetching` 直接抛,开关没开也进不去。默认 8 秒。
- **缓存不是优化,是正确性**(`request` 一次最多 6 跳、每跳解析一次,`fulltext` 一轮几十条跑在 3 个线
  程里)。
  - **按域名缓存,不许按 URL** —— 按 URL 会让「每跳都重新解析」这条不变量失效,那正是挡 DNS rebinding
    的东西。
  - TTL 取答案自己给的,夹在 `TTL_MIN` / `TTL_MAX`(60 / 600 秒)之间;**失败一律不进缓存**(一次网络
    抖动不该粘住十分钟)。
  - **缓存的是调用方留下来的那些,不是端点给的原样**(`keep`):被 SSRF 拒掉的答案进了缓存,会把域名
    钉死到 TTL 过期,端点改答公网地址也照旧报「未解析到公网地址」。
  - 锁只锁查和写两下、不锁 HTTP 等待(否则三个工作线程串成一条)。

### 出口配置的口径(`egress.py`)

方向:只存设置、保存即生效、代理也可配。

- **设置优先,环境变量退成兜底。** 这和 `kb.llm` 的 key / base_url **方向相反**(那边环境变量压过文件),
  是知情的:出口是人在页面上随手调的东西,页面说了不算这个入口就是假的。**两个方向各要有一条回归**
  (只钉「设置压过环境」的话,写成「只读设置」也全绿,而容器和 CI 那条路直接失效)。
- **「谁说了算」的口径只有一份**(`egress._effective`):取值、来源分类、出处文案、交给 httpx、合并密码
  位,五处全问它。各判一遍的后果是出处判错,以及代理来自环境变量时 `merge_proxy` 找不到旧值、把密码位
  抹成空串写进 `secrets.json`。
- **所有消费方都过 `egress`,不各判一遍。** shell 不许自己判 `[ -n "$KB_FEED_DOH" ]`(设置里填了、环境
  没填时会打「关」而服务其实开着),`scripts/web_env.sh` 只把 `egress.summary()` 打出来;前端不许自己写
  环境变量名(代理那一族有四个候选),`view()` 把**出处整句**(`where`)给出去,`egress.js` 只负责显示。
- **每次取值都读一遍盘,不在进程里固化**(「保存即生效」的全部实现);**保存要顺手清解析缓存**
  (`invalidate()`),否则旧答案最多再粘 10 分钟,人会以为新端点没生效。
- **地址的形态判据只有一份**(`egress.check_url`),端点和代理共用,只有协议名单不同。**端口显式判
  1..65535**,不靠「`urlsplit` 会不会抛」(`0` 是合法整数它不抛;方括号没闭合当场抛,端口越界要读 `.port`
  才抛)。不判的话坏端口存进 `secrets.json`,下一次抓取在 `httpx.Client(proxy=…)` 抛 `httpx.InvalidURL`
  —— 它不是 `httpx.HTTPError` 的子类,`fetching.request` 接不住,整轮同步 500。
- **判对错走 `check_url`(抛 `BadValue`),显示路径一个字都不许抛**:存量里就是会有坏值,人打开面板正是
  为了改掉它。`fetching.open_client` 把建 client 时的 `InvalidURL` / `ValueError` 翻成 `FeedError`,给
  存量值兜底。
- **「`urlsplit` 没报错」不等于「这份结果能信」**:凡是按结构取东西的地方都过 `egress._parsed`,`_split`
  只回答「会不会抛」。不带协议头的 `me:s3cret@127.0.0.1:7897` 被读成 scheme=`me`、`password=None`,
  `view()` 和 `./kb.sh status` 会把密码原样打出来。
- **拼回 `host[:port]` 只有一份**(`egress._netloc`,`mask_proxy` / `merge_proxy` / `mask_endpoint` 共
  用):**IPv6 要补方括号**(否则回传的值过不了 `check_url`,这个代理底下连端点都改不了);**端口 0 要留
  着**(`if parts.port:` 会让那个不合法的端口从面板上消失,而人正是来改它的)。
- **`mask_endpoint` 一个字都不从原串上剪,只从解析结果的 `hostname[:port]` 重拼**(不拿 `netloc`,里面
  带 `user:pass@`;NextDNS 那类端点的 token 在 path / query 里)。没有协议头的补 `//` 按 netloc 读;**`://`
  之前出现 `@` 或 `:` 的不是协议头**,整条当 netloc 读;拼不出主机名就只打 `MASK`。这个函数存在的理由
  就是别把凭证写进日志。
- **代理只脱敏密码位,主机端口照旧回传**(`user:***@host:port`)—— 整条藏起来的话人改一次端口就得重输
  密码。写回来时:
  - **页面把脱敏值原样交回来 = 这一位没改**(`merge_proxy` 的第一道);不先认出这件事,脱敏值拆不开的
    那几种(无协议头、IPv6)会让人只想改端点却被一条他没动过的代理挡住。
  - **占位符出现在 userinfo 的哪一位都算「这是我们盖的」**:密码位是 MASK(用户名照他交回来的),或整段
    被盖(`***@h`,用户名也从旧值来)。只认前一种的话 `http://***@h:7897` 一路存盘,密码真的变成 `***`。
  - **真的没有旧密码可沿用、或旧值解析不动时拒**(`BadValue`,说清是哪一种),不许把 `***` 猜成空串。
  - **`save()` 必须先 `merge_proxy()` 再 `check()`**,否则存进盘的密码就是 `***`。
- **页面回传的兜底值不落盘。** 页面显示的是生效值,人只改一格、其余原样交回是常态;照单全收会把环境
  变量那份固化进 `secrets.json`,运维再改环境变量不生效而面板上看不出来。
- **保存时先定下这次要写哪几项,再只校验那几项。** 环境变量里的代理本身不合格(没写协议头)时,人只改
  端点、那一格原样交回 —— 它不会落盘,不许因为一起校验把整次保存挡掉。
- **坏值在保存之前拒掉,并带上是哪一项**(`BadValue.field`)。400 的 **`detail` 必须还是一句话**
  (`apiFail` 只认字符串,给对象会被静默换成「保存失败」),字段名单独一个 `field`,前端就地红字;**后端
  没说是哪一项的失败照旧走 toast**。
- **「测一下」用还没保存的值,靠一层 ContextVar 覆盖**(`using()`),**不许用模块级变量**(那会让一次
  测试把正在跑的那轮采集换掉)。覆盖**进出各清一次缓存**(缓存键里没有代理)。**这颗按钮不写盘。**
- **探测走 `fetching.public_addresses`,不另写一份**,否则「测得通、抓不到」成为常态。**端点留空也值得
  测**(走系统解析,正好把本机被污染摆出来)。**`ValueError` 和 `FeedError` 一样是这颗按钮的正常输出**
  (`localhost`、内网地址、`mailto:`、带空格或超长的串在 `normalize_url` 抛的是它),照原样摆给人看,
  不许冒成 500。回归 `tests/test_egress_api.py`。
- **预设端点名单归协议那一侧**(`resolve.JSON_API_PRESETS`),页面通过 `view()['presets']` 拿,
  **`egress.js` 里一个地址都不许写死**。判据不是「这家有没有 DoH」,是**它认不认 `_read` 发的那种请求**
  (`?name=&type=` 加 `accept: application/dns-json`);只认 RFC8484 wireformat 的端点(如
  `https://doh.opendns.com/dns-query`)路径长得一样,保存后下一次抓取当场 HTTP 400。
- **「留空 = 关」照「环境变量里有没有可回落的值」说话**(`view()` 的 `fallbacks`),**不照「现在生效的
  那份来自哪」**(`sources`)—— 两层都有时后者是 `'settings'`,占位符写「留空 = 关」,人清空保存后端点立刻
  被环境变量回填。秒数那一格给的是 `seconds_when_cleared`(清空之后真正会用的那个数;输入框只有 84px,
  放不下一句话)。

### 面板(`egress.js`)

- **页面没读到配置之前,一个写请求都不许发出去**(`egressLoaded`,闸门挂在 `saveEgress` / `probeEgress`
  的第一行,不只挂在按钮的 `disabled` 上)。空表单发出去**不是「什么都没改」而是「清空」**:后端按「空串
  = 清掉这一项」办,三项都空就删掉 `secrets.json` 里整段 `egress`,而 toast 说「已保存」。**读取失败要保持
  闸着并给一颗「重试」**;**晚到的那次 GET 不许回填**(`egressRun`)。这道闸**只在页面上**:后端分不开
  「人要清空」和「页面还没读到」,而清空是真要支持的(那就是「关掉」)。
- **读 400 的 body 要先 `clone()` 再交给 `apiFail`**(它里面那下 `r.text()` 会把 body 消费掉),否则
  `field` 永远为空、红字落不到框下面。
- **弹窗标记由 `egress.js` 现建**,所以要自己往 `overlayClosers` 里报名(漏了是焦点被陷在弹窗里出不
  来);`workspace.js` 的 MutationObserver 只盯页面初始那批 `.modal-mask`,所以这个弹窗只能**建了就
  append、关了就 remove**,不能靠切 `display`。
- 回归 `tests/egress_panel_probe.mjs`(判据是一个请求都没发出去,不是按钮灰着)。

### 服务进程的环境(`scripts/web_env.sh`)

- **起服务那条命令必须把「出口」这一族环境变量透传进去**(`build_web_env`,由 `kb.sh` source)。
  `KB_FEED_DOH` 是**硬需求**(不透传服务里永远读不到,那一层等于没有开关);代理那几个是**让出口变显
  式** —— 别把理由记成「否则就没有出口」:macOS 上 httpx 的 `trust_env` 走 `urllib.request.getproxies()`
  读系统代理,`env -i` 清光环境照旧拿得到;**Linux / 容器 / CI 上它只看环境变量**,那里才真的断。
- **名单只有一份**:装依赖那一步(`web_prepare_env`)和起服务那一行共用,谁再手写第二遍循环就会复发
  「只补了一处」。**只透传出口这一族,不是整份 `KB_*`** —— `KB_DATA_DIR` 放进来会静默换掉服务读的那个库。
- **空值不许透传**:服务进程的环境只该有真正配过的东西(理由**不是**「httpx 把空值当成配了代理」,
  `getproxies_environment()` 跳过空值)。`WEB_ENV` 那段不用 `mapfile`(macOS 自带 bash 3.2)。
- **起服务 / 看状态那几行报的是「跑着的那个进程在用什么」**,不是当前 shell(`service_env`,拿
  `ps eww -p <pid>` 读):服务可能是几天前在另一个终端起的,按当前 shell 算会精确地反掉。**读不到那个
  进程的环境时不许退回当前 shell**,打一行「只按设置文件算」。不带 pid 调 = 刚用 `WEB_ENV` 起起来的那
  一下。内容全在 Python 里(`egress.summary()`),shell 只负责打出来。
- **配了端点却一个代理都探不到时打一行提示,提示而不代劳。** 判据是真探测
  (`urllib.request.getproxies()`),不是「环境变量里有没有」(macOS 上是误报)。**`getproxies()` 里的
  `no` 键不是代理**(只设了 `NO_PROXY` 的机器正是最该看见提示的);**探到的值也要脱敏**(这一行要落盘)。
- **状态行里代理那一行和端点开没开无关**(「端点关、代理在环境变量里」最常见);反过来,「DoH 端点在墙
  外时…」那句警告只在端点开着时打。
- **`code_stale` 要把被 source 的 `.sh` 也算进去**:「`scripts/` 每次都是新起的子进程」只对 `.py` 成立,
  被 source 的 shell 文件决定服务进程拿到哪一份环境。
- **容器那条路不经过 `kb.sh`**(`docker/entrypoint.py` 直接起 `kb-web`),出口变量要写进 `compose.yaml`
  的 `environment`。
- **测试进程里继承来的功能开关要在 `tests/__init__.py` 清掉**(`FEATURE_ENV`,名单显式,`KB_DATA_DIR`
  必须留着),不是只在 `tests.tiers`(`python -m unittest tests.xxx` 不经过 tiers)。不清的话带着
  `KB_FEED_DOH` 跑,既有传输 / 预算 / 准入用例成片红,看起来像整条抓取链被改坏了。
- 回归 `tests/test_feed_resolve.py`、`tests/test_feed_egress.py`、`tests/test_egress_env.py`(source 真正
  那一份脚本)、`tests/test_tiers.py`。

### 知情的取舍

- **`Unavailable` 照旧扣 `fulltext_tries`。** 更对的做法是不扣,但那要给 `fulltext._fail` 加一档、牵动
  `queued_sql` 那组硬约束,是另一块的事;眼下的兜底是「配了 DoH 却没有代理时起服务说一句」。
- **`HTTP_PROXY` / `http_proxy` 不进 `ENV_PROXY`**:它管不着 https 这一跳,收进名单等于在面板上报一个
  用不上的代理。代价是它在面板上没有出处,所以状态行补一句:设置里没配而 `getproxies()` 探到了什么,就按
  协议逐项陈述(`http 走 …`),不替 httpx 断言哪一跳走谁。
