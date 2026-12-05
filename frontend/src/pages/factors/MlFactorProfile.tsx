import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity } from 'lucide-react'
import { api, type MlMonitorIcPoint } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useChartTheme } from '@/lib/theme'
import { useECharts } from '../backtest/charts/useECharts'

/** ml 因子监控画像 (P3): IC 序列 + 漂移状态机决策 + 训练溯源 + SHAP 全局归因。
 *  挂在因子详情弹窗 (FactorLibrary), 数据来自 GET /api/ml/factors/{id}/profile。 */

const STATUS_META: Record<string, { label: string; cls: string }> = {
	active: { label: '激活', cls: 'bg-bull/10 text-bull' },
	watch: { label: '观察', cls: 'bg-amber-400/10 text-amber-500' },
	draft: { label: '草稿', cls: 'bg-base text-muted' },
	retired: { label: '退役', cls: 'bg-danger/10 text-danger/80' },
}

function fmt(value: number | null | undefined, digits = 4) {
	if (value == null || !Number.isFinite(value)) return '—'
	return value.toFixed(digits)
}

export function MlFactorProfileSection({ factorId }: { factorId: string }) {
	const profile = useQuery({
		queryKey: QK.mlFactorProfile(factorId),
		queryFn: () => api.mlFactorProfile(factorId),
	})

	const data = profile.data
	const monitor = data?.monitor
	const stats = monitor?.stats ?? null
	const thresholds = monitor?.thresholds
	const suggested = monitor?.suggested_status
	const transition = suggested && data && suggested !== data.status
		? { from: data.status, to: suggested, reason: monitor?.reason }
		: null

	return (
		<div className="mt-4 rounded-btn border border-border bg-base/40 p-3">
			<div className="flex items-center gap-1.5 text-[11px] font-medium text-secondary">
				<Activity className="h-3.5 w-3.5 text-accent" />
				模型监控
				{data?.reference.horizon != null && (
					<span className="font-normal text-muted">horizon {data.reference.horizon} 日 · 训练截止 {data.reference.train_end ?? '—'}</span>
				)}
			</div>

			{profile.isLoading && <div className="mt-2 py-3 text-center text-[10px] text-muted">监控画像加载中…</div>}
			{profile.isError && (
				<div className="mt-2 rounded-btn border border-danger/30 bg-danger/10 px-2.5 py-2 text-[10px] text-danger">
					监控画像加载失败 · {String((profile.error as Error).message)}
				</div>
			)}

			{data && (
				<div className="mt-2 space-y-3">
					{/* 训练溯源 */}
					{data.train && (
						<div className="text-[10px] leading-4 text-muted" title={`训练 run: ${data.train.train_run_id}`}>
							训练溯源: CV IC {fmt(data.train.cv?.ic_mean)} · 保留窗 IC {fmt(data.train.holdout?.ic_mean)} · IR {fmt(data.train.holdout?.ir, 2)} · 树数 {data.train.num_trees ?? '—'} · 特征 {data.reference.feature_names.length} 个
						</div>
					)}

					{data.status === 'draft' ? (
						<div className="text-[10px] leading-4 text-muted">草稿不监控。激活后每日盘后自动回填真实日度 RankIC 并做漂移决策。</div>
					) : (
						<>
							{/* 滚动统计 */}
							{stats && stats.n_days > 0 && (
								<div className="grid grid-cols-4 gap-1.5">
									<MiniStat label="最新 IC" value={fmt(stats.ic_latest, 3)} />
									<MiniStat label={`滚动 ${thresholds?.rolling_window ?? 20} 日均值`} value={fmt(stats.rolling_mean, 3)} />
									<MiniStat label="连续负日" value={`${stats.neg_streak}`} />
									<MiniStat label="样本天数" value={`${stats.n_days}`} />
								</div>
							)}

							{/* 状态机决策 */}
							{transition && (
								<div className="rounded-btn border border-amber-400/30 bg-amber-400/10 px-2.5 py-1.5 text-[10px] leading-4 text-amber-600">
									建议迁移: {STATUS_META[transition.from]?.label ?? transition.from} → {STATUS_META[transition.to]?.label ?? transition.to}
									{transition.reason ? ` · ${transition.reason}` : ''}（下次监控运行时应用）
								</div>
							)}
							{monitor?.model_sha256_match === false && (
								<div className="rounded-btn border border-amber-400/30 bg-amber-400/10 px-2.5 py-1.5 text-[10px] leading-4 text-amber-600">
									模型已重发布 (哈希不匹配)，IC 序列将在下次监控运行时重置。
								</div>
							)}

							{/* IC 序列 */}
							{monitor && monitor.series.length > 0 ? (
								<MlMonitorIcChart series={monitor.series} maWindow={thresholds?.rolling_window ?? 20} />
							) : (
								<div className="rounded-btn border border-border bg-surface px-2.5 py-3 text-center text-[10px] text-muted">
									暂无 IC 序列: 到模型工场点「立即回填」，或等待每日盘后自动回填（仅统计 horizon 收益已实现的交易日）。
								</div>
							)}

							{/* 阈值说明 (经验值) */}
							{thresholds && (
								<div className="text-[9px] leading-4 text-muted">
									决策阈值（经验值）: 滚动 {thresholds.rolling_window} 日 IC 均值 &lt; {thresholds.watch_ic} 或连续 {thresholds.neg_streak_watch} 日负 → 观察；
									均值 &lt; {thresholds.retire_ic} 或连续 {thresholds.neg_streak_retire} 日负 → 退役；
									均值 ≥ {thresholds.recover_ic} 且无连续负日 → 自动恢复激活（迟滞防震荡）。至少 {thresholds.min_ic_days} 个有效 IC 日才判定。
									人工置观察/退役后指标达标也会自动恢复；退役模型对消费方停推理（因子值为空），但监控持续评估以保留恢复通道。
								</div>
							)}
						</>
					)}

					{/* SHAP 全局归因 */}
					<div>
						<div className="mb-1 flex items-center gap-1.5 text-[10px] font-medium text-secondary">
							模型看重什么 (SHAP)
							{data.attributions && (
								<span className="font-normal text-muted">预测日 {data.attributions.date ?? '—'} · top {data.attributions.items.length} · 红=推高得分 绿=压低</span>
							)}
						</div>
						{data.attributions && data.attributions.items.length > 0 ? (
							<ShapBars items={data.attributions.items} />
						) : (
							<div className="rounded-btn border border-border bg-surface px-2.5 py-2.5 text-center text-[10px] text-muted">
								运行一次预测后可查看归因（取最近一次成功预测运行的全局 SHAP）。
							</div>
						)}
					</div>
				</div>
			)}
		</div>
	)
}

