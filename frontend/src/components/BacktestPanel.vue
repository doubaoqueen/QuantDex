<script setup>
import { ref, inject, onMounted, onUnmounted, nextTick, watch } from 'vue'
import * as echarts from 'echarts'
import { api, fmt } from '../api.js'

const props = defineProps({ account: String })
// D-121：走势图接入 App 全局刷新心跳（15s 一跳 + 顶栏「刷新」手动触发），
// 不再自设 60s 慢轮询。此前两处走势图各自为政：点「刷新」页面其余数据全动、
// 图表纹丝不动（慢定时器最长要等 60s）——这就是"走势图不实时更新"的直接根因。
const refreshTick = inject('refreshTick', null)
const data = ref(null)
const elMain = ref(null)
let chart = null
let seq = 0                      // 请求序号：切账户/连点刷新并发时，旧响应迟到即弃（竞态守卫）
let lastSig = ''                 // 数据指纹：没变化就不重设图表（悬停 tooltip 不闪、缩放窗口不动）
const onResize = () => chart?.resize()

async function load() {
  const my = ++seq
  let d
  try {
    d = await api.get(`/api/backtest?account=${props.account}`)
  } catch (e) {
    d = { error: String(e) }
  }
  if (my !== seq) return                               // 已有更新请求：本次作废
  data.value = d
  await nextTick()
  if (data.value && data.value.error) {
    setTimeout(load, 5000)      // 接口出错（多为瞬时故障）：稍后自动重试
    return
  }
  render()
}

function sig(d) {
  const c = d && d.cmp
  if (!c) return 'empty'
  return [d.strategy || '', c.start, c.end, c.dates.length,
          c.dates[0], c.dates[c.dates.length - 1],
          c.walk[c.walk.length - 1], c.fixed[c.fixed.length - 1]].join('|')
}

function option(c) {
  return {
    backgroundColor: 'transparent',
    tooltip: { trigger: 'axis', backgroundColor: 'rgba(255,255,255,.96)', borderColor: '#e2e8f0',
               textStyle: { color: '#334155', fontSize: 12 } },
    legend: { data: ['固定 Top50/20', 'walk-forward（每年重选 N）', '沪深300'],
              left: 0, top: 0, textStyle: { fontSize: 11, color: '#64748b' } },
    // D-121 放大功能：全图 1900+ 个交易日挤在一起，首/尾两段只有几个像素宽，
    // 鼠标根本对不准、也看不清。三套缩放入口（对触屏/鼠标都友好）：
    //   ① 右上工具「框选放大」：图上拖一个矩形 → 精确放大选中的时间段（含"还原"一步回全程）；
    //   ② 滚轮缩放 + 图内按住拖拽平移（dataZoom inside）；
    //   ③ 底部区间滑杆：两个手柄直接拖到开头/结尾（还带数据缩略图）。
    // 另：双击图表任意处 = 还原全程视图。
    toolbox: {
      right: 0, top: 0, itemSize: 14,
      iconStyle: { borderColor: '#94a3b8' },
      emphasis: { iconStyle: { borderColor: '#2563eb' } },
      feature: {
        dataZoom: { yAxisIndex: 'none', title: { zoom: '框选放大', back: '还原缩放' } },
        restore: { title: '还原' }
      }
    },
    grid: { left: 52, right: 14, top: 34, bottom: 48 },
    xAxis: { type: 'category', data: c.dates,
             // interval 用 auto：缩放后 ECharts 按可见宽度重算标签密度（原先是固定稀疏间隔）
             axisLabel: { fontSize: 9.5, color: '#94a3b8', interval: 'auto' } },
    yAxis: { scale: true, axisLabel: { fontSize: 10, color: '#94a3b8' },
             splitLine: { lineStyle: { color: '#eef2f7' } } },
    dataZoom: [
      { type: 'inside', zoomOnMouseWheel: true, moveOnMouseMove: true },
      { type: 'slider', height: 16, bottom: 8,
        borderColor: '#e2e8f0', fillerColor: 'rgba(37,99,235,0.12)',
        handleStyle: { color: '#fff', borderColor: '#64748b' },
        moveHandleStyle: { color: '#cbd5e1' },
        textStyle: { fontSize: 9.5, color: '#94a3b8' },
        dataBackground: { lineStyle: { color: '#cbd5e1' },
                          areaStyle: { color: 'rgba(148,163,184,0.12)' } } }
    ],
    series: [
      { name: '固定 Top50/20', type: 'line', data: c.fixed, showSymbol: false,
        lineStyle: { width: 1.5 }, itemStyle: { color: '#dc2626' } },
      { name: 'walk-forward（每年重选 N）', type: 'line', data: c.walk, showSymbol: false,
        lineStyle: { width: 1.8 }, itemStyle: { color: '#2563eb' } },
      { name: '沪深300', type: 'line', data: c.bench, showSymbol: false,
        lineStyle: { width: 1.1 }, itemStyle: { color: '#94a3b8' } }
    ]
  }
}

