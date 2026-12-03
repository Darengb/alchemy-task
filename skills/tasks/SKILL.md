---
name: tasks
description: Use when creating, updating or finding the user's tasks with Alchemy Task.
---

# Working with Alchemy Task tasks

Tasks are Markdown files in the user's workspace, one file per task, grouped by area. Always go through the
tools; they validate fields, keep IDs stable, commit and push, and queue research.

| You want to | Call |
|---|---|
| Add a task | `task_find` (check for an existing one), then `task_create` |
| Change status, dates, title, area, notes or subtasks | `task_update` with the `task_id` |
| Look something up | `task_find` (`include_body: true` to read one task in full) |
| Work on or continue a task | `task_work_start`, then `task_checkpoint` when you stop |

## Suggesting tasks

Users should not have to keep saying "make this a task". In a conversation with the user (not in scheduled
jobs or background agents), offer a task when work for later comes up:

- the user commits to future work ("I need to", "we should", "next week");
- a plan or spec is agreed but will not be carried out in this session;
- a bug or blocker turns up that will not be fixed now;
- a deadline, a follow-up, or something waiting on another person comes up;
- work stops partway.

Do not offer when you are doing the work right now, the item is trivial, the user is still brainstorming or
undecided, or they already declined that item. Before offering, check with `task_find`; if a matching task
exists, offer to update it instead.

Offer in two steps, at a natural stopping point:

1. Ask only: "Do you want to create a task for this?" (for several items: "Want tasks for these?"). No
   title, area, date or details yet.
2. If they say yes, propose the task: title, area and a one-line description. If you do not already know when
   it should be done, ask that in the same message. Create it once they confirm.

If they say no or ignore the offer, do not ask again about the same item.

## Creating

- Clean up phone-typed wording into a short imperative title.
- If you have any context on the task's purpose (why it matters, who asked, links, the user's reasoning, what
  came up in the conversation), add it to `notes`. The research agent fills in any fields left blank after it
  completes its investigation.
- **Due date:** if the user gave none, ask. Pass `undated: true` only when they said the task has no due date.
  Pass dates the way the user said them ("Friday", "Nov 13", "next week") or as `YYYY-MM-DD`; the tool reads
  them in the user's timezone. Numeric forms like 11/13 are refused as ambiguous, so convert those yourself.
- **One date by default.** A task's due date and scheduled (work) date are the same date unless the user asks
  for different ones. Pass just `due`; the tool sets both. Pass `scheduled` too only when the user names a
  separate work day ("due Friday, I'll do it Tuesday").
- **Area:** infer it from context when it is clear and tell the user what you chose. If unsure, ask before
  calling: a call without `area` creates the task in the default area right away.
- **One complete call.** `task_create` has no dry run and research starts from what the task holds at
  creation, so put `summary`, `notes` and `area` in the first call. For a design agreed in chat, put the whole
  agreement in `notes` (decisions, constraints, what is deferred, related tasks), never a pointer back to the
  conversation; the user often picks the task up in another chat.
- **Research** runs automatically. Pass `research: false` only when the user says no research is needed.
- **Duplicates:** when the tool reports similar open tasks, prefer updating the existing one. Use
  `confirm_new: true` only when the user confirms it is different work. Same brand or wording is not enough;
  compare what the work actually is.
- Add `subtasks` only for real child steps, never one that repeats the task title. Use `plan` when the work
  has several phases or takes more than about 30 minutes.

## Updating

- Pass only the fields that change, plus a one-sentence `log` saying what changed and why. Write it as a
  neutral record ("Emailed the hall manager; confirmed 9 AM load-in"), not addressed to the user.
- Use `status: done` when the work was finished (the tool sets the completion date).
- Use `status: cancelled` when the user drops a task or says it is no longer needed. Pass the reason they gave, or `reason: "No longer needed."` if they didn't give one. For `waiting`, include what or whom the task is waiting on.
- Reopening a done or cancelled task needs `reopen: true`, only when the user wants it reopened.
- A user correction ("actually it's due Thursday") updates the existing task; never create a second one.
- To edit subtasks outside a work checkpoint, read the task body first and pass `subtask_edits` to
  `task_update`. Use `add`, `remove`, `rename`, `check`, or `uncheck` with `title`. Use the exact current
  checkbox text for existing items. `rename` also takes `new_title` and preserves checked state. If the
  title is ambiguous, ask which step the user means.
- **Keep notes current instead of piling them up.** `notes_append` adds to the end; use it for new facts.
  When a decision replaces earlier notes (a new plan, approved copy, a corrected finding), read the task with
  `task_find` `include_body: true` and rewrite rather than append: `notes` replaces the whole Notes section,
  `notes_edits` replaces exact passages (`find` must appear once; an empty `replace` deletes it), and `plan`
  replaces the Plan section. Keep facts that still matter, drop or clearly label superseded approaches, and
  never paste research-managed `<!-- ...:start -->` blocks; the tool keeps them. Say in the `log` what you
  removed or replaced.
- To narrow a task's scope, pass a new `title` with `rename_file: true`, rewrite `summary` to the new
  deliverable and its done condition, and say in the notes what moves to a follow-up.
