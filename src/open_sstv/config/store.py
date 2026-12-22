# SPDX-License-Identifier: GPL-3.0-or-later
"""Load and save the user config from a TOML file in the platformdirs path.

Reads with stdlib ``tomllib``, writes with ``tomli_w``. Missing keys fall
back to ``AppConfig`` dataclass defaults; unknown keys are silently ignored
(forwards-compatible with future config additions).

The config file lives at ``platformdirs.user_config_dir("open_sstv") / "config.toml"``.
"""
from __future__ import annotations

import enum
import logging
import threading
import tomllib
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

import platformdirs
import tomli_w

from open_sstv.config.schema import AppConfig
from open_sstv.fsutil import atomic_write_bytes, sweep_stale_temps, temp_glob

_APP_NAME = "open_sstv"
_CONFIG_FILENAME = "config.toml"

#: Serializes concurrent ``save_config()`` calls.  ``save_config`` is
#: invoked from the GUI thread (Settings dialog Save), but background
#: paths — Phase 3 auto-save toggles, future first-launch dialog flows,
#: and tests that exercise the writer from a worker — can race.  The
#: tmp-file + ``os.replace`` is atomic per call, but two interleaved
#: writes could still produce a final file from one call and a
#: half-written ``.tmp`` from the other (visible to the next ``load_config``
#: as a stray sibling).  A module-level lock keeps the section single-
#: writer without forcing every caller to know about the threading model.
_save_lock = threading.Lock()

#: Set by ``load_config`` when it banishes a corrupt config file to a
#: ``.corrupt`` backup; read by the GUI via ``last_corrupt_backup()``
#: to show a startup warning (M2, v0.3 audit).
_last_corrupt_backup: Path | None = None


#: Config file the last ``load_config`` found but could not read.  While set,
#: ``save_config`` moves that file aside instead of overwriting it.
_unreadable_config: Path | None = None


def config_path() -> Path:
    """Absolute path to the TOML config file (may not exist yet)."""
    return Path(platformdirs.user_config_dir(_APP_NAME)) / _CONFIG_FILENAME


def _serialize_for_toml(value: Any) -> Any:
    """Recursively coerce *value* into a TOML-writable shape (M-7).

    ``tomli_w.dump`` accepts only TOML's native scalar set (str, int,
    float, bool, datetime, list, dict) — anything else raises
    ``TypeError`` at write time.  ``AppConfig`` today is all primitive
    scalars and strings, but a future field with type ``pathlib.Path``
    (very common refactor — e.g. ``images_save_dir`` as ``Path`` instead
    of ``str``) or ``enum.Enum`` (e.g. ``default_tx_mode`` as ``Mode``
    instead of ``str``) would crash save_config the first time a user
    saved their Settings.

    This helper makes the conversion explicit and centralised:

      * ``pathlib.Path`` / ``PurePath`` → ``str(value)``
      * ``enum.Enum`` → ``value.value`` (the underlying primitive)
      * ``list`` / ``tuple`` → list with each element recursively
        serialised (preserves element-position ordering)
      * ``dict`` → dict with each value recursively serialised
        (keys are passed through; TOML requires string keys, so a
        non-string key would still raise at write time, but that's
        a schema bug)
      * everything else passed through unchanged

    Idempotent — calling it on a value that's already TOML-native
    returns the same object.  Audit reference: M-7 (audit 4.7/v0.2.9).
    """
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, list):
        return [_serialize_for_toml(v) for v in value]
    if isinstance(value, tuple):
        return [_serialize_for_toml(v) for v in value]
    if isinstance(value, dict):
        return {k: _serialize_for_toml(v) for k, v in value.items()}
    return value


