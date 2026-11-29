// @vitest-environment jsdom
// 跨市场落空引导回归闸:
//   1. 🔴 A股态搜港股标的(如「小米集团」)落空时, 必须提示「切换到港股搜索」,
//      点击真的切全局市场 —— 否则用户以为「搜不到=没有」, 正是本次用户反馈的坑。
//   2. 🔴 港股态搜 A 股标的对称提示「切换到A股搜索」。
//   3. 🔴 当前市场有结果 / 两边都空 / 未显式传 market(旧调用方) → 不探测、不提示。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const h = vi.hoisted(() => ({ search: vi.fn() }))

vi.mock('@/lib/api', async importActual => {
	const actual = await importActual<typeof import('@/lib/api')>()
	return { ...actual, api: { ...actual.api, instrumentSearch: (...a: unknown[]) => h.search(...a) } }
})

import { StockFinancialSearch } from './StockFinancialSearch'
import { getMarket, setMarket } from '@/lib/marketStore'
import type { Market } from '@/lib/market'

const HK_HIT = { symbol: '01810.HK', name: '小米集团-W', code: '01810', asset_type: 'stock' }
const CN_HIT = { symbol: '600519.SH', name: '贵州茅台', code: '600519', asset_type: 'stock' }

let host: HTMLDivElement | null = null
let root: Root | null = null

beforeEach(() => {
	Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
	localStorage.clear()
	setMarket('CN')
	h.search.mockReset()
	host = document.createElement('div')
	document.body.appendChild(host)
})

afterEach(() => {
	root?.unmount()
	root = null
	host?.remove()
	host = null
})

async function mount(market?: Market): Promise<void> {
	const client = new QueryClient({
		defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
	})
	root = createRoot(host!)
	await act(async () => {
		root!.render(
			<QueryClientProvider client={client}>
				<StockFinancialSearch market={market} assetTypes="stock" onSelect={() => {}} />
			</QueryClientProvider>,
		)
	})
}

async function type(text: string): Promise<void> {
	const input = host!.querySelector('input')!
	await act(async () => {
		const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!
		setter.call(input, text)
		input.dispatchEvent(new Event('input', { bubbles: true }))
	})
}

async function settled(check: () => void): Promise<void> {
	await vi.waitFor(async () => {
		await act(async () => { await new Promise(r => setTimeout(r, 0)) })
		check()
	}, { timeout: 3000 })
}

function switchButton(): HTMLButtonElement | undefined {
	return [...host!.querySelectorAll('button')].find(b => b.textContent?.includes('切换到')) as HTMLButtonElement | undefined
}

it('A股态搜港股标的落空 → 提示切换到港股, 点击真的切市场', async () => {
	h.search.mockImplementation((_q: string, _l: number, _a: unknown, market?: string) =>
		Promise.resolve({ results: market === 'HK' ? [HK_HIT] : [] }))
	await mount('CN')
	await type('小米集团')
	await settled(() => expect(switchButton()).toBeDefined())
	expect(host!.textContent).toContain('在港股有匹配')
	expect(host!.textContent).toContain('小米集团-W')
	expect(switchButton()!.textContent).toBe('切换到港股搜索')
	await act(async () => { switchButton()!.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	expect(getMarket()).toBe('HK')
})

it('港股态搜 A 股标的落空 → 对称提示切换到 A 股', async () => {
	setMarket('HK')
	h.search.mockImplementation((_q: string, _l: number, _a: unknown, market?: string) =>
		Promise.resolve({ results: market === 'HK' ? [] : [CN_HIT] }))
	await mount('HK')
	await type('贵州茅台')
	await settled(() => expect(switchButton()).toBeDefined())
	expect(host!.textContent).toContain('在A股有匹配')
	expect(switchButton()!.textContent).toBe('切换到A股搜索')
	await act(async () => { switchButton()!.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
	expect(getMarket()).toBe('CN')
})

it('当前市场有结果 → 不提示切换, 也不发跨市场探测', async () => {
	h.search.mockResolvedValue({ results: [CN_HIT] })
	await mount('CN')
	await type('贵州茅台')
	await settled(() => expect(host!.textContent).toContain('贵州茅台'))
	expect(switchButton()).toBeUndefined()
	expect(h.search.mock.calls.every(c => c[3] === 'CN')).toBe(true)
})

it('两个市场都搜空 → 只有普通空态, 无切换按钮', async () => {
	h.search.mockResolvedValue({ results: [] })
	await mount('CN')
	await type('不存在的标的')
	await settled(() => expect(host!.textContent).toContain('未找到匹配的股票'))
	expect(switchButton()).toBeUndefined()
})

it('未显式传 market 的旧调用方 → 不探测另一市场', async () => {
	h.search.mockImplementation((_q: string, _l: number, _a: unknown, market?: string) =>
		Promise.resolve({ results: market === 'HK' ? [HK_HIT] : [] }))
	await mount(undefined)
	await type('小米集团')
	await settled(() => expect(host!.textContent).toContain('未找到匹配的股票'))
	expect(switchButton()).toBeUndefined()
	expect(h.search.mock.calls.every(c => c[3] === undefined)).toBe(true)
})