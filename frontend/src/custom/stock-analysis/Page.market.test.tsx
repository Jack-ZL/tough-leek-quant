// @vitest-environment jsdom
// 个股分析页的市场接线回归闸 (CONTRIBUTING §7: 组件内禁止按市场分支, 能力住适配器):
//   1. 🔴 搜索框必须把全局市场传进 StockFinancialSearch —— 不传则缺省 CN,
//      港股态仍搜 A 股表, 港股永远搜不到 (本页此前唯一的港股断点)。
//   2. 🔴 港股态 assetTypes 仅 stock: 后端港股搜索无指数帧, 带 index 是假承诺。
//   3. 🔴 点位提醒按 **symbol 的市场** 闸门: 港股个股已接监控引擎(price 规则,
//      快照延时由弹窗内徽章标注), 两市场 supported=true; 能力跟标的走而不是跟
//      全局市场走: 切市场后「上次查看」可恢复另一市场标的。
//   4. 🔴 能力表 Record<Market, …> 穷举; 两市场 keyLevels 均显式 true
//      (/levels 后端按 market 分派日K读取; 现价基准仍由看板日K收盘价供给)。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MARKETS } from '@/lib/market'

const h = vi.hoisted(() => ({
	searchProps: null as null | Record<string, unknown>,
	alertDialogSymbols: [] as string[],
	alertDialogPrices: [] as (number | null)[],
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
	PriceAlertDialog: (props: { symbol: string; initialCurrentPrice?: number | null }) => {
		h.alertDialogSymbols.push(props.symbol)
		h.alertDialogPrices.push(props.initialCurrentPrice ?? null)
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
	h.alertDialogPrices = []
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

it('港股标的: 点位提醒可用(监控引擎已接港股), 点击开对话框并传看板收盘价为现价', async () => {
	await mount()
	await click('pick-hk')
	await settled(() => expect(alertButton().disabled).toBe(false))
	expect(alertButton().title).toBe('设置价格点位提醒')
	await act(async () => { alertButton().dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	await settled(() => expect(host!.querySelector('[data-testid="price-alert-dialog"]')).not.toBeNull())
	expect(h.alertDialogSymbols).toContain('00700.HK')
	// HK 无 CN 关键价位端点, 现价基准必须来自看板日K最新收盘(ROWS 末根 close=11)
	expect(h.alertDialogPrices).toContain(11)
})

it('A 股标的: 点位提醒照常可用, 点击打开对话框', async () => {
	await mount()
	await click('pick-cn')
	await settled(() => expect(alertButton().disabled).toBe(false))
	expect(alertButton().title).toBe('设置价格点位提醒')
	await act(async () => { alertButton().dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	await settled(() => expect(host!.querySelector('[data-testid="price-alert-dialog"]')).not.toBeNull())
	expect(h.alertDialogSymbols).toContain('600519.SH')
	expect(h.alertDialogPrices).toContain(11)
})

it('提醒能力跟标的市场走, 不跟全局市场走', async () => {
	await mount()
	await click('pick-cn')
	await settled(() => expect(alertButton().disabled).toBe(false))
	// 全局切到港股, 已选 A 股标的的提醒仍可用
	await act(async () => { setMarket('HK') })
	await settled(() => expect(alertButton().disabled).toBe(false))
	// 换港股标的 → 仍可用(能力跟标的走, 港股已接监控引擎); 切回 A 股全局后港股标的照常打开
	await click('pick-hk')
	await settled(() => expect(alertButton().disabled).toBe(false))
	await act(async () => { setMarket('CN') })
	await settled(() => expect(alertButton().disabled).toBe(false))
	await act(async () => { alertButton().dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	await settled(() => expect(h.alertDialogSymbols).toContain('00700.HK'))
})

it('能力表穷举所有市场, 两市场点位提醒与关键价位均显式开启', () => {
	for (const m of MARKETS) {
		expect(STOCK_SEARCH_CONFIG[m]).toBeDefined()
		expect(PRICE_ALERT_SUPPORT[m]).toBeDefined()
	}
	expect(PRICE_ALERT_SUPPORT.CN.supported).toBe(true)
	expect(PRICE_ALERT_SUPPORT.CN.keyLevels).toBe(true)
	expect(PRICE_ALERT_SUPPORT.HK.supported).toBe(true)
	expect(PRICE_ALERT_SUPPORT.HK.hint).toBeNull()
	expect(PRICE_ALERT_SUPPORT.HK.keyLevels).toBe(true)
	expect(STOCK_SEARCH_CONFIG.HK.assetTypes).not.toContain('index')
})