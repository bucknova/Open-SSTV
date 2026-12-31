# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the TOML config store round-trip."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from open_sstv.config.schema import AppConfig
from open_sstv.config.store import load_config, save_config, unreadable_config


def test_round_trip_defaults(tmp_path: Path) -> None:
    """Save default config, reload it, assert equality."""
    cfg = AppConfig()
    p = tmp_path / "config.toml"
    save_config(cfg, path=p)
    loaded = load_config(path=p)
    assert loaded == cfg


def test_round_trip_custom_values(tmp_path: Path) -> None:
    cfg = AppConfig(
        audio_input_device="hw:1",
        audio_output_device="hw:0",
        sample_rate=44_100,
        default_tx_mode="robot_36",
        rigctld_host="10.0.0.5",
        rigctld_port=4533,
        ptt_delay_s=0.5,
        callsign="W0AEZ",
        images_save_dir="/tmp/sstv/saved",
        auto_save=True,
    )
    p = tmp_path / "config.toml"
    save_config(cfg, path=p)
    loaded = load_config(path=p)
    assert loaded == cfg


def test_load_missing_file_returns_defaults(tmp_path: Path) -> None:
    loaded = load_config(path=tmp_path / "nonexistent.toml")
    assert loaded == AppConfig()


def test_load_ignores_unknown_keys(tmp_path: Path) -> None:
    """A TOML file with extra keys from a newer version must not crash."""
    p = tmp_path / "config.toml"
    p.write_text('callsign = "AB1CD"\nfuture_key = 42\n')
    loaded = load_config(path=p)
    assert loaded.callsign == "AB1CD"


def test_load_fills_missing_keys_with_defaults(tmp_path: Path) -> None:
    """A TOML file with only one key still populates the rest from defaults."""
    p = tmp_path / "config.toml"
    p.write_text('sample_rate = 44100\n')
    loaded = load_config(path=p)
    assert loaded.sample_rate == 44_100
    assert loaded.callsign == ""


# ---------------------------------------------------------------------------
# v0.3.4 — operator-info fields (operator_name / grid_square / qth)
# ---------------------------------------------------------------------------


def test_operator_info_fields_default_to_empty_string() -> None:
    """Fresh AppConfig must have empty defaults for the new fields so
    pre-v0.3.4 configs roundtrip without acquiring values they didn't
    have before."""
    cfg = AppConfig()
    assert cfg.operator_name == ""
    assert cfg.grid_square == ""
    assert cfg.qth == ""


def test_operator_info_fields_round_trip(tmp_path: Path) -> None:
    """Set the three new fields, save, reload, assert equality."""
    cfg = AppConfig(
        callsign="W0AEZ",
        operator_name="Kevin",
        grid_square="EM29",
        qth="Kansas City, MO",
    )
    p = tmp_path / "config.toml"
    save_config(cfg, path=p)
    loaded = load_config(path=p)
    assert loaded.operator_name == "Kevin"
    assert loaded.grid_square == "EM29"
    assert loaded.qth == "Kansas City, MO"


def test_pre_v0_3_4_config_loads_without_operator_info(tmp_path: Path) -> None:
    """A TOML file written before v0.3.4 (no operator_name / grid_square /
    qth keys) must load with the new fields at their empty defaults
    rather than crashing or reporting them as missing."""
    p = tmp_path / "config.toml"
    p.write_text('callsign = "W0AEZ"\nfirst_launch_seen = true\n')
    loaded = load_config(path=p)
    assert loaded.callsign == "W0AEZ"
    assert loaded.operator_name == ""
    assert loaded.grid_square == ""
    assert loaded.qth == ""


def test_save_creates_parent_dirs(tmp_path: Path) -> None:
    deep = tmp_path / "a" / "b" / "c" / "config.toml"
    save_config(AppConfig(), path=deep)
    assert deep.is_file()
    loaded = load_config(path=deep)
    assert loaded == AppConfig()


# === v0.2.8: auto-save filename template ===


def test_round_trip_autosave_filename_fields(tmp_path: Path) -> None:
    """The three v0.2.8 auto-save fields must survive a TOML round-trip.

    Catches the specific regression mode where a new AppConfig field is
    added but not threaded through ``save_config`` / ``load_config``,
    causing the user's saved template to silently revert to the
    default on every relaunch.
    """
    cfg = AppConfig(
        auto_save=True,
        autosave_tx=True,
        autosave_filename_pattern="%c_%d_%t_%m",
        autosave_file_format="jpg",
    )
    p = tmp_path / "config.toml"
    save_config(cfg, path=p)
    loaded = load_config(path=p)
    assert loaded.autosave_tx is True
    assert loaded.autosave_filename_pattern == "%c_%d_%t_%m"
    assert loaded.autosave_file_format == "jpg"
    assert loaded == cfg


