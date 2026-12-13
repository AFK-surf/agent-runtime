# agent-runtime

A standalone Pion agent runtime with durable sessions. The CLI and the host
protocol use the same single-writer runner. See [SPEC.md](SPEC.md) for the
behavioral contract and [AGENTS.md](AGENTS.md) for repository rules.

## Install

Install the latest release of `mar` for macOS arm64 or Linux x86_64/arm64
into `~/.local/bin`. The script checks every archive against the release
`SHA256SUMS` before it writes anything.

```sh
curl -fsSL https://raw.githubusercontent.com/AFK-surf/agent-runtime/main/scripts/install.sh | sh
# Also install the desktop client, pin a release or choose the directory:
curl -fsSL https://raw.githubusercontent.com/AFK-surf/agent-runtime/main/scripts/install.sh |
  sh -s -- --with-gui --version v0.1.0 --dir "$HOME/.local/bin"
```

`--from-dir DIR` installs from downloaded release files. `MAR_VERSION`
selects the release when `--version` is absent.

Use OpenCode Go or OpenCode Zen with a key from opencode.ai:

```sh
mar auth set opencode-go --stdin        # or export OPENCODE_GO_API_KEY
mar config set default_provider opencode-go
mar                                     # opencode-zen uses OPENCODE_API_KEY
```

Tags `vX.Y.Z` matching `packages/agent_cli/pion.toml` publish the archives,
`install.sh` and `SHA256SUMS` through `.github/workflows/release.yml`.

## Build and test

The bootstrap script installs the revision in `TOOLCHAIN`. The Linux integration
suite also uses Bash, OpenSSL, Python 3 and the reference `zstd` decoder.
The tests start local peers and supervised child processes. They require no
provider credentials.

```sh
eval "$(sh scripts/ensure-pionc.sh --env)"
bash scripts/check.sh
mkdir -p out
pionc build --release --locked packages/agent_cli -o out/agent-runtime
out/agent-runtime --version
```

## Standalone CLI

Build the same entry point as `out/mar` or link it to `out/agent-runtime`.
Both names support the existing host protocol and version probe. The standalone
shell targets Linux and macOS. It uses a dedicated private directory
`$MAR_HOME` (default `~/.mar`, mode 0700) for configuration, credentials,
the Unix socket and sessions.

```sh
ln -s agent-runtime out/mar
out/mar config set default_provider ollama
out/mar config set default_model llama3.2
out/mar -p "Explain this repository" --approval read_only
out/mar run "What did we miss?" --continue --json
out/mar sessions --limit 10
out/mar resume
out/mar daemon status
out/mar daemon stop
```

When stdin and stdout are terminals, `mar` opens a full-screen chat.
Use `mar tui --inline` to keep terminal scrollback, or `mar tui --continue`
to resume the latest session. Explicit `tui` requires both terminals.
`mar chat`, redirected input or output, `-p` and `--json` keep the line
interface. Bare `agent-runtime` prints usage and exits with status 2.

| In the terminal | Action |
| --- | --- |
| Enter, Ctrl+J | Send or steer a running turn, insert a newline |
| Ctrl+Z, Ctrl+Y, Ctrl+E | Undo, redo, edit the draft using the first nonblank setting in `$VISUAL`, `$EDITOR`, then `vi` |
| Alt+Enter | Fold or unfold a large bracketed paste |
| `@`, `/` | Complete a workspace file or command with arrows and Tab |
| Tab, PgUp/PgDn | Toggle tool details and diff previews, scroll history |
| Ctrl+P, `/sessions`, `/resume ID`, `/new` | Pick, resume or create a session |
| `/model [NAME]`, `/approval ask\|auto\|read_only` | Switch model or tool policy |
| Esc | Close the top menu, otherwise interrupt a running turn |
| Alt+M, Alt+Z | Toggle mouse support, suspend the terminal |
| Ctrl+C, `/quit` | Disconnect and leave the daemon turn running |

Use `/help` for shortcuts, `/compact` to compact context and `/cancel` to
interrupt a turn. Approval prompts accept `y`, `s`, `n` or Esc to cancel the
turn. A decision on another attached client dismisses the same request.
Send a path such as `/etc/hosts` as ordinary text. Start with `//` to escape a
command. For example, `//help` sends `/help`.
File edit previews compare the requested fragments. Write previews show
submitted content as additions because the log has no previous file body.

The CLI starts a daemon on demand. `mar resume ID` joins a running turn in
the line interface. `--no-daemon` uses a private socket pair in this process.
Private turns end with the process. An active writer holds its session
lock, so a private instance cannot take over a live daemon session.
Use `mar gui` for the optional desktop client.

After an upgrade the CLI can replace an idle daemon automatically. If a
turn, background task or attached client is still present, finish the work
and detach before retrying. Older daemons must have no open sessions.
`mar daemon status` and `mar daemon stop` work across versions. Explicitly
stopping the daemon interrupts ongoing work.

