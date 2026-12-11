import json
import logging
import stat

from cc_remote import log


def test_wrapper_loggers_share_one_rotating_file(tmp_path, monkeypatch, capsys):
    destination = tmp_path / "wrapper.stderr.log"
    monkeypatch.setattr(log, "_wrapper_log_handler", None)
    monkeypatch.setattr(log, "_WRAPPER_LOG_BYTES", 300)
    log.enable_wrapper_log_rotation(str(destination))
    writers = [log.setup(f"cc_remote.test.rotation.{name}") for name in ("first", "second")]
    handler = log._wrapper_log_handler
    try:
        assert all(writer.handlers == [handler] for writer in writers)
        for index in range(10):
            writers[index % 2].info("entry-%s %s", index, "x" * 144)
        paths = sorted(tmp_path.glob("wrapper.stderr.log*"))
        assert len(paths) == 1 + log._WRAPPER_LOG_BACKUPS
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)
        records = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
        assert json.loads(destination.read_text())["msg"].startswith("entry-9 ")
        assert all(not record["msg"].startswith("entry-0 ") for record in records)
        assert capsys.readouterr().err == ""
    finally:
        for writer in writers:
            writer.removeHandler(handler)
        handler.close()


def test_wrapper_log_falls_back_without_exposing_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(log, "_wrapper_log_handler", None)
    log.enable_wrapper_log_rotation(str(tmp_path / "wrapper.stderr.log"))
    handler = log._wrapper_log_handler

    def full_disk(record):
        raise OSError("disk full")

    monkeypatch.setattr(handler, "shouldRollover", full_disk)
    try:
        handler.handle(logging.LogRecord("wrapper", logging.ERROR, __file__, 1,
                                         "request failed, token=secret-value", (), None))
        fallback = json.loads(capsys.readouterr().err)
        assert fallback["msg"] == "request failed, token=***"
    finally:
        handler.close()
