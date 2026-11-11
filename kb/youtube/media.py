import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from kb import config
from kb.youtube import login, throttle, toolchain, transcripts
from kb.youtube.diagnosis import (LOCAL, YOUTUBE, ToolFailure, diagnostics, dropped, excerpt, flooded, lost,
                                   on_disk, pump_output, record, redact, scrub, serial, translated, unique,
                                   written)
from kb.youtube.channels import VIDEO_ID
from kb.youtube.settings import model_path, of, tools

#: 项目时区。口径同 `ranking.TZ`(CLAUDE.md:时间一律按项目时区,不按宿主机)。
TZ = ZoneInfo('Asia/Shanghai')


class Interrupted(RuntimeError):
    pass


class PartialOutput(RuntimeError):
    """命令没跑成,但已经完整落盘的那几行仍然合法。列表路专用(`run(partial=True)`)。

    列频道是「一条视频一行 JSON」的流式输出:中间夹一条受限视频或预算到点时,前面整行印出来的
    照旧收。单视频的三条路(元数据、字幕、音频)不许用它:那几条要的是全有全无。

    `path` 的删除责任在捕获方。`cause` 是原来那条异常:来源(`origin`)和完整诊断要靠它带着,
    否则本机错误会被按文本猜成 YouTube 的墙。
    """

    def __init__(self, path, reason, cause=None):
        super().__init__(reason)
        self.path = path
        self.reason = reason
        self.cause = cause


def cache_dir(video_id):
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError('视频 ID 不正确')
    path = config.data_dir() / 'youtube' / video_id
    with on_disk('建不了视频缓存目录'):
        path.mkdir(parents=True, exist_ok=True)
    return path


def save_json(path, payload):
    # 临时名也要带 pid 和序号:固定的 `.tmp` 在两份结果同时提交时会互相替换、互相删掉。
    temporary = path.with_name(f'{path.name}.{os.getpid()}.{serial()}.tmp')
    try:
        with on_disk(f'写不了 {path.name}'):
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            os.replace(temporary, path)
    finally:
        heed(temporary)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return None


