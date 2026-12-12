# agent-runtime

A standalone Pion agent runtime with durable sessions. The CLI and the host
protocol use the same single-writer runner. See [SPEC.md](SPEC.md) for the
behavioral contract and [AGENTS.md](AGENTS.md) for repository rules.

## Build and test

The bootstrap script installs the revision in `TOOLCHAIN`. The Linux integration
suite also uses Bash, OpenSSL, Python 3 and the reference `zstd` decoder.
The tests start local peers and supervised child processes. They require no
provider credentials.

```sh
eval "$(sh scripts/ensure-pionc.sh --env)"
pionc fmt --check --json .
pionc check --json .
pionc test --json .
mkdir -p out
pionc build --release packages/agent_cli -o out/agent-runtime
out/agent-runtime --version
```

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

## Run one turn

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
See [the host protocol](SPEC.md#10-monoid-宿主协议与双引擎接入契约) for
message shapes and [the model gateway](SPEC.md#6-模型网关modelgateway与-monoid-凭据对接)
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
| `agent_cli` | Command-line and stdio hosts |
| `agent_bench` | Opt-in Release benchmarks for sessions, storage and history |

## License

MIT
