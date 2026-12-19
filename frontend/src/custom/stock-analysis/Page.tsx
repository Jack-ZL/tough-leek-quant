import { useState, useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Sparkles, LineChart, History as HistoryIcon, Loader2, ExternalLink, Bell, AlertTriangle } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { StockFinancialSearch } from '@/components/financials/StockFinancialSearch'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { LastStockChip } from '@/components/LastStockChip'
import { AnalysisKChart, type PriceLevel, type LevelType } from '@/components/stock-analysis/AnalysisKChart'
import { StockProfilePanel } from '@/components/stock-analysis/StockProfilePanel'
import { PriceAlertDialog } from '@/components/stock-analysis/PriceAlertDialog'
import { api, type HkDailyResponse, type KlineDailyResponse } from '@/lib/api'
import { useLastStock } from '@/lib/useLastStock'
import { QK } from '@/lib/queryKeys'
import { symbolMarket } from '@/lib/marketContent'
import { DEFAULT_MARKET } from '@/lib/market'
import { useMarket } from '@/lib/marketStore'
import { STOCK_SEARCH_CONFIG, PRICE_ALERT_SUPPORT } from '@/lib/stock-analysis-market-support'
import { fmtAssetPrice, pricePrecision } from '@/lib/format'
import { toast } from '@/components/Toast'
import {
	startAnalysis, findTodayReport, useHistoryReports,
	deleteReport, openHistoryReport, loadHistory, verdictTone,
} from '@/lib/stockAnalysisStore'

/**
 * 个股分析页 —— 日 K + 关键价位(压力/支撑/密集区/枢轴/前高前低)+ AI 四维分析。
 *
 * 与财务分析页的区别:
 *  - 以【行情 + 关键价位】为视觉主体(专用日 K 图表,不复用个股对话框图表)
 *  - AI 分析输出客观技术状态与风险提示(非买卖建议、非财务质量评级)
 *  - 报告胶囊用蓝色系,与财务分析(紫色)并存
 */
