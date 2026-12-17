"""番号识别与规范化。

``parse_movie_number_from_text`` 的输出是查找键/检索词，不是规范值；规范形态由
元数据提供方（JavDB）返回。识别规则吸收社区实现（JavSP / JavBoss / metatube /
Emby.Plugins.JavScraper / MDC）的通用做法：

- 按 token 边界匹配，右侧不允许再跟数字，避免把长番号截成后缀
  （``NGOD-253`` 不能解析成 ``GOD-253``，``ABC-123456`` 不能截成 ``ABC-12345``）；
- 先剥离域名等噪音，剥离后解析不出再回退原文（域名本身可能就是片名载体）；
- 特例系列（FC2 / HEYZO / Tokyo-Hot / heydouga 等）优先于通用规则；
- 容易误伤的短系列（N/K）放在通用规则之后；
- 通用规则保留片商补零形态（026 保持 026），只折叠成对的前导 00
  （SSIS00123 -> SSIS-123，ADN00277 -> ADN-277）；
- 默认剥离平台数字前缀（如 259LUXU-077 -> LUXU-077），仅保留少数数字属于番号本体的
  特例系列（如 24ID-062、91CM-245）。

匹配顺序即优先级，先命中先返回。修改规则时同步维护
``tests/common/test_movie_number_corpus.py`` 里的回归语料。
"""

import re
from collections.abc import Callable, Iterable
from re import Match, Pattern
from typing import Literal

Formatter = Callable[[Match[str]], str]
MovieNumberKind = Literal["standard", "fc2", "uncensored_numeric", "other"]
MOVIE_NUMBER_KINDS: tuple[MovieNumberKind, ...] = (
    "standard",
    "fc2",
    "uncensored_numeric",
    "other",
)


def _joined(joiner: str) -> Formatter:
    def build(match: Match[str]) -> str:
        return joiner.join(str(part).upper() for part in match.groups())

    return build


def _trim_pair_zeros(digits: str) -> str:
    # 片商补零形态：00277 -> 277、00068 -> 068；不足 3 位的补零段（0024）原样保留。
    if digits.startswith("00") and len(digits) - 2 >= 3:
        return digits[2:]
    return digits


def _letter_number(match: Match[str]) -> str:
    # z/Z 后缀参与番号本体（JavDB 同时存在 IBW-478 与 IBW-478z 两条记录）。
    suffix = (match.group(3) or "").upper()
    return f"{match.group(1).upper()}-{_trim_pair_zeros(match.group(2))}{suffix}"


def _three_d_svr(match: Match[str]) -> str:
    # DMM cid 形态 13dsvr01846 / 13dsvr00817 带补零；3DSVR-0123 这类四位带零的原样保留。
    digits = _trim_pair_zeros(match.group(1))
    if len(digits) == 5 and digits.startswith("0"):
        digits = digits[1:]
    return f"3DSVR-{digits}"


def _three_d_disc(match: Match[str]) -> str:
    # 3D- 前缀写了就保留（JavDB 同时存在 3D-MCB3DBD-25 与 CW3D2DBD-32 两种形态）。
    prefix = "3D-" if match.group(1) else ""
    return f"{prefix}{match.group(2).upper()}-{match.group(3)}"


