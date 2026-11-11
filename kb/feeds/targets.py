# -*- coding: utf-8 -*-
"""一次同步的范围目标是什么身份:按编号点名,还是按名字点名。

无类型的字符串空间里,同一个 `"63"` 既可能是某条订阅的 id、也可能是另一条订阅的名字,两条
会被一起抓走。所以新请求里的每个目标都得带类型(`id_target()` / `name_target()`),`in_scope`
据此只按那一种比;无类型的写法只留给存量(历史轮次、日账名单里的裸字符串、老页面发来的名单)。

这里不认识订阅库,只认一个 `{'id', 'name'}` 的字典(不会和 registry 成环);`registry` 把
这些名字原地再导出。硬约束见 `docs/decisions/sync-entry.md` 第一节。
"""
from __future__ import annotations


#: 「这个目标点的是**编号**」的写法。产出方一律走 `id_target()`,不许自己拼。
ID_PREFIX = 'id:'
#: 「这个目标点的是**名字**」的写法。产出方一律走 `name_target()`。
NAME_PREFIX = 'name:'


def id_target(source_id) -> str:
    """把订阅 id 写成**明确的编号目标**(产出方一律走这儿,不许自己拼前缀)。"""
    return f'{ID_PREFIX}{source_id}'


def name_target(name) -> str:
    """把订阅名写成**明确的名称目标**(同上)。

    名字本身就长得像另一种写法时照样成立:真有订阅叫 `id:63`,写出来是
    `name:id:63` —— 解析只摘掉最外面那一层,剩下的整串才是要比的名字。
    """
    return f'{NAME_PREFIX}{name}'


def target_source_id(target) -> str:
    """这个目标点的是编号吗;不是就返回空串。"""
    text = str(target)
    return text[len(ID_PREFIX):] if text.startswith(ID_PREFIX) else ''


def target_source_name(target) -> str:
    """这个目标点的是名字吗;不是就返回空串。"""
    text = str(target)
    return text[len(NAME_PREFIX):] if text.startswith(NAME_PREFIX) else ''


def bare_target(target) -> str:
    """把目标写回无类型的形态:`id:63` → `63`、`name:博客甲` → `博客甲`。

    账本那一侧是无类型字符串空间(`still_failing` 按 `str(source['id'])` 比),带前缀存进去
    等于换了个键,同一条订阅会留下两格互相矛盾的账。凡是可能变成账本键的值都过这儿
    (`FeedCollector.stable_targets` 是那道边界)。
    """
    text = str(target)
    for prefix in (ID_PREFIX, NAME_PREFIX):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def in_scope(source: dict, targets) -> bool:
    """这条订阅在不在这一次的范围里。空范围 = 全都在。

    范围匹配只有这一份口径,`sync.collect` 和 `FeedCollector.status(targets=...)` 都过它。
    它是「选源方向」的口径(宽一点只是多抓一条);**成功回执不许过这儿** —— 记账方向宽一点
    是拿一次没发生的成功清掉另一条订阅的真失败(见 `pipeline_results.cover`)。

    三种写法,带类型的只按那一种比(那是用户的精确选择):
    - `id:11` —— 明确点名编号(`id_target()`)。真有订阅叫 `id:11` 也不认,要点名它得用
      `name:id:11`。
    - `name:某博客` —— 明确点名名字(`name_target()`);同名的几条都算。
    - `"11"` —— 老形态,id 和 name 两种都认。只留给存量(历史轮次、日账名单、老页面);
      新请求的类型在入口就打上(`kb.collectors.TargetTyping`)。

    判「是哪一种写法」用前缀本身,不用 `target_source_id()` 的真值:载荷为空串时真值会把
    「带了类型」说成「没带」,悄悄落回老形态去比名字。
    """
    if not targets:
        return True
    sid, name = str(source['id']), source['name']
    for target in targets:
        text = str(target)
        if text.startswith(ID_PREFIX):
            if text[len(ID_PREFIX):] == sid:
                return True
        elif text.startswith(NAME_PREFIX):
            if text[len(NAME_PREFIX):] == name:
                return True
        elif sid == text or name == text:
            return True
    return False
