import type { ChildOpenArgs, ChildPiece, On, PromptSubmitInput } from 'claude-code'
import { expect, mock, test, type Engine, type MockClock } from 'claude-code/testing'

import type { PrismVoiceBand } from '../types'

// Nothing sits beneath the plugin: the hooks here stand for the engine and for the bridge
// child. A call on `$` is answered `{ value }`; an event by its own result.

type Line = Record<string, unknown>

/** A promise the test settles by hand. */
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(settle => (resolve = settle))
  return { promise, resolve }
}

/** The bridge child: what the plugin opened and sent, and the lines it reads back. */
function fakeBridge(on: On) {
  const opened: ChildOpenArgs[] = []
  const received: Line[] = []
  const pieces: ChildPiece[] = []
  const closed = deferred<void>()
  let wake: (() => void) | undefined
  let refusing = false

  const push = (piece: ChildPiece) => {
    pieces.push(piece)
    wake?.()
  }
  on('process.open', (_, e) => {
    opened.push(e)
    return { value: { pid: 4242 } }
  })
  on('process.read', async () => {
    while (pieces.length === 0) await new Promise<void>(woken => (wake = woken))
    return { value: pieces.shift()! }
  })
  on('process.send', (_, e) => {
    if (refusing) throw new Error('prism-voice: $.process(uv) aborted')
    for (const line of e.text.split('\n').filter(Boolean)) received.push(JSON.parse(line))
    return { value: undefined }
  })
  on('process.close', () => {
    closed.resolve()
    return { value: undefined }
  })

  return {
    opened,
    received,
    closed: closed.promise,
    /** The bridge writes one command line to its stdout. */
    say: (command: Line) => push({ stream: 'stdout', text: JSON.stringify(command) + '\n' }),
    /** The child exits on its own. */
    exit: (code: number) => push({ exit: { code, signal: null } }),
    /** The engine cuts sends off, as it does a stopped turn's last ones. */
    refuseSends: () => (refusing = true),
    of: (type: string) => received.filter(line => line.type === type),
  }
}

/** The engine pieces every test needs: the session, the command, and the transcript. */
function engine(on: On) {
  const shown = { transcript: [] as string[], debug: [] as string[] }
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('command.register', () => ({ value: { command: 'prism' } }))
  on('ui.log', (_, e) => {
    if (e.to === 'debug') shown.debug.push(e.text)
    else shown.transcript.push(e.text)
    return { value: undefined }
  })
  on('process.hookEnv', () => ({ value: { CLAUDE_PLUGIN_DATA: '/data/prism-voice' } }))
  return shown
}

/** The person types `/prism <args>` in the terminal. */
function prism($: Engine, args = '') {
  return $.command.run({
    command: 'prism',
    args,
    origin: { kind: 'composer' },
    presentation: { isFullscreen: false, columns: 100 },
  })
}

async function startVoice($: Engine, clock: MockClock) {
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await prism($)
  await clock.settle()
}

const KEY = 'rk-test-0123456789'
const PAGE = 'http://localhost:8790/t0ken/'

/** A view line from the bridge: the band's whole state. */
function view(fields: Partial<PrismVoiceBand>): Line {
  return { type: 'view', voice: 'listening', muted: false, work: 'idle', task: '', page: PAGE,
           reach: 'window', notice: '', tip: '', ...fields }
}

const SURFACES = ['terminal', 'vscode', 'desktop'] as const
const BAND = {
  plugin: 'prism-voice',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 10,
    bodyColumns: 100,
    scroll: { offset: 0, bodyRows: 10 },
    view: {},
  },
} as const

