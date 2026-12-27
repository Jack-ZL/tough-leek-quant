"""Capability 定义(§5.1)。

业务代码只依赖 CapabilitySet,不读 tiers.yaml,不感知"档位"。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Cap(StrEnum):
    """所有 capability 的命名常量。新增能力时只在这里加一行。"""

    QUOTE_BY_SYMBOL        = "quote.by_symbol"
    QUOTE_BATCH            = "quote.batch"
    QUOTE_POOL             = "quote.pool"
    KLINE_DAILY_BY_SYMBOL  = "kline.daily.by_symbol"
    KLINE_DAILY_BATCH      = "kline.daily.batch"
    KLINE_MINUTE_BY_SYMBOL = "kline.minute.by_symbol"
    KLINE_MINUTE_BATCH     = "kline.minute.batch"
    INTRADAY               = "intraday"
    INTRADAY_BATCH         = "intraday.batch"
    INTRADAY_UNIVERSE      = "intraday.universe"
    DEPTH5                 = "depth5"
    DEPTH5_BATCH           = "depth5.batch"
    WEBSOCKET              = "websocket"
    FINANCIAL              = "financial"
    ADJ_FACTOR             = "adj_factor"


@dataclass(slots=True, frozen=True)
class CapabilityLimits:
    """单个 capability 的运行时限制。"""
    rpm: int | None = None        # 次/分钟,None 表示未知或不限
    batch: int | None = None      # 标的/次
    subscribe: int | None = None  # WS 订阅上限


class CapabilitySet:
    """探测得到的"用户当前可用能力"。业务代码的唯一真理源。"""

    def __init__(self, caps: dict[Cap, CapabilityLimits] | None = None) -> None:
        self._caps: dict[Cap, CapabilityLimits] = dict(caps or {})
        # P1-12 layer1: 静态互补授权记录 cap → 互补源名。仅当 TickFlow 原生
        # 缺该能力、由免费内置源补授时写入; 取数点经 complement_of() 把请求
        # 路由到互补源, 避免授权后误走 TickFlow SDK。不持久化 (每次探测重算)。
        self._complements: dict[Cap, str] = {}
        # 0.5.x: 探测时刻的原生能力快照 — grant()/grant_complement() 的补授
        # 不进这里, has_native() 据此拒绝「插件补授 → 误发原生兜底请求」。
        self._native = frozenset(self._caps)

    def has_native(self, cap: Cap) -> bool:
        """仅探测时的原生能力。插件补授不能授权向原生服务发出兜底请求。"""
        return cap in self._native

    def has(self, cap: Cap) -> bool:
        return cap in self._caps

    def limits(self, cap: Cap) -> CapabilityLimits | None:
        return self._caps.get(cap)

    def require(self, cap: Cap) -> CapabilityLimits:
        """断言可用,否则抛 CapabilityDenied。"""
        if cap not in self._caps:
            raise CapabilityDenied(cap)
        return self._caps[cap]

    def all(self) -> dict[Cap, CapabilityLimits]:
        return dict(self._caps)

    def grant(self, cap: Cap, limits: CapabilityLimits | None = None) -> None:
        """补授一个能力 (不覆盖已有)。用于自定义数据源: 用户配了自定义分钟源时,
        即使无 TickFlow Pro+ 也补上 KLINE_MINUTE_BATCH, 使所有 capset.has() 检查通过。"""
        if cap not in self._caps:
            self._caps[cap] = limits or CapabilityLimits()

    def grant_complement(self, cap: Cap, provider_name: str) -> None:
        """P1-12 layer1: 由静态互补源补授能力并记录来源 (不覆盖 TickFlow 原生能力)。

        与 grant() 的区别: 记录「这个能力是免费内置源顶上来的」, 取数点用
        complement_of() 识别后把请求路由给互补源, 而不是调 TickFlow SDK。
        """
        if cap not in self._caps:
            self._caps[cap] = CapabilityLimits()
            self._complements[cap] = provider_name

    def complement_of(self, cap: Cap) -> str | None:
        """P1-12 layer1: 返回该能力的静态互补源名; TickFlow 原生具备时为 None。"""
        return self._complements.get(cap)

    def to_dict(self) -> dict[str, dict]:
        return {
            str(cap): {
                "rpm": lim.rpm,
                "batch": lim.batch,
                "subscribe": lim.subscribe,
            }
            for cap, lim in self._caps.items()
        }


_SOURCE_SETUP = "请在「设置 → 数据源」中配置"
_DATA_NAMES = {
    Cap.KLINE_DAILY_BATCH: "批量日 K",
    Cap.KLINE_MINUTE_BATCH: "分钟 K",
    Cap.INTRADAY_UNIVERSE: "全量分钟",
    Cap.DEPTH5_BATCH: "批量五档盘口",
    Cap.FINANCIAL: "财务数据",
}


def capability_hint(*caps: Cap, suggestion: str = _SOURCE_SETUP) -> str:
    """列出能满足当前操作的数据能力，多个能力表示任选其一。"""
    names = " 或".join(_DATA_NAMES.get(cap, str(cap)) for cap in caps)
    return f"需要数据源支持{names}，{suggestion}"


class CapabilityDenied(Exception):
    """请求的 capability 当前不可用。"""

    def __init__(self, cap: Cap, suggestion: str | None = None) -> None:
        self.cap = cap
        self.suggestion = suggestion or _SOURCE_SETUP
        super().__init__(capability_hint(cap, suggestion=self.suggestion))
