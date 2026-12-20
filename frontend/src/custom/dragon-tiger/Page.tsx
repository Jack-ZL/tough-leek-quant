// 龙虎榜独立检索页 — 个股 / 游资席位双维度本地检索
// 只扫 data/dragon_tiger 已缓存的历史日期 (复盘页查看龙虎榜时生成), 不拉网络。
import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api, type DragonTigerSearchSeatRow, type DragonTigerSearchStockRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { boardTag } from '@/components/stock-table/primitives'
import { openStockPreview } from '@/extensions/stockPreview'
import { fmtPct, fmtVolume, priceColorClass } from '@/lib/format'
import { cn } from '@/lib/cn'

type Dimension = 'stock' | 'seat'

/** thscode 缺失 (退市整理/B股等) 用 ticker 兜底; 裸 ticker 由宿主校验, 无效时静默拒绝 */
function openRow(row: { thscode?: string | null; ticker?: string | null; name?: string | null }) {
	const symbol = row.thscode ?? row.ticker ?? ''
	if (!symbol) return
	openStockPreview({ symbol, name: row.name })
}

function StockRow({ row }: { row: DragonTigerSearchStockRow }) {
	const tag = row.thscode ? boardTag(row.thscode) : null
	return (
		<button
			type="button"
			onClick={() => openRow(row)}
			className="w-full flex items-center gap-3 px-3 py-1.5 text-left text-xs hover:bg-accent/5 border-b border-border/40 last:border-b-0"
		>
			<span className="flex items-center gap-1.5 min-w-0 w-44 shrink-0">
				<span className="truncate font-medium text-foreground">{row.name ?? row.ticker ?? '—'}</span>
				<span className="text-muted tabular-nums">{row.ticker ?? ''}</span>
				{tag && <span className={cn('px-1 rounded border text-[10px] leading-4', tag.color)}>{tag.label}</span>}
			</span>
			<span className="flex items-center gap-1 w-20 shrink-0">
				{row.boards.includes('all') && <span className="px-1 rounded bg-accent/10 text-accent text-[10px] leading-4">全榜</span>}
				{row.boards.includes('org') && <span className="px-1 rounded bg-purple-400/10 text-purple-400 text-[10px] leading-4">机构</span>}
				{row.range_days === 3 && <span className="px-1 rounded bg-amber-400/10 text-amber-400 text-[10px] leading-4">3日</span>}
			</span>
			<span className={cn('w-20 text-right tabular-nums', priceColorClass(row.change))}>{fmtPct(row.change)}</span>
			<span className={cn('w-24 text-right tabular-nums', priceColorClass(row.net_value))}>{fmtVolume(row.net_value)}</span>
			<span className={cn('w-24 text-right tabular-nums', priceColorClass(row.org_net_value))}>
				{row.org_net_value != null ? fmtVolume(row.org_net_value) : '—'}
			</span>
		</button>
	)
}

type SeatStock = NonNullable<DragonTigerSearchSeatRow['rows']>[number]

/** 关联股净买取游资席位口径, 缺失时兜底全榜净买 */
const seatNet = (s: SeatStock) => s.hot_money_item_net_value ?? s.net_value
const bySeatNetDesc = (a: SeatStock, b: SeatStock) => (seatNet(b) ?? 0) - (seatNet(a) ?? 0)

