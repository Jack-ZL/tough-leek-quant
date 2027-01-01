// 后端 API 客户端 — 全项目统一入口
//
// Dev: Vite 按启动脚本解析出的 BACKEND_HOST/BACKEND_PORT 代理 /api
// Prod:同源(FastAPI 托管前端 dist)

import { toast } from '@/components/Toast'
import { type Market } from './market'
import type { NavLayout } from './navLayout'
import type { ScreenerColumnProfiles } from './screenerColumnProfiles'
import type { StockInfoBarLayout } from './stock-info-fields'
import type {
	ChartIndicatorDefinition,
	ChartIndicatorLibrary,
	IndicatorEvaluation,
	IndicatorEvaluationRequest,
	IndicatorImportPreview,
	IndicatorLibraryResponse,
	IndicatorPackage
} from './custom-chart-indicators'
import type {
	EngineCalendarPreset,
	EngineInputCatalog,
	EngineJobPlan,
	EngineJobPreview,
	EngineJobRecord,
	EngineJobRequest,
	EngineResearchReport,
	EngineScheduleCalendar,
	EngineScheduleDelivery,
	EngineScheduleRecord,
	EngineScheduleRequest,
	EngineSnapshotSummary
} from './engineJobTypes'
import type { EnginePriceChoice, EnginePriceVariant } from './engineJobTypes'

export type { EngineJobPlan, EngineJobRecord, EngineJobRequest, EngineResearchReport } from './engineJobTypes'

const BASE = ''

type RequestOptions = RequestInit & {
	responseType?: 'json' | 'blob' | 'response'
	/** 为 true 时不弹错误 toast（由调用方自行汇总提示，如多图串行队列） */
	quiet?: boolean
	/** 请求超时毫秒数; null 关闭。默认 30s — 后端依赖 polars, 偶发挂起时无超时
	 *  会占满浏览器同源连接池, 拖垮整页所有请求 (表现为全部排队"已停止")。 */
	timeoutMs?: number | null
}

export class ApiError extends Error {
	readonly status: number
	readonly retryAfterMs?: number

	constructor(message: string, status: number, retryAfterMs?: number) {
		super(message)
		this.name = 'ApiError'
		this.status = status
		this.retryAfterMs = retryAfterMs
	}
}

export interface WatchlistPrepareResult {
	symbol: string
	status: 'ready' | 'no_data' | 'unsupported' | 'failed' | 'busy'
	message: string
}

/**
 * 把浏览器 fetch 抛出的裸网络错误文案翻译成可操作的提示。
 * 各浏览器文案不同: Chrome "Failed to fetch" / Safari "network error" / "Load failed"。
 * 典型根因: 后端等 AI 首包期间流式连接被代理/网关按空闲超时切断, 或 AI 服务繁忙。
 */
export function friendlyStreamError(message: string | undefined | null): string {
	if (!message) return ''
	if (/failed to fetch|network error|load failed|networkerror/i.test(message)) {
		return '网络连接中断: 通常是 AI 服务繁忙, 或代理/网关超时切断了长连接, 请重试'
	}
	return message
}

const DEFAULT_REQUEST_TIMEOUT_MS = 30_000
/** 同步计算型接口 (回测/筛选等) 的放宽超时: 合法耗时可能远超轮询类接口。 */
const COMPUTE_REQUEST_TIMEOUT_MS = 300_000
/** 扩展数据拉取类长请求: 跟随后端配置的单次超时 (timeoutSeconds, 默认 30s) + 10s 解析/写盘缓冲。
 *  浏览器端 fetch 默认 30s abort 会先于后端超时触发, 大响应接口 (如全量集合竞价
 *  /day, 后端超时 120s) 必须把这层同步放宽。 */
const extPullTimeoutMs = (timeoutSeconds?: number) => (timeoutSeconds ?? 30) * 1000 + 10_000

async function request<T>(path: string, init?: RequestOptions): Promise<T> {
	const { quiet, responseType = 'json', timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, ...fetchInit } = init ?? {}
	const isFormData = fetchInit.body instanceof FormData
	const headers: Record<string, string> = {}
	if (!isFormData) headers['Content-Type'] = 'application/json'
	// 合并调用方传入的 headers (此前会被整体覆盖丢弃)
	Object.assign(headers, fetchInit.headers as Record<string, string> | undefined)
	// 同时支持调用方主动取消 (如切股 AbortSignal) 与默认防挂起超时:
	// 只有超时触发时才弹超时提示，调用方主动取消原样抛出 AbortError 供 TanStack Query 静默取消。
	const callerSignal = fetchInit.signal ?? undefined
	const ctl = timeoutMs != null ? new AbortController() : undefined
	const timeoutSeconds = Math.round((timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS) / 1000)
	let timedOut = false
	let timer: number | undefined
	const onCallerAbort = () => ctl?.abort(callerSignal?.reason)
	if (ctl) {
		if (callerSignal?.aborted) {
			ctl.abort(callerSignal.reason)
		} else {
			callerSignal?.addEventListener('abort', onCallerAbort, { once: true })
			timer = window.setTimeout(() => {
				timedOut = true;
				ctl.abort()
			}, timeoutMs!)
		}
	}
	let res: Response
	try {
		res = await fetch(`${BASE}${path}`, {
			...fetchInit,
			headers,
			...(ctl ? { signal: ctl.signal } : {}),
		})
	} catch (err) {
		if (timedOut && err instanceof DOMException && err.name === 'AbortError') {
			const msg = `请求超时（${timeoutSeconds}s）· ${path.split('?')[0]}`
			if (!quiet) toast(msg, 'error')
			throw new ApiError(msg, 0)
		}
		throw err
	} finally {
		if (timer !== undefined) window.clearTimeout(timer)
		callerSignal?.removeEventListener('abort', onCallerAbort)
	}
	if (!res.ok) {
		let detail = ''
		try {
			const j = JSON.parse(await res.text())
			const raw = j.detail ?? j.message ?? ''
			if (Array.isArray(raw)) {
				// FastAPI 422 校验错误: [{type, loc, msg, input}, ...] → 取 msg 拼接
				detail = raw.map((e: any) => e?.msg || String(e)).join('; ')
			} else if (typeof raw === 'string') {
				detail = raw
			} else if (raw && typeof raw === 'object') {
				detail = typeof raw.message === 'string' ? raw.message : JSON.stringify(raw)
			}
		} catch { /* ignore */
		}
		const msg = detail || `${res.status} ${res.statusText}`
		// 401 (未登录/会话过期) 不弹 toast — 由全局认证拦截器统一跳登录页, 避免刷屏
		if (res.status !== 401 && !quiet) toast(msg, 'error')
		const retryAfter = Number(res.headers.get('Retry-After'))
		throw new ApiError(msg, res.status, retryAfter > 0 && Number.isFinite(retryAfter) ? retryAfter * 1000 : undefined)
	}
	if (responseType === 'response') return res as T
	return (responseType === 'blob' ? res.blob() : res.json()) as Promise<T>
}

// ===== Capabilities =====
export interface CapabilityLimits {
	rpm: number | null
	batch: number | null
	subscribe: number | null
}

export interface CapabilitiesResponse {
	label: string
	capabilities: Record<string, CapabilityLimits>
}

// ===== Financials =====
export interface FinancialStatus {
	available: boolean
	tables: Record<string, { rows: number; symbols: number }>
	last_sync: Record<string, string>
	/** 服务端是否正在同步(手动触发)——驱动"同步中"UI 并防重复点击 */
	syncing?: boolean
}

export interface FinancialMetricRecord {
	symbol?: string
	period_end: string
	announce_date?: string | null
	eps_basic?: number | null
	eps_diluted?: number | null
	bps?: number | null
	ocfps?: number | null
	roe?: number | null
	roe_diluted?: number | null
	roa?: number | null
	gross_margin?: number | null
	net_margin?: number | null
	debt_to_asset_ratio?: number | null
	revenue_yoy?: number | null
	net_income_yoy?: number | null
	operating_cash_to_revenue?: number | null
	inventory_turnover?: number | null

	[key: string]: any
}

export interface FinancialIncomeRecord {
	symbol?: string
	period_end: string
	announce_date?: string | null
	revenue?: number | null
	operating_cost?: number | null
	operating_profit?: number | null
	total_profit?: number | null
	net_income?: number | null
	net_income_attributable?: number | null
	basic_eps?: number | null
	diluted_eps?: number | null

	[key: string]: any
}

export interface FinancialBalanceSheetRecord {
	symbol?: string
	period_end: string
	announce_date?: string | null
	total_assets?: number | null
	total_current_assets?: number | null
	cash_and_equivalents?: number | null
	total_liabilities?: number | null
	total_equity?: number | null
	equity_attributable?: number | null

	[key: string]: any
}

export interface FinancialCashFlowRecord {
	symbol?: string
	period_end: string
	announce_date?: string | null
	net_operating_cash_flow?: number | null
	net_investing_cash_flow?: number | null
	net_financing_cash_flow?: number | null
	capex?: number | null
	net_cash_change?: number | null

	[key: string]: any
}

export interface FinancialSharesRecord {
	symbol?: string
	period_end: string
	announce_date?: string | null
	total_shares?: number | null
	float_shares?: number | null

	[key: string]: any
}

/**
 * `GET /api/hk/status` 里的单块画像。
 *
 * 🔴 ``rows === 0`` 在个股日K/enriched 上是**「没统计」哨兵**, 不是「零行」——
 * 与 A 股 `DailyStats` 同一约定(逐日分区全量 count 太贵)。判断「有没有数据」
 * 要看 `trading_days` / `symbols_covered`, 不能看 `rows`。指数表数据量小,
 * `rows` 是精确值。
 */
export interface HkKlineStats {
	rows: number
	earliest_date: string | null
	latest_date: string | null
	trading_days: number
	/** 最新一个 date= 分区里的 distinct symbol 数 */
	symbols_covered: number
	/** 仅 enriched 表有: 列数 */
	fields?: number
}

/** `GET /api/hk/status` 的维表块。双柜台拆分是港股独有口径。 */
export interface HkInstrumentsStats {
	rows: number
	symbols_covered: number
	/** 有名字的标的数 —— 名字缺失说明维表是降级续用的旧快照 */
	named: number
	latest_as_of: string | null
	/** 港币柜台数 */
	hkd_counters: number
	/** 人民币柜台数(``is_cny_counter``); 算「港股有多少只」时要扣掉 */
	cny_counters: number
	industries: number
}

/** `GET /api/hk/status` 的复权因子块。凭据缺失/失效时 enriched 整轮零行。 */
export interface HkAdjFactorStats {
	rows: number
	symbols_covered: number
	has_coverage: boolean
	/**
	 * 🔴 ``coverage.json`` 文件在但读不出来(schema 版本不符/JSON 损坏)。
	 * 与「从来没跑过」(两者都 false)必须区分: 前者要查版本迁移, 后者只需等同步。
	 */
	coverage_unreadable: boolean
	covered: number
	uncovered: number
	coverage_updated_at: string | null
}

/**
 * `GET /api/hk/status` —— 港股数据画像。
 *
 * 🔴 **不复用 `/api/data/status`**: 那个端点只统计 A 股, 且带服务端缓存
 * (`DataStatusCache`), 靠写入路径调 `invalidate_data_cache` 保持一致; 港股写入链
 * 没有这个钩子, 套上去就会「同步完画像还是旧的」。一致性交给前端 query 失效。
 *
 * 每块独立 try/except: 单个目录损坏只让那一块变 `null`, 不整页 500。
 */
export interface HkDataStatus {
	instruments: HkInstrumentsStats | null
	daily: HkKlineStats | null
	enriched: HkKlineStats | null
	index_daily: HkKlineStats | null
	index_enriched: HkKlineStats | null
	adj_factor: HkAdjFactorStats | null
	/** 永不为 null(未同步时 `synced: false`) */
	financials: HkFinancialsStatus
	/** 每目录 `<key>_files` / `<key>_size_mb` + `total_size_mb` */
	storage: Record<string, number>
	checked_at: string
}

/** `GET /api/hk/instruments` —— 港股维表分页。`synced=false` 表示维表为空。 */
export interface HkInstrumentsResponse {
	total: number
	synced: boolean
	items: Array<{
		symbol: string
		name?: string | null
		is_cny_counter?: boolean | null
		hkd_counter?: string | null
		listing_date?: string | null
		industry?: string | null
		lot_size?: number | null
		[key: string]: any
	}>
}

/**
 * `POST /api/hk/sync_instruments` 结果。
 *
 * 🔴 ``status === 'empty'`` **是歧义值**: 抓取失败(保留旧维表、一行没写)与
 * 上游真的返回空都报 `empty`。UI 不能把它当成功, 只能提示「没拿到数据,
 * 请查后端日志」。
 */
export interface HkSyncInstrumentsResult {
	status: 'ok' | 'empty'
	count: number
}

/** `POST /api/hk/sync_daily` / `sync_enriched` 受理结果(异步, 走重任务槽)。 */
export interface HkSyncJobAccepted {
	job_id: string
}

/** 港股日K job 的 `result`。`enriched_uncovered` 非空说明有标的被复权凭据拒了。 */
export interface HkDailyJobResult {
	symbols?: number
	rows_written?: number
	enriched_rows?: number
	enriched_uncovered?: string[]

	[key: string]: any
}

/** 港股 enriched job 的 `result`。 */
export interface HkEnrichedJobResult {
	rows_written?: number
	uncovered?: string[]

	[key: string]: any
}

/**
 * `GET /api/hk/financials/status` —— 港股财务同步状态。
 *
 * 🔴 与 A 股 :data:`FinancialStatus` **形状不同, 刻意不合并成一个接口**: A 股是
 * 「五张表各自 rows/symbols/last_sync」, 港股是「一张宽表(四张规范表都从它投影)
 * + 两张按标的同步的长表」, 且港股同步是整批重任务、没有每表同步时间。强行对齐
 * 会造出一堆永远为 null 的字段, 读端还得猜哪个 null 是「没有」哪个是「没同步」。
 * 差异归 `lib/financial-market-adapter.ts` 归一化。
 */
export interface HkFinancialsStatus {
	synced: boolean
	rows: number
	symbols: number
	latest_report_date: string | null
	/** 每手股数已回填进港股维表的标的数(港股下单取整的依据) */
	lot_size_coverage: number | null
	/** 宽表里出现过的报告期类型(年报/中报/一季报/三季报); 未同步时后端不给这个字段 */
	period_names?: string[]
	/** 长表行数: `income` / `balance`。按单标的同步, 全市场默认为 0 */
	tables: Record<string, number>
}

/**
 * 港股财务规范化行。列集是 A 股的**子集** + 港股独有列(后端权威:
 * `HK_CANONICAL_PROJECTION` / `HK_ONLY_CANONICAL_FIELDS`)。
 *
 * 🔴 A 股有而港股宽表没有的列(周转率/现金比率族、`eps_diluted`、`roa` 之外的
 * 多数利润表/资负表明细)**不会出现在响应里**, 不是 null 而是 key 缺失。渲染层
 * 必须按市场的字段表走, 不能拿 A 股字段表去读港股行。
 */
export interface HkFinancialRow {
	symbol?: string
	period_end: string
	/** 🔴 恒为 null: 港股宽表不提供公告日, 后端刻意不拿报告期冒充。 */
	announce_date?: string | null
	fiscal_year?: number | null
	/** 年报/中报/一季报/三季报。🔴 港股财年结日不固定在年末(阿里 3 月底), 中报是审阅数不可年化。 */
	period_name?: string | null
	/** 一般企业 / 银行 / 证券 / 保险 —— 决定金融股专有字段族是否有值, 前端须据此分支。 */
	org_type?: string | null
	/** 🔴 计价币种(港币柜台 HKD / 人民币柜台 CNY), **不等于**金额列的编报币种。 */
	pricing_currency?: string | null
	lot_size?: number | null
	pe_ttm?: number | null
	pb_ttm?: number | null
	total_market_cap?: number | null

	[key: string]: any
}

/** `GET /api/hk/financials` —— 一次返回 metrics/income/balance_sheet/cash_flow 四张表 + 币种警示。 */
export interface HkFinancialsResponse {
	symbol: string
	synced: boolean
	name?: string | null
	org_type?: string | null
	pricing_currency?: string | null
	lot_size?: number | null
	latest_report_date?: string | null
	periods?: number
	/** 编报币种。只在利润表长表里(宽表无 CURRENCY_CODE), 长表未同步时缺失。 */
	report_currency?: string | null
	/** 🔴 不是装饰: 金额列是编报币种、估值列(pe_ttm/pb_ttm/total_market_cap)是港币。 */
	currency_warning: string
	tables: Record<string, HkFinancialRow[]>
}

/**
 * `GET /api/hk/financials/statement` —— 港式/IFRS 科目长表(一行一个会计科目)。
 *
 * 🔴 科目名是港式表述(「营业额」「销售及分销费用」「行政开支」「经营溢利」
 * 「融资成本」「除税前溢利」「股东应占溢利」), **不能复用 A 股科目标签**。
 */
export interface HkFinancialStatementResponse {
	symbol: string
	table: string
	synced: boolean
	report_currency?: string | null
	account_standard?: string | null
	report_dates?: string[]
	items: Record<string, any>[]
}

/**
 * `GET /api/hk/dividends` 的一行 —— 港股分红日历事件(一次公司行动)。
 *
 * 🔴 单位契约(CONTRIBUTING §3.1): `dividend_yield_pct` 是**百分比数值**,
 * `5.0` 表示 `5.0%` 而**不是** `0.05`。前端直接拼 `%` 展示, **不得再乘 100**。
 * 它是**单次派息**的股息率, 不是 TTM。
 *
 * 🔴 null 与 0 是两种不同状态, 不得互相替代(§4 fail closed):
 * - `dividend_hkd === null` 且 `parsed === false`: 源数据没给港币折算值(外币未
 *   折算/分拆/权证)。除净日仍是事实 ⇒ **整行保留**, 用 `plan` 原文兜底展示。
 * - `dividend_hkd === 0` 且 `bonus_ratio > 0`: 确认纯送转、无现金 ⇒ 股息率 `0`
 *   是正确答案, 与「算不出来」的 null 必须能区分。
 * - `raw_close === null`: 近若干个日K分区里取不到收盘(未同步/长期停牌/人民币
 *   柜台不在日K里) ⇒ `dividend_yield_pct` 为 null, 渲染「—」, **绝不**渲染 0。
 */
export interface HkDividendEvent {
	symbol: string
	/** 维表缺该标的时为 null(行不丢: 代码与除净日本身就是有用信息) */
	name: string | null
	industry: string | null
	/** 除净日(ISO `YYYY-MM-DD`)。日历的排序轴。 */
	ex_date: string
	/** 派息日; 源数据可能缺失 */
	pay_date: string | null
	/** 公告日 */
	notice_date: string | null
	/**  fiscal year, 上游给的是字符串(如 `"2026"`) */
	fiscal_year: string | null
	/** 年度分配 / 中期分配 / 二季度分配 / 三季度分配 / 特别分配 */
	report_type: string | null
	/** 分红方案原文(如「每股派港币1.0元」)。未解析时这是唯一的金额线索。 */
	plan: string | null
	dividend_hkd: number | null
	/** 送转比例(每 1 股送 N 股); 无送转时为 0 */
	bonus_ratio: number | null
	/** 方案文本是否成功解析出金额。false 时 `dividend_hkd` 必为 null。 */
	parsed: boolean
	/** 不复权收盘价。🔴 §3.2: enriched 的 OHLC 是**前复权**, 用它做分母会把有
	 *  分红史的标的股息率系统性算高, 故后端取的是 `kline_hk_daily.close`。 */
	raw_close: number | null
	/** 上面那个收盘价所属的交易日(停牌股会回落到更早的分区) */
	price_date: string | null
	dividend_yield_pct: number | null
}

/**
 * `GET /api/hk/dividends` 响应。
 *
 * 两个 count 是**数据质量信号**, 必须在 UI 上可见: 它们数的是「仍在 `items` 里、
 * 但某一列不可信」的行数, 藏起来就等于把已知缺陷伪装成完整数据。
 */
export interface HkDividendCalendarResponse {
	items: HkDividendEvent[]
	total: number
	start: string
	end: string
	market: string
	/** 恒为 `HKD`: 金额与股息率分母都是港币口径 */
	currency: string
	source: string
	/** 方案文本没能解析出金额的行数(外币未折算/分拆/权证) */
	unparsed_count: number
	/** 取不到收盘价因而算不出股息率的行数 */
	missing_close_count: number
}

/**
 * `GET /api/hk/sector-valuation` 的一行 —— 一个**恒生行业**的 TTM 股息率画像。
 *
 * 🔴 单位契约(CONTRIBUTING §3.1): 所有 `*_pct` 都是**百分比数值**(`5.0` 表示
 * `5.0%`, 不是 `0.05`), 换算已在服务层一次做完。前端**不得**再乘 100, 也禁止
 * 「小于 1 就乘 100」的启发式 —— 故这里不能用 `lib/format.ts` 的 `fmtPct`
 * (它会 ×100 并加 `+` 号, 是给小数涨跌幅用的)。
 *
 * 🔴 三个统计量**只在派息者上算**(见 `median_yield_pct`), `null` 与 `0` 是两种状态:
 * `null` = 该行业窗口内无人派息(算不出中位数), 不是「中位数为零」。
 */
export interface HkSectorValuationRow {
	industry: string
	/** 维表里该行业的成分数(港币柜台, 含无行情的) */
	member_count: number
	/** 能算出股息率的成分数 = 统计分母, 也是 `coverage_pct` 的分母 */
	priced_count: number
	/** 窗口内确有现金派息的成分数 */
	payer_count: number
	/**
	 * 有行业但**算不出**股息率的成分数(无收盘价 / 派息金额未能解析)。
	 * 🔴 这些标的**不进任何统计**, 也**绝不当成 0%** —— 把「派了但读不出多少」
	 * 说成「没派」是看不出来的伪造(§13)。UI 必须让它可见。
	 */
	excluded_count: number
	/** 派息覆盖率(%) = `payer_count / priced_count × 100`; `priced_count=0` 时为 null */
	coverage_pct: number | null
	/**
	 * **派息者**股息率中位数(%) —— 本表的主指标与默认排序键。
	 *
	 * 🔴 为什么不是全体成分: 实测全市场派息覆盖率仅 36.8%, 若把不派息的计成 0,
	 * 31 个行业里 15 个以上的中位数恰好是 `0.0`, 排序后第一屏全是并列的零 ——
	 * 一张分不出高低的温度计。故中位数只答「愿意派息的公司有多大方」, 而
	 * `coverage_pct` 答「有多少公司真的派息」, **两个数必须一起看**。
	 */
	median_yield_pct: number | null
	/**
	 * 派息者股息率均值(%)。
	 * ⚠️ 受仙股一次性派息严重扭曲(实测专业零售 均值 23.6% vs 中位数 8.1%),
	 * 只作参考, **不得**当头条数字展示。
	 */
	avg_yield_pct: number | null
	/** 派息者股息率最大值(%) */
	max_yield_pct: number | null
	/** 龙头派息者(该行业股息率最高的标的); 无派息者时为 null */
	top_symbol: string | null
	top_name: string | null
	top_yield_pct: number | null
}

/**
 * `GET /api/hk/sector-valuation` 响应。
 *
 * 🔴 `pe_available` 恒为 `false` 且带 `pe_unavailable_reason`: 方案 §10 要求
 * 「PE 中位数」, 但港股全市场 PE **无可用源**(clist 的 f9 走对本机 IP 级封禁的
 * push2; 财务宽表 `pe_ttm` 是同步时点快照被复制到每一行报告期且不带 as-of 日期)。
 * 后端把缺源如实下发, 前端**明示**而不是留一个空列 —— 空列会被读成「这个行业
 * PE 为空」, 而真相是「我们没有源」(§4 宁可明说没有)。
 *
 * 全市场口径的五个计数让「是不是全市场」**可被审计**: 方案 §10 警告过 QuantMind
 * 早期误用 141 只港股通子集而返工。恒等式
 * `Σ items[].member_count + unclassified_count === member_total`。
 */
export interface HkSectorValuationResponse {
	items: HkSectorValuationRow[]
	total: number
	market: string
	/** 恒为 `HKD`: 派息额与股息率分母都是港币口径 */
	currency: string
	source: string
	/** TTM 回看自然日数 */
	days: number
	window_start: string
	window_end: string
	/** 窗口内全市场分红事件数 */
	event_count: number
	member_total: number
	priced_total: number
	payer_total: number
	excluded_total: number
	/** 行业为空因而**不归进任何行业**的成分数(不造「未知」假行业) */
	unclassified_count: number
	pe_available: boolean
	pe_unavailable_reason: string
}

/**
 * `GET /api/hk/connect-flow` 的一行 —— 某个交易日的港股通(**南向**)资金流。
 *
 * 🔴 单位契约(CONTRIBUTING §3.1): 所有金额字段的单位都是**元**(人民币), 后端已在
 * 数据源边界把上游的「百万元」换算完成。前端**不得**再乘除任何倍数, 只负责按
 * 亿/万亿做**展示级**缩写。
 *
 * 🔴 null 与 0 是两种不同状态(§4 fail closed):
 * - `ggt_sz_*` 在 2016-12-05(深港通开通)之前为 **null**, 不是 0。
 * - 上游某天缺 `006` 合计行时 `net_buy`/`turnover` 为 **null** —— 后端刻意**不用**
 *   沪+深分通道相加兜底, 因为「合计缺失」本身就是需要暴露的异常。
 * - `index_close` 缺恒指行时回落到沪港通行, 仍可能为 null。
 */
export interface HkConnectFlowRow {
	/** 交易日(ISO `YYYY-MM-DD`)。升序排列, 前端画图无需反转。 */
	trade_date: string
	/** 净买入(元)。买入为正、卖出为负; 上游满足 `buy − sell == net_buy`。 */
	net_buy: number | null
	buy: number | null
	sell: number | null
	/** 成交额(元) = `buy + sell`。 */
	turnover: number | null
	/** 历史累计净流入(元), 自 2014-11-17 开通起, 上游逐日维护。 */
	accum_net_inflow: number | null
	/** 港股通(沪)分通道净买入(元) */
	ggt_sh_net_buy: number | null
	/** 港股通(深)分通道净买入(元); 2016-12-05 前为 null */
	ggt_sz_net_buy: number | null
	ggt_sh_turnover: number | null
	ggt_sz_turnover: number | null
	/** 恒生指数收盘(点)。资金流与指数同图对照用。 */
	index_close: number | null
	/** 恒指当日涨跌幅, **百分比数值**(`-1.89` 表示 `-1.89%`), 不得再乘 100。 */
	index_change_pct: number | null
}

/**
 * `GET /api/hk/connect-flow` 响应。
 *
 * 🔴 `net_buy_5d` / `net_buy_20d` 为 **null 表示「算不出来」**, 不是 0:
 * 窗口内不足 5/20 个交易日, 或其中任一日缺数时后端拒绝给部分和 —— 3 天的合计
 * 冒充「近 5 日净买入」在卡片上完全看不出来(§4)。前端必须渲染「—」。
 *
 * 🔴 响应里**没有**持股市值字段: 上游 `HOLD_MARKET_CAP` 口径无法定性(两种解释
 * 相差整整 2 倍)且无独立数据源可验证, 后端已在数据源层排除。宁缺勿错, 不要试图
 * 从别处补一个进来。
 */
export interface HkConnectFlowResponse {
	items: HkConnectFlowRow[]
	total: number
	start: string
	end: string
	/** 恒为 `HK`(市场归属), 与 `currency` 是两回事 */
	market: string
	/** 恒为 `CNY`。⚠️ 这是**推断**而非上游声明(报表无币种列), 依据见后端插件。 */
	currency: string
	source: string
	trading_days: number
	latest_trade_date: string | null
	latest_net_buy: number | null
	accum_net_inflow: number | null
	net_buy_5d: number | null
	net_buy_20d: number | null
	index_close: number | null
	index_change_pct: number | null
}

/**
 * `GET /api/hk/ah-premium` 的一行 —— 一对 A+H 两地上市股票的比价。
 *
 * 🔴 单位契约: `premium_pct` 是**百分比数值**(`78.0` 表示 A 股比 H 股贵 `78.0%`),
 * **正值 = A 股贵(溢价), 负值 = H 股贵(折价)**。前端不得再乘 100(§3.1)。
 *
 * 🔴 `a_close` / `h_close` 都是**不复权原始收盘价**。A 股分红远多于 H 股, 用前复权
 * 价会把有分红史的标的系统性算错, 且误差偏向同一个方向。
 *
 * 🔴 `premium_pct === null` 时必须渲染「—」, **绝不可渲染 0** —— 0 会被读成
 * 「A 与 H 等价」, 而真相是「算不出来」(缺价或价格日期错位过大)。
 */
export interface HkAhPremiumRow {
	a_symbol: string
	a_name: string | null
	h_symbol: string
	h_name: string | null
	/** A 股不复权收盘价(元) */
	a_close: number | null
	/** A 股价格所属交易日。与 `h_price_date` 不同是常态(两地交易日历不同)。 */
	a_price_date: string | null
	/** H 股不复权收盘价(港币) */
	h_close: number | null
	h_price_date: string | null
	/** `(a_close / (h_close × fx_rate) − 1) × 100`; 算不出来时为 null */
	premium_pct: number | null
}

/**
 * `GET /api/hk/ah-premium` 响应。
 *
 * 🔴🔴 `fx_rate` / `fx_as_of` / `fx_source` **必须在 UI 上可见**。本端点是全项目
 * 唯一被允许做汇率换算的地方(其余各处一律「换算即伪造」), 正当性靠四个条件换来:
 * 汇率有明确来源、带日期、在响应与界面上显式可见、取不到就 502。1% 的汇率误差会
 * 线性平移**每一只**标的的溢价 1%, 而在页面上完全看不出来 —— 藏起汇率等于把这条
 * 豁免条件的第四根支柱拆掉。
 *
 * 四个数据质量字段同样**必须展示而不是藏起来**(§4): 它们数的是「仍在 `items` 里、
 * 但某一列不可信」的行数, 藏起来就等于把已知缺陷伪装成完整数据。
 */
export interface HkAhPremiumResponse {
	items: HkAhPremiumRow[]
	total: number
	/** 恒为 `CNY`: 溢价是换算到同一币种后的比值 */
	currency: string
	source: string
	/** 港币→人民币汇率(1 港币 = `fx_rate` 人民币) */
	fx_rate: number
	/** 汇率取值日期(ISO)。汇率是时点值, 不带日期的汇率没有意义。 */
	fx_as_of: string
	fx_source: string
	/** 上游给出的 AH 配对候选数(≥ `total`: 差额是无法消歧而丢弃的) */
	candidate_count: number
	/** A 或 H 无本地收盘价的对数(未同步/已退市/长期停牌)。行仍在 `items` 里。 */
	missing_price_count: number
	/** 两侧价格日期差 > 5 天因而置空溢价的对数 */
	stale_price_count: number
	/** 两侧日期不同但在阈值内、**仍计算了溢价**的对数(港股独有假期造成的常态) */
	price_lag_count: number
	/** 无法消歧而丢弃的 A 股代码(多柜台上市日并列等)。宁可少一对也不误配。 */
	ambiguous_a_symbols: string[]
}

/**
 * 港股波动率档位边界(后端 `HK_VOLATILITY_BANDS` 的镜像)。
 *
 * 🔴 由响应下发而不是前端复制一份常量: 复制就会与后端分叉 —— 后端改了边界,
 * 前端图例还在按旧边界着色, 而两者看起来都"正常"。
 * `upper_percentile` 为 `null` 表示无上界(最后一档「恐慌」)。
 */
export interface HkVolatilityBand {
	/** 分位上界(**左闭右开**: `percentile < upper` 落入本档); 末档为 null */
	upper_percentile: number | null
	key: string
	label: string
}

/** `GET /api/hk/volatility` 的绘图序列点。 */
export interface HkVolatilityPoint {
	date: string
	/** VHSI 收盘点位(年化隐含波动率的**百分点数**) */
	close: number
	/** 20 日均线; 前 19 根未成形时为 null(**不是 0**) */
	ma20: number | null
}

/**
 * `GET /api/hk/volatility` 响应 —— 港股波动率情绪(VHSI)。
 *
 * 这是 A 股「情绪周期」在港股的**对应维度**, 不是同一指标的港股版: A 股那套建立在
 * 连板梯队上, 而港股无涨跌停 ⇒ 连板结构上不存在。详见后端 `app/services/hk_volatility.py`。
 *
 * 🔴🔴 **单位**: `level` 是年化隐含波动率的**百分点数** —— `24.09` 即 `24.09%`,
 * **不是**小数, 前端**绝不能再 ×100**(会显示成 2409%)。`change_pct_1d` 同为百分数
 * (`13.63` 即 `+13.63%`), 与项目里 `change_pct` 常见的小数口径**相反**, 别混用。
 *
 * 🔴🔴 **档位是相对标尺**: `regime` 由 `percentile`(最新点位在**样本内**的分位排名)
 * 落档。按构造样本里恒有约 10% 的日子是「极低波」、约 2% 是「恐慌」—— 它回答
 * 「现在比过去紧张还是宽松」, **不**回答「绝对波动率高不高」。故 `percentiles`
 * (各分位对应的实际点位)与样本三件套必须一起展示, 否则判定无法查证。
 *
 * 🔴 **样本不足时 fail closed**: `insufficient_history=true` 且 `regime` / `percentile`
 * / `streak_days` / `corr_hsi` 全为 `null`, 原因在 `insufficient_reason`(可直接展示)。
 * 此时**不得**渲染成「常态」或任何默认档 —— 那是把"算不出来"伪装成"正常"。
 */
export interface HkVolatilityResponse {
	symbol: string
	/** 🔴 对 VHSI 恒为 `null`: 它不在四个核心指数里, 后端刻意不编展示名。
	 *  界面标题由前端适配器提供(见 `hk-volatility/Page.tsx` 的 `TITLE`)。 */
	name: string | null
	market: string
	/** 恒为 `HKD`(沿用 HK 指数端点的字段形状, 但 VHSI 是无量纲波动率点位) */
	currency: string
	/** 🔴 来自后端 `rules_for(Market.HK)`, 前端**不得**硬编码 15 */
	quote_delay_minutes: number
	source: string
	/** 最新点位(百分点数)。无数据时为 null。 */
	level: number | null
	/** 最新点位所属交易日(ISO)。无数据时为 null。 */
	as_of: string | null
	/** 较前一交易日的**点位差**。前收缺失时为 null(**不是 0**)。 */
	change_1d: number | null
	/** 较前一交易日的涨跌幅, **百分数**。前收缺失时为 null。 */
	change_pct_1d: number | null
	/** 最新点位在样本内的分位排名(0~100)。样本不足时为 null。 */
	percentile: number | null
	/** 档位键(见 `bands`)。样本不足时为 null。 */
	regime: string | null
	/** 档位中文名。样本不足时为 null。 */
	regime_label: string | null
	/** 连续处于当前档位的天数(含当日)。样本不足时为 null。 */
	streak_days: number | null
	/** `{ma5, ma20, ma60}`; 样本不足以算某条时该项为 null(**不用短窗口凑**) */
	moving_averages: Record<string, number | null>
	/** 分位阈值表 `{p10, p25, p50, p75, p90, p95, p98, p99}` → **VHSI 点位**。
	 *  样本不足时为空对象。必须展示: 不给出"p90 到底是几点"就无法查证今天的判定。 */
	percentiles: Record<string, number>
	/** 各档位的**上界点位**(键为 `bands[].key`), 末档无上界故为 `null`。
	 *  样本不足时为空对象。
	 *  🔴 与 `percentiles` 是**两套刻度**: 档位边界在 10/35/70/90/98 分位, 而
	 *  `percentiles` 给的是 10/25/50/75/90/95/98/99 —— 只有 p10/p90/p98 重合。
	 *  画档位分界线必须用本字段, 不能拿 `bands[].upper_percentile` 去 `percentiles`
	 *  里查(查不到时只会静默少画一条线, 判定照旧, 没人发现)。 */
	band_upper_levels: Record<string, number | null>
	period_high: number | null
	period_high_date: string | null
	period_low: number | null
	period_low_date: string | null
	/** VHSI 与 HSI **日收益**在近 `corr_window` 个交易日的相关系数(−1~1)。
	 *  正常应显著为负; 转正意味着齐涨齐跌。样本不足/基准缺失/方差为 0 时为
	 *  null —— 🔴 **不是 0**, 0 会被读成「实测不相关」。 */
	corr_hsi: number | null
	/** 相关系数实际使用的收益对数(判断这个系数可不可信) */
	corr_samples: number
	corr_window: number
	bands: HkVolatilityBand[]
	/** 给出档位所需的最小样本交易日数 */
	min_sample_days: number
	series: HkVolatilityPoint[]
	/** `series` 的实际长度(受 `series_days` 裁剪) */
	series_days: number
	/** 🔴 标定样本的交易日数 —— 与 `series_days` **无关**: 后者只裁剪绘图序列,
	 *  档位始终用全样本标定。两者相等只是巧合, 不得互相替代。 */
	sample_days: number
	sample_start: string | null
	sample_end: string | null
	insufficient_history: boolean
	insufficient_reason: string | null
}

/** `GET /api/hk/hot-rank` 的榜单行。 */
export interface HkHotRankItem {
	/** 🔴 **小 = 靠前**(第 1 名最热门)。与涨跌幅那类"大=好"的字段方向相反。 */
	rank: number
	symbol: string
	/** 上游 5 位代码(不含 `.HK` 后缀), 用于展示 */
	code: string
	/** 来自**本地维表** `instruments_hk`。维表未同步或该标的不在维表时为 null。 */
	name: string | null
	/** 短周期名次变动。**正 = 名次上升**。上游未文档化具体窗口。 */
	rank_change: number | null
	/** 长周期(历史)名次变动。**正 = 名次上升**。与 `rank_change` 是两个不同窗口。 */
	his_rank_change: number | null
	/** 「前 X%」= `rank / market_all_count * 100`, 越小越热门。
	 *  🔴 分母缺失时为 **null**, 后端不会拿榜单条数(100)当分母凑数。 */
	rank_percentile: number | null
}

/**
 * `GET /api/hk/hot-rank` 响应 —— 港股人气榜(东方财富股吧个股人气榜)。
 *
 * 🔴🔴 **只有前 100 名, 不可翻页**: 上游对 `pageSize>100` 或 `pageNo=2`
 * **静默返回空列表**(不报错)。所以本端点刻意不接受分页参数 —— `total` 恒 ≤
 * `max_count`, 看到 `total < max_count` 才是真的"榜单就这么短"。
 *
 * 🔴 **本端点不返回最新价/涨跌幅**, 这是刻意的: 价格属于**行情**维度, 已由
 * 看盘/自选/详情走 `quoteService`(带缓存与新鲜度判定)提供。这里再给一份就会让
 * 同一只股票在本应用里出现**两个价格口径**, 用户无法判断哪个对(CONTRIBUTING §4)。
 * 要看价格请跳转详情页。同理也**没有** `quote_delay_minutes` —— 那是行情延时标注,
 * 人气榜不是行情, 挂上去会暗示一个不存在的口径。
 */
export interface HkHotRankResponse {
	items: HkHotRankItem[]
	total: number
	market: string
	/** 参与排名的**全市场标的数**(实测 2811), 即排名的分母。
	 *  🔴 拿不到时为 null —— 没有分母的排名无法解读:「第 100 名」在 100 个标的里
	 *  是垫底, 在 2811 个里是前 3.6%。此时所有 `rank_percentile` 一并 null。 */
	market_all_count: number | null
	/** 上游**人气榜重算时刻**(实测以 10 分钟为步长), 形如 `2026-11-22 13:00:00`。
	 *  🔴 不是行情时刻, 也**不是交易日** —— 实测非交易日(周日)仍有值,
	 *  不可当「最新交易日」用。 */
	calc_time: string | null
	/** `false` = 本地维表未同步, 此时 `items[].name` 全为 null 而**榜单本身有效**。
	 *  🔴 必须如实说明「维表未同步, 名称暂缺」, 不要渲染成一片空白让人以为没数据。 */
	names_synced: boolean
	source: string
	/** 上游榜单条数硬上限(100)。用于「榜单只有前 N 名」的说明文案。 */
	max_count: number
}

/** 人气排名时间序列一点(日频历史与当日盘中同构)。 */
export interface HkHotRankPoint {
	/** 🔴 **两种格式, 刻意不统一**: 日频历史是日期(`2026-07-26`), 当日盘中是时刻
	 *  (`2026-11-22 00:00:00`)。强行统一会给日频补一个假的 `00:00:00`, 而这个假
	 *  时刻会被 tooltip 如实显示出来(§13 不伪造)。按所属序列各自的格式展示。 */
	calc_time: string
	/** 小 = 靠前。上游缺点时为 null。 */
	rank: number | null
}

/**
 * `GET /api/hk/hot-rank/detail` 响应 —— 单只港股的人气排名与历史。
 *
 * 🔴 `found=false` 表示**上游未收录该标的**(实测 `99999.HK` 返回 200 + 全 null
 * 字段)。这是合法答案而不是错误, 故 HTTP 仍是 200 —— 界面应说「该标的暂不在
 * 人气榜体系内」, **不得**渲染成加载失败。
 */
export interface HkHotRankDetailResponse {
	symbol: string
	/** 来自本地维表; 维表未同步或不在维表时为 null */
	name: string | null
	market: string
	found: boolean
	rank: number | null
	rank_change: number | null
	his_rank_change: number | null
	/** 上游给的另一个名次口径, **语义未文档化**。仅供排查, 界面不应直接展示
	 *  (§13: 不解释自己没弄懂的字段)。 */
	his_rank_change_rank: number | null
	market_all_count: number | null
	rank_percentile: number | null
	calc_time: string | null
	/** 日频历史(实测约 120 个交易日), 按 `calc_time` **升序** */
	history: HkHotRankPoint[]
	/** 当日 10 分钟粒度(实测约 79 点), 按 `calc_time` **升序**。
	 *  请求时 `with_intraday=false` 则为空数组。 */
	intraday: HkHotRankPoint[]
	history_days: number
	intraday_points: number
	source: string
}

/** AI 财务分析历史报告 */
export interface AiFinancialReport {
	id: string
	symbol: string
	name: string
	focus: string
	content: string
	periods?: number
	summary?: string
	/** P1-15 模型归属: 生成该报告时用的模型/服务商/档案 id (旧报告无此字段) */
	model?: string
	provider?: string
	profile_id?: string
	created_at: string
}

// ===== 个股分析 =====
export type LevelType =
	'sr'
	| 'pivot'
	| 'extreme'
	| 'boll'
	| 'keltner_s'
	| 'keltner_m'
	| 'keltner_l'
	| 'atr_stop'
	| 'gap'
	| 'fib'
	| 'round'

export interface PriceLevel {
	value: number
	label: string
	type: LevelType
	side: 'resistance' | 'support' | 'neutral'
	strength?: 'strong' | 'medium' | 'weak'
	/** 档位(仅 pivot 有):0=P, 1=R1/S1, 2=R2/S2, 3=R3/S3。前端按"显示到第几档"过滤。 */
	rank?: number
}

/** 带状曲线指标(布林带/Keltner/ATR)的每日时间序列,与 dates 对齐。 */
export interface LevelSeries {
	boll?: { upper: (number | null)[]; lower: (number | null)[]; mid?: (number | null)[] }
	keltner_s?: { upper: (number | null)[]; lower: (number | null)[] }
	keltner_m?: { upper: (number | null)[]; lower: (number | null)[] }
	keltner_l?: { upper: (number | null)[]; lower: (number | null)[] }
	atr?: { stop_loss: (number | null)[]; take_profit: (number | null)[] }
}

export interface StockLevels {
	asset_type?: 'stock' | 'etf' | 'index'
	rows?: KlineRow[]
	level_days?: number
	levels: Record<LevelType, PriceLevel[]>
	close: number | null
	summary: string
	symbol: string
	/** dates 与 series 对齐;前端按自身 rows 的日期映射,缺失填 null */
	dates?: string[]
	series?: LevelSeries
}

export interface AiStockReport {
	id: string
	asset_type?: StockLevels['asset_type']
	symbol: string
	name: string
	focus: string
	content: string
	summary?: string
	close?: number | null
	levels?: Record<LevelType, PriceLevel[]>
	/** 研判卡 (ai_verdict): ok=false 表示 AI 未按格式交卡, 程序不猜 */
	verdict?: AiVerdict | null
	/** 数据体检快照 (P1-11): 报告生成时的数据质量评级, 历史回看可复现徽章 */
	quality?: DataQuality | null
	/** P1-15 模型归属: 生成该报告时用的模型/服务商/档案 id (旧报告无此字段) */
	model?: string
	provider?: string
	profile_id?: string
	created_at: string
}

/** AI 研判卡 — 机器可读的研判倾向 (看多/偏多/中性/偏空/看空) + 一句话理由 */
export interface AiVerdict {
	ok: boolean
	direction?: string
	reason?: string
}

/** P1-11 数据体检 — 单条问题 (code 供程序判断, message 是中文说明) */
export interface DataQualityIssue {
	code: string
	severity: 'high' | 'medium' | 'low' | 'info'
	message: string
}

/** P1-11 数据体检结果 — AI 分析前的数据质量打分 (A/B/C/D, D 级含硬伤可拦截) */
export interface DataQuality {
	version: number
	symbol: string
	score: number
	grade: 'A' | 'B' | 'C' | 'D'
	hard: boolean
	issues: DataQualityIssue[]
	checked_at: string
}

/** AI 研判记分卡 (P0-7 → P1-10 完整版) — 多周期 (T+1/3/5/10) 方向事后统计, 不是回测 */
export interface AiScorecardHorizon {
	horizon_days: number
	/** 该周期已结算条数 (expired 未结周期不计) */
	settled: number
	hits: number
	/** 命中率 %; 样本不足 (settled < min_sample=20) 时为 null — 前端显示"样本不足" */
	hit_rate_pct: number | null
	insufficient: boolean
	/** 该周期平均涨跌幅 % (无样本时 null) */
	avg_pct: number | null
	/** 对沪深300 平均超额 %; 基准数据缺失的条目不计入 (alpha_samples < settled) */
	avg_alpha_pct: number | null
	alpha_samples: number
	/** 中性研判"没大动"容差 ±% (按周期缩放: 1/1.5/2/3) */
	neutral_band_pct: number
	by_direction: Record<string, { settled: number; hits: number }>
}

export interface AiScorecard {
	/** 分周期聚合, key 为 "1"/"3"/"5"/"10" — P1-10 主体 */
	horizons: Record<string, AiScorecardHorizon>
	/** 顶层兼容字段 = T+5 主周期口径 (chip 摘要用) */
	settled: number
	hits: number
	hit_rate_pct: number | null
	insufficient: boolean
	min_sample: number
	horizon_days: number
	neutral_band_pct: number
	by_direction: Record<string, { settled: number; hits: number }>
	benchmark: { symbol: string; name: string }
	/** "不是回测"免责声明 (面板固定展示) */
	disclaimer: string
	/** 有方向但未达终态的报告数 (含部分周期已结、等更长周期的) */
	pending: number
	recent: {
		report_id?: string
		symbol?: string
		name?: string
		direction?: string
		analysis_date?: string
		expired?: boolean
		horizons?: Record<string, { pct?: number; hit?: boolean; alpha_pct?: number | null }>
		/** P1-15: 台账条目自带的模型归属快照 (老条目为空/缺失) */
		model?: string
		profile_id?: string
	}[]
	/** P1-15: 按模型分组的 T+5 战绩 (样本数降序; "未标注"=归属功能上线前的老战绩); 旧后端无此字段 */
	by_model?: AiScorecardByModel[]
}

/** P1-15: 单模型 T+5 主周期战绩 — 与 AiScorecardHorizon 同款 MIN_SAMPLE 护栏 */
export interface AiScorecardByModel {
	model: string
	settled: number
	hits: number
	/** 命中率 %; 样本不足 (settled < min_sample) 时为 null */
	hit_rate_pct: number | null
	insufficient: boolean
	horizon_days: number
}

// ===== 多空辩论 (P1-9) =====

/** 辩论角色 */
export type DebateRole = 'bull' | 'bear' | 'judge'

/** 辩论流事件 (NDJSON, 与后端 stock_debate.debate_stream 协议一一对应) */
export interface DebateStreamEvent {
	type: 'meta' | 'role_delta' | 'role_done' | 'rewrite' | 'ruling' | 'error' | 'role_error' | 'done' | 'ping'
	/** role_delta / role_done / rewrite 事件带角色 */
	role?: DebateRole
	symbol?: string
	name?: string
	summary?: string
	levels?: Record<LevelType, PriceLevel[]>
	close?: number | null
	/** meta 事件: 各角色实际使用的模型 (展示用) */
	roles?: Partial<Record<DebateRole, { model: string; custom_profile: boolean }>>
	/** meta 事件: 数据体检结果 (P1-11) */
	quality?: DataQuality | null
	/** P1-15: meta 事件带当前激活配置的归属快照, 保存辩论记录时原样带回 */
	model?: string
	provider?: string
	profile_id?: string
	/** P2-23: meta 事件带账本 run id, 保存辩论记录时带回绑定 */
	audit_id?: string
	/** role_delta: 增量文本; role_done: 该角色最终全文 (重写过的为重写版) */
	content?: string
	/** role_done: 该角色是否被打回重写过 */
	rewritten?: boolean
	/** ruling: 解析是否成功 (false = AI 未按格式交裁决, fail-honest) */
	ok?: boolean
	/** ruling: pass=通过 / rewrite=打回重写 */
	decision?: 'pass' | 'rewrite'
	/** ruling: 终审裁决卡 (direction/reason); 解析失败为 null */
	verdict?: AiVerdict | null
	/** ruling: 是否终审 (终审必须给出方向) */
	final?: boolean
	/** rewrite 事件: 打回理由 (展示在被重写方栏顶) */
	reason?: string
	message?: string
}

/** 一条历史辩论记录 */
export interface DebateReport {
	id: string
	symbol: string
	name: string
	focus: string
	bull_text: string
	bear_text: string
	judge_text: string
	verdict?: AiVerdict | null
	rewritten?: boolean
	/** 各角色使用的模型名 (展示用) */
	roles?: Partial<Record<DebateRole, string>>
	summary?: string
	close?: number | null
	levels?: Record<LevelType, PriceLevel[]>
	/** P1-15 模型归属: 生成时的激活配置 (各角色实际模型见 roles; 旧记录无此字段) */
	model?: string
	provider?: string
	profile_id?: string
	/** P2-23 账本 run id: 保存时带回绑定 report_id (旧记录无此字段) */
	audit_id?: string
	created_at: string
}

/** 角色模型分配 (空串 = 用当前激活档案) */
export type DebateRoleAssignments = Record<DebateRole, string>

// ===== Kline =====
export interface MinuteKlineRow {
	datetime: string
	/** 分钟开盘价; 部分数据源历史日无真实分钟 open, 为 null */
	open: number | null
	high: number
	low: number
	close: number
	volume: number
	amount: number | null
	/** 历史成交均价转为分钟价格的比例。省略表示同口径，null 表示无法确认。 */
	vwap_factor?: number | null
}

export interface MinuteKlineSession {
	date: string
	partial?: boolean
	prev_close: number | null
	rows: MinuteKlineRow[]
}

/** 分钟数据缺口体检的一行: 某标的某交易日分钟 K 不完整 */
export interface MinuteGapRow {
	symbol: string
	date: string
	actual_bars: number
	covered_bars?: number
	expected_bars: number
	missing_bars: number
	/** 现有数据的首/末分钟 (HH:MM), 用于显示"仅到 13:49" */
	first_time: string | null
	last_time: string | null
}

export interface PriceLimitInfo {
	rate: number
	limit_up: number | null
	limit_down: number | null
	/** 注册制新股上市初期无涨跌幅窗口内为 true: 不画涨跌停带, y 轴按实际数据自适应 */
	no_limit?: boolean
	source: 'rule' | 'instrument'
}

export interface DailyBatchWindow {
	asOf: string
	latestOnly?: boolean
}

export interface KlineRow {
	symbol?: string
	date: string
	open: number
	high: number
	low: number
	close: number
	volume?: number
	/** 图表异动判定使用未复权价格与引擎的当日判定价，不与复权 OHLC 混用。 */
	raw_low?: number | null
	raw_close?: number | null
	limit_down_price?: number | null
	signal_limit_up?: boolean | null
	signal_limit_down?: boolean | null
	signal_broken_limit_up?: boolean | null
	signal_limit_down_recovery?: boolean | null
	change_pct?: number
	ma5?: number | null
	ma20?: number | null
	ma60?: number | null
	macd_dif?: number | null
	macd_dea?: number | null
	macd_hist?: number | null
	rsi_14?: number | null
	vol_ratio_5d?: number | null

	[key: string]: any
}

export interface QuoteFreshness {
	state: 'live' | 'delayed' | 'stale' | 'suspended' | 'historical' | 'unknown' | 'missing' | 'paused' | 'disabled'
	message: string
	data_date: string | null
	quote_ts: number | null
	checked_at: number
	max_age_ms: number
}

export interface KlineDailyResponse {
	symbol: string
	asset_type?: 'stock' | 'etf' | 'index'
	name?: string
	stock_info?: { name?: string; total_shares?: number; float_shares?: number; ext?: Record<string, unknown> }
	rows: KlineRow[]
	source?: string
	quote_freshness?: QuoteFreshness | null
}

export interface KlineDailyLatestResponse {
	symbol: string
	asset_type?: 'stock' | 'etf' | 'index'
	row: KlineRow | null
	source: 'live' | 'none'
	quote_freshness?: QuoteFreshness | null
}

// ===== Watchlist =====
export interface WatchlistEntry {
	symbol: string
	asset_type?: 'stock' | 'etf' | 'index'
	added_at: string
	note?: string
	name?: string | null
	/** 所属分组 id 列表 (同一标的可属于多个分组; 空数组=未分组) */
	group_ids?: string[]
}

export type WatchlistGroupColor =
	| 'sky'
	| 'blue'
	| 'indigo'
	| 'violet'
	| 'fuchsia'
	| 'rose'
	| 'orange'
	| 'amber'
	| 'lime'
	| 'emerald'
	| 'teal'
	| 'cyan'

export interface WatchlistGroup {
	id: string
	name: string
	color: WatchlistGroupColor
}

export interface WatchlistImportCandidate {
	code: string
	symbol: string | null
	name: string | null
	matched: boolean
	already_in_watchlist: boolean
	/** 未匹配的具体原因（通达信板块导入会给出，如「市场标识 .SZ 与主数据 600519.SH 不符」）；
	 *  为空时前端回退到通用文案。 */
	reason?: string | null
}

export interface WatchlistImportResult {
	provider: string
	codes: string[]
	candidates: WatchlistImportCandidate[]
	matched_count: number
	unmatched_count: number
	/** 建议的分组名（通达信板块导入取文件名主干）；为空表示无建议。 */
	suggested_group_name?: string
}

export interface Quote {
	symbol: string
	price?: number
	pct?: number
	close?: number
	change_pct?: number

	[key: string]: any
}

export interface IndexInstrument {
	symbol: string
	name?: string | null
	code?: string | null
	asset_type?: 'index'

	[key: string]: any
}

export interface IndexQuote {
	symbol: string
	name?: string | null
	last_price?: number | null
	close?: number | null
	prev_close?: number | null
	change_pct?: number | null
	change_amount?: number | null
	open?: number | null
	high?: number | null
	low?: number | null
	volume?: number | null
	amount?: number | null
	timestamp?: number | null

	[key: string]: any
}

// ===== 港股指数 (PR3) =====
/**
 * `GET /api/hk/indices` 响应。形状与 `indexQuotes` 对齐(`rows`/`count`/`source`),
 * 故渲染逻辑可跨市场复用; 多出的字段是港股专属语义。
 */
export interface HkIndexQuotesResponse {
	rows: IndexQuote[]
	count: number
	/** `realtime` = 新浪快照(延时); `index_daily` = 降级读本地日K最新一根 */
	source: 'realtime' | 'index_daily'
	market: 'HK'
	/**
	 * 行情延时分钟数, 取自后端 `rules_for(Market.HK)`。
	 * 🔴 这是「延时」标注的**唯一来源** —— 前端不得写死 15。
	 */
	quote_delay_minutes: number | null
	currency: string
}

/** `GET /api/hk/index_daily` 的一行。指数无复权概念, 故无 `raw_*` / 复权列。 */
export interface HkIndexDailyRow {
	symbol: string
	date: string
	open: number | null
	high: number | null
	low: number | null
	close: number | null
	volume: number | null
}

export interface HkIndexDailyResponse {
	symbol: string
	/** 仅核心四只有名字(名称由快照响应字段 1 在运行时给, 不落库); 其余为 null, 展示回退代码 */
	name: string | null
	/**
	 * 🔴 恒为 `null`, 不是遗漏: 新浪与腾讯对同一个量的口径互相矛盾(恰好差 1000 倍),
	 * 无法判定真值 ⇒ 后端拒绝断言单位。前端**不得**据此做量能换算或标注「手/股」。
	 */
	volume_unit: string | null
	currency: string
	quote_delay_minutes: number | null
	rows: HkIndexDailyRow[]
}

export interface HkIndexSyncResponse {
	/** `partial` = 有写入但有真失败; 无覆盖的标的**不算**失败(实时快照仍可用) */
	status: 'ok' | 'partial' | 'empty'
	count: number
	failed: string[]
}

/**
 * `GET /api/hk/daily` —— 港股**个股**日K(前复权 + 全套指标)。
 *
 * 🔴 与 `/api/hk/index_daily` 是两回事, 三处口径刻意不同, 别互相套用:
 *
 * | | 个股 `/api/hk/daily` | 指数 `/api/hk/index_daily` |
 * |---|---|---|
 * | 排序 | **升序**(与 A 股 `/api/kline/daily` 一致) | 倒序(`ORDER BY date DESC`) |
 * | `volume_unit` | `'shares'`(东财原生单位, 已交叉验证) | `null`(新浪/腾讯互相矛盾, 后端拒绝断言) |
 * | 指标列 | 有(读时重算 MA/MACD/BOLL/KDJ…) | 无 |
 *
 * 行类型直接复用 `KlineRow`: 它带 `[key: string]: any` 且指标列全为可选, 港股行
 * 天然满足; 涨跌停相关列(`limit_*` / `signal_limit_*`)恒 null —— 港股无涨跌停,
 * 图表不画涨跌停标记是**正确**行为而不是缺数据。
 */
export interface HkDailyResponse {
	symbol: string
	/** 取自 `instruments_hk`; 维表未同步或该标的不在维表内 → null, 展示回退代码。 */
	name: string | null
	market: 'HK'
	volume_unit: 'shares'
	currency: string
	/** 🔴 「延时」标注的唯一来源, 前端不得写死 15(见 `QuoteDelayBadge`)。 */
	quote_delay_minutes: number | null
	/**
	 * 空态归因。`null` = 有数据。
	 * - `no_daily`: 原始日K都没有 → 引导去「同步港股日K」
	 * - `no_enriched`: 日K有但 enriched 没算出来 → 引导去「重算 enriched」
	 *   (也可能是复权因子完整性凭据把该标的判成 uncovered 而**拒算**)
	 *
	 * 🔴 后端 enriched 缺失时**不回退**原始价(原始价跨除净日的 MA/MACD 会静默失真),
	 * 所以空 rows 是如实报告, 前端必须给文案而不是画一张空图。
	 */
	empty_reason: 'no_daily' | 'no_enriched' | null
	rows: KlineRow[]
}

// ===== Screener =====
export interface ScreenerStrategy {
	id: string
	name: string
	description: string
	source?: string
	/** 支持的周期, 如 ['1d'] / ['1m'] (分钟策略) */
	timeframes?: string[]
	library?: StrategyLibraryInfo | null
}

export interface StrategyLoadError {
	file: string
	error: string
}

export interface ScreenerResult {
	as_of: string
	strategy: string | null
	rows: any[]
	total: number
	elapsed_ms: number
}

export interface ScreenerResultSummary {
	total: number
	as_of: string
	/** 渐进式 run_all 写入的计算时间戳 (Unix ms); 监控实时叠加等来源无此字段 */
	computed_at?: number | null
	available_at?: number | null
}

export interface ScreenerCachedSummary {
	as_of: string | null
	results: Record<string, ScreenerResultSummary>
	today_ever_counts: Record<string, number>
	updated_at: number | null
	/** 分钟策略后台批量计算中尚未完成的策略 (结果不落盘, 由 handle 快照合入) */
	minute_pending?: string[]
	task?: {
		id: string;
		pending: string[];
		errors: Record<string, string>;
		error: string | null;
		complete: boolean
	} | null
}

/** run_all 渐进式返回: 快策略已算完, 慢策略后台继续算 */
export interface ScreenerRunAllSummary {
	as_of: string | null
	results: Record<string, ScreenerResultSummary>
	/** 尚未算完的策略 (后台继续, 逐个写入缓存) */
	pending?: string[]
	/** 全部算完时为 true */
	complete?: boolean
	/** 后台执行出错时的错误信息 (部分结果仍会返回) */
	error?: string | null
	errors?: Record<string, string>
	/** 本次执行起点 (Unix ms, 后端时钟), 用于判断缓存结果是否属于本轮 */
	started_at?: number | null
	task_id?: string
	/** 已跳过的失效策略 ID (策略池残留, 前端应从池中移除) */
	skipped_unknown?: string[]
}

export interface ScreenerCachedResult {
	result: ScreenerResult | null
	today_ever_rows: Record<string, any> | null
	strategy_ids_by_symbol: Record<string, string[]>
	updated_at: number | null
}

export interface MarketSnapshotRow {
	symbol: string
	name?: string | null
	close?: number | null
	change_pct?: number | null
	amount?: number | null
	volume?: number | null
	turnover_rate?: number | null
	vol_ratio_5d?: number | null
	total_shares?: number | null
	float_shares?: number | null
	market_cap?: number | null
	float_market_cap?: number | null
	consecutive_limit_ups?: number | null
	/**
	 * 行业分类 —— **仅港股快照下发** (恒生行业, 来自 `instruments_hk` 的东财 f100)。
	 * A 股维表没有 industry 列, 行业分类走扩展数据表 `ext_hy_ths` (同花顺行业),
	 * 所以这一列在 A 股快照里恒为 undefined。消费方按市场选维度源, 见
	 * `lib/board-market-support.ts` 的 `BOARD_DIMENSION_SOURCE`。
	 */
	industry?: string | null

	[key: string]: any
}

export interface OverviewDimensionRankItem {
	name: string
	count: number
	avg_pct: number
	up_count: number
	down_count: number
	amount: number
	/** 该维度组首个命中的扩展字段 "configId.field" (成分股弹窗直连; 无扩展源时缺失) */
	source_field?: string | null
	leader?: {
		symbol?: string | null
		name?: string | null
		change_pct?: number | null
	} | null
}

export interface OverviewMarket {
	as_of: string | null
	quote_status: {
		enabled?: boolean
		running?: boolean
		quote_age_ms?: number | null
		is_trading_hours?: boolean
		[key: string]: any
	}
	indices: IndexQuote[]
	breadth: {
		total: number
		up: number
		down: number
		flat: number
		up_pct: number
		down_pct: number
		avg_pct?: number | null
		median_pct?: number | null
		strong_up?: number
		strong_down?: number
	}
	amount: { total: number; avg: number }
	boards: { board: string; count: number; up: number; down: number; up_pct: number; amount: number }[]
	limit: {
		limit_up: number;
		broken: number;
		failed: number;
		limit_down: number;
		max_boards: number;
		seal_rate?: number;
		tiers: { boards: number; count: number; stocks?: { symbol: string; name?: string; amount?: number }[] }[];
		sealed_ready?: boolean;
		fake_up?: number;
		fake_down?: number
	}
	distribution: { label: string; side?: string; count: number; pct: number }[]
	/** P1-19: 当日涨停股行业(二级)集中度 — top5 占比 + 四档标签; 行业映射为扩展数据当前快照口径 */
	limit_industry?: {
		total: number
		mapped_total: number
		top5: { name: string; count: number; pct: number }[]
		top5_share: number | null
		label: string | null
	}
	trend: {
		above_ma5: number;
		above_ma20: number;
		above_ma60: number;
		above_ma5_pct: number;
		above_ma20_pct: number;
		above_ma60_pct: number;
		new_high: number;
		new_low: number
	}
	activity: { avg_turnover: number; high_turnover: number; high_vol_ratio: number; vol_ratio: number }
	radar: { key: string; label: string; value: number }[]
	emotion: { score: number; label: string }
	top_gainers: MarketSnapshotRow[]
	top_losers: MarketSnapshotRow[]
	turnover_leaders: MarketSnapshotRow[]
	active_leaders: MarketSnapshotRow[]
	concept_rank: { leading: OverviewDimensionRankItem[]; lagging: OverviewDimensionRankItem[] }
	industry_rank: { leading: OverviewDimensionRankItem[]; lagging: OverviewDimensionRankItem[] }
}

// ===== 概念涨幅轮动矩阵 =====
// dates: 日期字符串列表(最新在最前); columns: {日期: [[概念名, 涨幅小数], ...]} 每列各自降序
export interface RpsRotationData {
	dates: string[]
	columns: Record<string, [string, number][]>
	concept_count: number
}

// ===== 市场环境(Regime) =====
export type RegimeState = 'strong' | 'lean_strong' | 'range' | 'lean_weak' | 'weak'

export const REGIME_STATE_LABELS: Record<RegimeState, string> = {
	strong: '强势',
	lean_strong: '偏强',
	range: '震荡',
	lean_weak: '偏弱',
	weak: '弱势',
}

export const REGIME_STATE_COLORS: Record<RegimeState, string> = {
	strong: '#ef4444',      // 红(强)
	lean_strong: '#f97316', // 橙
	range: '#6b7280',       // 灰
	lean_weak: '#3b82f6',   // 蓝
	weak: '#10b981',        // 绿(弱)
}

export interface RegimeRow {
	date: string
	state: RegimeState
	score: number
	limit_up: number
	limit_down: number
	broken_limit: number
	max_consecutive: number
	seal_rate: number
	up_count: number
	down_count: number
	up_ratio: number
	index_pct: number
	above_ma20_pct: number
	total_amount: number
	avg_turnover: number
	// 4 个子维度分(0-100, 重算后才有; 旧数据可能缺) — 综合分的加权来源
	avg_pct?: number
	median_pct?: number
	strong_up_pct?: number
	strong_down_pct?: number
	profit_score?: number
	speculation_score?: number
	resilience_score?: number
	trend_score?: number
	// 情绪周期阶段与梯队指标(重算后才有; 旧数据可能缺)
	phase?: MarketPhase | null
	first_board?: number | null
	ge2_count?: number | null
	ge3_count?: number | null
	ge5_count?: number | null
	ladder_completeness?: number | null
	promo_rate?: number | null
	promo_pool?: number | null
	// P1-19 情绪细粒度统计: 分档晋级率(存池/晋级家数, 比率展示层算) + 涨停溢价(赚钱效应) + 炸板池(亏钱效应)
	promo_t1_pool?: number | null
	promo_t1_ok?: number | null
	promo_t2_pool?: number | null
	promo_t2_ok?: number | null
	promo_t3_pool?: number | null
	promo_t3_ok?: number | null
	promo_t4p_pool?: number | null
	promo_t4p_ok?: number | null
	premium_pool?: number | null
	premium_avg_pct?: number | null
	premium_median_pct?: number | null
	broken_pool?: number | null
	broken_avg_pct?: number | null
}

export interface RegimeHistory {
	rows: RegimeRow[]
	total: number
}

export interface RegimeStateItem {
	state: RegimeState
	label: string
	count: number
	pct: number
}

export interface RegimeStates {
	distribution: RegimeStateItem[]
	days: number
}

export interface RegimeCoverage {
	rows: number
	earliest_date: string | null
	latest_date: string | null
}

// ── 市场阶段(情绪周期) 与 主线 ──
export type MarketPhase = 'ice' | 'ignite' | 'rally' | 'climax' | 'ebb' | 'repair'

export const MARKET_PHASE_LABELS: Record<MarketPhase, string> = {
	ice: '冰点',
	ignite: '启动',
	rally: '主升',
	climax: '高潮',
	ebb: '退潮',
	repair: '修复',
}

export const MARKET_PHASE_COLORS: Record<MarketPhase, string> = {
	ice: '#38bdf8',     // 天蓝(冻结)
	ignite: '#f59e0b',  // 琥珀(升温)
	rally: '#ef4444',   // 红(主升)
	climax: '#d946ef',  // 品红(极端)
	ebb: '#14b8a6',     // 青(退潮)
	repair: '#94a3b8',  // 灰(修复)
}

export const MARKET_PHASE_ORDER: MarketPhase[] = ['ice', 'ignite', 'rally', 'climax', 'ebb', 'repair']

export interface MainlineMemberStat {
	member: string
	top5_days: number
	score_sum: number
	max_boards: number
	leader_symbol: string
}

export interface PhaseSegment {
	phase: MarketPhase
	label: string
	start: string
	end: string
	days: number
	avg_height: number
	avg_first_board: number
	avg_ge2: number
	avg_promo: number | null
	avg_seal_rate: number
	top_mainlines: MainlineMemberStat[]
}

export interface PhaseSegments {
	segments: PhaseSegment[]
	total: number
}

export interface MainlineRow {
	date: string
	kind: string
	member: string
	limit_up_count: number
	ge2_count: number
	max_boards: number
	boards_sum: number
	rungs_filled: number
	leader_symbol: string
	score: number
	rank: number
}

export interface MainlineLeader {
	member: string
	top1_days: number
	avg_score: number
	max_boards: number
}

export interface MainlineFilter {
	min_members: number
	max_members: number
	blacklist: string[]
	exclude_st: boolean
}

// ===== 情绪评分口径 (看板「情绪雷达」配置对话框) =====

/** 一个子项: 原始指标 → [low, high] 归一化到 0..100, 再按 weight 参与维度合成 */
export interface EmotionScoreTerm {
	key: string
	label: string
	weight: number
	low: number
	high: number
	unit: string
}

/** 一个维度: 由若干子项加权得到 0..100; invert = 逆向指标 (分越高盘面越差, 取反) */
export interface EmotionScoreDimension {
	label: string
	weight: number
	invert?: boolean
	terms: EmotionScoreTerm[]
}

export interface EmotionScoreConfig {
	dimensions: Record<string, EmotionScoreDimension>
	/** 档位阈值: score ≥ strong → 强势, ≥ warm → 偏暖, … 递减 */
	thresholds: Record<string, number>
}

export interface EmotionScoreConfigPayload {
	config: EmotionScoreConfig
	defaults: EmotionScoreConfig
	dimension_order: string[]
	labels: { key: string; name: string }[]
	customized: boolean
}

export interface MainlineResult {
	rows: MainlineRow[]
	leaders: MainlineLeader[]
	membership_note: string
	filter: MainlineFilter
}

// ===== 大盘复盘 =====
export interface AiReviewReport {
	id: string
	as_of: string
	focus?: string
	content: string
	summary?: string
	emotion_score?: number | null
	emotion_label?: string
	/** P1-15 模型归属: 生成该复盘时用的模型/服务商/档案 id (旧报告无此字段) */
	model?: string
	provider?: string
	profile_id?: string
	created_at: string
}

// ===== AI 分析不可篡改账本 (P2-23) =====
/** 账本条目 (run/link/checkpoint 混合; 字段按 type 取用) */
export interface AiAuditEntry {
	seq: number
	ts: string
	type: 'run' | 'link' | 'checkpoint'
	audit_id?: string
	kind?: string
	symbol?: string
	model?: string
	provider?: string
	profile_id?: string
	/** link 条目: 绑定的报告 id */
	report_id?: string
	/** checkpoint 条目 */
	day?: string
	runs_today?: number
	/** run 条目: 输入指纹清单 */
	inputs?: AiAuditInputItem[]
	prompt_sha256?: string
	output_sha256?: string
	output_chars?: number
	hash: string
	prev_hash: string
}

export interface AiAuditInputItem {
	name: string
	as_of?: string
	rows?: number | null
	sha256: string
	snapshot_ref?: string
	/** detail 接口回填: ok=快照在 / expired=已过保留期清理 */
	snapshot_state?: 'ok' | 'expired'
}

export interface AiAuditDetail extends AiAuditEntry {
	links: AiAuditEntry[]
}

export interface AiAuditVerifyResult {
	ok: boolean
	checked: number
	snapshots_checked: number
	snapshots_missing: number
	retain_days: number
	errors: string[]
}

export interface AiAuditRecompareResult {
	ok: boolean
	recomparable?: boolean
	current_available?: boolean
	match?: boolean
	stored_sha256?: string
	current_sha256?: string
	stored_as_of?: string
	note?: string
	error?: string
}

// ===== 龙虎榜 (fuyao 专有, 复盘页) =====
export interface DragonTigerStockItem {
	/** 后端已归一 (缺失时由 ticker 推导); 旧缓存/异常数据源可能为 null, 消费方需兜底 */
	thscode: string | null
	ticker?: string | null
	name?: string | null
	change?: number | null      // 当日涨跌幅 (小数制)
	net_value?: number | null   // 龙虎榜净买入 (元)
	net_rate?: number | null    // 净买占比 (小数制)
	buy_value?: number | null   // 买入额 (元)
	sell_value?: number | null  // 卖出额 (元)
	hot_rank?: number | null    // 同花顺人气排名 (小=靠前)
	range_days?: number | null  // 1=当日榜 3=3日榜
	hot_money_net_value?: number | null
	hot_money_item_net_value?: number | null  // 游资榜 rows 专用: 该席位在该股的净买入
	org_net_value?: number | null
	org_net_rate?: number | null
	org_buy_num?: number | null
	org_sell_num?: number | null
	concept_list?: { name?: string }[] | null
}

export interface DragonTigerHotMoney {
	name?: string | null
	buying?: number | null                    // 席位合计净买入 (元)
	rows?: DragonTigerStockItem[] | null      // 关联股票 (字段同 stock item)
}

export interface DragonTigerPayload {
	state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
	requested_date?: string | null
	trade_date?: string | null
	message?: string
	all?: {
		trade_date?: string | null;
		stock_count?: number | null;
		count?: number | null;
		stock_items?: DragonTigerStockItem[]
	}
	org?: {
		trade_date?: string | null;
		stock_count?: number | null;
		count?: number | null;
		stock_items?: DragonTigerStockItem[]
	}
	hot_money?: { trade_date?: string | null; count?: number | null; hot_money_items?: DragonTigerHotMoney[] }
}

/** 龙虎榜本地检索个股行: 全榜/机构榜按 (日期,代码) 合并, boards 记录命中榜单 */
export interface DragonTigerSearchStockRow extends DragonTigerStockItem {
	date: string
	boards: ('all' | 'org')[]
}

/** 龙虎榜本地检索席位行: 关联股净买优先取 hot_money_item_net_value (席位口径) */
export interface DragonTigerSearchSeatRow {
	date: string
	name?: string | null
	buying?: number | null
	rows?: DragonTigerStockItem[] | null
}

/** GET /dragon-tiger/search: 仅覆盖本地已缓存日期; no_cache=本地无任何缓存 */
export interface DragonTigerSearchPayload {
	state: 'ok' | 'no_cache'
	dimension: 'stock' | 'seat'
	keyword: string
	start?: string | null
	end?: string | null
	/** 实际扫描的缓存日期 (降序) */
	dates: string[]
	results: (DragonTigerSearchStockRow | DragonTigerSearchSeatRow)[]
}

// ===== 盘前风向标 (fuyao 专有, 复盘页) =====
export interface AuctionBenchmarkItem {
	thscode: string
	ticker?: string | null
	name?: string | null
	auction_pct?: number | null   // 竞价涨跌幅 (百分数原值, 如 9.97 = +9.97%)
	tags?: string[]               // 同花顺概念标签
	day0_oc?: number | null       // 当日开盘买→收盘卖 (小数制, 服务端由本地日K enrich)
	day0_pct?: number | null      // 当日全天涨跌幅 (小数制)
	d1_pct?: number | null        // 次日收盘→收盘 (小数制; 最新交易日无次日为 null)
}

export interface AuctionBenchmarkPayload {
	state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
	requested_date?: string | null
	trade_date?: string | null
	count?: number
	message?: string
	items?: AuctionBenchmarkItem[]
}

// ===== Strategy Engine =====
/** 参数级联显隐条件 (UI 元数据, 后端原样透传)。三种形态可递归组合:
 *  { param, in } — values[param] ∈ in;  { all: [...] } — 全部成立;  { any: [...] } — 任一成立 */
export interface ParamVisibleIf {
	param?: string
	in?: (string | number | boolean)[]
	all?: ParamVisibleIf[]
	any?: ParamVisibleIf[]
}

/** 仓位策略定义 (设置 → 定义 → 仓位策略 / 回测设置引用) */
export type PositionPolicyParam = Omit<StrategyParamDef, 'type'> & { type: StrategyParamDef['type'] | 'date' }
export type PositionPolicyValues = Record<string, number | boolean | string>
export interface PositionPolicyMeta {
	id: string
	label: string
	description: string
	params: PositionPolicyParam[]
}

export interface PositionPolicyInfo {
	id: string
	label: string
	description: string
	params: PositionPolicyParam[]
	source_file: string
}

export interface PositionPolicyTemplate {
	key: string
	label: string
	description: string
	meta: PositionPolicyMeta
	code: string
}

export interface PositionPolicySavePayload {
	id?: string
	label: string
	description?: string
	params?: PositionPolicyParam[]
	code: string
}

export interface StrategyParamDef {
	unit?: string
	id: string
	label: string
	type: 'float' | 'int' | 'select' | 'bool' | 'string'
	default: number | string | boolean
	min?: number
	max?: number
	step?: number
	/** 字符串数组为标准口径; 兼容旧策略手写的 {label, value} 对象 */
	options?: (string | { label?: string; value?: string })[]
	/** UI 元数据: 分组节标题 (相同组名的相邻参数归并) */
	group?: string
	/** UI 元数据: 级联显隐 — 条件成立时显示 (见 ParamVisibleIf) */
	visible_if?: ParamVisibleIf
	/** UI 元数据: select 各选项被选中时批量应用的参数值 (如标的池预设 → 开关+默认值) */
	option_applies?: Record<string, Record<string, string | number | boolean>>
}

export interface CompositeChildInfo {
	id: string
	name: string
	source: string
	weight: number
}

export type EtfSyncTask = 'live' | 'history' | 'actions'

export interface EtfSyncConfig {
	symbols: string[]
	allow_network: boolean
	authorized_routes?: { depth5: string; adj_factor: string } | null
	rule_sync: boolean
	actions_source: 'route' | 'eastmoney'
	live: boolean
	actions: boolean
	live_source: 'route' | 'tencent'
	history_source: 'route' | 'zhundata' | 'archive'
	auto_days: number
}

export interface EtfSyncReport {
	task: EtfSyncTask
	at: string
	ok: boolean
	received: number
	missing: number
	added: number
	events: number
	missing_slots?: number
	empty_symbols?: string[]
	warnings: string[]
}

export interface EtfSyncStatus {
	routes?: { depth5: string; adj_factor: string }
	rules?: { at: string; as_of: string | null } | null
	config: EtfSyncConfig
	direct_sources: ('tencent' | 'eastmoney')[]
	results: Partial<Record<EtfSyncTask, EtfSyncReport>>
	running: EtfSyncTask[]
	slots: number
}

export type EtfLimit = { ticks: number } | { price: number } | { signal: true }

export interface SlippageOptions {
	slippage_model?: 'rounded' | 'bps' | 'ticks'
	slippage_ticks?: number
}

export interface EtfOrders extends SlippageOptions {
	t1_exit_time?: string | null
	buy?: EtfLimit | null
	sell?: EtfLimit | null
	queue?: 'off' | 'estimate' | 'depth'
	participation_pct?: number
	ahead_lots?: number
	public_actions?: boolean
}

export interface StrategyDetail {
	etf_orders?: EtfOrders
	etf_exit_time?: string | null
	id: string
	name: string
	description: string
	tags: string[]
	source: 'custom' | 'ai' | 'composite'
	research_only?: boolean
	library?: StrategyLibraryInfo | null
	execution_backend: 'polars_expr' | 'matrix_native' | 'python_history_legacy' | 'composite' | 'minute_filter'
	entry_execution?: 'post_auction'
	minute_entry?: 'next_minute_limit'
	minute_exit?: string
	minute_display?: {
		entry_label?: string
		entry_hint?: string
		exit_label?: string
		exit_hint?: string
		summary?: string
		timing_note?: string
		signals?: Record<string, string>
		options?: { days: number; label: string; hint?: string; rule?: string }[]
		preset?: { capital: number; positions: number; exposure: number; label: string }
	}
	minute_position_limit?: number
	exit_on_entry_seal?: boolean
	asset_types: string[]
	timeframes: string[]
	version: string
	basic_filter: Record<string, any>
	params: StrategyParamDef[]
	params_defaults: Record<string, any>
	scoring: Record<string, number>
	scoring_directions: Record<string, ScoringDirection>
	entry_signals: string[]
	exit_signals: string[]
	// 叠加条件 (每策略 overlay 硬过滤); 无覆盖时空数组
	overlay_filter?: CustomSignalCondition[]
	minute_exit_trigger_supported_signals: string[]
	stop_loss: number | null
	take_profit: number | null
	hold_limit_up?: boolean
	take_profit_mode?: 'intraday' | 'close'
	trailing_stop: number | null
	trailing_take_profit_activate: number | null
	trailing_take_profit_drawdown: number | null
	max_hold_days: number | null
	display_limit?: number
	order_by: string
	descending: boolean
	limit: number
	// 叠加策略(composite)专属: 子策略列表与合并模式。非 composite 时为 null。
	composite_children?: CompositeChildInfo[] | null
}

export type ScoringDirection = 'high' | 'low'

// ===== Strategy Pool v2 (池成员 + 策略库分组/归档) =====

export interface StrategyPoolGroup {
	id: string
	name: string
}

/** 策略库元数据 — 库级属性, 与是否在池中无关 */
export interface StrategyLibraryMeta {
	/** 自定义分组; null = 未分组 (「自定义/AI/叠加」是来源分类, 不在此) */
	group: string | null
	/** 已归档 (可逆): 策略库与选择器隐藏, 同时移出池 */
	archived: boolean
	archived_at: string | null
	/** 加入时间 (策略保存/首次被引擎看到时登记; 排序依据) */
	added_at: string | null
}

export interface StrategyLibraryInfo extends StrategyLibraryMeta {
	group_name: string | null
}

export interface StrategyPoolSnapshot {
	/** 旧服务/测试快照允许缺失; 新服务用它丢弃晚到的旧响应。 */
	revision?: number
	groups: StrategyPoolGroup[]
	/** 参与扫描的策略 ID 有序列表 (纯顺序, 不带属性) */
	pool: string[]
	meta: Record<string, StrategyLibraryMeta>
}

export interface StrategyBuildResult {
	code: string
	meta: Record<string, any>
	valid: boolean
	error: string | null
}

export type StrategyBuildStreamEvent =
	| { type: 'meta'; strategy_id?: string; step?: number }
	| { type: 'delta'; content: string }
	| ({ type: 'result' } & StrategyBuildResult)
	| { type: 'error'; message: string }
	| { type: 'ping' }

export interface StrategyCodeSaveResult {
	ok: boolean
	strategy_id: string
	source: 'ai' | 'custom' | 'composite'
	path: string
	meta: Record<string, any>
	research_only?: boolean
}

/** AI 迭代每一轮的回测证据 (stats 为比率, 0.15 = 15%) */
export interface AiIterateRound {
	round: number
	stats: Record<string, number> | null
	backtest_error?: string | null
	change_summary: string
}

export interface AiIterateResult {
	draft_strategy_id: string
	rounds: AiIterateRound[]
	final_code: string
	final_meta: Record<string, any>
}

// ===== Custom Signals (自定义信号) =====
export interface CustomSignalCondition {
	left: string     // 字段名
	op: string       // > >= < <= == !=
	right: string | number  // "field:xxx" 或数字常量 (迁移的历史信号常量为 number, 后端两者均合法)
	leftDays?: number   // 左字段取几日前 (0=当日, 默认)
	rightDays?: number  // 右字段取几日前 (仅 right 为字段时有意义)
}

export interface CustomSignal {
	id: string
	name: string
	kind: 'entry' | 'exit' | 'both'
	conditions: CustomSignalCondition[]
	enabled: boolean
	timeframe?: 'daily' | 'intraday'
	min_bars?: number
	/** 显式输出列名 (缺省 csg_{id}); 迁移自内置的定义沿用 signal_* 原列名, 编辑保存须原样回传 */
	column?: string
	/** 已归档 (可逆): 信号库/选择器隐藏, 但仍照常编译注入, 引用它的策略不受影响 */
	archived?: boolean
	archived_at?: string | null
	/** 创建时间 (旧定义可能缺失 → undefined, 排序时回退名称) */
	created_at?: string | null
}

export interface CustomSignalFieldGroup {
	key: string
	label: string
	fields: { key: string; label: string }[]
}

export interface CustomSignalOptions {
	fields: { key: string; label: string }[]
	groups?: CustomSignalFieldGroup[]
	maxDays?: number
	operators: string[]
	/** string 扩展字段 (概念/行业归属): 这些字段用 stringOperators + 字符串右值 */
	stringFields?: string[]
	stringOperators?: string[]
	kinds: { key: string; label: string }[]
}

export interface CustomSignalAIGenerateResult {
	name: string
	conditions: CustomSignalCondition[]
}

// ===== Monitor (监控规则 + 触发记录) =====
export interface MonitorCondition {
	field: string
	op: string              // truth | > >= < <= == !=
	value?: number | null   // op 非 truth 时必填
}

export type StrategyNotifyEvent = 'buy_signal' | 'sell_signal' | 'pool_entry' | 'pool_exit'

export type SectorKind = 'index' | 'concept' | 'industry'

export interface SectorMonitorTarget {
	key: string
	kind: SectorKind
	name: string
	symbol?: string
	source_id?: string
	field?: string
	source_field?: string
	value?: string
	level?: number | null
	available: boolean
	member_count: number
}

export interface AbnormalWindowInfo {
	/** 实时偏离值 (小数) */
	value: number
	/** 该窗口阈值 (小数) — 后端已按偏离方向取对应侧 (严重异动负向更严) */
	threshold: number
	/** 接近度 |value|/threshold */
	closeness: number
}

export type AbnormalStatus = 'triggered' | 'edge' | 'watch'

export interface AbnormalRow {
	symbol: string
	name: string | null
	board: string
	st: boolean
	close: number | null
	rt_pct: number | null
	windows: Record<string, AbnormalWindowInfo>
	max_closeness: number
	status: AbnormalStatus
}

export interface AbnormalOverview {
	asof: number
	cache_date: string | null
	bench_rt_pct: number
	includes_today: boolean
	rules: Array<{
		board: string
		st: boolean
		/** 各窗口双侧阈值 {up: 正向, down: 负向} (小数) */
		thresholds: Record<string, { up: number; down: number }>
		note: string
	}>
	counts: { triggered: number; edge: number; watch: number }
	rows: AbnormalRow[]
}

// ===== 盘中异动 (enriched 当日信号聚合, 异动监控「盘中」tab) =====
export type IntradaySignalKey = 'limit_up' | 'broken' | 'recovery' | 'limit_down'
	| 'new_high' | 'new_low' | 'volume_surge'

export interface AbnormalIntradayRow {
	symbol: string
	name?: string | null
	close?: number | null
	change_pct?: number | null      // 今日涨跌幅 (小数制)
	amplitude?: number | null       // 日振幅 (小数制)
	vol_ratio_5d?: number | null    // 5日量比
	turnover_rate?: number | null   // 换手率 (百分数原值)
	consecutive_limit_ups?: number | null
	signals: IntradaySignalKey[]    // 命中信号 (按优先级排序)
}

export interface AbnormalIntradayPayload {
	cache_date?: string | null
	counts?: Partial<Record<IntradaySignalKey, number>>
	rows?: AbnormalIntradayRow[]
}

// ===== 涨停事件时间线 (分钟K派生封板/开板/回封, 异动「盘中」tab 封板事件面板) =====
export type LimitEventType = 'seal' | 'open' | 'reseal'

export interface LimitEventItem {
	time: string                    // bar 时间 "HH:MM" (北京墙钟, 分钟精度)
	type: LimitEventType
}

export interface AbnormalLimitEventRow {
	symbol: string
	name?: string | null
	close?: number | null
	change_pct?: number | null
	first_seal_time: string         // 首次封板时间 "HH:MM"
	open_count: number              // 开板次数
	reseal_count: number            // 回封次数
	sealed_minutes: number          // 封板时长 (分钟 bar 计数)
	currently_sealed: boolean       // 最新 bar 是否仍封板
	last_event: LimitEventItem
	events: LimitEventItem[]        // 时间升序事件序列
}

export interface AbnormalLimitEventsPayload {
	asof: number
	cache_date: string | null
	direction: 'up' | 'down'
	minute_available: boolean       // 分钟K缺失时 false, rows/events 为空
	rows: AbnormalLimitEventRow[]   // 按最近事件时间降序
	events: Array<LimitEventItem & { symbol: string; name?: string | null }>  // 扁平降序
}

export interface MonitorRule {
	id: string
	name: string
	enabled: boolean
	type: 'strategy' | 'signal' | 'price' | 'market' | 'ladder' | 'sector' | 'abnormal' | 'volume_delta' | 'date'
	asset_type?: 'stock' | 'etf' | 'index'
	scope: 'symbols' | 'all' | 'sector' | 'watchlist_group'
	symbols: string[]
	/** scope=watchlist_group 时绑定的自选分组 id (成员动态解析, 增删自选自动生效) */
	group_id?: string | null
	sector?: string | null
	sector_kind?: SectorKind | null
	sector_targets?: SectorMonitorTarget[]
	sector_trigger?: 'change_pct' | 'momentum'
	threshold_pct?: number
	window_minutes?: 1 | 3 | 5 | 10 | 15
	/** abnormal 专属: 关注窗口 (any=全部) */
	abnormal_window?: 'any' | '3d' | '10d' | '30d'
	strategy_id?: string | null
	direction: 'entry' | 'exit' | 'both' | 'up' | 'down'
	notify_events?: StrategyNotifyEvent[]
	score_min?: number | null
	score_max?: number | null
	conditions: MonitorCondition[]
	logic: 'and' | 'or'
	cooldown_seconds: number
	severity: 'info' | 'warn' | 'critical'
	message: string
	webhook_url?: string
	webhook_enabled?: boolean  // 兼容老规则, 已由 webhook_channels 取代
	webhook_channels?: string[]  // 合法值: feishu | wecom | dingtalk | custom | email
	created_at?: string
	runtime_warning?: string
	// ladder 专属: 封单监控; volume_delta 复用 metric 表示阈值口径 (volume=手数, amount=金额)
	metric?: 'sealed_vol' | 'sealed_amount' | 'volume' | 'amount'
	threshold?: number                        // 封单 <= 此值时报警
	// volume_delta 专属 (轮询放量): 相邻两次全市场快照的成交量增量(手)
	threshold_volume?: number                 // 单轮增量 >= 此值时报警
	threshold_amount?: number                 // metric=amount 时: 单轮增量 >= 此值(元)时报警
	basic_filter?: VDBasicFilter             // 基础过滤 (与策略 basic_filter 语义对齐)
	// date 类型 (日期提醒): 纯日历窗口, 无行情 conditions
	remind_date?: string | null   // YYYY-MM-DD
	lead_days?: number            // 提前 N 天进入提醒窗口
	lot_id?: string               // 由「持仓提醒」页生成的规则, 托管在批次页 (监控中心只读)
}

// 批次登记 (薄批次, 页面名"持仓提醒") — 只作监控规则生成的载体, 不做任何会计
export interface Lot {
	id: string
	symbol: string
	qty: number
	cost_price: number
	buy_date?: string | null
	target_pct: number
	stop_pct: number
	remind_date?: string | null
	lead_days: number
	created_at?: string
}

// ===== Paper (虚拟账户/模拟盘) =====
/** 多账户: 追加 ?account= 查询参数 (缺省账户由后端 default 兜底)。 */
function accUrl(base: string, account?: string): string {
	if (!account) return base
	return `${base}${base.includes('?') ? '&' : '?'}account=${encodeURIComponent(account)}`
}

export interface PaperAccount {
	id: string
	name?: string
	initial_cash: number
	cash: number
	commission_pct: number
	stamp_tax_pct: number
	slippage_bps: number
	queue_limit_orders?: boolean
	status: 'active' | 'frozen'
	created_at: string
}

export interface PaperAccountSummary {
	id: string
	name: string
	status: 'active' | 'frozen'
	initial_cash?: number
	cash?: number
	latest_nav?: number | null
	created_at?: string
}

/** 多账户横向对比行 (GET /api/paper/compare): 概览 + 回合统计 + 定版净值
 *  holdings_count 起的对比字段为后端加法扩展, 旧响应可能缺失 → 可选 */
export interface PaperCompareRow {
	account: string
	name: string
	status: 'active' | 'frozen'
	initial_cash: number
	fees: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number; transfer_fee_pct?: number }
	total: number
	cash: number
	market_value: number
	total_pnl: number
	pnl_pct: number | null
	rounds: number
	win_rate: number
	profit_loss_ratio: number | null
	avg_holding_days: number
	realized_pnl: number
	max_drawdown: number | null
	nav: Array<{ date: string; nav: number }>
	/** 对比展示字段 (后端增量, 旧响应可缺) */
	holdings_count?: number
	created_at?: string | null
	last_nav_date?: string | null
	/** 最近两个定版净值的涨跌 (百分数值, 1.5 = +1.5%) */
	day_change_pct?: number | null
	auto_rules?: Array<{ name: string; match_kind: string; match_id: string; side: 'buy' | 'sell'; enabled: boolean }>
	auto_enabled?: number
	/** 盘中实时估算 (后端增量, 当日快照就绪才有): live_* 为快照价口径 */
	live_total?: number | null
	live_pnl_pct?: number | null
	estimating?: boolean
}

/** FIFO 配对回合 (GET /api/paper/rounds): 开仓成本含买入费, 平仓净额扣卖出费 */
export interface PaperRound {
	symbol: string
	open_date: string
	close_date: string
	qty: number
	pnl: number
	pnl_pct: number
	holding_days: number
}

/** 对比批量创建的单个来源 (POST /api/paper/arena/batch_create) */
export interface PaperArenaSource {
	name?: string
	match_kind: 'strategy' | 'rule'
	match_id: string
	side?: 'buy' | 'sell' | 'auto'
	size_mode?: 'fixed_amount' | 'pct_equity'
	size_value?: number
	order_type?: 'market' | 'next_open' | 'close'
	cooldown_days?: number
	/** 最大同时持仓标的数 (0 = 不限); 对齐回测 max_positions 口径 */
	max_positions?: number
}

export interface PaperHolding {
	at_cost?: boolean
	symbol: string
	asset_type: string
	qty: number
	avg_cost: number
	last_price: number
	market_value: number
	pnl: number
	pnl_pct: number
	available_qty: number
	sell_lag_sessions?: 0 | 1
}

export interface PaperNavItem {
	date: string
	cash: number
	receivable?: number
	mv: number
	nav: number
	benchmark_close?: number
	reconstructed?: boolean
	estimated_symbols?: string[]
	cost_symbols?: string[]
}

export interface PaperOverview {
	initialized: boolean
	account_id?: string
	account_name?: string
	status?: 'active' | 'frozen'
	queue_limit_orders?: boolean
	cash?: number
	receivable?: number
	market_value?: number
	total?: number
	total_pnl?: number
	initial_cash?: number
	estimating?: boolean
	holdings?: PaperHolding[]
	fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number; transfer_fee_pct?: number }
}

export interface PaperOrder {
	id: string
	symbol: string
	asset_type: string
	side: 'buy' | 'sell'
	qty: number
	order_type: 'market' | 'next_open' | 'close' | 'limit'
	limit_price?: number
	close_if_unfilled?: boolean
	status: 'pending' | 'filled' | 'cancelled' | 'expired'
	ref_price?: number | null
	postponed: number
	source: string
	created_at: string
	filled_at?: string | null
	fill_price?: number | null
	fees?: number | null
	reason?: string | null
}

export interface PaperAutoRule {
	id: string
	name: string
	match_kind: 'strategy' | 'rule'
	match_id: string
	/** auto = 跟随策略信号方向 (入场/进池买入, 出场/移出全平); 仅 match_kind=strategy 支持 */
	side: 'buy' | 'sell' | 'auto'
	size_mode: 'fixed_amount' | 'pct_equity'
	size_value: number
	order_type: 'market' | 'next_open' | 'close'
	cooldown_days: number
	/** 最大同时持仓标的数 (仅约束买入开新仓, 0 = 不限); 对齐回测 max_positions 口径 */
	max_positions?: number
	enabled: boolean
	created_at: string
}

export interface PaperFill {
	seq: number
	ts: string
	date: string
	order_id: string | null
	symbol: string
	asset_type: string
	side: 'buy' | 'sell' | 'corp_action'
	qty?: number
	price?: number
	fee?: number
	kind?: 'fill' | 'corp_action' | 'dividend_payment'
	dividend?: number
	payment_date?: string
	cash_delta?: number
	factor?: number
	qty_before?: number
	qty_after?: number
	cost_before?: number
}

export interface VDBasicFilter {
	price_min?: number | null                 // 股价下限 (元)
	price_max?: number | null                 // 股价上限 (元)
	market_cap_min?: number | null            // 总市值下限 (元)
	float_cap_min?: number | null             // 流通市值下限 (元)
	float_cap_max?: number | null             // 流通市值上限 (元)
	amount_min?: number | null                // 当日成交额下限 (元)
	exclude_st?: boolean                      // 剔除 ST
}

export interface MonitorRuleOptions {
	threshold_fields: { key: string; label: string }[]
	builtin_signals: { key: string; label: string }[]
	custom_signals: { key: string; label: string }[]
	operators: string[]
	types: { key: string; label: string }[]
	scopes: { key: string; label: string }[]
	logics: { key: string; label: string }[]
	severities: { key: string; label: string }[]
	directions: { key: string; label: string }[]
	intraday_signal_support: {
		available: boolean
		source: string | null
		max_symbols: number
		reason: string
	}
	sector_targets: Record<SectorKind, SectorMonitorTarget[]>
	/** 行情延时分钟(后端 `rules_for(market)` 单一权威); CN=0, 港股>0。禁前端写死。 */
	quote_delay_minutes: number
}

export interface AlertEvent {
	ts: number
	rule_id?: string
	rule_name?: string
	source: string
	type: string
	symbol?: string
	name?: string | null
	message: string
	price?: number | null
	change_pct?: number | null
	signals?: string[]
	severity?: string
	strategy_id?: string
	conditions?: MonitorCondition[]
	logic?: 'and' | 'or'
	sector_kind?: SectorKind
	sector_key?: string
	sector_name?: string
	sector_source_field?: string
	sector_value?: string
	sector_level?: number | null
	window_change_pct?: number | null
	coverage_ratio?: number
	valid_count?: number
	total_count?: number
	up_count?: number
	down_count?: number
	leader?: { symbol?: string; name?: string; change_pct?: number } | null
	/** 标的所属市场(后端事件透传); 旧事件可能缺失 */
	market?: Market
	/** 行情延时分钟(港股延时快照); CN/旧事件缺失或 0 → 不标注 */
	quote_delay_minutes?: number | null
	/** 异动边缘告警 (source=abnormal) 附加字段 */
	abnormal_window?: string
	abnormal_value?: number
	abnormal_threshold?: number
	abnormal_closeness?: number

	/** ext 富化字段 (行业/概念等), 键为 "{configId}__{fieldName}" */
	[key: string]: unknown
}

/** 生成监控规则 id (时间戳 + 随机后缀), 用户无需手动填写。 */
export function genRuleId(): string {
	const ts = Date.now().toString(36)
	const rand = Math.random().toString(36).slice(2, 6)
	return `mr_${ts}_${rand}`
}

// ===== Limit Ladder =====
export interface LimitLadderStock {
	symbol: string
	name?: string | null
	close?: number | null
	change_pct?: number | null
	consecutive_limit_ups?: number | null
	consecutive_limit_downs?: number | null
	status?: 'limit_up' | 'broken' | 'failed' | 'limit_down' | 'recovery' | null
	/** 五档 sealed: real=真封板, fake=假涨停(已归炸板), pending=待确认, null=降级/无能力 */
	sealed_status?: 'real' | 'fake' | 'pending' | null
	/** 封单量(买一/卖一量), 仅真封板有值 */
	sealed_vol?: number | null
	/** 最终状态为涨跌停且当天开高低收四价相同 */
	is_one_word?: boolean
}

export interface LimitLadderTier {
	boards: number
	count: number
	stocks: LimitLadderStock[]
}

export interface LimitLadderResult {
	as_of: string
	tiers: LimitLadderTier[]
	/** 双方向涨跌停计数(修正后, 不论当前 direction) */
	counts?: { up: number; down: number }
	/** 双方向涨跌停原始计数(修正前, 供弹窗对比) */
	counts_raw?: { up: number; down: number }
	/** sealed 数据是否就绪(false→前端显示降级标识) */
	sealed_ready?: boolean
	/** sealed 数据 age(秒), null=盘后定版或无数据 */
	sealed_age?: number | null
	/** sealed 修正统计: real=真封板, fake=假涨停(归炸板), pending=待确认 */
	sealed_counts?: { real: number; fake: number; pending: number }
	/** 涨停侧 sealed 明细 */
	sealed_counts_up?: { real: number; fake: number; pending: number }
	/** 跌停侧 sealed 明细 */
	sealed_counts_down?: { real: number; fake: number; pending: number }
}

// ===== Backtest =====
export interface BacktestResult {
	run_id: string
	config: any
	stats: Record<string, any>
	equity_curve: { date: string; value: number }[]
	trades: any[]
	per_symbol_stats: { symbol: string; total_return: number }[]
}

// ===== Factor Backtest =====
export interface FactorDataStatus {
	/** 本地数据源可用性，独立于生命周期。旧版本可能没有该字段。 */
	data_ready?: boolean | null
	data_hint?: string | null
}

export interface FactorColumn extends FactorDataStatus {
	id: string
	label: string
	group: string
	desc: string
	archived?: boolean
}

// ===== Factor Library (注册表, P1) =====
export type FactorKind = 'base' | 'virtual' | 'composite' | 'custom'
export type FactorStability = 'stable' | 'experimental' | 'deprecated'
/** 公式语言档位 (P1-17): 同一段文本在不同档位下语义不同, 必须随因子一起存取 */
/** ml 档只经模型工场发布端点创建, 编辑器/校验不支持 (库列表只读展示) */
export type FactorLang = 'dsl' | 'python' | 'tdx' | 'ml'

export interface FactorLibraryItem extends FactorDataStatus {
	id: string
	label: string
	group: string
	kind: FactorKind
	version: number
	formula: string
	direction: 'high' | 'low' | 'none'
	unit: string
	warmup_bars: number
	pit: boolean
	asset_types: string[]
	stability: FactorStability
	/** 完整生命周期状态; 内置因子无盘上定义 → null (stability 是它的二元投影) */
	status: 'draft' | 'active' | 'watch' | 'retired' | null
	/** 已归档 (可逆): 不再出现在因子库/选择器, 但注册表照常计算, 引用方不受影响 */
	archived: boolean
	scale_free: boolean
	dependencies: string[]
	/** 公式语言; 编辑器据此恢复档位, 缺失会把通达信因子静默当 DSL 校验 */
	lang: FactorLang
}

export interface FactorDslError {
	code: string
	message: string
	position: { offset: number; line: number }
	detail?: Record<string, unknown>
}

export interface FactorValidateResponse {
	ok: boolean
	errors: FactorDslError[]
	dependencies: string[]
	referenced_factors: string[]
	warmup_bars: number
	cross_sectional: boolean
	/** 通达信档的翻译预览 (等价 DSL 文本); 其余档位恒为空串 */
	dsl_text: string
}

/** 通达信函数兼容表一行 — 与后端 builtins.compatibility_table() 同源。
 *  两种形状: 支持/宏展开档带 maps_to, 被拒档带 category+reason (后端不下发另一组键)。 */
export interface TdxCompatibilityRow {
	tdx: string
	/** operator=直接映射算子 · macro=用已有算子组合展开 · rejected=明确不支持 */
	kind: 'operator' | 'macro' | 'rejected'
	status: 'supported' | 'rejected'
	/** 支持档: 映射到的 DSL 算子名; 宏展开档: 展开式 */
	maps_to?: string
	/** 被拒档: 拒绝归类 future(未来函数)/perf(无法向量化)/data(缺数据)/drawing(画线) */
	category?: string
	/** 被拒档: 为什么不支持 */
	reason?: string
}

/** 通达信公式模板 — kind 区分连续值(可打分)与布尔信号(可当选股条件) */
export interface TdxTemplate {
	id: string
	name: string
	category: string
	kind: 'value' | 'signal'
	formula: string
	description: string
}

export interface FactorTdxMeta {
	compatibility: TdxCompatibilityRow[]
	templates: TdxTemplate[]
}

export interface FactorTrialResponse {
	ok: boolean
	n_dates: number
	null_ratio: number | null
	ic_mean: number | null
	ic_std: number | null
	ir: number | null
	ic_win_rate: number | null
	t_newey_west?: number | null
	ic_series: { date: string; ic: number; n_symbols: number }[]
	message?: string
}

export interface GroupStat {
	group: number
	label: string
	total_return: number
	annual_return: number
	max_drawdown: number
	sharpe: number
	win_rate: number
}

/** 回测候选 (candidates): 回测报告的持久化标量摘要; metrics 单位为小数 (0.052 = 5.2%) */
export interface BacktestCandidate {
	id: string
	kind: 'factor' | 'strategy'
	name: string
	source_id: string
	metrics: Partial<{
		total_return: number
		annual_return: number
		max_drawdown: number
		sharpe: number
		sortino: number
		win_rate: number
		n_trades: number
		profit_factor: number
		avg_return: number
		median_return: number
	}>
	data_as_of: string | null
	status: 'pending' | 'validated' | 'rejected'
	created_at: string
}

export interface FactorBacktestResult {
	run_id: string
	config: Record<string, any>
	ic_mean: number | null
	ic_std: number | null
	ir: number | null
	ic_win_rate: number | null
	ic_series: { date: string; ic: number }[]
	group_stats: GroupStat[]
	group_nav: Record<string, any>[]
	long_short_stats: Record<string, any>
	long_short_nav: { date: string; value: number }[]
	elapsed_ms: number
	n_symbols: number
	n_dates: number
	error: string | null
	/** P0-6 回测检查员: 放行但需留意的计划问题; 无警告时缺省 */
	preflight_warnings?: string[]
}

export interface FactorBatchItem {
	factor_name: string
	label: string
	group: string
	ic_mean: number | null
	ir: number | null
	ic_win_rate: number | null
	long_short_return: number | null
	long_short_max_drawdown: number | null
	n_symbols: number
	n_dates: number
	elapsed_ms: number
	error: string | null
	// metrics_v2 (P3): NW HAC t 值与 BH-FDR q 值; 样本不足为 null (前端降级经验规则)
	t_naive?: number | null
	t_newey_west?: number | null
	nw_lag?: number | null
	p_value?: number | null
	q_value?: number | null
}

export interface FactorBatchResult {
	run_id: string
	config: Record<string, any>
	results: FactorBatchItem[]
	elapsed_ms: number
	n_symbols: number
	n_dates: number
	error: string | null
	/** P0-6 回测检查员: 放行但需留意的计划问题; 无警告时缺省 */
	preflight_warnings?: string[]
}

// ===== Factor / strategy mining =====
export type MiningBudgetProfile = 'exploratory' | 'balanced' | 'strict'
export type MiningRunStatus =
	| 'queued'
	| 'running'
	| 'cancelling'
	| 'succeeded'
	| 'succeeded_with_budget_exhausted'
	| 'failed'
	| 'cancelled'
	| 'interrupted'
	| 'skipped_prerequisite'

export interface MiningAvailability {
	asset_type: 'stock' | 'etf'
	budget_profile: MiningBudgetProfile
	trading_bars: number
	required_bars: number
	outer_folds: number
	required_outer_folds: number
	eligible: boolean
	available_start: string | null
	available_end: string | null
	effective_start: string | null
	effective_end: string | null
	suggested_start: string | null
}

/** 挖掘锁诊断 (撞锁降级模式的持有者线索 + 强制释放判定)。 */
export interface MiningLockStatus {
	held: boolean
	mine: boolean
	holder: {
		pid: number
		started_at?: string
		process_started_at?: number
		role?: string
		host?: string
		schema_version?: number
	} | null
	/** 持有者线索来源: 锁文件内容 / 旧格式锁经操作系统扫描反查 */
	holder_source?: 'file' | 'os-scan' | null
	holder_alive: boolean
	pid_consistent: boolean
	active_runs: number
	store_idle_seconds: number | null
	stale_after_seconds: number
	force_releasable: boolean
	reason: string | null
}

export interface MiningRequestV1 {
	factor_names: string[]
	strategy_ids?: string[]
	symbols?: string[] | null
	asset_type?: 'stock' | 'etf'
	start?: string | null
	end?: string | null
	budget_profile?: MiningBudgetProfile
	commission_pct?: number
	stamp_tax_pct?: number
	slippage_bps?: number
	correlation_threshold?: number
	max_combination_factors?: number
	beam_width?: number
	max_finalists?: number
	force?: boolean
}

export interface MiningRunProgress {
	phase: string
	label?: string
	done?: number
	total?: number
	percent?: number
	elapsed_ms?: number
	message?: string
}

export interface MiningRun {
	run_id: string
	signature: string
	status: MiningRunStatus
	request: MiningRequestV1 & { auto?: boolean; auto_screening?: AutoScreening }
	source?: 'manual' | 'scheduled' | 'auto'
	created_at: string
	updated_at: string
	started_at?: string | null
	finished_at?: string | null
	data_as_of?: string | null
	progress?: MiningRunProgress | null
	error?: string | null
	reused?: boolean
	summary?: MiningResultSummary | null
}

// 自动挖掘 L1 筛选摘要 (后端 app/services/auto_mining.py 产出结构)
export interface AutoScreening {
	profile: MiningBudgetProfile
	gate: { min_abs_ic: number; min_abs_ir: number; min_abs_t: number; max_q: number }
	screen_window: { start: string; end: string }
	n_total: number
	n_qualified: number
	pool: string[]
	pool_truncated: boolean
	qualified: Array<{
		factor_name: string;
		label: string;
		group: string;
		ic: number | null;
		ir: number | null;
		t: number | null;
		q: number | null;
		direction: 1 | -1
	}>
	failed: Array<{
		factor_name: string;
		label: string;
		group: string;
		ic: number | null;
		ir: number | null;
		t: number | null;
		q: number | null;
		reason: string
	}>
	reason_counts: Record<string, number>
	elapsed_ms: number
}

export interface MiningAutoStartPayload {
	asset_type?: 'stock' | 'etf'
	start?: string | null
	end?: string | null
	budget_profile?: MiningBudgetProfile
	correlation_threshold?: number
	force?: boolean
}

export interface MiningAutoStartResponse {
	started: boolean
	reason?: string
	run?: MiningRun
	screening?: AutoScreening
}

export interface MiningResultSummary {
	factor_count: number
	selected_factor_count: number
	candidate_count: number
	valid_fold_count: number
	skipped_fold_count: number
	confidence: 'low' | 'standard' | 'high'
	budget_exhausted?: boolean
	elapsed_ms?: number
	peak_rss_bytes?: number
}

export interface MiningFactorRow {
	factor_name: string
	label?: string
	direction: 1 | -1
	score: number | null
	ic_mean: number | null
	ir: number | null
	coverage: number | null
	turnover: number | null
	spread_return?: number | null
	spread_sharpe?: number | null
	selected: boolean
	excluded_reason?: string | null
}

export interface MiningRegimeRow {
	state: 'overall' | 'strong' | 'range' | 'weak' | string
	label: string
	n_dates: number
	total_return: number | null
	sharpe: number | null
	max_drawdown: number | null
}

export interface MiningFoldRow {
	fold: number
	label?: string
	train_start?: string
	train_end?: string
	test_start?: string
	test_end?: string
	selected_factors?: string[]
	total_return: number | null
	sharpe: number | null
	max_drawdown?: number | null
	n_trades?: number | null
	skipped?: boolean
	reason?: string | null
	evaluation_kind?: 'selected' | 'cross' | 'benchmark' | null
}

export interface MiningCandidateGate {
	qualified: boolean
	reasons: string[]
}

export interface MiningCandidateRow {
	signature: string
	name: string
	kind: 'factor_combination' | 'existing_strategy'
	factor_names?: string[]
	strategy_id?: string | null
	regime_state?: string | null
	score: number | null
	oos_return: number | null
	oos_sharpe: number | null
	oos_max_drawdown: number | null
	oos_positive_fold_ratio: number | null
	oos_n_trades: number | null
	confidence: 'low' | 'standard' | 'high'
	valid_folds?: number | null
	skipped_folds?: number | null
	promoted_candidate_id?: string | null
	published_strategy_id?: string | null
	gate?: MiningCandidateGate | null
	folds?: MiningFoldRow[]
}

export interface MiningTelemetry {
	elapsed_ms?: number
	peak_rss_bytes?: number
	panel_scans?: number
	matrix_bytes?: number
	cache_hits?: number
	fold_reuses?: number
	serialized_result_bytes?: number
	phase_ms?: Record<string, number>
}

export interface MiningRequestSummary {
	asset_type: string
	budget_profile: string
	start: string | null
	end: string | null
	factor_count: number
	strategy_count: number
	commission_pct: number | null
	stamp_tax_pct: number | null
	slippage_bps: number | null
	correlation_threshold: number | null
}

export interface MiningResult {
	run_id: string
	methodology_version: string
	algorithm_version: string
	data_as_of: string | null
	summary: MiningResultSummary
	request_summary?: MiningRequestSummary | null
	factors: MiningFactorRow[]
	correlation: {
		labels: string[]
		matrix: (number | null)[][]
		pair_counts?: (number | null)[][]
		threshold: number
	}
	regimes: MiningRegimeRow[]
	candidates: MiningCandidateRow[]
	folds: MiningFoldRow[]
	telemetry: MiningTelemetry
}

export interface MiningEvent {
	id: number
	type: string
	timestamp?: string
	payload?: Record<string, unknown>
	message?: string
}

export interface MiningScheduleConfig {
	mining_schedule_enabled: boolean
	mining_schedule_weekday: number
	mining_budget_profile: Exclude<MiningBudgetProfile, 'exploratory'>
}

// ===== Factor evolution (P2-22a: GP 公式进化) =====
export type EvolutionRunStatus =
	| 'queued' | 'running' | 'cancelling' | 'cancelled'
	| 'succeeded' | 'failed'

export interface EvolutionStartPayload {
	symbols?: string[] | null
	asset_type?: 'stock' | 'etf'
	start?: string | null
	end?: string | null
	population_size?: number
	generations?: number
	horizon?: number
	max_symbols?: number
	max_depth?: number
	seed?: number | null
	llm_propose?: boolean
	llm_count?: number
	force?: boolean
}

export interface EvolutionTrainStats {
	ic_mean: number | null
	ir: number | null
	coverage: number | null
	fitness: number | null
	n_days: number
}

export interface EvolutionHoldoutStats {
	ic_mean: number | null
	ir: number | null
	t_nw: number | null
	p_value: number | null
	q_value: number | null
	dsr: number | null
	coverage: number | null
	n_days: number
}

export interface EvolutionSurvivor {
	key: string
	formula: string
	direction: 'high' | 'low' | 'none'
	train: EvolutionTrainStats
	holdout: EvolutionHoldoutStats
}

export interface EvolutionPruned {
	key: string
	formula: string
	reason: string
}

export interface EvolutionGenerationStat {
	gen: number
	evaluated: number
	best: number | null
	mean: number | null
	best_formula: string
	trials_total: number
}

export interface EvolutionPanelInfo {
	universe_total: number
	n_symbols: number
	n_rows: number
	n_days: number
	train_days: number
	holdout_days: number
	train_start: string
	train_end: string
	holdout_start: string
	holdout_end: string
}

export interface EvolutionLlmProposal {
	formula: string
	rationale?: string
	direction?: string
	key?: string
}

export interface EvolutionLlmRejected {
	formula: string
	reason: string
}

export interface EvolutionLlmInfo {
	requested: number
	proposed: number
	accepted: EvolutionLlmProposal[]
	rejected: EvolutionLlmRejected[]
	repair_rounds: number
	attribution?: { model?: string; provider?: string; profile_id?: string } | null
	error?: string | null
	elapsed_ms?: number
}

export interface EvolutionResult {
	status: string
	algorithm_version: string
	run_id: string
	request: Record<string, unknown>
	panel: EvolutionPanelInfo
	generations: EvolutionGenerationStat[]
	trials: { evaluated: number; duplicates: number; invalid: number }
	dsr: { expected_max_sharpe: number | null; variance_sharpes: number | null }
	survivors: EvolutionSurvivor[]
	pruned: EvolutionPruned[]
	llm?: EvolutionLlmInfo | null
	elapsed_ms: number
}

export interface EvolutionRunProgress {
	phase?: string
	label?: string
	done?: number
	total?: number
	best?: number | null
	mean?: number | null
	trials_total?: number
}

// 列表投影 (compact): 成功带 trials/panel/survivor_count; 详情 (full) 带 result
export interface EvolutionRun {
	run_id: string
	status: EvolutionRunStatus
	request: Record<string, unknown>
	created_at: string | null
	updated_at: string | null
	started_at: string | null
	finished_at: string | null
	error: string | null
	progress?: EvolutionRunProgress | null
	trials?: { evaluated: number; duplicates: number; invalid: number } | null
	panel?: EvolutionPanelInfo | null
	survivor_count?: number
	elapsed_ms?: number | null
	result?: EvolutionResult | null
}

// ===== ML train (P1: LightGBM 因子组合初筛) =====
export interface MlTrainStartPayload {
	factor_names: string[]
	asset_type?: 'stock' | 'etf'
	symbols?: string[]
	start?: string
	end?: string
	horizon?: number
	train_bars?: number
	test_bars?: number
	max_symbols?: number
	seed?: number
	/** 0 = 固定基线; >0 启用训练窗内 Optuna 搜索 (上限 64), 全 trials 计入 DSR 折减 */
	n_trials?: number
	force?: boolean
}

export interface MlTrainPanelInfo {
	n_symbols: number
	universe_total: number
	n_days: number
	n_train_days: number
	n_holdout_days: number
	train_start: string
	train_end: string
	holdout_start: string
	holdout_end: string
}

export interface MlTrainFold {
	fold: number
	train_start: string
	train_end: string
	test_start: string
	test_end: string
	n_train_rows: number
	n_test_rows: number
	ic_mean: number | null
	ic_std: number | null
	ir: number | null
	n_days: number
	degenerate?: boolean
}

export interface MlTrainCvInfo {
	n_folds: number
	train_bars: number
	test_bars: number
	ic_mean: number | null
	folds: MlTrainFold[]
}

/** Optuna 搜索的 6 个超参维度 (与后端 _TUNE_KEYS 一致) */
export interface MlTrainTuneParams {
	num_leaves: number
	learning_rate: number
	min_data_in_leaf: number
	feature_fraction: number
	bagging_fraction: number
	lambda_l2: number
}

export interface MlTrainTrial {
	number: number
	params: MlTrainTuneParams
	cv_ic_mean: number | null
	cv_ir_mean: number | null
}

/** 调参账本 (仅 n_trials>0): 基线作为首 trial 计入, DSR 按全部试验折减 */
export interface MlTrainTuningInfo {
	n_trials_requested: number
	trials_total: number
	timed_out: boolean
	best_trial: number
	best_params: MlTrainTuneParams
	best_cv_ic_mean: number | null
	trials: MlTrainTrial[]
}

export interface MlTrainHoldoutStats {
	ic_mean: number | null
	ic_std: number | null
	ir: number | null
	n_days: number
	n_rows: number
	coverage: number | null
	newey_west_t: number | null
	newey_west_p: number | null
	// ml-train-v2 新增 (旧 run 无这些字段); n_trials=0 时 trials_total=1、EM=0 (DSR 退化为 PSR)
	skew?: number | null
	kurt?: number | null
	trials_total?: number
	expected_max_sharpe?: number | null
	dsr?: number | null
}

export interface MlTrainFeatureImportance {
	factor: string
	gain_share: number
}

export interface MlTrainModelInfo {
	num_trees: number
	feature_names: string[]
	path: string
}

export interface MlTrainResult {
	status: string
	algorithm_version: string
	run_id: string
	request: Record<string, unknown>
	panel: MlTrainPanelInfo
	cv: MlTrainCvInfo
	holdout: MlTrainHoldoutStats
	tuning?: MlTrainTuningInfo | null
	feature_importance: MlTrainFeatureImportance[]
	model: MlTrainModelInfo
	elapsed_ms: number
}

export interface MlTrainRunProgress {
	phase?: string
	label?: string
	done?: number
	total?: number
}

// 列表投影 (compact): 成功带 panel/cv/holdout; 详情 (full) 带 result。
// status 与挖掘/进化同一套取值, 复用 EvolutionRunStatus。
export interface MlTrainRun {
	run_id: string
	status: EvolutionRunStatus
	request: Record<string, unknown>
	created_at: string | null
	updated_at: string | null
	started_at: string | null
	finished_at: string | null
	error: string | null
	progress?: MlTrainRunProgress | null
	panel?: MlTrainPanelInfo | null
	cv?: { n_folds: number; ic_mean: number | null } | null
	holdout?: MlTrainHoldoutStats | null
	/** 列表投影只有摘要; trials 明细在 full 详情 result.tuning */
	tuning?: { trials_total: number; best_cv_ic_mean: number | null; timed_out: boolean } | null
	elapsed_ms?: number | null
	result?: MlTrainResult | null
}

// ===== ML predict (P2: 单日期截面评分) =====
export interface MlPredictStartPayload {
	train_run_id: string
	date?: string
	top_n?: number
	force?: boolean
}

export interface MlPredictPanelInfo {
	date: string
	n_symbols: number
	n_scored: number
	coverage: number | null
}

export interface MlPredictTrainInfo {
	train_run_id: string
	train_end: string
	horizon: number
	asset_type: string
	model_sha256: string
}

export interface MlPredictItem {
	rank: number
	symbol: string
	score: number | null
}

export interface MlPredictResult {
	status: string
	algorithm_version: string
	run_id: string
	request: { train_run_id: string; date: string; top_n: number }
	train: MlPredictTrainInfo
	panel: MlPredictPanelInfo
	items: MlPredictItem[]
	elapsed_ms: number
}

// 列表投影 (compact): 成功带 panel/train; 详情 (full) 带 result (含 items)。
export interface MlPredictRun {
	run_id: string
	status: EvolutionRunStatus
	request: Record<string, unknown>
	created_at: string | null
	updated_at: string | null
	started_at: string | null
	finished_at: string | null
	error: string | null
	progress?: MlTrainRunProgress | null
	panel?: MlPredictPanelInfo | null
	train?: MlPredictTrainInfo | null
	elapsed_ms?: number | null
	result?: MlPredictResult | null
}

// ===== ML monitor (P3: 每日 IC 回填 + 漂移状态机) =====
export interface MlMonitorThresholds {
	rolling_window: number
	min_ic_days: number
	neg_streak_watch: number
	neg_streak_retire: number
	watch_ic: number
	retire_ic: number
	recover_ic: number
}

export interface MlMonitorTransition {
	factor_id: string
	from: string
	to: string
	reason: string | null
}

export interface MlMonitorSummaryInfo {
	n_models: number
	n_errors: number
	transitions: MlMonitorTransition[]
}

export interface MlMonitorIcPoint {
	date: string
	ic: number
	n: number
}

export interface MlMonitorStats {
	n_days: number
	rolling_mean: number | null
	neg_streak: number
	ic_latest: number | null
}

// 失败 item 仅含 factor_id/label/status/suggested_status/reason/error, 其余字段可选
export interface MlMonitorItem {
	factor_id: string
	label: string
	status: string
	suggested_status: string
	reason: string | null
	error?: string | null
	model_sha256?: string
	horizon?: number
	train_end?: string
	ic_latest?: number | null
	rolling_mean?: number | null
	neg_streak?: number
	n_new?: number
	series?: MlMonitorIcPoint[]
}

export interface MlMonitorResult {
	status: string
	algorithm_version: string
	run_id: string
	items: MlMonitorItem[]
	thresholds: MlMonitorThresholds
	elapsed_ms: number
}

// 列表投影 (compact): 成功带 thresholds/monitor; 详情 (full) 带 result (含 items)。
export interface MlMonitorRun {
	run_id: string
	status: EvolutionRunStatus
	request: Record<string, unknown>
	created_at: string | null
	updated_at: string | null
	started_at: string | null
	finished_at: string | null
	error: string | null
	progress?: MlTrainRunProgress | null
	thresholds?: MlMonitorThresholds | null
	monitor?: MlMonitorSummaryInfo | null
	elapsed_ms?: number | null
	result?: MlMonitorResult | null
}

export interface MlFactorAttributionItem {
	feature: string
	mean_abs_shap: number | null
	mean_shap: number | null
}

// ml 因子监控画像: 状态 + IC 序列 + 阈值决策 + 训练溯源 + SHAP 归因
export interface MlFactorProfile {
	factor_id: string
	label: string
	status: string
	reference: {
		feature_names: string[]
		horizon: number | null
		train_end: string | null
		asset_type: string | null
		model_sha256: string
	}
	train: {
		train_run_id: string
		cv: MlTrainCvInfo | null
		holdout: MlTrainHoldoutStats | null
		num_trees: number | null
	} | null
	monitor: {
		thresholds: MlMonitorThresholds
		series: MlMonitorIcPoint[]
		updated_at?: string | null
		model_sha256_match?: boolean
		stats: MlMonitorStats | null
		suggested_status?: string
		reason?: string | null
	}
	attributions: {
		run_id: string
		date: string | null
		items: MlFactorAttributionItem[]
	} | null
}

export type ResearchCandidateKind = 'factor' | 'strategy'
export type ResearchCandidateStatus = 'pending' | 'validated' | 'rejected'

export interface ResearchCandidate {
	id: string
	kind: ResearchCandidateKind
	name: string
	source_id: string
	config: Record<string, unknown>
	metrics: Record<string, number | string | boolean | null>
	data_as_of: string | null
	status: ResearchCandidateStatus
	created_at: string
	updated_at: string
}

export interface ResearchCandidateCreate {
	kind: ResearchCandidateKind
	name: string
	source_id: string
	config: Record<string, unknown>
	metrics: Record<string, number | string | boolean | null>
	data_as_of?: string | null
	status?: ResearchCandidateStatus
}

// ===== Strategy Backtest =====
export interface StrategyBacktestTrade {
	symbol: string
	sell_lag_sessions?: 0 | 1
	name?: string
	entry_date: string
	entry_fill_time?: string
	entry_signal_time?: string
	entry_order_time?: string
	exit_signal_time?: string
	exit_fill_time?: string
	entry_fills?: StrategyBacktestTrade['exit_fills']
	entry_limit_price?: number | null
	exit_limit_price?: number | null
	exit_shares?: number
	dividend_amount?: number
	quantity_ratio?: number
	exit_fills?: {
		reference_price?: number
		slippage?: number
		limit_price?: number | null
		fee?: number
		queue_ahead?: number | null
		depth_at?: string | null
		date: string
		time: string
		signal_date?: string
		signal_time?: string
		price: number
		shares: number
		value: number
	}[]
	exit_date: string
	entry_price: number
	exit_price: number
	pnl_pct: number
	duration: number
	exit_reason: string
	shares?: number
	lots?: number
	position_pct?: number
	entry_value?: number
	exit_value?: number
	pnl_amount?: number
	entry_score?: number | null
	entry_signal_date?: string | null
	exit_signal_date?: string | null
	blocked_exit_days?: number
	entry_signal_id?: string | null
	exit_signal_id?: string | null
}

export interface BacktestEvidenceCheck {
	kind: string
	cutoff: string
	status: 'completed' | 'error'
	differences: number
	compared_values: number
	error?: string
	examples: {
		date: string; symbol: string; field: string; cutoff: string
		baseline: number | string | boolean | null
		recomputed: number | string | boolean | null
	}[]
}

export interface BacktestEvidence {
	schema_version: number
	run_id: string
	created_at: string
	runtime: { application: string; python: string; polars: string; numpy: string; code_sha256: string }
	config: Record<string, unknown>
	config_sha256: string
	strategy: { id: string; backend: string; sha256: string; changed_during_run: boolean }
	data: {
		sha256: string
		origin: string
		asset_type: string
		daily_price_basis: string
		return_price_basis?: 'adjusted_price_curve' | 'raw_price_curve'
		corporate_action_accounting?: 'adjustment_only'
		datasets: Record<string, {
			sha256: string; fields: Record<string, string>; rows: number; symbols: number | null
			start: string | null; end: string | null
		}>
	}
	reproducibility_sha256: string
	lookahead: {
		status: 'passed' | 'failed' | 'partial' | 'error' | 'insufficient' | 'cancelled' | 'skipped'
		sampled: boolean
		differences: number
		checks: BacktestEvidenceCheck[]
		reports: { scope: string; status: string; checks: BacktestEvidenceCheck[]; differences: number }[]
	}
	persistence: { status: 'saved' | 'error'; error?: string }
	execution_timing?: {
		status: 'passed' | 'failed' | 'insufficient'
		compared_values: number
		differences: number
		examples: { symbol: string; side: string; signal_date: string; fill_date: string }[]
	}
	limitations: string[]
	result_summary?: Record<string, number | string | null>
	performance?: {
		phase_ms: Record<string, number>
		lookahead_check_ms: number
		lookahead_in_signals_score: boolean
	}
}

export type BacktestPriceBasis = 'qfq' | 'hfq' | 'dynamic'

export interface EtfOpenPosition extends Pick<StrategyBacktestTrade, 'symbol' | 'entry_fills' | 'exit_fills' | 'dividend_amount' | 'quantity_ratio'> {
	remaining_shares: number
	mark: number
	last_sell_limit: number | null
	queue_remaining: number | null
}

export interface EtfCosts {
	gross_pnl: number
	gross_return: number
	net_pnl: number
	commission: number
	slippage: number
	effective_slippage_bps: number
	reference_notional: number
	overnight_pnl: number | null
	intraday_pnl: number | null
	overnight_missing: number
}

export interface ExecutionCosts extends EtfCosts, SlippageOptions {
	stamp_tax: number
	slippage_bps: number
	scope: 'portfolio' | 'candidates'
	unattributed_positions: number
	unattributed_pnl: number
}

export interface StrategyBacktestResult {
	run_id: string
	config: Record<string, any>
	stats: Record<string, any> & {
		etf_open_positions?: EtfOpenPosition[]
		etf_costs?: EtfCosts
		execution_costs?: ExecutionCosts
		etf_orders?: EtfOrders
		benchmark_symbol?: string
		benchmark_return?: number | null
		excess_return?: number | null
		/** 上证指数日收益回归截距 × 252，无风险利率为 0。 */
		alpha?: number | null
	}
	equity_curve: { date: string; value: number; cash?: number; receivable?: number; positions?: number; exposure?: number }[]
	drawdown_curve: { date: string; value: number }[]
	benchmark_curve?: { date: string; value: number; close?: number; name?: string; symbol?: string }[]
	trades: StrategyBacktestTrade[]
	/** v1 因子归因: 入场信号日因子值快照 × 成交盈亏 (胜/败单均值对比); 无评分因子或分钟路径时为 null */
	factor_attribution?: {
		factors: { factor: string; win_mean: number | null; lose_mean: number | null; win_n: number; lose_n: number }[]
		n_win: number
		n_lose: number
	} | null
	per_symbol_stats: {
		symbol: string
		n_trades: number
		total_return: number
		win_rate: number
		best: number
		worst: number
	}[]
	strategy_info: {
		id: string
		name: string
		position_policy_label?: string
		position_policy_param_labels?: Record<string, string>
		description: string
		entry_signals: string[]
		exit_signals: string[]
		stop_loss: number | null
		take_profit: number | null
		hold_limit_up?: boolean
		take_profit_mode?: 'intraday' | 'close'
		trailing_stop: number | null
		trailing_take_profit_activate: number | null
		trailing_take_profit_drawdown: number | null
		score_min: number | null
		score_max: number | null
		max_hold_days: number | null
		source: string
		execution_backend?: string
		// 叠加策略回测: 子策略构成与权重归因
		composite_children?: { id: string; weight: number }[]
	}
	elapsed_ms: number
	error: string | null
	/** P0-6 回测检查员: 放行但值得提醒的计划问题 (区间太短/数据不覆盖起点等); 无警告时缺省 */
	preflight_warnings?: string[]
	evidence?: BacktestEvidence | null
}

// ===== Settings =====

/** 端点发现清单 —— 对应 tickflow.org/endpoints.json */
export interface EndpointItem {
	id: string
	url: string
	label: string
	region?: string
	description?: string
	premium?: boolean
}

export interface EndpointManifest {
	version?: number
	description?: string
	healthPath?: string
	/** 每端点测试轮数,用于 /health 多轮探测取中位数 */
	testRounds?: number
	endpoints: EndpointItem[]
	/** 数据来源:remote=远程拉取 / fallback=内置回退列表 */
	source?: 'remote' | 'fallback'
}

/** 赞助商模型条目 — /v1/models 的 pricing/context_length 精简视图 */
export interface SponsorModelItem {
	id: string
	context_length?: number | null
	discount_rate?: number
	input_price?: number | null
	output_price?: number | null
	/** 忙时折扣率 (timePricing 的 BUSY 档); 无忙闲时定价的模型为 null */
	busy_discount_rate?: number | null
	/** 闲时折扣率 (timePricing 的 OFF_PEAK 档) */
	offpeak_discount_rate?: number | null
	/** 闲时时段说明, 上游原文 (如 "00:00-09:00、12:00-14:00、18:00-00:00") */
	offpeak_label?: string | null
	/** 上游判定的当前时段: BUSY / OFF_PEAK */
	current_band?: string | null
	/** 当前时段对应的折扣率 */
	current_discount_rate?: number | null
}

/** 模型档案精简项 (GET /api/settings 概览下发, 不含密钥, 侧边栏切换用) */
export interface AiProfileSlim {
	id: string
	name: string
	provider: string
	model: string
}

/** 模型档案全量项 (GET /api/settings/ai/profiles 下发, 含 api_key 供设置页回显) */
export interface AiProfile extends AiProfileSlim {
	protocol?: string
	base_url?: string
	api_key?: string
	user_agent?: string
	max_output_tokens?: number
	context_window?: number
	web_search?: boolean
	reasoning_effort?: string
	codex_command?: string
	codex_model?: string
	codex_reasoning_effort?: string
	/** P1-15 第三批: 最近一次连通性测试的实测记录 (未测过则无这些字段) */
	last_verified_at?: string
	last_verified_ok?: boolean
	last_verified_model?: string
	last_verified_via?: string
	last_verified_error?: string
}

/** P1-15 第三批: AI 鉴权失败记录 (GET /api/settings/ai/key-health 下发, 新→旧) */
export interface AiKeyHealthEvent {
	ts: string
	status: string
	detail: string
	model: string
	provider: string
	profile_id: string
}

/** P1-15: 模型能力表登记项 (GET /api/settings/ai/model-capabilities 下发; registered=false 表示未登记) */
export interface AiModelCapabilities {
	model: string
	registered: boolean
	supports_web_search: boolean
	supports_temperature: boolean
	default_thinking: boolean
	thinking_shares_max_tokens: boolean
	known_issues: string[]
}

/** 档案保存/激活后的生效配置响应 (与 saveAiSettings 响应同构) */
export interface AiEffectiveState {
	ok: boolean
	ai_provider?: string
	ai_protocol?: string
	ai_model?: string
	ai_openai_model?: string
	ai_reasoning_effort?: string
	ai_codex_model?: string
	ai_codex_command?: string
	ai_codex_reasoning_effort?: string
	ai_configured?: boolean
	ai_max_output_tokens?: number
	ai_context_window?: number
	ai_round_checkpoint?: number
	ai_web_search?: boolean
	ai_profiles?: AiProfileSlim[]
	ai_active_profile?: string
}

export interface SettingsState {
	mode: 'none' | 'free' | 'api_key'
	tickflow_api_key_masked: string
	has_tickflow_key: boolean
	tier_label: string
	current_endpoint: string
	probe_log: string[]
	missing_caps: string[]
	extras_caps: string[]
	// 首次使用引导
	onboarding_completed: boolean
	// 配置文件位置 (secrets.json: AI 与数据源 Key 统一存放)
	secrets_path?: string
	// AI 配置
	ai_provider: string
	ai_protocol?: string
	ai_base_url: string
	ai_api_key_masked: string
	has_ai_key: boolean
	ai_configured?: boolean
	ai_model: string
	ai_openai_model?: string
	ai_reasoning_effort?: string
	ai_codex_model?: string
	ai_codex_command?: string
	ai_codex_reasoning_effort?: string
	ai_user_agent: string
	ai_max_output_tokens?: number
	ai_context_window?: number
	ai_round_checkpoint?: number
	ai_web_search?: boolean
	/** 模型档案库 (精简项) + 当前激活档案 id */
	ai_profiles?: AiProfileSlim[]
	ai_active_profile?: string
}

/** 保存 TickFlow Key 的响应(先探后存) */
export interface SaveTickflowKeyResult {
	ok: boolean
	/** ok=false 且 key 无效时的原因标识,前端据此提示「Key 无效」 */
	reason?: 'invalid'
	error?: string
	mode?: 'none' | 'free' | 'api_key'
	tier_label?: string
	current_endpoint?: string
	tickflow_api_key_masked?: string
	capabilities_count?: number
}

export interface DataSourceItem {
	name: string
	display_name: string
	datasets: string[]
	path?: string | null
}

/** 内置可选插件数据源 (plugins/ 目录, 需手动装依赖) */
export interface SourcePackagePreview {
	manifest: {
		name: string;
		display_name?: string;
		version: string;
		author?: string;
		description?: string;
		datasets: string[]
	}
	digest: string
	errors: string[]
	installed_version: string | null
	pending_version?: string | null
	revision?: string
}

export interface ExtensionPackagePreview {
	manifest: {
		id: string;
		display_name?: string;
		version: string;
		author?: string;
		description?: string;
		backend: string;
		frontend?: string
	}
	digest: string
	revision: string
	errors: string[]
	files: string[]
	installed_version: string | null
	pending_version?: string | null
}

export interface EngineReleasePreview {
	manifest: {
		id: string; version: string; issuer: string; kind: 'backtest-extension' | 'data-provider'
		license_kind: 'commercial' | 'community'
		provides: { id: string; kind: string; api_version: number; feature_id?: string | null }[]
		requires: { target_tags: string[]; engine_version: string }
	}
	kid: string;
	digest: string;
	revision: string;
	errors: string[];
	state: 'inspected' | 'staged'
}

export interface EngineReleaseCandidate {
	id: string;
	version: string;
	digest: string;
	kid: string;
	state: 'staged' | 'active' | 'previous'
	generation?: number;
	rollback_digest?: string | null
	provider_ids?: string[]
	license_kind?: 'commercial' | 'community'
}

export interface ProUninstallRequest {
	generation: number;
	digests: string[]
}

export interface EngineIdentity {
	public_key: string;
	sha256: string;
	storage: 'system_vault' | 'private_file'
}

export interface EngineLease {
	extension_id: string;
	revision: number
	summary: {
		license_policy: 'subscription' | 'perpetual_version'; lease_expires_at: string; updates_until: string;
		usage_until: string | null; generation: number; revocation_epoch: number
	}
}

export interface ManagedExtensionPackage {
	id: string
	name: string
	version?: string | null
	pending_version?: string | null
	previous_version?: string | null
	runtime_version?: string | null
	enabled: boolean
	frontend?: boolean
	status: string
	error: string
	pending_remove?: boolean
	failed_version?: string | null
	revision?: string
}

export type ImportCenterPreview =
	| { kind: 'chart_indicators'; preview: IndicatorImportPreview }
	| { kind: 'resources'; preview: ResourceTransferPreview }
	| { kind: 'backup'; preview: ConfigBackupInspect }
	| { kind: 'source'; preview: SourcePackagePreview }
	| { kind: 'extension'; preview: ExtensionPackagePreview }
	| { kind: 'engine'; preview: EngineReleasePreview }
	| {
		kind: 'page';
		preview: { filename: string; size: number; digest: string; source: boolean; suggested_id: string }
	}

export interface PluginDataSourceItem {
	can_test?: boolean
	origin?: 'builtin' | 'external'
	version?: string
	enabled?: boolean
	pending_version?: string | null
	previous_version?: string | null
	pending_remove?: boolean
	update_error?: string | null
	name: string
	display_name: string
	datasets: string[]
	runtime: string          // node | python | none
	available: boolean       // 依赖是否已安装
	status: string           // 可用性原因 (供 UI 显示)
	description: string
	install_hint: string     // 未装依赖时显示的安装命令
	homepage?: string        // 插件官网/申请地址 (manifest 可选声明)
	homepage_label?: string  // 官网入口文案，缺省使用「显示名 官网」
	api_key_env?: string     // 声明后设置页提供 Key 输入框 (先探后存)
	api_key_masked?: string  // 当前生效 Key 的脱敏串 (secrets.json 优先, .env 兜底; 与 TickFlow Key 同一展示契约)
	billing?: string         // 计费标识 (可选): "points" → 能力芯片/适配行标注「积分」
	billing_note?: string    // 计费提示 (可选): 积分消耗与频率/范围的关系, 按警示样式展示
	usage_notes?: string[]   // 使用要点 (可选): 各能力规模/节奏, 详情卡以列表展示
	key_manage_url?: string  // Key/账务管理页 (可选): 插件详情展示入口链接
	key_manage_label?: string // 账户入口文案，缺省使用「管理 Key / 查看账户用量」
	register_url?: string    // 插件详情中的「注册」链接
}

/** 数据源路由偏好字段 (每个能力一个, 与后端能力注册表一一对应) */
export type ProviderField =
	| 'daily_data_provider'
	| 'instruments_data_provider'
	| 'adj_factor_provider'
	| 'minute_data_provider'
	| 'full_minute_data_provider'
	| 'depth5_data_provider'
	| 'realtime_data_provider'
	| 'financial_data_provider'

/** 能力路由矩阵中的一个候选源 (candidates 只含当前确实可提供该能力的源) */
export interface CapabilityCandidate {
	name: string
	display: string
	kind: 'builtin' | 'plugin' | 'custom'
	available: boolean
	status: string
	note?: string | null
}

/** 一个能力 (标准化数据集) 的路由视图 */
export interface CapabilityRoute {
	id: string
	label: string
	desc: string
	field: ProviderField | null                    // null = 不可路由能力 (仅 TickFlow 提供 / 直连市场)
	default: string
	tf_tier: string                                  // TickFlow 所需最低订阅档位
	tf_available: boolean                            // 当前 TickFlow 档位是否提供该能力
	usable: boolean                                  // 生效源当前能否真正提供 (各页能力门控的统一判定)
	// 🔴 直连市场 (routed=false, 如 HK) 没有偏好可路由, 以下四项为 null:
	// 前端不得把它们当字符串直接 .toLowerCase() / 渲染路由下拉。
	current: string | null                           // 原始偏好值
	current_display: string | null
	effective: string | null                         // 当前生效源 (路由市场: current 即生效; 直连市场: 声明的源)
	effective_display: string | null
	candidates: CapabilityCandidate[]                // 当前可用候选 (按当前 TickFlow 档位过滤; 直连市场恒空)
	pending: CapabilityCandidate[]                   // 声明了该能力但未就绪的源 (置灰提示)
	// P1-12 layer1: 静态互补 — TickFlow 缺能力且选定源未声明时, 免费内置源自动补授
	complement?: string | null                       // 互补源名 (null = 无)
	complement_display?: string | null               // 互补源展示名
	// ===== market 维 (方案 §6): 后端 CAPABILITY_REGISTRY[*].markets 逐项声明 =====
	market: Market                                   // 本行所属市场
	routed: boolean                                  // false = 直连固定源, 无偏好路由 (HK)
	market_supported: boolean                        // 该市场是否支持此能力
	market_source: string | null                     // 直连市场声明的源名 (不支持时 null)
	market_reason: string | null                     // 🔴 不支持时**必有**原因; 前端据此隐藏入口并说明
	market_note: string | null                       // 支持时的口径备注 (如港股复权是加性偏移)
}

/** P1-12 layer2: 实时行情热备状态 (熔断→粘滞切备源→冷却半开探测→切回) */
export interface RealtimeFailoverStatus {
	state: 'closed' | 'open' | 'half_open'           // closed=主源健康 / open=备源顶替中 / half_open=探测主源中
	primary: string | null                           // 主源名
	backup: string | null                            // 备源名 (null = 无热备)
	active: string | null                            // 当前实际生效源
	failures: number                                 // 主源连续失败计数
	threshold: number                                // 熔断阈值
	cooldown_seconds: number                         // 熔断冷却时长
	cooldown_remaining: number                       // 冷却剩余秒数
}

export interface CapabilityMatrix {
	tickflow_tier?: string                           // TickFlow 当前档位基础名 (none/free/...)
	/** 本矩阵所属市场 (后端缺省 CN)。🔴 与 QK.capabilityMatrix(market) 必须一致, 否则缓存串市场。 */
	market: Market
	/** false = 直连固定源市场 (HK): 无偏好路由, 行内 field/candidates 恒空。 */
	routed: boolean
	capabilities: CapabilityRoute[]
	// P1-12 layer2: 实时热备状态 + 备源偏好 (auto/off/具体源名)
	realtime_failover?: RealtimeFailoverStatus
	realtime_backup_provider?: string
}

export interface DataSourceLoadError {
	name?: string
	path: string
	errors: string[]
}

export interface DataSourcesResponse {
	builtin: DataSourceItem[]
	plugins: PluginDataSourceItem[]
	custom: DataSourceItem[]
	errors: DataSourceLoadError[]
	config_dir: string
}

export interface DataSourceTestResult {
	error?: string
	provider: string
	dataset: string
	rows: number
	columns: string[]
	preview: Record<string, unknown>[]
}

/** 插件 Key 保存结果 (先探后存: 无效 Key 返回 ok=false 且不落盘) */
export interface PluginKeyResult {
	ok: boolean
	reason?: string
	error?: string
	probe_message?: string | null
	api_key_masked?: string
	plugin_available?: boolean
	plugin?: PluginDataSourceItem | null
}

export interface DatasetConfig {
	url: string
	method: string
	batch?: number | null
	rpm?: number | null
	response_path: string
	research_profile?: 'cn.equity.regular.raw.lot100.v1' | 'cn.equity.ex-factor.events.v1'
	| 'cn.equity.regular.1m.raw.lot100.start.v1' | 'cn.equity.regular.1m.raw.lot100.end.v1' | null
	field_map: Record<string, string>
	transforms?: Record<string, string>
	symbols_param?: string
	start_param?: string
	end_param?: string
	asset_type_param?: string | null
	freq_param?: string | null
	timeout?: number | null
}

export interface AuthConfig {
	type: string
	token_env?: string | null
	header?: string
	param?: string
}

export interface CustomSourceConfig {
	name: string
	display_name: string
	auth: AuthConfig
	datasets: Record<string, DatasetConfig>
	/** 配置内容哈希 (GET 回填时下发); 保存时带回, 后端不匹配返回 409 防过期页面覆盖 */
	rev?: string
}

export interface WecomBotStatus {
	enabled: boolean
	running: boolean
	connected: boolean
	bot_id_configured: boolean
	secret_configured: boolean
	last_error: string
}

export interface DingtalkBotStatus {
	enabled: boolean
	running: boolean
	connected: boolean
	bot_id_configured: boolean
	secret_configured: boolean
	last_error: string
}

/** API Token 记录 (管理视图, 不含哈希) */
export interface ApiTokenRecord {
	id: string
	name: string
	scopes: string[]
	local_mcp?: boolean
	created_at: string
	last_used_at?: string | null
	revoked: boolean
}

/** 声效语音包 (用户上传的自定义提示音) */
export interface SoundPack {
	name: string
	size: number
	ext: string
}

/** 配置备份 — 预览 (inspect) 与导入结果 (apply), 对应后端 config_backup */
export interface ConfigBackupCategoryCount {
	key: string
	label: string
	count: number
	conflicts: number
}

export interface ConfigBackupInspect {
	created_at: string
	app_version: string
	has_secrets: boolean
	categories: ConfigBackupCategoryCount[]
	total_files: number
	conflict_files: number
	out_of_scope_files: number
}

export interface ConfigBackupApplyCategory {
	key: string
	label: string
	imported: number
	skipped_conflict: number
	failed: { file: string; error: string }[]
	/** 导入即冒烟 (仅 custom_signals/custom_factors): 逐条校验+编译+依赖检查结果 */
	smoke?: (DefinitionSmokeResult & { file: string })[]
}

/** 统一定义目录项 (GET /api/definitions) — 信号+因子统一视图 */
export interface DefinitionsCatalogItem {
	kind: 'signal' | 'factor'
	id: string
	label: string
	enabled?: boolean
	/** 已归档 (可逆): 选择器默认隐藏, 正被引用的仍显示 */
	archived?: boolean
	timeframe?: string
	lang: string
	status?: string
	group?: string
	dependencies?: string[]
	warmup_bars?: number | null
	/** 目录不因单个坏定义失败 — 坏条目携带错误原因 (隔离要求) */
	error?: string
}

export type ResourceKind = 'strategy' | 'signal' | 'factor'

export interface ResourceRef {
	kind: ResourceKind;
	id: string
}

export interface TransferResource extends ResourceRef {
	label: string;
	description?: string;
	source?: string;
	draft?: boolean
}

export interface ResourceTransferEntry {
	key: string
	kind: ResourceKind | 'settings' | 'code'
	id: string
	label: string
	path: string
	dependencies: string[]
	local_dependencies: string[]
	issues: string[]
	action: 'create' | 'reuse' | 'conflict'
	draft?: boolean
	comparison?: { local: string; incoming: string; truncated: boolean } | null
	referenced_by?: string[]
}

export interface ResourceTransferPreview {
	roots: string[]
	entries: ResourceTransferEntry[]
	counts: Record<string, number>
	revision: string
}

export interface ResourceTransferResult {
	imported: number
	reused: number
	counts: Record<ResourceKind, number>
	resources: string[]
	changed: string[]
	drafts?: string[]
}

/** 导入冒烟结果 (POST /api/definitions/smoke) */
export interface DefinitionSmokeResult {
	ok: boolean
	issues: { code: string; message: string }[]
	dependencies: string[]
	warmup_bars: number | null
}

export interface ConfigBackupApplyResult {
	categories: ConfigBackupApplyCategory[]
	preferences_merged: boolean
	secrets_merged: boolean
	skipped_unselected: number
	out_of_scope_files: number
	reload_hints: Record<string, boolean>
}

export interface StockPreviewPeriodsPref {
  default_period: string
  pinned: string[]
  menu: string[]
  custom: { id: string; unit: 'day' | 'minute'; multiplier: number; label: string }[]
  side_intraday: 'daily_only' | 'always' | 'off'
  side_panel?: string
  side_indicator_mode?: 'compact' | 'custom'
  side_auto_pairs?: Record<string, string>
}

export type StockPreviewSidePrefs = Pick<StockPreviewPeriodsPref, 'side_panel' | 'side_indicator_mode' | 'side_auto_pairs'>

export interface Preferences {
	/** 个股详情日 K 首屏显示根数 */
	stock_preview_daily_bars?: number
	/** 个股详情预加载相邻股票，默认开启 */
	stock_preview_prefetch?: boolean
	/** 个股详情周期与布局配置 */
	stock_preview_periods?: StockPreviewPeriodsPref
	stock_info_bar_layout?: StockInfoBarLayout | null
	realtime_quotes_enabled: boolean
	watchlist_groups_in_nav: boolean
	minute_sync_enabled: boolean
	minute_sync_days: number
	minute_sync_segment_days: number
	minute_refresh_enabled: boolean
	minute_refresh_interval: number
	daily_data_provider?: string
	/** 标的维表生效源; 默认 tickflow, 自定义源声明 instruments 数据集后可独立路由 */
	instruments_data_provider?: string
	adj_factor_provider?: string
	minute_data_provider?: string
	/** 全量分钟 (盘中全市场分钟落盘) 生效源; 默认 tickflow (需 Expert 档) */
	full_minute_data_provider?: string
	/** 分钟源 1 分钟历史深度(交易日); null/缺省 = 深历史 (如 tickflow)。分时档位据此收窄 */
	minute_history_days?: number | null
	depth5_data_provider?: string
	realtime_data_provider?: string
	financial_data_provider?: string
	data_source_job_timeout_s: number
	data_source_long_job_timeout_s: number
	minute_batch_compress: boolean
	daily_batch_compress: boolean
	realtime_pull_stock?: boolean
	realtime_pull_etf?: boolean
	pipeline_pull_a_share: boolean
	pipeline_pull_etf: boolean
	pipeline_pull_index: boolean
	pipeline_regime_enabled: boolean
	regime_batch_days: number
	regime_warmup_days: number
	pipeline_index_symbols: string
	pipeline_schedule: { hour: number; minute: number }
	instruments_schedule: { hour: number; minute: number }
	enriched_batch_size: number
	index_daily_batch_size: number
	/** daily-batch 单请求标的数上限, 同时是前端分块大小 (系统设置 → 批量请求) */
	daily_batch_symbols: number
	/** minute-batch 单请求标的数上限, 同时是前端分块大小 */
	minute_batch_symbols: number
	/** 回测/优化 worker RSS 内存上限 (GiB), 0 = 不限制 (系统设置 → 性能与内存) */
	backtest_worker_rss_limit_gib: number
	limit_ladder_monitor_enabled: boolean
	depth_polling_interval: number
	depth_finalize_time: { hour: number; minute: number }
	review_schedule: { enabled: boolean; hour: number; minute: number }
	/** 港股定时同步 (工作日, 港股时区); 与 A 股盘后管道单向让路, 默认关闭 */
	hk_sync_schedule: { enabled: boolean; hour: number; minute: number; include_cny_counter: boolean }
	review_push_channels: string[]
	review_push_mode?: 'auto' | 'manual'
	/** 用户自定义复盘系统提示词；空串 = 使用内置默认模板 */
	market_recap_system_prompt?: string
	sse_refresh_pages: Record<string, boolean>
	strategy_monitor_enabled: boolean
	strategy_monitor_ids: string[]
	system_notify_enabled: boolean
	/** 模拟盘成交是否推送到 Webhook (默认 false); 开启只影响模拟盘, 不动策略告警与竞价推送 */
	paper_webhook_enabled?: boolean
	/** 模拟盘成交推送渠道 (多选, 支持多个飞书通道 ID) */
	paper_webhook_channels?: string[]
	/** 夜间免打扰 (P0-4): 窗口内暂停 webhook/邮件/系统通知; 应用内告警不受影响 */
	notify_quiet_enabled: boolean
	/** 免打扰窗口起点 HH:MM (含) */
	notify_quiet_start: string
	/** 免打扰窗口终点 HH:MM (不含); start > end 表示跨天 (如 22:00→08:00) */
	notify_quiet_end: string
	/** AI 输出数字忠实度闸门: 无出处数字标为「〖…〗」高亮提示 (默认关, 灰度) */
	ai_number_gate_enabled: boolean
	feishu_webhook_url?: string
	feishu_webhook_secret?: string
	/** 全部飞书 Webhook 通道列表 (首位 id='feishu' 为默认项, 额外项 id='feishu:<slug>') */
	feishu_webhooks?: FeishuWebhookItem[]
	wecom_webhook_url?: string
	custom_webhook_url?: string
	custom_webhook_secret_set?: boolean
	email_smtp_config?: EmailSmtpConfig
	email_smtp_password_set?: boolean
	wecom_bot_id?: string
	wecom_bot_secret?: string
	wecom_bot_enabled?: boolean
	dingtalk_webhook_url?: string
	dingtalk_webhook_secret?: string
	dingtalk_bot_id?: string
	dingtalk_bot_secret?: string
	dingtalk_bot_enabled?: boolean
	webhook_enabled_default?: boolean
	webhook_default_channels?: string[]
	nav_order: string[]
	nav_hidden: string[]
	nav_layout?: NavLayout | null
	ui_prefs?: Record<string, string | number | boolean>
	/** 看板自定义布局; null/缺省 = 未自定义(前端内置默认布局) */
	dashboard_layout: {
		v: number;
		items: Array<{ i: string; t: string; x: number; y: number; w: number; h: number; p?: Record<string, string> }>
	} | null
	screener_auto_run: boolean
	/** AI 助手动作工具是否免确认直接执行 (默认 false) */
	assistant_auto_approve_actions: boolean
	/** AI 助手打开时是否显示毛玻璃遮罩, 点击遮罩关闭 (默认 true) */
	assistant_mask_enabled: boolean
	/** 侧栏指数分时是否计算并显示等权黄线 (默认 true) */
	index_intraday_equal_weight_enabled?: boolean
	minute_intraday_refresh: boolean
	minute_intraday_refresh_interval: number
	monitor_ext_fields: { concept: MonitorExtFieldItem | null; industry: MonitorExtFieldItem | null }
}

export interface FeishuWebhookItem {
  id: string
  name: string
  url: string
  secret: string
}

export interface EmailSmtpConfig {
	host: string
	port: number
	security: 'ssl' | 'starttls' | 'none'
	username: string
	from_address: string
	to_addresses: string[]
}

/** 监控中心 ext 字段单项配置 (行业/概念标签的来源 + 显示裁剪) */
export interface MonitorExtFieldItem {
	/** "configId.fieldName" */
	field: string
	/** 显示前N个标签, 0=不限制 */
	maxTags?: number
	/** 隐藏的位置 (0-based), 如 [0] 表示隐藏第一个 */
	hiddenIndices?: number[]
}

export interface StrategyAlertEvent {
	source: 'strategy' | 'depth'
	type: string
	strategy_id?: string
	symbol?: string
	name?: string | null
	message: string
	price?: number | null
	change_pct?: number | null
	signals?: string[]

	/** ext 富化字段 (行业/概念等), 键为 "{configId}__{fieldName}" */
	[key: string]: unknown
}

// ===== 板块切换 (盘中轮动, 全量分钟聚合) =====
export interface SectorRotationPoint {
	time: string
	rotation: number
	leader: string
	leader_pct: number | null
	market_pct: number | null
	/** 该桶上穿 0 轴 (转强) 的板块数 */
	cross_up?: number
	/** 该桶下穿 0 轴 (转弱) 的板块数 */
	cross_down?: number
}

/** 0 轴穿越事件 (涨跌切换): dir=up 转强 / down 转弱 */
export interface SectorCrossEvent {
	time: string
	name: string
	dir: 'up' | 'down'
	pct: number | null
}

export interface SectorRotationSector {
	name: string
	pct_now: number | null
	pct_prev: number | null
	rank_now: number | null
	rank_prev: number | null
	rank_change: number | null
	flow: number | null
	score: number | null
	n_members: number
	n_members_with_bars: number
}

export interface SectorRotation {
	status: 'ok' | 'no_data' | 'empty'
	reason?: string
	date?: string
	kind?: 'concept' | 'industry'
	/**
	 * 仅在后端 fail-closed 时下发 (`reason: 'no_minute_source'`): 说明「这个市场
	 * 没有分钟K源」是市场能力问题, 不是今天还没落盘 —— 两者给用户的指引不同。
	 */
	market?: Market
	basis?: string
	flow_field?: string | null
	flow_available?: boolean
	bucket_minutes?: number
	member_count?: number
	/** 内置属性板块排除名单 (供前端编辑器预填/恢复默认) */
	default_exclude_sectors?: string[]
	/** 自动活跃榜成员数上限 */
	max_auto_members?: number
	as_of?: string
	timeline: SectorRotationPoint[]
	/** 0 轴穿越事件 (全市场板块, 最新在前, 封顶 120 条) */
	cross_events?: SectorCrossEvent[]
	sectors: SectorRotationSector[]
	/** 热度板块 × 分钟桶涨幅矩阵 (行序同 sectors, 供热力图按分钟轮动展示) */
	series?: {
		buckets: string[]
		/** 展示板块名 (活跃榜 TopN 或自定义监控清单, 涨幅走势线模式共用) */
		sectors: string[]
		/** matrix[行][列] = 该板块该桶涨幅; 无行情为 null */
		matrix: (number | null)[][]
	}
	/** 全部板块清单按活跃度降序 (近 30 分钟成分股成交额合计; 量额缺失为 null 排后; 永不剔除) */
	universe?: SectorRotationUniverseItem[]
}

export interface SectorRotationUniverseItem {
	name: string
	pct_now: number | null
	activity: number | null
	n_members: number
	n_members_with_bars: number
	/** 被自动活跃榜过滤 (排除名单/成员数超限); 仅影响自动选取, 仍可手动加入自定义 */
	excluded?: boolean
}

/** 页面插件元数据 — data/ext_pages/{id}/page.json, 后端源 app/services/ext_pages.py */
export interface RuntimePagePack {
	id: string
	enabled: boolean
	label: string
	path: string
	size: number
	sha256: string
	uploaded_at: number
	error: string
	managed_by?: string
	version?: string
}

// ===== 升级保护 (二次开发) =====
/** 报告文件分类: restorable=新版没动可恢复 / conflict=双方都改需手工合并 /
 *  match=内容已一致 / added_lost=用户新建文件新版没有 */
export type UpgradeGuardCategory = 'restorable' | 'conflict' | 'match' | 'added_lost'

export interface UpgradeGuardReportFile {
	relpath: string
	category: UpgradeGuardCategory
	current_exists: boolean
}

export interface UpgradeGuardReport {
	id: string
	from_version: string
	to_version: string
	created_at: string
	counts: Record<UpgradeGuardCategory, number>
	files: UpgradeGuardReportFile[]
	dir: string
}

export interface UpgradeGuardStatus {
	enabled: boolean
	reason?: string
	scanning?: boolean
	program_root?: string
	manifest_version?: string | null
	current_version?: string
	last_scan?: string
	modified?: string[]
	added?: string[]
	backup_dir?: string
	reports_dir?: string
	pending_report?: UpgradeGuardReport | null
}

// ===== 策略守护 (发布后持续复验) =====
export interface GuardianConfig {
	guardian_schedule_enabled: boolean
	guardian_watch_pct: number
	guardian_retire_pct: number
	guardian_k_max: number
	lab_mined_slot_limit: number
}

export interface GuardianRun {
	run_id: string
	status: string
	request: Record<string, any>
	created_at: string | null
	updated_at: string | null
	started_at: string | null
	finished_at: string | null
	error: string | null
	progress: { done?: number; total?: number; strategy_id?: string; verdict?: string } | null
}

export interface GuardianProfile {
	strategy_id: string
	name: string | null
	status: 'pending' | 'healthy' | 'watch' | 'retired'
	status_reason: string | null
	status_since: string | null
	baseline: {
		kind: 'mining_gate' | 'trailing_reference' | null
		data_as_of: string | null
		objective: string | null
		score: number | null
		n_trades: number | null
		max_drawdown: number | null
	}
	checks_count: number
	consecutive_watch: number
	alert: boolean
	last_check: {
		checked_at: string | null
		verdict: 'healthy' | 'watch' | 'retired' | null
		skipped: boolean
		reason: string | null
		error: string | null
		degradation_pct: number | null
		objective: string | null
		window_start: string | null
		window_end: string | null
		k: number | null
		reasons: string[]
	} | null
	updated_at: string | null
}

export interface GuardianCombinationSuggestion {
	a: string
	b: string
	corr: number
	common_days: number
}

export interface GuardianCombinations {
	schema_version?: number
	generated_at?: string
	window_start?: string
	window_end?: string
	pairs_evaluated?: number
	suggestions: GuardianCombinationSuggestion[]
}

export interface GuardianOverview {
	items: GuardianProfile[]
	config: GuardianConfig
	active_run: GuardianRun | null
	combinations: GuardianCombinations | null
}

export interface LabReport {
	generated_at: string
	mining: {
		last_run: {
			run_id: string
			status: string
			created_at: string | null
			finished_at: string | null
			algorithm_version?: string | null
			confidence?: string | null
			candidate_count?: number | null
			valid_fold_count?: number | null
			refinement?: Record<string, any> | null
			trials_used?: number | null
		} | null
	}
	guardian: {
		profiles: number
		by_status: Record<string, number>
		alerts: number
		last_run: { run_id: string; status: string; created_at: string | null; finished_at: string | null } | null
	}
	combinations: { generated_at?: string | null; suggestions: GuardianCombinationSuggestion[] }
	slots: {
		active_mined: number
		active_mined_ids: string[]
		limit: number
		full: boolean
	}
}

// ===== 个股资料 (P1-13: 第一批 解禁/质押/回购/股东户数 + 第二批 十大股东/基金持仓/新股申购/业绩快报, 免费源东财 datacenter) =====
export type StockProfileDataset =
	| 'unlock' | 'pledge' | 'repurchase' | 'holder_number'
	| 'top_holders' | 'fund_holding' | 'ipo_info' | 'perf_express'
	| 'money_flow' | 'tick_trade'

/** 限售解禁行: 股数/市值单位万股/万元, ratio 已是百分数 */
export interface ProfileUnlockRow {
	free_date: string | null
	free_shares_wan: number | null
	free_market_cap_wan: number | null
	free_shares_type: string | null
	ratio_of_total_pct: number | null
	holder_num: number | null
}

/** 股权质押行(中登周频): 余额万股/市值万元, ratio 已是百分数 */
export interface ProfilePledgeRow {
	trade_date: string | null
	pledge_ratio_pct: number | null
	pledge_shares_wan: number | null
	pledge_market_cap_wan: number | null
	pledge_deal_num: number | null
}

/** 股票回购行: 金额单位元/数量单位股, progress 已映射中文 */
export interface ProfileRepurchaseRow {
	notice_date: string | null
	progress: string | null
	amount: number | null
	num: number | null
	price_cap: number | null
	share_type: string | null
	end_date: string | null
	objective: string | null
}

/** 股东户数行(季频): 户均市值单位元, 比例已是百分数 */
export interface ProfileHolderNumberRow {
	end_date: string | null
	holder_num: number | null
	holder_num_change: number | null
	holder_num_ratio_pct: number | null
	avg_hold_num: number | null
	avg_market_cap: number | null
	interval_chrate_pct: number | null
	notice_date: string | null
}

/** 十大股东行(季频, P1-13 第二批): 持股数单位股/市值单位元, ratio 已是百分数; hold_change 混合类型(数字或"不变"文本) */
export interface ProfileTopHoldersRow {
	end_date: string | null
	rank: number | null
	holder_name: string | null
	hold_num: number | null
	hold_ratio_pct: number | null
	hold_change: number | string | null
	shares_type: string | null
	market_cap: number | null
}

/** 基金持仓行(季频, 分机构类型, P1-13 第二批): 持股单位股/市值单位元, ratio 已是百分数; hold_change 为增仓/减仓/新进/不变文本 */
export interface ProfileFundHoldingRow {
	report_date: string | null
	org_type: string | null
	org_num: number | null
	hold_shares: number | null
	hold_value: number | null
	free_ratio_pct: number | null
	hold_change: string | null
}

/** 新股申购行(P1-13 第二批): 发行价元/发行量万股/募资亿元/中签率已是百分数/申购上限股 */
export interface ProfileIpoInfoRow {
	apply_date: string | null
	apply_code: string | null
	name: string | null
	listing_date: string | null
	market: string | null
	issue_price: number | null
	issue_num_wan: number | null
	raise_funds_yi: number | null
	pe_after_issue: number | null
	industry_pe: number | null
	win_rate_pct: number | null
	apply_upper: number | null
	each_ballot_shares: string | null
	industry_name: string | null
}

/** 业绩快报行(P1-13 第二批): 营收/净利单位元, 同比与 ROE 已是百分数 */
export interface ProfilePerfExpressRow {
	report_date: string | null
	notice_date: string | null
	data_type: string | null
	eps: number | null
	revenue: number | null
	revenue_yoy_pct: number | null
	net_profit: number | null
	net_profit_yoy_pct: number | null
	bvps: number | null
	roe_pct: number | null
}

/** P1-13 第三批: 资金流向日频行(新浪源): 金额单位元, 比例字段已是百分数 */
export interface ProfileMoneyFlowRow {
	date: string | null
	close: number | null
	chg_pct: number | null
	net_inflow: number | null
	net_ratio_pct: number | null
	main_net: number | null
	main_ratio_pct: number | null
	industry_chg_pct: number | null
	industry_net: number | null
}

/** P1-13 第三批: 逐笔成交行(腾讯源): change 是与上一笔的价差(元), 量单位手/额单位元 */
export interface ProfileTickTradeRow {
	time: string | null
	price: number | null
	change: number | null
	volume_lots: number | null
	amount: number | null
	side: string | null
}

export type StockProfileRow =
	| ProfileUnlockRow | ProfilePledgeRow | ProfileRepurchaseRow | ProfileHolderNumberRow
	| ProfileTopHoldersRow | ProfileFundHoldingRow | ProfileIpoInfoRow | ProfilePerfExpressRow
	| ProfileMoneyFlowRow | ProfileTickTradeRow

export interface StockProfileResponse<T = StockProfileRow> {
	/**
	 * 🔴 `market_unsupported` 与 `source_unavailable` **刻意分开**:
	 * 后者是「源暂时挂了, 重试可能好」→ 渲染成可重试的警告;
	 * 前者是「该市场结构性无源」(港股) → 重试永远不会成功, 渲染成中性常驻说明。
	 * 混用会让用户对着一个不可能成功的刷新按钮反复点。
	 */
	state: 'ok' | 'source_unavailable' | 'market_unsupported'
	source: string
	dataset: StockProfileDataset
	symbol: string
	fetched_at?: number
	/** true = 数据源暂不可用, 展示的是过期缓存 */
	stale?: boolean
	warning?: string
	message?: string
	count: number
	rows: T[]
}

// ===== API surface =====
function listQuoteParams(extColumns?: string, includeEvents = false, asOf?: string, strategyIds?: string): string {
	const params = new URLSearchParams()
	if (extColumns) params.set('ext_columns', extColumns)
	if (includeEvents) params.set('include_events', 'true')
	if (asOf) params.set('as_of', asOf)
	if (strategyIds !== undefined) params.set('strategy_ids', strategyIds)
	return params.size ? `?${params}` : ''
}

export const api = {
	health: () => request<{ status: string; version: string; mode: string }>('/health'),

	/** 侧栏日期/时间 + 交易日状态 (is_trading_day: true/false/null) */
	marketTradingStatus: () =>
		request<{
			today: string
			is_trading_day: boolean | null
			next_trading_day: string | null
		}>('/api/market/trading-status'),

	engineJobSchema: () => request<Record<string, unknown>>('/api/engine-jobs/schema'),
	engineInputs: () => request<EngineInputCatalog>('/api/engine-jobs/inputs', { quiet: true }),
	enginePriceViews: () => request<EnginePriceChoice[]>('/api/engine-jobs/price-views', { quiet: true }),
	saveEnginePriceVariant: (body: EnginePriceVariant) =>
		request<{
			input: EngineInputCatalog['runs'][number];
			snapshot: string
		}>('/api/engine-jobs/inputs/price-variants', {
			method: 'POST', body: JSON.stringify(body), quiet: true, timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	previewEngineJob: (body: EngineJobRequest) => request<EngineJobPreview>('/api/engine-jobs/preview', {
		method: 'POST', body: JSON.stringify(body), quiet: true,
	}),
	engineJobs: (limit = 50) => request<{ items: EngineJobRecord[] }>(`/api/engine-jobs?limit=${limit}`, { quiet: true }),
	engineScheduleSchema: () => request<Record<string, unknown>>('/api/engine-jobs/schedules/schema', { quiet: true }),
	engineSchedules: (limit = 50) => request<{
		items: EngineScheduleRecord[]
	}>(`/api/engine-jobs/schedules?limit=${limit}`, { quiet: true }),
	engineSchedule: (id: string) => request<EngineScheduleRecord>(`/api/engine-jobs/schedules/${encodeURIComponent(id)}`, { quiet: true }),
	engineScheduleCalendar: (id: string) => request<EngineScheduleCalendar>(`/api/engine-jobs/schedules/${encodeURIComponent(id)}/calendar`, { quiet: true }),
	engineCalendarPresets: () => request<{
		items: EngineCalendarPreset[]
	}>('/api/engine-jobs/schedules/calendar-presets', { quiet: true }),
	createEngineSchedule: (body: EngineScheduleRequest) => request<EngineScheduleRecord>('/api/engine-jobs/schedules', {
		method: 'POST', body: JSON.stringify(body), quiet: true,
	}),
	setEngineScheduleEnabled: (id: string, enabled: boolean) => request<EngineScheduleRecord>(`/api/engine-jobs/schedules/${encodeURIComponent(id)}/enabled`, {
		method: 'POST', body: JSON.stringify({ enabled }), quiet: true,
	}),
	engineScheduleDeliveries: (id: string, limit = 50) => request<{
		items: EngineScheduleDelivery[]
	}>(`/api/engine-jobs/schedules/${encodeURIComponent(id)}/deliveries?limit=${limit}`, { quiet: true }),
	engineJob: (id: string) => request<EngineJobRecord>(`/api/engine-jobs/${encodeURIComponent(id)}`, { quiet: true }),
	engineJobPlan: (id: string) => request<EngineJobPlan>(`/api/engine-jobs/${encodeURIComponent(id)}/plan`, { quiet: true }),
	submitEngineJob: (body: EngineJobRequest, expectedPlanId?: string) => request<EngineJobRecord>(
		`/api/engine-jobs${expectedPlanId ? `?expected_plan_id=${encodeURIComponent(expectedPlanId)}` : ''}`, {
		method: 'POST', body: JSON.stringify(body), quiet: true,
	}),
	cancelEngineJob: (id: string) => request<EngineJobRecord>(`/api/engine-jobs/${encodeURIComponent(id)}/cancel`, {
		method: 'POST',
		quiet: true
	}),
	retryEngineJob: (id: string) => request<EngineJobRecord>(`/api/engine-jobs/${encodeURIComponent(id)}/retry`, {
		method: 'POST',
		quiet: true
	}),
	engineJobReport: (id: string, nodeId: string) => request<EngineResearchReport>(
		`/api/engine-jobs/${encodeURIComponent(id)}/reports/${encodeURIComponent(nodeId)}`,
		{ quiet: true },
	),
	engineJobResultZip: (id: string, nodeId: string) => request<Blob>(
		`/api/engine-jobs/${encodeURIComponent(id)}/results/${encodeURIComponent(nodeId)}.zip`,
		{ quiet: true, responseType: 'blob', timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS },
	),
	engineJobSnapshot: (id: string, nodeId: string) => request<EngineSnapshotSummary>(
		`/api/engine-jobs/${encodeURIComponent(id)}/snapshots/${encodeURIComponent(nodeId)}`,
		{ quiet: true },
	),

	// ===== Auth (访问认证) =====
	authStatus: () =>
		request<{ configured: boolean; authenticated: boolean }>('/api/auth/status'),
	authSetup: (password: string) =>
		request<{ ok: boolean }>('/api/auth/setup', {
			method: 'POST',
			body: JSON.stringify({ password }),
		}),
	authLogin: (password: string) =>
		request<{ ok: boolean }>('/api/auth/login', {
			method: 'POST',
			body: JSON.stringify({ password }),
		}),
	authLogout: () =>
		request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
	authChangePassword: (oldPassword: string, newPassword: string) =>
		request<{ ok: boolean }>('/api/auth/change-password', {
			method: 'POST',
			body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
		}),

	settings: () => request<SettingsState>('/api/settings'),
	saveTickflowKey: (api_key: string) =>
		request<SaveTickflowKeyResult>('/api/settings/tickflow-key', {
			method: 'POST',
			body: JSON.stringify({ api_key }),
		}),
	clearTickflowKey: () =>
		request<any>('/api/settings/tickflow-key', { method: 'DELETE' }),

	/** 标记首次使用向导完成（持久化到后端 preferences） */
	completeOnboarding: () =>
		request<{ ok: boolean; onboarding_completed: boolean }>(
			'/api/settings/onboarding/complete', { method: 'POST' },
		),

	/** 保存 AI 配置 (同步写回当前模型档案; new_profile=true 追加新档案) */
	saveAiSettings: (ai: {
		provider?: string;
		base_url?: string;
		api_key?: string;
		model?: string;
		protocol?: string;
		reasoning_effort?: string;
		codex_command?: string;
		codex_reasoning_effort?: string;
		user_agent?: string;
		max_output_tokens?: number;
		context_window?: number;
		round_checkpoint?: number;
		web_search?: boolean;
		profile_id?: string;
		profile_name?: string;
		new_profile?: boolean
	}) =>
		request<AiEffectiveState>('/api/settings/ai', {
			method: 'POST',
			body: JSON.stringify(ai),
		}),

	/** 模型档案库全量列表 (含 api_key, 设置页回显用) */
	getAiProfiles: () =>
		request<{ profiles: AiProfile[]; active: string }>('/api/settings/ai/profiles'),

	// P1-15: 查询模型在声明式能力表中的登记情况 (设置页展示只读提示; 未登记模型 registered=false)
	getModelCapabilities: (model: string, baseUrl = '') =>
		request<AiModelCapabilities>(
			`/api/settings/ai/model-capabilities?model=${encodeURIComponent(model)}&base_url=${encodeURIComponent(baseUrl)}`,
		),

	/** 新建/更新模型档案; apply=true 时同时激活 (立即生效) */
	saveAiProfile: (p: {
		id?: string;
		name?: string;
		provider?: string;
		protocol?: string;
		base_url?: string;
		api_key?: string;
		model?: string;
		user_agent?: string;
		max_output_tokens?: number;
		context_window?: number;
		web_search?: boolean;
		reasoning_effort?: string;
		codex_command?: string;
		codex_model?: string;
		codex_reasoning_effort?: string;
		apply?: boolean
	}) =>
		request<AiEffectiveState & { profiles: AiProfile[]; saved_id: string }>('/api/settings/ai/profiles', {
			method: 'POST',
			body: JSON.stringify(p),
		}),

	/** 激活指定档案 (镜像到生效配置, 全局立即生效) */
	activateAiProfile: (id: string) =>
		request<AiEffectiveState>('/api/settings/ai/profiles/activate', {
			method: 'POST',
			body: JSON.stringify({ id }),
		}),

	/** 删除档案 (激活中的档案后端会拒绝, 需先切换) */
	deleteAiProfile: (id: string) =>
		request<{
			ok: boolean;
			profiles: AiProfile[];
			active: string
		}>(`/api/settings/ai/profiles/${encodeURIComponent(id)}`, {
			method: 'DELETE',
		}),

	/** 一键清空 AI 配置(保留自定义 UA) */
	clearAiSettings: () =>
		request<{ ok: boolean }>('/api/settings/ai', { method: 'DELETE' }),

	/** 草稿连通性测试 — 只验证当前表单值, 不保存任何配置; profile_id 用于把实测结果记进档案 (P1-15) */
	testAiSettings: async (
		ai: {
			provider?: string;
			base_url?: string;
			api_key?: string;
			model?: string;
			protocol?: string;
			profile_id?: string
		},
		opts?: { timeoutMs?: number },
	) => {
		const invalidResponse = 'AI 连接测试未收到有效的后端响应。请确认前后端版本一致，重启 TSP 后刷新页面，并检查代理是否将 /api 请求转发到 TSP 后端。'
		try {
			const result = await request<{
				ok: boolean;
				model?: string;
				response?: string;
				error?: string;
				error_type?: string
			}>('/api/settings/ai/test', {
				method: 'POST',
				body: JSON.stringify(ai),
				quiet: true,
				...(opts?.timeoutMs != null ? { timeoutMs: opts.timeoutMs } : {}),
			})
			if (typeof result?.ok !== 'boolean') throw new ApiError(invalidResponse, 502)
			return result
		} catch (error) {
			if (error instanceof ApiError && (error.status === 404 || error.status === 405)) {
				throw new ApiError(`AI 连接测试接口不可用（HTTP ${error.status}）。请确认前后端版本一致，完整升级并重启 TSP 后刷新页面。使用代理时，请确认 POST /api/settings/ai/test 转发到 TSP 后端。`, error.status)
			}
			if (error instanceof SyntaxError) throw new ApiError(invalidResponse, 502)
			throw error
		}
	},

	/** P1-15 第三批: 最近的 AI 鉴权失败记录 (设置页红横幅) */
	aiKeyHealth: () =>
		request<{ ok: boolean; events: AiKeyHealthEvent[] }>('/api/settings/ai/key-health'),

	upgradeGuardStatus: () => request<UpgradeGuardStatus>('/api/upgrade-guard/status'),
	upgradeGuardScan: () => request<UpgradeGuardStatus>('/api/upgrade-guard/scan', { method: 'POST' }),
	upgradeGuardRestore: (reportId: string, relpath: string) =>
		request<{ ok: boolean; restored: string }>('/api/upgrade-guard/restore', {
			method: 'POST',
			body: JSON.stringify({ report_id: reportId, relpath }),
		}),
	upgradeGuardDismiss: () => request<{ ok: boolean }>('/api/upgrade-guard/dismiss-report', { method: 'POST' }),

	// 数据存储目录管理
	dataDirStatus: () => request<DataDirStatus>('/api/settings/data-dir'),
	dataDirPreflight: (payload: {
		target_dir: string
		mode: DataDirChangeMode
		auto_append_subdir?: boolean
	}) =>
		request<DataDirPreflightResult>('/api/settings/data-dir/preflight', {
			method: 'POST',
			body: JSON.stringify(payload),
			timeoutMs: 60_000,
		}),
	dataDirApply: (payload: {
		target_dir: string
		mode: DataDirChangeMode
		auto_append_subdir?: boolean
		confirmed_warnings?: string[]
	}) =>
		request<DataDirApplyResult>('/api/settings/data-dir/apply', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),
	dataDirCleanupPrevious: (action: 'delete' | 'dismiss', ticket: string) =>
		request<DataDirCleanupResult>('/api/settings/data-dir/cleanup-previous', {
			method: 'POST',
			body: JSON.stringify({ action, ticket }),
			// 大目录清理需对旧备份逐文件校验并删除，耗时可能超过默认 30s，避免前端提前中止而后端仍在执行。
			timeoutMs: action === 'delete' ? null : 30_000,
		}),

	/** 按需读取服务商允许展示的模型目录 */
	sponsorModels: () =>
		request<{ models: string[]; items?: SponsorModelItem[] }>('/api/settings/ai/sponsor-models'),

	// ===== API Token 管理 (开放层; 仅 UI 会话可达) =====
	apiTokensList: () =>
		request<{ tokens: ApiTokenRecord[] }>('/api/settings/api-tokens'),

	/** 创建 Token — 明文只在本次响应出现一次 */
	apiTokenCreate: (name: string, scopes: string[], local_mcp = false) =>
		request<{ token: ApiTokenRecord; plaintext: string }>('/api/settings/api-tokens', {
			method: 'POST',
			body: JSON.stringify({ name, scopes, local_mcp }),
		}),

	apiTokenRevoke: (id: string) =>
		request<{ status: string; id: string }>(`/api/settings/api-tokens/${encodeURIComponent(id)}`, {
			method: 'DELETE',
		}),

	preferences: () => request<Preferences>('/api/settings/preferences'),
	updateStockPreviewDailyBars: (bars: number) =>
		request<{ stock_preview_daily_bars: number }>('/api/settings/preferences/stock-preview', {
			method: 'PUT', body: JSON.stringify({ stock_preview_daily_bars: bars }), quiet: true,
		}),
	updateStockInfoBarLayout: (layout: StockInfoBarLayout, onlyIfUnset = false) =>
		request<{ stock_info_bar_layout: StockInfoBarLayout }>(
			'/api/settings/preferences/stock-info-bar' + (onlyIfUnset ? '?only_if_unset=true' : ''),
			{ method: 'PUT', body: JSON.stringify(layout), quiet: true },
		),
	chartIndicatorLibrary: () => request<IndicatorLibraryResponse>('/api/chart-indicators/library', { quiet: true }),
	compileChartIndicator: (definition: ChartIndicatorDefinition, signal?: AbortSignal) =>
		request<{
			valid: boolean;
			warmup: number;
			dependencies: string[]
		}>('/api/chart-indicators/compile', { method: 'POST', body: JSON.stringify(definition), signal, quiet: true }),
	exportChartIndicators: (ids: string[], revision: string) => request<Blob>('/api/chart-indicators/export', {
		method: 'POST', body: JSON.stringify({ ids, revision }), responseType: 'blob', quiet: true,
	}),
	importChartIndicators: (packageData: IndicatorPackage, selected: string[], overwrite: string[], revision: string) =>
		request<IndicatorLibraryResponse>('/api/chart-indicators/import', {
			method: 'POST', body: JSON.stringify({ package: packageData, selected, overwrite, revision }), quiet: true,
		}),
	saveChartIndicatorLibrary: (library: ChartIndicatorLibrary, revision: string) =>
		request<IndicatorLibraryResponse>('/api/chart-indicators/library', {
			method: 'PUT',
			body: JSON.stringify({ library, revision }),
			quiet: true
		}),
	evaluateChartIndicators: async (body: IndicatorEvaluationRequest, signal?: AbortSignal) => {
		const controller = new AbortController()
		const cancel = () => controller.abort()
		const timer = window.setTimeout(cancel, 15_000)
		if (signal?.aborted) cancel()
		signal?.addEventListener('abort', cancel, { once: true })
		try {
			return await request<IndicatorEvaluation>('/api/chart-indicators/evaluate', {
				method: 'POST', body: JSON.stringify(body), signal: controller.signal, quiet: true,
			})
		} finally {
			window.clearTimeout(timer)
			signal?.removeEventListener('abort', cancel)
		}
	},

	importCenterInspect: (files: File[]) => {
		const body = new FormData()
		files.forEach(file => body.append('files', file))
		return request<ImportCenterPreview>('/api/import-center/inspect', {
			method: 'POST',
			body,
			quiet: true,
			timeoutMs: 120_000
		})
	},
	extensionPackages: () => request<ManagedExtensionPackage[]>('/api/extension-packages'),
	engineReleaseCandidates: () => request<EngineReleaseCandidate[]>('/api/engine-extension-packages', { quiet: true }),
	engineLicenses: () => request<{
		identity: EngineIdentity | null;
		leases: EngineLease[]
	}>('/api/engine-licenses', { quiet: true }),
	createEngineIdentity: () => request<EngineIdentity>('/api/engine-licenses/identity', { method: 'POST', quiet: true }),
	importEngineLicense: (digest: string, file: File, revision: number) => {
		const body = new FormData()
		body.append('file', file)
		body.append('revision', String(revision))
		return request<EngineLease>('/api/engine-extension-packages/' + encodeURIComponent(digest) + '/license',
			{ method: 'POST', body, quiet: true })
	},
	switchEngineRelease: (digest: string, operation: 'activate' | 'rollback' | 'disable', generation: number) =>
		request<{ id: string; active_digest: string | null; generation: number }>(
			'/api/engine-extension-packages/' + encodeURIComponent(digest) + '/switch',
			{ method: 'POST', body: JSON.stringify({ operation, generation }), quiet: true }),
	uninstallProDynamic: (body: ProUninstallRequest) =>
		request<{ id: string; removed: number }>('/api/engine-extension-packages/pro-dynamic/uninstall', {
			method: 'POST', body: JSON.stringify(body), quiet: true,
		}),
	stageEngineRelease: (file: File, digest: string, revision: string) => {
		const body = new FormData()
		body.append('file', file)
		body.append('digest', digest)
		body.append('revision', revision)
		return request<EngineReleasePreview>('/api/engine-extension-packages/stage', {
			method: 'POST',
			body,
			quiet: true
		})
	},
	installExtensionPackage: (file: File, digest: string, revision: string) => {
		const body = new FormData()
		body.append('file', file);
		body.append('digest', digest);
		body.append('revision', revision);
		body.append('trusted', 'true')
		return request<{ id: string; message: string }>('/api/extension-packages/install', {
			method: 'POST',
			body,
			quiet: true
		})
	},
	extensionPackageFrontend: (file: File, digest: string) => {
		const body = new FormData()
		body.append('file', file);
		body.append('digest', digest);
		body.append('trusted', 'true')
		return request<Blob>('/api/extension-packages/frontend', {
			method: 'POST',
			body,
			responseType: 'blob',
			quiet: true
		})
	},
	manageExtensionPackage: (id: string, action: string, revision?: string) =>
		request<{ id: string; message: string }>('/api/extension-packages/' + encodeURIComponent(id) + '/manage', {
			method: 'POST', body: JSON.stringify({ action, revision }), quiet: true,
		}),
	importCenterInstallPage: (file: File, id: string, digest: string, overwrite: boolean) => {
		const body = new FormData()
		body.append('file', file);
		body.append('id', id);
		body.append('digest', digest)
		body.append('trusted', 'true');
		body.append('overwrite', String(overwrite))
		return request<RuntimePagePack>('/api/import-center/page', {
			method: 'POST',
			body,
			quiet: true,
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS
		})
	},
	importCenterProjectPage: (namespace: string, id: string, overwrite: boolean) =>
		request<RuntimePagePack>('/api/import-center/project', {
			method: 'POST',
			body: JSON.stringify({ namespace, id, overwrite, trusted: true }),
			quiet: true,
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS
		}),
	inspectSourcePackage: (file: File) => {
		const body = new FormData()
		body.append('file', file)
		return request<SourcePackagePreview>('/api/custom/source-packages/inspect', { method: 'POST', body, quiet: true })
	},
	installSourcePackage: (file: File, digest: string, revision?: string) => {
		const body = new FormData()
		body.append('file', file)
		body.append('digest', digest)
		if (revision) body.append('revision', revision)
		return request<{ name: string; message: string }>('/api/custom/source-packages/install', {
			method: 'POST',
			body,
			quiet: true,
			timeoutMs: 120_000
		})
	},
	manageSourcePackage: (name: string, action: string, resetRoutes = false) =>
		request<{ name: string; message: string }>(`/api/custom/source-packages/${encodeURIComponent(name)}/manage`, {
			method: 'POST', body: JSON.stringify({ action, reset_routes: resetRoutes }), quiet: true,
		}),
	dataSources: () => request<DataSourcesResponse>('/api/settings/data-sources'),
	/**
	 * 能力路由矩阵。
	 *
	 * 不传 market → 后端缺省 CN（设置页/引导页等既有调用零改动）。
	 * 🔴 传了非法值**不做**客户端兜底，原样发给后端吃 400 —— 与
	 * `GET /api/settings/capability-matrix` 的「非法 market 不静默回退 CN」同款教条。
	 * 调用点一律写成 `queryFn: () => api.capabilityMatrix(...)`，不要直接把本函数
	 * 当 queryFn 传（react-query 会把 QueryFunctionContext 塞进第一个实参）。
	 */
	capabilityMatrix: (market?: Market) =>
		request<CapabilityMatrix>(
			`/api/settings/capability-matrix${market ? `?market=${market}` : ''}`,
		),
	dataSource: (name: string) => request<CustomSourceConfig>(`/api/settings/data-sources/${encodeURIComponent(name)}`),
	saveDataSource: (config: CustomSourceConfig) =>
		request<DataSourcesResponse>('/api/settings/data-sources', {
			quiet: true, // 编辑器统一提示本地校验与服务端冲突，避免重复通知
			method: 'POST',
			body: JSON.stringify(config),
		}),
	deleteDataSource: (name: string) =>
		request<DataSourcesResponse>(`/api/settings/data-sources/${encodeURIComponent(name)}`, { method: 'DELETE' }),
	reloadDataSources: () => request<DataSourcesResponse>('/api/settings/data-sources/reload', { method: 'POST' }),
	installPlugin: (name: string) => {
		// npm install 可能耗时较长, 用 6 分钟超时
		const controller = new AbortController()
		const timer = setTimeout(() => controller.abort(), 360_000)
		return request<DataSourcesResponse & { install_ok: boolean; install_message: string }>(
			`/api/settings/plugins/${encodeURIComponent(name)}/install`,
			{ method: 'POST', signal: controller.signal },
		).finally(() => clearTimeout(timer))
	},
	uninstallPlugin: (name: string) =>
		request<DataSourcesResponse & { uninstall_ok: boolean; uninstall_message: string }>(
			`/api/settings/plugins/${encodeURIComponent(name)}/install`,
			{ method: 'DELETE' },
		),
	savePluginKey: (plugin: string, apiKey: string) => {
		// 后端保存前会用候选 Key 验证连接，为插件的网络请求预留时间。
		return request<PluginKeyResult>('/api/settings/plugin-key', {
			method: 'POST',
			body: JSON.stringify({ plugin, api_key: apiKey }),
			timeoutMs: 75_000,
		})
	},
	clearPluginKey: (plugin: string) =>
		request<PluginKeyResult>(`/api/settings/plugin-key/${encodeURIComponent(plugin)}`, { method: 'DELETE' }),
	testDataSource: (
		provider: string,
		dataset: string,
		symbols?: string[],
		config?: CustomSourceConfig,
	) =>
		request<DataSourceTestResult>('/api/settings/data-sources/test', {
			method: 'POST',
			body: JSON.stringify({ provider, dataset, symbols, config }),
		}),
	// P1-12 layer2: realtime_backup_provider = 实时热备备源偏好 (auto/off/具体源名), 合并 main 时保留
	updateDataProviders: (cfg: Partial<Pick<Preferences, ProviderField>> & { realtime_backup_provider?: string }) =>
		request<Pick<Preferences, ProviderField> & { realtime_backup_provider?: string }>(
			'/api/settings/preferences/data-providers',
			{ method: 'PUT', body: JSON.stringify(cfg) },
		),
	updateDataSourceJobTimeouts: (dataSourceJobTimeoutS: number, dataSourceLongJobTimeoutS: number) =>
		request<Pick<Preferences, 'data_source_job_timeout_s' | 'data_source_long_job_timeout_s'>>(
			'/api/settings/preferences/data-source-job-timeouts',
			{
				method: 'PUT',
				body: JSON.stringify({
					data_source_job_timeout_s: dataSourceJobTimeoutS,
					data_source_long_job_timeout_s: dataSourceLongJobTimeoutS,
				}),

			},
		),

	/** 分时批量响应 gzip 压缩开关 (网络设置) — 逐请求即时生效 */
	updateMinuteBatchCompress: (enabled: boolean) =>
		request<Pick<Preferences, 'minute_batch_compress'>>('/api/settings/preferences/minute-batch-compress', {
			method: 'PUT',
			body: JSON.stringify({ minute_batch_compress: enabled }),
		}),

	/** AI 数字忠实度闸门开关 — 纯偏好, 流式生成侧逐请求读取, 即时生效 */
	updateAiNumberGate: (enabled: boolean) =>
		request<Pick<Preferences, 'ai_number_gate_enabled'>>('/api/settings/preferences/ai-number-gate', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),

	/** 日K批量响应 gzip 压缩开关 (与分时独立) — 逐请求即时生效 */
	updateDailyBatchCompress: (enabled: boolean) =>
		request<Pick<Preferences, 'daily_batch_compress'>>('/api/settings/preferences/daily-batch-compress', {
			method: 'PUT',
			body: JSON.stringify({ daily_batch_compress: enabled }),
		}),
	updateMinuteSync: (enabled: boolean, days: number, segmentDays?: number) =>
		request<Preferences>('/api/settings/preferences/minute-sync', {
			method: 'PUT',
			body: JSON.stringify({
				minute_sync_enabled: enabled,
				minute_sync_days: days,
				...(segmentDays != null ? { minute_sync_segment_days: segmentDays } : {}),
			}),
		}),

	/** 全量分钟 (盘中全市场分钟落盘) 服务状态 (按能力路由: TickFlow Expert 或声明 full_minute 的插件/自定义源) */
	minuteRefreshStatus: () =>
		request<{
			available: boolean
			enabled?: boolean
			running?: boolean
			/** 读侧 freshness: 本地分区正被服务持续写入 (前端据此切本地读/解除截断) */
			healthy?: boolean
			provider?: string
			provider_effective?: string
			repair_only?: boolean
			interval_seconds?: number
			capability_ok?: boolean
			in_trading_hours?: boolean
			gate_reason?: string | null
			rounds?: number
			last_round_at?: number | null
			last_round_ms?: number | null
			last_rows?: number
			last_symbols?: number
			last_requests?: number
			next_round_at?: number | null
			last_error?: string | null
		}>('/api/settings/minute-refresh/status'),

	/** 分钟数据缺口体检: 列出本地分区中分钟 K 不完整的 (标的, 交易日)。
	 *  只发现不补齐 — 超出上游历史窗口的缺口补不回来, 前端据此标注。 */
	minuteGaps: (params?: { symbols?: string[]; dates?: string[]; limit?: number; asset_type?: 'stock' | 'etf' }) => {
		const q = new URLSearchParams()
		if (params?.asset_type) q.set('asset_type', params.asset_type)
		if (params?.symbols?.length) q.set('symbols', params.symbols.join(','))
		if (params?.dates?.length) q.set('dates', params.dates.join(','))
		if (params?.limit) q.set('limit', String(params.limit))
		const qs = q.toString()
		return request<{
			status: string
			scanned_dates: number
			scanned_symbols: number
			complete_dates: string[]
			inactive_symbol_days?: number
			gaps: MinuteGapRow[]
			summary_by_date: { date: string; gap_symbols: number; missing_bars: number; expected_bars: number }[]
			truncated: boolean
			limit?: number
		}>(`/api/kline/minute-gaps${qs ? `?${qs}` : ''}`)
	},
	updatePipelinePullTypes: (cfg: Partial<Pick<Preferences, 'pipeline_pull_a_share' | 'pipeline_pull_etf' | 'pipeline_pull_index'>>) =>
		request<{
			pipeline_pull_a_share: boolean
			pipeline_pull_etf: boolean
			pipeline_pull_index: boolean
		}>('/api/settings/preferences/pipeline-pull-types', {
			method: 'PUT',
			body: JSON.stringify(cfg),
		}),
	updatePipelineRegimeEnabled: (enabled: boolean) =>
		request<{ pipeline_regime_enabled: boolean }>('/api/settings/preferences/pipeline-regime-enabled', {
			method: 'PUT',
			body: JSON.stringify({ pipeline_regime_enabled: enabled }),
		}),
	updateRegimeBatchParams: (params: { batch_days?: number; warmup_days?: number }) =>
		request<{
			regime_batch_days: number;
			regime_warmup_days: number
		}>('/api/settings/preferences/regime-batch-params', {
			method: 'PUT',
			body: JSON.stringify(params),
		}),
	updatePipelineIndexSymbols: (symbols: string) =>
		request<{ pipeline_index_symbols: string }>('/api/settings/preferences/pipeline-index-symbols', {
			method: 'PUT',
			body: JSON.stringify({ symbols }),
		}),
	updateRealtimeQuotes: (enabled: boolean) =>
		request<{
			realtime_quotes_enabled: boolean;
			realtime_allowed?: boolean;
			mode?: string;
			error?: string
		}>('/api/settings/preferences/realtime-quotes', {
			method: 'PUT',
			body: JSON.stringify({ realtime_quotes_enabled: enabled }),
		}),
	updateRealtimeQuoteScope: (cfg: Partial<Pick<Preferences, 'realtime_pull_stock' | 'realtime_pull_etf'>>) =>
		request<Partial<Preferences>>('/api/settings/preferences/realtime-quote-scope', {
			method: 'PUT',
			body: JSON.stringify(cfg),
		}),
	updateWatchlistGroupsInNav: (enabled: boolean) =>
		request<{ watchlist_groups_in_nav: boolean }>('/api/settings/preferences/watchlist-groups-in-nav', {
			method: 'PUT',
			body: JSON.stringify({ watchlist_groups_in_nav: enabled }),
		}),
	quoteStatus: () =>
		request<{
			enabled: boolean
			running: boolean
			paused?: boolean
			mode?: 'none' | 'watchlist' | 'full_market'
			realtime_allowed?: boolean
			interval_s: number
			symbol_count: number
			watchlist_symbol_count?: number
			index_symbol_count?: number
			etf_symbol_count?: number
			quote_age_ms: number | null
			is_trading_hours: boolean
			is_polling_window?: boolean
			market_phase?: string
			final_sync_done?: boolean
			final_sync_failed?: string | null
			last_fetch_ms: number | null
		}>('/api/intraday/status'),
	quoteInterval: () =>
		request<{ interval: number; min_interval: number; max_interval: number }>(
			'/api/settings/preferences/quote-interval',
		),
	updateQuoteInterval: (interval: number) =>
		request<{ interval: number; min_interval: number; max_interval: number }>(
			'/api/settings/preferences/quote-interval',
			{ method: 'PUT', body: JSON.stringify({ interval }) },
		),
	auctionStrategyWindow: () =>
		request<{
			enabled: boolean; start: string; end: string
			default_start: string; default_end: string
		}>('/api/settings/preferences/auction-strategy-window'),
	updateAuctionStrategyWindow: (payload: { enabled?: boolean; start?: string; end?: string }) =>
		request<{ enabled: boolean; start: string; end: string }>(
			'/api/settings/preferences/auction-strategy-window',
			{ method: 'PUT', body: JSON.stringify(payload) },
		),
	intradayRefresh: () => request<{ status: string }>('/api/intraday/refresh', { method: 'POST' }),
	subscribeQuotes: (clientId: string, symbols: string[]) =>
		request<{ lease_seconds: number }>(`/api/intraday/subscriptions/${encodeURIComponent(clientId)}`, {
			method: 'PUT', body: JSON.stringify({ symbols }), quiet: true, timeoutMs: 10_000,
		}),
	unsubscribeQuotes: (clientId: string) =>
		request<{ status: string }>(`/api/intraday/subscriptions/${encodeURIComponent(clientId)}`, {
			method: 'DELETE', quiet: true, keepalive: true, timeoutMs: 10_000,
		}),
	indexQuotes: (symbols?: string[]) =>
		request<{ rows: IndexQuote[]; count: number }>(
			`/api/intraday/indices${symbols?.length ? `?symbols=${encodeURIComponent(symbols.join(','))}` : ''}`,
		),
	// ===== 港股指数 (PR3) =====
	// 独立端点, 刻意不在 /api/intraday/indices 上加 market 参数: 那条路由绑全局
	// QuoteService 缓存、兜底读的是 A 股指数目录, 传 HSI 会静默返回空。
	hkIndices: (symbols?: string[]) =>
		request<HkIndexQuotesResponse>(
			`/api/hk/indices${symbols?.length ? `?symbols=${encodeURIComponent(symbols.join(','))}` : ''}`,
		),
	hkDaily: (symbol: string, opts?: { start?: string; end?: string; limit?: number }) => {
		const q = new URLSearchParams({ symbol })
		if (opts?.start) q.set('start', opts.start)
		if (opts?.end) q.set('end', opts.end)
		if (opts?.limit != null) q.set('limit', String(opts.limit))
		return request<HkDailyResponse>(`/api/hk/daily?${q.toString()}`)
	},
	hkIndexDaily: (symbol: string, opts?: { start?: string; end?: string; limit?: number }) => {
		const q = new URLSearchParams({ symbol })
		if (opts?.start) q.set('start', opts.start)
		if (opts?.end) q.set('end', opts.end)
		if (opts?.limit != null) q.set('limit', String(opts.limit))
		return request<HkIndexDailyResponse>(`/api/hk/index_daily?${q.toString()}`)
	},
	hkSyncIndexDaily: (body?: { symbols?: string[]; count?: number }) =>
		request<HkIndexSyncResponse>('/api/hk/sync_index_daily', {
			method: 'POST', body: JSON.stringify(body ?? {}), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	// ===== 港股财务 (PR5) =====
	// 🔴 独立端点, 刻意不在 /api/financials/* 上加 market 参数: 那五条路由读
	// `financials/<table>/part.parquet`(A 股落盘), 港股财务住在 `financials_hk/`,
	// 传 00700.HK 进去只会静默返回空 —— 与日K/指数走独立端点同一条理由。
	hkFinancialsStatus: () =>
		request<HkFinancialsStatus>('/api/hk/financials/status'),
	/** 单只港股的四张规范表。`align=true` 按 A 股列集补 null(共用页面时才需要)。 */
	hkFinancials: (symbol: string, opts?: { limit?: number; align?: boolean }) => {
		const q = new URLSearchParams({ symbol })
		if (opts?.limit != null) q.set('limit', String(opts.limit))
		if (opts?.align) q.set('align', 'true')
		return request<HkFinancialsResponse>(`/api/hk/financials?${q.toString()}`)
	},
	hkFinancialStatement: (symbol: string, table: 'income' | 'balance', reportDate?: string) => {
		const q = new URLSearchParams({ symbol, table })
		if (reportDate) q.set('report_date', reportDate)
		return request<HkFinancialStatementResponse>(`/api/hk/financials/statement?${q.toString()}`)
	},
	/**
	 * 触发港股财务主指标同步。走重任务槽 ⇒ 立即返回 `job_id`,
	 * 进度轮询复用 `pipelineJob(id)`(与盘后管道/除权因子同一套 job store)。
	 */
	hkSyncFinancials: (body?: {
		symbols?: string[]; years?: number; annual_only?: boolean; backfill_lot_size?: boolean
	}) =>
		request<{ job_id: string; reused: boolean }>('/api/hk/sync_financials', {
			method: 'POST', body: JSON.stringify(body ?? {}), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	/** 按单标的同步利润表/资负表长表。秒级完成, 后端同步执行不占重任务槽。 */
	hkSyncFinancialStatement: (symbol: string, table: 'income' | 'balance') =>
		request<{ symbol: string; table: string; status: string; rows: number }>(
			`/api/hk/financials/statement/sync?symbol=${encodeURIComponent(symbol)}&table=${table}`,
			{ method: 'POST', timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS },
		),
	/**
	 * 港股分红日历(按**除净日**窗口取全市场公司行动)。
	 *
	 * 🔴 独立端点, 与 A 股无对应路由: 分红日历是港股独有维度(`docs/hk-market-plan.md`
	 * PR7), 且数据**不落库** —— 每次实时取上游报表, 故调用方应给足 `staleTime`
	 * 而不是每次渲染都打一次上游。
	 *
	 * 上游失败时后端返回 **502** 而不是空列表: 「拉不到」和「这段时间没人除净」
	 * 是两种状态, 合并成一种就是把故障伪装成正常(§4)。调用方需区分处理。
	 */
	hkDividends: (opts?: { start?: string; end?: string }) => {
		const q = new URLSearchParams()
		if (opts?.start) q.set('start', opts.start)
		if (opts?.end) q.set('end', opts.end)
		const qs = q.toString()
		return request<HkDividendCalendarResponse>(`/api/hk/dividends${qs ? `?${qs}` : ''}`)
	},
	/**
	 * 港股**恒生行业估值温度计**(TTM 股息率 × 派息覆盖率, 按中位数降序)。
	 *
	 * 🔴 独立端点, 与分红日历同源但口径不同: 日历是**逐事件的单次派息**收益率
	 * (时间轴: 接下来谁除净), 温度计是**逐标的 TTM 再按行业聚合**(横截面: 哪个
	 * 行业是价值洼地)。合并成一个端点会让任一方为迁就另一方而改口径。
	 *
	 * ⚠️ 数据**不落库**, 每次 miss 都打一次上游报表(一年窗口约 8 页) ⇒ 消费方
	 * 必须给足 `staleTime`。上游失败后端返回 **502** 而不是空表(§4)。
	 */
	hkSectorValuation: (opts?: { days?: number; end?: string }) => {
		const q = new URLSearchParams()
		if (opts?.days != null) q.set('days', String(opts.days))
		if (opts?.end) q.set('end', opts.end)
		const qs = q.toString()
		return request<HkSectorValuationResponse>(`/api/hk/sector-valuation${qs ? `?${qs}` : ''}`)
	},
	/**
	 * 港股通(**南向**)每日资金流。
	 *
	 * 🔴 数据**不落库**, 每次 miss 都打一次上游报表 ⇒ 消费方必须给足 staleTime。
	 * 窗口缺省为「今天−90 天 ~ 今天」; 后端硬闸跨度 ≤ 1825 天(超出返回 400),
	 * 因为上游 3 行/交易日, 再宽会让一次请求拖到数秒并占满令牌桶。
	 */
	hkConnectFlow: (opts?: { start?: string; end?: string }) => {
		const q = new URLSearchParams()
		if (opts?.start) q.set('start', opts.start)
		if (opts?.end) q.set('end', opts.end)
		const qs = q.toString()
		return request<HkConnectFlowResponse>(`/api/hk/connect-flow${qs ? `?${qs}` : ''}`)
	},
	/**
	 * 全市场 **AH 溢价**(A 股相对 H 股贵多少)。
	 *
	 * 🔴 无参数: 后端一次算全市场 200+ 对, 分页/排序/筛选都在前端做。
	 * 🔴 每次 miss 都打两个上游(东财配对表 + 新浪汇率)并扫本地日K分区 ⇒
	 * staleTime 必须给足, 否则切个 tab 就重算一遍。
	 */
	hkAhPremium: () => request<HkAhPremiumResponse>('/api/hk/ah-premium'),
	/**
	 * 港股**波动率情绪**(VHSI 恒生波动率指数): 当前档位 + 自身历史分位 + 与恒指背离。
	 *
	 * 🔴 纯本地读(`kline_hk_index_daily`), **不打任何上游**, 故没有 502 分支:
	 * 从未同步过时返回 200 + `insufficient_history=true`, 那是合法的「还没有数据」。
	 * 🔴 `seriesDays` **只裁剪绘图序列**, 不影响档位标定样本(后端始终用全样本)。
	 * 想加深标定样本得去同步(`POST /api/hk/sync_index_daily` 带 `count`), 不是调这个参数。
	 */
	hkVolatility: (seriesDays?: number) => {
		const qs = seriesDays ? `?series_days=${seriesDays}` : ''
		return request<HkVolatilityResponse>(`/api/hk/volatility${qs}`)
	},
	/**
	 * 港股**人气榜**(东方财富股吧个股人气榜): 前 100 名 + 全市场分母 + 分位。
	 *
	 * 🔴 每次 miss 都打上游(`emappdata.eastmoney.com`, 与行情/数据中心是不同主机,
	 * 各自独立限流), 且上游 10 分钟才重算一次 ⇒ staleTime 给足, 别切个 tab 就重拉。
	 * 🔴 **不接受分页参数**: 上游对 `pageSize>100` / `pageNo=2` 静默返回空, 后端
	 * 刻意不暴露该参数(见 `HkHotRankResponse` 的说明)。
	 * 🔴 上游失败 → **502**, 不会降级成 200 + 空列表(空榜单会被读成"没人关注")。
	 */
	hkHotRank: () => request<HkHotRankResponse>('/api/hk/hot-rank'),
	/**
	 * 单只港股的人气排名详情: 当前名次 + 日频历史(约 120 交易日) + 当日 10 分钟序列。
	 *
	 * 🔴 榜外标的返回 **200 + `found=false`**(合法答案, 不是错误), 界面要说
	 * 「该标的暂不在人气榜体系内」而不是渲染成加载失败。
	 * 🔴 代码格式非法(如 `700.HK` 缺前导零)→ **400**, 后端此时不打任何上游。
	 * @param withIntraday 传 `false` 可省掉当日盘中那次上游请求(只要日频历史时更快)
	 */
	hkHotRankDetail: (symbol: string, withIntraday = true) => {
		const qs = new URLSearchParams({ symbol })
		if (!withIntraday) qs.set('with_intraday', 'false')
		return request<HkHotRankDetailResponse>(`/api/hk/hot-rank/detail?${qs.toString()}`)
	},
	/**
	 * 港股数据画像(维表/日K/enriched/指数/复权因子/财务 的行数·日期·覆盖 + 存储占用)。
	 *
	 * 🔴 后端**刻意不做服务端缓存**(港股写入链没有 `invalidate_data_cache` 钩子),
	 * 所以「同步完画像还是旧的」只能靠调用方在 job 结束后失效 `QK.hkStatus` 来避免。
	 */
	hkStatus: () => request<HkDataStatus>('/api/hk/status'),
	/**
	 * 港股维表分页。默认**不含人民币柜台**(双柜台同一份基本面, 重复出现会误导);
	 * `synced=false` 表示维表还没同步过。
	 */
	hkInstruments: (opts?: {
		q?: string; includeCnyCounter?: boolean; limit?: number; offset?: number
	}) => {
		const q = new URLSearchParams()
		if (opts?.q) q.set('q', opts.q)
		if (opts?.includeCnyCounter) q.set('include_cny_counter', 'true')
		q.set('limit', String(opts?.limit ?? 200))
		q.set('offset', String(opts?.offset ?? 0))
		return request<HkInstrumentsResponse>(`/api/hk/instruments?${q.toString()}`)
	},
	/**
	 * 同步港股维表。**同步执行**(秒级, 不占重任务槽)。
	 * 🔴 `status:'empty'` 是歧义值(抓取失败与上游真空同报), 不能当成功。
	 */
	hkSyncInstruments: () =>
		request<HkSyncInstrumentsResult>('/api/hk/sync_instruments', {
			method: 'POST', timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	/**
	 * 同步港股日K(默认顺带跑 enriched)。异步, 返回 `job_id`, 进度轮询复用 `pipelineJob(id)`。
	 * 维表为空时后端 409「请先调用 POST /api/hk/sync_instruments」。
	 * `symbols` 省略 = 全市场港币柜台; `days` 仅在 `incremental:false` 时生效。
	 */
	hkSyncDaily: (body?: {
		symbols?: string[]; days?: number; incremental?: boolean
		include_cny_counter?: boolean; enriched?: boolean
	}) =>
		request<HkSyncJobAccepted>('/api/hk/sync_daily', {
			method: 'POST', body: JSON.stringify(body ?? {}), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	/**
	 * 重算港股 enriched。异步, 返回 `job_id`。纯本地 CPU 无网络;
	 * 缺复权凭据时整轮零行(fail-closed), 结果里的 `uncovered` 会列出被拒标的。
	 * `days` 只裁剪**发布**范围, 计算始终吃完整历史。
	 */
	hkSyncEnriched: (body?: { symbols?: string[]; days?: number; batch_size?: number }) =>
		request<HkSyncJobAccepted>('/api/hk/sync_enriched', {
			method: 'POST', body: JSON.stringify(body ?? {}), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	/**
	 * 保存港股定时同步开关/时刻, 后端立即注册或移除 APScheduler job。
	 * 一轮定时同步含维表/日K/复权因子/enriched/指数, 财务主指标另按 7 天低频闸门补。
	 */
	setHkSyncSchedule: (body: {
		enabled: boolean; hour: number; minute: number; include_cny_counter?: boolean
	}) =>
		request<{ enabled: boolean; hour: number; minute: number; include_cny_counter: boolean }>(
			'/api/settings/preferences/hk-sync-schedule',
			{ method: 'PUT', body: JSON.stringify(body) },
		),
	updateRealtimeMonitorConfig: (cfg: {
		sse_refresh_pages?: Record<string, boolean>
		strategy_monitor_enabled?: boolean
		strategy_monitor_ids?: string[]
		screener_auto_run?: boolean
		minute_intraday_refresh?: boolean
		minute_intraday_refresh_interval?: number
		monitor_ext_fields?: { concept: MonitorExtFieldItem | null; industry: MonitorExtFieldItem | null }
	}) =>
		request<{
			sse_refresh_pages: Record<string, boolean>
			strategy_monitor_enabled: boolean
			strategy_monitor_ids: string[]
			screener_auto_run: boolean
			minute_intraday_refresh: boolean
			minute_intraday_refresh_interval: number
			monitor_ext_fields: { concept: MonitorExtFieldItem | null; industry: MonitorExtFieldItem | null }
		}>('/api/settings/preferences/realtime-monitor', {
			method: 'PUT',
			body: JSON.stringify(cfg),
		}),
	/** 模拟盘成交推送开关与渠道多选 (只影响模拟盘, 不动监控规则与竞价推送) */
	updatePaperWebhook: (enabled: boolean, channels?: string[]) =>
		request<{ paper_webhook_enabled: boolean; paper_webhook_channels: string[] }>('/api/settings/preferences/paper-webhook', {
			method: 'PUT',
			body: JSON.stringify(channels === undefined ? { enabled } : { enabled, channels }),
		}),
	updateSystemNotify: (enabled: boolean) =>
		request<{ system_notify_enabled: boolean }>('/api/settings/preferences/system-notify', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
			quiet: true,
		}),
	testSystemNotify: () =>
		request<{ accepted: boolean }>('/api/settings/preferences/system-notify/test', {
			method: 'POST',
			quiet: true,
		}),
	/** 夜间免打扰窗口 (P0-4): enabled 总开关 + HH:MM 起止 (支持跨天) */
	updateNotifyQuiet: (cfg: { enabled: boolean; start: string; end: string }) =>
		request<{ notify_quiet_enabled: boolean; notify_quiet_start: string; notify_quiet_end: string }>(
			'/api/settings/preferences/notify-quiet',
			{ method: 'PUT', body: JSON.stringify(cfg) },
		),
	/** AI 助手「动作工具免确认」开关 (默认关闭) */
	updateAssistantAutoApprove: (enabled: boolean) =>
		request<{ assistant_auto_approve_actions: boolean }>('/api/settings/preferences/assistant-auto-approve', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),
	/** AI 助手「毛玻璃遮罩」开关 (默认开启) */
	updateAssistantMask: (enabled: boolean) =>
		request<{ assistant_mask_enabled: boolean }>('/api/settings/preferences/assistant-mask', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),
	updateFeishuWebhook: (url: string, secret: string = '') =>
		request<{
			feishu_webhook_url: string;
			feishu_webhook_secret: string;
			feishu_webhooks: FeishuWebhookItem[]
		}>('/api/settings/preferences/feishu-webhook', {
			method: 'PUT',
			body: JSON.stringify({ url, secret }),
		}),
	updateFeishuWebhooks: (items: FeishuWebhookItem[]) =>
		request<{
			feishu_webhooks: FeishuWebhookItem[]
			feishu_webhook_url: string
			feishu_webhook_secret: string
			webhook_default_channels: string[]
			review_push_channels: string[]
			paper_webhook_channels: string[]
		}>('/api/settings/preferences/feishu-webhooks', {
			method: 'PUT',
			body: JSON.stringify({ items }),
		}),
	updateWecomWebhook: (url: string) =>
		request<{ wecom_webhook_url: string }>('/api/settings/preferences/wecom-webhook', {
			method: 'PUT',
			body: JSON.stringify({ url }),
		}),
	updateDingtalkWebhook: (url: string, secret?: string) =>
		request<{
			dingtalk_webhook_url: string;
			dingtalk_webhook_secret: string
		}>('/api/settings/preferences/dingtalk-webhook', {
			method: 'PUT',
			body: JSON.stringify({ url, ...(secret !== undefined ? { secret } : {}) }),
		}),
	updateCustomWebhook: (url: string, secret?: string) =>
		request<{
			custom_webhook_url: string;
			custom_webhook_secret_set: boolean
		}>('/api/settings/preferences/custom-webhook', {
			method: 'PUT',
			body: JSON.stringify({ url, ...(secret !== undefined ? { secret } : {}) }),
		}),
	updateEmailSmtp: (config: EmailSmtpConfig, password?: string) =>
		request<{
			email_smtp_config: EmailSmtpConfig;
			email_smtp_password_set: boolean
		}>('/api/settings/preferences/email-smtp', {
			method: 'PUT',
			body: JSON.stringify({ ...config, ...(password !== undefined ? { password } : {}) }),
		}),
	sendTestWebhook: (channel: string) =>
		request<{ ok: boolean; detail: string }>('/api/settings/preferences/webhook-test', {
			method: 'POST',
			body: JSON.stringify({ channel }),
		}),
	updateWecomBot: (botId: string, secret: string, enabled: boolean = true) =>
		request<{
			wecom_bot_id: string
			wecom_bot_secret: string
			wecom_bot_enabled: boolean
			wecom_bot_status: WecomBotStatus
		}>('/api/settings/preferences/wecom-bot', {
			method: 'PUT',
			body: JSON.stringify({ bot_id: botId, secret, enabled }),
		}),
	toggleWecomBot: (enabled: boolean) =>
		request<{
			wecom_bot_enabled: boolean;
			wecom_bot_status: WecomBotStatus
		}>('/api/settings/preferences/wecom-bot-toggle', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),
	updateDingtalkBot: (botId: string, secret: string, enabled: boolean = true) =>
		request<{
			dingtalk_bot_id: string
			dingtalk_bot_secret: string
			dingtalk_bot_enabled: boolean
			dingtalk_bot_status: DingtalkBotStatus
		}>('/api/settings/preferences/dingtalk-bot', {
			method: 'PUT',
			body: JSON.stringify({ bot_id: botId, secret, enabled }),
		}),
	toggleDingtalkBot: (enabled: boolean) =>
		request<{ dingtalk_bot_enabled: boolean; dingtalk_bot_status: DingtalkBotStatus }>(
			'/api/settings/preferences/dingtalk-bot-toggle',
			{ method: 'PUT', body: JSON.stringify({ enabled }) },
		),
	updateWebhookDefault: (enabled: boolean) =>
		request<{ webhook_enabled_default: boolean }>('/api/settings/preferences/webhook-enabled-default', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),
	updateWebhookDefaultChannels: (channels: string[]) =>
		request<{ webhook_default_channels: string[] }>('/api/settings/preferences/webhook-default-channels', {
			method: 'PUT',
			body: JSON.stringify({ channels }),
		}),
	updatePipelineSchedule: (hour: number, minute: number) =>
		request<{ hour: number; minute: number }>('/api/settings/preferences/pipeline-schedule', {
			method: 'PUT',
			body: JSON.stringify({ hour, minute }),
		}),
	updateReviewSchedule: (enabled: boolean, hour: number, minute: number) =>
		request<{ enabled: boolean; hour: number; minute: number }>('/api/settings/preferences/review-schedule', {
			method: 'PUT',
			body: JSON.stringify({ enabled, hour, minute }),
		}),
	updateReviewPush: (channels: string[], mode?: 'auto' | 'manual') =>
		request<{
			review_push_channels: string[];
			review_push_mode: 'auto' | 'manual'
		}>('/api/settings/preferences/review-push', {
			method: 'PUT',
			body: JSON.stringify({ channels, mode: mode ?? null }),
		}),
	/** 复盘系统提示词: 自定义值 + 内置默认全文(按需拉取, 供「填入默认模板」) */
	getMarketRecapPrompt: () =>
		request<{
			custom: string;
			default: string;
			customized: boolean
		}>('/api/settings/preferences/market-recap-prompt'),
	/** 保存自定义复盘系统提示词; 空串 = 恢复内置默认模板 */
	updateMarketRecapPrompt: (prompt: string) =>
		request<{ custom: string; customized: boolean }>('/api/settings/preferences/market-recap-prompt', {
			method: 'PUT',
			body: JSON.stringify({ prompt }),
		}),
	updateDepthPollingInterval: (interval: number) =>
		request<{ depth_polling_interval: number }>('/api/settings/preferences/depth-polling-interval', {
			method: 'PUT',
			body: JSON.stringify({ interval }),
		}),
	updateLimitLadderMonitor: (enabled: boolean) =>
		request<{ limit_ladder_monitor_enabled: boolean }>('/api/settings/preferences/limit-ladder-monitor', {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),
	runLimitLadderFix: () =>
		request<{ ok: boolean; count: number; msg: string }>('/api/settings/preferences/limit-ladder-monitor/run', {
			method: 'POST',
		}),
	updateDepthFinalizeTime: (hour: number, minute: number) =>
		request<{ hour: number; minute: number }>('/api/settings/preferences/depth-finalize-time', {
			method: 'PUT',
			body: JSON.stringify({ hour, minute }),
		}),
	saveNavOrder: (nav_order: string[]) =>
		request<{ nav_order: string[] }>('/api/settings/preferences/nav-order', {
			method: 'PUT',
			body: JSON.stringify({ nav_order }),
		}),
	saveNavLayout: (nav_layout: NavLayout | null, nav_hidden: string[]) =>
		request<{
			nav_layout: NavLayout | null;
			nav_order: string[];
			nav_hidden: string[]
		}>('/api/settings/preferences/nav-layout', {
			method: 'PUT', body: JSON.stringify({ nav_layout, nav_hidden }),
		}),
	saveNavHidden: (nav_hidden: string[]) =>
		request<{ nav_hidden: string[] }>('/api/settings/preferences/nav-hidden', {
			method: 'PUT',
			body: JSON.stringify({ nav_hidden }),
		}),
	/** 保存看板自定义布局; layout=null 恢复默认布局 */
	saveDashboardLayout: (layout: Preferences['dashboard_layout']) =>
		request<{ dashboard_layout: Preferences['dashboard_layout'] }>('/api/settings/preferences/dashboard-layout', {
			method: 'PUT',
			body: JSON.stringify({ layout }),
		}),
	updateInstrumentsSchedule: (hour: number, minute: number) =>
		request<{ hour: number; minute: number }>('/api/settings/preferences/instruments-schedule', {
			method: 'PUT',
			body: JSON.stringify({ hour, minute }),
		}),
	updateEnrichedBatchSize: (size: number) =>
		request<{ enriched_batch_size: number }>('/api/settings/preferences/enriched-batch-size', {
			method: 'PUT',
			body: JSON.stringify({ size }),
		}),
	updateIndexDailyBatchSize: (size: number) =>
		request<{ index_daily_batch_size: number }>('/api/settings/preferences/index-daily-batch-size', {
			method: 'PUT',
			body: JSON.stringify({ size }),
		}),
	updateDailyBatchSymbols: (size: number) =>
		request<{ daily_batch_symbols: number }>('/api/settings/preferences/daily-batch-symbols', {
			method: 'PUT',
			body: JSON.stringify({ size }),
		}),
	updateMinuteBatchSymbols: (size: number) =>
		request<{ minute_batch_symbols: number }>('/api/settings/preferences/minute-batch-symbols', {
			method: 'PUT',
			body: JSON.stringify({ size }),
		}),
	updateBacktestWorkerRssLimit: (gib: number) =>
		request<{ backtest_worker_rss_limit_gib: number }>('/api/settings/preferences/backtest-worker-rss-limit', {
			method: 'PUT',
			body: JSON.stringify({ gib }),
		}),

	// 声效语音包 (自定义提示音, data/sound_packs)
	listSoundPacks: () =>
		request<{ packs: SoundPack[] }>('/api/settings/sound-packs'),

	uploadSoundPack: (file: File) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<{ status: string; pack: SoundPack }>('/api/settings/sound-packs', {
			method: 'POST',
			body: fd,
			timeoutMs: 30_000,
		})
	},

	deleteSoundPack: (name: string) =>
		request<{ status: string }>(`/api/settings/sound-packs/${encodeURIComponent(name)}`, {
			method: 'DELETE',
		}),

	// 自选列表列配置
	watchlistColumns: () =>
		request<{ columns: any[] | null }>('/api/settings/preferences/watchlist-columns'),
	updateWatchlistColumns: (columns: any[]) =>
		request<{ columns: any[] }>('/api/settings/preferences/watchlist-columns', {
			method: 'PUT',
			body: JSON.stringify({ columns }),
		}),

	// 策略结果列表列配置
	screenerColumnProfiles: () =>
		request<ScreenerColumnProfiles>('/api/settings/preferences/screener-column-profiles', { quiet: true }),
	updateScreenerColumnProfiles: (data: ScreenerColumnProfiles) =>
		request<{ revision: string }>('/api/settings/preferences/screener-column-profiles', {
			method: 'PUT', body: JSON.stringify(data), quiet: true,
		}),
	screenerResultColumns: () =>
		request<{ columns: any[] | null }>('/api/settings/preferences/screener-result-columns'),
	updateScreenerResultColumns: (columns: any[]) =>
		request<{ columns: any[] }>('/api/settings/preferences/screener-result-columns', {
			method: 'PUT',
			body: JSON.stringify({ columns }),
		}),

	capabilities: () => request<CapabilitiesResponse>('/api/capabilities'),
	version: () => request<{ version: string }>('/api/data/version'),
	workload: () => request<{
		uptime_s: number;
		groups: Record<string, Record<string, number>>;
		resources: Record<string, Record<string, number | string>>
	}>('/api/data/workload'),
	redetectCapabilities: () =>
		request<CapabilitiesResponse>('/api/capabilities/redetect', { method: 'POST' }),

	klineDaily: (symbol: string, days = 120, dateRange?: { start: string; end: string }, extColumns?: string, signal?: AbortSignal, compact = false, quiet = false) =>
		request<KlineDailyResponse>(
			(dateRange
				? `/api/kline/daily?symbol=${encodeURIComponent(symbol)}&start_date=${dateRange.start}&end_date=${dateRange.end}`
				: `/api/kline/daily?symbol=${encodeURIComponent(symbol)}&days=${days}`)
			+ (extColumns ? `&ext_columns=${encodeURIComponent(extColumns)}` : '')
			+ (compact ? '&compact=true' : ''),
			{ signal, quiet },
		),
	klineDailyLatest: (symbol: string) =>
		request<KlineDailyLatestResponse>(
			`/api/kline/daily/latest?symbol=${encodeURIComponent(symbol)}`,
		),
	klineDailyBatch: (symbols: string[], days = 12, includeEvents = false, window?: DailyBatchWindow) =>
		request<{ data: Record<string, KlineRow[]> }>('/api/kline/daily-batch', {
			method: 'POST',
			body: JSON.stringify({
				symbols, days, as_of: window?.asOf, ...(includeEvents && { include_events: true }),
				...(window?.latestOnly && { latest_only: true })
			}),
		}),
	klineMinuteBatch: (symbols: string[], date?: string, preferLocal?: boolean, since?: string) =>
		request<{
			data: Record<string, MinuteKlineRow[]>;
			full_minute_local?: boolean;
			incremental?: boolean
		}>('/api/kline/minute-batch', {
			method: 'POST',
			quiet: true,
			body: JSON.stringify({
				symbols,
				date, ...(preferLocal ? { prefer_local: true } : {}), ...(since ? { since } : {})
			}),
		}),
	/** 模糊搜索标的。`market` 缺省 CN(既有调用方不传, 行为不变); 各市场搜各自维表, 不合并 */
	instrumentSearch: (q: string, limit = 20, assetTypes?: string, market?: string) =>
		request<{ results: { symbol: string; name: string; code: string; asset_type?: string }[] }>(
			`/api/kline/instruments/search?q=${encodeURIComponent(q)}&limit=${limit}${assetTypes ? `&asset_types=${encodeURIComponent(assetTypes)}` : ''}${market ? `&market=${encodeURIComponent(market)}` : ''}`,
		),

	/** 批量查股票名称 (传入 symbol 列表, 返回 {symbol: name}) */
	instrumentNames: (symbols: string[]) =>
		request<{ names: Record<string, string> }>('/api/kline/instruments/names', {
			method: 'POST',
			body: JSON.stringify(symbols),
		}),
	klineMinute: (symbol: string, date?: string, live?: boolean, signal?: AbortSignal, quiet = false) =>
		request<{
			symbol: string
			name?: string
			stock_info?: { name?: string; total_shares?: number; float_shares?: number }
			date: string | null
			rows: MinuteKlineRow[]
			/** local=完整; local_partial=本地有但不完整(见 expected/actual); live=源实时; none=无数据 */
			source?: 'local' | 'local_partial' | 'live' | 'none'
			/** local_partial 时: 该交易日应有根数 / 实有根数 */
			expected?: number
			actual?: number
			covered_bars?: number
			asset_type?: 'stock' | 'etf' | 'index'
			price_limit?: PriceLimitInfo | null
			prev_close?: number | null
		}>(
			`/api/kline/minute?symbol=${encodeURIComponent(symbol)}${date ? `&date=${date}` : ''}${live ? '&live=1' : ''}`,
			{ signal, quiet },
		),
	klineMinuteRange: (symbol: string, days = 10, signal?: AbortSignal, asOf?: string, quiet = false) =>
		request<{
			symbol: string
			name?: string
			asset_type: 'stock' | 'etf' | 'index'
			requested_days: number
			sessions: MinuteKlineSession[]
			source: 'local' | 'none'
		}>(
			`/api/kline/minute-range?symbol=${encodeURIComponent(symbol)}&days=${days}${asOf ? `&as_of=${encodeURIComponent(asOf)}` : ''}`,
			{ signal, quiet },
		),
	indexDaily: (symbol: string, days = 120, dateRange?: { start: string; end: string }) =>
		request<{
			symbol: string
			name?: string
			index_info?: IndexInstrument
			rows: KlineRow[]
			source?: string
		}>(
			dateRange
				? `/api/index/daily?symbol=${encodeURIComponent(symbol)}&start_date=${dateRange.start}&end_date=${dateRange.end}`
				: `/api/index/daily?symbol=${encodeURIComponent(symbol)}&days=${days}`,
		),
	indexMinute: (symbol: string, date?: string, opts?: { equalWeight?: boolean }) =>
		request<{
			symbol: string
			name?: string
			date: string | null
			rows: MinuteKlineRow[]
			source?: string
			equal_weight_enabled?: boolean
			equal_weight_rows?: Array<{ datetime: string; pct: number }>
			prev_close?: number | null
		}>(
			`/api/index/minute?symbol=${encodeURIComponent(symbol)}${date ? `&date=${date}` : ''}${opts?.equalWeight ? '&equal_weight=true' : ''}`,
		),
	syncIndexInstruments: () =>
		request<{ status: string; count: number }>('/api/index/sync_instruments', { method: 'POST' }),
	syncIndexDaily: (days = 365) =>
		request<{ status: string; index_count: number; rows_written: number; custom_coverage?: DailySourceCoverage | null }>(
			`/api/index/sync_daily?days=${days}`,
			{ method: 'POST' },
		),
	syncSymbol: (symbol: string, days = 250) =>
		request<{ symbol: string; rows_written: number }>(
			`/api/kline/sync?symbol=${encodeURIComponent(symbol)}&days=${days}`,
			{ method: 'POST' },
		),
	syncMinute: (days?: number, extend?: boolean) =>
		request<{ status: string; job_id: string }>('/api/kline/sync_minute', {
			method: 'POST',
			body: JSON.stringify({ ...(days ? { days } : {}), ...(extend ? { extend: true } : {}) }),
		}),
	// 按日期范围补分钟 K (上游 v0.4.2 新增)。与 syncMinute 的「最近 N 天」互补:
	// 复用同一端点, 但传 start_date/end_date; quiet 由调用方 (MinuteSyncConfig) 自行汇总提示。
	syncMinuteRange: (startDate: string, endDate: string) =>
		request<{ status: string; job_id: string }>('/api/kline/sync_minute', {
			method: 'POST',
			body: JSON.stringify({ start_date: startDate, end_date: endDate }),
			quiet: true,
		}),
	syncMinuteSingle: (symbol: string, days?: number) =>
		request<{ status: string; symbol: string; rows: number }>('/api/kline/sync_minute_single', {
			method: 'POST',
			body: JSON.stringify({ symbol, ...(days != null ? { days } : {}) }),
		}),
	reloadMinuteDay: (date: string, symbols: string[]) =>
		request<{ status: string; job_id: string }>('/api/kline/reload_minute_day', {
			method: 'POST',
			body: JSON.stringify({ date, symbols }),
		}),
	repairMinuteGaps: (targets: Pick<MinuteGapRow, 'symbol' | 'date'>[] | string[], asset_type: 'stock' | 'etf' = 'stock') =>
		request<{ status: string; job_id: string }>('/api/kline/repair_minute_gaps', {
			method: 'POST',
			body: JSON.stringify(typeof targets[0] === 'string' ? { symbols: targets, asset_type } : { targets, asset_type }),
		}),
	clearMinute: (asset_type: 'stock' | 'etf' = 'stock') =>
		request<{ status: string; removed: number }>('/api/kline/clear_minute', {
			method: 'POST',
			body: JSON.stringify({ confirm: true, asset_type }),
		}),
	migrateMinuteToRaw: () =>
		request<MinuteMigrateResult>('/api/kline/minute-migrate', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),
	etfSyncStatus: () => request<EtfSyncStatus>('/api/data/etf-sync'),
	saveEtfSync: (config: EtfSyncConfig) => request<EtfSyncStatus>('/api/data/etf-sync', {
		method: 'PUT', body: JSON.stringify(config),
	}),
	runEtfSync: (task: EtfSyncTask, start?: string, end?: string) =>
		request<{ job_id: string }>('/api/data/etf-sync/run', {
			method: 'POST', body: JSON.stringify({ task, start, end }),
		}),
	importEtfDepth: (file: File) => {
		const body = new FormData()
		body.append('file', file)
		return request<{ added: number; days: number; skipped: number }>('/api/data/etf-sync/import', {
			method: 'POST', body, timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		})
	},
	extendEtfHistory: (range: { value: number; unit: 'month' | 'year' } | { start_date: string } | { full_history: true }) =>
		request<{ status: string; job_id: string }>('/api/kline/extend_history', {
			method: 'POST',
			body: JSON.stringify({ asset_type: 'etf', ...range }),
		}),
	extendHistory: (value: number, unit: 'day' | 'month' | 'year') =>
		request<{ status: string; job_id: string }>('/api/kline/extend_history', {
			method: 'POST',
			body: JSON.stringify({ value, unit }),
		}),
	repairDaily: (startDate: string) =>
		request<{ status: string; job_id: string }>('/api/kline/repair_daily', {
			method: 'POST',
			body: JSON.stringify({ start_date: startDate }),
		}),
	// P1-12 layer3: 备源重跑 — 批量任务硬失败标的的清单/重跑/忽略
	rerunManifest: () =>
		request<RerunManifest>('/api/kline/rerun_manifest'),
	rerunWithBackup: (dataset: RerunDataset) =>
		request<{ status: string; job_id: string }>('/api/kline/rerun_with_backup', {
			method: 'POST',
			body: JSON.stringify({ dataset }),
		}),
	clearRerunManifest: (dataset: RerunDataset) =>
		request<{ status: string; dataset: string }>('/api/kline/rerun_manifest/clear', {
			method: 'POST',
			body: JSON.stringify({ dataset }),
		}),
	rebuildEnriched: () =>
		request<{ status: string; job_id: string }>('/api/kline/rebuild_enriched', {
			method: 'POST',
		}),

	watchlistList: () => request<{ symbols: WatchlistEntry[] }>('/api/watchlist'),
	watchlistAdd: (symbol: string, note = '', groupId?: string | null) =>
		request<{ symbols: WatchlistEntry[] }>('/api/watchlist', {
			method: 'POST',
			body: JSON.stringify({ symbol, note, group_id: groupId ?? null }),
		}),
	watchlistBatchAdd: (symbols: string[], note = '', groupId?: string | null, groupIds?: string[]) =>
		request<{ symbols: WatchlistEntry[]; added: number }>('/api/watchlist/batch', {
			method: 'POST',
			body: JSON.stringify({
				symbols,
				note,
				group_id: groupId ?? null,
				group_ids: groupIds?.length ? groupIds : null,
			}),
		}),
	watchlistGroups: () =>
		request<{ groups: WatchlistGroup[] }>('/api/watchlist/groups'),
	watchlistGroupCreate: (name: string, color: WatchlistGroupColor) =>
		request<{ groups: WatchlistGroup[]; group: WatchlistGroup }>('/api/watchlist/groups', {
			method: 'POST',
			body: JSON.stringify({ name, color }),
		}),
	watchlistGroupRename: (groupId: string, name: string, color: WatchlistGroupColor) =>
		request<{ groups: WatchlistGroup[] }>(
			`/api/watchlist/groups/${encodeURIComponent(groupId)}`,
			{ method: 'PUT', body: JSON.stringify({ name, color }) },
		),
	watchlistGroupReorder: (orderedIds: string[]) =>
		request<{ groups: WatchlistGroup[] }>('/api/watchlist/groups/reorder', {
			method: 'PUT',
			body: JSON.stringify({ ordered_ids: orderedIds }),
		}),
	watchlistGroupDelete: (groupId: string) =>
		request<{ groups: WatchlistGroup[]; symbols: WatchlistEntry[] }>(
			`/api/watchlist/groups/${encodeURIComponent(groupId)}`,
			{ method: 'DELETE' },
		),
	watchlistGroupClear: (groupId: string) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/groups/${encodeURIComponent(groupId)}/clear`,
			{ method: 'POST' },
		),
	watchlistSetGroup: (symbol: string, groupId: string | null) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/${encodeURIComponent(symbol)}/group`,
			{ method: 'PUT', body: JSON.stringify({ group_id: groupId }) },
		),
	watchlistGroupTransfer: (source: string, target: string, symbols: string[], action: 'move' | 'copy') =>
		request<{ symbols: WatchlistEntry[]; changed: number }>(
			`/api/watchlist/groups/${encodeURIComponent(source)}/transfer`,
			{ method: 'POST', body: JSON.stringify({ target_group_id: target, symbols, action }), quiet: true },
		),
	watchlistGroupAddMember: (groupId: string, symbol: string) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(symbol)}`,
			{ method: 'POST' },
		),
	watchlistGroupRemoveMember: (groupId: string, symbol: string) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(symbol)}`,
			{ method: 'DELETE' },
		),
	watchlistOcrStatus: () =>
		request<{ provider: string; available: boolean }>('/api/watchlist/ocr-status'),
	watchlistImportImage: (file: File, signal?: AbortSignal, quiet = false) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<WatchlistImportResult>('/api/watchlist/import-image', {
			method: 'POST',
			body: fd,
			signal,
			quiet,
		})
	},
	watchlistImportCsv: (file: File, signal?: AbortSignal, quiet = false) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<WatchlistImportResult>('/api/watchlist/import-csv', {
			method: 'POST',
			body: fd,
			signal,
			quiet,
		})
	},
	/** 通达信板块文件（.blk/.ebk）导入：只解析不写库，返回候选清单 + 建议分组名（取文件名主干）。 */
	watchlistImportBlk: (file: File, signal?: AbortSignal, quiet = false) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<WatchlistImportResult>('/api/watchlist/import-blk', {
			method: 'POST',
			body: fd,
			signal,
			quiet,
		})
	},
	watchlistImportCodes: (text: string, signal?: AbortSignal) =>
		request<WatchlistImportResult>('/api/watchlist/import-codes', {
			method: 'POST',
			body: JSON.stringify({ text }),
			signal,
		}),
	watchlistRemove: (symbol: string) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/${encodeURIComponent(symbol)}`,
			{ method: 'DELETE' },
		),
	watchlistMoveToTop: (symbol: string) =>
		request<{ symbols: WatchlistEntry[] }>(
			`/api/watchlist/${encodeURIComponent(symbol)}/top`,
			{ method: 'POST' },
		),
	watchlistClear: () =>
		request<{ removed: number }>('/api/watchlist', { method: 'DELETE' }),
	watchlistQuotes: () => request<{ quotes: Quote[] }>('/api/watchlist/quotes'),
	watchlistEnriched: (extColumns?: string, includeEvents = false) =>
		request<{
			rows: any[]
			as_of: string | null
			elapsed_ms: number
			/** 按资产类型的行情日期 (ISO); 缺失 (旧后端) 时前端按不新鲜处理 */
			dates?: { stock: string | null; etf: string | null; index: string | null; hk?: string | null }
		}>(`/api/watchlist/enriched${listQuoteParams(extColumns, includeEvents)}`),
	watchlistPrepare: (symbols: string[]) => request<{ results: WatchlistPrepareResult[] }>(
		'/api/watchlist/prepare',
		{ method: 'POST', body: JSON.stringify({ symbols }), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS, quiet: true },
	),
	dataVersions: () => request<{ versions: Record<string, string> }>('/api/intraday/data-versions', { quiet: true }),

	screenerTradingDates: (assetType: 'stock' | 'etf') =>
		request<{ available_dates: string[]; holiday_dates: string[] }>(`/api/screener/trading-dates?asset_type=${assetType}`, { quiet: true }),
	// timeframe='all' 时不传参数 → 后端不过滤周期, 返回日线+分钟合并列表
	screenerStrategies: async (assetType?: 'stock' | 'etf' | 'index', timeframe: '1d' | '1m' | 'all' = '1d') => {
		const data = await request<{
			strategies: StrategyDetail[]
			load_errors?: StrategyLoadError[]
			legacy_migration?: { seeded_signals?: number; seeded_strategies?: number; archived_files?: string[] }
		}>(
			`/api/strategies?${assetType ? `asset_type=${assetType}&` : ''}${timeframe !== 'all' ? `timeframe=${timeframe}` : ''}`,
		)
		return { presets: data.strategies, load_errors: data.load_errors, legacy_migration: data.legacy_migration }
	},
	screenerResultExt: (symbols: string[], asOf: string, extColumns: string) =>
		request<{ values: Record<string, Record<string, unknown>> }>('/api/screener/result-ext', {
			method: 'POST', body: JSON.stringify({ symbols, as_of: asOf, ext_columns: extColumns }), quiet: true,
		}),
	screenerRunPreset: (strategy_id: string, pool?: string[], asOf?: string, extColumns?: string, assetType: 'stock' | 'etf' = 'stock', timeframe: '1d' | '1m' = '1d', ensure = false) =>
		request<ScreenerResult>('/api/screener/run_preset', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify({
				strategy_id,
				pool,
				as_of: asOf ?? null,
				ext_columns: extColumns || null,
				asset_type: assetType,
				timeframe,
				ensure
			}),
		}),
	screenerRunCustom: (conditions: string[], orderBy?: string, limit = 30, pool?: string[], extColumns?: string, assetType: 'stock' | 'etf' = 'stock') =>
		request<ScreenerResult>('/api/screener/run', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify({
				conditions,
				order_by: orderBy,
				limit,
				pool,
				ext_columns: extColumns || null,
				asset_type: assetType
			}),
		}),
	screenerRunAll: (asOf?: string, strategyIds?: string[], assetType: 'stock' | 'etf' = 'stock', timeframe: '1d' | '1m' = '1d', ensure = false) =>
		request<ScreenerRunAllSummary>(
			'/api/screener/run_all', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify({
				as_of: asOf ?? null,
				strategy_ids: strategyIds ?? null,
				asset_type: assetType,
				timeframe,
				summary_only: true,
				ensure
			})
		},
		),
	screenerCachedSummary: (taskId?: string, asOf?: string, strategyIds?: string) => {
		const params = new URLSearchParams()
		if (taskId) params.set('task_id', taskId)
		if (asOf) params.set('as_of', asOf)
		if (strategyIds !== undefined) params.set('strategy_ids', strategyIds)
		return request<ScreenerCachedSummary>(`/api/screener/cached-summary${params.size ? `?${params}` : ''}`)
	},
	screenerCachedResult: (strategyId: string, extColumns?: string, includeEvents = false, asOf?: string, strategyIds?: string) =>
		request<ScreenerCachedResult>(
			`/api/screener/cached-result/${encodeURIComponent(strategyId)}${listQuoteParams(extColumns, includeEvents, asOf, strategyIds)}`,
		),
	screenerCached: (extColumns?: string, includeEvents = false, asOf?: string, strategyIds?: string) =>
		request<{
			as_of: string | null;
			results: Record<string, { total: number; as_of: string; rows: any[] }>;
			today_ever_matched: Record<string, string[]> | null;
			today_ever_rows: Record<string, Record<string, any>> | null;
			updated_at: number | null
		}>(`/api/screener/cached${listQuoteParams(extColumns, includeEvents, asOf, strategyIds)}`),
	// 全市场轻量行情快照 (概念/行业板块页、维度成分股弹窗)。
	// 🔴 market 是**必填**参数: 缺省值会让 `queryFn: api.marketSnapshot` 这种直接把
	// 函数交给 react-query 的写法把 QueryFunctionContext 当 market 传进去 (静默变成
	// 非法 market → 后端 400)。必填 + 无默认值让每个调用点都必须显式回答「哪个市场」。
	marketSnapshot: (market: Market) =>
		request<{ as_of: string | null; rows: MarketSnapshotRow[] }>(`/api/screener/market-snapshot?market=${market}`),
	overviewMarket: (asOf?: string) => request<OverviewMarket>(`/api/overview/market${asOf ? `?as_of=${asOf}` : ''}`),

	// 概念/行业涨幅轮动矩阵: 每列(日期)各自把所有维度成员按当天涨幅从高到低排序。
	// 🔴 market **必填且无默认值** (同 marketSnapshot): 缺省值会让「忘了传市场」静默
	// 变成按 A 股算, 港股页面渲染出 A 股概念矩阵 —— 那是串市场, 比报错难查得多。
	// level 传 undefined 表示不拆层 (用原始全路径名); A 股 1/2/3 级, 港股 1-4 级
	// (industry_path 四级路径, 缺值后端逐行回退扁平恒生行业)。
	rpsRotation: (days: number, kind: 'concept' | 'industry', level: number | undefined, market: Market) =>
		request<RpsRotationData>(`/api/rps/rotation?days=${days}&market=${market}&kind=${kind}${level ? `&level=${level}` : ''}`),

	// 市场环境(Regime)
	regimeHistory: (start?: string, end?: string, limit?: number) => {
		const params = new URLSearchParams()
		if (start) params.set('start', start)
		if (end) params.set('end', end)
		if (limit) params.set('limit', String(limit))
		const qs = params.toString()
		return request<RegimeHistory>(`/api/regime/history${qs ? `?${qs}` : ''}`)
	},
	regimeLatest: () => request<{ row: RegimeRow | null }>('/api/regime/latest'),
	regimeStates: (days = 60) => request<RegimeStates>(`/api/regime/states?days=${days}`),
	regimeCoverage: () => request<RegimeCoverage>('/api/regime/coverage'),
	regimeRecompute: (start?: string, end?: string) => {
		const params = new URLSearchParams()
		if (start) params.set('start', start)
		if (end) params.set('end', end)
		const qs = params.toString()
		// 补算需扫 enriched 全市场数据, 大区间耗时超过默认超时, 放宽到 5 分钟
		return request<{
			ok: boolean;
			computed: number;
			phase_days?: number;
			mainline_rows?: number
		}>(`/api/regime/recompute${qs ? `?${qs}` : ''}`, { method: 'POST', timeoutMs: 300_000 })
	},
	regimePhases: (start?: string, end?: string) => {
		const params = new URLSearchParams()
		if (start) params.set('start', start)
		if (end) params.set('end', end)
		const qs = params.toString()
		return request<PhaseSegments>(`/api/regime/phases${qs ? `?${qs}` : ''}`)
	},
	regimeMainline: (start?: string, end?: string, top = 10, kind: 'concept' | 'industry' = 'concept') => {
		const params = new URLSearchParams({ top: String(top), kind })
		if (start) params.set('start', start)
		if (end) params.set('end', end)
		return request<MainlineResult>(`/api/regime/mainline?${params.toString()}`)
	},
	regimeMainlineRecompute: () =>
		request<{ ok: boolean; rows: number }>('/api/regime/mainline/recompute', { method: 'POST' }),
	mainlineFilterUpdate: (payload: {
		min_members?: number;
		max_members?: number;
		blacklist?: string[];
		exclude_st?: boolean
	}) =>
		request<MainlineFilter>('/api/settings/preferences/mainline-filter', {
			method: 'PUT',
			body: JSON.stringify(payload),
		}),

	/** 情绪评分口径: 当前配置 + 出厂默认 (表单完全由返回值渲染, 前端不硬编码权重) */
	emotionScoreConfig: () =>
		request<EmotionScoreConfigPayload>('/api/settings/emotion-score/config'),

	/** 保存情绪评分口径; config 传 null = 恢复出厂口径 */
	emotionScoreConfigUpdate: (config: EmotionScoreConfig | null) =>
		request<EmotionScoreConfigPayload>('/api/settings/emotion-score/config', {
			method: 'PUT',
			body: JSON.stringify({ config }),
		}),

	limitLadder: (asOf?: string, extColumns?: string, direction?: 'up' | 'down') => {
		const params = new URLSearchParams()
		if (asOf) params.set('as_of', asOf)
		if (extColumns) params.set('ext_columns', extColumns)
		if (direction === 'down') params.set('direction', 'down')
		const qs = params.toString()
		return request<LimitLadderResult>(
			`/api/screener/limit-ladder${qs ? `?${qs}` : ''}`,
		)
	},

	backtestStatus: () => request<{ available: boolean }>('/api/backtest/status'),

	/** 策略/因子候选 (回测报告的持久化摘要, 模拟盘对比用) */
	backtestCandidates: () =>
		request<{ items: BacktestCandidate[] }>('/api/backtest/candidates'),

	backtestRun: (payload: {
		symbols: string[]
		entries: string[]
		exits: string[]
		start?: string
		end?: string
		stop_loss_pct?: number
		max_hold_days?: number
		matching?: 'close_t' | 'open_t' | 'open_t+1'
		asset_type?: 'stock' | 'etf' | 'index'
	}) =>
		request<BacktestResult>('/api/backtest/run', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify(payload),
		}),

	factorColumns: () =>
		request<{ columns: FactorColumn[] }>('/api/backtest/factor/columns'),
	factorColumnsFor: (assetType: 'stock' | 'etf') =>
		request<{ columns: FactorColumn[] }>(`/api/backtest/factor/columns?asset_type=${assetType}`),

	factorLibrary: (assetType?: 'stock' | 'etf') =>
		request<{ factors: FactorLibraryItem[] }>(
			`/api/factors${assetType ? `?asset_type=${assetType}` : ''}`,
		),

	/** P1-17: lang 决定后端用哪套编译器 (dsl/python/tdx); 缺省 dsl 保持老调用方行为 */
	factorValidate: (formula: string, lang: FactorLang = 'dsl') =>
		request<FactorValidateResponse>('/api/factors/validate', {
			method: 'POST',
			body: JSON.stringify({ formula, lang }),
		}),

	factorTrial: (payload: { formula: string; asset_type?: 'stock' | 'etf'; days?: number; lang?: FactorLang }) =>
		request<FactorTrialResponse>('/api/factors/trial', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	/** 通达信兼容表 + 公式模板 (P1-17 第 4 批); 纯静态元数据, 与行情无关 */
	factorTdxMeta: () => request<FactorTdxMeta>('/api/factors/tdx/meta'),

	factorCustomCreate: (payload: {
		id?: string
		label: string
		group?: string
		formula: string
		description?: string
		direction?: 'high' | 'low' | 'none'
		/** 公式语言; 不传后端按 dsl (P1-17) */
		lang?: FactorLang
	}) =>
		request<{ ok: boolean; id: string; version: number }>('/api/factors/custom', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	factorCustomUpdate: (factorId: string, payload: {
		label: string
		group?: string
		formula: string
		description?: string
		direction?: 'high' | 'low' | 'none'
		/** 改档位会连公式一起重验; 不传则保持已存档位 (P1-17) */
		lang?: FactorLang
	}) =>
		request<{ ok: boolean; id: string; version: number; status: string }>(
			`/api/factors/custom/${encodeURIComponent(factorId)}/update`,
			{ method: 'POST', body: JSON.stringify(payload) },
		),

	factorCompositeCreate: (payload: {
		id?: string
		label: string
		group?: string
		members: Record<string, number>
		description?: string
		direction?: 'high' | 'low' | 'none'
	}) =>
		request<{ ok: boolean; id: string; version: number }>('/api/factors/composite', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	factorDelete: (factorId: string, force = false) =>
		request<{ ok: boolean; id: string; removed_references?: string[] }>(
			`/api/factors/custom/${encodeURIComponent(factorId)}${force ? '?force=true' : ''}`,
			{ method: 'DELETE', quiet: true },
		),

	factorSetStatus: (factorId: string, status: 'draft' | 'active' | 'watch' | 'retired') =>
		request<{ ok: boolean; id: string; status: string }>(
			`/api/factors/custom/${encodeURIComponent(factorId)}/status`,
			{ method: 'POST', body: JSON.stringify({ status }) },
		),

	factorSetGroup: (factorId: string, group: string) =>
		request<{ ok: boolean; id: string; group: string }>(
			`/api/factors/custom/${encodeURIComponent(factorId)}/group`,
			{ method: 'POST', body: JSON.stringify({ group }) },
		),

	/** 归档/恢复因子 (可逆): 只改标记位, 不注销注册表 */
	factorArchive: (factorId: string, archived: boolean) =>
		request<{ ok: boolean; id: string; archived: boolean }>(
			`/api/factors/custom/${encodeURIComponent(factorId)}/${archived ? 'archive' : 'unarchive'}`,
			{ method: 'POST' },
		),

	factorRun: (payload: {
		factor_name: string
		symbols?: string[] | null
		start?: string | null
		end?: string | null
		n_groups?: number
		rebalance?: 'daily' | 'weekly' | 'monthly'
		weight?: 'equal' | 'factor_weight'
		fees_pct?: number
		slippage_bps?: number
		asset_type?: 'stock' | 'etf' | 'index'
	}) =>
		request<FactorBacktestResult>('/api/backtest/factor/run', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify(payload),
		}),

	factorBatch: (payload: {
		factor_names: string[]
		symbols?: string[] | null
		start?: string | null
		end?: string | null
		n_groups?: number
		rebalance?: 'daily' | 'weekly' | 'monthly'
		weight?: 'equal' | 'factor_weight'
		fees_pct?: number
		slippage_bps?: number
		asset_type?: 'stock' | 'etf' | 'index'
	}, signal?: AbortSignal) =>
		request<FactorBatchResult>('/api/backtest/factor/batch', {
			method: 'POST',
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
			body: JSON.stringify(payload),
			// 调用方持有 signal (界面「取消」按钮) 时由其自行中止, 跳过默认超时
			...(signal ? { signal } : {}),
		}),

	miningLockStatus: () =>
		request<MiningLockStatus>('/api/backtest/mining/lock', { quiet: true }),

	miningRecoverLock: () =>
		request<MiningLockStatus>('/api/backtest/mining/lock/recover', { method: 'POST', quiet: true }),

	miningForceReleaseLock: (expectedPid?: number) =>
		request<{ released: boolean; terminated_pid: number; reacquired: boolean }>(
			'/api/backtest/mining/lock/force-release', {
			method: 'POST', quiet: true,
			...(expectedPid == null ? {} : { body: JSON.stringify({ expected_pid: expectedPid }) }),
		},
		),

	miningRuns: () =>
		request<{ items: MiningRun[] }>('/api/backtest/mining/runs'),

	miningAvailability: (params: {
		assetType: 'stock' | 'etf'
		budgetProfile: MiningBudgetProfile
		start?: string
		end?: string
	}) => {
		const query = new URLSearchParams({
			asset_type: params.assetType,
			budget_profile: params.budgetProfile,
		})
		if (params.start) query.set('start', params.start)
		if (params.end) query.set('end', params.end)
		return request<MiningAvailability>(`/api/backtest/mining/availability?${query}`, {
			quiet: true,
		})
	},

	miningRun: (runId: string) =>
		request<MiningRun>(`/api/backtest/mining/runs/${encodeURIComponent(runId)}`),

	miningAutoStart: (payload: MiningAutoStartPayload) =>
		request<MiningAutoStartResponse>('/api/backtest/mining/auto', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	miningStart: (payload: MiningRequestV1) =>
		request<MiningRun>('/api/backtest/mining/runs', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	miningResult: (runId: string) =>
		request<MiningResult>(`/api/backtest/mining/runs/${encodeURIComponent(runId)}/result`),

	miningCancel: (runId: string) =>
		request<MiningRun>(`/api/backtest/mining/runs/${encodeURIComponent(runId)}/cancel`, {
			method: 'POST',
		}),

	miningPromote: (runId: string, signature: string) =>
		request<ResearchCandidate>(
			`/api/backtest/mining/runs/${encodeURIComponent(runId)}/candidates/${encodeURIComponent(signature)}/promote`,
			{ method: 'POST' },
		),

	miningPublish: (runId: string, signature: string) =>
		request<{ ok: boolean; strategy_id: string }>(
			`/api/backtest/mining/runs/${encodeURIComponent(runId)}/candidates/${encodeURIComponent(signature)}/publish`,
			{ method: 'POST' },
		),

	miningConfig: () =>
		request<MiningScheduleConfig>('/api/backtest/mining/config'),

	updateMiningConfig: (payload: Partial<MiningScheduleConfig>) =>
		request<MiningScheduleConfig>('/api/backtest/mining/config', {
			method: 'PATCH',
			body: JSON.stringify(payload),
		}),

	// ===== Factor evolution (P2-22a) =====
	evolutionRuns: (limit = 30) =>
		request<{ items: EvolutionRun[] }>(`/api/evolution/runs?limit=${limit}`),

	evolutionRun: (runId: string) =>
		request<EvolutionRun>(`/api/evolution/runs/${encodeURIComponent(runId)}`),

	evolutionStart: (payload: EvolutionStartPayload) =>
		request<EvolutionRun>('/api/evolution/runs', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	evolutionCancel: (runId: string) =>
		request<EvolutionRun>(`/api/evolution/runs/${encodeURIComponent(runId)}/cancel`, {
			method: 'POST',
		}),

	evolutionPublish: (runId: string, index: number, payload: { label?: string; description?: string } = {}) =>
		request<{ ok: boolean; id: string; version: number; label: string }>(
			`/api/evolution/runs/${encodeURIComponent(runId)}/survivors/${index}/publish`,
			{ method: 'POST', body: JSON.stringify(payload) },
		),

	// ===== ML train (P1) =====
	mlTrainRuns: (limit = 30) =>
		request<{ items: MlTrainRun[] }>(`/api/ml/runs?limit=${limit}`),

	mlTrainRun: (runId: string) =>
		request<MlTrainRun>(`/api/ml/runs/${encodeURIComponent(runId)}`),

	mlTrainStart: (payload: MlTrainStartPayload) =>
		request<MlTrainRun>('/api/ml/runs', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	mlTrainCancel: (runId: string) =>
		request<MlTrainRun>(`/api/ml/runs/${encodeURIComponent(runId)}/cancel`, {
			method: 'POST',
		}),

	mlTrainPublish: (runId: string, payload: { label?: string; description?: string } = {}) =>
		request<{ ok: boolean; id: string; version: number; label: string }>(
			`/api/ml/runs/${encodeURIComponent(runId)}/publish`,
			{ method: 'POST', body: JSON.stringify(payload) },
		),

	// ===== ML predict (P2) =====
	mlPredictRuns: (limit = 30) =>
		request<{ items: MlPredictRun[] }>(`/api/ml/predictions?limit=${limit}`),

	mlPredictRun: (runId: string) =>
		request<MlPredictRun>(`/api/ml/predictions/${encodeURIComponent(runId)}`),

	mlPredictStart: (payload: MlPredictStartPayload) =>
		request<MlPredictRun>('/api/ml/predictions', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	mlPredictCancel: (runId: string) =>
		request<MlPredictRun>(`/api/ml/predictions/${encodeURIComponent(runId)}/cancel`, {
			method: 'POST',
		}),

	// ===== ML monitor (P3) =====
	mlMonitorRuns: (limit = 30) =>
		request<{ items: MlMonitorRun[] }>(`/api/ml/monitor/runs?limit=${limit}`),

	mlMonitorRun: (runId: string) =>
		request<MlMonitorRun>(`/api/ml/monitor/runs/${encodeURIComponent(runId)}`),

	mlMonitorStart: (payload: { force?: boolean } = {}) =>
		request<MlMonitorRun>('/api/ml/monitor/runs', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	mlMonitorCancel: (runId: string) =>
		request<MlMonitorRun>(`/api/ml/monitor/runs/${encodeURIComponent(runId)}/cancel`, {
			method: 'POST',
		}),

	mlFactorProfile: (factorId: string) =>
		request<MlFactorProfile>(`/api/ml/factors/${encodeURIComponent(factorId)}/profile`),

	researchCandidates: () =>
		request<{ items: ResearchCandidate[] }>('/api/backtest/candidates'),

	researchCandidateCreate: (payload: ResearchCandidateCreate) =>
		request<ResearchCandidate>('/api/backtest/candidates', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	researchCandidateUpdate: (
		id: string,
		payload: { name?: string; status?: ResearchCandidateStatus },
	) =>
		request<ResearchCandidate>(`/api/backtest/candidates/${encodeURIComponent(id)}`, {
			method: 'PATCH',
			body: JSON.stringify(payload),
		}),

	researchCandidateDelete: (id: string) =>
		request<{ ok: boolean }>(`/api/backtest/candidates/${encodeURIComponent(id)}`, {
			method: 'DELETE',
		}),

	strategyBacktestEvidence: (runId: string) =>
		request<BacktestEvidence>(`/api/backtest/strategy/runs/${encodeURIComponent(runId)}/evidence`),

	strategyBacktestRun: (payload: {
		strategy_id: string
		symbols?: string[] | null
		start?: string | null
		end?: string | null
		params?: Record<string, any> | null
		overrides?: Record<string, any> | null
		matching?: 'close_t' | 'open_t' | 'open_t+1'
		entry_fill?: 'close_t' | 'open_t+1' | null
		exit_fill?: 'close_t' | 'open_t+1' | 'signal_next_minute' | null
		fees_pct?: number
		commission_pct?: number
		stamp_tax_pct?: number
		slippage_bps?: number
		max_positions?: number
		initial_capital?: number
		position_sizing?: 'equal' | 'score_weight' | 'policy'
		position_policy?: string | null
		position_policy_params?: Record<string, number | boolean | string> | null
		asset_type?: 'stock' | 'etf' | 'index'
		minute_fill?: boolean
		price_basis?: BacktestPriceBasis
		audit_future_leak?: boolean
	}) =>
		request<StrategyBacktestResult>('/api/backtest/strategy/run', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),
	positionPolicyList: () => request<{
		policies: PositionPolicyInfo[]
		errors: Record<string, string>
	}>('/api/backtest/position-policies'),
	positionPolicyTemplates: () => request<{ templates: PositionPolicyTemplate[] }>(
		'/api/backtest/position-policies/templates',
	),
	positionPolicyGet: (id: string) => request<{ id: string; meta: PositionPolicyMeta; code: string }>(
		`/api/backtest/position-policies/${id}`,
	),
	positionPolicyPreview: (id: string, params: PositionPolicyValues) =>
		request<{ weights: number[]; budget_scale: number }>(
			`/api/backtest/position-policies/${encodeURIComponent(id)}/preview`,
			{ method: 'POST', body: JSON.stringify(params), quiet: true },
	),
	positionPolicyValidate: (payload: PositionPolicySavePayload) => request<{
		ok: boolean
		issues: string[]
		smoke: { weights: number[]; budget_scale: number } | null
	}>('/api/backtest/position-policies/validate', {
		method: 'POST',
		body: JSON.stringify(payload),
	}),
	positionPolicySave: (payload: PositionPolicySavePayload) => request<{ ok: boolean; id: string; issues: string[] }>(
		'/api/backtest/position-policies', {
		method: 'POST',
		body: JSON.stringify(payload),
	},
	),
	positionPolicyDelete: (id: string) => request<{ ok: boolean }>(
		`/api/backtest/position-policies/${id}`, { method: 'DELETE' },
	),

	pipelineRun: () => request<{ job_id: string; reused: boolean }>(
		'/api/pipeline/run', { method: 'POST' },
	),
	/** 独立同步除权因子 (全历史 + 受影响个股 enriched 局部重算), 与管道共用任务槽 */
	pipelineAdjFactorRun: () => request<{ job_id: string; reused: boolean }>(
		'/api/pipeline/adj-factor/run', { method: 'POST' },
	),
	pipelineJob: (id: string) => request<PipelineJob>(`/api/pipeline/jobs/${id}`),
	/** 手动停止一个 running/pending 的同步任务 (协作式: 当前分块完成后线程自行退出) */
	pipelineJobCancel: (id: string) =>
		request<{ cancelled: string }>(`/api/pipeline/jobs/${id}/cancel`, { method: 'POST' }),
	pipelineJobs: (limit = 20) =>
		request<{ active_id: string | null; jobs: PipelineJobSummary[] }>(
			`/api/pipeline/jobs?limit=${limit}`,
		),

	dataStatus: () => request<DataStatus>('/api/data/status'),
	dataIntegrity: () => request<{
		report: IntegrityReport | null
		blocking_assets?: IntegrityAsset[]
		pending_issues?: IntegrityReport['issues']
		data_revisions?: DailyDataRevisions
	}>('/api/data/integrity'),
	scanDataIntegrity: (lookbackDays: number, assetTypes: IntegrityAsset[]) =>
		request<{ job_id: string }>('/api/data/integrity/scan', {
			method: 'POST', body: JSON.stringify({ lookback_days: lookbackDays, asset_types: assetTypes }),
		}),
	repairDataIntegrity: (reportId: string, includeHistory = false) =>
		request<{ job_id: string }>('/api/data/integrity/repair', {
			method: 'POST', body: JSON.stringify({ report_id: reportId, include_history: includeHistory }),
		}),
	dataClear: () => request<{ deleted_files: number }>('/api/data/clear', { method: 'POST' }),
	refreshCache: () => request<{ ok: boolean }>('/api/data/refresh-cache', { method: 'POST' }),
	enrichedSchema: (table: string) => request<EnrichedField[]>(`/api/data/schema/${table}`),

	testEndpoint: (url: string, rounds?: number) =>
		request<{
			ok: boolean
			url: string
			rounds: number
			success: number
			median_ms: number | null
			min_ms?: number | null
			max_ms?: number | null
			/** 兼容旧字段,等于 median_ms */
			latency_ms?: number | null
			error?: string
		}>(
			'/api/settings/test_endpoint', {
			method: 'POST',
			body: JSON.stringify({ url, rounds }),
		},
		),

	// 端点发现 —— 后端代理拉取 tickflow.org/endpoints.json(前端无法跨域直连)
	listEndpoints: () =>
		request<EndpointManifest>('/api/settings/endpoints'),

	switchEndpoint: (url: string) =>
		request<{ ok: boolean; current_endpoint: string; error?: string }>(
			'/api/settings/switch_endpoint', {
			method: 'POST',
			body: JSON.stringify({ url }),
		},
		),

	// ===== 扩展数据 =====
	extDataList: () =>
		request<{ items: ExtDataConfig[] }>('/api/ext-data'),

	extDataCollectors: () =>
		request<{ items: ExtCollectorItem[] }>('/api/ext-data/collectors'),

	/**
	 * 跨扩展调用已注册后端扩展路由 (`/api/extensions/<extensionId>/<path>`),
	 * 供源码扩展与运行时 Page Pack 通过 `ctx.api` 复用同源鉴权、超时与错误处理。
	 */
	extensionRequest: <T = unknown>(extensionId: string, path: string, init?: RequestOptions) => {
		if (!/^[a-z0-9]+(?:[._-][a-z0-9]+)*$/.test(extensionId)) {
			return Promise.reject(new ApiError(`非法扩展 ID: ${extensionId}`, 400))
		}
		const cleanPath = path.replace(/^\/+/, '')
		if (!cleanPath || cleanPath.includes('..') || /^[a-z]+:/i.test(cleanPath)) {
			return Promise.reject(new ApiError(`非法扩展路径: ${path}`, 400))
		}
		return request<T>(`/api/extensions/${encodeURIComponent(extensionId)}/${cleanPath}`, init)
	},

	extDataRows: (id: string, opts?: { date?: string; limit?: number; columns?: string[] }) => {
		const qs = new URLSearchParams()
		if (opts?.date) qs.set('date', opts.date)
		if (opts?.limit) qs.set('limit', String(opts.limit))
		if (opts?.columns?.length) qs.set('columns', opts.columns.join(','))
		const suffix = qs.toString()
		return request<ExtDataRowsResult>(`/api/ext-data/${encodeURIComponent(id)}/rows${suffix ? `?${suffix}` : ''}`)
	},

	dimensionMembers: (id: string, opts: { field: string; value: string; date?: string; limit?: number }) => {
		const qs = new URLSearchParams({ field: opts.field, value: opts.value })
		if (opts.date) qs.set('date', opts.date)
		if (opts.limit) qs.set('limit', String(opts.limit))
		return request<DimensionMembersResult>(`/api/ext-data/${encodeURIComponent(id)}/dimension-members?${qs.toString()}`)
	},

	// ===== 板块切换 (盘中轮动) =====
	// 🔴 market 必填: 港股无分钟K源, 后端按 `HK_RULES.has_minute_bars` fail-closed
	// 返回 `{status:'no_data', reason:'no_minute_source'}`; 不传市场会让港股态静默
	// 拿到 A 股的分钟轮动 (串市场)。
	sectorRotation: (params: {
		kind: 'concept' | 'industry';
		market: Market;
		flow?: string;
		top?: number;
		bucket?: number;
		seriesNames?: string[];
		autoRows?: number;
		excludeSectors?: string[];
		sortBy?: 'activity' | 'score' | 'pct' | 'rank_change' | 'momentum' | 'flow'
	}) => {
		const query = new URLSearchParams({ kind: params.kind, market: params.market })
		if (params.flow) query.set('flow', params.flow)
		if (params.top != null) query.set('top', String(params.top))
		if (params.bucket != null) query.set('bucket', String(params.bucket))
		if (params.seriesNames?.length) query.set('series_names', JSON.stringify(params.seriesNames))
		// autoRows/excludeSectors/sortBy 仅自动模式生效; excludeSectors 传空数组 = 清空名称过滤
		if (params.autoRows != null) query.set('auto_rows', String(params.autoRows))
		if (params.excludeSectors != null) query.set('exclude_sectors', JSON.stringify(params.excludeSectors))
		if (params.sortBy) query.set('sort_by', params.sortBy)
		return request<SectorRotation>(`/api/sector-rotation?${query}`)
	},

	dimensionIntraday: (id: string, opts: { field: string; value: string; date?: string }) => {
		const qs = new URLSearchParams({ field: opts.field, value: opts.value })
		if (opts.date) qs.set('date', opts.date)
		return request<DimensionIntradayResult>(`/api/ext-data/${encodeURIComponent(id)}/dimension-intraday?${qs.toString()}`)
	},

	analysisMenus: () =>
		request<{ items: AnalysisMenu[] }>('/api/analysis-menus'),

	// ===== 页面插件 (运行时扩展页面, 见 docs/page-sdk.md) =====
	extPagesList: () =>
		request<RuntimePagePack[]>('/api/ext-pages'),

	extPagesUpload: (id: string, file: File) => {
		const fd = new FormData()
		fd.append('id', id)
		fd.append('file', file)
		return request<RuntimePagePack>('/api/ext-pages/upload', { method: 'POST', body: fd })
	},

	extPagesPutManifest: (id: string, body: { label: string; path: string; error: string }) =>
		request<RuntimePagePack>(`/api/ext-pages/${encodeURIComponent(id)}/manifest`, {
			method: 'PUT',
			body: JSON.stringify(body),
		}),

	extPagesPutEnabled: (id: string, enabled: boolean) =>
		request<RuntimePagePack>(`/api/ext-pages/${encodeURIComponent(id)}/enabled`, {
			method: 'PUT',
			body: JSON.stringify({ enabled }),
		}),

	extPagesDelete: (id: string) =>
		request<{ ok: boolean }>(`/api/ext-pages/${encodeURIComponent(id)}`, { method: 'DELETE' }),

	// ===== 源码导入: .tsx → 后端 esbuild 编译+契约适配 → 标准页面插件 =====
	// 编译可能耗时数秒 (全依赖自包含打包), 走计算型超时; 仅源码/桌面部署可用 (409)
	extPagesImportSource: (file: File, id?: string) => {
		const fd = new FormData()
		fd.append('file', file)
		if (id) fd.append('id', id)
		return request<RuntimePagePack>('/api/ext-pages/import-source', {
			method: 'POST',
			body: fd,
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		})
	},

	extPagesImportFromProject: (namespace: string) =>
		request<RuntimePagePack>('/api/ext-pages/import-source/from-project', {
			method: 'POST',
			body: JSON.stringify({ namespace }),
			timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
		}),

	extPagesSourceNamespaces: () =>
		request<string[]>('/api/ext-pages/import-source/namespaces'),

	// ===== 页面管理 — 源码扩展页删除 =====
	// 物理删除 frontend/src/custom/<ns>/; 后端先备份 zip 到 data/backups/pages/ 再删,
	// 返回备份文件名。仅源码部署可用 (Docker/桌面产物部署后端 409)。
	pageAdminDeleteSourceExtension: (namespace: string) =>
		request<{
			deleted: string;
			backup: string
		}>(`/api/pages-admin/source-extensions/${encodeURIComponent(namespace)}`, { method: 'DELETE' }),

	// 备份下载走浏览器原生下载 (同源 /api, dev 由 Vite 代理), 存到用户下载文件夹
	pageAdminBackupUrl: (filename: string) =>
		`/api/pages-admin/backups/${encodeURIComponent(filename)}`,

	// 配置备份 (切换设备迁移配置; 导出直链下载, 导入先 inspect 预览再 apply)
	// categories: 勾选的类别键 (后端 config_backup._CATEGORY_LABELS 的键);
	// 含 'secrets' 才导出/导入密钥, 不含则该类别跳过。
	configBackupExportUrl: (categoryKeys: readonly string[]) =>
		`/api/config-backup/export?categories=${encodeURIComponent(categoryKeys.join(','))}`,

	configBackupExport: async (categoryKeys: readonly string[]) => {
		const response = await request<Response>(api.configBackupExportUrl(categoryKeys), {
			responseType: 'response', timeoutMs: 120_000, quiet: true,
		})
		const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/i)?.[1]
		return { blob: await response.blob(), filename: filename ?? 'tsp-config-backup.zip' }
	},

	configBackupInspect: (file: File) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<ConfigBackupInspect>('/api/config-backup/inspect', {
			method: 'POST',
			body: fd,
		})
	},

	configBackupApply: (file: File, allowOverwrite: boolean, categoryKeys: readonly string[]) => {
		const fd = new FormData()
		fd.append('file', file)
		fd.append('allow_overwrite', allowOverwrite ? 'true' : 'false')
		fd.append('categories', categoryKeys.join(','))
		return request<ConfigBackupApplyResult>('/api/config-backup/apply', {
			method: 'POST',
			body: fd,
			timeoutMs: 120_000,
		})
	},

	// ── 统一定义目录 / 导入冒烟 (P4) ──
	resourcesList: () => request<{ items: TransferResource[] }>('/api/definitions/resources'),
	resourcesExportPreview: (resources: ResourceRef[], signal?: AbortSignal) =>
		request<ResourceTransferPreview>('/api/definitions/resources/export/preview', {
			method: 'POST', body: JSON.stringify({ resources }), signal, quiet: true,
		}),
	resourcesExport: (resources: ResourceRef[], revision?: string) =>
		request<Blob>('/api/definitions/resources/export', {
			method: 'POST', body: JSON.stringify({ resources, revision }), responseType: 'blob', quiet: true,
		}),
	resourcesInspect: (files: File[]) => {
		const body = new FormData()
		files.forEach(file => body.append('files', file))
		return request<ResourceTransferPreview>('/api/definitions/resources/inspect', {
			method: 'POST',
			body,
			quiet: true
		})
	},
	resourcesApply: (files: File[], selected: string[], overwrite: string[], revision: string) => {
		const body = new FormData()
		files.forEach(file => body.append('files', file))
		body.append('selected', JSON.stringify(selected))
		body.append('overwrite', JSON.stringify(overwrite))
		body.append('revision', revision)
		return request<ResourceTransferResult>('/api/definitions/resources/apply', { method: 'POST', body, quiet: true })
	},

	definitionsList: () =>
		request<{ items: DefinitionsCatalogItem[] }>('/api/definitions'),

	/** 逐条冒烟: 按 id 复检已存定义 (definition 与 id 二选一) */
	definitionsSmoke: (kind: 'signal' | 'factor', id: string) =>
		request<DefinitionSmokeResult & { file?: string }>('/api/definitions/smoke', {
			method: 'POST',
			body: JSON.stringify({ kind, id }),
		}),

	analysisMenu: (id: string) =>
		request<AnalysisMenu>(`/api/analysis-menus/${encodeURIComponent(id)}`),

	analysisMenuSave: (id: string, body: Omit<AnalysisMenu, 'id' | 'created_at' | 'updated_at' | 'builtin'>) =>
		request<AnalysisMenu>(`/api/analysis-menus/${encodeURIComponent(id)}`, {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	analysisMenuReorder: (ids: string[]) =>
		request<{ items: AnalysisMenu[] }>('/api/analysis-menus/reorder', {
			method: 'POST',
			body: JSON.stringify({ ids }),
		}),

	analysisMenuDelete: (id: string) =>
		request<{ status: string }>(`/api/analysis-menus/${encodeURIComponent(id)}`, { method: 'DELETE' }),

	extDataCreate: (body: {
		id: string;
		label: string;
		mode: 'snapshot' | 'timeseries';
		fields: { name: string; dtype: string; label: string }[];
		description?: string;
		symbol_map?: Record<string, string>;
		code_map?: Record<string, string>;
		market_level?: boolean
	}) =>
		request<ExtDataConfig>('/api/ext-data', {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	extDataUpdate: (id: string, body: {
		label?: string;
		fields?: { name: string; dtype: string; label: string }[];
		description?: string;
		symbol_map?: Record<string, string>;
		code_map?: Record<string, string>;
		market_level?: boolean
	}) =>
		request<ExtDataConfig>(`/api/ext-data/${id}`, {
			method: 'PUT',
			body: JSON.stringify(body),
		}),

	/** 字段取值枚举 (filter 配套): 去重 + 计数, 按出现次数降序 */
	extDataValues: (id: string, field: string, opts?: {
		date?: string;
		start_date?: string;
		end_date?: string;
		limit?: number
	}) => {
		const qs = new URLSearchParams({ field })
		if (opts?.date) qs.set('date', opts.date)
		if (opts?.start_date) qs.set('start_date', opts.start_date)
		if (opts?.end_date) qs.set('end_date', opts.end_date)
		if (opts?.limit) qs.set('limit', String(opts.limit))
		return request<{
			id: string;
			field: string;
			date: string | null;
			total: number;
			distinct: number;
			values: { value: string | number | null; count: number }[]
		}>(
			`/api/ext-data/${id}/values?${qs.toString()}`,
		)
	},

	extDataDelete: (id: string) =>
		request<{ status: string }>(`/api/ext-data/${id}`, { method: 'DELETE' }),

	extDataConfigExport: (id: string) =>
		request<Blob>(`/api/ext-data/${encodeURIComponent(id)}/config/export`, { responseType: 'blob', quiet: true }),

	extDataConfigInspect: (file: File) => {
		const body = new FormData()
		body.append('file', file)
		return request<ExtDataConfigPreview>('/api/ext-data/config/inspect', { method: 'POST', body, quiet: true })
	},

	extDataConfigImport: (file: File, id: string) => {
		const body = new FormData()
		body.append('file', file)
		body.append('config_id', id)
		return request<ExtDataConfig>('/api/ext-data/config/import', { method: 'POST', body, quiet: true })
	},

	extDataUpload: (id: string, file: File, snapshotDate?: string, dateCol?: string) => {
		const fd = new FormData()
		fd.append('file', file)
		const params = new URLSearchParams()
		if (snapshotDate) params.set('snapshot_date', snapshotDate)
		if (dateCol) params.set('date_col', dateCol)
		const qs = params.toString()
		return request<{ status: string; rows: number; date: string; dates?: string[]; partitions?: number }>(
			`/api/ext-data/${id}/upload${qs ? `?${qs}` : ''}`,
			{ method: 'POST', body: fd },
		)
	},
	extDataIngest: (id: string, body: { date?: string; rows: Record<string, unknown>[] }) =>
		request<{ status: string; rows: number; date: string }>(
			`/api/ext-data/${id}/ingest`,
			{ method: 'POST', body: JSON.stringify(body) },
		),

	extDataSchemaAll: () =>
		request<{
			items: {
				id: string;
				label: string;
				mode: string;
				market_level?: boolean;
				time_field?: string | null;
				granularity?: 'intraday' | 'daily' | null;
				columns: { name: string; type: string; label: string }[]
			}[]
		}>('/api/ext-data/schema-all'),

	/** 列表扩展序列: 按日 / 按日内读取, 不指定显示周期时跟随数据表。 */
	extDataSeries: (configId: string, field: string, date?: string | null, symbols?: string[], days?: number, granularity?: 'daily' | 'intraday') =>
		request<{
			config_id: string;
			field: string;
			date: string | null;
			granularity?: 'intraday' | 'daily';
			days?: number;
			items: Record<string, [string, number][]>
		}>(
			`/api/ext-data/${configId}/series?field=${encodeURIComponent(field)}`
			+ (date ? `&date=${date}` : '')
			+ (symbols?.length ? `&symbols=${encodeURIComponent(symbols.join(','))}` : '')
			+ (days ? `&days=${days}` : '')
			+ (granularity ? `&granularity=${granularity}` : ''),
		),

	extDataPullConfig: (id: string, body: {
		url: string;
		collector?: string | null;
		collector_params?: Record<string, unknown> | null;
		method?: string;
		headers?: Record<string, string>;
		body?: string;
		response_path?: string;
		field_map?: Record<string, string>;
		schedule_minutes?: number;
		enabled?: boolean;
		/** 间隔秒数 (10~2592000): 配置后优先于 schedule_minutes; null=沿用分钟值 */
		schedule_seconds?: number | null;
		schedule_time?: string | null;
		schedule_period?: 'daily' | 'weekly' | 'monthly' | null;
		schedule_day?: number | null;
		schedule_trading_only?: boolean;
		time_window_start?: string | null;
		time_window_end?: string | null;
		date_param?: string | null;
		time_field?: string | null;
		since_param?: string | null;
		full_pull_after?: string | null;
		granularity?: 'auto' | 'intraday' | 'daily';
		auth?: ExtPullAuth;
		timeout_seconds?: number;
		page_param?: string | null;
		page_size_param?: string | null;
		page_size?: number;
		page_start?: number;
		max_pages?: number;
	}) =>
		request<{ status: string; pull: PullConfig }>(
			`/api/ext-data/${id}/pull`,
			{ method: 'PUT', body: JSON.stringify(body) },
		),

	/** 查询拉取接口 API Key 状态 (脱敏, 不返回明文) */
	extDataApiKey: (id: string) =>
		request<{ key_set: boolean; masked_key: string }>(
			`/api/ext-data/${encodeURIComponent(id)}/api-key`,
		),

	/** 设置 (或空串清除) 拉取接口的 API Key */
	extDataApiKeySet: (id: string, key: string) =>
		request<{ status: string; key_set: boolean; masked_key: string }>(
			`/api/ext-data/${encodeURIComponent(id)}/api-key`,
			{ method: 'PUT', body: JSON.stringify({ key }) },
		),

	extDataPullTest: (id: string, timeoutSeconds?: number) =>
		request<{ status: string; total_rows: number; preview: Record<string, unknown>[]; has_symbol: boolean; message?: string }>(
			`/api/ext-data/${id}/pull/test`,
			{ method: 'POST', timeoutMs: extPullTimeoutMs(timeoutSeconds) },
		),
	extDataPullRun: (id: string, timeoutSeconds?: number) =>
		request<{ status: string; rows: number; date: string; message?: string; partial_errors?: string[] }>(
			`/api/ext-data/${id}/pull/run`,
			{ method: 'POST', timeoutMs: extPullTimeoutMs(timeoutSeconds) },
		),

	/** 历史回补: 按本地交易日逐日拉取写入 timeseries 分区 (需 pull.date_param)。
	 *  timeoutMs 由调用方按 天数×单日超时 估算传入 (服务端逐日串行, 总耗时随天数线性)。 */
	extDataBackfill: (id: string, start: string, end: string, timeoutMs?: number) =>
		request<ExtDataBackfillResult>(
			`/api/ext-data/${encodeURIComponent(id)}/backfill?start=${start}&end=${end}`,
			{ method: 'POST', timeoutMs: timeoutMs ?? 600_000 },
		),

	extDataDetectFields: (file: File) => {
		const fd = new FormData()
		fd.append('file', file)
		return request<{
			fields: { name: string; dtype: string; label: string }[];
			rows: number;
			symbol_candidates: string[];
			code_candidates: string[]
		}>(
			'/api/ext-data/detect-fields',
			{ method: 'POST', body: fd },
		)
	},

	extDataDetectUrl: (body: ExtDataDetectUrlRequest) =>
		request<ExtDataDetectUrlResult>('/api/ext-data/detect-url', {
			method: 'POST',
			body: JSON.stringify(body),
			timeoutMs: extPullTimeoutMs(body.timeout_seconds),
		}),

	extDataFixSymbol: (id: string) =>
		request<{ status: string; fixed_files: number }>(
			`/api/ext-data/${id}/fix-symbol`,
			{ method: 'POST' },
		),

	// ===== Financials =====
	financialStatus: () =>
		request<FinancialStatus>('/api/financials/status'),

	financialMetrics: (symbol?: string, quiet = false) =>
		request<{ data: FinancialMetricRecord[] }>(
			`/api/financials/metrics${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
			{ quiet },
		),

	financialIncome: (symbol?: string) =>
		request<{ data: FinancialIncomeRecord[] }>(
			`/api/financials/income${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
		),

	financialBalanceSheet: (symbol?: string) =>
		request<{ data: FinancialBalanceSheetRecord[] }>(
			`/api/financials/balance-sheet${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
		),

	financialCashFlow: (symbol?: string) =>
		request<{ data: FinancialCashFlowRecord[] }>(
			`/api/financials/cash-flow${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
		),

	financialShares: (symbol?: string) =>
		request<{ data: FinancialSharesRecord[] }>(
			`/api/financials/shares${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
		),

	/** 触发财务数据同步(后台异步执行,接口立即返回 started 状态) */
	financialSync: (table: string) =>
		request<{ status: string; synced: { started: boolean; reason?: string } }>(
			`/api/financials/sync/${table}`, { method: 'POST' },
		),

	/** AI 分析报告 CRUD */
	financialReportsList: () =>
		request<{ reports: AiFinancialReport[] }>('/api/financials/reports'),

	financialReportSave: (r: {
		symbol: string; name?: string; focus?: string; content: string
		periods?: number; summary?: string
		// P1-15 模型归属: meta 事件下发的快照原样带回落盘
		model?: string; provider?: string; profile_id?: string
		// P2-23 账本 run id: 后端据此追加 link 条目绑定 report_id
		audit_id?: string
	}) =>
		request<{ ok: boolean; report: AiFinancialReport }>('/api/financials/reports', {
			method: 'POST', body: JSON.stringify(r),
		}),

	financialReportDelete: (reportId: string) =>
		request<{ ok: boolean }>(`/api/financials/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

	/**
	 * AI 财务分析 — 流式调用。
	 *
	 * 返回一个可逐行读取的 async generator,每行是 JSON:
	 *   {type:"meta",symbol,summary,periods}
	 *   {type:"delta",content:"..."}    ← 文本片段,逐个累加
	 *   {type:"error",message:"..."}
	 *   {type:"done"}
	 *
	 * 用 ReadableStream 解析(而非 SSE EventSource),支持 POST body 且更简单。
	 */
	async* financialAnalyzeStream(symbol: string, focus?: string): AsyncGenerator<{
		type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
		symbol?: string
		summary?: string
		periods?: number
		content?: string
		message?: string
		/** P1-15: meta 事件带模型归属快照, 保存报告时原样带回 */
		model?: string
		provider?: string
		profile_id?: string
		/** P2-23: meta 事件带账本 run id, 保存报告时带回绑定 */
		audit_id?: string
	}> {
		const res = await fetch('/api/financials/analyze', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ symbol, focus: focus ?? '' }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text());
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			// 按行分割(保留最后不完整的行在 buf)
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s)
				} catch {
					// 忽略无法解析的行
				}
			}
		}
		// 处理残余
		if (buf.trim()) {
			try {
				yield JSON.parse(buf.trim())
			} catch { /* ignore */
			}
		}
	},

	// ===== 个股分析 =====
	stockAnalysisLevels: (symbol: string, days = 250) =>
		request<StockLevels>(`/api/stock-analysis/levels?symbol=${encodeURIComponent(symbol)}&days=${days}`),

	// ===== 个股资料 (P1-13: 免费源直连, 后端缓存 12h; force 跳过缓存) =====
	stockProfile: <T = StockProfileRow>(dataset: StockProfileDataset, symbol: string, force = false) =>
		request<StockProfileResponse<T>>(
			`/api/stock-profile/${dataset}?symbol=${encodeURIComponent(symbol)}${force ? '&force=1' : ''}`),

	stockAnalysisReportsList: () =>
		request<{ reports: AiStockReport[] }>('/api/stock-analysis/reports'),

	stockAnalysisReportSave: (r: {
		symbol: string; name?: string; focus?: string; content: string
		summary?: string; close?: number | null
		levels?: Record<LevelType, PriceLevel[]>
		verdict?: AiVerdict | null
		quality?: DataQuality | null  // P1-11 数据体检快照随报告落库
		// P1-15 模型归属: meta 事件下发的快照原样带回落盘 (记分卡按模型分组的数据源头)
		model?: string; provider?: string; profile_id?: string
		// P2-23 账本 run id: 后端据此追加 link 条目绑定 report_id
		audit_id?: string
	}) =>
		request<{ ok: boolean; report: AiStockReport }>('/api/stock-analysis/reports', {
			method: 'POST', body: JSON.stringify(r),
		}),

	stockAnalysisReportDelete: (reportId: string) =>
		request<{ ok: boolean }>(`/api/stock-analysis/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

	/** AI 研判记分卡 (P0-7): 后端先惰性结算到期研判再返回统计; 失败不阻塞页面 */
	stockAnalysisScorecard: () =>
		request<{ ok: boolean; scorecard: AiScorecard }>('/api/stock-analysis/scorecard'),

	// ===== 多空辩论 (P1-9) =====

	/**
	 * 发起一场多空辩论 — NDJSON 流式 (事件带 role 字段, 前端路由到双栏)。
	 * 协议与 stockAnalyzeStream 同款: fetch + reader 逐行 JSON.parse。
	 */
	async* debateStream(symbol: string, name?: string, focus?: string): AsyncGenerator<DebateStreamEvent> {
		const res = await fetch('/api/stock-debate/analyze', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ symbol, name: name ?? '', focus: focus ?? '' }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text())
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s) as DebateStreamEvent
				} catch { /* ignore */
				}
			}
		}
	},

	debateReportsList: () =>
		request<{ reports: DebateReport[] }>('/api/stock-debate/reports'),

	debateReportSave: (report: Omit<DebateReport, 'id' | 'created_at'>) =>
		request<{ ok: boolean; report: DebateReport }>('/api/stock-debate/reports', {
			method: 'POST',
			body: JSON.stringify(report),
		}),

	debateReportDelete: (reportId: string) =>
		request<{ ok: boolean }>(`/api/stock-debate/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

	debateRoleProfilesGet: () =>
		request<{
			ok: boolean
			assignments: Partial<DebateRoleAssignments>
			profiles: { id: string; name: string; model: string }[]
			active_profile_id: string
		}>('/api/stock-debate/role-profiles'),

	debateRoleProfilesSet: (assignments: DebateRoleAssignments) =>
		request<{ ok: boolean; assignments: DebateRoleAssignments }>('/api/stock-debate/role-profiles', {
			method: 'PUT',
			body: JSON.stringify(assignments),
		}),

	/**
	 * AI 个股四维分析 — 流式调用(NDJSON,与财务分析同协议)。
	 * meta 里额外带 levels(关键价位)供图表回放。
	 */
	async* stockAnalyzeStream(symbol: string, focus?: string): AsyncGenerator<{
		type: 'meta' | 'delta' | 'error' | 'done' | 'ping' | 'verdict'
		symbol?: string
		summary?: string
		levels?: Record<LevelType, PriceLevel[]>
		close?: number | null
		/** meta 事件: 数据体检结果 (P1-11), 前端徽章 + 随报告落库 */
		quality?: DataQuality | null
		/** P1-15: meta 事件带模型归属快照, 保存报告时原样带回 */
		model?: string
		provider?: string
		profile_id?: string
		/** P2-23: meta 事件带账本 run id, 保存报告时带回绑定 */
		audit_id?: string
		content?: string
		message?: string
		/** verdict 事件: 研判卡 (done 前下发; ok=false 表示 AI 未按格式交卡) */
		ok?: boolean
		direction?: string
		reason?: string
	}> {
		const res = await fetch('/api/stock-analysis/analyze', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ symbol, focus: focus ?? '' }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text());
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s)
				} catch { /* ignore */
				}
			}
		}
		if (buf.trim()) {
			try {
				yield JSON.parse(buf.trim())
			} catch { /* ignore */
			}
		}
	},

	// ===== 大盘复盘 =====
	reviewReportsList: () =>
		request<{ reports: AiReviewReport[] }>('/api/market-recap/reports'),

	/** 龙虎榜三榜 (fuyao 专有; 历史日按服务端缓存, 当日未发布自动回退上一期) */
	dragonTiger: (date?: string) =>
		request<DragonTigerPayload>(
			`/api/market-recap/dragon-tiger${date ? `?date=${encodeURIComponent(date)}` : ''}`,
		),

	/** 龙虎榜本地检索 (个股/席位; 仅覆盖本地已缓存日期, 不拉网络) */
	dragonTigerSearch: (params: { dimension?: 'stock' | 'seat'; keyword?: string; start?: string; end?: string }) => {
		const qs = new URLSearchParams()
		if (params.dimension) qs.set('dimension', params.dimension)
		if (params.keyword) qs.set('keyword', params.keyword)
		if (params.start) qs.set('start', params.start)
		if (params.end) qs.set('end', params.end)
		return request<DragonTigerSearchPayload>(`/api/market-recap/dragon-tiger/search?${qs.toString()}`)
	},

	/** 盘前风向标 (fuyao 专有; 同花顺竞价筛选名单, 含当日/次日真实收益) */
	auctionBenchmark: (date?: string) =>
		request<AuctionBenchmarkPayload>(
			`/api/market-recap/auction-benchmark${date ? `?date=${encodeURIComponent(date)}` : ''}`,
		),

	reviewReportSave: (r: {
		as_of: string; focus?: string; content: string
		summary?: string; emotion_score?: number | null; emotion_label?: string
		push?: boolean
		// P1-15 模型归属: meta 事件下发的快照原样带回落盘
		model?: string; provider?: string; profile_id?: string
		// P2-23 账本 run id: 后端据此追加 link 条目绑定 report_id
		audit_id?: string
	}) =>
		request<{ ok: boolean; report: AiReviewReport }>('/api/market-recap/reports', {
			method: 'POST', body: JSON.stringify(r),
		}),

	reviewReportDelete: (reportId: string) =>
		request<{ ok: boolean }>(`/api/market-recap/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

	// ===== AI 分析不可篡改账本 (P2-23) =====
	aiAuditEntries: (params?: { symbol?: string; kind?: string; limit?: number }) => {
		const qs = new URLSearchParams()
		if (params?.symbol) qs.set('symbol', params.symbol)
		if (params?.kind) qs.set('kind', params.kind)
		qs.set('limit', String(params?.limit ?? 50))
		return request<{ entries: AiAuditEntry[] }>(`/api/ai_audit/entries?${qs.toString()}`)
	},

	aiAuditDetail: (auditId: string) =>
		request<AiAuditDetail>(`/api/ai_audit/entries/${encodeURIComponent(auditId)}`),

	aiAuditSnapshot: (auditId: string, name: string) =>
		request<{ audit_id: string; name: string; payload: unknown }>(
			`/api/ai_audit/entries/${encodeURIComponent(auditId)}/snapshot/${encodeURIComponent(name)}`,
		),

	aiAuditVerify: () =>
		request<AiAuditVerifyResult>('/api/ai_audit/verify', { method: 'POST' }),

	aiAuditRecompare: (auditId: string, name: string) =>
		request<AiAuditRecompareResult>('/api/ai_audit/recompare', {
			method: 'POST', body: JSON.stringify({ audit_id: auditId, name }),
		}),

	/**
	 * AI 大盘复盘 — 流式调用(NDJSON,与个股/财务分析同协议)。
	 * meta 里带 as_of / emotion_score / emotion_label / summary,供前端先渲染信号灯。
	 */
	async* reviewStream(asOf?: string, focus?: string): AsyncGenerator<{
		type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
		as_of?: string
		emotion_score?: number
		emotion_label?: string
		summary?: string
		content?: string
		message?: string
		/** P1-15: meta 事件带模型归属快照, 保存报告时原样带回 */
		model?: string
		provider?: string
		profile_id?: string
		/** P2-23: meta 事件带账本 run id, 保存报告时带回绑定 */
		audit_id?: string
	}> {
		const res = await fetch('/api/market-recap/analyze', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ as_of: asOf ?? null, focus: focus ?? '' }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text());
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s)
				} catch { /* ignore */
				}
			}
		}
		if (buf.trim()) {
			try {
				yield JSON.parse(buf.trim())
			} catch { /* ignore */
			}
		}
	},

	/**
	 * AI 概念/行业轮动分析 — 流式 NDJSON。
	 *
	 * 🔴 market 必填: 无大盘背景源的市场 (港股) 后端会推一条 `{"type":"error"}`
	 * 事件而不是 4xx —— 流已经回了 200, 抛异常前端只会看到断掉的空流。
	 */
	async* rotationAnalyzeStream(days: number, focus: string, kind: 'concept' | 'industry', level: number | undefined, market: Market): AsyncGenerator<{
		type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
		days?: number
		summary?: string
		content?: string
		message?: string
	}> {
		const res = await fetch('/api/rps/rotation-analyze', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ days, focus, kind, level: level ?? null, market }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text());
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s)
				} catch { /* ignore */
				}
			}
		}
		if (buf.trim()) {
			try {
				yield JSON.parse(buf.trim())
			} catch { /* ignore */
			}
		}
	},

	// ===== Strategy Engine =====
	strategyList: (assetType?: 'stock' | 'etf', timeframe: '1d' | '1m' | 'all' = '1d', includeResearch = false) => {
		const params = new URLSearchParams()
		if (assetType) params.set('asset_type', assetType)
		if (timeframe && timeframe !== 'all') params.set('timeframe', timeframe)
		if (includeResearch) params.set('include_research', 'true')
		const qs = params.toString()
		return request<{ strategies: StrategyDetail[]; load_errors?: StrategyLoadError[] }>(
			`/api/strategies${qs ? `?${qs}` : ''}`,
		)
	},

	strategyGet: (id: string) =>
		request<StrategyDetail>(`/api/strategies/${id}`),

	/** 发布 research_only 的 AI 草稿策略(翻转为公开) */
	strategyPublish: (strategyId: string) =>
		request<{
			ok: boolean;
			strategy_id: string
		}>(`/api/strategies/${encodeURIComponent(strategyId)}/publish`, { method: 'POST' }),

	strategyRun: (strategyId: string, params?: Record<string, any>, asOf?: string, pool?: string[]) =>
		request<ScreenerResult>('/api/strategies/run', {
			method: 'POST',
			body: JSON.stringify({ strategy_id: strategyId, params, as_of: asOf ?? null, pool }),
		}),

	strategyRunAll: (asOf?: string) =>
		request<{ as_of: string | null; results: Record<string, { total: number; as_of: string }> }>(
			'/api/strategies/run-all',
			{ method: 'POST', body: JSON.stringify({ as_of: asOf ?? null }) },
		),

	/** 稳健优化折预览: 运行前查看 K 段验证窗切分与告警 (不回测)。 */
	robustOptimizePreview: (start: string, end: string, kSegments: number) =>
		request<{ k_segments: number; windows: { start: string; end: string; days: number }[]; warnings: string[] }>(
			`/api/backtest/optimize-robust/preview?${new URLSearchParams({ start, end, k_segments: String(kSegments) })}`,
		),

	/** 滚动样本外检验折预览: 运行前查看折数/窗口切分与告警 (不回测)。 */
	walkforwardPreview: (start: string, end: string, trainDays: number, testDays: number, stepDays: number) =>
		request<{
			n_folds: number;
			folds: { index: number; train_start: string; train_end: string; test_start: string; test_end: string }[];
			warnings: string[]
		}>(
			`/api/backtest/walkforward/preview?${new URLSearchParams({
				start, end,
				train_days: String(trainDays), test_days: String(testDays), step_days: String(stepDays),
			})}`,
		),

	// ── 策略守护 (发布后持续复验) ──────────────────────────────
	guardianOverview: () =>
		request<GuardianOverview>('/api/backtest/guardian/overview'),

	guardianAdopt: (strategyId: string, objective: string) =>
		request<{ ok: boolean; strategy_id: string; run_id: string }>(
			`/api/backtest/guardian/${encodeURIComponent(strategyId)}/adopt`,
			{ method: 'POST', body: JSON.stringify({ objective }) },
		),

	guardianDrop: (strategyId: string) =>
		request<{ ok: boolean; strategy_id: string }>(
			`/api/backtest/guardian/${encodeURIComponent(strategyId)}/drop`,
			{ method: 'POST' },
		),

	guardianRerun: (strategyId: string) =>
		request<{ ok: boolean; strategy_id: string; run_id: string }>(
			`/api/backtest/guardian/${encodeURIComponent(strategyId)}/rerun`,
			{ method: 'POST' },
		),

	guardianRunAll: () =>
		request<{ ok: boolean; run_id: string }>('/api/backtest/guardian/run', { method: 'POST' }),

	guardianRuns: (limit = 20) =>
		request<{ items: GuardianRun[] }>(`/api/backtest/guardian/runs?limit=${limit}`),

	guardianConfig: () => request<GuardianConfig>('/api/backtest/guardian/config'),

	guardianPatchConfig: (
		patch: Partial<Pick<GuardianConfig, 'guardian_schedule_enabled' | 'guardian_watch_pct' | 'guardian_retire_pct' | 'guardian_k_max' | 'lab_mined_slot_limit'>>,
	) =>
		request<GuardianConfig>('/api/backtest/guardian/config', {
			method: 'PATCH',
			body: JSON.stringify(patch),
		}),

	guardianScanCombinations: () =>
		request<{ ok: boolean; run_id: string }>('/api/backtest/guardian/combinations/scan', { method: 'POST' }),

	guardianCreateCombination: (a: string, b: string) =>
		request<{ ok: boolean; strategy_id: string; created: boolean }>('/api/backtest/guardian/combinations/create', {
			method: 'POST',
			body: JSON.stringify({ a, b }),
		}),

	labReport: () => request<LabReport>('/api/backtest/lab/report'),

	strategySaveConfig: (strategyId: string, overrides: Record<string, any>) =>
		request<{ ok: boolean }>('/api/strategies/config', {
			method: 'POST',
			body: JSON.stringify({ strategy_id: strategyId, overrides }),
		}),

	strategyPatchConfig: (strategyId: string, overrides: Record<string, any>) =>
		request<{ ok: boolean }>('/api/strategies/config', {
			method: 'PATCH',
			body: JSON.stringify({ strategy_id: strategyId, overrides }),
		}),

	strategyResetConfig: (strategyId: string) =>
		request<{ ok: boolean }>(`/api/strategies/config/${strategyId}`, { method: 'DELETE' }),

	/** 删除自定义策略（内置策略不可删除） */
	strategyDelete: (strategyId: string) =>
		request<{ ok: boolean }>(`/api/strategies/${strategyId}`, { method: 'DELETE' }),

	strategyReload: () =>
		request<{ ok: boolean; count: number }>('/api/strategies/reload', { method: 'POST' }),

	// ===== Strategy Pool v2 (池成员 / 策略库分组与归档) =====
	strategyPoolSnapshot: (signal?: AbortSignal) =>
		request<StrategyPoolSnapshot>('/api/strategy-pool', { signal }),

	/** 池的整体替换 (纯 ID 顺序; 已归档策略会被后端拒绝) */
	strategyPoolSetEntries: (ids: string[], onlyIfEmpty = false, expectedRevision?: number) =>
		request<StrategyPoolSnapshot>('/api/strategy-pool/entries', {
			method: 'PUT',
			body: JSON.stringify({ pool: ids, only_if_empty: onlyIfEmpty, expected_revision: expectedRevision }),
		}),

	strategyPoolAdd: (strategyId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/entries/${encodeURIComponent(strategyId)}`, { method: 'POST' }),

	strategyPoolRemove: (strategyId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/entries/${encodeURIComponent(strategyId)}`, { method: 'DELETE' }),

	/** 归档策略 (库级, 可逆): 移入档案库并移出池; 不删除策略文件 */
	strategyPoolArchiveStrategy: (strategyId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/strategies/${encodeURIComponent(strategyId)}/archive`, { method: 'POST' }),

	/** 恢复策略: 回到策略库 (不自动回池) */
	strategyPoolUnarchiveStrategy: (strategyId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/strategies/${encodeURIComponent(strategyId)}/unarchive`, { method: 'POST' }),

	/** 删除策略的库级记录 (清理档案库中已删除的策略) */
	strategyPoolDiscardRecord: (strategyId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/strategies/${encodeURIComponent(strategyId)}/record`, { method: 'DELETE' }),

	/** 设置策略的自定义分组 (null = 未分组) */
	strategyPoolSetStrategyGroup: (strategyId: string, group: string | null) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/strategies/${encodeURIComponent(strategyId)}/group`, {
			method: 'POST',
			body: JSON.stringify({ group }),
		}),

	strategyPoolCreateGroup: (name: string) =>
		request<StrategyPoolSnapshot & { group: StrategyPoolGroup }>('/api/strategy-pool/groups', {
			method: 'POST',
			body: JSON.stringify({ name }),
		}),

	strategyPoolRenameGroup: (groupId: string, name: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/groups/${encodeURIComponent(groupId)}`, {
			method: 'PUT',
			body: JSON.stringify({ name }),
		}),

	strategyPoolReorderGroups: (orderedIds: string[]) =>
		request<StrategyPoolSnapshot>('/api/strategy-pool/groups/reorder', {
			method: 'PUT',
			body: JSON.stringify({ ordered_ids: orderedIds }),
		}),

	/** 删除分组定义; 组内策略保留转未分组 */
	strategyPoolDeleteGroup: (groupId: string) =>
		request<StrategyPoolSnapshot>(`/api/strategy-pool/groups/${encodeURIComponent(groupId)}`, { method: 'DELETE' }),

	// ===== Custom Signals (自定义信号) =====
	customSignalsList: () =>
		request<{ signals: CustomSignal[] }>('/api/custom-signals'),

	customSignalsOptions: () =>
		request<CustomSignalOptions>('/api/custom-signals/options'),

	customSignalSave: (signal: CustomSignal) =>
		request<{ ok: boolean; signal: CustomSignal }>('/api/custom-signals', {
			method: 'POST',
			body: JSON.stringify(signal),
		}),

	customSignalDelete: (id: string) =>
		request<{ ok: boolean }>(`/api/custom-signals/${encodeURIComponent(id)}`, { method: 'DELETE' }),

	/** 归档/恢复信号 (可逆): 只改标记位, 不影响编译注入 */
	customSignalArchive: (id: string, archived: boolean) =>
		request<{
			ok: boolean;
			signal: CustomSignal
		}>(`/api/custom-signals/${encodeURIComponent(id)}/${archived ? 'archive' : 'unarchive'}`, { method: 'POST' }),

	customSignalsAiGenerate: (description: string) =>
		request<CustomSignalAIGenerateResult>('/api/custom-signals/ai/generate', {
			method: 'POST',
			body: JSON.stringify({ description }),
		}),

	// ===== Abnormal Moves (异动监控: 竞价/盘中/偏移) =====
	abnormalOverview: (minCloseness = 0.5, limit = 200) =>
		request<AbnormalOverview>(
			`/api/abnormal/overview?min_closeness=${minCloseness}&limit=${limit}`,
		),

	/** 盘中异动: enriched 当日信号命中行 (涨停/炸板/翘板/跌停/新高/新低/放量) */
	abnormalIntraday: (limit = 500) =>
		request<AbnormalIntradayPayload>(`/api/abnormal/intraday?limit=${limit}`),

	/** 涨停(up)/跌停(down)事件时间线: 首封/开板次数/封板时长/回封序列 (30s 服务端缓存) */
	abnormalLimitEvents: (direction: 'up' | 'down' = 'up', limit = 200) =>
		request<AbnormalLimitEventsPayload>(`/api/abnormal/limit-events?direction=${direction}&limit=${limit}`),

	// ===== Monitor Rules (监控规则) =====
	monitorRulesList: () =>
		request<{ rules: MonitorRule[] }>('/api/monitor-rules'),

	monitorRuleOptions: (market?: Market) =>
		request<MonitorRuleOptions>(`/api/monitor-rules/options${market ? `?market=${market}` : ''}`),

	monitorRuleSave: (rule: MonitorRule) =>
		request<{ ok: boolean; rule: MonitorRule }>('/api/monitor-rules', {
			method: 'POST',
			body: JSON.stringify(rule),
		}),

	monitorRuleDelete: (id: string) =>
		request<{ ok: boolean }>(`/api/monitor-rules/${encodeURIComponent(id)}`, { method: 'DELETE' }),

	// ===== Lots (批次登记, 页面名"持仓提醒"; 保存/删除自动同步监控规则) =====
	lotsList: () =>
		request<{ lots: Lot[] }>('/api/lots'),

	lotSave: (lot: Lot) =>
		request<{ ok: boolean; lot: Lot }>('/api/lots', {
			method: 'POST',
			body: JSON.stringify(lot),
		}),

	lotDelete: (id: string) =>
		request<{ ok: boolean }>(`/api/lots/${encodeURIComponent(id)}`, { method: 'DELETE' }),

	// ===== Paper (虚拟账户/模拟盘: 虚拟资金 + 真实行情价格模拟撮合, 多账户) =====
	paperAccounts: () =>
		request<{ accounts: PaperAccountSummary[] }>('/api/paper/accounts'),

	/** 全局急停状态 (P1-14): active 时下单被拒、结算跳过撮合; 解除 = 删除数据目录急停文件 */
	paperKillSwitch: () =>
		request<{ active: boolean; reason: string }>('/api/paper/kill-switch'),

	paperOverview: (account?: string) =>
		request<PaperOverview>(accUrl('/api/paper/overview', account)),

	paperCreateAccount: (body: {
		initial_cash: number;
		account_id?: string;
		name?: string;
		commission_pct?: number;
		stamp_tax_pct?: number;
		transfer_fee_pct?: number;
		slippage_bps?: number;
		queue_limit_orders?: boolean
	}) =>
		request<{ account: PaperAccount }>('/api/paper/account', {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	paperSettings: (body: {
		queue_limit_orders?: boolean;
		commission_pct?: number;
		stamp_tax_pct?: number;
		transfer_fee_pct?: number;
		slippage_bps?: number
	}, account?: string) =>
		request<{ account: PaperAccount }>(accUrl('/api/paper/settings', account), {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	paperOrderCreate: (body: {
		symbol: string;
		side: 'buy' | 'sell';
		qty?: number;
		amount?: number;
		order_type: 'market' | 'next_open' | 'close';
		ref_price?: number
	}, account?: string) =>
		request<{ order: PaperOrder }>(accUrl('/api/paper/orders', account), {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	paperOrders: (status?: string, account?: string) => {
		const p = new URLSearchParams()
		if (status) p.set('status', status)
		if (account) p.set('account', account)
		const q = p.toString()
		return request<{ orders: PaperOrder[] }>(`/api/paper/orders${q ? `?${q}` : ''}`)
	},

	paperOrderCancel: (id: string, account?: string) =>
		request<{
			order: PaperOrder
		}>(accUrl(`/api/paper/orders/${encodeURIComponent(id)}`, account), { method: 'DELETE' }),

	paperTrades: (account?: string) =>
		request<{ fills: PaperFill[] }>(accUrl('/api/paper/trades', account)),

	paperNav: (account?: string) =>
		request<{ nav: PaperNavItem[] }>(accUrl('/api/paper/nav', account)),

	paperStats: (account?: string) =>
		request<{
			rounds: number;
			win_rate: number;
			profit_loss_ratio: number | null;
			avg_holding_days: number;
			realized_pnl: number;
			max_drawdown: number | null
		}>(accUrl('/api/paper/stats', account)),

	paperRounds: (account?: string) =>
		request<{ rounds: PaperRound[] }>(accUrl('/api/paper/rounds', account)),

	paperCompare: () =>
		request<{ accounts: PaperCompareRow[] }>('/api/paper/compare'),

	paperFreeze: (frozen: boolean, account?: string) =>
		request<{ account: PaperAccount }>(accUrl('/api/paper/freeze?frozen=' + frozen, account), { method: 'POST' }),

	/** 删除账户及其全部数据 (不可恢复); 有持仓/待成交订单时后端拒绝, force=true 强删 */
	paperDeleteAccount: (force: boolean, account?: string) =>
		request<{
			ok: boolean;
			deleted: string;
			holdings?: number;
			pending_orders?: number
		}>(accUrl(`/api/paper/account?force=${force}`, account), { method: 'DELETE' }),

	paperAutoRules: (account?: string) =>
		request<{ rules: PaperAutoRule[] }>(accUrl('/api/paper/auto_rules', account)),

	paperAutoRuleCreate: (body: Omit<PaperAutoRule, 'id' | 'created_at'>, account?: string) =>
		request<{ rule: PaperAutoRule }>(accUrl('/api/paper/auto_rules', account), {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	paperAutoRuleSetEnabled: (id: string, enabled: boolean, account?: string) =>
		request<{
			rule: PaperAutoRule
		}>(accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}/enabled?enabled=${enabled}`, account), { method: 'POST' }),

	paperAutoRuleDelete: (id: string, account?: string) =>
		request<{
			ok: boolean
		}>(accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}`, account), { method: 'DELETE' }),

	/** 对比批量创建: 同本金/同费率一次开 N 个账户, 各绑一条自动跟单规则 */
	paperArenaCreate: (body: {
		initial_cash: number;
		sources: PaperArenaSource[];
		name_prefix?: string;
		commission_pct?: number;
		stamp_tax_pct?: number;
		transfer_fee_pct?: number;
		slippage_bps?: number
	}) =>
		request<{
			created: Array<{ account: string; name: string; rule_id: string }>
		}>('/api/paper/arena/batch_create', {
			method: 'POST',
			body: JSON.stringify(body),
		}),

	/** 模拟触发 ladder 封单监控 (Dev 调试, 不落盘不推送) */
	monitorRuleTestLadder: () =>
		request<{
			ok: boolean
			as_of: string
			sealed_count: number
			triggered: Array<{
				rule_id: string; rule_name: string; symbol: string; name?: string
				type: string; message: string; severity: string
				sealed_value: number; sealed_metric: string
				current_sealed_vol?: number; current_sealed_amount?: number
			}>
			not_triggered: Array<{
				rule_id: string; rule_name: string; symbol: string
				metric: string; threshold: number; current_value: number | null
				current_sealed_vol?: number; current_sealed_amount?: number | null
				reason: string
			}>
		}>('/api/monitor-rules/test-ladder', { method: 'POST' }),

	/** 真实触发 ladder 预警 (落盘+飞书+SSE), Dev 调试用 */
	monitorRuleTriggerLadder: () =>
		request<{
			ok: boolean
			triggered: number
			events: Array<{ symbol: string; name: string; message: string }>
		}>('/api/monitor-rules/trigger-ladder', { method: 'POST' }),

	/** 生成演示监控规则 (Dev 页用) */
	monitorRuleSeed: () =>
		request<{ ok: boolean; generated: number }>('/api/monitor-rules/seed', { method: 'POST' }),

	// ===== Alerts (触发记录) =====
	alertsList: (params?: { days?: number; limit?: number; source?: string; type?: string; extColumns?: string }) => {
		const qs = new URLSearchParams()
		if (params?.days) qs.set('days', String(params.days))
		if (params?.limit) qs.set('limit', String(params.limit))
		if (params?.source) qs.set('source', params.source)
		if (params?.type) qs.set('type', params.type)
		if (params?.extColumns) qs.set('ext_columns', params.extColumns)
		const s = qs.toString()
		return request<{ alerts: AlertEvent[]; total: number }>(`/api/alerts${s ? `?${s}` : ''}`)
	},

	alertsClear: () =>
		request<{ ok: boolean; cleared: number }>('/api/alerts', { method: 'DELETE' }),

	alertDelete: (ts: number) =>
		request<{ ok: boolean }>(`/api/alerts/${ts}`, { method: 'DELETE' }),

	/** 生成演示触发记录 (Dev 页用) */
	alertSeed: (count = 12, recent = true) =>
		request<{
			ok: boolean;
			generated: number
		}>(`/api/alerts/seed?count=${count}&recent=${recent}`, { method: 'POST' }),

	/** 检查 AI 配置状态 */
	strategyAiStatus: () =>
		request<{
			configured: boolean;
			has_key: boolean;
			has_model: boolean;
			provider?: string;
			supports_tools?: boolean
		}>('/api/strategies/ai/status'),

	/** 测试 AI 连通性 */
	strategyAiTest: () =>
		request<{
			ok: boolean;
			error?: string;
			model?: string;
			response?: string;
			usage?: { prompt: number; completion: number }
		}>(
			'/api/strategies/ai/test',
			{ method: 'POST' },
		),

	/** 获取策略源文件内容 */
	strategyGetSource: (id: string) =>
		request<{ code: string; source: string }>(`/api/strategies/${id}/source`),

	strategyBuild: (step: number, payload: Record<string, any>) =>
		request<StrategyBuildResult>(
			'/api/strategies/build',
			{ method: 'POST', body: JSON.stringify({ step, ...payload }) },
		),

	async* strategyBuildStream(step: number, payload: Record<string, any>): AsyncGenerator<StrategyBuildStreamEvent> {
		const res = await fetch('/api/strategies/build/stream', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ step, ...payload }),
		})
		if (!res.ok) {
			let detail = ''
			try {
				const j = JSON.parse(await res.text());
				detail = j.detail ?? j.message ?? ''
			} catch { /* ignore */
			}
			const msg = detail || `${res.status} ${res.statusText}`
			toast(msg, 'error')
			throw new Error(msg)
		}
		if (!res.body) throw new Error('响应无 body')

		const reader = res.body.getReader()
		const decoder = new TextDecoder()
		let buf = ''
		for (; ;) {
			const { done, value } = await reader.read()
			if (done) break
			buf += decoder.decode(value, { stream: true })
			const lines = buf.split('\n')
			buf = lines.pop() ?? ''
			for (const line of lines) {
				const s = line.trim()
				if (!s) continue
				try {
					yield JSON.parse(s)
				} catch { /* ignore */
				}
			}
		}
		if (buf.trim()) {
			try {
				yield JSON.parse(buf.trim())
			} catch { /* ignore */
			}
		}
	},

	strategyValidateCode: (payload: { code: string; strategy_id?: string; name?: string; description?: string }) =>
		request<StrategyBuildResult>('/api/strategies/code/validate', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	strategySaveCodeV2: (payload: {
		strategy_id: string
		code: string
		target_source: 'ai' | 'custom'
		mode: 'create' | 'update'
		name?: string
		description?: string
	}) =>
		request<StrategyCodeSaveResult>('/api/strategies/code/save', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	/** 创建/更新叠加策略(composite): 声明式引用多个子策略 */
	strategySaveComposite: (payload: {
		strategy_id: string
		name: string
		description?: string
		children: { strategy_id: string; weight: number }[]
		merge_mode: 'union' | 'intersect'
		min_confirm?: number
		mode: 'create' | 'update'
	}) =>
		request<StrategyCodeSaveResult>('/api/strategies/composite/save', {
			method: 'POST',
			body: JSON.stringify(payload),
		}),

	/** 保存 AI 生成的策略文件 */
	strategySaveCode: (strategyId: string, code: string, meta?: { name?: string; description?: string }) =>
		request<{ ok: boolean; path: string }>('/api/strategies/ai/save', {
			method: 'POST',
			body: JSON.stringify({
				strategy_id: strategyId,
				code,
				name: meta?.name ?? '',
				description: meta?.description ?? ''
			}),
		}),

	/** AI 迭代: 生成 v1 → 跑回测 → 诊断 → 修改 的有界闭环, 草稿已落盘 data/strategies/ai/ */
	strategyAiIterate: (payload: {
		name?: string
		description?: string
		direction?: string
		rules?: string
		execution_backend?: 'polars_expr' | 'matrix_native' | 'minute_filter'
		max_rounds?: number
	}) =>
		request<AiIterateResult>('/api/strategies/ai/iterate', {
			method: 'POST',
			timeoutMs: null,
			body: JSON.stringify(payload),
		}),

	updateIndexIntradayEqualWeight: (enabled: boolean) =>
		request<{ index_intraday_equal_weight_enabled: boolean }>('/api/settings/preferences/index-intraday-equal-weight', {
			method: 'PUT',
			body: JSON.stringify({ index_intraday_equal_weight_enabled: enabled }),
		}),
	updateStockPreviewPreferences: (patch: {
		stock_preview_daily_bars?: number
		stock_preview_prefetch?: boolean
		stock_preview_periods?: StockPreviewPeriodsPref | StockPreviewSidePrefs
	}) =>
		request<Pick<Preferences, 'stock_preview_daily_bars' | 'stock_preview_prefetch' | 'stock_preview_periods'>>(
			'/api/settings/preferences/stock-preview',
			{ method: 'PUT', body: JSON.stringify(patch), quiet: true },
		),
}

// ===== Pipeline =====
// P1-12 layer3: 备源重跑清单 (盘后管道/除权同步单票硬失败时由后端记录)
export type RerunDataset = 'daily' | 'adj_factor'

export interface RerunDatasetEntry {
	count: number
	symbols_sample: string[]
	source: string | null      // 失败时用的主源 (展示用)
	recorded_at: string | null
	backup: string | null      // 当前可用备源; null = 无备源只能忽略或修主源
}

export interface RerunManifest {
	datasets: Partial<Record<RerunDataset, RerunDatasetEntry>>
}

export interface PipelineJob {
	id: string
	status: 'pending' | 'running' | 'succeeded' | 'failed'
	stage: string
	progress: number          // 0-100 整体进度
	stage_pct: number         // 0-100 当前阶段内进度
	log: { ts: string; stage: string; msg: string }[]
	started_at: string | null
	finished_at: string | null
	duration_s: number | null
	result: {
		etf_sync?: EtfSyncReport
		integrity_report?: IntegrityReport
		universe_size?: number
		daily_days?: number
		adj_factor_symbols?: number
		/** 独立除权因子同步: 本轮写入/合并的因子行数 */
		adj_written?: number
		enriched_days?: number
		index_count?: number
		index_daily_rows?: number
		index_custom_coverage?: DailySourceCoverage | null
		etf_custom_coverage?: DailySourceCoverage | null
		asset_type?: 'stock' | 'etf'
		earliest_before?: string | null
		earliest_after?: string | null
		requested_start?: string
		history_unchanged?: boolean
		symbols_covered?: number
		etf_daily_rows?: number
		etf_adj_factor_symbols?: number
		requested_gaps?: number
		remaining_gaps?: number
		minute_rows?: number
		minute_added?: number
		minute_updated?: number
		minute_received?: number
		minute_skipped?: number
		minute_source_rows?: number
		minute_rejected?: number
		minute_requested?: number
		distinct_days?: number
		symbols_missing?: number
		coverage_status?: 'full' | 'partial'
		coverage_by_day?: Array<{ date: string; asset_type: 'stock' | 'etf'; level: 'full' | 'partial' | 'unknown' | 'missing'; rows?: number; symbols?: number; complete_symbols?: number; expected_symbols?: number | null }>
		minute_missing?: number
		skipped_stages?: string[]
	} | null
	error: string | null
}

export type PipelineJobSummary = Omit<PipelineJob, 'log'>

// ===== Data status =====
export type IntegrityAsset = 'stock' | 'etf' | 'index'
export type DailyDataRevisions = Partial<Record<IntegrityAsset, string>>

export interface IntegrityReport {
	version: 1
	id: string
	checked_at: string
	start_date: string
	end_date: string
	lookback_days: number
	asset_types: IntegrityAsset[]
	status: 'clean' | 'issues' | 'uncertain' | 'empty'
	repairable_count: number
	uncertain_count: number
	no_data_assets: IntegrityAsset[]
	backup_dir?: string
	repair_error?: string
	data_revisions?: DailyDataRevisions
	issues: {
		asset_type: IntegrityAsset
		asset_label: string
		date: string
		kind: string
		kind_label: string
		reason: string
		repairable: boolean
		symbols: string[]
		symbol_count: number
	}[]
}

interface TableStats {
	rows: number
	earliest_date: string | null
	latest_date: string | null
	symbols_covered: number
	trading_days: number
}

interface DailySourceCoverage {
	missing_symbol_days?: number
	earliest_gap?: string
	status: 'empty' | 'partial' | 'full'
	requested: number
	received: number
	missing: number
	missing_examples: string[]
}

interface MinuteStats extends TableStats {
	raw_basis?: boolean
	checked_days?: number
	full_days?: number
	partial_days?: number
	unknown_days?: number
	earliest_full?: string | null
	latest_full?: string | null
}

interface InstrumentsStats {
	rows: number
	symbols_covered: number
	latest_as_of: string | null
	named: number
}

export interface MinuteMigrateResult {
	status: string
	partitions: number
	converted_symbols: number
	skipped_no_daily: number
	skipped_incomplete: number
	incomplete_dates?: string[]
	failed: number
	marked: boolean
}

export interface DataStatus {
	daily: TableStats | null
	enriched: TableStats | null
	index_daily: TableStats | null
	index_enriched: TableStats | null
	index_instruments: InstrumentsStats | null
	etf_daily: TableStats | null
	etf_enriched: TableStats | null
	etf_instruments: InstrumentsStats | null
	minute: MinuteStats | null
	etf_minute?: MinuteStats | null
	adj_factor: TableStats | null
	instruments: InstrumentsStats | null
	financials: { rows: number; tables: Record<string, { rows: number; symbols: number }> } | null
	storage: {
		daily_files: number
		daily_size_mb: number
		enriched_files: number
		enriched_size_mb: number
		index_daily_files?: number
		index_daily_size_mb?: number
		index_enriched_files?: number
		index_enriched_size_mb?: number
		index_instruments_files?: number
		index_instruments_size_mb?: number
		etf_daily_files?: number
		etf_daily_size_mb?: number
		etf_enriched_files?: number
		etf_enriched_size_mb?: number
		etf_instruments_files?: number
		etf_instruments_size_mb?: number
		etf_adj_factor_files?: number
		etf_adj_factor_size_mb?: number
		etf_minute_files?: number
		etf_minute_size_mb?: number
		minute_files: number
		minute_size_mb: number
		adj_factor_files: number
		adj_factor_size_mb: number
		instruments_files: number
		instruments_size_mb: number
		financials_files?: number
		financials_size_mb?: number
		ext_data_files?: number
		ext_data_size_mb?: number
		total_size_mb: number
	} | null  // 后台统计尚未生成快照时为 null, 不代表无数据
	next_pipeline_run: string | null
	next_instruments_run: string | null
	last_pipeline_run: string | null
	last_instruments_run: string | null
	checked_at: string
	/** 后台刷新或预热/同步/修复期间统计暂不可用或仅为旧缓存, 空值不代表无数据。 */
	stats_pending?: boolean
	indicators_ready?: boolean
}

export interface EnrichedField {
	name: string
	type: string
	desc: string
}

// ===== 扩展数据 =====
export interface ExtDataField {
	name: string
	dtype: string
	label: string
}

/** 拉取接口鉴权方式; Key 本体存 secrets_store, 不出现在配置里 */
export interface ExtPullAuth {
	type: 'none' | 'bearer' | 'header' | 'query'
	header?: string
	param?: string
	/**
	 * 复用已有凭据而非本表专属 Key: 值为 secrets.json 的字段名
	 * (如 "fuyao_api_key")。UI 不暴露, 但保存时必须原样带回, 否则会把
	 * 出厂配方里的凭据引用抹掉。
	 */
	key_ref?: string
}

export interface ExtCollectorParamSchema {
	type?: 'float' | 'int' | 'string' | 'bool' | string
	label?: string
	default?: unknown
	min?: number
	max?: number
}

export interface ExtCollectorItem {
	id: string
	extension_id: string
	label: string
	description: string
	default_mode: 'snapshot' | 'timeseries'
	default_fields: ExtDataField[]
	params_schema: Record<string, ExtCollectorParamSchema>
}

export interface PullConfig {
	url: string
	/** 扩展采集器 ID (如 "auction_scan.market_925"); 与 url 二选一 */
	collector?: string | null
	/** 扩展采集器自定义参数 (透传给后端 ExtCollectorContext.params) */
	collector_params?: Record<string, unknown> | null
	method: string
	headers?: Record<string, string>
	body?: string | null
	response_path: string
	field_map?: Record<string, string>
	schedule_minutes: number
	/** 间隔秒数 (10~2592000): 配置后优先于 schedule_minutes 生效; null/缺省=分钟制 */
	schedule_seconds?: number | null
	enabled: boolean
	/** 每日固定拉取时刻 "HH:MM" (北京时间): 配置后忽略间隔, 每天该时刻拉一次; null=间隔制 */
	schedule_time?: string | null
	/** 固定时刻重复周期: daily=每天 | weekly=每周 | monthly=每月 (仅 schedule_time 生效) */
	schedule_period?: 'daily' | 'weekly' | 'monthly' | null
	/** weekly: 1=周一..7=周日; monthly: 1..31 (短月无该日则该月跳过) */
	schedule_day?: number | null
	/** 仅交易日: 跳过周六日 (节假日无法离线判定, 仍会按期尝试) */
	schedule_trading_only?: boolean
	last_run?: string | null
	last_status?: string | null
	last_message?: string | null
	last_rows?: number | null
	next_run?: string | null
	time_window_start?: string | null
	time_window_end?: string | null
	/** 接口按日查询的参数名 (如 "date"): 配置后支持历史回补 */
	date_param?: string | null
	/** 日期参数值的格式: iso=YYYY-MM-DD / compact=YYYYMMDD / ts_s=unix秒 / ts_ms=unix毫秒 (该交易日北京 00:00) */
	date_format?: string
	/** 日内序列表时间列名 (如 "ts"): 配置后同 symbol 允许多行 (按 symbol+时间列去重), 用于集合竞价等多盘数据 */
	time_field?: string | null
	/** 序列粒度: auto=按数据形态自动判断 | intraday=日内多盘 | daily=日级别 (决定 series 口径与列表迷你图形态) */
	granularity?: 'auto' | 'intraday' | 'daily'
	/** 增量续传参数名 (如 "since"): 每次拉取自动带上本地目标日分区时间列最大值, 源只返回其后数据; 需先配置 time_field */
	since_param?: string | null
	/** 全量兜底时刻 (HH:MM): 过了该时刻不带增量游标整日重拉一次, 补齐盘中缺口; 依赖 since_param */
	full_pull_after?: string | null
	auth?: ExtPullAuth | null
	/** 单次拉取请求超时 (秒), 默认 30 */
	timeout_seconds?: number
	/** 分页协议 (仅 GET): 页码参数名 (如 "page"), 配置后按页循环拉取 */
	page_param?: string | null
	/** 每页条数参数名 (如 "pageSize"), 配合 page_size 一起发送 */
	page_size_param?: string | null
	/** 每页条数值 (>0 且配置 page_size_param 才发送); 也用于短页判停 */
	page_size?: number
	/** 起始页码 (有的接口从 0 计数), 默认 1 */
	page_start?: number
	/** 分页安全上限, 默认 20 (防接口永远返回数据拖死循环) */
	max_pages?: number
	/**
	 * 两级拉取配方 (目录 → 逐条目明细): 数据源只给「类别清单」+「单类别成员」,
	 * 需要扇出请求再反转行方向时使用 (如同花顺概念/行业)。配置后通用拉取
	 * 自动走上这条路径, 无需任何按表硬编码。
	 */
	fanout?: PullFanout | null
}

export interface PullFanout {
	/** 第二级请求地址 */
	url: string
	/** 第二级请求的查询参数名, 取值为第一级条目的 id_field */
	param: string
	/** 第一级条目中作为第二级参数的字段 */
	id_field: string
	/** 第一级条目中作展示名的字段 (可选, 仅用于告警文案) */
	label_field?: string
	/** 第二级响应里成员数组的 dot-path (留空 = 响应本身即数组) */
	items_path?: string
	/** 成员对象里取标的代码的字段 */
	member_id_field: string
	/** 成员对象里取标的名称的字段 (可选) */
	member_label_field?: string
	/** 输出列名: 标的代码 */
	symbol_col: string
	/** 输出列名: 标的名称 */
	name_col: string
	/** 输出列名: 拼接后的类别 */
	value_col: string
	/** 多类别拼接符 (概念用 ";", 行业层级用 "-") */
	separator?: string
	concurrency?: number
	retries?: number
}

export interface ExtDataBackfillResult {
	status: string
	total_days: number
	fetched: number
	skipped_existing: number
	empty: number
	failed: { date: string; reason: string }[]
	rows_written: number
}

export interface ExtDataDetectUrlRequest {
	url: string
	method?: string
	headers?: Record<string, string>
	body?: string
	response_path?: string
	field_map?: Record<string, string>
	/** 探测超时 (秒), 默认 30 */
	timeout_seconds?: number
}

export interface ExtDataDetectUrlResult {
	status: string
	total_rows: number
	response_path: string
	response_path_candidates: string[]
	fields: ExtDataField[]
	symbol_candidates: string[]
	code_candidates: string[]
	preview: Record<string, unknown>[]
}

export interface ExtDataConfig {
	id: string
	label: string
	mode: 'snapshot' | 'timeseries'
	market_level?: boolean
	fields: ExtDataField[]
	description?: string
	symbol_map?: Record<string, string>
	code_map?: Record<string, string>
	created_at: string
	updated_at: string
	latest_sync_date?: string | null
	date_range?: string[] | null
	/** 日内多盘表最新分区的盘次概览; 非多盘表为 null */
	plate?: { date: string; plates: number; from: string; to: string; granularity: 'intraday' | 'daily' } | null
	/** 生效序列粒度 (显式声明 > 数据形态判断): intraday | daily; snapshot 表为 null */
	granularity_effective?: 'intraday' | 'daily' | null
	/** 当前是否处于采集中 (服务端内存状态，重启归零) */
	running?: boolean
	pull?: PullConfig | null
}

export interface ExtDataConfigPreview {
	id: string
	label: string
	mode: 'snapshot' | 'timeseries'
	fields: ExtDataField[]
	field_count: number
	conflict: boolean
	requires_key: boolean
	has_pull: boolean
	pull_url?: string | null
	pull_method?: string | null
	warnings: string[]
}

export interface ExtDataRowsResult {
	id: string
	label: string
	mode: 'snapshot' | 'timeseries'
	date: string | null
	/** 时序表已有分区日期列表 (按日期倒序 YYYY-MM-DD) */
	dates?: string[]
	total: number
	limit: number
	fields: ExtDataField[]
	rows: Record<string, any>[]
}

export interface DimensionMembersResult {
	id: string
	label: string
	date: string | null
	field: string
	value: string
	total: number
	limit: number
	rows: Record<string, any>[]
}

export interface DimensionIntradayPoint {
	time: string
	sector: number | null
	market: number | null
}

export interface DimensionIntradayResult {
	status: 'ok' | 'no_data' | 'empty'
	reason?: string | null
	date?: string | null
	basis?: 'prev_close' | 'first_close' | 'mixed' | null
	member_count?: number
	members_with_minute?: number
	points: DimensionIntradayPoint[]
}

export interface AnalysisColumn {
	field: string
	label?: string
	type?: 'string' | 'number' | 'percent' | 'amount' | 'date'
	width?: number | null
	sortable?: boolean
	precision?: number | null
	format?: string | null
	aggregate?: 'count' | 'avg' | 'sum' | 'min' | 'max' | null
	visible?: boolean
}

export interface AnalysisMenu {
	id: string
	label: string
	icon: string
	data_source: string
	template: 'dimension_rank' | 'ranking' | 'table' | 'url'
	/** url 嵌入型模板: 内嵌的 http(s) 地址 (仅 template='url' 有值) */
	url?: string | null
	dimension_field?: string | null
	rank_field?: string | null
	group_columns: AnalysisColumn[]
	detail_columns: AnalysisColumn[]
	default_sort?: { field: string; order: 'asc' | 'desc' } | null
	visible: boolean
	order: number
	created_at?: string | null
	updated_at?: string | null
	builtin?: boolean
}

export type DataDirChangeMode = 'migrate' | 'rebind'

export interface DataDirIssue {
	code: string
	message: string
}

export interface DataDirStatus {
	data_dir: string
	deployment_mode: 'desktop' | 'source' | 'docker'
	source: 'env' | 'dotenv' | 'desktop_config' | 'default'
	pinned: boolean
	env_overridden: boolean
	can_modify_in_ui: boolean
	can_auto_migrate: boolean
	default_data_dir: string
	env_file?: string | null
	bootstrap_config_path?: string | null
	previous_data_dir?: string | null
	previous_cleanup_pending: boolean
	cleanup_ticket?: string | null
	previous_dir_stats?: { bytes: number; files: number } | null
	pending_migration?: {
		id: string
		mode: DataDirChangeMode
		source: string
		target: string
		created_at: string
		state: string
	} | null
	source_stats: { bytes: number; files: number }
	disk_stats: { free_bytes: number | null; total_bytes: number | null }
}

export interface DataDirPreflightResult {
	ok: boolean
	mode: DataDirChangeMode
	source_dir?: string
	requested_target: string
	resolved_target: string
	auto_appended_subdir: boolean
	errors: DataDirIssue[]
	warnings: DataDirIssue[]
	source_stats?: { bytes: number; files: number }
	target_info?: {
		exists: boolean
		is_empty: boolean
		has_tsp_signature: boolean
		matched_entries: string[]
		entry_count: number
	}
	disk_stats?: {
		target_free_bytes: number | null
		target_total_bytes: number | null
		required_bytes: number | null
		same_device: boolean | null
	}
	active_tasks: { kind: string; label: string; detail: string }[]
}

export interface DataDirApplyResult {
	ok: boolean
	action: 'migrate' | 'rebind' | 'dotenv_updated'
	migration_id?: string
	target: string
	restarting: boolean
	message: string
}

export interface DataDirCleanupResult {
	ok: boolean
	action: 'deleted' | 'dismissed' | 'partial' | 'noop' | 'already_missing'
	previous_data_dir?: string | null
	remaining_errors?: string[]
	message?: string
}
