"""工具诊断证据的运输口径:分类在完整文本上做,裁字数只许发生在展示那一端。

完整的脱敏诊断先过分类(结论随异常往上走,见 `ToolFailure`),给人看的那一份两头都留
(`excerpt`)。消费方不许再拿 `str(error)` 重新分类。

凭据脱敏(`redact` / `pump_output`)也在这儿:它和「挑哪几行给分类看」(`diagnostics`)是同一份
输出上的事,遮多了分类没线索,遮少了凭据落盘。
"""
import contextlib
import contextvars
import itertools
import json
import os
import re
from urllib.parse import parse_qs, urlsplit


def excerpt(text, limit=800):
    """给人看的那一份:超了就两头都留、中间省略(决定性的那行可能在头也可能在尾)。"""
    text = str(text or '').strip()
    if len(text) <= limit:
        return text
    half = max(1, (limit - 3) // 2)
    return f'{text[:half]} … {text[-half:]}'


class ToolFailure(RuntimeError):
    """一次外部工具失败。分档在抛出的那一刻就算完了,算的是未裁切的完整诊断。

    `code` 给消费方直接用(`login.coded`),`diagnostic` 是完整脱敏诊断、给展示端自己裁。
    异常消息只是裁过的摘要,不许再拿它去分类。`origin` 是哪个上游报的(见下面的常量),
    `code` 只在 `YOUTUBE` 那一档算数。
    """

    def __init__(self, summary, diagnostic='', code='', origin='youtube', returncode=None):
        self.diagnostic = str(diagnostic or '')
        self.code = code
        self.origin = origin
        self.returncode = returncode
        #: 摘要自己留一份:消息是「摘要 + 裁过的诊断」拼的、拆不回去,`shown` 要拿它和未裁的诊断重拼。
        self.summary = str(summary)
        super().__init__(f'{summary}；{excerpt(self.diagnostic)}'.strip('；'))


#: 这条失败是哪个上游报的。同一个状态码来自不同上游,下一步完全不同(YouTube 的 429 要等或
#: 换出口;模型配额换出口没用;本机工具的 `permission denied` 不该碰 cookie 那一档)。
#: 没标的按 `YOUTUBE` 算:漏标一条真限流会让这一轮接着朝同一个出口撞,多标顶多早收手。
YOUTUBE = 'youtube'
MODEL = 'model'
LOCAL = 'local'
#: 这条道上记的不是上游说的话,而是「这一次调用我们自己准备成了什么样」(今天只有 cookie 主库
#: 钉住没有,见 `login.arguments`)。不许进 `login.classify`(本机文件操作的理由会撞上
#: `login._COOKIE` 的宽特征);也不走 `LOCAL`:那一档是失败,这一条是「成了,但用的不是最想用
#: 的那一份」。
COOKIES = 'cookies'


#: 归并多条失败时按证据强度挑结论的口径在 `login.merge`;这一层只管运输。


#: 摘要在展示文本里最多占这么大一份,余下全归权威诊断(理由见 `shown`)。
_CONTEXT = 0.34


def shown(error, limit=800) -> str:
    """一次失败落库或上屏时那份给人看的文本。整个 youtube 包只有这一个出口,裁字只发生在这儿。

    - 摘要和权威诊断两份都要,摘要在前、原文在后:摘要记着这一轮试了哪几步,诊断是工具自己
      说的那句话。拼的是原始摘要(`ToolFailure.summary`;没有这个属性的,消息本身就是摘要)和
      未裁的诊断,不从消息上切。
    - 两份各有自己的预算,不许合起来裁一次(否则长摘要会把诊断开头那行挤进省略的中段);
      预算先给诊断,摘要封顶 `_CONTEXT`;诊断自己也两头都留。
    - 空消息退回类名:数据库那两列不许留空。
    """
    diagnostic = getattr(error, 'diagnostic', '')
    if not diagnostic:
        return excerpt(str(error), limit) or type(error).__name__
    said = excerpt(getattr(error, 'summary', '') or str(error), max(1, int(limit * _CONTEXT)))
    return f'{said}；{excerpt(diagnostic, limit - len(said) - 1)}'.strip('；') or type(error).__name__


#: 同进程内给输出文件编号。跨进程靠 pid,进程内靠这个 —— 两者合起来才唯一。
_SERIAL = itertools.count()


def serial():
    """进程内的下一个序号。计数器只有一份,`media` 给临时文件编号也走它。"""
    return next(_SERIAL)

#: 落盘和报错之前要剔掉的键。yt-dlp 在媒体 URL 有匹配 cookie 时会把 cookie 串
#: 放进 `info_dict['cookies']`,`sanitize_info` 不移除它。
_SECRET = re.compile(r'cookie|authorization|password|token', re.I)


def unique(output):
    """这一次调用自己的输出文件。几次调用不许共写一个路径:检查登录态和同步是两个并发入口,
    共写时后一次的截断会把前一次读到一半的 JSON 变成半截。
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    return output.with_name(f'{output.name}.{os.getpid()}.{next(_SERIAL)}')


def written(path):
    """这份输出里到底有没有字节。读不到就按没有算(拿半截去冒充结果比重列一次贵得多)。"""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def diagnostics(output):
    """从工具输出里挑出能给人看、也能给 `login.classify` 看的那几行:只要非 JSON 行。

    警告和错误都在非 JSON 行里;JSON 行可能带着 `cookies` 字段,不该进异常消息或日志。
    这里一个字都不裁:分类要看完整文本(文件已被 `pump_output` 按总量封顶)。
    """
    try:
        text = output.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    lines = [line.strip() for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith(('{', '['))]
    return ' | '.join(lines)


def scrub(value):
    """递归剔掉可能带着凭据的键,落盘和返回之前都过一次。"""
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items() if not _SECRET.search(str(key))}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


#: 非 JSON 行上的凭据:只遮值,不遮那句话。不许按「这行里出现了 cookie 字样」整行遮掉:
#: `cannot decrypt v10 cookies: no key found` 这类警告是 `login.classify` 分开「读不出 cookie」
#: 和「没登录」的唯一线索。
_SECRET_VALUE = re.compile(r'((?:set-)?cookies?|authorization|password|token)'
                           r'(["\']?\s*[:=]\s*)(.+)$', re.I)


def _hide(match):
    """像凭据的值才遮,而且从它开始遮到行尾(cookie 头是 `k=v; k=v; …`)。判据看第一段:
    长,或者是个 `k=v`;「no key found」这种人话留着。"""
    head = match[3].split(';')[0].split(',')[0].strip()
    looks_secret = len(head) >= 24 or ('=' in head and len(head) >= 8)
    return match[1] + match[2] + ('[已遮蔽]' if looks_secret else match[3])


#: 单行上限,量的是剪过之后的那一行(见 `redact`):原样的元数据行可以有十几 MiB,
#: 绝大部分是会被剪掉的 `automatic_captions`。
_LINE_CAP = 4 * 1024 * 1024
#: 一次调用的输出总上限。
_OUTPUT_CAP = 8 * 1024 * 1024
#: 解析之前的硬天花板:`json.loads` 一行约占原文 4 倍内存,真实元数据远到不了这儿。
_PARSE_CAP = 64 * 1024 * 1024
#: 超限那一行写进文件的替身。不许长得像 JSON(不以 `{` / `[` 开头),否则 `diagnostics()`
#: 会把它滤掉。消费方只许过 `lost()` / `dropped()` 认它。
OVERSIZE = 'kb:这一行输出超过了单行上限,整行没有写盘'
#: 「东西是本机那道上限丢的」这一档:`LOCAL` 上游唯一一个有自己说法的档(`login.MESSAGES`),
#: 因为它的原文里一定还混着 yt-dlp 自己的警告。
CAPPED = 'output_cap'


def lost(text) -> int:
    """这份输出里有几行是本机那道单行上限丢掉的。只认行首:行首那一份只有 `redact` 写得出来
    (工具自己印出以它开头的话会被垫一个空格),控制信号不许和内容混起来。
    """
    return sum(1 for line in str(text or '').splitlines() if line.startswith(OVERSIZE))


def dropped(text, noise, what='yt-dlp 取到了东西，但有一行超过了本机的单行上限、没有写盘'):
    """这份输出里有我们自己丢掉的那一行就按本机失败抛。所有读日志的解析口都要过它:
    谁报的错不许由各抛异常处自己决定。
    """
    if lost(text):
        raise ToolFailure(what, noise, CAPPED, LOCAL)


def flooded(noise=''):
    """一次调用的输出总量撞上本机上限。和 `dropped` 同一档(裸 `RuntimeError` 会被按 YouTube 算)。"""
    return ToolFailure(f'工具输出异常过大（超过本机的总量上限 {_OUTPUT_CAP // 1024 // 1024} MiB），已停止本次处理',
                       noise, CAPPED, LOCAL)


def translated(item) -> bool:
    """这一条字幕是不是 YouTube 现场翻译出来的(链接带 `tlang`)。口径只有一份:
    `media.tracks` 选轨时排除它们,`redact` 写盘前剪掉它们。
    """
    # 子串只是快路,结论仍由解析给(别的参数值里也可能恰好有这几个字)。
    url = str(item.get('url') or '') if isinstance(item, dict) else ''
    return 'tlang' in url and bool(parse_qs(urlsplit(url).query).get('tlang'))


def trim(value):
    """写盘前把永远用不上的那一大块剪掉:`automatic_captions` 里的现场翻译条目
    (yt-dlp 没有开关能不生成它们)。只剪条目、不改结构;剪空了的键整个去掉。
    """
    if not isinstance(value, dict) or not isinstance(value.get('automatic_captions'), dict):
        return value
    kept = {}
    for key, items in value['automatic_captions'].items():
        if not isinstance(items, list):
            kept[key] = items
            continue
        original = [item for item in items if not translated(item)]
        if original:
            kept[key] = original
    return {**value, 'automatic_captions': kept}


def _oversize(size: int) -> bytes:
    return f'{OVERSIZE}({size / 1024 / 1024:.1f} MiB,上限 {_LINE_CAP // 1024 // 1024} MiB)\n'.encode('utf-8')


def redact(line: bytes) -> bytes:
    """一行输出在写进文件之前就把凭据抹掉,并剪掉用不上的那一大块。

    JSON 行先解析、过 `scrub()` 和 `trim()`,剪完再量单行上限(先量会把剪完其实很小的行整行丢掉)。
    解析不了的照非 JSON 行处理:先量上限,再只遮凭据的值。
    """
    if len(line) > _PARSE_CAP:
        return _oversize(len(line))
    stripped = line.strip()
    if stripped.startswith((b'{', b'[')):
        try:
            cleaned = (json.dumps(trim(scrub(json.loads(stripped))), ensure_ascii=False) + '\n').encode('utf-8')
        except (ValueError, RecursionError):
            # 嵌套过深和语法不对是同一件事。`scrub` 和序列化也是递归的,要一起罩在这道保护里。
            pass
        else:
            return cleaned if len(cleaned) <= _LINE_CAP else _oversize(len(cleaned))
    if len(line) > _LINE_CAP:
        return _oversize(len(line))
    text = _SECRET_VALUE.sub(_hide, line.decode('utf-8', errors='replace'))
    # 行首那一份替身只许 `redact` 写得出来(见 `lost`)。
    return ((' ' + text) if text.startswith(OVERSIZE) else text).encode('utf-8')


def pump_output(stream, path, state):
    """把子进程输出边读边脱敏地写进 `path`。

    这是凭据进磁盘的唯一边界:脱敏必须发生在写之前(强杀或断电不会执行 finally,原始输出
    不许先落盘再清)。文件按 0600 创建。
    """
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as log:
            for raw in stream:
                data = redact(raw)
                state['bytes'] += len(data)
                if state['bytes'] > _OUTPUT_CAP:
                    state['oversize'] = True
                    return
                log.write(data)
                log.flush()
    except (OSError, ValueError, MemoryError, RecursionError) as error:
        # `MemoryError` / `RecursionError` 也要落在这儿(后者是兜底带):漏出去的话泵线程静默死掉、
        # `failure` 仍是 `None`,这一轮会按 yt-dlp 自己的退出码结算。
        state['failure'] = error
    finally:
        state['done'] = True
        try:
            stream.close()
        except OSError:
            pass


#: 这一段里每一次子进程调用的诊断。`None` = 现在没人收(轮外、单元测试直接调 `run`)。
_HEARD = contextvars.ContextVar('youtube_heard', default=None)


@contextlib.contextmanager
def heard():
    """开一本诊断账:这一段里每一次子进程调用的原话都落进去,成功、半截、失败都落。

    「这条诊断有没有发生」不许由「后面那一步成不成」推断:只在 `media.run` 的完成边界记一处
    (`record`),调用方只负责开账和读账。账按段开,套着开时内层挡住外层(谁开的账谁收)。
    """
    ledger = []
    token = _HEARD.set(ledger)
    try:
        yield ledger
    finally:
        _HEARD.reset(token)


def record(noise, origin=YOUTUBE):
    """在共同完成边界记一笔(只许 `media.run` 的 `finally` 调)。上游要跟着记:
    本机工具的话不许进 YouTube 那套判据。"""
    ledger = _HEARD.get()
    if ledger is not None and noise:
        ledger.append({'origin': origin, 'noise': noise})


def witnessed(ledger, origin=YOUTUBE):
    """这本账里某一个上游说过的那几句原话,按发生顺序。"""
    return [item['noise'] for item in (ledger or []) if item['origin'] == origin]


@contextlib.contextmanager
def on_disk(what):
    """本机文件操作:失败一律标 `LOCAL`(裸着抛会被 `login.coded` 按 YouTube 算、判成读不出 cookie)。"""
    try:
        yield
    except OSError as error:
        raise ToolFailure(f'{what}：{error}', '', '', LOCAL) from None
