"""Feed-backed module UI API; collector execution remains in the shared pipeline."""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from kb import pipeline
from kb import run_trigger
from kb.feeds import registry as reg
from kb.feeds import x_channels
from kb.intake_diag import warrant
from kb.scanner import body_version_of
from kb.source_types import catalog

router = APIRouter(prefix='/api/intake')


def kind_checked(kind):
    try:
        return reg.check_kind(kind)
    except ValueError as e:
        raise HTTPException(404,str(e)) from None


def guard(kind):
    kind_checked(kind)
    state = pipeline.get_state()
    # `run_scopes` 而不是 `crawl_channels`:只跑 index/extract 的那一轮 filter 里有个自动盖上的
    # 默认来源名,照它拦会在无关的运行里锁住公众号的订阅修改。口径见 `pipeline_stages.run_scopes`。
    running = {scope['channel'] for scope in pipeline.run_scopes(state)}
    if state['running'] and kind in running:
        raise HTTPException(409,'该来源正在同步，请等待结束后修改订阅')


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    except LookupError as e:
        raise HTTPException(404,str(e)) from None


@router.get('/modules')
def modules():
    return {'modules':catalog()}


@router.get('/{kind}')
def overview(kind: str):
    kind_checked(kind)
    sources = reg.subscriptions(kind)
    settings = reg.get_settings(kind)
    if kind == 'social':
        from kb.feeds import x_intake_store
        channel = x_channels.channel_of(settings)
        x_intake_store.statuses(sources, channel)
    for source in sources:
        source['configuration_error'] = reg.configuration_error(source, settings)
    with reg.db() as c:
        count = c.execute('SELECT count(*) FROM feed_items WHERE kind=?',(kind,)).fetchone()[0]
    return {'sources':sources, 'settings':settings, 'last_run':reg.latest_run(kind),
            'x_intake': x_intake_store.latest_metrics('browser' if channel == 'attach' else channel) if kind == 'social' else None,
            'total':count, 'enabled':sum(s['enabled'] for s in sources),
            'ready':sum(s['enabled'] and not s['configuration_error'] for s in sources),
            'unconfigured':sum(s['enabled'] and bool(s['configuration_error']) for s in sources),
            'errors':sum(bool(s['last_error']) and s['enabled'] for s in sources)}


@router.get('/{kind}/items')
def list_items(kind: str, source_id: int | None = None,
               offset: Annotated[int,Query(ge=0)] = 0, limit: Annotated[int,Query(ge=1,le=100)] = 30,
               q: Annotated[str,Query(max_length=200)] = ''):
    kind_checked(kind)
    out = reg.items(kind,source_id,offset,limit,q)
    # 每条带上「摊出来的这份正文」的版本指纹,供「收藏此段」核对屏幕上这份就是盘上这份。
    # 只能按这一行内容自己算,不许读盘:摊的是 feeds.db 这一行,读盘算出的版本证明的是文件、
    # 不是屏幕上那份语料。没导出过的(`path` 空)给空串。
    from kb.feeds.exported import item_body_md
    for it in out.get('items', []):
        it['doc_version'] = body_version_of(item_body_md(it)) if it.get('path') else ''
    return out


class Subscription(BaseModel):
    name: str = Field(min_length=1,max_length=120)
    url: str = Field(max_length=2048)
    feed_url: str = Field(default='',max_length=2048)
    group_name: str = Field(default='',max_length=80)
    enabled: bool = True
    # 去原文链接把正文抓回来(见 kb/feeds/fulltext.py)。默认关:只有链接聚合源需要。
    fulltext: bool = False
    # 这条订阅的内容要不要做大模型提取。默认关:不开也检索得到,只是没有标签。
    extract: bool = False
    youtube: dict | None = None


class SubscriptionPatch(BaseModel):
    youtube: dict | None = None
    name: str | None = Field(default=None,min_length=1,max_length=120)
    url: str | None = Field(default=None,max_length=2048)
    feed_url: str | None = Field(default=None,max_length=2048)
    group_name: str | None = Field(default=None,max_length=80)
    enabled: bool | None = None
    fulltext: bool | None = None
    extract: bool | None = None


