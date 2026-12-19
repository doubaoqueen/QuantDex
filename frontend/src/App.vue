<script setup>
import { ref, computed, onMounted, onUnmounted, provide, watch } from 'vue'
import { api, fmt } from './api.js'
import OverviewCards from './components/OverviewCards.vue'
import SchoolView from './components/SchoolView.vue'
import ResearchView from './components/ResearchView.vue'
import PreflightCheck from './components/PreflightCheck.vue'
import KlineModal from './components/KlineModal.vue'
import NavChart from './components/NavChart.vue'
import BacktestPanel from './components/BacktestPanel.vue'
import UniverseCompare from './components/UniverseCompare.vue'
import PositionsTable from './components/PositionsTable.vue'
import CandidatesPanel from './components/CandidatesPanel.vue'
import FactorPanel from './components/FactorPanel.vue'
import OrdersPanel from './components/OrdersPanel.vue'
import RegimeCard from './components/RegimeCard.vue'
import LimitWatch from './components/LimitWatch.vue'
import CalendarPanel from './components/CalendarPanel.vue'
import DayDetailModal from './components/DayDetailModal.vue'
import StrategyOutlook from './components/StrategyOutlook.vue'
import TodayBrief from './components/TodayBrief.vue'
import OpsTable from './components/OpsTable.vue'
import JobLog from './components/JobLog.vue'

// D-128：账户列表唯一来源 = 后端 registry（经 /api/strategies 下发），
// 不再在页面里硬编码——否则每砍一个账户都要改前端，且容易和后端漂移。
const accounts = ref([])
// 按策略分组：同策略可有多个账户（下拉分组展示）
const strategyGroups = computed(() => {
  const seen = new Map()
  for (const a of accounts.value) {
    if (!seen.has(a.strategy)) seen.set(a.strategy, [])
    seen.get(a.strategy).push(a)
  }
  return [...seen.entries()].map(([name, accs]) => ({ name, accs }))
})
const view = ref('console')   // console | school | research（与 location.hash 同步）
// 量化学院此前是"死胡同"视图——唯一退出方式是 F5。现在：SchoolView 内 ← 返回按钮/Esc，
// 且 hash 记忆视图，#school 可直接深链接（2026-11-13）
watch(view, (v) => {
  if (v === 'school') history.replaceState(null, '', '#school')
  else if (v === 'research') history.replaceState(null, '', '#research')
  else if (location.hash) history.replaceState(null, '', location.pathname + location.search)
})
const account = ref('large')          // 当前选中账户，驱动全部面板与主题色
const overviews = ref({})             // key -> overview
const regime = ref(null)
const positions = ref([])
const orders = ref([])
const trades = ref([])
const ops = ref([])
const alerts = ref([])
const freshness = ref(null)
const toast = ref('')
let toastTimer = null

function say(msg) {
  toast.value = msg
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (toast.value = ''), 2600)
}
provide('toast', say)
provide('account', account)
// D-121 全局刷新心跳：loadAll 每被触发一次（15s 定时器或顶栏「刷新」按钮）就 +1。
// 自轮询面板（净值曲线/回测走势图）watch 它即可与全页同拍刷新——此前两图各持
// 30s/60s 慢定时器、与全局刷新完全脱钩，点「刷新」后图表纹丝不动（走势图"不实时"根因）。
const refreshTick = ref(0)
provide('refreshTick', refreshTick)

// 全局「点标的 → K 线弹窗」（2026-11-14）：任何面板 inject('kline').open(symbol, ctx?) 即可，
// ctx 为持仓行上下文（可选）。弹窗挂载在根组件、Teleport 到 body，SchoolView 之上也能弹出。
const klineReq = ref(null)
provide('kline', {
  open: (symbol, ctx = null, name = '') => {
    klineReq.value = { symbol, ctx, name, account: account.value }
  },
})

// 日历点选（D-103）：点某交易日 → 弹出该日全部账户全景（净值/持仓/成交/日报）
const dayReq = ref(null)

