# -*- coding: utf-8 -*-
"""处理出口:每一颗按钮背后真正会发生什么。

硬约束见 `docs/decisions/intake-diagnostics.md` 第一节。

「立即执行」的射程由服务端给(`scope_of()` 同时给「跑哪几段」和确认框里那段话),前端只显示。
「只执行这一条」做不到,文案也不许这么写:`start_pipeline` 只有 `export` 这一段认
`crawl_filter`;`index` 是整个 vault 的增量比对;`extract` 没有来源参数、按全库取数并花模型的钱。

翻译和来源两档的起跑逻辑不在这里重写(否则就是第二份射程口径),只传本面板自己的阶段清单
(`intake_api.start_translate_retry` 用 `RUN_STAGES`,`intake_api.start_sync` 用 `SOURCE_STAGES`)。
"""
from __future__ import annotations

import hashlib
import json

from kb import pipeline
from kb.feeds import fulltext, registry as reg
from kb.intake_diag import lanes, warrant

#: 这个面板起跑时只跑这两段,不含 `extract`(它没有来源参数、按全库取数并调模型)。
#: 必须和 `kb.web.browser_capture_api.CONTINUE_STAGES` 相等。
RUN_STAGES = ('export', 'index')

#: 来源连接那一档多跑一段 `crawl`(再去这个来源读一次),同样不含 `extract`。
SOURCE_STAGES = ('crawl', *RUN_STAGES)

#: 本面板起跑的三条路,一条都不许带 `extract`(`_signed` 当场拦)。
FORBIDDEN_STAGES = ('extract',)


def _ticket(route: str, kind: str, stages, *, source_id=None, scope_sig: str = '',
            picked: int = 0, members=()) -> str:
    """这一份执行计划的凭证:确认框弹出时签一张,提交时按现态再签一张比对。

    不绑凭证的话 `/scope` 和 `/run` 各按「此刻在哪一档」重新选路,确认的和跑掉的可能是两份计划。
    绑的是整份计划:走哪条路、跑哪几段、动哪个来源、付费射程指纹、选集里这几世的这几条
    (`lanes.identities`)。不绑展示数字(`detail` 里的队列条数每轮都在变)。路由名在最前面,
    两条路的凭证不可能互换。
    """
    payload = json.dumps([route, kind, list(stages), source_id, scope_sig, picked,
                          sorted(members)], ensure_ascii=False)
    return hashlib.sha1(payload.encode()).hexdigest()[:24]


def _members(kind: str, buckets: dict) -> list:
    """选集里这几世的这几条,连它们此刻所在的那一档。

    换了一档就是计划变了;带 `life` 是因为 `item_key` 按网址算,删掉又从同一链接收回来的那一条
    key 不变而内容是另一份。
    """
    rows = lanes.identities([key for keys in buckets.values() for key in keys])
    return [(key, lane_id, *rows.get(key, ('', -1)))
            for lane_id, keys in buckets.items() for key in keys]


def _body_scope(kind: str, picked: int) -> dict:
    label = reg.KINDS.get(kind, kind)
    queued = fulltext.pending(kind)
    # `picked == 0` 是页头那颗「立即执行本类」:没有选集,不能念「不只是你点的 N 条」那半句。
    reach = (f'范围是整类「{label}」来源' if not picked else
             f'范围是整类「{label}」来源，不只是你点的 {picked} 条')
    return {
        'stages': list(RUN_STAGES),
        'kind': kind,
        'title': '现在执行这一批的后续处理',
        'confirm': '开始执行',
        'picked': picked,
        # 这段话是这颗按钮的射程声明,不许收窄着写。
        'detail': (
            f'这一轮跑的是「导出 + 索引」两段，{reach}：\n'
            + (f'· 你选的 {picked} 条会先解除挂起 / 把重试额度还回去，并排在'
               '补抓队列的最前面；\n' if picked else '')
            + f'· 正文补抓按这一类来源自己的队列取（此刻队列里 {queued} 条），'
            f'本轮最长 {fulltext.ROUND_SECONDS / 60:g} 分钟、到点没轮到的留给下一轮，会联网访问原文站点；\n'
            '· 取到正文的英文内容会调用翻译模型，这一步要花钱；\n'
            '· 索引会检查整个知识库，不只这几条；\n'
            '· 条目化提取不在这一步——要提取请到同步中心的起跑弹窗里勾。\n'
            '结果以同步中心为准。'),
    }


