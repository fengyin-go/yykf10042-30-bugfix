/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean | unknown
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
  /** 巡检协同模块：在通用工作台内启用凭据/轮次/预约/引用办理面板。 */
  workflow?: 'inspection' | 'fault'
  /** 字段录入提示（如异常项数可留空）。 */
  fieldHints?: Record<string, string>
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  data?: Record<string, unknown> | null
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}

export type WorkflowSnapshot = {
  investigations: Record<string, unknown>[]
  fault_candidates: Record<string, unknown>[]
  credentials: Record<string, unknown>[]
  reservations: Record<string, unknown>[]
  references: Record<string, unknown>[]
  inspection_todos: Record<string, unknown>[]
  fault_todos: Record<string, unknown>[]
  reconciliation: {
    credential_count: number
    active_reservation_count: number
    waiting_reservation_count: number
    released_reservation_count: number
    reference_count: number
    valid_completed_reference_count: number
    inspection_todo_count: number
    fault_todo_count: number
    double_booked_slots: string[]
    mismatches: string[]
    reconciled: boolean
  }
}
