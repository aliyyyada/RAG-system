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
  id: number
  status: 'queued' | 'running' | 'done' | 'error' | 'cancelled'
  created_at: string
  finished_at: string | null
  error: string | null
  progress: { stage?: string; done?: number; total?: number; criteria_total?: number; current?: string | null }
  params: {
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

export const checkApi = {
  config: () => api<CheckConfig>('/checks/config'),
  guessRoles: (names: string[]) => {
    const form = new FormData()
    form.append('names', JSON.stringify(names))
    return api<Record<string, string>>('/checks/guess-roles', { form })
  },
  start: (form: FormData) => api<CheckRun>('/checks', { form }),
  current: () => api<{ run: CheckRun | null }>('/checks/current'),
  preview: (runId: number, fileId: number) => api<{ text: string }>(`/checks/${runId}/files/${fileId}/text`),
  pdfPage: (runId: number, fileId: number, page: number, quote: string) =>
    api<{ image: string; highlighted: boolean }>(`/checks/${runId}/files/${fileId}/page/${page}`, {
      method: 'POST', body: { quote },
    }),
  exportReport: (runId: number) => downloadFile(`/checks/${runId}/report.xlsx`, `epoz-${runId}.xlsx`),
  download: (runId: number, fileId: number, filename: string) =>
    downloadFile(`/checks/${runId}/files/${fileId}`, filename),
  clear: (id: number) => api<void>(`/checks/${id}`, { method: 'DELETE' }),
}
