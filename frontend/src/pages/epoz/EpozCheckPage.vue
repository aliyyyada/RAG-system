<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import AppIcon from '@/components/AppIcon.vue'
import StateBlock from '@/components/StateBlock.vue'
import PreparationPanel from './PreparationPanel.vue'
import CheckEvidence from './CheckEvidence.vue'
import AppDialog from '@/components/ui/AppDialog.vue'
import FormError from '@/components/ui/FormError.vue'
import { ApiError } from '@/api/client'
import { useRouter } from 'vue-router'
import { integrated, checkApi, type CheckConfig, type CheckResult, type CheckRun, type CheckStatus, type ProcurementType } from '@/api/epozCheck'
import { formatDateTime } from '@/utils/format'

interface Row {
  key: number
  file: File
}
const external = integrated()
const router = useRouter()
let runId = 0
const stages: Record<string, string> = {
  documents_loading: 'Получение документов из АРМ',
  documents_loaded: 'Документы получены',
  extracting: 'Извлечение текста и OCR',
  classifying: 'Определение ролей документов',
}
let seq = 1
const cfg = ref<CheckConfig | null>(null)
const rows = ref<Row[]>([])
const procurementLabels: Record<ProcurementType, string> = {
  sole_supplier: 'Единственный поставщик',
  competitive: 'Конкурентная закупка',
}
const run = ref<CheckRun | null>(null)
const error = ref<string | null>(null)
const busy = ref(false)
const dragging = ref(false)
const showResults = ref(false)
const filterStatus = ref('')
const openCode = ref<string | null>(null)
const evidenceFileId = ref<number | null>(null)
let timer: number | undefined

const STATUS = {
  ok: { cls: 'b-ok', text: 'Соответствует', icon: '✓' },
  fail: { cls: 'b-danger', text: 'Не соответствует', icon: '✕' },
  insufficient: { cls: 'b-info', text: 'Недостаточно данных', icon: '?' },
  not_required: { cls: 'b-neutral', text: 'Не требуется', icon: '–' },
  none: { cls: 'b-neutral', text: 'Ожидает', icon: '…' },
} as const
function visibleStatus(s: CheckStatus | null) {
  if (s === 'warn' || s === 'clarify' || s === 'manual') return 'insufficient'
  return s ?? 'none'
}
const st = (s: CheckStatus | null) => STATUS[visibleStatus(s)]

const active = computed(() => run.value?.status === 'queued' || run.value?.status === 'running')
const percent = computed(() => {
  const r = run.value
  if (!r) return 0
  if (r.status === 'done') return 100
  const files = r.files.length
  const crit = r.progress.criteria_total ?? r.results.length
  const done = r.progress.stage === 'criteria' ? files + (r.progress.done ?? 0) : (r.progress.done ?? 0)
  return Math.min(99, Math.round((done / Math.max(1, files + crit)) * 100))
})
const stageText = computed(() => {
  const r = run.value
  if (!r) return ''
  if (r.status === 'preparing') return 'Предпроверка завершена'
  if (r.status === 'queued') return 'В очереди на проверку…'
  if (r.status === 'error') return 'Проверка не удалась'
  if (r.status === 'done') return 'Проверка завершена'
  if (r.progress.stage && stages[r.progress.stage]) {
    const count = ['extracting', 'classifying'].includes(r.progress.stage) ? ` · ${r.progress.done ?? 0} из ${r.files.length}` : ''
    return stages[r.progress.stage] + count
  }
  return r.progress.stage === 'criteria' || r.progress.stage === 'processing'
    ? `Проверяю критерии: ${r.progress.done ?? 0} из ${r.progress.criteria_total ?? r.results.length}${r.progress.current ? ' · ' + r.progress.current : ''}`
    : `Читаю файлы: ${r.progress.done ?? 0} из ${r.files.length} (сканы распознаются дольше)`
})

