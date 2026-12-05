import { lazy } from 'react'
import { Library } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'

export const HkInstruments = lazy(() => import('./Page').then(m => ({ default: m.HkInstruments })))

/**
 * 港股维表浏览页。
 *
 * 走扩展机制而非核心路由: 删掉本目录即整体卸载, `extensions/bootstrap.ts` 的
 * import.meta.glob 构建期自动发现本目录, 零注册改动。
 * 🔴 刻意做成港股专页而不是「A 股标的列表加 market 开关」: 维表端点
 * `/api/hk/instruments` 只有港股数据源, 同页切市场只会得到永远为空的 A 股 tab
 * (§7 市场差异是数据而非控制流, 组件内禁止按市场分支)。
 */
const extension: FrontendExtension = {
	id: 'official.hk-instruments',
	apiVersion: 1,
	routes: [
		{ id: 'hk-instruments', path: '/hk-instruments', component: HkInstruments },
	],
	navigation: [
		{ id: 'hk-instruments', routeId: 'hk-instruments', label: '港股维表', icon: Library, badge: 'HK' },
	],
}

export default extension
