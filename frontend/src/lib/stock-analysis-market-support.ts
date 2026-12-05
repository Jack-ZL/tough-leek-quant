/**
 * 个股分析页的市场能力与搜索口径表(CONTRIBUTING §7: 组件内禁止按市场分支,
 * 能力开关/文案住适配器; 同一维度的多张市场表必须 `Record<Market, …>` 穷举)。
 *
 * 与 `board-market-support.ts` 的分工: 那边管看板的估值/情绪区块, 这边管选股
 * 入口与盘中提醒能力。看板本身按 symbol 后缀分派(Page.tsx 的 `symbolMarket`),
 * 不读本表。
 */
import type { Market } from '@/lib/market'

/** 搜索入口口径: 资产范围 + 占位文案。 */
export interface StockSearchConfig {
	/**
	 * 传给搜索端点的 asset_types。港股搜索后端只支持个股(无指数帧),
	 * 带上 index 会让用户以为能搜港股指数却永远搜不到。
	 */
	readonly assetTypes: string
	/** null = 用 StockFinancialSearch 的缺省占位(A 股文案保持原样)。 */
	readonly placeholder: string | null
}

export const STOCK_SEARCH_CONFIG: Record<Market, StockSearchConfig> = {
	CN: { assetTypes: 'stock,index', placeholder: null },
	HK: { assetTypes: 'stock', placeholder: '搜索港股代码/名称,如 00700 或 腾讯' },
}

/** 盘中点位提醒能力。 */
export interface PriceAlertSupport {
	readonly supported: boolean
	/** 不支持时给用户的解释(null = 支持, 用按钮缺省 title)。 */
	readonly hint: string | null
	/** 关键价位推荐端点(`/api/stock-analysis/levels`)是否覆盖该市场(后端按 market 分派日K读取, 双市场均覆盖)。 */
	readonly keyLevels: boolean
}

/**
 * 监控引擎已按市场分桶轮询(`quote_service` 的 CN 实时轮 + HK 腾讯延时快照轮),
 * 双市场规则都会触发。港股快照是延时行情, 全链路读接口 `quote_delay_minutes`
 * 标注(见 `QuoteDelayBadge`), 不在前端写死分钟数。
 */
export const PRICE_ALERT_SUPPORT: Record<Market, PriceAlertSupport> = {
	CN: { supported: true, hint: null, keyLevels: true },
	HK: { supported: true, hint: null, keyLevels: true },
}