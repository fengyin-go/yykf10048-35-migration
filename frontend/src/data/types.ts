/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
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
  /** 是否展示逐周期用量面板（配额模块）。 */
  usage?: boolean
}

export type QuotaUsagePeriod = {
  '台账编号': number
  '周期': string
  '周期原始值': string | null
  '原始剩余额度': string | null
  '当前可用': number | null
  '已用额度': number | null
  '已核对': boolean
  '核对说明': string | null
}

export type QuotaUsage = {
  '配额记录编号': number | null
  periods: QuotaUsagePeriod[]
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
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