// 抄下用户当前的缩放窗口（百分比口径）。数据追加时窗口按比例跟随——
// 盯着"末尾"看的话新数据进来仍贴着尾部，正是盯盘想要的语义。
function zoomState() {
  if (!chart) return null
  try {
    const dz = chart.getOption()?.dataZoom
    const z = dz && dz[0]
    if (z && (z.start != null || z.end != null)) return { start: z.start, end: z.end }
  } catch { /* ignore */ }
  return null
}

function resetZoom() {
  chart?.dispatchAction({ type: 'dataZoom', start: 0, end: 100 })
}

function mount() {
  const c = data.value?.cmp
  if (!c) return
  const dom = elMain.value
  if (!dom) { setTimeout(mount, 60); return }          // 容器还没挂上
  try {
    // 15s 心跳下每次刷新都整图重设（notMerge）——先把用户当前缩放窗口抄下来再还回去，
    // 否则盯着尾部看时一刷新就被拽回全程视图，放大功能等于每 15 秒失灵一次。
    const keep = chart && chart.getDom() === dom ? zoomState() : null
    if (chart && chart.getDom() !== dom) { chart.dispose(); chart = null }
    if (!chart) {
      chart = echarts.init(dom, null, { renderer: 'canvas', height: 300 })
      chart.getZr().on('dblclick', resetZoom)          // 双击图表：一步还原全程
    }
    const opt = option(c)
    if (keep) for (const dz of opt.dataZoom) Object.assign(dz, keep)
    chart.setOption(opt, true)
    requestAnimationFrame(() => {
      try { chart.resize({ height: 300 }) } catch { /* ignore */ }
    })
  } catch (e) {
    console.error('[BacktestPanel] 图表渲染失败:', e)
  }
}

function render() {
  if (!data.value || data.value.error) return
  if (chart && sig(data.value) === lastSig) return     // 数据没变：不重设图表
  lastSig = sig(data.value)
  mount()
}

const nText = (n) => (Array.isArray(n) ? `${n[0]} 只 / ${n[1]} 日调仓` : '—')

onMounted(() => {
  load()
  window.addEventListener('resize', onResize)
})
watch(() => props.account, load)
if (refreshTick) watch(refreshTick, load)              // 全局心跳：15s 自动 + 「刷新」手动
onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  chart?.dispose()
})
</script>

