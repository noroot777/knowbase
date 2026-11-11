# -*- coding: utf-8 -*-
"""入选视频拿到真实元数据之后的准入判断。

硬约束见 `docs/decisions/youtube-intake.md` 第一节。

估算日期的条目在这里换成事实日期(`calibrate()`),随后调用方拿同一个 `ranking.rejection` 重判
资格:窗口、指定日期范围、历史下界、未来时间和 AI 判据全在那一份里,这里不另写一份窗口判断。
"""

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from kb.youtube.channels import config
from kb.youtube.settings import video_minutes

TZ = ZoneInfo('Asia/Shanghai')

TEMPORARY = {'duration', 'upcoming', 'live', 'legacy', 'window'}


@dataclass(frozen=True)
class Decision:
    code: str
    state: str
    reason: str
    retry_seconds: int = 0


def moment(metadata):
    """从元数据里取真实发布时间。取不到返回 None,不拿「现在」冒充它。"""
    for key in ('timestamp', 'release_timestamp'):
        value = metadata.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            try:
                return datetime.fromtimestamp(value, timezone.utc)
            except (OverflowError, OSError, ValueError):
                continue
    text = str(metadata.get('upload_date') or '').strip()
    if re.fullmatch(r'\d{8}', text):
        try:
            return datetime.strptime(text, '%Y%m%d').replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


#: 读不出事实时间时的处置:不放行也不永久排除。留在原处只是下一轮再探一次,
#: 放行则是一个估出来的日子被当成发布日期永久落库。
UNDATED = Decision('window', 'deferred', '元数据里没有可靠的发布时间，稍后重新确认', 300)


def calibrate(row, metadata):
    """把 entry 里未知的那几项换成元数据里的事实值;读不出事实时间返回 `None`。

    估算日期不许留到成品里:真实发布时间一到手它就必须让位。播放量和简介同理(flat 列表给的
    `views=0` 和空简介是「不知道」);简介尤其要补回来,`ranking.rejection` 的 AI 判据读的是
    标题加简介。已经有的那几项不动:事实不许被另一份事实来回换。
    """
    original = row['entry']
    published = moment(metadata)
    if published is None:
        return None
    entry = {key: value for key, value in original.items() if key != 'approximate'}
    entry['published'] = published.astimezone(TZ).isoformat()
    count = metadata.get('view_count')
    if not original.get('views') and isinstance(count, (int, float)) and not isinstance(count, bool) and count >= 0:
        entry['views'] = int(count)
    described = str(metadata.get('description') or '').strip()
    if described and not str(original.get('description') or '').strip():
        entry['description'] = described
    return entry


def gate(metadata, settings, row=None):
    if metadata.get('live_status') == 'is_upcoming':
        return Decision('upcoming', 'deferred', '视频尚未发布或首映未结束，稍后重新确认', 120)
    if metadata.get('live_status') == 'is_live' or metadata.get('is_live'):
        return Decision('live', 'deferred', '直播尚未结束，稍后重新确认发布状态', 900)
    duration = metadata.get('duration')
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        return Decision('duration', 'deferred', '没有可靠时长，不开始下载或转录；稍后重新确认', 120)
    if metadata.get('live_status') in ('was_live', 'post_live') or metadata.get('was_live'):
        return Decision('replay', 'excluded', '直播回放不进入自动处理')
    media_type = str(metadata.get('media_type', '')).strip().lower()
    if '/shorts/' in str(metadata.get('webpage_url', '')) or media_type in ('short', 'shorts'):
        return Decision('shorts', 'excluded', 'Shorts 不进入自动处理')
    # 上限取这条视频合格归属里最宽的那个(频道可以单独设,见 `settings.video_minutes`)。
    owners = (row or {}).get('owners', ())
    eligible = (row or {}).get('eligible_sources')
    policies = [config(owner) for owner in owners if eligible is None or owner['source_id'] in eligible]
    if duration > video_minutes(settings, *policies) * 60:
        return Decision('duration_budget', 'deferred', '超过单条视频时长预算')
    # 估算日期那一档的日期资格不在这里判:调用方先 `calibrate()` 换成事实日期,
    # 再过一次 `ranking.rejection`(窗口、指定范围、历史下界、未来时间都在那一份里)。
    return None
