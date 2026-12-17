"""番号匹配保留纯数字分隔符，其他番号保持已有宽松规则。"""

from src.common.movie_numbers import (
    expand_movie_number_lookup_values,
    movie_number_lookup_values,
    movie_number_search_queries,
    normalize_movie_number,
    number_contains_keyword,
    parse_movie_number_from_text,
    subtitle_matches_movie_number,
    text_matches_movie_number,
)


class TestParseMovieNumberFromText:
    def test_letter_number_forms_join_with_dash(self):
        assert parse_movie_number_from_text("abc-123.mp4") == "ABC-123"
        assert parse_movie_number_from_text("SSIS00123") == "SSIS-123"
        assert parse_movie_number_from_text("dvmm206") == "DVMM-206"

    def test_numeric_pair_preserves_source_separator(self):
        # 分隔符是片商标识：一本道 _ / 加勒比 -，同日番号是两部不同影片，绝不转写。
        assert parse_movie_number_from_text("122124_001-1080p.mp4") == "122124_001"
        assert parse_movie_number_from_text("Caribbeancom 122124-001") == "122124-001"

    def test_fc2_variants_collapse_to_canonical(self):
        assert parse_movie_number_from_text("FC2PPV-1234567") == "FC2-1234567"
        assert parse_movie_number_from_text("FC2-PPV-1234567") == "FC2-1234567"
        assert parse_movie_number_from_text("FC2PPV_1234567") == "FC2-1234567"

    def test_domain_noise_removed_before_matching(self):
        # remove_disturb 先剥域名，站点水印不会被误识别成番号。
        assert parse_movie_number_from_text("hjd2048.com-0602meyd424") == "MEYD-424"

    def test_glued_site_watermark_removed_before_matching(self):
        # 站点域名与番号直接粘连（TLD 后紧跟带分隔符的番号）时必须剥掉，避免水印尾部吃进番号。
        assert parse_movie_number_from_text("4k2.meabf-391.mp4") == "ABF-391"
        assert parse_movie_number_from_text("4k2.memida-455.mp4") == "MIDA-455"
        # 导入链路实际传入的是“文件名 + 相对路径”，粘连水印在两处都要剥。
        assert (
            parse_movie_number_from_text("4k2.meabf-391.mp4 abf-391/4k2.meabf-391.mp4")
            == "ABF-391"
        )
        # 规则不绑定 4k2.me：任意 TLD 与带分隔符的番号粘连都算水印边界。
        assert parse_movie_number_from_text("4k2.comabf-391.mp4") == "ABF-391"
        # 以 me 开头的番号带水印粘连时同样剥得干净（水印 me + meyd-424）。
        assert parse_movie_number_from_text("4k2.memeyd-424.mp4") == "MEYD-424"

    def test_glued_watermark_requires_separated_code(self):
        # 无水印分隔符时不剥 TLD，保护以 me 开头的番号（meyd424 不能被截成 yd424）。
        assert parse_movie_number_from_text("4k2.meyd424.mp4") == "MEYD-424"
        # 后接更长单词时 TLD 也不是边界，不能把 x.memories123 切成 mories123。
        assert parse_movie_number_from_text("x.memories123.mp4") == "MEMORIES-123"

    def test_letter_series_not_truncated_after_punctuation(self):
        # 水印/域名残片后紧跟番号时，不能从第二个字母起截出假番号。
        assert (
            parse_movie_number_from_text(
                "[4096社区 www.0621dz.cn[.NGOD-253 保健室のひと妻 徹夜の看病後に学生たちの逞しい身体に翻弄される 波多野結衣.mp4"
            )
            == "NGOD-253"
        )
        assert (
            parse_movie_number_from_text(
                "[4096社区 www.0621dz.cn].AOZ-314 一人暮らしの美人OLだけを狙った尾行押し込み鬼畜レ●プ映像.mp4"
            )
            == "AOZ-314"
        )

    def test_short_n_series_requires_left_boundary(self):
        # N\d{4} 规则不能从更长字母串里截尾（adn00277 -> N0027）。
        assert parse_movie_number_from_text("adn00277.mp4") == "ADN-277"
        assert parse_movie_number_from_text("118chn00037hhb_000.mp4") == "CHN-037"
        assert parse_movie_number_from_text("n0646.mp4") == "N0646"

    def test_numeric_pair_requires_digit_boundaries(self):
        # 下载目录名 FC2-1743979-463fb7 里的 1743979-463 是长数字串的尾段，不是素人番号。
        assert (
            parse_movie_number_from_text("FC2-1743979-463fb7/FC2-PPV-1743979 我和清纯的她约会了")
            == "FC2-1743979"
        )

    def test_watermark_tag_does_not_become_number(self):
        # hhb/hhb1/hhb2 是压制组水印，不能把 "_60fps" 前面的 hhb 当番号。
        assert parse_movie_number_from_text("hhd800.com@midv00574hhb_60fps") == "MIDV-574"

    def test_z_suffix_is_part_of_number(self):
        # JavDB 里 IBW-478 与 IBW-478z 是两条记录，z 后缀属于番号本体。
        assert parse_movie_number_from_text("SSIS-001Z.mp4") == "SSIS-001Z"
        assert parse_movie_number_from_text("AOZ-313Z.mp4") == "AOZ-313Z"
        assert parse_movie_number_from_text("IBW-478z.mp4") == "IBW-478Z"

    def test_numeric_pair_allows_two_digit_part(self):
        # 10musume 等系列的第二段可以是两位（010116_01），分隔符保持原样。
        assert parse_movie_number_from_text("010116_01.mp4") == "010116_01"
        assert parse_movie_number_from_text("020317-01-10musume-1080p.mp4") == "020317-01"

    def test_platform_digit_prefix_is_stripped(self):
        # MGS 素人前缀与 DMM/渠道数字前缀统一剥离，对齐 JavDB 规范形态。
        assert parse_movie_number_from_text("259LUXU-077.mp4") == "LUXU-077"
        assert parse_movie_number_from_text("[259LUXU-077] xxx") == "LUXU-077"
        assert parse_movie_number_from_text("345simm_729") == "SIMM-729"
        assert parse_movie_number_from_text("200GANA-2800") == "GANA-2800"
        assert parse_movie_number_from_text("300MIUM-100") == "MIUM-100"
        assert parse_movie_number_from_text("229SCUTE-1014") == "SCUTE-1014"
        assert parse_movie_number_from_text("001HMNF-063.mp4") == "HMNF-063"
        assert parse_movie_number_from_text("107SYBI-010.mp4") == "SYBI-010"
        assert parse_movie_number_from_text("118ABP-821.mp4") == "ABP-821"
        assert parse_movie_number_from_text("118CHN-037.mp4") == "CHN-037"
        assert parse_movie_number_from_text("259SM-001") == "SM-001"

    def test_narrow_digit_prefix_allowlist_is_kept(self):
        # 仅保留少数数字确实属于番号本体的特例系列（TMA 年度 ID、91CM）。
        assert parse_movie_number_from_text("24ID-062") == "24ID-062"
        assert parse_movie_number_from_text("30id-007") == "30ID-007"
        assert parse_movie_number_from_text("14ID-009") == "14ID-009"
        assert parse_movie_number_from_text("91CM-245") == "91CM-245"
        assert parse_movie_number_from_text("ID-062") == "ID-062"

    def test_site_date_and_year_prefix_is_stripped(self):
        # 含 10-12 月日期与年份前缀同样剥离。
        assert parse_movie_number_from_text("0602meyd-424") == "MEYD-424"
        assert parse_movie_number_from_text("0602meyd424") == "MEYD-424"
        assert parse_movie_number_from_text("1015meyd-424") == "MEYD-424"
        assert parse_movie_number_from_text("1225ssis-001") == "SSIS-001"
        assert parse_movie_number_from_text("2024ssis-001") == "SSIS-001"

    def test_video_params_do_not_hijack_movie_number(self):
        # 视频参数与相对路径标签不能反杀排在前面的正牌番号。
        assert parse_movie_number_from_text("IPX-473_60fps_1080p.mp4") == "IPX-473"
        assert parse_movie_number_from_text("IPX-473 [60FPS_1080P].mp4") == "IPX-473"
        assert parse_movie_number_from_text("ABP-821_10bit_265.mp4") == "ABP-821"
        assert parse_movie_number_from_text("SSIS-001.mp4 60fps_1080p/SSIS-001.mp4") == "SSIS-001"

    def test_legacy_series_rules_require_left_boundary(self):
        # SM/LAF/MISM 等老系列规则不能从更长的字母串里截尾，同时兼容日期前缀粘连。
        assert parse_movie_number_from_text("VOSM-051") == "VOSM-051"
        assert parse_movie_number_from_text("ESM-019") == "ESM-019"
        assert parse_movie_number_from_text("SOMSM-006") == "SOMSM-006"
        assert parse_movie_number_from_text("SM-051") == "SM-051"
        assert parse_movie_number_from_text("0602mkbd-s143.mp4") == "MKBD-S143"
        assert parse_movie_number_from_text("0602s2mbd-007.mp4") == "S2MBD-007"

    def test_3dsvr_keeps_leading_three(self):
        assert parse_movie_number_from_text("3DSVR-1846") == "3DSVR-1846"
        assert parse_movie_number_from_text("3DSVR-0123") == "3DSVR-0123"
        assert parse_movie_number_from_text("13dsvr01846") == "3DSVR-1846"
        assert parse_movie_number_from_text("13dsvr00817") == "3DSVR-817"
        assert parse_movie_number_from_text("4k2.me3dsvr-1846.mp4") == "3DSVR-1846"
        assert parse_movie_number_from_text("dsvr01846") == "DSVR-1846"
        assert parse_movie_number_from_text("DSVR00054") == "DSVR-054"
        assert parse_movie_number_from_text("DSVR0374") == "DSVR-0374"
        assert parse_movie_number_from_text("DSVR012345") == ""
        assert parse_movie_number_from_text("SODSVR-0003") == "SODSVR-0003"

    def test_3d_disc_series_keep_written_prefix(self):
        assert parse_movie_number_from_text("3D-MCB3DBD-25") == "3D-MCB3DBD-25"
        assert parse_movie_number_from_text("MCB3DBD-25") == "MCB3DBD-25"
        assert parse_movie_number_from_text("3D-CW3D2DBD-29") == "3D-CW3D2DBD-29"
        assert parse_movie_number_from_text("SM3D2DBD-06.mp4") == "SM3D2DBD-06"

    def test_unparseable_returns_empty(self):
        assert parse_movie_number_from_text("random words") == ""
        assert parse_movie_number_from_text("") == ""
        assert parse_movie_number_from_text(None) == ""


