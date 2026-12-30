# Working on agent-runtime (for agents)

## Authority
- `SPEC.md` is the single source of truth for behavioral contracts (`[CORE-*]`, `[PERSIST-*]`, `[EVENT-*]`, `[STATE-*]`, `[DECISION-*]`, `[PROVIDER-*]`, `[CONTEXT-*]`, `[TOOL-*]`, `[MCP-*]`, `[WAIT-*]`, `[HOST-*]`, `[SHELL-*]`, `[TESTKIT-*]`, `[PERF-*]`). Any contract change must update `SPEC.md` in the same PR.

## Package Boundaries & Core Purity
- `packages/agent_core`: **zero I/O, zero `World`, zero closures, zero `Float`/`Double` logic**. Use `Int64` milliseconds and token counts so the pure core stays deterministic and easy to reason about in Lean (`pionc extract-lean`).
- `packages/agent_store`, `packages/agent_model`, `packages/agent_tools`, `packages/agent_runtime`: library packages must never bind global ports, register process signals, or mutate process-wide environment. All external side effects sit behind the 6 testkit ports (`ModelPort`, `Clock`, `IdGen`, `FileSystem`, `StoreIo`, `ProcessSpawner`).
- `packages/agent_shell`: standalone configuration, private Unix IPC and reusable clients. Bind only the requested local socket. Leave process signals and environment ownership to the host.
- `packages/mar_tui`: use `pion-tui` for the terminal lifecycle, composer, rendering and VT replay. Keep the foreground update and view free of disk and socket I/O. Only the shell worker reads the daemon connection. No nested requests from notification callbacks.
- `packages/agent_cli`: binary host for the stdio protocol, standalone terminal and daemon entry point. Install termination handlers only when serving the daemon.
- Keep source files focused (<= 800 lines per file where practical).

## Dependencies & Toolchain
- Pin the compiler in `TOOLCHAIN` and resolve it via `sh scripts/ensure-pionc.sh --env`.
- Reuse `AFK-surf/pion` `std/*` (`std/fs`, `std/proc`, `std/tls` (tests only), `std/dial`, `std/net`, `std/json`) and `AFK-surf/pion-packages` (`tls13`, `webpki_roots`, `json`, `uuid`, `crypto`, `base64`, `url`, `http1`, `sse`, `websocket`, `zstd`, `glob`, `regex`, `flate`) rather than reimplementing standard protocols or codecs.
- Never commit build artifacts (`.o`, `.a`, `.obj`, `.exe`, binaries) or credentials/real emails.

## Testing & CI
- Tests are deterministic: virtual tests use `agent_testkit` ports with zero real disk, network, sleep, or subprocesses; real-adapter tests cover real `fsync`/`flock`, real process groups (`SIGKILL`), real `net::WakeHandle` cancellation, and real model/MCP end-to-end flows separately.
- Test terminal state with synthetic events. Exercise the built binary with `std/proc` PTYs, `tuitest` cell snapshots and the local daemon/model fixture. Do not use `debug_assert` in `*_test.pion`. Use a `require` helper or propagate errors to `panic` so checks stay active in release builds.
- Local fast-check loop during iteration: `pionc check --json` and `pionc test --json --package <pkg> --filter <name>`. Run full `pionc fmt --check`, `pionc check --json`, `pionc test --json`, and `pionc build` before pushing.
- Every CI, release, and maintenance workflow job (`ci.yml`, `release.yml`, `cache-prune.yml`) has a hard 3-minute limit (`timeout-minutes: 3`), records `JOB_START_EPOCH` as its first step, and emits the 60-second duration warning (`CI duration > 60s`) on `if: always()` as its last step. Keep Windows MSYS2 setup fast via main-only caching in `.github/actions/windows-pion/action.yml` (tracked in `.github/scripts/prune_caches.py`). Do not split jobs or raise timeouts to work around slow checks.