@router.post('/{kind}/sources',status_code=201)
def add_source(kind: str, body: Subscription):
    guard(kind)
    return call(reg.save_subscription,kind,body.model_dump())


@router.patch('/{kind}/sources/{source_id}')
def update_source(kind: str,source_id: int,body: SubscriptionPatch):
    guard(kind)
    return call(reg.save_subscription,kind,body.model_dump(exclude_none=True),source_id)


@router.delete('/{kind}/sources/{source_id}')
def delete_source(kind: str,source_id: int):
    guard(kind)
    call(reg.delete_subscription,kind,source_id)
    return {'ok':True,'detail':'已删除订阅，已收录内容保留'}


class Settings(BaseModel):
    youtube: dict | None = None
    # `enabled` / `interval_minutes` 已经没有任何地方读,但仍旧接受、原样存:
    # 老页面和脚本还会发,拒掉会让它们保存失败,照收不存是静默丢字段。
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None,ge=15,le=10080)
    x_channel: str | None = None
    x_feedgrab_bin: str | None = None
    x_chrome_path: str | None = None


@router.put('/{kind}/settings')
def set_settings(kind: str,body: Settings):
    kind_checked(kind)
    values = body.model_dump(exclude_none=True)
    if kind != 'youtube':
        values.pop('youtube', None)
    if not x_channels.supports_channels(kind):
        # X 的通道字段只对 social 有意义;不摘掉会原样存进别的类型的设置里,没人读也没校验过。
        for key in ('x_channel', 'x_feedgrab_bin', 'x_chrome_path'):
            values.pop(key, None)
    return call(reg.save_settings,kind,values)


@router.get('/youtube/ranking')
def youtube_ranking(source_id: int | None = None):
    """「当前准入」那面旗在这里按 `ranking.admissible` 判好再给前端,用的是准入时读的同一份设置。
    `rank_limit` 只给页头那行事实用。"""
    from kb.youtube.settings import of
    from kb.youtube.storage import listing
    policy = of(reg.get_settings('youtube'))
    return {**listing(source_id, settings=policy), 'rank_limit': policy['rank_limit']}


@router.get('/youtube/status')
def youtube_status():
    """面板每次打开都读这一条,只放便宜的判断(谁装了、配的是哪个浏览器);要连网的在 `/youtube/check`。"""
    from kb.youtube import login, notes, toolchain
    from kb.youtube.settings import tools
    settings = reg.get_settings('youtube')
    ready, reason = notes.available()
    return {'tools': tools(settings), 'models_ready': ready, 'model_hint': reason,
            'login': login.readiness(settings), 'ytdlp': toolchain.local(),
            'browsers': [{'id': key, 'label': login.LABELS[key], 'installed': login.installed(key)}
                         for key in login.BROWSERS]}


@router.post('/youtube/check')
def youtube_check():
    """真连一次:列一个频道(不需要登录态)+ 取一条视频的元数据(登录墙在这一步),顺带查上游版本。
    结论带着「检的是哪个浏览器」回去(`login.browser`):检查期间面板上可能改了浏览器。"""
    from kb.youtube import login, toolchain
    settings = reg.get_settings('youtube')
    return {'login': call(login.check, settings), 'ytdlp': toolchain.status()}


@router.post('/youtube/ytdlp/upgrade')
def youtube_ytdlp_upgrade():
    """把自备那份 yt-dlp 装成最新版并回新版本号。只动数据目录,不碰用户的 brew/pip。"""
    from kb.youtube import toolchain
    try:
        return {'ytdlp': toolchain.upgrade()}
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except RuntimeError as error:
        # `call()` 只翻 ValueError/LookupError;RuntimeError 漏出去是纯文本 500,前端拿不到原因。
        raise HTTPException(500, str(error)) from None


# ── X 的采集通道(只有 social 这一类有)──────────────────────────────────────


def _x_kind(kind: str) -> dict:
    """确认这一类来源有通道可选,并把当前设置取出来。归一只在 `reg.get_settings` 那一层做
    一次,这里不许再归一:面板比的、动作跑的和同步真正跑的必须是同一份值。"""
    kind_checked(kind)
    if not x_channels.supports_channels(kind):
        raise HTTPException(404, '该来源没有可选的采集通道')
    return reg.get_settings(kind)


