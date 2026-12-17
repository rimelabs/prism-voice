# prism-voice

Talk to the Claude Code session you already have open. Rime's
[Prism](https://docs.rime.ai/docs/prism/overview) is the voice: it chats with you, asks when a
request is unclear, hands real work to Claude Code, and tells you in a sentence or two how it
went. Claude Code does the work in your session, on your account. Typing in the terminal keeps
working: it is the same session, and Prism knows what you typed.

## Install

You need:

- Claude Code in a terminal or in VS Code; tested on 2.1.351. The Claude desktop app isn't
  supported.
- [uv](https://docs.astral.sh/uv/) on your `PATH`. The first `/prism` downloads the bridge's
  Python packages, about 36 MB, and Python 3.13 if you don't have it. Without uv, `/prism`
  says so and links to uv's install page.
- Chrome, Edge, Chromium or Brave, for the voice window.
- A Rime API key, for Rime's hosted Prism only.

In a terminal:

```
claude plugin install prism-voice --marketplace rimelabs/prism-voice
```

Or, in Claude Code, `/plugin install prism-voice --marketplace rimelabs/prism-voice`, and
answer `y` to add the marketplace. If you install from a terminal, a Claude Code session that is
already open picks the plugin up within a few seconds; you don't need to restart it.

Claude Code may warn that "a hook may approve or rewrite every tool call before you're asked".
It says so when it can't check what a plugin's hooks do. This plugin only watches permission
prompts, so that Prism can tell you one is waiting; it never answers one.

Then, in Claude Code, run `/plugin configure prism-voice@prism-voice`. For Rime's hosted
Prism, set **Rime API key** to your key, from [API Tokens](https://app.rime.ai/tokens) in the
Rime dashboard. Claude Code keeps it with its credentials, not in `settings.json`, and the
plugin hands it to the bridge in its environment only. The other options can keep their
defaults. If you set **Delegation** to `tool` for the hosted Prism before, set it back to
`client`.

For another Prism, see [Where it runs](#where-it-runs).

Saving reloads the plugin. Type `/prism`. (`/config` lists the other options, but not the key.)

## Use

Type `/prism`. A small window opens: that is the mic and the speaker. Say what you want done.
Anything Claude Code can do goes to it, a web search included: "Can you look up…?" is a
request.

The call's state and its controls are above Claude Code's prompt:

```
Prism: listening  [Mute] [Stop]
Claude Code: working on "add a test for the date parser"
```

- **Mute / Unmute** turns your mic off and on for Prism.
- **Stop** stops what Claude Code is doing. Saying "stop" does the same.
- You can pause mid-request. If Prism hands off the first half and you go on within a second
  or two, the rest goes to Claude Code with it.
- You can add to a request while Claude Code works: "Actually, add feet to meters too" goes
  to Claude Code as a request of its own, after the one it is on.
- "How's it going?" gets a short progress report.
- After a result, Prism may offer the next step Claude Code suggests ("Want me to run the
  tests?"). Say yes and it goes to Claude Code. If Prism already asked something with the
  result, such as the result's own "Want me to commit this?", it doesn't offer the suggestion
  too. If your prompt box never shows a grey suggestion, start `claude` with
  `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=1`.
- A permission prompt shows as "waiting for your OK in the terminal". Prism says so; you answer
  it in the terminal. In auto mode, Claude Code's default, few tool calls ask. In manual mode,
  every command you haven't allowed asks, and Prism says each one: allow the ones you trust,
  such as your test command, with `/permissions`.
- "Use a different voice", "talk a bit faster" or a voice's name changes how Prism sounds.
- "OK, let's stop here" or "bye" ends the call; Claude Code's work goes on. While Claude Code
  works, Prism asks first. `/prism` starts again, and Prism then says a voice request's result
  that came while voice was off, right after its greeting.
- `/prism` in a session you've been typing in picks up from there: Prism knows your last
  prompts and Claude Code's replies, and may open with "You were adding unit conversions; want
  to keep going?".
- In a new session, "What did we do last time?" or "Where were we?" gets a short answer from
  Prism's [memory](#memory) of the project. For details, it asks Claude Code.
- `/prism off` ends voice; the window stays open and waits, mic off. `/prism` again, here or
  in any session, talks through it. `/prism` while voice runs opens the window if you closed it.
- One voice per computer: `/prism` in another session [takes it over](#one-voice-per-computer).
- During a long task, Prism says how it's going every 5 minutes if nobody speaks. The
  Progress lines option turns that off.
- When nothing runs for 5 minutes, the call pauses: the band says "paused, speak to resume".
  Speak, or type a prompt, and it picks up where it left off.

Use headphones: the browser's echo cancellation is all there is.

## Memory

When `/prism` starts, Prism is told a few lines about earlier work in the project:

- **Earlier calls.** When a call ends (you hang up, it pauses, or the session ends), the plugin
  writes down what you asked Claude Code by voice, what Prism told you about each result, what
  was left unfinished, and the voice and speed you chose. That voice and speed carry over to the
  next call. The last 5 calls are kept.
- **Earlier sessions.** Your prompts and Claude Code's final replies from the last 3 sessions
  in the project, read from Claude Code's transcripts. No tool output, no code.
- **Claude Code's own notes** on the project (its auto memory index, `MEMORY.md`), if any.

With the session's own history, all of it is capped at about 1,500 tokens, newest first. Prism
uses it for the gist only, and hands anything else to Claude Code.

The calls are kept in one file per project, readable only by you, in the plugin's data folder.
For `/home/you/myproject` that is
`~/.claude/plugins/data/prism-voice-prism-voice/memory/-home-you-myproject.json`
(`prism-voice-inline` instead of `prism-voice-prism-voice` with `--plugin-dir`). Delete the file
to forget the calls. To turn memory off, set Memory to off in `/plugin configure
prism-voice@prism-voice`: nothing is read or written, and Prism knows only the call and the
session, as before.

## One voice per computer

Only one session listens at a time, through one voice window. `/prism` in a second session takes
the voice from the first, even an idle one, so a session you forgot about never blocks the port:

1. The first session's call ends as if you had hung up. Its Prism conversation closes, its call
   is written to [memory](#memory), and it frees the port. Its band says "voice moved to
   another session".
2. The voice window stays open and starts the second session's call: no new window, no new
   link, no click. It drops everything of the first call. Prism knows the second session and
   the project's memory, nothing else of the first session.
3. Claude Code's work in the first session goes on. Its results wait, and Prism says them when
   that session has the voice again.

`/prism` in the first session takes the voice back the same way. A port held by another
program still fails with a message that says so.

The window outlives the sessions. After `/prism off`, a goodbye by voice, or when a session
ends, it frees the mic and says "Voice is off"; `/prism` in any session talks through it again. Only when no window is
open does `/prism` open one (or show its link). A second window on the same link says another
window has the call, and stays out.

## Where it runs

The bridge serves the page on `127.0.0.1:8790` (the Port option changes it).

| Where Claude Code runs | What to do |
|---|---|
| Your own computer, in a terminal | Nothing: the window opens by itself. |
| VS Code, local or Remote (SSH, containers) | VS Code forwards the port. Open the link in the band above the prompt. If 8790 is taken on your computer, VS Code picks another port: see its Ports view. |
| Another machine over plain SSH | Connect with `ssh -L 8790:localhost:8790 <host>`, then open the link from the band on your computer. |
| Cloud sessions (claude.ai/code) | Not supported yet. |
| The Claude desktop app | Not supported. |

When Claude Code runs on another machine, no window opens there; the band shows the link
instead. The page is `http://localhost:8790/<key>/`, the same for all your sessions while the
window is open, so one tab serves them all. Through a forwarded port it is still `localhost` to
your browser, which lets it use the mic. In a plain browser tab, click Start once; it lasts as
long as the tab.

To use a Prism other than Rime's hosted one, set Prism URL to its `/v1/realtime` WebSocket
URL, such as `ws://127.0.0.1:<port>/v1/realtime`. Only Rime's hosted Prism needs a key.
Prism releases before 20261216 have no client delegation; with one of those, set Delegation
to `tool`.

## Options

Set them with `/plugin configure prism-voice@prism-voice`. `/config` lists all but the key.

| Option | Default | |
|---|---|---|
| Rime API key | none | Needed only for Rime's hosted Prism. |
| Delegation | `client` | How Prism hands work to Claude Code: `client` (Prism's client delegation) or `tool` (an ordinary tool call, for a Prism without client delegation). |
| Prism URL | Rime's hosted Prism | Another Prism's `/v1/realtime` URL, which needs no key. |
| Voice | Prism's default | A Prism voice name. |
| Port | `8790` | The voice page's port. |
| Progress lines | on | A short spoken update every 5 minutes of silence during a long voice request. |
| Memory | on | Prism remembers the gist of earlier calls and sessions in the project. See [Memory](#memory). |

## How it works

The plugin runs a small Python bridge as a child of your Claude Code session. The bridge
serves the voice page and holds the call with Prism. When Prism hands off a task, the bridge
submits it to your session as your own prompt. The plugin tells the bridge what happens in the
session: typed prompts, each step, the result, permission prompts. Prism says the result in a
sentence or two and never reads code aloud. When you type a request yourself, Prism is told the
result but doesn't say it: you are at the terminal. A voice request whose call ends first (a
goodbye or `/prism off` while Claude Code works) is kept by the plugin until a bridge hears its
turn end: the next `/prism` in the session tells the new bridge, which says the result.

Prism closes a conversation after 5 minutes in which it hears nothing but the mic. While work
runs, the bridge adds a status note every 4 minutes, which keeps the call open. When nothing
runs, the bridge lets it close and pauses; it opens a new conversation on speech (with the second
before it, so the first words get through), a typed prompt, or a result to tell. A new
conversation starts with a note of the last ten lines of the call, so Prism remembers it.

When `/prism` starts, the plugin reads the session's recent messages and passes the prompts and
replies to the bridge, without tool output, code or Claude Code's own wrappers, capped at about
1,500 tokens. The first conversation, and each new one after it, opens with them as a note.

```
CONNECTING ──connected──► LIVE
LIVE ──closed idle, work running or a result to tell──► CONNECTING
LIVE ──closed idle, nothing running──► PAUSED
PAUSED ──speech, a typed prompt, a result to tell──► CONNECTING
CONNECTING, LIVE ──key refused, or 5 failed connects──► CLOSED
```

The page answers only to `localhost`, `127.0.0.1` or `[::1]` and only from its own origin, under
a random key; another website can't reach it, even by DNS rebinding.

Bridges hand the voice over through a Unix socket in your runtime folder
(`$XDG_RUNTIME_DIR/prism-voice`, mode 700), so only your own sessions can ask. A bridge answers
only once its call has ended and its memory is written, and only then does the new one read
memory and bind the port. Only a bridge that is HOLDING takes a page:

```
TAKING ──the holder handed over, or there was none; port bound──► HOLDING
TAKING ──port held by another program──► PORT_TAKEN
HOLDING ──another session asks──► HANDING_OVER ──call ended, memory written, port freed──► HANDED_OVER
HANDED_OVER, PORT_TAKEN ──/prism in this session──► TAKING
HOLDING ──/prism off, the session ended, or the call ended by voice──► STOPPING
```

The page's key is in the same folder (`window.key`, mode 600), so every bridge serves the page
at the same link and other users on the machine can't read it. A bridge that lets go of the
voice while its window is open keeps the key, and the next bridge waits up to 2 seconds for that
window before it opens one. The window counts as open while a page is attached, and for 90
seconds after it was last heard from, unless it closed. With no window open the bridge deletes
the key: the next bridge opens a window at once, under a new key. As it lets go, a bridge also
closes the connections browsers keep open to the port, so a page's next request reaches the
next bridge.

A bridge that exits while its window is open doesn't free the port: it hands the listening
socket to a keeper, a small process of its own. A forwarded port (VS Code's) goes when nothing
listens on it, and comes back only seconds after the next bridge listens, too late for the
window. The keeper tells the window to keep waiting, and steps aside when a bridge asks for the
voice. When the window stops asking for 90 seconds, it deletes the key and exits.

The page never reloads, so one Start click lasts. Its own state:

```
WAITING ──a bridge with the voice serves this page──► JOINING ──its call starts──► IN_CALL
WAITING ──nothing on the port, or the bridge there is letting go──► WAITING, again in half a second
WAITING ──the bridge there serves another key──► OUT_OF_DATE
JOINING ──another window has the call──► ANOTHER_WINDOW
IN_CALL ──Prism failed, the call ended, or the voice is moving──► CALL_OVER
CALL_OVER ──/prism after Prism failed: a new call──► IN_CALL
JOINING, IN_CALL, CALL_OVER ──the bridge closed the socket──► WAITING
```

Outside IN_CALL the mic is off. Entering WAITING drops the last call's audio and status.

## Develop

```
uv sync
uv run playwright install chromium   # once: the page tests skip without it
uv run pytest                        # the bridge
claude plugin test .                 # the plugin's hooks and band
claude --plugin-dir .                # a session with this checkout loaded
```

That session reloads the plugin when `hooks/register.tsx` changes. The reload ends the call: type
`/prism` again.

`scripts/real_run.py` runs the whole path against a real Prism: it installs the plugin into a
fresh Claude Code config, speaks to the voice page with synthesized speech, and transcribes
what Prism says back. Its docstring has the command.

`scripts/check_band_link.py` checks that the band shows the voice page's URL whole on one row at
several terminal widths, in a real Claude Code. It needs no Prism and sends nothing to the model.

## License

MIT. See [LICENSE](LICENSE).
