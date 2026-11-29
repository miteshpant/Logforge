import { describe, expect, it } from 'vitest'
import { CATALOGS, LOCALES, pickLocale, translate } from '../i18n/messages'

describe('UI string catalogs', () => {
  it('every locale has exactly the English keys, none empty', () => {
    const keys = Object.keys(CATALOGS.en).sort()
    for (const l of LOCALES) {
      expect(Object.keys(CATALOGS[l]).sort()).toEqual(keys)
      for (const k of keys) expect((CATALOGS[l] as Record<string, string>)[k].trim()).not.toBe('')
    }
  })

  it('falls back to English, then to the given text', () => {
    expect(translate('de', 'nav./security/cases')).toBe('Fälle')
    expect(translate('fr', 'no.such.key', 'Plain')).toBe('Plain')
    expect(translate('de', 'no.such.key')).toBe('no.such.key')
  })

  it('picks a supported language from the browser tag', () => {
    expect(pickLocale('de-AT')).toBe('de')
    expect(pickLocale('fr')).toBe('fr')
    expect(pickLocale('ja-JP')).toBe('en')
    expect(pickLocale(undefined)).toBe('en')
  })
})