class TestNormalizeMovieNumber:
    def test_folds_case_space_and_separator(self):
        assert normalize_movie_number("  abc-123 ") == "ABC-123"
        assert normalize_movie_number("ABC 123") == "ABC123"
        assert normalize_movie_number("ABC_123") == "ABC-123"
        for number in ("072625_001", "072625-001", "1_22", "1-22"):
            assert normalize_movie_number(number) == number

    def test_strips_ppv_prefix(self):
        # 有损折叠：仅用于两侧同时折叠后的比较（字幕配对、provider 一致性校验）。
        assert normalize_movie_number("FC2-PPV-1234567") == "FC2-1234567"
        assert normalize_movie_number("FC2PPV-1234567") == "FC2-1234567"
        assert normalize_movie_number("FC2_1234567") == "FC2-1234567"

    def test_empty_input(self):
        assert normalize_movie_number("") == ""
        assert normalize_movie_number(None) == ""


class TestMovieNumberLookupValues:
    def test_exact_candidate_comes_first(self):
        # 纯数字番号只能命中自身。
        assert movie_number_lookup_values("072625_001") == ["072625_001"]
        assert movie_number_lookup_values("072625-001") == ["072625-001"]

    def test_case_folded_but_shape_preserved(self):
        # 大小写交给 UPPER(movie_number) 抹平，候选集只负责分隔符形态。
        assert movie_number_lookup_values(" n0646 ") == ["N0646"]
        assert movie_number_lookup_values("heydouga-4030-1717") == [
            "HEYDOUGA-4030-1717",
            "HEYDOUGA_4030_1717",
        ]

    def test_no_separator_yields_single_candidate(self):
        assert movie_number_lookup_values("ABC123") == ["ABC123"]

    def test_fc2_forms_include_ppv_alias(self):
        assert movie_number_lookup_values("FC2-1234567") == [
            "FC2-1234567",
            "FC2_1234567",
            "FC2-PPV-1234567",
            "FC2_PPV_1234567",
            "FC2PPV-1234567",
            "FC2PPV_1234567",
        ]
        assert movie_number_lookup_values("FC2-PPV-1234567") == [
            "FC2-PPV-1234567",
            "FC2_PPV_1234567",
            "FC2-1234567",
            "FC2_1234567",
            "FC2PPV-1234567",
            "FC2PPV_1234567",
        ]

    def test_empty_input(self):
        assert movie_number_lookup_values("") == []
        assert movie_number_lookup_values("   ") == []
        assert movie_number_lookup_values(None) == []