class XChannelAction(BaseModel):
    """动作请求里带着的「我眼前那一份设置」,字段跟 `x_channels.config_of` 一一对应。
    两条路径不设长度上限,跟保存那一侧(`Settings`)一致:否则会有存得下却动不了的配置。"""
    x_channel: str = Field(default='', max_length=40)
    x_feedgrab_bin: str = ''
    x_chrome_path: str = ''


def _x_act(kind: str, expect: XChannelAction | None) -> tuple[dict, dict]:
    """三个动作共用的入口:取一份快照,确认它就是调用方眼前那一份,再交出去。
    这道闸必须在服务端:页面的「已保存」只是它自己的缓存,别的标签页改过并保存后,
    动作跑的就是另一份设置。没带身份和带了对不上一样 409 —— 动作会真起浏览器、真写 profile。
    比的只是 `config_of` 那几项(退役名两边都过 `resolve`、路径两边都 trim);`enabled`、
    同步间隔不在身份里。
    """
    settings = _x_kind(kind)
    now = x_channels.config_of(settings)
    if expect is None or not (expect.x_channel or '').strip():
        raise HTTPException(409, '这个动作要带上你眼前那份设置（取法和两条可执行'
                                 '文件位置），好让这边确认不是拿另一份在跑。')
    want = x_channels.config_of(expect.model_dump())
    if want != now:
        label = x_channels.label(now['x_channel'])
        raise HTTPException(409, f'现在存着的设置已经不是你眼前这一份了（存着的是'
                                 f'「{label}」那一档）。多半是另一个标签页改过并'
                                 f'保存了——页面这就重读一次，看清之后再点一次。')
    return settings, now


@router.get('/{kind}/x-channel')
def x_channel(kind: str):
    """通道清单 + 当前选择 + 便宜的就绪判断。面板每次打开都调它,所以不连网。"""
    from kb.feeds import x_login_import
    settings = _x_kind(kind)
    ready, why, hint = x_channels.readiness(settings)
    current = x_channels.channel_of(settings)
    # 不发别名表:`get_settings` 读出来已经 resolve 过,浏览器拿不到退役名。
    return {
        'current': current,
        # 完整的那一份一起给:面板拿它当「后端此刻存着什么」的身份,不许让前端自己拼。
        'config': x_channels.config_of(settings),
        'channels': [{'id': c, 'label': x_channels.LABELS[c],
                      'hint': x_channels.HINTS[c]} for c in x_channels.CHANNELS],
        'ready': ready, 'why': why, 'hint': hint,
        'login_command': x_channels.login_command(settings),
        'needs_login_window': current == x_channels.BROWSER,
        # 独立 profile 的登录态是什么时候搬进去的。跟 `ready` 是两件事:cookie 过期在文件上
        # 看不出来(见 `x_login_import.summary`)。文案在服务端拼。
        'login_state': x_login_import.summary(),
    }


@router.post('/{kind}/x-channel/login')
def x_channel_login(kind: str, body: XChannelAction | None = None):
    """开一个有头窗口让用户登录(只有浏览器通道走这条),起完就返回。读的是存下来的那份通道,
    不是页面下拉里的草稿,所以拒绝文案要说清「现在存的是哪一档」和「下一步怎么办」。
    前端另有一道闸(点按钮时先存草稿),这里是兜底,两道都留。"""
    settings, config = _x_act(kind, body)
    current = config['x_channel']
    if current == x_channels.ATTACH:
        # 这一档不建议换档:登录态就在他自己那个浏览器里,说清在哪儿登录就够了。
        from kb.feeds import cdp_attach
        raise HTTPException(400, '这一档用的是你日常浏览器里现成的登录态，不在这里'
                                 '登录。要是它还没登录 X，在那个浏览器里打开 x.com '
                                 '登录一次就行。' + cdp_attach.ENABLE_HINT)
    if current != x_channels.BROWSER:
        raise HTTPException(400, f'当前保存的取法是「{x_channels.label(current)}」，'
                                 f'不在这里登录。先把取法改成'
                                 f'「{x_channels.LABELS[x_channels.BROWSER]}」'
                                 f'并点「保存设置」，再打开登录窗口。')
    from kb.feeds import x_browser
    try:
        detail = x_browser.open_login_window(str(x_channels.browser_profile()),
                                             settings.get('x_chrome_path', ''))
    except Exception as e:                                # noqa: BLE001 - 成品文案
        raise HTTPException(400, str(e)) from None
    return {'ok': True, 'detail': detail, 'config': config}


