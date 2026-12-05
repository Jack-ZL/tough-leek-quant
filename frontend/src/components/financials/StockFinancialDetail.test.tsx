// @vitest-environment jsdom
/**
 * 港式/IFRS 报表长表(StatementView)的契约回归闸。
 *
 * 钉住的都是「静默给出误导性数据」级别的缺陷(方案改动 C / CONTRIBUTING §4、§7):
 *   1. 长表科目名必须原样展示上游港式表述, 套 A 股标签等于改写数据语义;
 *   2. 报告期切换是**前端本地过滤**(后端一次全回、不分页), 重发请求属白跑;
 *   3. 编报币种/会计准则必须可见(港股各公司币种不同, 缺了会被默认读成人民币);
 *   4. 空态给「同步本表」出路, 且后端 status:'empty' 不得冒充成功;
 *   5. 🔴 CN 市场下两个 statement 查询 never fetched —— 7 个 useFinancialTable
 *      无条件全调(hooks 数量恒定), 靠适配层 enabled:false 停用, 不是条件调 hook。
 */
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { HkFinancialsResponse, HkFinancialStatementResponse } from '@/lib/api'
import type { Market } from '@/lib/market'
import { toast } from '@/components/Toast'
import { StockFinancialDetail } from './StockFinancialDetail'

// 只 stub 组件调用链真正会打的端点; 未 stub 的方法被调到会直接 TypeError 暴露。
const apiMock = vi.hoisted(() => ({
	hkFinancials: vi.fn(),
	hkFinancialStatement: vi.fn(),
	hkSyncFinancialStatement: vi.fn(),
	financialMetrics: vi.fn(),
	financialIncome: vi.fn(),
	financialBalanceSheet: vi.fn(),
	financialCashFlow: vi.fn(),
	financialShares: vi.fn(),
}))
// aiReportStore 还从 api 模块引 friendlyStreamError, 一并给出透传桩。
vi.mock('@/lib/api', () => ({ api: apiMock, friendlyStreamError: (s: string) => s }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))
vi.mock('framer-motion', () => ({
	motion: {
		div: ({ children, ...rest }: Record<string, unknown>) => <div {...stripMotion(rest)}>{children as never}</div>,
	},
	AnimatePresence: ({ children }: { children: unknown }) => <>{children as never}</>,
}))

// framer-motion 的动画 props 传给真实 DOM 会报 unknown-prop 警告, 测试里直接丢掉
function stripMotion(props: Record<string, unknown>) {
	const out: Record<string, unknown> = {}
	for (const [k, v] of Object.entries(props)) {
		if (['initial', 'animate', 'exit', 'transition', 'variants', 'layout', 'layoutId', 'drag', 'whileHover', 'whileTap', 'custom'].includes(k)) continue
		out[k] = v
	}
	return out
}

const SYMBOL = '00700.HK'

/** 宽表 payload: 四张表共用一个 query, 这里只需让 metrics 有行、其余为空。 */
function widePayload(): HkFinancialsResponse {
	return {
		symbol: SYMBOL, synced: true, currency_warning: '',
		tables: {
			metrics: [{ period_end: '2026-06-30', eps_basic: 12.3 }],
			income: [], balance_sheet: [], cash_flow: [],
		},
	}
}

/**
 * 长表 payload: 两期 items 一次全回(后端不分页)。科目名刻意用港式表述,
 * 与 A 股字段表标签(营业收入/营业利润/净利润)不同, 便于断言「没被套标签」。
 */
function statementPayload(table: 'income' | 'balance'): HkFinancialStatementResponse {
	if (table === 'balance') {
		return {
			symbol: SYMBOL, table, synced: true,
			report_currency: 'CNY', account_standard: 'IFRS',
			report_dates: ['2026-06-30'],
			items: [{ item_name: '总资产', report_date: '2026-06-30', amount: 1_500_000_000_000, yoy_ratio: 5.5 }],
		}
	}
	return {
		symbol: SYMBOL, table, synced: true,
		report_currency: 'CNY', account_standard: 'IFRS',
		report_dates: ['2026-06-30', '2025-12-31'],
		items: [
			{ item_code: 'turnover', item_name: '营业额', report_date: '2026-06-30', amount: 320_000_000_000, yoy_ratio: 8.5 },
			{ item_name: '经营溢利', report_date: '2026-06-30', amount: 96_000_000_000, yoy_ratio: 12.3 },
			{ item_name: '股东应占溢利', report_date: '2026-06-30', amount: 80_000_000_000, yoy_ratio: null },
			{ item_code: 'turnover', item_name: '营业额', report_date: '2025-12-31', amount: 600_000_000_000, yoy_ratio: 10.0 },
			{ item_name: '经营溢利', report_date: '2025-12-31', amount: 180_000_000_000, yoy_ratio: 9.9 },
		],
	}
}

