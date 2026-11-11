# -*- coding: utf-8 -*-
"""聚合型订阅的正文补抓:feed 只给一个壳,就去原文链接把正文取回来。

- 排在翻译之前(见 `kb.collectors.feeds.FeedCollector.materialize`):还排在抓取队列里的
  条目既不翻译也不导出(`translate.queued_sql` 和 `sync._export` 各认一次本模块的
  `queued_sql`),否则同一条内容按壳和按全文各买一次模型调用。
- 开关是订阅级的,默认关(`subscriptions.fulltext`):本来就给全文的 feed 再抓一次是降级。
- 抓不到不挡路:壳照旧留着、条目照旧入库。再抓也不会变的当轮按壳入库,拿不准的试满
  `MAX_TRIES` 才离开队列(判据在 `_final`)。原文链接后面不是网页的要认出来
  (`readable.html_problem`),否则一份 PDF 解码出来的乱码会当成正文落库。
- 「这一页能不能被确认为正文并写进库」那道准入和手动收录共用一份(`grab_page.admit`)。
  这条链路写进去就是终态(`fulltext_at` 一落,条目退出重试队列);拒绝时一个字节都不改。
  存量里已经写死的那些这条准入救不回来:复查脚本(`scripts/feed_fulltext_recheck.py`)只认
  `readable.boilerplate_reason`,不借这几道准入(拿纯文本启发式去补会误删正常内容),
  出路是人点「重新抓一次」。
- 正文从壳换成全文之后,按旧壳算出来的提取结果要跟着作废(`retire_stale`,由
  `sync._export` 在导出之后调一次);时点是新正文真的落了盘,不是网络抓到了。

见 docs/decisions/fulltext.md。
"""
from __future__ import annotations

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor

from kb.feeds import grab_page, readable, registry as reg
from kb.feeds.exclusion import failure
from kb.feeds.fetching import FeedError, Gated, SOURCE_SECONDS, request
from kb.intake_diag import shelf
from kb.pipeline_state import _state
from kb.source_types import link_body_sql

# 整轮的墙钟预算:一轮补抓只由它封顶,不设条数上限(设了的话预算没用完、余下的壳却一次
# 都没试过)。到点没轮到的留给下一轮,不算失败。单条由 `fetching.request` 自己的
# SOURCE_SECONDS 兜底。
ROUND_SECONDS = float(os.environ.get('KB_FULLTEXT_SECONDS', '300'))
WORKERS = 3

# 抓的是网页不是 feed,Accept 要换 —— `fetching.request` 的默认头是 RSS 优先,
# 有些站会据此回一份 XML 或者干脆 406。
_HEADERS = {'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en;q=0.9,zh-CN;q=0.8,*;q=0.5'}


#: 「取样之后、发请求之前,人把这一条暂缓 / 不再收录了」的哨兵。它既不是失败也不是作废:
#: 主循环里 `_fail` 一次都不调(不扣额度、不写错误),统计单独报一个数。见 `shelf.admitted`。
_SHELVED = object()


class Unconfirmed(FeedError):
    """证据不足:这一页既没认出谁在拦、也确认不了它就是这一篇的正文。

    `fetch_pending` 把这半句话记进 `fulltext_hold` 挂起,等人看一眼(`held()`)。
    做成 `FeedError` 的子类是安全默认:谁 `except FeedError` 地消费它,就退化成普通失败
    (不写库、计次)。

    **不许和「确定关卡」(`Gated`)合成一档**:那一档是「对方拦着你」的事实断言,这一档的
    证据只是正文里那段字的形状(`grab_page.verdict` 的 B 档),不能替用户下这个判断。
    """


class Unreadable(FeedError):
    """对方答的不是一张网页(PDF、图片、压缩包,见 `readable.html_problem`)。"""


# 对方明确答了「这个地址不给你」的那些状态码之外的 4xx:说的是「等一下再来」。
_RETRY_STATUS = frozenset({408, 425, 429})