def test_load_autosave_defaults_when_missing(tmp_path: Path) -> None:
    """Older configs (pre-v0.2.8) lack these keys. Loading must apply
    sensible defaults rather than crash."""
    p = tmp_path / "config.toml"
    p.write_text('callsign = "W0AEZ"\n')
    loaded = load_config(path=p)
    assert loaded.autosave_tx is False
    assert loaded.autosave_filename_pattern == "%d_%t_%m"
    assert loaded.autosave_file_format == "png"


def test_autosave_file_format_normalised_on_load(tmp_path: Path) -> None:
    """Hand-edited TOML with 'JPEG' or '.PNG' must still produce a
    valid filename extension — ``AppConfig.__post_init__`` normalises
    it to lowercase and maps ``jpeg`` → ``jpg``."""
    p = tmp_path / "config.toml"
    p.write_text('autosave_file_format = "JPEG"\n')
    loaded = load_config(path=p)
    assert loaded.autosave_file_format == "jpg"

    p.write_text('autosave_file_format = "bmp"\n')
    loaded = load_config(path=p)
    # Unknown format falls back to PNG — never leaves the user with a
    # config that produces unopenable files.
    assert loaded.autosave_file_format == "png"


# === OP2-06: narrow except in load_config ===


def test_load_corrupt_toml_returns_defaults(tmp_path: Path) -> None:
    """Genuine TOML parse error → fall back to defaults (not a crash).

    v0.6.14 audit C-H2: ``first_launch_seen`` stays True — a config file
    existed, so this is not a fresh install, and showing the Welcome
    dialog would save defaults straight over the user's (backed-up)
    settings.
    """
    p = tmp_path / "config.toml"
    p.write_bytes(b"[[[ not valid toml")
    loaded = load_config(path=p)
    assert loaded == AppConfig(first_launch_seen=True)


def test_load_corrupt_toml_backs_up_file(tmp_path: Path) -> None:
    """M2 (v0.3 audit): the corrupt file is preserved as a ``.corrupt``
    sibling (it holds the user's callsign/devices and is usually one
    typo away from recoverable) and the event is queryable so the GUI
    can warn the user."""
    from open_sstv.config.store import last_corrupt_backup

    p = tmp_path / "config.toml"
    p.write_bytes(b"[[[ not valid toml")
    loaded = load_config(path=p)

    backup = p.with_suffix(p.suffix + ".corrupt")
    assert loaded == AppConfig(first_launch_seen=True)
    assert not p.exists()  # corpse moved aside, not left to re-trip
    assert backup.exists()
    assert backup.read_bytes() == b"[[[ not valid toml"
    assert last_corrupt_backup() == backup


def test_clean_load_clears_corrupt_marker(tmp_path: Path) -> None:
    """The corrupt-backup marker is a process-global; a *clean* load must
    reset it so a prior corrupt load can't leak into an unrelated later
    one.  (Regression: the marker leaking across calls made the GUI pop
    a stale "settings were corrupt" dialog — and hung the headless test
    suite on the modal — after any earlier corrupt load in the session.)
    """
    from open_sstv.config.store import last_corrupt_backup

    # First, trip the marker with a corrupt file.
    bad = tmp_path / "bad.toml"
    bad.write_bytes(b"[[[ not valid toml")
    load_config(path=bad)
    assert last_corrupt_backup() is not None

    # Then a clean load (here: a non-existent path → defaults) must
    # clear it.
    good = tmp_path / "good.toml"
    load_config(path=good)
    assert last_corrupt_backup() is None


def test_load_wrong_typed_value_resets_only_that_field(tmp_path: Path) -> None:
    """M1/M2, refined by v0.6.14 audit C-H1: a value that parses as TOML
    but has the wrong type resets *that field* to its default — the rest
    of the user's settings survive, and nothing is banished to
    ``.corrupt``.  Never a startup crash."""
    from open_sstv.config.store import last_corrupt_backup

    p = tmp_path / "config.toml"
    p.write_text(
        'rigctld_port = "not-a-port"\ncallsign = "W0AEZ"\n', encoding="utf-8"
    )
    loaded = load_config(path=p)
    assert loaded.rigctld_port == AppConfig().rigctld_port
    assert loaded.callsign == "W0AEZ"
    assert p.exists()
    assert not p.with_suffix(p.suffix + ".corrupt").exists()
    assert last_corrupt_backup() is None


