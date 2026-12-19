<script setup>
// 两池回测对比（D-124）：沪深300 成分 vs 无门槛主板全池。
// 用户 2026-12-08 指认：项目长期把「沪深300」当股票池，误读成「两市 300 只」；
// 真正能买的是主板（创业板 10 万、科创板/北交所 50 万门槛）。这里把两池同策略
// 的回测并列，并额外给出「池内等权」——去掉它才是选股 alpha，否则是宽池 beta。
import { ref, onMounted, onUnmounted, nextTick, watch, inject } from 'vue'
import * as echarts from 'echarts'
import { api } from '../api.js'

const refreshTick = inject('refreshTick', null)
const data = ref(null)
const err = ref('')
const el = ref(null)
let chart = null
const onResize = () => chart?.resize()
const pct = (v) => (v == null || Number.isNaN(v) ? '—' : (v * 100).toFixed(2) + '%')
const num = (v) => (v == null || Number.isNaN(v) ? '—' : Number(v).toFixed(2))

const SERIES = [
  { key: 'csi300', name: '沪深300 成分', color: '#94a3b8', width: 1.4 },
  { key: 'mainboard', name: '无门槛主板全池', color: '#2563eb', width: 2 },
  { key: 'csi300_ew', name: '沪深300 池内等权', color: '#cbd5e1', width: 1, dash: true },
  { key: 'mainboard_ew', name: '主板池内等权', color: '#f59e0b', width: 1, dash: true }
]

function draw() {
  const s = data.value?.series
  if (!s || !s.dates || !el.value) return
  chart?.dispose()
  chart = echarts.init(el.value, null, { renderer: 'canvas' })
  const series = SERIES.filter(x => Array.isArray(s[x.key])).map(x => ({
    name: x.name, type: 'line', data: s[x.key], showSymbol: false,
    lineStyle: { width: x.width, type: x.dash ? 'dashed' : 'solid' },
    itemStyle: { color: x.color }, connectNulls: true
  }))
  chart.setOption({
    backgroundColor: 'transparent',
    tooltip: { trigger: 'axis', backgroundColor: 'rgba(255,255,255,.96)', borderColor: '#e2e8f0',
               textStyle: { color: '#334155', fontSize: 12 } },
    legend: { top: 0, textStyle: { fontSize: 11, color: '#64748b' } },
    grid: { left: 52, right: 16, top: 34, bottom: 40 },
    xAxis: { type: 'category', data: s.dates,
             axisLabel: { fontSize: 9.5, color: '#94a3b8', interval: 'auto' } },
    yAxis: { type: 'value', scale: true, axisLabel: { fontSize: 10, color: '#94a3b8' },
             splitLine: { lineStyle: { color: '#eef2f7' } } },
    dataZoom: [
      { type: 'inside' },
      { type: 'slider', height: 14, bottom: 6, borderColor: '#e2e8f0',
        fillerColor: 'rgba(37,99,235,0.10)', textStyle: { fontSize: 9, color: '#94a3b8' } }
    ],
    series
  }, true)
}

async function load() {
  try {
    const d = await api.get('/api/universe_compare')
    data.value = d
    err.value = d.ok === false ? (d.note || '尚未生成') : ''
    if (d.ok !== false) {
      await nextTick()
      draw()
    }
  } catch (e) {
    err.value = String(e)
  }
}

onMounted(() => { load(); window.addEventListener('resize', onResize) })
if (refreshTick) watch(refreshTick, load)
onUnmounted(() => { window.removeEventListener('resize', onResize); chart?.dispose() })
</script>

