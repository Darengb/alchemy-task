// Title search for the app bar: an icon that opens a search field, with results listed under it.
import React from 'react'
import * as D from './lib/dates.js'
import { describeError } from './api.js'
import { AreaDot, Icon, IconButton, Spinner, cx } from './ui.jsx'

const DEBOUNCE_MS = 160

/**
 * Searches task titles across every task (open first). Picking a result opens that task.
 * `open`/`onOpenChange` are owned by the app bar so it can hide the tabs on phones while searching.
 */
export function TaskSearch({ api, today, open, onOpenChange, onPick, narrow }) {
  const [query, setQuery] = React.useState('')
  const [state, setState] = React.useState({ q: '', tasks: [], count: 0, loading: false, error: null })
  const [active, setActive] = React.useState(0)
  const input = React.useRef(null)
  const box = React.useRef(null)

  React.useEffect(() => {
    const key = (e) => {
      if (open || e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return
      if (e.target.closest && e.target.closest('input, textarea, select, [contenteditable]')) return
      e.preventDefault()
      onOpenChange(true)
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [open, onOpenChange])

  React.useEffect(() => { if (open && input.current) input.current.focus() }, [open])

  React.useEffect(() => {
    if (!open) return undefined
    const away = (e) => { if (box.current && !box.current.contains(e.target)) close() }
    document.addEventListener('pointerdown', away)
    return () => document.removeEventListener('pointerdown', away)
  })

  React.useEffect(() => {
    const q = query.trim()
    if (!q) { setState({ q: '', tasks: [], count: 0, loading: false, error: null }); return undefined }
    let live = true
    setState((s) => ({ ...s, loading: true }))
    const timer = setTimeout(() => {
      api.search(q).then((res) => {
        if (!live) return
        setState({ q, tasks: res.tasks || [], count: res.count || 0, loading: false, error: null })
        setActive(0)
      }, (err) => { if (live) setState({ q, tasks: [], count: 0, loading: false, error: err }) })
    }, DEBOUNCE_MS)
    return () => { live = false; clearTimeout(timer) }
  }, [query, api])

  function close() {
    setQuery('')
    onOpenChange(false)
  }
  function pick(task) {
    onPick(task.task_id)
    close()
  }
  function onKey(e) {
    if (e.key === 'Escape') { e.preventDefault(); close() }
    else if (e.key === 'ArrowDown') { e.preventDefault(); setActive((i) => Math.min(i + 1, state.tasks.length - 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive((i) => Math.max(i - 1, 0)) }
    else if (e.key === 'Enter' && state.tasks[active]) { e.preventDefault(); pick(state.tasks[active]) }
  }

  if (!open) return <IconButton icon="search" label="Search tasks" onClick={() => onOpenChange(true)} />

  const q = query.trim()
  return (
    <div ref={box} className={cx('at-search', narrow && 'is-narrow')}>
      <div className="at-search-bar">
        <Icon name="search" size={15} />
        <input ref={input} className="at-search-input" type="search" value={query} placeholder="Search task titles"
               aria-label="Search task titles" enterKeyHint="search" autoComplete="off" spellCheck={false}
               onChange={(e) => setQuery(e.target.value)} onKeyDown={onKey} />
        {state.loading ? <Spinner size={12} /> : null}
        <IconButton icon="x" label="Close search" size={14} onClick={close} />
      </div>
      {q ? (
        <div className="at-search-results" role="listbox" aria-label="Matching tasks">
          {state.error ? <div className="at-search-note">{describeError(state.error)}</div> : null}
          {!state.error && !state.loading && state.q === q && !state.tasks.length ? <div className="at-search-note">No task titles match.</div> : null}
          {state.tasks.map((t, i) => {
            const closed = t.status === 'done' || t.status === 'cancelled'
            return (
              <button key={t.task_id} type="button" role="option" aria-selected={i === active}
                      className={cx('at-search-item', i === active && 'is-active', closed && 'is-closed')}
                      onMouseEnter={() => setActive(i)} onClick={() => pick(t)}>
                <AreaDot area={t.area} />
                <span className="at-search-title">{t.title}</span>
                <span className="at-search-meta">{closed ? (t.status === 'done' ? 'Done' : 'Cancelled') : (t.date ? D.relativeDay(t.date, today) : '')}</span>
              </button>
            )
          })}
          {state.count > state.tasks.length ? <div className="at-search-note">Showing {state.tasks.length} of {state.count}. Type more to narrow it down.</div> : null}
        </div>
      ) : null}
    </div>
  )
}