@router.post('/{kind}/x-channel/import-login')
def x_channel_import_login(kind: str, body: XChannelAction | None = None):
    """从日常浏览器把 X 登录态搬进独立 profile。用户点按钮才走,所以允许慢。

    门槛同 `x_channel_login`(读的是存下来的那份通道)。不挂 `guard`:真正的互斥在 profile
    目录上(`profile_busy`),在跑的那一轮用的不是这条通道时不该拦。
    """
    from kb.feeds import x_login_import
    settings, config = _x_act(kind, body)
    current = config['x_channel']
    if current != x_channels.BROWSER:
        raise HTTPException(400, f'当前保存的取法是「{x_channels.label(current)}」，'
                                 f'而这颗按钮写的是'
                                 f'「{x_channels.LABELS[x_channels.BROWSER]}」'
                                 f'那一档的登录态。先把取法改成它并点「保存设置」，'
                                 f'再回来导入。')
    ok, detail = x_login_import.import_login_state(
        str(x_channels.browser_profile()), settings.get('x_chrome_path', ''))
    # `login_state` 和就绪判断一起回去:导入正是把「还没登录」变成「登录过」的那件事,
    # 不回新的 `ready/why` 页面上会挂着两句互相矛盾的话。口径同 GET(`x_channels.readiness`)。
    ready, why, _hint = x_channels.readiness(settings)
    return {'ok': ok, 'detail': detail, 'login_state': x_login_import.summary(),
            'ready': ready, 'why': why, 'config': config}


@router.post('/{kind}/x-channel/check')
def x_channel_check(kind: str, body: XChannelAction | None = None):
    """真连一次。用户点「检查连接」才做,所以允许慢。检的是哪一份要跟着结论回去(`config`):
    检查期间设置可能被改掉并保存。"""
    settings, config = _x_act(kind, body)
    ready, detail = call(x_channels.check, settings)
    return {'ready': ready, 'detail': detail, 'config': config}


class TranslateRetryRequest(BaseModel):
    source_id: int | None = None
    # 确认框弹出那一刻的候选集合指纹(`translate.scope_signature`);空串 = 调用方没有确认快照。
    scope_sig: str = Field(default='', max_length=120)


#: 译文落盘后那几篇 md 换了内容,所以 index 要重建;extract 跟着是因为旧的摘要/标签按英文算的。
#: 「问题与待办」面板不走这一份(`kb.intake_diag.actions.RUN_STAGES`),它不该顺手买下全库的条目化提取。
TRANSLATE_RETRY_STAGES = ('export', 'index', 'extract')


@router.post('/{kind}/translate-retry')
def translate_retry(kind: str, body: TranslateRetryRequest):
    """面板上那颗「重试翻译」,阶段清单用 `TRANSLATE_RETRY_STAGES`。"""
    return start_translate_retry(kind, body, TRANSLATE_RETRY_STAGES)


