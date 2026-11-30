<template>
  <div class="ftv-wrap">
    <div class="ftv">
      <div ref="box" class="ftv-box" @click="focus" />
      <div v-if="state !== 'live'" class="ftv-overlay">
        <span v-if="state === 'connecting'">正在连接…</span>
        <span v-else-if="state === 'closed'">连接断开，{{ retryIn }} 秒后重连</span>
        <span v-else-if="state === 'error'">{{ errorMessage }}</span>
      </div>
    </div>
    <KeyBar v-if="interactive && showKeys" :modifiers="modifiers" @key="pressKey" @sequence="pressSequence" @modifier="toggleModifier" />
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import { PREFIX, wsOrigin, wsProtocol, wsToken } from '../host'
import KeyBar from './KeyBar.vue'
import { ctrlChar, encodeKey, encodeSequence, splitMods } from '../keys'

const props = defineProps<{ terminalId: string; interactive: boolean; showKeys?: boolean }>()
const emit = defineEmits<{
  (e: 'title', title: string): void
  (e: 'exit', code: number | null): void
  (e: 'size', cols: number, rows: number): void
}>()

const box = ref<HTMLElement | null>(null)
const state = ref<'connecting' | 'live' | 'closed' | 'error'>('connecting')
const errorMessage = ref('')
const retryIn = ref(0)
// 按键栏的 Ctrl / Alt：按一下作用于下一个键或下一个输入的字符
const modifiers = reactive({ ctrl: false, alt: false })

let term: Terminal | null = null
let fit: FitAddon | null = null
let socket: WebSocket | null = null
let retryTimer: number | undefined
let countdown: number | undefined
let attempts = 0
let disposed = false
let exited = false

function createTerminal() {
  term = new Terminal({
    cols: 120,
    rows: 36,
    fontSize: 13,
    fontFamily: 'ui-monospace, "Cascadia Mono", "JetBrains Mono", Menlo, Consolas, "Noto Sans Mono CJK SC", monospace',
    scrollback: 5000,
    cursorBlink: true,
    convertEol: false,
    allowProposedApi: true,
    disableStdin: !props.interactive,
    theme: { background: '#1e1e1e', foreground: '#e5e5e5', cursor: '#e5e5e5', selectionBackground: '#3a5a8a' },
  })
  fit = new FitAddon()
  term.loadAddon(fit)
  term.open(box.value as HTMLElement)
  term.onData((data) => send({ type: 'input', data: applyModifiers(data) }))
  term.onBinary((data) => send({ type: 'input', data }))
}

function send(message: Record<string, unknown>) {
  if (!props.interactive && message.type === 'input') return
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message))
}

function applySize(cols: number, rows: number) {
  if (!term) return
  term.reset()
  if (term.cols !== cols || term.rows !== rows) term.resize(cols, rows)
  emit('size', cols, rows)
}

async function connect() {
  if (disposed) return
  state.value = 'connecting'
  let token = ''
  try {
    token = await wsToken()
  } catch {
    // 拿不到也试一下：服务端没开鉴权时不需要
  }
  const url = `${wsOrigin()}/api${PREFIX}/sessions/${encodeURIComponent(props.terminalId)}/ws`
  const ws = token ? new WebSocket(url, [wsProtocol(token)]) : new WebSocket(url)
  ws.binaryType = 'arraybuffer'
  socket = ws
  ws.onopen = () => {
    attempts = 0
    state.value = 'live'
    if (props.interactive) term?.focus()
  }
  ws.onmessage = (event) => {
    if (!term) return
    if (event.data instanceof ArrayBuffer) {
      term.write(new Uint8Array(event.data))
      return
    }
    let msg: any
    try {
      msg = JSON.parse(String(event.data))
    } catch {
      return
    }
    if (msg.type === 'init' || msg.type === 'reset') {
      applySize(msg.cols, msg.rows)
      if (msg.type === 'init') {
        emit('title', msg.title || '')
        if (msg.exited) markExited(msg.exit_code ?? null)
      }
    } else if (msg.type === 'title') {
      emit('title', msg.title || '')
    } else if (msg.type === 'exit') {
      markExited(msg.exit_code ?? null)
    } else if (msg.type === 'error') {
      errorMessage.value = msg.error || '连接失败'
      state.value = 'error'
    }
  }
  ws.onclose = (event) => {
    if (socket !== ws || disposed) return
    socket = null
    if (exited || state.value === 'error' || event.code === 4404) {
      if (state.value !== 'error' && !exited) {
        errorMessage.value = '终端已关闭'
        state.value = 'error'
      }
      return
    }
    if (event.code === 4401) {
      localStorage.removeItem('ws_token')
      localStorage.removeItem('ws_token_exp')
    }
    scheduleRetry()
  }
}

