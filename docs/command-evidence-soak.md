# Collecting command evidence for issue #19

Issue #19 stays open until field evidence shows how often a command the bridge reports as
handed off goes uncorroborated. Three kinds of evidence are still outstanding:

1. An **A0 completion bench**, run on bridge firmware. It shows whether one B0 produces one
   coprocessor completion.
2. A **two-board `tx_summary` soak**. One EFM8BB1 bridge and one OB38S003 bridge both
   advertise `tx_summary: 1`.
3. **Operator observations**: whether the blind actually moved, recorded by command ID.

Home Assistant cannot run these tests for you. The integration records what it learns about
each command and exports it in one redacted file that you can attach to the issue. The export
only observes commands. It never publishes a frame, retries a command, changes routing or
repeats, or changes a cover's position or `position_confidence`.

## What the export contains

Download diagnostics for any Zemismart Blinds entry: *Settings → Devices & services → Zemismart
Blinds → ⋮ → Download diagnostics*. The `command_evidence` section covers every command the hub
published since Home Assistant started or since the last reset. Reloading or reconfiguring the
only loaded Zemismart Blinds entry also starts a new window, for example when you change its
repeats. Download first if you want to keep the results:

| Field | Meaning |
| --- | --- |
| `window_started`, `window_seconds`, `generated_at` | The time window the counts cover (UTC). |
| `counts` | Totals for the whole window, including commands no longer listed. |
| `by_bridge` | The same totals for each transmitting bridge. Use these to compare two boards. |
| `commands` | The most recent 256 commands, oldest first. |

Each entry in `commands` has these fields:

- `published_at`, `age_seconds`, `bridge_id`, `boot`, `command_id`: identify the command.
  Note `command_id` next to your physical observation.
- `remote`: a label such as `remote-1`, matching the covers section of the same download. The
  label is not a remote identity and differs between downloads. Prefixes, remote IDs,
  calibration bases and raw frames are never included.
- `channels`, `kind` (`movement`, `stop` or `other`), `timed`.
- `lifecycle`:
  - `handoff`: the bridge reported `started`.
  - `accepted`: admission only.
  - `rejected`, `ack_timeout`, `start_timeout`, `displaced`, `cancelled`, `error`: published,
    but Home Assistant stopped waiting before a `started` status arrived. This does not prove
    the bridge never sent the command; a later summary can still show handoffs.
  - `published`: still waiting for a status.
- `tx_summary_status`:
  - `handoffs_complete`: a conserved, untruncated summary.
  - `truncated`: a summary that reports an interruption.
  - `pending`: no summary yet. The command is still in flight, or it is younger than
    `settle_seconds` (120 s) plus its own STOP deadline when it is timed.
  - `missing`: the bridge advertised support and owed a summary, but none arrived within that
    time. A summary is owed once the bridge reported a handoff, or once it accepted or
    displaced the command, even if `started` never arrived.
  - `not_expected`: Home Assistant saw no sign that the bridge scheduled the command: it was
    rejected, no admission ack arrived, or it was cancelled or failed before admission. So no
    summary is counted as owed. A lost admission ack lands here too, even if the bridge did
    schedule the command, as the `lifecycle` note above allows.
  - `unsupported`: the bridge did not advertise support when the command was published.
- `tx_summary`: the accepted summary counts, or `{"evidence": "unknown"}`.
- `peer_observation`: `observed` (with the hearing bridges), `not_observed` (with the number of
  eligible peers) or `unavailable`.
- `coprocessor_completion`: always `unknown`. No supported bridge contract reports an A0
  completion to Home Assistant yet.

Each record keeps the evidence it received, even after the transmitting bridge reboots. The
per-cover `last_command_*` fields instead go `unknown` when the boot changes. Evidence is held
in memory only. A Home Assistant restart starts a new window.

The counts that matter most for #19:

- `handoff_without_peer_observation`: the bridge reported a handoff and Home Assistant matched no
  other bridge's frame to it. This includes commands with no eligible peer (`unavailable`). It
  also includes commands Home Assistant gave up on before `started`: their frames can no longer be
  matched, even if a peer heard them. For peer misses only, count the entries in `commands` with
  `lifecycle: handoff` and `peer_observation.status: not_observed`. That list holds the newest
  256 commands.
