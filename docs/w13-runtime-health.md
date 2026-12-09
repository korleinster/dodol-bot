# W13 Runtime Health and Recovery

## Scope

W13 adds observable, fail-closed runtime health without exposing a new port or
granting a Discord bot access to Docker or the host service manager.

## Gateway health

- `on_disconnect` immediately marks the local runtime unhealthy.
- A full reconnect restores health in `on_ready`.
- A Discord session resume restores health in `on_resumed`; it does not repeat
  deployment or startup notifications.
- A recovery lasting at least 60 seconds emits one bounded operational alert
  with the observed downtime.

## Voice health

A configured `voice_channel_id` is configuration only. The runtime is connected
only when `VoiceClient.is_connected()` is true and the active channel matches
the configured channel.

Recovery is serialized per guild:

1. detect a missing, disconnected, or wrong-channel client;
2. force-disconnect a stale client with a five-second cleanup bound;
3. retry connection up to three times with bounded exponential jitter;
4. publish `connected`, `connecting`, `recovering`, or `unavailable` using safe
   error codes only;
5. emit one incident alert and one confirmed-recovery alert.

Bridge target health is projected per guild. The aggregate container state is
never copied across targets.

### Voice incident evidence (implementation pending separate rollout)

Each bot writes its own JSONL file at
`/app/data/voice-incidents-001.jsonl` through `voice-incidents-004.jsonl`,
using the already mounted data directory. This file is independent of Docker
stdout. The implementation also permits legacy bot numbers 005–009 without
changing their voice policy. A fresh random `process_id` at TTS cog startup
distinguishes an `os.execv` process replacement even if the OS PID stays the
same. `process_start` marks that lifecycle. The file is private to the
container user; a pre-existing symlink or publicly readable file is rejected.

Events contain a timestamp in milliseconds, bot and guild numbers, one
incident ID, and selected fixed-enum status, trigger, detection path, and
outcome fields. Voice WebSocket close codes are numeric (1000–4999) or null
when unavailable. The scoped voice-client observer records a boundary event
before discord.py 2.7.1 can clear the client. A later unhealthy observation
links that boundary ID to the incident. An external voice-state event, a
WebSocket timeout, and a failed connect may have no close code. The detection
path is `ready`, `keepalive`, `playback`, or `other`. No voice token, endpoint,
Discord message, exception text, or raw debug trace is written.

`incident_start` precedes stale-client cleanup; `cleanup`, `attempt`,
`attempt_outcome`, `retry_exhausted`, and `incident_end` share its ID. Repeated
exhausted cycles retain the active incident until a healthy connection is
observed or the configuration is removed. Recovery and alert behavior is
unchanged if file writes fail. Retention runs at most once every five minutes
when below the byte cap and on every cap crossing, keeping at most 14 days
and 2 MiB per bot (pruning below the cap to leave headroom).

For inspection, read the individual bot's JSONL file as the container user;
correlate `incident_id` and `boundary_id`, then compare `process_id` across
`process_start` records. A missing code is evidence unavailable, not a
Discord closure code of zero. The incident file is local operational data,
not a bridge route or a notification source. Deleting or rotating it manually
is unnecessary; retain copies only under the same private access controls.

The Compose Docker JSON stdout configuration is 10 MiB × 5 files per bot.
Live host log cleanup has not been verified. Verify host disk and Docker log
usage and capacity before any approved deployment; check the incident file's
retention, owner/mode, actual close-code capture, and recovery continuity on
the live bot during separately approved acceptance. No deployment or service
restart is implied by this implementation.

## Container probe

The process atomically refreshes `/tmp/dodol-bot-health.json` every five
seconds. `python -m src.health_probe` accepts only a fresh file whose Discord
gateway, scheduler, and configured voice state are ready. No guild ID, channel
ID, token, HMAC secret, traceback, or environment value is written.

Compose checks the file every 15 seconds with a 90-second start period and four
retries. Docker marks a failed probe unhealthy but does not automatically
restart it; restart automation requires its own separately approved host-side
control plane.

## Verification

- Run `python -m unittest discover -s tests`.
- Run `python -m compileall -q main.py src tests`.
- Run `docker compose config` on a host with Docker Compose.
- Confirm no service mounts `/var/run/docker.sock`.
- During rollout, verify each bot independently in the order approved by the
  owner and stop before the next bot if any health gate fails.

## Production rollout

The owner-approved rollout completed on 2026-08-12 at commit `706b84b`.

- A pre-rollout SQLite online backup passed `PRAGMA quick_check`.
- The image was built without cache and contained no environment file,
  database, log, or backup under `/app`.
- All 96 tests passed inside the production image.
- Containers were recreated only in `004 → 001 → 002 → 003` order. Each target
  reached Docker `healthy`, logged the deployed commit and dedicated bridge
  socket, and left every other container unchanged during its gate.
- Bot 003 confirmed its configured Discord voice connection.
- Final live checks found all four containers on the same new image, all four
  dedicated sockets present, no recent scheduler-tick or bridge-start failure,
  and `PRAGMA quick_check=ok` on the live database.
- Tailscale, external ports, Home Assistant, and unrelated containers were not
  changed.