async function loadRun(announce = false) {
  const prev = run.value?.status
  try {
    run.value = external ? await checkApi.external(runId) : (await checkApi.current()).run
    if (external) error.value = ''
    if (((announce && prev) || external) && prev !== 'done' && run.value?.status === 'done') showResults.value = true
  } catch (e) {
    if (external && e instanceof ApiError && [401, 403, 404].includes(e.status)) {
      run.value = null
      showResults.value = false
    }
    error.value = e instanceof ApiError ? e.message : 'Не удалось получить ход проверки'
  }
}
function schedule() {
  window.clearTimeout(timer)
  timer = window.setTimeout(async () => {
    await loadRun(true)
    if (active.value) schedule()
  }, 2500)
}

onMounted(async () => {
  try {
    if (external) {
      const ticket = new URLSearchParams(location.hash.slice(1)).get('ticket')
      if (ticket) {
        await router.replace({ name: 'epoz-integration' })
        runId = (await checkApi.exchange(ticket)).run_id
        await router.replace({ name: 'epoz-integration', query: { run: runId } })
      } else {
        runId = Number(new URLSearchParams(location.search).get('run'))
        if (!Number.isSafeInteger(runId) || runId <= 0) {
          error.value = 'Откройте ссылку из АРМ «Договор»'
          return
        }
      }
    } else cfg.value = await checkApi.config()
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : 'Не удалось загрузить настройки проверки'
    if (external) return
  }
  await loadRun()
  if (active.value) schedule()
})
onUnmounted(() => window.clearTimeout(timer))

async function add(files: File[]) {
  if (!files.length || !cfg.value) return
  const room = cfg.value.limits.max_files - rows.value.length
  if (files.length > room) error.value = `В пакете не больше ${cfg.value.limits.max_files} файлов`
  const take = files.slice(0, Math.max(0, room))
  for (const f of take) rows.value.push({ key: seq++, file: f })
  rows.value.sort((a, b) => a.file.name.localeCompare(b.file.name, 'ru', { numeric: true }))
}
const onPick = (e: Event) => {
  const input = e.target as HTMLInputElement
  void add(Array.from(input.files ?? []))
  input.value = ''
}
const onDrop = (e: DragEvent) => {
  dragging.value = false
  void add(Array.from(e.dataTransfer?.files ?? []))
}
function remove(key: number) {
  rows.value = rows.value.filter((r) => r.key !== key)
}
async function refreshDraft() {
  await loadRun()
  if (active.value) schedule()
}
async function start() {
  if (!rows.value.length) return
  if (run.value && !window.confirm('Прежняя проверка и её данные будут удалены. Продолжить?')) return
  busy.value = true
  error.value = null
  try {
    const form = new FormData()
    rows.value.forEach((r) => {
      form.append('files', r.file)
    })
    run.value = await checkApi.start(form)
    openCode.value = null
    evidenceFileId.value = null
    filterStatus.value = ''
    rows.value = []
    showResults.value = false
    schedule()
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : 'Не удалось запустить проверку'
  } finally {
    busy.value = false
  }
}
async function clear() {
  if (!run.value || !window.confirm('Удалить результаты и загруженные файлы?')) return
  busy.value = true
  try {
    await checkApi.clear(run.value.id)
    run.value = null
    showResults.value = false
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : 'Не удалось очистить данные'
  } finally {
    busy.value = false
  }
}

const blocks = computed(() => {
  const out: { block: number; title: string; items: CheckResult[] }[] = []
  for (const r of run.value?.results ?? []) {
    if (filterStatus.value && visibleStatus(r.status) !== filterStatus.value) continue
    let b = out.find((x) => x.block === r.block)
    if (!b) out.push((b = { block: r.block, title: r.block_title, items: [] }))
    b.items.push(r)
  }
  return out
})
function filterBy(status: string) {
  filterStatus.value = filterStatus.value === status ? '' : status
  openCode.value = null
  evidenceFileId.value = null
}
const reportCounts = computed(() => Object.keys(STATUS).map(key => {
  const status = key as keyof typeof STATUS
  return { status, count: run.value?.results.filter(r => visibleStatus(r.status) === status).length ?? 0 }
}).filter(entry => entry.status !== 'none' || entry.count))
const requirementText = (result: CheckResult) =>
  result.description.replace(/^Инструкция «Проверка\(1\)\.docx», п\. [\d.]+\. /u, '')
