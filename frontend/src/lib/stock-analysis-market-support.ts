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
}

/**
 * 🔴 港股 `false` 是**事实**而不是保守默认: 规则引擎(`strategy/monitor.py`)只由
 * `quote_service` 的 A 股盘中轮询驱动, 港股没有实时链路 —— 规则能保存但永不触发。
 * 不置 false 就是「静默失效」: 用户设了提醒以为会响, 比明说不支持危险得多。
 * 港股实时链路接通后翻 true 并补测试。
 */
export const PRICE_ALERT_SUPPORT: Record<Market, PriceAlertSupport> = {
	CN: { supported: true, hint: null },
	HK: { supported: false, hint: '港股暂不支持盘中点位提醒:监控引擎仅在 A 股盘中轮询运行,规则保存后也不会触发' },
}