def test_subtitle_pairing_preserves_numeric_separator():
    for number, other in (("072625_001", "072625-001"), ("072625-001", "072625_001")):
        assert subtitle_matches_movie_number(number + ".srt", number)
        assert not subtitle_matches_movie_number(other + ".srt", number)
    assert subtitle_matches_movie_number("ABC-123.srt", "ABC_123")
    assert subtitle_matches_movie_number("259LUXU-077.srt", "259LUXU-077")


class TestTextMatchesMovieNumber:
    def test_symmetric_parsing_handles_fc2_prefix_padding_and_missing_dash(self):
        assert text_matches_movie_number(
            "FC2-PPV-5006412 1080p", "FC2-5006412", allow_unparsed=True
        )
        assert text_matches_movie_number(
            "FC2 5006412 720p", "FC2-PPV-5006412", allow_unparsed=True
        )
        assert text_matches_movie_number(
            "259LUXU-077 1080p", "259LUXU-077", allow_unparsed=True
        )
        assert text_matches_movie_number(
            "LUXU-077 1080p", "259LUXU-077", allow_unparsed=True
        )
        assert text_matches_movie_number(
            "SSNI-001 1080p", "SSNI001", allow_unparsed=True
        )
        assert text_matches_movie_number(
            "HEYZO-0024 1080p", "HEYZO-24", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "072625-001 1080p", "072625_001", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "FC2-PPV-5006413 1080p", "FC2-PPV-5006412", allow_unparsed=True
        )

    def test_does_not_truncate_suffixed_or_non_standard_target_numbers(self):
        assert not text_matches_movie_number(
            "ABP-123 1080p", "ABP-123B", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "ABC-123-2 1080p", "ABC-123-1", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "HEYDOUGA-4030-PPV9999 1080p",
            "HEYDOUGA-4030-PPV2113",
            allow_unparsed=True,
        )
        assert not text_matches_movie_number(
            "studio24.09.30.mp4", "studio24.05.12", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "MBD-0001 1080p", "S2MBD-0001", allow_unparsed=True
        )

    def test_unparseable_text_respects_allow_unparsed_flag(self):
        assert text_matches_movie_number(
            "untitled release", "SSNI-001", allow_unparsed=True
        )
        assert not text_matches_movie_number(
            "untitled release", "SSNI-001", allow_unparsed=False
        )