def _final(error: Exception) -> bool:
    """这一次失败是不是再抓多少次都一样 —— 是就当轮收场,不再占着重试额度。

    三类:对方自己说它拦了这一次(`Gated`)、答的不是网页(`Unreadable`)、明确的 4xx
    (401/403/404/410 这一族)—— 原因在那个地址上,不在这一次请求上。
    拿不准的一律不算(超时、连不上、解析失败、限流、5xx、没带状态码的 `FeedError`):
    它们留在原来的重试里。
    """
    if isinstance(error, (Gated, Unreadable)):
        return True
    status = getattr(error, 'status', 0)
    return 400 <= status < 500 and status not in _RETRY_STATUS


# 队列判据那一族连同 `MAX_TRIES`、`work_version` 住在 `kb/feeds/fulltext_scope.py`,这里再导出。
from kb.feeds.fulltext_scope import (MAX_TRIES,            # noqa: F401 - 再导出
                                     _eligible, exhausted_sql, held_sql, pending,
                                     queued_sql, unsettled_sql, work_version)


def fetch_one(url: str) -> tuple[str, str]:
    """抓一个原文链接,返回 `(正文纯文本, 读不懂的原因)`。

    抓得到页面但读不懂正文时正文是空串;原因只有样板区那一档给得出来,别的读不懂两个都是
    空串。走 `fetching.request`(SSRF 防护、重定向校验、大小上限、超时都在那边),这里只换
    一份 Accept。

    - 先问"这是网页吗"再解码(`readable.html_problem`):不是网页抛 `Unreadable`,不返回
      空串 —— 否则 PDF 的乱码会当成正文落库,而且面板上要说得出是哪一类。
    - 写库的准入走 `grab_page.admit`(和手动收录共用),这一次的响应头原样交给它
      (`headers=`);**不传状态码**:关卡身份只认关卡决策头(见 `page_gate.HEADERS`)。
    - 两档拒绝都抛(保证 `fetch_pending` 走 `_fail`:壳不动、`fulltext_at` 不写):确定关卡
      抛 `Gated`,当轮收场、按壳入库;证据不足抛 `Unconfirmed`,不计次、一次就挂起。
    - 响应身份那一道不在这里:`fetching.request` 认出来就抛 `Gated`,排在任何格式分派之前
      (放在这里会被下面两个 Markdown 早返回绕过)。
    """
    from kb.feeds.markdown_source import accept, fetch, from_response, target
    deadline = time.monotonic() + SOURCE_SECONDS if target(url) else None
    if markdown := fetch(url, transport=request, deadline=deadline):
        return markdown, ''
    response = request(url, accept(_HEADERS), **({'deadline':deadline} if deadline is not None else {}))
    if markdown := from_response(response):
        return markdown, ''
    if problem := readable.html_problem(response.body, response.headers):
        raise Unreadable(problem)
    seen = grab_page.admit(response.url or url,
                           readable.decode(response.body, response.headers),
                           headers=response.headers)
    if seen.gate:
        raise Gated(seen.gate)
    if seen.unsure:
        raise Unconfirmed(seen.unsure)
    return seen.body, seen.why


def body_hash(body: str) -> str:
    """`feed_items.content_hash` 在这条路上的口径。存量复查脚本换 body 时也过它:
    两边各算一遍的话 hash 对不上,一条内容会被多导出一轮。"""
    return hashlib.sha256(body.encode()).hexdigest()


