# sijba-agent-controller

Process supervisor for per-project coding-agent sessions, controllable from
sijba chat. Replaces the two previous one-off scripts
(`sijba_plugin_client.py`, `sijba-cursor-plugin/`'s old
`cursor_plugin_client.py`), each of which was wired to exactly one fixed
directory and ran as its own standalone systemd service — that code now
lives in [sijba-claude-headless-plugin](https://github.com/sijba-it/sijba-claude-headless-plugin)
and [sijba-cursor-plugin](https://REDACTED-GIT-HOST/sijba/sijba-cursor-plugin)
as `main.py`, one project directory per registry entry, supervised by this
controller instead.

## How it fits together

- **`controller.py`** — thin supervisor. Owns `registry.json` (which
  projects exist, where, which plugin runs them, active/archived/paused)
  and its own `controller` chat channel. Its only real job is *starting*
  things: every `active` registry entry gets its plugin's process kept
  alive with crash-loop backoff. A controller restart and a mid-run crash
  go through the exact same code path — nothing special to handle on
  reboot.
- **`catalog.py`** — the plugin catalog: which backends the controller
  knows how to run, and where they come from. There's no special-cased
  "builtin" — Claude and Cursor are `kind: git` entries too, pointing at
  [sijba-claude-headless-plugin](https://github.com/sijba-it/sijba-claude-headless-plugin),
  [sijba-claude-remote-control-plugin](https://github.com/sijba-it/sijba-claude-remote-control-plugin),
  and [sijba-cursor-plugin](https://REDACTED-GIT-HOST/sijba/sijba-cursor-plugin)
  respectively. You can add your own `kind: git` (repo URL, cloned on first
  use), `kind: docker` (image, pulled on first use), or `kind: local` (a
  locally-installed command, no fetch step) plugins the same way. Unlike
  `registry.json` this **is** committed — it's config (what's possible),
  not local runtime state (what's currently running).
- **`registry.py`** — the shared JSON file both the controller and running
  plugin processes read/write (`registry.json`, gitignored — local machine
  state, not config).
- **`apis.py`** — the AI API registry: named chat-completions endpoints
  (`{url, key, description}`), e.g. `openrouter`. A catalog entry can
  declare `"api": "<name>"` instead of embedding its own URL/key; the
  controller resolves it fresh on every spawn and injects
  `AI_API_URL`/`AI_API_KEY`/`AI_API_NAME` into that plugin's environment.
  Holds secrets, so `apis.json` is gitignored like `registry.json`, not
  committed like `catalog.json`.

Values in a catalog entry's `env` may use `~/...`, `$HOME` and `${HOME}`: they mean the home of the user the
controller runs as, resolved when the plugin is started (`catalog.expand_env`). Use them for tools installed
per user, e.g. `"CURSOR_CMD": "~/.local/bin/cursor-agent"`, never an absolute `/home/<someone>/...` path: the
catalog is shared and committed, and another user cannot run a binary under your home. (Not applied to
`kind: docker` plugins, where `$HOME` would be the container's.)

### Plugin contract

Every catalog entry is a separate, independent repo/image — nothing here
imports the controller's own code. A `kind: git` entry must contain a
`main.py` at its repo root that:

- reads `SIJBA_URL`/`SIJBA_TOKEN`/`PROJECT_NAME`/`WORK_DIR`/`REGISTRY_FILE`
  from its environment
- self-registers its own sijba channel (own WebSocket connection,
  independent of the controller)
- handles `/archive` and `/pause` locally: writes its own status directly
  into `REGISTRY_FILE`'s JSON (see `_set_registry_status` in
  [sijba-claude-headless-plugin/main.py](https://github.com/sijba-it/sijba-claude-headless-plugin)
  for the reference implementation — no shared import, just the same JSON
  shape) and exits with a reserved code (`90` archived / `91` paused,
  `exit_codes.py`) *before* actually stopping
- handles `/log [n]` from its own in-memory log buffer

The controller reads that exit code (or, for controller-initiated stops,
its own `_intentional_stop` flag) to tell "stopped on purpose" apart from
"crashed", so only the latter triggers a backoff-restart. It's cloned into
`_plugins/<name>/` (gitignored — fetched content, not authored here) the
first time a project uses it, then re-`git pull`ed on subsequent adds.

A `kind: docker` entry just needs an image that honors the same contract;
the controller runs it with `WORK_DIR` mounted at `/work` and
`REGISTRY_FILE` mounted at `/registry.json` inside the container.

### `kind: local` — plugins that don't speak the sijba protocol at all

Not every useful process fits the "self-registers a sijba channel" contract
above. `kind: local` is the escape hatch: just a command (`{name}`/
`{work_dir}` placeholders filled in at spawn time), run in the project's
directory inside a named tmux session, `sijba-<project>` — some commands
need a real terminal (an *interactive* session), and wrapping in tmux means
you can also `tmux attach -t sijba-<project>` from an actual shell, not
just however the command itself pairs with you. Wrapped once more in
`script -qc "..." /dev/null` since tmux itself needs something that looks
like a terminal to attach *from*, and the controller runs headless
(systemd, no tty) — `script`'s own exit stays tied to the tmux session's
actual lifetime either way, so crash-loop backoff still sees the right
process lifetime. stdout/stderr are muted for this kind (tmux's raw ANSI
screen redraws are noise in the shared journal, not useful for
troubleshooting) — unlike git/docker plugins, which still inherit.

The seeded example is `claude-remote-control` (`kind: git`, formerly `remote-control`, the old name still works →
[sijba-claude-remote-control-plugin](https://github.com/sijba-it/sijba-claude-remote-control-plugin)):

```
catalog list
add my-project --plugin claude-remote-control
```

The plugin keeps `claude remote-control` alive (tmux `sijba-<name>`),
mirrors phone prompts and answers into the `claude-remote-control:<name>` sijba
channel, and relays sijba chat into the active RC session.

## Chat commands (channel `controller`, trigger `controller ...`)

```
list                                     all projects + live status
add <name> [--path P] [--plugin T] [--api A] [--desc D]  register + start; --api = per-project AI API
mkdir <name> [--root R]                  create a new project dir (does not register)
paths [filter]                           search directories under WORKSPACE_ROOTS
status|show|detail <name>               details for one project (incl. which api it uses)
set-api <name> <api|none>                point this project at an apis.json entry (or clear it)
switch <name> <plugin> [--api A] [--no-context]  change the agent of a project, e.g. cursor -> claude
                                         (see "Switching the agent")
archive <name>                           stop, no auto-restart
pause <name>                             stop, no auto-restart (until resumed)
restore <name> / resume <name>           reactivate
remove <name> [--wipe]                   unregister (--wipe also deletes the directory)
log [n]                                  controller's own last n log lines (default 10)
describe <name> [text]                   what the project is about; plugins send it as their channel
                                         hint, which the router picks channels by. No text: show it,
                                         '-': clear (then the plugin uses the project's README.md).
                                         Restarts the project so the channel re-registers.
pull [plugin|project]                    update plugin code (git pull / docker pull) and restart the
                                         active projects whose plugin actually changed. No argument:
                                         every catalog plugin. A catalog name: that plugin and its
                                         projects. A project name: its plugin, restart only that project.
update [--check]                         update the controller itself from the latest GitHub release
                                         (tarball + sha256, no git clone; every push to main that passes
                                         the tests becomes release v1.<n>), then restart (systemd starts
                                         the new code, the projects reconnect). --check only reports
                                         what is waiting. State (registry.json, apis.json, _plugins/,
                                         .venv/) is never touched; a file you edited (e.g. catalog.json)
                                         is kept and the new one saved as <file>.new; replaced files are
                                         backed up in .update-backup/<old version>/. A bad checksum,
                                         broken Python or an unsafe tarball is refused. Exact syntax
                                         only, not available to the LLM layer. Without systemd it only
                                         updates. SIJBA_UPDATE_REPO overrides the source repo.
catalog list                             available plugins, flags any that need an unconfigured API
catalog add <name> --git URL [--ref R] [--api A]     register a git-sourced plugin
catalog add <name> --docker IMAGE [--api A]          register a docker-sourced plugin
catalog add <name> --local "cmd" [--api A]           register a local-command plugin
catalog set-env <name> --env K=V,K2=V2   update env overrides on an existing plugin (e.g. pi's PI_MODEL)
catalog set-api <name> <api|none>        default api for *new* projects of this plugin
catalog remove <name>                    remove a plugin from the catalog
apis list                                registered AI APIs (name, URL, key set y/n)
apis add <name> --url URL [--key K]      register a new AI API
apis set-key <name> <key>                set/rotate an API's key
apis remove <name>                       remove an API from the registry
```

`--api A` on `add` / `set-api` names an entry from `apis list` (e.g.
`openrouter`) whose URL/key that **project** gets as `AI_API_URL`/
`AI_API_KEY`/`AI_API_NAME` at spawn — see `apis.py`. Two channels on the
same plugin can use different APIs. If omitted at `add`, the catalog
plugin's default is used (else the sole/first registered API when the
plugin opts in). `catalog … --api` / `catalog set-api` only set that
default for new projects. `apis add`/`set-key`/`remove` write secrets, so
— like `catalog remove` — they're exact-syntax-only, never exposed to the
LLM tool-calling layer; that layer only gets a read-only `list_apis` (no
key values) to decide whether a plugin it wants to add is actually usable
yet.

Per-project channel (`<plugin>:<name>`, trigger `<name> ...`): plain text
goes to the agent; `/archive`, `/pause`, `/log [n]` are handled locally the
same way, scoped to that one project. The `claude` and `cursor` plugins
additionally support `/reset` — restarts the underlying session with no
prior conversation context (not part of the general plugin contract, just
something those two happen to implement).

Free text that doesn't match the exact syntax above falls back to an
optional LLM tool-calling turn (OpenRouter-style, same env vars as
`plugins-builtin/router/main.py`) if `LLM_API_KEY` is set — the model can
only call the same `cmd_*` functions the exact commands use, never execute
anything itself. Every tool call of such a turn is listed below the reply with
its arguments and the first line of its result, also when the turn failed half
way. The list comes from the controller, not from the model.

### Switching the agent

`switch Finance claude` runs the project `Finance` with another catalog plugin (`claude` is short for
`claude-remote-control`). Folder, name and description stay. The channel id contains the plugin name, so the
project gets a new channel (`claude-remote-control:Finance`); a turn that is still running is cut off.

The chat history and the push switch move along to the new channel (Core: `POST /api/admin/channels/rename`), so
the app shows one continuous thread. With an older Core the history stays under the old channel id.

What happens to the context (`handoff.py`):

- **both plugins use the same session store** (e.g. `claude-headless` ↔ `claude-remote-control`): the new plugin
  continues the same session with its full context. The controller knows no plugin here, each one declares it
  (see below).
- **everything else** (e.g. cursor → claude): the agents cannot read each other's sessions. The chat as sijba
  recorded it (up to the last 200 messages, newest 60,000 characters) is written to
  `.sijba-handoff-<name>.md` in the project folder (added to `.git/info/exclude`), and the new agent is asked to
  read it and reply with a short summary. Tool calls and file contents the old agent saw are not included.
- `--no-context` skips both. A plugin that ran this project before still resumes its own old session; use
  `/reset` in the new channel for an empty one.

The old agent's own session is kept, so switching back resumes it and adds the chat from in between. An
`allow-inject` permission is revoked on a switch and has to be granted again. Paused or archived projects must be
restored first.

A `kind: git` plugin declares its sessions in an optional `sijba-plugin.json` at its repo root:

```json
{"session": {"store": "claude-code",
             "file": ".claude-headless.json",
             "transcript": "~/.claude/projects/{dir}/{id}.jsonl"}}
```

Plugins with the same `store` can continue each other's sessions. `file` is the JSON file in the project folder
whose `session_id` the plugin resumes on start. `transcript` is optional: if given, the session is only handed
over when that file exists (`{dir}` = project path with everything but letters and digits replaced by `-`).

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install websockets

export SIJBA_URL=https://<account>.sijba.eu
export SIJBA_TOKEN=your-token-here
export WORKSPACE_ROOTS=/home/robert/workspaces/sijba   # comma-separated for multiple orgs
# export CONTROLLER_NAME=controller-prod   # only if the default (controller-<hostname>) is ugly

python controller.py
```

Defaults to `controller-<hostname>` for `plugin_id`/`channel_id`/chat trigger, so
running one controller per host (the common case) just works without every
instance fighting over the same channel name — the last one to register a
given `channel_id` wins server-side, so two hosts both registering plain
`controller` silently steal the channel from each other. Set `CONTROLLER_NAME`
to override the whole name (e.g. for a friendlier trigger word than the raw
hostname).

## systemd

```bash
sudo cp sijba-agent-controller.service /etc/systemd/system/
# edit Environment= values
sudo systemctl enable --now sijba-agent-controller
```

Once projects are running through the controller, retire old standalone
services (`sijba-cursor-plugin.service`, if you had them installed) — the
controller now spawns plugins from the catalog instead:

```bash
sudo systemctl disable --now sijba-cursor-plugin
```
