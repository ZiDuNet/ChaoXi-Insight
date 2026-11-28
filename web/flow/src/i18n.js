import { computed, ref } from 'vue'
import messages from './i18nMessages'

const DEFAULT_LOCALE = 'zh-CN'
const flatMessages = new Map()

const flatten = (value, prefix = '') => {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    Object.entries(value).forEach(([key, child]) => {
      flatten(child, prefix ? `${prefix}.${key}` : key)
    })
    return
  }
  if (prefix) flatMessages.set(prefix, String(value ?? ''))
}

flatten(messages)

const normalizeLocale = (value) => {
  const locale = String(value || '').replace('_', '-')
  if (locale === 'zh' || locale === 'zh-CN' || locale === 'zh-Hans') return 'zh-CN'
  if (locale === 'en' || locale === 'en-US') return 'en-US'
  return DEFAULT_LOCALE
}

const storedLocale = typeof localStorage !== 'undefined'
  ? localStorage.getItem('cosmo.locale') || localStorage.getItem('language')
  : ''

export const currentLocale = ref(normalizeLocale(storedLocale))

const interpolate = (template, params = {}) =>
  template.replace(/\{(\w+)\}/g, (_, key) => (
    params[key] === undefined ? `{${key}}` : String(params[key])
  ))

export const t = (key, params = {}) => {
  // Track the locale ref so templates re-render when the locale changes.
  currentLocale.value
  const template = flatMessages.get(String(key))
  return template === undefined ? String(key) : interpolate(template, params)
}

// Minimal vue-i18n compatible surface used by the upstream resource helpers.
export const i18n = {
  global: {
    locale: currentLocale,
    te: (key) => flatMessages.has(String(key)),
    t
  }
}

export const localeColon = computed(() => (
  currentLocale.value === 'zh-CN' ? '：' : ': '
))

export const setLocale = (value) => {
  currentLocale.value = normalizeLocale(value)
  if (typeof localStorage !== 'undefined') {
    localStorage.setItem('cosmo.locale', currentLocale.value)
  }
}

export { messages }