def terminate(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def run(arguments, output, deadline, stopped, partial=False, origin=YOUTUBE):
    """跑一条命令,输出落在这一次调用自己的文件上(见 `unique`),返回那个文件。

    - 唯一化只在这里做,所有子进程输出都经过这一道。失败时删掉输出,诊断已随异常带走。
    - `partial=True` 只给列表路用:失败时不删输出,改抛 `PartialOutput` 交给调用方按条目收。
    - `origin` 是这条命令朝谁发的请求:默认 YouTube,本机工具(ffmpeg、whisper-cli)必须显式传
      `LOCAL`,它们的报错不该进 `login.classify`。
    - 「这次输出里有没有限流」在完成边界(下面那个 `finally`)记一次,退 0 也记:429 常常只是
      一条警告,挂在调用方那里必然漏。
    """
    if stopped() or time.monotonic() >= deadline:
        raise Interrupted('已停止或本轮视频处理时间预算用尽')
    try:
        scratch = unique(output)
    except OSError as error:
        # 建目录是本机的事,要标 `LOCAL`:不标的话 `permission denied` 会被判成「读不出 cookie」。
        raise ToolFailure(f'建不了工具输出目录：{error}', '', '', LOCAL) from None
    state = {'bytes': 0, 'oversize': False, 'done': False, 'failure': None,
             'noise': '', 'code': ''}
    try:
        try:
            process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       start_new_session=os.name != 'nt')
        except FileNotFoundError:
            raise RuntimeError(f'缺少命令 {arguments[0]}，请先安装对应工具') from None
        except OSError as error:
            # 工具在、但起不来(没有执行权限、被系统策略拦下)同样是本机的事。
            raise ToolFailure(f'起不了 {arguments[0]}：{error}', '', '', LOCAL) from None
        # 输出先过一道脱敏再落盘(`pump_output`):直接重定向到文件会让带 cookie 的原始 JSON 躺在磁盘上。
        pump = threading.Thread(target=pump_output, args=(process.stdout, scratch, state), daemon=True)
        pump.start()
        try:
            while process.poll() is None:
                if stopped() or time.monotonic() >= deadline:
                    raise Interrupted('已停止或本轮视频处理时间预算用尽')
                if state['oversize']:
                    break
                time.sleep(.2)
            pump.join(30)
            if state['failure'] is not None:
                raise ToolFailure(f'写不了工具输出：{state["failure"]}', '', '', LOCAL) from None
        finally:
            terminate(process)
            pump.join(5)
            # 完整诊断在这儿读一次、记一次,成功、半截、失败都过(`throttle.witness`):这是所有
            # 请求共用的完成边界,也是唯一能看见未裁切原文的地方。原文不分上游都要读;分档和
            # 「记这一笔罚」按上游门控,那道门在 `throttle.witness` 里。
            state['noise'] = diagnostics(scratch)
            state['code'] = throttle.witness(state['noise'], origin)
            # 原话也在这儿交账(`diagnosis.record`),不挂在调用方的成功分支上。这里只记事实,
            # 要不要说由开账那一段决定(`diagnosis.heard`)。
            record(state['noise'], origin)
        if state['oversize']:
            # 等完成边界读完原文再抛:工具说了什么得交到面板上。
            raise flooded(state['noise'])
        if process.returncode:
            # 分档在这儿就算完,算的是完整诊断;异常消息只是给人看的摘要。
            raise ToolFailure(f'{arguments[0]} 执行失败', state['noise'], state['code'], origin,
                              returncode=process.returncode)
    except Exception as error:
        # 列表路要的是已经整行印出来的那几条,不是退出码(见 `PartialOutput`)。
        # 按了停止例外:不许拿半截结果去固化这一轮的末态。
        if partial and not stopped() and written(scratch):
            raise PartialOutput(scratch, str(error), error) from None
        heed(scratch)
        raise
    except BaseException:
        heed(scratch)
        raise
    return scratch


def ytdlp(arguments, output, deadline, stopped, spec='', playlist=False, partial=False, downloads=False):
    """跑一次 yt-dlp。

    命令前缀走 `toolchain.command()`(自备那份优先);登录态走 `--cookies-from-browser`。
    `playlist=True` 才不带 `--no-playlist`:单视频的三条路必须钉住只处理这一条。
    """
    # 这一轮已经撞上 429 的话到这儿就结束,一个进程都不起。这道闸要待在请求入口:
    # 所有路径都从这儿过,不必各自记得再挡一次。
    throttle.guard()
    prefix = toolchain.command()
    if not prefix:
        raise RuntimeError('缺少命令 yt-dlp，请在「我的订阅 → YouTube」里更新一次，或自行安装后重启服务')
    # 不带 `--no-warnings`:cookie 解密失败在 yt-dlp 那边只是一条警告,压掉它就分不出
    # 「读不出 cookie」和「没登录」。消费方都按行解析,多几行警告不影响。
    base = ['--ignore-config', '--no-cache-dir', '--no-progress',
            '--socket-timeout', '15', '--retries', '1', '--extractor-retries', '1']
    if not playlist:
        base.append('--no-playlist')
    if not downloads:
        # 不下载的那几条路(元数据、列频道、字幕)不需要任何格式,不许因为「没有可下载的格式」
        # 整条失败(撞上 JS 挑战时就是这个形态);那两句话降级成 warning 后分档照旧看得见。
        # 下音频那一步不带它:那里「没有可用格式」是真失败。
        base.append('--ignore-no-formats-error')
    return run([*prefix, *base, *(login.arguments(spec) if spec else []), *arguments],
               output, deadline, stopped, partial=partial)


def _channel_url(source):
    """频道的视频页。两条 yt-dlp 发现路共用这一份,差别只在 flat 与否。"""
    return str(source['url']).rstrip('/') + '/videos'


def _cap(limit):
    """一次最多列几条。封顶只有这一份口径,两条列表路都过它。"""
    return str(max(1, min(50, int(limit))))


