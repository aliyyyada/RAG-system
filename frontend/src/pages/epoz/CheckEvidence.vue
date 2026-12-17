<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { checkApi, type CheckFile, type CheckQuote } from '@/api/epozCheck'

const props = defineProps<{ runId: number; file: CheckFile; quotes: CheckQuote[] }>()
const text = ref('')
const error = ref('')
const loading = ref(true)
const viewer = ref<HTMLElement | null>(null)
const active = ref(0)

watch(() => [props.runId, props.file.id] as const, async ([runId, fileId], _, onCleanup) => {
  let obsolete = false
  onCleanup(() => { obsolete = true })
  text.value = ''
  error.value = ''
  loading.value = true
  try {
    const file = await checkApi.preview(runId, fileId)
    if (!obsolete) text.value = file.text
  } catch {
    if (!obsolete) error.value = 'Не удалось открыть текст документа.'
  } finally {
    if (!obsolete) loading.value = false
  }
}, { immediate: true })

watch(() => props.quotes, () => { active.value = 0 })
const quote = computed(() => props.quotes[active.value])
const pdf = ref<{ image: string; highlighted: boolean } | null>(null)
const showText = ref(false)
const pdfPageNumber = ref(1)
const zoomed = ref(false)
const isPdf = computed(() => props.file.format ? props.file.format === 'pdf' : props.file.name.toLowerCase().endsWith('.pdf'))
const pdfError = ref(false)
watch(quote, current => { pdfPageNumber.value = current?.page ?? 1 }, { immediate: true })
watch([quote, pdfPageNumber], async ([current, pageNumber], _, onCleanup) => {
  pdf.value = null
  pdfError.value = false
  let obsolete = false
  onCleanup(() => { obsolete = true })
  if (!isPdf.value) return
  try {
    const page = await checkApi.pdfPage(props.runId, props.file.id, pageNumber,
      pageNumber === (current?.page ?? 1) ? current?.text.slice(0, 4000) ?? '' : '')
    if (!obsolete) pdf.value = page
  } catch {
    if (!obsolete) pdfError.value = true
  }
}, { immediate: true })
const parts = computed(() => {
  const words = quote.value?.text.trim().split(/\s+/).filter(Boolean) ?? []
  const page = quote.value?.page
  const markers = [...text.value.matchAll(/^---\s*стр\.\s*(\d+)\s*---$/gm)]
  const index = page ? markers.findIndex(m => Number(m[1]) === page) : -1
  const start = index < 0 ? 0 : markers[index]!.index!
  const end = index < 0 ? undefined : markers[index + 1]?.index
  const match = words.length && quote.value!.text.length <= 4000
    ? new RegExp(words.map(word => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('\\s+'), 'iu')
        .exec(text.value.slice(start, end))
    : null
  if (!match) return { before: text.value, marked: '', after: '' }
  const offset = start + match.index
  return { before: text.value.slice(0, offset), marked: match[0], after: text.value.slice(offset + match[0].length) }
})

const extractedBlocks = computed(() => {
  const blocks: Array<{ lines: string[]; rows: string[][] }> = []
  for (const line of text.value.split('\n')) {
    if (line.trim().startsWith('|') && line.trim().endsWith('|')) {
      const row = line.trim().slice(1, -1).split('|').map(cell => cell.trim())
      if (row.every(cell => /^:?-{2,}:?$/.test(cell))) continue
      const last = blocks[blocks.length - 1]
      if (last?.rows.length) last.rows.push(row)
      else blocks.push({ lines: [], rows: [row] })
    } else {
      const last = blocks[blocks.length - 1]
      if (last && !last.rows.length) last.lines.push(line)
      else blocks.push({ lines: [line], rows: [] })
    }
  }
  return blocks
})
const hasTables = computed(() => extractedBlocks.value.some(block => block.rows.length))

watch(parts, async () => {
  await nextTick()
  const pane = viewer.value
  const mark = pane?.querySelector('mark')
  if (pane) pane.scrollTop = mark ? mark.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop - 48 : 0
})

async function download() {
  error.value = ''
  try {
    await checkApi.download(props.runId, props.file.id, props.file.name)
  } catch {
    error.value = 'Не удалось скачать оригинал.'
  }
}
</script>

<template>
  <article class="evidence">
    <strong>{{ file.name }}</strong>
    <div class="controls">
      <label v-if="quotes.length > 1">
        Фрагмент
        <select v-model="active">
          <option v-for="(q, i) in quotes" :key="i" :value="i">{{ i + 1 }}{{ q.page ? ' · стр. ' + q.page : '' }}</option>
        </select>
      </label>
      <span v-else-if="quote?.page" class="small">Стр. {{ quote.page }}</span>
      <button class="btn btn-secondary" type="button" @click="download">Скачать оригинал</button>
    </div>
    <p v-if="error" class="small" role="alert">{{ error }}</p>
    <template v-if="pdf && !showText">
      <div class="controls">
        <button class="btn btn-secondary btn-sm" type="button" :disabled="pdfPageNumber <= 1" @click="pdfPageNumber--">Назад</button>
        <span class="small">Стр. {{ pdfPageNumber }}<template v-if="file.pages"> из {{ file.pages }}</template></span>
        <button class="btn btn-secondary btn-sm" type="button" :disabled="!file.pages || pdfPageNumber >= file.pages" @click="pdfPageNumber++">Дальше</button>
        <button class="btn btn-secondary btn-sm" type="button" @click="zoomed = !zoomed">{{ zoomed ? 'По ширине' : 'Увеличить' }}</button>
      </div>
      <div class="pdf-scroll">
        <img class="pdf-page" :class="{ zoomed }" :src="'data:image/png;base64,' + pdf.image" :alt="'Страница ' + pdfPageNumber + ' оригинала PDF'" />
      </div>
      <blockquote v-if="quote?.text && !pdf.highlighted"><mark>{{ quote.text }}</mark></blockquote>
    </template>
    <button v-if="pdf" class="btn btn-secondary btn-sm" type="button" @click="showText = !showText">
      {{ showText ? 'Страница оригинала' : 'Извлечённый текст' }}
    </button>
    <p v-if="pdfError && !showText" class="small">Страница оригинала недоступна. Ниже извлечённый текст.</p>
    <p v-if="loading && (!pdf || showText)" class="small" role="status">Открываем текст…</p>
    <template v-if="!loading && (!pdf || showText)">
      <p v-if="quote?.text && !parts.marked" class="small">Цитата из отчёта. Точное место в извлечённом тексте не найдено.</p>
      <blockquote v-if="quote?.text && !parts.marked"><mark>{{ quote.text }}</mark></blockquote>
      <div v-if="hasTables" class="extracted-doc">
        <blockquote v-if="parts.marked"><mark>{{ parts.marked }}</mark></blockquote>
        <template v-for="(block, n) in extractedBlocks" :key="n">
          <table v-if="block.rows.length" class="extracted-table">
            <tbody><tr v-for="(row, r) in block.rows" :key="r"><td v-for="(cell, c) in row" :key="c">{{ cell }}</td></tr></tbody>
          </table>
          <div v-else class="extracted-lines">{{ block.lines.join('\n') }}</div>
        </template>
      </div>
      <pre v-else-if="text" ref="viewer" tabindex="0" aria-label="Извлечённый текст документа">{{ parts.before }}<mark v-if="parts.marked">{{ parts.marked }}</mark>{{ parts.after }}</pre>
      <p v-else class="small">Извлечённый текст недоступен. Можно открыть оригинал.</p>
    </template>
  </article>
</template>

<style scoped>
.evidence { min-width: 0; border: 1px solid var(--line); padding: 12px; overflow-wrap: anywhere; }
.controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-block: 8px; }
pre { max-height: 48vh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 0; padding: 8px; background: var(--surface-2); }
mark { background: #ffe083; color: #242424; }
blockquote { margin: 8px 0; }
.pdf-page { display: block; width: 100%; height: auto; margin-block: 8px; }
.pdf-scroll, .extracted-doc { overflow: auto; max-height: 65vh; }
.pdf-page.zoomed { width: 1100px; max-width: none; }
.extracted-table { border-collapse: collapse; width: 100%; margin-block: 8px; }
.extracted-table td { border: 1px solid var(--line); padding: 5px 8px; vertical-align: top; }
.extracted-lines { white-space: pre-wrap; }
</style>
