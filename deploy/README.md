# Deploying vehicle-linux-node on the Raspberry Pi 5

Plain systemd services, no Kanto (CLAUDE.md). Everything runs from a user checkout in
`$HOME/vehicle-linux-node` or, after `deploy/pi/provision.sh`, `$HOME/vehicle-platform/vehicle-linux-node`;
`deploy/install.sh` syncs the environment and installs the units with the path of the checkout it runs from.

| Unit | Role | Notes |
|---|---|---|
| `vehicle-can-platform@can0` | platform CAN bus up | bitrate from the defs; normal mode (OTA client transmits later) |
| `vehicle-can-vehicle-tap@can1` | optional CL250 vehicle-bus tap | `listen-only on` always (invariant 1); raw logging only |
| `vehicle-kuksa` | Kuksa Databroker + kuksa-can-provider | `docker compose`, `CAN_PORT=can0`, databroker on 127.0.0.1 only |
| `vehicle-blackbox` | black-box recorder | `VEHICLE_BLACKBOX_DIR=$HOME/vehicle-data/blackbox`, `vehicle-linux-node-blackbox trigger <reason>` fires an event |
| `vehicle-live` | live telemetry uplink Kuksa -> MQTT 5 (D-109, provisional) | installed, **disabled by default**; see below |
| `vehicle-shutdown` | key-off clean shutdown listener on the platform bus (D-138, provisional): accepts rt-core `ShutdownRequest` (0x121), runs `systemctl poweroff`, answers `ShutdownAck` (0x122) and sends READY_TO_CUT after `sync` on stop | installed, **disabled by default**; enable with `sudo systemctl enable --now vehicle-shutdown` once rt-core sends the request |
| `vehicle-server` | native edge vehicle-server (D-077 local instance, D-122), 0.0.0.0:8000 | installed, **not enabled by `install.sh`**; `deploy/pi/provision.sh` enables it; see "New Pi from scratch" |
| `vehicle-llama` | rider-assistant LLM, llama.cpp `llama-server` on 127.0.0.1:8081 (D-121, provisional) | installed, **disabled by default**; see "Rider assistant LLM" |

CAN HAT: enable the overlay for your board in `/boot/firmware/config.txt`
(e.g. `dtoverlay=mcp251xfd,spi0-0,interrupt=25` for an MCP2518FD HAT) and reboot; the
units bind to `sys-subsystem-net-devices-<if>.device`.

The platform bus bitrate is read from the `Baudrate` attribute of `platform.dbc` (defs >= v0.28.0); there is no CLI override.

The vehicle bus tap is `can1` unless you say otherwise. If it is wired to another interface, create
`~/.config/vehicle-can.env` with one line, `VEHICLE_CAN_TAP_IF=<if>`, before enabling the units. The
tap unit starts only on that interface, and the platform unit and `vehicle-shutdown` refuse it, so
nothing on the Pi transmits or acknowledges on the vehicle bus (invariant 1).

## Live uplink (`vehicle-live`, D-109 provisional)

Subscribes the databroker over gRPC and publishes to the vehicle-server MQTT broker. Off until you
configure it: create `~/.config/vehicle-live.env` (mode 0600, never committed), then
`sudo systemctl enable --now vehicle-live`.

```
VEHICLE_MQTT_URL=mqtts://broker.example:8883   # plain mqtt:// only to loopback/private/.local hosts (else --allow-plaintext or VEHICLE_MQTT_ALLOW_PLAINTEXT=1); never with position
VEHICLE_DEVICE_ID=<device id>                  # MQTT username and topic prefix
VEHICLE_MQTT_TOKEN_FILE=/home/<user>/.config/vehicle-live.token   # the device token (D-077 item 3)
# optional: VEHICLE_LIVE_RATE_HZ=10  VEHICLE_LIVE_QUEUE_MAX=10000  VEHICLE_LIVE_HEALTH_FILE=<json>
```

- Topics (QoS 1): `vehicle/<device_id>/live/<vss path>` with `{"ts": <unix ms>, "value": ...}`;
  `vehicle/<device_id>/health` (the D-079 window summary dict, published whenever
  `VEHICLE_LIVE_HEALTH_FILE` changes); retained `vehicle/<device_id>/state` with the last value of
  every signal as one JSON object. Signal names are the VSS paths of the defs `dbc2vss` mapping.