Use `--provider`, `--model`, `--session ID` or `--continue`, `--cwd DIR`,
`--approval auto|ask|read_only`, `--json` and `--no-agents-md` with a prompt.
JSON mode emits notifications, including the session ID, to stdout. Diagnostics
and approval questions go to stderr. The default policy is `ask`. Enter
`y` for a single use, `s` to trust that tool for the current live session,
or `n` to refuse. An unanswered request at EOF is denied. `read_only` denies
file mutation, commands and MCP calls. `auto` permits execution under your OS
identity. Review configured MCP programs before enabling them. Discovery can
start those programs even before a model makes a call. The working directory
and approval policy do not sandbox a shell command.

Run `agent-runtime` without arguments to print usage and exit with code 2.
Resuming a live session keeps its current settings unless you explicitly
override them. Instruction files may link to regular files inside the
repository. Each canonical file is included once.

### Desktop client

Build the GPU host separately. The CLI and the normal workspace tests do
not link a window system. The Linux desktop build requires GTK4, EGL,
GLES3 and Pango/Cairo development files. On macOS the host uses Metal.

```sh
pionc build --locked --release apps/mar_gui_app -o out/mar-gui
out/mar gui --cwd . --theme dark --approval ask
```

`mar gui` looks for an executable at `MAR_GUI_BIN`, beside the running CLI,
then on `PATH`. It forwards the private home and its own executable path.
When starting `mar-gui` directly, use `--mar-home DIR` and `--mar-bin PATH`
to override `MAR_HOME` and the default `mar` on `PATH`. Both forms accept
`--session ID`, `--cwd DIR`, `--provider NAME`, `--model MODEL`,
`--approval ask|auto|read_only`, `--no-agents-md` and `--theme light|dark`.

Open a session in the sidebar or start a new one. Press Enter to submit
or Shift+Enter for a new line. During a turn, use **Steer** for another
instruction or **Stop** to cancel. Expand a tool to inspect its arguments
and result. Successful edits preview the submitted replacement and writes
show the submitted content as additions. Line numbers are relative to the
preview because the tool reports only the byte count.

Approval decisions from another attached client dismiss the same request
here. Settings shows configured providers and MCP tool counts and lets you
toggle repository instructions for the current session. Manage credentials
and servers with `mar auth` and `mar mcp`.

For deterministic 3x desktop previews, run the separate offscreen target.
It renders the shared view with sample data and needs no running daemon.

```sh
mkdir -p out/shots
pionc build --locked apps/mar_gui_shots -o out/mar-gui-shots
MAR_SHOTS="$PWD/out/shots" out/mar-gui-shots
```

On headless Linux, set `EGL_PLATFORM=surfaceless` and
`LIBGL_ALWAYS_SOFTWARE=1` for Mesa. The light, dark and settings pictures
are 3600 × 2280 pixels. The narrow picture is 2460 × 2040 pixels.

### Providers and secrets

Run `mar config path` to locate `config.toml`. The built-in providers are
`openai` (default), `anthropic`, `deepseek`, `openrouter`, `gemini`, `kimi`,
`opencode-go`, `opencode-zen`, `ollama` and `codex`. Environment keys take
precedence over saved keys. Use `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`,
`MOONSHOT_API_KEY` or `KIMI_API_KEY`, `OPENCODE_GO_API_KEY` or
`OPENCODE_API_KEY`. The OpenCode presets send `x-opencode-session: mar`.
Configured `headers` merge with the preset headers and replace equal names.
Ollama defaults to an anonymous local endpoint. Custom providers specify
their token limits, protocol and endpoint. Set boolean flags in
`[providers.NAME.capabilities]` to override individual defaults. For example,
set `image = true` for a local vision model. Chat Completions omits
`parallel_tool_calls` unless the preset or configuration specifies it.

```toml
default_provider = "local"
default_model = "local-model"
approval_policy = "ask"
context_window = 32768
max_output_tokens = 4096

[providers.local]
protocol = "openai_chat"
base_url = "http://127.0.0.1:8080/v1"
api_key_env = "LOCAL_API_KEY"
default_model = "local-model"
headers = { X-Client = "mar" }

[mcp.docs]
transport = "http"
url = "http://127.0.0.1:8400/mcp"
bearer_env = "DOCS_TOKEN"
```

Protocols are `openai_responses`, `openai_chat`, `anthropic_messages` and
`codex_responses`. Use `mar auth set NAME --key-env VAR` or pipe the key
to `mar auth set NAME --stdin`. `mar auth list` shows the saved names and
credential types. `mar auth remove NAME` removes an entry. The file is
`credentials.json`, mode 0600. For Codex use `mar auth set codex --key-file PATH`
with an absolute path to a 0600 regular file containing a short-lived access
token. An external account manager rotates it. Claude.ai subscription
authentication is unsupported. Keep secrets out of prompts, headers,
command arguments and workspace instructions.