/** 席位双栏 master-detail: 左席位列表 (合计净买降序), 右选中席位的关联股明细 */
function SeatMasterDetail({ rows }: { rows: DragonTigerSearchSeatRow[] }) {
	// 后端按 provider 原序返回, 展示层统一按合计净买降序
	const seats = useMemo(() => [...rows].sort((a, b) => (b.buying ?? 0) - (a.buying ?? 0)), [rows])
	const [selected, setSelected] = useState<string | null>(null)
	const seat = seats.find(s => (s.name ?? '') === selected) ?? seats[0]
	const detail = useMemo(() => [...(seat?.rows ?? [])].sort(bySeatNetDesc), [seat])
	if (!seat) return null
	return (
		<div className="grid gap-2 p-2 md:grid-cols-[15rem_minmax(0,1fr)]">
			<div role="tablist" aria-label="席位列表" className="flex flex-col gap-0.5 min-w-0">
				{seats.map(s => {
					const on = s === seat
					const sorted = [...(s.rows ?? [])].sort(bySeatNetDesc)
					return (
						<button
							key={s.name ?? ''}
							type="button"
							role="tab"
							aria-selected={on}
							onClick={() => setSelected(s.name ?? '')}
							className={cn('w-full text-left px-2 py-1.5 rounded', on ? 'bg-accent/10' : 'hover:bg-accent/5')}
						>
							<span className="flex items-baseline gap-2">
								<span title={s.name ?? undefined} className={cn('flex-1 min-w-0 truncate font-medium', on ? 'text-accent' : 'text-foreground')}>
									{s.name ?? '—'}
								</span>
								<span className={cn('shrink-0 tabular-nums', priceColorClass(s.buying))}>{fmtVolume(s.buying)}</span>
							</span>
							<span className="block mt-0.5 text-[10px] text-muted truncate">
								{sorted.length}只{sorted[0] ? ` · 首位 ${sorted[0].name ?? sorted[0].ticker ?? ''}` : ' · 无关联个股'}
							</span>
						</button>
					)
				})}
			</div>
			<div role="tabpanel" className="min-w-0 rounded bg-accent/5 p-2">
				<div className="flex flex-wrap items-baseline gap-2 text-xs">
					<span className="font-medium text-foreground">{seat.name ?? '—'}</span>
					<span className="text-muted">{(seat.rows ?? []).length}只 · 合计净买</span>
					<span className={cn('tabular-nums', priceColorClass(seat.buying))}>{fmtVolume(seat.buying)}</span>
				</div>
				{detail.length > 0 ? (
					<>
						<div className="mt-1 grid grid-cols-[minmax(0,1fr)_5rem_6rem] gap-2 px-1 text-[10px] text-muted">
							<span>名称 / 代码</span>
							<span className="text-right">涨跌幅</span>
							<span className="text-right">席位净买</span>
						</div>
						{detail.map((s, i) => (
							<button
								key={`${s.thscode ?? s.ticker ?? i}`}
								type="button"
								onClick={() => openRow(s)}
								className="w-full grid grid-cols-[minmax(0,1fr)_5rem_6rem] gap-2 items-center px-1 py-1 text-left text-xs hover:bg-accent/10 border-b border-border/40 last:border-b-0"
							>
								<span className="flex items-center gap-1.5 min-w-0">
									<span className="truncate font-medium text-foreground">{s.name ?? s.ticker ?? '—'}</span>
									<span className="text-muted tabular-nums">{s.ticker ?? ''}</span>
								</span>
								<span className={cn('text-right tabular-nums', priceColorClass(s.change))}>{fmtPct(s.change)}</span>
								<span className={cn('text-right tabular-nums', priceColorClass(seatNet(s)))}>{fmtVolume(seatNet(s))}</span>
							</button>
						))}
					</>
				) : (
					<div className="px-1 py-2 text-xs text-muted">该席位无关联个股明细。</div>
				)}
			</div>
		</div>
	)
}

