<template>
  <div class="fkb-wrap">
    <div class="fkb" @mousedown.prevent>
      <button
        v-for="k in builtin"
        :key="k.id"
        type="button"
        :class="['fkb-key', k.mod && modifiers[k.mod] && 'fkb-on', k.wide && 'fkb-wide']"
        :title="k.title || k.label"
        @click="press(k)"
      >{{ k.label }}</button>
      <span class="fkb-sep" />
      <button
        v-for="(c, i) in custom"
        :key="'c' + i"
        type="button"
        class="fkb-key fkb-custom"
        :title="`${c.keys}（长按或右键编辑）`"
        @click="onCustomClick(c)"
        @contextmenu.prevent="edit(i)"
        @touchstart.passive="startHold(i)"
        @touchend="endHold"
        @touchmove.passive="endHold"
      >{{ c.label }}</button>
      <button type="button" class="fkb-key fkb-add" title="添加自定义按键 / 组合键" @click="edit(-1)">＋</button>
    </div>

    <div v-if="editing" class="fkb-editor" @mousedown.stop>
      <div class="fkb-row">
        <input v-model="draft.label" maxlength="12" placeholder="名字，如 tmux 分离" />
        <input v-model="draft.keys" class="fkb-seq" placeholder='按键，如 C-b d 或 Esc ":wq" Enter' @keydown.enter.prevent="save" />
      </div>
      <div class="fkb-help">
        空格分隔；C- Ctrl、M- Alt、S- Shift，可叠加（C-M-x）；Esc Tab Enter Space BS Up Down Left Right Home End PgUp PgDn Del Ins F1–F12；引号里的文字原样输入，\n 是回车。
      </div>
      <div v-if="error" class="fkb-error">{{ error }}</div>
      <div class="fkb-row fkb-actions">
        <button v-if="editIndex >= 0" type="button" class="fkb-btn fkb-danger" @click="remove">删除</button>
        <span class="fkb-grow" />
        <button type="button" class="fkb-btn" @click="editing = false">取消</button>
        <button type="button" class="fkb-btn fkb-primary" :disabled="busy" @click="save">保存</button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/** Keys a phone keyboard lacks, plus the user's own combos (saved in terminal.yaml, shared across devices). */
import { onMounted, reactive, ref } from 'vue'
import { PREFIX, errorText, host } from '../host'
import { encodeSequence } from '../keys'

defineProps<{ modifiers: { ctrl: boolean; alt: boolean } }>()
const emit = defineEmits<{
  (e: 'key', name: string): void
  (e: 'sequence', keys: string): void
  (e: 'modifier', name: 'ctrl' | 'alt'): void
}>()

type Key = { id: string; label: string; title?: string; mod?: 'ctrl' | 'alt'; wide?: boolean }
type Custom = { label: string; keys: string }

const builtin: Key[] = [
  { id: 'Esc', label: 'Esc' },
  { id: 'Tab', label: 'Tab' },
  { id: 'ctrl', label: 'Ctrl', mod: 'ctrl', title: 'Ctrl：作用于下一个键或输入的字符' },
  { id: 'alt', label: 'Alt', mod: 'alt', title: 'Alt：作用于下一个键或输入的字符' },
  { id: 'Up', label: '↑' },
  { id: 'Down', label: '↓' },
  { id: 'Left', label: '←' },
  { id: 'Right', label: '→' },
  { id: 'C-c', label: '^C', title: 'Ctrl+C 中断' },
  { id: 'C-d', label: '^D', title: 'Ctrl+D 结束输入/退出' },
  { id: 'C-z', label: '^Z', title: 'Ctrl+Z 挂起' },
  { id: 'C-l', label: '^L', title: 'Ctrl+L 清屏' },
  { id: 'C-r', label: '^R', title: 'Ctrl+R 搜索历史' },
  { id: 'Home', label: 'Home', wide: true },
  { id: 'End', label: 'End', wide: true },
  { id: 'PageUp', label: 'PgUp', wide: true },
  { id: 'PageDown', label: 'PgDn', wide: true },
  { id: 'Delete', label: 'Del', wide: true },
  { id: '|', label: '|' },
  { id: '~', label: '~' },
  { id: '/', label: '/' },
  { id: '-', label: '-' },
  { id: ':', label: ':' },
  { id: '`', label: '`' },
  { id: 'Enter', label: '⏎', title: '回车' },
]

