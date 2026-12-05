// @vitest-environment jsdom
// 港股维表浏览页的契约回归闸 (CONTRIBUTING §7 / §9):
//   1. 服务端分页 —— offset/limit 必须透传给 api, 翻页不能拿本地切片冒充;
//   2. q 变更必须重置 offset=0, 否则新过滤条件下旧页码越界 ⇒ 空页误导;
//   3. 「未同步」与「无匹配」是两种空态, 混在一起会让用户以为搜错词而不是没数据;
//   4. lot_size 为 null 渲染「—」, 显示成 0 等于伪造每手股数。
// 骨架仿 hk-dividends/Page.test.tsx: vi.hoisted + importActual 部分替换 stub api。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { type HkInstrumentsResponse } from '@/lib/api'
import { HkInstruments } from './Page'

type Opts = { q?: string; includeCnyCounter?: boolean; limit?: number; offset?: number } | undefined

const h = vi.hoisted(() => ({
	impl: null as null | ((opts?: { q?: string; includeCnyCounter?: boolean; limit?: number; offset?: number }) => Promise<unknown>),
}))

vi.mock('@/lib/api', async importActual => {
	const actual = await importActual<typeof import('@/lib/api')>()
	return {
		...actual,
		api: {
			...actual.api,
			hkInstruments: (opts?: { q?: string; includeCnyCounter?: boolean; limit?: number; offset?: number }) => {
				if (!h.impl) throw new Error('测试未配置 hkInstruments 桩')
				return h.impl(opts)
			},
		},
	}
})

/** 记录每次请求参数, 用于断言 offset/q/includeCnyCounter 透传。 */
const calls: NonNullable<Opts>[] = []

type Item = HkInstrumentsResponse['items'][number]

function item(over: Partial<Item> = {}): Item {
	return {
		symbol: '00700.HK', name: '腾讯控股', industry: '软件服务',
		listing_date: '2004-06-16', lot_size: 100, is_cny_counter: false, hkd_counter: null,
		...over,
	}
}

/** 模拟后端: 固定 symbol 升序 + slice(offset, limit), 共 total 条连号标的。 */
function pagedPayload(total: number) {
	return (opts?: NonNullable<Opts>): HkInstrumentsResponse => {
		const offset = opts?.offset ?? 0
		const limit = opts?.limit ?? 50
		const items = Array.from({ length: Math.max(0, Math.min(limit, total - offset)) }, (_, i) =>
			item({ symbol: `${String(offset + i + 1).padStart(5, '0')}.HK`, name: `标的${offset + i + 1}` }),
		)
		return { total, items, synced: true }
	}
}

let root: Root | null = null
let host: HTMLElement | null = null

beforeEach(() => {
	Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
	localStorage.clear()
	h.impl = null
	calls.length = 0
	host = document.createElement('div')
	document.body.append(host)
})

afterEach(() => {
	root?.unmount()
	root = null
	host?.remove()
	host = null
})

/** 挂载页面。retry 关掉, 否则失败路径要等指数退避。 */
async function mount(): Promise<HTMLElement> {
	const client = new QueryClient({
		defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
	})
	root = createRoot(host!)
	await act(async () => {
		root!.render(
			<QueryClientProvider client={client}>
				<MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
					<HkInstruments />
				</MemoryRouter>
			</QueryClientProvider>,
		)
	})
	return host!
}

/** react-query 的通知批处理需要多个微任务轮次, act 单次空 flush 不够 — 轮询等待。 */
async function settled(marker: string | RegExp): Promise<void> {
	await vi.waitFor(async () => {
		await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
		expect(text()).toMatch(marker)
	}, { timeout: 3000 })
}

function text(): string {
	return host?.textContent ?? ''
}

function button(label: string): HTMLButtonElement {
	const b = [...host!.querySelectorAll('button')].find(el => el.textContent === label)
	if (!b) throw new Error(`找不到按钮: ${label}`)
	return b
}

/** React 受控 input 直接赋 value 不触发 onChange, 必须走原生 setter + input 事件。 */
async function type(el: HTMLInputElement, value: string): Promise<void> {
	const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
	await act(async () => {
		setter.call(el, value)
		el.dispatchEvent(new Event('input', { bubbles: true }))
	})
}

it('翻页把 offset/limit 透传给 api, 并渲染新一页的行', async () => {
	h.impl = async opts => { calls.push(opts ?? {}); return pagedPayload(120)(opts) }
	await mount()
	await settled('00001.HK')
	expect(calls[0]).toMatchObject({ limit: 50, offset: 0 })
	expect(text()).toContain('第 1–50 条，共 120 条')

	await act(async () => { button('下一页').click() })
	await settled('00051.HK')
	// 🔴 关键: 第二页必须来自服务端 offset=50, 而不是本地对第一页再切片
	expect(calls.some(c => c.offset === 50 && c.limit === 50)).toBe(true)
	expect(text()).toContain('第 51–100 条，共 120 条')
	expect(text()).not.toContain('00001.HK')
})

