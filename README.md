# meshcore-uconsole

A GTK-based native desktop application for interacting with
[MeshCore](https://meshcore.co.uk/) radios on Raspberry Pi. Supports all
hardware that [openhop-core](https://github.com/openhop-dev/openhop_core) supports,
including the [HackerGadgets AIO](https://hackergadgets.com/products/uconsole-aio-v2)
(uConsole), Waveshare LoRa HATs, and meshadv-mini boards. Built-in hardware
presets let you switch between boards without manually configuring every pin.

Inspired by [YAMPA](https://github.com/guax/YAMPA), and built on top of the
great [openhop-core](https://github.com/openhop-dev/openhop_core) library.

You can run a Mock version of the application on anything that supports Nix, and
then you can run the real application on the uConsole either by cloning the repo
and following the below instructions, or installing from the APT repository.

## Install on Raspberry Pi

### APT Repository (recommended)

Packages are built for **Bookworm** (Debian 12 / Raspberry Pi OS) and **Trixie** (Debian 13). Check your version with `lsb_release -cs`.

```bash
# Add signing key
curl -fsSL https://cwill747.github.io/meshcore-uconsole/KEY.gpg \
  | sudo gpg --dearmor -o /usr/share/keyrings/meshcore.gpg

# Add repository — replace DISTRO with bookworm or trixie
echo "deb [signed-by=/usr/share/keyrings/meshcore.gpg arch=arm64] \
  https://cwill747.github.io/meshcore-uconsole DISTRO main" \
  | sudo tee /etc/apt/sources.list.d/meshcore.list

# Install
sudo apt update && sudo apt install meshcore-uconsole
```

Future updates are available via `sudo apt update && sudo apt upgrade`.

### Manual install

Download the `.deb` for your distro from [Releases](https://github.com/cwill747/meshcore-uconsole/releases) and install:

```bash
# Bookworm (Debian 12)
sudo apt install ./meshcore-uconsole_*~bookworm_arm64.deb
# Trixie (Debian 13)
sudo apt install ./meshcore-uconsole_*~trixie_arm64.deb
```

## Screenshots

| Analyzer | Peers |
|----------|-------|
| ![Analyzer](docs/analyzer.png) | ![Peers](docs/peers.png) |

| Channels | Map |
|----------|-----|
| ![Channels](docs/channels.png) | ![Map](docs/map.png) |

## Prerequisites

| Platform | Requirements |
|----------|-------------|
| **macOS** | [Nix package manager](https://nixos.org/download.html) |
| **Raspberry Pi** | Python 3.11+, [`uv`](https://docs.astral.sh/uv/getting-started/installation/) |

**Why `--system-site-packages`?** PyGObject cannot be installed via pip on most platforms. It must come from system packages (Raspberry Pi) or Nix (macOS). The `--system-site-packages` flag allows the virtual environment to access these system-installed packages.

## macOS Development (with Nix)

1. Create and sync the local Python environment:
```bash
nix develop --command sh -lc 'uv venv --python "$(which python)" --system-site-packages'
nix develop --command uv sync
```

2. Run the app in mock mode:
```bash
./scripts/run-dev.sh
```

3. Run smoke checks:
```bash
uv run pytest
```

**Note:** `run-dev.sh` always enables mock mode (`MESHCORE_MOCK=1`) since macOS has no radio hardware.

## Raspberry Pi Setup (no Nix)

1. On the Pi, run base bootstrap and reboot:
```bash
./scripts/bootstrap-pi.sh
sudo reboot
```

2. Create/sync the local Python environment:
```bash
uv venv --python python3 --system-site-packages
uv sync
```

3. Validate host + hardware:
```bash
uv run meshcore-console doctor
```

4. Start listening for mesh events:
```bash
uv run meshcore-console listen
```

5. Send a message:
```bash
uv run meshcore-console send --peer "<contact-name>" --message "hello"
```

6. Launch GTK UI on Pi:
```bash
./scripts/run-gtk-pi.sh
```

Use mock mode on Pi if desired:
```bash
MESHCORE_MOCK=1 ./scripts/run-gtk-pi.sh
```

### Advanced radio tuning

Open **Settings → Radio Settings → Advanced radio tuning**. Save and restart
the app to apply changes. The CLI reads these settings on its next run.

- **Boost RX gain** starts on, matching the SX1262 driver. Turn it off for
  power-saving gain. Channel activity detection (CAD) uses two symbols and
  automatic thresholds by default. Custom peak and minimum values override
  the spreading-factor defaults.
- **Multiple ACKs** adds a redundant acknowledgment for routed direct texts.
  **RX delay base** adjusts the quality-dependent delay for received floods.
  Zero keeps processing immediate.
- **Client repeat** forwards other nodes' packets. It starts off and only
  works on the companion defaults of 433, 869.495 and 918 MHz. A frequency
  override outside these choices disables forwarding. While repeating, an
  airtime factor of 1 gives a 50% transmit budget, 9 gives 10% and 99 gives
  1%. Check local operating limits before enabling forwarding.

The SX1262 wrapper always checks channel activity before transmission.
The openhop-core 1.1.4 SX1262 wrapper has no independent interference threshold, periodic AGC
reset or adjustable flood/direct retransmit delay factors.

### CLI Commands

| Command | Description |
|---------|-------------|
| `meshcore-console doctor` | Validate SPI/GPIO configuration and radio hardware connectivity |
| `meshcore-console listen` | Listen for mesh packets and print decoded events to stdout |
| `meshcore-console send` | Send a direct message to a named peer |
| `meshcore-console repeater <name> [command]` | Log in to a repeater and use its command line |

`meshcore-console repeater "Hill Top"` opens a session that ends with `exit`. Add a command, such
as `get advert.interval`, to print one reply and exit. Close the app first: only one
program can use the radio, and an app left open would not show messages that arrive meanwhile.
Commands need admin rights. The password saved in the app is used, or you are asked for it. Change
passwords in a session, not in the command: your shell keeps a history. The exit status is 1 when
the repeater refuses a command or doesn't answer. `reboot` never answers, and `region load` works
only on the repeater's serial console.

### Send and schedule adverts

With the radio connected, open **Send Advert** in the header. Choose **Flood**
or **Direct (zero hop)**. For floods, use the saved radio defaults or choose
1, 2 or 3 bytes per hop and a named region or **Unscoped**. These overrides
apply only to this advert or schedule. **Include position** starts off and
requires position sharing in Settings.

**Send once** transmits immediately. **Start schedule** sends immediately and
then at each interval before the duration expires. For example, 60 minutes
for 480 minutes sends eight adverts. The schedule uses the choices at start
and rechecks position sharing on every send. **Stop schedule**, disconnecting
or quitting cancels future sends. Missed slots are skipped. The panel shows
the last successful transmission and airtime when available.

### Inspect a message

Click a message bubble to open **Packet Details** on the right. Click another
bubble to switch packets, or press Escape to close the panel. The drawer shares
the Analyzer’s routing, region matches, signal measurements and hex view.
New messages retain their frame after the packet history rolls over. Sent DMs
show the last confirmed transmission attempt. Older messages with no unique
packet match show only the saved message details.

### Hardware Troubleshooting

If `doctor` fails on SPI/GPIO, confirm these before retrying:
- `/boot/firmware/config.txt` contains `dtoverlay=spi1-1cs` (enables SPI1 for the radio)
- You rebooted after adding the overlay

> **Warning:** Do not run `sudo raspi-config nonint do_spi 0` — this enables
> SPI0 (`dtparam=spi=on`), not SPI1, and on CM5 + Trixie it can disable the
> uConsole internal display. If this has happened, remove `dtparam=spi=on`
> from `/boot/firmware/config.txt` via SSH and reboot.

Hardware overrides can be supplied via env vars when running `meshcore-console`
or the GTK app. An env var wins over the value saved in Settings > Hardware, so
a saved setting that stops the radio from starting stays recoverable from the
command line. Notable radio bring-up flags:
- `MESHCORE_USE_DIO2_RF=1` (default in this repo)
- `MESHCORE_USE_DIO3_TCXO=1` (default in this repo)
- `MESHCORE_GPIO_CHIP=15` — which `/dev/gpiochipN` carries the 40-pin header.
  It is 0 on CM4, but 15 on CM5 and Pi 5 kernels, where the header hangs off
  the RP1. `doctor` lists the chips your host actually has.
- `MESHCORE_EN_PINS=16` — GPIO pins driven HIGH at init to power the radio.
  The HackerGadgets AIOv2 LoRa enable pin is 16 (27 is its GPS rail); the
  **uConsole HG AIOv2** board preset sets this for you.
- `MESHCORE_USE_GPIOD_BACKEND=1` — poll for IRQ edges instead of asking the
  kernel for edge interrupts. Try this if the radio connects but receives
  nothing, which happens on kernels that reject the edge request.

### Telemetry privacy

Under **Settings → Public Info**, choose who can request **Telemetry replies**
(Off, Favorites only, or All contacts). Replies include battery voltage when
available. **Position in replies** separately controls who can also receive
live GPS or the fixed coordinates above. It defaults to Off on new installs.
Upgrades preserve your previous audience. Turning replies off prevents all
telemetry responses. Changes apply on save.

**Position in adverts** controls broadcasts independently. Your own map
can still use GPS with both sharing options off.

### Operating offline

Bootstrap the Pi while connected. Subsequent launches with
`./scripts/run-gtk-pi.sh` use the installed environment.
On the Map, use `=` or `+` to zoom in and `-` to zoom out.

The status beside **My Location** reports a GPS fix, receiver availability,
or a configured fixed location. While the receiver searches for a fix, the
status shows the number of satellites in view when available.

The map starts offline. With no saved areas, choose **Online map** to browse
or **Download area** to save a region. Saved areas work without an API key.
Online browsing uses the [Protomaps hosted API](https://protomaps.com/api)
for tiles missing from saved areas. Enter your key in **Settings → Maps → Protomaps key** and press **Save Settings**.
It is stored in the private local settings database. Alternatively set
`MESHCORE_PROTOMAPS_API_KEY` before launch. For native requests without an Origin
header, configure the key’s allowed origin as `*`.

Choose **Download area**, then select **Center third** for the middle cell of a
3 × 3 grid, select **Whole view** for the visible map, or drag a rectangle.
Enter a name and select a maximum zoom (0–19). Levels 16–19 magnify the
level-15 tiles. Confirm to download the selected region from a Protomaps daily
basemap. The archive includes lower zoom levels. Use **Cancel** to stop a
download or refresh. A cancelled refresh keeps the previous area. Saved areas
use local vector data, styling, and labels after restart.

Open **Saved areas** to see coverage rectangles on the map. Click a rectangle or select an area name to see its highest saved native zoom. Where rectangles overlap, clicking shows the most detailed area. Use **Open on map** to keep that location on the main map. Deleting an area keeps tiles used by other areas. New areas share downloaded tiles in `saved-maps.sqlite3`. Online browsing caches the most recent 1,024 fetched tiles on disk. Saving an area reuses available tiles from browsing and other saved areas, even after a restart, and fetches only missing tiles. Refresh updates shared tiles for all areas that use them. Standalone `.pmtiles` archives also work. Map files live in `${XDG_DATA_HOME:-~/.local/share}/meshcore-console/tiles/`.
In **Saved areas**, select a region and choose **Refresh area** to download a fresh Protomaps extract. Downloads prepare PNGs around the region center. Set **Settings → Maps → Cache (MiB)** to limit disk usage for rendered PNGs. The default is 8,096 MiB. The cache grows as needed and evicts the oldest entries first. Set it to 0 to disable the disk cache. **Settings → Maps → Downloads** controls online browsing, downloads, and refreshes. Map data © OpenStreetMap contributors.
See the [Protomaps basemap documentation](https://docs.protomaps.com/basemaps/downloads).
