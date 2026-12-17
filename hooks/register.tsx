import { atom, read, update } from 'claude-code'
import type { Child, EngineInterface as Engine, PluginOptions, Register, SessionMessage } from 'claude-code'

import type { PrismVoiceBand } from '../types'

// The plugin is a relay. It runs the voice bridge (src/prism_voice) as a held child, tells it
// what happens in this session, one JSON line per event on its stdin, and carries out what
// the bridge asks on its stdout: submit a prompt, stop a turn, show the band. The band above
// the prompt is the call's display and its controls (Mute, Stop) on every surface; the voice
// page in the browser is only the mic and the speaker.
// The wire protocol is src/prism_voice/wire.py; all call state lives in the bridge.

/** What the plugin tells the bridge. */
type SessionEvent =
  | { type: 'typed'; text: string }
  | { type: 'turn.started'; turn: string; task: string | null; text: string }
  | { type: 'turn.from_earlier_call'; turn: string; request: string }
  | { type: 'turn.step'; turn: string; text: string; tools: { name: string; target: string }[] }
  | { type: 'turn.ended'; turn: string; answer: string; reason: string }
  | { type: 'suggested'; text: string }
  | { type: 'history'; messages: { role: 'user' | 'assistant'; text: string }[] }
  | { type: 'permission'; tool: string; target: string }
  | { type: 'state'; status: string; waiting_for: string | null }
  | { type: 'open' }
  | { type: 'mute'; muted: boolean }
  | { type: 'stop' }

/** What the bridge asks of the session. */
type BridgeCommand =
  | ({ type: 'view' } & Omit<PrismVoiceBand, 'voice'> & { voice: Exclude<PrismVoiceBand['voice'], 'stopped'> })
  | { type: 'submit'; task: string; text: string; request: string }
  | { type: 'abort'; turn: string; note_for_next_prompt: string }

/** A voice task's prompt, submitted and waiting for the turn that runs it. */
type VoicePrompt = { task: string; text: string; request: string }

/** A voice request's turn: the user's words that name it, and how it ended, once it has. */
type VoiceTurn = { request: string; ended?: { answer: string; reason: string } }

/** The running bridge: its child, and the voice prompts whose turns have not started. */
type Bridge = { child: Child; waiting: VoicePrompt[] }

const STEP_TEXT_LIMIT = 2000
const DEFAULT_PORT = 8790
const BRIDGE_EXITED = 'The voice bridge exited.'
const NO_UV =
  "Prism voice needs uv, which Claude Code can't find on its PATH. Install it " +
  '(https://docs.astral.sh/uv/getting-started/installation/) and run /prism again; if this ' +
  'still shows, restart Claude Code from a shell where `uv --version` works.'

// What the band draws: the bridge's last view, `stopped` once it exits, null with voice off.
// Change the tag when the view's fields change: an older value outlives a reload.
const band = atom({ plugin: 'prism-voice', key: 'band' } as const, null, { shape: 'band-1' })

let bridge: Bridge | undefined

// What the bridge asked to tell Claude Code with the next prompt it receives: that the band's
// Stop stopped a request. An abort leaves no mark in the conversation, and a prompt stopped
// before its first reply is read with the next one, which could then do it after all. It
// outlives the bridge (/prism off still leaves the stopped prompt in the conversation) and goes
// with one prompt only: whoever sends the next prompt takes it (takeNoteForNextPrompt).
let noteForNextPrompt: string | undefined

// Voice requests' turns, by turn id, until a bridge hears them end. A call ended by voice or by
// /prism off ends its bridge while Claude Code works on: the next bridge in this session is told
// of each such turn (tellOfEarlierTurns), so the user hears a result that came while voice was
// off, or that comes in the new call.
const voiceTurns = new Map<string, VoiceTurn>()