def _translate_scope(kind: str, source_id: int | None, stuck: dict) -> dict:
    """翻译那一轮的射程。数字和指纹原样取既有端点用的那一份:`total = queued + exhausted`
    和那个端点相同,指纹是 `stuck()` 同一个读事务给的,不另开一次读。

    端点会拒的这里先拒(文案逐字照搬):确认框不许承诺一轮必然被 400 退回的执行。
    """
    label = reg.KINDS.get(kind, kind)
    total = stuck['queued'] + stuck['exhausted']
    if not total:
        raise ValueError('这些内容此刻都在等正文补抓，补抓完会自动翻译。'
                         if stuck['failed'] else '这个范围里没有等待翻译的内容了。')
    where = '这条订阅' if source_id else f'整类「{label}」来源'
    return {
        'endpoint': f'/api/intake/{kind}/translate-retry',
        # 阶段清单是本面板自己的那一份,不是那个端点原来的(它带着 `extract`)。
        'stages': list(RUN_STAGES),
        'kind': kind, 'source_id': source_id, 'scope_sig': stuck['sig'],
        'title': '现在重试翻译',
        'confirm': '开始翻译',
        'picked': total,
        'detail': (
            f'这一轮会把{where}里等着译的 {total} 条一起放回队列并开始翻译，'
            '不只是你点的那一条：\n'
            '· 翻译要调用大模型，这一步要花钱；\n'
            '· 译文写进知识库之后会重新导出并重建索引；\n'
            '· 条目化提取不在这一轮——译完之后那几篇的旧标签会被标成待重做，'
            '等下一次常规同步（或者到同步中心勾上「条目化提取」）再跑。\n'
            '确认之后范围里的条数若发生变化，这一轮会整批拒绝并让你重看一次。'),
    }


def _source_fingerprint(problem: dict) -> str:
    """来源那一档的执行描述指纹。口径只有 `warrant.source_sig` 一份:这里只取 `sources.problems`
    在同一次读里算好的值,不按展示字段重拼(执行器要能用同一份口径自己重算出相同的值)。

    取不到一律当「没有描述」:空串签进票里,起跑那条路对空描述的来源一律拒绝。
    """
    return str(problem.get('sig') or '')


def _source_scope(problem: dict) -> dict:
    cooling = problem['problem'] == 'x_boot'
    coverage = problem['problem'] in ('coverage', 'partial')
    detail = [f'这一轮只点名「{problem["name"]}」这一条订阅，跳过它的退避等待；'
              '随后按常规把这一类来源导出、重建索引（索引检查整个知识库，不只这'
              '一条来源）。条目化提取不在这一轮——这一次新抓到的内容要等下一次'
              '常规同步才生成标签。']
    if cooling:
        detail.append('X 的会话冷却由后端统一等待，不是前端倒计时，也不能靠反复点击绕开：'
                      '45 秒起，反复撞上限流会翻倍到最多 180 秒。等待结束不保证这一次'
                      '就读得到——不需要重新登录。')
    if coverage:
        detail.append(f'保留的同步下界是 {problem["since"] or "（这条订阅还没有水位）"}：'
                      '它会重新打开来源页从头读那之后的范围，按原文链接去重，'
                      '**不是**从上次停下的位置接着滚。同样的预算或加载障碍下，'
                      '这一次仍然可能读不完。')
    if problem['problem'].startswith('x_intake_'):
        detail.extend([problem['explanation'], problem['advice']])
    return {
        'endpoint': f'/api/intake/{problem["kind"]}/sync',
        'stages': list(SOURCE_STAGES),
        'kind': problem['kind'], 'source_id': problem['source_id'],
        'problem_id': problem['id'],
        # 执行描述的指纹进票(`_signed` 按 `scope_sig` 签);`rev` 原样带出来给屏幕上那句话用。
        'scope_sig': _source_fingerprint(problem),
        'rev': int(problem.get('rev') or 0),
        # 起跑时交下去的就是这一份(不是编号):`intake_api.start_sync` 按它再核一次,并随
        # `crawl_filter` 交给执行器重算,对不上就作废这一条,不许按编号认领当前版本。
        'expect': {str(problem['source_id']): _source_fingerprint(problem)},
        'title': problem.get('retry_title') or ('冷却后重试这一个账号' if cooling else
                 '重试此范围' if coverage else '重试这一个来源'),
        'confirm': '开始重试',
        'picked': 1,
        'detail': '\n'.join(detail),
    }


