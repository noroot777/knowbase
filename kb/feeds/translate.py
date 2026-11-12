# -*- coding: utf-8 -*-
"""外文订阅条目的中文化:抓进来是英文,落进知识库之前先译成中文。

硬约束在 `docs/decisions/translate.md` 第一节 —— 改这块之前先读那一份。

翻译放在导出之前而不是阅读时:vault 的 markdown 是事实来源,索引、提取、检索、日报都读它。
判定不花钱(`registry.text_language`),只有判成外文的才调模型;一条译一次,结果落在
feed_items 的 title_zh/body_zh 上。
还排在翻译队列里的条目这一轮先不导出(见 `queued_sql`);重试 `MAX_TRIES` 次仍然译不动
的才按原文导出。
"""
from __future__ import annotations

import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from kb.feeds import registry as reg
# 「哪些条目算在这一轮里」的判据全在 `translate_scope`,这里原样再导出(外面照旧
# `translate.queued_sql()` / `translate.stuck()`)。
from kb.feeds.translate_scope import (            # noqa: F401 - 再导出
    MAX_TRIES, RETRY_SQL, ScopeChanged, clear_manual, manual_sql, pending,
    queued_sql, requeue_failed, scope_signature, stuck, _retry_where,
)
from kb.pipeline_state import _state
from kb.feeds.exclusion import failure
from kb.feeds import markdown_blocks

# 一条正文最多译多少字:超出部分不译,末尾注明并指向原文。
MAX_BODY = int(os.environ.get('KB_TRANSLATE_MAX_BODY', '12000'))
CHUNK = 3000            # 单次请求的正文上限,按段落切,不切断句子
WORKERS = 3             # 并发度:中转站限流下 3 条并行已经够快,再高容易 429
# 连着这么多条都败在服务那一侧、中间一条没成,就当这一轮服务不可用:余下的不再发,
# 留到下一轮。取两倍并发,是让在途的那一批回来之后再看一批。
OUTAGE_AFTER = 2 * WORKERS

_TRUNCATED = '\n\n> 原文较长，以上为前 {n} 字的中文翻译，完整内容请打开原文。'
NOTE = '> 本文由英文原文自动翻译，专有名词保留原文；如有歧义请对照原文。'

_RULES = """把下面的内容翻译成简体中文。

要求:
- 只输出译文本身,不要解释、不要前言、不要额外添加代码围栏。
- 保持原有的段落与换行结构,不要合并或拆分段落。
- 产品名、公司名、人名、代码、命令、URL、缩写保留原文,不要音译。
- 保留 Markdown 标题、列表、表格、链接格式；不要给整篇输出额外套代码围栏。
- KB_PRESERVE_ 开头的占位标记必须原样保留、单独一行，不要翻译、修改、重复或删除。
- 不增不减不总结:原文说什么就译什么。"""

_WITH_TITLE = _RULES + """

严格按下面的格式输出:
###TITLE###
(标题的译文)
###BODY###
(正文的译文)

标题:
{title}

正文:
{body}"""

_BODY_ONLY = _RULES + """

正文:
{body}"""

# 标题单独译:正文为空的条目(social 那类短动态)用它,正文回包里漏了标题
# 分隔标记时也用它补一次。
_TITLE_ONLY = _RULES + """

只译下面这一行标题,直接输出译文本身,不要加标记:
{title}"""


def _model():
    from kb import llm, llm_stages
    m = llm_stages.stage_model('translate')
    if not llm.has_key(m.provider):
        raise RuntimeError(f'{m.provider} 还没配 API key,无法翻译外文内容')
    return m


def _call(prompt: str, model) -> str:
    from kb import llm
    out = llm.chat(prompt, model, max_tokens=8192, timeout=180, whole=True).strip()
    if not out:
        raise RuntimeError('模型返回了空译文')
    return out


_PROBE = '只回复两个字：在的'


def _alive(model) -> bool:
    """问一句最短的话,看模型服务此刻通不通。只在一轮收尾、手里还有败在服务那
    一侧的条目而之后没有任何一条译成时问一次(见 `translate_pending`)。

    服务答了就算通 —— 哪怕答的是一个拒绝:那说明毛病不在「连不上、没人接」。
    """
    from kb import llm
    try:
        llm.chat(_PROBE, model, max_tokens=64, timeout=30)
    except llm.Unavailable:
        return False
    except Exception:                                # noqa: BLE001 - 答了,只是答的是拒绝
        return True
    return True


