"""Local radio controls for the SX1262 and openhop_core's client dispatcher."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from meshcore_console.core.types import DispatcherProtocol, SX1262RadioProtocol

from .settings import MeshcoreSettings

logger = logging.getLogger(__name__)

CAD_SYMBOLS = (1, 2, 4, 8, 16)


def validate_repeat_frequency(frequency_hz: int) -> None:
    """Match companion firmware's default repeat ranges (kHz), without rounding."""
    from openhop_core.companion.constants import DEFAULT_ALLOWED_REPEAT_FREQ_RANGES

    if not any(
        low * 1000 <= frequency_hz <= high * 1000
        for low, high in DEFAULT_ALLOWED_REPEAT_FREQ_RANGES
    ):
        raise ValueError("Client repeat requires 433, 869.495 or 918 MHz")


@dataclass(frozen=True, slots=True)
class RadioTuning:
    boosted_gain: bool = True
    cad_symbols: int = 2
    cad_thresholds: tuple[int, int] | None = None
    multi_acks: bool = False
    rx_delay_base: float = 0.0
    client_repeat: bool = False
    airtime_factor: float = 1.0

    @classmethod
    def from_settings(cls, settings: MeshcoreSettings, frequency_hz: int) -> RadioTuning:
        # A stale DB row must not prevent startup. Never carry an enabled
        # forwarding flag to a disallowed MESHCORE_FREQUENCY override.
        repeat = settings.client_repeat
        if repeat:
            try:
                validate_repeat_frequency(frequency_hz)
            except ValueError as exc:
                logger.warning("Forwarding disabled at %d Hz. %s", frequency_hz, exc)
                repeat = False
        if (
            settings.cad_symbols not in CAD_SYMBOLS
            or not 0 <= settings.cad_peak <= 255
            or not 0 <= settings.cad_min <= 255
            or not 0 <= settings.rx_delay_base <= 20
            or not 1 <= settings.airtime_factor <= 99
        ):
            logger.warning("Invalid radio tuning. Using driver defaults and disabling forwarding.")
            return cls()
        return cls(
            boosted_gain=settings.rx_boosted_gain,
            cad_symbols=settings.cad_symbols,
            cad_thresholds=(settings.cad_peak, settings.cad_min) if settings.custom_cad else None,
            multi_acks=settings.multi_acks,
            rx_delay_base=settings.rx_delay_base,
            client_repeat=repeat,
            airtime_factor=settings.airtime_factor,
        )

    def configure_radio(self, radio: SX1262RadioProtocol) -> None:
        # begin() creates the SX126x and selects boosted gain. setRxGain
        # also updates the value the driver reapplies after standby.
        if not self.boosted_gain:
            radio.lora.setRxGain(radio.lora.RX_GAIN_POWER_SAVING)
        if self.cad_symbols != 2:
            radio.set_custom_cad_symbol_num(self.cad_symbols)
        if self.cad_thresholds is not None:
            radio.set_custom_cad_thresholds(*self.cad_thresholds)

    def configure_dispatcher(self, dispatcher: DispatcherProtocol) -> None:
        if self.multi_acks:
            from openhop_core import __version__

            dispatcher.text_message_handler.set_multi_acks(1)
            # 1.1.4 added a second setting for forwarded ACK regeneration.
            if __version__ != "1.1.3":
                dispatcher.set_multi_acks(1)
        if self.rx_delay_base:
            dispatcher.rx_delay_base = self.rx_delay_base
        if self.client_repeat:
            # Enabling client repeat initializes the bucket from the factor.
            dispatcher.airtime_budget_factor = self.airtime_factor
            dispatcher.set_client_repeat_enabled(True)