// D-114 方案 A：控制台二级子页（总览/持仓/策略/复盘），默认总览。
// 日报面板被踢出控制台（用户裁决：功能与其他面板重复）——摘要由 TodayBrief
// 承担，全文由日历点选（DayDetailModal）承担。
const consoleView = ref('overview')
const consoleTabs = [
  { key: 'overview', label: '总览' },
  { key: 'positions', label: '持仓' },
  { key: 'strategy', label: '策略' },
  { key: 'review', label: '复盘' },
]

// 返回顶部胶囊（交互反馈包）：滚动超过一屏后出现
const showTop = ref(false)
function onScroll() { showTop.value = window.scrollY > 640 }
function toTop() { window.scrollTo({ top: 0, behavior: 'smooth' }) }
onMounted(() => window.addEventListener('scroll', onScroll, { passive: true }))
onUnmounted(() => window.removeEventListener('scroll', onScroll))
// 切主视图/子页都回到页首（D-116）：内容区过渡期间高度会先塌再涨，
// 若停留在深滚动位置会被浏览器钳制 scrollTop 造成"上蹿下跳"——先回顶，抖动消失
watch(view, () => { window.scrollTo({ top: 0 }); onScroll() })

// 切子页：先瞬时回顶再换内容（D-116 抖动修复）——避免过渡期高度塌缩时
// 浏览器钳制滚动位置造成的上蹿下跳
function switchConsole(k) {
  if (k === consoleView.value) return
  window.scrollTo({ top: 0 })
  consoleView.value = k
  onScroll()
}

// ---------------------------------------------------------------- 主题色
// 规则：选中账户的持仓——上涨市值占比决定红色覆盖比例，平均涨幅决定鲜艳度；绿色同理。
const theme = computed(() => {
  const rows = positions.value
  if (!rows || !rows.length) return { red: 0, green: 0, redV: 0, greenV: 0 }
  let upMV = 0, downMV = 0, flatMV = 0, upSum = 0, downSum = 0
  for (const r of rows) {
    const mv = Number(r.weight) || 0
    if (r.pct == null) { flatMV += mv; continue }
    if (r.pct > 0) { upMV += mv; upSum += r.pct * mv }
    else if (r.pct < 0) { downMV += mv; downSum += r.pct * mv }
    else flatMV += mv
  }
  const total = upMV + downMV + flatMV || 1
  const avgUp = upMV > 0 ? upSum / upMV : 0
  const avgDown = downMV > 0 ? downSum / downMV : 0
  return {
    red: upMV / total,
    green: downMV / total,
    redV: Math.min(Math.abs(avgUp) / 0.02, 1),   // 平均涨 2% 即最鲜艳
    greenV: Math.min(Math.abs(avgDown) / 0.02, 1)
  }
})
// 切账户时数据未到之前，主题先平滑退到中性，避免"僵住后猛跳"
const themeSuppress = ref(false)
const themeView = computed(() => themeSuppress.value
  ? { red: 0, green: 0, redV: 0, greenV: 0 }
  : theme.value)
const redOpacity = computed(() => (themeView.value.red > 0.001 ? 0.16 + 0.30 * themeView.value.redV : 0))
const greenOpacity = computed(() => (themeView.value.green > 0.001 ? 0.16 + 0.30 * themeView.value.greenV : 0))

// ---------------------------------------------------------------- 数据
async function loadAccountScoped() {
  const acc = account.value
  const [ov, pos, ord, trd, op, al] = await Promise.all([
    api.get(`/api/overview?account=${acc}`).catch(() => null),
    api.get(`/api/positions?account=${acc}`).catch(() => ({ rows: [] })),
    api.get(`/api/orders?account=${acc}`).catch(() => ({ rows: [] })),
    api.get(`/api/trades?account=${acc}`).catch(() => ({ rows: [] })),
    api.get(`/api/ops?account=${acc}`).catch(() => ({ rows: [] })),
    api.get(`/api/position_alerts?account=${acc}`).catch(() => ({ rows: [] }))
  ])
  if (acc !== account.value) return          // 切换竞态保护
  overviews.value = { ...overviews.value, [acc]: ov }
  positions.value = pos.rows || []
  orders.value = ord.rows || []
  trades.value = trd.rows || []
  ops.value = op.rows || []
  alerts.value = al.rows || []
}

