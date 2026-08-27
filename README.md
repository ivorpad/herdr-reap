# herdr-reap

A [Herdr](https://herdr.dev) plugin. One popup showing every agent's lifecycle
state, and one keystroke to close the ones that are finished.

```
 ◆ Agents                                          13 agents · 9 finished · reap first

  STATE      AGENT           WORKSPACE       PROJECT         PANE    DOING
▌ ● done     claude          2026-08-26-age… search-latency  w3S:pP  Brief search latency
  ● idle     codex           2026-08-05-cli…                 w1M:pF
  ● idle     claude          2026-08-22-rew…                 w39:p5
  · working  claude · self   2026-08-27-her…                 w44:p1
  ○ working  codex           2026-08-26-rel…                 w3T:p3

  ↑↓/jk move   enter focus   x close   R reap finished   s sort   / filter   q quit
```

## Why

Agents accumulate. You start one per worktree, per experiment, per review, and a
week later thirteen of them are sitting at a prompt in workspaces you have not
looked at since. Killing them by PID means guessing which pane was which.

This lists them by lifecycle state, puts the finished ones on top, and refuses to
close anything that is still working unless you insist.

## Install

```bash
herdr plugin install ivorpad/herdr-reap
```

Needs Herdr 0.7.5 or newer and `python3`. macOS and Linux, no build step, no
dependencies.

```toml
[[keys.command]]
key = "prefix+a"
type = "plugin_action"
command = "reap.open"
```

Pick a key that is free in your keymap; `herdr --default-config` lists the
built-in ones.

## What "finished" means

Herdr reports five states. `done` and `idle` both mean the agent is sitting at its
prompt with nothing running, `done` being the same state after unseen background
work finished. Those are the reap targets.

`working` and `blocked` are excluded from bulk reaping. You can still close one
with `x`, but the dialog tells you it is mid-task first. `unknown` means Herdr sees
an agent it cannot classify, so it is never bulk-reaped either.

Closing an agent means closing its pane, and the pane's scrollback goes with it.
The agent's own transcript on disk does not.

## Never closed

- The pane this popup was opened from.
- The pane currently focused in your Herdr UI.
- Any agent Herdr reports as focused.

Those rows are marked `· self` or `· focused` and the confirmation dialog refuses.

## Keys

| key | what |
| --- | --- |
| `↑` `↓` `j` `k`, wheel | move |
| `enter` | focus that agent's pane and close the popup |
| `x` | close one pane, with a confirmation |
| `R` | reap every finished agent, with a confirmation listing them |
| `s` | sort: reap-first, or by workspace |
| `/` | filter by name, state, workspace, project, or pane id |
| `r` | reload now (it also refreshes every 4s) |
| `q` | close |

## Headless

```bash
./reap.py --finished   # what is safe to close, closes nothing
./reap.py --json       # every agent with a reapable flag
```

Both work as plugin actions too (`reap.list`, `reap.finished`), so they land in
`herdr plugin log list --plugin reap`.

## Development

```bash
git clone https://github.com/ivorpad/herdr-reap
cd herdr-reap
./reap.py                  # run the TUI directly
herdr plugin link "$PWD"
```

`herdrctl.py` speaks to the Herdr socket directly, which matters when your CLI is
newer than the running server and refuses to talk to it:

```bash
./herdrctl.py agent.list
./herdrctl.py plugin.pane.open '{"plugin_id":"reap","entrypoint":"agents","focus":true}'
```

## License

MIT