def start_translate_retry(kind: str, body: TranslateRetryRequest, stages) -> dict:
    """把等待翻译的内容点名放到队首,并立刻跑一轮翻译 + 导出(没有 crawl:内容早在库里)。

    试满 `MAX_TRIES` 的条目「同步」和「重试失败项」都选不到,这里是它们唯一的出口;还没
    轮到的普通积压同样走这里。
    这里一个字节都不写库:额度清零和点名在 export 阶段(`kb/collectors/feeds.py` 的
    `materialize`)做,意图只放在 `start_pipeline` 原子写进去的 `crawl_filter` 里 —— 占不到
    管道时库里什么都没变,409 之后还能再点。
    `stages` 由调用方给;付费边界(`translate_manual`)、指纹校验和拒绝文案各调用方共用这一份。
    """
    kind_checked(kind)
    from kb.feeds import translate
    # 没配 key 时 `translate_pending` 整个跳过:如实拒掉并说清下一步,不许跑一轮什么也不翻的管道。
    if not translate.available():
        raise HTTPException(400, '还没有可用的翻译模型，先到顶栏「模型」里给'
                                 '「外文翻译」这一步配好 API key，再回来重试。')
    if body.source_id is not None:
        ids = {s['id'] for s in reg.subscriptions(kind)}
        if body.source_id not in ids:
            raise HTTPException(404, '找不到这条订阅')
    # 判据是「这个范围里现在有没有要译的」,按用户确认的那个范围数(见 `translate.stuck`):
    # 还排在队列里的 + 已试满额度离开队列的。不许写成「没失败过就拒」:没轮到的积压也归这颗按钮。
    # 两段都排除了正文还在补抓队列里的条目,所以「失败过、但现在一条都译不了」是真实可达的
    # 一档,要如实说是在等补抓。两个数字都从 `stuck()` 这一份快照里取,不许另开一次读。
    stuck = translate.stuck(kind, body.source_id)
    queued = stuck['queued']
    if not queued and not stuck['exhausted']:
        raise HTTPException(400, '这些内容此刻都在等正文补抓，补抓完会自动翻译。'
                            if stuck['failed'] else
                            '这个范围里没有等待翻译的内容了。')
    # 范围固定住了,范围里的那批内容还会变(判据里有订阅自己的设置),所以还要比一次指纹。
    # 这一道只是早一道,让用户当场看到为什么没开始;承重的是 `requeue_failed` 在写事务里那一次。
    # 空指纹放行:没有确认框(curl / 脚本直调)就没有承诺过的数字。
    if body.scope_sig:
        now = translate.scope_signature(kind, body.source_id)
        if now != body.scope_sig:
            raise HTTPException(409, '这个范围里等着译的内容在你确认期间变过了'
                                     '（比如这条订阅的「补抓原文正文」被改动）。'
                                     '请回面板看一眼新的条数，再点一次。')
    # 收下真实原因再报:没起跑的另一种是持久化边界落不下来(理由同 `pipeline_api`)。
    why: list[str] = []
    if not pipeline.start_pipeline(list(stages), refused=why,
            crawl_filter={
            'channel':kind, 'translate_retry':{'channel':kind,
                                               'source_id':body.source_id,
                                               'scope_sig':body.scope_sig}}):
        raise HTTPException(409, why[0] if why
                            else '其他同步正在运行，请结束后重试；自动同步会顺延')
    # 总量 = `queued` + `exhausted`。加的是 `exhausted` 不是 `shipped`:没落盘的那些照样会被
    # 放回队列(见 `translate.stuck`)。
    total = queued + stuck['exhausted']
    detail = f'这一轮翻译 {total} 条'
    return {'ok':True,'pending':total,'detail':detail + '，译完会自动写入知识库。'}


class SyncRequest(BaseModel):
    source_ids: list[int] = Field(default_factory=list,max_length=500)


#: extract 在里面:订阅级开关默认关,没开过的库跑到这一步一次模型都不调。
#: 「问题与待办」面板不走这一份,理由同 `TRANSLATE_RETRY_STAGES`。
SYNC_STAGES = ('crawl', 'export', 'index', 'extract')


@router.post('/{kind}/sync')
def sync(kind: str, body: SyncRequest):
    """「我的订阅」上那颗同步,阶段清单用 `SYNC_STAGES`。"""
    return start_sync(kind, body, SYNC_STAGES)


