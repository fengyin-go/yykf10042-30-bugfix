<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
        <RouterLink v-if="meta.workflow" class="btn" to="/investigations">调查清单</RouterLink>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th v-if="meta.workflow" class="wf-col">流程协同</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">
            <template v-if="column === '异常项数'">
              <span :data-testid="`count-value-${row.id}`">{{ row[column] ?? '—' }}</span>
              <div
                v-if="row['可改原因'] || row['count_error']"
                class="field-reason"
                :data-testid="`count-reason-${row.id}`"
              >
                可改原因：{{ String(row['可改原因'] || row['count_error']) }}
              </div>
            </template>
            <template v-else>{{ row[column] ?? '—' }}</template>
          </td>
          <td v-if="meta.workflow" class="wf-cell" :data-testid="`wf-summary-${row.id}`">{{ wfSummary(row) }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="onMetaAction(action, row)"
            >
              {{ action }}
            </button>
            <template v-if="meta.workflow === 'inspection'">
              <button class="link wf-link" type="button" :data-testid="`wf-rounds-${row.id}`" @click="openRounds(row)">
                轮次凭据
              </button>
            </template>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + (meta.workflow ? 3 : 2)" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}<em v-if="meta.fieldHints?.[field]" class="hint-tag">选填说明</em></span>
          <input
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="meta.fields.slice(0, 3).includes(field)"
            :placeholder="meta.fieldHints?.[field] ?? ''"
          />
          <small v-if="meta.fieldHints?.[field]" class="field-hint">{{ meta.fieldHints[field] }}</small>
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <!-- 巡检协同办理弹窗：更正 / 预约 / 引用 / 改绑 / 交回 -->
    <div v-if="wfDialog" class="modal-backdrop" data-testid="wf-modal" @click.self="closeWf">
      <div class="modal wf-modal">
        <h3>{{ wfDialog.title }}</h3>

        <form v-if="wfDialog.fields.length" @submit.prevent="submitWf">
          <label v-for="field in wfDialog.fields" :key="field.key" class="create-field">
            <span>{{ field.label }}</span>
            <input v-model="field.value" :data-testid="`wf-field-${field.key}`" :placeholder="field.placeholder ?? ''" />
          </label>
          <p v-if="wfDialog.message" class="wf-message" :class="wfDialog.ok ? 'ok-text' : 'error-text'" data-testid="wf-message">
            {{ wfDialog.message }}
          </p>
          <div class="page-actions">
            <button class="btn" type="button" @click="closeWf">关闭</button>
            <button class="btn primary" data-testid="wf-submit" type="submit" :disabled="wfDialog.loading">
              {{ wfDialog.loading ? '提交中…' : '提交办理' }}
            </button>
          </div>
        </form>

        <div v-else-if="wfDialog.detail" class="wf-detail" data-testid="wf-detail">
          <template v-if="wfDialog.detailKind === 'rounds'">
            <h4>确认轮次与凭据（历史轮次按原轮次保留）</h4>
            <table class="data-table wf-inner-table">
              <thead><tr><th>轮次</th><th>凭据编号</th><th>异常数</th><th>异常项</th><th>状态</th><th>时间</th></tr></thead>
              <tbody>
                <tr v-for="r in (wfDialog.detail.rounds as Record<string, unknown>[])" :key="String(r['round'])">
                  <td>R{{ String(r['round']) }}</td>
                  <td class="mono">{{ String(r['credential_id']) }}</td>
                  <td>{{ String(r['count']) }}</td>
                  <td>{{ itemsText(r['items']) }}</td>
                  <td>{{ String(r['status']) }}{{ r['legacy'] ? '（历史迁移）' : '' }}</td>
                  <td>{{ String(r['confirmed_at'] ?? '') }}</td>
                </tr>
              </tbody>
            </table>
            <h4>报告待办</h4>
            <ul class="wf-todo-list">
              <li v-for="t in (wfDialog.detail.todos as Record<string, unknown>[])" :key="String(t['todo_id'])">
                {{ String(t['title']) }} <span class="badge" :class="todoBadgeClass(String(t['status']))">{{ String(t['status']) }}</span>
              </li>
              <li v-if="!(wfDialog.detail.todos as unknown[]).length" class="empty-state">暂无待办</li>
            </ul>
          </template>

          <template v-else-if="wfDialog.detailKind === 'assessment'">
            <p class="wf-assess-line">
              当前是否可先安排：
              <strong :class="wfDialog.detail.can_schedule_now ? 'ok-text' : 'error-text'">
                {{ wfDialog.detail.can_schedule_now ? '可以先安排' : '暂不可安排' }}
              </strong>
            </p>
            <h4>报告轮次与衔接建议</h4>
            <table class="data-table wf-inner-table">
              <thead><tr><th>报告</th><th>当前轮次/凭据</th><th>当轮异常项</th><th>已撤陈旧项</th><th>建议</th></tr></thead>
              <tbody>
                <tr v-for="a in (wfDialog.detail.report_assessments as Record<string, any>[])" :key="String(a['report_id'])">
                  <td>{{ String(a['report_no']) }}</td>
                  <td class="mono">R{{ String(a['current_round'] ?? '—') }}<br />{{ String(a['current_credential_id'] ?? '—') }}</td>
                  <td>{{ itemsText(a['current_items']) }}</td>
                  <td class="error-text">{{ itemsText(a['stale_items']) || '无' }}</td>
                  <td>{{ recommendationText(String(a['recommendation'])) }}</td>
                </tr>
                <tr v-if="!(wfDialog.detail.report_assessments as unknown[]).length">
                  <td colspan="5" class="empty-state">该故障尚未绑定巡检报告或预约。</td>
                </tr>
              </tbody>
            </table>
            <h4>预约与引用</h4>
            <pre class="wf-json">{{ JSON.stringify({ reservations: wfDialog.detail.reservations, references: wfDialog.detail.references, todos: wfDialog.detail.todos }, null, 2) }}</pre>
          </template>

          <div class="page-actions">
            <button class="btn primary" type="button" @click="closeWf">关闭</button>
          </div>
        </div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text" data-testid="page-error">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'

import {
  createEntry,
  downloadEntries,
  getFaultInvestigation,
  getInspectionRounds,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

type WfField = { key: string; label: string; value: string; placeholder?: string }
type WfDialogState = {
  title: string
  row: EntryRow | null
  action: string
  fields: WfField[]
  message: string
  ok: boolean | null
  loading: boolean
  detail: Record<string, any> | null
  detailKind: 'rounds' | 'assessment' | null
}
const wfDialog = ref<WfDialogState | null>(null)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    await reload()
    if (!result.ok) throw new Error(result.message)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

/** 行内动作分发：带参数的协同动作打开办理弹窗，其余动作直接提交。 */
function onMetaAction(action: string, row: EntryRow) {
  if (meta.key === 'inspection' && action === '更正报告') {
    openCorrect(row)
    return
  }
  if (meta.key === 'fault') {
    if (action === '预约调查时段') return openReserve(row)
    if (action === '提交故障引用') return openReference(row)
    if (action === '衔接灯光调查') return openRebind(row)
    if (action === '交回时段') return openRelease(row)
    if (action === '调查状态') return openStatus(row)
  }
  void runAction(action, row)
}

function wfSummary(row: EntryRow): string {
  if (meta.workflow === 'inspection') {
    if (row['current_round']) return `第${String(row['current_round'])}轮 · ${String(row['credential_id'] ?? '')}`
    if (row['可改原因'] || row['count_error']) return '数量无法识别，待更正'
    return '尚未确认轮次'
  }
  if (row['引用编号']) return `已引用 ${String(row['引用编号'])}（R${String(row['引用轮次'] ?? '?')}）`
  if (row['预约编号']) return `${String(row['预约状态'] ?? '已预约')} · ${String(row['预约编号'])}`
  return '未预约调查时段'
}

function itemsText(items: unknown): string {
  if (!Array.isArray(items)) return '—'
  return items
    .map((it) => {
      if (it && typeof it === 'object') return String((it as Record<string, unknown>)['name'] ?? (it as Record<string, unknown>)['code'] ?? '')
      return String(it)
    })
    .filter(Boolean)
    .join('、') || '—'
}

function recommendationText(code: string): string {
  const map: Record<string, string> = {
    attach_light: '可衔接当轮灯光调查（保留时段、改绑项目）',
    attach: '已衔接当轮异常',
    attached: '已绑定当轮异常',
    release: '建议交回时段重新分配',
    wait: '等待时段释放',
    reserve: '可先预约时段',
  }
  return map[code] ?? code
}

function todoBadgeClass(status: string): string {
  if (status === '待核对' || status === '待出工') return 'warn-badge'
  return 'ok-badge'
}

function closeWf() {
  wfDialog.value = null
}

function openCorrect(row: EntryRow) {
  wfDialog.value = {
    title: `更正巡检报告 #${row.id}（${String(row['登记编号'] ?? '')}）`,
    row,
    action: '更正报告',
    fields: [
      { key: '异常项数', label: '异常项数（留空按 0；须为非负整数）', value: String(row['异常项数'] ?? '') },
      { key: '异常明细', label: '异常明细（顿号分隔；撤掉的项从这里移除）', value: String(row['异常明细'] ?? '') },
      { key: 'removed_items', label: '明确撤掉的异常（可选，如：漏油）', value: '' },
      { key: '更正原因', label: '更正原因', value: '' },
    ],
    message: '', ok: null, loading: false, detail: null, detailKind: null,
  }
}

async function openRounds(row: EntryRow) {
  wfDialog.value = {
    title: `报告轮次与凭据 #${row.id}`,
    row, action: '', fields: [], message: '', ok: null, loading: true,
    detail: null, detailKind: 'rounds',
  }
  try {
    const detail = await getInspectionRounds(Number(row.id))
    if (wfDialog.value?.row?.id === row.id) {
      wfDialog.value.detail = detail as unknown as Record<string, any>
      wfDialog.value.loading = false
    }
  } catch (error) {
    wfDialog.value = null
    errorMessage.value = error instanceof Error ? error.message : '轮次读取失败'
  }
}

function openReserve(row: EntryRow) {
  wfDialog.value = {
    title: `预约调查时段 · 故障 ${String(row['登记编号'] ?? row.id)}`,
    row, action: '预约调查时段',
    fields: [
      { key: '调查时段', label: '调查时段（同一时段唯一有效预约）', value: String(row['调查时段'] ?? ''), placeholder: '2026-12-03 09:00-11:00' },
      { key: '关联报告', label: '关联巡检报告登记编号', value: String(row['关联报告'] ?? ''), placeholder: 'S11-MAIN' },
      { key: '调查项', label: '调查项（留空=只绑报告的报告级预约）', value: String(row['调查项'] ?? '') },
    ],
    message: '', ok: null, loading: false, detail: null, detailKind: null,
  }
}

function openReference(row: EntryRow) {
  wfDialog.value = {
    title: `提交故障引用 · 故障 ${String(row['登记编号'] ?? row.id)}`,
    row, action: '提交故障引用',
    fields: [
      { key: 'credential_id', label: '巡检异常确认凭据编号（当轮）', value: String(row['引用凭据'] ?? row['credential_id'] ?? '') },
      { key: '调查项', label: '实际引用的当轮异常项', value: String(row['调查项'] ?? '灯光异常') },
      { key: '调查时段', label: '调查时段', value: String(row['调查时段'] ?? '') },
      { key: 'idempotency_key', label: '幂等键（可选；重复提交同一引用只留一次）', value: '' },
    ],
    message: '', ok: null, loading: false, detail: null, detailKind: null,
  }
}

function openRebind(row: EntryRow) {
  wfDialog.value = {
    title: `原预约衔接当轮调查项 · 故障 ${String(row['登记编号'] ?? row.id)}`,
    row, action: '衔接灯光调查',
    fields: [
      { key: 'item_code', label: '衔接的当轮异常项编码或名称', value: 'LIGHT', placeholder: 'LIGHT 或 灯光异常' },
      { key: 'reason', label: '衔接说明', value: '更正后撤掉漏油，仅保留灯光异常' },
    ],
    message: '', ok: null, loading: false, detail: null, detailKind: null,
  }
}

function openRelease(row: EntryRow) {
  wfDialog.value = {
    title: `交回调查时段 · 故障 ${String(row['登记编号'] ?? row.id)}`,
    row, action: '交回时段',
    fields: [
      { key: '调查时段', label: '要交回的调查时段', value: String(row['调查时段'] ?? '') },
      { key: 'reason', label: '交回原因', value: '更正后原预约项已撤，交回时段重新分配' },
    ],
    message: '', ok: null, loading: false, detail: null, detailKind: null,
  }
}

async function openStatus(row: EntryRow) {
  wfDialog.value = {
    title: `故障调查协同状态 · ${String(row['登记编号'] ?? row.id)}`,
    row, action: '', fields: [], message: '', ok: null, loading: true,
    detail: null, detailKind: 'assessment',
  }
  try {
    const detail = await getFaultInvestigation(Number(row.id))
    if (wfDialog.value?.row?.id === row.id) {
      wfDialog.value.detail = detail
      wfDialog.value.loading = false
    }
  } catch (error) {
    wfDialog.value = null
    errorMessage.value = error instanceof Error ? error.message : '调查状态读取失败'
  }
}

async function submitWf() {
  const dialog = wfDialog.value
  if (!dialog || !dialog.row) return
  dialog.loading = true
  dialog.message = ''
  try {
    const values: Record<string, unknown> = {}
    for (const field of dialog.fields) {
      if (field.value.trim() !== '') values[field.key] = field.value.trim()
    }
    const result = await applyAction(meta.key, Number(dialog.row.id), dialog.action, values)
    dialog.ok = result.ok
    dialog.message = result.message
    await reload()
  } catch (error) {
    dialog.ok = false
    dialog.message = error instanceof Error ? error.message : '办理失败'
  } finally {
    dialog.loading = false
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.field-reason {
  margin-top: 4px;
  padding: 3px 6px;
  border-radius: 4px;
  background: #fef3c7;
  color: #92400e;
  font-size: 12px;
  line-height: 1.4;
  max-width: 220px;
}
.field-hint { display: block; margin-top: 4px; color: var(--muted); font-size: 12px; line-height: 1.4; }
.hint-tag { font-style: normal; margin-left: 6px; color: var(--brand); font-size: 11px; }
.wf-col { min-width: 180px; }
.wf-cell { font-size: 12px; color: #334155; max-width: 220px; }
.wf-link { margin-left: 8px; white-space: nowrap; }
.wf-modal { width: min(720px, 100%); }
.wf-message { font-size: 13px; line-height: 1.6; white-space: pre-wrap; margin: 8px 0; padding: 8px 10px; border-radius: 6px; background: #f8fafc; border: 1px solid var(--border); }
.ok-text { color: #15803d; }
.wf-detail h4 { margin: 14px 0 6px; font-size: 13px; }
.wf-inner-table { font-size: 12px; }
.mono { font-family: monospace; font-size: 11px; word-break: break-all; }
.wf-json { background: #1e293b; color: #e2e8f0; border-radius: 6px; padding: 10px; font-size: 11px; max-height: 260px; overflow: auto; }
.wf-todo-list { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; }
.warn-badge { background: #fef3c7; color: #92400e; }
.ok-badge { background: #dcfce7; color: #166534; }
</style>