def _save(key: str, body: str, seen: tuple[str, int, str, str, int]) -> bool:
    """正文落库,顺带把这一条重新排进翻译队列。返回「写进去了没有」。

    - WHERE 里带取样那一版的身份(`seen` = `work_version(item)`:`content_hash` +
      `content_rev` + `fulltext_url` + `life` + `fulltext_gen`,比的都是库里那几列的原值)。
      网络等待期间那一行可能被换掉(手动「重新抓一次」不持这一轮的维护锁),无条件按 key
      写会把人刚换的正文盖回去。`rowcount == 0` = 取样那一版已经不在了,这次结果作废。
      **不许换成 `AND body=?`**,也不许只比内容指纹:只改标题的重抓、改过去又改回来都答不
      出「还是我取样那一版吗」(五道各挡什么见 `work_version`)。
    - 「这一世没有被搁置」也在同一个 WHERE 里(`shelf.free_sql`,`_fail` 同):搁置承诺的是
      正文一个字都不动,在路上的补抓回来要作废(算 `stale`)。`translate._save` 刻意不带这
      一道 —— 那一笔模型调用已经付过钱,而它写的列不参与交付。
    - 旧译文译的是壳:`title_zh`/`body_zh`/`translated_at` 一起清掉当新内容重译,
      `translate_tries` 归零。
    - `content_kind` 改成 `content`:导出据它决定要不要写「以下为订阅源提供的摘要」。
    - `fulltext_hold` 一起清掉:正文已经确认到手,留着会让 `held()` 把它列成待办。
    - **不许清 `exported_hash`**:重导出靠 `content_hash` 变了(闸门是
      `exported_hash<>content_hash`),而 `exported_hash` 同时是「这一篇入没入过库」的事实
      来源,清掉会让已经能展开阅读的条目在面板上退回「未入库」的样子。
    - `extract_stale` 置 1:知识库里按旧壳算出来的提取结果待作废(见 `retire_stale`)。
    """
    digest = body_hash(body)
    with reg.db() as c:
        row = c.execute('SELECT title FROM feed_items WHERE key=?', (key,)).fetchone()
        if not row:                      # 这期间被存量清理删掉了,没什么可写的
            return False
        cur = c.execute(f"""UPDATE feed_items SET body=?,content_kind='content',content_hash=?,lang=?,
            fulltext_at=?,fulltext_error='',fulltext_hold='',extract_stale=1,
            content_rev=content_rev+1,
            title_zh='',body_zh='',translated_at='',translate_error='',translate_tries=0
            WHERE key=? AND content_hash=? AND content_rev=? AND fulltext_url=?
            AND life=? AND fulltext_gen=? AND {link_body_sql()}
            AND """ + shelf.free_sql(),
            (body, digest, reg.text_language(row['title'], body), reg.now(), key, *seen))
        return cur.rowcount > 0


def _fail(key: str, error: Exception | str, seen: tuple[str, int, str, str, int],
          hold: str | None = None, *, count: bool = True, settle: bool = False) -> bool:
    """这一条补抓失败了。返回「记上了没有」。

    WHERE 同 `_save`:这次失败说的是取样那一版(`seen`),那一行被换掉之后不记、不扣额度。
    不碰 `content_rev`:记一笔失败不是换内容。

    `hold` 三个值是三件事(一次尝试的结果不能充当正文身份的最终结论):
    - 非空 = 这一次判出证据不足(`Unconfirmed`):写进 `fulltext_hold`、挂起,等人看一眼;
    - `''` = 这一次查清了(`Gated`):待办跟着清掉;
    - `None`(缺省)= 什么都没查清(超时、连不上、5xx、提取器交了白卷):那一列**原样不动**,
      否则一次超时会把还悬着的待办抹掉。

    `count=False` 只给挂起那一档用:它不扣确定失败的预算(理由在 `queued_sql`)。
    `settle=True` = 这一次的原因再抓也不会变:额度一次记满,当轮离开队列、按壳走完后面的
    流程。写成「记满」而不另立一列,因为消费方认的都是 `fulltext_tries>=MAX_TRIES` 这一个
    口径(`queued_sql`、`exhausted_sql`)。
    """
    sets = ['fulltext_error=?']
    args: list = [str(error)[:600] or type(error).__name__]
    if hold is not None:
        sets.append('fulltext_hold=?')
        args.append(hold[:600])
    if settle:
        sets.append('fulltext_tries=max(fulltext_tries+1,?)')
        args.append(MAX_TRIES)
    elif count:
        sets.append('fulltext_tries=fulltext_tries+1')
    with reg.db() as c:
        cur = c.execute(f'UPDATE feed_items SET {",".join(sets)}'
                        ' WHERE key=? AND content_hash=? AND content_rev=?'
                        ' AND fulltext_url=? AND life=? AND fulltext_gen=?'
                        f' AND {shelf.free_sql()}',
                        (*args, key, *seen))
        return cur.rowcount > 0



# ---- 人工出口:看挂起了哪几条、把挂起的放回队列、把额度耗尽的额度还回去(一次网络请求都没有) ----
# 搁置和点名重试那两道见 `docs/decisions/intake-diagnostics.md`。