- Per-signal rate limit (default 10 Hz; dropped updates still update `state`). A changed boolean (a
  validity flag) is never held back and goes before the numbers of its batch. While the broker is
  unreachable messages wait in a bounded in-memory queue (default 10000, oldest dropped, drops
  counted and logged at exit); the post-ride bulk upload is unchanged.
- Position paths are not published unless `--include-position` is added (D-076, own server only).
- Missing config exits with status 2 and systemd does not restart-loop it.
- `uv sync --locked --extra kuksa --extra live` (done by `install.sh`) provides paho-mqtt.

## Rider assistant LLM (D-121)

The assistant is a small open-weight model that only phrases results vehicle-mcp already computed
(no cost, no cloud: nothing leaves the Pi). It runs as `vehicle-llama`: llama.cpp `llama-server`
(MIT) bound to 127.0.0.1:8081, a dynamic unprivileged user, loopback-only networking, and caps so
lane keeping keeps its timing (invariant 4). Isolation limits (T82), so the LLM can never starve
Kuksa, the CAN bridge or vehicle-server:

- Memory: `MemoryHigh=2G` (throttle and reclaim), `MemoryMax=2560M` (hard kill), no swap. Sizing for
  Qwen2.5-1.5B Q4_K_M on the 8 GB Pi 5: about 1.1 GB weights (mmap, counted as page cache), about
  60 MB KV cache at `--parallel 1` and ctx 2048 (28 layers, 2 KV heads, 128 dim, f16), about 0.2 GB
  compute buffers: roughly 1.4 GB. MemoryHigh adds margin, MemoryMax leaves room for a 3B Q4 candidate.
  The rest of the RAM stays with the platform. These are estimates until measured on the Pi.
- CPU: `CPUAffinity=1-3` and `AllowedCPUs=1-3` keep core 0 free for the platform services,
  `CPUQuota=150%`, `CPUWeight=20`, `Nice=10`, `CPUSchedulingPolicy=batch`.
- IO: idle class and `IOWeight=10`. OOM: `OOMScoreAdjust=800`, so the kernel kills the LLM first.
- Crash loop: `Restart=on-failure`, `RestartSec=10`, `StartLimitBurst=3` per 300 s, then it stays
  down (the assistant falls back to templates).
- Key-off (D-138): when `vehicle-shutdown` accepts a request it first runs
  `systemctl stop --no-block vehicle-llama.service` and only then `systemctl poweroff`, so the
  LLM gets its SIGTERM at once instead of competing with the other units for the shutdown budget.
  `TimeoutStopSec=5` bounds its stop. This needs the same polkit right as the power-off; if the
  stop is refused it is ignored and the power-off stops the unit as before.

The model file is
never committed. If the unit is down, vehicle-server's `/chat` falls back to the keyword matcher
and templates.

1. **Build llama.cpp** (once, on the Pi; needs `sudo apt install -y git cmake build-essential`).
   Builds the pinned release tag (tag and commit are in `deploy/llama/build-llama.sh`; the build
   refuses a tag that moved) with `-DGGML_NATIVE=ON` and installs `/usr/local/bin/llama-server`:

   ```bash
   sh deploy/llama/build-llama.sh          # or: sh deploy/install.sh --with-llama
   ```

2. **Fetch a model** (Q4_K_M GGUF, SHA-256 pinned; the download names a pinned Hugging Face
   commit, and an entry whose hash is `VERIFY` is refused):

   | name | file | size | licence |
   |---|---|---|---|
   | `qwen2.5-1.5b` | `qwen2.5-1.5b-instruct-q4_k_m.gguf` | 1.1 GB | Apache-2.0 |
   | `gemma3-1b` | `gemma-3-1b-it-Q4_K_M.gguf` | 0.8 GB | Gemma Terms of Use |
   | `gemma3-4b` | `gemma-3-4b-it-Q4_K_M.gguf` | 2.5 GB | Gemma Terms of Use |

   ```bash
   sudo sh deploy/llama/fetch-model.sh --list
   sudo sh deploy/llama/fetch-model.sh qwen2.5-1.5b    # -> /var/lib/vehicle/models
   ```

   The Gemma models carry Google's terms (use restrictions apply); read them before shipping a
   product on one. Adding a model: a new row in `fetch-model.sh` with the repo, a commit and the
   file's LFS oid from `https://huggingface.co/api/models/<repo>/tree/<commit>`.

