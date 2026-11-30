import { SquareTerminal } from 'lucide-vue-next'
import TerminalPage from './views/TerminalPage.vue'
import TerminalSettings from './views/TerminalSettings.vue'
import { PREFIX, host } from './host'

host.registerPlugin({
  id: 'terminal',
  routes: [{ path: '/terminal', name: 'PluginTerminal', component: TerminalPage }],
  menus: [{ path: '/terminal', label: '终端', icon: SquareTerminal }],
  configEditors: [{ files: ['terminal.yaml', 'terminal.yml'], title: '交互终端', component: TerminalSettings }],
  // 任务面板里编程对话的“在网页终端打开”：在原来的位置以交互模式接着，键盘归你
  codingLaunchers: [
    {
      id: 'terminal',
      label: '在网页终端打开',
      title: '在网页终端里以交互模式接着这段对话（Claude Code / Codex / agy 自己的界面），期间 agent 不能往里发',
      async open(context: { sessionId: string; name: string }) {
        const res = await host.api.post(`${PREFIX}/sessions`, {
          coding_session_id: context.sessionId,
          coding_name: context.name,
        })
        return { path: `/terminal?id=${encodeURIComponent(res.data.id)}` }
      },
    },
  ],
})
