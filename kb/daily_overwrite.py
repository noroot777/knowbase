# -*- coding: utf-8 -*-
"""出报要盖掉一份已经有的日报之前,核对用户批准的是不是那一份。

硬约束在 `docs/decisions/daily.md` 第一节 —— 改这块之前先读那一份。

盖掉一份日报不可恢复(`daily._write` 是整份替换),而点击那一刻的浏览器日期不是写文件
时的目标身份:先同步一轮的那条路,目标日期是同步跑完之后才由服务当前时刻定的(不许
在开跑前钉死 `until`,见 `daily.next_window`);期间别人也可能写过一版。所以判据落在
真正要写的那一天上,就在写之前核对。授权带两样:

- `day`:用户看着哪一天那份日报点下「重新生成」的;
- `version`:他看到的是哪一版,三档 ——
  `'<内容身份>'` = 核实过就是这一份;
  `'*'` = 界面明确告诉过他查不到有没有/是哪一版,他批的是「不管哪一版都盖」;
  `''` = 压根没问过他(界面判定那一天没有日报),只有「真的没有」才放行。

版本是整份文件的内容身份(`file_version`),不是 frontmatter 里那行「生成于」:那行只
精确到分钟、不随正文变化,只管显示。

`approval=None` 是没有人可问那一档(定时轮、命令行):照旧放行。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

# 文件在、版本读不出来。不许当成「这一天没有日报」—— 那正好放行一次覆盖。
UNKNOWN = '?'
# 「那一天不管哪一版都盖」:界面明确问过、而且说清了查不到有没有。
ANY = '*'


class OverwriteRefused(Exception):
    """要写的那一天不是用户批准的那一天(或者那一份已经换了版本)。

    不是临时故障:重试多少次都是同一个结果,得让用户按着真正的目标再确认一次。
    """


@dataclass(frozen=True)
class Approval:
    """用户在界面上批准覆盖的是哪一天、哪一版(含义见模块头)。"""

    day: str
    version: str = ''


def file_version(path: Path) -> str:
    """这份文件的内容身份(字节的 sha256 前 16 位)。`''` = 算不出来。

    口径只有这一份:清单里交给界面那一格(`daily._entry` 的 `version`)、确认请求带下来
    的那一版、落盘之前核对的这一下,都过它。读的是字节,不是 `read_text`(后者会统一
    换行符,CRLF 文件在两处算出两个身份)。空串是「没有」还是「核对不了」由调用方定
    (见 `report_version`)。
    """
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except Exception:                              # noqa: BLE001 - 见 docstring
        return ''


def report_version(day: str) -> str | None:
    """这一天那份日报现在是哪一版。`None` = 这一天还没有日报。

    判「不存在」只认 `FileNotFoundError`,别的读不出来一律回 `UNKNOWN`(「看不见」
    不等于「没有」,两者在这里导出的结论正好相反)。
    """
    path = _report_path(day)
    if not path.exists():
        # `exists()` 对别的 OSError 也回 False,所以再读一次自己分档。
        try:
            path.read_bytes()
        except FileNotFoundError:
            return None
        except Exception:                          # noqa: BLE001 - 见上
            return UNKNOWN
    return file_version(path) or UNKNOWN


def _report_path(day: str) -> Path:
    from kb.daily import report_dir                 # 延迟:它反过来 import 本模块
    return report_dir() / f'{day}.md'


def _shown(day: str) -> str:
    """盘上那份日报给人看的那一行(「生成于 …」)。只进文案,不当身份。读不出来照实说。"""
    from kb.scanner import parse_frontmatter
    try:
        meta, _ = parse_frontmatter(_report_path(day).read_text(encoding='utf-8'))
        at = str(meta.get('generated') or '')
    except Exception:                              # noqa: BLE001 - 见 docstring
        at = ''
    return f'生成于 {at}' if at else '生成时间读不出来'


def _never_asked(day: str) -> str:
    """「这一天已经有一份,而压根没问过他要不要盖」这句话,只有一份。

    两条路都落到这一档:批准里版本是空的(界面判定那一天没有日报)、请求里压根没带批准。
    """
    return (f'{day} 已经有一份日报({_shown(day)}),而这一次出报压根没问过要不要'
            '覆盖它 —— 这一次没有动它。请再点一次「生成日报」,确认之后它才会被覆盖')


def check_overwrite(day: str, approval: Approval | None) -> None:
    """要盖掉 `day` 那份日报之前核对一次。对不上就抛 `OverwriteRefused`。

    口径只有这一份,两处调用:出报前早一道(省掉那次模型钱)、落盘那一段里真正的那一道。
    早的那一道不是互斥。
    """
    current = report_version(day)
    if current is None or approval is None:
        return
    if not approval.day:
        # 请求里压根没带批准(老脚本、直打接口):和「界面判定那一天没有日报」同一档,
        # 说同一句话 —— 他哪一天都没确认过。
        raise OverwriteRefused(_never_asked(day))
    if approval.day != day:
        raise OverwriteRefused(
            f'这一轮要写的是 {day} 那份日报,而你确认覆盖的是 {approval.day or "另一天"}'
            f'的那一份 —— {day} 已经有一份日报了,这一次没有动它。'
            '请按 {day} 再确认一次'.replace('{day}', day))
    if approval.version == ANY:
        return
    if current == UNKNOWN:
        # 「核对不了」不许当成「核对过了」:两边都是 UNKNOWN 时一比会恰好相等。
        # 界面下一次会落到 `ANY` 那一档,所以这里拒了不会把人卡死。
        raise OverwriteRefused(
            f'现在读不出 {day} 那份日报是哪一版,核对不了它还是不是你确认的那一份'
            ' —— 这一次没有动它。请再确认一次')
    if approval.version and approval.version == current:
        return
    if not approval.version:
        raise OverwriteRefused(_never_asked(day))
    raise OverwriteRefused(
        f'{day} 那份日报期间已经换了一版(现在盘上那一份{_shown(day)})'
        '—— 这一次没有动它。请再确认一次')