function markExited(code: number | null) {
  if (exited) return
  exited = true
  term?.write(`\r\n\x1b[0m\x1b[90m[程序已退出${code !== null ? `，退出码 ${code}` : ''}]\x1b[0m\r\n`)
  emit('exit', code)
}

function scheduleRetry() {
  attempts += 1
  const delay = Math.min(30, 2 ** Math.min(attempts, 5))
  retryIn.value = delay
  state.value = 'closed'
  window.clearInterval(countdown)
  countdown = window.setInterval(() => {
    retryIn.value = Math.max(0, retryIn.value - 1)
  }, 1000)
  window.clearTimeout(retryTimer)
  retryTimer = window.setTimeout(() => {
    window.clearInterval(countdown)
    connect()
  }, delay * 1000)
}

/** Typed text with the sticky Ctrl / Alt from the key bar applied to its first character. */
function applyModifiers(data: string): string {
  if (!modifiers.ctrl && !modifiers.alt) return data
  let out = data
  if (modifiers.ctrl && data.length >= 1) {
    const c = ctrlChar(data[0])
    if (c !== null) out = c + data.slice(1)
  }
  if (modifiers.alt) out = '\x1b' + out
  modifiers.ctrl = modifiers.alt = false
  return out
}

function appCursor(): boolean {
  return term?.modes.applicationCursorKeysMode ?? false
}

/** A built-in key-bar key ("Up", "C-c", "|"), with the sticky Ctrl / Alt added. */
function pressKey(name: string) {
  const { mods, key } = splitMods(name)
  mods.ctrl ||= modifiers.ctrl
  mods.alt ||= modifiers.alt
  modifiers.ctrl = modifiers.alt = false
  const bytes = encodeKey(key, mods, appCursor())
  if (bytes) send({ type: 'input', data: bytes })
  term?.focus()
}

/** A user-defined key: a whole sequence such as "C-b d". */
function pressSequence(sequence: string) {
  modifiers.ctrl = modifiers.alt = false
  const encoded = encodeSequence(sequence, appCursor())
  if ('bytes' in encoded) send({ type: 'input', data: encoded.bytes })
  term?.focus()
}

function toggleModifier(name: 'ctrl' | 'alt') {
  modifiers[name] = !modifiers[name]
  term?.focus()
}

/** Resize the PTY to what fits the panel (only while the operator holds the terminal). */
function fitToPanel() {
  const dims = fit?.proposeDimensions()
  if (dims && dims.cols > 0 && dims.rows > 0) {
    socket?.send(JSON.stringify({ type: 'resize', cols: dims.cols, rows: dims.rows }))
  }
  focus()
}

function focus() {
  if (props.interactive) term?.focus()
}

watch(() => props.interactive, (value) => {
  if (term) term.options.disableStdin = !value
  if (value) term?.focus()
})

onMounted(() => {
  createTerminal()
  connect()
})

onBeforeUnmount(() => {
  disposed = true
  window.clearTimeout(retryTimer)
  window.clearInterval(countdown)
  socket?.close()
  term?.dispose()
})

defineExpose({ fitToPanel, focus })
</script>

<style scoped>
.ftv-wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; border-radius: 0.5rem; overflow: hidden; background: #1e1e1e; }
.ftv { position: relative; flex: 1; min-height: 0; display: flex; overflow: auto; background: #1e1e1e; }
.ftv-box { flex: 1; min-width: 0; min-height: 0; padding: 0.5rem; }
.ftv-overlay { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: rgb(0 0 0 / 0.45); color: #e5e5e5; font-size: 0.8125rem; pointer-events: none; }
</style>
