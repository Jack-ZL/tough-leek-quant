// @vitest-environment jsdom
// 龙虎榜独立检索页验收: 个股/席位双维度、关键词提交、日期范围校验、
// no_cache / 空结果 / 错误重试状态, 以及行点击拉起预览 (thscode 缺失用 ticker 兜底)。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { DragonTigerSearchPage } from './Page'
import type { DragonTigerSearchPayload } from '@/lib/api'

const { searchMock, openMock } = vi.hoisted(() => ({
  searchMock: vi.fn(),
  openMock: vi.fn(() => true),
}))

vi.mock('@/lib/api', () => ({ api: { dragonTigerSearch: searchMock } }))
vi.mock('@/extensions/stockPreview', () => ({ openStockPreview: openMock }))

const stockPayload: DragonTigerSearchPayload = {
  state: 'ok', dimension: 'stock', keyword: '', start: null, end: null,
  dates: ['2026-11-04', '2026-11-03'],
  results: [
    { date: '2026-11-04', boards: ['all', 'org'], thscode: '600519.SH', ticker: '600519', name: '贵州茅台', change: 0.012, net_value: 93000000, org_net_value: 50000000, range_days: 1 },
    { date: '2026-11-04', boards: ['all'], thscode: null, ticker: '002731', name: '萃华退', change: -0.107143, net_value: -525558.3, range_days: 1 },
    { date: '2026-11-03', boards: ['org'], thscode: '300750.SZ', ticker: '300750', name: '宁德时代', change: 0.05, net_value: 120000000, range_days: 3 },
  ],
}

const seatPayload: DragonTigerSearchPayload = {
  state: 'ok', dimension: 'seat', keyword: '', start: null, end: null,
  dates: ['2026-11-04'],
  results: [
    {
      date: '2026-11-04', name: 'T王', buying: 5000000,
      rows: [
        { thscode: '600519.SH', ticker: '600519', name: '贵州茅台', change: 0.012, net_value: 93000000, hot_money_item_net_value: 3000000, range_days: 1 },
      ],
    },
  ],
}

// 双栏 master-detail: 后端按 provider 原序返回, 前端按合计净买降序排列表与明细
const seatMultiPayload: DragonTigerSearchPayload = {
  state: 'ok', dimension: 'seat', keyword: '', start: null, end: null,
  dates: ['2026-11-04'],
  results: [
    {
      date: '2026-11-04', name: '小席位', buying: 3000000,
      rows: [
        { thscode: '002731.SZ', ticker: '002731', name: '萃华退', change: -0.1, net_value: -500000, hot_money_item_net_value: -1000000, range_days: 1 },
      ],
    },
    {
      date: '2026-11-04', name: '大席位', buying: 5000000,
      rows: [
        { thscode: '600519.SH', ticker: '600519', name: '贵州茅台', change: 0.012, net_value: 93000000, hot_money_item_net_value: 1000000, range_days: 1 },
        { thscode: '300750.SZ', ticker: '300750', name: '宁德时代', change: 0.05, net_value: 120000000, hot_money_item_net_value: 4000000, range_days: 1 },
      ],
    },
  ],
}

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  searchMock.mockReset()
  openMock.mockReset()
  openMock.mockReturnValue(true)
  searchMock.mockImplementation(async (p?: { dimension?: string }) =>
    p?.dimension === 'seat' ? seatPayload : stockPayload)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
})

async function settle() {
  await act(async () => { await new Promise(r => setTimeout(r, 80)) })
}

async function renderPage() {
  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <DragonTigerSearchPage />
      </QueryClientProvider>
    </MemoryRouter>,
  ))
  await settle()
}

/** 精确匹配按钮文案 (维度切换/重试等控件), 避免误中数据行 */
const btn = (text: string) => [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === text)
const rowBtn = (text: string) => [...host.querySelectorAll('button')].find(b => b.textContent?.includes(text))

/** React 受控 input 赋值: 原生 setter + input 事件 (直接改 .value 不触发 onChange) */
function setInput(el: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  setter.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
}

it('默认个股维度: 按日期降序分组渲染 + 本地缓存覆盖提示', async () => {
  await renderPage()
  expect(searchMock).toHaveBeenCalledWith(expect.objectContaining({ dimension: 'stock' }))
  const text = host.textContent ?? ''
  expect(text).toContain('贵州茅台')
  expect(text).toContain('宁德时代')
  expect(text).toContain('萃华退')
  expect(text.indexOf('2026-11-04')).toBeGreaterThanOrEqual(0)
  expect(text.indexOf('2026-11-04')).toBeLessThan(text.indexOf('2026-11-03'))
  expect(text).toContain('仅覆盖本地已缓存日期')
  expect(text).toContain('已扫描 2 个缓存日期')
})

it('点击个股行拉起预览; thscode=null 用 ticker 兜底', async () => {
  await renderPage()
  await act(async () => { rowBtn('贵州茅台')!.click() })
  expect(openMock).toHaveBeenCalledWith(expect.objectContaining({ symbol: '600519.SH', name: '贵州茅台' }))
  await act(async () => { rowBtn('萃华退')!.click() })
  expect(openMock).toHaveBeenCalledWith(expect.objectContaining({ symbol: '002731' }))
})

