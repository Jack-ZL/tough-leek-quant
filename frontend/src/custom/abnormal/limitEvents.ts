// 封板事件面板纯函数 helper — 事件 chips / 封板时长 / 状态标签 (与 Page 渲染解耦便于测试)。
import type { LimitEventItem, LimitEventType } from '@/lib/api'

export const LIMIT_EVENT_META: Record<LimitEventType, { label: string; cls: string }> = {
	seal: { label: '封', cls: 'text-bull bg-bull/10 border-bull/25' },
	open: { label: '开', cls: 'text-orange-400 bg-orange-400/10 border-orange-400/25' },
	reseal: { label: '回封', cls: 'text-cyan-400 bg-cyan-400/10 border-cyan-400/25' },
}

export interface EventChip {
	key: string
	label: string
	cls: string
}

/** 取最近 max 条事件 (保持时间升序), 标签如 "09:31封" / "10:02开" / "10:15回封"。 */
export function recentEventChips(events: LimitEventItem[], max = 6): EventChip[] {
	return events.slice(-max).map((ev, i) => ({
		key: `${ev.time}-${ev.type}-${i}`,
		label: `${ev.time}${LIMIT_EVENT_META[ev.type].label}`,
		cls: LIMIT_EVENT_META[ev.type].cls,
	}))
}

/** 封板时长 (分钟 bar 计数) → "45分" / "1时23分" / "4时"。 */
export function fmtSealedMinutes(minutes: number): string {
	if (minutes < 60) return `${minutes}分`
	const h = Math.floor(minutes / 60)
	const m = minutes % 60
	return m ? `${h}时${m}分` : `${h}时`
}

/** 最新 bar 封板状态标签。 */
export function sealStatus(row: { currently_sealed: boolean }): { label: string; cls: string } {
	return row.currently_sealed
		? { label: '封板中', cls: 'text-bull bg-bull/10 border-bull/25' }
		: { label: '已开板', cls: 'text-orange-400 bg-orange-400/10 border-orange-400/25' }
}