test('/prism starts the bridge with the key in its environment, not its argv', { options: { rime_api_key: KEY, delegation: 'tool', port: 9001 } }, async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)

  await startVoice($, clock)

  expect(bridge.opened.length).toBe(1)
  const [open] = bridge.opened as [ChildOpenArgs]
  expect(open.argv.at(-1)).toBe('prism-voice-bridge')
  expect(open.argv.join(' ')).not.toContain(KEY)
  expect(open.env?.RIME_API_KEY).toBe(KEY)
  expect(open.env?.PRISM_VOICE_DELEGATION).toBe('tool')
  expect(open.env?.PRISM_VOICE_PORT).toBe('9001')
  expect(open.env?.PRISM_VOICE_DATA_DIR).toBe('/data/prism-voice')
  expect(open.env?.PRISM_VOICE_PROGRESS_LINES).toBe('true')
})

test('/prism tells the bridge the session so far: prompts and replies, no tool output', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const asked: unknown[] = []
  on('session.messages', (_, e) => {
    asked.push(e)
    return { value: [
      { role: 'user', text: 'add unit conversions to the calculator', toolUses: [] },
      { role: 'assistant', text: '', toolUses: [{ tool_use_id: 'tu1', tool: 'Bash', input: { command: 'pytest' } }] },
      { role: 'user', text: '', toolUses: [], toolResults: [{ tool_use_id: 'tu1', text: '3 passed TOOL-OUTPUT', isError: false }] },
      { role: 'user', text: 'TOOL-OUTPUT as text', toolUses: [], toolResults: [{ tool_use_id: 'tu2', text: 'x', isError: false }] },
      { role: 'assistant', text: 'Added feet to meters, with tests.', toolUses: [] },
    ] }
  })
  await startVoice($, clock)

  expect(asked).toEqual([{ last: 40 }])
  expect(bridge.of('history')).toEqual([{ type: 'history', messages: [
    { role: 'user', text: 'add unit conversions to the calculator' },
    { role: 'assistant', text: 'Added feet to meters, with tests.' },
  ] }])
})

test('/prism tells the bridge where this project\'s memory is: its root, transcripts and Claude Code\'s notes', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const usages: unknown[] = []
  on('session.root', () => ({ value: '/work' }))
  on('session.info', () => ({ value: { transcriptPath: '/config/projects/-work/s1.jsonl' } }))
  on('session.usage', (_, e) => {
    usages.push(e)
    return { value: { context: { breakdown: { memoryFiles: [
      { path: '/work/CLAUDE.md', type: 'Project', tokens: 40 },
      { path: '/config/projects/-work/memory/MEMORY.md', type: 'AutoMem', tokens: 19 },
    ] } } } }
  })
  await startVoice($, clock)

  const [open] = bridge.opened as [ChildOpenArgs]
  expect(open.env?.PRISM_VOICE_MEMORY).toBe('true')
  expect(open.env?.PRISM_VOICE_PROJECT).toBe('/work')
  expect(open.env?.PRISM_VOICE_TRANSCRIPT).toBe('/config/projects/-work/s1.jsonl')
  expect(open.env?.PRISM_VOICE_CLAUDE_MEMORY).toBe('/config/projects/-work/memory/MEMORY.md')
  // The local estimate: it sends nothing to the model.
  expect(usages).toEqual([{ breakdown: 'summary' }])
})

test('with memory off, the bridge is told so and where nothing is', { options: { memory: false } }, async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('session.root', () => ({ value: '/work' }))
  on('session.info', () => ({ value: { transcriptPath: '/config/projects/-work/s1.jsonl' } }))
  await startVoice($, clock)

  const [open] = bridge.opened as [ChildOpenArgs]
  expect(open.env?.PRISM_VOICE_MEMORY).toBe('false')
  expect(open.env?.PRISM_VOICE_PROJECT).toBeUndefined()
  expect(open.env?.PRISM_VOICE_TRANSCRIPT).toBeUndefined()
  expect(open.env?.PRISM_VOICE_CLAUDE_MEMORY).toBeUndefined()
})

test('a fresh session sends no history', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('session.messages', () => ({ value: [] }))
  await startVoice($, clock)
  expect(bridge.of('history')).toEqual([])
})

test('with progress lines off, the bridge is told so', { options: { progress_lines: false } }, async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  const [open] = bridge.opened as [ChildOpenArgs]
  expect(open.env?.PRISM_VOICE_PROGRESS_LINES).toBe('false')
})

