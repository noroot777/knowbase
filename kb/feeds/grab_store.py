# -*- coding: utf-8 -*-
"""手动收录的库里那一条:它此刻是什么状态、欠哪一步、怎么修。

硬约束见 `docs/decisions/link-grab.md` 第一节。抓取与入库在 `grab.py`,它把这里的 `known` /
`owing` / `replace` / `reclaim_export` / `KIND` 再导出,调用方都按 `grab.xxx` 引用。

`KIND` 定义在这里而不是 `grab.py`:`known` 要用它,而 `grab.py` 要 import 本模块(反过来就是
循环 import)。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from kb.feeds import grab_page, registry as reg
from kb.source_types import origin_body_sql, permits_origin_body

#: 这一类来源的 id。`kb.source_types.SOURCE_TYPES` 里那一条。
KIND = 'inbox'


#: 替换时「变了没有」和「这是哪一版」都按这几列算 —— 它们就是导出负载(vault 里那一篇的
#: frontmatter 和正文全从这几列来)。少算一列,只改那一列的更新就不动 `content_hash`、
#: 导出选不中,文件和索引永远停在旧版,而 `known` 照旧报 `done`。
_VERSION_FIELDS = ('title', 'body', 'author', 'published')


def item_version(fields: dict) -> str:
    """这一条此刻这一版的身份(`feed_items.content_hash` 在替换这条路上的口径)。

    口径只有一份:`replace` 的早退和它写进去的 `content_hash`(导出闸门的那一端)都用它。
    `registry.put_items`(哈希整份 entry)和 `fulltext.body_hash`(只哈希正文)算的东西不同,
    **不许拿它们互相比较** —— `replace` 的 CAS 比的是库里那一列的原值,不是重算一遍再比。
    """
    payload = {k: fields.get(k) or '' for k in _VERSION_FIELDS}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                                     sort_keys=True).encode()).hexdigest()


def work_version(row) -> tuple[str, int]:
    """这一行此刻是哪一版 —— 凡是「先读一眼 → 等网络/等模型 → 再写回」的工作,取样和提交
    都过这一个口径(正文补抓、手动重抓两头都要带)。

    - `content_rev`:只增、不复用的代次,换内容的写入方自己加一。它挡的是「指纹回到原值」
      (标题改过去又改回来,`content_hash` 复原,更早的工作重新拿到交付权);只比 hash 不够。
    - `content_hash` 是冗余带,别删:它多挡不碰代次就换掉内容的写入方
      (`scripts/feed_fulltext_recheck._downgrade`、`scripts/x_article_backfill`)。

    `translate._save`、`sync._export`、`retire_stale` 各比各的问题,不许和它合成一份。
    """
    return (row['content_hash'], row['content_rev'])


def _indexed(path: str) -> bool:
    """vault 里那一篇当前这一版进全文索引了没有 —— 也就是「现在搜得到它吗」。

    判据是版本(`scanner.file_hash` + `store.doc_needs_reindex`,索引自己的那份口径),不是
    「`documents` 里有这条路径」。**只读打开 kb.db**:不许走 `store.connect()`(它建表、跑
    迁移,是写入口,见 `maintenance-lock.md`),用 `db_uri` + `?mode=ro`;路径现读。
    判不准一律答「没进」:代价只是多跑一轮 export/index。
    """
    if not path:
        return False
    from kb import config, store          # 延迟导入:别让 kb/feeds 在导入期拖进 sqlite_vec
    from kb.scanner import file_hash, read_md_text
    if not config.db_path().exists():
        return False
    try:
        text = read_md_text(config.vault_root() / path)
    except OSError:
        return False                       # vault 里还没有这一篇(导出没跑/文件没了)
    try:
        conn = sqlite3.connect(store.db_uri(config.db_path()) + '?mode=ro', uri=True, timeout=10)
    except sqlite3.Error:
        return False
    try:
        conn.row_factory = sqlite3.Row     # `doc_needs_reindex` 按列名读
        return not store.doc_needs_reindex(conn, path, file_hash(text))
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _stored(path: str) -> bool:
    """vault 里那一篇还在吗。

    和「导出过没有」是两件事:文件被拿走(清理脚本、同步盘、手动删)而两个 hash 仍然相等时,
    `sync._export` 选不中它(见 `reclaim_export`)。
    """
    from kb import config

    try:
        return bool(path) and (config.vault_root() / path).is_file()
    except OSError:
        return False


def known(url: str, timeout: float | None = None) -> dict | None:
    """这条地址是不是已经在库里了。返回那一条或 None。

    三件事各自的事实分开交(调用方据此决定欠哪一步、能不能靠补跑补上),`done` 是它们的合:
    - `exported`:导出过,而且导出的是库里现在这一版(`exported_hash == content_hash`);
    - `stored`:vault 里那一篇还在(`_stored`);
    - `indexed`:vault 里当前那一份进了全文索引(`_indexed`)。
    「`feed_items` 里有这一行」只说明内容暂存下来了;「以前走完过」也不算。

    这不是互斥(防重复的是 `put_items` 的 `DO NOTHING`),多答这一句是为了跨来源的重复。
    只问 `feed_items`,公众号那棵树不在这张表上(取舍见 `grab.classify`)。
    `timeout` 给了就只读地问、最多等这么久(`reg.read_db`):默认的 `reg.db()` 要先过写锁。
    """
    with (reg.db() if timeout is None else reg.read_db(timeout=timeout)) as c:
        row = c.execute('SELECT key,kind,title,author,published,path,url,body,content_kind,'
                        # `content_rev` 跟着交出去:快照要能回答「读到的是哪一版」(见 `work_version`)。
                        'content_hash,exported_hash,content_rev,x_post_meta'
                        ' FROM feed_items WHERE url=? LIMIT 1', (url,)).fetchone()
    if not row:
        return None
    seen = dict(row)
    # 「写进去的是不是一篇文章」由内容自己回答、随时重算(`body_confirmed`),不在表上存标记。
    # 这一问只对手动收录自己那一类、且 `content_kind` 是 `content`(网页正文)的条目成立:
    # 门槛借的是正文提取器的 `MIN_CHARS`,拿它判推文一类的短内容会把它们全说成坏内容。
    seen['content_ok'] = (seen['kind'] != KIND or seen['content_kind'] != 'content'
                          or grab_page.body_confirmed(seen['body']))
    # 「这一条的 `url` 指向的是不是它自己」(`permits_origin_body`):`known` 按 url 查全表,
    # 命中的可能是任何一类来源(简报那条简讯的 `url` 指向别人家的文章)。`_recover` 据它
    # 直接拒、界面据它不亮按钮。问的不是「进不进补抓队列」(`permits_link_body`),
    # 两个问题的分别见 `kb/source_types.py`。
    seen['url_is_origin'] = permits_origin_body(seen['kind'])
    seen['exported'] = bool(seen['path'] and seen['exported_hash']
                            and seen['exported_hash'] == seen['content_hash'])
    seen['stored'] = _stored(seen['path'])
    seen['indexed'] = seen['stored'] and _indexed(seen['path'])
    seen['done'] = seen['exported'] and seen['stored'] and seen['indexed']
    return seen


def owing(seen: dict) -> str:
    """这一条还欠哪一步 —— 一句人话,走完了返回空串。只有这一份口径(重复投递的提示、
    `/api/grab/state`、界面收尾都用它)。给人读的,里头不许出现 `vault`;它也不替
    「正文齐不齐」断言。
    """
    if not seen:
        return '这条还没收进来'
    if not seen.get('content_ok'):
        # 排在最前面:这一条欠的不是哪一步,是内容本身(已导出、已索引不是内容质量证明)。
        # 出路是重抓 + 条件替换,不是再跑一轮导出。
        return '收下的那一份看不出是正文'
    if not seen.get('exported'):
        return '还没导出成笔记文件'
    if not seen.get('stored'):
        return '导出的那个笔记文件不见了'
    if not seen.get('indexed'):
        return '还没进全文索引'
    return ''


def replace(seen: dict, entry: dict) -> bool:
    """用这次重抓到的内容把库里那一份换掉(`DO NOTHING` 之下唯一的出路)。返回换没换成。

    - 两个互不依赖的入口(`grab_api._recover`):库里那一份看不出是正文,或者人明确要求重抓;
      后者不许以前者为前提。
    - `origin_body_sql` 待在同一条 WHERE 里:`known` 按 url 查全表,简报那条简讯的 `url` 指向
      别人家的文章,换一次就毁掉简报自己的话。要的是「`url` 的归属」,不是「进不进补抓队列」
      (`link_body_sql` 会把推文连带拦住,而重抓是推文空正文唯一的人工出路)。
    - 判据待在 UPDATE 自己的 WHERE 里;`rowcount == 0` = 这期间别人动过它,不是失败。
    - 写哪几列照 `fulltext._save`(`content_hash` 的算法按 `item_version`):**不许清
      `exported_hash`**(「入没入过库」的事实来源);`extract_stale=1`;译文整组作废;
      `content_kind` 不动。
    - `seen` 必须携带 `x_post_meta`、`content_hash`、`content_rev`,不能以缺省值补造。
    """
    if not seen or not seen.get('key') or not entry.get('body') or unchanged(seen, entry):
        return False
    with reg.db() as c:
        return write_version(c, seen, entry)


def _fresh(seen: dict, entry: dict) -> dict:
    # 「变了没有」和「这是哪一版」用同一套列(`_VERSION_FIELDS`)。entry 没给的那几项沿用
    # 库里原值:重抓到的页面读不出作者或日期,不等于它被清空了。
    return {'title': entry.get('title') or seen['title'], 'body': entry['body'],
            'author': entry.get('author') or seen.get('author') or '',
            'published': entry.get('published') or seen.get('published') or ''}


def unchanged(seen: dict, entry: dict) -> bool:
    """「一样」按内容比,不按 hash 比:三处的 hash 口径不同(见 `item_version`),
    拿它们相等当「没变」会让每次重抓都白推一轮导出和索引。"""
    fresh = _fresh(seen, entry)
    return all(fresh[k] == (seen.get(k) or '') for k in _VERSION_FIELDS)


def write_version(c, seen: dict, entry: dict) -> bool:
    """`replace` 的那一笔写,交给已经在写事务里的调用方(`x_intake_supersede` 要把它和
    候选放行放进同一笔)。前提同 `replace`:`entry` 有正文、和 `seen` 不是同一版。"""
    fresh = _fresh(seen, entry)
    # 判据是取样那一刻的工作身份(`work_version(seen)`),代次跟着加一:这一次更新被接受
    # 之后,更早的工作不该再有交付权。`seen` 缺了代次就该当场抛,不许退回「只比指纹」。
    cur = c.execute(f"""UPDATE feed_items SET title=?,body=?,author=?,published=?,
        content_hash=?,lang=?,x_post_meta=?,body_provenance=?,extract_stale=1,content_rev=content_rev+1,
        title_zh='',body_zh='',translated_at='',translate_error='',translate_tries=0
        WHERE key=? AND content_hash=? AND content_rev=? AND {origin_body_sql()}""",
        (fresh['title'], fresh['body'], fresh['author'], fresh['published'],
         item_version(fresh), reg.text_language(fresh['title'], fresh['body']),
         entry.get('x_post_meta', seen['x_post_meta']),
         entry.get('body_provenance', ''),
         seen['key'], *work_version(seen)))
    return cur.rowcount > 0


def reclaim_export(seen: dict) -> bool:
    """vault 里那一篇不见了 → 清掉 `exported_hash`,让下一轮 export 真的会选中它。返回落下没有。

    `sync._export` 的待办判据是 `exported_hash<>content_hash`:文件被删而两个 hash 还相等时,
    反复补跑也撞不到它。判据待在写语句自己的 WHERE 里,`rowcount == 0` 不是失败。
    清水位不是固化终态:最坏只是把一篇还在的 md 逐字节相同地重写一遍。
    """
    if not seen or not seen.get('path') or not seen.get('exported'):
        return False                       # 没导出过的那一档 export 本来就会选中
    if seen.get('stored'):
        return False                       # 文件还在:欠的不是导出
    with reg.db() as c:
        cur = c.execute("UPDATE feed_items SET exported_hash=''"
                        ' WHERE url=? AND path=? AND exported_hash=content_hash',
                        (seen['url'], seen['path']))
        return cur.rowcount > 0
