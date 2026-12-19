"""Per-symbol quote provenance for API readers; never fetch or mutate market data."""
from __future__ import annotations

import math
from datetime import datetime, time

from app import market_time
from app.market_time import CN_TZ


def cn_now() -> datetime:
    """晚绑定到 ``market_time.cn_now`` (调用时才查模块属性)。

    🔴 不能写 ``from app.market_time import cn_now``: 本模块是在
    ``kline._daily_freshness`` 等处**函数内惰性导入**的。若进程里的首次导入
    恰好落在某个测试对 ``market_time.cn_now`` 的补丁窗口内 (如
    ``test_etf_adj_factor.etf_pipeline``夹具), import 会把冻结时钟永久绑进
    本模块 —— 补丁还原后本模块仍读冻结时间, 让后续按真实时间断言的
    ``test_quote_freshness`` 无故变红。调用时查属性则补丁生效、还原也生效
    (与 ``stock_analyzer._TODAY_BY_MARKET`` 的 lambda 晚绑定同一口径)。
    本函数自身仍是模块属性, ``monkeypatch.setattr(quote_freshness, "cn_now", ...)``
    的既有缝隙不受影响。
    """
    return market_time.cn_now()
from app.services import trading_day


class QuoteFreshness:
    def __init__(self, *, now: datetime | None = None, trading: bool | None = None,
                 enabled: bool = True, paused: bool = False, interval: float = 6,
                 feed_fresh: bool = False) -> None:
        self.now = (now or cn_now()).astimezone(CN_TZ)
        self.trading = trading
        self.enabled, self.paused = enabled, paused
        self.max_age_ms = max(90_000, interval * 3_000)
        # 全局行情流是否新鲜 (最近成功拉取过): 用于把"单标的无当日数据"从
        # 连接问题里区分出来 — 流是通的而它没有, 多半是停牌而非断链。
        self.feed_fresh = feed_fresh

    @classmethod
    def for_request(cls, request):
        now = cn_now()
        qs = getattr(request.app.state, "quote_service", None)
        fetched_at = float(getattr(qs, "_fetched_at", 0) or 0)
        feed_fresh = bool(fetched_at) and (now.timestamp() * 1000 - fetched_at) < 600_000
        return cls(now=now, trading=trading_day.cached_verdict(now),
                   enabled=bool(qs and getattr(qs, "_enabled", False)),
                   paused=bool(qs and getattr(qs, "_paused", False)),
                   interval=getattr(qs, "_interval", 6) if qs else 6,
                   feed_fresh=feed_fresh)

    def describe(self, row: dict | None, *, historical: bool = False) -> dict:
        row = row or {}
        data_date = str(row.get("date") or "")[:10] or None
        stamp = row.get("quote_ts", row.get("timestamp"))
        quote_dt = None
        try:
            stamp = float(stamp)
            if not math.isfinite(stamp) or stamp <= 0:
                raise ValueError
            quote_dt = datetime.fromtimestamp(stamp / 1000, CN_TZ)
            data_date = quote_dt.date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = None
        out = {"data_date": data_date, "quote_ts": stamp,
               "checked_at": int(self.now.timestamp() * 1000), "max_age_ms": self.max_age_ms}

        def result(state, message):
            return {**out, "state": state, "message": message}

        try:
            price = float(row.get("close", row.get("last_price")))
            valid = math.isfinite(price) and price > 0
        except (TypeError, ValueError):
            valid = False
        if not valid:
            return result("missing", "暂无可用行情，请检查数据源或稍后重试")
        if quote_dt and quote_dt > self.now.replace(microsecond=0) and (quote_dt - self.now).total_seconds() > 60:
            return result("unknown", "行情时间异常，请检查数据源时间")
        today, clock = self.now.date(), self.now.time()
        trading = self.trading is not False and self.now.weekday() < 5
        if historical or not trading or clock < time(9, 30):
            return result("historical", "历史行情，按实际数据日期显示")
        if data_date is None or data_date < today.isoformat():
            # 全局流新鲜且服务在跑, 唯独该标的没有当日数据 — 排除断链, 最可能是
            # 停牌 (或所选源不覆盖该标的), 不再误导用户去"检查连接"。
            if self.feed_fresh and self.enabled and not self.paused:
                return result("suspended", "可能停牌或数据源无该标的当日行情，显示最后有效数据")
            return result("stale", "行情已过期，保留最近有效数据；请检查连接及所选源对该标的的支持范围")
        if data_date > today.isoformat():
            return result("unknown", "行情日期异常，请检查数据源")
        if row.get("prepared_daily"):
            return result("historical", "日K补齐数据，尚未取得实时行情")
        if self.paused:
            return result("paused", "实时行情暂时暂停，保留最近有效数据")
        if not self.enabled:
            return result("disabled", "实时行情未开启，保留最近有效数据")
        if stamp is None:
            return result("unknown", "当日数据缺少行情时间，无法确认实时性")
        active = clock < time(11, 30) or time(13) <= clock < time(15)
        reference = self.now if active else datetime.combine(today, time(11, 30) if clock < time(13) else time(15), CN_TZ)
        if reference.timestamp() * 1000 - stamp > self.max_age_ms:
            return result("delayed", "行情更新延迟，保留最近有效数据，请检查数据源与连接")
        return result("live", "实时行情") if active else result("historical", "休盘行情，按最后有效时间显示")