export const register: Register = (on, options) => {
  on('session.start', async ($, e, next) => {
    // A reload ended the bridge child; what the band held is stale.
    await update($, band, () => null)
    noteForNextPrompt = undefined
    voiceTurns.clear()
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
      const moved = (await read($, band))?.voice === 'moved'
      await send($, { type: 'open' })
      return {
        text: moved
          ? 'Taking the voice back from the other session. Its controls are above the prompt.'
          : 'Prism voice is running; its controls are above the prompt.',
      }
    }
    try {
      await startBridge($, options)
    } catch (error) {
      // Thrown, it would leave only Claude Code's "no answer came back".
      if (isNotOnPath(error)) return { text: NO_UV }
      throw error
    }
    return { text: 'Starting Prism voice. Its controls are above the prompt.' }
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
    // A slash command is no prompt to the model, so the note waits for the next one.
    const note = e.command === undefined && e.isMeta === undefined ? takeNoteForNextPrompt() : undefined
    return next(note === undefined ? e : { ...e, context: [...(e.context ?? []), note] })
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined && bridge !== undefined) {
      const prompt = takeVoicePrompt(bridge, e.text)
      if (prompt !== undefined) voiceTurns.set(e.turnId, { request: prompt.request })
      await send($, { type: 'turn.started', turn: e.turnId, task: prompt?.task ?? null, text: e.text })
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
      const ended = { answer: e.answer, reason: e.reason }
      const voiceTurn = voiceTurns.get(e.turnId)
      if (bridge === undefined && voiceTurn !== undefined) {
        voiceTurn.ended = ended // Voice is off: the next bridge says it.
      } else {
        voiceTurns.delete(e.turnId)
        await send($, { type: 'turn.ended', turn: e.turnId, ...ended })
      }
    }
    return next(e)
  })

  // Claude Code's own guess at the person's next prompt, after a turn. Prism may offer it by
  // voice; the prompt box still shows it as before.
  on('prompt.suggest', async ($, e, next) => {
    if (e.origin.kind === 'suggestion' && e.text.trim() !== '') {
      await send($, { type: 'suggested', text: e.text })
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

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const shown = await read($, band)
    if (shown === null || e.props.hasSurvey) return next(e)
    const { Box, Button, Link, Text } = $.ui.resolve(e)
    // Paused, the mic still resumes the call, so Mute stays.
    const showsMute = shown.voice === 'listening' || shown.voice === 'speaking' || shown.voice === 'paused'
    const isWaitingForPage = shown.voice === 'waiting for page'
    const work = workLine(shown)
    const showsTip = shown.tip !== '' && (shown.voice === 'listening' || shown.voice === 'speaking')

    // VS Code's terminal opens the URL it reads on screen, not the hyperlink under it, so a URL
    // wrapped across two rows opens its first half: a 404. The link's Box never shrinks, and
    // the page's hint gets the row below, where it can wrap.
    return (
      <Box flexDirection="column">
        <Box flexDirection="row" gap={1}>
          <Text>{voiceLine(shown)}</Text>
          {isWaitingForPage && (
            <Box flexShrink={0}>
              <Link href={shown.page} />
            </Box>
          )}
          {showsMute && (
            <Button
              key="mute"
              label={shown.muted ? 'Unmute' : 'Mute'}
              onPress={async () => {
                const now = await read($, band)
                await send($, { type: 'mute', muted: !(now?.muted ?? false) })
              }}
            />
          )}
          {work !== undefined && <Button key="stop" label="Stop" onPress={() => send($, { type: 'stop' })} />}
        </Box>
        {isWaitingForPage && <Text>{pageHint(shown)}</Text>}
        {work !== undefined && <Text>{work}</Text>}
        {showsTip && <Text>Tip: {shown.tip}</Text>}
      </Box>
    )
  })
}

/** The call's line; waiting for the page, the link follows it. */
function voiceLine(shown: PrismVoiceBand): string {
  switch (shown.voice) {
    case 'waiting for page':
      return 'Prism: open'
    case 'connecting':
      return 'Prism: connecting…'
    case 'listening':
    case 'speaking':
      return `Prism: ${shown.voice}${shown.muted ? ' (mic muted)' : ''}`
    case 'paused':
      return shown.muted ? 'Prism: paused (mic muted; unmute and speak to resume)' : 'Prism: paused, speak to resume'
    case 'moved':
      return 'Prism: voice moved to another session. /prism here takes it back.'
    case 'closed':
      return `Prism: ${shown.notice}`
    case 'stopped':
      return `Prism voice stopped: ${shown.notice} /prism to start it again.`
  }
}