async function loadCommon() {
  const accs = accounts.value
  if (!accs.length) return
  const [rg, fr, ...ovs] = await Promise.all([
    api.get('/api/regime').catch(() => null),
    api.get('/api/freshness').catch(() => null),
    ...accs.map(a => api.get(`/api/overview?account=${a.key}`).catch(() => null))
  ])
  regime.value = rg
  freshness.value = fr
  overviews.value = Object.fromEntries(accs.map((a, i) => [a.key, ovs[i]]))
}

async function ensureAccounts() {
  if (accounts.value.length) return
  try {
    const r = await api.get('/api/strategies')
    accounts.value = (r.accounts || []).map(a => ({
      key: a.key, label: a.label, strategy: a.strategy || ''
    }))
    const preferred = r.default || accounts.value[0]?.key
    if (preferred && !accounts.value.some(a => a.key === account.value)) {
      account.value = preferred
    }
  } catch { /* 接口失败时保持空态，不伪造账户 */ }
}

async function loadAll() {
  refreshTick.value++        // 心跳先行：自轮询面板（走势图等）与本轮同拍取数
  await ensureAccounts()
  await Promise.all([loadCommon(), loadAccountScoped()])
}

let timer = null
onMounted(() => {
  if (location.hash === '#school') view.value = 'school'
  if (location.hash === '#research') view.value = 'research'
  loadAll()
  timer = setInterval(loadAll, 15000)
})
onUnmounted(() => clearInterval(timer))

function switchAccount(acc) {
  if (account.value === acc) return
  account.value = acc
  themeSuppress.value = true
  loadAccountScoped().finally(() => { themeSuppress.value = false })
}

const accLabel = computed(() =>
  accounts.value.find(a => a.key === account.value)?.label || '')
const currentStrategy = computed(() =>
  accounts.value.find(a => a.key === account.value)?.strategy || '')
// D-127：当日换手日提醒（总览/策略/复盘都显示；盘中盘前也不用等 19:00 pending）
const rebInfo = computed(() => overviews.value[account.value]?.rebalance || null)
const rebToday = computed(() => !!rebInfo.value?.rebalance_today)
const menuOpen = ref(false)   // 兼容保留
const openGroup = ref(null)   // 触屏点击兜底：一级菜单
const subOpen = ref(null)     // 触屏点击兜底：二级菜单

// 巧思：账户行背景色 = 盈亏状态（A 股习惯：盈利红 / 亏损绿 / 未开仓灰）
function rowCls(o) {
  const c = o && o.cum_ret != null ? o.cum_ret : null
  if (c == null || c === 0) return 'bg-slate-400'
  return c > 0 ? 'bg-gradient-to-r from-rose-600 to-red-500' : 'bg-gradient-to-r from-emerald-700 to-emerald-600'
}
function isGroupActive(g) { return g.accs.some(a => a.key === account.value) }
function shortStrategy(name) { return name.split(' · ')[0] }
function cumText(o) {
  const c = o && o.cum_ret != null ? o.cum_ret : null
  if (c == null) return '…'
  return (c > 0 ? '+' : '') + (c * 100).toFixed(2) + '%'
}
</script>

