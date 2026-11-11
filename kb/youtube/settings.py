import os
import shutil
from pathlib import Path


DEFAULTS = {'max_video_minutes': 45,
            'window_days': 7, 'rank_limit': 10,
            'run_seconds': 900, 'asr_enabled': True, 'asr_threads': 2,
            'whisper_model': '', 'ai_only': True, 'cookies_browser': 'chrome'}
RANGES = {'max_video_minutes': (1, 180),
          'window_days': (1, 30), 'rank_limit': (1, 50),
          'run_seconds': (60, 3600), 'asr_threads': (1, 8)}
#: 已停用的两道预算(每轮条数、累计时长):一轮做多少只由 `rank_limit` 和 `run_seconds` 决定。
#: 键照旧要认:存量设置里有,`validate` 对不认识的键整个抛,而它同时管读(`of`)。认了就丢。
RETIRED = ('max_videos', 'max_minutes')
#: 合成一张榜之前的两个上限。仍然要认,一个都不许删(理由同 `RETIRED`)。换算取两者里宽的
#: 那一个:老口径是「名次 A 以内或名次 B 以内」,取大的才不缩小原来的准入面。
LEGACY_LIMITS = ('heat_limit', 'value_limit')


def fold_legacy(values):
    """把旧的两个榜上限折成一个 `rank_limit`。显式给了新键就以新键为准。"""
    # 越界的旧值夹进范围、不丢掉:丢掉会悄悄换成默认值,抛错会让存量设置读不出来。
    low, high = RANGES['rank_limit']
    legacy = [min(high, max(low, values[key])) for key in LEGACY_LIMITS
              if type(values.get(key)) is int]
    values = {key: item for key, item in values.items() if key not in LEGACY_LIMITS}
    if legacy and 'rank_limit' not in values:
        values['rank_limit'] = max(legacy)
    return values


def validate(values):
    if not isinstance(values, dict) or set(values) - DEFAULTS.keys() - set(LEGACY_LIMITS) - set(RETIRED):
        raise ValueError('YouTube 设置字段不正确')
    values = {key: item for key, item in values.items() if key not in RETIRED}
    merged = {**DEFAULTS, **fold_legacy(values)}
    for key, (low, high) in RANGES.items():
        if type(merged[key]) is not int or not low <= merged[key] <= high:
            raise ValueError(f'{key} 必须是 {low}–{high} 之间的整数')
    for key in ('asr_enabled', 'ai_only'):
        if type(merged[key]) is not bool:
            raise ValueError(f'{key} 必须是开关值')
    if not isinstance(merged['whisper_model'], str) or len(merged['whisper_model']) > 2048:
        raise ValueError('Whisper 模型路径不正确')
    merged['whisper_model'] = merged['whisper_model'].strip()
    # 浏览器规格串的校验口径只有 `login.validate` 一份(它同时管面板保存和拼命令),这里不另判。
    from kb.youtube.login import validate as validate_browser
    merged['cookies_browser'] = validate_browser(merged['cookies_browser'])
    return merged


def video_minutes(settings, *policies):
    """单条时长上限(分钟)。频道自己设了 `max_video_minutes` 就用频道的,没设跟全局。

    一条视频挂在几个频道下时取各归属里最宽的那个 —— 有一个归属放行,它就该做。
    """
    default = settings['max_video_minutes']
    return max((policy.get('max_video_minutes') or default for policy in policies), default=default)


def of(settings):
    return validate(settings.get('youtube') or {})


def model_path(settings):
    configured = of(settings)['whisper_model'] or os.environ.get('KB_WHISPER_MODEL', '')
    if configured:
        return Path(configured).expanduser()
    from kb import config
    return config.videos_root().parent / 'models' / 'whisper-cpp' / 'ggml-base.en.bin'


def tools(settings):
    """面板上那行工具状态。yt-dlp 按 `toolchain` 的解析顺序问(自备优先),不能只看 PATH。"""
    from kb.youtube import toolchain
    model = model_path(settings)
    return {'yt_dlp': bool(toolchain.command()), 'ffmpeg': bool(shutil.which('ffmpeg')),
            'whisper': bool(shutil.which('whisper-cli')), 'model': model.is_file(),
            'model_path': str(model), 'asr_enabled': of(settings)['asr_enabled']}
