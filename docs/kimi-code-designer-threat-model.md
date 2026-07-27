# Kimi Code Designer adapter threat model

## Scope and assets

The adapter gives the Codex root one bounded `design_handoff` operation through
the official Kimi Code CLI 0.29.2, the first-party managed OAuth provider, exact
alias `kimi-code/k3`, and effort `max`. Assets are the user's OAuth credentials,
design packet, returned handoff, executable integrity, routing integrity, local
configuration, and the absence of durable Kimi sessions or model-facing tools.

The Codex root remains the orchestrator. Kimi cannot plan, approve, implement,
contact another role, request subprocesses through model-facing tools, or receive
arbitrary CLI arguments.

## Trust boundaries

- Codex passes a UTF-8 packet on stdin to the packaged adapter. The adapter requires
  EOF within a fixed deadline, rejects oversized input while reading, and rejects
  embedded NUL bytes before constructing subprocess arguments.
- The adapter resolves only the regular, single-link executable at the canonical
  per-user Kimi installation, rejects it above a fixed 256 MiB limit before and
  while hashing or copying, copies unchanged bytes into a kernel-sealed immutable
  `memfd`, and launches every probe and model subprocess through that snapshot
  descriptor. The first release fails closed outside Linux, where the same
  immutable snapshot and descriptor traversal are unavailable. The executable
  must not be group- or world-writable.
- The adapter validates the bounded OAuth JSON, copies it into an anonymous
  `memfd`, and projects only that opaque snapshot into a real temporary credentials
  directory. `/proc/self/fd` therefore identifies a deleted memfd rather than the
  live credential path, and parent traversal cannot reach the live Kimi home.
  Status and invoke both seal the source snapshot against writes. Kimi 0.29.2
  refreshes by atomically replacing the isolated projection with a new regular
  file; after every other attestation succeeds, the adapter exchanges that
  schema-valid materialized refresh with the live path, validates the displaced
  source inode, and rolls the exchange back if a concurrent replacement won the
  race. The credentials directory is inode-bound and adapter-locked before the
  source opens. A single deterministic staging name makes crash leftovers
  discoverable: read-only status reports `RECOVERY_REQUIRED`, while a requested
  invoke validates and removes exact safe OAuth staging before continuing. Invoke
  preflights atomic exchange support on the live filesystem before credential
  access; status performs no live-directory exchange probe.
  Credential payloads are never printed, logged, serialized into results, or
  returned.
- The exact config and tool-free agent are immutable sealed memfds. The empty
  skills directory has write permission removed, is opened, and is unlinked before
  launch, so its inherited descriptor remains listable but the audited CLI cannot
  add entries through normal filesystem operations. The child receives none of
  the live credential source, directory, config, agent, or skills paths.
- Kimi receives the bounded packet as `--prompt` because version 0.29.2 exposes no
  prompt-on-stdin control. It runs from an empty workspace with an empty skills
  directory and a highest-priority explicit agent whose tool allowlist is empty.
  Version, help, and provider probes run from that same checked-empty workspace.
- Kimi's isolated home, OS home, workspace, and request journal live only in a
  verified `/dev/shm` tmpfs directory with a private ownership marker and an
  exclusive lifetime lock acquired before the ownership marker is published. Each
  status or invoke removes unlocked, exactly marked
  crash leftovers before resolving the user home or installed CLI; unmarked or
  active directories are preserved.
  Child `TMPDIR`, `TMP`, and `TEMP` all resolve to a private subdirectory of that
  same verified operation root.
  Kimi's stdout and temporary request journal cross back into the adapter. Stderr,
  provider output on failure, session identifiers, and credential data do not.

## Threats and controls