# (正则, 取值函数)。按顺序取第一条命中的规则，返回值即大写的番号查找键。
MOVIE_NUMBER_PATTERNS: list[tuple[Pattern[str], Formatter]] = [
    # FC2：兼容 FC2PPV-123 / FC2-PPV-123 / FC2 PPV 123 / (FC2)(123)，统一折叠为 FC2-123。
    (
        re.compile(
            r"(?<![a-zA-Z0-9])FC2[^a-zA-Z0-9]*(?:PPV[^a-zA-Z0-9]*)?(\d{1,9})(?!\d)",
            re.IGNORECASE,
        ),
        lambda match: f"FC2-{match.group(1)}",
    ),
    # HEYZO：补零到 4 位（HEYZO-0024 是 JavDB 规范形态）。
    (
        re.compile(
            r"(?<![a-zA-Z0-9])HEYZO[^a-zA-Z0-9]*(?:(?:HD|LT)[^a-zA-Z0-9]*)?(\d{1,4})(?!\d)",
            re.IGNORECASE,
        ),
        lambda match: f"HEYZO-{match.group(1).zfill(4)}",
    ),
    # heydouga 三段式：heydouga-4030-2113 / hey-4030-2113。第三段 3-5 位，
    # 超长时去掉一个前导 0（04144 -> 4144），三位补零段（080）原样保留。
    (
        re.compile(
            r"(?<![a-zA-Z0-9])(?:HEYDOUGA|HEY)[^a-zA-Z0-9]*(\d{4})[^a-zA-Z0-9]*0?(\d{3,5})(?!\d)",
            re.IGNORECASE,
        ),
        lambda match: f"HEYDOUGA-{match.group(1)}-{match.group(2)}",
    ),
    # Tokyo-Hot 的 red / sky / ex 系列：番号本身不含横杠。
    (
        re.compile(r"(?<![a-zA-Z0-9])(RED\d{3}|SKY\d{3}|EX\d{4})(?!\d)", re.IGNORECASE),
        _joined(""),
    ),
    # 3DSVR 的 3 是系列名的一部分（含 DMM cid 13dsvr01846），必须先于 DSVR 规则。
    (
        re.compile(r"(?<![a-zA-Z])3DSVR[-_]?(\d{3,5})(?!\d)", re.IGNORECASE),
        _three_d_svr,
    ),
    (re.compile(r"(?<![a-zA-Z])(DSVR)0([1-9]\d{3})(?!\d)", re.IGNORECASE), _joined("-")),
    # 以下老系列规则必须有字母左边界：VOSM-051 / ESM-019 / SOMSM-006 不能被截成 SM-xxx；
    # 左侧允许数字，兼容站点日期前缀粘连（如 0602mkbd-s143）及 MGS 厂牌数字前缀（259SM-001 -> SM-001）。
    (re.compile(r"(?<![a-zA-Z])(XXX)-(AV)-(\d+)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(LAFB?D?)-(\d+)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(MISM)-(\d+)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(MKB?D?)-(S\d{2,3})(?!\d)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(S2MB?D?)[-_]?(\d{2,3})(?!\d)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(CWPB?D?)-(\d+)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(SMB?D?)-(\d+)", re.IGNORECASE), _joined("-")),
    (re.compile(r"(?<![a-zA-Z])(MCDV)-(\d+)", re.IGNORECASE), _joined("-")),
    # TMA 的 T28/T38 系列（番号形态很乱，需要单独识别）。
    (re.compile(r"(?<![a-zA-Z0-9])(T[23]8)[-_]?(\d{3})(?!\d)", re.IGNORECASE), _joined("-")),
    # 3D 光盘系列：3D- 前缀写了就保留。
    (
        re.compile(
            r"(?<![a-zA-Z0-9])(?:(3D)[-_])?"
            r"(MK3D2DBD|MCB3DBD|CW3D2DBD|CW3D2BD|CW3DBD|SM3D2DBD|SM3DBD|S3DBD)"
            r"[-_]?(\d{1,3})(?!\d)",
            re.IGNORECASE,
        ),
        _three_d_disc,
    ),
    # IBW 的 z 后缀参与番号本体（JavDB 存 IBW-411z）。
    (
        re.compile(r"(?<![a-zA-Z0-9])(IBW)[-_]?(\d{2,5})([zZ]?)(?!\d)", re.IGNORECASE),
        lambda match: f"IBW-{match.group(2)}{match.group(3).upper()}",
    ),
    # 素人系数字番号：分隔符本身是片商标识（一本道 ``_`` / 加勒比 ``-``，同日番号是两部不同影片），
    # 捕获进组原样保留、拼接符为空串，绝不转写。
    (re.compile(r"(?<!\d)(\d{6})([-_])(\d{2,3})(?!\d)"), _joined("")),
    (re.compile(r"(?<![a-zA-Z0-9])9([a-zA-Z]{3,5})(\d{2,3})(?!\d)"), _joined("-")),
    # 极少数数字属于番号本体的特例系列（TMA 年度 ID 系列 14ID/23ID-30ID、国产 91CM）；
    # 不泛化匹配任意数字前缀，避免破坏 JavDB 无前缀的 MGS 素人片、DMM 渠道前缀及 60fps_1080p 等参数标签。
    (
        re.compile(
            r"(?<![a-zA-Z0-9])((?:14|2[3-9]|30)ID|91CM)[-_](\d{2,4})(?!\d)",
            re.IGNORECASE,
        ),
        _joined("-"),
    ),
    # 通用字母番号：右侧不允许再跟数字，避免截断更长的数字段；左侧不允许紧跟字母，
    # 允许数字（站点日期前缀直接粘番号的发布习惯，如 0602meyd424）。
    (re.compile(r"(?<![a-zA-Z])([a-zA-Z]{2,10})[-_](\d{2,5})([zZ]?)(?!\d)"), _letter_number),
    (re.compile(r"(?<![a-zA-Z])([a-zA-Z]{2,10})(\d{2,5})([zZ]?)(?!\d)"), _letter_number),
    (re.compile(r"(?<![a-zA-Z])([a-zA-Z]{3,5}) (\d{2,6})", re.IGNORECASE), _joined("-")),
    # Tokyo-Hot 的 n/k 系列（单字母前缀，放在通用规则之后避免误伤 ADN 这类字母串）。
    (re.compile(r"(?<![a-zA-Z0-9])([NK]\d{4})(?!\d)", re.IGNORECASE), _joined("-")),
]

