# -*- coding: utf-8 -*-
"""存量复查:把「正文不是这一条自己的内容」的条目收拾干净。

射程(`_covered`)两支:①开着补抓的订阅名下,补抓写进来的其实不是文章正文;②这一类
来源不许拿原文链接那一页替换正文,手里却拿着一份 `content`。收拾按来源能力分两支
(`_downgrade`):许可来源换壳放回补抓队列,不许可来源只从备份装回原文、补抓标记不碰。

判据只有一份(`_not_article`),只取 `readable.boilerplate_reason`(版权区、作者简介),
写库准入那几道一道都不借:在这里误判的代价是把正常正文换成壳、译文作废、重导出,
不可逆。所以「关卡页被写成正文」这一类存量这个脚本收拾不了,也答不了「存量里有没有」
—— 扫不中不等于没有,出路是人点「重新抓一次」。见 docs/decisions/fulltext.md。

壳从哪儿来:
①备份库(`--backup`,或自动扫 `<data>/backups/` 按新旧倒序)。恢复回来的要再过一遍
  同一道判据,不合格就往更早的备份找。
②按标题和链接重建。只给许可来源(前提是下一轮同步会重抓一次);不许可来源只认 ①,
  没有备份就报出来让人处理。

换壳时连 body 一起换(只清标记的话那份错误内容会被重新翻译、导出一遍),译文一并作废,
`extract_stale=1`,`exported_hash` 不动(`content_hash` 变了,下一轮导出自然覆盖 vault
里那篇)。换完它就是一条「从没补抓过」的普通条目,重抓失败到额度用完后按壳入库。

不取维护锁,也不问管道忙不忙:保护在 `_downgrade` 那条 UPDATE 自己的 WHERE 里
(`body=?`),这期间被同步改过的条目原样留着。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb.feeds import fulltext, readable, registry as reg       # noqa: E402
from kb.source_types import (SOURCE_TYPES, feed_types,                     # noqa: E402
                             permits_link_body, permits_origin_body)


def _not_article(body: str) -> str:
    """这段文字自己有没有把「这不是文章正文」写在脸上。空串 = 没有。

    本脚本的标准只有这一处,`_suspect`(挑哪几行)和 `_from_backup`(挑哪份备份当壳)都过它;
    两处各判一遍,不合格的备份会被当成有效原摘要装回来,之后再也扫不中。

    只用 `boilerplate_reason` 一道,写库准入那几道**不许**借过来:它们允许误拒(那边代价是
    一次重抓),有的交出的还只是「证据不足」;这条路拿判据去办的是把库里的正文换成壳,不可逆,
    而且会误伤正常的 Markdown 原文(允许重复、标题和正文同提一句提示)。宁可认不出。
    """
    return readable.boilerplate_reason(body)


def _covered() -> str:
    """射程:这一条的正文有可能是「`url` 指向的那一页」写进来的,两支并集。

    ①属于某条开着补抓的订阅(`s.fulltext=1`)。
    ②这一类来源不许 `body_from_link`、而 `content_kind='content'`:这几类来源自己写的形态是
      `summary` 或 `post`,`content` 只可能来自外链那一页(`markdown_source.enrich`、
      `kb.browser_capture` 不看订阅开关)。这是结构事实,不靠文字判据,和 `_not_article` 并列。

    射程不受 `permits_link_body` 约束(受它约束的是 `_downgrade` 放不放回队列):两件事合成
    一个判据,不许可来源上已经被换错的正文就没有任何工具够得着。

    ② 只覆盖会改 `content_kind` 的写入路;不动它的覆盖(`grab_store.replace`)这里看不出来,
    所以扫不中不等于「确定没有」(`_nothing` 要把这层边界说出来)。**不许**换成「和备份比
    `content_hash`」:那会选中 X 长文回填这类合法改写,拿备份里的短推文盖掉回填好的长文。
    """
    kinds = ','.join(f"'{kind}'" for kind in feed_types()
                     if not permits_link_body(kind)) or 'NULL'
    return ('(EXISTS(SELECT 1 FROM subscription_items x JOIN subscriptions s'
            ' ON s.id=x.subscription_id WHERE x.item_key=fi.key AND s.fulltext=1)'
            f" OR (fi.kind IN ({kinds}) AND fi.content_kind='content'))")


def _why(row: dict) -> str:
    """这一条为什么要收拾。空串 = 不收拾。

    先问结构(不许 `body_from_link` 的来源手里拿着一份 `content`),其余交给 `_not_article`。
    """
    if not permits_link_body(row['kind']) and row['content_kind'] == 'content':
        return '正文是外链那一页的内容，不是这一条自己的'
    return _not_article(row['body'])


def _suspect(kind: str | None = None, source: int | None = None) -> list[dict]:
    """射程(`_covered`)之内,`_why` 答得出理由的那些。

    不许拿「报过补抓成功」(`fulltext_at<>''`)当射程:标记被清过、body 还是样板文字的条目
    会一条都选不中。射程 ① 里「body 是样板文字」就是充分判据(feed 自己给的壳过得了判据)。
    """
    where = [_covered()]
    args: list = []
    if kind:
        where.append('fi.kind=?')
        args.append(kind)
    join = ''
    if source is not None:
        join = ' JOIN subscription_items si ON si.item_key=fi.key'
        where.append('si.subscription_id=?')
        args.append(source)
    # `fulltext_hold` 取回来是给汇报用的:许可支会清掉它(见 `_downgrade`),人该知道那个待办被覆盖了。
    sql = (f'SELECT DISTINCT fi.key,fi.kind,fi.title,fi.url,fi.body,fi.path,fi.content_kind,'
           f'fi.fulltext_hold,'
           f"fi.exported_hash<>'' AS shipped FROM feed_items fi{join}"
           f' WHERE {" AND ".join(where)}')
    with reg.db() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    return [{**row, 'why': why} for row in rows if (why := _why(row))]


def _backup_tag(path: Path) -> str:
    """这份备份在报告里叫什么:目录式取目录名、平铺式取文件名。人靠它挑备份,不许重名。"""
    return path.parent.name if path.name == 'feeds.db' else path.stem


def _backups(explicit: str | None) -> list[Path]:
    """备份库,新的在前。显式给了就只认那一个 —— 指错了要当场看出来。

    自动模式认两种摆法:`backups/<某一天>/feeds.db`(目录式)和 `backups/<名字>.db`(平铺)。
    """
    if explicit:
        path = Path(explicit)
        if path.is_dir():
            path = path / 'feeds.db'
        return [path] if path.exists() else []
    root = reg.db_path().parent / 'backups'
    found = sorted({*root.glob('*/feeds.db'), *root.glob('*.db')},
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def _from_backup(paths: list[Path], key: str, kind: str) -> tuple[str, str, str]:
    """备份里那份原始 body。返回 `(壳, 它的 content_kind, 来自哪个备份)`,没有就三个空串。

    恢复回来的要过和扫描同一道判据,所以调的是 `_why` 本身、不是它的某一道:备份按新旧倒序,
    「污染之后做的那一份」是默认命中项;不合格就往更早的找。宁可多拒:误拒只是回落到重建壳、
    重抓一次,漏放是把坏正文固化成这一篇的摘要,之后再没人来问它。

    `content_kind` 一起取回来给不许可来源那一支用(恢复它原本的形态,不按 kind 写死)。
    老备份缺这一列时只有许可来源还用得上(它那支一律写 `summary`);不许可来源判不出这份
    备份干不干净,回落到「收拾不了」由人处理。
    """
    for path in paths:
        try:
            conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row
            with conn:
                # `SELECT *`:老备份缺列时不整份跳过;读的仍只有下面这两项。
                row = conn.execute('SELECT * FROM feed_items WHERE key=?',
                                   (key,)).fetchone()
        except sqlite3.Error:
            continue                      # 老备份的 schema 不同、或者文件坏了
        finally:
            try:
                conn.close()
            except (sqlite3.Error, NameError, UnboundLocalError):
                pass
        if row is None:
            continue
        # 缺列按 `in columns` 问,不许直接取:`sqlite3.Row` 对不存在的列抛 `IndexError`,
        # 上面那个 `sqlite3.Error` 接不住,会把整趟 run 打断。
        columns = row.keys()
        body = (row['body'] if 'body' in columns else '') or ''
        if not body.strip():
            continue
        content_kind = (row['content_kind'] if 'content_kind' in columns else '') or ''
        if not content_kind and not permits_link_body(kind):
            continue                      # 老备份判不出结构那一道,不拿它赌
        if _why({'kind': kind, 'content_kind': content_kind, 'body': body}):
            continue                      # 和扫描同一道判据,往更早的备份找
        return body, content_kind or 'summary', _backup_tag(path)
    return '', '', ''


def _rebuild(row: dict) -> str:
    """按标题和链接拼一份壳。形态同 feed 原本那份,不编造任何内容。"""
    return '\n'.join(part for part in (row['title'], row['url']) if part)


def _plan(rows: list[dict], backups: list[Path]) -> list[dict]:
    """给每一条配一份要写回去的内容。`shell` 空串 = 收拾不了,一个字都不许动。

    「标题与链接」重建壳只给许可来源(前提是下一轮同步会重抓);不许可来源不进补抓队列,
    拿它盖掉正文就是把内容毁掉,所以只认备份,没有就报出来让人处理。
    """
    for row in rows:
        shell, kind, origin = _from_backup(backups, row['key'], row['kind'])
        row['requeue'] = permits_link_body(row['kind'])
        if row['requeue']:
            row['shell'] = shell or _rebuild(row)
            row['shell_kind'] = 'summary'
            row['origin'] = origin or '标题与链接'
        else:
            row['shell'], row['shell_kind'], row['origin'] = shell, kind, origin
    return rows


def _nothing(kind: str | None, source: int | None) -> str:
    """一条都没选中时那句话。点名过不走补抓的来源,要把「扫不中不等于没问题」说出来。"""
    base = '没有需要复查的条目。'
    named = {kind} if kind else set()
    if source is not None:
        with reg.db() as c:
            row = c.execute('SELECT kind FROM subscriptions WHERE id=?', (source,)).fetchone()
        if not row:
            return base + f'\n（订阅 {source} 不存在 —— 核对一下 subscriptions.id。）'
        named.add(row['kind'])
    # 先答「它住不住在这张表里」:公众号的条目不进 feeds.db,不许把「管不着」说成「查过了」。
    outside = [k for k in sorted(named) if k in SOURCE_TYPES and k not in feed_types()]
    if outside:
        labels = '、'.join(SOURCE_TYPES[k].label for k in outside)
        return (base + f'\n（{labels}的条目不在这张表里,这个脚本只看 feeds.db —— '
                '它那条采集链自己存自己的正文。所以这句话的意思是「这里没有这一类」,'
                '不是「这一类没问题」。）')
    closed = [k for k in sorted(named) if k in SOURCE_TYPES and not permits_link_body(k)]
    if not closed:
        return base
    labels = '、'.join(SOURCE_TYPES[k].label for k in closed)
    # 不许把「扫不中」说成「确定没有」:射程 ② 认的是 `content_kind`,不动它的覆盖看不出来。
    out = (base + f'\n（{labels}不走正文补抓:正文就是这一类来源自己给的那一份。'
           '这里按两道判据选:正文形态不像文章、或者这一类来源手里拿着一份网页'
           '正文 —— 两道都没选中。\n这不等于「它的正文一定没被换过」:若有过一次'
           '连 content_kind 都没改的覆盖,这里看不出来,要拿备份逐条比 content_hash '
           '才查得到。通用那条路(补抓队列、浏览器采集)现在每条写语句自己的 WHERE 里'
           '都拦着不许可的来源,所以靠外链那一页顶替正文这种新的不会再有。')
    # 「新的不会再有」要说准到哪一条路:人点「重新抓一次」对大V观点是放行的(换回来的是
    # 推文本人的正文),不该被这句话顺带说成「拦着」。
    regrab = [SOURCE_TYPES[k].label for k in closed if permits_origin_body(k)]
    if regrab:
        out += ('\n人点「重新抓一次」那条路对' + '、'.join(regrab) + '是放行的:'
                '它换回来的是这一行链接指向的那一篇,而那就是它自己(推文的链接就是它本人的永久'
                '链接),不是外链那一篇,所以不属于这里找的损坏。')
    return out + '）'


def _groups(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """按「该怎么收拾」分三组:换壳回队列 / 只恢复原文 / 收拾不了。"""
    refill = [row for row in rows if permits_link_body(row['kind'])]
    rest = [row for row in rows if not permits_link_body(row['kind'])]
    return refill, [r for r in rest if r['shell']], [r for r in rest if not r['shell']]


def _lines(rows: list[dict], *, shell: bool = True) -> None:
    for row in rows:
        print(f"  [{'已入库' if row['shipped'] else '未入库'}] {row['title'][:48]}")
        print(f"      {row['why']}（{len(row['body'])} 字）")
        if shell:
            print(f"      正文换成 → {row['origin']}（{len(row['shell'])} 字）")
        print(f"      {row['url']}")


def cmd_scan(args) -> int:
    rows = _plan(_suspect(args.kind, args.source), _backups(getattr(args, 'backup', None)))
    if not rows:
        print(_nothing(args.kind, args.source))
        return 0
    refill, restore, stuck = _groups(rows)
    print(f'{len(rows)} 条正文要收拾:')
    if refill:
        restored = sum(1 for r in refill if r['origin'] != '标题与链接')
        print('\n补抓写进来的,不是文章正文（换成壳、放回补抓队列、译文一并作废）:')
        _lines(refill)
        print(f'  {restored} 条从备份里恢复原始内容，{len(refill) - restored} 条按标题与链接重建。')
        if held := sum(1 for r in refill if r.get('fulltext_hold')):
            print(f'  其中 {held} 条现在挂在「等你看一眼」上。那半句话问的是上一次抓回来的'
                  '那一页，而那份内容正是这一轮要换掉的 —— 所以挂起会一并清掉、重新排队，'
                  '不是留在那儿等你看一份已经没有了的内容。')
        print(f'  下一轮同步重抓一次:拿到真正文就补上;仍然拿不到 → 试满'
              f' {fulltext.MAX_TRIES} 次之后按壳入库（和没开过补抓的条目一样）。')
    if restore:
        print('\n正文来自原文链接那一页（这一类来源不走补抓:只从备份装回原文、不放回队列）:')
        _lines(restore)
    if stuck:
        print('\n收拾不了,要你自己处理（备份里没有这一条的原始内容）:')
        _lines(stuck, shell=False)
        print('  这一类来源不会重抓,所以不拿「标题与链接」顶替已经在库里的那份正文。')
        print('  出路:换一份更早的备份（--backup），或者到那一期的落地页把这条摘要抄回来。')
    # 只数真会动的那些:「收拾不了」那一栏一个字都不改,它那篇 md 不会被覆盖。
    shipped = sum(1 for r in refill + restore if r['shipped'])
    if shipped:
        print(f'\n其中 {shipped} 条已经写进过 vault，那篇 md 下一轮导出就会被覆盖。')
    print('\n真要改:feed_fulltext_recheck.py run --yes')
    return 1


def _downgrade(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """把计划里的每一条写回去。返回 `(真改了的, 这期间变过的, 收拾不了的)`。

    按来源能力分两支:
    - 许可来源:换成壳、清掉补抓那四个标记放回队列、译文作废。`fulltext_hold` 也必须清:
      队列判据(`fulltext.queued_sql`)要求它为空,留着这一条就既不重抓也不重译;它问的那份
      内容也正是这一轮换掉的(两条命令的汇报里要把被清掉的挂起数说出来)。WHERE 里再核
      一次 `fulltext._eligible()`:计划生成后补抓资格没了的,不得再换成壳。
    - 不许可来源:只把备份里那份原文装回去,补抓四个标记一个都不碰(它不该进补抓队列;
      hold 在这边不挡任何事,清掉只是白抹一条待办)。不带 `_eligible()`(对它恒假),
      CAS 是 `body=?` 加 `content_kind=?`。

    两支都让译文作废、`extract_stale=1`、不动 `exported_hash`。

    走哪一支读 `row['requeue']`(算计划那一刻的能力),**不许**此刻重判:壳是按那一支配的,
    重建壳走了不许可那一支就是把正文盖成标题加链接,而且没有哪一轮同步会来补。
    「不许可来源不拿重建壳」这道保护只在 `_plan` 里,这儿没有第二道。

    CAS 待在 UPDATE 自己的 WHERE 里(`AND body=?`),不许在 Python 这边先 SELECT 比对:
    补抓 worker 是另一个写入方。比的是旧 body 本身而不是 `content_hash`(那一列有两套口径)。
    0 行是想要的末态(这期间同步把它补抓成功了,一个字都不许动):如实报出来,不就地重判。

    整批在一个写事务里(`reg.db()` 退出时才 commit),每一条的判据都在写锁内求值。
    """
    cut, moved, stuck = [], [], []
    with reg.db() as c:
        for row in rows:
            if not row['shell']:
                stuck.append(row)         # 没有可恢复的原文(见 `_plan`),不许写空
                continue
            shell, key, body = row['shell'], row['key'], row['body']
            digest = fulltext.body_hash(shell)
            lang = reg.text_language(row['title'], shell)
            if row['requeue']:
                cur = c.execute(
                    f"""UPDATE feed_items SET body=?,content_kind='summary',content_hash=?,lang=?,
                       fulltext_at='',fulltext_error='',fulltext_hold='',fulltext_tries=0,
                       extract_stale=1,
                       title_zh='',body_zh='',translated_at='',translate_error='',translate_tries=0
                       WHERE key=? AND body=? AND {fulltext._eligible()}""",
                    (shell, digest, lang, key, body))
            else:
                cur = c.execute(
                    """UPDATE feed_items SET body=?,content_kind=?,content_hash=?,lang=?,
                       extract_stale=1,title_zh='',body_zh='',translated_at='',
                       translate_error='',translate_tries=0
                       WHERE key=? AND body=? AND content_kind=?""",
                    (shell, row['shell_kind'], digest, lang, key, body, row['content_kind']))
            (cut if cur.rowcount else moved).append(row)
    return cut, moved, stuck


def cmd_run(args) -> int:
    rows = _plan(_suspect(args.kind, args.source), _backups(getattr(args, 'backup', None)))
    if not rows:
        print(_nothing(args.kind, args.source))
        return 0
    if not args.yes:
        print(f'{len(rows)} 条待收拾,加 --yes 才会真改。')
        return 1
    cut, moved, stuck = _downgrade(rows)
    queued, restored_rows, _ = _groups(cut)
    restored = sum(1 for r in queued if r['origin'] != '标题与链接')
    print(f'已收拾 {len(cut)} 条。')
    if queued:
        print(f'  {len(queued)} 条正文换成壳（{restored} 条取自备份，'
              f'{len(queued) - restored} 条按标题与链接重建）、放回补抓队列、译文一并作废。')
        if held := sum(1 for r in queued if r.get('fulltext_hold')):
            print(f'  其中 {held} 条原本挂在「等你看一眼」上，挂起一并清掉了 —— '
                  '那半句话问的是被这一轮换掉的那份正文，留着它这一条就既不重抓也不重译。')
    if restored_rows:
        print(f'  {len(restored_rows)} 条从备份装回了原文、译文一并作废;'
              '这一类来源不走补抓,补抓标记一个都没动、也没放回队列。')
    if stuck:
        print(f'\n另有 {len(stuck)} 条备份里没有原始内容，一个字都没动:')
        for row in stuck:
            print(f"  {row['title'][:48]}")
        print('  （这一类来源不会重抓,不拿两行标题链接顶替。见 scan 里那一栏。）')
    if moved:
        print(f'\n另有 {len(moved)} 条在这一趟里内容已经换过或补抓资格已变化，原样留着没动:')
        for row in moved:
            print(f"  {row['title'][:48]}")
        print('  （正文或订阅设置已变化。再跑一次 scan 看它现在是什么。）')
    # 还有收拾不了的就不报 0:那几条坏正文还在库里、还会导出,退出码不许被当成「全清了」。
    return 1 if stuck else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('scan', 'run'):
        p = sub.add_parser(name)
        p.add_argument('--kind', help='只看这一类来源（rss / social …）')
        p.add_argument('--source', type=int, help='只看这一条订阅（subscriptions.id）')
        p.add_argument('--backup', help='从这个备份里恢复原始正文（目录或 feeds.db）；'
                                        '不给则自动扫 <data>/backups/*/feeds.db')
        if name == 'run':
            p.add_argument('--yes', action='store_true')
    args = ap.parse_args()
    return cmd_scan(args) if args.cmd == 'scan' else cmd_run(args)


if __name__ == '__main__':
    raise SystemExit(main())
