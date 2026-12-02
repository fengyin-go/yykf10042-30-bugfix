<template>
  <section class="page" data-testid="investigations-page">
    <header class="page-head">
      <div>
        <h2>调查清单</h2>
        <p class="page-desc">
          巡检异常确认凭据、调查时段预约、故障引用与两处待办的同源对账；
          同一时段只可一张有效预约，重复引用只留一次。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="investigations-refresh" type="button" @click="reload">
          刷新清单
        </button>
      </div>
    </header>

    <p v-if="errorMessage" class="error-text" role="alert">{{ errorMessage }}</p>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">确认凭据</span>
        <strong class="stat-value">{{ recon.credential_count ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">有效预约</span>
        <strong class="stat-value">{{ recon.active_reservation_count ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">等待时段</span>
        <strong class="stat-value">{{ recon.waiting_reservation_count ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">有效办结引用</span>
        <strong class="stat-value">{{ recon.valid_completed_reference_count ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">报告待办 / 故障待办</span>
        <strong class="stat-value">{{ recon.inspection_todo_count ?? 0 }} / {{ recon.fault_todo_count ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">对账结果</span>
        <strong class="stat-value" :class="recon.reconciled ? 'ok-text' : 'error-text'">
          {{ recon.reconciled ? '一致' : '有差异' }}
        </strong>
      </article>
    </div>

    <div v-if="mismatches.length" class="modal" style="width:100%;margin-bottom:12px;border-color:#f0b8b8">
      <h3 style="margin-top:0">对账差异</h3>
      <ul>
        <li v-for="(item, idx) in mismatches" :key="idx" class="error-text">{{ item }}</li>
      </ul>
    </div>

    <div class="table-scroll">
      <table class="data-table" data-testid="investigations-table">
        <thead>
          <tr>
            <th>调查编号</th>
            <th>调查时段</th>
            <th>故障编号</th>
            <th>故障现象</th>
            <th>报告编号</th>
            <th>报告轮次</th>
            <th>凭据编号</th>
            <th>调查项目</th>
            <th>预约编号 / 状态</th>
            <th>引用编号 / 状态</th>
            <th>对账</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="String(row['调查编号'])" :data-testid="`investigation-row-${row['调查编号']}`">
            <td>{{ row['调查编号'] ?? '—' }}</td>
            <td>{{ row['调查时段'] ?? '—' }}</td>
            <td>{{ row['故障编号'] ?? '—' }}</td>
            <td>{{ row['故障现象'] ?? '—' }}</td>
            <td>{{ row['报告编号'] ?? '—' }}</td>
            <td>{{ row['报告轮次'] ?? '—' }}</td>
            <td class="credential-cell">{{ row['凭据编号'] ?? '—' }}</td>
            <td>{{ row['调查项目'] ?? '—' }}</td>
            <td>
              <div>{{ row['预约编号'] ?? '—' }}</div>
              <span class="badge" :class="badgeClass(String(row['预约状态'] ?? ''))">{{ row['预约状态'] || '—' }}</span>
            </td>
            <td>
              <div>{{ row['引用编号'] ?? '—' }}</div>
              <span v-if="row['引用状态']" class="badge ok-badge">{{ row['引用状态'] }}</span>
            </td>
            <td>
              <span class="badge" :class="row['对账状态'] === '一致' ? 'ok-badge' : 'warn-badge'">
                {{ row['对账状态'] ?? '—' }}
              </span>
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td colspan="11" class="empty-state">暂无调查协同记录：先确认带异常的巡检报告，再在故障上报中预约时段并提交引用。</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="todo-columns">
      <section class="todo-panel">
        <h3>报告待办（巡检报告侧）</h3>
        <ul class="todo-list">
          <li v-for="todo in inspectionTodos" :key="String(todo['todo_id'])" :data-testid="`report-todo-${todo['todo_id']}`">
            <div class="todo-title">{{ todo['title'] }}</div>
            <div class="todo-meta">
              <span>{{ todo['todo_id'] }}</span>
              <span>引用 {{ todo['reference_id'] }}</span>
              <span class="badge ok-badge">{{ todo['status'] }}</span>
            </div>
          </li>
          <li v-if="!inspectionTodos.length" class="empty-state">暂无报告待办</li>
        </ul>
      </section>
      <section class="todo-panel">
        <h3>故障待办（故障上报侧）</h3>
        <ul class="todo-list">
          <li v-for="todo in faultTodos" :key="String(todo['todo_id'])" :data-testid="`fault-todo-${todo['todo_id']}`">
            <div class="todo-title">{{ todo['title'] }}</div>
            <div class="todo-meta">
              <span>{{ todo['todo_id'] }}</span>
              <span>引用 {{ todo['reference_id'] }}</span>
              <span class="badge ok-badge">{{ todo['status'] }}</span>
            </div>
          </li>
          <li v-if="!faultTodos.length" class="empty-state">暂无故障待办</li>
        </ul>
      </section>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'

import { getWorkflowSnapshot } from '@/api/backend-service'
import type { WorkflowSnapshot } from '@/data/types'

const rows = ref<Record<string, unknown>[]>([])
const inspectionTodos = ref<Record<string, unknown>[]>([])
const faultTodos = ref<Record<string, unknown>[]>([])
const mismatches = ref<string[]>([])
const errorMessage = ref('')
const recon = ref<WorkflowSnapshot['reconciliation']>({
  credential_count: 0,
  active_reservation_count: 0,
  waiting_reservation_count: 0,
  released_reservation_count: 0,
  reference_count: 0,
  valid_completed_reference_count: 0,
  inspection_todo_count: 0,
  fault_todo_count: 0,
  double_booked_slots: [],
  mismatches: [],
  reconciled: true,
})

function badgeClass(status: string): string {
  if (status === '有效' || status === '已引用') return 'ok-badge'
  if (status === '等待中') return 'warn-badge'
  if (status === '已交回') return 'muted-badge'
  return ''
}

async function reload() {
  errorMessage.value = ''
  try {
    const snap = await getWorkflowSnapshot()
    rows.value = snap.investigations as Record<string, unknown>[]
    inspectionTodos.value = snap.inspection_todos as Record<string, unknown>[]
    faultTodos.value = snap.fault_todos as Record<string, unknown>[]
    mismatches.value = snap.reconciliation.mismatches ?? []
    recon.value = snap.reconciliation
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '调查清单读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.ok-text { color: #15803d; }
.credential-cell { font-family: monospace; font-size: 12px; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; margin-top: 2px; }
.ok-badge { background: #dcfce7; color: #166534; }
.warn-badge { background: #fef3c7; color: #92400e; }
.muted-badge { background: #e5e7eb; color: #4b5563; }
.todo-columns { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 16px; }
.todo-panel { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; }
.todo-panel h3 { margin: 0 0 8px; font-size: 14px; }
.todo-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.todo-list li { border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; background: #fbfdff; }
.todo-title { font-size: 13px; line-height: 1.5; }
.todo-meta { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 4px; font-size: 12px; color: var(--muted); font-family: monospace; }
@media (max-width: 900px) { .todo-columns { grid-template-columns: 1fr; } }
</style>