<template>
  <!-- 主题背景：软边渐变（末端渐隐到 0）+ scaleY 占比 + 透明度=鲜艳度，全程 GPU 合成 -->
  <div class="theme-layer" :style="{
    transform: `scaleY(${themeView.red.toFixed(4)})`,
    background: 'linear-gradient(180deg, rgba(224,49,49,0.85) 0%, rgba(224,49,49,0.28) 55%, rgba(224,49,49,0) 100%)',
    opacity: redOpacity
  }"></div>
  <div class="theme-layer theme-layer--bottom" :style="{
    transform: `scaleY(${themeView.green.toFixed(4)})`,
    background: 'linear-gradient(0deg, rgba(5,150,105,0.85) 0%, rgba(5,150,105,0.28) 55%, rgba(5,150,105,0) 100%)',
    opacity: greenOpacity
  }"></div>

  <div class="min-h-screen text-slate-800">
    <!-- 顶栏（D-106 重设计）：白底 + 品牌字标 + 分段标签导航，视图切换不再覆盖 -->
    <header class="sticky top-0 z-20 border-b border-slate-200/70 bg-white/85 backdrop-blur">
      <div class="mx-auto flex max-w-[1440px] flex-wrap items-center gap-3 px-6 py-2.5">
        <span class="qd-wordmark text-lg select-none">QuantDex</span>
        <nav class="flex items-center gap-1">
          <button class="qd-tab" :class="view==='console' && 'qd-tab--active'"
                  @click="view='console'">控制台</button>
          <button class="qd-tab" :class="view==='school' && 'qd-tab--active'"
                  @click="view='school'">量化学院</button>
          <button class="qd-tab" :class="view==='research' && 'qd-tab--active'"
                  @click="view='research'">研究室</button>
        </nav>

        <div class="group relative">
          <button class="qd-btn qd-btn--ghost"
                  @click="openGroup = openGroup ? null : 'root'">
            <span>{{ shortStrategy(currentStrategy) }}</span>
            <span class="text-[11px] font-normal text-slate-400">{{ accLabel }}</span>
            <span class="text-[10px] text-slate-400 transition-transform duration-200"
                  :class="(openGroup || menuOpen) && 'rotate-180'">▼</span>
          </button>
          <!-- 一级：全部策略 -->
          <div v-if="openGroup === 'root'" class="fixed inset-0 z-30" @click="openGroup = null; subOpen = null"></div>
          <div class="invisible absolute left-0 z-40 mt-1.5 w-52 -translate-y-1 rounded-2xl bg-white p-1.5 opacity-0 shadow-xl transition-all duration-150
                      group-hover:visible group-hover:translate-y-0 group-hover:opacity-100"
               :class="openGroup === 'root' ? 'visible translate-y-0 opacity-100' : ''">
            <div v-for="g in strategyGroups" :key="g.name" class="group/sub relative">
              <button class="flex w-full items-center justify-between rounded-xl px-3 py-2 text-sm transition"
                      :class="isGroupActive(g) ? 'bg-slate-100 font-semibold' : 'hover:bg-slate-50'"
                      @click="subOpen = subOpen === g.name ? null : g.name">
                <span class="flex items-center gap-1.5">
                  <span class="h-1.5 w-1.5 rounded-full"
                        :class="isGroupActive(g) ? 'bg-sky-500' : 'bg-slate-300'"></span>
                  {{ shortStrategy(g.name) }}
                </span>
                <span class="text-[10px] text-slate-400"
                      :class="subOpen === g.name && 'text-sky-500'">▸</span>
              </button>
              <!-- 二级：该策略的账户 -->
              <div class="invisible absolute left-full top-0 z-40 ml-1.5 w-64 -translate-x-1 rounded-2xl bg-white p-2 opacity-0 shadow-xl transition-all duration-150
                          group-hover/sub:visible group-hover/sub:translate-x-0 group-hover/sub:opacity-100"
                   :class="subOpen === g.name ? 'visible translate-x-0 opacity-100' : ''">
                <div class="px-2 pb-1 pt-1.5 text-[11px] font-medium tracking-wide text-slate-400">
                  {{ g.name }}
                </div>
                <button v-for="a in g.accs" :key="a.key"
                        @click="switchAccount(a.key); openGroup = null; subOpen = null"
                        class="mb-1 flex w-full items-center justify-between rounded-xl px-3 py-2 text-sm text-white shadow-sm transition hover:brightness-110"
                        :class="rowCls(overviews[a.key])">
                  <span class="flex items-center gap-1.5 font-medium">
                    <span class="w-4">{{ account === a.key ? '✓' : '' }}</span>{{ a.label }}
                  </span>
                  <span class="tabular text-xs font-semibold">{{ cumText(overviews[a.key]) }}</span>
                </button>
              </div>
            </div>
            <div class="px-3 pb-1 pt-1 text-[10px] text-slate-400">悬停策略查看账户 · 行色=盈亏</div>
          </div>
        </div>

        <span class="hidden text-xs text-slate-500 md:inline">{{ accLabel }}</span>
        <div class="ml-auto flex items-center gap-2">
          <span v-if="freshness && !freshness.error"
                class="qd-chip"
                :title="freshness.last_auto ? `上次自动更新：${freshness.last_auto}` : '本次会话还没触发过自动更新'"
                :class="freshness.stale ? 'bg-amber-100 text-amber-800' : 'bg-emerald-100 text-emerald-800'">
            数据：{{ freshness.last_closed }} · {{ freshness.up_to_date }}/{{ freshness.sample }} 已更新
          </span>
          <span v-if="freshness && freshness.missing_reports && freshness.missing_reports.length"
                class="qd-chip bg-orange-100 text-orange-800"
                :title="`未生成日报的账户：${freshness.missing_reports.join('、')}（打开服务会自动补跑并合并发信）`">
            日报待补 {{ freshness.missing_reports.length }}
          </span>
          <button class="qd-btn qd-btn--primary" @click="loadAll(); say('已刷新')">刷新</button>
        </div>
      </div>
      <!-- 市场温度条：红/绿宽度 = 持仓涨/跌市值占比 -->
      <div class="flex h-1.5 w-full" :title="`红 ${fmt.pct(themeView.red,1)} / 绿 ${fmt.pct(themeView.green,1)}（持仓市值占比）`">
        <div class="temp-seg" :style="{ width: (themeView.red*100)+'%', backgroundColor: `rgb(224,49,49,${0.55+0.45*themeView.redV})` }"></div>
        <div class="flex-1 bg-slate-200"></div>
        <div class="temp-seg" :style="{ width: (themeView.green*100)+'%', backgroundColor: `rgb(5,150,105,${0.55+0.45*themeView.greenV})` }"></div>
      </div>
    </header>

    <!-- 内容区：三个视图共用一个文档流（不再 fixed 覆盖） -->
    <main class="mx-auto max-w-[1440px] px-6 py-6">
      <!-- 二级子页导航（D-114）：放在过渡层之外——切子页时导航不闪烁（D-115） -->
      <div v-if="view === 'console'" class="sticky top-[60px] z-10 -mx-1 mb-4 flex flex-wrap items-center gap-1.5 rounded-2xl bg-white/85 px-2 py-1.5 backdrop-blur shadow-sm">
        <button v-for="t in consoleTabs" :key="t.key" class="qd-subtab"
                :class="consoleView === t.key && 'qd-subtab--active'"
                @click="switchConsole(t.key)">{{ t.label }}</button>
        <span class="ml-auto hidden text-[11px] text-slate-400 md:inline">{{ accLabel }}</span>
      </div>
      <!-- D-127：换手日提醒（所有子页可见）——盘中/盘前提示今天排程；晚间生成
           pending 订单后直接提示待审批笔数，不点进「持仓」也能看到入口。 -->
      <div v-if="view === 'console' && (rebToday || (orders.length && consoleView !== 'positions'))"
           class="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-2xl border border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-900">
        <template v-if="rebToday">
          <span class="rounded-md bg-amber-500 px-2 py-0.5 text-[11px] font-semibold text-white">今日调仓日</span>
          <span class="tabular font-semibold">{{ rebInfo.next_sched }}</span>
          <template v-if="orders.length">
            <span>待审批 {{ orders.length }} 笔（不否决 = 默认下一交易日开盘执行）</span>
            <button class="qd-btn qd-btn--ghost ml-auto" @click="switchConsole('positions')">去审批 →</button>
          </template>
          <template v-else>
            <span>今晚 19:00 流水线生成待成交订单，请于下一交易日开盘前到「调仓审批」确认</span>
          </template>
        </template>
        <template v-else>
          <span class="font-semibold">调仓审批</span>
          <span>{{ orders.length }} 笔待成交订单待确认（不否决 = 默认下一交易日开盘执行）</span>
          <button class="qd-btn qd-btn--ghost ml-auto" @click="switchConsole('positions')">去审批 →</button>
        </template>
      </div>

      <Transition name="qd-view" mode="out-in">
      <div :key="view + ':' + (view === 'console' ? consoleView : '')">
      <template v-if="view === 'console'">
        <div v-if="consoleView === 'overview'" class="space-y-5">
          <!-- 总览（默认）：打开 3 秒知道"今天怎么样" -->
          <div class="grid grid-cols-1 gap-5 lg:grid-cols-3">
            <div class="lg:col-span-2">
              <OverviewCards :accounts="accounts" :overviews="overviews" :selected="account"
                             @select="switchAccount" />
            </div>
            <RegimeCard :regime="regime" />
          </div>
          <div class="grid grid-cols-1 gap-5 xl:grid-cols-2">
            <TodayBrief :account="account" @open="dayReq = $event" />
            <CalendarPanel @pick="dayReq = $event" />
          </div>
          <NavChart :account="account" :label="accLabel" />
        </div>

        <div v-else-if="consoleView === 'positions'" class="space-y-5">
          <!-- 持仓：管仓位 -->
          <div class="grid grid-cols-1 gap-5 xl:grid-cols-3">
            <div class="xl:col-span-2">
              <PositionsTable :rows="positions" :account="account" :account-label="accLabel"
                              :alerts="alerts" :orders="orders" />
            </div>
            <OrdersPanel :orders="orders" :trades="trades" :account="account" :account-label="accLabel"
                         @changed="loadAccountScoped" />
          </div>
        </div>

        <div v-else-if="consoleView === 'strategy'" class="space-y-5">
          <!-- 策略：看选股逻辑 -->
          <StrategyOutlook :account="account" />
          <LimitWatch />
          <PreflightCheck />
          <div class="grid grid-cols-1 gap-5 xl:grid-cols-2">
            <CandidatesPanel :account="account" />
            <FactorPanel :account="account" />
          </div>
        </div>

        <div v-else-if="consoleView === 'review'" class="space-y-5">
          <!-- 复盘：查历史与验证（日报面板已按用户裁决移除——
               摘要在总览「今日要点」，全文点日历任意交易日查看） -->
          <BacktestPanel :account="account" />
          <UniverseCompare />
          <div class="grid grid-cols-1 gap-5 xl:grid-cols-3">
            <div class="xl:col-span-2">
              <OpsTable :rows="ops" :account="account" :account-label="accLabel" />
            </div>
            <JobLog @done="loadAll" />
          </div>
        </div>

        <footer class="pb-8 pt-4 text-center text-xs text-slate-400">
          QuantDex 本地控制台 · Vue3 + Tailwind · 数据每 15 秒自动刷新 · T+1 开盘撮合口径
        </footer>
      </template>

      <SchoolView v-else-if="view === 'school'" @back="view='console'" />
      <ResearchView v-else-if="view === 'research'" @back="view='console'" />
      </div>
      </Transition>
    </main>
  </div>

  <!-- 返回顶部胶囊（长页交互反馈包） -->
  <Transition name="qd-view">
    <button v-if="showTop" class="qd-top-btn" @click="toTop">↑ 顶部</button>
  </Transition>

  <KlineModal :req="klineReq" @close="klineReq = null" />
  <DayDetailModal :req="dayReq" @close="dayReq = null" />
</template>
