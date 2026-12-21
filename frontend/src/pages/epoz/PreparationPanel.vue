<script setup lang="ts">
import { computed, ref } from 'vue'
import { checkApi, type CheckRun, type Draft } from '@/api/epozCheck'
import FormError from '@/components/ui/FormError.vue'
import CheckEvidence from './CheckEvidence.vue'

const props = defineProps<{ run: CheckRun; draft: Draft }>()
const emit = defineEmits<{ changed: [] }>()
const basis = ref(props.draft.basis)
const selected = ref(props.draft.selected)
const overrides = ref<Record<number, string>>({})
const preview = ref<number>()
const revision = ref(props.draft.version)
const busy = ref(false)
const error = ref('')
const rows = computed(() => props.run.files.map(file => {
  const docs = props.draft.docs.filter(d => d.file === file.id)
  const roles = [...new Set(docs.map(d => d.role))]
  const labels = roles.filter(key => key !== 'other').map(key => props.draft.roles[key]).filter(Boolean)
  const initial = roles.length === 1 && (roles[0] !== 'other' || docs.some(d => d.confirmed)) ? roles[0] : ''
  return { file, initial, mixed: roles.length > 1 ? labels.join(' + ') : '' }
}))

async function send(action: 'upload' | 'delete' | 'start', upload?: File, remove?: number) {
  if (busy.value) return
  error.value = ''
  busy.value = true
  const { docs, matrix } = props.draft
  const change = {
    basis: basis.value, selected: selected.value, version: revision.value,
    docs: docs.map(d => {
      const role = overrides.value[d.file] || d.confirmed || null
      const changed = role && role !== d.role
      return { file: d.file, start: d.start, role, inn: changed ? '' : d.inn, reviewed: changed ? false : d.reviewed }
    }),
    links: matrix.links, fixes: matrix.fixes, sets: matrix.sets,
  }
  try {
    if (action !== 'start' && (Object.keys(overrides.value).length || basis.value !== props.draft.basis || selected.value !== props.draft.selected)) {
      const save = new FormData()
      save.append('change', JSON.stringify({ ...change, action: 'save' }))
      revision.value = (await checkApi.prepare(props.run.id, save)).version
      change.version = revision.value
    }
    const form = new FormData()
    form.append('change', JSON.stringify({ ...change, action, remove }))
    if (upload) form.append('upload', upload)
    await checkApi.prepare(props.run.id, form)
    emit('changed')
  } catch (e) {
    error.value = e instanceof Error ? e.message : 'Не удалось сохранить пакет'
  } finally { busy.value = false }
}
function add(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (file) void send('upload', file)
  input.value = ''
}
</script>

<template>
  <section class="prep">
    <table class="tbl">
      <thead><tr><th>Файл</th><th>Роль</th><th></th></tr></thead>
      <tbody v-for="{ file, initial, mixed } in rows" :key="file.id">
        <tr>
          <td>
            <button type="button" class="filename" :aria-expanded="preview === file.id"
              @click="preview = preview === file.id ? undefined : file.id">{{ file.name }}</button>
            <div v-if="file.parse_error" class="small">{{ file.parse_error }}</div>
          </td>
          <td>
            <select class="select" :aria-label="'Роль — ' + file.name" :disabled="busy"
              :value="overrides[file.id] ?? initial" @change="overrides[file.id] = ($event.target as HTMLSelectElement).value">
              <option v-if="!initial" value="">{{ mixed || 'Роль не определена' }}</option>
              <option v-for="(label, key) in draft.roles" :key="key" :value="key">{{ label }}</option>
            </select>
          </td>
          <td><button v-if="file.removable" type="button" class="btn btn-secondary btn-sm" :disabled="busy"
            @click="send('delete', undefined, file.id)">Удалить</button></td>
        </tr>
        <tr v-if="preview === file.id"><td colspan="3">
          <CheckEvidence :run-id="run.id" :file="file" :quotes="[]" />
        </td></tr>
      </tbody>
    </table>
    <div class="fields">
      <label>Основание закупки
        <select class="select" v-model="basis" :disabled="busy">
          <option value="6.6.2(39)">6.6.2(39) · Единственный поставщик</option>
          <option value="other">Другое основание</option>
        </select>
      </label>
      <label>Победитель
        <select class="select" v-model="selected" :disabled="busy">
          <option value="">Определить автоматически</option>
          <option v-for="(name, inn) in draft.suppliers" :key="inn" :value="inn">{{ name ? name + ' · ' : '' }}ИНН {{ inn }}</option>
        </select>
      </label>
    </div>
    <FormError :message="basis === 'other' ? 'Для этого основания профиль пока не реализован.' : error" />
    <div class="actions">
      <input ref="upload" type="file" hidden @change="add" />
      <button class="btn btn-secondary" type="button" :disabled="busy" @click="($refs.upload as HTMLInputElement).click()">Добавить файл</button>
      <button class="btn btn-primary" type="button" :disabled="busy || !rows.length || basis === 'other'" @click="send('start')">Проверить</button>
    </div>
  </section>
</template>

<style scoped>
.prep { display: grid; gap: 16px; min-width: 0; margin-bottom: 12px; }
.tbl { table-layout: fixed; width: 100%; }
th:last-child { width: 100px; }
.filename { background: none; border: 0; padding: 0; cursor: pointer; color: var(--accent); text-align: left; overflow-wrap: anywhere; }
.filename:hover { text-decoration: underline; }
.fields, .actions { display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; }
.fields label { flex: 1 1 270px; min-width: 0; }
.select { width: 100%; }
.fields .select { margin-top: 6px; }
@media (max-width: 600px) {
  thead { display: none; }
  tr { display: grid; }
  td:empty { display: none; }
}
</style>
