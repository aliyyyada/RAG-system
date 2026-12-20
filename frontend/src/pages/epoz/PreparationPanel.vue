<script setup lang="ts">
import { computed, ref } from 'vue'
import { checkApi, type CheckRun, type Draft, type CheckQuote, type Position } from '@/api/epozCheck'
import CheckEvidence from './CheckEvidence.vue'
import FormError from '@/components/ui/FormError.vue'

const props = defineProps<{ run: CheckRun; draft: Draft }>()
const emit = defineEmits<{ changed: [] }>()
const state = ref<Draft>(JSON.parse(JSON.stringify(props.draft)))
const editable = computed(() => props.run.status === 'preparing')
const m = computed(() => state.value.matrix)
const busy = ref(false)
const error = ref('')
const confirmed = ref(false)
const group = ref<string[]>([])
function addGroup() {
  m.value.sets.push([...group.value])
  group.value = []
}
const preview = ref<CheckQuote>()
const current = computed(() => props.run.files.find(f => f.id === preview.value?.file_id))
const raw = ref('')
const editor = ref<HTMLTextAreaElement>()
const cursor = ref(0)
const amounts: Record<string,string> = { note:'НМЦ из записки', nmc:'Расчёт НМЦ', kp:'Итого по КП', contract:'Цена договора' }
const label = (id: string) => {
  const values = m.value.items[id]?.values
  return [values?.code, values?.name || values?.full, id].filter(Boolean).join(' · ')
}
function fix(row: Position, field: string, value: string) {
  const edits = m.value.fixes[row.id] ??= {}
  if (!value || value === (row.original[field] ?? row.values[field])) delete edits[field]
  else edits[field] = value
}
async function open(id: number, page: number, text: string) {
  const file = props.run.files.find(f => f.id === id)!
  preview.value = { file_id: id, file: file.name, page, text }
  raw.value = ''
  cursor.value = 0
  try {
    const response = await checkApi.preview(props.run.id, id)
    if (preview.value?.file_id === id) raw.value = response.text
  } catch { error.value = 'Не удалось прочитать текст' }
}
function selectOffset() {
  const el = editor.value!
  cursor.value = Array.from(el.value.slice(0, el.selectionStart)).length
}
function boundary(remove: boolean) {
  const docs = state.value.docs
  const i = docs.findIndex(d => d.file === current.value?.id && d.start <= cursor.value && cursor.value < d.end)
  const d = docs[i]
  if (!d) return
  if (remove && d.start && docs[i-1]) {
    docs[i-1]!.end = d.end
    docs[i-1]!.inn = ''
    docs[i-1]!.reviewed = false
    docs.splice(i,1)
  } else if (!remove && cursor.value > d.start) {
    docs.splice(i+1, 0, { ...d, id:'new-'+cursor.value, role:'other',confirmed:null, start:cursor.value, inn:'', reviewed:false })
    d.end = cursor.value
    d.inn = ''
    d.reviewed = false
  } else return
  m.value.sets = []
  m.value.links = {}
  m.value.fixes = {}
  void send('save')
}
async function send(action: string, upload?: File, remove?: number) {
  if (busy.value) return
  error.value = ''
  busy.value = true
  const { docs, selected, version, basis } = state.value
  const form = new FormData()
  form.append('change', JSON.stringify({
    action, selected, version, basis, remove,
    docs: docs.map(({file,start,role,inn,reviewed}) => ({file,start,role:role==='other' && !state.value.docs.find(d=>d.file===file && d.start===start)?.confirmed ? null : role,inn,reviewed})),
    links: Object.fromEntries(Object.entries(m.value.links).filter(([,v]) => v)),
    fixes: m.value.fixes, sets: m.value.sets,
  }))
  if (upload) form.append('upload', upload)
  try {
    await checkApi.prepare(props.run.id, form)
    emit('changed')
  } catch(e) { error.value = e instanceof Error ? e.message : 'Не удалось сохранить пакет' }
  finally { busy.value = false }
}
</script>

