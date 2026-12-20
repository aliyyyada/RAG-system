import { api, downloadFile } from './client'

// Проверка закупочного пакета по ЕПоЗ (backend/epoz/checks/api.py, право skill.epoz_check.use).

export type CheckStatus = 'ok' | 'fail' | 'warn' | 'manual' | 'clarify' | 'insufficient' | 'not_required'

export type ProcurementType = 'sole_supplier' | 'competitive'

export interface CheckConfig {
  ready: boolean
  reason: string | null
  roles: { key: string; label: string }[]
  criteria: { code: string; block: number; block_title: string; title: string }[]
  customer_group: 'I' | 'II' | null
  limits: { max_files: number; max_file_mb: number }
}

export interface CheckQuote {
  file: string
  file_id?: number
  page: number | null
  section?: string | null
  point?: string | null
  text: string
}

export interface CheckItem {
  label: string
  status: CheckStatus
  note?: string
  quote?: CheckQuote
}

export interface CheckResult {
  code: string
  block: number
  block_title: string
  title: string
  description: string
  status: CheckStatus | null
  summary: string
  items: CheckItem[]
  quotes: CheckQuote[]
  epoz: { part: string; part_title: string; label: string; text: string }[]
  values: Record<string, unknown> & { available_files?: { file: string; file_id: number; parse_status: string }[] }
  model: string | null
  ms: number | null
}

export interface CheckFile {
  warnings?: string[]
  removable?: boolean
  origin?: string
  format?: string
  classification?: { reason: string; evidence: string[] }
  id: number
  name: string
  role: string
  role_label: string
  role_detected: string | null
  role_detected_label: string | null
  is_winner: boolean
  parse_status: 'queued' | 'done' | 'error'
  parse_error: string | null
  pages: number | null
  ocr_pages: number
  data: Record<string, unknown>
}

export interface CheckRun {
  package_id?: number
  incomplete?: boolean
  id: number
  status: 'queued' | 'preparing' | 'running' | 'done' | 'error' | 'cancelled'
  created_at: string
  finished_at: string | null
  error: string | null
  progress: { stage?: string; done?: number; total?: number; criteria_total?: number; current?: string | null }
  params: {
    draft?: Draft
    customer_group?: 'I' | 'II' | null
    procurement_type?: ProcurementType | null
    procurement_basis?: string | null
    winner_name?: string | null
  }
  epoz: { edition_id: number | null; title: string | null }
  files: CheckFile[]
  results: CheckResult[]
  counts: Record<CheckStatus | 'pending', number>
}

export const integrated = () => window.location.pathname === '/epoz/integration/open'
const runs = () => integrated() ? '/checks/integration/runs' : '/checks'

export const checkApi = {
  exchange: (ticket: string) => api<{ run_id: number }>('/checks/integration/exchange', { method: 'POST', body: { ticket } }),
  external: (id: number) => api<CheckRun>(`/checks/integration/runs/${id}`),
  config: () => api<CheckConfig>('/checks/config'),
  guessRoles: (names: string[]) => {
    const form = new FormData()
    form.append('names', JSON.stringify(names))
    return api<Record<string, string>>('/checks/guess-roles', { form })
  },
  prepare: (id: number, form: FormData) => api<{version:number}>(`${runs()}/${id}/prepare`, { form }),
  start: (form: FormData) => api<CheckRun>('/checks', { form, requestId: Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-') }),
  current: () => api<{ run: CheckRun | null }>('/checks/current'),
  preview: (runId: number, fileId: number) => api<{ text: string }>(`${runs()}/${runId}/files/${fileId}/text`),
  pdfPage: (runId: number, fileId: number, page: number, quote: string) =>
    api<{ image: string; highlighted: boolean }>(`${runs()}/${runId}/files/${fileId}/page/${page}`, {
      method: 'POST', body: { quote },
    }),
  exportReport: (runId: number) => downloadFile(`${runs()}/${runId}/report.xlsx`, `epoz-${runId}.xlsx`),
  download: (runId: number, fileId: number, filename: string) =>
    downloadFile(`${runs()}/${runId}/files/${fileId}`, filename),
  clear: (id: number) => api<void>(`/checks/${id}`, { method: 'DELETE' }),
}

export interface Segment {
  id: string
  file: number
  start: number
  end: number
  page: number
  last: number
  role: string
  auto: string | null
  confirmed: string | null
  evidence: string
  inn: string
  inns: string[]
  date: string
  number: string
  ocr: boolean
  reviewed: boolean
  amounts: {kind: string; value: string; vat: string; quote: string}[]
}
export interface Position {
  id: string
  doc: string
  values: Record<string,string>
  original: Record<string,string>
  source: CheckQuote
  table: number
  row: number
  ocr: boolean
}
export interface Draft {
  version: number
  basis: string
  grounds: string[]
  sole: boolean
  roles: Record<string,string>
  selected: string
  suppliers: Record<string,string>
  errors: string[]
  offers: number
  vendors: number
  docs: Segment[]
  matrix: {
    base: string[]
    labels: Record<string,string>
    items: Record<string,Position>
    links: Record<string,string>
    fixes: Record<string,Record<string,string>>
    sets: string[][]
    comparisons: {group?:string[]; suggestion?:{id:string;left:string;right:string}; base:string|null; item:string|null; doc:string; manual:boolean; issue:string; diff:Record<string,string[]>}[]
  }
}
