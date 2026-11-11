# -*- coding: utf-8 -*-
"""X 采集通道:同一批账号,四条互斥的取法。选哪条是一个设置。

**硬约束在 `docs/decisions/x-channels.md` 第一节 —— 改这块之前先读那一份。**

| 通道 | 用谁的身份读 X | 要准备什么 | 边界精度 |
|---|---|---|---|
| `feedgrab`| 一份 X cookie    | 装 feedgrab + 跑一次 login | 天 |
| `browser` | 你自己的登录态   | 在独立 profile 里登录一次 | 分钟 |
| `attach`  | 你自己的登录态   | 在日常浏览器里开一次调试开关 | 分钟 |
| `guest`   | 谁的也不用       | 什么都不用准备              | 分钟 |

- `guest`(`x_guest`)完全不登录:不起浏览器、不碰任何账号或 cookie,跟前三条只共用入库那一段。
- `browser` 自己起一个独立 profile 的无头 Chrome;`attach` 直连用户日常那个浏览器(只在它
  开着、而且开了远程调试时能用,见 `kb/feeds/cdp_attach.py`)。
- 默认是 `guest`。存量库里没存过这个键、而独立 profile 里真登录成功过 X 的照旧是 `browser`
  (`unsaved_default`),不许被静默换档。
- 通道只管「没填专用订阅链接的那些 X 账号」:填了 `feed_url` 的订阅和非 X 的 social 订阅照旧
  走 HTTP(见 `registry.uses_channel`)。
- 非 HTTP 通道不走 `fetch_source` 那套 endpoint / etag / 公网校验,而是在采集阶段开始时整批
  预取一次、再按订阅各取自己那份(同一个浏览器 profile 同时只能被一个实例打开)。
- 退役的通道名(`bridge`)留成别名(`_RETIRED`):认不出存量设置里的旧名字就会静默换掉用户
  选的取法。口径只有 `resolve()` 一份,所有读设置的地方都过它。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from kb import config
from kb.feeds.x_cdp import has_login_footprint, has_x_session
from kb.source_types import feed_types

FEEDGRAB, BROWSER, ATTACH, GUEST = 'feedgrab', 'browser', 'attach', 'guest'
DEFAULT = GUEST
CHANNELS = (BROWSER, ATTACH, FEEDGRAB, GUEST)
LABELS = {
    FEEDGRAB: 'feedgrab(cookie)',
    BROWSER: '独立 profile 的登录态',
    ATTACH: '我日常用的浏览器',
    GUEST: '不登录',
}
HINTS = {
    FEEDGRAB: '用一份 X cookie 调 X 自己的接口。建议用小号:拿 cookie 抓取违反 X 服务条款,'
              '账号有被限制的可能。',
    # 每一档的说明都要能单独读懂,不许写「风险同上」:面板上的顺序由 `CHANNELS` 定,会变。
    BROWSER: '在一个独立浏览器 profile 里登录一次,之后无头复用这份登录态。'
             '用的是你自己那个账号:拿登录态抓取违反 X 服务条款,'
             '这个号有被限制的可能。',
    ATTACH: '直连你正在用的那个 Chrome/Edge,用它里面现成的登录态,不必再登录一次。'
            '要先在那个浏览器里开一次远程调试开关 —— 开着的时候本机任何程序都能'
            '连上它(连同里面所有站点的登录态)。那一勾是持久的,关掉浏览器只是'
            '停掉这一次监听、不等于撤销:不想留着就回 '
            'chrome://inspect/#remote-debugging 把它取消掉。'
            '只在它开着时能抓,而且每次连接都要你点一下「允许」。'
            '用的也是你自己那个账号:拿登录态抓取违反 X 服务条款,'
            '这个号有被限制的可能。',
    GUEST: '不用任何 X 账号、cookie 或浏览器,没有账号可封。时间线和长文经 FxTwitter 公开接口读'
           '(第三方公共服务,账号名和推文地址会发给它);它问不到时改读 X 未登录主页,'
           '但那里只露最新几条,发得勤的号这一轮会读不全。'
           '两头都不可用就下一轮自动重试,不会换去走要登录的路。',
}
# 退役名 → 现用名,一个都不许删。`bridge` 落到它删掉那时的默认档(独立 profile),不跟着
# `DEFAULT` 走:存着的值读出来要和升级前同义。
_RETIRED: dict[str, str] = {'bridge': BROWSER}

# 浏览器 profile 和 feedgrab 的工作目录都放在 data/ 下:它们装着登录态,
# 跟着数据目录走(KB_DATA_DIR 指到别处时一起搬),不进版本库。
def browser_profile():
    return config.data_dir() / 'x-browser-profile'


def feedgrab_home():
    return config.data_dir() / 'x-feedgrab'


# 这一轮预取的结果。collect 在起线程池**之前**填好,之后只读 —— 所以读侧
# 不用加锁;写侧仍然上锁,因为日报那条路可能和面板上的手动同步前后脚进来。
_harvest: dict[str, dict] = {}
_lock = threading.Lock()


def resolve(name: str) -> str:
    """把设置里存的名字翻成现用通道名。认不出来的退回默认。"""
    value = (name or '').strip()
    value = _RETIRED.get(value, value)
    return value if value in CHANNELS else DEFAULT


def unsaved_default() -> tuple[str, bool]:
    """设置里没存过 `x_channel` 时落哪一档,和这个结论能不能存下来(`registry.get_settings` 只走这里)。

    登录过、却从没存过通道的存量库一直靠缺省值跑在 `browser` 上,所以判据是独立 profile 里
    真有 X 的会话 cookie(`x_cdp.has_x_session`),不是 Cookies 文件在不在;没有的落 `guest`。

    第二项是「结论确定」:确定的由调用方存进设置,之后照存着的读;cookie 库读不了(None)
    就不固化,这一次照旧按 `browser` 读,下一次再判。存过的值不经这里。
    """
    session = has_x_session(browser_profile())
    if session is None:
        return BROWSER, False
    return (BROWSER if session else DEFAULT), True


def label(name: str) -> str:
    """人话名字。退役名也要翻得出来 —— 历史运行记录里写着的可能正是它。"""
    return LABELS.get(resolve(name), name or DEFAULT)


def channel_of(settings: dict) -> str:
    return resolve(settings.get('x_channel', DEFAULT))


def config_of(settings: dict) -> dict:
    """这一份设置里动作真正会用到的那几项,也就是它的身份。

    面板把它眼前那一份一起发在动作请求里,动作端点各自核对一次(`intake_api._x_act`):
    「我按的这颗按钮,跑的是不是我正看着的这一份」只能在服务端回答。

    口径只有这一处:通道名过 `resolve`,两条路径去掉首尾空白。只算动作会用到的那几项,
    不算整份设置 —— 否则改个无关开关就会被这边拒绝。
    """
    return {'x_channel': channel_of(settings),
            'x_feedgrab_bin': (settings.get('x_feedgrab_bin') or '').strip(),
            'x_chrome_path': (settings.get('x_chrome_path') or '').strip()}


def supports_channels(kind: str) -> bool:
    """只有 social(X)这一类有通道可选。"""
    return feed_types()[kind].adapter == 'social'


def validate(settings: dict) -> None:
    """保存设置时的校验。抛 ValueError,文案直接给用户。"""
    channel = settings.get('x_channel', DEFAULT)
    if (channel or DEFAULT) not in CHANNELS and channel not in _RETIRED:
        raise ValueError(f'不认识的 X 采集通道:{channel}')
    for key in ('x_feedgrab_bin', 'x_chrome_path'):
        value = settings.get(key) or ''
        if value and not isinstance(value, str):
            raise ValueError('可执行文件路径要填成一行文本')
        if value and not os.path.isabs(value):
            raise ValueError('请填写可执行文件的绝对路径')


# ── 水位(按推文时间定边界)──────────────────────────────────────────────────
#
# 存在 `subscriptions.config` 这个 JSON 列里,每条订阅各一份。浏览器精度到分钟、feedgrab 到
# 天,所以分开两个键存:混用的话会拿一个带时分的值去填只认日期的 `X_USER_TWEETS_SINCE`。


# `attach` 和 `browser` 共用一个键:读的是同一个时间线、同一个 `<time datetime>`,精度和语义
# 相同,分开存只会让换通道时白白重抓一遍历史。
_WATER_KEY = {BROWSER: 'x_watermark_browser', ATTACH: 'x_watermark_browser',
              FEEDGRAB: 'x_watermark_feedgrab', GUEST: 'x_watermark_guest'}


def _config(source: dict) -> dict:
    try:
        value = json.loads(source.get('config') or '{}')
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def watermark(source: dict, channel: str) -> str:
    return str(_config(source).get(_WATER_KEY.get(channel, ''), '') or '')


def watermark_patch(channel: str, value: str) -> dict:
    """这条通道要写进 `subscriptions.config` 的那一个键。空值 = 什么都不要改。

    返回补丁而不是直接写盘:水位必须和条目在同一个事务里提交(`sync._save_result`),否则
    `put_items` 失败那一轮水位已经推进,这批推文从此任何一轮增量都选不到。

    空值 = 不改,所以「这一轮没读完」不能交空值过来:新订阅没有水位,两条 harvest 存回的是
    这一轮真正用过的那个下界(见 `x_feedgrab.harvest`),否则没读完的那段日期会随时间滑走。
    """
    key = _WATER_KEY.get(channel)
    return {key: value} if key and value else {}


def save_watermark(source_id: int, channel: str, value: str, conn=None) -> None:
    """只改自己那个键,别的键原样留着。`conn` 非空时并进调用方那个事务,否则自己开一个。

    生产的存盘那条路(`sync._save_result`)直接拿 `watermark_patch` 并进条目那个事务,
    不走这个函数。
    """
    from kb.feeds import registry as reg
    if patch := watermark_patch(channel, value):
        reg.merge_config(source_id, patch, conn=conn)


# ── 整批预取 ────────────────────────────────────────────────────────────────


def _handle(source: dict) -> str:
    from kb.feeds import registry as reg
    try:
        return reg.x_handle(source['url'])
    except ValueError:
        return ''


def since_floor(day: str) -> str:
    """用户点名的那一天 → 交给采集器的下界(带时区的 ISO,语义是排他的)。

    ①时区按项目统一的 Asia/Shanghai,不按宿主机:裸日期交下去会按宿主时区补齐,而入库的
      `published`(`x_browser._as_published`)和 `sync._save_result` 的日期筛选固定按上海算。
    ②起点算在区间里:下游的选择规则是严格大于,所以这里给那一天零点前的最后一瞬(微秒级),
      闭区间换成等价的排他下界;推文时间的源精度到毫秒,落不进这中间。

    在这里换算而不是给下游加"包含起点"的开关:feedgrab 的下界 `X_USER_TWEETS_SINCE` 只认
    日期、按 UTC 的日算,换算之后 `[:10]` 得到前一天,上海时间当天凌晨那段才拿得到;多出来
    的前一天由 `sync._save_result` 的日期筛选收口,重叠的被 `put_items` 按 URL 去重。

    认不出的写法返回空串(退回按日常水位读,不把整轮带掉);日期由 `FetchScope` 那一侧校验。
    """
    try:
        start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    except (TypeError, ValueError):
        return ''
    return (start - timedelta(microseconds=1)).isoformat()


def targets(sources: list[dict], settings: dict) -> list[dict]:
    """这一轮里该由非 HTTP 通道接管的订阅。"""
    from kb.feeds import registry as reg
    return [s for s in sources if reg.uses_channel(s) and _handle(s)]


def prefetch(sources: list[dict], settings: dict, *, since: str = '',
             budget: float = 0.0, on_progress=None, should_stop=None) -> dict:
    """抓完整批,把结果放进本轮缓存。返回 {handle: 结果} 以便汇报。

    失败不抛:每个账号的失败落在它自己那一项上,由 `take()` 翻成这条订阅的异常。
    `should_stop` 每个账号之间问一次(这一批可能跑十几分钟)。
    `since` 是区间补抓那段日期的起点(`FetchScope.since`,日常同步为空):非空时下界换成它
    (先过 `since_floor`),不按日常水位读。
    """
    channel = channel_of(settings)
    picked = targets(sources, settings)
    # 区间补抓的下界先过 `since_floor`,不许把裸日期交下去。
    floor = since_floor(since) if since else ''
    jobs = [(_handle(s), floor or watermark(s, channel)) for s in picked]
    if not jobs:
        with _lock:
            _harvest.clear()
        return {}
    if not since:
        from kb.feeds import x_intake
        result = x_intake.harvest(picked, settings, budget=budget or 480,
                                  on_progress=on_progress, should_stop=should_stop)
    elif channel == GUEST:
        from kb.feeds import x_guest
        result = x_guest.harvest(jobs, budget=budget, on_progress=on_progress,
                                 should_stop=should_stop)
    elif channel in (BROWSER, ATTACH):
        from kb.feeds import x_browser
        result = x_browser.harvest(
            jobs, profile=str(browser_profile()), budget=budget,
            chrome_path=settings.get('x_chrome_path', ''), on_progress=on_progress,
            should_stop=should_stop, attach=channel == ATTACH)
    else:
        from kb.feeds import x_feedgrab
        result = x_feedgrab.harvest(
            jobs, binary=settings.get('x_feedgrab_bin', ''),
            data_dir=str(feedgrab_home() / 'sessions'),
            workdir=str(feedgrab_home() / 'work'), budget=budget,
            on_progress=on_progress, should_stop=should_stop)
    if since:
        # 区间补抓不推进日常增量水位:存下去的话水位和真实读取位置之间那一段从此任何
        # 一轮都选不到。在这里摘掉而不在 `take()` 里再判,只有这一处知道"这一轮是区间"。
        for got in result.values():
            got.pop('watermark', None)
    with _lock:
        _harvest.clear()
        _harvest.update(result)
    return result


class XCollectionError(ValueError):
    def __init__(self, result: dict):
        self.unavailable = result.get('unavailable', [])
        self.notice = result.get('note', '')
        super().__init__(';'.join(filter(None, [result['error'], self.notice])))


def take(source: dict, settings: dict) -> tuple[list[dict], dict]:
    """取这条订阅在本轮预取里的那一份,形状和 `fetch_source` 的返回值一致。

    预取没跑到它(通道刚切、或者它压根不该走这条通道)时抛 LookupError,
    由调用方退回 HTTP —— 那比静默返回空要好:空会被记成"这个号今天没发推"。
    """
    channel = channel_of(settings)
    handle = _handle(source)
    with _lock:
        got = _harvest.get(handle)
    if got is None:
        raise LookupError(f'{label(channel)} 这一轮没有抓到 @{handle}')
    if got.get('error') and not (got.get('x_intake') and got.get('entries')):
        raise XCollectionError(got)
    if note := got.get('skipped'):
        from kb.feeds.fetching import CollectionBudgetExceeded
        raise CollectionBudgetExceeded(note)
    # 这条路没有 etag / last-modified,把三个校验字段原样留着:写回空串会抹掉这条订阅之前
    # 走 HTTP 时攒下的缓存信息。
    meta = {k: source.get(k, '') for k in ('etag', 'modified', 'resolved_url')}
    if got.get('x_intake'):
        meta.update(x_intake=True, x_pending=got.get('pending', False),
                    x_local_error=got.get('local_error', ''), x_deadline=got.get('deadline'),
                    x_run_started=got.get('run_started'), x_run_monotonic=got.get('run_monotonic'))
        if got.get('error'):
            meta['x_failure'] = str(XCollectionError(got))
    # 水位作为"要并进 config 的补丁"交回去,由存盘那一步和条目同一个事务提交(见
    # `watermark_patch`)。这里是工作线程,不许当场写盘。
    if patch := watermark_patch(channel, got.get('watermark', '')):
        meta['config_patch'] = patch
    # 「这一轮没读完」原样带回去:不是失败(抓到的照旧入库),但面板上要看得见。水位由各自的
    # harvest 留着旧值兜住(`x_browser.harvest`、`x_feedgrab._incomplete`)。
    if note := got.get('incomplete'):
        meta['note'] = note
    if notice := got.get('note'):
        meta.update(notice=notice,
                    unavailable=got.get('unavailable', []),
                    unavailable_count=got.get('unavailable_count', 0),
                    notice_count=got.get('unavailable_count', 0) + got.get('skipped_quotes', 0))
    return got['entries'], meta


def reset() -> None:
    with _lock:
        _harvest.clear()


def readiness(settings: dict) -> tuple[bool, str, str]:
    """当前通道能不能开工。返回 (就绪, 说明, 下一步)。

    只做便宜的判断(路径在不在、登录过没有、端口活不活),不去真连一次 —— 来源面板每次刷新
    都调它。真实结论以同步结果为准。

    第三项(下一步怎么办)有两个消费方:设置面板那一行和面板顶上的待配置横幅(经
    `registry.configuration_error`)。光说没配好会让人卡住的档都要填它。
    """
    channel = channel_of(settings)
    if channel == GUEST:
        from kb.feeds import x_guest
        if not x_guest.API:
            return False, '不登录通道的接口地址被设成了空', '去掉环境变量 KB_X_GUEST_API 或填一个可用的地址'
        return True, '', ''
    if channel == FEEDGRAB:
        from kb.feeds import x_feedgrab
        try:
            x_feedgrab.find_binary(settings.get('x_feedgrab_bin', ''))
        except Exception as e:                       # noqa: BLE001 - 成品文案
            return False, str(e), ''
        sessions = feedgrab_home() / 'sessions'
        if not any(sessions.glob('*twitter*')) and not any(sessions.glob('*x*')):
            # 第三项必须带上那条命令:它还有另一个消费方 —— 待配置横幅(经
            # `registry.configuration_error`),那里没有可复制块。和 `login_command` 的重复
            # 由前端按内容去重。
            return (False, 'feedgrab 还没有 X 登录态',
                    x_feedgrab.login_command(str(sessions),
                                             settings.get('x_feedgrab_bin', '')))
        return True, '', ''
    if channel == ATTACH:
        # 只做 TCP 探活,不发 WebSocket(那会弹授权弹窗,而这个函数每次刷新面板都调,见
        # `cdp_attach`)。里面有没有 X 登录态要真连一次才知道(「检查连接」的事)。
        from kb.feeds import cdp_attach
        if cdp_attach.discover() is not None:
            return True, '', ''
        # 显式指定了 `KB_CDP_ENDPOINT` 时 `discover` 不去猜别的,所以填错时要说的是那件事。
        if problem := cdp_attach.explicit_problem():
            return False, problem, cdp_attach.ENDPOINT_HINT
        return False, '没有发现开着远程调试的浏览器', cdp_attach.ENABLE_HINT
    # browser:profile 里有 Cookies 文件就算登录过,真失效要等抓取时才知道。
    # 「登录窗口还开着」排在「登录过没有」前面:它此刻挡着抓取,而两档的下一步正好相反
    # (一个去开窗口,一个去关它)。
    from kb.feeds.x_login_window import login_window_left, login_window_stuck
    if left := login_window_left(str(browser_profile())):
        return (False, 'X 登录窗口开着,它占着抓取要用的浏览器',
                f'在那个窗口里登录完就关掉它；忘了关也不要紧,'
                f'{int(left // 60) + 1} 分钟后它会自动关闭')
    # 认不出那个窗口的时候不许沉默:它还占着浏览器,但自动关闭要身份对得上才敢走(见
    # `login_window_stuck`)。不说的话会一路走到下面「就绪」,而每一轮同步照旧全红。
    if login_window_stuck(str(browser_profile())):
        return (False, 'X 登录窗口还开着,它占着抓取要用的浏览器',
                '认不出它是不是我们开的那一个（服务重启过，或者系统问不出进程身份），'
                '所以不会自动关闭 —— 请手动把那个窗口关掉')
    if not has_login_footprint(browser_profile()):
        return False, '浏览器通道还没有登录过 X', ''
    return True, '', ''


def login_command(settings: dict) -> str:
    """这条通道要用户在终端里跑的那条命令。没有就是空串。

    feedgrab 的登录是交互式的,只能用户本人在终端跑;浏览器通道是点按钮开有头窗口,不需要命令。
    收整份 settings 而不只是通道名:命令要用的可执行文件存在 `x_feedgrab_bin` 里(见
    `x_feedgrab.login_command`)。
    """
    if channel_of(settings) != FEEDGRAB:
        return ''
    from kb.feeds import x_feedgrab
    return x_feedgrab.login_command(str(feedgrab_home() / 'sessions'),
                                    settings.get('x_feedgrab_bin', ''))


def check(settings: dict) -> tuple[bool, str]:
    """真连一次。返回 (就绪, 成品文案)。

    和 `readiness` 分开是因为代价:那个每次刷新面板都调,这个只在用户点「检查连接」时走
    (真起一个 Chrome、真连用户的浏览器,或者真跑一次 `feedgrab doctor`)。
    """
    channel = channel_of(settings)
    if channel == GUEST:
        from kb.feeds import registry as reg, x_guest
        handles = [_handle(s) for s in reg.subscriptions('social')
                   if s['enabled'] and reg.uses_channel(s) and _handle(s)]
        return x_guest.probe(handles[0] if handles else 'X')
    if channel == FEEDGRAB:
        from kb.feeds import x_feedgrab
        return x_feedgrab.doctor(settings.get('x_feedgrab_bin', ''),
                                 str(feedgrab_home() / 'sessions'))
    from kb.feeds import x_browser
    return x_browser.probe(str(browser_profile()), settings.get('x_chrome_path', ''),
                           attach=channel == ATTACH)
