// App shell shared by the dashboard and the desktop app: navigation (Tasks, Discovery, settings gear),
// task actions with undo, live refresh, and the providers every view uses.
import React from 'react'
import * as D from './lib/dates.js'
import { DragProvider } from './lib/dnd.js'
import { describeError } from './api.js'
import { AppContext, createTaskStore, usePref, useStore, useWidth } from './store.js'
import { TasksView } from './tasks.jsx'
import { TaskPanel } from './panel.jsx'
import { DiscoveryView, SetupPrompt, discoveryBadge } from './discovery.jsx'
import { singleFlight } from './lib/discovery.js'
import { SettingsPanel } from './settings.jsx'
import { TaskSearch } from './search.jsx'
import { BrandMark, Icon, IconButton, OverlayHost, Spinner, ToastHost, ToastOutlet, cx, useToast } from './ui.jsx'

const NARROW = 720
const POLL_MS = 30000

export function App(props) {
  return (
    <ToastHost>
      <AppInner {...props} />
    </ToastHost>
  )
}

function AppInner({ transport, host, initialView, settingsOnly, chat }) {
  const api = transport
  const toast = useToast()
  const rootRef = React.useRef(null)
  const width = useWidth(rootRef)
  const narrow = width < NARROW
  const store = React.useMemo(() => createTaskStore(api), [api])
  const today = useStore(store, selToday)
  const busy = useStore(store, selLoading)
  const [meta, setMeta] = React.useState(null)
  const [metaError, setMetaError] = React.useState(null)
  const [tab, setTab] = React.useState(initialView === 'discovery' ? 'discovery' : 'tasks')
  const [settingsOpen, setSettingsOpen] = React.useState(initialView === 'settings')
  const [selectedId, setSelectedId] = React.useState(null)
  const [searchOpen, setSearchOpen] = React.useState(false)
  const [prefsRaw, setPrefsRaw] = usePref('prefs', { view: null, area: '', hideDone: false })
  const prefs = prefsRaw
  const setPrefs = React.useCallback((p) => setPrefsRaw((cur) => ({ ...cur, ...p })), [setPrefsRaw])
  const [badge, setBadge] = React.useState(null)
  const [runs, setRuns] = React.useState(null)
  const [runsInfo, setRunsInfo] = React.useState(null)
  const [runsError, setRunsError] = React.useState(null)
  const [runsLoading, setRunsLoading] = React.useState(false)
  const [streams, setStreams] = React.useState(null)
  // The (version, day) each copy came from; the server answers "unchanged" when the client is current.
  const badgeSeen = React.useRef(null)
  const runsSeen = React.useRef(null)
  const tabRef = React.useRef(tab)
  tabRef.current = tab

  // ---- loading. Each endpoint has at most one request in flight (singleFlight).
  const loadMeta = React.useMemo(() => singleFlight(() => api.meta().then((m) => { setMeta(m); setMetaError(null); store.setToday(m.today) }, setMetaError)), [api, store])
  const loadBadge = React.useMemo(() => singleFlight(async () => {
    const seen = badgeSeen.current
    try {
      const res = await api.badge(seen ? { since: seen.version, day: seen.day } : {})
      if (res.unchanged) return false
      badgeSeen.current = { version: res.version, day: res.day }
      setBadge(res)
      return true
    } catch { return false }
  }), [api])
  const loadStreams = React.useMemo(() => singleFlight(async () => {
    try { const s = await api.settings(); setStreams(Array.isArray(s.streams) ? s.streams : null) } catch { setStreams(null) }
  }), [api])
  const fetchRuns = React.useMemo(() => singleFlight(async (force) => {
    const seen = force ? null : runsSeen.current
    setRunsLoading(true)
    try {
      const res = await api.runs(seen ? { since: seen.version, day: seen.day } : {})
      if (!res.unchanged) {
        runsSeen.current = { version: res.version, day: res.day }
        setRuns(res.runs || [])
        setRunsInfo({ total: res.total || 0, latest: res.latest || null, version: res.version, day: res.day })
      }
      setRunsError(null)
    } catch (err) { setRunsError(err) }
    setRunsLoading(false)
  }), [api])
  // Discovery list and its sources: only while the Discovery tab is open.
  const loadRuns = React.useCallback((force = true) => Promise.all([fetchRuns(force), loadStreams(), loadBadge()]), [fetchRuns, loadStreams, loadBadge])
  React.useEffect(() => { loadMeta(); loadBadge() }, [loadMeta, loadBadge])
  React.useEffect(() => { if (tab === 'discovery') loadRuns(false) }, [tab, loadRuns])

  const refreshTasks = React.useMemo(() => singleFlight(() => store.refresh()), [store])
  React.useEffect(() => {
    const refresh = async () => {
      loadMeta(); refreshTasks()
      const changed = await loadBadge()
      if (tabRef.current === 'discovery') { fetchRuns(false); if (changed) loadStreams() }
    }
    const id = setInterval(() => { if (document.visibilityState === 'visible') refresh() }, POLL_MS)
    window.addEventListener('focus', refresh)
    return () => { clearInterval(id); window.removeEventListener('focus', refresh) }
  }, [loadMeta, loadBadge, fetchRuns, loadStreams, refreshTasks])

  // An approve/dismiss/finish answer carries the new badge and that run's summary: update both in place
  // rather than reloading history. The next list poll drops a run that no longer needs the user.
  const onDiscoveryAction = React.useCallback((res) => {
    if (res && res.badge) { badgeSeen.current = { version: res.badge.version, day: res.badge.day }; setBadge(res.badge) }
    if (res && res.run) setRuns((cur) => (cur || []).map((r) => (r.run_id === res.run.run_id ? res.run : r)))
  }, [])

  React.useEffect(() => {
    const open = (e) => {
      const v = e.detail
      if (v === 'discovery' || v === 'tasks') setTab(v)
      if (v === 'settings') setSettingsOpen(true)
    }
    window.addEventListener('alchemy-task:open', open)
    return () => window.removeEventListener('alchemy-task:open', open)
  }, [])

  // ---- actions
  const actions = React.useMemo(() => {
    const fail = (err) => toast(describeError(err), { tone: 'error' })
    const complete = (t) => store.mutate(t.task_id, { status: 'done', completed: store.getState().today }, () => api.complete(t.task_id))
    const reopen = (t) => store.mutate(t.task_id, { status: 'open', completed: null }, () => api.reopen(t.task_id))
    const setDates = (t, scheduled, due) => store.mutate(t.task_id, { scheduled, due },
      () => api.patch(t.task_id, scheduled === due ? { date: scheduled } : { scheduled, due, keep_separate: true }))
    const a = {
      open: (id) => setSelectedId(id),
      async toggle(t) {
        try {
          if (t.status === 'cancelled') {
            await reopen(t)
            toast('Task reopened')
          } else if (t.status === 'done') {
            await reopen(t)
            toast('Marked not done', { undo: () => complete(t).catch(fail) })
          } else {
            await complete(t)
            toast(`Done: ${t.title}`, { undo: () => reopen(t).catch(fail) })
          }
        } catch (err) { fail(err) }
      },
      async move(t, date) {
        const before = { scheduled: t.scheduled || null, due: t.due || null }
        if (D.taskDate(t) === date && (!t.due || t.due === date)) return
        try {
          await setDates(t, date, date)
          toast(`Moved to ${D.relativeDay(date, store.getState().today)}`, {
            undo: () => setDates({ ...t, scheduled: date, due: date }, before.scheduled || before.due, before.due || before.scheduled).catch(fail),
          })
        } catch (err) { fail(err) }
      },
      async moveMany(tasks, date) {
        const list = tasks.slice()
        let moved = 0
        for (const t of list) {
          try { await setDates(t, date, date); moved++ } catch (err) { fail(err); break }
        }
        if (moved) {
          toast(`Moved ${moved} ${moved === 1 ? 'task' : 'tasks'} to ${D.relativeDay(date, store.getState().today).toLowerCase()}`, {
            undo: async () => {
              for (const t of list.slice(0, moved)) {
                try { await setDates({ ...t, scheduled: date, due: date }, t.scheduled || t.due, t.due || t.scheduled) } catch (err) { fail(err); break }
              }
            },
          })
        }
      },
      async create({ title, date, area, summary, notes }) {
        try {
          const res = await api.create({ title, date, area, summary, notes })
          if (res.task) store.put(res.task)
          toast(res.task?.research === 'pending' ? 'Added. Research is queued.' : 'Added', {
            action: res.task ? { label: 'Open', run: () => setSelectedId(res.task.task_id) } : undefined,
          })
          return true
        } catch (err) { fail(err); return false }
      },
    }
    return a
  }, [api, store, toast])

  const onDrop = React.useCallback((task, date) => actions.move(task, date), [actions])
  const pending = discoveryBadge(badge)
  const ctx = React.useMemo(() => ({
    api, store, meta: meta || {}, today: today || (meta && meta.today), prefs, setPrefs, actions, selectedId, narrow, host, chat,
  }), [api, store, meta, today, prefs, setPrefs, actions, selectedId, narrow, host, chat])

  // Fill the space the host gives us: the desktop page has a fixed height; the dashboard scrolls the page.
  const [height, setHeight] = React.useState(null)
  React.useLayoutEffect(() => {
    const el = rootRef.current
    if (!el || settingsOnly) return undefined
    const fit = () => {
      const parent = el.parentElement
      const ph = parent ? parent.getBoundingClientRect().height : 0
      if (host === 'desktop' && ph > 300) { setHeight(null); return }
      const top = el.getBoundingClientRect().top
      const vh = (window.visualViewport && window.visualViewport.height) || window.innerHeight
      setHeight(Math.max(420, Math.round(vh - Math.max(0, top) - 8)))
    }
    fit()
    window.addEventListener('resize', fit)
    if (window.visualViewport) window.visualViewport.addEventListener('resize', fit)
    return () => { window.removeEventListener('resize', fit); if (window.visualViewport) window.visualViewport.removeEventListener('resize', fit) }
  }, [host, settingsOnly])

  const content = (() => {
    if (!meta && metaError) {
      return <Centered icon="alert" title="Alchemy Task is not responding" text={describeError(metaError)} />
    }
    if (!meta || !ctx.today) return <div className="at-loading"><Spinner size={18} /></div>
    if (meta.configured === false) {
      return <Centered icon="list" title="Set up your tasks"
                       text="Alchemy Task is installed but not set up yet. Setup takes a few minutes in chat: your timezone, where tasks are saved, and your areas."
                       action={<SetupPrompt text="Set up my tasks" />} />
    }
    if (settingsOnly) return <SettingsPanel inline narrow={narrow} />
    return (
      <>
        <nav className={cx('at-appbar', searchOpen && 'is-searching')}>
          {narrow ? null : <span className="at-brand"><BrandMark size={20} />Alchemy Task</span>}
          {narrow && searchOpen ? null : (
          <div className="at-tabs" role="tablist">
            <button type="button" role="tab" aria-selected={tab === 'tasks'} className={cx('at-tab', tab === 'tasks' && 'is-on')} onClick={() => setTab('tasks')}>Tasks</button>
            <button type="button" role="tab" aria-selected={tab === 'discovery'} className={cx('at-tab', tab === 'discovery' && 'is-on')} onClick={() => setTab('discovery')}>
              Discovery{pending ? <span className="at-badge-dot">{pending}</span> : null}
            </button>
          </div>)}
          {narrow && searchOpen ? null : <span className="at-flex" />}
          {busy ? <Spinner size={12} /> : null}
          <TaskSearch api={api} today={ctx.today} open={searchOpen} onOpenChange={(v) => { if (v) setSelectedId(null); setSearchOpen(v) }} narrow={narrow}
                      onPick={(id) => { setSettingsOpen(false); setSelectedId(id) }} />
          <IconButton icon="gear" label="Settings" className={cx(settingsOpen && 'is-on')} onClick={() => { setSelectedId(null); setSettingsOpen((v) => !v) }} />
        </nav>
        <div className={cx('at-main', selectedId && !narrow && 'has-panel', settingsOpen && !narrow && 'has-panel')}>
          {tab === 'tasks' ? <TasksView narrow={narrow} /> : (
            <DiscoveryView runs={runs} info={runsInfo} streams={streams} error={runsError} loading={runsLoading} reload={loadRuns} onAction={onDiscoveryAction} />
          )}
        </div>
        {selectedId ? <TaskPanel id={selectedId} narrow={narrow} onClose={() => setSelectedId(null)} /> : null}
        {settingsOpen && !selectedId ? <SettingsPanel narrow={narrow} onClose={() => setSettingsOpen(false)} /> : null}
      </>
    )
  })()

  return (
    <AppContext.Provider value={ctx}>
      <div ref={rootRef} className={cx('at-root at-vars', narrow && 'is-narrow', `host-${host}`, settingsOnly && 'is-settings-only')}
           style={height ? { height } : undefined}>
        <DragProvider onDrop={onDrop}>
          <OverlayHost rootRef={rootRef}>{content}</OverlayHost>
        </DragProvider>
        <ToastOutlet />
      </div>
    </AppContext.Provider>
  )
}

const selToday = (s) => s.today
const selLoading = (s) => s.loading > 0

function Centered({ icon, title, text, action }) {
  return (
    <div className="at-emptystate is-full">
      <span className="at-emptystate-icon"><Icon name={icon} size={22} /></span>
      <h2>{title}</h2>
      <p>{text}</p>
      {action || null}
    </div>
  )
}
