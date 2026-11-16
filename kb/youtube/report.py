# -*- coding: utf-8 -*-
"""YouTube 一轮同步交给面板的那段话:第一行是结论,下面一件事一行,最后一行是统计。

面板按行排(`pipe_view.js` 的 `pipeDetailInto`):只有第一行带这一步的状态色,其余几行是
常规正文,折叠起来只露第一行。所以第一行只说结论;告警、待办、耗时各占自己那一行,不许
拿分号串成一段(那样「入库 7 条」和「1 个频道没抓成」会淹在几百字的红字里)。
"""


def say(summary, text):
    """往这一轮的告警与待办(`summary['message']`)里添一件事,一件一行。"""
    if text:
        summary['message'] = '\n'.join(filter(None, [summary.get('message', ''), text]))


def channels(sources, ids):
    """一句话里点哪几个频道:三个以内点名,多了只说个数。"""
    names = [source['name'] for source in sources if str(source['id']) in ids]
    if not names or len(names) != len(ids) or len(names) > 3:
        return f'{len(ids)} 个频道'
    return '、'.join(names) + ' '


def budget_spent(stopped, seconds):
    """视频处理为什么停在半路。两种原因下一步不同:手动停的不用管,预算用满的可以去调。"""
    if stopped:
        return '已手动停止，没处理完的视频下一轮接着处理'
    return f'视频处理用满了本轮 {span(seconds)}，没轮到的下一轮接着处理'


def span(seconds):
    seconds = round(float(seconds))
    if seconds < 60:
        return f'{seconds} 秒'
    minutes, rest = divmod(seconds, 60)
    return f'{minutes} 分 {rest} 秒' if rest else f'{minutes} 分钟'


def headline(summary, total):
    """第一行:几个频道没抓成、查了几个频道、收进来几条。没抓成的排最前:折叠起来这一行只露
    开头那一截。处理数和入库数一样时只说一个。"""
    parts = [f"{len(summary['errors'])} 个频道没抓成"] if summary['errors'] else []
    parts.append(f"检查 {summary['checked']}/{total} 个频道")
    if summary['processed'] != summary['added']:
        parts.append(f"处理 {summary['processed']} 条")
    parts.append(f"入库 {summary['added']} 条")
    return '，'.join(parts)


def statistics(summary):
    """最后一行:三段耗时和元数据计数(口径见 `docs/decisions/youtube-intake.md`「告警、统计、
    耗时各放各的」)。不进 `summary['message']`,也就不进频道的 `last_notice`。"""
    timing, metadata = summary['timings'], summary['metadata']
    return (f"耗时：列表发现 {span(timing['discovery_seconds'])}，"
            f"元数据更新 {span(timing['metadata_seconds'])}"
            f"（复用缓存 {metadata['reused']} 条，新查 {metadata['refreshed']} 条，"
            f"待更新 {metadata['pending']} 条，失败 {metadata['failed']} 条），"
            f"视频处理 {span(timing['processing_seconds'])}")


def progress(summary, total):
    return '\n'.join(filter(None, [headline(summary, total), summary['message'], statistics(summary)]))