/** 空长表: 后端确认「该标的没有这张报表」, items/report_dates 皆空。 */
function emptyStatementPayload(table: 'income' | 'balance'): HkFinancialStatementResponse {
	return { symbol: SYMBOL, table, synced: false, report_dates: [], items: [] }
}

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
	Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
	vi.resetAllMocks()
	host = document.createElement('div')
	document.body.append(host)
	root = createRoot(host)
	client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
	apiMock.hkFinancials.mockResolvedValue(widePayload())
	apiMock.hkFinancialStatement.mockImplementation(async (_s: string, table: 'income' | 'balance') => statementPayload(table))
	apiMock.hkSyncFinancialStatement.mockResolvedValue({ symbol: SYMBOL, table: 'income', status: 'ok', rows: 42 })
	// CN 五个端点: 空数据即可, 本测试只关心「谁被调、谁没被调」。
	apiMock.financialMetrics.mockResolvedValue({ data: [] })
	apiMock.financialIncome.mockResolvedValue({ data: [] })
	apiMock.financialBalanceSheet.mockResolvedValue({ data: [] })
	apiMock.financialCashFlow.mockResolvedValue({ data: [] })
	apiMock.financialShares.mockResolvedValue({ data: [] })
})

afterEach(async () => {
	await act(async () => root.unmount())
	client.clear()
	host.remove()
})

async function mount(market: Market, symbol: string, name: string) {
	await act(async () => root.render(<QueryClientProvider client={client}>
		<StockFinancialDetail symbol={symbol} name={name} market={market} />
	</QueryClientProvider>))
}

/** react-query 的通知批处理需要多个微任务轮次, 每轮先 act 冲一次定时器再断言。 */
async function settled(marker: string | RegExp) {
	await vi.waitFor(async () => {
		await act(async () => { await new Promise(r => setTimeout(r, 0)) })
		expect(host.textContent).toMatch(marker)
	}, { timeout: 3000 })
}

function text(): string {
	return host.textContent ?? ''
}

/** tab 按钮文本恰好等于标签; 用全等避免「利润表」误中「利润表明细」。 */
async function clickTab(label: string) {
	const button = [...host.querySelectorAll('button')].find(b => b.textContent === label)
	expect(button, `找不到 tab: ${label}`).toBeTruthy()
	await act(async () => { button!.click(); await new Promise(r => setTimeout(r, 10)) })
}

async function clickSync() {
	const button = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('同步本表'))
	expect(button, '找不到「同步本表」按钮').toBeTruthy()
	await act(async () => { button!.click(); await new Promise(r => setTimeout(r, 10)) })
}

function bodyRows(): HTMLTableRowElement[] {
	return [...host.querySelectorAll<HTMLTableRowElement>('tbody tr')]
}

it('港股长表渲染上游原始科目名, 不套 A 股科目标签', async () => {
	await mount('HK', SYMBOL, '腾讯控股')
	await clickTab('利润表明细')
	await settled('营业额')
	const t = text()
	// 上游港式/IFRS 表述原样展示(含宽表没有的明细科目语义)
	expect(t).toContain('经营溢利')
	expect(t).toContain('股东应占溢利')
	// 🔴 A 股 income 字段表标签不得出现: 套标签 = 静默改写数据语义(CONTRIBUTING §4)
	expect(t).not.toContain('营业收入')
	expect(t).not.toContain('营业利润')
	expect(t).not.toContain('净利润')
	// 长表三列头 + 金额/同比格式化(amount→亿, pct 已是百分点不再 ×100, null→「—」)
	expect(t).toContain('科目')
	expect(t).toContain('金额')
	expect(t).toContain('同比')
	expect(t).toContain('3200.00亿')
	expect(t).toContain('12.30%')
	expect(t).toContain('—')
	// 默认选中最新一期: 只渲染 2026-06-30 的 3 行, 不是两期混排
	expect(bodyRows()).toHaveLength(3)
})

it('报告期下拉切换走本地过滤, 不重发长表请求', async () => {
	await mount('HK', SYMBOL, '腾讯控股')
	await clickTab('利润表明细')
	await settled('营业额')
	// 挂载时 income/balance 两个长表查询各取一次(7 hook 全调), 此后不应再涨
	const callsAfterMount = apiMock.hkFinancialStatement.mock.calls.length
	expect(callsAfterMount).toBe(2)

	const select = host.querySelector('select[aria-label="报告期"]') as HTMLSelectElement
	expect(select).toBeTruthy()
	expect([...select.options].map(o => o.value)).toEqual(['2026-06-30', '2025-12-31'])

	// 用原生 setter 绕过 React 的 value tracker, 再派发 change 触发 onChange
	const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!
	await act(async () => {
		setter.call(select, '2025-12-31')
		select.dispatchEvent(new Event('change', { bubbles: true }))
		await new Promise(r => setTimeout(r, 10))
	})

	// 切到旧一期: 只剩该期 2 行, 金额/同比换成旧期数值
	expect(bodyRows()).toHaveLength(2)
	expect(text()).toContain('6000.00亿')
	expect(text()).toContain('9.90%')
	expect(text()).not.toContain('12.30%')
	// 🔴 核心断言: 后端一次全回、不分页, 切期重发请求只是白跑一趟
	expect(apiMock.hkFinancialStatement.mock.calls.length).toBe(callsAfterMount)
	// 也不得偷偷带 report_date 参数重查(适配层契约: 前端过滤)
	expect(apiMock.hkFinancialStatement.mock.calls.every(c => c.length === 2)).toBe(true)
})

