import axios from 'axios'
import { mockRequest, shouldUseMock } from './mock'

const READ_ACTIONS = new Set([
  'atomicActionList',
  'atomicModelList',
  'algorithmLayoutList',
  'algorithmLayoutDetail',
  'getChannelList',
  'queryAudioFile',
  'queryAudioDevice',
  'queryFaceLibInfo',
  'queryPersonLibInfo'
])

const ERROR_TEXT = '流程编排接口请求失败'

const readCookie = (name) => {
  const match = document.cookie.match(new RegExp(`(?:^|;\\s*)${name}=([^;]*)`))
  return match ? decodeURIComponent(match[1]) : ''
}

const errorMessage = (payload) => {
  const messages = Array.isArray(payload?.resMsg) ? payload.resMsg : [payload?.resMsg]
  const text = messages
    .map((item) => (typeof item === 'string' ? item : item?.msgText || item?.message || ''))
    .filter(Boolean)
    .join('；')
  return text || ERROR_TEXT
}

const encodeGet = (action, params) => {
  const query = new URLSearchParams({ action })
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value === undefined || value === null || value === '') return
    query.set(key, typeof value === 'object' ? JSON.stringify(value) : String(value))
  })
  return `/workflow/edge/api?${query.toString()}`
}

const normalizeResponse = (action, payload) => {
  if (!payload || typeof payload !== 'object' || !('resCode' in payload)) {
    throw new Error(`${ERROR_TEXT}（${action}）`)
  }
  if (Number(payload.resCode) !== 1) throw new Error(errorMessage(payload))
  const resData = payload.resData || {}

  if (action === 'getChannelList') {
    const rows = (resData.rows || resData.list || []).map((channel) => ({
      ...channel,
      videoChannelId: channel.videoChannelId ?? channel.id,
      channelName: channel.channelName ?? channel.name,
      taskList: Array.isArray(channel.taskList) ? channel.taskList : []
    }))
    return { ...payload, resData: { ...resData, rows, list: rows } }
  }
  if (action === 'queryAudioFile') {
    return { ...payload, resData: { ...resData, audioFileList: resData.audioFileList || resData.list || [] } }
  }
  if (action === 'queryAudioDevice') {
    return { ...payload, resData: { ...resData, audioDevList: resData.audioDevList || resData.list || [] } }
  }
  if (action === 'queryFaceLibInfo') {
    return { ...payload, resData: { ...resData, faceLibList: resData.faceLibList || resData.list || [] } }
  }
  if (action === 'queryPersonLibInfo') {
    return { ...payload, resData: { ...resData, personLibList: resData.personLibList || resData.list || [] } }
  }
  return payload
}

const request = async (action, params = {}) => {
  if (shouldUseMock(action)) return normalizeResponse(action, await mockRequest(action, params))

  const method = READ_ACTIONS.has(action) ? 'GET' : 'POST'
  const url = method === 'GET' ? encodeGet(action, params) : `/workflow/edge/api?action=${encodeURIComponent(action)}`
  const headers = { Accept: 'application/json' }
  if (method === 'POST') {
    headers['Content-Type'] = 'application/json'
    const csrf = readCookie('csrftoken')
    if (csrf) headers['X-CSRFToken'] = csrf
  }

  let response
  try {
    response = await axios.request({
      url,
      method,
      data: method === 'POST' ? params : undefined,
      headers,
      withCredentials: true,
      validateStatus: () => true
    })
  } catch (error) {
    if (shouldUseMock(action, { networkError: true })) {
      return normalizeResponse(action, await mockRequest(action, params))
    }
    throw new Error(`${ERROR_TEXT}（${action}）`)
  }

  if (response.status === 401 || response.status === 403) {
    throw new Error('登录状态已失效，请重新登录')
  }
  if (response.status === 404 && shouldUseMock(action, { notFound: true })) {
    return normalizeResponse(action, await mockRequest(action, params))
  }
  if (response.status < 200 || response.status >= 300) {
    throw new Error(`${ERROR_TEXT}（${action}: HTTP ${response.status}）`)
  }
  try {
    return normalizeResponse(action, response.data)
  } catch (error) {
    if (shouldUseMock(action, { notFound: true })) {
      return normalizeResponse(action, await mockRequest(action, params))
    }
    throw error
  }
}

export const createApi = () => {
  const api = {
    atomicActionList: (params) => request('atomicActionList', params),
    atomicModelList: (params) => request('atomicModelList', params),
    algorithmLayoutList: (params) => request('algorithmLayoutList', params),
    algorithmLayoutDetail: (params) => request('algorithmLayoutDetail', params),
    saveAlgorithmLayout: (params) => request('saveAlgorithmLayout', params),
    getChannelList: (params) => request('getChannelList', params),
    syncAlgParamToTaskConfig: (params) => request('syncAlgParamToTaskConfig', params),
    exportSingleAlg: (params) => request('exportSingleAlg', params),
    queryAudioFile: (params) => request('queryAudioFile', params),
    queryAudioDevice: (params) => request('queryAudioDevice', params),
    // Library pickers are part of DynamicForm even though the edge contract
    // currently has no library endpoint. Keep them as empty lists.
    queryFaceLibInfo: (params) => request('queryFaceLibInfo', params),
    queryPersonLibInfo: (params) => request('queryPersonLibInfo', params)
  }
  return api
}

export default createApi()