/** The row under the page's link: where to open it. */
function pageHint(shown: PrismVoiceBand): string {
  if (shown.reach === 'window') return 'if its window did not open.'
  if (shown.reach === 'link') return 'to talk.'
  const port = new URL(shown.page).port || String(DEFAULT_PORT)
  return `on your computer. VS Code forwards the port; over SSH: ssh -L ${port}:localhost:${port} <this host>`
}

/** Claude Code's line, while it has something the Stop button would stop. */
function workLine(shown: PrismVoiceBand): string | undefined {
  if (shown.voice === 'stopped' || shown.work === 'idle') return undefined
  if (shown.work === 'confirm') return 'Claude Code: waiting for your OK in the terminal'
  return `Claude Code: working on “${shown.task}”`
}

async function startBridge($: Engine, options: PluginOptions): Promise<void> {
  const root = $.plugin.root
  const env: Record<string, string> = {
    PRISM_VOICE_PRISM_URL: String(options.prism_url ?? ''),
    PRISM_VOICE_DELEGATION: String(options.delegation ?? 'client'),
    PRISM_VOICE_VOICE: String(options.voice ?? ''),
    PRISM_VOICE_PORT: String(options.port ?? DEFAULT_PORT),
    PRISM_VOICE_PROGRESS_LINES: String(options.progress_lines ?? true),
    PRISM_VOICE_MEMORY: String(options.memory ?? true),
  }
  if (options.memory !== false) Object.assign(env, await memoryPlaces($))
  // The key travels in the environment only: argv is visible to every user of the machine.
  const key = String(options.rime_api_key ?? '').trim()
  if (key !== '') env.RIME_API_KEY = key
  const data = (await $.process.hookEnv()).CLAUDE_PLUGIN_DATA
  if (data) env.PRISM_VOICE_DATA_DIR = data

  const { token } = await $.process.open({
    argv: ['uv', 'run', '--project', root, '--frozen', '--quiet', '--no-dev', 'prism-voice-bridge'],
    cwd: root,
    env,
  })
  const started: Bridge = { child: token, waiting: [] }
  bridge = started
  void relay($, started)
  await tellOfEarlierTurns($)
  await sendHistory($)
}

/**
 * Where the bridge finds what Prism remembers of this project: the project's root (whose memory
 * it is), this session's transcript (its folder holds the project's other sessions), and Claude
 * Code's memory index, as the context breakdown lists it. What can't be read is left out.
 */
async function memoryPlaces($: Engine): Promise<Record<string, string>> {
  const unread = (error: unknown) => {
    $.ui.log(`prism-voice: could not read where memory is: ${error}`, { to: 'debug' })
    return undefined
  }
  const env: Record<string, string> = {}
  const root = await $.session.root().catch(unread)
  if (root) env.PRISM_VOICE_PROJECT = root
  const info = await $.session.info().catch(unread)
  if (info?.transcriptPath) env.PRISM_VOICE_TRANSCRIPT = info.transcriptPath
  const usage = await $.session.usage({ breakdown: 'summary' }).catch(unread)
  const index = usage?.context.breakdown?.memoryFiles.find(
    file => file.type === 'AutoMem' && file.path.endsWith('MEMORY.md'),
  )
  if (index) env.PRISM_VOICE_CLAUDE_MEMORY = index.path
  return env
}

/** How many of the session's newest messages the bridge gets when voice starts. */
const HISTORY_MESSAGES = 40

/**
 * The session so far, so Prism knows what the user was doing before the call: the text of
 * prompts and replies, never tool calls or their output. The bridge trims and caps it.
 */
async function sendHistory($: Engine): Promise<void> {
  const found = await $.session.messages({ last: HISTORY_MESSAGES }).catch((error: unknown) => {
    $.ui.log(`prism-voice: could not read the session's history: ${error}`, { to: 'debug' })
    return undefined
  })
  if (!Array.isArray(found)) return
  const messages = (found as SessionMessage[])
    .filter(m => m.text.trim() !== '' && (m.toolResults?.length ?? 0) === 0)
    .map(m => ({ role: m.role, text: m.text }))
  if (messages.length > 0) await send($, { type: 'history', messages })
}

/**
 * Tells a new bridge of the voice turns an earlier call left: each still running, and each that
 * ended while voice was off, with its end. Those results are the new bridge's to say now.
 */