const resultSummary = (result: CheckResult) => {
  const status = visibleStatus(result.status)
  if (result.values.coverage || (status !== 'fail' && status !== 'insufficient')) return result.summary
  const issues = result.items.filter(item => visibleStatus(item.status) === status)
  if (!issues.length) return result.summary
  const reasons = [...new Set(issues.map(item => item.note || item.label))]
  const summary = (issues.length > 2 ? `Замечаний — ${issues.length}. ` : '') + reasons.slice(0, 2).join(' ')
  return summary.length > 300 ? summary.slice(0, 297).trimEnd() + '…' : summary
}
function detailGroups(result: CheckResult) {
  const groups = new Map<string, CheckResult['items']>()
  for (const [index, item] of result.items.entries()) {
    const status = visibleStatus(item.status)
    const row = item.label.includes(' · строка ') || item.label.startsWith('Цены КП · ')
    const reason = item.note?.includes('→') ? 'Расхождения по полям' : item.note
    const key = row ? status + ':' + (status === 'ok' ? '' : reason || item.label) : String(index)
    const list = groups.get(key) ?? []
    list.push(item)
    groups.set(key, list)
  }
  return [...groups.values()].map(items => ({ items, first: items[0]!, same: items.every(i => i.note === items[0]?.note) }))
}
const winnerLabel = computed(() => {
  const current = run.value
  const file = current?.files.find(f => f.is_winner)
  const supplier = file?.data.supplier
  return current?.params.winner_name || (typeof supplier === 'string' && supplier) || file?.name || 'Не указан'
})
const selectedResult = computed(() => blocks.value.flatMap(b => b.items).find(r => r.code === openCode.value))
function toggle(code: string) {
  evidenceFileId.value = null
  openCode.value = selectedResult.value?.code === code ? null : code
}
const evidence = computed(() => {
  const current = run.value
  const result = selectedResult.value
  if (!current || !result) return []
  const findings = result.items.filter(item => item.status === 'fail').flatMap(item => item.quote ? [item.quote] : [])
  const quotes = [...findings, ...result.quotes, ...result.items.flatMap(item => item.quote ? [item.quote] : [])]
  return current.files.flatMap(file => {
    const matches = quotes.filter(q => q.file_id === file.id || (
      q.file_id == null && q.file === file.name && current.files.filter(f => f.name === q.file).length === 1
    ))
    const unique = [...new Map(matches.map(q => [JSON.stringify([q.page, q.text]), q])).values()]
    const available = result.values.available_files?.some(f => f.file_id === file.id)
    return unique.length || available ? [{ file, quotes: unique }] : []
  })
})
const activeEvidence = computed(() =>
  evidence.value.find(entry => entry.file.id === evidenceFileId.value)
    ?? evidence.value.find(entry => entry.quotes.length)
    ?? evidence.value[0],
)
const exportBusy = ref(false)
const exportError = ref('')
async function exportReport(id: number) {
  exportError.value = ''
  exportBusy.value = true
  try {
    await checkApi.exportReport(id)
  } catch {
    exportError.value = 'Не удалось выгрузить отчёт.'
  } finally {
    exportBusy.value = false
  }
}
</script>

