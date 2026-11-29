# Accessibility and localisation

## WCAG 2.1 AA checks

`apps/ui/tests/36-accessibility.spec.ts` runs [axe-core](https://github.com/dequelabs/axe-core)'s
WCAG 2.0 and 2.1 A and AA rules on the sign-in page and ten main pages: Centrum, Log Explorer, Cases,
Detection Rules, Threat Intel, Entities, Dashboards, Alert Rules, Roles & Access and Account. It runs
with the rest of the Playwright suite in CI, and a serious or critical violation fails it.

The first run (2026-11-29) found violations on 7 of the 11 pages, all fixed:

| Violation | Where | Fix |
|---|---|---|
| Colour contrast (serious) | the tenant name under the logo, on every page | slate-400 instead of slate-500 on the dark background (about 7:1, was 3.8:1) |
| Buttons without a name (critical) | refresh buttons on Centrum widgets and the time selector; each rule's enable toggle (315 on the rules page); test, edit and delete rule; each dashboard's menu and favourite buttons; entity search | an `aria-label`; the toggles and favourites also expose their state with `aria-pressed`, the menu with `aria-expanded` |
| Selects without a name (critical) | service filter (logs), severity filter (rules), severity, type and status filters (alert rules), role member and grant pickers | an `aria-label` |

**Not covered yet.** Automated checks find roughly a third of WCAG issues. Keyboard-only navigation
and screen-reader use haven't been reviewed by a person, and pages outside the eleven above haven't
been scanned. A conformance statement needs both, so none is claimed.

## Localisation

The UI's shell is translated into German and French; English is the source and the fallback. That
covers the sidebar, the page titles in the header, and the sign-in page.

- **Catalogs.** The strings are in `apps/ui/lib/i18n/messages.ts`. A key missing from a catalog
  shows the English text, and a unit test checks every catalog has exactly the English keys.
- **Choosing a language.** The picker is under the user menu in the sidebar. The choice is kept in
  the browser. Without one, the browser's language is used if Logforge has it, otherwise English.
- **`<html lang>`** follows the language, so screen readers pronounce the text correctly.
- **Tests.** `tests/37-language.spec.ts` checks the picker, the reload and the browser language.

**Not translated yet:** the pages' own content (tables, forms, messages), the admin UI, API error
messages, emails and reports. Dates and numbers use the browser's own formatting. To translate more
of the UI, move a page's strings into the catalogs and wrap them in `t()` (`useI18n()` from
`@/lib/i18n`).