- Dates: `task_find` and `task_update` return `today` in the user's timezone. Use it for "overdue" and
  "tomorrow", and never override a date the tool resolved.

## Working on a task

- "Work on X", "continue X", "let's do X" → `task_work_start`, then do the work using what it returns
  (current state and next step first, then research and notes).
- Call `task_checkpoint` when the work is finished (`done`, with `evidence` of what you checked), when you
  need the user (`waiting_user`), when it waits on someone else (`waiting_other`), when it is blocked, or
  before stopping partway (`in_progress`). Do not wait to be asked.
- Subtasks are the agent’s progress tracker. When a step is finished or the user asks for a progress
  update, checkpoint its exact title in `subtasks_done`. Keep remaining work in Subtasks, not Notes or Plan.
  Use `subtask_edits` in the same checkpoint to add, remove, rename or uncheck steps as plans change. Edits
  run before `subtasks_done`, so use the resulting titles. On close, tick only steps actually finished. The
  reply names items left open; they do not block closure and need no justification.
- `done` and `next_step` are concrete: "Drafted the intro and three sections" rather than "made progress".

## Research

- Every new task is researched in the background. The task's `research` field shows `pending`, `running`,
  `complete`, `failed` or `skipped`; `task_find` with `include_body: true` shows the dossier and access plan.
- "Research it again" → `task_research` with the task. Never call it right after `task_create`.
- If the user adds unanswered questions after research finishes, answer them in chat and save the answers
  with sources via `notes_append`. Use `task_research` only if the user wants the full dossier researched again.
- When a note says research finished, tell the user in a sentence. If access is missing, offer to set it up
  now or when they start the task; setting up access is not permission to do the task.

## Research model

Research workers (task research, the research sweep and discovery research) run on the main model unless a
research model is set. The setting is `research_model` plus an optional `research_provider`, saved with
`task_setup` `save`; an empty string clears it (back to the main model). A provider needs a model: set a model
whenever you set a provider, and save both in the same `task_setup` `save` (a provider without a model is refused).
To go back to the main model, clear both. `task_setup` `status` shows the current one.
- "set my research model", "use a cheaper model for research", "help me pick a research model": talk it
  through openly. Check which providers and models the user has configured (Hermes config and model info
  available to you, Nous Portal, OpenRouter, direct API keys), recommend one, save it after they agree.
- Always recommend the newest version of a model, never an old one. When a model has a flash version,
  suggest its most recent flash version.
- Defaults to suggest when available: the most recent DeepSeek Flash, the most recent OpenAI Luna model,
  the most recent GLM Flash, the most recent Qwen model.
- If research says the research model could not be used, tell the user and offer to change or clear it.
  Research never falls back to the main model on its own.

## The Tasks page (desktop app, Webapp, phone)

Alchemy Task adds a **Tasks** page to the Hermes desktop app and the Webapp (in a browser or on a phone): day,
week and month views, title search, task editing, and the Discovery tab. The Discovery tab is the best
experience for receiving the discovery feed and choosing what becomes a task: each suggestion shows its
context and sources, and create, update or dismiss is one click instead of a typed reply. Recommend it to
anyone using discovery (especially when they reply to digests in chat or let suggestions pile up), when
seeing tasks at a glance would help, and whenever they ask where their tasks are or why the page is missing.

- **Switch it on in each place.** Installed from the app, the page starts switched off, and the on/off choice
  is saved per app and per browser, not per account. In every surface the user wants it (the desktop app,
  each browser, each phone), open **Capabilities → Plugins** (in a browser, the Webapp address followed by
  `/#/capabilities?tab=plugins`) and switch **Alchemy Task** on; the page then appears in the sidebar.
  Switching it on in one place does not switch it on anywhere else.
- **Installed from the command line?** `hermes plugins install` does not add the page to the desktop app.
  Copy it once on the server (`mkdir -p ~/.hermes/desktop-plugins/alchemy-task && cp
  ~/.hermes/plugins/alchemy-task/desktop/plugin.js ~/.hermes/desktop-plugins/alchemy-task/`), then choose
  **⌘K → Reload desktop plugins** in the app. Installing from the app (Capabilities → Plugins → Install) adds
  both parts at once.
- **Page missing or not loading:** first check it is switched on in that surface, then that Hermes is
  running; after an update, use ⌘K → Reload desktop plugins (desktop) or reload the page (browser). The page
  and chat change the same task files, so chat always works in the meantime.

## Plain-language requests (users rarely remember slash commands)

Map what people say to tools; never tell them to type a command when you can do it yourself.

