/**
 * What the band above Claude Code's prompt shows: the bridge's last view of the call and the
 * work (src/prism_voice/wire.py, View), or `stopped` once the bridge has exited on its own.
 */
export type PrismVoiceBand = {
  voice: 'waiting for page' | 'connecting' | 'listening' | 'speaking' | 'paused' | 'closed' | 'stopped'
  muted: boolean
  work: 'idle' | 'working' | 'confirm'
  task: string
  page: string
  reach: 'window' | 'link' | 'remote'
  notice: string
}

declare module 'claude-code' {
  interface PluginState {
    'prism-voice': { band: Shaped<PrismVoiceBand | null> }
  }
}