def requeue(keys, kind: str, lives=None) -> dict:
    """仅重新排队:重新开一轮处理机会,不碰正文、不联网。

    按条目此刻真正所在的那一档分流(`lanes.split`),不按前端传来的说法:
    - 挂起、正文重试耗尽 → `fulltext.reopen`(资格判据只有那一份,见 `docs/decisions/fulltext.md`);
    - 翻译重试耗尽 → 把翻译额度还回去,不置 `translate_manual`(那一列是「立即执行」的付费边界,
      这颗按钮只承诺「下一轮同步会正常轮到它」)。

    返回实际写入结果,跳过的如实列出。`lives` 是人勾选那一刻这几条各在第几世(口径在
    `warrant.life_sql`):三档的写语句各自 AND 上它,一处都不能漏,否则会把处理机会还给新一世。
    """
    reg.check_kind(kind)
    wanted = list(dict.fromkeys(keys))
    # 分流只问一次库(`lanes.split` 一个连接、每档一条 `IN` 查询),不逐条新开 `reg.db()`。
    buckets = lanes.split(wanted, kind)
    # 正文那两档整个交给 `fulltext.reopen`:「哪几条够资格放回补抓队列」只有那一份答案,
    # 「立即执行」在管道里也调它(`kb/collectors/feeds.py` 的 `materialize`)。
    opened = fulltext.reopen([*buckets.get('body_held', []),
                              *buckets.get('body_exhausted', [])], kind, lives=lives)
    done = {'released': opened['released'], 'body': opened['body'], 'translate': 0,
            'skipped': buckets.get('', [])}
    translate_cond, translate_args = lanes.where('translate_exhausted')
    with reg.db() as c:
        for key in buckets.get('translate_exhausted', []):
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            done['translate'] += c.execute(
                "UPDATE feed_items SET translate_tries=0,translate_error=''"
                f' WHERE key=? AND kind=? AND ({translate_cond}) AND ({life_cond})',
                (key, kind, *translate_args, *life_args)).rowcount
    for lane_id, items in buckets.items():
        if lane_id and lane_id not in ('body_held', 'body_exhausted', 'translate_exhausted'):
            done['skipped'] = [*done['skipped'], *items]
    done['requeued'] = done['released'] + done['body'] + done['translate']
    return done


#: 换链接只认网页地址。PDF 这类不算网页:解出来的乱码能越过正文门槛,被当成补抓成功再拿去翻译。
_NOT_A_PAGE = ('.pdf', '.zip', '.epub', '.mp3', '.mp4', '.doc', '.docx', '.ppt', '.pptx')


def relink(key: str, kind: str, url: str, life: str = '') -> dict:
    """换一个取正文的地址,并把它放回补抓队列;这一下不抓(下一轮同步或「立即执行」才去取)。

    - 身份那一列(`feed_items.url`)不许动:`item_key` 按原网址算,订阅归属、收藏、已导出的 md、
      「不再抓取」都挂在旧 key 上。新地址写进 `fulltext_url`,只决定这一次去哪儿抓。
    - `fulltext_error` 清掉(它说的是旧地址);这次换链接记进处理记录(`kb.intake_diag.ledger`)。
    - `fulltext_gen` 加一:这是一代新的补抓工作,代次只增不复用,否则地址 A→B→A 之后旧请求
      重新获得写回权。不碰 `content_rev`(换地址不是换内容,见 `work_version`)。
    - `life` 是人打开表单时这一条在第几世(口径在 `warrant.life_sql`),带了就 AND 进 UPDATE 的
      WHERE,免得新地址写到新一世头上;没带照旧。
    """
    reg.check_kind(kind)
    try:
        normalized = reg.normalize_url(url)
    except ValueError as error:
        raise ValueError(str(error)) from None
    from urllib.parse import urlsplit
    parts = urlsplit(normalized)
    if parts.scheme not in ('http', 'https'):
        raise ValueError('请填 http:// 或 https:// 的网页地址')
    if parts.path.lower().endswith(_NOT_A_PAGE):
        raise ValueError('请填能直接读到正文的网页地址，不是 PDF 或下载文件的地址')
    life_cond, life_args = warrant.life_sql(life)
    with reg.db() as c:
        changed = c.execute(
            "UPDATE feed_items SET fulltext_url=?,fulltext_tries=0,fulltext_hold='',"
            "fulltext_error='',fulltext_gen=fulltext_gen+1"
            f" WHERE key=? AND kind=? AND fulltext_at='' AND ({life_cond})",
            (normalized, key, kind, *life_args)).rowcount
    if not changed:
        raise ValueError('这一条的正文已经定下来了，它不属于这个来源，或者它在你打开'
                         '这个表单之后被重新收录过；地址没有改动')
    return {'key': key, 'url': normalized}