def _split(body: str) -> list[str]:
    """按段落切成不超过 CHUNK 的块。单段超长时硬切,总比整条译不动强。"""
    chunks: list[str] = []
    for para in body.split('\n\n'):
        while len(para) > CHUNK:
            chunks.append(para[:CHUNK])
            para = para[CHUNK:]
        if not chunks or len(chunks[-1]) + len(para) + 2 > CHUNK:
            chunks.append(para)
        else:
            chunks[-1] += '\n\n' + para
    return [c for c in chunks if c.strip()]


def _parse_titled(out: str) -> tuple[str, str]:
    """拆 ###TITLE###/###BODY### 两段。没有分隔标记时整段当正文、标题回空串
    ——一行格式标记不能当标题写进 vault。空标题不代表"这一条译完了",
    由调用方补问一次(见 `translate_item`)。"""
    if '###BODY###' not in out:
        return '', out.strip()
    head, _, body = out.partition('###BODY###')
    return head.replace('###TITLE###', '').strip(), body.strip()


class Shelved(Exception):
    """译到一半,人把这一条暂缓 / 不再收录了 —— 余下的调用一笔都不发。

    不是失败:额度不扣、错误不记,恢复之后照旧回到队列。已经发出去的那一笔回包照旧
    收下,这道闸只管「别再开始新的」。
    """


def _permit(allowed) -> None:
    """每一笔出站调用之前现问一遍「现在还获准吗」:一篇长文会拆成好几块、再加一次
    补标题,只在开工时问挡不住「下一块」。

    `allowed` 为 None = 不设闸(直接调 `translate_item` 的入口)。射程见
    `kb.intake_diag.shelf.admitted`。
    """
    if allowed is not None and not allowed():
        raise Shelved()


def _title_only(title: str, model, allowed=None) -> str:
    """单独译一行标题。译不出来就抛错,让整条走失败重试。"""
    if not title.strip():
        return ''
    _permit(allowed)
    for line in _call(_TITLE_ONLY.format(title=title), model).splitlines():
        line = line.replace('###TITLE###', '').replace('###BODY###', '').strip()
        if line:
            return line
    raise RuntimeError('标题没有译出来')


def translate_item(item, model, allowed=None) -> tuple[str, str]:
    """返回 (标题译文, 正文译文)。标题和正文都得有译文才算这一条译完了。

    模型漏掉 ###TITLE### 分隔标记时补问一次标题,补不到就抛错、整条按失败计次 ——
    存成「成功、标题留原文」的话它不再进队列,标题永久是英文。
    正文为空的条目(只有一行标题的动态)不走带正文的那套格式。
    """
    original = item['title'] or ''
    if _has(item, 'body_zh') and not _has(item, 'title_zh') and original:
        # 存量半成品(见 `_requeue_partial`):正文已经是中文,只补标题,不整篇重译。
        return _title_only(original, model, allowed), item['body_zh']
    body, protected, cutoff = markdown_blocks.prepare(item['body'] or '', MAX_BODY)
    truncated = len(item['body'] or '') > cutoff
    parts = _split(body)
    if not parts:                                # 只有标题
        if truncated:
            raise RuntimeError('首个代码块超过翻译长度上限，无法保真截断，请查看原文')
        return _title_only(original, model, allowed), ''
    _permit(allowed)
    title_zh, out = _parse_titled(_call(
        _WITH_TITLE.format(title=original or '(无标题)', body=parts[0]), model))
    pieces = [out]
    for extra in parts[1:]:
        _permit(allowed)
        pieces.append(_call(_BODY_ONLY.format(body=extra), model))
    text = '\n\n'.join(p for p in pieces if p)
    if not text.strip():
        raise RuntimeError('模型返回了空译文')
    text = markdown_blocks.restore(text, protected)
    if truncated:
        text += _TRUNCATED.format(n=cutoff)
    if original and not title_zh:
        title_zh = _title_only(original, model, allowed)
    return title_zh, text


def display(item) -> tuple[str, str]:
    """落盘/展示用的标题与正文:有译文用译文,没有就用原文。

    这是「译文优先」的唯一口径,导出、面板、阅读器都过它。
    """
    title = item['title_zh'] if _has(item, 'title_zh') else ''
    body = item['body_zh'] if _has(item, 'body_zh') else ''
    return (title or item['title']), (body or item['body'])


def _has(item, column: str) -> bool:
    try:
        return bool(item[column])
    except (IndexError, KeyError):      # 老 Row 对象(迁移前取出来的)没有这列
        return False



