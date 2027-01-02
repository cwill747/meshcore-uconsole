"""Log exports also cover repeater replies recorded before a privacy fix."""

from meshcore_console.meshcore import logging_setup as logs


def test_repeater_replies_are_withheld_in_file_and_stdout_exports(tmp_path, monkeypatch, capsys):
    current = tmp_path / "app.log"
    rotated = tmp_path / "app.log.1"
    monkeypatch.setattr(logs, "LOG_FILE", current)

    prefix = "2026-12-20 12:00:00,123 INFO     [Dispatcher] "
    reply = prefix + "Command response captured from Hill: "
    diagnostic = prefix + "TX 108 bytes\n"
    rotated.write_text(reply + "k3|password now: synthetic-old\n" + diagnostic)
    current.write_text(reply + "> synthetic-current\n" + reply + "(text withheld)")

    hidden = reply + "(text withheld)\n"
    expected = hidden + diagnostic + hidden + hidden.rstrip("\n")
    assert logs.export_logs_to_path(tmp_path / "export.txt").read_text() == expected
    logs.export_logs_to_stdout()
    assert capsys.readouterr().out == expected