test('a submit line becomes the user\'s prompt, and its turn is named for the task', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const submitted = deferred<PromptSubmitInput>()
  on('prompt.submit', (_, e) => {
    submitted.resolve(e)
    return { text: e.text, origin: e.origin }
  })
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  await startVoice($, clock)

  bridge.say({ type: 'submit', task: 't1', text: 'Fix the failing test', request: 'fix the failing test' })
  const prompt = await submitted.promise
  expect(prompt.text).toBe('Fix the failing test')
  expect(prompt.origin).toEqual({ kind: 'plugin', name: 'prism-voice', asUser: true })

  await $.turn.start({ text: 'Fix the failing test', turnId: 'turn-1' })
  await clock.settle()
  expect(bridge.of('turn.started')).toEqual([{ type: 'turn.started', turn: 'turn-1', task: 't1', text: 'Fix the failing test' }])
  // A plugin's own prompt is not news to Prism: no `typed`.
  expect(bridge.of('typed')).toEqual([])
})

test('a typed prompt reaches the bridge as typed, before the engine takes it', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const typedBefore: number[] = []
  on('prompt.submit', (_, e) => {
    typedBefore.push(bridge.of('typed').length)
    return { text: e.text, origin: e.origin }
  })
  await startVoice($, clock)

  await $.prompt.submit({ text: 'rename foo to bar', origin: { kind: 'composer' }, wait: false })
  await $.prompt.submit({ text: '/prism', origin: { kind: 'composer' }, wait: false, command: { name: 'prism', args: '' } })
  await $.prompt.submit({ text: 'Fix the test', origin: { kind: 'plugin', name: 'prism-voice' }, wait: false })
  await $.prompt.submit({ text: 'Background task done', origin: { kind: 'task-notification' }, wait: false })
  await clock.settle()

  expect(bridge.of('typed')).toEqual([{ type: 'typed', text: 'rename foo to bar' }])
  // The turn of a typed prompt starts after the engine took it; the bridge must know first.
  expect(typedBefore[0]).toBe(1)
})

test('Claude Code\'s suggested next prompt reaches the bridge, and the prompt box still shows it', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const shown: string[] = []
  on('prompt.suggest', (_, e) => {
    shown.push(e.text)
    return { isShown: true }
  })
  await startVoice($, clock)

  await $.prompt.suggest({ text: 'run the tests', origin: { kind: 'suggestion' } })
  await $.prompt.suggest({ text: 'try /easel', origin: { kind: 'plugin', name: 'easel' } })
  await clock.settle()

  // Another plugin's proposal is not Claude Code's guess at the person's next prompt.
  expect(bridge.of('suggested')).toEqual([{ type: 'suggested', text: 'run the tests' }])
  expect(shown).toEqual(['run the tests', 'try /easel'])
})

test('a call ended by voice leaves the band saying so, and how to start again', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)

  bridge.say(view({ voice: 'closed', notice: 'You ended the call.' }))
  bridge.exit(0)
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    const line = await ui.find({ type: 'Text', text: /stopped/ })
    expect(line?.text).toBe('Prism voice stopped: You ended the call. /prism to start it again.')
    expect(await ui.find({ type: 'Button' })).toBeUndefined()
    await ui.unmount()
  }
})

test('in a live call the band shows the bridge\'s tip under the call\'s line, and only then', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)

  bridge.say(view({ voice: 'listening', tip: 'say "another voice"' }))
  await clock.settle()
  let ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /^Tip:/ }))?.text).toBe('Tip: say "another voice"')
  await ui.unmount()

  bridge.say(view({ voice: 'closed', notice: 'You ended the call.', tip: 'say "another voice"' }))
  await clock.settle()
  ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /^Tip:/ })).toBeUndefined()
  await ui.unmount()
})

