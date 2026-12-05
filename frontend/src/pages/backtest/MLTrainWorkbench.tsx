import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
	Activity,
	AlertTriangle,
	BrainCircuit,
	CheckCircle2,
	Clock3,
	LoaderCircle,
	Play,
	RefreshCw,
	Search,
	Square,
	Upload,
} from 'lucide-react'
import { EmptyState } from '@/components/EmptyState'
import { toast } from '@/components/Toast'
import { StockNameButton } from '@/components/dashboard/shared'
import {
	api,
	type FactorColumn,
	type MlMonitorRun,
	type MlPredictRun,
	type MlPredictStartPayload,
	type MlTrainRun,
	type MlTrainStartPayload,
	type MlTrainTuneParams,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { selectableDefinitions, definitionOptionLabel } from '@/lib/definitionOptions'

const INPUT = 'h-8 w-full rounded-input border border-border bg-surface px-2 text-xs text-foreground outline-none transition-colors focus:border-accent'
const LABEL = 'mb-1 block text-[10px] font-medium text-secondary'
const SUCCESS = new Set(['succeeded'])
const ACTIVE = new Set(['queued', 'running', 'cancelling'])

/** 已发布模型的生命周期状态 (监控区展示, 与因子库同一套语义) */
const FACTOR_STATUS_META: Record<string, { label: string; dot: string; text: string }> = {
	active: { label: '激活', dot: 'bg-bull', text: 'text-bull' },
	watch: { label: '观察', dot: 'bg-amber-400', text: 'text-amber-500' },
	retired: { label: '退役', dot: 'bg-danger/70', text: 'text-danger/80' },
	draft: { label: '草稿', dot: 'bg-muted', text: 'text-muted' },
}

interface Draft {
	assetType: 'stock' | 'etf'
	factors: string[]
	horizon: number
	trainBars: number
	testBars: number
	maxSymbols: number
	start: string
	end: string
	seed: string
	nTrials: number
	force: boolean
}

const DEFAULT_DRAFT: Draft = {
	assetType: 'stock',
	factors: [],
	horizon: 5,
	trainBars: 120,
	testBars: 20,
	maxSymbols: 600,
	start: '',
	end: '',
	seed: '',
	nTrials: 0,
	force: false,
}

/** Optuna 6 个搜索维度的展示元信息 (顺序与后端账本一致) */
const TUNE_PARAM_META: Array<{ key: keyof MlTrainTuneParams; label: string; digits: number }> = [
	{ key: 'num_leaves', label: '叶数', digits: 0 },
	{ key: 'learning_rate', label: '学习率', digits: 4 },
	{ key: 'min_data_in_leaf', label: '叶最小样本', digits: 0 },
	{ key: 'feature_fraction', label: '特征采样', digits: 2 },
	{ key: 'bagging_fraction', label: '行采样', digits: 2 },
	{ key: 'lambda_l2', label: 'L2', digits: 2 },
]

const DRAFT_KEY = 'ml_train_workbench_draft_v1'

function loadDraft(): Draft {
	try {
		const raw = localStorage.getItem(DRAFT_KEY)
		if (raw) return { ...DEFAULT_DRAFT, ...(JSON.parse(raw) as Partial<Draft>) }
	} catch { /* ignore */ }
	return DEFAULT_DRAFT
}

function formatNumber(value: number | null | undefined, digits = 2) {
	if (value == null || !Number.isFinite(value)) return '—'
	return value.toFixed(digits)
}

function formatPct(value: number | null | undefined, digits = 1) {
	if (value == null || !Number.isFinite(value)) return '—'
	return `${(value * 100).toFixed(digits)}%`
}

function statusLabel(status?: string) {
	switch (status) {
		case 'queued': return '排队中'
		case 'running': return '运行中'
		case 'cancelling': return '取消中'
		case 'cancelled': return '已取消'
		case 'succeeded': return '已完成'
		case 'failed': return '失败'
		default: return status || '—'
	}
}

function StatusIcon({ status }: { status?: string }) {
	if (status && ACTIVE.has(status)) return <LoaderCircle className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
	if (status && SUCCESS.has(status)) return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-success" />
	if (status === 'failed') return <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-danger" />
	return <Clock3 className="h-3.5 w-3.5 shrink-0 text-muted" />
}

export function MLTrainWorkbench() {
	const queryClient = useQueryClient()
	const [draft, setDraft] = useState<Draft>(loadDraft)
	const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
	const [factorQuery, setFactorQuery] = useState('')
	const [predictDate, setPredictDate] = useState('')
	const [predictTopN, setPredictTopN] = useState(50)

	useEffect(() => {
		localStorage.setItem(DRAFT_KEY, JSON.stringify(draft))
	}, [draft])

	// 因子清单与批量筛选同源 (注册表), 归档因子仅在已选时保留可见
	const columns = useQuery({
		queryKey: QK.factorColumns,
		queryFn: api.factorColumns,
	})
	const factorGroups = useMemo(() => {
		const query = factorQuery.trim().toLowerCase()
		const groups: Record<string, FactorColumn[]> = {}
		for (const column of selectableDefinitions(columns.data?.columns ?? [], draft.factors)) {
			if (query && !`${column.id} ${column.label} ${column.desc}`.toLowerCase().includes(query)) continue
			;(groups[column.group] ??= []).push(column)
		}
		return groups
	}, [columns.data, factorQuery, draft.factors])

	const toggleFactor = (factorName: string) => {
		setDraft(current => ({
			...current,
			factors: current.factors.includes(factorName)
				? current.factors.filter(name => name !== factorName)
				: [...current.factors, factorName],
		}))
	}

	const runsQuery = useQuery({
		queryKey: QK.mlTrainRuns,
		queryFn: () => api.mlTrainRuns(30),
		refetchInterval: query => {
			const items = query.state.data?.items ?? []
			return items.some(run => ACTIVE.has(run.status)) ? 4000 : false
		},
	})

	// 默认选中最近一个 run
	useEffect(() => {
		if (!selectedRunId && runsQuery.data?.items.length) {
			setSelectedRunId(runsQuery.data.items[0].run_id)
		}
	}, [runsQuery.data, selectedRunId])

	const selectedInList = useMemo(
		() => runsQuery.data?.items.find(run => run.run_id === selectedRunId) ?? null,
		[runsQuery.data, selectedRunId],
	)
	const selectedActive = !!selectedInList && ACTIVE.has(selectedInList.status)

	const runQuery = useQuery({
		queryKey: QK.mlTrainRun(selectedRunId ?? ''),
		queryFn: () => api.mlTrainRun(selectedRunId!),
		enabled: !!selectedRunId,
		refetchInterval: selectedActive ? 4000 : false,
	})

	const run: MlTrainRun | null = runQuery.data ?? selectedInList

	const start = useMutation({
		mutationFn: (payload: MlTrainStartPayload) => api.mlTrainStart(payload),
		onSuccess: created => {
			queryClient.invalidateQueries({ queryKey: QK.mlTrainRuns })
			setSelectedRunId(created.run_id)
			toast('训练任务已启动', 'success')
		},
		onError: error => toast(`启动失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	const cancel = useMutation({
		mutationFn: (runId: string) => api.mlTrainCancel(runId),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: QK.mlTrainRuns })
			if (selectedRunId) queryClient.invalidateQueries({ queryKey: QK.mlTrainRun(selectedRunId) })
			toast('已请求取消', 'success')
		},
		onError: error => toast(`取消失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	const publish = useMutation({
		mutationFn: (runId: string) => api.mlTrainPublish(runId),
		onSuccess: result => {
			toast(`已发布草稿因子 · ${result.id} (可在因子库激活)`, 'success')
		},
		onError: error => toast(`发布失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	// 预测运行历史: 列表按创建时间倒序, 客户端过滤当前训练 run 取最新一条
	const predictRunsQuery = useQuery({
		queryKey: QK.mlPredictRuns,
		queryFn: () => api.mlPredictRuns(30),
		refetchInterval: query => {
			const items = query.state.data?.items ?? []
			return items.some(item => ACTIVE.has(item.status)) ? 4000 : false
		},
	})
	const predictInList = useMemo(() => {
		if (!selectedRunId) return null
		return predictRunsQuery.data?.items.find(item => item.request.train_run_id === selectedRunId) ?? null
	}, [predictRunsQuery.data, selectedRunId])
	const predictActive = !!predictInList && ACTIVE.has(predictInList.status)
	const predictRunQuery = useQuery({
		queryKey: QK.mlPredictRun(predictInList?.run_id ?? ''),
		queryFn: () => api.mlPredictRun(predictInList!.run_id),
		enabled: !!predictInList,
		refetchInterval: predictActive ? 4000 : false,
	})
	const predictRun: MlPredictRun | null = predictRunQuery.data ?? predictInList

	const predictStart = useMutation({
		mutationFn: (payload: MlPredictStartPayload) => api.mlPredictStart(payload),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: QK.mlPredictRuns })
			toast('预测任务已启动', 'success')
		},
		onError: error => toast(`启动失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	const predictCancel = useMutation({
		mutationFn: (runId: string) => api.mlPredictCancel(runId),
		onSuccess: (_data, runId) => {
			queryClient.invalidateQueries({ queryKey: QK.mlPredictRuns })
			queryClient.invalidateQueries({ queryKey: QK.mlPredictRun(runId) })
			toast('已请求取消', 'success')
		},
		onError: error => toast(`取消失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	// 模型监控 (P3): 每日 IC 回填 + 漂移状态机, 与训练/预测同一套轮询模式
	const monitorRunsQuery = useQuery({
		queryKey: QK.mlMonitorRuns,
		queryFn: () => api.mlMonitorRuns(10),
		refetchInterval: query => {
			const items = query.state.data?.items ?? []
			return items.some(item => ACTIVE.has(item.status)) ? 4000 : false
		},
	})
	const monitorInList = monitorRunsQuery.data?.items[0] ?? null
	const monitorActive = !!monitorInList && ACTIVE.has(monitorInList.status)
	const monitorRunQuery = useQuery({
		queryKey: QK.mlMonitorRun(monitorInList?.run_id ?? ''),
		queryFn: () => api.mlMonitorRun(monitorInList!.run_id),
		enabled: !!monitorInList,
		refetchInterval: monitorActive ? 4000 : false,
	})
	const monitorRun: MlMonitorRun | null = monitorRunQuery.data ?? monitorInList
	const monitorItems = monitorRun?.result?.items ?? []

	const monitorStart = useMutation({
		mutationFn: () => api.mlMonitorStart(),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: QK.mlMonitorRuns })
			toast('监控回填任务已启动', 'success')
		},
		onError: error => toast(`启动失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	const monitorCancel = useMutation({
		mutationFn: (runId: string) => api.mlMonitorCancel(runId),
		onSuccess: (_data, runId) => {
			queryClient.invalidateQueries({ queryKey: QK.mlMonitorRuns })
			queryClient.invalidateQueries({ queryKey: QK.mlMonitorRun(runId) })
			toast('已请求取消', 'success')
		},
		onError: error => toast(`取消失败 · ${String((error as Error).message || error)}`, 'error'),
	})

	// 监控完成后状态可能已迁移: 刷新因子库与监控画像缓存
	useEffect(() => {
		if (monitorRun?.status === 'succeeded') {
			void queryClient.invalidateQueries({ queryKey: ['factors-library'] })
			void queryClient.invalidateQueries({ queryKey: ['ml-factor-profile'] })
		}
	}, [monitorRun?.status, monitorRun?.run_id, queryClient])

	const predictResult = predictRun?.result ?? null
	const predictSymbols = useMemo(
		() => (predictResult?.items ?? []).map(item => item.symbol),
		[predictResult],
	)
	const predictNames = useQuery({
		queryKey: QK.instrumentNames(predictSymbols),
		queryFn: () => api.instrumentNames(predictSymbols),
		enabled: predictSymbols.length > 0,
		staleTime: 60_000,
	})

	const submitPredict = () => {
		if (!selectedRunId) return
		const payload: MlPredictStartPayload = { train_run_id: selectedRunId, top_n: predictTopN }
		if (predictDate) payload.date = predictDate
		predictStart.mutate(payload)
	}

	const submit = () => {
		// 去重后校验: 后端要求 2..40 个已知因子, 前置拦截省一次 422 往返
		const factors = Array.from(new Set(draft.factors.filter(name => name.trim())))
		if (factors.length < 2 || factors.length > 40) {
			toast('请至少选择 2 个、至多 40 个因子', 'error')
			return
		}
		if (draft.start && draft.end && draft.start >= draft.end) {
			toast('开始日期必须早于结束日期', 'error')
			return
		}
		const payload: MlTrainStartPayload = {
			factor_names: factors,
			asset_type: draft.assetType,
			horizon: draft.horizon,
			train_bars: draft.trainBars,
			test_bars: draft.testBars,
			max_symbols: draft.maxSymbols,
			n_trials: draft.nTrials,
			force: draft.force,
		}
		if (draft.start) payload.start = draft.start
		if (draft.end) payload.end = draft.end
		if (draft.seed.trim()) payload.seed = Number(draft.seed.trim())
		start.mutate(payload)
	}

	const result = run?.result ?? null
	const tuning = result?.tuning ?? null
	const progress = run?.progress ?? null
	const percent = progress && progress.total
		? Math.round(((progress.done ?? 0) / progress.total) * 100)
		: null

	return (
		<div className="grid min-h-[calc(100vh-9rem)] grid-cols-1 overflow-hidden rounded-card border border-border bg-surface xl:grid-cols-[20rem_minmax(0,1fr)]">
			{/* 左侧: 启动表单 + 运行历史 */}
			<aside className="flex min-h-0 flex-col gap-3 overflow-y-auto border-b border-border bg-base/20 p-3 xl:max-h-[calc(100vh-9rem)] xl:border-b-0 xl:border-r">
				<div className="flex items-center gap-2">
					<BrainCircuit className="h-4 w-4 text-accent" />
					<span className="text-xs font-semibold text-foreground">ML 训练 (LightGBM)</span>
				</div>
				<p className="text-[10px] leading-4 text-muted">
					把选中因子组合成特征训练排序模型: 滚动 CV 评估<span className="text-secondary">日度截面 rank IC</span>，
					<span className="text-secondary">保留窗</span>只裁决一次 (NW-t)。这是初筛口径，不是策略收益；通过后再走既有挖掘漏斗深度验证。
				</p>

				{/* 因子多选 (与批量筛选同一注册表来源) */}
				<div>
					<div className="mb-1 flex items-center justify-between">
						<span className={LABEL}>训练因子 (2-40)</span>
						<span className="font-mono text-[10px] text-muted">已选 {draft.factors.length}</span>
					</div>
					<div className="relative mb-1">
						<Search className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-muted" />
						<input type="text" value={factorQuery} onChange={e => setFactorQuery(e.target.value)}
							placeholder="搜索因子 (名称/公式)" className={`${INPUT} pl-6`} />
					</div>
					<div className="max-h-44 space-y-1.5 overflow-y-auto rounded-input border border-border bg-surface p-1.5">
						{Object.entries(factorGroups).map(([group, items]) => (
							<div key={group}>
								<div className="px-1 text-[9px] font-semibold text-muted">{group}</div>
								{items.map(item => {
									const checked = draft.factors.includes(item.id)
									return (
										<label key={item.id}
											className={`flex cursor-pointer items-center gap-1.5 rounded-btn px-1 py-0.5 text-[10px] transition-colors ${checked ? 'bg-accent/[0.08] text-foreground' : 'text-secondary hover:bg-elevated/50'}`}>
											<input type="checkbox" checked={checked} onChange={() => toggleFactor(item.id)}
												className="h-3 w-3 shrink-0 accent-accent" />
											<span className="min-w-0 truncate" title={`${item.label} (${item.id}) · ${item.desc}`}>{definitionOptionLabel(item)}</span>
										</label>
									)
								})}
							</div>
						))}
						{Object.keys(factorGroups).length === 0 && (
							<div className="py-2 text-center text-[9px] text-muted">{columns.isLoading ? '因子加载中…' : '无匹配因子'}</div>
						)}
					</div>
				</div>

				<div className="grid grid-cols-2 gap-2">
					<label className="col-span-2">
						<span className={LABEL}>资产类型</span>
						<select className={INPUT} value={draft.assetType} onChange={e => setDraft({ ...draft, assetType: e.target.value as 'stock' | 'etf' })}>
							<option value="stock">股票</option>
							<option value="etf">ETF</option>
						</select>
					</label>
					<label>
						<span className={LABEL}>预测周期 (日)</span>
						<input type="number" min={1} max={20} className={INPUT} value={draft.horizon}
							onChange={e => setDraft({ ...draft, horizon: Number(e.target.value) })} />
					</label>
					<label>
						<span className={LABEL}>最大标的数</span>
						<input type="number" min={50} max={2000} step={50} className={INPUT} value={draft.maxSymbols}
							onChange={e => setDraft({ ...draft, maxSymbols: Number(e.target.value) })} />
					</label>
					<label>
						<span className={LABEL}>CV 训练窗 (日)</span>
						<input type="number" min={60} max={500} step={10} className={INPUT} value={draft.trainBars}
							onChange={e => setDraft({ ...draft, trainBars: Number(e.target.value) })} />
					</label>
					<label>
						<span className={LABEL}>CV 测试窗 (日)</span>
						<input type="number" min={5} max={60} className={INPUT} value={draft.testBars}
							onChange={e => setDraft({ ...draft, testBars: Number(e.target.value) })} />
					</label>
					<label title="Optuna 只在训练窗 purged CV 内搜索 (嵌套 OOS), 保留窗不参与调参; 全部 trials (含基线) 计入 DSR 折减">
						<span className={LABEL}>调参试验数 (0=基线)</span>
						<input type="number" min={0} max={64} className={INPUT} value={draft.nTrials}
							onChange={e => setDraft({ ...draft, nTrials: Number(e.target.value) })} />
					</label>
					<label>
						<span className={LABEL}>随机种子 (可选)</span>
						<input type="text" inputMode="numeric" placeholder="留空随机" className={INPUT} value={draft.seed}
							onChange={e => setDraft({ ...draft, seed: e.target.value.replace(/[^0-9]/g, '') })} />
					</label>
					<label>
						<span className={LABEL}>开始日期 (可选)</span>
						<input type="date" className={INPUT} value={draft.start}
							onChange={e => setDraft({ ...draft, start: e.target.value })} />
					</label>
					<label>
						<span className={LABEL}>结束日期 (可选)</span>
						<input type="date" className={INPUT} value={draft.end}
							onChange={e => setDraft({ ...draft, end: e.target.value })} />
					</label>
					{draft.nTrials > 0 && (
						<p className="col-span-2 text-[9px] leading-4 text-muted">
							Optuna 只在训练窗 CV 内搜索，保留窗不参与调参；共 {draft.nTrials + 1} 次试验 (含基线) 全部计入保留窗 DSR 折减，trials 越多折减越重。
						</p>
					)}
					<label className="col-span-2 flex items-center gap-1.5 text-[10px] text-secondary">
						<input type="checkbox" className="h-3 w-3 accent-accent" checked={draft.force}
							onChange={e => setDraft({ ...draft, force: e.target.checked })} />
						强制新建 (忽略同参数去重)
					</label>
				</div>

				<div className="flex gap-2">
					<button type="button" disabled={start.isPending} onClick={submit}
						className="inline-flex h-8 flex-1 items-center justify-center gap-1.5 rounded-btn bg-accent text-xs font-medium text-white transition-colors hover:bg-accent/90 disabled:opacity-50">
						{start.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
						开始训练
					</button>
					{selectedActive && (
						<button type="button" disabled={cancel.isPending} onClick={() => selectedRunId && cancel.mutate(selectedRunId)}
							title="取消当前运行"
							className="inline-flex h-8 items-center justify-center gap-1 rounded-btn border border-border px-2.5 text-xs text-secondary transition-colors hover:border-danger/40 hover:text-danger disabled:opacity-50">
							<Square className="h-3.5 w-3.5" />
						</button>
					)}
				</div>

				<section className="border-t border-border pt-3">
					<div className="mb-2 flex items-center justify-between">
						<span className="text-[10px] font-semibold text-secondary">最近运行</span>
						<button type="button" title="刷新历史" onClick={() => void runsQuery.refetch()} className="text-muted hover:text-accent">
							<RefreshCw className={`h-3 w-3 ${runsQuery.isFetching ? 'animate-spin' : ''}`} />
						</button>
					</div>
					<div className="max-h-56 space-y-1 overflow-y-auto">
						{(runsQuery.data?.items ?? []).map(item => (
							<button key={item.run_id} type="button" onClick={() => setSelectedRunId(item.run_id)}
								className={`flex w-full items-center gap-2 rounded-btn px-2 py-1.5 text-left hover:bg-elevated ${selectedRunId === item.run_id ? 'bg-accent/10' : ''}`}>
								<span className={`h-1.5 w-1.5 shrink-0 rounded-full ${SUCCESS.has(item.status) ? 'bg-success' : ACTIVE.has(item.status) ? 'bg-accent' : item.status === 'failed' ? 'bg-danger' : 'bg-muted'}`} />
								<span className="min-w-0 flex-1 truncate font-mono text-[9px] text-secondary">{item.run_id}</span>
								{item.cv?.ic_mean != null &&
									<span className="shrink-0 font-mono text-[9px] text-muted">IC {formatNumber(item.cv.ic_mean, 3)}</span>}
								<span className="shrink-0 text-[9px] text-muted">{statusLabel(item.status)}</span>
							</button>
						))}
						{runsQuery.isError && <div className="text-[9px] text-danger">运行历史加载失败</div>}
						{!runsQuery.isLoading && !runsQuery.isError && !runsQuery.data?.items.length &&
							<div className="text-[9px] text-muted">暂无训练运行</div>}
					</div>
				</section>

				{/* 模型监控 (P3): 已发布模型 IC 回填 + 漂移状态机 */}
				<section className="border-t border-border pt-3">
					<div className="mb-2 flex items-center justify-between">
						<span className="inline-flex items-center gap-1 text-[10px] font-semibold text-secondary">
							<Activity className="h-3 w-3 text-accent" />
							模型监控
						</span>
						<div className="flex items-center gap-1.5">
							{monitorActive && monitorInList && (
								<button type="button" disabled={monitorCancel.isPending} onClick={() => monitorCancel.mutate(monitorInList.run_id)}
									title="取消当前监控运行"
									className="inline-flex h-6 items-center justify-center rounded-btn border border-border px-1.5 text-secondary transition-colors hover:border-danger/40 hover:text-danger disabled:opacity-50">
									<Square className="h-3 w-3" />
								</button>
							)}
							<button type="button" disabled={monitorStart.isPending || monitorActive} onClick={() => monitorStart.mutate()}
								title="对已发布模型 (激活/观察/退役) 回填真实日度 RankIC 并做漂移决策; 每日盘后也会自动运行"
								className="inline-flex h-6 items-center justify-center gap-1 rounded-btn border border-border px-2 text-[9px] text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-50">
								{monitorStart.isPending ? <LoaderCircle className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
								立即回填
							</button>
						</div>
					</div>
					{monitorRun && (
						<div className="mb-1.5 flex min-w-0 items-center gap-1.5 text-[9px] text-muted">
							<StatusIcon status={monitorRun.status} />
							<span className="shrink-0">{statusLabel(monitorRun.status)}</span>
							{monitorRun.progress?.label && <span className="truncate" title={monitorRun.progress.label}>{monitorRun.progress.label}</span>}
							{monitorRun.monitor && (
								<span className="shrink-0" title={monitorRun.monitor.transitions.map(t => `${t.factor_id}: ${t.from} → ${t.to} · ${t.reason ?? ''}`).join('\n') || undefined}>
									· {monitorRun.monitor.n_models} 模型 · {monitorRun.monitor.transitions.length} 迁移
									{monitorRun.monitor.n_errors > 0 ? ` · ${monitorRun.monitor.n_errors} 失败` : ''}
								</span>
							)}
							{monitorRun.error && <span className="truncate text-danger" title={monitorRun.error}>{monitorRun.error}</span>}
						</div>
					)}
					<div className="max-h-40 space-y-1 overflow-y-auto">
						{monitorItems.map(item => {
							const meta = FACTOR_STATUS_META[item.suggested_status] ?? FACTOR_STATUS_META.draft
							return (
								<div key={item.factor_id}
									title={item.error || item.reason || `${item.label} (${item.factor_id})`}
									className="flex items-center gap-1.5 rounded-btn bg-base/30 px-2 py-1 text-[10px]">
									<span className={`h-1.5 w-1.5 shrink-0 rounded-full ${item.error ? 'bg-danger' : meta.dot}`} />
									<span className="min-w-0 flex-1 truncate text-secondary">{item.label}</span>
									{item.error ? (
										<span className="shrink-0 text-[9px] text-danger">失败</span>
									) : (
										<>
											<span className="shrink-0 font-mono text-[9px] text-muted">IC {formatNumber(item.ic_latest, 3)}</span>
											<span className="shrink-0 font-mono text-[9px] text-muted">均值 {formatNumber(item.rolling_mean, 3)}</span>
											<span className={`shrink-0 text-[9px] ${meta.text}`}>
												{meta.label}
												{item.suggested_status !== item.status ? '*' : ''}
											</span>
										</>
									)}
								</div>
							)
						})}
						{monitorRunsQuery.isError && <div className="text-[9px] text-danger">监控运行加载失败</div>}
						{!monitorRunsQuery.isLoading && !monitorRunsQuery.isError && !monitorInList &&
							<div className="text-[9px] text-muted">暂无监控运行: 已发布模型 (激活/观察/退役) 每日盘后自动回填。</div>}
					</div>
					<p className="mt-1.5 text-[9px] leading-4 text-muted">
						IC = 模型分 vs 已实现收益的日度 RankIC；阈值为经验值，* 表示本次决策发生迁移（悬停看原因）。退役模型停推理但持续评估，达标自动恢复。
					</p>
				</section>
			</aside>

			{/* 右侧: 详情 */}
			<section className="min-w-0 bg-surface xl:max-h-[calc(100vh-9rem)] xl:overflow-y-auto">
				{/* 状态条 */}
				<div className={`flex min-w-0 items-center gap-2 border-b border-border px-3 py-2 ${run?.error ? 'bg-danger/5' : 'bg-base/20'}`}>
					<StatusIcon status={run?.status} />
					<div className="min-w-0 flex-1">
						<div className="truncate text-[11px] font-medium text-foreground">
							{run ? statusLabel(run.status) : 'ML 训练'}
							{progress?.label ? ` · ${progress.label}` : ''}
						</div>
						{(run?.error || progress?.phase) && (
							<div className={`mt-0.5 text-[9px] leading-4 ${run?.error ? 'whitespace-pre-wrap break-words text-danger' : 'truncate text-muted'}`} title={run?.error || progress?.phase}>
								{run?.error || progress?.phase}
							</div>
						)}
					</div>
					{percent != null && <span className="shrink-0 font-mono text-[10px] text-secondary">{percent}%</span>}
					{run?.run_id && <span className="hidden max-w-40 truncate font-mono text-[9px] text-muted sm:block">{run.run_id}</span>}
				</div>

				{!run ? (
					<div className="min-h-[32rem]">
						<EmptyState icon={BrainCircuit} title="尚无训练结果" hint="在左侧选择至少 2 个因子并设置预测周期与 CV 窗口后点击「开始训练」。任务在独立 worker 中运行，可切换页面或刷新后按 run ID 重连。" />
					</div>
				) : !result ? (
					<div className="min-h-[32rem]">
						<EmptyState icon={BrainCircuit} title={ACTIVE.has(run.status) ? '训练任务正在执行' : '该运行无结果'} hint={ACTIVE.has(run.status) ? '正在加载行情面板并滚动训练验证，请稍候…' : '运行未成功完成，无模型评估数据。'} />
					</div>
				) : (
					<div className="space-y-4 p-3">
						{/* 面板概览 */}
						<div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
							<Stat label="标的数" value={`${result.panel.n_symbols}${result.panel.universe_total > result.panel.n_symbols ? ` / ${result.panel.universe_total}` : ''}`} />
							<Stat label="交易日" value={`${result.panel.n_days}`} sub={`训练 ${result.panel.n_train_days} · 保留 ${result.panel.n_holdout_days}`} />
							<Stat label="CV 折数" value={`${result.cv.n_folds}`} sub={`训练 ${result.cv.train_bars} 日 · 测试 ${result.cv.test_bars} 日`} />
							<Stat label="耗时" value={`${(result.elapsed_ms / 1000).toFixed(1)}s`} sub={result.algorithm_version} />
						</div>
						<div className="rounded-card border border-border bg-base/20 px-3 py-2 text-[10px] leading-4 text-muted">
							训练窗 {result.panel.train_start} ~ {result.panel.train_end} · 保留窗 {result.panel.holdout_start} ~ {result.panel.holdout_end}
							{' '}· 日度截面 rank IC 初筛口径，不是策略收益；保留窗只裁决一次。
						</div>

						{/* 保留窗裁决 */}
						<div>
							<div className="mb-1.5 flex items-center gap-2 text-[10px] font-semibold text-secondary">
								保留窗裁决
								<span className="font-normal text-muted">一次性样本外 · NW-t 稳健显著性 · DSR 按全部试验次数折减 (IC-IR 口径)</span>
							</div>
							<div className="grid grid-cols-2 gap-2 sm:grid-cols-6">
								<Stat label="IC 均值" value={formatNumber(result.holdout.ic_mean, 4)} sub={`IC 波动 ${formatNumber(result.holdout.ic_std, 4)}`} />
								<Stat label="IR" value={formatNumber(result.holdout.ir, 2)} />
								<Stat label="NW-t" value={formatNumber(result.holdout.newey_west_t, 2)} />
								<Stat label="p 值" value={formatNumber(result.holdout.newey_west_p, 4)} />
								<Stat label="DSR" value={formatNumber(result.holdout.dsr, 3)} sub={`trials ${result.holdout.trials_total ?? '—'} · EM ${formatNumber(result.holdout.expected_max_sharpe, 2)}`} />
								<Stat label="覆盖率" value={formatPct(result.holdout.coverage)} sub={`${result.holdout.n_days} 日 · ${result.holdout.n_rows} 行`} />
							</div>
						</div>

						{/* Optuna 调参 (仅 n_trials>0): 嵌套 OOS, 全 trials 账本 */}
						{tuning && (
							<div>
								<div className="mb-1.5 flex items-center gap-2 text-[10px] font-semibold text-secondary">
									Optuna 调参
									<span className="font-normal text-muted">
										训练窗内嵌套 OOS · {tuning.trials_total}/{tuning.n_trials_requested + 1} trials (含基线) · 最优 #{tuning.best_trial} · CV IC {formatNumber(tuning.best_cv_ic_mean, 4)}
									</span>
									{tuning.timed_out && (
										<span className="rounded-btn bg-amber-400/10 px-1.5 py-0.5 text-[9px] font-normal text-amber-500" title="搜索超时被截断, 已完成 trials 仍全部计入 DSR 折减">超时截断</span>
									)}
								</div>
								<div className="mb-1.5 flex flex-wrap gap-1.5">
									{TUNE_PARAM_META.map(meta => (
										<span key={meta.key} className="rounded-btn border border-border bg-base/30 px-1.5 py-0.5 font-mono text-[9px] text-secondary">
											{meta.label} {formatNumber(tuning.best_params[meta.key], meta.digits)}
										</span>
									))}
								</div>
								<div className="overflow-x-auto rounded-card border border-border">
									<div className="min-w-[720px]">
										<div className="grid grid-cols-[40px_repeat(6,minmax(60px,1fr))_repeat(2,minmax(64px,1fr))] border-b border-border bg-base/50 px-2 py-1.5 text-[9px] font-medium text-muted">
											<span>trial</span>
											{TUNE_PARAM_META.map(meta => <span key={meta.key}>{meta.label}</span>)}
											<span>CV IC</span><span>CV IR</span>
										</div>
										{tuning.trials.map(trial => (
											<div key={trial.number}
												title={trial.number === tuning.best_trial ? '最优 trial (下方 CV 各折即此参数的折记录)' : undefined}
												className={`grid grid-cols-[40px_repeat(6,minmax(60px,1fr))_repeat(2,minmax(64px,1fr))] border-b border-border/50 px-2 py-1 text-[10px] last:border-b-0 ${trial.number === tuning.best_trial ? 'bg-accent/[0.06] text-foreground' : 'text-secondary'}`}>
												<span className="font-mono">{trial.number}</span>
												{TUNE_PARAM_META.map(meta => (
													<span key={meta.key} className="font-mono text-[9px]">{formatNumber(trial.params[meta.key], meta.digits)}</span>
												))}
												<span className="font-mono text-foreground">{formatNumber(trial.cv_ic_mean, 4)}</span>
												<span className="font-mono">{formatNumber(trial.cv_ir_mean, 2)}</span>
											</div>
										))}
									</div>
								</div>
							</div>
						)}

						{/* CV 各折 */}
						<div>
							<div className="mb-1.5 flex items-center gap-2 text-[10px] font-semibold text-secondary">
								滚动 CV ({result.cv.n_folds} 折)
								<span className="font-normal text-muted">均值 IC {formatNumber(result.cv.ic_mean, 4)} · 退化折不参与裁决</span>
							</div>
							{result.cv.folds.length === 0 ? (
								<div className="rounded-card border border-border bg-base/20 px-3 py-4 text-center text-[10px] text-muted">无有效 CV 折</div>
							) : (
								<div className="overflow-x-auto rounded-card border border-border">
									<div className="min-w-[760px]">
										<div className="grid grid-cols-[40px_minmax(150px,1.4fr)_minmax(150px,1.4fr)_repeat(4,minmax(60px,1fr))_56px] border-b border-border bg-base/50 px-2 py-1.5 text-[9px] font-medium text-muted">
											<span>折</span><span>训练窗</span><span>测试窗</span>
											<span>训练行数</span><span>测试行数</span><span>IC均值</span><span>IR</span><span>标记</span>
										</div>
										{result.cv.folds.map(fold => (
											<div key={fold.fold}
												title={`IC 波动 ${formatNumber(fold.ic_std, 4)} · 测试 ${fold.n_days} 日`}
												className="grid grid-cols-[40px_minmax(150px,1.4fr)_minmax(150px,1.4fr)_repeat(4,minmax(60px,1fr))_56px] border-b border-border/50 px-2 py-1 text-[10px] text-secondary last:border-b-0">
												<span className="font-mono">{fold.fold}</span>
												<span className="font-mono text-[9px]">{fold.train_start} ~ {fold.train_end}</span>
												<span className="font-mono text-[9px]">{fold.test_start} ~ {fold.test_end}</span>
												<span className="font-mono">{fold.n_train_rows}</span>
												<span className="font-mono">{fold.n_test_rows}</span>
												<span className="font-mono text-foreground">{formatNumber(fold.ic_mean, 4)}</span>
												<span className="font-mono">{formatNumber(fold.ir, 2)}</span>
												{fold.degenerate
													? <span className="text-warning" title="样本退化, 该折统计不可信">退化</span>
													: <span className="text-muted">—</span>}
											</div>
										))}
									</div>
								</div>
							)}
						</div>

						{/* 特征重要性 */}
						{result.feature_importance.length > 0 && (
							<div>
								<div className="mb-1.5 flex items-center gap-2 text-[10px] font-semibold text-secondary">
									特征重要性
									<span className="font-normal text-muted">按增益占比降序 (gain share)</span>
								</div>
								<div className="space-y-1">
									{result.feature_importance.map(item => (
										<div key={item.factor} className="flex items-center gap-2 text-[10px]">
											<span className="w-40 shrink-0 truncate font-mono text-secondary" title={item.factor}>{item.factor}</span>
											<div className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-base/60">
												<div className="h-full rounded-full bg-accent/70" style={{ width: `${Math.max(0, Math.min(1, item.gain_share)) * 100}%` }} />
											</div>
											<span className="w-12 shrink-0 text-right font-mono text-muted">{formatPct(item.gain_share)}</span>
										</div>
									))}
								</div>
							</div>
						)}

						{/* 模型信息 + 发布 */}
						<div className="flex items-center gap-2 rounded-card border border-border bg-base/20 px-3 py-2" title={result.model.path}>
							<span className="min-w-0 flex-1 text-[10px] leading-4 text-muted">
								LightGBM · 树数 {result.model.num_trees} · 特征数 {result.model.feature_names.length}
							</span>
							<button type="button" disabled={publish.isPending}
								onClick={() => publish.mutate(run.run_id)}
								title="把该模型发布为 uf_ml_* 自定义因子草稿 (仅对训练截止之后的日期有效)"
								className="inline-flex h-6 shrink-0 items-center justify-center gap-1 rounded-btn border border-border px-2 text-[9px] text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-50">
								{publish.isPending && publish.variables === run.run_id
									? <LoaderCircle className="h-3 w-3 animate-spin" /> : <Upload className="h-3 w-3" />}
								发布为因子
							</button>
						</div>

						{/* 预测: 单日期截面评分 top-N */}
						<div>
							<div className="mb-1.5 flex items-center gap-2 text-[10px] font-semibold text-secondary">
								预测 (单日期截面评分)
								<span className="font-normal text-muted">仅对训练截止 {result.panel.train_end} 之后的日期有效</span>
							</div>
							<div className="flex flex-wrap items-end gap-2">
								<label>
									<span className={LABEL}>预测日期 (留空=最新)</span>
									<input type="date" className={`${INPUT} w-36`} value={predictDate}
										onChange={e => setPredictDate(e.target.value)} />
								</label>
								<label>
									<span className={LABEL}>Top N</span>
									<input type="number" min={1} max={500} className={`${INPUT} w-20`} value={predictTopN}
										onChange={e => setPredictTopN(Number(e.target.value))} />
								</label>
								<button type="button" disabled={predictStart.isPending} onClick={submitPredict}
									className="inline-flex h-8 items-center justify-center gap-1.5 rounded-btn bg-accent px-3 text-xs font-medium text-white transition-colors hover:bg-accent/90 disabled:opacity-50">
									{predictStart.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
									运行预测
								</button>
								{predictActive && predictInList && (
									<button type="button" disabled={predictCancel.isPending} onClick={() => predictCancel.mutate(predictInList.run_id)}
										title="取消当前预测"
										className="inline-flex h-8 items-center justify-center gap-1 rounded-btn border border-border px-2.5 text-xs text-secondary transition-colors hover:border-danger/40 hover:text-danger disabled:opacity-50">
										<Square className="h-3.5 w-3.5" />
									</button>
								)}
							</div>
							{predictRun && (
								<div className="mt-2 space-y-2">
									<div className={`flex min-w-0 items-center gap-2 rounded-card border border-border px-3 py-2 ${predictRun.error ? 'bg-danger/5' : 'bg-base/20'}`}>
										<StatusIcon status={predictRun.status} />
										<div className="min-w-0 flex-1">
											<div className="truncate text-[11px] font-medium text-foreground">
												{statusLabel(predictRun.status)}
												{predictRun.progress?.label ? ` · ${predictRun.progress.label}` : ''}
											</div>
											{predictRun.error && (
												<div className="mt-0.5 whitespace-pre-wrap break-words text-[9px] leading-4 text-danger">{predictRun.error}</div>
											)}
										</div>
										<span className="hidden max-w-40 truncate font-mono text-[9px] text-muted sm:block">{predictRun.run_id}</span>
									</div>
									{predictResult && (
										<>
											<div className="rounded-card border border-border bg-base/20 px-3 py-2 text-[10px] leading-4 text-muted">
												{predictResult.panel.date} · 评分 {predictResult.panel.n_scored} / {predictResult.panel.n_symbols} 只 · 覆盖率 {formatPct(predictResult.panel.coverage)}
												{' '}· horizon {predictResult.train.horizon} 日 · 耗时 {(predictResult.elapsed_ms / 1000).toFixed(1)}s
											</div>
											{predictResult.items.length === 0 ? (
												<div className="rounded-card border border-border bg-base/20 px-3 py-4 text-center text-[10px] text-muted">无可评分标的</div>
											) : (
												<div className="overflow-x-auto rounded-card border border-border">
													<div className="min-w-[420px]">
														<div className="grid grid-cols-[48px_110px_minmax(120px,1fr)_90px] border-b border-border bg-base/50 px-2 py-1.5 text-[9px] font-medium text-muted">
															<span>排名</span><span>代码</span><span>名称</span><span>得分</span>
														</div>
														{predictResult.items.map(item => (
															<div key={item.symbol}
																className="grid grid-cols-[48px_110px_minmax(120px,1fr)_90px] border-b border-border/50 px-2 py-1 text-[10px] text-secondary last:border-b-0">
																<span className="font-mono">{item.rank}</span>
																<span className="font-mono text-[9px]">{item.symbol}</span>
																<StockNameButton symbol={item.symbol} name={predictNames.data?.names[item.symbol]} className="text-[10px]" />
																<span className="font-mono text-foreground">{formatNumber(item.score, 4)}</span>
															</div>
														))}
													</div>
												</div>
											)}
										</>
									)}
								</div>
							)}
						</div>
					</div>
				)}
			</section>
		</div>
	)
}

function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
	return (
		<div className="rounded-card border border-border bg-base/20 px-3 py-2">
			<div className="text-[9px] text-muted">{label}</div>
			<div className="mt-0.5 font-mono text-sm font-medium text-foreground">{value}</div>
			{sub && <div className="mt-0.5 text-[9px] text-muted">{sub}</div>}
		</div>
	)
}