export function StockAnalysis() {
	const [symbol, setSymbol] = useState<string>('')
	const [name, setName] = useState<string>('')
	const [checking, setChecking] = useState(false)
	const [confirmReport, setConfirmReport] = useState<{ id: string; created_at: string; focus: string } | null>(null)
	const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
	const [showPriceAlerts, setShowPriceAlerts] = useState(false)
	// 看板最新日K收盘价(两市场 rows 同型), 供点位提醒弹窗做现价基准;
	// 关键价位端点由弹窗内另行查询(后端按 market 分派), 现价基准统一由看板供给。
	const [latestClose, setLatestClose] = useState<number | null>(null)
	const { last: lastStock, remember: rememberStock } = useLastStock('stock-analysis')
	// 搜索范围跟全局市场走(港股态搜港股表); 市场差异住适配器表, 组件不写市场分支。
	const market = useMarket()
	const search = STOCK_SEARCH_CONFIG[market]
	// 点位提醒能力跟**标的**的市场走(与看板分派同判据): 切全局市场后「上次查看」
	// 仍可能恢复另一市场的标的。展示层兜底默认市场仅供渲染, 不进查询参数。
	const alertSupport = PRICE_ALERT_SUPPORT[symbolMarket(symbol) ?? DEFAULT_MARKET]

	// 进入页面立即加载历史报告(供右侧常驻列表)。store 内部有 historyLoaded 去重, 重复调用安全。
	useEffect(() => {
		loadHistory()
	}, [])

	// 自动恢复上次选中的股票(切走再回来不丢)。useLastStock 的 last 来自 localStorage, 同步可用。
	useEffect(() => {
		if (!symbol && lastStock) {
			setSymbol(lastStock.symbol)
			setName(lastStock.name)
		}
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [])

	const onSelect = (sym: string, nm: string) => {
		setSymbol(sym)
		setName(nm)
		setConfirmReport(null)
		setShowPriceAlerts(false)
		setLatestClose(null)
		rememberStock(sym, nm)
	}

	const handleAnalyze = async () => {
		if (!symbol || checking) return
		setChecking(true)
		try {
			// 当日已分析过 → 二次确认(查看今日报告 / 重新分析)
			const today = await findTodayReport(symbol)
			if (today) {
				setConfirmReport({ id: today.id, created_at: today.created_at, focus: today.focus })
			} else {
				await doAnalysis()
			}
		} catch {
			await doAnalysis()
		} finally {
			setChecking(false)
		}
	}

	const doAnalysis = async () => {
		const r = await startAnalysis(symbol, name)
		if (r.error) toast(r.error, 'error')
	}

	return (
		<>
			<PageHeader
				title="个股分析"
				subtitle="日 K · 关键价位 · AI 四维分析(技术 / 基本面 / 财务 / 消息面)"
				right={
					<div className="flex items-center gap-2">
						<LastStockChip stock={lastStock} onSelect={onSelect} />
					</div>
				}
			/>

			<div className="w-full px-8 py-6 space-y-6">
				{/* 搜索栏 */}
				<div className="flex items-center gap-3">
					<div className="w-72">
						<StockFinancialSearch onSelect={onSelect} market={market} assetTypes={search.assetTypes} placeholder={search.placeholder ?? undefined} />
					</div>
					{symbol && (
						<>
							<button
								onClick={() => setPreviewSymbol(symbol)}
								title="查看个股日 K 详情"
								className="group flex items-center gap-2 text-sm rounded-md px-1.5 py-0.5 -mx-1.5 hover:bg-elevated transition-colors"
							>
								<span className="text-foreground font-medium group-hover:text-sky-300 transition-colors">{name || symbol}</span>
								<span className="text-[10px] font-mono text-muted">{symbol}</span>
								<ExternalLink className="h-3 w-3 text-muted opacity-0 group-hover:opacity-100 transition-opacity" />
							</button>
							<button
								onClick={handleAnalyze}
								disabled={checking}
								className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn bg-gradient-to-r from-sky-500/25 to-blue-500/15 border border-sky-400/30 text-sky-300 text-xs font-medium hover:from-sky-500/35 hover:to-blue-500/25 transition-all disabled:opacity-40 disabled:cursor-not-allowed"
							>
								{checking ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> :
									<Sparkles className="h-3.5 w-3.5" />}
								AI 个股分析
							</button>
							<button
								onClick={() => setShowPriceAlerts(true)}
								disabled={!alertSupport.supported}
								className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn border border-sky-400/25 bg-sky-400/[0.08] text-sky-300 text-xs font-medium hover:border-sky-400/40 hover:bg-sky-400/[0.12] transition-all disabled:opacity-40 disabled:cursor-not-allowed"
								title={alertSupport.hint ?? '设置价格点位提醒'}
							>
								<Bell className="h-3.5 w-3.5" />
								点位提醒
							</button>
						</>
					)}
				</div>

				{/* 主体:左侧当前个股看板 + 右侧常驻历史报告 */}
				<div className="grid grid-cols-[1fr_288px] gap-6 items-start">
					<div className="min-w-0 space-y-6">
						{!symbol ? (
							<EmptyState
								icon={LineChart}
								title="选择一只股票开始分析"
								hint="搜索代码或名称,查看日 K 与关键价位,并可让 AI 进行技术面 / 基本面 / 财务面 / 消息面四维综合分析。"
							/>
						) : (
							<>
								<StockAnalysisBoard symbol={symbol} onLatestClose={setLatestClose} />
								{/* P1-13: 个股资料(解禁/质押/回购/股东户数), 免费源直连 */}
								<StockProfilePanel symbol={symbol} />
							</>
						)}
					</div>
					<HistorySidebar />
				</div>
			</div>

			{/* 二次确认:已有历史报告 */}
			{confirmReport && (
				<ConfirmModal
					report={confirmReport}
					onView={() => {
						openHistoryReport(confirmReport.id);
						setConfirmReport(null)
					}}
					onRedo={async () => {
						setConfirmReport(null);
						await doAnalysis()
					}}
					onClose={() => setConfirmReport(null)}
				/>
			)}

			{/* 个股日 K 详情对话框(点击名称/代码打开) */}
			<StockPreviewDialog
				symbol={previewSymbol}
				name={previewSymbol === symbol ? name : undefined}
				triggerInfo={null}
				onClose={() => setPreviewSymbol(null)}
			/>

			{showPriceAlerts && symbol && alertSupport.supported && (
				<PriceAlertDialog
					key={symbol}
					symbol={symbol}
					name={name}
					initialCurrentPrice={latestClose}
					onClose={() => setShowPriceAlerts(false)}
				/>
			)}
		</>
	)
}

// ===== 分析看板:日 K + 关键价位 =====
// 导出供市场路由回归测试 (Page.board.test.tsx) 直接挂载, 不经父页选股流程。
export function StockAnalysisBoard({ symbol, onLatestClose }: {
	symbol: string
	/** 最新日K收盘价回调(两市场 rows 同型); 父页用作点位提醒弹窗的现价基准。 */
	onLatestClose?: (close: number | null) => void
}) {
	// 港股个股日K走独立端点 /api/hk/daily (前复权 + 全套指标): /api/kline/daily
	// 只读 A 股 enriched, 港股代码会静默返回空 rows → 误报「暂无日K」。判据用
	// symbolMarket (按显式后缀, 不兜底 CN); 两市场缓存键前缀互斥 (hk-daily / kline),
	// 行类型同为 KlineRow[] 故图表直接复用, limit_* 恒 null 是港股无涨跌停的正确行为。
	const isHk = symbolMarket(symbol) === 'HK'
	// 港股仍走独立日K端点; A 股 rows 改由关键价位端点一并返回(与图表同一快照),
	// 空库时沿用日 K 接口补数后重算 — 两路互斥, 不重复拉取。
	const kline = useQuery<HkDailyResponse | KlineDailyResponse, Error>({
		// QK 集中键 (start/end 空串 = 滚动最近窗口, 无日期边界)。收益: 键进集中
		// 管理, 且 useQuoteStream 的焦点股增量合并对无边界键生效 — 此前私拼 3 元
		// 键永远修补不到; 注意合并依赖 _focusSymbol (预览弹窗设置焦点), 看板单独
		// 打开时仍靠 60s staleTime 重拉, 与其他日K入口的键 (带真实日期) 不共享。
		// 港股未接入 quote_service 全市场轮询, 增量合并不适用, 同样靠 60s 重拉。
		queryKey: QK.hkDaily(symbol, '', '', 250),
		queryFn: (): Promise<HkDailyResponse | KlineDailyResponse> => api.hkDaily(symbol, { limit: 250 }),
		enabled: !!symbol && isHk,
		staleTime: 60_000,
		placeholderData: (prev: any, prevQuery: any) =>
			(prevQuery?.queryKey as readonly unknown[] | undefined)?.[1] === symbol ? prev : undefined,
	})

	const levelsQ = useQuery({
		queryKey: QK.stockLevels(symbol),
		queryFn: async () => {
			const result = await api.stockAnalysisLevels(symbol, 250)
			if (isHk || result.rows?.length) return result
			// 沿用日 K 接口的空库补数能力，补齐后用同一快照重新计算价位和图表。
			const daily = await api.klineDaily(symbol, 500)
			if (!result.rows) return { ...result, rows: daily.rows.slice(-250) }
			return daily.rows.length ? api.stockAnalysisLevels(symbol, 250) : result
		},
		enabled: !!symbol,
		staleTime: 60_000,
	})

	const rows = (isHk ? kline.data?.rows : levelsQ.data?.rows) ?? []
	// 最新收盘价取自日K rows(CN/HK 同型), 不依赖 CN 关键价位端点的 close。
	const latestClose = rows.length > 0 ? rows[rows.length - 1].close : null
	useEffect(() => {
		onLatestClose?.(latestClose)
	}, [latestClose, onLatestClose])

	const primary = isHk ? kline : levelsQ
	if (primary.isLoading) {
		return <div className="flex items-center justify-center py-20"><Loader2 className="h-5 w-5 animate-spin text-muted" /></div>
	}

	if (primary.isError) {
		return (
			<EmptyState
				icon={AlertTriangle}
				title="日 K 数据加载失败"
				hint="请检查网络或数据源配置后重试。"
			/>
		)
	}

	if (rows.length === 0) {
		// 港股空态按 empty_reason 归因 (后端 enriched 缺失时刻意不回退原始价):
		// no_daily → 引导同步港股日K; no_enriched → 引导重算 enriched (复权因子可能不全)。
		const hkReason = isHk ? (kline.data as HkDailyResponse | undefined)?.empty_reason : null
		const hint = isHk
			? hkReason === 'no_enriched'
				? '港股日 K 已同步但指标未算出(可能复权因子不全),请到「数据管理 → 港股」重算 enriched。'
				: '该港股尚未同步日 K,请到「数据管理 → 港股」同步。'
			: '该标的尚未同步日 K,请先在数据页或自选页同步。'
		return <EmptyState icon={LineChart} title="暂无日 K 数据" hint={hint} />
	}

	const levels = (levelsQ.data?.levels ?? {}) as Record<LevelType, PriceLevel[]>

	// 涨跌色:最后一根 K 线收 vs 前一根收(无前日则按开收判断)
	const last = rows[rows.length - 1]
	const prev = rows[rows.length - 2]
	const curClose = levelsQ.data?.close
	const isUp = prev ? (last.close >= prev.close) : (last.close >= last.open)

	return (
		<div className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
			<div className="px-4 py-3 border-b border-border/40">
				<div className="flex items-center justify-between gap-2">
					<div className="flex items-center gap-2 min-w-0">
						<LineChart className="h-4 w-4 text-sky-400 shrink-0" />
						<span className="text-sm font-medium text-foreground">关键价位分析</span>
					</div>
					<div className="flex items-baseline gap-2 shrink-0">
						<span className="text-[10px] text-muted">{rows.length} 个交易日</span>
						<span className="text-[10px] text-muted/60">·</span>
						<span className="text-[10px] text-muted">最新收盘</span>
						<span className={`text-[16px] leading-6 font-mono font-bold ${isUp ? 'text-bull' : 'text-bear'}`}>
							{fmtAssetPrice(curClose, levelsQ.data?.asset_type)}
						</span>
					</div>
				</div>
			</div>
			<div className="p-3">
				<AnalysisKChart
					rows={rows}
					levels={levels}
					series={levelsQ.data?.series}
					seriesDates={levelsQ.data?.dates}
					defaultLevelTypes={['sr', 'pivot', 'keltner_s']}
					scopeKey={symbol}
					precision={pricePrecision(levelsQ.data?.asset_type)}
					height={480}
				/>
			</div>
		</div>
	)
}

// ===== 左侧常驻:历史报告侧栏(所有股票,按时间倒序平铺) =====
function HistorySidebar() {
	const { reports, loaded } = useHistoryReports()

	return (
		<aside className="self-start sticky top-0">
			<div className="rounded-card border border-border/60 bg-surface/40 overflow-hidden">
				<div className="px-3 py-2.5 border-b border-border/40 flex items-center gap-2">
					<HistoryIcon className="h-3.5 w-3.5 text-sky-400 shrink-0" />
					<span className="text-xs font-medium text-foreground">历史报告</span>
					{loaded && reports.length > 0 && (
						<span className="ml-auto text-[10px] text-muted">{reports.length}</span>
					)}
				</div>

				{!loaded ? (
					<div className="flex items-center justify-center py-16">
						<Loader2 className="h-4 w-4 animate-spin text-muted" />
					</div>
				) : reports.length === 0 ? (
					<div className="px-3 py-10 text-center">
						<p className="text-xs text-muted">还没有任何个股分析报告</p>
						<p className="text-[10px] text-muted/60 mt-1">选一只股票,点「AI 个股分析」生成</p>
					</div>
				) : (
					<div className="max-h-[calc(100vh-220px)] overflow-y-auto p-2 space-y-1.5">
						{reports.map(r => (
							<div
								key={r.id}
								className="group rounded-lg border border-border/40 bg-elevated/20 p-2.5 hover:border-border hover:bg-elevated/40 transition-colors"
							>
								<div className="flex items-center justify-between gap-2">
									<button
										onClick={() => openHistoryReport(r.id)}
										className="flex-1 text-left min-w-0"
									>
										<div className="flex items-center gap-1.5 min-w-0">
											<span className="text-xs font-medium text-foreground truncate">{r.name || r.symbol}</span>
											<span className="text-[10px] font-mono text-muted shrink-0">{r.symbol}</span>
										</div>
										<div className="mt-0.5 flex items-center gap-2 text-[10px] text-muted">
											<span>{fmtRelative(r.created_at)}</span>
											{r.close != null &&
												<span className="font-mono">价 {fmtAssetPrice(r.close, r.asset_type)}</span>}
											{/* 研判卡方向标签 (红多绿空); ok=false 不显示, 详情在报告里看 */}
											{r.verdict?.ok && (
												<span className={
													verdictTone(r.verdict.direction) === 'bull' ? 'text-bull shrink-0'
														: verdictTone(r.verdict.direction) === 'bear' ? 'text-bear shrink-0'
															: 'shrink-0'
												}>🧭 {r.verdict.direction}</span>
											)}
											{r.focus &&
												<span className="text-sky-300/70 truncate">关注: {r.focus}</span>}
											{/* P1-15 模型归属: 历史列表标出生成时用的模型 (老报告无此字段不显示) */}
											{r.model && (
												<span className="shrink-0 truncate text-muted"
													title={`生成模型: ${r.model}${r.profile_id ? ` (档案 ${r.profile_id})` : ''}`}>
													🤖 {r.model}
												</span>
											)}
										</div>
										{r.summary && (
											<div className="mt-1 text-[11px] text-muted truncate">{r.summary}</div>
										)}
									</button>
									<button
										onClick={() => {
											deleteReport(r.id);
											toast('已删除', 'success')
										}}
										className="shrink-0 text-[10px] text-muted/60 hover:text-danger transition-colors px-1 py-0.5 opacity-0 group-hover:opacity-100"
										title="删除"
									>
										删除
									</button>
								</div>
							</div>
						))}
					</div>
				)}
			</div>
		</aside>
	)
}

// ===== 二次确认弹窗 =====
function ConfirmModal({ report, onView, onRedo, onClose }: {
	report: { id: string; created_at: string; focus: string }
	onView: () => void
	onRedo: () => void
	onClose: () => void
}) {
	return (
		<div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm p-4" onClick={onClose}>
			<div
				className="w-full max-w-sm bg-surface border border-border rounded-2xl p-5 shadow-2xl"
				onClick={e => e.stopPropagation()}
			>
				<div className="flex items-center gap-2 mb-2">
					<HistoryIcon className="h-4 w-4 text-sky-400" />
					<span className="text-sm font-medium text-foreground">该个股已有分析报告</span>
				</div>
				<p className="text-xs text-secondary leading-relaxed mb-1">
					最近一次报告生成于 <span className="text-foreground">{fmtRelative(report.created_at)}</span>。
				</p>
				{report.focus && <p className="text-xs text-muted mb-1">关注点: {report.focus}</p>}
				<p className="text-xs text-muted mb-4">可直接查看历史,或重新生成一份新报告。</p>
				<div className="flex gap-2">
					<button onClick={onView}
						className="flex-1 h-8 rounded-lg bg-elevated border border-border text-xs text-secondary hover:text-foreground transition-colors">
						查看历史
					</button>
					<button onClick={onRedo}
						className="flex-1 h-8 rounded-lg bg-gradient-to-r from-sky-500/20 to-blue-500/15 border border-sky-400/30 text-xs text-sky-300 hover:from-sky-500/30 transition-all">
						重新分析
					</button>
				</div>
			</div>
		</div>
	)
}

function fmtRelative(iso: string): string {
	try {
		const t = new Date(iso).getTime()
		const diff = Date.now() - t
		if (diff < 60_000) return '刚刚'
		if (diff < 3600_000) return `${Math.floor(diff / 60_000)} 分钟前`
		if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} 小时前`
		if (diff < 7 * 86400_000) return `${Math.floor(diff / 86400_000)} 天前`
		return new Date(iso).toLocaleDateString('zh-CN')
	} catch {
		return iso
	}
}