def scope_of(kind: str, keys, problem: dict | None = None) -> dict:
    """「这一下会跑什么」:确认框里那段话由服务端给,前端只负责显示。

    按条目此刻真正所在的那一档选路,不按前端说法:
    - 来源级问题(调用方给了 `problem`)→ 既有的 `/{kind}/sync`;
    - 这一批里有翻译档的 → 既有的 `/{kind}/translate-retry`(射程是整个范围);
    - 其余(正文三档 + 入库)→ 本模块的 `RUN_STAGES`。

    翻译和正文混着选时拒绝,不挑一个跑:两份射程写不出一句不说谎的确认。
    """
    reg.check_kind(kind)
    if problem is not None:
        plan = _source_scope(problem)
        return _signed(plan, f'source:{problem["id"]}', kind)
    buckets = lanes.split(list(dict.fromkeys(keys)), kind)
    runnable = {name: rows for name, rows in buckets.items()
                if name and 'run' in lanes.BY_ID[name].exits}
    if not runnable:
        raise ValueError('这一批里没有可以执行的条目（可能刚被处理过，或者已经搁置）')
    translate = {name for name in runnable if name.startswith('translate_')}
    if translate and len(translate) != len(runnable):
        raise ValueError('翻译和正文两类问题的执行范围不一样，请分开执行：'
                         '翻译那一轮按整个范围放回队列，正文那一轮按来源的补抓队列取。')
    picked = sum(len(rows) for rows in runnable.values())
    members = _members(kind, runnable)
    if translate:
        # 和既有端点同一个入口(`translate.stuck`):那边读哪一份,这里就读哪一份。
        from kb.feeds import translate
        plan = _translate_scope(kind, None, translate.stuck(kind))
        return _signed(plan, plan['endpoint'], kind, members=members)
    return _signed(_body_scope(kind, picked), 'body', kind, members=members)


def _signed(plan: dict, route: str, kind: str, members=()) -> dict:
    """把这份计划的凭证贴上去(`plan` 那一键)。理由见 `_ticket`。"""
    bad = [one for one in plan['stages'] if one in FORBIDDEN_STAGES]
    if bad:
        # 结构错误,不是用户输入错误:真写进去了就当场炸,别让它悄悄花钱。
        raise AssertionError(f'本面板的执行计划里不许出现这些阶段：{bad}')
    plan['plan'] = _ticket(route, kind, plan['stages'],
                           source_id=plan.get('source_id'),
                           scope_sig=plan.get('scope_sig') or '',
                           picked=int(plan.get('picked') or 0), members=members)
    return plan


def run(kind: str, keys=()) -> dict:
    """起跑 `RUN_STAGES`。只有这一档在本模块起跑,翻译和来源那两档交给既有本体。

    - `crawl_filter` 只点名这一类来源,不点名具体订阅(形状同 `browser_capture_api` 的
      「继续处理」);也不盖 `run_trigger.apply_force`:这一下不采集,来源退避与它无关。
    - 人选的那几条经 `fulltext_retry` 交给 export 阶段的 `materialize()`:先解除挂起 / 还回额度,
      再排到补抓队首(`kb/collectors/feeds.py` 的 `_body_retry`)。
    - 意图只放在 `start_pipeline` 原子写进去的 `crawl_filter` 里:占不到管道时库里一个字节都不动。
    - `lives` 一起交下去,由 `fulltext.reopen` AND 进它的 WHERE:对不上就不放回,不许拿旧授权
      动新一世。

    占不到管道时抛 `RuntimeError`(调用方转 409),带着 `start_pipeline` 给的拒绝原因。
    """
    reg.check_kind(kind)
    refused: list[str] = []
    named = list(dict.fromkeys(keys))
    wanted: dict = {'channel': kind}
    if named:
        # 身份现取一次:取不到的 key 不进结果(它已经不在了)。
        lives = {key: life for key, (life, _rev) in lanes.identities(named).items()}
        wanted['fulltext_retry'] = {'channel': kind, 'keys': named, 'lives': lives}
    started = pipeline.start_pipeline(list(RUN_STAGES),
                                      crawl_filter=wanted, refused=refused)
    if not started:
        raise RuntimeError(refused[0] if refused
                           else '其他同步正在运行，请结束后重试；这一批的状态没有改动')
    return {'run': started}


def kind_scope(kind: str) -> dict:
    """页头那颗「立即执行本类」的射程:没有选集,就是这一类来源自己的后续处理。

    和逐条那颗按钮是同一段话、同一份阶段清单(真的跑同一件事),只在文案上去掉
    「不只是你点的 N 条」那半句。
    """
    reg.check_kind(kind)
    return _signed(_body_scope(kind, 0), 'kind', kind)