<template>
  <div class="page" style="max-width: 1080px">
    <div class="page-h">
      <div class="grow">
        <h1>Проверка ЕПоЗ</h1>
        <p v-if="external">{{ run ? `АРМ «Договор» · Пакет № ${run.package_id} · Документов: ${run.files.length}` : 'АРМ «Договор»' }}</p>
        <p v-else>Загрузите документы для автоматического определения ролей.</p>
      </div>
    </div>
    <FormError :message="error" style="margin-bottom: 12px" />

    <StateBlock v-if="cfg && !cfg.ready" icon="lock" tone="warn" title="Проверка сейчас недоступна" :text="cfg.reason ?? ''" />

    <template v-else-if="cfg || external">
      <div v-if="cfg && !external && !active && run?.status !== 'preparing'" class="card" style="margin-bottom: 16px">
        <div class="card-h">
          <h3 class="grow">Пакет документов</h3>
          <span class="small muted">Файлы видны только вам и удаляются при выходе из системы</span>
        </div>
        <div class="card-b">
          <label class="dropzone" :class="{ on: dragging }" data-testid="check-drop" @dragover.prevent="dragging = true" @dragleave="dragging = false" @drop.prevent="onDrop">
            <AppIcon name="down" />
            <div>
              <b>Перетащите файлы пакета сюда</b> или выберите на компьютере.
              <div class="small muted">PDF, DOCX, DOC и сканы (TIFF, PNG, JPEG), до {{ cfg.limits.max_files }} файлов по {{ cfg.limits.max_file_mb }} МБ.</div>
            </div>
            <input type="file" multiple accept=".pdf,.docx,.doc,.tif,.tiff,.png,.jpg,.jpeg" style="display: none" data-testid="check-file" @change="onPick" />
          </label>

          <table v-if="rows.length" class="tbl" style="margin-top: 12px" data-testid="check-files">
            <thead><tr><th>Файл</th><th style="width: 40px"></th></tr></thead>
            <tbody>
              <tr v-for="r in rows" :key="r.key">
                <td>{{ r.file.name }} <span class="small muted">({{ Math.max(1, Math.round(r.file.size / 1024)) }} КБ)</span></td>
                <td><button class="icon-btn" type="button" aria-label="Убрать файл" @click="remove(r.key)"><AppIcon name="x" /></button></td>
              </tr>
            </tbody>
          </table>
          <div style="margin-top: 14px; display: flex; gap: 12px; align-items: center">
            <button class="btn btn-primary" type="button" data-testid="check-start" :disabled="busy || !rows.length || active" @click="start">
              <AppIcon name="check" />Предпроверка
            </button>
            <span v-if="cfg.customer_group" class="small muted">Группа заказчика: {{ cfg.customer_group }}</span>
          </div>
        </div>
      </div>

      <div v-if="run" class="card" data-testid="check-run">
        <div class="card-h">
          <h3 class="grow">{{ run.status === 'done' ? 'Последняя проверка' : 'Ход проверки' }}</h3>
          <span class="small muted">{{ formatDateTime(run.created_at) }}</span>
        </div>
        <div class="card-b">
          <div v-if="!external && active" class="progress" style="margin-bottom: 8px"><i :style="{ width: percent + '%' }"></i></div>
          <div class="small" style="margin-bottom: 12px" data-testid="check-stage">{{ stageText }}<template v-if="!external && active"> · {{ percent }}%</template></div>
          <FormError :message="run.error" />
          <PreparationPanel v-if="run.params.draft && run.status === 'preparing'" :key="run.id + '-' + run.params.draft.version" :run="run" :draft="run.params.draft" @changed="refreshDraft" />
          <ul v-if="active" class="file-list small">
            <li v-for="file in run.files" :key="file.id">{{ file.name }}</li>
          </ul>
          <div style="display: flex; gap: 12px; flex-wrap: wrap; align-items: center">
            <button v-if="run.results.some(r => r.status)" class="btn btn-primary" type="button" data-testid="check-open" @click="showResults = true">Показать результат</button>
            <span class="grow"></span>
            <button v-if="!external" class="btn btn-secondary btn-sm" type="button" :disabled="busy" @click="clear">Очистить данные</button>
          </div>
        </div>
      </div>
    </template>

    <AppDialog v-if="run" v-model:open="showResults" title="Результат проверки" description="Итоги по критериям и документы с доказательствами" width="min(1440px, 96vw)">
      <div data-testid="check-result">
        <p v-if="run.incomplete" class="badge b-warn">Проверка неполная. Не все файлы прочитаны или классифицированы.</p>
        <div class="report-header">
          <dl class="report-meta small">
            <div><dt class="muted">Победитель</dt><dd>{{ winnerLabel }}</dd></div>
            <div><dt class="muted">Тип закупки</dt><dd>{{ run.params.procurement_type ? procurementLabels[run.params.procurement_type] : 'Не указан' }}</dd></div>
            <div><dt class="muted">Группа заказчика</dt><dd>{{ run.params.customer_group ?? 'Не задана' }}</dd></div>
            <div v-if="run.params.procurement_basis"><dt class="muted">Основание</dt><dd>{{ run.params.procurement_basis }}</dd></div>
          </dl>
          <div class="report-counts" aria-label="Итоги по статусам">
            <button v-for="{ status, count } in reportCounts" :key="status" type="button" class="badge" :class="STATUS[status].cls"
              :aria-pressed="filterStatus === status" :disabled="!count" @click="filterBy(status)">
              {{ count }} {{ STATUS[status].text }}
            </button>
          </div>
        </div>
        <div class="report-layout">
          <div class="report-list">
            <section v-for="b in blocks" :key="b.block" class="report-block">
              <h4>Блок {{ b.block }}. {{ b.title }}</h4>
              <div v-for="r in b.items" :key="r.code" class="crit" :data-testid="'crit-' + r.code">
                <button class="crit-h" type="button" :aria-expanded="selectedResult?.code === r.code" @click="toggle(r.code)">
                  <span class="crit-title">{{ r.code }} {{ r.title }}</span>
                  <span class="badge" :class="st(r.status).cls">{{ st(r.status).text }}</span>
                  <span v-if="r.summary" class="crit-summary small">{{ resultSummary(r) }}</span>
                </button>
                <div v-if="selectedResult?.code === r.code" class="crit-b small">
                  <p v-if="r.description"><b>Требование.</b> {{ requirementText(r) }}</p>
                  <details v-if="r.items.length" class="rule-details">
                    <summary>Детали проверки</summary>
                    <ul>
                      <li v-for="({ first, items, same }, index) in detailGroups(r)" :key="index">
                        <template v-if="items.length === 1">
                          <b>{{ first.label }}</b> <span class="badge detail-status" :class="st(first.status).cls">{{ st(first.status).text }}</span>
                          <div v-if="first.note">{{ first.note }}</div>
                        </template>
                        <details v-else>
                          <summary>
                            <span class="badge detail-status" :class="st(first.status).cls">{{ st(first.status).text }}</span>
                            Строк — {{ items.length }}<template v-if="first.status !== 'ok'"> · {{ same ? first.note : 'Расхождения по полям' }}</template>
                          </summary>
                          <ul><li v-for="(item, i) in items" :key="i">{{ item.label }}<div v-if="first.status === 'ok' || !same">{{ item.note }}</div></li></ul>
                        </details>
                      </li>
                    </ul>
                  </details>
                </div>
              </div>
            </section>
            <p v-if="!blocks.length" class="small muted">Замечаний нет.</p>
          </div>
          <aside class="report-evidence" aria-label="Документы по пункту отчёта">
            <template v-if="selectedResult">
              <h4>Документы по пункту {{ selectedResult.code }}</h4>
              <select v-if="evidence.length > 1" class="select document-picker" aria-label="Выбор документа"
                :value="activeEvidence?.file.id" @change="evidenceFileId = Number(($event.target as HTMLSelectElement).value)">
                <option v-for="entry in evidence" :key="entry.file.id" :value="entry.file.id">
                  {{ entry.file.name }}{{ evidence.some(e => e.file.name === entry.file.name && e.file.id !== entry.file.id) ? ' · № ' + entry.file.id : '' }}
                </option>
              </select>
              <CheckEvidence v-if="activeEvidence" :key="`${run.id}-${selectedResult.code}-${activeEvidence.file.id}`"
                :run-id="run.id" :file="activeEvidence.file" :quotes="activeEvidence.quotes" />
              <p v-else class="small muted">К этому пункту не приложены фрагменты документов.</p>
            </template>
            <p v-else class="report-empty muted">Выберите пункт, чтобы открыть документ и доказательства.</p>
          </aside>
        </div>
      </div>
      <template #footer>
        <span v-if="exportError" class="small" role="alert">{{ exportError }}</span>
        <button class="btn btn-secondary" type="button" :disabled="exportBusy || !run.results.some(r => r.status)" @click="exportReport(run.id)">Скачать Excel</button>
        <button class="btn btn-secondary" type="button" @click="showResults = false">Закрыть</button>
      </template>
    </AppDialog>
  </div>