<template>
  <div class="qd-card qd-card--hover">
    <div class="mb-2 flex flex-wrap items-center gap-2">
      <span class="text-sm font-semibold">股票池对比 · 沪深300 成分 vs 无门槛主板全池</span>
      <span v-if="data?.window" class="text-[11px] text-slate-400">
        {{ data.window[0] }} ~ {{ data.window[1] }} · Top{{ data.top_n }} / {{ data.rebalance }} 日调仓
      </span>
      <span class="ml-auto text-[11px] text-amber-700">历史模拟，非实盘收益</span>
    </div>

    <div v-if="err" class="py-8 text-center text-sm text-slate-400">{{ err }}</div>
    <template v-else-if="data && data.rows">
      <div ref="el" class="h-[280px] w-full"></div>

      <div class="mt-3 overflow-x-auto">
        <table class="tabular w-full text-sm">
          <thead class="bg-slate-50 text-xs text-slate-500">
            <tr>
              <th class="px-2 py-1.5 text-left">股票池</th>
              <th>标的数</th><th>总收益</th><th>年化</th><th>最大回撤</th><th>夏普</th>
              <th>超额(vs 300)</th><th>池内等权</th><th>策略−等权</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in data.rows" :key="r.universe" class="border-t border-slate-100">
              <td class="px-2 py-1 text-left">{{ r.label }}</td>
              <td class="text-right">{{ r.n_assets ?? '—' }}</td>
              <td class="text-right" :class="r.total >= 0 ? 'text-red-600' : 'text-emerald-600'">{{ pct(r.total) }}</td>
              <td class="text-right" :class="r.ann >= 0 ? 'text-red-600' : 'text-emerald-600'">{{ pct(r.ann) }}</td>
              <td class="text-right text-emerald-700">{{ pct(r.mdd) }}</td>
              <td class="text-right">{{ num(r.sharpe) }}</td>
              <td class="text-right">{{ pct(r.excess_total) }}</td>
              <td class="text-right text-slate-500">{{ pct(r.ew_total) }}</td>
              <td class="text-right font-medium">{{ pct(r.alpha_vs_ew) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
        <div v-if="data.wf && data.wf.csi300">
          <div class="mb-1 text-xs font-medium text-slate-500">walk-forward 样本外（每年只用之前的数据选参）</div>
          <table class="tabular w-full text-sm">
            <thead class="bg-slate-50 text-xs text-slate-500">
              <tr><th class="px-2 py-1 text-left">池</th><th>年化</th><th>最大回撤</th><th>信息比率</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.rows" :key="'wf-' + r.universe" class="border-t border-slate-100">
                <td class="px-2 py-1 text-left">{{ r.label }}</td>
                <td class="text-right" :class="data.wf[r.universe]?.ann >= 0 ? 'text-red-600' : 'text-emerald-600'">
                  {{ pct(data.wf[r.universe]?.ann) }}</td>
                <td class="text-right text-emerald-700">{{ pct(data.wf[r.universe]?.mdd) }}</td>
                <td class="text-right">{{ num(data.wf[r.universe]?.ir) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div>
          <div class="mb-1 text-xs font-medium text-slate-500">逐年收益</div>
          <table class="tabular w-full text-sm">
            <thead class="bg-slate-50 text-xs text-slate-500">
              <tr><th class="px-2 py-1 text-left">年份</th><th>沪深300 成分</th><th>无门槛主板</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.yearly" :key="r.year" class="border-t border-slate-100">
                <td class="px-2 py-1">{{ r.year }}</td>
                <td class="text-right" :class="r.csi300_ret >= 0 ? 'text-red-600' : 'text-emerald-600'">{{ pct(r.csi300_ret) }}</td>
                <td class="text-right" :class="r.mainboard_ret >= 0 ? 'text-red-600' : 'text-emerald-600'">{{ pct(r.mainboard_ret) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="mt-2 text-[11px] leading-snug text-slate-400">
        {{ data.note }}。<b>策略−等权</b> 才是选股能力；剩下的是宽池 beta（主板更小市值），别当 alpha。
        实操可行性看「体检」的预算回放（整手/最低佣金/现金约束），不看名义净值。
      </div>
    </template>
  </div>
</template>