it('长表头部展示编报币种与会计准则', async () => {
	await mount('HK', SYMBOL, '腾讯控股')
	await clickTab('利润表明细')
	await settled('营业额')
	const t = text()
	// 港股各公司编报币种不同(腾讯 CNY / 汇丰 HKD), 缺了会被默认读成人民币
	expect(t).toContain('编报币种')
	expect(t).toContain('CNY')
	expect(t).toContain('准则')
	expect(t).toContain('IFRS')
	// 市场级口径说明行同样以后端 meta 为准
	expect(t).toContain('本标的编报币种 CNY。')
})

it('长表空态给出「同步本表」出路, 同步成功报行数、empty 不冒充成功', async () => {
	apiMock.hkFinancialStatement.mockImplementation(async (_s: string, table: 'income' | 'balance') => emptyStatementPayload(table))
	await mount('HK', SYMBOL, '腾讯控股')
	await clickTab('利润表明细')
	await settled('同步本表')
	// 空态即契约: 解释为什么空(按标的单独同步) + 给出路(同步本表)
	expect(text()).toContain(`还没有 ${SYMBOL} 的港式报表明细`)
	expect(text()).toContain('长表按标的单独同步')

	// 利润表明细 → 后端 table 参数必须是 'income', 且带上 symbol
	await clickSync()
	expect(apiMock.hkSyncFinancialStatement).toHaveBeenCalledWith(SYMBOL, 'income')
	expect(toast).toHaveBeenCalledWith('已同步 42 行', 'success')

	// 资负表明细 → 'balance'; 两个 tab 各自映射, 不得写死
	vi.mocked(toast).mockClear()
	apiMock.hkSyncFinancialStatement.mockResolvedValue({ symbol: SYMBOL, table: 'balance', status: 'ok', rows: 31 })
	await clickTab('资负表明细')
	await settled('同步本表')
	await clickSync()
	expect(apiMock.hkSyncFinancialStatement).toHaveBeenCalledWith(SYMBOL, 'balance')
	expect(toast).toHaveBeenCalledWith('已同步 31 行', 'success')

	// 🔴 后端 status:'empty'(抓取失败与上游真空同报此值) ⇒ 提示分支, 不是「已同步 0 行」
	vi.mocked(toast).mockClear()
	apiMock.hkSyncFinancialStatement.mockResolvedValue({ symbol: SYMBOL, table: 'balance', status: 'empty', rows: 0 })
	await clickSync()
	expect(toast).toHaveBeenCalledWith(expect.stringContaining('上游没有该标的的这张报表'), 'error')
	expect(toast).not.toHaveBeenCalledWith(expect.stringContaining('已同步'), 'success')
})

it('CN 市场下两个 statement 查询 never fetched, 组件正常渲染(hooks 恒定契约)', async () => {
	await mount('CN', '600000', '浦发银行')
	await settled('核心指标')
	// 多冲几轮定时器, 确保不是「还没来得及发」而是「根本不会发」
	await act(async () => { await new Promise(r => setTimeout(r, 30)) })

	// 🔴 7 个 useFinancialTable 无条件全调, CN 的 statement 查询靠 enabled:false
	// 停用 ⇒ 长表端点零调用; 若有人改成条件调 hook, React 会先报 hooks 数量错。
	expect(apiMock.hkFinancialStatement).toHaveBeenCalledTimes(0)
	expect(apiMock.hkFinancials).toHaveBeenCalledTimes(0)
	// CN 自己的五张宽表查询正常发出(hooks 确实在跑, 不是整个组件没挂载)
	expect(apiMock.financialMetrics).toHaveBeenCalledWith('600000')
	expect(apiMock.financialShares).toHaveBeenCalledWith('600000')

	// 组件正常渲染: CN tab 集没有长表入口, 空数据走 CN 空态文案
	expect(text()).toContain('浦发银行')
	expect(text()).toContain('股本')
	expect(text()).not.toContain('利润表明细')
	expect(text()).not.toContain('资负表明细')
	expect(text()).toContain('暂无核心指标数据')
	expect(host.querySelector('select[aria-label="报告期"]')).toBeNull()
})