def available() -> bool:
    """翻译这一步现在能不能真的发生(配了 key、解析得出模型)。

    来源面板据此决定「没有译文」怎么显示:能翻 = 还在等翻译、尚未入库;翻不了 = 这条只有
    原文(那时原文已按原样进 vault,`materialize()` 传 `hold_untranslated=not skipped`)。
    """
    try:
        _model()
        return True
    except Exception:                      # noqa: BLE001 - 配置问题一律当"翻不了"
        return False





# 复判的长度上限:判定规则会变的只是「短文本」那一档,够长的条目不必每轮重新判。
_RECHECK_CHARS = 400


def _label_unknown(kind: str) -> None:
    """给没判过语种的条目(lang='')标上语种,顺带复判一次短条目(短外文可能被旧规则
    判成中文)。判定纯本地,标签变了才写盘。
    """
    with reg.db() as c:
        rows = c.execute('SELECT key,title,body,lang FROM feed_items WHERE kind=? AND'
                         " (lang='' OR (lang='zh' AND length(title)+length(body)<?))",
                         (kind, _RECHECK_CHARS)).fetchall()
        for r in rows:
            lang = reg.text_language(r['title'], r['body'])
            if lang != (r['lang'] or ''):
                # 判据带上算它时那一版的内容(口径同 `_save`):这趟 SELECT 不持锁,中间
                # 那一行可能被换掉(`grab.replace` 也写 `lang`),无条件按 key 写会把旧
                # 正文的语种盖到新正文上。`rowcount == 0` = 那一版已经不在了,不是失败。
                c.execute('UPDATE feed_items SET lang=? WHERE key=? AND title=? AND body=?',
                          (lang, r['key'], r['title'], r['body']))


# 「半成品」的唯一口径:整条判成外文、原标题不空、正文有译文而标题没有。
# 这批存量 `translated_at` 非空、队列判据选不到,由 `_requeue_partial` 清回队列。
PARTIAL_SQL = "lang='en' AND title<>'' AND title_zh='' AND body_zh<>''"


def _requeue_partial(kind: str) -> int:
    """把存量半成品清回待翻译状态,让下一趟只补一次标题。返回清回几条。

    幂等。`translate_tries` 保持原样:补译标题失败照样计次,试满 `MAX_TRIES` 按原文留着。
    """
    with reg.db() as c:
        cur = c.execute("UPDATE feed_items SET translated_at='' WHERE kind=? AND"
                        f" translated_at<>'' AND ({PARTIAL_SQL})", (kind,))
        return cur.rowcount or 0


def input_version(item) -> tuple[str, str]:
    """这一次翻译请求所依据的那份输入:标题 + 正文。写回时拿它当判据,口径只有这一份。

    标题也要比:半成品那条路(`PARTIAL_SQL`)的请求输入只有标题。
    """
    return (item['title'] or '', item['body'] or '')


def _save(key: str, title_zh: str, body_zh: str, seen: tuple[str, str]) -> bool:
    """写回译文。返回写进去了没有 —— 0 行 = 这期间原文换过了。

    判据(「还是我发请求时那份标题和正文吗」)待在 UPDATE 自己的 WHERE 里,不许先 SELECT
    再比:模型请求期间正文可能被 `fulltext._save` / `scripts/feed_fulltext_recheck` 换掉
    并清空译文,旧回包按 key 盖回去就是作废的译文重新成为知识库内容 —— 它不再进队列,
    不可恢复。
    0 行什么都不动,正是要的末态:`translated_at` 没写,这一条还在队列里;`exported_hash`
    没清,vault 里那份不会被过期译文重写。
    """
    with reg.db() as c:
        # exported_hash 清空 = 让导出阶段重写这篇 md,否则 vault 里留着的还是英文。
        cur = c.execute("""UPDATE feed_items SET title_zh=?,body_zh=?,translated_at=?,
            translate_error='',translate_tries=0,translate_manual=0,exported_hash=''
            WHERE key=? AND title=? AND body=?""",
            (title_zh, body_zh, reg.now(), key, *seen))
        return bool(cur.rowcount)


def _fail(key: str, error: Exception, seen: tuple[str, str], *,
          outage: bool = False) -> bool:
    """记一次失败。返回记上了没有 —— 判据同 `_save`:基于旧正文的请求失败了,不该记在
    换过来的新内容头上(会白耗它的重试额度)。

    `outage`:这次失败不算在内容头上(判据见 `translate_pending` 的 `settle`)。那时最多
    占掉一次额度(`max(translate_tries, 1)`):服务停多久、限流多少轮都不会把内容推出
    队列;留一次而不是零次,因为「失败过」全仓按 `translate_tries>0` 认。
    """
    tries = 'max(translate_tries,1)' if outage else 'translate_tries+1'
    with reg.db() as c:
        cur = c.execute(f'UPDATE feed_items SET translate_error=?,translate_tries={tries}'
                        ' WHERE key=? AND title=? AND body=?',
                        (str(error)[:600] or type(error).__name__, key, *seen))
        return bool(cur.rowcount)


