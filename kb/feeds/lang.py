# -*- coding: utf-8 -*-
"""「这段文字要不要翻译」的判定。只看字符构成,不调模型。

它不碰数据库,也不认识订阅;公开名字从 `registry` 再导出(`reg.text_language`)。
判外文的口径只有这一份,翻译那一侧的约束见 `docs/decisions/translate.md`。
"""
from __future__ import annotations


# 非中文判定:中日韩字符占比低于这个数就当成"外文,要翻译"。纯英文条目是 0,
# 正常中文条目远高于它;夹杂大段代码/英文引文的中文条目也在它之上。
_CJK_SHARE = 0.12
# 夹着汉字的短文本:占比算不准(一个汉字 + 几个字母就能压到阈值以下),
# 这种一律不翻,留原样。
_SHORT_MIXED = 12


def text_language(*parts: str) -> str:
    """'zh' = 不用翻译;'en' = 外文(泛指非中文),要走翻译。

    标题和正文合起来判一次:短标题单看常常判不准。

    一个汉字都没有、又有字母,一律判外文,**不设长度下限**:加下限会把「Hello」这类短英文
    动态确定性地标成中文、永远进不了翻译队列。产品名保留原文靠的是翻译 prompt 的规则。

    真正判不准的只有「有汉字但太短」那一档,留原样;一个字母都没有的没有可译的东西。
    """
    text = ' '.join(p or '' for p in parts)
    cjk = sum(1 for ch in text if '一' <= ch <= '鿿')
    letters = sum(1 for ch in text if ch.isalpha())
    if not letters:                       # 没字可判(纯数字/表情/标点)
        return 'zh'
    if not cjk:                           # 零汉字 + 有字母 = 不可能是中文
        return 'en'
    if letters < _SHORT_MIXED:            # 有汉字又太短:判不出来就别翻
        return 'zh'
    return 'zh' if cjk / letters >= _CJK_SHARE else 'en'
