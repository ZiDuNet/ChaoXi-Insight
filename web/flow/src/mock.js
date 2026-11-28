// Sample data mirroring WORKFLOW_V2_EDGE_CONTRACT_CN.md. It is used when the
// edge API is still under development (?mock=1 or window.__EDGE_MOCK__ = true)
// and as a one-time fallback when a real request returns 404.

const action = (id, name, type, category, description, params) => ({
  id,
  actionName: name,
  actionUsage: 1,
  actionType: type,
  businessCategory: category,
  remark: description,
  inputParamConfig: JSON.stringify(params)
})

const field = (key, name, type, extra = {}) => ({
  key,
  name,
  type,
  defaultValue: '',
  description: '',
  failedTip: '',
  level: '1',
  regexpr: '',
  ...extra
})

const actions = [
  action('motion', '视频解码', 2, 'input', '读取摄像头视频流', [
    field('fps', '抽帧帧率', 'number', { defaultValue: '5' })
  ]),
  action('detect', '目标检测', 1, 'detect', '定位画面中的目标', [
    field('model', '检测模型', 'modelSelect_detector'),
    field('labels', '目标类别', 'labelsSelect', {
      options: [
        { name: '人', value: 'person' },
        { name: '车', value: 'vehicle' }
      ]
    })
  ]),
  action('zone_rule', '区域入侵', 2, 'rule', '判断目标是否进入区域', [
    field('region', '检测区域', 'select', { defaultValue: 'region-1' }),
    field('direction', '方向', 'select', {
      defaultValue: 'in',
      options: [
        { name: '进入', value: 'in' },
        { name: '离开', value: 'out' }
      ]
    })
  ]),
  action('vlm', '视觉大模型', 1, 'detect', '对目标图片进行语义判断', [
    field('model', '视觉模型', 'modelSelect_qwen3vl'),
    field('prompt', '判断问题', 'textarea')
  ]),
  action('condition', '条件判断', 2, 'rule', '按置信度或次数分支', [
    field('threshold', '置信度阈值', 'number', { defaultValue: '0.6' })
  ]),
  action('lookup', '知识库查询', 2, 'other', '查询外部知识库', [
    field('query', '查询内容', 'text')
  ]),
  action('knowledge', '知识检索', 2, 'other', '检索本地知识条目', [
    field('topk', '返回条数', 'number', { defaultValue: '3' })
  ]),
  action('count', '区域计数', 2, 'rule', '统计区域内目标数量', [
    field('max', '数量上限', 'number', { defaultValue: '10' })
  ]),
  action('output', '事件上报', 2, 'output', '生成告警事件', [
    field('level', '告警等级', 'select', {
      defaultValue: 'warning',
      options: [
        { name: '提示', value: 'info' },
        { name: '警告', value: 'warning' },
        { name: '严重', value: 'critical' }
      ]
    })
  ])
]

const models = [
  {
    atomicCode: 'yolov8n',
    atomicName: 'YOLOv8n 人员检测',
    modelType: 'detector',
    inputSizes: [{ width: 640, height: 640 }, { width: 960, height: 544 }],
    defaultInputSize: { width: 640, height: 640 },
    categories: '["person","vehicle"]',
    label: '["人","车"]'
  },
  {
    atomicCode: 'qwen3vl-2b',
    atomicName: 'Qwen3-VL 2B',
    modelType: 'qwen3vl',
    inputSizes: [{ width: 448, height: 448 }],
    defaultInputSize: { width: 448, height: 448 }
  },
  {
    atomicCode: 'laya-vl',
    atomicName: 'Laya-VL',
    modelType: 'laya_v',
    inputSizes: [],
    defaultInputSize: null
  }
]

const emptyWebConfig = () => ({
  labelList: [],
  labelFilterList: [],
  metaDataParams: [],
  atomic: {}
})

const flow = [
  {
    flowActionId: 'n-motion',
    preFlowActionId: '-1',
    actionId: 'motion',
    actionName: '视频解码',
    configObject: { params: [{ key: 'fps', value: '5' }], webConfig: emptyWebConfig() }
  },
  {
    flowActionId: 'n-detect',
    preFlowActionId: 'n-motion',
    actionId: 'detect',
    actionName: '目标检测',
    configObject: {
      params: [
        { key: 'model', value: 'yolov8n' },
        { key: 'labels', value: '["person"]' }
      ],
      webConfig: emptyWebConfig()
    }
  },
  {
    flowActionId: 'n-zone',
    preFlowActionId: 'n-detect',
    actionId: 'zone_rule',
    actionName: '区域入侵',
    configObject: {
      params: [
        { key: 'region', value: 'region-1' },
        { key: 'direction', value: 'in' }
      ],
      webConfig: emptyWebConfig()
    }
  },
  {
    flowActionId: 'n-count',
    preFlowActionId: 'n-zone',
    actionId: 'count',
    actionName: '区域计数',
    configObject: { params: [{ key: 'max', value: '10' }], webConfig: emptyWebConfig() }
  },
  {
    flowActionId: 'n-output',
    preFlowActionId: 'n-count',
    actionId: 'output',
    actionName: '事件上报',
    configObject: {
      params: [{ key: 'level', value: 'warning' }],
      webConfig: emptyWebConfig()
    }
  }
]

