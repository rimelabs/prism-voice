import type { Child, EngineInterface as Engine, PluginOptions, Register } from 'claude-code'

// The plugin is a relay. It runs the voice bridge (src/prism_voice) as a held child, tells it
// what happens in this session, one JSON line per event on its stdin, and carries out what
// the bridge asks on its stdout: submit a prompt, stop a turn, show a status line.
// The wire protocol is src/prism_voice/wire.py; all call state lives in the bridge.

/** What the plugin tells the bridge. */
type SessionEvent =
  | { type: 'typed'; text: string }
  | { type: 'turn.started'; turn: string; task: string | null; text: string }
  | { type: 'turn.step'; turn: string; text: string; tools: { name: string; target: string }[] }
  | { type: 'turn.ended'; turn: string; answer: string; reason: string }
  | { type: 'permission'; tool: string; target: string }
  | { type: 'state'; status: string; waiting_for: string | null }
  | { type: 'open' }

/** What the bridge asks of the session. */
type BridgeCommand =
  | { type: 'ready'; url: string }
  | { type: 'submit'; task: string; text: string }
  | { type: 'abort'; turn: string }
  | { type: 'status'; text: string }

/** A voice task's prompt, submitted and waiting for the turn that runs it. */
type VoicePrompt = { task: string; text: string }

/**
 * The running bridge: its child, the voice prompts whose turns have not started, and the last
 * status line it showed, which says why when it exits on its own (no key, Prism unreachable).
 */
type Bridge = { child: Child; waiting: VoicePrompt[]; lastStatus?: string }

const STEP_TEXT_LIMIT = 2000

let bridge: Bridge | undefined

export const register: Register = (on, options) => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'prism',
      description: 'Talk to this session by voice (/prism off to stop)',
      argumentHint: '[off]',
      immediate: true,
    })
    return next(e)
  })

  on('command.run', { command: 'prism' }, async ($, e) => {
    if (e.args.trim() === 'off') {
      if (bridge === undefined) return { text: 'Prism voice is not running.' }
      await stopBridge($)
      return { text: 'Prism voice stopped.' }
    }
    if (bridge !== undefined) {
      await send($, { type: 'open' })
      return { text: 'Prism voice is running; showing its window.' }
    }
    await startBridge($, options)
    return { text: 'Starting Prism voice…' }
  })

  on('session.end', async ($, e, next) => {
    if (bridge !== undefined) await stopBridge($)
    return next(e)
  })

  // A prompt typed in the terminal. Sent before the engine takes it, so the bridge knows the
  // request before the turn that runs it starts. Slash commands and the plugin's own prompts
  // are not the person's words to Claude Code.
  on('prompt.submit', async ($, e, next) => {
    if (e.origin.kind === 'composer' && e.command === undefined && e.text.trim() !== '') {
      await send($, { type: 'typed', text: e.text })
    }
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined && bridge !== undefined) {
      const task = takeVoicePrompt(bridge, e.text)
      await send($, { type: 'turn.started', turn: e.turnId, task, text: e.text })
    }
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    const step = yield* next(e)
    if (e.agentId === undefined) {
      const tools = step.toolUses.map(use => ({ name: use.name, target: targetOf(use.input) }))
      await send($, { type: 'turn.step', turn: e.turnId, text: step.answer.slice(0, STEP_TEXT_LIMIT), tools })
    }
    return step
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) {
      await send($, { type: 'turn.ended', turn: e.turnId, answer: e.answer, reason: e.reason })
    }
    return next(e)
  })

  on('session.state', async ($, e, next) => {
    await send($, { type: 'state', status: e.status, waiting_for: e.waitingFor ?? null })
    return next(e)
  })

  // After every hook beneath had its say: no decision means the person will be asked.
  on('classic.PermissionRequest', async ($, e, next) => {
    const answer = await next(e)
    if (answer.decision === undefined && e.agent_id === undefined) {
      await send($, { type: 'permission', tool: e.tool_name, target: targetOf(e.tool_input) })
    }
    return answer
  })
}

