<template>
  <div class="ftp">
    <aside :class="['ftp-side', selected && 'ftp-side-hidden-mobile']">
      <div class="ftp-side-head">
        <h3><SquareTerminal class="ftp-icon" /> 终端</h3>
        <button class="ftp-btn ftp-btn-primary" @click="openForm"><Plus class="ftp-btn-icon" /> 新建</button>
      </div>
      <p class="ftp-hint">agent 开的终端和你开的都在这里。看的时候只读，点“接管”后键盘归你，agent 暂时不能输入。</p>

      <form v-if="showForm" class="ftp-form" @submit.prevent="create">
        <label><span>位置</span>
          <select v-model="form.place">
            <option v-for="p in places" :key="p.kind + ':' + p.name" :value="p.kind + ':' + p.name">{{ p.label }}{{ p.path ? ` · ${p.path}` : '' }}</option>
          </select>
        </label>
        <label><span>目录（可空）</span><input v-model="form.cwd" placeholder="不填用默认目录" /></label>
        <label><span>程序（可空）</span><input v-model="form.command" placeholder="不填开 shell，如 htop、claude" /></label>
        <label><span>名字（可空）</span><input v-model="form.title" maxlength="40" /></label>
        <label><span>交给会话（可空）</span><input v-model="form.session_id" placeholder="会话 ID，填了那个会话的 agent 也能用" /></label>
        <div class="ftp-form-actions">
          <button type="button" class="ftp-btn" @click="showForm = false">取消</button>
          <button type="submit" class="ftp-btn ftp-btn-primary" :disabled="busy">打开</button>
        </div>
      </form>

      <div v-if="error" class="ftp-alert">{{ error }}</div>
      <div class="ftp-list">
        <div v-if="!terminals.length" class="ftp-empty">{{ running ? '没有开着的终端' : '终端服务还没启动（agent 或你第一次开终端时启动）' }}</div>
        <button
          v-for="t in terminals"
          :key="t.id"
          :class="['ftp-item', selectedId === t.id && 'ftp-item-active']"
          @click="select(t.id)"
        >
          <span :class="['ftp-dot', t.exited ? 'ftp-dot-off' : t.meta.held_by ? 'ftp-dot-held' : 'ftp-dot-on']" />
          <span class="ftp-item-main">
            <b>{{ t.meta.name || t.meta.command || t.meta.shell || t.argv[0] }}</b>
            <small>{{ t.meta.place }} · {{ t.id }}{{ t.meta.opened_by === 'agent' ? ' · agent 开的' : '' }}</small>
            <small v-if="t.meta.session_id" class="ftp-mono">会话 {{ t.meta.session_id }}</small>
          </span>
          <span class="ftp-item-state">{{ stateText(t) }}</span>
        </button>
      </div>
    </aside>

    <section class="ftp-main">
      <template v-if="selected">
        <header class="ftp-bar">
          <button class="ftp-btn ftp-back" @click="selectedId = ''"><ChevronLeft class="ftp-btn-icon" /></button>
          <div class="ftp-bar-text">
            <b>{{ selected.meta.name || selected.meta.command || selected.meta.shell }}</b>
            <small>{{ selected.meta.place }} · {{ selected.meta.cwd || selected.cwd }} · {{ size }}{{ title ? ` · ${title}` : '' }}</small>
          </div>
          <div class="ftp-bar-actions">
            <button
              v-if="!selected.exited"
              :class="['ftp-btn', held && 'ftp-btn-primary']"
              :title="held ? '放开后 agent 可以继续输入' : '接管后键盘归你，agent 暂时不能输入'"
              @click="toggleHold"
            >
              <Hand class="ftp-btn-icon" /> {{ held ? '放开' : '接管' }}
            </button>
            <button v-if="held && !selected.exited" :class="['ftp-btn', showKeys && 'ftp-btn-on']" title="显示/隐藏特殊按键（Esc、Ctrl、方向键等）" @click="toggleKeys">
              <Keyboard class="ftp-btn-icon" /> 按键
            </button>
            <button v-if="held && !selected.exited" class="ftp-btn" title="把终端大小调成正好填满这块区域" @click="view?.fitToPanel()">
              <Maximize2 class="ftp-btn-icon" /> 适应窗口
            </button>
            <button class="ftp-btn ftp-btn-danger" @click="closeTerminal"><X class="ftp-btn-icon" /> 关闭</button>
          </div>
        </header>
        <div v-if="selected.meta.held_by" class="ftp-held">你正在接管：键盘输入直接进终端，agent 现在不能输入。</div>
        <div v-else-if="!selected.exited" class="ftp-watch">只读观看中。要自己操作请点“接管”。</div>
        <TerminalView
          :key="selected.id"
          ref="view"
          :terminal-id="selected.id"
          :interactive="held && !selected.exited"
          :show-keys="showKeys"
          @title="title = $event"
          @size="(c: number, r: number) => (size = `${c}×${r}`)"
          @exit="refresh"
        />
      </template>
      <div v-else class="ftp-placeholder">
        <SquareTerminal class="ftp-placeholder-icon" />
        <p>选择左边的终端查看实时画面</p>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ChevronLeft, Hand, Keyboard, Maximize2, Plus, SquareTerminal, X } from 'lucide-vue-next'
