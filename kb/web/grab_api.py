# -*- coding: utf-8 -*-
"""手动收录的端点:一条链接 → 抓取 → 入库 → 写进知识库。

抓取和入库的口径在 `kb.feeds.grab`(硬约束见 `docs/decisions/link-grab.md` 第一节);这一层
只翻错误码、按真实进度回答走到哪一步、尽力把后半条链(导出 → 索引 → 提取)跑起来。

「库里有这一行」和「知识库里搜得到」是两件事:走完整条链的幂等地答「已经在知识库里了」;
只暂存下来的要把后半条链再跑一次,并如实说「还没写进知识库」。占不到管道不是失败(写进
vault 由任何一轮 `inbox` 的 export 兜住),照旧回 200,但不许谎报成已写入。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from kb import pipeline
from kb.feeds import grab, x_article_capture
from kb.web.browser_capture_api import extension_access
from kb.feeds.registry import KINDS
from kb.source_types import SOURCE_TYPES, permits_origin_body

router = APIRouter(prefix='/api/grab')


class RestoreRequest(BaseModel):
    """`POST /api/grab/restore` 的请求体:只把欠的那一步补上。

    恢复是独立端点,不许做成 `/api/grab` 上的布尔字段:没重启的旧服务会静默忽略不认识的键、
    照旧去抓一篇新的;独立路径下旧服务回 404。多余的键一律拒掉(`extra='forbid'`),拒的码是
    422(FastAPI 请求体校验)不是 400,不要为了对齐去改它。
    """

    model_config = ConfigDict(extra='forbid')

    url: str = Field(min_length=1, max_length=2048)


class GrabRequest(RestoreRequest):
    #: 用户明确要求「重新抓一次」。不看库里那一份过不过得了质量判据:那道判据只认得出
    #: 我们认得出的坏内容,过了关的错存只能靠这条路换回来。
    refetch: bool = False


def _resume_hint(channel: str) -> str:
    """「稍后点一次」那半句话,按钮名按归属来源给:可轮询的来源写「同步全部」,只有手动收录
    写「写入知识库」(判据是 `pollable`,同 `sources.js` 的 `manual` 分支)。"""
    spec = SOURCE_TYPES.get(channel)
    button = '写入知识库' if spec and not spec.pollable else '同步全部'
    return f'，稍后在「{KINDS.get(channel, channel)}」里点一次「{button}」'


def _write_through(out: dict, note: str, channel: str = grab.KIND) -> dict:
    """把后半条链跑起来,并把「写没写进知识库」如实写进这一份回答(新收下的和收过没走完的
    都过它,口径只有这一份)。

    `channel` 要指向真正拥有那一行的来源,不许一律写 `inbox`:export 按通道筛
    (`pipeline_stages._per_channel`)。起跑成功要把那一轮的身份交给前端(`run`),
    前端拿它核对那一轮的实际结果,不靠「run_id 变了」猜。
    """
    why: list[str] = []
    started = pipeline.start_pipeline(['export', 'index', 'extract'], refused=why,
                                      crawl_filter={'channel': channel})
    out['pipeline'] = 'started' if started else 'busy'
    out['run'] = started
    # 恢复动作的身份(去哪一页点哪颗按钮)一路带到前端:起跑之后失败时界面同样要用。
    out['resume'] = _resume_hint(channel)
    out['detail'] = (f'{note}，正在写入知识库' if started else
                     f'{note}；' + (why[0] if why else '其他同步正在运行') +
                     out['resume'])
    return out


def _recover(out: dict, url: str, seen: dict, label: str, asked: bool = False) -> dict:
    """受控重抓一次,确认得了才替换库里那一份。

    两个入口,判据各自独立:① 库里那一份看不出是正文(`content_ok` 为假);② 用户明确要求
    重抓(`asked`)。② 不许以 ① 为前提(① 漏放的错存只能靠 ② 换回来),两个都不看 `done`。
    这一档必须发 HTTP:`put_items` 是 `DO NOTHING`,再投一次不会动那一行。

    三种结果都如实交出 `replaced`:重抓失败 → 原样留着、不起管道;换成了 → 起后半条链;
    `replace` 回 False → 别人动过它或重抓到同一份。失败不是终态,不许说「已完成」。
    """
    if not seen.get('url_is_origin'):
        # 这一行的 `url` 指向的不是它自己(`permits_origin_body`,如简报的简讯):连 HTTP 都不发,
        # 换一次就把它自己写的内容毁掉。`replace` 的 WHERE 也挡着(`origin_body_sql`)。
        # 问的是 `url` 的归属,不是「这一类进不进补抓队列」(`permits_link_body`):推文的 `url`
        # 是它本人的永久链接,重抓是它的空正文/短残片唯一的人工出路。
        out['replaced'] = False
        out['detail'] = (f'这条之前被「{label}」收过了；它的正文是「{label}」自己写的'
                         '那段内容，而这个链接指向的是它引用的那一篇 —— '
                         '重抓一次换回来的就不是它了，要读那一篇请点原文链接')
        return out
    why = '你要求重新抓一次' if out.get('content_ok') else '库里那一份看不出是正文'
    try:
        fresh = grab.grab(url)
    except grab.GrabError as e:
        out['replaced'] = False
        out['detail'] = (f'这条之前被「{label}」收过了，{why}；'
                         f'这次重抓还是不行:{e}')
        return out
    if not grab.replace(seen, fresh):
        out['replaced'] = False
        out['detail'] = (f'这条之前被「{label}」收过了，{why}；'
                         '这次重抓到的内容和它一样，或者这期间已经有人换过了')
        return out
    out.update(replaced=True, done=False, stored_body=True, title=fresh['title'])
    return _write_through(out, f'{why}，已经按这次重抓到的内容换掉', seen['kind'])


def _duplicate(url: str, seen: dict, refetch: bool = False,
               restore_only: bool = False) -> dict:
    """这条地址库里已经有了,按它走到哪一步分开答。`restore_only` = 纯恢复:只补欠的那一步,
    不走重抓(那要发 HTTP、替换正文),内容本身不对时也不补。"""
    label = KINDS.get(seen['kind'], seen['kind'])
    out = {'ok': True, 'added': 0, 'duplicate': True, 'url': url,
           'title': seen['title'], 'kind': seen['kind'], 'done': bool(seen['done']),
           'content_ok': bool(seen.get('content_ok')),
           # 「这一次有没有把正文写进去」:默认否,只有真写了的那一支改成 True。这一档每条
           # 出口都是 200,消费方(扩展那颗「关掉这一页」)从 `added` / `content_ok` / `done`
           # 推不出这一问。缺省必须是否:新增的出口自动不授予许可,给错不可撤销。
           'stored_body': False,
           # 界面据它决定「重新抓一次」露不露面,和后端拒绝重抓是同一份口径。
           'url_is_origin': bool(seen.get('url_is_origin'))}
    if restore_only and not out['content_ok']:
        # 恢复不替任何人做「换掉它」这个决定(出路是 `refetch`,见 `_recover`)。
        out['owing'] = grab.owing(seen)
        out['detail'] = f'这条之前被「{label}」收过了，{out["owing"]}'
        return out
    if (refetch or not out['content_ok']) and not restore_only:
        # 内容本身不对的那一档排在最前面(`owing` 里它也排第一);用户明确要求重抓时同样
        # 走这里,不先问 `content_ok`(见 `_recover`)。
        out['owing'] = grab.owing(seen)
        return _recover(out, url, seen, label, asked=refetch)
    if seen['done']:
        # 走完整条链了:幂等的一句话,不占管道。
        out['detail'] = f'这条已经在知识库里了（{label}）'
        return out
    # 暂存下来了、但还搜不到。不覆盖库里那一份正文,要补的只是后半条链,而且要在拥有这一行
    # 的那个来源名下跑。
    # 先把欠的那一步落实成 export 认得的形状(`reclaim_export`)再起那一轮:vault 里那一篇
    # 被删而两个 hash 还相等时,export 的待办判据选不中它。
    out['owing'] = grab.owing(seen)
    out['reclaimed'] = grab.reclaim_export(seen)
    return _write_through(
        out, f'这条之前被「{label}」收过了，{out["owing"] or "还没写进知识库"}',
        seen['kind'])


@router.get('/state')
def grab_state(url: str = Query(..., min_length=1, max_length=2048)):
    """这一条此刻在知识库里是什么状态。只读:不发 HTTP、不起管道、不写库。
    界面那句「已写入知识库」只许由这里落地:整轮 export/index 都 ok 证明不了这一篇已可检索。"""
    try:
        norm = grab.normalize(url)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    seen = grab.known(norm)
    out = {'ok': True, 'url': norm, 'known': bool(seen),
           'done': bool(seen and seen['done']), 'owing': grab.owing(seen or {}),
           'content_ok': bool(seen and seen['content_ok']),
           # 没收过的那一档按手动收录算(存进来就会是它)。
           'url_is_origin': (bool(seen['url_is_origin']) if seen
                             else permits_origin_body(grab.KIND))}
    if seen:
        out.update(kind=seen['kind'], title=seen['title'],
                   exported=seen['exported'], stored=seen['stored'],
                   indexed=seen['indexed'], resume=_resume_hint(seen['kind']))
    return out


@router.post('/restore')
def grab_restore(body: RestoreRequest):
    """只恢复库里已经有的那一行:把欠的后半条链补上。不抓网页、不新建条目、不替换正文
    (和重复那一档共用 `_duplicate`,收窄由 `restore_only` 表达)。

    那一行不在了就 409(不是 400):调用方手里只有旧快照,409 = 这一刻没有可恢复的条目。
    """
    try:
        url = grab.normalize(body.url)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    if not (seen := grab.known(url)):
        raise HTTPException(409, '这一条已经不在库里了，没有可恢复的条目')
    return _duplicate(url, seen, restore_only=True)


def _store(url: str, entry: dict) -> dict:
    """组装好的 entry → 入库 → 把后半条链跑起来。服务端自己抓的(`grab_link`)和浏览器递进来的
    (`grab_from_page`)共用这一份,不许各写一遍。"""
    try:
        saved = grab.save(entry)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    if not saved['added']:
        # 同一条链接在这一类里撞上了(两条投递同时落地):`DO NOTHING` 挡住后一个,这是想要的
        # 末态;但「它写进知识库没有」仍要现查一次再答。
        # 兜底字典要按「存进来会是哪一类」把字段填齐,写判据函数不写字面量:缺一个键
        # `_duplicate` 就填成 False,会把前端的恢复按钮收走。
        return _duplicate(url, grab.known(url) or
                          {'title': entry['title'], 'kind': grab.KIND,
                           'path': '', 'done': False,
                           'url_is_origin': permits_origin_body(grab.KIND)})
    # `content_ok` 恒真:新收的这一条刚过完准入(`grab_page.verdict`)。两端字段对齐,
    # 界面不必按「有没有这个键」猜。
    out = {'ok': True, 'added': saved['added'], 'duplicate': False, 'done': False,
           'content_ok': True,
           # 这一支就是刚刚写进去的那一条(`DO NOTHING` 那一档已经分流走了)。
           'stored_body': True,
           'url': url, 'title': entry['title'], 'kind': grab.KIND,
           'source_id': saved['source']['id'], 'source_name': saved['source']['name'],
           'published': entry['published'], 'chars': len(entry['body'])}
    # 这一轮没有 crawl:手动收录没有可轮询的源(`inbox` 的 `pollable=False`),内容已经入库。
    # 要跑的是后半条链 export → index → extract(收件桶默认开着提取,见 `grab.bucket`)。
    return _write_through(out, '已收下')


@router.post('')
def grab_link(body: GrabRequest):
    try:
        url = grab.normalize(body.url)
        # 查重排在抓取前面:收过的那一条连 HTTP 都不必发。它只是提示,真正防重复的是
        # `put_items` 的 `DO NOTHING`(见 `grab.known`)。
        if seen := grab.known(url):
            return _duplicate(url, seen, refetch=body.refetch)
        # 「大V观点」的同步还攥着这条推文时不另收一份:它下一轮会投进 `social`,而这里落的是
        # 收件桶,两类的键不同(`put_items` 那道 `DO NOTHING` 挡不住),同一条推文就成了两行。
        # 判据只有 `x_article_capture.syncing` 一份,扩展那一问也过它。
        post = x_article_capture.spot(url)[1]
        try:
            held = bool(post) and x_article_capture.syncing(post)
        except ValueError as busy:              # 等锁没等到:问不着就不收,让人过会儿再点
            raise HTTPException(409, str(busy)) from None
        if held:
            raise HTTPException(409, '这条推文「大V观点」的同步已经在收了，下一次同步这个账号时入库；'
                                     '现在再收会成两份。')
        entry = grab.grab(url)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    return _store(url, entry)


class FromPageRequest(BaseModel):
    """`POST /api/grab/from-page` 的请求体 —— 正文由人打开着的那个标签提供。"""
    model_config = ConfigDict(extra='forbid')
    url: str = Field(min_length=1, max_length=2048)
    # 标题上限 1000 跟 `extract.js` 那一刀一致,收窄会让长标题页面收到说不清原因的 422。
    # 正文上限刻意留宽:超 `MAX_CHARS` 由 `grab.from_page` 拒,它能说清超了多少。
    title: str = Field(default='', max_length=1000)
    body: str = Field(min_length=1, max_length=400_000)


@router.post('/from-page/precheck', dependencies=[Depends(extension_access)])
def grab_from_page_precheck(body: FromPageRequest):
    """读之前先问一次:判据和 `/from-page` 同一组,只是不落库。扩展一处都不判,只展示这里的
    答案;字数也用这里返回的那一份,不许自己再数。"""
    try:
        url = grab.normalize(body.url)
        if seen := grab.known(url):
            raise grab.GrabError('这一条已经在知识库里了，不必重复收录。')
        entry = grab.from_page(url, body.title, body.body)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    return {'ok': True, 'url': url, 'title': entry['title'],
            'characters': len(entry['body'])}


@router.post('/from-page', dependencies=[Depends(extension_access)])
def grab_from_page(body: FromPageRequest):
    """服务端自己抓不到的那一页(登录墙、Cloudflare 关卡、脚本渲染),用人浏览器里的正文收录。

    入库之后的每一步都和 `/api/grab` 共用(`_store`),不同的只有 entry 怎么来和 `body_provenance`
    (见 `grab.from_page`)。鉴权比 `/api/grab` 严一档是刻意的:这一头由调用方指定正文,要配对
    密钥(`extension_access`),否则连得上本机端口的东西都能写文章。
    """
    try:
        url = grab.normalize(body.url)
        if seen := grab.known(url):
            return _duplicate(url, seen)
        entry = grab.from_page(url, body.title, body.body)
    except grab.GrabError as e:
        raise HTTPException(400, str(e)) from None
    return _store(url, entry)