def _collect_listing(arguments, path, spec, deadline, stopped, parse, url, notes, completed=None):
    """列频道共用的「按条目收」适配层,两条列表路都走这一份。

    yt-dlp 非零退出或预算到点时,已经整行印出来的条目照旧收下(见 `PartialOutput`),失败原话
    记进 `notes`。一条合法条目都没有才算真失败,那时命令自己的原话放在最前面(分档用它)。

    `notes` 是出参,不是开关:不传只是没人收,不改变「条目照旧收下」。
    """
    reason, cause = '', None
    try:
        output = ytdlp(arguments, path, deadline, stopped, spec=spec, playlist=True, partial=True)
    except PartialOutput as broken:
        output, reason, cause = broken.path, broken.reason, broken.cause
        if (completed is not None and isinstance(cause, ToolFailure) and
                cause.returncode == 1 and cause.origin == YOUTUBE and completed(output)):
            reason, cause = '', None
    # 这一份原文再分一次档给下面那几抛用。记那一笔罚的正路是 `run` 的完成边界,这儿只是冗余带
    # (`trip` 第一笔说了算,多调一次不会算成两笔)。
    noise = diagnostics(output)
    throttle.witness(noise)
    try:
        entries = parse(output, url)
        # 有几行是本机那道上限丢的:收下的照旧收下,丢掉的如实说一句,不许静默不在名单上。
        try:
            skipped = lost(output.read_text(encoding='utf-8', errors='replace'))
        except OSError as error:
            # 条目已经在手:核对不了不许把它们整批丢掉(落进下面那个 except 就是这个后果)。
            skipped = 0
            if notes is not None:
                notes.append(f'读不回这一轮的输出，没能核对有没有被本机上限丢掉的条目：{error}')
        if skipped and notes is not None:
            notes.append(f'有 {skipped} 条视频的那一行超过了本机的单行上限、没有写盘，这一轮没列出来')
    except Exception as error:
        # 半截输出底下那条真实失败说了算(`PartialOutput.cause`):它带着上游和在完整诊断上算好
        # 的分档,丢掉它本机失败就成了 YouTube 的失败。没有半截输出时按解析那一抛自己的上游算
        # (`diagnosis.dropped` 抛的是本机)。
        source = cause if cause is not None else error
        raise ToolFailure('；'.join(part for part in (reason, str(error)) if part), noise,
                          login.coded(source), getattr(source, 'origin', YOUTUBE)) from None
    finally:
        heed(output)
    if reason and notes is not None:
        notes.append(f'只列到 {len(entries)} 条就中断了：{reason}')
    return entries


def channel_videos(source, settings, deadline, stopped, limit=20, notes=None):
    """用 yt-dlp 列一个频道最近的视频,只走 `--flat-playlist`。

    flat 快,但拿不到播放量、发布时间和简介;和 `detailed_videos` 的差别只有这一个参数。
    生产里的调用方只有登录检查(`login._check`,`limit=1`)。

    列不出东西一律抛:真空频道和列举失败在这条路上分不开,漏报是这个频道从此「今天没有新内容」。
    「列了几条之后失败」不算列不出,那几条照旧收下(契约在 `_collect_listing`)。
    """
    url = _channel_url(source)
    return _collect_listing(['--flat-playlist', '--playlist-end', _cap(limit), '--dump-json', url],
                            config.data_dir() / 'youtube' / 'channels' / f"{int(source['id'])}.jsonl",
                            of(settings)['cookies_browser'], deadline, stopped, _listed, url, notes)