import TerminalView from './TerminalView.vue'
import { PREFIX, errorText, host, type TerminalInfo } from '../host'

type Place = { kind: string; name: string; label: string; path?: string }

const terminals = ref<TerminalInfo[]>([])
const running = ref(false)
const selectedId = ref('')
const error = ref('')
const busy = ref(false)
const showForm = ref(false)
const places = ref<Place[]>([])
const title = ref('')
const size = ref('')
const view = ref<InstanceType<typeof TerminalView> | null>(null)
const form = reactive({ place: 'host:', cwd: '', command: '', title: '', session_id: '' })
let timer: number | undefined

// 特殊按键栏：触屏设备默认打开，选择记在本机
const KEYS_PREF = 'foxran_terminal_keybar'
const savedKeys = localStorage.getItem(KEYS_PREF)
const showKeys = ref(savedKeys !== null ? savedKeys === '1' : window.matchMedia?.('(pointer: coarse)').matches ?? false)

function toggleKeys() {
  showKeys.value = !showKeys.value
  localStorage.setItem(KEYS_PREF, showKeys.value ? '1' : '0')
}

const selected = computed(() => terminals.value.find((t) => t.id === selectedId.value) || null)
const held = computed(() => Boolean(selected.value?.meta?.held_by))

function stateText(t: TerminalInfo): string {
  if (t.exited) return `已退出${t.exit_code !== null ? ` ${t.exit_code}` : ''}`
  if (t.meta.held_by) return '接管中'
  const idle = Math.max(0, Date.now() - (t.last_change_at || t.created_at)) / 1000
  if (idle < 5) return '有输出'
  if (idle < 60) return `${Math.round(idle)} 秒前`
  if (idle < 3600) return `${Math.round(idle / 60)} 分钟前`
  return `${Math.round(idle / 3600)} 小时前`
}

async function refresh() {
  try {
    const res = await host.api.get(`${PREFIX}/sessions`)
    running.value = Boolean(res.data.running)
    terminals.value = res.data.sessions || []
    error.value = ''
    if (selectedId.value && !terminals.value.some((t) => t.id === selectedId.value)) selectedId.value = ''
  } catch (err) {
    error.value = errorText(err)
  }
}

function select(id: string) {
  selectedId.value = id
  title.value = ''
  size.value = ''
}

async function openForm() {
  showForm.value = !showForm.value
  if (showForm.value && !places.value.length) {
    try {
      places.value = (await host.api.get(`${PREFIX}/places`)).data.places || []
    } catch (err) {
      error.value = errorText(err)
    }
  }
}

async function create() {
  busy.value = true
  const [kind, ...rest] = form.place.split(':')
  try {
    const res = await host.api.post(`${PREFIX}/sessions`, {
      kind, name: rest.join(':'), cwd: form.cwd, command: form.command, title: form.title, session_id: form.session_id,
    })
    const id = res.data.id as string
    // 自己开、没交给会话的终端：直接接管，键盘归你
    if (!form.session_id.trim()) await host.api.post(`${PREFIX}/sessions/${id}/meta`, { held: true })
    showForm.value = false
    Object.assign(form, { cwd: '', command: '', title: '', session_id: '' })
    await refresh()
    select(id)
  } catch (err) {
    host.ui.toast?.error(errorText(err))
  } finally {
    busy.value = false
  }
}

async function toggleHold() {
  if (!selected.value) return
  try {
    await host.api.post(`${PREFIX}/sessions/${selected.value.id}/meta`, { held: !held.value })
    await refresh()
    if (held.value) view.value?.focus()
  } catch (err) {
    host.ui.toast?.error(errorText(err))
  }
}

async function closeTerminal() {
  const t = selected.value
  if (!t) return
  const ok = t.exited || (await (host.ui.confirm?.(`关闭终端 ${t.id}？里面的程序会被结束。`, '关闭终端') ?? Promise.resolve(window.confirm('关闭终端？'))))
  if (!ok) return
  try {
    await host.api.delete(`${PREFIX}/sessions/${t.id}`)
    selectedId.value = ''
    await refresh()
  } catch (err) {
    host.ui.toast?.error(errorText(err))
  }
}

onMounted(() => {
  // 从任务面板“在网页终端打开”跳过来时带着 ?id=
  const wanted = new URLSearchParams(location.search).get('id')
  if (wanted) select(wanted)
  refresh()
  timer = window.setInterval(refresh, 3000)
})

onBeforeUnmount(() => window.clearInterval(timer))
</script>

