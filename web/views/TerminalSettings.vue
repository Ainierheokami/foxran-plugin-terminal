<template>
  <div class="fts-page">
    <header class="fts-head">
      <div class="fts-head-text">
        <span class="fts-file">{{ currentFile || 'terminal.yaml' }}</span>
        <h3><SquareTerminal class="fts-icon" /> 交互终端</h3>
        <p>agent 的 terminal 工具和 WebUI“终端”页共用这些设置；保存后新开的终端生效。终端服务：{{ serviceRunning ? '运行中' : '未启动（第一次用到时启动）' }}。</p>
      </div>
      <div class="fts-head-actions">
        <slot name="header-actions" />
        <button class="fts-btn" :disabled="busy" @click="load"><RefreshCw class="fts-btn-icon" /> 刷新</button>
        <button class="fts-btn fts-btn-primary" :disabled="busy || !dirty" @click="save"><Save class="fts-btn-icon" /> 保存</button>
      </div>
    </header>

    <div v-if="error" class="fts-alert fts-alert-error">{{ error }}</div>
    <div v-else-if="message" class="fts-alert">{{ message }}</div>

    <div v-if="cfg" class="fts-sections">
      <AdapterFormSection index="01" title="审批" description="终端里能执行任意命令。审批按会话（项目）或 SSH 目标自己的审批模式来：完全访问从不问。" :icon="ShieldCheck">
        <label class="fts-wide"><span>审批方式</span>
          <select v-model="cfg.approval" @change="touch">
            <option value="open">开终端时问一次（逐项确认模式下每条提交的输入都问）</option>
            <option value="each_line">每次提交输入都按命令审批（只读命令在自动模式下直接放行）</option>
          </select>
          <small>{{ desc('approval') }}</small>
        </label>
      </AdapterFormSection>

      <AdapterFormSection index="02" title="编程工具" description="coding_agent 调用的 Claude Code、Codex、agy 怎么跑。" :icon="Bot">
        <label class="fts-switch fts-wide">
          <span><b>优先在交互终端里跑</b><small>开着时每一轮都敲进工具自己的界面（终端一直开着，下一轮接着用），中途的权限确认、选项 agent 能回答，你也能在“终端”页看着或接管；关掉则照旧用非交互模式在后台跑（claude -p、codex exec），更省但中途不能确认。通用驱动（plain）的工具总是后台跑。</small></span>
          <input v-model="cfg.coding_interactive" type="checkbox" @change="touch" />
        </label>
        <label>
          <span>一轮做完的判定（秒）</span>
          <input v-model.number="cfg.coding_settle_seconds" type="number" :min="range('coding_settle_seconds')[0]" :max="range('coding_settle_seconds')[1]" :disabled="!cfg.coding_interactive" @input="touch" />
          <small>{{ desc('coding_settle_seconds') }}（{{ range('coding_settle_seconds')[0] }}~{{ range('coding_settle_seconds')[1] }}）</small>
        </label>
      </AdapterFormSection>

      <AdapterFormSection index="03" title="终端" description="新开终端的大小、滚动历史和数量限制。" :icon="Monitor">
        <label v-for="f in numberFields" :key="f.key">
          <span>{{ f.label }}</span>
          <input v-model.number="cfg[f.key]" type="number" :min="range(f.key)[0]" :max="range(f.key)[1]" @input="touch" />
          <small>{{ desc(f.key) }}（{{ range(f.key)[0] }}~{{ range(f.key)[1] }}）</small>
        </label>
      </AdapterFormSection>

      <AdapterFormSection index="04" title="Shell" description="不指定程序时开的 shell；参数用空格分开。" :icon="TerminalIcon">
        <label class="fts-switch fts-wide">
          <span><b>装提示符钩子</b><small>{{ desc('shell_integration') }}。bash、zsh、PowerShell 支持；关掉后靠识别提示符判断命令结束，没有退出码。</small></span>
          <input v-model="cfg.shell_integration" type="checkbox" @change="touch" />
        </label>
        <label class="fts-wide"><span>Windows 宿主机</span><input v-model="shellWindows" @input="touch" /><small>{{ desc('shell_windows') }}，如 pwsh -NoLogo、cmd.exe</small></label>
        <label class="fts-wide"><span>Linux / WSL / SSH</span><input v-model="shellUnix" @input="touch" /><small>{{ desc('shell_unix') }}，如 bash -l、zsh -l</small></label>
      </AdapterFormSection>

      <div class="fts-foot">
        <button class="fts-btn" :disabled="busy" @click="resetDefaults"><RotateCcw class="fts-btn-icon" /> 恢复默认值</button>
      </div>
    </div>
    <div v-else-if="busy" class="fts-loading"><Loader2 class="fts-spin" /></div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Bot, Loader2, Monitor, RefreshCw, RotateCcw, Save, ShieldCheck, SquareTerminal, Terminal as TerminalIcon } from 'lucide-vue-next'
import { AdapterFormSection, PREFIX, errorText, host } from '../host'

defineProps<{ currentFile?: string }>()

const cfg = ref<Record<string, any> | null>(null)
const defaults = ref<Record<string, any>>({})
const descriptions = ref<Record<string, string>>({})
const ranges = ref<Record<string, [number, number]>>({})
const serviceRunning = ref(false)
const shellWindows = ref('')
const shellUnix = ref('')
const busy = ref(false)
const dirty = ref(false)
const error = ref('')
const message = ref('')

const numberFields = [
  { key: 'cols', label: '列数' },
  { key: 'rows', label: '行数' },
  { key: 'scrollback', label: '滚动历史行数' },
  { key: 'max_terminals_per_session', label: '每个会话最多几个终端' },
  { key: 'idle_close_minutes', label: '空闲自动关闭（分钟）' },
  { key: 'wait_idle_ms', label: '画面停下判定（毫秒）' },
  { key: 'max_wait_seconds', label: '单次最长等待（秒）' },
  { key: 'command_idle_seconds', label: '等命令结束时多久没动先回来（秒）' },
]