| Threat | Control |
| --- | --- |
| Arbitrary or replaced CLI | Canonical fixed path, regular/single-link/owner checks, rejection of group/world write access, a 256 MiB cap enforced from metadata and during every hash/copy read, source SHA-256 around copying and after use, and a private `memfd` sealed against writes, growth, shrink, and seal removal. Every subprocess executes that immutable snapshot through `/proc/self/fd`; path or source-inode replacement cannot substitute the launched bytes. |
| Model or effort substitution | Fixed alias and effort in argv and environment; exactly one journal request must report Kimi provider identity `kimi`, model `k3`, alias `kimi-code/k3`, first turn/step `0.1`, and effort `max`. The attested provider implementation uses the OpenAI-compatible wire protocol. |
| Custom provider or API-key override | Minimal environment removes provider, credential, endpoint, proxy, CA, and model overrides. The temporary config contains exactly the audited managed provider and K3 alias; JSON status must bind `kimi-code/k3` to `managed:kimi-code`, an empty API key, the first-party OAuth reference, and the official endpoint. |
| Tool use, repository reads, or edits | The workspace is checked empty before and after every probe and model call. Config and explicit `tools: []` agent bytes are immutable sealed memfds, while the empty skills descriptor refers to an already-unlinked `0500` directory. Stream rejection of tool calls/results and a referenced empty request tool snapshot provide independent detection. |
| Retry, compaction, or hidden extra model request | One step, zero retry configuration, exactly one request message, and exactly one timestamped `llm.request` plus its timestamped referenced tool snapshot in the bounded append-only journal. The normal first `turnStep` must be `0.1`; only an audited allowlist of lifecycle record types with exact journal metadata and valid timestamps is accepted. Recursive retry, compaction, provider, LLM, tool-role/tool-call/tool-content activity, unknown request-field, additional-request, or trace ambiguity fails closed. |
| Persistent conversation/session | All Kimi runtime data, including standard runtime temporary files, is under a private, verified tmpfs home removed before return. Abrupt-death leftovers are volatile across host restart and are removed by the next status or invoke only when an exact owner marker and unlocked directory prove adapter ownership; source Kimi home must not gain a session. |
| Credential disclosure | The adapter reads only the one bounded, exact-schema OAuth file into memory and an anonymous snapshot. The subprocess cannot resolve the live source path and never inherits its descriptor. Process output is withheld on failure, results contain no account or credential fields, and the handoff is rejected if it contains either the current or refreshed access/refresh token. Tests use canary secrets for both states. |
| Malformed or oversized output | Incrementally capped stdout/stderr capture terminates the process at the byte limit; strict UTF-8 and finite JSON reject duplicate object keys, event and trace counts are capped while iterating, schemas are exact, one assistant message is required, and no value is truncated. |
| Hung process or ordinary descendants | Every capability, provider, and model subprocess gets a bounded timeout and new POSIX process group. Before exec, Linux `PR_SET_PDEATHSIG` arms `SIGKILL`; an inherited pidfd is polled to prove the original adapter process is still alive, and a numeric parent-PID check independently detects reparenting. Abrupt adapter death therefore kills or prevents the direct Kimi child even if the numeric PID is reused. Exit is observed with `waitid(..., WNOWAIT)` so the leader is not reaped and its PID/PGID cannot be recycled before the group is killed after success, failure, or interruption. Cleanup never waits indefinitely. The audited print route has tools, plugins, hooks, updates, cron, background survival, and model-facing subprocesses disabled; a publisher-compromised binary that deliberately creates or moves descendants remains outside the provenance boundary. |
| Prompt disclosure in failures | The prompt-bearing argv is never attached as a chained timeout or process-start exception; adapter errors and tracebacks retain only redacted fixed messages. |
| Stalled or malformed packet input | Nonblocking poll-based stdin acquisition requires EOF within a fixed deadline, rejects oversized input immediately, restores descriptor flags, and rejects embedded NUL bytes before subprocess construction. |
| Config or credential path replacement | The credentials directory is opened no-follow, inode-bound to the precheck, and held under an adapter-wide shared/exclusive directory lock before the source opens. Source descriptors use nonblocking no-follow opens so a raced FIFO or non-regular entry cannot hang before validation and timeout controls. Config and every OAuth source snapshot are kernel-sealed. Invoke rechecks the live OAuth path, directory, descriptor identity, and digest immediately before the billable subprocess. It accepts only an exact-schema refresh materialized by Kimi's audited atomic writer in the isolated directory, revalidates the unchanged source and directory, stages a private `0600` replacement at one deterministic recovery name, atomically exchanges it with the source, validates and hashes the displaced inode before unlinking, rolls back identity or content drift, and fsyncs the directory. A stale safe stage is removed only by a writable invoke under the exclusive directory lock; status fails read-only with `RECOVERY_REQUIRED`. Atomic-exchange capability is tested on the actual OAuth filesystem before credential access. Any source drift fails closed without clobbering the observed concurrent replacement. |
| Hidden or redirected request trace | The entire bounded session tree is opened and walked through no-follow directory descriptors; the trace is opened and read through its parent descriptor with identity checks before/after reading. Every `wire.jsonl` is counted, hidden `.wire.jsonl` state is rejected as ambiguous, and exactly one non-hidden trace at the audited main-agent path is accepted. |

## Evidence and truthfulness

The temporary journal is request-side evidence emitted by the audited CLI. It
shows which route and tool table the CLI prepared, but it is not a provider-signed
runtime identity assertion. Results therefore use `request_route_attestation`, set
`runtime_model_confirmed` to false, and must never claim `USED_CONFIRMED` from this
evidence alone.

Kimi Code 0.29.2 has no non-billable login-status command. Read-only adapter status
therefore proves only that a private OAuth file is present and the sealed route is
configured; it reports authentication unverified and `locally_ready: false`.
It also reports runtime identity as `unverified`, never request-route attestation.
It omits publisher identity because local path, version, controls, and hashing do
not establish code-signing or distribution provenance.
Credential usability and request-route evidence are established only by a
user-requested design invocation.

## Residual risks

- Kimi Code must receive the packet in child-process argv. On hosts where another
  same-user process can inspect process arguments, that process can observe the
  packet during the call. Packets must not contain credentials, and a future
  reviewed Kimi prompt-on-stdin control should replace argv transport when one is
  available.
- The adapter necessarily handles OAuth payload bytes in its own process to create
  the anonymous snapshot and reconcile a successful refresh. A same-user process
  with operating-system permission to inspect another process's memory or file
  descriptors remains outside this adapter's isolation boundary. The Kimi child
  itself receives only the memfd snapshot, never the live path or source descriptor.
- The initial sealed route is Linux-only. macOS needs an equivalent immutable
  executable snapshot, while Windows additionally requires a reviewed Job Object
  launcher that starts suspended, assigns before execution, and kills the job on
  close. Until then both report unavailable before accessing credentials.
- A compromised official binary with the audited version string is outside local
  publisher verification; per-call hashing detects change during use but does not
  establish code-signing provenance. Such a binary could deliberately restore
  permissions on an inherited descriptor or move a descendant into another process
  group/session; those behaviors are not contained by the local adapter. Distribution
  provenance remains an install and release concern.
- Linux parent-death signaling applies directly to the Kimi leader. The audited
  tool-free print route does not launch a long-lived worker, and normal cleanup
  kills the complete unreaped process group. A publisher-compromised binary that
  deliberately creates or reparents descendants remains outside this boundary.