def held(kind: str) -> list[dict]:
    """挂起等人看一眼的那几条:判出了证据不足,自己不会再抓,人点一次 `release()` 放回队列。

    判据三条都要(`held_sql`,和 `queued_sql` 第一条同源):
    - `fulltext_hold<>''` —— 挂着一个没答案的问题;
    - `fulltext_at=''` —— 还没补到全文(冗余带:宁可少列一条);
    - 这条订阅现在还开着补抓 —— 否则 `release()` 放回队列是句空话。不许替用户把那个
      开关打开。

    不要求额度用完:挂起这一档不扣额度(`_fail` 的 `count=False`),一次就离开队列。
    """
    with reg.db() as c:
        return [dict(r) for r in c.execute(
            "SELECT key,url,title,fulltext_hold,fulltext_tries FROM feed_items fi"
            f" WHERE kind=? AND {held_sql('fi')}"
            " ORDER BY fetched_at DESC, key", (kind,)).fetchall()]


def release(keys, kind: str | None = None, lives=None) -> int:
    """人工出口:把补抓额度还给这几条,放回队列。返回真放回去了几条。

    判据全待在 UPDATE 自己的 WHERE 里(和补抓 worker 是两个写入方),`rowcount==0` 不是失败:
    - `fulltext_at=''`:这期间已经补到全文的不用管了;
    - 这条订阅还开着补抓(和 `held()` 同源):关掉之后放行是句空话,也不许替用户打开;
    - `fulltext_hold<>''`:统计按实际写入结果报,否则重复的 key、没挂起过的也算「恢复成功」。
      同一个 key 重复出现由这条覆盖,不另做去重。

    清的是额度和待办,正文一个字节都不碰。`fulltext_tries` 一起清 0(否则回到队列立刻
    撞上满额度),`fulltext_error` 一起清(否则面板显示一条已作废的失败原因)。
    `fulltext_gen=fulltext_gen+1`:放回队列 = 发一轮新的工作机会,在它之前发出去的请求
    回来 `rowcount==0`,不会把 hold 重新写上或扣掉刚还的额度(`work_version` 比这一列)。
    代次只增不复用;`fulltext_tries` / `fulltext_hold` 不能充当代次(清完和「从没挂起过」
    逐字相同)。

    `kind`:可选的来源范围,HTTP 调用点用 —— 请求体里的 key 不一定属于路由上的 kind,
    范围要约束写入本身。CLI 刻意不传(`--release <key>` 按 key 跨来源)。
    `lives`:`{key: life}`,人看着的那一世(`kb.intake_diag.warrant.life_sql`)。带了就 AND
    进 WHERE:这条被删掉又从同一个链接收回来时,不作用在新一世上。没带照旧。
    """
    from kb.intake_diag import warrant

    done = 0
    with reg.db() as c:
        for key in keys:
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            sql = ("UPDATE feed_items SET fulltext_tries=0,fulltext_hold='',fulltext_error='',"
                   'fulltext_gen=fulltext_gen+1'
                   f" WHERE key=? AND fulltext_at='' AND fulltext_hold<>'' AND {_eligible()}"
                   f" AND {shelf.free_sql()} AND ({life_cond})")
            args: list = [key, *life_args]
            if kind is not None:
                sql += ' AND kind=?'
                args.append(kind)
            done += c.execute(sql, args).rowcount
    return done


def reopen(keys, kind: str, lives=None) -> dict:
    """把点名的这几条放回补抓队列 —— 挂起的解挂、额度耗尽的还额度。

    「问题与待办」那两颗按钮(「仅重新排队」和「立即执行」)共用这一份口径。两档走各自的
    既有通道:挂起 → `release()`;额度耗尽 → 还额度,资格由 `exhausted_sql` 判。
    判据一律待在 UPDATE 自己的 WHERE 里;返回实际写入结果。
    `lives`:确认那一刻这几条各在第几世,两档都要带上(见 `release`)。
    """
    from kb.intake_diag import warrant

    reg.check_kind(kind)
    wanted = list(dict.fromkeys(keys))
    done = {'released': 0, 'body': 0}
    if not wanted:
        return done
    done['released'] = release(wanted, kind=kind, lives=lives)
    cond, cargs = exhausted_sql()
    with reg.db() as c:
        for key in wanted:
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            done['body'] += c.execute(
                # 代次加一,理由同 `release`:那之前发出去的请求回来不许扣掉刚还回去的这一次。
                "UPDATE feed_items SET fulltext_tries=0,fulltext_error='',"
                'fulltext_gen=fulltext_gen+1'
                f' WHERE key=? AND kind=? AND ({cond}) AND ({life_cond})',
                (key, kind, *cargs, *life_args)).rowcount
    return done