test('only main-loop turns reach the bridge', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
  await startVoice($, clock)

  await $.turn.start({ text: 'look around', turnId: 'sub-1', agentId: 'agent-7' })
  await $.turn.complete({ answer: 'found it', durationMs: 5, isAborted: false, turnId: 'sub-1', agentId: 'agent-7', reason: 'answer' })
  await $.turn.start({ text: 'ship it', turnId: 'turn-2' })
  await $.turn.complete({ answer: 'Shipped.', durationMs: 9, isAborted: false, turnId: 'turn-2', reason: 'answer' })
  await clock.settle()

  expect(bridge.of('turn.started')).toEqual([{ type: 'turn.started', turn: 'turn-2', task: null, text: 'ship it' }])
  expect(bridge.of('turn.ended')).toEqual([{ type: 'turn.ended', turn: 'turn-2', answer: 'Shipped.', reason: 'answer' }])
})

test('an abort line stops that turn', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const aborted = deferred<string>()
  on('turn.abort', (_, e) => {
    aborted.resolve(e.turnId)
    return { value: undefined }
  })
  await startVoice($, clock)

  bridge.say({ type: 'abort', turn: 'turn-3' })
  expect(await aborted.promise).toBe('turn-3')
})

const STOPPED_NOTE = 'The user pressed Stop on this request before it finished: "Write a changelog".'

/** The engine beneath the plugin: each prompt as it reaches the model, its context included. */
function promptsReached(on: On) {
  const reached: PromptSubmitInput[] = []
  on('prompt.submit', (_, e) => {
    reached.push(e)
    return { text: e.text, context: e.context, origin: e.origin }
  })
  return reached
}

test('after the band\'s Stop, the next prompt Claude Code reads carries the note, and only that one', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const reached = promptsReached(on)
  on('turn.abort', () => ({ value: undefined }))
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  await startVoice($, clock)

  bridge.say({ type: 'abort', turn: 'turn-3', note_for_next_prompt: STOPPED_NOTE })
  await clock.settle()
  await $.prompt.submit({ text: '/cost', origin: { kind: 'composer' }, wait: false, command: { name: 'cost', args: '' } })
  bridge.say({ type: 'submit', task: 't2', text: 'Add a modulo function' })
  await clock.settle()
  await $.turn.start({ text: `${STOPPED_NOTE}\n\nAdd a modulo function`, turnId: 'turn-5' })
  await $.prompt.submit({ text: 'and run the tests', origin: { kind: 'composer' }, wait: false })
  await clock.settle()

  // The turn that runs it is still the voice task's.
  expect(bridge.of('turn.started').map(line => line.task)).toEqual(['t2'])

  // The slash command is no prompt to the model; the spoken one after it carries the note, in
  // its text, as a plugin can give its own prompt no context.
  expect(reached.map(e => [e.text, e.context])).toEqual([
    ['/cost', undefined],
    [`${STOPPED_NOTE}\n\nAdd a modulo function`, undefined],
    ['and run the tests', undefined],
  ])
})

test('after the band\'s Stop, a prompt typed next carries the note as context', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const reached = promptsReached(on)
  on('turn.abort', () => ({ value: undefined }))
  await startVoice($, clock)

  bridge.say({ type: 'abort', turn: 'turn-3', note_for_next_prompt: STOPPED_NOTE })
  await clock.settle()
  await $.prompt.submit({ text: 'rename foo to bar', origin: { kind: 'composer' }, wait: false })
  bridge.say({ type: 'submit', task: 't2', text: 'Add a modulo function' })
  await clock.settle()

  expect(reached.map(e => [e.text, e.context])).toEqual([
    ['rename foo to bar', [STOPPED_NOTE]],
    ['Add a modulo function', undefined],
  ])
})

test('a stop with no note, or one whose turn had already ended, adds nothing to the next prompt', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  const reached = promptsReached(on)
  on('turn.abort', (_, e) => {
    if (e.turnId === 'turn-ended') throw new Error('turn-ended is not the running turn')
    return { value: undefined }
  })
  await startVoice($, clock)

  // Prism's stop tool: the user's own words go with the next voice request instead.
  bridge.say({ type: 'abort', turn: 'turn-4', note_for_next_prompt: '' })
  // The turn ended on its own before the band's Stop reached it: nothing was stopped.
  bridge.say({ type: 'abort', turn: 'turn-ended', note_for_next_prompt: STOPPED_NOTE })
  await clock.settle()
  bridge.say({ type: 'submit', task: 't3', text: 'Commit the changes' })
  await clock.settle()

  expect(reached.map(e => [e.text, e.context])).toEqual([['Commit the changes', undefined]])
})