const metadata = {
  params: [
    {
      key: 'param.sensitivity',
      name: '灵敏度',
      moduleType: 'slider',
      defaultValue: '60',
      scopeMinValue: '1',
      scopeMaxValue: '100',
      level: 1,
      description: '数值越高越容易触发'
    },
    {
      key: 'param.reportInterval',
      name: '上报间隔（秒）',
      moduleType: 'number',
      defaultValue: '30',
      level: 1
    },
    {
      key: 'param.enableNight',
      name: '夜间增强',
      moduleType: 'switch',
      defaultValue: '0',
      level: 2
    }
  ],
  region: {
    heads: [
      {
        key: 'name',
        name: '区域名称',
        description: '用于区分同一流程中的多个区域',
        failedTip: '请输入区域名称',
        defaultValue: '',
        isColumn: true,
        type: 'text',
        regexpr: '/^\\S{1,32}$/',
        options: null,
        range: '',
        step: null
      }
    ],
    areasTitle: null
  },
  regionType: 'hexagon',
  scheduleSupport: true,
  enableShieldedRegion: false,
  schedule: {
    days: [1, 2, 3, 4, 5, 6, 7],
    start: '00:00',
    end: '23:59',
    sampleInterval: 5,
    channelIds: []
  }
}

const layout = {
  algorithmCode: 'demo-1',
  algorithmId: 'demo-1',
  algorithmName: '东门区域入侵（演示）',
  algorithmUsage: '1',
  algorithmCategory: '',
  remark: '后端 edge API 未就绪时使用的内置样例',
  algorithmProcessdata: JSON.stringify(flow),
  algorithmMetadata: JSON.stringify(metadata),
  atomicList: '[]'
}

const channels = [
  { id: 1, name: '东门-01', status: 'online', enabled: true },
  { id: 2, name: '东门-02', status: 'online', enabled: true },
  { id: 3, name: '仓库-01', status: 'offline', enabled: true }
]

let savedLayout = null
let warned = false

const envelope = (resData) => ({ resCode: 1, resMsg: [], resData })

export const shouldUseMock = (action, reason = {}) => {
  if (typeof window === 'undefined') return false
  const forced = window.__EDGE_MOCK__ === true ||
    new URLSearchParams(window.location.search).get('mock') === '1'
  if (forced) return true
  if (window.__EDGE_MOCK__ === false) return false
  const fallback = Boolean(reason?.notFound || reason?.networkError)
  if (fallback && !warned) {
    warned = true
    console.warn('[flow] /workflow/edge/api 不可用，已切换到内置演示数据')
    window.__EDGE_FLOW_MOCK_ACTIVE__ = true
  }
  return fallback
}

export const mockRequest = async (action, params = {}) => {
  window.__EDGE_FLOW_MOCK_ACTIVE__ = true
  switch (action) {
    case 'atomicActionList':
      return envelope({ list: actions })
    case 'atomicModelList':
      return envelope({ list: models })
    case 'algorithmLayoutList':
      return envelope({ list: [] })
    case 'algorithmLayoutDetail':
      return envelope(savedLayout || layout)
    case 'saveAlgorithmLayout':
      savedLayout = { ...layout, ...params }
      return envelope({ id: savedLayout.algorithmId || 'demo-1' })
    case 'getChannelList':
      return envelope({ list: channels, rows: channels })
    case 'syncAlgParamToTaskConfig':
      return envelope({})
    case 'exportSingleAlg':
      return envelope({ url: '' })
    case 'queryAudioFile':
      return envelope({ audioFileList: [] })
    case 'queryAudioDevice':
      return envelope({ audioDevList: [] })
    case 'queryFaceLibInfo':
      return envelope({ faceLibList: [] })
    case 'queryPersonLibInfo':
      return envelope({ personLibList: [] })
    default:
      return envelope({})
  }
}

export const mockActions = actions
export const mockLayout = layout