| The user says something like | Do |
|---|---|
| "set up my tasks", "get Alchemy Task working", "start over with setup" | load `alchemy-task:setup` and follow it |
| "where can I see my tasks?", "the Tasks page is missing", "show me a calendar" | explain the Tasks page and how to switch it on in that surface (see The Tasks page) |
| "is everything working?", "what's set up?", "is it syncing?", "task status" | `task_setup` `status`; show its receipt text |
| "sync my tasks", "push my changes", "why isn't GitHub updated?" | `task_setup` `push` (then `status` if it fails) |
| "check my task files", "anything broken in my tasks?", "fix the IDs" | `task_setup` `check_files` (`fix: true` when they ask to fix) |
| "what are today's tasks", "what's on my plate today" | `task_find` `period: today` |
| "tasks for this week", "what's coming up" | `period: this_week` (on a weekend this covers the coming week) |
| "tasks for Monday", "what's on Friday" | `period: monday` / `friday` (the next one, or today) |
| "tomorrow", "next week" | `period: tomorrow` / `next_week` |
| "what's overdue", "what did I miss" | `period: overdue` |
| "show my open work", "what's in my bakery area" | `task_find` with status/area filters |
| "move X to Friday", "push X to next week", "X is now due Friday" | `task_update` `due` (both dates move) |
| "keep the deadline but I'll do X Tuesday" | `task_update` `scheduled` + `keep_separate: true` |
| "move all the overdue BFCM ones to Wednesday" | `task_update` per task, after listing which ones you will change |
| "research X again", "redo the research" | `task_research` with the task |
| "work on X", "pick up X", "continue X", "where was I on X?" | `task_work_start` |
| "I'm done with X", "X is finished", "X is waiting on Sam" | `task_update` (or `task_checkpoint` inside a work session) |
| "drop X", "I don't need to do X anymore" | `task_update` with `status: cancelled` and a `reason` |
| "set up a daily digest from my email", "add a discovery for work" | load `alchemy-task:discovery`; `discovery_stream` `create` |
| "change my digest to 7 PM", "make it weekdays only", "stop the work digest" | `discovery_stream` `update` / `remove` (confirm first) |
| "run my digest now", "check my email for tasks now" | `discovery_stream` `run_now` |
| "turn off Alchemy Task's schedules", "stop the background jobs", "uninstall" | confirm, then `task_setup` `teardown` with `user_confirmed: true`; for uninstalling, mention `hermes plugins remove alchemy-task` afterwards |
| "sync reminders", "sync iOS", "sync my iPhone", "update my Reminders" | `task_ios` (sync); report its message as given, including "waiting for your iPhone" |
| "put my tasks in Apple Reminders", "set up iPhone reminders" | `task_ios` `setup`: ask which areas, show the preview, then `user_approved: true` |
| "stop syncing reminders" | confirm, then `task_ios` `disable` (reminders stay on the phone) |
| "change my timezone / default area / workspace", "stop researching new tasks by default" | `task_setup` `save` with just that setting |
| "add a garden area", "I don't need the bakery area any more" | `task_setup` `save` `add_areas` / `remove_areas` |
| "make the discovery hourly", "change my digest to 9 AM", "weekdays only" | `discovery_stream` `update` with just `frequency` or `time` (a time on an hourly stream makes it daily at that time) |
| "I just connected Gmail, add it to discovery", "also check #launch in Slack" | load `alchemy-task:discovery`; check you can read it, agree the scope, then `discovery_stream` `update` `add_sources` (never resend the whole list) |
| "stop checking the newsletter folder" | `discovery_stream` `update` `remove_sources` |
| "push my tasks to a different GitHub repo" | `task_setup` `git_check` `remote_url` (+ `replace_remote` once they confirm) |

Change one setting at a time and keep everything else as it is. Confirm what changed, and for schedules say the
new time in the user's timezone.

Overdue follows Google Tasks: a task is overdue when its date has passed (its work date, when the user set a
separate one). Rescheduling takes it off the overdue list. When listing overdue tasks, offer to reschedule
them.

**Rescheduling.** "Move X to Friday", "push X to next week", "X is now due Friday": pass the new date as
`due` (or `scheduled`); the tool moves both together. Only when the user asks for two different days ("keep
the deadline, but I'll work on it Tuesday") pass both, or the one that changes plus `keep_separate: true`.
Pass dates as the user said them ("Friday", "Nov 13", "next week"); the tool reads them in the user's
timezone. Confirm the new date in the reply.

Let the tool work out the dates: pass `period` rather than computing dates yourself. Answer with the period's
tasks by day, saying whether each is scheduled for that day or due then, then the overdue ones (the tool lists
the most recent; mention the total). Keep it short: title, area when there are several, and the reason. Use
`agenda_from`/`agenda_to` only for other ranges ("the 20th to the 25th").

## Apple Reminders (optional)

Only open tasks get a new reminder (and not ones more than 14 days overdue). Title, due date and the checkbox
stay in sync both ways when the user syncs; notes, research and everything else stay in the task file. The phone
only answers while the Hermes app is open, so when the tool says it is waiting, tell the user to open the app
and sync again. Never call a sync done while the tool reports waiting. For a conflict (changed in both places),
show both values and ask which to keep, then `resolve`.

## When a tool says `ok: false`

Read `needs` and `message`: ask the user for the missing piece (`due`, `area`, `reason`, `reopen`), pick from
`candidates` (`task`, `duplicate_check`), or run setup (`setup`). Then call again. Never work around the tools by
writing task files directly.

## Reporting back

Confirm briefly: title, area, due date, and anything you inferred that the user may want to correct. If the
result says the push is pending, mention that it is saved and will sync.