def detailed_videos(source, settings, deadline, stopped, limit=10, notes=None):
    """列一个频道最近的视频,带登录态逐条解析,拿回真实发布时间和播放量。

    和 `channel_videos` 同一个地址、同一把 cookie,只是不带 `--flat-playlist`:每条都真解析一次
    (几秒一条),所以它是退路,要靠 `limit` 封顶。

    - 不要走 `feeds/videos.xml`:yt-dlp 把那个地址当成单个视频页处理,只抠得出最新一条。
    - 拿到的是真实日期,条目上不打 `approximate`,指定日期补抓那一轮也能用。
    - 一条私有视频或预算到点不许连坐:已经整行印出来的照旧收下(契约在 `_collect_listing`)。
    """
    url = _channel_url(source)
    return _collect_listing(['--skip-download', '--dump-json', '--playlist-end', _cap(limit), url],
                            config.data_dir() / 'youtube' / 'channels' / f"detail-{int(source['id'])}.jsonl",
                            of(settings)['cookies_browser'], deadline, stopped, _detailed, url, notes)


def _detailed(output, url):
    """只取真实日期;读不出日期的那条不收,一条都没有就抛。"""
    entries, seen = [], set()
    text = output.read_text(encoding='utf-8', errors='replace')
    for line in text.splitlines():
        if not line.startswith('{'):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        video_id = str(payload.get('id') or '')
        if not VIDEO_ID.fullmatch(video_id) or video_id in seen:
            continue
        stamp = payload.get('timestamp')
        day = str(payload.get('upload_date') or '')
        try:
            if isinstance(stamp, (int, float)):
                published = datetime.fromtimestamp(stamp, timezone.utc)
            elif len(day) == 8 and day.isdigit():
                published = datetime.strptime(day, '%Y%m%d').replace(tzinfo=TZ)
            else:
                published = None
        except (OverflowError, OSError, ValueError):
            published = None
        if published is None:
            continue
        seen.add(video_id)
        views = payload.get('view_count')
        duration = payload.get('duration')
        entries.append({'video_id': video_id, 'title': str(payload.get('title') or video_id),
                        'channel_id': str(payload.get('channel_id') or ''),
                        'published': published.astimezone(TZ).isoformat(),
                        'views': max(0, int(views)) if isinstance(views, (int, float)) else 0,
                        'description': str(payload.get('description') or '')[:4000],
                        'duration': duration if isinstance(duration, (int, float)) else None,
                        'url': 'https://www.youtube.com/watch?v=' + video_id})
    if not entries:
        noise = diagnostics(output)
        dropped(text, noise)
        raise ToolFailure(f'yt-dlp 没有从 {url} 解析出带发布时间的视频', noise,
                          throttle.witness(noise))
    return entries


def _listed(output, url):
    entries = []
    seen = set()
    text = output.read_text(encoding='utf-8', errors='replace')
    for line in text.splitlines():
        # stdout 和 stderr 都重定向到了同一个文件,所以非 JSON 行照常出现,跳过即可。
        if not line.startswith('{'):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        video_id = str(payload.get('id') or '')
        if not VIDEO_ID.fullmatch(video_id) or video_id in seen:
            continue
        seen.add(video_id)
        duration = payload.get('duration')
        entries.append({'video_id': video_id, 'title': str(payload.get('title') or video_id),
                        'channel_id': str(payload.get('channel_id') or ''),
                        'duration': duration if isinstance(duration, (int, float)) else None,
                        'url': 'https://www.youtube.com/watch?v=' + video_id})
    if not entries:
        # 工具的原话要带上:`login.classify` 靠它分档,面板上的「yt-dlp 原文」也是它。
        noise = diagnostics(output)
        dropped(text, noise)
        raise ToolFailure(f'yt-dlp 没有从 {url} 列出任何视频', noise, throttle.witness(noise))
    return entries


def fresh_metadata(path, video_id):
    cached = read_json(path)
    if not isinstance(cached, dict) or cached.get('id') != video_id:
        return None
    lifetime = 900 if tracks(cached, False) or tracks(cached, True) else 120
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return None
    if age > lifetime:
        return None
    return cached