</template>

<style scoped>
.file-list { overflow-wrap: anywhere; }
summary { cursor: pointer; }
.report-header { display: flex; align-items: flex-start; flex-wrap: wrap; gap: 12px 24px; padding-bottom: 16px; border-bottom: 1px solid var(--line); margin-bottom: 16px; }
.report-meta { display: grid; gap: 3px; margin: 0; overflow-wrap: anywhere; }
.report-meta div { display: flex; gap: 8px; }
.report-meta dd { margin: 0; font-weight: 600; }
.report-counts { display: flex; flex: 1; align-self: center; flex-wrap: wrap; gap: 6px; }
.report-counts button { cursor: pointer; padding: 6px 10px; }
.report-counts button:disabled { opacity: .6; cursor: default; }
.report-counts button[aria-pressed="true"] { outline: 2px solid currentColor; outline-offset: 1px; }
.report-counts button:focus-visible { box-shadow: 0 0 0 4px var(--accent); }
.report-layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 22px; }
.report-list { min-width: 0; max-height: 60vh; overflow: auto; padding-right: 12px; border-right: 1px solid var(--line); }
.report-block + .report-block { margin-top: 20px; }
.report-block h4, .report-evidence h4 { margin: 0 0 8px; }
.report-evidence { min-width: 0; }
.report-empty { display: grid; place-items: center; min-height: 260px; margin: 0; padding: 16px; text-align: center; background: var(--surface-2); }
.document-picker { width: 100%; margin-bottom: 8px; }
@media (max-width: 800px) {
  .report-layout { grid-template-columns: minmax(0, 1fr); }
  .report-list { max-height: 40vh; border-right: 0; }
}

.dropzone { display: flex; gap: 14px; align-items: center; padding: 18px 20px; border: 2px dashed var(--line-strong); border-radius: var(--radius); cursor: pointer; background: var(--surface-2); }
.dropzone.on, .dropzone:hover { border-color: var(--accent); background: #fff; }
.crit { border: 1px solid var(--line); margin-bottom: 6px; }
.crit-h { width: 100%; display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: flex-start; padding: 8px 12px; background: #fff; border: 0; text-align: left; cursor: pointer; }
.crit-h:hover { background: var(--surface-2); }
.crit-b { padding: 10px 14px 12px; border-top: 1px solid var(--line); background: var(--surface-2); }
.crit-title { flex: 1 1 150px; font-weight: 600; }
.crit-summary { flex: 1 1 100%; }
.crit-b p { margin: 0 0 6px; }
.rule-details ul { padding-left: 18px; }
.detail-status { margin-inline: 4px; font-size: 0.75rem; font-weight: 500; }
</style>