<template>
  <div class="qd-card qd-card--hover">
    <div class="mb-2 flex flex-wrap items-center gap-2">
      <span class="text-sm font-semibold">回测 · 全过程同轴对比</span>
      <span v-if="data && data.strategy" class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">{{ data.strategy }}</span>
      <span v-if="data && data.cmp" class="text-[11px] text-slate-400">
        {{ data.cmp.start }} ~ {{ data.cmp.end }} · 两条策略线从同一天 1.0 起算 · 保真口径（扣费/涨跌停/停牌）
      </span>
      <span class="ml-auto text-[11px] text-amber-700">历史模拟，非实盘收益</span>
    </div>

    <div v-if="data && !data.error && data.cmp" class="space-y-3">
      <div ref="elMain" class="h-[300px] w-full"></div>
      <div class="-mt-2 text-[10.5px] text-slate-400">
        放大：滚轮缩放 / 图内拖拽平移 / 右上工具<b>框选</b>某段放大 · 底部滑杆拖到首尾 · 双击还原全程
        <span class="live-dot">●</span> 每 15 秒随全局心跳自动更新
      </div>

      <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
        <div class="rounded-lg border border-rose-100 bg-rose-50/40 p-2.5">
          <div class="mb-1 text-xs font-semibold text-rose-700">固定 Top50 / 20 日（参数是看全样本定的，相当于"作弊"）</div>
          <div class="grid grid-cols-4 gap-1.5 text-center text-[11px]">
            <div><div class="text-slate-500">总收益</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.fixed_stats.total)">{{ fmt.pct(data.cmp.fixed_stats.total) }}</div></div>
            <div><div class="text-slate-500">年化</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.fixed_stats.ann)">{{ fmt.pct(data.cmp.fixed_stats.ann) }}</div></div>
            <div><div class="text-slate-500">超额</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.fixed_stats.excess)">{{ fmt.pct(data.cmp.fixed_stats.excess) }}</div></div>
            <div><div class="text-slate-500">最大回撤</div>
              <div class="tabular font-semibold text-emerald-700">{{ fmt.pct(data.cmp.fixed_stats.mdd) }}</div></div>
          </div>
        </div>
        <div class="rounded-lg border border-sky-100 bg-sky-50/40 p-2.5">
          <div class="mb-1 text-xs font-semibold text-sky-700">walk-forward（每年只用之前的数据重选 N，可实盘复现）</div>
          <div class="grid grid-cols-4 gap-1.5 text-center text-[11px]">
            <div><div class="text-slate-500">总收益</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.walk_stats.total)">{{ fmt.pct(data.cmp.walk_stats.total) }}</div></div>
            <div><div class="text-slate-500">年化</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.walk_stats.ann)">{{ fmt.pct(data.cmp.walk_stats.ann) }}</div></div>
            <div><div class="text-slate-500">超额</div>
              <div class="tabular font-semibold" :class="fmt.signCls(data.cmp.walk_stats.excess)">{{ fmt.pct(data.cmp.walk_stats.excess) }}</div></div>
            <div><div class="text-slate-500">最大回撤</div>
              <div class="tabular font-semibold text-emerald-700">{{ fmt.pct(data.cmp.walk_stats.mdd) }}</div></div>
          </div>
        </div>
      </div>

      <!-- 逐年：当年用的 N + 两条线当年表现 -->
      <div>
        <div class="mb-1 text-xs font-medium text-slate-500">
          逐年对照（样本外那几年，<b>每年年初</b>只用之前的数据重选"选几只 / 几天调仓"）
        </div>
        <table class="tabular w-full text-sm">
          <thead class="bg-slate-50 text-xs text-slate-500">
            <tr>
              <th class="px-2 py-1.5 text-left">年份</th>
              <th class="text-left">当年采用 N</th>
              <th>固定 50/20</th>
              <th>walk-forward</th>
              <th>差（WF−固定）</th>
              <th>沪深300</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in (data.yearly_cmp || [])" :key="r.year" class="border-t border-slate-100">
              <td class="px-2 py-1">{{ r.year }}</td>
              <td class="text-left text-[11px]"
                  :class="r.n_used ? 'text-sky-700' : 'text-slate-400'">
                {{ r.n_used ? nText(r.n_used) : '训练段（2018）' }}
              </td>
              <td class="text-right" :class="fmt.signCls(r.fixed)">{{ fmt.pct(r.fixed) }}</td>
              <td class="text-right font-medium" :class="fmt.signCls(r.walk)">{{ fmt.pct(r.walk) }}</td>
              <td class="text-right" :class="fmt.signCls(r.walk != null && r.fixed != null ? r.walk - r.fixed : null)">
                {{ fmt.pct(r.walk != null && r.fixed != null ? r.walk - r.fixed : null) }}
              </td>
              <td class="text-right" :class="fmt.signCls(r.bench)">{{ fmt.pct(r.bench) }}</td>
            </tr>
          </tbody>
        </table>
        <div class="mt-1 text-[11px] leading-snug text-slate-400">
          已知局限：walk-forward 只重选"选几只 / 几天调仓"，<b>因子组合本身是看过全样本后定的</b>；
          D-042 的 FDR 多重检验里 46 个因子 q&lt;0.1 一个都没通过。2019 那一折的训练段只有 2018 一年，参数选择噪音大。
        </div>
      </div>
    </div>
    <div v-else-if="data && data.error" class="py-10 text-center text-sm text-slate-400">
      回测数据加载失败（{{ data.error }}）<span class="live-dot">· 自动重试中</span>
    </div>
    <div v-else class="py-10 text-center text-sm text-slate-400">
      暂无同轴对比数据——先运行 <code class="rounded bg-slate-100 px-1">scripts/05</code> 与
      <code class="rounded bg-slate-100 px-1">scripts/06</code>
    </div>
  </div>
</template>
