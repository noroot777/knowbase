# -*- coding: utf-8 -*-
"""YouTube 的登录态:从哪个浏览器读 cookie、读得出来没有、那份登录态还有效没有。

硬约束见 `docs/decisions/youtube-intake.md` 第一节。

- 我们自己不碰加密 cookie:只把浏览器名交给 yt-dlp 的 `--cookies-from-browser`;不读、不解析、
  不落盘、不记日志,错误原文里只取分类用的特征串。
- 「读不出 cookie」和「没登录」必须分开报(让用户做的事完全不同);分不清就原样交出 yt-dlp
  那句话(`unknown`),不许猜一个具体原因。
- `readiness` 只看目录和 yt-dlp 在不在,面板每次刷新都调;`check` 真起两次 yt-dlp:第一步列频道
  不需要登录态,失败只说明连不上;只有第二步(单条视频元数据)报墙才是登录态的问题。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from kb import config
from kb.youtube.diagnosis import (CAPPED, COOKIES, LOCAL, YOUTUBE, excerpt, heard, record, serial,
                                  shown, witnessed)

DEFAULT = 'chrome'
# 顺序决定面板上那张清单的顺序。每一档的说明都要能单独读懂,不许写「同上」。
BROWSERS = ('chrome', 'edge', 'brave', 'chromium', 'vivaldi', 'firefox', 'safari')
LABELS = {
    'chrome': 'Google Chrome',
    'edge': 'Microsoft Edge',
    'brave': 'Brave',
    'chromium': 'Chromium',
    'vivaldi': 'Vivaldi',
    'firefox': 'Firefox',
    'safari': 'Safari（仅 macOS）',
}
_SPEC = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,48}(:[A-Za-z0-9 _.+-]{1,48})?$')
_HOME = Path.home()
# 各浏览器的用户数据目录。只用来回答「这台机器上有没有这个浏览器」,不进去读任何文件。
_ROOTS = {
    'chrome': {'darwin': ['Library/Application Support/Google/Chrome'],
               'win32': ['AppData/Local/Google/Chrome/User Data'],
               'linux': ['.config/google-chrome', '.var/app/com.google.Chrome/config/google-chrome']},
    'edge': {'darwin': ['Library/Application Support/Microsoft Edge'],
             'win32': ['AppData/Local/Microsoft/Edge/User Data'],
             'linux': ['.config/microsoft-edge']},
    'brave': {'darwin': ['Library/Application Support/BraveSoftware/Brave-Browser'],
              'win32': ['AppData/Local/BraveSoftware/Brave-Browser/User Data'],
              'linux': ['.config/BraveSoftware/Brave-Browser']},
    'chromium': {'darwin': ['Library/Application Support/Chromium'],
                 'win32': ['AppData/Local/Chromium/User Data'],
                 'linux': ['.config/chromium', 'snap/chromium/common/chromium']},
    'vivaldi': {'darwin': ['Library/Application Support/Vivaldi'],
                'win32': ['AppData/Local/Vivaldi/User Data'],
                'linux': ['.config/vivaldi']},
    'firefox': {'darwin': ['Library/Application Support/Firefox'],
                'win32': ['AppData/Roaming/Mozilla/Firefox'],
                'linux': ['.mozilla/firefox', 'snap/firefox/common/.mozilla/firefox']},
    'safari': {'darwin': ['Library/Cookies', 'Library/Containers/com.apple.Safari/Data/Library/Cookies']},
}


def platform_key() -> str:
    if sys.platform == 'darwin':
        return 'darwin'
    return 'win32' if os.name == 'nt' else 'linux'


def validate(spec) -> str:
    """校验浏览器规格串。接受 `chrome` 和 `chrome:Profile 1` 两种写法。"""
    text = str(spec or '').strip()
    if not text:
        return DEFAULT
    if not _SPEC.fullmatch(text):
        raise ValueError('浏览器名称格式不正确，可写 chrome 或 chrome:Profile 1')
    if text.split(':', 1)[0].lower() not in BROWSERS:
        raise ValueError('不支持这个浏览器，可选：' + '、'.join(BROWSERS))
    return text


def browser_of(spec: str) -> str:
    return str(spec or DEFAULT).split(':', 1)[0].lower()


def installed(spec: str) -> bool:
    """这台机器上有没有这个浏览器的用户数据目录。找不到不等于没装,只是没在常见位置看到。"""
    roots = _ROOTS.get(browser_of(spec), {}).get(platform_key(), [])
    return any((_HOME / relative).is_dir() for relative in roots)


#: Chromium 系浏览器里每个扩展各有一份 cookie 分区,文件名也叫 `Cookies`,
#: 在 `<profile>/Storage/ext/<扩展 id>/<序号>/` 下面。
_PARTITION = 'Storage'
#: 现代 Chromium 把主库挪进了 `<profile>/Network/`,旧布局还在 `<profile>/` 下。两种都认。
_STORE = ('Network/Cookies', 'Cookies')


#: 走 Chromium 那套 cookie 布局的浏览器:只有它们有扩展分区的问题
#: (Firefox、Safari 的 cookie 各只有一个文件)。
_CHROMIUM = ('chrome', 'edge', 'brave', 'chromium', 'vivaldi')


def browser_dir(spec: str) -> Path | None:
    """这个浏览器的用户数据目录。必须和 yt-dlp 自己算出来的是同一个:
    Windows 上的解密密钥要从它下面的 `Local State` 里取。"""
    for relative in _ROOTS.get(browser_of(spec), {}).get(platform_key(), []):
        candidate = _HOME / relative
        if candidate.is_dir():
            return candidate
    return None


def profile_of(spec: str) -> str:
    """规格串里点名的 profile;没点名就是空串(由 `cookie_store` 挑最近用过的那个)。"""
    text = str(spec or '').strip()
    return text.split(':', 1)[1].strip() if ':' in text else ''


def cookie_store(spec: str) -> Path | None:
    """这一轮该用哪一份 cookie 库:按 mtime 挑最近用过的 profile,只看 profile 一级的两个固定落点。

    不往下钻:yt-dlp 自己是在整个浏览器目录里挑最新的 `Cookies`,扩展分区也叫这个名字,哪个扩展
    刚活动过就会被当成主库,那一轮就是以未登录身份出去的。判据是固定落点,不是去匹配 `ext` 这类
    会变的目录名。点名了 profile 就只认它那一份;点名了路径返回 None(不替人改)。
    """
    if _explicit(spec):
        return None
    named = profile_of(spec)
    try:
        root = browser_dir(spec)
        if root is None:
            return None
        profiles = [root / named] if named else \
            [item for item in root.iterdir() if item.is_dir() and item.name != _PARTITION]
        found = [path for profile in profiles for name in _STORE
                 if (path := profile / name).is_file()]
        return max(found, key=lambda path: path.stat().st_mtime, default=None)
    except OSError:
        # 读不动就当挑不出来,由调用方降级成只交浏览器名:它挂在每一次 yt-dlp 调用前面,
        # 不许往上抛。守卫要从 `browser_dir` 那一步罩起(`Path.is_dir()` 只兜常见的几个 errno)。
        return None


def _explicit(spec: str) -> bool:
    """用户在设置里给的是不是一条 profile 路径(他的明确选择,不算降级)。口径只有这一份。"""
    named = profile_of(spec)
    return bool(named) and ('/' in named or '\\' in named or named.startswith('~'))


def _link(source: Path, target: Path) -> None:
    """把 `target` 原子地指向 `source`:先建临时名再 `os.replace`,并发刷视图时不留「链接不在」的窗口。"""
    # 临时名要逐调用唯一,光有 pid 不够(并发的是同进程的两个线程):互相 unlink 会让准备失败、
    # 降级回「只交浏览器名」。序号走 `diagnosis.serial()`,进程内只有那一个计数器。
    scratch = target.with_name(f'{target.name}.{os.getpid()}.{serial()}.tmp')
    scratch.unlink(missing_ok=True)
    try:
        os.symlink(source, scratch)
    except (OSError, NotImplementedError):
        # Windows 上建符号链接要特权(见 `docs/decisions/windows-entry.md`),退一步试同卷硬链接;
        # 两样都不行就由调用方降级。
        os.link(source, scratch)
    os.replace(scratch, target)


def cookie_view(spec: str) -> dict:
    """给 yt-dlp 的 cookie 来源:把「用哪一份库」钉成最近用过的那个 profile 的主库。

    在数据目录下搭一份只有两个链接的视图(`Local State` 和 `<profile>/Cookies`),把视图里的
    profile 路径交给 `--cookies-from-browser`。`Local State` 要一起链上:Windows 的解密密钥从
    视图根读。不复制、不读内容。搭不起来就如实降级:只交浏览器名,`pinned` 为 False、`reason`
    说明原因。
    """
    spec = validate(spec)
    if _explicit(spec):
        # 点名了路径就照他说的走,不算降级:`reason` 必须空着,它是 `arguments` 要不要提醒的唯一判据。
        return {'args': ['--cookies-from-browser', spec], 'pinned': False, 'store': '', 'reason': ''}
    store = cookie_store(spec)
    if store is None:
        return {'args': ['--cookies-from-browser', spec], 'pinned': False, 'store': '',
                'reason': '没在这个浏览器的 profile 一级找到 cookie 主库'}
    # 主库在 `<profile>/Network/Cookies` 还是 `<profile>/Cookies`,profile 目录都往上数一级到它。
    source = store.parent.parent if store.parent.name == 'Network' else store.parent
    view = config.data_dir() / 'youtube' / 'cookie-view' / browser_of(spec)
    profile = view / source.name
    try:
        profile.mkdir(parents=True, exist_ok=True)
        _link(store, profile / 'Cookies')
        state = source.parent / 'Local State'
        if state.is_file():
            _link(state, view / 'Local State')
    except OSError as error:
        return {'args': ['--cookies-from-browser', spec], 'pinned': False, 'store': str(store),
                'reason': f'建不了 cookie 视图（{error}）'}
    return {'args': ['--cookies-from-browser', f'{browser_of(spec)}:{profile}'],
            'pinned': True, 'store': str(store), 'reason': ''}


def arguments(spec: str) -> list[str]:
    """交给 yt-dlp 的那两个参数。校验过才拼,不把用户输入原样塞进命令。

    这一次用了哪一份库就在这一刻记账(`diagnosis.record`,`COOKIES` 道):对一次读取的结论必须
    跟那次调用绑在一起,不能事后再调一次 `cookie_view` 推出来。记的是降级理由,不是文案(说法在
    `CAUTIONS[UNPINNED]`);`record` 在轮外是空操作。
    """
    view = cookie_view(spec)
    if not view['pinned'] and view['reason'] and browser_of(spec) in _CHROMIUM:
        record(view['reason'], COOKIES)
    return view['args']


# yt-dlp 失败输出里的分类特征。宁可归到 unknown,也不要猜一个具体原因。
#
# 机器人验证单独一档,不归「没登录」:那道墙是出口 IP 级的,已登录的人照样会撞上。
_BOT = ('not a bot',)
# 「这个视频是私有的」也不归「没登录」:已登录、只是没拿到这一条的授权时报的是同一句。
_PRIVATE = ('this video is private', 'private video', 'members-only', 'join this channel')
_WALL = ('sign in to view', 'login required', 'account cookies are no longer valid',
         'cookies are no longer valid', 'please sign in')
# 出口限流单独一档:429 是「网页根本没下下来」,后面那些墙都是它的下游。只认这两个精确特征,
# 不要把「rate」「limit」这类词放进来(误判成限流会让人白等)。
_LIMIT = ('http error 429', 'too many requests')
#: 要让人装的运行时是 deno:yt-dlp 支持四个,但 `--js-runtimes` 默认只启用它,别的装了也不会
#: 被用上。我们不替用户启用另外三个:不认这个开关的 yt-dlp 会当场退出,而版本由用户自己决定。
RUNTIME = 'deno'

#: JS 挑战没解开单独一档,和登录态无关(要做的是更新 yt-dlp、连解题脚本一起装)。只认挑战本身
#: 那几句话:光有「格式不可用」不算,那也可能是这条视频真的没有音轨。
_CHALLENGE = ('challenge solving failed', 'challenge solver', 'only images are available',
              'jsc:', '[jsc]')
#: 「是网络断了」的证据只有这一份:超时、连接被掐断或拒绝、解析不出域名。`HTTP Error 404/503`
#: 这类服务端回了话的不算;证书校验失败也不算(那是出口或代理的配置,不是「断了」)。下面两处
#: 「是网络」的档都只认它,不许各写一份。
_NETWORK = (r'(?:unexpected_eof|eof occurred in violation|timed out|connection (?:reset|refused|aborted)|'
            r'remote end closed|name resolution|nodename nor servname|getaddrinfo failed|'
            r'network is unreachable)')
#: 播放器脚本没下下来单独成档,排在挑战前面:yt-dlp 这时照样会接着报「n challenge solving
#: failed」「Only images are available」,还附一句让人检查 JS 运行时,可解题脚本和 deno 未必缺。
#: 只认 jsc 自己包的那一句(光有 `Download of … failed` 不算,取签名时间戳那一路非致命地也这么
#: 报)。那一句后面跟着网络证据才说「网络不稳」;别的原因(404 之类)只说播放器没加载成功,
#: 不排除是工具这一侧的问题。
_PLAYER = 'failed to load player for js challenge'
_PLAYER_NETWORK = re.compile(_PLAYER + r'[^|]*?' + _NETWORK)
#: 网页根本没下下来、而且原因是网络:只认 yt-dlp 放弃那一句(`Unable to download …: <网络错误>`),
#: 重试过一次又成了的那句 `Retrying` 不算 —— 那时这一轮的结论是别的东西。排在最末:上面每一档
#: 都是更具体的说法。和「检查登录态」第一步的兜底 `unreachable` 是两档:那一档只说「这一步没
#: 读到」,不断言原因。
_NETWORK_DOWN = re.compile(r'unable to download (?:webpage|api page|json metadata)[^|]*?' + _NETWORK)
_COOKIE = ('cookies database', 'failed to decrypt', 'unable to decrypt',
           'cannot decrypt', 'no key found', 'unable to open database',
           'dpapi', 'keyring', 'secretstorage', 'unsupported browser')
_COOKIE_CONTEXTUAL = ('could not find', 'permission denied', 'no such file or directory', 'could not copy')


def limited(text: str) -> bool:
    """这份输出里出现过出口限流没有。和 `classify` 的单一分档是两件事:分档里 cookie 排在最前,
    同一份输出既有 cookie 失败又有 429 时,熔断仍要看得到 429。特征串只有 `_LIMIT` 一份。
    """
    lowered = str(text or '').lower()
    return any(mark in lowered for mark in _LIMIT)


#: 分档只有这一张表:从上往下第一个中的说了算,顺序就是口径。cookie 读不出来最先判(后面的墙
#: 都是它的下游),其次限流,再是机器人验证和「这一条没授权」(都不蕴含未登录),然后才是指向
#: 登录态的那一组;挑战排最末(上面每一档都更靠前,还可能让挑战这一步根本跑不到),紧挨在它
#: 前面的是播放器脚本没下下来(那是挑战没解开的上游)。
#: 「有哪几档」只许有这一份来源(`VERDICTS` 由它派生),不许另立第二份名单。
_MARKS = (
    ('cookie_unreadable', _COOKIE),
    ('rate_limited', _LIMIT),
    ('bot_wall', _BOT),
    ('no_access', _PRIVATE),
    ('not_logged_in', _WALL),
    ('player_unreachable', _PLAYER_NETWORK),
    ('player_failed', (_PLAYER,)),
    ('js_challenge', _CHALLENGE),
    ('network_down', _NETWORK_DOWN),
)

#: `classify` 判得出来的那几档(不含 `unknown`):「已经判出来了」的唯一名单,归并层拿它当白名单。
VERDICTS = tuple(code for code, _ in _MARKS)


def classify(text: str) -> str:
    """把 yt-dlp 的失败输出归成一类(顺序和名单在 `_MARKS`);一个都不中就是 `unknown`。"""
    return next(iter(matched(text)), 'unknown')


def matched(text: str) -> list:
    """这段文本中了哪几档,按 `_MARKS` 的顺序。`classify` 取第一档,`beside` 要全部。"""
    lowered = str(text or '').lower()
    matches = [code for code, marks in _MARKS if lowered and (
        marks.search(lowered) if isinstance(marks, re.Pattern) else any(mark in lowered for mark in marks))]
    if 'cookie_unreadable' not in matches and any(
            re.search(r'\bcookies?\b', line) and any(mark in line for mark in _COOKIE_CONTEXTUAL)
            for line in lowered.splitlines()):
        matches.insert(0, 'cookie_unreadable')
    return matches


MESSAGES = {
    # 这一档只说「读到了」,不说「登录态有效」:取元数据公开视频也过得去,证明的只是工具链和出口通。
    'metadata_ok': '能从 {label} 带着登录态取到视频元数据。这一步公开视频也能过，'
                   '所以它说明工具链和网络出口通，还不能证明那份登录态有效；'
                   '字幕和音频才真正用得上它，同步时会报出来。',
    'yt_dlp_missing': '没有找到 yt-dlp。先在下面更新一次，或自行安装后重启服务。',
    'no_browser': '在常见位置没找到 {label} 的用户数据目录。确认装的是这个浏览器，或改选另一个。',
    'no_channel': '还没有启用的 YouTube 频道订阅，没有可以用来验证登录态的频道。先添加一个频道。',
    'unreachable': '连不上 YouTube（这一步不需要登录态，所以先看网络和出口设置，不是登录的问题）。',
    'network_down': '连不上 YouTube：请求在网络上断了或超时，跟登录态无关。先看网络和出口设置，隔一会儿再试。',
    'cookie_unreadable': '读不出 {label} 的 cookie。macOS 可能要在钥匙串里放行；'
                         'Windows 上新版浏览器需要先完全退出浏览器再试；也可能该换一个 profile。',
    'not_logged_in': '{label} 里没有登录 YouTube，或那份登录态已经失效。'
                     '在 {label} 里打开 youtube.com 登录一次，再回来检查。',
    'rate_limited': 'YouTube 对本机出口返回了 429（请求过于频繁），网页根本没下下来，'
                    '所以这一轮看不出登录态。这不是登录的问题：一轮里逐条解析很多视频最容易'
                    '撞上它。等一段时间再检查，或把一轮的频道数和处理条数调小；换出口也有用，'
                    '换 yt-dlp 版本没用。',
    'bot_wall': 'YouTube 要求验证本机出口不是机器人。带上登录态通常能过这一道；'
                '已经登录还是这样的话，多半是这个出口 IP 被限了 —— 实测换 yt-dlp 版本没用，'
                '换出口或等一段时间才有用。',
    'no_access': '取到的那条视频本身不可访问（私有、会员专属或已下架）。'
                 '这不说明登录态有问题，换一条视频或另一个频道再检查一次。',
    'js_challenge': 'YouTube 这一轮发了一道 JS 挑战，yt-dlp 没能解开，所以只拿到了预览图格式。'
                    '这不是登录态的问题（带着有效登录态也会撞上）：yt-dlp 要用本地解题脚本'
                    '（yt-dlp-ejs）配一个 JS 运行时才能算。在下面更新一次 yt-dlp，'
                    '解题脚本会跟着一起装上；运行时要装的是 deno —— '
                    'yt-dlp 支持好几个，但只有它默认启用，别的装了也不会被用上。'
                    '元数据和字幕不受这一道影响，受影响的是下音频做本地转录那一步。',
    'player_unreachable': 'YouTube 的播放器脚本这一轮没下下来（连接超时或被中途掐断），'
                          '那道 JS 挑战没法算，所以只拿到了预览图格式。这是本机到 YouTube 的网络'
                          '不稳，不是 yt-dlp、解题脚本或 deno 的问题：原文里让人检查 JS 运行时的'
                          '那句不用照做。隔一会儿再试通常就好；总是这样的话，先看网络和出口设置。',
    'player_failed': 'YouTube 的播放器脚本这一轮没加载成功，那道 JS 挑战没法算，所以只拿到了预览图'
                     '格式。原文里看不出是网络断了，所以不排除是 yt-dlp 这一侧的问题：先在下面更新'
                     '一次 yt-dlp；还是这样的话，把下面的原文附上反馈。元数据和字幕不受影响。',
    # 本机这一侧的档(`diagnosis.CAPPED`):原文里还混着 yt-dlp 自己的警告,这里要把话说死,
    # 否则人会照那几句去更新 yt-dlp、装 deno。
    CAPPED: 'yt-dlp 其实取到了东西，是 kb 本机给工具输出设的上限把那一行丢掉了：'
            '这次失败不是 YouTube、登录态或 yt-dlp 版本造成的，原文里的 JS 挑战警告也不是它的原因。'
            '换一条视频或另一个频道再检查一次；总是同一条的话，把下面的原文附上反馈。',
    'unknown': 'yt-dlp 报了一个没能归类的错误，原文附在下面。',
}


#: 「同一处卡住、会在每个频道上重复一遍」的那几档,归并同因失败时按这个集合判。
#: 是 `VERDICTS` 的一个刻意的子集(`no_access` 逐条各不相同,不归并),不从它派生:
#: 新加一档该不该整组归并要人判一次。`player_unreachable` 进来:它是从 `js_challenge` 里拆出去
#: 的上游,拆档只换说法,频道算不算失败、怎么归并和拆之前一样(网络一抖往往好几个频道一起中);
#: `player_failed` 同理(同一个播放器在每个频道上都一样)。`network_down` 不进:它原先落 `unknown`,
#: 拆出来只为说对原因,不该顺手改掉频道失败的判据。
AUTH_CODES = ('not_logged_in', 'bot_wall', 'cookie_unreadable', 'rate_limited', 'player_unreachable',
              'player_failed', 'js_challenge')


#: 「这一轮没能把 cookie 主库钉在 profile 一级」。不是 `classify` 算出来的档(说的是我们自己
#: 这一侧准备得怎么样),不进 `AUTH_CODES`。
UNPINNED = 'cookie_unpinned'

#: 「这一轮取到了东西,但工具同时报了这么一条」的说法。和 `MESSAGES` 分开写、不许复用:
#: 同一个分档在那边是「这一轮没成」,这边是「成了,但这份成功可能不算数」。
CAUTIONS = {
    # 都不许断言「内容已经到手」:同一句话也用在失败路的摘要上(见 `collector.heeded`)。
    'cookie_unreadable': '但 yt-dlp 同时报了读不出 {label} 的 cookie：这一轮很可能根本没带上登录态。'
                         'macOS 去钥匙串放行、Windows 先完全退出浏览器，或换一个 profile，'
                         '再检查一次。',
    'rate_limited': '但 yt-dlp 同时报了 429（请求过于频繁）：这一轮算侥幸过的，隔一段时间再检查一次更有把握。',
    'bot_wall': '但 yt-dlp 同时报了机器人验证：这个出口已经被盯上，下一轮可能就过不去了。',
    'not_logged_in': '但 yt-dlp 同时报了登录态失效：真正用得上它的字幕和音频这一轮没验到。',
    # 不许说「只拿到元数据和字幕」(失败路上很可能一条字幕都没有),只说哪几步需要真实格式。
    'player_unreachable': '但 yt-dlp 同时报了播放器脚本没下下来：这一轮下不了音频，元数据和字幕不受'
                          '影响。是到 YouTube 的网络不稳，不用更新 yt-dlp 或装 deno，下一轮通常就好。',
    'player_failed': '但 yt-dlp 同时报了播放器脚本没加载成功：这一轮下不了音频，元数据和字幕不受影响。'
                     '原文里看不出是网络断了，先在下面更新一次 yt-dlp。',
    'js_challenge': '但 yt-dlp 同时报了那道 JS 挑战没解开：要真实音视频格式的那几步'
                    '（下音频做本地转录）过不去；元数据和字幕不需要格式，不受这一道影响。'
                    '在下面更新一次 yt-dlp 把解题脚本装上，'
                    '机器上没有 deno 的话也要装一个 —— yt-dlp 只默认启用它这一个运行时。',
    UNPINNED: '另外，这一轮没能把 {label} 的 cookie 主库钉在 profile 一级：yt-dlp 会在整个浏览器'
              '目录里挑「最近被写过的那一份 Cookies」，而每个扩展也各有一份同名的 cookie 分区 —— '
              '挑错时这一轮就是以未登录身份出去的。换一个浏览器，或者在设置里点名 profile'
              '（例如 chrome:Default）可以绕开。',
}


#: 结论是左边那一档时,哪几档并列提醒和它冲突、要压掉。只压单个档,不许关掉整条并列通道:
#: 本机上限丢了那一行时,JS 挑战警告会再让人去更新 yt-dlp;cookie、限流、机器人验证是
#: 独立的事,照旧要说。
MUTED = {CAPPED: ('js_challenge',)}


def beside(conclusion: str, text: str) -> str:
    """这一份原文该并列说哪一档;检查(`_noticed`)和同步(`collector.caution`)同一份口径。

    没有冲突时就是 `classify` 的结论;中不了任何档返回空串。
    """
    muted = MUTED.get(conclusion, ())
    return next((code for code in matched(text) if code not in muted), '')


#: 失败明细里那一条的原因,一句话。和 `MESSAGES` 分开写:那边是「检查登录态」的结论和「N 个频道
#: 卡在同一处」后面那段,要把下一步说全;这边逐条挂在频道名下面,只说它为什么没成。认不出的档
#: 不说(`cause` 返回空串),面板照旧只露原文。
CAUSES = {
    'cookie_unreadable': '读不出 {label} 里的 YouTube 登录态',
    'rate_limited': 'YouTube 对本机出口限流了（429），等一段时间再试',
    'bot_wall': 'YouTube 要求验证本机出口不是机器人',
    'no_access': '视频本身不可访问（私有、会员专属或已下架）',
    'not_logged_in': '{label} 里的 YouTube 登录态失效了',
    'player_unreachable': '播放器脚本没下下来（网络不稳），下一轮通常就好',
    'player_failed': '播放器脚本没加载成功，原因看不出来，先更新一次 yt-dlp',
    'js_challenge': 'JS 挑战没解开：更新一次 yt-dlp，机器上没有 deno 的话也要装一个',
    'network_down': '连不上 YouTube（网络断了或超时），下一轮会自动再试',
    CAPPED: 'yt-dlp 有一行输出超过了本机上限，没能读到',
}


def cause(error, spec: str) -> str:
    """这条失败的一句话原因(`CAUSES`);分档只走 `coded` 一份口径。"""
    wording = CAUSES.get(coded(error), '')
    return wording.format(label=LABELS.get(browser_of(spec), spec)) if wording else ''


def describe(code: str, spec: str) -> str:
    return MESSAGES.get(code, MESSAGES['unknown']).format(label=LABELS.get(browser_of(spec), spec))


def cautioned(code: str, spec: str) -> str:
    """「这一轮取到了,但工具同时报了这么一条」的那句话。不认的档返回空串:不值得在面板上说,
    yt-dlp 平时的退路警告一律照搬会把要紧的那条埋掉。
    """
    return CAUTIONS.get(code, '').format(label=LABELS.get(browser_of(spec), spec))


def caution(code: str, spec: str) -> str:
    """成功那一份结论旁边要并列的那句话。没有对应说法就返回空字符串(面板按空不显示)。"""
    wording = CAUTIONS.get(code, '')
    return wording.format(label=LABELS.get(browser_of(spec), spec)) if wording else ''


def evidence(error, limit: int = 400) -> str:
    """给人看的那份「yt-dlp 原文」。实现只有一份,在 `diagnosis.shown`。"""
    return shown(error, limit)


#: 归并之后的结论:逐条都判过了,一条可用的 YouTube 分档都没有(「别再判了」)。和 `classify`
#: 算出来的 `unknown` 是两个意思(那种 `coded` 照旧该去看完整诊断),不许合成同一个值。
#: 这一档只许 `merge` 写。
UNDECIDED = 'undecided'


def coded(error) -> str:
    """从一个异常里取出分档。口径只有一份,消费方不许各自 `classify(str(error))`。

    - 带着 `code` 的直接用(它是在未裁切的完整诊断上算的);没带的才拿消息现算,消息裁过两头。
    - 原文里出现过 429 就先说它(`limited`):后面那些墙都是它的下游。
    - 每一档说的都是 YouTube,只认 `diagnosis.YOUTUBE` 报的异常(别的上游同样会说 `429`、
      `permission denied`);没标上游的按 YouTube 算。
    """
    if getattr(error, 'origin', YOUTUBE) != YOUTUBE:
        # 别的上游只有一档算数:本机那道输出上限(说法见 `MESSAGES`)。
        return CAPPED if getattr(error, 'code', '') == CAPPED else 'unknown'
    if getattr(error, 'code', '') == UNDECIDED:
        # 已经判过、判不出来(见 `UNDECIDED`):不许再拿拼起来的文本判一次,否则别的上游那句
        # `permission denied` / `429` 会被当成 YouTube 的墙。
        return 'unknown'
    if limited(getattr(error, 'diagnostic', '') or str(error)):
        return 'rate_limited'
    code = getattr(error, 'code', '')
    return code if code in MESSAGES else classify(str(error))


#: 归并多条失败时的证据强度,不按到达先后选。429 排第一(和 `classify` 里 cookie 优先不同):
#: 这里排的是几次独立失败里哪一条解释得了这一轮为什么停。`unknown` 不算结论。
_STRENGTH = ('rate_limited', 'cookie_unreadable', 'bot_wall', 'not_logged_in', 'no_access')


def strength(code: str) -> int:
    """归并时这一档的证据强度(小的赢)。只排顺序;「算不算判出来了」看 `VERDICTS`,所以没列进
    `_STRENGTH` 的已识别档排在最后、照旧穿得过归并(`js_challenge` 走的就是这条路)。"""
    return _STRENGTH.index(code) if code in _STRENGTH else len(_STRENGTH)


def merge(carrier, errors):
    """把这几条失败里最有解释力的那一档(连同它的完整诊断)抄到 `carrier` 上,再把它交出去。

    各条原因的原话照旧都在 `carrier` 自己的消息里。只认 `YOUTUBE` 的失败;白名单是 `VERDICTS`,
    排序是 `strength()`,两件事分开。
    """
    ranked = sorted((error for error in errors
                     if getattr(error, 'origin', YOUTUBE) == YOUTUBE and coded(error) in VERDICTS),
                    key=lambda error: strength(coded(error)))
    if ranked:
        carrier.code = coded(ranked[0])
        carrier.diagnostic = getattr(ranked[0], 'diagnostic', '')
        carrier.origin = YOUTUBE
    elif any(coded(error) == CAPPED for error in errors):
        # 排不上名次、但其中一条是本机上限丢的:那就是这一轮的原因,不许归并成「判不出来」。
        own = next(error for error in errors if coded(error) == CAPPED)
        carrier.code, carrier.origin = CAPPED, LOCAL
        carrier.diagnostic = getattr(own, 'diagnostic', '')
        return carrier
    elif errors:
        # 一条都排不上名次时结论是「判不出来」,不是「没判」:留空的话 `coded` 会拿 `carrier`
        # 拼起来的消息重新分类,把别的上游的话判成 YouTube 的墙。
        carrier.code = UNDECIDED
    if not ranked and errors and all(getattr(error, 'origin', YOUTUBE) != YOUTUBE for error in errors):
        # 一条 YouTube 的都没有时,来源不许默认成 YouTube(否则本机的 `permission denied` 会被
        # 判回「读不出 cookie」)。混着 YouTube 的照旧按默认走。
        carrier.origin = getattr(errors[0], 'origin', YOUTUBE)
        carrier.diagnostic = getattr(errors[0], 'diagnostic', '')
    return carrier


# ---- 「检查登录态」:便宜的就绪判断、真连一次的两步检查、结论旁边那条并列提醒 ----


def readiness(settings) -> dict:
    """便宜的那一道:只看 yt-dlp 在不在、浏览器目录在不在。不代表登录态有效。"""
    from kb.youtube import toolchain
    from kb.youtube.settings import of
    spec = of(settings)['cookies_browser']
    if not toolchain.command():
        return {'ready': False, 'code': 'yt_dlp_missing', 'message': describe('yt_dlp_missing', spec),
                'browser': spec}
    if not installed(spec):
        return {'ready': False, 'code': 'no_browser', 'message': describe('no_browser', spec),
                'browser': spec}
    return {'ready': True, 'confirmed': False, 'code': 'unverified', 'browser': spec,
            'message': f'已配置从 {LABELS.get(browser_of(spec), spec)} 读取登录态。'
                       '文件上看不出 cookie 是否过期，点「检查登录态」才会真连一次。'}


def check(settings, deadline=None) -> dict:
    """真连一次。两步:先列频道(不需要登录态),再取单条视频元数据(bot 墙在这一步)。

    整次检查一本诊断账(`diagnosis.heard`):每一步的原话在 `media.run` 的完成边界就记下,
    后一步失败抹不掉前一步说过的话。
    """
    from kb.youtube.settings import of

    spec = of(settings)['cookies_browser']
    with heard() as ledger:
        return _noticed(_check(settings, deadline, spec), ledger, spec)


def _noticed(result: dict, ledger, spec: str) -> dict:
    """把这一次检查里工具说过的话并列挂在结论旁边。成功和失败同一个出口。

    分档在完整文本上算,然后和结论并列:成功那一轮 `ready` / `code` 不变,只多一条
    `warning`;失败那一轮 `code` 还是那次失败自己的档,不许被先前的警告顶掉。
    只认 YouTube 那个上游说的(`diagnosis.witnessed`)。`detail` 不许盖掉失败自己的原文,
    警告另挂一行。
    """
    said = witnessed(ledger)
    # 按档压,不按结论整条关(`beside` / `MUTED`):和这次结论冲突的那一档不并列说,别的档照旧说。
    flagged = beside(result.get('code', ''), ' | '.join(said)) if said else ''
    wording = caution(flagged, spec)
    # 这一次实际用的是哪一份 cookie 库:从账上读(见 `arguments`),不事后再准备一次。
    # 同一句话按原话去重。
    unpinned = list(dict.fromkeys(witnessed(ledger, COOKIES)))
    if unpinned:
        # 并列,不互相顶掉:两件事可以同时成立,下一步也不一样。只有这一条时它就是这次
        # 并列警告的档。
        flagged = flagged if wording else UNPINNED
        wording = ' '.join(filter(None, [wording, cautioned(UNPINNED, spec)]))
    if not wording:
        return result
    result['warning_code'] = flagged
    result['warning'] = wording
    result.setdefault('detail', excerpt(' | '.join([*said, *unpinned]), 400))
    return result


def _check(settings, deadline, spec) -> dict:
    """真连那两步本身。结论由 `check` 统一配上这一次的诊断,这儿只管判这一步。"""
    import time

    from kb.feeds import registry as reg
    from kb.youtube import media
    from kb.youtube.channels import VIDEO_ID

    base = readiness(settings)
    if not base['ready']:
        return {**base, 'checked': True}
    deadline = deadline or (time.monotonic() + 120)
    source = next((item for item in reg.subscriptions('youtube') if item['enabled']), None)
    if not source:
        return {'ready': False, 'code': 'no_channel', 'message': describe('no_channel', spec),
                'browser': spec, 'checked': True}
    try:
        listed = media.channel_videos(source, settings, deadline, lambda: False, limit=1)
    except Exception as error:
        # 列频道这一步本来不需要登录态,所以它失败时只认和这一步对得上的那几档(见下面的
        # 白名单);其余一律算连不上,不拿它冒充「没登录」(那会把人送去反复登录)。
        code = coded(error)
        # 本机上限那一档照旧说它自己(说成「连不上」会让人去查网络)。
        code = code if code in ('cookie_unreadable', 'bot_wall', 'rate_limited', 'network_down', CAPPED) \
            else 'unreachable'
        return {'ready': False, 'code': code, 'browser': spec, 'checked': True,
                'message': describe(code, spec), 'detail': evidence(error)}
    video_id = next((item['video_id'] for item in listed if VIDEO_ID.fullmatch(item['video_id'])), '')
    if not video_id:
        return {'ready': False, 'code': 'unreachable', 'browser': spec, 'checked': True,
                'message': describe('unreachable', spec),
                'detail': f"频道 {source['name']} 这一轮没有列出任何视频"}
    row = {'video_id': video_id, 'entry': {'url': 'https://www.youtube.com/watch?v=' + video_id}}
    try:
        media.probe(row, settings, deadline, lambda: False, force=True)
    except Exception as error:
        code = coded(error)
        return {'ready': False, 'code': code, 'browser': spec, 'checked': True,
                'message': describe(code, spec), 'detail': evidence(error)}
    # `confirmed` 和 `ready` 是两件事:ready=「这一轮没撞上任何已知故障」,confirmed=「那份
    # 登录态被证实有效」。后者拿不到证据,如实报 False,面板按它显示中性而不是绿色结论。
    # 这一份的警告由 `check` 配上。
    return {'ready': True, 'confirmed': False, 'code': 'metadata_ok', 'browser': spec,
            'checked': True, 'message': describe('metadata_ok', spec)}