# 域名/站点水印：主机名只允许字母数字（不含 ``-``，避免把 ``n1335-kan224.com`` 的
# 番号前缀一起吃掉）；TLD 后允许紧跟 ``_``、``]`` 等非字母数字字符
# （hjd2048.com_ABP821 必须整段剥掉而不是让 hjd2048 冒充番号），也允许直接粘住
# 带分隔符的番号（4k2.meabf-391.mp4、4k2.me3dsvr-1846.mp4）；但后面是更长单词时不算边界
# （x.memories123 的 me 不能被剥掉）。
_DOMAIN_PATTERN = re.compile(
    r"(?:[a-zA-Z0-9]+\.)+"
    r"(?:com|cn|net|org|gov|edu|me|la|cc|tv|info|xyz|vip|one|app|biz|top|pw|io|co|jp|site|online)"
    r"(?=[^a-zA-Z0-9]|(?:3dsvr|[a-zA-Z]{2,10})[-_]\d{2,5}|$)",
    re.IGNORECASE,
)


# 发片组水印（hhb / hhb1 / hhb2 是常见的压制组标记，会粘在番号数字后面）。
_SOURCE_TAG_PATTERN = re.compile(r"(?i)hhb\d*")

# FC2 的官方展示形态是 FC2-PPV-{id}，JavDB 等榜单常用 FC2-{id}；
# 两种形态指向同一部影片，查库时需要互相补齐候选。
_FC2_LOOKUP_PATTERN = re.compile(
    r"^FC2(?:[-_. ]?PPV)?[-_. ]?(\d{1,9})$",
    re.IGNORECASE,
)

# MGS 素人系列在元数据站常存无前缀形态（如 MIUM-691），而部分整词分词索引器（如 Nyaa）
# 仅收录带固定 3 位厂牌数字前缀的种子标题（如 300MIUM-691）；仅维护一对一无歧义系列。
_MGS_NUMERIC_PREFIX_BY_SERIES: dict[str, str] = {
    "MIUM": "300",
    "MAAN": "300",
    "NTK": "300",
    "LUXU": "259",
    "GANA": "200",
    "ARA": "261",
    "SIMM": "345",
    "SCUTE": "229",
    "OREC": "230",
    "ORECO": "230",
    "JAC": "390",
    "JNT": "390",
    "HOI": "420",
    "DCV": "277",
    "MFC": "435",
    "MY": "292",
    "ENE": "550",
    "TNB": "336",
    "INSTV": "413",
}
_PLAIN_SERIES_NUMBER_PATTERN = re.compile(r"^([A-Z]{2,10})-(\d{2,5}[Z]?)$")


def remove_disturb(value: str) -> str:
    return _SOURCE_TAG_PATTERN.sub("", _DOMAIN_PATTERN.sub("", value))


def _match_rules(text: str) -> str:
    for pattern, formatter in MOVIE_NUMBER_PATTERNS:
        result = pattern.search(text)
        if result:
            return formatter(result)
    return ""