def _failure(item, reason, kind: str) -> dict:
    """一条补抓失败的明细,带上它说的是哪一版内容缺正文(`body_rev`)。

    同步面板拿它判「这条失败人后来亲手办完了没有」(`kb/pipeline_capture.py`):正文是人补
    的、而且版本比这里记的新,才算被取代。别的环节的失败不带这一项。
    """
    return {**failure(item, reason, kind, 'fulltext'), 'body_rev': int(item['content_rev'])}


def fetch_pending(kind: str, limit: int | None = None, progress=None,
                  keys=()) -> dict:
    """把这个来源里待补抓的条目逐个去原文链接取正文。返回摘要给调用方汇报。

    失败过的优先(`ORDER BY fulltext_tries DESC`,理由同 `translate.translate_pending`):
    升序的话重试永远排在从没试过的后面。`key` 收尾是为了定序(`fetched_at` 只精确到秒)。

    `keys` = 这一轮排在队首的那几条(「立即执行」点名的,见 `kb/collectors/feeds.py` 的
    `materialize`)。必须插队:放回队列时 `fulltext_tries` 清成 0,按上面的排序会落到队尾。
    插队只改 `ORDER BY`,不是放行也不是扩容:`queued_sql` 不变(挂着的、额度用完的、被搁置
    的照旧取不到),墙钟预算照旧封顶。一轮只跑一次取数,不为点名那几条另跑一轮(否则同一
    条在同一轮被抓两次、扣两次额度)。`limit` 只给显式限量的调用方,常规同步不传。
    """
    # `settled` 是 `failed` + `empty` 里当轮就收场的那几条,只是加一个说明;它们不进 `errors`
    # (那份明细是导出阶段判红时给人看的,而这几条是按设计收的场)。
    summary = {'done': 0, 'failed': 0, 'empty': 0, 'left': 0, 'stale': 0, 'held': 0,
               'settled': 0, 'shelved': 0, 'errors': [], 'failed_keys': [],
               'stopped': False}
    cond, cargs = queued_sql()
    picked = list(dict.fromkeys(keys))
    # 点名的那几条排在最前面。
    first = (f"CASE WHEN feed_items.key IN ({','.join('?' for _ in picked)})"
             ' THEN 0 ELSE 1 END, ' if picked else '')
    with reg.db() as c:
        rows = [dict(r) for r in c.execute(
            # 取 `work_version` 要的那几列(这一次补抓针对哪一版的身份,`_save` / `_fail`
            # 的 WHERE 比的是它们的原值)。不取 `body`。
            'SELECT key,url,title,content_hash,content_rev,life,fulltext_gen,'
            # 身份那一列(`url`)原样留着,抓取目标另给一列(`fetch_url`):`item_key` 按原
            # 网址算,换掉 `url` 会让失败明细里「不再抓取」那颗按钮静默消失(见
            # `kb.intake_diag.actions.relink`)。`fulltext_url` 取原值,它是工作身份的一道。
            ' fulltext_url,'
            " CASE WHEN fulltext_url<>'' THEN fulltext_url ELSE url END AS fetch_url"
            ' FROM feed_items'
            f' WHERE kind=? AND ({cond})'
            f' ORDER BY {first}fulltext_tries DESC, fetched_at DESC, key'
            + (' LIMIT ?' if limit is not None else ''),
            (kind, *cargs, *picked,
             *(() if limit is None else (max(1, limit),)))).fetchall()]
    summary['left'] = max(0, pending(kind) - len(rows))
    if not rows:
        return summary
    deadline = time.monotonic() + ROUND_SECONDS

    def one(item):
        if _state.get('stop_requested') or time.monotonic() >= deadline:
            return item, None, '', None
        # 派发前再问一次「这一条还获准吗」:取样是整批一次,而每条请求之间隔着前面几条
        # 的网络等待。见 `shelf.admitted`。
        if not shelf.admitted(item['key']):
            return item, _SHELVED, '', None
        try:
            body, why = fetch_one(item['fetch_url'])
            return item, body, why, None
        except Exception as e:               # noqa: BLE001 - 逐条隔离,一个坏链接不带掉整轮
            return item, None, '', e

    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix='fulltext') as pool:
        for item, body, why, error in pool.map(one, rows):
            if isinstance(error, Exception):
                # 记账在这里而不在线程里:要按 `_fail`「记上了没有」统计。
                # 证据不足照旧计进 `failed`(它确实没补到正文,明细也要列出它),另外多记
                # 一笔 `held`。三类结果对 `fulltext_hold` 做三件事(见 `_fail`):证据不足 →
                # 挂起、不扣预算;`Gated` → 清掉待办;其余 → 那一列原样不动。计次是另一个
                # 维度(`_final`):再抓也不会变的当轮收场。
                held_say = str(error)[:600] if isinstance(error, Unconfirmed) else None
                if isinstance(error, Gated):
                    held_say = ''
                final = not held_say and _final(error)
                if not _fail(item['key'], error, work_version(item), held_say,
                             count=held_say in (None, ''), settle=final):
                    summary['stale'] += 1
                else:
                    summary['failed'] += 1
                    if held_say:
                        summary['held'] += 1
                    summary['failed_keys'].append(item['key'])
                    if final:
                        summary['settled'] += 1
                    else:
                        summary['errors'].append(_failure(item, error, kind))
            elif body is _SHELVED:
                # 人在这一轮中途把它暂缓 / 不再收录了:一次请求都没发,额度和待办没动。
                # 不混进 `stale` 也不混进 `failed`。
                summary['shelved'] += 1
            elif body is None:               # 停止请求 / 预算用完,留给下一轮
                summary['left'] += 1
                summary['stopped'] = True
            elif body:
                if _save(item['key'], body, work_version(item)):
                    summary['done'] += 1
                else:
                    # 等待期间那一行被换过了:这次抓到的结果作废,**不许盖回去**。
                    summary['stale'] += 1
            else:
                # 页面抓到了但认不出正文:同一页再抓也一样,当轮收场、按壳入库。
                # `why` 非空(样板区那一档)就用它,面板上要说得出是哪一类。
                said = why or '页面上没有识别出正文，可能需要登录或由脚本渲染'
                if not _fail(item['key'], said, work_version(item), settle=True):
                    summary['stale'] += 1
                else:
                    summary['empty'] += 1
                    summary['settled'] += 1
                    summary['failed_keys'].append(item['key'])
            if progress:
                # 作废那几条也算「处理过了」,否则进度条到不了头。
                progress(summary['done'] + summary['failed'] + summary['empty']
                         + summary['stale'] + summary['shelved'], len(rows))
    return summary


