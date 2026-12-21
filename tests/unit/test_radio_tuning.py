"""Settings to radio tests, with no physical GPIO or radio traffic."""

from unittest.mock import Mock

import pytest
from openhop_core import __version__, LocalIdentity, MeshNode

from meshcore_console.meshcore.config import runtime_config_from_settings
from meshcore_console.meshcore.db import open_db
from meshcore_console.meshcore.radio_tuning import RadioTuning, validate_repeat_frequency
from meshcore_console.meshcore.settings import MeshcoreSettings
from meshcore_console.meshcore.settings_store import SettingsStore


def test_defaults_leave_driver_unchanged():
    tuning = runtime_config_from_settings(MeshcoreSettings()).tuning
    radio, dispatcher = Mock(), Mock()
    tuning.configure_radio(radio)
    tuning.configure_dispatcher(dispatcher)
    assert radio.mock_calls == dispatcher.mock_calls == []


def test_tuning_round_trip_and_apply(tmp_path, monkeypatch):
    monkeypatch.delenv("MESHCORE_FREQUENCY", raising=False)
    settings = MeshcoreSettings(
        frequency=918_000_000,
        client_repeat=True,
        airtime_factor=9.0,
        multi_acks=True,
        rx_delay_base=2.5,
        rx_boosted_gain=False,
        custom_cad=True,
        cad_peak=27,
        cad_min=11,
        cad_symbols=8,
    )
    conn = open_db(str(tmp_path / "radio.db"))
    store = SettingsStore(conn)
    store.save(settings)
    tuning = runtime_config_from_settings(store.load()).tuning
    conn.close()
    radio = Mock()
    tuning.configure_radio(radio)
    radio.lora.setRxGain.assert_called_once_with(radio.lora.RX_GAIN_POWER_SAVING)
    radio.set_custom_cad_thresholds.assert_called_once_with(27, 11)
    radio.set_custom_cad_symbol_num.assert_called_once_with(8)
    node = MeshNode(radio=radio, local_identity=LocalIdentity())
    dispatcher = node.dispatcher
    tuning.configure_dispatcher(dispatcher)
    assert dispatcher.text_message_handler.multi_acks == 1
    if __version__ != "1.1.3":
        assert dispatcher.multi_acks == 1
    assert dispatcher.rx_delay_base == 2.5
    assert dispatcher._client_repeat_enabled
    assert dispatcher._duty_cycle() == pytest.approx(0.1)


@pytest.mark.parametrize("frequency", [433_000_000, 869_495_000, 918_000_000])
def test_repeat_frequencies(frequency):
    validate_repeat_frequency(frequency)
    with pytest.raises(ValueError, match="Client repeat"):
        validate_repeat_frequency(frequency + 1)


def test_override_rechecks_repeat(monkeypatch, caplog):
    settings = MeshcoreSettings(frequency=918_000_000, client_repeat=True, multi_acks=True)
    monkeypatch.setenv("MESHCORE_FREQUENCY", "910525000")
    tuning = runtime_config_from_settings(settings).tuning
    assert not tuning.client_repeat
    assert tuning.multi_acks
    assert "Forwarding disabled" in caplog.text


@pytest.mark.parametrize(
    "values",
    [
        {"rx_delay_base": float("nan")},
        {"cad_symbols": 3},
        {"cad_peak": 256},
        {"cad_min": -1},
        {"airtime_factor": 0},
    ],
)
def test_bad_rows_fail_closed(values):
    settings = MeshcoreSettings(frequency=918_000_000, client_repeat=True, **values)
    assert runtime_config_from_settings(settings).tuning == RadioTuning()