def parse_movie_number_from_text(value: str) -> str:
    """从自由文本（文件名、种子名、用户输入）里**识别**番号，解析不出返回空串。

    输出是查找键/检索词，不是规范值：正则可能截断超长前缀、吃掉边缘字符，规范形态只来自
    provider（JavDB）。扫描范围由调用方决定——传整条路径还是只传文件名，是调用方的领域知识
    （导入 provider 返回的文件名与相对 ref 使用同一截断策略）。
    """
    text = value or ""
    cleaned = remove_disturb(text)
    parsed = _match_rules(cleaned)
    if not parsed and cleaned != text:
        # 域名剥离可能连带吃掉番号本体（如 UUS75.COM），剥完无果时回退原文。
        parsed = _match_rules(text)
    return parsed


def normalize_movie_number(value: str) -> str:
    """番号匹配键；纯数字番号保留分隔符，其他番号沿用宽松匹配。

    仅用于匹配，不用于落库改写。人工输入查库走 movie_number_lookup_values。
    """
    normalized = (value or "").strip().upper()
    normalized = normalized.replace(" ", "")
    if re.fullmatch(r"\d+[-_]\d+", normalized):
        return normalized
    fc2_match = _FC2_LOOKUP_PATTERN.fullmatch(normalized)
    if fc2_match:
        return f"FC2-{fc2_match.group(1)}"
    normalized = normalized.replace("_", "-")
    normalized = normalized.replace("PPV-", "")
    return normalized


def movie_number_lookup_values(value: str) -> list[str]:
    """人工输入的等值候选集；纯数字番号不互换分隔符，其他番号先原形后互换。

    FC2 的 ``FC2-{id}`` 与 ``FC2-PPV-{id}`` 指向同一部影片，会互相补齐候选。
    """
    stripped = (value or "").strip().upper()
    if not stripped:
        return []
    if re.fullmatch(r"\d+[-_]\d+", stripped):
        return [stripped]
    candidates = [stripped]
    for swapped in (stripped.replace("_", "-"), stripped.replace("-", "_")):
        if swapped not in candidates:
            candidates.append(swapped)
    fc2_match = _FC2_LOOKUP_PATTERN.fullmatch(stripped.replace(" ", ""))
    if fc2_match:
        video_id = fc2_match.group(1)
        for variant in (
            f"FC2-{video_id}",
            f"FC2_{video_id}",
            f"FC2-PPV-{video_id}",
            f"FC2_PPV_{video_id}",
            f"FC2PPV-{video_id}",
            f"FC2PPV_{video_id}",
        ):
            if variant not in candidates:
                candidates.append(variant)
    return candidates


def expand_movie_number_lookup_values(values: Iterable[str | None]) -> list[str]:
    """批量展开番号的等值查询候选集（保序去重），供 UPPER(col).in_(...) 使用。"""
    expanded: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        for candidate in (
            *movie_number_lookup_values(value),
            normalize_movie_number(value),
        ):
            if candidate and candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return expanded


def _canonical_text_match_key(value: str) -> str:
    """将目标番号归一为与 parse_movie_number_from_text 对齐的比对键。

    仅当识别规则完整消费到串尾且（如有）仅跳过纯数字平台前缀（如 259LUXU-077）时才采纳
    解析结果，避免截断带后缀或扩展段的番号（如 ABP-123B、ABC-123-1、studio24.05.12）。
    """
    stripped = (value or "").strip()
    if not stripped:
        return ""
    for pattern, formatter in MOVIE_NUMBER_PATTERNS:
        match = pattern.search(stripped)
        if match is None:
            continue
        if match.end() == len(stripped) and (
            match.start() == 0 or stripped[: match.start()].isdigit()
        ):
            return normalize_movie_number(formatter(match))
        break
    return normalize_movie_number(stripped)


def movie_number_search_queries(value: str) -> tuple[str, ...]:
    """生成下载索引器检索词（保序去重），兼容 MGS 等带/不带数字前缀的双形态。"""
    stripped = (value or "").strip().upper()
    if not stripped:
        return ()
    queries = [stripped]
    normalized = normalize_movie_number(stripped)
    canonical = _canonical_text_match_key(stripped)
    if stripped[0].isdigit() and canonical and canonical != normalized:
        if canonical not in queries:
            queries.append(canonical)
        return tuple(queries)
    plain_match = _PLAIN_SERIES_NUMBER_PATTERN.fullmatch(normalized)
    if plain_match:
        series, digits = plain_match.group(1), plain_match.group(2)
        numeric_prefix = _MGS_NUMERIC_PREFIX_BY_SERIES.get(series)
        if numeric_prefix:
            prefixed = f"{numeric_prefix}{series}-{digits}"
            if prefixed not in queries:
                queries.append(prefixed)
    return tuple(queries)


