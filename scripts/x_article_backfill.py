#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给**已经入库**的空正文长文补上正文(X Article 存量回填)。

`registry.put_items` 是 `ON CONFLICT(key) DO NOTHING`:推文入库之后再抓到同一条也不会
更新,所以 `kb/feeds/x_article.py` 只对新长文生效,库里已有的空正文长文只能靠这个脚本补。

改的是 feeds.db 的 `title`/`body`,外加清掉 `exported_hash`,剩下的交给正常管道(下一轮
导出重写那篇 md、index 重建 chunk、提取自然选上)。不写 kb.db、不写 vault 文件,所以不在
维护锁的射程里(见 `docs/decisions/maintenance-lock.md`);采集那一侧的 `put_items` 是
DO NOTHING,覆盖不了这里改的行。

不需要备份:被改写的原值是空正文和占位标题,而「写回那一刻正文还是空的」由 UPDATE 自己
的 WHERE 保证(见 `apply_one`)。

`lang` 一并清成空串:空正文时它是按占位标题判的,正文补上之后可能是错的(判成中文的条目
永远进不了翻译队列),清掉后由 `translate._label_unknown` 按真正文重判。代价:英文长文会
因此进翻译队列。

用法:
    python scripts/x_article_backfill.py scan              # 只读,逐条问一次,报三档
    python scripts/x_article_backfill.py run --yes         # 真回填
    python scripts/x_article_backfill.py run --yes --limit 3
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb.feeds import registry as reg, x_article, x_post_meta
from kb.source_types import origin_body_sql

# 三档结论:有长文 / 确定没有长文(纯图、纯视频推文)/ 这一次问不到(推文已删、
# 接口故障)。只有第一档会写库,后两档如实报出来 —— 第三档下次再跑就是。
GOT, NONE, FAIL = 'got', 'none', 'fail'


def empty_items(conn, limit=0):
    """空正文、而且看得出是一条推文的 social 条目。"""
    sql = ("SELECT key, url, title, published, content_kind, content_hash FROM feed_items"
           " WHERE kind='social' AND length(trim(body))=0 AND url LIKE '%/status/%'"
           " ORDER BY published DESC")
    rows = conn.execute(sql).fetchall()
    return rows[:limit] if limit else rows


def probe(row):
    """问一次。返回 (档位, 结论或原因)。"""
    try:
        got = x_article.fetch(row['url'])
    except x_article.ArticleUnavailable as e:
        return FAIL, str(e)
    return (GOT, got) if got else (NONE, '')


def _hash(row, title, body):
    """新的内容指纹。

    不保证和 `put_items` 那次算出来的同形(那边对整个 entry dict 取摘要,这里重建不出来)。
    它只被 `sync.export` 的 `exported_hash<>content_hash` 用来回答「要不要重写这篇 md」,
    所以「和原值不同、而且稳定」就够了。
    """
    payload = {'url': row['url'], 'title': title, 'body': body,
               'published': row['published'], 'content_kind': row['content_kind']}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                                     sort_keys=True).encode()).hexdigest()


def apply_one(conn, row, title, body):
    """把正文写回那一行。写进去了返回 True,期间已经被人改过返回 False。

    新的 `content_hash` 和清空的 `exported_hash` 各自都足以让那篇 md 下一轮被重写;两道
    都写,哪一列的口径以后变了另一道还兜着。

    判据待在 UPDATE 自己的 WHERE 里,不许在 Python 那边先 SELECT 一次比对:扫描要几十秒到
    几分钟,这期间别的写入方(`fulltext._save`、`feed_fulltext_recheck`、并发的本脚本)可能
    已经把正文补好、翻译好,按 `key` 无条件盖回去会丢掉整篇正文和译文;`BEGIN IMMEDIATE`
    挡不住这个。

    三道条件各答一件事:`content_hash`(扫到的还是当前这一版吗)、`length(trim(body))=0`
    (正文此刻还是空的吗)、`origin_body_sql`(这一行的 `url` 指向的是不是它自己 —— 正文
    来自拿这个 `url` 问 X,和 `grab_store.replace` 同来路、带同一道闸)。它们在今天的真实
    路径上有冗余,是有意的:出现只改其中一列的写入方、或 social 改了声明时,另一道还兜着。

    0 行不是失败,是想要的末态(另一边已经把这件事做了);也不就地重判。
    """
    final_title = title or row['title']
    annotated = x_post_meta.stamp(dict(title=final_title, body=body), 'article', '')
    cur = conn.execute(
        f"""UPDATE feed_items
              SET title=?, body=?, content_hash=?, exported_hash='', lang='',
                  title_zh='', body_zh='', translated_at='', translate_error='',
                  translate_tries=0, x_post_meta=?
            WHERE key=? AND content_hash=? AND length(trim(body))=0
              AND {origin_body_sql()}""",
        (final_title, body, _hash(row, final_title, body), annotated[x_post_meta.FIELD],
         row['key'], row['content_hash']))
    return cur.rowcount > 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('cmd', choices=['scan', 'run'])
    ap.add_argument('--yes', action='store_true', help='run 时真的写库')
    ap.add_argument('--limit', type=int, default=0, help='最多处理几条')
    args = ap.parse_args(argv)

    with reg.db() as conn:
        rows = empty_items(conn, args.limit)
    if not rows:
        print('没有空正文的推文条目,无事可做。')
        return 0

    print(f'{len(rows)} 条空正文推文条目,逐条问一次长文接口……\n')
    plan, counts = [], {GOT: 0, NONE: 0, FAIL: 0}
    for row in rows:
        kind, got = probe(row)
        counts[kind] += 1
        label = (row['title'] or '')[:18]
        if kind == GOT:
            plan.append((row, got['title'], got['body']))
            print(f'  长文    {label:<20} {len(got["body"]):>6} 字  《{got["title"][:34]}》')
        elif kind == NONE:
            print(f'  没长文  {label:<20} 这条推文确实没有长文(纯图/纯视频)  {row["url"]}')
        else:
            print(f'  问不到  {label:<20} {got}')

    print(f'\n合计:长文 {counts[GOT]} 条、确实没有 {counts[NONE]} 条、'
          f'这一次问不到 {counts[FAIL]} 条。')
    if args.cmd == 'scan':
        print('这是 scan,一个字节都没改。要回填跑:run --yes')
        return 0
    if not plan:
        print('没有可回填的,库里一个字节都没改。')
        return 0
    if not args.yes:
        print(f'要回填这 {len(plan)} 条请加 --yes(只改 feeds.db 的标题和正文)。')
        return 1

    # 报的是实际写进去了几条,不是计划里有几条(整批都被跳过时不许说「已回填 N 条」)。
    done, skipped = 0, []
    with reg.db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for row, title, body in plan:
            if apply_one(conn, row, title, body):
                done += 1
            else:
                skipped.append(row)
        conn.commit()
    if done:
        print(f'已回填 {done} 条。下一轮同步(或 `./kb.sh sync`)的导出阶段会重写'
              f'这几篇 vault md,之后索引和提取会自己把它们收掉。')
    else:
        print('一条都没写:计划里那几条在这期间都已经被改过了,库里一个字节没动。')
    if skipped:
        print(f'跳过 {len(skipped)} 条 —— 扫描之后这几条的正文已经被别人改过'
              f'(一次成功的补抓、一趟存量复查,或者另一个并发跑的本脚本),'
              f'这一趟不覆盖它们:')
        for row in skipped:
            print(f'    {(row["title"] or "")[:18]:<20} {row["url"]}')
    if counts[FAIL]:
        print(f'另有 {counts[FAIL]} 条这一次问不到,过后再跑一次就是。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
