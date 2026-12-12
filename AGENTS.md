# Working on agent-runtime (for agents)

## Authority
- `SPEC.md` is the single source of truth for behavioral contracts (`[CORE-*]`, `[PERSIST-*]`, `[EVENT-*]`, `[STATE-*]`, `[DECISION-*]`, `[PROVIDER-*]`, `[CONTEXT-*]`, `[TOOL-*]`, `[MCP-*]`, `[WAIT-*]`, `[HOST-*]`, `[TESTKIT-*]`, `[PERF-*]`). Any contract change must update `SPEC.md` in the same PR.

## Package Boundaries & `#verify` Purity
- `packages/agent_core`: **zero I/O, zero `World`, zero closures, zero `Float`/`Double` logic**. Use `Int64` milliseconds and token counts so the pure core remains compatible with Pion `#verify` and `pionc extract-lean`.
- `packages/agent_store`, `packages/agent_model`, `packages/agent_tools`, `packages/agent_runtime`: library packages must never bind global ports, register process signals, or mutate process-wide environment. All external side effects sit behind the 6 testkit ports (`ModelPort`, `Clock`, `IdGen`, `FileSystem`, `StoreIo`, `ProcessSpawner`).
- `packages/agent_shell`: standalone configuration, private Unix IPC and reusable clients. Bind only the requested local socket. Leave process signals and environment ownership to the host.
- `packages/agent_cli`: binary host for the stdio protocol, standalone terminal and daemon entry point. Install termination handlers only when serving the daemon.
- Keep source files focused (<= 800 lines per file where practical).

## Dependencies & Toolchain
- Pin the compiler in `TOOLCHAIN` and resolve it via `sh scripts/ensure-pionc.sh --env`.
- Reuse `AFK-surf/pion` `std/*` (`std/fs`, `std/proc`, `std/tls`, `std/dial`, `std/net`, `std/json`) and `AFK-surf/pion-packages` (`json`, `uuid`, `crypto`, `base64`, `url`, `http1`, `sse`, `websocket`, `zstd`, `glob`, `regex`, `flate`) rather than reimplementing standard protocols or codecs.
- Never commit build artifacts (`.o`, `.a`, `.obj`, `.exe`, binaries) or credentials/real emails.

## Testing & CI
- Tests are deterministic: virtual tests use `agent_testkit` ports with zero real disk, network, sleep, or subprocesses; real-adapter tests cover real `fsync`/`flock`, real process groups (`SIGKILL`), real `TlsWaker` cancellation, and real model/MCP end-to-end flows separately.
- Local fast-check loop during iteration: `pionc check --json` and `pionc test --json --package <pkg> --filter <name>`. Run full `pionc fmt --check`, `pionc check --json`, `pionc test --json`, and `pionc build` before pushing.
- CI enforces a hard 3-minute job timeout and a 60-second duration warning. Do not split jobs or raise timeouts to work around slow checks.