def text_matches_movie_number(
    text: str,
    movie_number: str,
    *,
    allow_unparsed: bool,
) -> bool:
    """判断自由文本（种子标题、文件名、字幕名）是否匹配目标番号。

    两侧对称经规则归一化，避免平台数字前缀（如 259LUXU-077）、补零或无连字符形态
    只在文本侧折叠导致误杀；解析不出番号时由 allow_unparsed 决定结果。
    """
    parsed = parse_movie_number_from_text(text)
    if not parsed:
        return allow_unparsed
    return normalize_movie_number(parsed) == _canonical_text_match_key(movie_number)


def number_contains_keyword(movie_number: str | None, term: str) -> bool:
    """与 SQL 番号搜索同口径的内存子串匹配（大小写、去 -_ 空格、FC2PPV 折叠；纯数字保留分隔符）。"""
    number = (movie_number or "").strip().upper()
    normalized_term = (term or "").strip().upper()
    if not number or not normalized_term:
        return False
    if not any(char.isascii() and char.isalnum() for char in normalized_term):
        return False
    if re.fullmatch(r"\d+\s*[-_]\s*\d+", normalized_term):
        compact_numeric = re.sub(r"\s+", "", normalized_term)
        return compact_numeric in number
    if normalized_term in number:
        return True
    term_key = (
        normalized_term.replace("-", "").replace("_", "").replace(" ", "")
    )
    if term_key.startswith("FC2PPV"):
        term_key = "FC2" + term_key[len("FC2PPV") :]
    number_key = number.replace("-", "").replace("_", "").replace(" ", "")
    number_key = number_key.replace("FC2PPV", "FC2")
    return term_key in number_key


_OTHER_NUMBER_PREFIXES: tuple[str, ...] = (
    "HEYZO-",
    "HEYDOUGA-",
    "91CM-",
    "XXX-AV-",
    "LAFBD-",
    "LAFB-",
    "LAF-",
    "MKBD-",
    "MKB-",
    "MKD-",
    "S2MBD-",
    "S2MB-",
    "S2M-",
    "CWPBD-",
    "CWPB-",
    "CWP-",
    "SMBD-",
    "SMB-",
    "SMD-",
    "MCDV-",
    "3D-",
    "MK3D2DBD-",
    "MCB3DBD-",
    "CW3D2DBD-",
    "CW3D2BD-",
    "CW3DBD-",
    "SM3D2DBD-",
    "SM3DBD-",
    "S3DBD-",
)
_OTHER_NUMBER_PATTERNS: tuple[Pattern[str], ...] = (
    re.compile(r"^(?:RED\d{3}|SKY\d{3}|EX\d{4})$"),
    re.compile(r"^[NK]\d{4}$"),
)
_STANDARD_NUMBER_PATTERN = re.compile(
    r"^(?:3DSVR|T[23]8|(?:14|2[3-9]|30)ID|(?:\d{2,3})?[A-Z]{2,10})-\d{1,6}[A-Z]?$"
)


def classify_movie_number(value: str) -> MovieNumberKind:
    """按宿主归一化后的番号判定大类，用于元数据源路由。"""
    normalized = normalize_movie_number(value)
    if not normalized:
        return "other"
    if normalized.startswith("FC2-") or normalized == "FC2":
        return "fc2"
    if re.fullmatch(r"\d+[-_]\d+", normalized):
        return "uncensored_numeric"
    if any(normalized.startswith(prefix) for prefix in _OTHER_NUMBER_PREFIXES):
        return "other"
    if any(pattern.fullmatch(normalized) for pattern in _OTHER_NUMBER_PATTERNS):
        return "other"
    if _STANDARD_NUMBER_PATTERN.fullmatch(normalized):
        return "standard"
    return "other"


def subtitle_matches_movie_number(subtitle_name: str, movie_number: str) -> bool:
    """字幕文件名解析出的番号与影片番号一致才算配对（纯番号匹配，无同名兜底）。"""
    return text_matches_movie_number(
        subtitle_name, movie_number, allow_unparsed=False
    )