export function DragonTigerSearchPage() {
	const [dimension, setDimension] = useState<Dimension>('stock')
	const [start, setStart] = useState('')
	const [end, setEnd] = useState('')
	const [keywordInput, setKeywordInput] = useState('')
	const [keyword, setKeyword] = useState('')
	const rangeInvalid = Boolean(start && end && start > end)

	const q = useQuery({
		queryKey: QK.dragonTigerSearch(dimension, keyword, start || undefined, end || undefined),
		queryFn: () => api.dragonTigerSearch({ dimension, keyword, start: start || undefined, end: end || undefined }),
		staleTime: 60_000,
		enabled: !rangeInvalid,
	})
	const data = q.data

	const groups = useMemo(() => {
		const map = new Map<string, (DragonTigerSearchStockRow | DragonTigerSearchSeatRow)[]>()
		for (const row of data?.results ?? []) {
			const list = map.get(row.date)
			if (list) list.push(row)
			else map.set(row.date, [row])
		}
		return [...map.entries()].sort((a, b) => b[0].localeCompare(a[0]))
	}, [data])

	return (
		<div className="flex flex-col h-full min-h-0">
			<PageHeader title="龙虎榜" subtitle="个股 / 游资席位本地检索 · 仅覆盖本地已缓存日期" />
			<div className="px-5 py-3 flex flex-col gap-3 min-h-0 overflow-y-auto">
				<div className="flex flex-wrap items-center gap-3 text-xs">
					<div className="flex rounded border border-border overflow-hidden">
						{(['stock', 'seat'] as const).map(d => (
							<button
								key={d}
								type="button"
								onClick={() => setDimension(d)}
								className={cn('px-3 py-1', dimension === d ? 'bg-accent/15 text-accent' : 'text-secondary hover:bg-accent/5')}
							>
								{d === 'stock' ? '个股' : '席位'}
							</button>
						))}
					</div>
					<label className="flex items-center gap-1 text-secondary">
						起
						<input
							type="date" aria-label="起始日期" value={start} onChange={e => setStart(e.target.value)}
							className="px-1.5 py-0.5 rounded border border-border bg-transparent tabular-nums"
						/>
					</label>
					<label className="flex items-center gap-1 text-secondary">
						止
						<input
							type="date" aria-label="截止日期" value={end} onChange={e => setEnd(e.target.value)}
							className="px-1.5 py-0.5 rounded border border-border bg-transparent tabular-nums"
						/>
					</label>
					<form className="flex items-center gap-1.5" onSubmit={e => { e.preventDefault(); setKeyword(keywordInput.trim()) }}>
						<input
							aria-label="关键词" value={keywordInput} onChange={e => setKeywordInput(e.target.value)}
							placeholder={dimension === 'seat' ? '席位名关键词' : '名称 / 代码关键词'}
							className="w-44 px-2 py-0.5 rounded border border-border bg-transparent"
						/>
						<button type="submit" className="px-2.5 py-0.5 rounded border border-border text-secondary hover:bg-accent/5">搜索</button>
					</form>
					{data && <span className="text-muted">已扫描 {data.dates.length} 个缓存日期</span>}
				</div>

				{rangeInvalid && <div className="text-xs text-bear">起始日期不能晚于截止日</div>}
				{!rangeInvalid && q.isPending && <div className="text-xs text-muted">加载中…</div>}
				{!rangeInvalid && q.isError && (
					<div className="flex items-center gap-2 text-xs text-bear">
						加载失败: {(q.error as Error)?.message ?? '未知错误'}
						<button type="button" onClick={() => q.refetch()} className="px-2 py-0.5 rounded border border-border text-secondary hover:bg-accent/5">重试</button>
					</div>
				)}
				{data?.state === 'no_cache' && (
					<div className="text-xs text-secondary">
						暂无龙虎榜缓存。检索只覆盖本地已缓存日期, 请先在
						<Link to="/review" className="mx-0.5 text-accent hover:underline">复盘页</Link>
						查看龙虎榜卡片生成缓存。
					</div>
				)}
				{data?.state === 'ok' && groups.length === 0 && (
					<div className="text-xs text-muted">已扫描 {data.dates.length} 个缓存日期, 无匹配结果。可放宽日期范围或更换关键词。</div>
				)}
				{data?.state === 'ok' && groups.length > 0 && (
					<div className="flex flex-col gap-3">
						{dimension === 'stock' && (
							<div className="flex items-center gap-3 px-3 text-[10px] text-muted">
								<span className="w-44 shrink-0">名称 / 代码</span>
								<span className="w-20 shrink-0">榜单</span>
								<span className="w-20 text-right">涨跌幅</span>
								<span className="w-24 text-right">净买入</span>
								<span className="w-24 text-right">机构净买</span>
							</div>
						)}
						{groups.map(([date, rows]) => (
							<section key={date} className="rounded border border-border">
								<div className="px-3 py-1.5 text-xs font-medium text-secondary border-b border-border bg-accent/5 tabular-nums">{date}</div>
								{dimension === 'stock'
									? rows.filter((r): r is DragonTigerSearchStockRow => 'boards' in r)
										.map((row, i) => <StockRow key={`${date}-${row.thscode ?? row.ticker ?? i}`} row={row} />)
									: <SeatMasterDetail rows={rows.filter((r): r is DragonTigerSearchSeatRow => !('boards' in r))} />}
							</section>
						))}
					</div>
				)}
			</div>
		</div>
	)
}