def probe(row, settings, deadline, stopped, force=False):
    """取一条视频的元数据。

    工具这一次报了什么由 `run` 的完成边界交账(`diagnosis.record`);命中缓存时没起过进程,
    也就没有记录,不许拿旧证据冒充这一轮的事实。
    """
    directory = cache_dir(row['video_id'])
    cached = None if force else fresh_metadata(directory / 'metadata.json', row['video_id'])
    if cached:
        return cached
    if not force and config.videos_root().is_dir():
        for previous in sorted(config.videos_root().glob('*' + row['video_id'] + '*')):
            cached = fresh_metadata(previous / 'metadata' / 'youtube_metadata.json', row['video_id'])
            if cached:
                return cached
    output = ytdlp(['--skip-download', '--dump-single-json', row['entry']['url']],
                   directory / 'probe.log', deadline, stopped,
                   spec=of(settings)['cookies_browser'])
    # 分档在这儿算出来给下面那几抛用;「撞上限流没有」已经由 `run` 的完成边界记过了。
    noise = diagnostics(output)
    code = throttle.witness(noise)
    try:
        payload = _single(output)
        if not isinstance(payload, dict) or payload.get('id') != row['video_id']:
            raise ToolFailure('元数据的视频 ID 与候选不一致', noise, code)
        # 凭据不许落盘:yt-dlp 会把匹配上的 cookie 串放进 `info_dict['cookies']`,要先 `scrub`。
        payload = scrub(payload)
        save_json(directory / 'metadata.json', payload)
        return payload
    finally:
        heed(output)


def _single(output):
    """从输出里取那一整行 JSON。按行找,不整份 `json.loads`:stdout 里混着警告行。"""
    text = output.read_text(encoding='utf-8', errors='replace')
    for line in text.splitlines():
        if line.lstrip().startswith('{'):
            try:
                return json.loads(line)
            except ValueError:
                continue
    noise = diagnostics(output)
    # 是本机那道上限丢的,不是 YouTube 没给(三个解析口同一个判据,见 `dropped`)。
    dropped(text, noise, 'yt-dlp 取到了元数据，但那一行超过了本机的单行上限、没有写盘')
    raise ToolFailure('YouTube 元数据无效，未开始下载或转录', noise, throttle.witness(noise))


def tracks(metadata, automatic=False):
    available = metadata.get('automatic_captions' if automatic else 'subtitles') or {}
    if not isinstance(available, dict):
        return []
    original = str(metadata.get('language') or '').split('-')[0]
    keys = [key for key in available if isinstance(key, str) and key != 'live_chat'
            and isinstance(available[key], list) and available[key]]
    if automatic:
        # 判据和写盘前那一剪是同一份(`diagnosis.translated`):剪掉的恰好是这里永远不选的。
        keys = [key for key in keys if any(isinstance(item, dict) and item.get('url') and
            not translated(item) for item in available[key])]
        if original:
            keys = [key for key in keys if key.split('-')[0] == original]
    keys.sort(key=lambda key: (key.split('-')[0] != original if original else not key.endswith('-orig'),
                               not key.startswith('en'), key))
    return keys


def local_transcript(video_id, duration):
    if not config.videos_root().is_dir():
        return None
    for directory in sorted(config.videos_root().glob('*' + video_id + '*')):
        metadata = read_json(directory / 'metadata' / 'youtube_metadata.json')
        path = directory / 'subtitles' / 'source.srt'
        if not isinstance(metadata, dict) or metadata.get('id') != video_id or not path.is_file():
            continue
        try:
            segments = transcripts.validate(transcripts.parse(path.read_text(encoding='utf-8'), '.srt'), duration)
            return {'origin': 'local_cache', 'language': metadata.get('language') or '', 'segments': segments}
        except (ValueError, OSError):
            continue
    return None


def heed(log):
    """这一次的日志用完就删。临时文件的清理只走这一个出口(证据已在 `run` 的完成边界交过账)。

    删不掉是本机的毛病,标 `LOCAL`(`on_disk`),否则 `permission denied` 会被当成读不出 cookie。
    但已经有异常在飞时只闭嘴(`sys.exc_info()`):正在抛的那条才是人要看的原因,不许被
    「删不掉某个日志」顶掉。
    """
    if sys.exc_info()[1] is not None:
        with contextlib.suppress(OSError):
            log.unlink(missing_ok=True)
        return
    with on_disk(f'删不掉 {log.name}'):
        log.unlink(missing_ok=True)