def summarize(summary: dict) -> str:
    if not any(summary.get(k) for k in ('done', 'failed', 'empty', 'left', 'stale',
                                        'shelved')):
        return ''
    text = f"已补抓 {summary['done']} 条原文正文"
    if summary['failed']:
        text += f",{summary['failed']} 条抓取失败"
    if summary['empty']:
        text += f",{summary['empty']} 条没能识别出正文"
    if summary.get('settled'):
        text += f"（其中 {summary['settled']} 条再抓也读不到原文，已按订阅自带的内容入库）"
    if summary.get('held'):
        # 证据不足是 `failed` 的子集,单独露面:这几条已经挂起、自己不会再抓了,要人看一眼。
        text += f"（其中 {summary['held']} 条看不出是不是正文，已挂起等人看一眼）"
    if summary.get('stale'):
        # 说成「失败」会让人去查对方站点,说成「成功」更糟。
        text += f"，{summary['stale']} 条在补抓期间已被换新、这次结果作废"
    if summary.get('shelved'):
        # 和 `stale` 分开说:那一档是取到了、结果作废,这一档是压根没去取。
        text += f"，{summary['shelved']} 条在这期间被暂缓或不再收录、没有去取"
    if summary['left']:
        text += f",{summary['left']} 条留到下一轮"
    return text


