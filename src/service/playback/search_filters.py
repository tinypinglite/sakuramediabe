"""播放域列表的关键词过滤表达式。

`/media-clips` 与 `/media-points` 的 `keyword` 共用同一套条件组装：
每个词在「番号表达式」与调用方给的文本条件上 OR，词与词之间由调用方 AND。
番号容忍度与影片搜索 `movie_query_service._number_search_target` 一致（大小写、`-/_`
分隔、FC2PPV 折叠），但这里只做过滤，不带相关度排序。
"""

import operator
from collections.abc import Sequence
from functools import reduce

import peewee

from src.service.helpers import normalized_number_contains

__all__ = ["keyword_conditions", "normalized_number_contains"]


def keyword_conditions(
    terms: Sequence[str],
    *,
    number_column=None,
    text_condition_builder=None,
) -> list:
    """检索词 -> AND 条件列表；无词返回空列表。

    `number_column` 为 None 表示该类型不按番号匹配（如视频时刻）；
    `text_condition_builder(term)` 返回该词在文本字段上的 OR 条件（可为空列表）。
    某个词所有可匹配字段都不适用时返回恒假条件，避免该词被静默忽略成「匹配全部」。
    """
    conditions = []
    for term in terms:
        term_conditions = []
        if number_column is not None:
            number_condition = normalized_number_contains(number_column, term)
            if number_condition is not None:
                term_conditions.append(number_condition)
        if text_condition_builder is not None:
            term_conditions.extend(text_condition_builder(term))
        if not term_conditions:
            conditions.append(peewee.SQL("FALSE"))
        elif len(term_conditions) == 1:
            conditions.append(term_conditions[0])
        else:
            conditions.append(reduce(operator.or_, term_conditions))
    return conditions
