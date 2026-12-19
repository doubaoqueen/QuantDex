<script setup>
// 涨跌停观察（D-063 用户需求；D-122 修正数据源；D-126 分页）。
// 全市场口径：东财三池（涨停 / 跌停 / 炸板）。此前每列只显示前 12 条、其余用
// "还有 N 只…"省略——用户 2026-12-08 指认"池未能显现完全"，改为三列各自分页，
// 全部标的都能翻到，不再省略。
import { onMounted, ref, inject, watch } from 'vue'
import { api, fmt } from '../api.js'

const kline = inject('kline')
const refreshTick = inject('refreshTick', null)   // D-121 心跳：15s + 「刷新」手动

const PAGE_SIZE = 10
const data = ref(null)
const err = ref(false)
const pages = ref({ up: 0, down: 0, broke: 0 })

async function load() {
  try {
    const d = await api.get('/api/limit_watch')
    const dateChanged = !data.value || data.value.date !== d.date
    data.value = d
    err.value = false
    // 只在换日时回到第一页；15s 心跳刷新不能把正在翻页的用户拽回第 1 页
    if (dateChanged) pages.value = { up: 0, down: 0, broke: 0 }
  } catch {
    err.value = true
  }
}
onMounted(load)
if (refreshTick) watch(refreshTick, load)        // 后端 300s 缓存，轮询开销可忽略

const total = (list) => (list || []).length
const pageCount = (list) => Math.max(1, Math.ceil(total(list) / PAGE_SIZE))
// 页码越界保护：数据变短时把当前页钳到最后一页
const curPage = (list, key) => Math.min(pages.value[key], pageCount(list) - 1)
const pageRows = (list, key) => {
  const p = curPage(list, key)
  return (list || []).slice(p * PAGE_SIZE, (p + 1) * PAGE_SIZE)
}
const rangeText = (list, key) => {
  const n = total(list)
  if (!n) return '0 只'
  const p = curPage(list, key)
  const lo = p * PAGE_SIZE + 1
  const hi = Math.min((p + 1) * PAGE_SIZE, n)
  return `第 ${lo}–${hi} / 共 ${n} 只`
}
function turn(list, key, delta) {
  const max = pageCount(list) - 1
  pages.value[key] = Math.min(Math.max(curPage(list, key) + delta, 0), max)
}
const sealTip = (x) => x.seal_amt != null ? `封板资金 ${(x.seal_amt / 1e8).toFixed(2)} 亿 · ` : ''
const rowTip = (x) => sealTip(x) + '点击查看该标的近一年走势'
</script>

