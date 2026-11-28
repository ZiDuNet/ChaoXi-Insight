import { createApp } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import './styles/app.scss'
import ArrangeDetail from './views/gam/countManagement/arrangeDetail/index.vue'
import { createApi } from './api'

const root = document.getElementById('flow-editor-root')

if (root) {
  const params = new URLSearchParams(window.location.search)
  const workflowId = params.get('id') || root.dataset.workflow || ''
  const api = createApi()
  const app = createApp(ArrangeDetail)

  app.use(ElementPlus, { locale: zhCn })
  app.config.globalProperties.$API = api
  app.provide('$API', api)
  app.provide('flowAlgorithmId', workflowId)
  app.mount(root)
}