function MiniStat({ label, value }: { label: string; value: string }) {
	return (
		<div className="rounded-btn border border-border bg-surface px-2 py-1.5">
			<div className="truncate text-[9px] text-muted" title={label}>{label}</div>
			<div className="mt-0.5 font-mono text-[11px] font-medium text-foreground">{value}</div>
		</div>
	)
}

/** 日度 IC 柱 (正红负绿, 与检验页 IC 图同口径) + 滚动均值线。 */
function MlMonitorIcChart({ series, maWindow }: { series: MlMonitorIcPoint[]; maWindow: number }) {
	const ct = useChartTheme()
	const option = useMemo(() => {
		if (!series.length) return null
		const dates = series.map(r => r.date.slice(0, 10))
		const values = series.map(r => r.ic)
		const ma: (number | null)[] = values.map((_, i) => {
			if (i < maWindow - 1) return null
			const slice = values.slice(i - maWindow + 1, i + 1)
			return slice.reduce((a, b) => a + b, 0) / slice.length
		})
		return {
			animation: false,
			grid: { left: 44, right: 12, top: 14, bottom: 24 },
			tooltip: {
				trigger: 'axis',
				backgroundColor: ct.tooltipBg,
				borderColor: ct.tooltipBorder,
				textStyle: { color: ct.tooltipText, fontSize: 12 },
				formatter: (params: any) => {
					const idx = params[0]?.dataIndex ?? 0
					const date = params[0]?.axisValue ?? ''
					let html = `<div style="font-size:11px;color:${ct.text};margin-bottom:4px">${date} · ${series[idx]?.n ?? 0} 只</div>`
					for (const p of params) {
						if (p.value == null) continue
						html += `<div style="display:flex;justify-content:space-between;gap:16px">
              <span style="color:${p.color}">${p.seriesName}</span>
              <span style="font-family:monospace">${(p.value * 100).toFixed(2)}%</span>
            </div>`
					}
					return html
				},
			},
			xAxis: {
				type: 'category',
				data: dates,
				axisLabel: { color: ct.text, fontSize: 9, interval: Math.floor(dates.length / 5) },
				axisLine: { lineStyle: { color: ct.border } },
				axisTick: { show: false },
			},
			yAxis: {
				type: 'value',
				axisLabel: { color: ct.text, fontSize: 9, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
				splitLine: { lineStyle: { color: ct.grid } },
				axisLine: { show: false },
			},
			series: [
				{
					name: 'IC',
					type: 'bar',
					data: values.map(v => ({
						value: v,
						itemStyle: { color: v >= 0 ? 'rgba(240,68,56,0.6)' : 'rgba(18,183,106,0.6)' },
					})),
					barMaxWidth: 6,
				},
				{
					name: `MA${maWindow}`,
					type: 'line',
					data: ma,
					smooth: true,
					symbol: 'none',
					lineStyle: { color: '#f59e0b', width: 1.5 },
					z: 10,
				},
			],
		} as any
	}, [series, maWindow, ct])

	const chartRef = useECharts(option, [series, ct])
	return <div ref={chartRef} className="h-[160px]" />
}

/** SHAP 全局归因横条: 长度 = mean(|SHAP|) 相对最大值, 颜色 = mean(SHAP) 方向。 */
function ShapBars({ items }: { items: { feature: string; mean_abs_shap: number | null; mean_shap: number | null }[] }) {
	const max = Math.max(...items.map(item => item.mean_abs_shap ?? 0), 1e-9)
	return (
		<div className="space-y-1">
			{items.map(item => {
				const magnitude = item.mean_abs_shap ?? 0
				const positive = (item.mean_shap ?? 0) >= 0
				return (
					<div key={item.feature} className="flex items-center gap-2 text-[10px]"
						title={`mean|SHAP| ${fmt(item.mean_abs_shap)} · 方向 ${fmt(item.mean_shap)}`}>
						<span className="w-32 shrink-0 truncate font-mono text-secondary" title={item.feature}>{item.feature}</span>
						<div className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-base/60">
							<div className={`h-full rounded-full ${positive ? 'bg-bull/70' : 'bg-bear/70'}`}
								style={{ width: `${Math.max(0, Math.min(1, magnitude / max)) * 100}%` }} />
						</div>
						<span className="w-14 shrink-0 text-right font-mono text-muted">{fmt(item.mean_shap, 3)}</span>
					</div>
				)
			})}
		</div>
	)
}