<style scoped>
.ftp { display: flex; gap: 1rem; height: calc(100vh - 8rem); min-height: 24rem; color: hsl(var(--foreground)); }
.ftp-side { width: 20rem; flex-shrink: 0; display: flex; flex-direction: column; gap: 0.75rem; min-height: 0; }
.ftp-side-head { display: flex; align-items: center; justify-content: space-between; }
.ftp-side-head h3 { display: flex; align-items: center; gap: 0.5rem; margin: 0; font-size: 1.25rem; font-weight: 900; }
.ftp-icon { width: 1.25rem; height: 1.25rem; color: hsl(var(--primary)); }
.ftp-hint { margin: 0; font-size: 0.75rem; color: hsl(var(--muted-foreground)); line-height: 1.25rem; }
.ftp-btn { display: inline-flex; align-items: center; gap: 0.375rem; height: 2rem; padding: 0 0.625rem; border-radius: 0.5rem; border: 1px solid hsl(var(--input)); background: hsl(var(--background)); color: hsl(var(--foreground)); font-size: 0.8125rem; cursor: pointer; white-space: nowrap; }
.ftp-btn:hover:not(:disabled) { background: hsl(var(--accent)); }
.ftp-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.ftp-btn-primary { border-color: transparent; background: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.ftp-btn-primary:hover:not(:disabled) { background: hsl(var(--primary) / 0.9); }
.ftp-btn-on { border-color: hsl(var(--primary)); color: hsl(var(--primary)); }
.ftp-btn-danger:hover:not(:disabled) { color: hsl(var(--destructive)); border-color: hsl(var(--destructive) / 0.5); }
.ftp-btn-icon { width: 0.875rem; height: 0.875rem; }
.ftp-form { display: flex; flex-direction: column; gap: 0.5rem; border: 1px solid hsl(var(--border)); border-radius: 0.75rem; padding: 0.75rem; background: hsl(var(--muted) / 0.2); }
.ftp-form label { display: flex; flex-direction: column; gap: 0.25rem; font-size: 0.75rem; font-weight: 600; }
.ftp-form input, .ftp-form select { height: 2rem; border-radius: 0.5rem; border: 1px solid hsl(var(--input)); background: hsl(var(--background)); color: hsl(var(--foreground)); padding: 0 0.5rem; font-size: 0.8125rem; font-weight: 400; }
.ftp-form-actions { display: flex; justify-content: flex-end; gap: 0.5rem; }
.ftp-alert { border-radius: 0.5rem; border: 1px solid hsl(var(--destructive) / 0.5); background: hsl(var(--destructive) / 0.08); color: hsl(var(--destructive)); padding: 0.5rem 0.75rem; font-size: 0.75rem; }
.ftp-list { display: flex; flex-direction: column; gap: 0.375rem; overflow-y: auto; min-height: 0; }
.ftp-empty { font-size: 0.8125rem; color: hsl(var(--muted-foreground)); padding: 1rem 0.25rem; }
.ftp-item { display: flex; align-items: flex-start; gap: 0.625rem; text-align: left; border: 1px solid hsl(var(--border)); border-radius: 0.625rem; padding: 0.625rem 0.75rem; background: hsl(var(--background)); color: inherit; cursor: pointer; }
.ftp-item:hover { background: hsl(var(--accent) / 0.6); }
.ftp-item-active { border-color: hsl(var(--primary)); background: hsl(var(--primary) / 0.06); }
.ftp-item-main { display: flex; flex-direction: column; gap: 0.125rem; min-width: 0; flex: 1; }
.ftp-item-main b { font-size: 0.8125rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ftp-item-main small { font-size: 0.6875rem; color: hsl(var(--muted-foreground)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ftp-mono { font-family: ui-monospace, monospace; }
.ftp-item-state { font-size: 0.6875rem; color: hsl(var(--muted-foreground)); white-space: nowrap; }
.ftp-dot { width: 0.5rem; height: 0.5rem; border-radius: 999px; margin-top: 0.375rem; flex-shrink: 0; }
.ftp-dot-on { background: #22c55e; }
.ftp-dot-held { background: hsl(var(--primary)); }
.ftp-dot-off { background: hsl(var(--muted-foreground) / 0.5); }
.ftp-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 0.5rem; min-height: 0; }
.ftp-bar { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
.ftp-bar-text { display: flex; flex-direction: column; min-width: 0; flex: 1; }
.ftp-bar-text b { font-size: 0.9375rem; }
.ftp-bar-text small { font-size: 0.75rem; color: hsl(var(--muted-foreground)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ftp-bar-actions { display: flex; gap: 0.5rem; flex-wrap: wrap; }
.ftp-held, .ftp-watch { font-size: 0.75rem; border-radius: 0.5rem; padding: 0.375rem 0.625rem; }
.ftp-held { background: hsl(var(--primary) / 0.1); color: hsl(var(--primary)); }
.ftp-watch { background: hsl(var(--muted) / 0.4); color: hsl(var(--muted-foreground)); }
.ftp-placeholder { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 0.5rem; border: 1px dashed hsl(var(--border)); border-radius: 0.75rem; color: hsl(var(--muted-foreground)); font-size: 0.8125rem; }
.ftp-placeholder-icon { width: 2rem; height: 2rem; opacity: 0.5; }
.ftp-back { display: none; }
@media (max-width: 767px) {
  .ftp { height: calc(100vh - 6rem); }
  .ftp-side { width: 100%; }
  .ftp-side-hidden-mobile { display: none; }
  .ftp-main { display: none; }
  .ftp-side-hidden-mobile + .ftp-main { display: flex; }
  .ftp-back { display: inline-flex; }
}
</style>
