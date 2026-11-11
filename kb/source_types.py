"""Source modules are a UI/catalog concept; channels are replaceable collectors.

To add a feed-compatible category, register one SourceType and a collector using
FeedCollector. A source with different transport/storage (e.g. WeChat) implements
SourceCollector independently. Pipeline/search code does not dispatch on modules.
"""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class SourceType:
    id: str
    label: str
    description: str
    channels: tuple[str, ...]
    manager: str = 'feeds'
    icon: str = 'rss'
    interval_minutes: int = 360
    url_hint: str = '输入 RSS / Atom 订阅地址'
    note: str = '读取订阅中当前提供的内容；不能保证补齐订阅之前的全部历史。'
    adapter: str = 'rss'
    # 这一类来源有没有可以轮询的源。False = 内容由人逐条投进来(手动收录,见
    # `kb/feeds/grab.py`),crawl 阶段对它空转;它照旧走后半条链(导出 → 索引 → 提取),
    # 所以照旧出现在同步中心的通道里。
    pollable: bool = True
    # 下面两位是两个不同的问题,不是一个许可位的两种说法(在 social 上分叉;混成一个,
    # 一边静默覆盖、一边静默收走出路)。
    # ①这一类条目的正文,该不该由通用的 HTTP + 正文提取器去它 `url` 指向的那一页上取。
    #   判据函数 `permits_link_body` / `link_body_sql`。
    body_from_link: bool = False
    # ②这一行的 `url` 指向的是不是它自己的原文。判据函数 `permits_origin_body` /
    #   `origin_body_sql`。默认 False:新增来源没想清楚之前不许可(漏报只是那颗
    #   「重新抓一次」不露面,误报是静默覆盖正文、不可恢复)。
    url_is_origin: bool = False


SOURCE_TYPES = {
    'wechat': SourceType('wechat', '公众号', '关注的公众号文章',
                         ('wechat_oa', 'wechat_local'), manager='wechat', icon='chat',
                         url_is_origin=True),
    # 大V观点:这两位唯一分叉的一类。推文的 `url` 是它自己的永久链接(`url_is_origin=True`,
    # 「重新抓一次」走 X 专用的 `grab.grab()` 取回它本人);通用提取器对 x.com 提不出东西
    # (`body_from_link=False`:不进补抓队列、也没有浏览器采集入口)。
    'social': SourceType('social', '大V观点', '关注的人，此刻的想法。', ('social',),
                         icon='chat', interval_minutes=1440, url_is_origin=True,
                         url_hint='输入 X / Twitter 账号主页，或其他社交媒体的 RSS 地址',
                         note='每一档取法要准备的东西不同。为单个账号填的专用订阅链接，'
                              '优先于任何通道。',
                         adapter='social'),
    'rss': SourceType('rss', 'RSS', '让值得读的文章，自己来到这里。', ('rss',),
                      body_from_link=True, url_is_origin=True),
    # YouTube:两位都不开。①正文是视频转录稿,`url` 后面是播放页,通用提取器拿到的是简介
    # 和推荐列表,补抓一次就把转录稿整篇换掉,不可逆(见 `docs/decisions/browser-capture.md`)。
    # ②播放页上没有它的正文,「拿这个 `url` 重抓一次」换回来的也不是这篇转录稿。
    'youtube': SourceType('youtube', 'YouTube', '频道更新先排名，只处理值得读的视频。',
                         ('youtube',), icon='paper', interval_minutes=1440,
                         url_hint='输入 YouTube 的 /channel/UC… 或 /@频道名 主页',
                         note='只对候选榜入选的视频花算力，英文内容翻译为中文。',
                         adapter='youtube'),
    # 简报:RSS 只给期号,内容在每期的汇总页上。独立成一类是因为它只能两跳(期号从
    # RSS 拿、正文从落地页拿),走的是预取,见 `kb.feeds.digest`。
    'digest': SourceType('digest', '简报', '每期一个汇总页，里面是几十条带外链的简讯。',
                         ('digest',), icon='paper', interval_minutes=720,
                         # 这一行渲染在「添加订阅」弹窗的链接输入框下面,而填进去的
                         # 确实是一个 RSS 地址,所以「和普通 RSS 不是一条路」得写在这儿。
                         url_hint='输入简报的 RSS 地址。这一类和普通 RSS 不是一条路：那种 feed '
                                  '一条就是一篇文章，而这类只给期号、不带正文，正文由我们去每期'
                                  '页面把几十条简讯逐条拆出来 —— 适合 TLDR AI 这类聚合简报；'
                                  '一条一篇的普通 feed 请加到「RSS」那一类。',
                         # 这几个字段全部经 `textContent` 落地,不许写 markdown。
                         note='标着「赞助」的那些不收。正文就是简报自己写的摘要，不要开'
                              '「补抓原文」——那个外链指向的是别人家的文章，抓回来就不是'
                              '这条简讯了。',
                         adapter='digest'),
    # 网页专栏:没有 feed 的站点走这条路,解析列表页。独立成一类而不塞进 rss:解析页面
    # 还会坏在对方改版(要人去适配),混在一起会带着 rss 那条线的状态和定时抖。
    'web': SourceType('web', '网页专栏', '没有订阅源的站点，靠解析列表页跟踪。',
                      ('web',), icon='paper', interval_minutes=720,
                      url_hint='输入站点的文章列表页地址（例如 news / blog 首页）',
                      note='正文建议打开「补抓原文」去文章页取。站点改版时这条订阅会'
                           '报错，而不是静静地变成「今天没有新文章」。',
                      adapter='page', body_from_link=True, url_is_origin=True),
    # 手动收录:没有可轮询的源,内容在用户给出链接的那一刻就抓好入库了
    # (`kb/feeds/grab.py`),所以 `pollable=False`、`adapter='manual'`(刻意不在
    # `fetching.ADAPTERS` 里:哪条路漏了跳过 crawl,报出来的是说得清的 KeyError,而
    # 不是拿假地址去发 HTTP)。其余和别的 feed 类来源一样,由 `feed_types()` 派生。
    'inbox': SourceType('inbox', '手动收录', '看到就存：给一个链接，内容抓进知识库。',
                        ('inbox',), icon='box', interval_minutes=1440,
                        url_hint='粘贴文章或推文链接，回车存入',
                        note='这一类不轮询：你给一个链接，正文当场抓好写进知识库。'
                             '抓不到正文的不会入库，重试一次的代价只是再抓一遍。',
                        adapter='manual', pollable=False, body_from_link=True,
                        url_is_origin=True),
}


