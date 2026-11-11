# -*- coding: utf-8 -*-
"""feedgrab 通道:子进程调用用户自己装好的 feedgrab CLI。

用子进程而不抄代码进来:这条路要 X 内部 GraphQL 接口和那套签名,维护量留在上游,kb 只
知道一条命令行(和 `collector/` 同一个模式)。

退出码 0 不代表这一批抓全了:上游翻页半途失败、单条失败都照常返回 0。没认出来就是静默
丢数据(水位会推过漏掉的推文),判据见 `_incomplete` / `_batch_failures`。

环境变量是白名单 + 显式清场,不是继承。`OBSIDIAN_VAULT` 必须清掉:feedgrab 的输出目录优先
认它,不清的话抓来的推文会被直接写进知识库的 vault,绕过 feed_items、翻译和导出整条链。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.feeds import x_article, x_body
from kb.scanner import parse_frontmatter

# 产物路径不许写死:账号推文落在 `X/status_author/<显示名>/` 下,显示名猜不出来,只能整棵扫。
# 归属判据在 `_entry`(推文 URL 里的 handle),不在它落在哪个子目录。

# 单个账号的墙上时间上限。它内部会分页、必要时还会起浏览器补抓,给得宽一些。
ACCOUNT_SECONDS = 180.0
# 没有水位时(新订阅)往回要多少天。真正的下界由 `sync._within_history` 钉死。
FIRST_DAYS = 14
# 这些变量会改变 feedgrab 往哪里写、用谁的身份,一律由我们显式给值。
_OWNED_ENV = ('OUTPUT_DIR', 'OBSIDIAN_VAULT', 'FEEDGRAB_DATA_DIR',
              'X_USER_TWEETS_ENABLED', 'X_USER_TWEETS_SINCE')
# 透传的变量:网络要代理、Chrome/playwright 要 HOME 和 PATH。
_PASS_ENV = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SSL_CERT_FILE',
             'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
             'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')
# 没登录时它的报错里会有这些字样 —— 这一档要翻成"去跑这条命令",
# 而不是把一行 CLI 报错原样糊到面板上。
_LOGIN_HINTS = ('login twitter', 'Twitter Cookie', '未找到有效 Cookie', 'cookie')
# 上游批量记录里"这一条没问题"的两种状态(`fetched` 抓到了 / `skipped` 它自己
# 按去重或互动阈值跳的)。别的一律当成没抓下来 —— 见 `_batch_failures`。
_OK_STATUS = ('fetched', 'skipped')
# 收尾摘要那一行的形状:`总数: 2, 成功: 1, 跳过: 0, 失败: 1`。要求带上「成功」那半截,才不会
# 被日志里的「失败: @某人 - 原因」「补充抓取失败: …」蒙到(误报会把水位永久冻住)。
_SUMMARY_FAILED = re.compile(r'成功[:：]\s*\d+[^\n]*?失败[:：]\s*(\d+)')
# 翻页半途中断那一行:`[UserTweets] >>> 第 2 页所有 1 个账号均失败 <<< 已抓取 1 条,停止分页`
# (上游走 `logger.error` 打到 stderr,所以 `_run` 合起来的输出里有它)。
# 只认这句话的形状,不认关键词 —— 不能把用户自己的内容(推文标题、显示名的回显)当成一次
# 故障,误报会把水位永久冻住(见 `_incomplete`):
# - 连「第 N 页」「M 个账号」一起认:裸「均失败」会把「所有 GraphQL Cookie 均失败,降级到
#   FxTwitter」也算进来,那不是漏。
# - `>>>` / `<<<` 两个标记:上游清理路径时把 `<` `>` 换成空格,路径回显带不进标记。
# - 紧挨在 `>>>` 前面的方括号标签(上游那句消息自己的前缀):显示名回显在圆括号里。
# - 整句话必须落在行尾(逐行匹配):显示名回显后面永远还跟着 `), ID: …`,够不到行尾。
#   这一道不依赖用户内容写成什么样,是结构性闸门。
# 不按日志级别判:`ERROR` 出现在哪儿取决于 loguru 的格式,而这条判据漏报一次就是静默丢
# 数据,误报顶多重叠重抓。
# 已知留着的缝:显示名里塞一个换行能伪造出一整行(X 的 name 字段不接受换行)。
# 还有一道(跳过回显了本轮产物目录的行)在 `_aborted`。
_PAGE_ABORT = re.compile(
    r'\[[^\[\]\n]+\]\s*>>>\s*第\s*\d+\s*页所有\s*\d+\s*个账号均失败\s*<<<\s*'
    r'已抓取\s*\d+\s*条[,，]\s*停止分页\s*\Z')


class FeedgrabError(RuntimeError):
    """feedgrab 通道的失败。message 是成品文案。"""


def login_command(data_dir: str, binary: str = '') -> str:
    """给用户照抄的登录命令。登录是交互式的(扫码/填 cookie),只能他自己跑。

    可执行文件和采集时用的必须是同一个(所以过一遍 `find_binary`):保存设置不会往用户终端
    的 PATH 里加东西,裸 `feedgrab` 在只填了绝对路径的环境里跑不起来。
    两头都 `shlex.quote`:路径里可能有空格。
    """
    try:
        exe = find_binary(binary)
    except FeedgrabError:
        # 配了路径但当下不可执行时照它原样显示(用户看得见自己填错在哪儿);两头都没有才
        # 退回裸命令。
        exe = binary.strip() or 'feedgrab'
    return (f'FEEDGRAB_DATA_DIR={shlex.quote(data_dir)} '
            f'{shlex.quote(exe)} login twitter')


def find_binary(explicit: str = '') -> str:
    if explicit:
        if not os.access(explicit, os.X_OK):
            raise FeedgrabError(f'指定的 feedgrab 路径不可执行:{explicit}')
        return explicit
    if found := shutil.which('feedgrab'):
        return found
    raise FeedgrabError('没找到 feedgrab 命令。装好之后在通道设置里填它的完整路径'
                        '(feedgrab 不在 PyPI,要从 GitHub 安装)')


def _env(output: Path, data_dir: str, since: str) -> dict:
    env = {k: os.environ[k] for k in _PASS_ENV if k in os.environ}
    env.update({
        'OUTPUT_DIR': str(output),
        'OBSIDIAN_VAULT': '',            # 见模块注释:不清掉会写进知识库的 vault
        'FEEDGRAB_DATA_DIR': data_dir,
        'X_USER_TWEETS_ENABLED': 'true',  # 不开这个它拒绝按账号抓
    })
    if since:
        env['X_USER_TWEETS_SINCE'] = since
    return env


def _published(meta: dict) -> str:
    """feedgrab 的 published 只到天,原样用。

    这是这条路的固有精度(`X_USER_TWEETS_SINCE` 也只接受日期):水位按天记、每轮重叠一天
    重抓,`put_items` 按 URL 去重,重叠不会产生重复条目。
    """
    value = str(meta.get('published') or '').strip()
    return value[:16] if value else ''


def _entry(meta: dict, body: str, handle: str) -> dict | None:
    """一条产物 md → feed_items 的条目形状。

    置顶照收(口径同浏览器通道的 `_in_timeline`):旧置顶重复出现由 `put_items` 去重;按
    `is_pinned` 丢的话,刚发出来就被钉上去的推文会永久漏掉(下一轮它已经低于水位)。
    """
    url = str(meta.get('source') or '').strip()
    if not url or f'/{handle.lower()}/status/' not in url.lower():
        return None                      # 别的号(引用/转推产物)不算这个订阅的
    author = meta.get('author')
    name = (meta.get('author_name') or
            (author[0] if isinstance(author, list) and author else author) or handle)
    title = str(meta.get('title') or '').strip() or x_body.placeholder(str(name))
    text = body.strip()
    if not text and not title:
        return None
    from kb.feeds.x_article_links import quote_lines
    from kb.feeds.x_post_meta import context_prefix, stamp
    entry = {'url': url, 'title': title[:500], 'body': x_body.feed_body(text, title),
             'author': str(name), 'published': _published(meta), 'content_kind': 'post'}
    generated = not text and not str(meta.get('title') or '').strip()
    entry = x_body.record(entry, '' if generated else text or title,
                          fallback=title if generated else '')
    context = ''
    quotes = quote_lines(entry['body'])
    if quotes:
        head, separator, tail = entry['body'].partition('\n\n')
        if not separator or not tail.strip() or quotes != head:
            return entry
        context = head
    return stamp(entry, 'post', context_prefix(entry['body'], context))


def _read_output(folder: Path, handle: str) -> list[dict]:
    """把这一轮的产物目录整棵读下来(账号推文落在子目录里,只扫顶层会一条都读不到,而空
    结果长得和"这个号今天没发推"一样)。

    递归不放松归属:这个目录是本轮为这个账号新建的,判据是 `_entry` 按推文 URL 里的 handle
    过滤,跟文件在哪一层没有关系。
    """
    entries, broken = [], 0
    for path in sorted(folder.rglob('*.md')):
        try:
            meta, body = parse_frontmatter(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            broken += 1
            continue
        if entry := _entry(meta, body, handle):
            entries.append(entry)
    if broken and not entries:
        raise FeedgrabError(f'@{handle}:feedgrab 产出了 {broken} 个读不出来的文件')
    return entries


def _batch_failures(folder: Path) -> int:
    """这一批有几条没抓下来。证据是上游自己落的批量记录。

    上游逐条抓,单条异常只记一笔 `status: failed` 就继续,收尾把整份清单写进本轮产物目录
    下的 `X/index/*.json` —— 目录是本轮为这个账号新建的,所以里面每一条都是这一次的。

    认形状不认路径(`rglob('*.json')` + 「有一个 tweets 列表」):这份记录有两个写入方、
    文件名前缀不同(`status_` / `api_status_`);去重索引是个字典,被形状判据排除掉。

    只有 `fetched`/`skipped` 算没问题,别的状态一律当成没抓下来:漏报是静默丢数据(见
    `_incomplete`),误报只是下一轮重叠重抓,所以宁可多报。
    """
    failed = 0
    for path in sorted(folder.rglob('*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        rows = payload.get('tweets') if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            continue
        failed += sum(1 for row in rows if isinstance(row, dict)
                      and str(row.get('status') or '') not in _OK_STATUS)
    return failed


def _aborted(output: str, folder: Path) -> bool:
    """这份输出里有没有那行「翻页半途中断」。逐行看,而且跳过回显了本轮产物目录的行。

    上游打的保存路径都在这个目录下面,而路径里带着推文标题和显示名;真正那句报错里没有
    路径,所以跳过不会漏报。这一道不依赖上游的路径清理规则。其余几道在 `_PAGE_ABORT`。

    必须逐行:`_PAGE_ABORT` 的「落在行尾」说的是这一行的结尾,在整份输出上 `search` 的话
    只有最后一行算得上。
    """
    own = str(folder)
    return any(_PAGE_ABORT.search(line) for line in output.splitlines()
               if own not in line)


def _incomplete(output: str, folder: Path) -> str:
    """「这一批抓全了吗」。返回没读完的原因,全抓到了就是空串。

    退出码 0 不等于全成功(上游只有抛异常才非 0)。这一档不认出来就是静默丢数据:水位推到
    这一轮抓到的最新那天,漏掉的那几条比旧水位新、又比新水位老,从此任何一轮增量都选不到。

    两个来源不同的档,同时命中就两句话都说:
    ①翻页半途中断(`_PAGE_ABORT` / `_aborted`):那一页压根没拿到,批量记录和摘要里的失败
      数都是 0,证据只有那行日志。「拿到的最早那条还没到下界」证明不了漏,不能当判据。
    ②逐条失败:批量记录里的逐条状态(`_batch_failures`),或者收尾摘要那行的「失败: N」。
      两道互为兜底(记录改了位置或摘要改了措辞),而且上游「补充抓取」里的逐条失败只并进
      摘要、不写批量记录,只有摘要数得出来。

    不管「补充抓取整段失败/没开」那一档:它只有一句笼统的警告,`failed` 不加,缺口我们看
    不到;按措辞判的话它一旦长期坏着,水位就永久冻在原处。
    """
    notes = []
    if _aborted(output, folder):
        notes.append('feedgrab 翻页中途失败,没有读到上次的位置')
    failed = _batch_failures(folder) or (
        int(hit.group(1)) if (hit := _SUMMARY_FAILED.search(output)) else 0)
    if failed:
        notes.append(f'feedgrab 这一批有 {failed} 条没抓下来')
    return ';'.join(notes)


def _run(binary: str, handle: str, env: dict, cwd: Path, *, timeout=None) -> str:
    """跑一次抓取。返回它的输出(给失败时的文案用)。"""
    effective_timeout = ACCOUNT_SECONDS if timeout is None else timeout
    try:
        proc = subprocess.run(
            [binary, f'https://x.com/{handle}'], env=env, cwd=cwd,
            capture_output=True, text=True, timeout=effective_timeout,
            stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise FeedgrabError(f'@{handle}:feedgrab 超过 {effective_timeout:g} 秒没有返回') from None
    except OSError as e:
        raise FeedgrabError(f'feedgrab 执行失败:{e}') from None
    output = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
    if proc.returncode != 0:
        tail = output[-600:] or f'退出码 {proc.returncode}'
        if any(h.lower() in output.lower() for h in _LOGIN_HINTS):
            raise FeedgrabError('feedgrab 还没有 X 登录态。在终端跑一次登录命令后重试')
        raise FeedgrabError(f'@{handle}:feedgrab 失败 —— {tail}')
    return output


def harvest(jobs: list[tuple[str, str]], *, binary: str = '', data_dir: str,
            workdir: str, budget: float = 0.0, on_progress=None,
            should_stop=None, complete_articles=True, account_seconds=None) -> dict[str, dict]:
    """逐个账号跑 feedgrab,返回和浏览器通道同形状的结果。

    jobs:  [(handle, 水位 'YYYY-MM-DD' 或空串)]
    返回:  {handle: {'entries': [...], 'error': '', 'incomplete': '没抓全的原因',
                     'watermark': 'YYYY-MM-DD'}}
    """
    results: dict[str, dict] = {}
    if not jobs:
        return results
    if should_stop and should_stop():
        # 停止先于一切:否则 find_binary 失败时整批报的是"没装 feedgrab",在面板上留下一轮
        # 假故障。
        return {h: {'entries': [], 'error': '', 'skipped': '已按停止请求中断'}
                for h, _ in jobs}
    try:
        exe = find_binary(binary)
    except FeedgrabError as e:
        return {handle: {'entries': [], 'error': str(e)} for handle, _ in jobs}
    base = Path(workdir)
    base.mkdir(parents=True, exist_ok=True)
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + budget if budget else None
    for index, (handle, water) in enumerate(jobs, 1):
        stopping = should_stop() if should_stop else False
        if stopping or (deadline and time.monotonic() > deadline):
            results[handle] = {
                'entries': [], 'error': '',
                'skipped': '已按停止请求中断' if stopping
                           else '本轮时间预算用完,留待下次同步'}
            continue
        if on_progress:
            on_progress(index, len(jobs), handle)
        # 每个账号一个干净的输出目录:共用一个的话,这一轮读到的 md 里会混进
        # 上一个账号(以及上一轮)的产物,而"哪些是这次抓的"没有别的判据。
        out = base / f'run-{handle.lower()}'
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        # 这一轮真正交给上游的那个下界。有水位时它就是水位,没有(新订阅首轮)
        # 时按「当天往回 FIRST_DAYS 天」现算一个。
        since = (water or (datetime.now(timezone.utc)
                           - timedelta(days=FIRST_DAYS)).strftime('%Y-%m-%d'))[:10]
        try:
            output = (_run(exe, handle, _env(out, data_dir, since), base) if account_seconds is None else
                      _run(exe, handle, _env(out, data_dir, since), base,
                           timeout=max(0.1, min(account_seconds, deadline - time.monotonic()))))
            entries = _read_output(out, handle)
            # 长文(Article)推文的产物正文只是一条指向 `x.com/i/article/<id>` 的链接,正文
            # 单独取一次(见 `x_article`),预算和停止条件同浏览器通道。不传 `session`:
            # 子进程调用手里没有 CDP 会话。
            missing = ''
            if complete_articles:
                entries, missing = x_article.fill(
                    entries, deadline=deadline, should_stop=should_stop)
            # 没抓全就不推进水位,存回这一轮真正用过的那个下界(口径同浏览器通道那句
            # `started if incomplete`):抓到的照旧入库,漏掉的下一轮重叠重抓、由 `put_items`
            # 去重。首轮尤其要存:新订阅水位是空的,而空值不产生 config 补丁(见
            # `x_channels.watermark_patch`),下一轮现算的下界会随时间往前滑走。
            # 存回下界不会漏掉边界那一天:上游的日期过滤含下界当天。
            note = _incomplete(output, out)
            if missing:
                note = f'{note};{missing}' if note else missing
            results[handle] = {'entries': entries, 'error': '', 'incomplete': note,
                               'watermark': since if note else _newest(entries, water)}
        except FeedgrabError as e:
            results[handle] = {'entries': [], 'error': str(e)}
        finally:
            shutil.rmtree(out, ignore_errors=True)
    return results


def _newest(entries: list[dict], fallback: str) -> str:
    """这一轮见过的最新日期。一条都没抓到时沿用旧水位,不要宣布"抓到今天"。"""
    stamps = [e['published'][:10] for e in entries if e.get('published')]
    return max(stamps) if stamps else fallback


def doctor(binary: str, data_dir: str) -> tuple[bool, str]:
    """问一次「登录态还在吗」。返回 (就绪, 成品文案)。"""
    try:
        exe = find_binary(binary)
    except FeedgrabError as e:
        return False, str(e)
    try:
        proc = subprocess.run([exe, 'doctor', 'x'], env=_env(Path(data_dir) / '_doctor',
                              data_dir, ''), cwd=data_dir, capture_output=True,
                              text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f'feedgrab 体检没跑完:{e}'
    text = (proc.stdout or '') + (proc.stderr or '')
    if '❌' in text and any(h.lower() in text.lower() for h in _LOGIN_HINTS):
        return False, '还没有 X 登录态。在终端跑一次登录命令后回来重试'
    if proc.returncode != 0:
        return False, f'feedgrab 体检未通过:{text.strip()[-300:]}'
    return True, 'feedgrab 已就绪'