def captions(row, metadata, settings, automatic, deadline, stopped):
    languages = tracks(metadata, automatic)
    if not languages:
        return None
    failures, broken = [], []
    for position, language in enumerate(languages):
        directory = cache_dir(row['video_id']) / (('automatic' if automatic else 'uploaded') + f'-{position}')
        with on_disk('清不出字幕缓存目录'):
            directory.mkdir(exist_ok=True)
            for stale in directory.glob('captions.*'):
                stale.unlink()
        try:
            heed(ytdlp(['--skip-download', '--write-auto-subs' if automatic else '--write-subs',
                        '--sub-langs', language, '--sub-format', 'json3/vtt',
                        '-o', str(directory / 'captions.%(ext)s'), row['entry']['url']],
                       directory / 'download.log', deadline, stopped,
                       spec=of(settings)['cookies_browser']))
            for path in sorted(directory.glob('captions.*')):
                if path.suffix not in ('.json3', '.vtt'):
                    continue
                segments = transcripts.validate(transcripts.parse(path.read_text(encoding='utf-8'), path.suffix),
                                               float(metadata['duration']))
                return {'origin': 'automatic_captions' if automatic else 'uploaded_captions',
                        'language': language.removesuffix('-orig'), 'segments': segments}
            failures.append('工具未生成预期的字幕文件')
        except Interrupted:
            raise
        except throttle.NotAttempted:
            # 被拒绝的那一次不是「这种语言没字幕」:归并进去上层就认不出「压根没发请求」,这条
            # 视频会被记失败、推退避。但前面已经有真发出去的失败时,那条说了算
            # (见 `throttle.NotAttempted`)。
            if not broken:
                raise
            break
        except (ValueError, OSError, RuntimeError, TypeError, AttributeError) as error:
            # 一种语言坏了不许连坐其余几种:收下失败、接着试下一种(人工和自动两类共用这个循环)。
            failures.append(str(error))
            broken.append(error)
    # 分档要跟着合并后那一条走(`login.merge`,按证据强度挑):只留文字的话上层分不出档,
    # 也不知道这一轮该收手了。
    raise login.merge(RuntimeError('；'.join(failures)), broken)


def asr(row, metadata, settings, deadline, stopped):
    directory = cache_dir(row['video_id'])
    output = directory / 'whisper.json'
    if output.is_file():
        try:
            segments = transcripts.validate(transcripts.parse(output.read_text(encoding='utf-8'), '.json'),
                                           float(metadata['duration']))
            return {'origin': 'local_asr', 'language': metadata.get('language') or '', 'segments': segments}
        except (ValueError, OSError, TypeError):
            pass
    # 本轮已经撞上 429 的话这里不许再往下走:下面那句「ASR 已关闭/缺工具」会把限流盖掉。
    # 上面那段本地已有的 whisper.json 照旧可以用,它一个请求都不发。
    throttle.guard()
    status = tools(settings)
    if not status['asr_enabled']:
        raise RuntimeError('没有可用字幕，且本地语音转录已关闭')
    if not all(status[key] for key in ('ffmpeg', 'whisper', 'model')):
        raise RuntimeError('没有可用字幕；本地转录需要 FFmpeg、whisper-cli 和 Whisper 模型')
    original_tracks = tracks(metadata, True)
    language = str(metadata.get('language') or (original_tracks[0] if original_tracks else 'auto'))
    language = language.removesuffix('-orig').split('-')[0]
    model = model_path(settings)
    if '.en.' in model.name and language != 'en':
        raise RuntimeError('当前 Whisper 模型仅支持英文；此视频需要多语言模型，未开始转录')
    audio_files = [path for path in directory.glob('audio.*')
                   if path.suffix in ('.m4a', '.webm', '.opus', '.mp3', '.ogg', '.wav', '.aac', '.flac')]
    if not audio_files:
        # 这一条是真下载,不带 `--ignore-no-formats-error`(`downloads=True`):带上之后 yt-dlp
        # 会退 0 却一个文件都没下下来,真正的原因就丢了。
        heed(ytdlp(['-f', 'bestaudio[abr<=160]/bestaudio', '--max-filesize', '100M',
                    '-o', str(directory / 'audio.%(ext)s'), row['entry']['url']],
                   directory / 'audio-download.log', deadline, stopped,
                   spec=of(settings)['cookies_browser'], downloads=True))
        audio_files = [path for path in directory.glob('audio.*')
                       if path.suffix in ('.m4a', '.webm', '.opus', '.mp3', '.ogg', '.wav', '.aac', '.flac')]
    if not audio_files:
        raise RuntimeError('未取得音频，不能运行本地语音转录')
    wave = directory / 'speech.wav'
    # 这两条不读日志,只看产物;返回的那一份(带 pid 和序号)用完就删(`heed`)。
    heed(run(['ffmpeg', '-nostdin', '-y', '-i', str(audio_files[0]), '-vn', '-ar', '16000',
              '-ac', '1', '-acodec', 'pcm_s16le', str(wave)],
             directory / 'ffmpeg.log', deadline, stopped, origin=LOCAL))
    output = directory / 'whisper'
    heed(run(['whisper-cli', '-m', str(model), '-f', str(wave), '-l', language, '-oj', '-ojf',
              '-of', str(output), '-np', '-t', str(of(settings)['asr_threads'])],
             directory / 'asr.log', deadline, stopped, origin=LOCAL))
    segments = transcripts.validate(transcripts.parse(output.with_suffix('.json').read_text(encoding='utf-8'), '.json'),
                                   float(metadata['duration']))
    return {'origin': 'local_asr', 'language': language, 'segments': segments}