class TestExpandAndKeywordMatch:
    def test_expand_movie_number_lookup_values_dedups_and_includes_fc2_aliases(self):
        expanded = expand_movie_number_lookup_values(
            ["FC2-5006412", "fc2-ppv-5006412", "FC2 - PPV - 5006412", "", None]
        )
        assert "FC2-5006412" in expanded
        assert "FC2-PPV-5006412" in expanded
        assert len(expanded) == len(set(expanded))
        assert "FC2-PPV-5006412" in movie_number_lookup_values("FC2 - PPV - 5006412")

    def test_number_contains_keyword_folds_fc2_and_separators_but_keeps_numeric_sep(self):
        assert number_contains_keyword("FC2-PPV-5006412", "fc2-5006412")
        assert number_contains_keyword("FC2-PPV-5006412", "PPV-5006412")
        assert number_contains_keyword("FC2-5006412", "FC2 PPV 5006412")
        assert number_contains_keyword("SSNI-001", "ssni001")
        assert number_contains_keyword("072625_001", "072625_001")
        assert not number_contains_keyword("072625_001", "072625-001")
        assert not number_contains_keyword("072625_001", "072625 - 001")
        assert not number_contains_keyword("SSNI-001", "中文")


class TestMovieNumberSearchQueries:
    def test_mgs_series_expands_both_prefixed_and_unprefixed_queries(self):
        assert movie_number_search_queries("MIUM-691") == ("MIUM-691", "300MIUM-691")
        assert movie_number_search_queries("300MIUM-1482") == (
            "300MIUM-1482",
            "MIUM-1482",
        )
        assert movie_number_search_queries("luxu-077") == ("LUXU-077", "259LUXU-077")
        assert movie_number_search_queries("259LUXU-077") == (
            "259LUXU-077",
            "LUXU-077",
        )
        assert movie_number_search_queries("459TEN-001") == ("459TEN-001", "TEN-001")

    def test_non_mgs_and_intrinsic_numeric_series_keep_single_query(self):
        assert movie_number_search_queries("SSNI-001") == ("SSNI-001",)
        assert movie_number_search_queries("3DSVR-0123") == ("3DSVR-0123",)
        assert movie_number_search_queries("24ID-062") == ("24ID-062",)
        assert movie_number_search_queries("91CM-245") == ("91CM-245",)
        assert movie_number_search_queries("091026-001") == ("091026-001",)
        assert movie_number_search_queries("") == ()
