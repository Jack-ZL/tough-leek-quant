import type {MonitorRule} from '@/lib/api'
import {fmtAssetPrice} from '@/lib/format'
import type {Market} from '@/lib/market'
import {symbolMarket} from '@/lib/marketContent'
import {CHART_COLORS} from '@/lib/lightweight-model'

export type PriceAlertDirection = 'up' | 'down'

export interface PointPriceAlert {
	rule: MonitorRule
	direction: PriceAlertDirection
	target: number
}

export interface MonitorPriceLine {
	value: number
	label: string
	color: string
}

export function parsePointPriceAlert(rule: MonitorRule, symbol?: string): PointPriceAlert | null {
	if (
		rule.type !== 'price'
		|| rule.scope !== 'symbols'
		|| rule.symbols.length !== 1
		|| (symbol != null && rule.symbols[0] !== symbol)
		|| rule.conditions.length !== 1
	) return null

	const condition = rule.conditions[0]
	if (condition.field !== 'close' || !['>=', '<='].includes(condition.op)) return null
	if (typeof condition.value !== 'number' || !Number.isFinite(condition.value) || condition.value <= 0) return null

	return {
		rule,
		direction: condition.op === '>=' ? 'up' : 'down',
		target: condition.value,
	}
}

export function inferPriceAlertDirection(
	target: number,
	currentPrice: number | null | undefined,
): PriceAlertDirection {
	return currentPrice != null && Number.isFinite(currentPrice) && target < currentPrice ? 'down' : 'up'
}

export function buildPriceAlertMessage(
	name: string,
	symbol: string,
	direction: PriceAlertDirection,
	target: number,
	assetType?: string,
): string {
	return `${name || symbol}股价${direction === 'up' ? '上穿' : '下穿'} ${fmtAssetPrice(target, assetType)}`
}

/** 提醒线颜色与图表涨跌 token 同源; 港股K线沿用同一套红涨绿跌 token, 差异住查表不住分支。 */
const PRICE_LINE_COLORS: Record<Market, {up: string; down: string}> = {
	CN: CHART_COLORS,
	HK: CHART_COLORS,
}

export function buildMonitorPriceLines(rules: MonitorRule[], symbol: string): MonitorPriceLine[] {
	// 展示层允许未知市场兜底默认 token(见 lib/market.ts 文件头口径)。
	const colors = PRICE_LINE_COLORS[symbolMarket(symbol) ?? 'CN']
	return rules.flatMap(rule => {
		if (!rule.enabled) return []
		const alert = parsePointPriceAlert(rule, symbol)
		if (!alert) return []
		const isUp = alert.direction === 'up'
		return [{
			value: alert.target,
			label: `${isUp ? '上穿' : '下穿'} ${fmtAssetPrice(alert.target, rule.asset_type)}`,
			color: isUp ? colors.up : colors.down,
		}]
	})
}
