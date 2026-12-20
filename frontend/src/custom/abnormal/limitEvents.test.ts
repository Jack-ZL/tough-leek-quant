import { describe, expect, it } from 'vitest'
import { fmtSealedMinutes, recentEventChips, sealStatus } from './limitEvents'
import type { LimitEventItem } from '@/lib/api'

const seq: LimitEventItem[] = [
	{ time: '09:31', type: 'seal' },
	{ time: '10:02', type: 'open' },
	{ time: '10:15', type: 'reseal' },
	{ time: '11:00', type: 'open' },
	{ time: '11:20', type: 'reseal' },
	{ time: '13:05', type: 'open' },
	{ time: '13:30', type: 'reseal' },
	{ time: '14:40', type: 'open' },
]

describe('recentEventChips', () => {
	it('默认取最近 6 条且保持时间序', () => {
		const chips = recentEventChips(seq)
		expect(chips).toHaveLength(6)
		expect(chips[0].label).toBe('10:15回封')
		expect(chips[chips.length - 1].label).toBe('14:40开')
	})

	it('首封标签为 时间+封', () => {
		const chips = recentEventChips(seq.slice(0, 1))
		expect(chips[0].label).toBe('09:31封')
	})

	it('max 可配且 key 唯一', () => {
		const chips = recentEventChips(seq, 3)
		expect(chips.map(c => c.label)).toEqual(['13:05开', '13:30回封', '14:40开'])
		expect(new Set(chips.map(c => c.key)).size).toBe(3)
	})

	it('空事件返回空数组', () => {
		expect(recentEventChips([])).toEqual([])
	})
})

describe('fmtSealedMinutes', () => {
	it('不足 1 小时显示分钟', () => {
		expect(fmtSealedMinutes(0)).toBe('0分')
		expect(fmtSealedMinutes(45)).toBe('45分')
	})
	it('整小时省略分钟, 否则 时+分', () => {
		expect(fmtSealedMinutes(60)).toBe('1时')
		expect(fmtSealedMinutes(83)).toBe('1时23分')
		expect(fmtSealedMinutes(240)).toBe('4时')
	})
})

describe('sealStatus', () => {
	it('封板中 / 已开板', () => {
		expect(sealStatus({ currently_sealed: true }).label).toBe('封板中')
		expect(sealStatus({ currently_sealed: false }).label).toBe('已开板')
	})
})