def _cleanup_stale_tmp(path: Path) -> None:
    """Delete orphaned save temps beside *path*.

    v0.6.14 audit: ``save_config`` writes through
    ``fsutil.atomic_write_bytes``, whose temps are
    ``.config.toml.<random>.tmp`` — this sweep still only looked for the
    pre-fsutil ``config.toml.tmp`` and so never found anything.  It now
    sweeps both shapes (the legacy name may linger from an old build).

    Called by ``load_config`` to opportunistically clean up the tmp file
    left behind when a previous ``save_config`` was killed between
    ``tomli_w.dump`` and ``os.replace`` (SIGKILL, power loss, OOM).
    The tmp may be a complete config that just didn't get renamed, OR
    a partial write — we don't try to recover it either way because:

      * if it's complete, the next save will overwrite it anyway,
      * if it's partial, it's worse than the default config we'd fall
        back to.

    Any error from ``unlink`` is logged at debug and swallowed — a
    stale tmp blocking nothing is acceptable; the load must proceed.
    """
    if path.parent.is_dir():
        sweep_stale_temps(path.parent, temp_glob(path.name))
    tmp = path.with_suffix(path.suffix + ".tmp")
    if not tmp.exists():
        return
    try:
        tmp.unlink()
        _log.info("Removed stale config tmp file: %s", tmp)
    except OSError as exc:
        _log.debug("Could not remove stale config tmp %s: %s", tmp, exc)


def load_config(path: Path | None = None) -> AppConfig:
    """Load config from *path* (default: ``config_path()``).

    Returns a fresh ``AppConfig()`` with defaults if the file doesn't
    exist or is empty. Unknown keys are ignored; missing keys keep
    their dataclass defaults.

    OP2-06: OSError (permission denied, directory instead of file) propagates
    rather than being silently swallowed — only TOML decode errors fall back
    to defaults, since a corrupt file is genuinely unrecoverable.

    H-5 (audit 4.7/v0.2.9): opportunistically delete any
    ``<config>.toml.tmp`` sibling left behind by a SIGKILL between
    ``tomli_w.dump`` and ``os.replace`` in a prior ``save_config()``
    call.  ``save_config`` only unlinks its own tmp on caught
    ``OSError`` — a hard kill leaves the tmp orphaned forever, and
    over a long-running install they accumulate.  Cleanup here is a
    no-op when nothing is stale and runs once per app start (the
    common load_config caller).  Failure to unlink is logged but does
    not block the load — the load path is what users care about.
    """
    if path is None:
        path = config_path()
    # Each call starts clean: the corrupt-backup marker reflects only
    # *this* load's outcome, never a stale result from a prior call
    # (the GUI reads it once at startup right after constructing).
    global _last_corrupt_backup, _unreadable_config
    _last_corrupt_backup = None
    _unreadable_config = None
    _cleanup_stale_tmp(path)
    if not path.is_file():
        return AppConfig()

    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
        # v0.1.24: renamed experimental_incremental_decode -> incremental_decode.
        # Migrate old config files that still carry the previous key so users
        # who explicitly set it to False keep that preference.
        if "experimental_incremental_decode" in raw and "incremental_decode" not in raw:
            raw["incremental_decode"] = raw["experimental_incremental_decode"]
        # v0.2.7: the first-launch callsign dialog is gated on
        # ``first_launch_seen``.  The mere presence of a config file
        # means the user has opened the app before (≤ v0.2.6 didn't
        # emit this key), so grandfather them in — don't show the
        # welcome prompt to an existing user just because they upgraded.
        if "first_launch_seen" not in raw:
            raw["first_launch_seen"] = True

        # Only pass keys that AppConfig actually defines, so a TOML file
        # from a newer version with extra keys doesn't blow up construction.
        known = {f.name for f in fields(AppConfig)}
        filtered = {k: v for k, v in raw.items() if k in known}
        return AppConfig(**filtered)
    except OSError:
        # The settings are still in there: remember the file, so a save made
        # from the defaults the caller falls back to can't replace it.
        _unreadable_config = path
        raise
    except (
        tomllib.TOMLDecodeError, UnicodeDecodeError, TypeError, ValueError,
        AttributeError,
    ):
        # Wrong-typed *values* no longer land here: v0.6.14 audit C-H1
        # made ``AppConfig.__post_init__`` coerce each field to its
        # annotated type and reset only the bad one.  TypeError /
        # ValueError / AttributeError stay as a backstop so a future
        # validation slip (e.g. a ``.strip()`` on a non-str) degrades to
        # "defaults + backup" instead of crashing every launch.
        #
        # M2 (v0.3 audit): don't just reset to defaults — the corrupt
        # file holds the user's callsign, devices, and rig setup, and
        # most corruption is a single bad edit away from recoverable.
        # Preserve it as a ``.corrupt`` sibling (overwriting any older
        # backup: the newest corpse is the one worth examining) and
        # record the event so the GUI can tell the user instead of the
        # log file telling nobody.  (``global`` already declared at the
        # top of this function.)
        backup = path.with_suffix(path.suffix + ".corrupt")
        try:
            path.replace(backup)
            _last_corrupt_backup = backup
            _log.warning(
                "Config file %s is corrupt — backed up to %s, using defaults",
                path, backup,
            )
        except OSError as exc:
            _last_corrupt_backup = None
            _log.warning(
                "Config file %s is corrupt (backup failed: %s) — using defaults",
                path, exc,
            )
        # v0.6.14 audit C-H2: a config file existed, so this is not a
        # fresh install.  Without this the Welcome dialog appeared and its
        # save wrote defaults over the user's settings path.
        return AppConfig(first_launch_seen=True)