def obtain(row, metadata, settings, deadline, stopped):
    directory = cache_dir(row['video_id'])
    payload = read_json(directory / 'transcript.json')
    if (isinstance(payload, dict) and payload.get('video_id') == row['video_id'] and
            payload.get('origin') in ('local_cache', 'uploaded_captions', 'automatic_captions', 'local_asr') and
            isinstance(payload.get('language'), str)):
        try:
            transcripts.validate(payload['segments'], float(metadata['duration']))
            return payload
        except (KeyError, ValueError, TypeError):
            pass
    payload = local_transcript(row['video_id'], float(metadata['duration']))
    errors, broken = [], []
    for automatic in (False, True):
        if payload:
            break
        try:
            payload = captions(row, metadata, settings, automatic, deadline, stopped)
        except Interrupted:
            raise
        except throttle.NotAttempted:
            # 口径同 `captions` 里那一道:没发请求不许变成「这条视频失败了」;前面已有真实失败时
            # 那条说了算。
            if not broken:
                raise
            break
        except (ValueError, OSError, RuntimeError, TypeError, AttributeError) as error:
            errors.append(str(error)[:300])
            broken.append(error)
    if errors or not payload:
        heed(directory / 'metadata.json')
    if not payload:
        try:
            payload = asr(row, metadata, settings, deadline, stopped)
        except Interrupted:
            raise
        except throttle.NotAttempted:
            # 本机转录这一步也被拒了:字幕那几次真发出去并失败的话,按它们交账(`login.merge`)。
            if not broken:
                raise
            raise login.merge(RuntimeError('；'.join(errors)), broken) from None
        except (ValueError, OSError, RuntimeError, TypeError, AttributeError) as error:
            # 后面这一步失败只许往后追加原因,不许把前面那几条(连同分档和完整诊断)抹掉。
            # 这一档罩住本机转录的所有普通失败,不是只有「关着」那一种。
            errors.append(str(error)[:300])
            broken.append(error)
            raise login.merge(RuntimeError('；'.join(errors)), broken) from None
    payload.update(video_id=row['video_id'], caption_warnings=errors)
    save_json(directory / 'transcript.json', payload)
    for path in [directory / 'speech.wav', *directory.glob('audio.*')]:
        if path.is_file():
            heed(path)
    return payload