const desc = (key: string) => descriptions.value[key] || ''
const range = (key: string) => ranges.value[key] || [0, 0]

function apply(data: any) {
  cfg.value = { ...data.config }
  defaults.value = data.defaults || {}
  descriptions.value = data.descriptions || {}
  ranges.value = data.ranges || {}
  serviceRunning.value = Boolean(data.service_running)
  shellWindows.value = (data.config.shell_windows || []).join(' ')
  shellUnix.value = (data.config.shell_unix || []).join(' ')
  dirty.value = false
}

function touch() {
  dirty.value = true
  message.value = ''
}

async function load() {
  busy.value = true
  error.value = ''
  try {
    apply((await host.api.get(`${PREFIX}/config`)).data)
  } catch (err) {
    error.value = errorText(err)
  } finally {
    busy.value = false
  }
}

async function save() {
  if (!cfg.value) return
  busy.value = true
  error.value = ''
  const config = {
    ...cfg.value,
    shell_windows: shellWindows.value.trim().split(/\s+/).filter(Boolean),
    shell_unix: shellUnix.value.trim().split(/\s+/).filter(Boolean),
  }
  try {
    apply((await host.api.post(`${PREFIX}/config`, { config })).data)
    message.value = '已保存，新开的终端按新设置来。'
    host.ui.toast?.success('已保存')
  } catch (err) {
    error.value = errorText(err)
  } finally {
    busy.value = false
  }
}

function resetDefaults() {
  // 自定义按键是在按键栏上加的，恢复默认值时保留
  apply({ config: { ...defaults.value, custom_keys: cfg.value?.custom_keys || [] }, defaults: defaults.value, descriptions: descriptions.value, ranges: ranges.value, service_running: serviceRunning.value })
  dirty.value = true
}

onMounted(load)
defineExpose({ load, save })
</script>

<style scoped>
.fts-page { max-width: 64rem; width: 100%; margin: 0 auto; padding: 1.5rem; display: flex; flex-direction: column; gap: 1rem; color: hsl(var(--foreground)); }
@media (min-width: 768px) { .fts-page { padding: 2.5rem; overflow-y: auto; } }
.fts-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 0.75rem; }
.fts-head-text { display: flex; flex-direction: column; gap: 0.4rem; min-width: 0; }
.fts-head h3 { display: flex; align-items: center; gap: 0.5rem; margin: 0; font-size: 1.25rem; font-weight: 900; }
.fts-head p { margin: 0; font-size: 0.75rem; color: hsl(var(--muted-foreground)); }
.fts-icon { width: 1.25rem; height: 1.25rem; color: hsl(var(--primary)); }
.fts-file { width: fit-content; border-radius: 0.375rem; padding: 0.125rem 0.625rem; font-size: 0.75rem; font-weight: 600; background: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.fts-head-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
.fts-btn { display: inline-flex; align-items: center; gap: 0.375rem; height: 2.25rem; padding: 0 0.75rem; border-radius: 0.5rem; border: 1px solid hsl(var(--input)); background: hsl(var(--background)); color: hsl(var(--foreground)); font-size: 0.8125rem; cursor: pointer; }
.fts-btn:hover:not(:disabled) { background: hsl(var(--accent)); }
.fts-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.fts-btn-primary { border-color: transparent; background: hsl(var(--primary)); color: hsl(var(--primary-foreground)); }
.fts-btn-icon { width: 0.875rem; height: 0.875rem; }
.fts-alert { border-radius: 0.5rem; border: 1px solid hsl(var(--border)); background: hsl(var(--muted) / 0.4); padding: 0.625rem 0.875rem; font-size: 0.8125rem; }
.fts-alert-error { border-color: hsl(var(--destructive) / 0.5); background: hsl(var(--destructive) / 0.08); color: hsl(var(--destructive)); }
.fts-sections { display: flex; flex-direction: column; gap: 1.25rem; }
.fts-sections label { display: flex; flex-direction: column; gap: 0.375rem; min-width: 0; font-size: 0.8125rem; }
.fts-sections label > span { font-weight: 600; }
.fts-sections small { font-size: 0.75rem; line-height: 1.25rem; color: hsl(var(--muted-foreground)); }
.fts-wide { grid-column: 1 / -1; }
.fts-sections input, .fts-sections select { height: 2.25rem; width: 100%; box-sizing: border-box; border-radius: 0.5rem; border: 1px solid hsl(var(--input)); background: hsl(var(--background)); color: hsl(var(--foreground)); padding: 0 0.75rem; font-size: 0.8125rem; outline: none; }
.fts-sections input:focus, .fts-sections select:focus { border-color: hsl(var(--ring)); box-shadow: 0 0 0 2px hsl(var(--ring) / 0.2); }
.fts-switch { flex-direction: row !important; align-items: flex-start; justify-content: space-between; gap: 1rem !important; border: 1px solid hsl(var(--border)); border-radius: 0.75rem; padding: 0.75rem 0.875rem; cursor: pointer; }
.fts-switch > span { display: flex; flex-direction: column; gap: 0.25rem; font-weight: 400 !important; }
.fts-switch input { width: 1rem !important; height: 1rem !important; flex-shrink: 0; accent-color: hsl(var(--primary)); }
.fts-foot { display: flex; justify-content: flex-end; }
.fts-loading { display: flex; justify-content: center; padding: 3rem; }
.fts-spin { width: 1.5rem; height: 1.5rem; animation: fts-spin 1s linear infinite; }
@keyframes fts-spin { to { transform: rotate(360deg); } }
</style>