# === v0.6.14 audit C-H1: per-field type coercion ===


def test_wrong_typed_string_field_does_not_crash() -> None:
    """``log_level = 5`` used to raise AttributeError from ``.strip()``
    and crash every launch."""
    cfg = AppConfig(log_level=5)  # type: ignore[arg-type]
    assert cfg.log_level == "INFO"
    for name in ("rx_capture_prompt", "udp_log_format", "rig_ptt_line",
                 "tx_banner_size", "autosave_file_format", "rx_audio_format"):
        AppConfig(**{name: 7})  # must not raise


def test_numeric_callsign_is_coerced_to_string() -> None:
    """``callsign = 123`` crashed later in ``.upper()``."""
    cfg = AppConfig(callsign=123, grid_square=42)  # type: ignore[arg-type]
    assert cfg.callsign == "123"
    assert cfg.grid_square == "42"
    assert cfg.callsign.upper() == "123"


def test_wrong_typed_fields_reset_individually() -> None:
    cfg = AppConfig(
        auto_save="yes",            # bool field, string → default
        ptt_delay_s="fast",         # float field, junk → default
        rigctld_port=4533.0,        # integral float → int
        cw_id_wpm="25",             # numeric string → int
        audio_input_gain="1.5",     # numeric string → float
        audio_input_device=["x"],   # str | None field, list → default
        sample_rate=None,           # int field, None → default
        callsign="W0AEZ",
    )  # type: ignore[arg-type]
    assert cfg.auto_save is False
    assert cfg.ptt_delay_s == AppConfig().ptt_delay_s
    assert cfg.rigctld_port == 4533 and isinstance(cfg.rigctld_port, int)
    assert cfg.cw_id_wpm == 25
    assert cfg.audio_input_gain == 1.5
    assert cfg.audio_input_device is None
    assert cfg.sample_rate == 48_000
    assert cfg.callsign == "W0AEZ"


def test_non_finite_and_bool_numbers_reset() -> None:
    cfg = AppConfig(
        test_tone_freq_lo=float("nan"),
        rigctld_port=True,  # bool is not a port number
        rx_watchdog_timeout_s=float("inf"),
    )  # type: ignore[arg-type]
    assert cfg.test_tone_freq_lo == 700.0
    assert cfg.rigctld_port == 4532
    assert cfg.rx_watchdog_timeout_s == AppConfig().rx_watchdog_timeout_s