test('a permission no hook decided is announced to the bridge', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('classic.PermissionRequest', () => ({}))
  await startVoice($, clock)

  await $.classic.PermissionRequest({ tool_name: 'Bash', tool_input: { command: 'rm -rf build' } })
  await clock.settle()

  expect(bridge.of('permission')).toEqual([{ type: 'permission', tool: 'Bash', target: 'rm -rf build' }])
})

test('a web search names its query, so Prism can say what it searches for', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('classic.PermissionRequest', () => ({}))
  await startVoice($, clock)

  await $.classic.PermissionRequest({ tool_name: 'WebSearch', tool_input: { query: "what's new in Python 3.14" } })
  await clock.settle()

  expect(bridge.of('permission')).toEqual([{ type: 'permission', tool: 'WebSearch', target: "what's new in Python 3.14" }])
})

test('session state goes to the bridge', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('session.state', (_, e) => ({ status: e.status }))
  await startVoice($, clock)

  await $.session.state({ status: 'waiting', waitingFor: 'permission prompt' })
  await clock.settle()

  expect(bridge.of('state')).toEqual([{ type: 'state', status: 'waiting', waiting_for: 'permission prompt' }])
})

test('a send the engine cuts off, as it does when a turn is stopped, stays out of the transcript', async ($, on) => {
  const shown = engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('session.state', (_, e) => ({ status: e.status }))
  await startVoice($, clock)

  bridge.refuseSends()
  await $.session.state({ status: 'idle' })
  await clock.settle()

  // A bridge that is really gone says so when it exits; a lost line is only worth the debug log.
  expect(shown.transcript).toEqual([])
  expect(shown.debug.some(line => line.includes('could not reach the bridge'))).toBe(true)
})

test('/prism off closes the bridge at once: nothing is sent after, and /prism starts a new one', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('session.state', (_, e) => ({ status: e.status }))
  await startVoice($, clock)

  await prism($, 'off')
  await bridge.closed
  await $.session.state({ status: 'idle' })
  await prism($)
  await clock.settle()

  expect(bridge.of('state')).toEqual([])
  expect(bridge.of('open')).toEqual([])
  expect(bridge.opened.length).toBe(2)
})

test('without uv, /prism says that uv is missing and where to get it, and tries again next time', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  let opens = 0
  on('process.open', () => {
    opens += 1
    // What Claude Code 2.1.351 rejects with when the executable isn't on its PATH.
    return { deny: '$.process.spawn(uv) failed to start: ENOENT: Executable not found in $PATH: "uv"' }
  })
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

  const answer = await prism($)
  await clock.settle()

  expect(answer.text).toContain('needs uv')
  expect(answer.text).toContain('https://docs.astral.sh/uv/getting-started/installation/')
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Prism/ })).toBeUndefined()
  await ui.unmount()
  await prism($)
  expect(opens).toBe(2)
})

test('a bridge that exits on its own says why, in the band and the transcript, and /prism starts again', async ($, on) => {
  const shown = engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)

  bridge.say(view({ voice: 'closed', page: '', notice: 'No Rime API key. Set it with /plugin configure.' }))
  bridge.exit(2)
  await clock.settle()

  expect(shown.transcript).toContain('prism-voice: No Rime API key. Set it with /plugin configure.')
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    const line = await ui.find({ type: 'Text', text: /stopped/ })
    expect(line?.text).toBe('Prism voice stopped: No Rime API key. Set it with /plugin configure. /prism to start it again.')
    await ui.unmount()
  }
  await prism($)
  await clock.settle()
  expect(bridge.opened.length).toBe(2)
})