def last_corrupt_backup() -> Path | None:
    """Path the most recent ``load_config`` call banished a corrupt
    config to, or ``None`` if the load was clean.

    The GUI checks this once at startup to show a visible warning —
    losing every setting with only a log-file trace was the M2 finding.
    """
    return _last_corrupt_backup


def unreadable_config() -> Path | None:
    """The config file the last ``load_config`` couldn't open, if any."""
    return _unreadable_config


def _set_aside_unreadable(path: Path) -> None:
    """Rename the unreadable config at *path* so a save can't replace it.

    Never overwrites an earlier ``.unreadable`` file: that one may hold the
    real settings and this one only defaults.  Raises ``OSError`` if the
    rename fails, which aborts the save.
    """
    global _unreadable_config
    if path != _unreadable_config:
        return
    if path.exists():
        backup = path.with_suffix(path.suffix + ".unreadable")
        n = 2
        while backup.exists():
            backup = path.with_suffix(f"{path.suffix}.unreadable-{n}")
            n += 1
        path.rename(backup)
        _log.warning("Kept the config that could not be read as %s", backup)
    _unreadable_config = None


def save_config(cfg: AppConfig, path: Path | None = None) -> None:
    """Write *cfg* to *path* (default: ``config_path()``).

    Creates parent directories if needed.  Writes atomically via a
    sibling ``.tmp`` file + ``os.replace`` so a SIGKILL mid-write never
    leaves a truncated config (OP2-07).

    Raises
    ------
    OSError
        If the config directory cannot be created or the file cannot be
        written (permission denied, disk full, etc.). The caller is
        expected to catch this and surface it to the user rather than
        letting it propagate as an unhandled exception.
    """
    if path is None:
        path = config_path()
    with _save_lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _set_aside_unreadable(path)
            # L5: ``None`` values are stripped from the dict before
            # writing because tomli-w doesn't have a representation for
            # them (TOML has no null).  Currently a no-op because no
            # AppConfig field is intentionally None at save time —
            # ``None`` only means "missing → use the dataclass default
            # on load".  WATCH FOR: if a future schema field uses
            # ``None`` as an "explicit reset" sentinel (vs. "field was
            # never set"), the load path will treat the two
            # indistinguishably and silently re-apply the default.
            # Solution at that point will be: write a sentinel string
            # (e.g. ``"__none__"``) for explicit-None fields and have
            # the load path translate it back.  No action needed today.
            data = {
                k: _serialize_for_toml(v)
                for k, v in asdict(cfg).items()
                if v is not None
            }
            # Durable, not just atomic: see fsutil.atomic_write_bytes.
            atomic_write_bytes(path, tomli_w.dumps(data).encode("utf-8"))
        except OSError as exc:
            _log.error("Could not save config to %s: %s", path, exc)
            raise


__all__ = ["config_path", "load_config", "save_config", "unreadable_config"]