async function startBridge($: Engine, options: PluginOptions): Promise<void> {
  const root = $.plugin.root
  const data = (await $.process.hookEnv()).CLAUDE_PLUGIN_DATA
  const env: Record<string, string> = {
    PRISM_VOICE_PRISM_URL: String(options.prism_url ?? ''),
    PRISM_VOICE_DELEGATION: String(options.delegation ?? 'client'),
    PRISM_VOICE_VOICE: String(options.voice ?? ''),
  }
  // The key travels in the environment only: argv is visible to every user of the machine.
  const key = String(options.rime_api_key ?? '').trim()
  if (key !== '') env.RIME_API_KEY = key
  if (data) env.PRISM_VOICE_LOG_DIR = `${data}/logs`

  const { token } = await $.process.open({
    argv: ['uv', 'run', '--project', root, '--frozen', '--quiet', '--no-dev', 'prism-voice-bridge'],
    cwd: root,
    env,
  })
  const started: Bridge = { child: token, waiting: [] }
  bridge = started
  void relay($, started)
}

async function stopBridge($: Engine): Promise<void> {
  const stopping = bridge
  bridge = undefined
  if (stopping !== undefined) await $.process.close({ token: stopping.child }).catch(() => undefined)
  $.ui.status(undefined)
}

/** Reads the bridge's stdout until it exits, carrying out each command line. */
async function relay($: Engine, running: Bridge): Promise<void> {
  let partial = ''
  for (;;) {
    const piece = await $.process.read({ token: running.child }).catch(() => undefined)
    if (piece === undefined || 'exit' in piece) break
    if (!('text' in piece)) continue
    if (piece.stream === 'stderr') {
      $.ui.log(piece.text, { to: 'debug' })
      continue
    }
    const lines = (partial + piece.text).split('\n')
    partial = lines.pop() ?? ''
    for (const line of lines) if (line.trim() !== '') carryOut($, running, line)
  }
  if (bridge === running) {
    bridge = undefined
    if (running.lastStatus !== undefined) $.ui.log(running.lastStatus)
    $.ui.status('prism: voice stopped; /prism to start it again')
  }
}

function carryOut($: Engine, running: Bridge, line: string): void {
  let command: BridgeCommand
  try {
    command = JSON.parse(line) as BridgeCommand
  } catch {
    $.ui.log(`prism-voice: unreadable line from the bridge: ${line.slice(0, 200)}`)
    return
  }
  switch (command.type) {
    case 'ready':
      // The bridge shows the window's address in its own status line.
      return
    case 'status':
      running.lastStatus = command.text
      $.ui.status(command.text)
      return
    case 'submit':
      running.waiting.push({ task: command.task, text: command.text })
      // Resolves once the turn starts, which may be after the running one ends: not awaited.
      void $.prompt.submit({ text: command.text, asUser: true }).catch(error =>
        $.ui.log(`prism-voice: could not submit task ${command.task}: ${error}`),
      )
      return
    case 'abort':
      // Rejects when that turn already ended; the bridge hears the end from turn.complete.
      void $.turn.abort({ turnId: command.turn }).catch(() => undefined)
      return
  }
}

async function send($: Engine, event: SessionEvent): Promise<void> {
  const running = bridge
  if (running === undefined) return
  await $.process.send({ token: running.child, text: JSON.stringify(event) + '\n' }).catch(error =>
    $.ui.log(`prism-voice: could not reach the bridge: ${error}`),
  )
}

/** The voice task whose prompt this turn runs, matched by text; null for any other turn. */
function takeVoicePrompt(running: Bridge, text: string): string | null {
  const index = running.waiting.findIndex(prompt => prompt.text.trim() === text.trim())
  const [prompt] = index < 0 ? [] : running.waiting.splice(index, 1)
  return prompt?.task ?? null
}

/** The part of a tool's input a person would name: the file, the command, the pattern. */
function targetOf(input: unknown): string {
  if (typeof input !== 'object' || input === null) return ''
  const fields = input as Record<string, unknown>
  for (const key of ['file_path', 'notebook_path', 'path', 'command', 'pattern', 'url', 'description']) {
    const value = fields[key]
    if (typeof value === 'string' && value !== '') return value.slice(0, 200)
  }
  return ''
}