3. **Enable the unit.** `install.sh` installs it but never enables it:

   ```bash
   sudo install -d -m 0755 /etc/vehicle
   printf '%s\n' LLAMA_MODEL=/var/lib/vehicle/models/qwen2.5-1.5b-instruct-q4_k_m.gguf \
       LLAMA_THREADS=2 LLAMA_CTX=2048 | sudo tee /etc/vehicle/llama.env >/dev/null
   sudo systemctl enable --now vehicle-llama
   curl -s http://127.0.0.1:8081/health      # {"status":"ok"} once the model is loaded
   ```

4. **Benchmark** each candidate (switch `LLAMA_MODEL`, `sudo systemctl restart vehicle-llama`,
   wait for `/health`). The benchmark sends 10 fixed Turkish rider questions, each with a
   synthetic tool result in the shape vehicle-server's phrasing step sends (the same system
   prompt: short plain Turkish, at most 3 sentences, only numbers from the result). Stdlib
   only, no real ride data:

   ```bash
   uv run vehicle-linux-node-llm-bench --label qwen2.5-1.5b --out bench/
   # -> bench/qwen2.5-1.5b.md and .json; --url, --max-tokens, --timeout, --warmup
   ```

   Run it while lane keeping / Kuksa are running, not on an idle Pi: the CPU cap is part of what
   is measured.

5. **Turn on `/chat`** in vehicle-server's environment (its `chat` extra installed):

   ```
   VEHICLE_CHAT_ENABLED=1
   VEHICLE_LLM_URL=http://127.0.0.1:8081/v1      # the default
   ```

6. **Reading the result.** Per model, compare, in this order:
   - *Number-grounded answers* must be 10 / 10 or close: an ungrounded answer is thrown away by
     the number guard and replaced by a template, so a model that often invents numbers adds
     latency and nothing else. Read the answers too: grammar and tone in Turkish, at most 3
     sentences, `advise_stop` handled (prompts 3 and 4).
   - *Total latency, median / p95*: a spoken answer should start within a few seconds, and p95
     must stay below the vehicle-server request timeout. TTFT shows prompt-processing cost,
     tokens/s the generation speed (about 5 tokens/s or more reads as fluent).
   - Memory (`systemctl status vehicle-llama` shows it against the 2.5 GB cap) and whether lane
     keeping missed frames during the run.

   Pick the smallest model that passes the first two. Record the choice in `DECISIONS.md` through
   Claude (a model is a config value: the choice is only `LLAMA_MODEL`).

## New Pi from scratch (D-121/D-122)

A fresh Raspberry Pi 5 is reproducible from this repo alone (stdlib-only Python, POSIX sh).

1. **Write the OS.** Raspberry Pi OS Lite 64-bit (trixie) to a USB SSD or SD card, with Raspberry
   Pi Imager, or by hand: download the `.img.xz` and its `.sha256` from raspberrypi.com, check
   `shasum -a 256 -c`, then `xzcat <image>.img.xz | sudo dd of=/dev/rdiskN bs=4m` (macOS; on Linux
   `/dev/sdX`, `bs=4M`, `status=progress`). Triple-check the device name first.
2. **First-boot config** (leave the disk mounted; `bootfs` appears under `/Volumes` on macOS or
   `/media/$USER` on Linux). Needs an SSH key: `ssh-keygen -t ed25519 -f ~/.ssh/vehiclepi_ed25519 -C vehiclepi`.

   ```bash
   python3 deploy/pi/setup-bootfs.py                          # macOS
   python3 deploy/pi/setup-bootfs.py --boot /media/$USER/bootfs --country DE --hostname vehiclepi2
   ```

   It asks (hidden, never on argv or printed) for the hotspot SSID and password and the `vehicle`
   user's password, and writes cloud-init `user-data`, `network-config` (NetworkManager), `ssh`.
   Options: `--hostname` (vehiclepi), `--user` (vehicle), `--pubkey`, `--country` (TR),
   `--usb-max-current` (adds `usb_max_current_enable=1`; only for a USB SSD on a supply that
   cannot give 5 A; prefer the official 27 W supply).
3. **Boot** the Pi with the phone hotspot on, wait a few minutes for cloud-init, then
   `ssh vehicle@vehiclepi.local`.