#: 「取样之后、调模型之前,人把这一条暂缓 / 不再收录了」的哨兵:不是失败也不是作废,
#: 这笔钱压根没花。射程见 `kb.intake_diag.shelf.admitted`。
_SHELVED = object()


def translate_pending(kind: str, limit: int | None = None, progress=None,
                      only_manual: bool = False,
                      source_id: int | None = None) -> dict:
    """把这个来源里待翻译的条目译成中文。返回一份成品摘要给调用方汇报。

    默认处理当前范围内全部待译条目,只有显式传入 `limit` 才限量;失败条目每轮只尝试一次。
    没配 key / 没有可用模型时直接跳过(skipped 带原因),不报错也不计重试次数。

    `only_manual` 和 `source_id` 一起才是付费边界,缺一不可:标记把「点名的」带到取数这
    一步,`source_id` 把「本次点的那个范围」带到这一步 —— 标记是持久的,清它那一步不保证
    跑得到,只按标记取数会把上一轮残留的一起译掉。
    常规同步两个都不传:按「点名的 → 失败过的 → 新的」排序取数。
    """
    # stale:回包作废的条数(请求发出之后原文被换掉,见 `_save`)。不算成功也不算失败;
    # 统计按实际写回结果报。
    summary = {'done': 0, 'failed': 0, 'left': 0, 'stale': 0, 'shelved': 0,
               'skipped': '', 'errors': [], 'failed_keys': [], 'outage': ''}
    _label_unknown(kind)
    _requeue_partial(kind)
    cond, cargs = queued_sql()          # 队列判据只有这一份,别在这里另写一遍
    if only_manual:
        cond += ' AND translate_manual=1'
    # 本次点名的那个范围。和标记是两道,不是一道(见 docstring)。
    scope, sargs = _retry_where(source_id)
    cond += scope
    cargs = [*cargs, *sargs]
    with reg.db() as c:
        # 失败过的优先(`translate_tries DESC`):升序会让译不动的永远排在从没试过的
        # 后面、迟迟轮不到重试。`translate_tries<MAX_TRIES` 是硬出口,它们不会赖着。
        sql = (
            f'SELECT * FROM feed_items WHERE kind=? AND ({cond})'
            # 手动重试排在最前面,压过「失败过的优先」:额度清零后那批否则排到队尾
            # (见 `requeue_failed`)。`key` 收尾是为了定序:`fetched_at` 只精确到秒。
            ' ORDER BY translate_manual DESC, translate_tries DESC,'
            ' fetched_at DESC, key')
        args = (kind, *cargs)
        if limit is not None:
            sql += ' LIMIT ?'
            args += (max(1, limit),)
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    # 剩几条按这一轮的射程数:只译点名条目时不拿整个来源的队列长度去减。
    summary['left'] = max(0, pending(kind, source_id,
                                     only_manual=only_manual) - len(rows))
    if not rows:
        return summary
    try:
        model = _model()
    except Exception as e:
        summary['skipped'] = str(e)
        summary['left'] = pending(kind, source_id, only_manual=only_manual)
        return summary

    from kb import llm
    down = threading.Event()
    # 连着几条败在服务那一侧。在工作线程里、失败发生的那一刻就数:结果是按取数顺序交回
    # 主循环的,排在前面的一条请求还没回来时,后面的失败主循环一条都看不见。
    streak, tally = [0], threading.Lock()

    def answered(error=None) -> None:
        with tally:
            streak[0] = streak[0] + 1 if error else 0
            if not error:                            # 有一条回来了:服务是通的
                down.clear()
                summary['outage'] = ''
            elif streak[0] >= OUTAGE_AFTER and not down.is_set():
                down.set()
                summary['outage'] = str(error)[:300]

    def one(item):
        """调模型。失败就地记错。

        第四个值是「这一条的写回落下了吗」:失败由 `_fail` 现场回答;成功的实际写入方
        是主循环里的 `_save`,这里给 True;服务那一侧的失败给 None,等主循环的 `settle`
        定下来算在谁头上之后再记。
        """
        if _state.get('stop_requested') or down.is_set():
            return item, None, None, True
        # 派发前再问一次「这一条还获准吗」:取数是整批一次,派发时可能已经过了很久,
        # 而这是一笔还没花的钱。和 `_save` 刻意不对称:已经付过钱的回包照旧收下。
        from kb.intake_diag import shelf

        def allowed() -> bool:
            return shelf.admitted(item['key'])

        if not allowed():
            return item, None, _SHELVED, True
        try:
            # 闸交到每一笔调用之前(`_permit`)。
            done = translate_item(item, model, allowed)
            answered()
            return item, *done, True
        except Shelved:
            # 译到一半被搁置:一个字都不写,额度和错误不动;已到手的几块就地丢掉
            # (存一半比不存更坏)。
            return item, None, _SHELVED, True
        except llm.Unavailable as e:
            answered(e)
            return item, None, e, None
        except Exception as e:                       # noqa: BLE001 - 逐条隔离
            return item, None, e, _fail(item['key'], e, input_version(item))

    def note(item, error, recorded: bool) -> None:
        if not recorded:                             # 原文已经换过,这次失败不算它的
            summary['stale'] += 1
            return
        summary['failed'] += 1
        # key 也记下来:导出那头靠它把「本轮新失败」和「此前失败、还排着队」分开报
        # (见 `sync._export`)。
        summary['failed_keys'].append(item['key'])
        summary['errors'].append(failure(item, error, kind, 'translate'))

    # 败在服务那一侧、还没定下来算在谁头上的那几条。**每一次请求的归属由它自己的错误
    # 说了算**:服务明说是它的事(`llm.Unavailable`:限流、5xx、连不上)就永远不算在内容
    # 头上 —— 别的条目译成了只说明另一次请求在另一个时刻成了。只有没等到回复的那一档
    # (`llm.NoReply`:超时、空回包)要看「服务此刻通不通」:之后这一轮有条目译成了,或
    # 收尾时 `_alive` 有人答,毛病多半在这一条自己(太长、被滤空),照常计次;都没有就是
    # 服务停了。
    waiting: list = []

    def settle(outage: bool) -> None:
        for item, error in waiting:
            spared = outage or not isinstance(error, llm.NoReply)
            note(item, error, _fail(item['key'], error, input_version(item), outage=spared))
        waiting.clear()

    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix='translate') as pool:
        for item, title_zh, result, recorded in pool.map(one, rows):
            if isinstance(result, Exception) and recorded is None:
                waiting.append((item, result))
            elif isinstance(result, Exception):
                note(item, result, recorded)
            elif result is _SHELVED:
                # 中途被暂缓 / 不再收录:一次模型调用都没买,额度和错误不动。
                # 不混进 `stale`(那一档是译完了、原文已换、译文作废)。
                summary['shelved'] += 1
            elif result is None:                     # 收到停止请求,剩下的留给下一轮
                summary['left'] += 1
            elif _save(item['key'], title_zh, result, input_version(item)):
                summary['done'] += 1
                settle(outage=False)
            else:
                summary['stale'] += 1                # 作废,不写成功标记也不重导出
                settle(outage=False)                 # 回包是到了的,服务是通的
            if progress:
                progress(summary['done'] + summary['failed'] + len(waiting), len(rows))
    if any(isinstance(error, llm.NoReply) for _, error in waiting):
        # 只有没等到回复的那一档要问;被叫停的那一轮不问:拿不准就不计次。
        alive = not _state.get('stop_requested') and _alive(model)
        if alive:
            answered()
        settle(outage=not alive)
    else:
        settle(outage=True)
    return summary


def summarize(summary: dict) -> str:
    if summary['skipped']:
        return f"英文内容未翻译({summary['skipped']})"
    if not (summary['done'] or summary['failed'] or summary['left']
            or summary.get('stale') or summary.get('shelved')):
        return ''
    text = f"已翻译 {summary['done']} 条英文内容"
    if summary['failed']:
        text += f",{summary['failed']} 条翻译失败(仍在重试,暂不入库)"
    if summary.get('outage'):
        text += f"；模型服务这一轮不可用（{summary['outage']}），余下的没有再发"
    if summary.get('stale'):
        # 不混进 failed(那会让面板判红,而这不是故障),也不混进 left(那是「这一轮没轮到」)。
        text += f",{summary['stale']} 条的原文在这期间换过、旧译文作废(下一轮按新正文重译)"
    if summary.get('shelved'):
        # 和 `stale` 分开说:那一档是钱已经花了、结果作废,这一档是一次调用都没买。
        text += f"，{summary['shelved']} 条在这期间被暂缓或不再收录、没有翻译"
    if summary['left']:
        text += f",{summary['left']} 条留到下一轮译完再入库"
    return text