# 旧提取结果里按正文算出来的那两类 tag(口径同 `extract.extraction_tags`)。摘 frontmatter
# 和删 `doc_tags` 必须用这同一份:否则下一轮索引按 frontmatter 重建 doc_tags,差额会被补回去。
# `flag/软广` 和人工 tag 不在里面(见 `keep_tags`)。
STALE_TAG_PREFIXES = ('topic/', 'entity/')


def keep_tags(tags) -> list[str]:
    """正文被整篇换掉之后,这篇 md 的 frontmatter 里还该留下的那些 tag。

    摘掉 `topic/` 和 `entity/`(按旧壳算出来的;`writeback_tags` 是往后追加的,不摘会永久
    留着)。不摘 `flag/软广`:它由 promo 判定管,重新提取会重判(见 `docs/decisions/promo.md`)。
    人工写进来的 tag 同理留着(口径同 `sync._kept_meta`)。
    """
    if not isinstance(tags, list):
        tags = [tags] if tags else []
    return [s for t in tags if (s := str(t).strip()) and not s.startswith(STALE_TAG_PREFIXES)]


def _drop_extraction(paths: list[str]) -> None:
    """让这几篇在知识库里的旧提取结果作废,重新排进提取队列。

    清 `documents.extracted_at`(置 NULL 才进 `extract.pending_docs`)、`summary`、
    `entities`,以及 `doc_tags` 里按正文算出来的那两类。不清 `promo_level`:重新提取时
    `save_extraction` 会拿新判定覆盖它。
    """
    from kb import store        # 延迟导入:别让 kb/feeds 在导入期拖进 sqlite_vec
    like = ' OR '.join(['tag LIKE ?'] * len(STALE_TAG_PREFIXES))
    conn = store.connect()
    try:
        for i in range(0, len(paths), 400):
            batch = paths[i:i + 400]
            ph = ','.join('?' * len(batch))
            conn.execute(f'UPDATE documents SET extracted_at=NULL,summary=\'\''
                         f' WHERE path IN ({ph})', batch)
            conn.execute(f'DELETE FROM entities WHERE path IN ({ph})', batch)
            conn.execute(f'DELETE FROM doc_tags WHERE path IN ({ph}) AND ({like})',
                         [*batch, *(p + '%' for p in STALE_TAG_PREFIXES)])
        conn.commit()
    finally:
        conn.close()


def retire_stale(kind: str) -> int:
    """把「新正文已经落进 vault、知识库里那份旧提取还没作废」的那几篇收掉。

    - 判据是 `exported_hash=content_hash`(这篇 md 已经是全文了),不是「网络抓到了」:补抓
      之后还要等翻译和导出,提前清 `extracted_at` 会让提取阶段拿旧壳再算一次、结论照旧过时。
    - 做完才把标记放下,顺序不能反:这一步失败时 `extract_stale` 留在原处,下一轮导出再来;
      反过来这几篇已经不在待导出集合里,没有任何路径回来重试。
    - 不限于本轮刚落盘的那几篇,上一轮失败留下的待办也一起收。
    - 放下标记时核对版本(`AND content_hash=?`,取样那一版):两步之间那一行可能被手动重抓
      换掉并重新置上 `extract_stale=1`,无条件按 key 清会抹掉新版本的待办,新正文永远不进
      重新提取队列。`rowcount == 0` 不是失败。
    - `_drop_extraction` 照旧对整批做:对已经换了版的那几篇只是多提取一次。
    """
    with reg.db() as c:
        rows = c.execute("SELECT key,path,content_hash FROM feed_items"
                         " WHERE kind=? AND extract_stale=1"
                         " AND exported_hash=content_hash AND path<>''", (kind,)).fetchall()
    if not rows:
        return 0
    _drop_extraction([r['path'] for r in rows])
    done = 0
    with reg.db() as c:
        for r in rows:
            cur = c.execute('UPDATE feed_items SET extract_stale=0'
                            ' WHERE key=? AND content_hash=? AND extract_stale=1',
                            (r['key'], r['content_hash']))
            done += cur.rowcount
    return done