4. **Provision** (on the Pi; get the script with `curl -fsSLO https://raw.githubusercontent.com/vehicle-platform/vehicle-linux-node/main/deploy/pi/provision.sh`):

   ```bash
   sh provision.sh --dry-run                                   # the plan only
   sh provision.sh --with-llama --model qwen2.5-1.5b
   ```

   Idempotent: apt packages, uv, the three repos under `~/vehicle-platform` (vehicle-server over a
   read-only deploy key; the script prints the exact key steps when `~/.ssh/github_vehicle_server`
   is missing), `uv sync`, llama.cpp, the model and `/etc/vehicle/llama.env`, the data dir
   `/var/lib/vehicle/data`, `/etc/vehicle/server.env` (0600, fresh random `VEHICLE_API_TOKEN`,
   never printed), the units, `systemctl enable --now vehicle-server` (and `vehicle-llama`). It
   finishes by printing the next steps: copy the Flutter web build to `~/web-app`, run
   `vehicle-server vehicle add --name ... --device ...`, register in the app.
5. **Notes.**
   - Power: use the 27 W supply. A laptop USB-C adapter caused undervoltage;
     `vcgencmd get_throttled` showed `0x50000` (throttling occurred). Expect `0x0` under load.
   - Hotspot data: the first provision downloads about 2 GB (apt, repos, the model, uv wheels).
     Do it on Wi-Fi without a data cap when you can.
   - Shared hotspot: `vehicle-server` listens on 0.0.0.0:8000 so the phone can reach it, which
     also shows the login page to everyone on the same hotspot. Auth is the operator token and
     user accounts; keep the token secret and the hotspot password strong.

## Verifying the sandbox (EDGE-1)

The hardening options in the units are scored, not just present. CI job `systemd-exposure`
runs `scripts/check_systemd_exposure.py`, which feeds every unit (as `install.sh` rewrites it)
to `systemd-analyze security --offline=true` and fails when a score exceeds the ceiling in
`deploy/exposure-thresholds.json` (measured 1.6 OK for blackbox, live and both CAN units, ceiling 1.8; `vehicle-llama` measured 1.0 OK, ceiling 1.2; `vehicle-kuksa` 8.6 EXPOSED, ceiling 8.8, the
documented docker-compose exception). Ratchet a ceiling down when a unit improves; never raise
one without a reason in the PR. Not enabled in the units on purpose: `MemoryDenyWriteExecute`
(grpc/numpy/OpenCV wheels may map W+X pages; try it on the Pi first). `vehicle-llama` does set
`MemoryDenyWriteExecute=yes` (llama.cpp has no JIT); if it fails to start on the Pi, drop only that line and record why.

On the Pi (once, after `install.sh`; needs systemd 252+ for `--offline`):

```bash
python3 scripts/check_systemd_exposure.py --verbose   # same gate as CI, per-check detail
systemd-analyze security vehicle-blackbox.service vehicle-live.service vehicle-llama.service \
    vehicle-can-platform@can0.service vehicle-kuksa.service   # live, installed units
sudo systemctl restart vehicle-can-platform@can0 vehicle-kuksa vehicle-blackbox
systemctl status vehicle-blackbox --no-pager && journalctl -u vehicle-blackbox -n 30 --no-pager
# a sandbox that starts but kills the process shows up as status=31/SYS (seccomp) or EPERM/EROFS in the journal
```

If a unit fails to start under the filter, loosen only the failing option and record why.

## Kuksa images and auth (EDGE-2)

`docker-compose.yml` pins both images by digest (`image:tag@sha256:...`, the multi-arch index
digest, so CI amd64 and the Pi arm64 get the same release) and starts them with
`no-new-privileges`, `cap_drop: ALL` and a read-only root. Dependabot (docker-compose) bumps the
digests. `--insecure` stays on the databroker **provisionally**: it binds 127.0.0.1, has one
writer (can-provider) and only our own readers. Move to databroker JWT (`--jwt-public-key`,
tokens via systemd `LoadCredential=`) when a second consumer or a non-loopback bind appears.

On the Pi, once: `sudo systemctl restart vehicle-kuksa`, then `docker compose ps` and
`docker compose logs can-provider | tail` must show both services up and frames flowing from
`can0`. If the provider cannot open the CAN socket under `cap_drop: ALL`, add back only the
capability the log names (`cap_add`) and record why.
