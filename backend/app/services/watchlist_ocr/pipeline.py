"""截图 → OCR 文本 → 抽代码 → instruments 校验。"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import polars as pl

from app.services.instrument_sync_hk import HK_INSTRUMENT_RELPATH
from app.services.watchlist_ocr.provider import OcrProvider, get_ocr_provider

logger = logging.getLogger(__name__)

# A 股 / ETF 六位代码；含 OCR 常见拆分：5881 70 / 5881\n70
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_SPLIT_CODE_RE = re.compile(r"(?<!\d)(\d{3,5})\s+(\d{1,3})(?!\d)")
# 港股显式写法：00700.HK / 80700.HK（人民币柜台 8xxxx 必须带后缀才认）。
_HK_SUFFIXED_RE = re.compile(r"(?<!\d)(\d{5})\.HK\b", re.IGNORECASE)
# 港股裸码只认 0 开头（港币柜台 0xxxx）：5 位数字噪音大（价格/数量等），
# 0 前缀 + 前后无数字才抽；其余 5 位裸码不猜，须显式 .HK。
_HK_BARE_RE = re.compile(r"(?<!\d)(0\d{4})(?!\d)")


@dataclass
class ImportCandidate:
    code: str
    symbol: str | None
    name: str | None
    matched: bool
    already_in_watchlist: bool = False
    # 未匹配时的具体原因（通达信板块导入用：市场标识冲突 / 行形态不认）。
    # 只加不改语义，其余导入路径留空即可。
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _find_codes(text: str) -> list[str]:
    """按出现顺序去重抽取 A 股六位码与港股代码（CSV/粘贴/OCR 共用）。

    三类命中合并后按出现位置排序：6 位 A 股码、显式 .HK 的 5 位码、
    0 开头 5 位裸码。5 位与 6 位键长度不同，不会互相覆盖；同一代码的
    多种写法（00700 / 00700.HK）只保留首次出现。
    """
    hits: list[tuple[int, str]] = []
    for regex in (_CODE_RE, _HK_SUFFIXED_RE, _HK_BARE_RE):
        hits.extend((m.start(1), m.group(1)) for m in regex.finditer(text))
    hits.sort(key=lambda h: h[0])
    seen: set[str] = set()
    codes: list[str] = []
    for _, code in hits:
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def extract_codes(text: str) -> list[str]:
    """从 OCR 文本按出现顺序去重抽取证券代码（A 股六位 + 港股）。"""
    if not text:
        return []

    # 先把「5881 70」这类拆分拼回六位，再统一匹配
    def _join_split(m: re.Match[str]) -> str:
        joined = m.group(1) + m.group(2)
        return joined if len(joined) == 6 else m.group(0)

    normalized = _SPLIT_CODE_RE.sub(_join_split, text)
    return _find_codes(normalized)


def build_instrument_lookups(data_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """构建 code→symbol、symbol→name（A 股股票 + ETF + 港股）。"""
    code_to_symbol: dict[str, str] = {}
    symbol_to_name: dict[str, str] = {}

    paths: list[Path] = [
        data_dir / "instruments" / "instruments.parquet",
        data_dir / HK_INSTRUMENT_RELPATH,
    ]
    etf_dir = data_dir / "instruments_etf"
    if etf_dir.is_dir():
        paths.extend(sorted(etf_dir.glob("*.parquet")))

    for path in paths:
        if not path.exists():
            continue
        try:
            df = pl.read_parquet(path, glob=False)
            if "symbol" not in df.columns:
                continue
            has_code = "code" in df.columns
            has_name = "name" in df.columns
            for row in df.iter_rows(named=True):
                symbol = str(row.get("symbol") or "").strip()
                if not symbol:
                    continue
                code = str(row.get("code") or "").strip() if has_code else ""
                # 6 位 = A 股/ETF，5 位 = 港股；按代码长度收编，不做市场字面量分支。
                if not (len(code) in (5, 6) and code.isdigit()):
                    bare = symbol.split(".", 1)[0]
                    if len(bare) in (5, 6) and bare.isdigit():
                        code = bare
                if len(code) in (5, 6) and code.isdigit():
                    code_to_symbol.setdefault(code, symbol)
                if has_name:
                    name = str(row.get("name") or "").strip()
                    if name:
                        symbol_to_name.setdefault(symbol, name)
        except Exception as e:  # noqa: BLE001
            logger.debug("read instruments %s failed: %s", path, e)

    return code_to_symbol, symbol_to_name


def resolve_candidates(
    codes: list[str],
    code_to_symbol: dict[str, str],
    symbol_to_name: dict[str, str],
    existing_symbols: set[str] | None = None,
) -> list[ImportCandidate]:
    existing = existing_symbols or set()
    out: list[ImportCandidate] = []
    for code in codes:
        symbol = code_to_symbol.get(code)
        matched = symbol is not None
        name = symbol_to_name.get(symbol) if symbol else None
        out.append(
            ImportCandidate(
                code=code,
                symbol=symbol,
                name=name,
                matched=matched,
                already_in_watchlist=bool(symbol and symbol in existing),
            )
        )
    return out


def import_watchlist_image(
    image_bytes: bytes,
    data_dir: Path,
    *,
    existing_symbols: set[str] | None = None,
    provider: OcrProvider | None = None,
) -> dict[str, Any]:
    """识别截图并返回候选列表（不写入自选）。"""
    ocr = provider or get_ocr_provider()
    if not ocr.available():
        raise RuntimeError(
            f"OCR 引擎「{ocr.name}」不可用。请安装 Tesseract："
            "macOS 执行 brew install tesseract；"
            "Windows 可安装 UB Mannheim 发行版或执行 choco install tesseract；"
            "Linux/Docker 安装 tesseract-ocr（官方镜像已内置）。"
        )

    text = ocr.extract_text(image_bytes)
    codes = extract_codes(text)
    code_to_symbol, symbol_to_name = build_instrument_lookups(data_dir)
    candidates = resolve_candidates(codes, code_to_symbol, symbol_to_name, existing_symbols)

    matched = [c for c in candidates if c.matched]
    unmatched = [c for c in candidates if not c.matched]

    return {
        "provider": ocr.name,
        "raw_text": text,
        "codes": codes,
        "candidates": [c.to_dict() for c in candidates],
        "matched_count": len(matched),
        "unmatched_count": len(unmatched),
    }