const custom = ref<Custom[]>([])
const editing = ref(false)
const editIndex = ref(-1)
const draft = reactive<Custom>({ label: '', keys: '' })
const error = ref('')
const busy = ref(false)
let holdTimer: number | undefined
let held = false

function press(k: Key) {
  if (k.mod) emit('modifier', k.mod)
  else emit('key', k.id)
}

function onCustomClick(c: Custom) {
  if (held) {
    held = false
    return
  }
  emit('sequence', c.keys)
}

// 手机上长按自定义键进入编辑
function startHold(i: number) {
  held = false
  window.clearTimeout(holdTimer)
  holdTimer = window.setTimeout(() => {
    held = true
    edit(i)
  }, 550)
}

function endHold() {
  window.clearTimeout(holdTimer)
}

function edit(i: number) {
  editIndex.value = i
  Object.assign(draft, i >= 0 ? custom.value[i] : { label: '', keys: '' })
  error.value = ''
  editing.value = true
}

async function persist(next: Custom[]) {
  busy.value = true
  try {
    custom.value = (await host.api.post(`${PREFIX}/keys`, { keys: next })).data.keys || []
    editing.value = false
  } catch (err) {
    error.value = errorText(err)
  } finally {
    busy.value = false
  }
}

async function save() {
  const label = draft.label.trim()
  const keys = draft.keys.trim()
  if (!label || !keys) {
    error.value = '名字和按键都要填'
    return
  }
  const check = encodeSequence(keys, false)
  if ('error' in check) {
    error.value = check.error
    return
  }
  const next = [...custom.value]
  if (editIndex.value >= 0) next[editIndex.value] = { label, keys }
  else next.push({ label, keys })
  await persist(next)
}

async function remove() {
  await persist(custom.value.filter((_, i) => i !== editIndex.value))
}

onMounted(async () => {
  try {
    custom.value = (await host.api.get(`${PREFIX}/keys`)).data.keys || []
  } catch {
    // 读不到就只显示内置按键
  }
})
</script>

<style scoped>
.fkb-wrap { position: relative; flex-shrink: 0; }
.fkb { display: flex; align-items: center; gap: 0.25rem; overflow-x: auto; padding: 0.375rem 0.25rem; background: #262626; border-top: 1px solid #333; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
.fkb::-webkit-scrollbar { display: none; }
.fkb-key { flex-shrink: 0; min-width: 2.5rem; height: 2.25rem; padding: 0 0.5rem; border-radius: 0.375rem; border: 1px solid #404040; background: #333; color: #e5e5e5; font: 500 0.8125rem ui-monospace, monospace; cursor: pointer; touch-action: manipulation; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; }
.fkb-key:active { background: #4a4a4a; }
.fkb-wide { min-width: 3rem; }
.fkb-on { background: hsl(var(--primary)); border-color: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.fkb-sep { flex-shrink: 0; width: 1px; height: 1.5rem; background: #444; margin: 0 0.25rem; }
.fkb-custom { border-color: hsl(var(--primary) / 0.6); font-family: inherit; }
.fkb-add { color: #a3a3a3; }
.fkb-editor { position: absolute; left: 0.5rem; right: 0.5rem; bottom: calc(100% + 0.375rem); display: flex; flex-direction: column; gap: 0.5rem; padding: 0.75rem; border-radius: 0.625rem; background: #2a2a2a; border: 1px solid #444; color: #e5e5e5; box-shadow: 0 8px 24px rgb(0 0 0 / 0.4); z-index: 5; }
.fkb-row { display: flex; gap: 0.5rem; flex-wrap: wrap; }
.fkb-row input { flex: 1; min-width: 8rem; height: 2.25rem; border-radius: 0.375rem; border: 1px solid #4a4a4a; background: #1e1e1e; color: #e5e5e5; padding: 0 0.5rem; font-size: 0.8125rem; }
.fkb-seq { flex: 2 !important; font-family: ui-monospace, monospace; }
.fkb-help { font-size: 0.6875rem; line-height: 1.1rem; color: #a3a3a3; }
.fkb-error { font-size: 0.75rem; color: #f87171; }
.fkb-actions { align-items: center; }
.fkb-grow { flex: 1; }
.fkb-btn { height: 2rem; padding: 0 0.75rem; border-radius: 0.375rem; border: 1px solid #4a4a4a; background: #333; color: #e5e5e5; font-size: 0.8125rem; cursor: pointer; }
.fkb-btn:disabled { opacity: 0.5; }
.fkb-primary { background: hsl(var(--primary)); border-color: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.fkb-danger { color: #f87171; }
</style>