- `handoff_without_any_corroboration`: a handoff with neither a peer observation nor a complete
  summary.
- `no_handoff_reported`: published, but the lifecycle ended as `rejected`, `ack_timeout`,
  `start_timeout`, `displaced`, `cancelled` or `error` before `started`, and no summary showed a
  handoff either. If the `accepted` status is lost, the command ends as `ack_timeout` and counts
  here even when `started` did arrive, unless a summary corrects it.
- `handoff_from_summary_only`: no `started` was reported, whether the command is still awaiting
  a status or Home Assistant gave up on it, but the bridge's summary reports handoffs. Both
  handoff counts above include these commands.
- `tx_summary.missing`: commands whose `tx_summary_status` is `missing`. A capable bridge
  reported a handoff, or accepted or displaced the command, and its summary never arrived
  within the settle time. Evicted commands are counted but not listed; see the eviction note
  under the two-board soak. Once 128 newer commands have been published, an older one
  stops accepting its summary and also counts as `missing`.

None of these counts means a motor failed. A peer can miss a frame the motor decoded, and a peer
can hear a frame the motor ignored. Only your physical observation, or an independent position
sensor, tells you what the blind did.

## Starting a window

Call the admin-only service before each run so the download covers exactly that run:

```yaml
action: zemismart_blinds.reset_command_evidence
```

This clears the records and counts and starts a new window. It sends nothing to any bridge.

## Two-board `tx_summary` soak

1. Flash one EFM8BB1 Portisch bridge and one OB38S003 bridge with firmware advertising
   `caps: {"tx_summary": 1, "a0_complete": 0}` in retained `rf433/<bridge>/info`. Confirm both
   appear with `contract_v: 3` and a `boot` under `bridges` in the download.
2. Route the soaked covers through those bridges, by area or as the default bridge. Leave at
   least one other listening bridge online, or peer observation will be `unavailable`.
3. Run `zemismart_blinds.reset_command_evidence`.
4. Let normal automations run for at least two nights. Include a Wi-Fi or MQTT reconnect and,
   if practical, an OTA update on each board.
5. Download diagnostics and attach the file to #19. Report from `by_bridge` for each board:
   `published`, `handoff_reported`, `handoff_from_summary_only`, `no_handoff_reported`,
   `tx_summary.handoffs_complete`,
   `tx_summary.truncated`, `tx_summary.missing` and `handoff_without_peer_observation`.

If more than 256 commands ran, the per-command list keeps only the newest. The counts still
cover the whole window. An evicted command that owed a summary and never got one counts as
`missing` if its settle time had passed, and stays `pending` if it was evicted sooner.

## Operator observation run

1. Run `zemismart_blinds.reset_command_evidence`.
2. Command one cover at a time from Home Assistant while watching the blind. For each trial,
   record the time, the cover, the direction and whether the blind moved.
3. Download diagnostics. Match each trial to its entry in `commands` by time and `remote`
   label, then note its `command_id`.
4. Post a table to #19 with one row per trial and these columns: `command_id`, `bridge_id`,
   `lifecycle`, `tx_summary_status`, `peer_observation.status` and the physical outcome.

Use at least 30 trials per setting. A miss rate needs more than 100 trials before you can call
it low. Raise repeats for a marginal remote only after you accept the cost of slower takeover
detection. The README section [Good to know](../README.md#good-to-know) explains that tradeoff.

## A0 completion bench (firmware)

A0 correlation must be proven on the bridge before Home Assistant can consume it, so this bench
runs against the bridge firmware, not this integration:

1. Put a logic analyser on the ESP8285 ↔ radio-MCU UART of each board variant.
2. Use a bogus remote identity that no motor is paired to, so the test cannot move a blind.
   Send solo, then N-way concurrent, commands.
3. Check that each B0 yields exactly one `AA A0 55` after its embedded repetitions. Measure the
   latency, and note which control commands also produce A0.
4. During the same run, download diagnostics. For each command, compare the analyser's B0/A0
   counts with `tx_summary` handoffs and peer observations. Report any disagreement on #19 as a
   telemetry state, not as a motor failure.

Until a bridge advertises `a0_complete: 1` and Home Assistant consumes it,
`coprocessor_completion` stays `unknown`.
