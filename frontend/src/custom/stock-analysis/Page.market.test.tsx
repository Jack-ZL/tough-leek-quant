// @vitest-environment jsdom
// 个股分析页的市场接线回归闸 (CONTRIBUTING §7: 组件内禁止按市场分支, 能力住适配器):
//   1. 🔴 搜索框必须把全局市场传进 StockFinancialSearch —— 不传则缺省 CN,
//      港股态仍搜 A 股表, 港股永远搜不到 (本页此前唯一的港股断点)。
//   2. 🔴 港股态 assetTypes 仅 stock: 后端港股搜索无指数帧, 带 index 是假承诺。
//   3. 🔴 点位提醒按 **symbol 的市场** 闸门: 港股禁用 + 说明 (监控引擎只由 A 股
//      盘中轮询驱动, 规则存了永不触发 —— 静默失效比明说不支持更误导); A 股照常。
//      能力跟标的走而不是跟全局市场走: 切市场后「上次查看」可恢复另一市场标的。
//   4. 🔴 能力表 Record<Market, …> 穷举, 港股 supported 必须显式 false。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MARKETS } from '@/lib/market'

const h = vi.hoisted(() => ({
	searchProps: null as null | Record<string, unknown>,
	alertDialogSymbols: [] as string[],
	reportsList: vi.fn(),
	klineDaily: vi.fn(),
	hkDaily: vi.fn(),
	levels: vi.fn(),
}))

vi.mock('@/lib/api', async importActual => {
	const actual = await importActual<typeof import('@/lib/api')>()
	return {
		...actual,
		api: {
			...actual.api,
			stockAnalysisReportsList: (...a: unknown[]) => h.reportsList(...a),
			klineDaily: (...a: unknown[]) => h.klineDaily(...a),
			hkDaily: (...a: unknown[]) => h.hkDaily(...a),
			stockAnalysisLevels: (...a: unknown[]) => h.levels(...a),
		},
	}
})

// 搜索框换桩: 记录传入的 market/assetTypes/placeholder, 并暴露两个选股按钮。
vi.mock('@/components/financials/StockFinancialSearch', () => ({
	StockFinancialSearch: (props: Record<string, unknown>) => {
		h.searchProps = props
		const onSelect = props.onSelect as (s: string, n: string) => void
		return (
			<div>
				<button data-testid="pick-hk" onClick={() => onSelect('00700.HK', '腾讯控股')}>pick-hk</button>
				<button data-testid="pick-cn" onClick={() => onSelect('600519.SH', '贵州茅台')}>pick-cn</button>
			</div>
		)
	},
}))

vi.mock('@/components/stock-analysis/AnalysisKChart', () => ({
	AnalysisKChart: () => <div data-testid="kchart" />,
	LEVEL_GROUPS: {},
}))
vi.mock('@/components/stock-analysis/StockProfilePanel', () => ({ StockProfilePanel: () => null }))
vi.mock('@/components/StockPreviewDialog', () => ({ StockPreviewDialog: () => null }))
vi.mock('@/components/stock-analysis/PriceAlertDialog', () => ({
	PriceAlertDialog: (props: { symbol: string }) => {
		h.alertDialogSymbols.push(props.symbol)
		return <div data-testid="price-alert-dialog" />
	},
}))

import { StockAnalysis } from './Page'
import { setMarket } from '@/lib/marketStore'
import { PRICE_ALERT_SUPPORT, STOCK_SEARCH_CONFIG } from '@/lib/stock-analysis-market-support'

const ROWS = [
	{ date: '2026-11-19', open: 10, high: 11, low: 9, close: 10.5, volume: 1000 },
	{ date: '2026-11-20', open: 10.5, high: 11, low: 10, close: 11, volume: 1100 },
]

let host: HTMLDivElement | null = null
let root: Root | null = null

beforeEach(() => {
	Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
	localStorage.clear()
	setMarket('CN')
	h.searchProps = null
	h.alertDialogSymbols = []
	h.reportsList.mockReset().mockResolvedValue({ reports: [] })
	h.klineDaily.mockReset().mockResolvedValue({ symbol: '600519.SH', rows: ROWS })
	h.hkDaily.mockReset().mockResolvedValue({ symbol: '00700.HK', rows: ROWS, empty_reason: null })
	h.levels.mockReset().mockResolvedValue({ levels: {}, close: 11 })
	host = document.createElement('div')
	document.body.appendChild(host)
})

