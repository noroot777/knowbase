# -*- coding: utf-8 -*-
"""yt-dlp 的解析、版本与更新:「我的订阅 → YouTube」那颗更新按钮的后端。

硬约束见 `docs/decisions/youtube-intake.md` 第一节。

- 解析顺序是「自备优先、PATH 兜底」:自备那份装在 `<数据目录>/tools/ytdlp` 的 venv 里,
  用户点过更新之后就该用上新版。
- 只往数据目录装,不动用户的系统包管理器(不走 `yt-dlp -U`,也不替用户跑 brew)。
- 版本旧不是故障:旧版本不是「抓不到」的充分原因,这里只报版本,不把它当错误。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# 裁字数的口径只有一份(两头都留,见那个函数的说明)。`diagnosis` 只认 stdlib,没有环。
from kb.youtube.diagnosis import excerpt

PACKAGE = 'yt-dlp'
#: 和 yt-dlp 一起装的 JS 挑战解题脚本:pip 装的 yt-dlp 不带它,解不开挑战就只剩预览图格式。
#: 不走 `--remote-components`(抓取时从网上现拉、没有版本锚的代码不进采集路径)。
SOLVER = 'yt-dlp-ejs'
_PYPI = 'https://pypi.org/pypi/yt-dlp/json'
# 同时点两次更新会让两个 pip 装同一个 venv。单进程内一把锁就够(管道也跑在这个进程里)。
_INSTALL = threading.Lock()
#: 指针文件:内容是 `envs/` 下那一份环境的目录名。更新不动正在用的那份,新建一份、
#: 自检过了再原子改这个文件(见 `_install_now`)。
_POINTER = 'current.txt'
#: 发布之后留几份旧环境:留一份给「发布那一刻正好有一轮采集已经解析过旧路径」兜底。
_KEEP = 2


def home() -> Path:
    from kb import config
    return config.data_dir() / 'tools' / 'ytdlp'


def _entry(env: Path) -> Path:
    directory = 'Scripts' if os.name == 'nt' else 'bin'
    return env / directory / ('yt-dlp.exe' if os.name == 'nt' else 'yt-dlp')


def _pointed() -> Path | None:
    """指针指到的那份环境;读不出、指到了别处、或那份已经不完整时返回 None。

    指针是文件而不是符号链接:`os.replace` 对文件在两个平台上都原子,Windows 建符号链接要特权。
    """
    try:
        name = (home() / _POINTER).read_text(encoding='utf-8').strip()
    except OSError:
        return None
    if not name or name.startswith('.') or '/' in name or '\\' in name or os.sep in name:
        return None
    target = home() / 'envs' / name
    return target if _entry(target).is_file() else None


def binary() -> Path:
    """自备那份 yt-dlp 的入口文件:指针指到哪份就用哪份。

    指针不在就退回旧布局(venv 直接装在 `home()`);旧布局那份不删,它是指针丢了之后的兜底。
    """
    pointed = _pointed()
    return _entry(pointed) if pointed else _entry(home())


def command() -> list[str]:
    """跑 yt-dlp 的命令前缀。自备那份优先,没有就用 PATH 里的。"""
    bundled = binary()
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return [str(bundled)]
    found = shutil.which('yt-dlp')
    return [found] if found else []


def origin() -> str:
    bundled = binary()
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return 'bundled'
    return 'path' if shutil.which('yt-dlp') else ''


def _run(arguments: list[str], timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout,
                              encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return 127, f'找不到命令 {arguments[0]}'
    except subprocess.TimeoutExpired:
        return 124, '命令超时'
    return done.returncode, ((done.stdout or '') + (done.stderr or '')).strip()


def _version_of(prefix: list[str]) -> str:
    """问指定那一份 yt-dlp 的版本号,读不出来返回空串。

    自检要问刚装好那一份,不是 `command()` 解析出来的(发布之前它还指着旧环境)。
    """
    if not prefix:
        return ''
    code, text = _run([*prefix, '--version'], 30)
    if code:
        return ''
    # `--version` 只印一行版本号;nightly 之类带后缀的照原样返回。
    return text.splitlines()[0].strip() if text else ''


def installed_version() -> str:
    return _version_of(command())


#: `yt-dlp -v` 抬头里那两行。问的是 yt-dlp 自己认不认,不去猜它的 site-packages
#: (自备那份和 PATH 那份住在不同环境里)。
_SOLVER_LINE = 'Optional libraries:'
_RUNTIME_LINE = 'JS runtimes:'


def challenge() -> dict:
    """解 JS 挑战的两样东西在不在:解题脚本(`yt-dlp-ejs`)和 JS 运行时(`login.RUNTIME`)。

    两样缺一样都解不开,而让用户做的事不同,所以分开报。读的是 `yt-dlp -v` 的调试抬头。
    `JS runtimes:` 那一行印的是「启用且找得到」的,不是机器上装了的(默认只启用 deno)。

    每一项三态,判据是「那一行抬头印出来了没有」:`UNASKED` = 没问到;`''` = 问到了、确实
    没有;非空 = 就是这个版本。`challenge_error` 是探测本身的失败原话。不许按退出码判成败:
    不带 URL 的正常探测本身就退 2。
    """
    found = {'script': UNASKED, 'runtime': UNASKED, 'challenge_error': ''}
    prefix = command()
    if not prefix:
        found['challenge_error'] = '没有找到 yt-dlp'
        return found
    _, text = _run([*prefix, '-v', '--ignore-config'], 60)
    for line in text.splitlines():
        body = line.split(']', 1)[-1].strip()
        if _SOLVER_LINE in body:
            libraries = body.split(_SOLVER_LINE, 1)[1]
            found['script'] = next((item.strip() for item in libraries.split(',')
                                    if 'yt_dlp_ejs' in item or 'yt-dlp-ejs' in item), '')
        elif _RUNTIME_LINE in body:
            # 一个都没有时 yt-dlp 印的是 `JS runtimes: none`。
            runtimes = body.split(_RUNTIME_LINE, 1)[1].strip()
            found['runtime'] = '' if runtimes.lower() in ('', 'none') else runtimes
    if found['script'] is UNASKED or found['runtime'] is UNASKED:
        # 抬头没印出来 = 这一项没问到,不是「问到了,确实没有」。探测的原文交出去。
        found['challenge_error'] = excerpt(text, 200) or 'yt-dlp 没有印出能力抬头'
    return found


def latest_version(deadline: float | None = None) -> str:
    """问 PyPI 最新版。走项目自己那套请求(含公网校验),不另开一条出口。"""
    from kb.feeds.fetching import request
    response = request(_PYPI, deadline=deadline or (time.monotonic() + 20))
    payload = json.loads(response.body.decode('utf-8', errors='replace'))
    version = str((payload.get('info') or {}).get('version') or '').strip()
    if not version:
        raise RuntimeError('PyPI 没有返回 yt-dlp 的版本号')
    return version


def _parts(version: str) -> tuple:
    return tuple(int(piece) if piece.isdigit() else -1
                 for piece in version.replace('stable@', '').split('.'))


def outdated(installed: str, latest: str) -> bool:
    """只在两边都解析成纯数字版本时才敢说「旧」—— 解析不了一律不报,免得拿 nightly 当旧版。"""
    if not installed or not latest:
        return False
    left, right = _parts(installed), _parts(latest)
    if -1 in left or -1 in right:
        return False
    return left < right


#: 「这一项还没问过」。和「问过了,确实没有」(空串)必须分得开:面板据此决定报不报缺失。
UNASKED = None


def local() -> dict:
    """便宜的那一半:只问本地装的是哪一版、从哪儿来。面板每次刷新都读它,所以不碰网络、
    不起子进程(查上游版本和解题能力见 `status`)。

    键要齐:解题能力那几项显式答 `UNASKED`,不许省掉键;`challenge_error` 空着(没问过,
    不是没问成)。
    """
    return {'installed': installed_version(), 'origin': origin(),
            'script': UNASKED, 'runtime': UNASKED, 'challenge_error': ''}


def upgrade(timeout: float = 600) -> dict:
    """把自备那份装成最新版。返回装完之后的实际版本。

    先建 venv 再装(venv 在两个平台上都有确定的 `bin/`、`Scripts/`)。整个过程不碰正在用的
    那一份:新环境建在它自己的最终位置(不许建完再改名,venv 脚本的 shebang 是绝对路径)、
    跑一次 `--version` 自检、过了才原子改指针;任何一步没过就丢掉新的。原地升级会留一段
    「环境缺文件」的窗口,而采集随时会起 yt-dlp。
    """
    if not _INSTALL.acquire(blocking=False):
        raise RuntimeError('已经有一次 yt-dlp 更新正在进行，等它结束再试')
    try:
        return _install(timeout)
    finally:
        _INSTALL.release()


def _install(timeout: float) -> dict:
    try:
        return _install_now(timeout)
    except OSError as error:
        # 文件系统那一类失败要带上原因并转成 RuntimeError:`intake_api` 只把
        # ValueError/RuntimeError 翻成 JSON,`OSError` 漏出去是纯文本 500。
        raise RuntimeError(f'写不了 yt-dlp 的安装目录（{home()}）：{error}') from None


def _install_now(timeout: float) -> dict:
    created = not binary().is_file()
    envs = home() / 'envs'
    envs.mkdir(parents=True, exist_ok=True)
    # 名字带上时间和 pid:同名撞车会把别人正在装的那份当成自己的。
    target = envs / f'{time.strftime("%Y%m%d-%H%M%S", time.localtime())}-{os.getpid()}'
    try:
        code, text = _run([sys.executable, '-m', 'venv', str(target)], timeout=180)
        if code:
            raise RuntimeError(f'创建 yt-dlp 运行环境失败：{text[-400:]}')
        python = target / ('Scripts' if os.name == 'nt' else 'bin') / ('python.exe' if os.name == 'nt' else 'python')
        if not python.is_file():
            raise RuntimeError('yt-dlp 运行环境不完整，缺少 python 可执行文件')
        code, text = _run([str(python), '-m', 'pip', 'install', '--disable-pip-version-check',
                           PACKAGE, SOLVER], timeout=timeout)
        if code:
            # 解题脚本装不上不许连 yt-dlp 一起不装:它只影响「下音频」那一步。退一步只装
            # yt-dlp,缺了什么由 `status()` 如实报。
            code, text = _run([str(python), '-m', 'pip', 'install', '--disable-pip-version-check',
                               PACKAGE], timeout=timeout)
            if code:
                raise RuntimeError(f'安装 yt-dlp 失败：{text[-400:]}')
        if not _version_of([str(_entry(target))]):
            raise RuntimeError('装完之后这一份 yt-dlp 跑不出版本号，已经丢掉它；'
                               '原来那份没有动过，仍然可用')
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    _publish(target.name)
    _prune(target.name)
    # 键集合必须跟 `status()` 一样:面板上那一行是同一个函数渲染的,它认的是 `installed`。
    return {**status(), 'created': created}


def _publish(name: str) -> None:
    """把指针原子地指到 `name`。这是「新版生效」的唯一时刻。"""
    pointer = home() / _POINTER
    scratch = pointer.with_name(f'{pointer.name}.{os.getpid()}.tmp')
    scratch.write_text(name, encoding='utf-8')
    os.replace(scratch, pointer)


def _prune(current: str) -> None:
    """清掉过旧的环境。清不掉不是失败:新版已经发布了,这里只是回收磁盘
    (Windows 上删正在跑的那份会失败)。
    """
    try:
        names = sorted(item.name for item in (home() / 'envs').iterdir() if item.is_dir())
    except OSError:
        return
    keep = set(names[-_KEEP:]) | {current}
    for name in names:
        if name not in keep:
            shutil.rmtree(home() / 'envs' / name, ignore_errors=True)


def status(deadline: float | None = None) -> dict:
    """给面板用的一份状态。查不到上游版本不是故障,只是少报一行。"""
    installed = installed_version()
    result = {'installed': installed, 'origin': origin(), 'latest': '',
              'outdated': False, 'latest_error': '', **challenge()}
    if not installed:
        return result
    try:
        result['latest'] = latest_version(deadline)
    except Exception as error:
        result['latest_error'] = str(error)[:200]
        return result
    result['outdated'] = outdated(installed, result['latest'])
    return result