Manage MCP entries with `mar mcp list`, `mar mcp remove NAME` and
`mar mcp add NAME` followed by `stdio PROGRAM [ARG...]`,
`unix_http SOCKET [BEARER_ENV]` or `http URL [BEARER_ENV]`.
HTTP requires HTTPS or loopback at 127.0.0.1. Each stdio operation owns
a fresh initialized process. Initialization and discovery have a ten-second
deadline per request. Calls accept cancellation and an optional positive
`timeout_ms` in the stdio server table. A call timeout fails the tool.

Commands and stdio servers inherit the daemon environment, including SSH,
GitHub, proxy and build settings. Known provider credentials and
all configured `api_key_env` and `bearer_env` names are stripped. In a stdio
table, use `env_passthrough = ["PROJECT_MODE"]` to forward a client variable
or `env = { LOG_LEVEL = "info" }` to set a value. Explicit values take
precedence. Neither setting restores stripped variables.

Use HTTP for servers requiring session state
across calls. See [the standalone protocol](SPEC.md#standalone) for the
Pion client and attach semantics.

## Release benchmarks

Run the four scale checks separately from the fast test suite on Linux.
Install GNU time, util-linux, coreutils, awk and zstd. The launcher requires
a tmpfs at `/dev/shm`. Discovery needs 2 GiB and 600,000 free inodes.
It creates a private temporary directory and checks its removal on exit.

```sh
eval "$(sh scripts/ensure-pionc.sh --env)"
mkdir -p out
pionc build --release packages/agent_bench -o out/agent-bench
bash scripts/bench.sh out/agent-bench all
```

Choose `sessions`, `archive`, `discovery` or `pages` to run one check.
Use `sample` for a 32-query smoke test without a throughput gate.
The launcher reports GNU time wall time and peak RSS for each process.
It times fixture preparation separately. The checks in §11.2 use monotonic
microseconds for operations, including result validation. A positive
margin shows how far a measurement falls below a cap or exceeds a minimum.
A failed check exits nonzero.

## Legacy JSON run

Start a local Chat Completions server with streaming enabled. Set the model
name, endpoint and token limits below to match that server. This example
disables all tools. Enabling local tools gives the model file and command
access under the runtime's OS identity. The workspace only sets the working
directory.

```sh
out/agent-runtime run <<'JSON'
{"data_dir":"./sessions","workspace":".","text_only":true,"system_prompt":"Answer briefly.","text":"What is a checksum?","execution":{"profile_id":"local","execution_revision":"1","protocol":"openai_chat_completions","model":"local-model","base_url":"http://127.0.0.1:8080/v1","auth":{"kind":"none"},"limits":{"context_window":8192,"max_output_tokens":1024}}}
JSON
```

`run` reads a single line and emits newline-delimited JSON. The first response
contains `result.session_id`. Follow `live` text deltas for the answer and
`turn_ended.outcome` for completion. To continue the session, pass its
`session_id` in the next request. Use a new increasing decimal `input_id` and
a unique `request_id` per input when managing retries.

## Inspect a session

```sh
out/agent-runtime inspect ./sessions "$SESSION_ID"
out/agent-runtime inspect ./sessions "$SESSION_ID" before "$EVENT_ID"
out/agent-runtime inspect ./sessions "$SESSION_ID" after "$EVENT_ID"
```

Inspection returns status and up to 50 events in chronological order. The
cursor is exclusive. Readers can run alongside the writer and read both
active JSONL and compressed segments. Protect the session directory as
sensitive data. It contains prompts, model responses, tool arguments and
artifacts.

## Embed or supervise

`agent-runtime monoid-rpc` accepts one JSON-RPC request per line on stdin.
Open one session per process with `open`, then send `prompt` and optional
`steer` inputs. Read responses and asynchronous notifications on stdout.
Use `status` during a turn to reconcile receipts, consumption and the event
sequence. On a cold restart, use `open` with the original session ID and
`recover_only: true`. Unknown tool outcomes are recorded as interrupted.
Recovery skips MCP discovery and needs no provider credentials. Send a valid
`retune` before requesting a prompt, steer or compaction.
See [the host protocol](SPEC.md#host-protocol) for
message shapes and [the model gateway](SPEC.md#model-gateway)
for execution settings. Supply credentials through a private channel at
open or retune time.

| Package | Responsibility |
| --- | --- |
| `agent_core` | Event schema, replay, decisions, projection and host codecs |
| `agent_store` | Locked writer, recovery, compression and read-only `SessionQuery` |
| `agent_model` | Cancellable transport, four provider adapters and usage accounting |
| `agent_tools` | Tool policy, local tools, process supervision and MCP client |
| `agent_runtime` | Session slots, timers, command dispatch and durable transitions |
| `agent_testkit` | Virtual ports, deterministic replay and fault injection |
| `mar_tui` | Interactive terminal client and transcript projection |
| `mar_gui` | Desktop workspace, conversation view and daemon worker |
| `agent_cli` | Command-line and stdio hosts |
| `agent_bench` | Opt-in Release benchmarks for sessions, storage and history |

## License

MIT