it('q 变更(debounce 后)重置 offset=0, 不带着旧页码查新关键词', async () => {
	h.impl = async opts => { calls.push(opts ?? {}); return pagedPayload(120)(opts) }
	await mount()
	await settled('00001.HK')
	await act(async () => { button('下一页').click() })
	await settled('00051.HK')
	expect(calls.some(c => c.offset === 50)).toBe(true)

	const search = host!.querySelector<HTMLInputElement>('input[aria-label="搜索港股标的"]')!
	await type(search, '腾讯')
	// debounce 300ms 是真实定时器, waitFor 轮询覆盖
	await vi.waitFor(() => {
		expect(calls.some(c => c.q === '腾讯')).toBe(true)
	}, { timeout: 3000 })
	// 🔴 关键: 新关键词只能配 offset=0; 「新 q + 旧 offset」会查到越界空页
	expect(calls.filter(c => c.q === '腾讯').every(c => c.offset === 0)).toBe(true)
})

it('勾选「含人民币柜台」把 includeCnyCounter=true 透传, 并回到第一页', async () => {
	h.impl = async opts => { calls.push(opts ?? {}); return pagedPayload(120)(opts) }
	await mount()
	await settled('00001.HK')
	// 默认不含人民币柜台(双柜台同一份基本面, 重复展示会误导)
	expect(calls[0]?.includeCnyCounter).toBe(false)
	await act(async () => { button('下一页').click() })
	await settled('00051.HK')

	const box = host!.querySelector<HTMLInputElement>('input[aria-label="含人民币柜台"]')!
	await act(async () => { box.click() })
	await vi.waitFor(() => {
		expect(calls.some(c => c.includeCnyCounter === true)).toBe(true)
	}, { timeout: 3000 })
	expect(calls.filter(c => c.includeCnyCounter === true).every(c => c.offset === 0)).toBe(true)
})

it('synced=false 显示「尚未同步」引导, 而不是「无匹配标的」', async () => {
	h.impl = async () => ({ total: 0, items: [], synced: false })
	await mount()
	await settled('港股维表尚未同步')
	const t = text()
	expect(t).toContain('数据')
	// 🔴 关键: 没同步过 ≠ 搜不到, 两种空态不得混淆
	expect(t).not.toContain('无匹配标的')
})

it('synced=true 且 total=0 显示「无匹配标的」, 而不是「尚未同步」', async () => {
	h.impl = async () => ({ total: 0, items: [], synced: true })
	await mount()
	await settled('无匹配标的')
	expect(text()).not.toContain('尚未同步')
})

it('分页边界按钮 disabled: 首页上一页禁用, 末页下一页禁用', async () => {
	h.impl = async opts => { calls.push(opts ?? {}); return pagedPayload(120)(opts) }
	await mount()
	await settled('00001.HK')
	expect(button('上一页').disabled).toBe(true)
	expect(button('下一页').disabled).toBe(false)

	await act(async () => { button('下一页').click() })
	await settled('00051.HK')
	expect(button('上一页').disabled).toBe(false)
	expect(button('下一页').disabled).toBe(false)

	await act(async () => { button('下一页').click() })
	await settled('00101.HK')
	expect(text()).toContain('第 101–120 条，共 120 条')
	expect(button('上一页').disabled).toBe(false)
	expect(button('下一页').disabled).toBe(true)
})

it('lot_size 为 null 渲染「—」, 不得显示成 0', async () => {
	h.impl = async () => ({
		total: 2, synced: true,
		items: [
			item({ symbol: '00001.HK', name: null, lot_size: null }),
			item({ symbol: '00002.HK', lot_size: 100 }),
		],
	})
	await mount()
	await settled('00001.HK')
	const rows = [...host!.querySelectorAll('tbody tr')]
	const nullRow = rows.find(tr => tr.textContent?.includes('00001.HK'))!
	const okRow = rows.find(tr => tr.textContent?.includes('00002.HK'))!
	// 第 5 列是每手股数: null ⇒ 「—」, 有值 ⇒ 原样展示
	expect(nullRow.querySelectorAll('td')[4].textContent).toBe('—')
	expect(okRow.querySelectorAll('td')[4].textContent).toBe('100')
	// name 为 null 同样渲染「—」
	expect(nullRow.querySelectorAll('td')[1].textContent).toBe('—')
})

it('翻页取数中页脚仍跟随旧数据, 且翻页按钮禁用防连点', async () => {
	let releaseSecond!: (v: HkInstrumentsResponse) => void
	h.impl = async opts => {
		calls.push(opts ?? {})
		if ((opts?.offset ?? 0) === 0) return pagedPayload(120)(opts)
		return new Promise<HkInstrumentsResponse>(resolve => { releaseSecond = resolve })
	}
	await mount()
	await settled('00001.HK')
	await act(async () => { button('下一页').click() })
	await vi.waitFor(() => {
		expect(calls.some(c => c.offset === 50)).toBe(true)
	}, { timeout: 3000 })
	await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
	// keepPreviousData: 表格仍是第一页, 页脚不得拿新 offset 配旧数据
	expect(text()).toContain('00001.HK')
	expect(text()).toContain('第 1–50 条，共 120 条')
	expect(text()).not.toContain('第 51–100 条')
	expect(text()).toContain('1 / 3')
	// 🔴 取数中两个翻页按钮都禁用, 连点不会让 offset 连续跳页、页码与内容脱节
	expect(button('上一页').disabled).toBe(true)
	expect(button('下一页').disabled).toBe(true)
	await act(async () => { releaseSecond(pagedPayload(120)({ offset: 50, limit: 50 })) })
	await settled('00051.HK')
	expect(text()).toContain('第 51–100 条，共 120 条')
	expect(text()).toContain('2 / 3')
	expect(button('下一页').disabled).toBe(false)
})