const VOICE_PROMPT = 'By voice. User: read the word in color.txt'
const VOICE_REQUEST = 'read the word in color.txt'

/** A voice request the bridge submits, and the turn that runs it starting. */
async function voiceTurnStarts($: Engine, clock: MockClock, bridge: ReturnType<typeof fakeBridge>, turnId: string) {
  bridge.say({ type: 'submit', task: 't1', text: VOICE_PROMPT, request: VOICE_REQUEST })
  await clock.settle()
  await $.turn.start({ text: VOICE_PROMPT, turnId })
  await clock.settle()
}

/** The lines the plugin sent the bridge from `from` on, turn events only. */
function turnLines(bridge: ReturnType<typeof fakeBridge>, from: number): Line[] {
  return bridge.received.slice(from).filter(line => String(line.type).startsWith('turn.'))
}

test('a voice result that comes while voice is off goes to the next bridge, once', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('prompt.submit', (_, e) => ({ text: e.text, origin: e.origin }))
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
  await startVoice($, clock)
  await voiceTurnStarts($, clock, bridge, 'turn-1')

  bridge.say(view({ voice: 'closed', notice: 'You ended the call.' }))
  bridge.exit(0) // A goodbye by voice: the bridge exits while Claude Code works on.
  await clock.settle()
  await $.turn.complete({ answer: 'The word is turquoise.', durationMs: 9, isAborted: false, turnId: 'turn-1', reason: 'answer' })
  await clock.settle()

  let from = bridge.received.length
  await prism($)
  await clock.settle()
  expect(bridge.opened.length).toBe(2)
  expect(turnLines(bridge, from)).toEqual([
    { type: 'turn.from_earlier_call', turn: 'turn-1', request: VOICE_REQUEST },
    { type: 'turn.ended', turn: 'turn-1', answer: 'The word is turquoise.', reason: 'answer' },
  ])

  // The new bridge has it now: the one after that is not told again.
  await prism($, 'off')
  await bridge.closed
  from = bridge.received.length
  await prism($)
  await clock.settle()
  expect(turnLines(bridge, from)).toEqual([])
})

test('a voice request still running when voice went off is the next bridge\'s to hear end', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('prompt.submit', (_, e) => ({ text: e.text, origin: e.origin }))
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
  await startVoice($, clock)
  await voiceTurnStarts($, clock, bridge, 'turn-1')
  await prism($, 'off')
  await bridge.closed

  const from = bridge.received.length
  await prism($)
  await clock.settle()
  await $.turn.complete({ answer: 'The word is turquoise.', durationMs: 9, isAborted: false, turnId: 'turn-1', reason: 'answer' })
  await clock.settle()
  expect(turnLines(bridge, from)).toEqual([
    { type: 'turn.from_earlier_call', turn: 'turn-1', request: VOICE_REQUEST },
    { type: 'turn.ended', turn: 'turn-1', answer: 'The word is turquoise.', reason: 'answer' },
  ])
})

test('a result the bridge heard before the call ended, or a typed request\'s, is not told to the next bridge', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('prompt.submit', (_, e) => ({ text: e.text, origin: e.origin }))
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
  await startVoice($, clock)
  await voiceTurnStarts($, clock, bridge, 'turn-1')
  await $.turn.complete({ answer: 'The word is turquoise.', durationMs: 9, isAborted: false, turnId: 'turn-1', reason: 'answer' })
  await $.turn.start({ text: 'rename foo to bar', turnId: 'turn-2' })
  await clock.settle()
  await prism($, 'off')
  await bridge.closed
  await $.turn.complete({ answer: 'Renamed.', durationMs: 9, isAborted: false, turnId: 'turn-2', reason: 'answer' })
  await clock.settle()

  const from = bridge.received.length
  await prism($)
  await clock.settle()
  expect(bridge.opened.length).toBe(2)
  expect(turnLines(bridge, from)).toEqual([])
})