def test_load_bad_fields_keeps_the_rest(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text(
        'log_level = 5\ncallsign = 123\nrigctld_port = 4533\n'
        'audio_output_device = "USB Audio CODEC"\n',
        encoding="utf-8",
    )
    loaded = load_config(path=p)
    assert loaded.log_level == "INFO"
    assert loaded.callsign == "123"
    assert loaded.rigctld_port == 4533
    assert loaded.audio_output_device == "USB Audio CODEC"
    assert not p.with_suffix(p.suffix + ".corrupt").exists()


def test_load_attribute_error_is_backstopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any AttributeError escaping AppConfig construction is treated like
    corruption (backup + defaults), never a startup crash."""
    p = tmp_path / "config.toml"
    p.write_text('callsign = "W0AEZ"\n', encoding="utf-8")

    real_post_init = AppConfig.__post_init__
    calls = {"n": 0}

    def _boom_once(self: AppConfig) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise AttributeError("simulated")
        real_post_init(self)

    monkeypatch.setattr(AppConfig, "__post_init__", _boom_once)
    loaded = load_config(path=p)
    assert isinstance(loaded, AppConfig)
    assert p.with_suffix(p.suffix + ".corrupt").exists()


def test_ptt_delay_fallback_matches_default() -> None:
    """A non-finite ptt_delay_s falls back to the field default, not a
    different hard-coded number (v0.6.14 audit nit)."""
    assert AppConfig(ptt_delay_s=float("nan")).ptt_delay_s == AppConfig().ptt_delay_s


def test_schema_validates_hand_edited_fields() -> None:
    """M1 (v0.3 audit): out-of-range / unknown hand-edited values are
    clamped or reset in ``__post_init__`` instead of failing later at
    connect/render time with no pointer back to the config."""
    cfg = AppConfig(
        rigctld_port=0,
        tci_port=99_999,
        rig_baud_rate=12_345,
        audio_input_gain=1000.0,
        rig_connection_mode="tcp",
        default_tx_mode="not_a_mode",
        rig_serial_protocol="Morse by hand",
        rig_ptt_line="XYZ",
        tx_banner_size="enormous",
        udp_log_port=0,
        udp_log_format="syslog",
    )
    assert cfg.rigctld_port == 1
    assert cfg.tci_port == 65535
    assert cfg.rig_baud_rate == 9600
    assert cfg.audio_input_gain == 2.0
    assert cfg.rig_connection_mode == "manual"
    assert cfg.default_tx_mode == "martin_m1"
    assert cfg.rig_serial_protocol == "PTT Only (DTR/RTS)"
    assert cfg.rig_ptt_line == "DTR"
    assert cfg.tx_banner_size == "small"
    assert cfg.udp_log_port == 1
    assert cfg.udp_log_format == "wsjtx"


def test_schema_accepts_valid_values_unchanged() -> None:
    """Validation must not touch in-range values."""
    cfg = AppConfig(
        rigctld_port=4533,
        rig_baud_rate=38_400,
        audio_input_gain=1.5,
        rig_connection_mode="serial",
        default_tx_mode="scottie_s1",
        rig_ptt_line="rts",  # case-normalised, not rejected
        tx_banner_size="large",
        udp_log_port=2237,
        udp_log_format="adif",
    )
    assert cfg.rigctld_port == 4533
    assert cfg.rig_baud_rate == 38_400
    assert cfg.audio_input_gain == 1.5
    assert cfg.rig_connection_mode == "serial"
    assert cfg.default_tx_mode == "scottie_s1"
    assert cfg.rig_ptt_line == "RTS"
    assert cfg.tx_banner_size == "large"
    assert cfg.udp_log_port == 2237
    assert cfg.udp_log_format == "adif"


@pytest.mark.skipif(sys.platform == "win32", reason="chmod read-only unreliable on Windows")
def test_load_permission_error_propagates(tmp_path: Path) -> None:
    """PermissionError must NOT be swallowed — it surfaces so the operator
    knows their config directory has a permission problem (OP2-06)."""
    p = tmp_path / "config.toml"
    save_config(AppConfig(), path=p)
    p.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            load_config(path=p)
    finally:
        p.chmod(0o644)


# === OP2-07: atomic config write ===


def test_save_config_is_atomic(tmp_path: Path) -> None:
    """save_config must leave no .tmp artefact on success (OP2-07)."""
    p = tmp_path / "config.toml"
    save_config(AppConfig(), path=p)
    tmp = p.with_suffix(p.suffix + ".tmp")
    assert not tmp.exists(), ".tmp file must be removed after successful save"


def test_save_config_no_tmp_on_ioerror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If os.replace fails, no temp file may be left behind (OP2-07).

    The write goes through fsutil.atomic_write_bytes (2026-10 audit), whose
    temp file has a unique name, so check that the directory holds nothing
    but what was there before.
    """
    import open_sstv.fsutil as fsutil_module

    def _fail_replace(src: str, dst: str) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(fsutil_module.os, "replace", _fail_replace)
    p = tmp_path / "config.toml"
    with pytest.raises(OSError, match="simulated disk full"):
        save_config(AppConfig(), path=p)

    assert list(tmp_path.iterdir()) == [], "temp file left after a failed os.replace"


# === M6: concurrent save_config is serialized via threading.Lock ===


def test_save_config_concurrent_calls_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads calling save_config in parallel must not interleave
    inside the critical section.

    Without the lock, two threads could both write to ``config.toml.tmp``
    and ``os.replace`` it, leaving one writer's bytes inside the other's
    half-finished file or producing a stray ``.tmp`` sibling.  With the
    lock, the two calls serialize: at most one thread is inside the
    write block at any instant, and the on-disk file matches one of the
    two configs exactly (not a hybrid).
    """
    import threading
    import time

    import open_sstv.config.store as store_module

    p = tmp_path / "config.toml"
    cfg_a = AppConfig(callsign="W0AAA")
    cfg_b = AppConfig(callsign="K1BBB")

    # Track inside-critical-section concurrency by wrapping the file write
    # (now fsutil.atomic_write_bytes, 2026-10 audit) with a "I'm in" /
    # "I'm out" pair guarded by a tiny sleep so the window is wide enough
    # that two unsynchronised threads would observably overlap.
    inside_count = 0
    max_concurrent = 0
    overlap_lock = threading.Lock()

    real_write = store_module.atomic_write_bytes

    def _instrumented_write(path, data):
        nonlocal inside_count, max_concurrent
        with overlap_lock:
            inside_count += 1
            max_concurrent = max(max_concurrent, inside_count)
        try:
            time.sleep(0.05)  # widen the race window
            real_write(path, data)
        finally:
            with overlap_lock:
                inside_count -= 1

    monkeypatch.setattr(store_module, "atomic_write_bytes", _instrumented_write)

    threads = [
        threading.Thread(target=save_config, args=(cfg_a,), kwargs={"path": p}),
        threading.Thread(target=save_config, args=(cfg_b,), kwargs={"path": p}),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert max_concurrent == 1, (
        f"save_config critical sections overlapped (peak concurrency = "
        f"{max_concurrent}); the threading.Lock is not protecting the writer."
    )

    # Whichever thread won the race, the resulting file must be a clean
    # one of the two configs — never a torn hybrid.
    loaded = load_config(path=p)
    assert loaded.callsign in {"W0AAA", "K1BBB"}

    # And no orphan temp file left behind.
    assert [x.name for x in tmp_path.iterdir()] == ["config.toml"]


def test_round_trip_gallery_extra_dirs(tmp_path: Path) -> None:
    """v0.5: the list[str] gallery_extra_dirs field survives TOML round-trip."""
    cfg = AppConfig(gallery_extra_dirs=["/mnt/sstv/archive", "/home/w0aez/rx"])
    p = tmp_path / "config.toml"
    save_config(cfg, path=p)
    loaded = load_config(path=p)
    assert loaded.gallery_extra_dirs == ["/mnt/sstv/archive", "/home/w0aez/rx"]
    assert loaded == cfg


def test_gallery_extra_dirs_bad_value_coerced(tmp_path: Path) -> None:
    # A hand-edited scalar must not crash load — __post_init__ resets it.
    cfg = AppConfig(gallery_extra_dirs="oops")  # type: ignore[arg-type]
    assert cfg.gallery_extra_dirs == []


def test_stale_fsutil_temp_is_swept_on_load(tmp_path: Path) -> None:
    """v0.6.14 audit: the sweep looked for ``config.toml.tmp`` while
    fsutil writes ``.config.toml.<random>.tmp`` — it never fired."""
    import os

    p = tmp_path / "config.toml"
    save_config(AppConfig(callsign="W0AEZ"), path=p)
    stale = tmp_path / ".config.toml.x1y2z3.tmp"
    stale.write_text("half")
    os.utime(stale, (1_000_000_000, 1_000_000_000))
    assert load_config(path=p).callsign == "W0AEZ"
    assert not stale.exists()


# === A config that can't be read must survive the next save ===


def _load_unreadable(p: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = Path.open

    def deny(self: Path, *args, **kwargs):
        if self == p:
            raise PermissionError("denied")
        return real_open(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny)
        with pytest.raises(PermissionError):
            load_config(path=p)


def test_save_keeps_a_config_that_could_not_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "config.toml"
    save_config(AppConfig(callsign="W0AEZ"), path=p)
    _load_unreadable(p, monkeypatch)
    assert unreadable_config() == p

    save_config(AppConfig(), path=p)
    kept = tmp_path / "config.toml.unreadable"
    assert load_config(path=kept).callsign == "W0AEZ"
    assert load_config(path=p).callsign == ""

    # A second bad start must not replace the first backup.
    _load_unreadable(p, monkeypatch)
    save_config(AppConfig(), path=p)
    assert load_config(path=kept).callsign == "W0AEZ"
    assert (tmp_path / "config.toml.unreadable-2").exists()


def test_clean_load_clears_the_unreadable_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "config.toml"
    save_config(AppConfig(callsign="W0AEZ"), path=p)
    _load_unreadable(p, monkeypatch)
    load_config(path=p)
    assert unreadable_config() is None
    save_config(AppConfig(callsign="K1ABC"), path=p)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["config.toml"]