<template>
  <div class="qd-card qd-card--hover">
    <div class="flex items-center justify-between">
      <span class="qd-title">涨跌停观察（全市场）</span>
      <span class="tabular text-xs text-slate-400" v-if="data?.date">{{ data.date }}</span>
    </div>

    <div v-if="err" class="mt-2 text-sm text-slate-400">接口异常</div>
    <div v-else-if="!data" class="mt-2 text-sm text-slate-400">加载中…</div>
    <div v-else-if="data.note && !data.up.length && !data.down.length && !data.broke.length"
         class="mt-2 text-sm text-slate-400">{{ data.note }}</div>
    <template v-else>
      <div class="mt-3 grid grid-cols-1 gap-4 md:grid-cols-3">
        <!-- 涨停 -->
        <div>
          <div class="flex items-center gap-2">
            <span class="rounded-full bg-rose-600 px-2 py-0.5 text-xs font-semibold text-white">涨停</span>
            <span class="tabular text-xs text-slate-400">{{ data.up.length }} 只</span>
          </div>
          <div class="mt-2 min-h-[264px] space-y-1">
            <div v-for="x in pageRows(data.up, 'up')" :key="x.symbol"
                 class="flex cursor-pointer items-center justify-between rounded-md bg-rose-50 px-2 py-1 text-sm hover:bg-rose-100"
                 :title="rowTip(x)" @click="kline.open(x.symbol, null, x.name)">
              <span class="truncate">
                <span class="font-medium text-slate-700">{{ x.name }}</span>
                <span class="tabular ml-1 text-xs text-slate-400">{{ x.symbol }}</span>
                <span v-if="x.streak > 1" class="ml-1 rounded bg-rose-200 px-1 text-[10px] font-semibold text-rose-800">{{ x.streak }}连板</span>
                <span v-else-if="x.breaks > 0" class="ml-1 text-[10px] text-amber-700" title="盘中炸板后回封">炸{{ x.breaks }}次回封</span>
              </span>
              <span class="tabular font-medium text-rose-600">{{ fmt.pct(x.pct) }}</span>
            </div>
            <div v-if="!data.up.length" class="text-xs text-slate-400">无</div>
          </div>
          <div v-if="data.up.length > PAGE_SIZE"
               class="mt-1 flex items-center justify-between text-[11px] text-slate-400">
            <button class="qd-page-btn" :disabled="curPage(data.up, 'up') === 0"
                    @click="turn(data.up, 'up', -1)">‹ 上一页</button>
            <span class="tabular">{{ rangeText(data.up, 'up') }} · {{ curPage(data.up, 'up') + 1 }}/{{ pageCount(data.up) }}</span>
            <button class="qd-page-btn" :disabled="curPage(data.up, 'up') >= pageCount(data.up) - 1"
                    @click="turn(data.up, 'up', 1)">下一页 ›</button>
          </div>
          <div v-else class="mt-1 text-[11px] text-slate-400">{{ rangeText(data.up, 'up') }}</div>
        </div>

        <!-- 跌停 -->
        <div>
          <div class="flex items-center gap-2">
            <span class="rounded-full bg-emerald-600 px-2 py-0.5 text-xs font-semibold text-white">跌停</span>
            <span class="tabular text-xs text-slate-400">{{ data.down.length }} 只</span>
          </div>
          <div class="mt-2 min-h-[264px] space-y-1">
            <div v-for="x in pageRows(data.down, 'down')" :key="x.symbol"
                 class="flex cursor-pointer items-center justify-between rounded-md bg-emerald-50 px-2 py-1 text-sm hover:bg-emerald-100"
                 :title="rowTip(x)" @click="kline.open(x.symbol, null, x.name)">
              <span class="truncate">
                <span class="font-medium text-slate-700">{{ x.name }}</span>
                <span class="tabular ml-1 text-xs text-slate-400">{{ x.symbol }}</span>
                <span v-if="x.streak > 1" class="ml-1 rounded bg-emerald-200 px-1 text-[10px] font-semibold text-emerald-800">{{ x.streak }}连跌</span>
              </span>
              <span class="tabular font-medium text-emerald-600">{{ fmt.pct(x.pct) }}</span>
            </div>
            <div v-if="!data.down.length" class="text-xs text-slate-400">无</div>
          </div>
          <div v-if="data.down.length > PAGE_SIZE"
               class="mt-1 flex items-center justify-between text-[11px] text-slate-400">
            <button class="qd-page-btn" :disabled="curPage(data.down, 'down') === 0"
                    @click="turn(data.down, 'down', -1)">‹ 上一页</button>
            <span class="tabular">{{ rangeText(data.down, 'down') }} · {{ curPage(data.down, 'down') + 1 }}/{{ pageCount(data.down) }}</span>
            <button class="qd-page-btn" :disabled="curPage(data.down, 'down') >= pageCount(data.down) - 1"
                    @click="turn(data.down, 'down', 1)">下一页 ›</button>
          </div>
          <div v-else class="mt-1 text-[11px] text-slate-400">{{ rangeText(data.down, 'down') }}</div>
        </div>

        <!-- 炸板（触板未封住） -->
        <div>
          <div class="flex items-center gap-2">
            <span class="rounded-full bg-amber-500 px-2 py-0.5 text-xs font-semibold text-white">炸板</span>
            <span class="tabular text-xs text-slate-400">{{ data.broke.length }} 只</span>
          </div>
          <div class="mt-2 min-h-[264px] space-y-1">
            <div v-for="x in pageRows(data.broke, 'broke')" :key="x.symbol"
                 class="flex cursor-pointer items-center justify-between rounded-md bg-amber-50 px-2 py-1 text-sm hover:bg-amber-100"
                 :title="rowTip(x)" @click="kline.open(x.symbol, null, x.name)">
              <span class="truncate">
                <span class="font-medium text-slate-700">{{ x.name }}</span>
                <span class="tabular ml-1 text-xs text-slate-400">{{ x.symbol }}</span>
                <span class="ml-1 text-[10px] text-amber-700">炸{{ x.breaks ?? '?' }}次</span>
              </span>
              <span class="tabular font-medium" :class="fmt.signCls(x.pct)">{{ fmt.pct(x.pct) }}</span>
            </div>
            <div v-if="!data.broke.length" class="text-xs text-slate-400">无</div>
          </div>
          <div v-if="data.broke.length > PAGE_SIZE"
               class="mt-1 flex items-center justify-between text-[11px] text-slate-400">
            <button class="qd-page-btn" :disabled="curPage(data.broke, 'broke') === 0"
                    @click="turn(data.broke, 'broke', -1)">‹ 上一页</button>
            <span class="tabular">{{ rangeText(data.broke, 'broke') }} · {{ curPage(data.broke, 'broke') + 1 }}/{{ pageCount(data.broke) }}</span>
            <button class="qd-page-btn" :disabled="curPage(data.broke, 'broke') >= pageCount(data.broke) - 1"
                    @click="turn(data.broke, 'broke', 1)">下一页 ›</button>
          </div>
          <div v-else class="mt-1 text-[11px] text-slate-400">{{ rangeText(data.broke, 'broke') }}</div>
        </div>
      </div>
      <div class="mt-2 text-xs text-slate-400" v-if="data.note">{{ data.note }}</div>
    </template>
  </div>
</template>