it('切席位维度: 请求 dimension=seat, 渲染席位与关联股 (净买取席位口径)', async () => {
  await renderPage()
  await act(async () => { btn('席位')!.click() })
  await settle()
  expect(searchMock).toHaveBeenLastCalledWith(expect.objectContaining({ dimension: 'seat' }))
  const text = host.textContent ?? ''
  expect(text).toContain('T王')
  expect(text).toContain('500.00万')
  expect(text).toContain('贵州茅台')
  expect(text).toContain('300.00万')
  // 明细面板内的个股行才拉起预览 (左侧 tab 文案含"首位"预览, 不是数据行)
  const panelRow = [...host.querySelectorAll<HTMLButtonElement>('[role="tabpanel"] button')].find(b => b.textContent?.includes('贵州茅台'))
  await act(async () => { panelRow!.click() })
  expect(openMock).toHaveBeenCalledWith(expect.objectContaining({ symbol: '600519.SH' }))
})

it('席位双栏: 列表按合计净买降序, 默认选中首位且明细按席位净买降序', async () => {
  searchMock.mockImplementation(async (p?: { dimension?: string }) =>
    p?.dimension === 'seat' ? seatMultiPayload : stockPayload)
  await renderPage()
  await act(async () => { btn('席位')!.click() })
  await settle()
  const tabs = [...host.querySelectorAll('[role="tab"]')]
  expect(tabs.length).toBe(2)
  expect(tabs[0].textContent).toContain('大席位')
  expect(tabs[1].textContent).toContain('小席位')
  const panel = host.querySelector('[role="tabpanel"]')!
  expect(panel).toBeTruthy()
  const text = panel.textContent ?? ''
  expect(text).toContain('大席位')
  expect(text).toContain('500.00万')
  expect(text).toContain('宁德时代')
  expect(text).toContain('贵州茅台')
  expect(text).not.toContain('萃华退')
  expect(text.indexOf('400.00万')).toBeGreaterThanOrEqual(0)
  expect(text.indexOf('400.00万')).toBeLessThan(text.indexOf('100.00万'))
})

it('席位双栏: 点击左侧席位切换右侧明细与选中态', async () => {
  searchMock.mockImplementation(async (p?: { dimension?: string }) =>
    p?.dimension === 'seat' ? seatMultiPayload : stockPayload)
  await renderPage()
  await act(async () => { btn('席位')!.click() })
  await settle()
  await act(async () => { rowBtn('小席位')!.click() })
  const tabs = [...host.querySelectorAll('[role="tab"]')]
  const small = tabs.find(t => t.textContent?.includes('小席位'))!
  expect(small.getAttribute('aria-selected')).toBe('true')
  expect(tabs.find(t => t.textContent?.includes('大席位'))!.getAttribute('aria-selected')).toBe('false')
  const text = host.querySelector('[role="tabpanel"]')!.textContent ?? ''
  expect(text).toContain('小席位')
  expect(text).toContain('萃华退')
  expect(text).toContain('-100.00万')
  expect(text).not.toContain('贵州茅台')
})

it('关键词提交后才进请求参数', async () => {
  await renderPage()
  const input = host.querySelector('input[aria-label="关键词"]') as HTMLInputElement
  expect(input).toBeTruthy()
  await act(async () => { setInput(input, '茅台') })
  expect(searchMock).not.toHaveBeenCalledWith(expect.objectContaining({ keyword: '茅台' }))
  await act(async () => {
    host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
  await settle()
  expect(searchMock).toHaveBeenLastCalledWith(expect.objectContaining({ keyword: '茅台', dimension: 'stock' }))
})

it('no_cache: 提示暂无缓存并引导去复盘页', async () => {
  searchMock.mockResolvedValue({
    state: 'no_cache', dimension: 'stock', keyword: '', start: null, end: null, dates: [], results: [],
  } satisfies DragonTigerSearchPayload)
  await renderPage()
  expect(host.textContent).toContain('暂无龙虎榜缓存')
  const link = [...host.querySelectorAll('a')].find(a => a.getAttribute('href') === '/review')
  expect(link).toBeDefined()
})

it('ok 空结果: 提示已扫描日期数与无匹配', async () => {
  searchMock.mockResolvedValue({ ...stockPayload, results: [] })
  await renderPage()
  expect(host.textContent).toContain('无匹配')
  expect(host.textContent).toContain('已扫描 2 个缓存日期')
})

it('错误态展示重试按钮, 重试后恢复渲染', async () => {
  searchMock.mockRejectedValue(new Error('boom'))
  await renderPage()
  expect(host.textContent).toContain('加载失败')
  searchMock.mockImplementation(async () => stockPayload)
  await act(async () => { btn('重试')!.click() })
  await settle()
  expect(host.textContent).toContain('贵州茅台')
})

it('start>end: 不发请求并内联警告', async () => {
  await renderPage()
  const startEl = host.querySelector('input[aria-label="起始日期"]') as HTMLInputElement
  const endEl = host.querySelector('input[aria-label="截止日期"]') as HTMLInputElement
  expect(startEl).toBeTruthy()
  expect(endEl).toBeTruthy()
  await act(async () => { setInput(endEl, '2026-11-01') })
  await settle()
  expect(searchMock).toHaveBeenLastCalledWith(expect.objectContaining({ end: '2026-11-01' }))
  const calls = searchMock.mock.calls.length
  await act(async () => { setInput(startEl, '2026-11-05') })
  await settle()
  expect(searchMock.mock.calls.length).toBe(calls)
  expect(host.textContent).toContain('起始日期不能晚于截止日')
})
