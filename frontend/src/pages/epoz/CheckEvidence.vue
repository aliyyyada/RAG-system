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
watch(quote, async (current, _, onCleanup) => {
  pdf.value = null
  let obsolete = false
  onCleanup(() => { obsolete = true })
  if (!props.file.name.toLowerCase().endsWith('.pdf')) return
  try {
    const page = await checkApi.pdfPage(props.runId, props.file.id, current?.page ?? 1, current?.text.slice(0, 4000) ?? '')
    if (!obsolete) pdf.value = page
  } catch {
    // When the original cannot be rendered, the extracted text remains available.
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
      <img class="pdf-page" :src="'data:image/png;base64,' + pdf.image" :alt="'Страница ' + (quote?.page ?? 1) + ' оригинала PDF'" />
      <blockquote v-if="quote?.text && !pdf.highlighted"><mark>{{ quote.text }}</mark></blockquote>
    </template>
    <button v-if="pdf" class="btn btn-secondary btn-sm" type="button" @click="showText = !showText">
      {{ showText ? 'Страница оригинала' : 'Извлечённый текст' }}
    </button>
    <p v-if="loading && (!pdf || showText)" class="small" role="status">Открываем текст…</p>
    <template v-if="!loading && (!pdf || showText)">
      <p v-if="quote?.text && !parts.marked" class="small">Цитата из отчёта. Точное место в извлечённом тексте не найдено.</p>
      <blockquote v-if="quote?.text && !parts.marked"><mark>{{ quote.text }}</mark></blockquote>
      <pre v-if="text" ref="viewer" tabindex="0" aria-label="Извлечённый текст документа">{{ parts.before }}<mark v-if="parts.marked">{{ parts.marked }}</mark>{{ parts.after }}</pre>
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
</style>