async function tellOfEarlierTurns($: Engine): Promise<void> {
  for (const [turn, { request, ended }] of voiceTurns) {
    await send($, { type: 'turn.from_earlier_call', turn, request })
    if (ended !== undefined) {
      voiceTurns.delete(turn)
      await send($, { type: 'turn.ended', turn, ...ended })
    }
  }
}

async function stopBridge($: Engine): Promise<void> {
  const stopping = bridge
  bridge = undefined
  await update($, band, () => null)
  if (stopping !== undefined) await $.process.close({ token: stopping.child }).catch(() => undefined)
}

/**
 * Whether $.process.open failed because its executable, uv, is not on Claude Code's PATH. Claude
 * Code 2.1.351 says: `$.process.spawn(uv) failed to start: ENOENT: Executable not found in $PATH`.
 */
function isNotOnPath(error: unknown): boolean {
  return /failed to start: ENOENT/.test(String(error))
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
    for (const line of lines) if (line.trim() !== '') await carryOut($, running, line)
  }
  if (bridge === running) {
    // It exited on its own: keep its last word (no key, a busy port) where the person sees it.
    bridge = undefined
    const last = await read($, band)
    const notice = last?.notice || BRIDGE_EXITED
    $.ui.log(`prism-voice: ${notice}`)
    await update($, band, () => ({
      voice: 'stopped', muted: false, work: 'idle', task: '', page: '', reach: 'link', notice, tip: '',
    }))
  }
}

async function carryOut($: Engine, running: Bridge, line: string): Promise<void> {
  let command: BridgeCommand
  try {
    command = JSON.parse(line) as BridgeCommand
  } catch {
    $.ui.log(`prism-voice: unreadable line from the bridge: ${line.slice(0, 200)}`)
    return
  }
  switch (command.type) {
    case 'view': {
      const { type: _, ...shown } = command
      await update($, band, () => shown)
      return
    }
    case 'submit': {
      // The plugin's own prompt skips its own prompt.submit hook, and a plugin can't give it
      // context: the note goes first in its text.
      const note = takeNoteForNextPrompt()
      const text = note === undefined ? command.text : `${note}\n\n${command.text}`
      running.waiting.push({ task: command.task, text, request: command.request })
      // Resolves once the turn starts, which may be after the running one ends: not awaited.
      void $.prompt.submit({ text, asUser: true }).catch(error =>
        $.ui.log(`prism-voice: could not submit task ${command.task}: ${error}`),
      )
      return
    }
    case 'abort': {
      // Rejects when that turn already ended; the bridge hears the end from turn.complete. A
      // turn that ended on its own was not stopped, so its note is dropped.
      const note = command.note_for_next_prompt
      void $.turn.abort({ turnId: command.turn }).then(
        () => {
          if (note !== '') noteForNextPrompt = note
        },
        () => undefined,
      )
      return
    }
  }
}

// A send fails when the engine cuts it off, as it does a stopped turn's last ones. A bridge that
// is really gone says so when it exits (relay), so a lost line only goes to the debug log.
async function send($: Engine, event: SessionEvent): Promise<void> {
  const running = bridge
  if (running === undefined) return
  await $.process.send({ token: running.child, text: JSON.stringify(event) + '\n' }).catch(error =>
    $.ui.log(`prism-voice: could not reach the bridge: ${error}`, { to: 'debug' }),
  )
}

/** The note for the next prompt, if one waits; it goes with that prompt and no other. */
function takeNoteForNextPrompt(): string | undefined {
  const note = noteForNextPrompt
  noteForNextPrompt = undefined
  return note
}

/** The voice prompt this turn runs, matched by text; undefined for any other turn. */
function takeVoicePrompt(running: Bridge, text: string): VoicePrompt | undefined {
  const index = running.waiting.findIndex(prompt => prompt.text.trim() === text.trim())
  return index < 0 ? undefined : running.waiting.splice(index, 1)[0]
}

/** The part of a tool's input a person would name: the file, the command, the pattern. */
function targetOf(input: unknown): string {
  if (typeof input !== 'object' || input === null) return ''
  const fields = input as Record<string, unknown>
  for (const key of ['file_path', 'notebook_path', 'path', 'command', 'pattern', 'url', 'query', 'description']) {
    const value = fields[key]
    if (typeof value === 'string' && value !== '') return value.slice(0, 200)
  }
  return ''
}
