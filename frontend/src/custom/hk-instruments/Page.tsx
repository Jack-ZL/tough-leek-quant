import { useEffect, useRef, useState, type ReactNode } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Library, RefreshCw, Search } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { Skeleton } from '@/components/data/Skeleton'

/**
 * 港股维表浏览 — 服务端分页 + 搜索 + 双柜台开关。
 *
 * 🔴 **不做列排序**: 后端 `GET /api/hk/instruments` 固定 `sort("symbol")` 升序且
 * 无排序参数, 只对当前页 50 行做本地排序会造成「全市场已排序」的跨页误导。
 * 页头注明「按代码升序」, 排序能力等后端契约扩展后再加。
 *
 * 🔴 两种空态语义分开: `synced:false` 是「维表从没同步过」(引导去数据页同步),
 * `synced:true && total===0` 是「过滤条件下无匹配」—— 把前者显示成后者会让用户
 * 以为搜错了关键词, 实际是本地根本没有数据 (§4 fail closed)。
 *
 * 🔴 null 一律渲染「—」: lot_size 缺失是「上游没给」, 显示成 0 等于伪造每手股数。
 */

/** 每页 50 条。后端 limit 上限 5000, 但浏览页取小页降低单页渲染与传输成本。 */
const PAGE_SIZE = 50

/** 空值占位。🔴 不能换成 0 / 空串: 「未知」和「零」是两种状态。 */
const NA = '—'

