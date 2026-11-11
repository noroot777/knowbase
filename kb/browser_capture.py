"""浏览器补抓的准入判据 —— 「这一次写不写得了」只有这一份。

硬约束见 `docs/decisions/browser-capture.md`;改这里的 `_admit_*` 或
`browser_capture_url.page_url` 之前先读。扩展侧(`kb/static/browser-extension/`)
**不许**自己判网址、正文长度或条目版本:它只负责展示,判据一律问 `precheck`,
`precheck` 和 `save` 调的是同一组 `_admit_*`。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time

from kb.feeds import fulltext, grab_page, readable, registry as reg
from kb.source_types import link_body_refusal, link_body_sql, permits_link_body
#: 网址的规范形与别名住在 `browser_capture_url`,这里原样再导出(`capture.page_url`)。
from kb.browser_capture_alike import alike as _alike
from kb.browser_capture_url import _page_aliases, page_url

TTL = 900
MAX_BODY = 200_000
METHODS = ('article', 'selection')
#: 内存里最多同时留几个等待中的请求。撞上它不拒人,顶掉最老的那个:等待中的请求
#: 手上没有产物,代价只是那一篇重新点一次;拒了就得让人逐篇去采集抽屉里取消。
MAX_PENDING = 100
_lock = threading.RLock()
_intents: dict[str, dict] = {}
_NOT_PENDING = '请求已取消、被新的采集请求替代或条目已变化，请回采集抽屉查看当前请求'
_STALE = '条目已被其他操作修改或排除。本次没有覆盖，请重新核对并发起采集'
_OTHER_PAGE = '当前页面与指定文章网址不同。采集抽屉里已标出这一页的地址，可一键改用它重发，未保存正文'


def pairing_key() -> str:
    # 扩展的每个请求都过它鉴权:已经有了就只读。`reg.db()` 开库要先过一下写锁,
    # 同步正写库时光验密钥就要等到写锁超时。
    if reg.db_path().exists():
        try:
            with reg.read_db() as conn:
                row = conn.execute('SELECT value FROM feed_meta WHERE key=?', ('browser_capture_pairing',)).fetchone()
        except sqlite3.OperationalError:
            row = None                      # 老库还没这张表之类:走下面那条会建表的路
        if row:
            return row[0]
    with reg.db() as conn:
        conn.execute('INSERT OR IGNORE INTO feed_meta(key,value) VALUES (?,?)',
                     ('browser_capture_pairing', secrets.token_urlsafe(32)))
        return conn.execute('SELECT value FROM feed_meta WHERE key=?',
                            ('browser_capture_pairing',)).fetchone()[0]


def _items(conn, keys: list[str]) -> dict[str, dict]:
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {}
    slots = ','.join('?' for key in keys)
    rows = conn.execute(f'SELECT feed_items.*, EXISTS '
                        f'(SELECT 1 FROM feed_item_exclusions WHERE key=feed_items.key) '
                        f'AS capture_excluded FROM feed_items WHERE key IN ({slots})', keys)
    return {row['key']: dict(row) for row in rows}


def _checked_target(item: dict | None) -> dict:
    if not item or item['capture_excluded']:
        raise LookupError('条目不存在或已不再收录')
    if not permits_link_body(item['kind']):
        # 人手敲 `/browser-capture?item=<key>` 能绕过界面走到这里,所以拒绝要把原因
        # 一起说完(`source_types.link_body_refusal`,判据仍只有上面这一句)。
        raise ValueError('此来源的正文不允许被原文链接中的页面替换，不能从浏览器采集'
                         + (f'：{link_body_refusal(item["kind"])}'
                            if link_body_refusal(item['kind']) else ''))
    if item['content_kind'] == 'post' or item['x_post_meta']:
        raise ValueError('此入口用于单篇文章正文，不处理 X 观点或时间线覆盖问题')
    page_url(item['url'])
    return item


def target(key: str) -> dict:
    with reg.db() as conn:
        return _checked_target(_items(conn, [key]).get(key))


def writable(intent: dict, item: dict | None) -> bool:
    try:
        _checked_target(item)
    except (LookupError, ValueError):
        return False
    return all(intent[field] == item[field] for field in
               ('key', 'content_hash', 'content_rev', 'kind', 'url'))


def _refresh_status(intent: dict, item: dict | None) -> bool:
    if intent['status'] == 'pending' and not writable(intent, item):
        intent['status'] = 'stale'
    return intent['status'] == 'pending'


def public(item: dict) -> dict:
    return {name: item[name] for name in ('key', 'kind', 'title', 'url')}


def _receipt(item: dict, digest: str, provenance: dict, characters: int) -> dict:
    return dict(saved=True, key=item['key'], kind=item['kind'], digest=digest,
                captured_at=provenance['captured_at'], characters=characters,
                detail='正文已补入原条目；翻译、导出与索引仍待执行，不代表已经完成入库')


def _same_life(item: dict, row) -> bool:
    """这张回执记的是不是这一世的这篇文章(`item_key` 按网址算,删掉重收后 key 不变)。

    两条判据互补:`fetched_at` 只在 INSERT 时写,是一世的身份(只记到秒);`content_rev`
    在一行的生命里只增、新行从 0 起,同一秒里删掉重收由倒退的代次认出来。剩一个认不出
    的角要 `feed_items.life` 才关得掉(见 `docs/decisions/intake-diagnostics.md`)。

    认不出来一律当「没有回执」,不是「正文被改过」:后者是一句重抓也去不掉的假红字。
    """
    return (bool(row['item_fetched_at']) and item['fetched_at'] == row['item_fetched_at']
            and item['content_rev'] >= row['content_rev'])


def saved(identity: str) -> dict | None:
    with reg.db() as conn:
        row = conn.execute('SELECT * FROM browser_capture_audit WHERE id=?',
                           (identity,)).fetchone()
    if not row:
        return None
    item = target(row['item_key'])
    if not _same_life(item, row):
        return None
    digest = hashlib.sha256(item['body'].encode()).hexdigest()
    if item['content_rev'] != row['content_rev'] or digest != row['body_digest']:
        raise ValueError('本次保存后正文已被修改，请到同步中心处理最新内容，或重新发起采集')
    provenance = json.loads(row['provenance'])
    return dict(public(item), id=identity, page_url=provenance['page_url'],
                expires_at=0, status='saved',
                receipt=_receipt(item, digest, provenance, len(item['body'])))


def item_state(key: str) -> dict:
    with _lock:
        item = target(key)
        _prune()
        waiting = []
        for intent in _intents.values():
            if intent['key'] == key and _refresh_status(intent, item):
                waiting.append(view(intent))
        with reg.db() as conn:
            # 取这个 key 最后那一张回执就行,不在这里再判是哪一世:判据只有
            # `_same_life` 一份,`saved` 认不出来时回 None。
            row = conn.execute('SELECT id FROM browser_capture_audit WHERE item_key=? '
                               'ORDER BY rowid DESC LIMIT 1', (key,)).fetchone()
        receipt, error = None, ''
        if row:
            try:
                receipt = saved(row['id'])
            except ValueError as problem:
                error = str(problem)
        return dict(public(item), pending=waiting, saved=receipt, saved_error=error)


def grab_owing(stored_url: str) -> str:
    """这一条还欠后半条链的哪一步(一句人话,走完了是空串);只是转手 `grab_store.owing`。
    按库里那一行自己的 url 问,不按浏览器那个地址。"""
    try:
        from kb.feeds.grab_store import known, owing
        seen = known(stored_url)
    except Exception:
        return ''
    return owing(seen) if seen else ''


#: 「这一条的正文还欠着」:`fulltext._eligible()` 的资格 + 「还没抓到过」,不是另一份口径。
#: 刻意不带 `shelf`(人点过暂缓):人正站在那篇文章上点扩展,他自己就是那个决定。
_OWED = f"({fulltext._eligible()} AND fulltext_at='')"


def here(url: str, intent_id: str = '', title: str = '') -> dict:
    """人正站在哪一页 → 这一页此刻能做什么。一问一答(形态见决策文档的硬约束一节)。

    - `fill`:这里自己 `_create` 一个待办(幂等),扩展拿它的 `id` 照旧走 `precheck` /
      `save`。只在正文还欠着时自动建(`_OWED`);正文齐了的要人明确说「重新采集正文」。
    - 人明确发起过的待办先兑现,排在按 `feed_items.url` 查库前面(它指的地址本来就可能
      和库里那一行不一样)。
    - `intent_id` 是人点过「这一页就是这一篇」的身份:它就是答案,不许按别的规则重判。
      选不出来就不代选(`undecided`,不带 `intent`)—— 准入只证明「这一条写得了」,证明
      不了「人选的就是这一条」,代选的后果是正文写进另一篇、不可恢复。
    - `elsewhere` 交回除这一答用掉的那个之外、还等着的所有待办(`undecided` 靠它交候选)。
    """
    page = page_url(url)
    columns = ('SELECT feed_items.*, EXISTS (SELECT 1 FROM feed_item_exclusions'
               ' WHERE key=feed_items.key) AS capture_excluded,'
               f' {_OWED} AS owed FROM feed_items')
    with _lock:
        _prune()
        # 指着这一页、而且还写得进去的那些待办。挑待办只许走 `_pending()`。
        bound = sorted((one for one in _pending() if one['page_url'] == page),
                       key=lambda one: one['created_at'])

        def answered(situation: str, detail: str, item: dict | None = None,
                     intent: dict | None = None, alike: list | None = None) -> dict:
            # `elsewhere` 一律在最后算(下面的 `_create` 会把同一条目上指着别处的旧
            # 待办标成 `superseded`),而且只排掉这一答用的那一个。
            return dict(ok=True, page_url=page, situation=situation, detail=detail,
                        item=public(item) if item else None, intent=intent, alike=alike or [],
                        elsewhere=[other for other in _pending()
                                   if other['id'] != (intent['id'] if intent else None)])

        # 这一次操作已经写进去了:那张回执就是答案,不许回到按网址、按剩余待办重判。
        # `saved()` 读审计表,服务重启后带着同一个身份再问照旧认得。
        try:
            done = saved(intent_id) if intent_id else None
        except ValueError as changed:
            return answered('refused', str(changed))   # 写进去之后又被别人改过了
        except LookupError:
            done = None     # 条目这期间被删了,下面「兑现不了就不代选」接住
        if done and done['page_url'] == page:
            # 回执只是历史:同一条目上又有待办在等时不许答 `saved`(扩展「关掉这一页」认
            # 这一答)。按条目问 —— 一个条目同时只挂一个待办,它名下还有 pending 就是比
            # 回执晚的那个;别的条目在等这一页照旧答 `saved`。新待办不代选、不自动执行。
            again = any(one['key'] == done['key'] for one in _pending())
            if not again:
                return answered('saved',
                                f"这一次采集已经写进这一条了。{done['receipt']['detail']}。", done)
            return answered('undecided',
                            '这一次采集已经写进这一条了，但这一篇又有一次采集在等着。'
                            '下面点一下它再采一遍，或者回采集抽屉里取消那一次。', done)

        # 人点过的那一下优先,而且是唯一的依据。
        picked = next((one for one in bound if one['id'] == intent_id), None) if intent_id else None
        if not picked:
            # 带了显式身份却兑现不了,一律不代选。判据不许挂在「这一页还剩几个待办」
            # 上:一个不剩时下面按网址查找会命中另一篇、再给它建一个合法待办,而后面
            # 没有一道在验「它还是人刚才选的那一篇」。
            undecided = bool(intent_id) or len({one['key'] for one in bound}) > 1
            if undecided:
                return answered('undecided',
                                '你选的那个采集请求已经失效了。下面还在等的条目里点一下'
                                '要补的那一篇；一个都没有就回采集抽屉里重新发起。'
                                if intent_id else
                                f'有 {len(bound)} 个条目都在等这一页的正文，'
                                '点一下你要补的那一篇。')
            picked = bound[0] if bound else None

        alike = []
        with reg.db() as conn:
            if picked:
                row = conn.execute(columns + ' WHERE key=?', (picked['key'],)).fetchone()
            else:
                aliases = _page_aliases(url)
                slots = ','.join('?' for name in aliases)
                row = conn.execute(columns + f' WHERE url IN ({slots})'
                                   ' ORDER BY rowid LIMIT 1', aliases).fetchone()
                # 问不到时「真不在库里」和「在等正文、只是地址变了」要分开说,否则同一篇
                # 会收成第二行。只交候选,situation 照旧 `absent`,认领要人点 `adopt`。
                if not row:
                    alike = _alike(conn, page, title, _OWED, _checked_target)
        item = dict(row) if row else None
        if not item:
            if alike:
                return answered('absent', '这一页的地址不在知识库里，但'
                                + ('下面这一篇' if len(alike) == 1 else f'下面 {len(alike)} 篇')
                                + '正等着正文，像是它。', alike=alike)
            return answered('absent', '这一页还不在知识库里。')
        try:
            _checked_target(item)
        except (LookupError, ValueError) as why:
            return answered('refused', str(why), item)
        if picked:
            # 人明确发起过:照它答,不按「正文欠不欠」重判(正文齐了正是「重新采集正文」
            # 的形态)。准入没少:`_pending()` 的 `writable` 已经过了来源、排除和 CAS。
            return answered('fill', '知识库里有这一条，但正文还缺着。' if item['owed']
                            else '你为这一条发起过重新采集，这一页就是它指的那一篇。',
                            item, picked)
        if not item['owed']:
            # 欠后半条链哪一步只有 `grab_store.owing` 一份口径,这里转手、不另编。
            # 欠着时不许说「已经在知识库里」,也不许先断言「正文也齐了」:
            # `item['owed']` 问的是有没有订阅在等全文,不是收下的那一份合不合格。
            owed = grab_owing(item['url'])
            return answered('complete',
                            f'这一条收过了，只是{owed}。' if owed
                            else '这一条已经在知识库里，正文也齐了。', item)
        return answered('fill', '知识库里有这一条，但正文还缺着。', item, _create(item, page))


def _prune() -> None:
    expired = [identity for identity, intent in _intents.items()
               if time.time() > intent['expires_at']]
    for identity in expired:
        del _intents[identity]


def create(key: str, expected_url: str) -> dict:
    expected = page_url(expected_url)
    with _lock:
        return _create(target(key), expected)


def _create(item: dict, expected: str) -> dict:
    """建(或复用)一个待办。调用方必须持 `_lock`,且 `item` 已过 `_checked_target`。
    `create` 和 `here` 共用这一份:复用、顶替、额度这三段不许各写一遍(否则同一篇文章
    会同时挂着两个待办)。"""
    _prune()
    for intent in _intents.values():
        if intent['key'] != item['key'] or intent['status'] != 'pending':
            continue
        if intent['page_url'] == expected and writable(intent, item):
            return view(intent)
        intent['status'] = 'superseded'
    waiting = sorted((other for other in _intents.values() if other['status'] == 'pending'),
                     key=lambda other: other['created_at'])
    for extra in waiting[:max(0, len(waiting) + 1 - MAX_PENDING)]:
        extra['status'] = 'superseded'
    identity = secrets.token_urlsafe(24)
    created = time.time()
    intent = dict(public(item), id=identity, page_url=expected, seen_url='',
                  content_hash=item['content_hash'], content_rev=item['content_rev'],
                  created_at=created, expires_at=created + TTL, status='pending', receipt=None)
    _intents[identity] = intent
    return view(intent)


def view(intent: dict) -> dict:
    return {name: intent[name] for name in
            ('id', 'key', 'kind', 'title', 'url', 'page_url', 'seen_url',
             'created_at', 'expires_at', 'status', 'receipt')}


def get(identity: str) -> dict:
    with _lock:
        _prune()
        if identity in _intents and _intents[identity]['status'] != 'saved':
            return view(_intents[identity])
        restored = saved(identity)
        if restored:
            return restored
        raise LookupError('采集请求已过期、服务已重启或请求不存在，请重新发起')


def pending() -> list[dict]:
    with _lock:
        _prune()
        return _pending()


def _pending() -> list[dict]:
    """还等着、而且还写得进去的待办。调用方必须持 `_lock`,且已 `_prune()`。
    `_refresh_status` 这一道不能漏(条目被改过、被排除、被删掉的要当「没有待办」);
    要这份清单的都走这里,不自己过一遍 `_intents`。"""
    waiting = [intent for intent in _intents.values() if intent['status'] == 'pending']
    if not waiting:
        return []
    with reg.db() as conn:
        items = _items(conn, [intent['key'] for intent in waiting])
    return [view(intent) for intent in waiting
            if _refresh_status(intent, items.get(intent['key']))]


def cancel(identity: str) -> dict:
    with _lock:
        state = get(identity)
        if state['status'] != 'pending':
            return state
        _intents[identity]['status'] = 'cancelled'
        return view(_intents[identity])


#: 换掉一条的正文时要一起复位的那几列,`save` 和 `save_pasted` 共用,不许各抄:漏哪一列
#: 都是旧结论(译文、`fulltext_hold`、提取结果)赖在新正文身上。绑定的六个值依次是:
#: 正文、正文指纹、语言、补抓时刻、来源说明、调用方自己的 WHERE 参数。
_REPLACE_BODY = """body=?,content_kind='content',
 content_hash=?,content_rev=content_rev+1,lang=?,fulltext_at=?,
 fulltext_error='',fulltext_hold='',extract_stale=1,body_provenance=?,
 title_zh='',body_zh='',translated_at='',translate_error='',translate_tries=0"""


def _admit_body(body: str) -> tuple[str, str]:
    """正文够不够 —— 唯一判据,返回规整过的正文和它的摘要。门槛是
    `grab_page.body_confirmed`(按行去重之后的字数),**不许在扩展里再数一遍**。"""
    body = body.replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(body) > MAX_BODY or not grab_page.body_confirmed(body):
        raise ValueError(f'正文不足 {readable.MIN_CHARS} 个不重复字符，或超过 '
                         f'{MAX_BODY // 10000} 万字符；请检查是否只采到了选段或提示页')
    return body, hashlib.sha256(body.encode()).hexdigest()


def _admit_page(identity: str, captured_url: str, method: str) -> dict:
    """这一页写不写得了:请求在不在、来源允不允许、是不是指定的那一页。
    调用方必须持 `_lock`;`precheck` 和 `save` 走同一份,扩展一处都不判。"""
    state = get(identity)
    if method not in METHODS:
        raise ValueError('未知的采集方式')
    if not permits_link_body(state['kind']):
        raise ValueError('此来源不允许从原文链接替换正文，未保存')
    actual = page_url(captured_url)
    if actual != state['page_url']:
        _seen_elsewhere(identity, actual)
        raise ValueError(_OTHER_PAGE)
    return state


def _seen_elsewhere(identity: str, actual: str) -> None:
    """把浏览器实际停在哪一页记在这个待办上。调用方必须持 `_lock`。

    只记,不判:改不改用这个地址仍要人点一下。不在这里顺手剥语言前缀(按浏览器语言
    跳转的站点):剥错一次就是把另一篇文章的正文写进这一条。
    """
    intent = _intents.get(identity)
    if intent and intent['status'] == 'pending':
        intent['seen_url'] = actual


def _admit_item(intent: dict) -> None:
    """条目还是请求绑定的那一版吗。只是早一道(读之前就问,不等人读完);真正的互斥在
    `save` 那条 UPDATE 自己的 WHERE 里。"""
    with reg.db() as conn:
        if not _refresh_status(intent, _items(conn, [intent['key']]).get(intent['key'])):
            raise ValueError(_STALE)


def precheck(identity: str, captured_url: str, body: str, method: str) -> dict:
    """读正文之前(以及渲染预览之前)先问一次,判据和 `save` 同一组,只是不落库:
    写不进去的请求要在人读完整页之前就拒,扩展不许信自己缓存的清单。"""
    characters = len(_admit_body(body)[0]) if body else 0
    with _lock:
        state = _admit_page(identity, captured_url, method)
        if state['status'] != 'pending':
            raise ValueError(_NOT_PENDING)
        _admit_item(_intents[identity])
        return dict(ok=True, id=identity, key=state['key'], title=state['title'],
                    page_url=state['page_url'], characters=characters)


def save(identity: str, captured_url: str, title: str, body: str, method: str) -> dict:
    body, digest = _admit_body(body)
    with _lock:
        state = _admit_page(identity, captured_url, method)
        if state['status'] == 'saved':
            if state['receipt']['digest'] == digest:
                return dict(state['receipt'])
            raise ValueError('此请求已提交，请勿用另一份正文重复覆盖')
        if state['status'] != 'pending':
            raise ValueError(_NOT_PENDING)
        intent = _intents[identity]
        actual_url = state['page_url']
        # `confirmed` 记的是有没有人逐字看过这份正文,不是「这次写入合不合法」。
        # 这条路上正文是提取器读的,记 False;只有 `manual_paste` 记 True,两者在
        # 知识库里要分得出来(取舍见 docs/decisions/browser-capture.md)。
        provenance = dict(method='browser_' + method, page_url=actual_url,
                          page_title=title, captured_at=reg.now(), confirmed=False)
        with reg.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = _items(conn, [intent['key']]).get(intent['key'])
            allowed = _refresh_status(intent, current)
            if not current:
                raise LookupError('条目已被删除，未写入正文')
            if not allowed:
                raise ValueError(_STALE)
            changed = conn.execute(
                f'UPDATE feed_items SET {_REPLACE_BODY}'
                ' WHERE key=? AND kind=? AND url=? AND content_hash=? AND content_rev=?'
                f" AND content_kind<>'post' AND x_post_meta='' AND {link_body_sql()}"
                ' AND NOT EXISTS (SELECT 1 FROM feed_item_exclusions WHERE key=feed_items.key)',
                (body, fulltext.body_hash(body), reg.text_language(current['title'], body),
                 reg.now(), json.dumps(provenance, ensure_ascii=False), intent['key'],
                 intent['kind'], intent['url'], intent['content_hash'], intent['content_rev']))
            if changed.rowcount != 1:
                intent['status'] = 'stale'
                raise ValueError(_STALE)
            # 前一世的回执行在这里一并收掉(它不会再被认领)。判据特意比 `_same_life`
            # 窄(只认身份这一半):删掉的一定是认领不了的行。
            conn.execute('DELETE FROM browser_capture_audit WHERE item_key=? '
                         'AND item_fetched_at<>?', (intent['key'], current['fetched_at']))
            conn.execute('INSERT INTO browser_capture_audit '
                         '(id,item_key,provenance,body_digest,content_rev,item_fetched_at) '
                         'VALUES (?,?,?,?,?,?)',
                         (identity, intent['key'], json.dumps(provenance, ensure_ascii=False),
                          digest, intent['content_rev'] + 1, current['fetched_at']))
        receipt = _receipt(intent, digest, provenance, len(body))
        intent.update(status='saved', receipt=receipt)
        return dict(receipt)


def save_pasted(key: str, body: str, life: str = '') -> dict:
    """人直接粘贴的正文 —— 「问题与待办」里那颗「手动补正文」的后端。

    - 和扩展那条路共用准入判据(`_admit_body`)和复位列(`_REPLACE_BODY`);互斥在 UPDATE
      自己的 WHERE 里,判据和那条路逐字相同,身份那几个值在同一个写事务里现读。
    - 没有「一页」可比,断言正文属于这篇文章的是人自己:记 `manual_paste`、
      `confirmed=True`。只有这一条路写得出 True。
    - `fulltext_at` 一写上,这条就退出自动补抓队列(`fulltext.queued_sql`);粘错了的
      出路是再粘一次。
    - `life` 是人打开粘贴框时这一条在第几世(`kb.intake_diag.warrant.life_sql`),防旧
      表单:框开着时这条被删掉又从同一链接收回来。带了就 AND 进同一条 UPDATE。
    """
    from kb.intake_diag import warrant

    body, digest = _admit_body(body)
    life_cond, life_args = warrant.life_sql(life)
    with reg.db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        current = _checked_target(_items(conn, [key]).get(key))
        provenance = dict(method='manual_paste', page_url=current['url'],
                          page_title=current['title'], captured_at=reg.now(), confirmed=True)
        changed = conn.execute(
            f'UPDATE feed_items SET {_REPLACE_BODY}'
            ' WHERE key=? AND kind=? AND url=? AND content_hash=? AND content_rev=?'
            f" AND content_kind<>'post' AND x_post_meta='' AND {link_body_sql()}"
            f' AND ({life_cond})'
            ' AND NOT EXISTS (SELECT 1 FROM feed_item_exclusions WHERE key=feed_items.key)',
            (body, fulltext.body_hash(body),
             reg.text_language(current['title'], body), reg.now(),
             json.dumps(provenance, ensure_ascii=False), key, current['kind'],
             current['url'], current['content_hash'], current['content_rev'],
             *life_args))
        if changed.rowcount != 1:
            raise ValueError(_STALE)
    return {'key': key, 'characters': len(body), 'digest': digest,
            'content_rev': current['content_rev'] + 1}