<template>
  <section class="prep">
    <h3>{{ editable ? 'Подготовка пакета' : 'Проверенный пакет' }} · версия {{ state.version }}</h3>
    <div class="fields">
      <label>Основание закупки
        <select class="select" v-model="state.basis" :disabled="!editable">
          <option value="6.6.2(39)">6.6.2(39) · Единственный поставщик</option>
          <option value="other">Другое основание</option>
        </select>
      </label>
      <label>Выбранный поставщик
        <select class="select" v-model="state.selected" :disabled="!editable" @change="confirmed=false">
          <option value="">Не установлен</option>
          <option v-for="(name, inn) in state.suppliers" :key="inn" :value="inn">{{ name }} · ИНН {{ inn }}</option>
        </select>
      </label>
    </div>
    <p class="small">В документах — {{ state.grounds.join(', ') || 'основание не найдено' }} · {{ state.sole ? 'единственный поставщик' : 'способ не подтверждён' }} · КП и счетов {{ state.offers }} · различных ИНН продавцов {{ state.vendors }}</p>
    <p v-for="warning in state.errors" :key="warning" class="warning">{{ warning }}</p>
    <p v-if="state.basis==='other'" class="warning">Для этого основания профиль пока не реализован.</p>
    <p v-if="editable" class="small muted">Сохраните изменения перед добавлением файлов. После сохранения система заново проверит применимость профиля.</p>
    <article v-for="f in run.files" :key="f.id">
      <div class="actions">
        <b>{{ f.name }}</b><span class="badge b-neutral">{{ f.origin==='arm'?'АРМ':'Вручную' }}</span>
        <span class="small">{{ f.parse_error || (f.ocr_pages ? 'OCR · страниц '+f.ocr_pages : 'Текст извлечён') }}</span>
        <button class="btn btn-secondary btn-sm" @click="open(f.id,1,'')">Просмотр</button>
        <button class="btn btn-secondary btn-sm" @click="checkApi.download(run.id,f.id,f.name)">Скачать оригинал</button>
        <button v-if="editable && f.removable" class="btn btn-secondary btn-sm" :disabled="busy" @click="send('delete',undefined,f.id)">Удалить</button>
      </div>
      <p class="warning" v-for="warning in f.warnings" :key="warning">{{ warning }}</p>
      <div class="doc" v-for="d in state.docs.filter(x => x.file===f.id)" :key="d.id">
        <div>
          <button class="btn btn-secondary btn-sm" @click="open(f.id,d.page,d.evidence)">Стр. {{ d.page }}–{{ d.last }} · {{ d.start }}–{{ d.end }}</button>
          <p class="small muted">Автоматически — {{ d.auto ? state.roles[d.auto] : 'роль не определена' }}</p>
          <select class="select" aria-label="Роль фрагмента" v-model="d.role" :disabled="!editable" @change="d.confirmed=d.role; d.inn=''; d.reviewed=false">
            <option v-for="(name,key) in state.roles" :key="key" :value="key">{{ name }}</option>
          </select>
        </div>
        <div class="small">
          <p>{{ d.evidence || 'Нет читаемого фрагмента' }}</p>
          <p v-if="d.number || d.date">№ {{ d.number || '—' }} · {{ d.date }}</p>
          <select v-if="d.inns.length" v-model="d.inn" class="select" aria-label="ИНН фрагмента" :disabled="!editable">
            <option value="">Контрагент не определён</option>
            <option v-for="id in d.inns" :key="id" :value="id">{{ state.suppliers[id] }} · {{ id }}</option>
          </select>
          <p v-for="a in d.amounts" :key="a.quote" :title="a.quote"><b>{{ amounts[a.kind] }} · {{ a.value }} ₽</b> {{ a.vat || 'НДС не установлен' }}</p>
          <label v-if="d.ocr" class="warning"><input type="checkbox" v-model="d.reviewed" :disabled="!editable"> Сверено с оригиналом вручную</label>
        </div>
      </div>
      <template v-if="current?.id===f.id && preview">
        <button class="btn btn-secondary btn-sm" @click="preview=undefined">Закрыть просмотр</button>
        <CheckEvidence :key="f.id" :run-id="run.id" :file="f" :quotes="[preview]" />
        <details v-if="editable && raw">
          <summary>Уточнить границы документов</summary>
          <p class="small">Поставьте курсор перед новым документом или внутри фрагмента для объединения. Переразметка сбросит ручные связи и исправления позиций.</p>
          <textarea ref="editor" readonly :value="raw" @click="selectOffset" @keyup="selectOffset" rows="10" />
          <div class="actions">Символ {{ cursor }}
            <button class="btn btn-secondary btn-sm" :disabled="busy || !cursor" @click="boundary(false)">Разделить здесь</button>
            <button class="btn btn-secondary btn-sm" :disabled="busy || !cursor" @click="boundary(true)">Объединить с предыдущим</button>
          </div>
        </details>
      </template>
    </article>
    <details class="matrix">
      <summary>Матрица сопоставления · исходных позиций {{ m.base.length }}</summary>
      <p v-if="!m.base.length">Строки номенклатуры не извлечены. Проверьте таблицы оригиналов.</p>
      <details v-if="editable && m.base.length">
        <summary>Объединение и разделение позиций</summary>
        <p>Выберите одну позицию с одной стороны и несколько с другой. Нажмите «Сохранить и пересчитать» для проверки итогов.</p>
        <div v-for="row in m.items" :key="row.id">
          <label><input type="checkbox" v-model="group" :value="row.id"> {{ m.base.includes(row.id) ? 'База' : row.source.file }} · {{ label(row.id) }}</label>
        </div>
        <button class="btn btn-secondary btn-sm" :disabled="group.length<3" @click="addGroup">Подтвердить группу</button>
        <p v-for="(ids,i) in m.sets" :key="i">{{ ids.join(' + ') }} <button class="btn btn-secondary btn-sm" @click="m.sets.splice(i,1)">Разъединить</button></p>
      </details>
      <table class="tbl"><thead><tr><th>Базовая позиция</th><th>Документ и строка</th><th>Расхождения</th></tr></thead>
        <tbody><tr v-for="(line,index) in m.comparisons" :key="index">
          <td><select v-if="editable && line.item" class="select" aria-label="Связать позицию" v-model="m.links[line.item]">
            <option :value="undefined">{{ line.base ? label(line.base) : 'Автоматически' }}</option>
            <option v-for="id in m.base" :key="id" :value="id">{{ label(id) }}</option>
          </select><span v-else>{{ line.base ? label(line.base) : '—' }}</span><small v-if="line.manual"> Подтверждено вручную</small></td>
          <td>{{ line.item ? label(line.item) : line.doc }}</td>
          <td>{{ line.issue }}
            <p v-if="line.group">{{ line.group.map(label).join(' + ') }}</p>
            <p v-if="line.suggestion">Подсказка Qwen — {{ label(line.suggestion.id) }} · «{{ line.suggestion.left }}» / «{{ line.suggestion.right }}»</p>
            <p v-for="(values,k) in line.diff" :key="k">{{ m.labels[k] }} · {{ values.join(' → ') }}</p></td>
        </tr></tbody>
      </table>
      <details v-for="row in m.items" :key="row.id">
        <summary>{{ label(row.id) }} · {{ row.source.file }} · стр. {{ row.source.page || '—' }} · табл. {{ row.table }} · строка {{ row.row }}</summary>
        <p>{{ row.source.text }}</p>
        <p v-for="(value,key) in row.values" :key="key">{{ m.labels[key] || key }} · {{ row.original[key] ?? value }}
          <span v-if="row.original[key]"> → {{ value }} (вручную)</span>
          <input v-if="editable && row.ocr && ['name','article','model','spec','unit','qty','code','ntd','okpd','okved'].includes(key)" class="select" :value="value" @change="fix(row,key,($event.target as HTMLInputElement).value)">
        </p>
      </details>
    </details>
    <FormError :message="error" />
    <template v-if="editable">
      <label>Дозагрузить документ <input type="file" :disabled="busy" @change="($event.target as HTMLInputElement).files?.[0] && send('upload',($event.target as HTMLInputElement).files![0])"></label>
      <div class="actions">
        <button class="btn btn-secondary" :disabled="busy" @click="send('save')">Сохранить и пересчитать</button>
        <label><input v-model="confirmed" type="checkbox" :disabled="!state.selected"> Подтверждаю поставщика</label>
        <button class="btn btn-primary" :disabled="busy || !confirmed || !state.selected || !!state.errors.length || state.basis==='other'" @click="send('start')">Запустить проверку</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.prep {display:grid;gap:14px;min-width:0;margin-bottom:20px;overflow-wrap:anywhere}
.prep article,.matrix {border:1px solid var(--border,#cbd5e1);border-radius:10px;padding:14px;min-width:0}
.fields,.doc {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr));gap:14px}
.doc {margin-top:12px;padding-top:12px;border-top:1px solid var(--border,#cbd5e1)}
.actions {display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.select,textarea {width:100%;margin-top:6px;max-width:100%}
.warning {padding:8px 12px;border-left:3px solid #ca8a04;background:#ca8a0414}
.matrix {overflow:auto}
summary {cursor:pointer;font-weight:600;padding:6px}
p {margin:4px 0}
</style>