def permits_link_body(kind: str) -> bool:
    """问题①:这一类条目的正文,该不该由通用的 HTTP + 正文提取器去它外链那一页上取。

    管的是那条通用路:补抓队列、采集期直取、浏览器采集准入、存量复查、「补抓原文」开关,
    以及「从浏览器采集」「手动补正文」两条人工出口(共用这一道闸,不许一颗开一颗关)。
    写库的 UPDATE 用 `link_body_sql`;禁掉时的理由走 `link_body_refusal`。

    它不是「这一行的正文许不许改」的总闸(那是问题②,两者在 social 上分叉)。新增来源
    默认 False,要开先想清楚那一页上的内容是不是这条条目本身:接错一处就是正文被另一篇
    顶掉,不可恢复(简报的 `url` 指向别人家的文章,见 `docs/decisions/digest.md`)。
    """
    source = SOURCE_TYPES.get(kind)
    return bool(source and source.body_from_link)


#: 不许可的那几类各自为什么不许可 —— 一句人读得懂、据以换一条路走的话。判据不在这里
#: (只有 `permits_link_body` 一份),许可的一律空串。
_LINK_BODY_REFUSALS = {
    'social': '大V观点的正文走 X 专用接口取：通用提取器对 x.com 提不出东西，'
              '拿那一页的文字替换只会把推文正文写坏',
    'youtube': 'YouTube 这一类的正文是视频转录稿，而链接后面那一页是播放页——'
               '从那儿读回来的简介和推荐列表会把整篇转录稿换掉，换不回来',
    'digest': '简报条目的链接指向被这条简讯引用的第三方文章，不是简讯本身',
    'wechat': '公众号的正文直接来自本机绿泡泡库，不从链接后面那一页取',
}


def link_body_refusal(kind: str) -> str:
    """许可就空串,不许可就给那句话(空串 ⇔ `permits_link_body` 为真)。没登记的新来源
    也必须答得出一句(走兜底):返回空串等于告诉界面「可以点」。"""
    if permits_link_body(kind):
        return ''
    return (_LINK_BODY_REFUSALS.get(kind)
            or '这一类来源的正文不允许被原文链接后面那一页替换')


def permits_origin_body(kind: str) -> bool:
    """问题②:这一行的 `url` 指向的是不是它自己的原文。

    是 ⇒ 「拿这个 `url` 重抓一次、换掉正文」换的还是这条内容本身;不是(简报)⇒ 拒。
    落点是人工重抓那条路(`grab_api._recover`、`grab_store.known`),写库用
    `origin_body_sql`。默认 False:漏报只是按钮不露面,误报是静默覆盖成另一篇、不可恢复。
    """
    source = SOURCE_TYPES.get(kind)
    return bool(source and source.url_is_origin)


def feed_types():
    return {k: v for k, v in SOURCE_TYPES.items() if v.manager == 'feeds'}


def _kinds_sql(item: str, flag: str) -> str:
    """把 `SourceType` 上某一位渲染成 `<表>.kind IN (...)`;全 False 时给 `kind IN (NULL)`
    (恒不成立 = 谁都不许可)。判据取 `SOURCE_TYPES` 全集,不过 `feed_types()`:问的是
    `feed_items` 里哪些 kind 许可,跟那一类由谁管理无关。"""
    kinds = ','.join(f"'{kind}'" for kind, spec in SOURCE_TYPES.items()
                     if getattr(spec, flag)) or 'NULL'
    return f'{item}.kind IN ({kinds})'


def link_body_sql(item: str = 'feed_items') -> str:
    """问题①的 SQL 形状。凡是要改写 `feed_items.body`、而内容来自对这一行 `url` 发的那次
    通用抓取的 UPDATE,都把它拼进自己的 WHERE(`fulltext._save`、`browser_capture.save`、
    `fulltext._eligible`);内容来自「`url` 指向的它自己」的用 `origin_body_sql`。闸放在
    写语句里,不靠各入口记得调 `permits_link_body()`。

    `item` 是表名或别名,只接内部写死的取值,不接外部输入(`origin_body_sql` 同)。
    """
    return _kinds_sql(item, 'body_from_link')


def origin_body_sql(item: str = 'feed_items') -> str:
    """问题②的 SQL 形状。凡是要改写 `feed_items.body`、而内容是拿这一行 `url` 重抓它本人
    取回来的 UPDATE,都把它拼进自己的 WHERE(`grab_store.replace`、
    `x_article_backfill.apply_one`)。"""
    return _kinds_sql(item, 'url_is_origin')


def catalog():
    return [asdict(s) for s in SOURCE_TYPES.values()]