export function HkInstruments() {
	// input 是输入框即时值, q 是 debounce 后的请求值 —— 分开存避免每敲一键打一次请求
	const [input, setInput] = useState('')
	const [q, setQ] = useState('')
	const [includeCny, setIncludeCny] = useState(false)
	const [offset, setOffset] = useState(0)

	useEffect(() => {
		// 300ms debounce: 连续输入只发最后一个词。q 变更与 offset 归零放在同一个
		// 定时器回调里, React 18 自动批处理 ⇒ 不会出现「新 q + 旧 offset」的中间请求
		const t = setTimeout(() => {
			const next = input.trim()
			if (next !== q) {
				setQ(next)
				setOffset(0)
			}
		}, 300)
		return () => clearTimeout(t)
	}, [input, q])

	const query = useQuery({
		queryKey: QK.hkInstruments(q, includeCny, PAGE_SIZE, offset),
		// api.hkInstruments 内部只在 includeCnyCounter 为 true 时附加参数, 随后端契约
		queryFn: () => api.hkInstruments({ q, includeCnyCounter: includeCny, limit: PAGE_SIZE, offset }),
		// 翻页保留上一份数据直到新页就绪, 避免表格整体闪烁消失 (§7)
		placeholderData: keepPreviousData,
	})

	const data = query.data
	const total = data?.total ?? 0
	const items = data?.items ?? []
	const pageCount = Math.ceil(total / PAGE_SIZE)
	const page = Math.floor(offset / PAGE_SIZE)

	// 🔴 页脚必须跟随「正在展示的那份数据」: keepPreviousData 期间 data 还是上一页,
	// 拿新 offset 配旧 total 会让页码与内容脱节。记录最近一次数据已落定的 offset,
	// placeholder 期间继续显示旧页码。
	const settledOffsetRef = useRef(offset)
	if (!query.isPlaceholderData) settledOffsetRef.current = offset
	const shownOffset = query.isPlaceholderData ? settledOffsetRef.current : offset
	const shownPage = Math.floor(shownOffset / PAGE_SIZE)

	return (
		<div className="flex h-full flex-col">
			<PageHeader
				title="港股维表"
				subtitle="全市场标的基础信息 · 按代码升序(服务端固定排序) · 默认不含人民币柜台"
				right={
					<button
						type="button"
						onClick={() => void query.refetch()}
						disabled={query.isFetching}
						title="重新读取本地维表"
						className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-btn border border-border bg-surface/80 px-3 text-xs text-secondary transition-colors hover:text-foreground disabled:opacity-50"
					>
						<RefreshCw className={`h-3.5 w-3.5 ${query.isFetching ? 'animate-spin' : ''}`} />
						刷新
					</button>
				}
			/>
			<div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
				<div className="mx-auto max-w-7xl space-y-4">
					{/* 过滤条 */}
					<section className="flex flex-wrap items-center gap-2">
						<div className="relative">
							<Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
							<input
								value={input}
								onChange={e => setInput(e.target.value)}
								placeholder="代码 / 名称"
								aria-label="搜索港股标的"
								className="h-8 w-56 rounded-btn border border-border bg-surface pl-7 pr-2 text-xs text-foreground placeholder:text-muted"
							/>
						</div>
						<label className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary">
							<input
								type="checkbox"
								checked={includeCny}
								onChange={e => {
									setIncludeCny(e.target.checked)
									// 双柜台开关改变结果集, 旧 offset 可能越界 ⇒ 回到第一页
									setOffset(0)
								}}
								aria-label="含人民币柜台"
								className="h-3 w-3 accent-current"
							/>
							含人民币柜台
						</label>
						<span className="text-[11px] text-muted">
							人民币柜台与港币柜台是同一份基本面, 默认不重复展示
						</span>
					</section>

					{query.error ? (
						/* 加载失败独立于空态: 「拉不到」不能说成「没有数据」 */
						<div className="rounded-card border border-danger/40 bg-danger/5 px-5 py-10 text-center text-sm text-danger">
							加载失败 · {(query.error as Error).message}
						</div>
					) : data && !data.synced ? (
						<EmptyState
							icon={Library}
							title="港股维表尚未同步"
							hint="本地还没有港股标的数据。请到「数据」页执行港股维表同步, 完成后再回来浏览。"
						/>
					) : data && total === 0 ? (
						<EmptyState
							icon={Search}
							title="无匹配标的"
							hint="当前搜索条件下没有匹配的港股标的。试试更换关键词, 或勾选「含人民币柜台」。"
						/>
					) : (
						<>
							<section className="overflow-hidden rounded-card border border-border bg-surface">
								<table className="w-full text-xs">
									<thead className="border-b border-border bg-base/60 text-[11px] text-muted">
										<tr>
											<Th>代码</Th>
											<Th>名称</Th>
											<Th>行业</Th>
											<Th>上市日期</Th>
											<Th right>每手股数</Th>
											<Th>人民币柜台</Th>
											<Th>对应港币柜台</Th>
										</tr>
									</thead>
									<tbody>
										{items.map(it => (
											<tr key={it.symbol} className="border-b border-border/50 transition-colors hover:bg-elevated/40">
												<td className="whitespace-nowrap px-2 py-1.5 font-mono text-foreground">{it.symbol}</td>
												<td className="max-w-[12rem] truncate px-2 py-1.5 text-foreground" title={it.name ?? undefined}>
													{it.name ?? NA}
												</td>
												<td className="max-w-[10rem] truncate px-2 py-1.5 text-muted" title={it.industry ?? undefined}>
													{it.industry ?? NA}
												</td>
												<td className="whitespace-nowrap px-2 py-1.5 font-mono text-secondary">{it.listing_date ?? NA}</td>
												<td className="whitespace-nowrap px-2 py-1.5 text-right font-mono text-foreground">
													{it.lot_size == null ? <span className="text-muted">{NA}</span> : it.lot_size}
												</td>
												<td className="whitespace-nowrap px-2 py-1.5 text-secondary">
													{it.is_cny_counter == null ? NA : it.is_cny_counter ? '是' : '否'}
												</td>
												<td className="whitespace-nowrap px-2 py-1.5 font-mono text-muted">{it.hkd_counter ?? NA}</td>
											</tr>
										))}
										{query.isLoading &&
											Array.from({ length: 8 }).map((_, i) => (
												<tr key={`sk-${i}`} className="border-b border-border/50">
													<td colSpan={7} className="px-2 py-2">
														<Skeleton w="w-1/3" h="h-3" />
													</td>
												</tr>
											))}
									</tbody>
								</table>
							</section>

							{/* 分页条: 服务端分页, 边界按钮 disabled; 取数中禁用翻页, 防连点使页码与内容脱节 */}
							{data && total > 0 && (
								<div className="flex flex-wrap items-center justify-between gap-3 text-[11px] text-muted">
									<span>第 {shownOffset + 1}–{Math.min(shownOffset + PAGE_SIZE, total)} 条，共 {total} 条</span>
									{pageCount > 1 && (
										<div className="flex items-center gap-2">
											<button
												type="button"
												onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
												disabled={offset === 0 || query.isFetching}
												className="rounded-btn border border-border px-2 py-1 disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
											>
												上一页
											</button>
											<span>{shownPage + 1} / {pageCount}</span>
											<button
												type="button"
												onClick={() => setOffset(Math.min((pageCount - 1) * PAGE_SIZE, offset + PAGE_SIZE))}
												disabled={page >= pageCount - 1 || query.isFetching}
												className="rounded-btn border border-border px-2 py-1 disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
											>
												下一页
											</button>
										</div>
									)}
								</div>
							)}
						</>
					)}
				</div>
			</div>
		</div>
	)
}

/** 本地表头。刻意不带排序按钮: 后端固定 symbol 升序、无排序参数, 见文件头注释。 */
function Th({ children, right }: { children: ReactNode; right?: boolean }) {
	return (
		<th className={`px-2 py-2 font-normal ${right ? 'text-right' : 'text-left'}`}>{children}</th>
	)
}
