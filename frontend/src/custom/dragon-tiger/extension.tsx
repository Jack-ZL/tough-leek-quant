import {lazy} from 'react'
import type {FrontendExtension} from '@/extensions/types'
import {IconDragonTiger} from '@/components/BrandIcons'

export const DragonTigerSearchPage = lazy(() => import('./Page').then(m => ({default: m.DragonTigerSearchPage})))

const extension: FrontendExtension = {
	id: 'official.dragon-tiger',
	apiVersion: 1,
	routes: [
		{id: 'dragon-tiger', path: '/dragon-tiger', component: DragonTigerSearchPage},
	],
	navigation: [
		{id: 'dragon-tiger', routeId: 'dragon-tiger', label: '龙虎榜', icon: IconDragonTiger},
	],
}

export default extension