test('/prism again while it runs asks the bridge to show its window', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say({ type: 'ready', url: 'http://127.0.0.1:5000/tok/' })
  await clock.settle()

  await prism($)
  await clock.settle()

  expect(bridge.opened.length).toBe(1)
  expect(bridge.of('open')).toEqual([{ type: 'open' }])
})

test('when another session took the voice, the band says so without Mute, and /prism here takes it back', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say(view({ voice: 'moved', work: 'working', task: 'add a test for the parser' }))
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^Prism: / }))?.text).toBe(
      'Prism: voice moved to another session. /prism here takes it back.',
    )
    expect(await ui.find({ type: 'Button', key: 'mute' })).toBeUndefined()
    // The work goes on in this session, and Stop still stops it.
    expect(await ui.find({ type: 'Button', key: 'stop' })).toBeDefined()
    await ui.unmount()
  }

  const reply = await prism($)
  await clock.settle()
  expect(reply.text).toBe('Taking the voice back from the other session. Its controls are above the prompt.')
  expect(bridge.opened.length).toBe(1)
  expect(bridge.of('open')).toEqual([{ type: 'open' }])
})

test('each main-loop step reaches the bridge with the tools it called and what they touched', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('turn.step', async function* (_, e) {
    return {
      turnId: e.turnId,
      index: e.index,
      answer: 'Running the tests.',
      toolUses: [
        { name: 'Bash', input: { command: 'npm test', description: 'Run tests' } },
        { name: 'Edit', input: { file_path: '/work/src/app.ts', old_string: 'a', new_string: 'b' } },
        { name: 'TodoWrite', input: { todos: [] } },
      ],
      stopReason: 'tool_use' as const,
      usage: null,
    }
  })
  await startVoice($, clock)

  for (const input of [
    { turnId: 'turn-4', index: 0, model: 'm', messageCount: 1 },
    { turnId: 'sub-4', index: 0, model: 'm', messageCount: 1, agentId: 'agent-2' },
  ]) {
    const stream = $.turn.step(input)
    for await (const _ of stream);
    await stream.result
  }
  await clock.settle()

  expect(bridge.of('turn.step')).toEqual([{
    type: 'turn.step',
    turn: 'turn-4',
    text: 'Running the tests.',
    tools: [
      { name: 'Bash', target: 'npm test' },
      { name: 'Edit', target: '/work/src/app.ts' },
      { name: 'TodoWrite', target: '' },
    ],
  }])
})

test('a permission a hook already decided, or a subagent\'s, is not announced', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  on('classic.PermissionRequest', (_, e) =>
    (e.tool_name === 'Read' ? { decision: { behavior: 'allow' as const } } : {}))
  await startVoice($, clock)

  await $.classic.PermissionRequest({ tool_name: 'Read', tool_input: { file_path: '/work/a' } })
  await $.classic.PermissionRequest({ tool_name: 'Bash', tool_input: { command: 'ls' }, agent_id: 'agent-3' })
  await clock.settle()

  expect(bridge.of('permission')).toEqual([])
})


// --- The band above the prompt -----------------------------------------------------------------

test('the band shows the call and the work, with Mute and Stop, on terminal, VS Code and desktop', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say(view({ voice: 'listening', work: 'working', task: 'fix the failing test' }))
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^Prism: / }))?.text).toBe('Prism: listening')
    expect((await ui.find({ type: 'Text', text: /^Claude Code: / }))?.text).toBe('Claude Code: working on “fix the failing test”')
    expect((await ui.find({ type: 'Button', key: 'mute' }))?.text).toBe('Mute')
    await ui.press({ key: 'mute' })
    await ui.press({ key: 'stop' })
    await ui.unmount()
  }
  expect(bridge.of('mute')).toEqual(SURFACES.map(() => ({ type: 'mute', muted: true })))
  expect(bridge.of('stop')).toEqual(SURFACES.map(() => ({ type: 'stop' })))
})

