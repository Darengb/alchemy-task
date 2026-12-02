// In-memory backend for the preview harness. Same routes and response shapes as
// dashboard/plugin_api.py (tasks, settings) and the discovery API, with a little latency.
import { addDays } from '../src/lib/dates.js'
import { demoData } from './demo-data.js'

const LATENCY = [120, 320]
const sleep = () => new Promise((r) => setTimeout(r, LATENCY[0] + Math.random() * (LATENCY[1] - LATENCY[0])))
const clone = (x) => JSON.parse(JSON.stringify(x))

function nyToday() {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date())
  return parts
}

class HttpError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.body = JSON.stringify({ ok: false, error: { code, message } }) }
}

export function createMockBackend({ today = nyToday() } = {}) {
  const db = demoData(today)
  let rev = 1
  for (const t of db.tasks) t.revision = `r${rev++}`
  const find = (id) => {
    const t = db.tasks.find((x) => x.task_id === id)
    if (!t) throw new HttpError(404, 'not_found', 'Task not found')
    return t
  }
  const bump = (t) => { t.revision = `r${rev++}` }
  const row = (t) => { const { body, ...rest } = t; return clone({ ...rest, date: t.scheduled || t.due }) }
  const full = (t) => clone({ ...t, date: t.scheduled || t.due })
  const closed = (t) => t.status === 'done' || t.status === 'cancelled'
  const log = (t, msg) => { t.body = t.body.replace(/(## Log\n\n)/, `$1- ${today}: ${msg}\n`) }
  // Saved run summaries, as GET /badge and GET /runs return them; version bumps on every change.
  let version = 1
  const summaryOf = (r) => {
    const ps = r.proposals || []
    const pending = ps.filter((p) => p.state === 'pending' && !p.expired).length
    const attention = (r.attention || r.failures || []).length
    const unfinished = ps.filter((p) => p.state === 'approved').length
    const cov = r.coverage || []
    const count = (st) => ps.filter((p) => p.state === st).length
    return { run_id: r.run_id, stream: r.stream, day: r.day, time: r.time, mode: r.mode, status: r.status || 'finalized', timezone: r.timezone,
      proposals: { total: ps.length, pending: count('pending'), approved: count('approved'), complete: count('complete'), dismissed: count('dismissed') },
      pending, expired: ps.filter((p) => p.state === 'pending' && p.expired).length, attention, conflicts: (r.conflicts || []).length, unfinished,
      sources: { checked: cov.filter((c) => c.status === 'complete').length, total: cov.length }, degraded: r.degraded || false,
      needs_attention: !!(pending || (r.conflicts || []).length || unfinished) }
  }
  const badge = () => ({ version, day: today, pending: db.runs.reduce((n, r) => n + summaryOf(r).pending, 0),
    has_runs: db.runs.length > 0, streams_configured: db.settings.streams.length > 0 })
  const current = (q) => q.get('since') === String(version) && q.get('day') === today
  const afterAction = (run, pid) => {
    version += 1
    return { badge: badge(), run: summaryOf(run), run_detail: clone(run), proposal: clone(run.proposals.find((x) => x.proposal_id === pid)) }
  }

  const routes = [
    ['GET', /^\/meta$/, () => ({ ok: true, today, areas: db.areas, default_area: db.settings.tasks.default_area, configured: true,
      streams: Object.fromEntries(db.settings.streams.map((s) => [s.name, s.areas])) })],
    ['GET', /^\/tasks$/, (q) => {
      const from = q.get('from'); const to = q.get('to') || from
      const done = q.get('include_done') === '1'
      const tasks = db.tasks.filter((t) => { const d = t.scheduled || t.due; return d && d >= from && d <= to && (done || !closed(t)) })
      return { ok: true, today, tasks: tasks.map(row) }
    }],
    ['GET', /^\/search$/, (q) => {
      const words = (q.get('q') || '').toLowerCase().split(/\s+/).filter(Boolean)
      if (!words.length) return { ok: true, count: 0, tasks: [] }
      const hits = db.tasks.filter((t) => words.every((w) => String(t.title || '').toLowerCase().includes(w)))
      hits.sort((a, b) => (closed(a) - closed(b)) || String(b.scheduled || b.due || '').localeCompare(String(a.scheduled || a.due || '')))
      return { ok: true, count: hits.length, tasks: hits.slice(0, 30).map(row) }
    }],
    ['GET', /^\/overdue$/, () => {
      const tasks = db.tasks.filter((t) => !closed(t) && (t.scheduled || t.due) && (t.scheduled || t.due) < today)
      return { ok: true, today, count: tasks.length, tasks: tasks.map(row) }
    }],
    ['GET', /^\/tasks\/([^/]+)$/, (q, [id]) => ({ ok: true, task: full(find(id)) })],
    ['PATCH', /^\/tasks\/([^/]+)$/, (q, [id], body) => {
      const t = find(id)
      if (body.expected_revision && body.expected_revision !== t.revision) {
        throw new HttpError(409, 'stale_revision', 'The task changed since it was read')
      }
      if (body.date) { t.scheduled = body.date; t.due = body.date; log(t, `Moved to ${body.date}.`) }
      if (body.keep_separate) { if (body.due) t.due = body.due; if (body.scheduled) t.scheduled = body.scheduled }
      for (const k of ['title', 'summary', 'priority', 'area', 'status']) if (body[k] !== undefined) t[k] = body[k]
      if (body.status === 'done') t.completed = today
      if (body.status === 'cancelled') { t.completed = null; log(t, `Cancelled. Reason: ${body.reason || 'No longer needed.'}`) }
      if (body.reopen) log(t, 'Reopened.')
      bump(t)
      return { ok: true, task: full(t) }
    }],
    ['POST', /^\/tasks\/([^/]+)\/complete$/, (q, [id]) => { const t = find(id); t.status = 'done'; t.completed = today; log(t, 'Marked done.'); bump(t); return { ok: true, task: full(t) } }],
    ['POST', /^\/tasks\/([^/]+)\/reopen$/, (q, [id]) => { const t = find(id); t.status = 'open'; t.completed = null; log(t, 'Reopened.'); bump(t); return { ok: true, task: full(t) } }],
    ['POST', /^\/tasks\/([^/]+)\/research$/, (q, [id], body) => {
      const t = find(id)
      if (t.research === 'pending' || (t.research === 'running' && !body.restart)) throw new HttpError(409, 'research_busy', 'Research is already queued or running')
      t.research = 'pending'; log(t, 'Research requested in the Tasks view.'); bump(t)
      return { ok: true, queued: true, starts: 'within 30 minutes', message: 'Queued, starts within 30 minutes', task: full(t) }
    }],
    ['PUT', /^\/tasks\/([^/]+)\/body$/, (q, [id], body) => {
      const t = find(id)
      if (body.expected_revision !== t.revision) throw new HttpError(409, 'stale_revision', 'The task changed since it was read')
      t.body = body.body
      bump(t)
      return { ok: true, task: full(t) }
    }],
    ['POST', /^\/tasks$/, (q, m, body) => {
      if (!body.title) throw new HttpError(400, 'title', 'A task needs a title.')
      const t = { task_id: crypto.randomUUID(), title: body.title, area: body.area || db.settings.tasks.default_area, status: 'open', priority: 'normal',
        due: body.date || today, scheduled: body.date || today, research: 'pending', summary: body.summary || null,
        body: `\n## Notes\n\n${body.notes || ''}\n\n## Log\n\n- ${today}: Created from the Tasks view.\n`, path: `areas/${body.area || 'work'}/tasks/new.md`, revision: `r${rev++}` }
      db.tasks.push(t)
      setTimeout(() => { t.research = 'complete'; bump(t) }, 8000)
      return { ok: true, task: full(t) }
    }],
    ['GET', /^\/badge$/, (q) => (current(q) ? { ok: true, unchanged: true, version, day: today } : { ok: true, ...badge() })],
    ['GET', /^\/runs$/, (q) => {
      if (current(q)) return { ok: true, unchanged: true, version, day: today }
      const all = db.runs.map(summaryOf)
      const every = q.get('all') === '1'
      const limit = Number(q.get('limit') || 20); const offset = Number(q.get('offset') || 0)
      return { ok: true, version, day: today, all: every, total: all.length, latest: all[0] || null, offset: every ? offset : 0,
        runs: every ? all.slice(offset, offset + limit) : all.filter((r) => r.needs_attention), has_more: every && offset + limit < all.length }
    }],
    ['GET', /^\/runs\/([^/]+)$/, (q, [id]) => {
      const run = db.runs.find((r) => r.run_id === id)
      if (!run) throw new HttpError(404, 'not_found', 'Unknown exact run_id')
      return { ok: true, ...clone(run) }
    }],
    ['POST', /^\/runs\/([^/]+)\/units\/([^/]+)\/resume$/, (q, [id, unit]) => {
      const run = db.runs.find((r) => r.run_id === id)
      const p = run && run.proposals.find((x) => x.unit_id === unit)
      if (p && p.state === 'approved') { p.state = 'complete'; if (p.result) p.result.state = 'complete'; run.summary.approved -= 1; run.summary.complete += 1 }
      const o = run && (run.outcomes || []).find((x) => x.unit_id === unit)
      if (o) { o.status = 'complete'; o.resume_action = null }
      return { ok: true, receipt: { state: 'complete' }, ...afterAction(run, p && p.proposal_id) }
    }],
    ['POST', /^\/tasks\/([^/]+)\/handoff$/, (q, [id], body) => {
      const t = find(id)
      const text = `[Alchemy Task handoff]\nThe user pressed "Send to chat" on a task (demo).\nTask: ${t.title}\nTask ID: ${t.task_id}`
      if (body.surface === 'desktop') return { ok: true, mode: 'desktop', text }
      const h = { id: `h${rev++}`, task_id: t.task_id, route: 'session', state: 'started',
        target: { platform: 'telegram', chat_name: 'Hermes Group', label: 'Telegram (Hermes Group)' } }
      db.handoffs = db.handoffs || {}
      db.handoffs[h.id] = h
      return { ok: true, mode: 'chat', handoff: clone(h) }
    }],
    ['GET', /^\/handoffs\/([^/]+)$/, (q, [hid]) => ({ ok: true, handoff: clone(db.handoffs[hid]) })],
    ['POST', /^\/proposals\/([^/]+)\/approve$/, (q, [pid], body) => {
      const run = db.runs.find((r) => r.proposals.some((p) => p.proposal_id === pid))
      const p = run && run.proposals.find((x) => x.proposal_id === pid)
      if (!p) throw new HttpError(404, 'not_found', 'Unknown proposal')
      if (p.state !== 'pending') throw new HttpError(409, 'already_resolved', 'Proposal already resolved')
      let task
      if (body.choice === 'create') {
        if (!body.due) throw new HttpError(400, 'needs_due', 'Ask for a due date')
        if (!body.area) throw new HttpError(400, 'needs_area', 'Pick an area')
        task = { task_id: crypto.randomUUID(), title: body.title || p.title, area: body.area, status: 'open', priority: 'normal', due: body.due, scheduled: body.due,
          research: 'complete', summary: p.current_understanding || null, revision: `r${rev++}`, path: `areas/${body.area}/tasks/discovered.md`,
          body: `\n## Current state\n\n${p.current_understanding || ''}\n\nNext: ${p.substantive_next_action || ''}\n\n## Notes\n\nFound by the ${run.stream} discovery stream.\n\n## Log\n\n- ${today}: Created from discovery.\n` }
        db.tasks.push(task)
      } else {
        task = find(body.target_task_id)
        if (body.expected_revision && body.expected_revision !== task.revision && !body.expected_revision.startsWith('r')) throw new HttpError(409, 'stale_revision', 'Target changed')
        task.body = task.body.replace(/## Log/, `## From discovery (${today})\n\n${(p.new_information || []).map((x) => `- ${x}`).join('\n')}\n\n## Log`)
        log(task, 'Updated from discovery.')
        bump(task)
      }
      p.state = 'complete'
      p.result = { task_id: task.task_id, title: task.title, operation: body.choice === 'create' ? 'created' : 'updated', state: 'complete' }
      run.summary.pending -= 1
      run.summary.complete += 1
      return { ok: true, receipt: { state: 'complete', task_id: task.task_id }, ...afterAction(run, pid) }
    }],
    ['POST', /^\/proposals\/([^/]+)\/dismiss$/, (q, [pid]) => {
      const run = db.runs.find((r) => r.proposals.some((p) => p.proposal_id === pid))
      const p = run.proposals.find((x) => x.proposal_id === pid)
      p.state = 'dismissed'
      run.summary.pending -= 1
      run.summary.dismissed += 1
      return { ok: true, proposal_id: pid, state: 'dismissed', ...afterAction(run, pid) }
    }],
    ['GET', /^\/settings$/, () => ({ ok: true, ...clone(db.settings) })],
    ['PATCH', /^\/settings\/streams\/([^/]+)$/, (q, [name], body) => {
      const s = db.settings.streams.find((x) => x.name === decodeURIComponent(name))
      Object.assign(s, body)
      s.when = `${s.frequency === 'weekdays' ? 'weekdays' : s.frequency === 'daily' ? 'daily' : s.frequency}${s.frequency === 'daily' || s.frequency === 'weekdays' ? ` at ${s.time}` : ''}`
      return { ok: true, stream: clone(s), message: `Updated ${s.name}: ${s.when}.` }
    }],
    ['POST', /^\/settings\/streams\/([^/]+)\/run$/, (q, [name]) => ({ ok: true, message: `The ${decodeURIComponent(name)} discovery run has started. Its proposals will appear here.` })],
    ['GET', /^\/settings\/filters\/([^/]+)$/, (q, [scope]) => ({ ok: true, scopes: { [decodeURIComponent(scope)]: (db.filters ||= {})[decodeURIComponent(scope)] || { rules: [], guidance: '' }, '*': { rules: [], guidance: '' } } })],
    ['POST', /^\/settings\/filters\/([^/]+)$/, (q, [scope], body) => {
      const key = decodeURIComponent(scope); const f = ((db.filters ||= {})[key] ||= { rules: [], guidance: '' })
      if (body.action === 'test') return { ok: true, days: 7, messages_matched: 1, threads_skipped: 1, threads_kept_with_context: 0, matches: [{ title: 'Weekly report', from: 'You', thread: 'skipped' }], me: [] }
      if (body.action === 'guidance') { f.guidance = body.guidance; return { ok: true } }
      if (body.action === 'remove') { f.rules = f.rules.filter((r) => r.id !== body.rule_id); return { ok: true } }
      const r = body.action === 'update' ? f.rules.find((x) => x.id === body.rule_id) : { id: crypto.randomUUID(), enabled: true }
      Object.assign(r, body.rule); r.match = Object.fromEntries(['from', 'to', 'subject', 'body', 'where'].filter((k) => (r[k] || []).length).map((k) => [k, r[k]]))
      r.name ||= 'Rule'; r.description = `${r.name}: skip messages matching ${JSON.stringify(r.match)}.`
      if (body.action === 'add') f.rules.push(r)
      return { ok: true, saved: true, rule: r }
    }],
    ['PATCH', /^\/settings\/tasks$/, (q, m, body) => { Object.assign(db.settings.tasks, body); for (const k of ['research_model', 'research_provider']) if (body[k] === '') db.settings.tasks[k] = null; if (body.default_area) db.settings.tasks.default_area = body.default_area; return { ok: true } }],
  ]

  // Every request, so the preview can check what a page load, poll or action sends.
  const requests = []
  async function send(method, path, body) {
    requests.push(`${method} ${path}`)
    await sleep()
    const [p, query] = path.split('?')
    const q = new URLSearchParams(query || '')
    for (const [m, re, fn] of routes) {
      if (m !== method) continue
      const match = p.match(re)
      if (match) return fn(q, match.slice(1).map(decodeURIComponent), body || {})
    }
    throw new HttpError(404, 'not_found', `No mock route for ${method} ${p}`)
  }
  return { send, db, today, addDays, requests }
}
