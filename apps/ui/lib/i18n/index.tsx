'use client'

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { LOCALES, Locale, pickLocale, translate } from './messages'

export { LOCALES, LOCALE_NAMES } from './messages'
export type { Locale } from './messages'

const STORAGE_KEY = 'logforge.locale'

type I18n = { locale: Locale; setLocale: (l: Locale) => void; t: (key: string, fallback?: string) => string }

const I18nContext = createContext<I18n>({ locale: 'en', setLocale: () => {}, t: (k, f) => translate('en', k, f) })

/**
 * The viewer's language: what they chose (kept in this browser), else the browser's language when
 * Logforge has it, else English. `<html lang>` follows it, so screen readers pronounce the text right.
 */
export function I18nProvider({ children }: { children: React.ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>('en')

  useEffect(() => {
    let saved: string | null = null
    try {
      saved = window.localStorage.getItem(STORAGE_KEY)
    } catch {
      saved = null
    }
    const chosen = saved && (LOCALES as readonly string[]).includes(saved) ? (saved as Locale) : pickLocale(navigator.language)
    setLocaleState(chosen)
  }, [])

  useEffect(() => {
    document.documentElement.lang = locale
  }, [locale])

  const setLocale = useCallback((l: Locale) => {
    setLocaleState(l)
    try {
      window.localStorage.setItem(STORAGE_KEY, l)
    } catch {
      /* private mode: the choice lasts this page only */
    }
  }, [])

  const value = useMemo<I18n>(() => ({ locale, setLocale, t: (k, f) => translate(locale, k, f) }), [locale, setLocale])
  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>
}

export function useI18n(): I18n {
  return useContext(I18nContext)
}
