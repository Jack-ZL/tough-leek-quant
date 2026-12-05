"""扩展数据 (ext_data) 港股代码识别 / 归一化 / 维表校验单测。

回归: ext_data 原先只认 A 股 6 位码 —— 港股 5 位码在候选检测里命不中、
在 normalize_symbol 里原样落库 (裸 "00700" 无 .HK 后缀, 下游 JOIN 静默失配),
build_code_lookup 也只读 A 股 instruments。本批与自选导入链
(watchlist_ocr.pipeline) 同口径接入港股:
  - 6 位裸码 → A 股兜底 (规则不变);
  - 0 开头 5 位裸码 → 港币柜台 .HK;
  - 其余 5 位裸码 (8xxxx 人民币柜台 / 噪音) 不猜, fail-closed 抛错带原因;
  - 维表合并 instruments + instruments_hk, 任一缺失/损坏保留另一市场。
全程不出网、不依赖真实数据目录。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from app.services.ext_data import (
    ExtConfig,
    ExtField,
    apply_config_mapping,
    build_code_lookup,
    detect_symbol_candidates,
    normalize_symbol,
)
from app.services.instrument_sync_hk import HK_INSTRUMENT_RELPATH


def _norm(values: list, lookup: dict | None = None) -> list:
    return normalize_symbol(pl.Series(values, dtype=pl.Utf8), lookup).to_list()


def _seed_instruments(data_dir: Path, rows: list[dict]) -> None:
    path = data_dir / "instruments" / "instruments.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(path)


def _seed_hk(data_dir: Path, rows: list[dict]) -> None:
    path = data_dir / HK_INSTRUMENT_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(path)


# ---------------------------------------------------------------------------
# normalize_symbol
# ---------------------------------------------------------------------------

class TestNormalizeSymbol:
    def test_cn_bare_fallback_unchanged(self):
        # A 股兜底规则保持原样: 6 开头 → .SH, 其余 → .SZ。
        assert _norm(["600519", "000858", "300750"]) == [
            "600519.SH", "000858.SZ", "300750.SZ",
        ]

    def test_cn_lookup_precedence_over_fallback(self):
        # 维表命中优先于兜底: 北交所 8xxxxx 兜底会误判 .SZ, 维表纠正为 .BJ。
        assert _norm(["830799"], {"830799": "830799.BJ"}) == ["830799.BJ"]

    def test_hk_suffixed_passthrough(self):
        assert _norm(["00700.HK", "80700.HK", "09988.HK"]) == [
            "00700.HK", "80700.HK", "09988.HK",
        ]

    def test_hk_zero_start_bare_appends_hk(self):
        # 0 开头 5 位裸码 = 港币柜台港股, 与自选导入链同口径。
        assert _norm(["00700", "09988", "00005"]) == [
            "00700.HK", "09988.HK", "00005.HK",
        ]

    def test_hk_cny_counter_resolved_via_lookup(self):
        # 8xxxx 人民币柜台不在裸码推断范围, 但维表命中即可准确归一。
        assert _norm(["80700"], {"80700": "80700.HK"}) == ["80700.HK"]

    @pytest.mark.parametrize("code", ["80700", "12345", "60051", "99999"])
    def test_ambiguous_five_digit_raises(self, code):
        # 非 0 开头 5 位裸码且维表查不到 → 不猜, fail-closed。
        with pytest.raises(ValueError):
            _norm([code])

    def test_ambiguous_error_message_mentions_hk(self):
        with pytest.raises(ValueError, match=r"\.HK"):
            _norm(["80700"])

    def test_cn_suffixed_passthrough(self):
        assert _norm(["600519.SH", "000001.SZ"]) == ["600519.SH", "000001.SZ"]

    def test_empty_and_none_passthrough(self):
        assert _norm(["", None]) == ["", None]

    def test_whitespace_stripped(self):
        assert _norm([" 00700 ", " 600519 "]) == ["00700.HK", "600519.SH"]

    def test_mixed_series(self):
        assert _norm(["600519", "00700", "000858.SZ", "09988.HK"]) == [
            "600519.SH", "00700.HK", "000858.SZ", "09988.HK",
        ]

    def test_non_code_string_passthrough(self):
        # 非 5/6 位数字的其它写法保持原样 (既有行为, 不在本批裁决范围)。
        assert _norm(["ABC", "1", "1234567"]) == ["ABC", "1", "1234567"]


# ---------------------------------------------------------------------------
# detect_symbol_candidates
# ---------------------------------------------------------------------------

class TestDetectSymbolCandidates:
    def test_hk_suffixed_column_is_symbol_candidate(self):
        df = pl.DataFrame({"sym": ["00700.HK", "09988.HK", "00005.HK"]})
        symbols, codes = detect_symbol_candidates(df)
        assert "sym" in symbols
        assert "sym" not in codes

    def test_hk_bare_column_is_code_candidate(self):
        df = pl.DataFrame({"code": ["00700", "09988", "00005"]})
        symbols, codes = detect_symbol_candidates(df)
        assert "code" in codes
        assert "code" not in symbols

    def test_hk_cny_counter_bare_is_code_candidate(self):
        # 检测按长度收编 (5/6 位), 8xxxx 人民币柜台裸码也作为 code 候选;
        # 具体归属与歧义裁决交给 normalize_symbol。
        df = pl.DataFrame({"code": ["80700", "80005", "89988"]})
        _, codes = detect_symbol_candidates(df)
        assert "code" in codes

    def test_cn_candidates_unchanged(self):
        df = pl.DataFrame({
            "sym": ["600519.SH", "000858.SZ", "300750.SZ"],
            "code": ["600519", "000858", "300750"],
        })
        symbols, codes = detect_symbol_candidates(df)
        assert "sym" in symbols
        assert "code" in codes

    def test_invalid_suffix_not_symbol_candidate(self):
        # 收紧到市场助手判据: 非法后缀 (XX/YY) 不再是 symbol 候选。
        df = pl.DataFrame({"s": ["600519.XX", "000858.YY", "300750.ZZ"]})
        symbols, _ = detect_symbol_candidates(df)
        assert "s" not in symbols


# ---------------------------------------------------------------------------
# build_code_lookup
# ---------------------------------------------------------------------------

class TestBuildCodeLookup:
    def test_merges_cn_and_hk(self, tmp_path):
        _seed_instruments(tmp_path, [
            {"code": "600519", "symbol": "600519.SH"},
            {"code": "000001", "symbol": "000001.SZ"},
        ])
        _seed_hk(tmp_path, [
            {"code": "00700", "symbol": "00700.HK", "name": "腾讯控股"},
            {"code": "80700", "symbol": "80700.HK", "name": "腾讯控股-R"},
        ])
        lookup = build_code_lookup(tmp_path)
        assert lookup["600519"] == "600519.SH"
        assert lookup["00700"] == "00700.HK"
        assert lookup["80700"] == "80700.HK"

    def test_hk_only_fail_soft(self, tmp_path):
        # 无 A 股维表时仍返回港股映射 (不阻断导入)。
        _seed_hk(tmp_path, [{"code": "00700", "symbol": "00700.HK", "name": "腾讯"}])
        assert build_code_lookup(tmp_path) == {"00700": "00700.HK"}

    def test_cn_only_backward_compat(self, tmp_path):
        _seed_instruments(tmp_path, [{"code": "600519", "symbol": "600519.SH"}])
        assert build_code_lookup(tmp_path) == {"600519": "600519.SH"}

    def test_empty_dir_returns_empty(self, tmp_path):
        assert build_code_lookup(tmp_path) == {}

    def test_corrupt_hk_preserves_cn(self, tmp_path):
        _seed_instruments(tmp_path, [{"code": "600519", "symbol": "600519.SH"}])
        hk = tmp_path / HK_INSTRUMENT_RELPATH
        hk.parent.mkdir(parents=True, exist_ok=True)
        hk.write_bytes(b"not a parquet file")
        # 港股维表损坏 → 逐文件容忍, A 股映射保留。
        assert build_code_lookup(tmp_path) == {"600519": "600519.SH"}

    def test_length_and_digit_filter(self, tmp_path):
        _seed_instruments(tmp_path, [
            {"code": "600519", "symbol": "600519.SH"},
            {"code": "1234", "symbol": "1234.SZ"},      # 4 位 → 排除
            {"code": "ABCDEF", "symbol": "ABCDEF.SH"},  # 非数字 → 排除
            {"code": "", "symbol": ".SH"},              # 空 → 排除
        ])
        lookup = build_code_lookup(tmp_path)
        assert lookup == {"600519": "600519.SH"}


# ---------------------------------------------------------------------------
# apply_config_mapping 端到端 (港股, 不出网)
# ---------------------------------------------------------------------------

def _config(**maps) -> ExtConfig:
    return ExtConfig(
        id="hk_ext", label="港股扩展", mode="snapshot",
        fields=[ExtField("symbol", "string"), ExtField("code", "string")],
        **maps,
    )


class TestApplyConfigMappingHK:
    def test_computed_symbol_from_hk_bare_code(self, tmp_path):
        cfg = _config(
            symbol_map={"type": "computed", "from": "code"},
            code_map={"type": "mapped", "col": "code"},
        )
        df = pl.DataFrame({"code": ["00700", "600519"]})
        out = apply_config_mapping(df, cfg, tmp_path)
        assert out["symbol"].to_list() == ["00700.HK", "600519.SH"]

    def test_mapped_hk_bare_symbol_normalized(self, tmp_path):
        cfg = _config(symbol_map={"type": "mapped", "col": "sym"})
        df = pl.DataFrame({"sym": ["00700", "09988"]})
        out = apply_config_mapping(df, cfg, tmp_path)
        assert out["symbol"].to_list() == ["00700.HK", "09988.HK"]
        # code 由 symbol 去后缀自动生成。
        assert out["code"].to_list() == ["00700", "09988"]

    def test_strip_exchange_code_from_hk_symbol(self, tmp_path):
        cfg = _config(
            symbol_map={"type": "mapped", "col": "symbol"},
            code_map={"type": "computed", "from": "symbol", "method": "strip_exchange"},
        )
        df = pl.DataFrame({"symbol": ["00700.HK", "600519.SH"]})
        out = apply_config_mapping(df, cfg, tmp_path)
        assert out["code"].to_list() == ["00700", "600519"]

    def test_hk_lookup_used_in_mapping(self, tmp_path):
        # 维表命中: 8xxxx 人民币柜台裸码经 instruments_hk 准确归一。
        _seed_hk(tmp_path, [{"code": "80700", "symbol": "80700.HK", "name": "腾讯-R"}])
        cfg = _config(
            symbol_map={"type": "computed", "from": "code"},
            code_map={"type": "mapped", "col": "code"},
        )
        df = pl.DataFrame({"code": ["80700"]})
        out = apply_config_mapping(df, cfg, tmp_path)
        assert out["symbol"].to_list() == ["80700.HK"]

    def test_ambiguous_hk_code_raises_through_mapping(self, tmp_path):
        cfg = _config(
            symbol_map={"type": "computed", "from": "code"},
            code_map={"type": "mapped", "col": "code"},
        )
        df = pl.DataFrame({"code": ["80700"]})  # 无维表, 非 0 开头 → 不猜
        with pytest.raises(ValueError, match=r"\.HK"):
            apply_config_mapping(df, cfg, tmp_path)
