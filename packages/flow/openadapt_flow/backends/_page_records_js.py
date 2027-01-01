"""The one script that reads records from a page (``PlaywrightBackend.read_page_records``).

It only reads: it calls no page function, dispatches no event and changes
nothing. Everything is read in one evaluation, so the rows, the total and the
page checks are of the same instant.
"""

PAGE_RECORDS_JS = r"""
(plan) => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim()
  const seen = e => e.checkVisibility({checkVisibilityCSS: true, checkOpacity: true})
  const fail = (error, field) => ({state: 'error', error, field: field || null})
  const CONTROLS = 'input:not([type=hidden]),select,textarea'

  // What a person sees for this element: its text, or its one control's value.
  // innerText of an element that is not displayed is its raw text, so ask first.
  const struckText = el => [el, ...el.querySelectorAll('*')].some(e =>
      seen(e) && getComputedStyle(e).textDecorationLine.includes('line-through') &&
      norm(e.innerText)) || !!el.closest('del,s,strike')
  const shown = el => {
    if (!seen(el)) return {error: 'not_displayed'}
    const controls = [...(el.matches(CONTROLS) ? [el] : el.querySelectorAll(CONTROLS))].filter(seen)
    if (controls.length > 1) return {error: 'several_controls'}
    const struck = struckText(el)
    if (!controls.length) return {text: el.innerText, struck}
    const c = controls[0]
    if (c.type === 'password') return {error: 'password_field'}
    if (c.tagName === 'SELECT') {
      if (c.selectedOptions.length > 1) return {error: 'several_controls'}
      return {text: c.selectedOptions[0]?.label || '', struck}
    }
    if (c.type === 'checkbox' || c.type === 'radio') return {text: c.checked ? 'checked' : 'unchecked', struck}
    return {text: c.value, struck}
  }

  const labelled = (row, label) => {
    const wanted = norm(label).replace(/\s*:$/, '')
    const own = e => norm(e.innerText).replace(/\s*:$/, '') === wanted
    const found = [...row.querySelectorAll('label,dt,th,td,span,b,strong,div,p')].filter(e =>
      seen(e) && own(e) && ![...e.children].some(c => seen(c) && own(c)))
    if (found.length > 1) return {error: 'label_ambiguous'}
    if (!found.length) return {text: null}
    const e = found[0]
    let value = e.tagName === 'LABEL' ? e.control : null
    for (let at = e; !value && at !== row && at; at = at.parentElement) {
      value = at.nextElementSibling
      // Climb only out of wrappers that hold nothing but the label.
      if (!value && norm(at.parentElement?.innerText).replace(/\s*:$/, '') !== wanted) break
    }
    if (!value || !row.contains(value) || !seen(value)) return {text: null}
    return shown(value)
  }

  const bySelector = (row, source) => {
    let found
    try {
      found = source.selector === ':scope' ? [row] : [...row.querySelectorAll(source.selector)]
    } catch (e) { return {error: 'bad_selector'} }
    if (!source.attribute) found = found.filter(seen)
    if (found.length > 1) return {error: 'selector_ambiguous'}
    if (found[0]?.type === 'password') return {error: 'password_field'}
    if (!found.length) return {text: null}
    return source.attribute ? {text: found[0].getAttribute(source.attribute), struck: struckText(found[0])} : shown(found[0])
  }

  if ([...document.querySelectorAll('[aria-busy="true"]')].some(seen)) return fail('page_busy')

  const texts = selector => {
    try { return [...document.querySelectorAll(selector)].filter(seen).map(e => e.matches(CONTROLS) ? shown(e).text ?? '' : e.innerText) }
    catch (e) { return null }
  }
  const checkTexts = selector => {
    try {
      const found = [...document.querySelectorAll(selector)].filter(seen)
      if (found.some(struckText)) return null
      return texts(selector)
    } catch (e) { return null }
  }
  const checks = plan.checks.map(checkTexts)
  const total = plan.total ? texts(plan.total) : null
  const saysEmpty = el => !!plan.empty_text && seen(el) && !struckText(el) &&
    (el.innerText || '').split('\n').some(line => norm(line) === norm(plan.empty_text))
  let empty = false
  if (plan.empty_selector) {
    let markers
    try { markers = [...document.querySelectorAll(plan.empty_selector)].filter(seen) }
    catch (e) { return fail('bad_selector') }
    if (markers.length > 1) return fail('selector_ambiguous')
    if (markers.some(el => el === document.body || el === document.documentElement)) return fail('bad_selector')
    empty = markers.length === 1 && saysEmpty(markers[0])
  }
  const fields = Object.entries(plan.sources)
  const rows = []
  const extra = []
  let hidden = 0

  if (plan.rows === 'table') {
    const wanted = fields.filter(([, s]) => s.column).map(([, s]) => norm(s.column))
    const headings = row => [...row.cells].map(c => seen(c) ? norm(c.innerText) : '')
    const matches = []
    let repeated = false
    for (const table of document.querySelectorAll('table')) {
      if (!seen(table)) continue
      for (const head of table.rows) {
        const names = headings(head)
        if (!wanted.every(w => names.includes(w))) continue
        if (wanted.some(w => names.filter(n => n === w).length > 1)) { repeated = true; break }
        matches.push([table, head])
        break
      }
    }
    if (repeated) return fail('heading_repeated')
    if (matches.length > 1) return fail('table_ambiguous')
    // An empty list may have no table. The reader checks that the page says so.
    if (!matches.length) return {state: 'ok', rows, hidden, checks, total, empty, extra, missing: true}
    const [table, head] = matches[0]
    // Backward compatible unscoped text can only describe this very table.
    // A detached empty marker must have its own explicit selector.
    if (!plan.empty_selector) empty = saysEmpty(table)
    if ([...head.cells].some(c => c.colSpan > 1 || c.rowSpan > 1)) return fail('merged_heading')
    const at = new Map(headings(head).map((name, i) => [name, i]))
    const width = head.cells.length
    const detail = fields.some(([, s]) => s.detail_row)
    let last = null
    for (const row of [...table.rows].slice([...table.rows].indexOf(head) + 1)) {
      if (row.parentElement.tagName === 'TFOOT') { last = null; continue }
      if (!seen(row)) { hidden++; last = null; continue }
      const cells = [...row.cells]
      if (cells.some(c => c.rowSpan > 1)) return fail('merged_cells')
      if (cells.length !== width || cells.some(c => c.colSpan > 1)) {
        const text = norm(row.innerText)
        if (!text) { last = null; continue }
        if (empty && text === norm(plan.empty_text)) { last = null; continue }
        // A detail belongs only to the immediately preceding physical row
        // in the same row group: hidden/blank/extra rows break association.
        if (!detail || !last || last.element !== row.previousElementSibling) {
          extra.push(text); last = null; continue
        }
        for (const [name, s] of fields) if (s.detail_row) last.values[name] = s.attribute ? {text: row.getAttribute(s.attribute), struck: struckText(row)} : shown(row)
        last.detail_text = text
        last = null
        continue
      }
      const values = {}
      for (const [name, s] of fields) {
        if (s.detail_row) values[name] = {text: null}
        else values[name] = s.column ? shown(cells[at.get(norm(s.column))]) : bySelector(row, s)
      }
      last = {values, element: row}
      rows.push(last)
      if (rows.length > plan.max_rows) return fail('too_many_rows')
    }
  } else {
    let found
    try { found = plan.row_selector ? [...document.querySelectorAll(plan.row_selector)] : [document.body] }
    catch (e) { return fail('bad_selector') }
    const visible = found.filter(e => e && seen(e))
    hidden = found.length - visible.length
    if (visible.some(e => visible.some(o => o !== e && o.contains(e)))) return fail('rows_nested')
    if (plan.rows === 'single' && visible.length !== 1) return fail(visible.length ? 'record_ambiguous' : 'record_not_found')
    if (visible.length > plan.max_rows) return fail('too_many_rows')
    for (const row of visible) {
      const values = {}
      for (const [name, s] of fields) values[name] = s.label ? labelled(row, s.label) : bySelector(row, s)
      rows.push({values})
    }
  }
  for (const row of rows) for (const [name, v] of Object.entries(row.values)) if (v.error) return fail(v.error, name)
  return {state: 'ok', rows: rows.map(r => r.values), detail_texts: rows.map(r => r.detail_text || null), hidden, checks, total, empty, extra}
}
"""
