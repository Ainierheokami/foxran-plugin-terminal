import { SquareTerminal } from 'lucide-vue-next'
import TerminalPage from './views/TerminalPage.vue'
import TerminalSettings from './views/TerminalSettings.vue'
import { host } from './host'

host.registerPlugin({
  id: 'terminal',
  routes: [{ path: '/terminal', name: 'PluginTerminal', component: TerminalPage }],
  menus: [{ path: '/terminal', label: '终端', icon: SquareTerminal }],
  configEditors: [{ files: ['terminal.yaml', 'terminal.yml'], title: '交互终端', component: TerminalSettings }],
})
