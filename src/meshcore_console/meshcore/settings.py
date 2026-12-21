from __future__ import annotations

from dataclasses import dataclass, field, replace


DEFAULT_RENDER_CACHE_MIB = 8096


@dataclass(slots=True)
class MeshcoreSettings:
    # Public Info
    node_name: str = "uconsole-node"
    latitude: float = 0.0
    longitude: float = 0.0
    share_position: bool = False  # Share GPS position in adverts
    allow_telemetry: bool = True  # Allow telemetry requests from other nodes
    telemetry_favorites_only: bool = False
    telemetry_location: str = "off"  # off, favorites or all eligible recipients
    autoconnect: bool = False  # Automatically connect to radio on app startup
    # Permit explicit Protomaps area downloads and refreshes.
    online_map_tiles: bool = True
    render_cache_mib: int = DEFAULT_RENDER_CACHE_MIB
    protomaps_api_key: str = field(default="", repr=False)
    gps_device: str = ""  # GPS serial port path; empty = auto-detect (#82)
    suppress_service_dialog: bool = False  # Don't prompt to stop conflicting services
    log_level: str = "INFO"  # stderr log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
    show_radio_error_toasts: bool = False  # Show radio warnings as in-app toast alerts

    # Radio
    radio_preset: str = "meshcore-us"
    frequency: int = 910_525_000
    bandwidth: int = 62_500
    spreading_factor: int = 7
    coding_rate: int = 5
    tx_power: int = 22
    # MeshCore >= 1.16 sends 32 preamble symbols at SF <= 8 and 16 above.
    preamble_length: int = 32

    # SX1262 and dispatcher tuning. Defaults mirror openhop_core 1.1.3.
    rx_boosted_gain: bool = True
    cad_symbols: int = 2
    custom_cad: bool = False
    cad_peak: int = 22
    cad_min: int = 10
    multi_acks: bool = False
    rx_delay_base: float = 0.0
    client_repeat: bool = False
    airtime_factor: float = 1.0

    path_hash_mode: int = 0
    flood_region: str = ""  # Default region scope for flood packets; empty = unscoped (#90)

    # Contacts. Each bit is 1 << advert type, with bit 0 for unknown types.
    auto_add_contacts: bool = True
    auto_add_types: int = 0b11111
    auto_add_max_hops: int = -1  # -1 unlimited, 0 direct only
    replace_oldest_contact: bool = True

    # Hardware (SPI/GPIO)
    hardware_preset: str = "uconsole"
    bus_id: int = 1
    cs_id: int = 0
    cs_pin: int = -1
    reset_pin: int = 25
    busy_pin: int = 24
    irq_pin: int = 26
    txen_pin: int = -1
    rxen_pin: int = -1
    is_waveshare: bool = False
    use_dio2_rf: bool = True
    use_dio3_tcxo: bool = True
    # Which /dev/gpiochipN carries the 40-pin header.  0 on CM4, but 15 on CM5
    # and Pi 5 kernels where the header hangs off the RP1 (#85).
    gpio_chip: int = 0
    # Selects openhop_core's "gpiod" GPIO backend.  Despite the name this does
    # not switch to libgpiod while python-periphery is installed (the library
    # only swaps in its libgpiod wrapper when periphery is *absent*); what it
    # actually changes is edge detection, from kernel edge interrupts to a
    # polling thread.  That is the useful part: some kernels reject the edge
    # request outright, leaving the radio connected but deaf (#85).
    use_gpiod_backend: bool = False
    # Comma-separated GPIO pins driven HIGH at init to power the radio, for
    # boards with a LoRa power-enable line (e.g. HG AIOv2).  Empty = none (#85).
    en_pins: str = ""

    def should_auto_add(self, advert_type: int, hops: int) -> bool:
        kind = advert_type if 1 <= advert_type <= 4 else 0
        return (
            self.auto_add_contacts
            and bool(self.auto_add_types & (1 << kind))
            and (self.auto_add_max_hops < 0 or hops <= self.auto_add_max_hops)
        )

    def clone(self) -> "MeshcoreSettings":
        return replace(self)


RADIO_PRESETS: dict[str, dict[str, int]] = {
    "meshcore-us": {
        "frequency": 910_525_000,
        "bandwidth": 62_500,
        "spreading_factor": 7,
        "coding_rate": 5,
        "preamble_length": 32,
        "tx_power": 22,
    },
    # MeshCore's recommended EU/UK preset, used across e.g. Germany.
    "meshcore-eu-narrow": {
        "frequency": 869_618_000,
        "bandwidth": 62_500,
        "spreading_factor": 8,
        "coding_rate": 8,
        "preamble_length": 32,
        "tx_power": 22,
    },
    # The older EU default ("long range"), still used by some meshes.
    "meshcore-eu": {
        "frequency": 869_525_000,
        "bandwidth": 250_000,
        "spreading_factor": 11,
        "coding_rate": 5,
        "preamble_length": 16,
        "tx_power": 22,
    },
}


def apply_preset(settings: MeshcoreSettings, preset: str) -> MeshcoreSettings:
    values = RADIO_PRESETS.get(preset)
    updated = settings.clone()
    updated.radio_preset = preset
    if values is None:
        return updated
    for key, value in values.items():
        setattr(updated, key, value)
    return updated


HARDWARE_PRESETS: dict[str, dict[str, int | bool | str]] = {
    "uconsole": {
        "bus_id": 1,
        "cs_id": 0,
        "cs_pin": -1,
        "reset_pin": 25,
        "busy_pin": 24,
        "irq_pin": 26,
        "txen_pin": -1,
        "rxen_pin": -1,
        "is_waveshare": False,
        "use_dio2_rf": True,
        "use_dio3_tcxo": True,
        "en_pins": "",
    },
    # Same wiring as the plain uConsole board, plus the LoRa power-enable pin
    # that the HackerGadgets AIOv2 puts on GPIO 16.  GPIO 27 is its GPS rail
    # (HackerGadgets' aiov2_ctl: GPS=27, LORA=16; UConsoleGps enables GPS on 27).
    "hg-aiov2": {
        "bus_id": 1,
        "cs_id": 0,
        "cs_pin": -1,
        "reset_pin": 25,
        "busy_pin": 24,
        "irq_pin": 26,
        "txen_pin": -1,
        "rxen_pin": -1,
        "is_waveshare": False,
        "use_dio2_rf": True,
        "use_dio3_tcxo": True,
        "en_pins": "16",
    },
    "waveshare": {
        "bus_id": 0,
        "cs_id": 0,
        "cs_pin": 21,
        "reset_pin": 18,
        "busy_pin": 20,
        "irq_pin": 16,
        "txen_pin": 6,
        "rxen_pin": -1,
        "is_waveshare": True,
        "use_dio2_rf": False,
        "use_dio3_tcxo": False,
        "en_pins": "",
    },
    "meshadv-mini": {
        "bus_id": 0,
        "cs_id": 0,
        "cs_pin": 8,
        "reset_pin": 24,
        "busy_pin": 20,
        "irq_pin": 16,
        "txen_pin": -1,
        "rxen_pin": 12,
        "is_waveshare": False,
        "use_dio2_rf": False,
        "use_dio3_tcxo": False,
        "en_pins": "",
    },
}


def apply_hardware_preset(settings: MeshcoreSettings, preset: str) -> MeshcoreSettings:
    values = HARDWARE_PRESETS.get(preset)
    updated = settings.clone()
    updated.hardware_preset = preset
    if values is None:
        return updated
    for key, value in values.items():
        setattr(updated, key, value)
    return updated