test('muted, the band says so and its button unmutes', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say(view({ voice: 'speaking', muted: true }))
  await clock.settle()

  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /^Prism: / }))?.text).toBe('Prism: speaking (mic muted)')
  expect((await ui.find({ type: 'Button', key: 'mute' }))?.text).toBe('Unmute')
  // Nothing for Claude Code to stop: no Stop button.
  expect(await ui.find({ type: 'Button', key: 'stop' })).toBeUndefined()
  await ui.press({ key: 'mute' })
  expect(bridge.of('mute')).toEqual([{ type: 'mute', muted: false }])
  await ui.unmount()
})

test('paused, the band says how to resume, and Mute stays: the mic is what resumes it', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say(view({ voice: 'paused', notice: 'Paused while nothing runs. Speak to resume.' }))
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^Prism: / }))?.text).toBe('Prism: paused, speak to resume')
    expect((await ui.find({ type: 'Button', key: 'mute' }))?.text).toBe('Mute')
    await ui.unmount()
  }
  bridge.say(view({ voice: 'paused', muted: true }))
  await clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /^Prism: / }))?.text).toBe('Prism: paused (mic muted; unmute and speak to resume)')
  await ui.unmount()
})

test('a permission prompt shows as waiting for your OK in the terminal', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  bridge.say(view({ work: 'confirm', task: 'clean the build' }))
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^Claude Code: / }))?.text).toBe('Claude Code: waiting for your OK in the terminal')
    expect(await ui.find({ type: 'Button', key: 'stop' })).toBeDefined()
    await ui.unmount()
  }
})

test('before the page is open, the band gives its link; on another machine, how to forward the port', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)

  bridge.say(view({ voice: 'waiting for page', reach: 'link' }))
  await clock.settle()
  const local = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect((await local.find({ type: 'Link' }))?.text).toBe(PAGE)
  expect(await local.find({ type: 'Button', key: 'mute' })).toBeUndefined()
  await local.unmount()

  bridge.say(view({ voice: 'waiting for page', reach: 'remote' }))
  await clock.settle()
  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Link' }))?.text).toBe(PAGE)
    expect((await ui.find({ type: 'Text', text: /forward/ }))?.text).toBe(
      'on your computer. VS Code forwards the port; over SSH: ssh -L 8790:localhost:8790 <this host>')
    await ui.unmount()
  }
})

test('the page link never shrinks: VS Code opens the URL it reads on screen, so a wrapped one is a 404', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await startVoice($, clock)
  // The fullest band: the longest hint, and a Stop button.
  bridge.say(view({ voice: 'waiting for page', reach: 'remote', work: 'working', task: 'fix the failing test' }))
  await clock.settle()

  for (const surface of SURFACES) {
    const ui = await $.ui.mount({ ...BAND, surface })
    const boxes = await ui.findAll({ type: 'Box' })
    const linkBox = boxes.find(box => box.children.some(child => (child as { type?: string }).type === 'Link'))
    // A Box that shrinks wraps the URL inside it; one that holds only the link never does.
    expect(linkBox?.props.flexShrink).toBe(0)
    expect(linkBox?.children).toHaveLength(1)
    await ui.unmount()
  }
})

test('with voice off, the band draws nothing of its own', async ($, on) => {
  engine(on)
  const clock = mock.clock(on)
  const bridge = fakeBridge(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

  let ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Prism/ })).toBeUndefined()
  await ui.unmount()

  await prism($)
  bridge.say(view({}))
  await clock.settle()
  await prism($, 'off')
  ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Prism/ })).toBeUndefined()
  await ui.unmount()
})

test('after a reload, a band the old copy stored is not shown: its bridge is gone', async ($, on) => {
  engine(on)
  const stored = view({ voice: 'listening', work: 'working', task: 'old work' })
  const { type: _, ...value } = stored
  // What the copy before the reload wrote stays in $.state through it.
  let band: unknown = { shape: 'band-1', value }
  let version = 1
  on('state.get', () => ({ value: { value: band, version } }))
  on('state.set', (_, e) => {
    band = e.value
    version += 1
    return { value: { isSet: true, version } }
  })
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Prism/ })).toBeUndefined()
  await ui.unmount()
})