afterEach(() => {
	root?.unmount()
	root = null
	host?.remove()
	host = null
})

async function mount(): Promise<void> {
	const client = new QueryClient({
		defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
	})
	root = createRoot(host!)
	await act(async () => {
		root!.render(
			<QueryClientProvider client={client}>
				<StockAnalysis />
			</QueryClientProvider>,
		)
	})
}

/** react-query 通知批处理需要多轮微任务, 单次 act flush 不够 — 轮询等待断言成立。 */
async function settled(check: () => void): Promise<void> {
	await vi.waitFor(async () => {
		await act(async () => { await new Promise(r => setTimeout(r, 0)) })
		check()
	}, { timeout: 3000 })
}

async function click(testId: string): Promise<void> {
	const el = host!.querySelector(`[data-testid="${testId}"]`)!
	await act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
}

function alertButton(): HTMLButtonElement {
	const btn = [...host!.querySelectorAll('button')].find(b => b.textContent?.includes('点位提醒'))
	expect(btn).toBeDefined()
	return btn as HTMLButtonElement
}

it('默认 A 股态: 搜索传 market=CN, 资产范围与占位保持原样', async () => {
	await mount()
	await settled(() => expect(h.searchProps).not.toBeNull())
	expect(h.searchProps!.market).toBe('CN')
	expect(h.searchProps!.assetTypes).toBe('stock,index')
	expect(h.searchProps!.placeholder).toBeUndefined()
})

it('港股态: 搜索传 market=HK, 仅搜个股, 占位提示港股口径', async () => {
	setMarket('HK')
	await mount()
	await settled(() => expect(h.searchProps).not.toBeNull())
	expect(h.searchProps!.market).toBe('HK')
	expect(h.searchProps!.assetTypes).toBe('stock')
	expect(String(h.searchProps!.placeholder)).toContain('港股')
})

it('港股标的: 点位提醒禁用并给出原因, 点击不开对话框', async () => {
	await mount()
	await click('pick-hk')
	await settled(() => expect(alertButton().disabled).toBe(true))
	expect(alertButton().title).toBe(PRICE_ALERT_SUPPORT.HK.hint)
	await act(async () => { alertButton().dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	expect(host!.querySelector('[data-testid="price-alert-dialog"]')).toBeNull()
	expect(h.alertDialogSymbols).toHaveLength(0)
})

it('A 股标的: 点位提醒照常可用, 点击打开对话框', async () => {
	await mount()
	await click('pick-cn')
	await settled(() => expect(alertButton().disabled).toBe(false))
	expect(alertButton().title).toBe('设置价格点位提醒')
	await act(async () => { alertButton().dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	await settled(() => expect(host!.querySelector('[data-testid="price-alert-dialog"]')).not.toBeNull())
	expect(h.alertDialogSymbols).toContain('600519.SH')
})

it('提醒能力跟标的市场走, 不跟全局市场走', async () => {
	await mount()
	await click('pick-cn')
	await settled(() => expect(alertButton().disabled).toBe(false))
	// 全局切到港股, 已选 A 股标的的提醒仍可用
	await act(async () => { setMarket('HK') })
	await settled(() => expect(alertButton().disabled).toBe(false))
	// 换港股标的 → 禁用; 再切回 A 股全局, 港股标的仍禁用
	await click('pick-hk')
	await settled(() => expect(alertButton().disabled).toBe(true))
	await act(async () => { setMarket('CN') })
	await settled(() => expect(alertButton().disabled).toBe(true))
})

it('能力表穷举所有市场, 港股点位提醒显式关闭', () => {
	for (const m of MARKETS) {
		expect(STOCK_SEARCH_CONFIG[m]).toBeDefined()
		expect(PRICE_ALERT_SUPPORT[m]).toBeDefined()
	}
	expect(PRICE_ALERT_SUPPORT.CN.supported).toBe(true)
	expect(PRICE_ALERT_SUPPORT.HK.supported).toBe(false)
	expect(PRICE_ALERT_SUPPORT.HK.hint).toBeTruthy()
	expect(STOCK_SEARCH_CONFIG.HK.assetTypes).not.toContain('index')
})