def start_sync(kind: str, body: SyncRequest, stages, expect=None) -> dict:
    """起跑一轮同步。`expect` 是调用方确认时那几条订阅的执行描述 `{source_id: sig}`
    (口径只有 `kb.intake_diag.warrant.source_sig` 一份);`None` = 不带描述,按现在这几条跑。

    带了就在这里核一次(和取 `accounts` 读的是同一次 `reg.subscriptions(kind)`),对不上 409,
    此时什么都没开始。核完还要随 `crawl_filter` 带到 `sync.collect`:占住管道到 crawl 真读到
    这一条之间配置还可能被改,执行器要重算,对不上就作废那一条,不许按编号认领当前版本。
    """
    kind_checked(kind)
    active = [s for s in reg.subscriptions(kind) if s['enabled']]
    selected = [s for s in active if not body.source_ids or s['id'] in body.source_ids]
    if not selected or (body.source_ids and len(selected) != len(set(body.source_ids))):
        raise HTTPException(400,'请选择存在且已启用的订阅')
    settings = reg.get_settings(kind)
    expected: dict[str, str] = {}
    if expect:
        # 键一律归成字符串再比(int 键和 str 键不相等,会静默什么都不比);
        # 认不出的键当「没带这一条的描述」,不当「对上了」。
        want = {str(k): str(v or '') for k, v in dict(expect).items()}
        # 空描述一律拒:带了这个参数就是「我有一份确认过的描述」,算不出来的不许放过去。
        if [s for s in selected
                if str(s['id']) in want
                and (not want[str(s['id'])]
                     or want[str(s['id'])] != warrant.source_sig(s, kind, settings))]:
            raise HTTPException(409, '这一条订阅在你确认期间被改过了（换了链接、改了名、'
                                     '换了取数通道，或者被停用）。这一下什么都没有开始，'
                                     '请回面板看一眼新的说明，再点一次。')
        expected = {reg.id_target(s['id']): want[str(s['id'])]
                    for s in selected if str(s['id']) in want}
    if all(reg.configuration_error(s, settings) for s in selected):
        raise HTTPException(400, reg.configuration_error(selected[0], settings))
    # extract 在列里,「哪些条目值得提取」由订阅级开关回答(默认关,见 `kb.extract.pending_docs`):
    # 排除它的话开了提取的订阅同步完也不会提取。
    why: list[str] = []
    # 人按的那一轮跳过来源退避(判据只有一份:`kb.run_trigger`)。
    # accounts 发的是「明确点名编号」的形态(`reg.id_target`):名字不唯一,裸 id 又会和
    # 名字正好是数字的另一条订阅撞上(见 `docs/decisions/sync-entry.md`)。
    if not pipeline.start_pipeline(
            list(stages), refused=why,
            crawl_filter=run_trigger.apply_force(
                # `expect` 按目标身份索引(同 `accounts`,`reg.id_target`),执行器从
                # `_scope_entries` 读它。
                {'channel':kind,'accounts':[reg.id_target(s['id']) for s in selected],
                 **({'expect': expected} if expected else {})},
                run_trigger.MANUAL)):
        raise HTTPException(409, why[0] if why
                            else '其他同步正在运行，请结束后重试；自动同步会顺延')
    return {'ok':True,'detail':'同步已开始，完成后可在全文检索中查找'}


class HeldReleaseRequest(BaseModel):
    #: 要放回队列的那几条。空列表 = 这个来源里挂起的全放回去,判据在 `fulltext.release` 的 WHERE 里。
    keys: list[str] = Field(default_factory=list, max_length=500)


@router.get('/{kind}/held')
def held(kind: str):
    """挂起等人看一眼的那几条(「证据不足」那一档,记在 `feed_items.fulltext_hold`)。
    判据只有 `fulltext.held` 一份,`./kb.sh held` 过的是同一份。"""
    kind_checked(kind)
    from kb.feeds import fulltext
    rows = fulltext.held(kind)
    return {'items': rows, 'total': len(rows)}


@router.post('/{kind}/held/release')
def held_release(kind: str, body: HeldReleaseRequest):
    """把挂起的那几条放回补抓队列。这一下不抓,下一轮同步才抓(不占 `pipeline`)。

    不碰正文,只清额度、待办和已作废的失败原因(`fulltext.release`);报实际写入条数。
    `kind=` 必须传下去:范围要约束写入本身,请求体里的 key 不一定属于路由上那个 kind。
    """
    kind_checked(kind)
    from kb.feeds import fulltext
    keys = body.keys or [r['key'] for r in fulltext.held(kind)]
    released = fulltext.release(keys, kind=kind)
    return {'released': released, 'asked': len(keys),
            'left': len(fulltext.held(kind)), 'pending': fulltext.pending(kind)}
