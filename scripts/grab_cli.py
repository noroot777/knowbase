# -*- coding: utf-8 -*-
"""手动收录的非网页入口:在终端(或任何能跑命令的地方)把链接收进知识库。

入口是 `./kb.sh grab`,skill `kb-grab` 也打这一条。

这一层不做任何关于收录的判断:抓取、查重、重抓替换、起后半条链的口径只有
`kb/web/grab_api.py` 那一份(见 `docs/decisions/link-grab.md`)。这里只把参数变成请求、
按真实事实收敛「写进知识库了没有」、把结果说成终端上的一行话(或一行 JSON)。
不许进程内 import `kb.feeds.grab` 自己抓:管道跑在 kb-web 进程内,进程外抓完内容只停在
feeds.db 里、检索不到。所以和面板那颗按钮打同一个接口,服务没起由 `kb.sh` 先起。

「已存下」和「搜得到」是两件事:`/api/grab` 回的是「那一轮起跑了」,收尾要去问只读的
`/api/grab/state`、按这一篇自己的事实落终态(口径同 `grab.js` 的 `grabCheckItem`)。
回包没送达 ≠ 后端没存下来:去问一次 state,问不到就如实说「结果不确定,再投一次是
安全的」(重投按 URL 去重)。

纯标准库(`kb.sh` 用 `$BOOT_PY` 跑它,不依赖 venv)。同目录的 `grab_http.py`(通道)和它是一套,
拷到别处用要两个文件一起拷。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

# 可能被当文件直接加载(`$BOOT_PY scripts/grab_cli.py`、`spec_from_file_location`),
# 所以显式把本目录放进 sys.path。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from grab_http import (                                              # noqa: E402
    API_DEFAULT, GRAB_HTTP_SECONDS, READ_HTTP_SECONDS, ApiDown, ApiRefused,
    bad_api, get_state, normalize_api, pipeline_idle, post_grab, post_restore)

#: 等「写进知识库」那一步的默认上限。done 只要 export+index(不等 extract 调模型)。
SETTLE_SECONDS = 120
POLL_SECONDS = 1.0
#: 一条最多替它重投几次恢复。必须有上限:一直导不出去的条目否则会变成不停起管道的循环。
#: 预算在发请求之前就扣(见 `renew`):请求已生效而回包丢了的那次也要算数。
MAX_RENEWS = 2

#: 跑着的 kb-web 比代码旧时,收尾那句话要补的半句。只提示,不代劳(重启会打断正在跑的管道)。
_STALE_SERVER = ('；补这一步的接口跑着的那个 kb-web 还没有（它比代码旧）——'
                 '`./kb.sh restart` 之后再 `--state` 查一次')


# ---- 输入:一行一条地址,原样交出去 ----
# 只认「这一行整个是不是一条地址」,不认地址合不合法(后者只有后端 `grab.normalize` 说得准)。
# 不从一段文字里挑链接:挑地址是调用方(大模型,skill `kb-grab`)那一步的活;自己找链接的判据等于
# CommonMark 规范,而猜错不可恢复(见 `docs/decisions/link-grab.md` 的「为什么输入层不解析 Markdown」)。
# 不合格的那一行整体报错(`NotAnAddress`),不跳过、也不原样发:跳过会静默漏掉夹在里面的那一条,
# 原样发会部分成功、看不出哪条算哪条;报错的代价只是重贴一次。

#: 「这一行整个就是一条地址」,判据只有这一份。协议名钉死 http/https:别的后端收不了。
WHOLE_LINE = re.compile(r'^https?://\S+$', re.I)

#: 回显那一行时截到多长。剪贴板里可能是一整篇文章,整行打出来会淹掉后面那句出路。
_SNIP = 120


class NotAnAddress(ValueError):
    """标准输入里有一行不是一条地址。失败关闭:一个请求都不发。

    带着行号和那一行的开头 —— 「第几行」是用户唯一能据以改输入的信息。
    """

    def __init__(self, line_no: int, line: str) -> None:
        self.line_no, self.line = line_no, line
        shown = line if len(line) <= _SNIP else line[:_SNIP] + '…'
        super().__init__(
            f'标准输入第 {line_no} 行不是一条地址:「{shown}」\n'
            '这条入口只收一行一条地址。要从一段文字里挑出链接,交给大模型挑'
            '(它会一条一个参数传进来),或者用网页端的「手动收录」。')


def whole_line(line: str) -> bool:
    """这一行整个就是一条地址吗(是的话原样交后端,一个字符都不动)。"""
    return bool(WHOLE_LINE.match(line))


def dedupe(items) -> list[str]:
    """按出现顺序去重,空串丢掉。集合判在不在、列表保顺序(输入可能上万条,不用 `not in 列表`)。"""
    out: list[str] = []
    seen: set[str] = set()
    for one in items:
        if one and one not in seen:
            seen.add(one)
            out.append(one)
    return out


# ---- 输出:把收敛完的那几条说成终端上的话,或者一行 JSON ----
# 这一层不做任何判断:`status` 是 `verdict` 收敛好的终态,这里只管每一档各说自己那句话、
# 把后端那几个事实原样透出去。

#: 终态词 → 终端上那个前缀。每一档都有自己的话,不许几档共用一句
#: (「已存下」和「已写入知识库」混成一句就是谎报,用户搜不到)。
_LABELS = {
    'saved': '已写入知识库',
    'duplicate': '早就在知识库里了',
    'pending': '已存下，还没写进知识库',
    'bad_content': '收下的那一份看不出是正文',
    # 「没换成」和「内容不合格」是两个事实:库里那一份本来是正文、没坏,不许说成质量问题。
    'unchanged': '库里那一份没动',
    # 「收下了然后没了」和「压根没收下」是两件事:前者再投一次是重新抓一篇。
    'gone': '收下了，现在不在库里',
    'failed': '没收下',
    'unknown': '结果不确定',
    'absent': '还没收进来',
    'not_tried': '还没投',
}


def line_of(it: dict) -> str:
    """一条的人读形态:状态词 + 标题,下一行地址,再一行那句话。"""
    label = _LABELS.get(it['status'], it['status'])
    head = f"{label}  {it.get('title') or ''}".rstrip()
    rows = [head, f"  {it['url']}"]
    if it.get('detail'):
        rows.append(f"  {it['detail']}")
    return '\n'.join(rows)


def record_of(it: dict) -> dict:
    """一条的机读形态(JSONL 一行)。skill `kb-grab` 读的就是这个。

    `status` 是收敛之后的终态,另把后端那几个事实原样透出,调用方要能自己复核。
    """
    res, state = it.get('res') or {}, it.get('state') or {}
    return {'url': it['url'], 'status': it['status'], 'title': it.get('title') or '',
            'detail': it.get('detail') or '', 'label': _LABELS.get(it['status'], it['status']),
            # 缺证据不是 0:回包丢了的那一次可能真的新建了一条,那时给 `null`。
            'added': res.get('added', 0) if res else None,
            'duplicate': bool(res.get('duplicate')),
            'replaced': res.get('replaced'), 'kind': state.get('kind') or res.get('kind') or '',
            # 没查过不许编码成「确认未完成」:幂等那一档不查 state,而回包里就有
            # `done=true`,只看 state 会输出 `duplicate` 配 `done=false`。
            'done': bool(state.get('done', res.get('done'))),
            'content_ok': state.get('content_ok', res.get('content_ok')),
            'owing': state.get('owing', ''), 'exported': state.get('exported'),
            'stored': state.get('stored'), 'indexed': state.get('indexed'),
            'refetch': bool(it.get('refetch')), 'renews': it.get('renews', 0)}


def _emit(items: list[dict], as_json: bool) -> None:
    for it in items:
        print(json.dumps(record_of(it), ensure_ascii=False) if as_json else line_of(it))
    if not as_json and len(items) > 1:
        tally: dict[str, int] = {}
        for it in items:
            tally[it['status']] = tally.get(it['status'], 0) + 1
        parts = [f'{n} 条{_LABELS.get(s, s)}' for s, n in tally.items()]
        print(f"共 {len(items)} 条:" + '、'.join(parts))


def renew(api: str, it: dict, *, timeout: float) -> None:
    """让服务端按这一条自己的归属把后半条链补起来 —— `POST /api/grab/restore`。

    不自己打 `/api/pipeline/run`:那要这边替后端决定「这一条属于哪个来源」,写死 `inbox`
    在跨来源时一个字都补不上。恢复的不变量留在服务端一处(`grab_api._duplicate`)。

    打的是独立路径,不是 `/api/grab` 加一个字段:`/api/grab` 的契约是「在就恢复、不在就
    抓一篇新的」,等待期间那一行被清理掉时重投会把它重新建出来。收窄必须在协议边界上
    成立 —— 没重启的旧服务会忽略不认识的字段,而独立路径在那种服务上回 404,这边据此
    到此为止。一样不带 `refetch`:恢复要补的是后半条链,不是换内容。

    回包只用来看「起跑了没有」,不覆盖 `it['res']`(那里存着本次动作的证据,如 `replaced`)。
    """
    it['renews'] += 1          # 预算在发请求之前扣(见 MAX_RENEWS)
    try:
        it['renewed'] = post_restore(api, it['url'], timeout=timeout)
    except ApiRefused as e:
        if e.code == 404:
            # 跑着的 kb-web 比代码旧、没有这条路。到此为止,不许换回那条会创建内容的路;
            # 库里那一份没动,所以不算失败,收尾说清要重启(`_STALE_SERVER`)。
            it['renews'], it['no_restore'] = MAX_RENEWS, True
        raise


# ------------------------------------------------------------------ 这一条怎么说

def verdict(res: dict, state: dict | None, *, refetch: bool = False,
            acked: bool = True) -> tuple[str, str]:
    """这一条此刻的终态词 + 那句话。纯函数,所有输出都过它。

    两种事实分开,不许互相顶替:`res` 是本次动作的证据(换成了没有),`state` 是库里那一篇
    此刻的样子(在不在、是不是正文、搜得到吗)。`res` 说不出「现在是什么」;`state` 说不出
    「这一次结束了没有」(`acked=False` = 没拿到明确回答,库里的旧快照不许终结这一条),
    也否认不了已确认发生过的写入。各分支的依据写在分支上。

    档位和界面那一侧(`grab.js` 的 `grabCheckItem`)一一对应。
    """
    # 先处理「这一行还在不在」:库里没有它时,后面关于质量/替换的结论说的都是一篇不存在的文章。
    if state is not None and not state.get('known'):
        if not acked:
            # 空快照证明不了「那次投递不会写入」:说「没收下」会让人立刻重投,
            # 原动作随后写进去就变成抓了两次。
            return 'unknown', ('投出去了，这一刻库里还没有这一行 —— 那一次的回包'
                               '丢了，它可能还在抓；稍后 --state 再查一次，别急着'
                               '重投')
        # 判据宽一点:`replaced` 键存在(哪怕值是 False)就证明后端对这一条做过替换尝试、
        # 它当时在库里。
        if (res.get('added') or res.get('duplicate')
                or res.get('replaced') is not None):
            # 已确认发生过的保存,「现在没有了」是之后被删了:报 `failed` 会让人照着重投、
            # 原地再抓一遍。
            return 'gone', ('这一条后端确认收下了，但现在库里已经没有这一行'
                            '了 —— 等待期间被清理或删掉了；还要的话再投一次')
        return 'failed', '库里没有这一行，这条没存下来；再投一次'
    if res.get('replaced') is False:
        if state is None:
            # 缺当前证据时不发布质量结论(回包里的 `content_ok` 是请求开始那一刻的):
            # 停在不确定,由 `_settled` 去查一次只读。
            return 'unknown', '这次重抓没换成；库里那一份现在是什么样还没核到'
        # 重抓没换成,分两种:库里那一份本身不是正文 → `bad_content`(再 --refetch 有意义);
        # 内容相同或被别人换过 → `unchanged`。是不是正文只认 `state`,不认回包。
        if not state.get('content_ok'):
            return 'bad_content', (res.get('detail')
                                   or '这次重抓没换成，库里那一份还是看不出是正文')
        # 库里现在是正文,不许转述回包里那句按旧质量写的话。只有 `done` 之后 `unchanged`
        # 才是终态;还欠导出/索引的往下走到 `pending`,由 `settle` 走只恢复、不创建那条路。
        if state.get('done'):
            return 'unchanged', ('这次重抓没换成（抓到的内容相同，或者这期间已经'
                                 '有人换过）；库里那一份是正文，全文检索里搜得到')
    if state and state.get('known') and not state.get('content_ok'):
        if not acked:
            # 这份坏内容是动作开始之前的事实:没拿到回包的那一次可能随后把它换掉,
            # 所以停在不确定,不许凭它叫人再投一次。
            return 'unknown', ('投出去了，回包丢了；库里那一份还是动作之前那一版'
                               '（看不出是正文），这一次换没换成核不出来 —— 稍后'
                               ' --state 再查一次，别急着重投')
        return 'bad_content', '加 --refetch 会重抓一次，确认得了就把它换掉'
    if res.get('content_ok') is False and not state and not res.get('replaced'):
        # 换成了的那一档不许走这里:那时回包里的 `content_ok` 仍是库里旧那一份的判断。
        return 'bad_content', res.get('detail') or '库里那一份看不出是正文'
    if state and state.get('done'):
        if refetch and not res:
            # 显式重抓的回包丢了、而库里旧那一版本来就 `done`:证明不了这次替换成功,
            # 不许报「已写入」,停在不确定。
            return 'unknown', ('库里那一份是走完整条链的，但这次重抓换没换成核不'
                               '出来；再 --refetch 一次是安全的（换不换得成由后端'
                               '那八道准入和 CAS 定）')
        label = '已经按这次重抓到的内容换掉了；' if res.get('replaced') else ''
        return 'saved', label + '全文检索里搜得到了'
    if state is None:
        # 没能问到这一篇的事实,不许替它下结论。
        return 'unknown', res.get('detail') or '没核到这一篇的结果'
    owes = state.get('owing') or '还没写进知识库'
    # 重抓没换成那一条也会落到这儿(好正文、还欠后半条链):动作那个事实要留在话里。
    head = ('这次重抓没换成（库里那一份本来就是正文）；'
            if res.get('replaced') is False else '')
    return 'pending', head + owes + (state.get('resume') or '').replace('，', '；', 1)


def _settled(it: dict) -> bool:
    """这一条还用等吗。判据是「本次那个动作终结了没有」,不只是档位那个词。

    还要等的:`pending`、`writing`、没拿到明确回答的 `unknown`(后端可能正停在取页中间)、
    还没拿 `state` 作证的 `bad_content`。拿到了明确回答、也核过 `state` 的 `unknown` 是终态;
    预算用完时留在 `unknown`,不许因为等不到就改口说「确定没存下」。
    """
    status = it['status']
    if status == 'bad_content':
        return it.get('state') is not None
    if status == 'unchanged':
        # 交付没完就不许停止等待和补写。和归并层重复的一道,有意不押在上游某一个分支上。
        return bool((it.get('state') or {}).get('done'))
    if status in ('saved', 'duplicate', 'failed', 'gone', 'not_tried'):
        return True
    if status == 'unknown':
        return bool(it.get('acked', True)) and it.get('state') is not None
    return False


def _left(deadline: float, cap: float) -> float:
    """这一次请求最多还能等多久:剩余预算和单次上限取小的那个。

    不抬底:返回 0 或负数时调用方据此不发这一次请求(抬到「至少 1 秒」的话,预算耗尽后
    每条还能再发一个请求)。它管的是「还发不发下一个请求」,管不到一个已发出的请求读多久
    (socket 超时是两次收包之间的空闲上限),所以对外只能说「轮询的预算」,不是硬上限。
    """
    return min(cap, deadline - time.monotonic())


def settle(api: str, items: list[dict], *, deadline: float) -> None:
    """轮询到每条都有终态,或者等满。原地改 items。

    问不出来的那一轮不重算档位:拿 `state=None` 去重算会把「已经换成、只是这次没问到」
    判成 `bad_content` 并停止等待。

    管道空着而还有没写进去的 → 让服务端按那一条的归属补一次(`renew`)。一轮只补一条:
    那一轮是该来源的全量待办,同来源的其余几条一起带上,跨来源的在后面的轮次各自补
    (不许合成一次写死来源的补跑)。

    超时不谎报:最后一次问到的事实就是那句话。
    """
    while True:
        waiting = [it for it in items if not _settled(it)]
        if not waiting:
            return
        for it in waiting:
            # 每一次请求之前都看预算,不是整批查完才看:否则 N 条慢查询各等各的,
            # 说出去的秒数就不是上限了。
            budget = _left(deadline, READ_HTTP_SECONDS)
            if budget <= 0:
                return
            try:
                fresh = get_state(api, it['url'], timeout=budget)
            except RuntimeError:
                continue              # 这一轮问不出来:保持原档,别拿 None 重算
            it['state'] = fresh
            # 回包丢了的那一条,标题只有只读这一问答得出来。
            it['title'] = it['title'] or fresh.get('title') or ''
            it['status'], it['detail'] = verdict(it['res'], fresh,
                                                 refetch=it['refetch'],
                                                 acked=it['acked'])
        waiting = [it for it in items if not _settled(it)]
        if not waiting:
            return
        budget = _left(deadline, READ_HTTP_SECONDS)
        if budget <= 0:
            return
        if pipeline_idle(api, timeout=budget) is True:
            for it in waiting:
                # 只给 `pending`(库里有这一行、就差后半条链)的补;别的档没有可补的那一步,
                # 服务端也会拒,只会白占预算。
                if it['status'] != 'pending' or it['renews'] >= MAX_RENEWS:
                    continue
                budget = _left(deadline, GRAB_HTTP_SECONDS)
                if budget <= 0:
                    return
                try:
                    renew(api, it, timeout=budget)
                except RuntimeError:
                    pass    # 预算已经扣了(那次请求可能已经生效),下一轮按事实再看
                break
        if time.monotonic() >= deadline:
            return
        time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))


def new_item(url: str, *, refetch: bool = False) -> dict:
    """一条输入的结果对象(调用方先把它建好放进列表,再去打接口)。"""
    return {'url': url, 'res': {}, 'state': None, 'status': 'not_tried',
            'detail': '还没投 —— 前面那一条就打不通服务了', 'title': '',
            'refetch': bool(refetch), 'renews': 0,
            # 本次那个动作终结了没有(拿到 200 回包、或被 4xx 明确拒了);见 `verdict` 的 `acked`。
            'acked': False}


def collect(api: str, it: dict) -> None:
    """投一条,原地填充 `it`。回包落地即为初始档位(还要不要等由 `settle` 定)。"""
    url = it['url']
    try:
        it['res'] = post_grab(api, url, it['refetch'])
    except ApiDown as down:
        # 回包没送达 ≠ 后端没存下来:去问一次只读那一问,问不到才把通道那句话抛上去。
        try:
            it['state'] = get_state(api, url)
        except RuntimeError:
            it['status'] = 'unknown'
            it['detail'] = f'投出去了，但结果核不到:{down}'
            raise ApiDown(str(down)) from None
        it['title'] = it['title'] or it['state'].get('title') or ''
        it['status'], it['detail'] = verdict({}, it['state'], refetch=it['refetch'],
                                             acked=False)
        if it['status'] == 'pending':
            it['detail'] = '连接断在半路：' + it['detail']
        return
    except ApiRefused as e:
        # 4xx 那一句就是「为什么没收下 + 下一步」,原样交给用户。这一档动作终结了:
        # 准入排在写库之前,拒了就一个字节都没写。
        it['status'], it['detail'] = 'failed', str(e)
        it['acked'] = True
        return
    it['acked'] = True          # 拿到明确回答了:下面几档都按它说的算
    res = it['res']
    it['title'] = res.get('title') or ''
    # 顺序就是判据的优先级,不许按 `content_ok` 先判:重抓换成了的那一档,回包里的
    # `content_ok` 仍是库里旧那一份的判断。
    if res.get('replaced') is False:
        # 明确没换成,此刻还不算终态:库里那一份是不是正文要 `settle` 查一次 `state` 再重算。
        it['status'], it['detail'] = verdict(res, None)
    elif res.get('pipeline'):
        # started / busy 两档都要收敛(busy 靠 `settle` 让服务端补一次);重抓换成了的也在这里。
        it['status'], it['detail'] = 'writing', res.get('detail') or ''
    elif res.get('content_ok') is False:
        # 内容不对、而且没起任何一轮:这一档要人再动一次手。
        it['status'], it['detail'] = verdict(res, None)
    elif res.get('duplicate') is True and res.get('done') is True:
        # 幂等那一档:库里那一行走完整条链了,这一次不占管道。要正面证据(`duplicate` 且
        # `done`),不能按「少了 pipeline 这个字段」推。
        it['status'], it['detail'] = 'duplicate', res.get('detail') or ''
    else:
        # 既没起管道、也没有「走完整条链」的证据:不替它下结论,`verdict` 给 `unknown`,
        # `_settled` 会去只读问一次再重算。
        it['status'], it['detail'] = verdict(res, None)


def recheck(api: str, it: dict) -> None:
    """`--state`:只读问一句这一条此刻在知识库里是什么状态,原地填充 `it`。不抓取、不起管道、不写。"""
    try:
        it['state'] = state = get_state(api, it['url'])
    except ApiRefused as e:
        # 4xx:多半是「这一串不是一条链接」。原样转述,不抛 traceback。
        it['status'], it['detail'] = 'failed', str(e)
        return
    except ApiDown as down:
        # 「现在查不到」不是「还没投」:只读这一问没有投递这个动作,不许留着 `not_tried`
        # 那句默认文案。
        it['status'] = 'unknown'
        it['detail'] = f'现在查不到，不能确定这篇存过没有:{down}'
        raise
    it['url'] = state.get('url') or it['url']
    it['title'] = state.get('title') or ''
    if not state.get('known'):
        it['status'], it['detail'] = 'absent', '还没收进来'
    elif not state.get('content_ok'):
        it['status'], it['detail'] = 'bad_content', '加 --refetch 会重抓一次'
    elif state.get('done'):
        it['status'], it['detail'] = 'saved', '全文检索里搜得到了'
    else:
        it['status'] = 'pending'
        it['detail'] = (state.get('owing') or '还没写进知识库') + (state.get('resume') or '')


def _targets(args: argparse.Namespace) -> list[str]:
    """命令行上/标准输入里要收的那几条。`-` = 从标准输入读。

    地址由调用方给定,原样交给后端,一个字符都不动:合不合法只有 `grab.normalize` 说得准,
    剥尾部标点会把合法地址改成另一篇真实存在的文章。参数那一侧不校验形状(后端会逐条回
    「这不是一条链接」);标准输入那一侧要校验(`_from_stdin`)。
    """
    out: list[str] = []
    for raw in args.url:
        out.extend(_from_stdin() if raw == '-' else [raw.strip()])
    # 去重的口径只有 `dedupe` 一份,这边不再写一遍。
    return dedupe(out)


def _from_stdin() -> list[str]:
    """标准输入:一行一条地址,逐行原样交出去。

    空行跳过,前后空白剥掉;余下每一行都得整个就是一条地址,否则 `NotAnAddress`
    (退出 2、指出第几行、一个请求都不发)。不从一段文字里挑链接,理由见上面输入那一段。
    """
    out: list[str] = []
    for no, line in enumerate(sys.stdin.read().splitlines(), 1):
        if not (bare := line.strip()):
            continue
        if not whole_line(bare):
            raise NotAnAddress(no, bare)
        out.append(bare)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog='kb.sh grab', description='手动收录:把链接抓进知识库(网页端那颗按钮的命令行版)')
    p.add_argument('url', nargs='+', metavar='链接',
                   help='要收录的链接,可给多条;`-` = 从标准输入读,一行一条'
                        '(空行跳过;掺了叙述文字的那一行会报错、一个请求都不发)')
    p.add_argument('--api', default=API_DEFAULT, help=f'kb-web 地址(默认 {API_DEFAULT})')
    p.add_argument('--refetch', action='store_true',
                   help='库里已经有这一条时重抓一次,确认得了就把它换掉')
    p.add_argument('--state', action='store_true',
                   help='只查状态:不抓取、不起管道、不写一个字节')
    p.add_argument('--json', action='store_true', help='一行一条 JSON(给程序读)')
    p.add_argument('--no-wait', action='store_true',
                   help='不等「写进知识库」那一步,投完就返回')
    p.add_argument('--timeout', type=float, default=SETTLE_SECONDS,
                   help=f'等「写进知识库」的轮询预算,最多多少秒'
                        f'(默认 {SETTLE_SECONDS:.0f})')
    # `kb.sh` 在起服务之前拿它校验一次参数(`--help`、拼错的选项不该先起守护进程);
    # 这一档不读标准输入、不发请求。
    p.add_argument('--parse-only', action='store_true', help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    # 打错的 `--api` 是参数错(否则在 Request 构造那一步抛 ValueError、穿过通道层)。
    # 排在 `--parse-only` 之前,`kb.sh` 的预检才挡得住它。
    if why := bad_api(args.api):
        print(why, file=sys.stderr)
        return 2
    if args.parse_only:
        # 把最终生效的地址报回去:`kb.sh` 据它决定要不要起本机那份服务(`--api` 指到别处
        # 时不该起)。和 `_request` 共用同一份规范化(`normalize_api`,协议名小写少不了)。
        print(normalize_api(args.api))
        return 0

    try:
        urls = _targets(args)
    except NotAnAddress as e:
        # 「这一行不是一条地址」是参数错,一个请求都不发:跳过它可能正好漏掉要收的那一条。
        print(f'{e}', file=sys.stderr)
        return 2
    if not urls:
        print('没给出要收录的链接', file=sys.stderr)
        return 2
    # 一条输入一个结果对象,先全建好:下面任何一步断在半路,输出里都还有它那一行。
    items = [new_item(url, refetch=args.refetch) for url in urls]
    broken = ''
    for it in items:
        try:
            (recheck if args.state else collect)(args.api, it)
        except ApiDown as e:
            # 通道都打不通了:后面几条不投(它们留在 `not_tried`,如实说没试过)。
            broken = str(e)
            break
    if not broken and not args.state and not args.no_wait:
        settle(args.api, items, deadline=time.monotonic() + max(0.0, args.timeout))
    # `--no-wait` 下 `writing` 就是终态:那一轮起跑了,但我们没等它。
    for it in items:
        if it['status'] == 'writing':
            it['status'] = 'pending'
            it['detail'] = it['detail'] or '正在写入知识库，稍后 --state 查一次'
        if it.get('no_restore'):
            # 补后半条链那条路在跑着的服务上还不存在(它比代码旧):档位照旧,
            # 但要说清下一步是重启。
            it['detail'] = (it['detail'] + _STALE_SERVER).lstrip('；')
    _emit(items, args.json)
    if broken:
        print(f'打不通 kb-web({args.api}):{broken}\n'
              '服务没起就 ./kb.sh start;起着的话看一眼 ./kb.sh logs', file=sys.stderr)
    # 非 0 的判据是「这一条此刻没在知识库里躺好」,不是「出错了」:`gone` 也算。
    bad = [it for it in items
           if it['status'] in ('failed', 'unknown', 'not_tried', 'gone')]
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
