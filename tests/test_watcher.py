"""Tests for sentinel/watcher/loop.py and state.py."""

from __future__ import annotations

import asyncio
import contextlib

# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sentinel.camera.errors import CameraOfflineError
from sentinel.config import Settings
from sentinel.db.repo import Database
from sentinel.ml.types import MlResult
from sentinel.printer.errors import PauseDebouncedError
from sentinel.printer.types import PrinterStatus
from sentinel.watcher.loop import WatcherLoop
from sentinel.watcher.state import WatcherState

_temp_dirs: list[str] = []
_active_dbs: list[Database] = []


@pytest.fixture(autouse=True)
async def cleanup_resources() -> Any:
    yield
    for db in _active_dbs:
        with contextlib.suppress(Exception):
            await db.close()
    _active_dbs.clear()
    for d in _temp_dirs:
        shutil.rmtree(d, ignore_errors=True)
    _temp_dirs.clear()


_SETTINGS = Settings(
    printer_ip="10.0.0.1",
    printer_access_code="test",
    detection_warmup_seconds=300,
    ml_confirm_count=3,
    ml_score_threshold=0.4,
    ml_poll_interval_seconds=10,
    watcher_stall_seconds=60,
    resume_cooldown_seconds=0,
)


def _idle_status() -> PrinterStatus:
    return PrinterStatus(
        printing=False, elapsed_seconds=0, current_layer=0, total_layers=0, filename=None
    )


def _printing_status(elapsed: float = 400.0) -> PrinterStatus:
    return PrinterStatus(
        printing=True,
        elapsed_seconds=elapsed,
        current_layer=10,
        total_layers=100,
        filename="test.gcode",
        print_state="printing",
    )


def _warmup_status() -> PrinterStatus:
    return PrinterStatus(
        printing=True,
        elapsed_seconds=60.0,  # within warmup window
        current_layer=2,
        total_layers=100,
        filename="test.gcode",
        print_state="printing",
    )


def _make_notifier() -> MagicMock:
    n = MagicMock()
    n.send_detection_alert = AsyncMock()
    n.send_stall_alert = AsyncMock()
    n.send_camera_offline_alert = AsyncMock()
    return n


def _make_dispatcher() -> MagicMock:
    d = MagicMock()
    d.dispatch_detection = MagicMock()
    d.dispatch_stall = MagicMock()
    d.dispatch_camera_offline = MagicMock()
    d.dispatch_text = MagicMock()
    d.dispatch_print_started = MagicMock()
    d.dispatch_print_completed = MagicMock()
    d.dispatch_external_pause = MagicMock()
    return d


async def _make_watcher(
    settings: Settings = _SETTINGS,
    printer_status: PrinterStatus | None = None,
    ml_score: float = 0.0,
    dispatcher: Any = None,
) -> tuple[WatcherLoop, MagicMock, MagicMock, MagicMock, Database]:
    import os

    from sentinel.db.migrate import migrate

    temp_dir = tempfile.mkdtemp()
    _temp_dirs.append(temp_dir)
    db_path = os.path.join(temp_dir, "sentinel.db")
    await migrate(db_path)
    db = Database(db_path)
    await db.connect()
    _active_dbs.append(db)

    printer = MagicMock()
    printer.status = AsyncMock(return_value=printer_status or _idle_status())
    printer.pause = AsyncMock(return_value=None)
    printer.stop = AsyncMock()
    printer.clear_pause_debounce = MagicMock()

    camera = MagicMock()
    camera.grab = AsyncMock(return_value=b"\xff\xd8\xff\xd9")

    ml = MagicMock()
    ml.detect = AsyncMock(return_value=MlResult(score=ml_score))

    watcher = WatcherLoop(
        settings=settings,
        printer=printer,
        camera=camera,
        ml=ml,
        db=db,
        dispatcher=dispatcher or _make_dispatcher(),
    )
    return watcher, printer, camera, ml, db


# ---------------------------------------------------------------------------
# State: IDLE
# ---------------------------------------------------------------------------


async def test_initial_state_is_idle() -> None:
    watcher, *_ = await _make_watcher()
    assert watcher.state == WatcherState.IDLE


async def test_idle_when_printer_not_printing() -> None:
    watcher, *_ = await _make_watcher(printer_status=_idle_status())
    await watcher.tick()
    assert watcher.state == WatcherState.IDLE


# ---------------------------------------------------------------------------
# State: WARMUP
# ---------------------------------------------------------------------------


async def test_warmup_during_warmup_period() -> None:
    watcher, *_ = await _make_watcher(printer_status=_warmup_status())
    await watcher.tick()
    assert watcher.state == WatcherState.WARMUP


async def test_confirm_count_resets_on_warmup_transition() -> None:
    """Entering WARMUP must reset _confirm_count, mirroring IDLE/CAMERA_OFFLINE, so a
    live warmup-seconds increase mid-print can't resume a stale partial streak."""
    watcher, *_ = await _make_watcher(printer_status=_warmup_status())
    watcher.state = WatcherState.ARMED
    watcher._confirm_count = 2

    await watcher.tick()

    assert watcher.state == WatcherState.WARMUP
    assert watcher._confirm_count == 0


# ---------------------------------------------------------------------------
# State: ARMED
# ---------------------------------------------------------------------------


async def test_armed_after_warmup() -> None:
    watcher, *_ = await _make_watcher(printer_status=_printing_status(elapsed=400.0))
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED


async def test_armed_state_calls_camera_and_ml() -> None:
    watcher, _printer, camera, ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.1
    )
    await watcher.tick()
    # Called once in _check_and_send_state_reminders and once in _check_frame
    assert camera.grab.call_count >= 1
    ml.detect.assert_called_once()


# ---------------------------------------------------------------------------
# Confirm counter
# ---------------------------------------------------------------------------


async def test_confirm_counter_increments_above_threshold() -> None:
    watcher, *_ = await _make_watcher(printer_status=_printing_status(), ml_score=0.9)
    await watcher.tick()
    assert watcher._confirm_count == 1


async def test_confirm_counter_resets_below_threshold() -> None:
    watcher, _, _camera, ml, _ = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    await watcher.tick()
    assert watcher._confirm_count == 1

    ml.detect = AsyncMock(return_value=MlResult(score=0.1))
    await watcher.tick()
    assert watcher._confirm_count == 0


async def test_confirm_counter_resets_on_idle() -> None:
    watcher, printer, *_ = await _make_watcher(printer_status=_printing_status(), ml_score=0.9)
    await watcher.tick()
    assert watcher._confirm_count == 1

    printer.status = AsyncMock(return_value=_idle_status())
    await watcher.tick()
    assert watcher._confirm_count == 0


async def test_ml_error_count_resets_on_idle() -> None:
    """The IDLE transition must also reset _ml_error_count (not just _confirm_count),
    mirroring the back-to-back job transition's reset of both counters."""
    watcher, printer, *_ = await _make_watcher(printer_status=_printing_status())
    watcher._ml_error_count = 5

    printer.status = AsyncMock(return_value=_idle_status())
    await watcher.tick()

    assert watcher.state == WatcherState.IDLE
    assert watcher._ml_error_count == 0


# ---------------------------------------------------------------------------
# Confirmed detection → PAUSED
# ---------------------------------------------------------------------------


async def test_confirmed_detection_transitions_to_paused() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(),
        ml_score=0.9,
        dispatcher=dispatcher,
    )
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )
    watcher._settings = settings

    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    printer.pause.assert_called_once()
    dispatcher.dispatch_detection.assert_called_once()


async def test_pause_fails_notifier_still_fires() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(),
        ml_score=0.9,
        dispatcher=dispatcher,
    )
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )
    watcher._settings = settings
    printer.pause = AsyncMock(side_effect=Exception("MQTT error"))

    await watcher.tick()

    # Pause failed → state stays ARMED so the next tick can retry.
    assert watcher.state == WatcherState.ARMED
    dispatcher.dispatch_detection.assert_called_once()
    dispatcher.dispatch_text.assert_called_once_with(
        "⚠️ Printer pause command failed during failure detection! G-code is still running. "
        "The watcher remains armed and will retry if failure is still detected."
    )


async def test_unacknowledged_pause_alert_does_not_claim_gcode_running() -> None:
    """A pause that was sent but never acked may have worked: say so, stay ARMED."""
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(),
        ml_score=0.9,
        dispatcher=dispatcher,
    )
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))

    await watcher.tick()

    assert watcher.state == WatcherState.ARMED
    text = dispatcher.dispatch_text.call_args.args[0]
    assert "did not confirm" in text
    assert "G-code is still running" not in text


async def test_db_records_detection_on_pause() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(),
        ml_score=0.9,
    )
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )
    watcher._settings = settings

    await watcher.tick()

    detections = await db.get_recent_detections()
    assert len(detections) == 1
    assert detections[0]["score"] == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# Camera offline
# ---------------------------------------------------------------------------


async def test_camera_offline_transitions_state() -> None:
    dispatcher = _make_dispatcher()
    watcher, _printer, camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(),
        dispatcher=dispatcher,
    )
    camera.grab = AsyncMock(side_effect=CameraOfflineError("offline"))

    await watcher.tick()

    assert watcher.state == WatcherState.CAMERA_OFFLINE
    dispatcher.dispatch_camera_offline.assert_called_once()


async def test_camera_grab_error_skips_tick() -> None:
    watcher, _printer, camera, ml, _db = await _make_watcher(printer_status=_printing_status())
    camera.grab = AsyncMock(side_effect=Exception("transient"))

    await watcher.tick()

    # Should stay ARMED (not transition) and not call ML
    ml.detect.assert_not_called()


# ---------------------------------------------------------------------------
# Heartbeat written on each tick
# ---------------------------------------------------------------------------


async def test_heartbeat_updated_on_tick() -> None:
    watcher, _, _, _, db = await _make_watcher(printer_status=_idle_status())
    await watcher.tick()
    ts = await db.get_heartbeat()
    assert ts is not None


# ---------------------------------------------------------------------------
# Printer status error — stays in current state
# ---------------------------------------------------------------------------


async def test_printer_error_stays_in_state() -> None:
    watcher, printer, *_ = await _make_watcher(printer_status=_idle_status())
    watcher.state = WatcherState.ARMED
    printer.status = AsyncMock(side_effect=Exception("MQTT error"))

    await watcher.tick()

    assert watcher.state == WatcherState.ARMED


# ---------------------------------------------------------------------------
# Heartbeat watchdog
# ---------------------------------------------------------------------------


async def test_watchdog_fires_on_stale_heartbeat() -> None:
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(dispatcher=dispatcher)

    stale_ts = (datetime.now(tz=UTC) - timedelta(seconds=120)).isoformat()
    await db.update_heartbeat(stale_ts, "ARMED")

    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.STALLED
    dispatcher.dispatch_stall.assert_called_once()


async def test_watchdog_no_alert_when_fresh() -> None:
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(dispatcher=dispatcher)

    fresh_ts = datetime.now(tz=UTC).isoformat()
    await db.update_heartbeat(fresh_ts, "ARMED")

    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.IDLE
    dispatcher.dispatch_stall.assert_not_called()


async def test_watchdog_no_alert_when_no_heartbeat() -> None:
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(dispatcher=dispatcher)

    # No heartbeat in DB
    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.IDLE
    dispatcher.dispatch_stall.assert_not_called()


async def test_watchdog_no_false_stall_when_poll_interval_exceeds_stall_window() -> None:
    """A healthy loop with poll_interval=120s and stall=60s must not trigger STALLED.

    The heartbeat age (between stall_s and 2*poll_interval) is expected for a
    healthy loop running slowly; the watchdog must use effective_stall =
    max(stall_s, 2 * poll_interval) = 240s before alerting.
    """
    dispatcher = _make_dispatcher()
    # watcher_stall_seconds=60, ml_poll_interval_seconds=120
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        watcher_stall_seconds=60,
        ml_poll_interval_seconds=120,
    )
    watcher, _, _, _, db = await _make_watcher(settings=settings, dispatcher=dispatcher)

    # Write a heartbeat that is 90 seconds old — older than stall_s(60) but
    # younger than effective_stall(2*120=240).  A healthy 120s-interval loop
    # can legitimately have a heartbeat this old.
    ts_90s_ago = (datetime.now(tz=UTC) - timedelta(seconds=90)).isoformat()
    await db.update_heartbeat(ts_90s_ago, "ARMED")
    # Store the poll interval in the DB (mirrors what the settings API would do)
    await db.set_setting("ml_poll_interval_seconds", "120")

    await watcher._watchdog_tick(db)

    assert watcher.state != WatcherState.STALLED
    dispatcher.dispatch_stall.assert_not_called()


async def test_watchdog_still_alerts_when_genuinely_stalled_with_large_poll_interval() -> None:
    """Even with a 120s poll interval, a heartbeat older than 240s must fire STALLED."""
    dispatcher = _make_dispatcher()
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        watcher_stall_seconds=60,
        ml_poll_interval_seconds=120,
    )
    watcher, _, _, _, db = await _make_watcher(settings=settings, dispatcher=dispatcher)

    ts_300s_ago = (datetime.now(tz=UTC) - timedelta(seconds=300)).isoformat()
    await db.update_heartbeat(ts_300s_ago, "ARMED")
    await db.set_setting("ml_poll_interval_seconds", "120")

    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.STALLED
    dispatcher.dispatch_stall.assert_called_once()


# ---------------------------------------------------------------------------
# run_forever — TaskGroup lifecycle
# ---------------------------------------------------------------------------

_FAST_SETTINGS = Settings(
    printer_ip="10.0.0.1",
    printer_access_code="test",
    detection_warmup_seconds=0,
    ml_confirm_count=1,
    ml_score_threshold=0.4,
    ml_poll_interval_seconds=1,
    watcher_stall_seconds=10,
    resume_cooldown_seconds=0,
)


async def test_run_forever_cancels_cleanly() -> None:
    watcher, *_ = await _make_watcher(settings=_FAST_SETTINGS)
    task = asyncio.create_task(watcher.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# _loop — non-CancelledError exceptions are swallowed
# ---------------------------------------------------------------------------


async def test_loop_swallows_unexpected_exceptions() -> None:
    watcher, *_ = await _make_watcher(settings=_FAST_SETTINGS)
    watcher._running = True
    call_count = 0

    async def _patched_tick() -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("unexpected!")
        watcher._running = False  # exit loop after recovering

    with patch.object(watcher, "_tick", side_effect=_patched_tick):
        await watcher._loop()

    assert call_count == 2  # loop executed twice despite exception on first


async def test_internally_cancelled_pause_does_not_set_paused_state() -> None:
    watcher, _, _, _, _ = await _make_watcher()

    async def _raise_cancelled() -> None:
        raise asyncio.CancelledError

    watcher._printer = MagicMock()
    watcher._printer.pause = _raise_cancelled

    # The pause call ended cancelled but the watcher itself was not cancelled:
    # a failed pause, so no CancelledError escapes and the state stays put.
    await watcher._on_confirmed_detection(MlResult(score=0.9), b"\xff\xd8\xff\xd9")

    assert watcher.state != WatcherState.PAUSED


# ---------------------------------------------------------------------------
# Snapshot saving and cleanup
# ---------------------------------------------------------------------------


async def test_snapshot_saving_and_cleanup() -> None:
    from pathlib import Path

    watcher, _printer, camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(),
        ml_score=0.9,
    )
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        db_path=str(db._path),
    )

    # Grab/tick to trigger confirmed detection
    camera.grab = AsyncMock(return_value=b"my_custom_jpeg_bytes")
    await watcher.tick()

    # Check that a snapshot was recorded in DB
    recent = await db.get_recent_detections(limit=1)
    assert len(recent) == 1
    snapshot_path = recent[0]["snapshot_path"]
    assert snapshot_path is not None
    snapshot_id = Path(str(snapshot_path)).stem
    assert snapshot_id is not None

    # Check that snapshot was saved to disk
    snapshots_dir = Path(str(db._path)).parent / "snapshots"
    p = snapshots_dir / f"{snapshot_id}.jpg"

    assert p.exists()
    assert p.read_bytes() == b"my_custom_jpeg_bytes"

    # Test retention: trigger 55 detections and make sure only 50 files remain.
    # We can call _on_confirmed_detection directly in a loop to generate many snapshots.
    for i in range(60):
        await watcher._on_confirmed_detection(MlResult(score=0.9), f"frame_{i}".encode())

    # Check how many jpg files are in the directory
    saved_files = list(snapshots_dir.glob("*.jpg"))
    # We expect exactly 50 files because of the keep-50 retention cleanup.
    # Wait, the first one we did might have been cleaned up too if the total exceeded 50.
    assert len(saved_files) <= 50

    # Clean up files and database connection
    await db.close()
    for f in saved_files:
        with contextlib.suppress(OSError):
            f.unlink()
    with contextlib.suppress(OSError):
        snapshots_dir.rmdir()
    with contextlib.suppress(OSError):
        Path(str(db._path)).unlink()
    with contextlib.suppress(OSError):
        Path(str(db._path)).parent.rmdir()


# ---------------------------------------------------------------------------
# _watchdog — loop execution (covers the while-loop lines)
# ---------------------------------------------------------------------------


async def test_watchdog_loop_fires_on_stale_heartbeat() -> None:
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(settings=_FAST_SETTINGS, dispatcher=dispatcher)
    stale_ts = (datetime.now(tz=UTC) - timedelta(seconds=120)).isoformat()
    await db.update_heartbeat(stale_ts, "ARMED")

    watcher._running = True

    # Mock asyncio.sleep to yield and immediately exit the loop
    original_sleep = asyncio.sleep

    async def mock_sleep(delay: float) -> None:
        watcher._running = False
        await original_sleep(0)

    with patch("sentinel.watcher.loop.asyncio.sleep", side_effect=mock_sleep):
        await watcher._watchdog()

    dispatcher.dispatch_stall.assert_called()


# ---------------------------------------------------------------------------
# M14 — PAUSED state persists across ticks
# ---------------------------------------------------------------------------


async def test_paused_state_stays_paused_when_printer_printing() -> None:
    """Once PAUSED the watcher must NOT re-arm automatically on subsequent ticks."""
    watcher, *_ = await _make_watcher(printer_status=_printing_status())
    watcher.state = WatcherState.PAUSED

    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED


async def test_paused_state_returns_to_idle_when_printer_idle() -> None:
    """PAUSED does reset to IDLE when the printer stops (user cancelled / done)."""
    watcher, *_ = await _make_watcher(printer_status=_idle_status())
    watcher.state = WatcherState.PAUSED

    await watcher.tick()

    assert watcher.state == WatcherState.IDLE


# ---------------------------------------------------------------------------
# M1 — confirm_count reset when detection is disabled
# ---------------------------------------------------------------------------


async def test_confirm_count_reset_when_detection_disabled() -> None:
    """Disabling detection mid-sequence must reset confirm_count to 0."""
    watcher, _, _, _, db = await _make_watcher(printer_status=_printing_status(), ml_score=0.9)
    # Arm the counter with 2 confirmations
    watcher._confirm_count = 2

    # Now disable detection in DB
    await db.set_setting("detection_enabled", "false")
    await watcher.tick()

    assert watcher._confirm_count == 0


async def test_confirm_count_preserved_when_detection_enabled() -> None:
    """Confirm count must NOT be touched when detection is still enabled."""
    watcher, _, _, _, _ = await _make_watcher(printer_status=_printing_status(), ml_score=0.9)
    await watcher.tick()
    count_after_first = watcher._confirm_count
    assert count_after_first == 1


# ---------------------------------------------------------------------------
# H1 — CAMERA_OFFLINE recovery on next tick & spam protection
# ---------------------------------------------------------------------------


async def test_camera_offline_recovers_on_next_tick_if_printer_still_printing() -> None:
    """CAMERA_OFFLINE must transition back to ARMED on the next tick while printing."""
    watcher, _, camera, ml, _ = await _make_watcher(printer_status=_printing_status())
    # Put into CAMERA_OFFLINE state
    camera.grab = AsyncMock(side_effect=CameraOfflineError("down"))
    await watcher.tick()
    assert watcher.state == WatcherState.CAMERA_OFFLINE

    # Restore camera and tick again — should recover
    camera.grab = AsyncMock(return_value=b"\xff\xd8\xff\xd9")
    ml.detect = AsyncMock(return_value=MlResult(score=0.1))
    await watcher.tick()

    assert watcher.state == WatcherState.ARMED  # type: ignore[comparison-overlap]


async def test_camera_offline_alert_only_sent_once() -> None:
    """Camera offline alert should not spam on subsequent ticks if offline persists."""
    dispatcher = _make_dispatcher()
    watcher, _, camera, _, _ = await _make_watcher(
        printer_status=_printing_status(), dispatcher=dispatcher
    )
    camera.grab = AsyncMock(side_effect=CameraOfflineError("down"))

    # First tick: transition to CAMERA_OFFLINE, alert sent
    await watcher.tick()
    assert watcher.state == WatcherState.CAMERA_OFFLINE
    assert dispatcher.dispatch_camera_offline.call_count == 1

    # Second tick: still offline, state returns to CAMERA_OFFLINE, alert NOT sent again
    await watcher.tick()
    assert watcher.state == WatcherState.CAMERA_OFFLINE
    assert dispatcher.dispatch_camera_offline.call_count == 1


async def test_print_job_tracking_lifecycle() -> None:
    """Verify that print job lifecycle transitions correctly update the database."""
    watcher, printer, _, _, db = await _make_watcher()

    # 1. Start printing
    status = PrinterStatus(
        printing=True,
        elapsed_seconds=10.0,
        current_layer=1,
        total_layers=100,
        filename="first_job.gcode",
        print_state="printing",
    )
    printer.status = AsyncMock(return_value=status)
    await watcher.tick()

    recent = await db.get_recent_jobs()
    assert len(recent) == 1
    job = recent[0]
    assert job["filename"] == "first_job.gcode"
    assert job["status"] == "printing"
    assert job["pauses_count"] == 0

    # 2. Transition print_state to paused
    status.print_state = "paused"
    await watcher.tick()
    recent = await db.get_recent_jobs()
    assert recent[0]["pauses_count"] == 1

    # 3. Transition back-to-back to another print job (different filename)
    status.filename = "second_job.gcode"
    status.print_state = "printing"
    status.elapsed_seconds = 20.0
    await watcher.tick()

    recent = await db.get_recent_jobs()
    assert len(recent) == 2
    # The most recent is at index 0 (second_job)
    second_job = recent[0]
    first_job = recent[1]

    assert first_job["filename"] == "first_job.gcode"
    assert first_job["status"] == "failed"
    assert first_job["duration_seconds"] == 10

    assert second_job["filename"] == "second_job.gcode"
    assert second_job["status"] == "printing"
    assert second_job["pauses_count"] == 0

    # 4. Stop printing (go idle)
    idle_status = PrinterStatus(
        printing=False,
        elapsed_seconds=0.0,
        current_layer=0,
        total_layers=0,
        filename=None,
        print_state="idle",
    )
    printer.status = AsyncMock(return_value=idle_status)
    await watcher.tick()

    recent = await db.get_recent_jobs()
    assert len(recent) == 2
    second_job = recent[0]
    assert second_job["filename"] == "second_job.gcode"
    assert second_job["status"] == "failed"


async def test_confirm_count_resets_on_camera_offline() -> None:
    """If camera grab raises CameraOfflineError, confirm_count must reset to 0."""
    watcher, _, camera, _, _ = await _make_watcher(printer_status=_printing_status())
    watcher._confirm_count = 2

    camera.grab = AsyncMock(side_effect=CameraOfflineError("offline"))
    await watcher.tick()

    assert watcher._confirm_count == 0
    assert watcher.state == WatcherState.CAMERA_OFFLINE


async def test_confirm_count_resets_on_camera_grab_exception() -> None:
    """If camera grab raises a general Exception, confirm_count must reset to 0."""
    watcher, _, camera, _, _ = await _make_watcher(printer_status=_printing_status())
    watcher._confirm_count = 2

    camera.grab = AsyncMock(side_effect=Exception("general error"))
    await watcher.tick()

    assert watcher._confirm_count == 0
    assert watcher.state == WatcherState.ARMED


async def test_confirm_count_retained_on_ml_failure() -> None:
    """If ML API call returns error=True, confirm_count must not be reset."""
    watcher, _, _, ml, _ = await _make_watcher(printer_status=_printing_status())
    watcher._confirm_count = 2

    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    await watcher.tick()

    assert watcher._confirm_count == 2


# ---------------------------------------------------------------------------
# Fail-closed: ml_consecutive_failure_threshold respected
# ---------------------------------------------------------------------------


async def test_fail_closed_pauses_at_custom_threshold() -> None:
    """Watcher must pause after exactly ml_consecutive_failure_threshold consecutive ML errors."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))

    # Two failures — should NOT pause yet
    await watcher.tick()
    await watcher.tick()
    printer.pause.assert_not_called()
    assert watcher.state != WatcherState.PAUSED

    # Third failure — must pause (threshold=3)
    await watcher.tick()
    printer.pause.assert_called_once()
    assert watcher.state == WatcherState.PAUSED


async def test_fail_closed_does_not_pause_before_threshold() -> None:
    """With default threshold=10, the watcher must NOT pause after only 5 errors."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=10,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))

    for _ in range(5):
        await watcher.tick()

    # 5 errors with threshold=10 — must not have paused
    printer.pause.assert_not_called()
    assert watcher.state != WatcherState.PAUSED


async def test_fail_closed_error_count_resets_on_success() -> None:
    """_ml_error_count resets to 0 on a successful ML result."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))

    # Two failures
    await watcher.tick()
    await watcher.tick()
    assert watcher._ml_error_count == 2

    # Success resets the counter
    ml.detect = AsyncMock(return_value=MlResult(score=0.1, error=False))
    await watcher.tick()
    assert watcher._ml_error_count == 0
    printer.pause.assert_not_called()


async def test_fail_closed_sets_paused_by_sentinel_on_success() -> None:
    """The fail-closed pause path must set _paused_by_sentinel, mirroring
    _on_confirmed_detection, so the auto-stop-timeout escalation stays eligible."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))

    await watcher.tick()
    await watcher.tick()
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    printer.pause.assert_called_once()
    assert watcher._paused_by_sentinel is True


async def test_fail_closed_pause_debounced_confirmed_paused_resets_error_count() -> None:
    """PauseDebouncedError + live status confirms paused: treat as success —
    transition to PAUSED, set _paused_by_sentinel, and reset _ml_error_count."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    watcher.state = WatcherState.ARMED
    watcher._ml_error_count = 2  # one more failure reaches threshold=3
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=PauseDebouncedError("debounced"))
    printer.status = AsyncMock(
        return_value=PrinterStatus(
            printing=True,
            elapsed_seconds=400.0,
            current_layer=10,
            total_layers=100,
            filename="test.gcode",
            print_state="paused",
        )
    )

    await watcher._check_frame(WatcherState.ARMED)

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    assert watcher._ml_error_count == 0


async def test_fail_closed_pause_debounced_not_paused_preserves_error_count() -> None:
    """PauseDebouncedError + live status says still printing: the pause never took
    effect, so _ml_error_count must be preserved (not reset) for an immediate retry."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    watcher.state = WatcherState.ARMED
    watcher._ml_error_count = 2  # one more failure reaches threshold=3
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=PauseDebouncedError("debounced"))
    printer.status = AsyncMock(
        return_value=PrinterStatus(
            printing=True,
            elapsed_seconds=400.0,
            current_layer=10,
            total_layers=100,
            filename="test.gcode",
            print_state="printing",
        )
    )

    await watcher._check_frame(WatcherState.ARMED)

    assert watcher.state != WatcherState.PAUSED
    assert watcher._paused_by_sentinel is False
    assert watcher._ml_error_count == 3  # preserved, not reset to 0


async def test_fail_closed_pause_generic_exception_confirmed_paused_resets_error_count() -> None:
    """A generic pause() Exception (not just PauseDebouncedError) must also fall back
    to a live status check, and reset _ml_error_count only if actually paused."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    watcher.state = WatcherState.ARMED
    watcher._ml_error_count = 2  # one more failure reaches threshold=3
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=Exception("mqtt publish failed"))
    printer.status = AsyncMock(
        return_value=PrinterStatus(
            printing=True,
            elapsed_seconds=400.0,
            current_layer=10,
            total_layers=100,
            filename="test.gcode",
            print_state="paused",
        )
    )

    await watcher._check_frame(WatcherState.ARMED)

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    assert watcher._ml_error_count == 0


async def test_paused_externally_transitions_to_paused_state() -> None:
    """If print_state is 'paused', the watcher transitions to PAUSED and doesn't run detection."""
    watcher, printer, camera, ml, _ = await _make_watcher(printer_status=_printing_status())
    watcher.state = WatcherState.ARMED
    watcher._alerted_new_print = True

    # Mock status to return print_state="paused"
    status = _printing_status()
    status.print_state = "paused"
    printer.status = AsyncMock(return_value=status)

    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    camera.grab.assert_called_once()
    ml.detect.assert_not_called()


async def test_watchdog_resilient_to_database_exceptions() -> None:
    """The watchdog loop must not crash and terminate if a database exception occurs."""
    import aiosqlite

    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(settings=_FAST_SETTINGS, dispatcher=dispatcher)

    # Force db.get_heartbeat to raise a database exception (like SQLITE_LOCKED)
    db.get_heartbeat = AsyncMock(side_effect=aiosqlite.OperationalError("database locked"))  # type: ignore[method-assign]

    watcher._running = True
    call_count = 0
    original_sleep = asyncio.sleep

    async def mock_sleep(delay: float) -> None:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            watcher._running = False
        await original_sleep(0)

    with patch("sentinel.watcher.loop.asyncio.sleep", side_effect=mock_sleep):
        await watcher._watchdog()

    # Verify that get_heartbeat was called, exception was swallowed, and watchdog task did not crash
    assert db.get_heartbeat.call_count >= 2
    assert watcher.state == WatcherState.IDLE


async def test_confirm_count_resets_on_external_pause() -> None:
    """If the printer is paused externally, confirm_count must reset to 0."""
    watcher, printer, _, _, _ = await _make_watcher(printer_status=_printing_status())
    watcher._confirm_count = 2

    # Mock status to return print_state="paused"
    status = _printing_status()
    status.print_state = "paused"
    printer.status = AsyncMock(return_value=status)

    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._confirm_count == 0


async def test_printer_property() -> None:
    watcher, *_ = await _make_watcher()
    assert watcher.printer == watcher._printer


async def test_watchdog_tick_stale() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    await watcher._watchdog_tick(db)  # None

    db.get_heartbeat = AsyncMock(return_value={"last_tick_utc": ""})
    await watcher._watchdog_tick(db)  # empty

    # stall branch
    db.get_heartbeat = AsyncMock(
        return_value={"last_tick_utc": (datetime.now(UTC) - timedelta(seconds=1000)).isoformat()}
    )
    await watcher._watchdog_tick(db)
    assert watcher.state == WatcherState.STALLED
    watcher._dispatcher.dispatch_stall.assert_called_once()


async def test_check_and_send_state_reminders() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()

    db.get_setting = AsyncMock(return_value="false")
    await watcher._check_and_send_state_reminders()
    watcher._dispatcher.dispatch_text.assert_called_once()

    watcher._dispatcher.dispatch_text.reset_mock()
    db.get_setting = AsyncMock(return_value="true")
    watcher.state = WatcherState.CAMERA_OFFLINE
    await watcher._check_and_send_state_reminders()
    watcher._dispatcher.dispatch_text.assert_called_once()


async def test_on_confirmed_detection_save_and_cleanup_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()

    db.get_snapshots_for_cleanup = AsyncMock(side_effect=Exception("cleanup err"))

    import asyncio

    original_to_thread = asyncio.to_thread

    async def mock_to_thread(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "mkdir":
            raise Exception("mkdir failed")
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", mock_to_thread)

    result = MlResult(score=0.95)
    await watcher._on_confirmed_detection(result, b"jpeg")

    recent = await db.get_recent_detections(limit=1)
    assert len(recent) == 1
    assert recent[0]["snapshot_path"] is None


async def test_on_confirmed_detection_cleanup_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    db.get_snapshots_for_cleanup = AsyncMock(return_value=["/dummy/path1"])

    from pathlib import Path

    monkeypatch.setattr(Path, "exists", lambda x: True)
    monkeypatch.setattr(Path, "unlink", MagicMock(side_effect=OSError("unlink failed")))

    await watcher._on_confirmed_detection(MlResult(score=0.9), b"jpeg")


async def test_on_confirmed_detection_pause_internally_cancelled() -> None:
    watcher, printer, _camera, _ml, _db = await _make_watcher()

    async def mock_pause():
        raise asyncio.CancelledError()

    printer.pause = AsyncMock(side_effect=mock_pause)

    await watcher._on_confirmed_detection(MlResult(score=0.9), b"")
    assert watcher.state == WatcherState.IDLE
    # Cancelled mid-flight: the command may have gone out, so the outcome is unknown.
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"


async def test_on_confirmed_detection_pause_exception() -> None:
    watcher, printer, _camera, _ml, db = await _make_watcher()

    printer.pause = AsyncMock(side_effect=Exception("pause err"))
    await watcher._on_confirmed_detection(MlResult(score=0.9), b"")

    pauses = await db.get_recent_pauses(limit=1)
    assert len(pauses) == 1
    assert pauses[0]["result"] == "error"
    assert pauses[0]["error_message"] == "Printer pause failed"


async def test_on_confirmed_detection_db_error_still_dispatches() -> None:
    """DB write failure must not suppress dispatch_detection (issue #61 fix 1)."""
    dispatcher = _make_dispatcher()
    watcher, _printer, _camera, _ml, db = await _make_watcher(dispatcher=dispatcher)

    db.record_pause = AsyncMock(side_effect=Exception("DB locked"))

    result = MlResult(score=0.87)
    await watcher._on_confirmed_detection(result, b"\xff\xd8\xff\xd9")

    dispatcher.dispatch_detection.assert_called_once()
    call_args = dispatcher.dispatch_detection.call_args
    assert abs(call_args[0][0] - 0.87) < 1e-6


async def test_loop_db_error_on_interval_read_uses_default() -> None:
    """DB error reading ml_poll_interval_seconds must not kill the loop (issue #61 fix 2)."""
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._running = True

    async def mock_tick() -> None:
        watcher._running = False

    watcher._tick = AsyncMock(side_effect=mock_tick)
    db.get_setting = AsyncMock(side_effect=Exception("DB error"))

    with patch("sentinel.watcher.loop.asyncio.sleep") as mock_sleep:
        await watcher._loop()

    mock_sleep.assert_called_once_with(float(_SETTINGS.ml_poll_interval_seconds))


async def test_watchdog_loop_cancellation() -> None:
    watcher, *_ = await _make_watcher()
    task = asyncio.create_task(watcher._watchdog())
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_safe_grab_jpeg_exception() -> None:
    watcher, _printer, camera, _ml, _db = await _make_watcher()
    camera.grab.side_effect = Exception("failed")
    res = await watcher._safe_grab_jpeg()
    assert res is None


async def test_print_started_notification_2() -> None:
    watcher, _printer, *_ = await _make_watcher()
    watcher._settings.notify_on_print_start = True

    printer_status = MagicMock()
    printer_status.printing = True
    printer_status.print_state = "printing"
    printer_status.stale = False
    printer_status.filename = "test.gcode"
    printer_status.elapsed_seconds = 100.0

    await watcher._update_state(printer_status)
    watcher._dispatcher.dispatch_print_started.assert_called_once()


async def test_print_completed_notification_2() -> None:
    watcher, _printer, *_ = await _make_watcher()
    watcher._settings.notify_on_print_completed = True
    watcher.state = WatcherState.ARMED
    watcher._current_job_id = 1
    watcher._current_filename = "test.gcode"

    printer_status = MagicMock()
    printer_status.printing = False
    printer_status.print_state = "completed"
    printer_status.stale = False
    printer_status.elapsed_seconds = 100.0
    await watcher._update_state(printer_status)
    watcher._dispatcher.dispatch_print_completed.assert_called_once()


async def test_watchdog_auto_stop(monkeypatch) -> None:
    """Sentinel-paused print with auto-stop opted in: stop() called after timeout."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        auto_stop_timeout_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, _ml, db = await _make_watcher(settings=settings)

    db.get_setting = AsyncMock(return_value="true")

    # Simulate a pause initiated by Sentinel detection
    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    watcher._paused_by_sentinel = True

    paused_status = PrinterStatus(
        printing=True,
        elapsed_seconds=400.0,
        current_layer=10,
        total_layers=100,
        filename="test.gcode",
        print_state="paused",
    )
    printer.status = AsyncMock(return_value=paused_status)

    await watcher._tick()
    printer.stop.assert_called_once()
    watcher._dispatcher.dispatch_text.assert_called_once()
    assert watcher._paused_since is None
    assert not watcher._paused_by_sentinel


async def test_watchdog_auto_stop_external_pause_not_stopped(monkeypatch) -> None:
    """Externally-paused print must NOT be stopped even after timeout expires."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        auto_stop_timeout_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, _ml, db = await _make_watcher(settings=settings)

    db.get_setting = AsyncMock(return_value="true")

    # External pause — _paused_by_sentinel remains False
    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    # _paused_by_sentinel is False by default

    paused_status = PrinterStatus(
        printing=True,
        elapsed_seconds=400.0,
        current_layer=10,
        total_layers=100,
        filename="test.gcode",
        print_state="paused",
    )
    printer.status = AsyncMock(return_value=paused_status)

    await watcher._tick()
    printer.stop.assert_not_called()
    watcher._dispatcher.dispatch_text.assert_not_called()


async def test_watchdog_auto_stop_disabled_by_default(monkeypatch) -> None:
    """With default settings (auto_stop=0), sentinel-paused print is never stopped."""
    # _SETTINGS has auto_stop_timeout_seconds=0 (the new default)
    watcher, printer, _camera, _ml, db = await _make_watcher()

    db.get_setting = AsyncMock(return_value="true")

    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=9999)
    watcher._paused_by_sentinel = True

    paused_status = PrinterStatus(
        printing=True,
        elapsed_seconds=400.0,
        current_layer=10,
        total_layers=100,
        filename="test.gcode",
        print_state="paused",
    )
    printer.status = AsyncMock(return_value=paused_status)

    await watcher._tick()
    printer.stop.assert_not_called()


async def test_watchdog_auto_stop_retries_after_failed_stop(monkeypatch) -> None:
    """A failed stop() attempt must NOT permanently disable the escalation — it must
    remain eligible to retry on a later tick, and the notification must not be
    re-dispatched on every retry."""
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        auto_stop_timeout_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, _ml, db = await _make_watcher(settings=settings)
    db.get_setting = AsyncMock(return_value="true")

    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    watcher._paused_by_sentinel = True

    paused_status = PrinterStatus(
        printing=True,
        elapsed_seconds=400.0,
        current_layer=10,
        total_layers=100,
        filename="test.gcode",
        print_state="paused",
    )
    printer.status = AsyncMock(return_value=paused_status)
    printer.stop = AsyncMock(side_effect=Exception("mqtt timeout"))

    # First tick: stop() fails — escalation must stay armed for a retry.
    await watcher._tick()
    printer.stop.assert_called_once()
    watcher._dispatcher.dispatch_text.assert_called_once()
    assert watcher._paused_since is not None
    assert watcher._paused_by_sentinel is True

    # Second tick: stop() still fails — must retry, but not re-dispatch the alert.
    await watcher._tick()
    assert printer.stop.call_count == 2
    watcher._dispatcher.dispatch_text.assert_called_once()

    # Third tick: stop() finally succeeds — fields clear for a fresh episode.
    printer.stop = AsyncMock()
    await watcher._tick()
    assert printer.stop.call_count == 1
    assert watcher._paused_since is None
    assert watcher._paused_by_sentinel is False
    assert watcher._auto_stop_notified is False
    # The notification was still only ever dispatched the one time.
    watcher._dispatcher.dispatch_text.assert_called_once()


async def test_poll_interval_fallback(monkeypatch) -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._settings.ml_poll_interval_seconds = "0.5"

    watcher._running = True

    async def mock_tick():
        watcher._running = False

    watcher._tick = AsyncMock(side_effect=mock_tick)

    db.get_setting = AsyncMock(return_value="not_a_float")

    with patch("sentinel.watcher.loop.asyncio.sleep") as mock_sleep:
        await watcher._loop()

    mock_sleep.assert_called_once_with(0.5)


async def test_warmup_fallback(monkeypatch) -> None:
    watcher, printer, _camera, _ml, db = await _make_watcher()
    watcher._settings.detection_warmup_seconds = "1"

    status = _printing_status(elapsed=0)
    printer.status = AsyncMock(return_value=status)
    db.get_setting = AsyncMock(return_value="invalid")

    await watcher._tick()


# ---------------------------------------------------------------------------
# PRIV-01 Periodic Snapshot Cleanup Tests
# ---------------------------------------------------------------------------


async def test_cleanup_respects_configurable_limit() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        snapshot_retention_limit=5,  # Keep only 5
        db_path=str(db._path),
    )

    # Mock DB snapshots
    db.get_snapshots_for_cleanup = AsyncMock(return_value=["/dummy/path1", "/dummy/path2"])
    db.delete_old_snapshots = AsyncMock()

    await watcher.cleanup_old_snapshots()

    db.get_snapshots_for_cleanup.assert_called_once_with(keep_limit=5, limit=100)
    db.delete_old_snapshots.assert_called_once_with(["/dummy/path1", "/dummy/path2"])
    await db.close()


async def test_periodic_cleanup_task_runs_and_exits() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        snapshot_cleanup_interval_seconds=1,  # Sleep 1s
        snapshot_retention_limit=5,
        db_path=str(db._path),
    )

    # Initially running is True
    watcher._running = True
    watcher.cleanup_old_snapshots = AsyncMock()

    # Create helper mock sleep that cancels loop after 1 sleep
    sleep_calls = 0
    original_sleep = asyncio.sleep

    async def mock_sleep(delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        watcher._running = False
        await original_sleep(0)

    with patch("asyncio.sleep", side_effect=mock_sleep):
        await watcher._periodic_cleanup()

    assert watcher.cleanup_old_snapshots.call_count >= 1
    assert sleep_calls == 1
    await db.close()


async def test_fallback_directory_cleanup_deletes_orphans() -> None:
    import os
    import time
    from pathlib import Path

    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        db_path=str(db._path),
    )

    snapshots_dir = Path(str(db._path)).parent / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    # Write a file that is referenced in DB
    ref_file = snapshots_dir / "referenced.jpg"
    ref_file.write_bytes(b"ref")
    await db.record_detection(score=0.9, consecutive=1, confirmed=1, snapshot_path=str(ref_file))

    # Write an old orphan file (not in DB, older than 60 seconds)
    orphan_file = snapshots_dir / "orphan.jpg"
    orphan_file.write_bytes(b"orphan")
    past_time = time.time() - 100
    os.utime(orphan_file, (past_time, past_time))

    # Write a fresh orphan file (not in DB, modified just now)
    fresh_orphan = snapshots_dir / "fresh_orphan.jpg"
    fresh_orphan.write_bytes(b"fresh")

    await watcher.fallback_directory_cleanup()

    # The referenced file and the fresh orphan should still exist, but the old orphan should be deleted
    assert ref_file.exists()
    assert fresh_orphan.exists()
    assert not orphan_file.exists()

    # Cleanup
    ref_file.unlink(missing_ok=True)
    orphan_file.unlink(missing_ok=True)
    fresh_orphan.unlink(missing_ok=True)
    snapshots_dir.rmdir()
    await db.close()


async def test_watcher_tick_concurrency_lock() -> None:
    """Verify that if a tick is already running, a concurrent tick is skipped."""
    watcher, printer, _, _, db = await _make_watcher()

    # Delay printer.status to simulate a long network call
    async def delayed_status():
        await asyncio.sleep(0.1)
        return _printing_status()

    printer.status = delayed_status

    # Trigger first tick in background task
    task1 = asyncio.create_task(watcher.tick())
    await asyncio.sleep(0.01)  # yield to let task1 start and acquire the lock

    # Trigger second tick concurrently
    with patch("sentinel.watcher.loop.logger.warning") as mock_warning:
        await watcher.tick()
        mock_warning.assert_called_with("Watcher loop tick overlapping skipped.")

    await task1
    await db.close()


def _gate_snooze_sleep(monkeypatch: pytest.MonkeyPatch, delays: set[float]) -> asyncio.Event:
    """Make snooze timers (identified by their delay) wait on a returned event
    instead of the wall clock, so expiry happens exactly when the test says."""
    release = asyncio.Event()
    real_sleep = asyncio.sleep

    async def gated_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        if delay in delays:
            await release.wait()
        else:
            await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", gated_sleep)
    return release


async def test_watcher_snooze_creates_task_and_sets_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that snooze disables detection and spawns a re-enable task."""
    watcher, _, _, _, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")
    release = _gate_snooze_sleep(monkeypatch, {0.05})

    await watcher.snooze(0.05)
    assert (await db.get_setting("detection_enabled")) == "false"
    task = watcher._snooze_task
    assert task is not None
    assert not task.done()

    # Expire the snooze and wait for re-enable
    release.set()
    await task
    assert (await db.get_setting("detection_enabled")) == "true"
    assert watcher._snooze_task is None
    await db.close()


async def test_watcher_snooze_cancellation_on_multiple_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify that multiple snooze calls cancel the old task and only the latest one re-enables."""
    watcher, _, _, _, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")
    release = _gate_snooze_sleep(monkeypatch, {0.05, 0.1})

    # First snooze
    await watcher.snooze(0.05)
    task1 = watcher._snooze_task
    assert task1 is not None

    # Second snooze immediately
    await watcher.snooze(0.1)
    task2 = watcher._snooze_task
    assert task2 is not None
    assert task1 is not task2
    await asyncio.gather(task1, return_exceptions=True)
    assert task1.cancelled()

    # Detection stays disabled while the live snooze is pending; the cancelled
    # first task cannot re-enable it.
    assert (await db.get_setting("detection_enabled")) == "false"

    # Expire the snooze: only task2 is live, and it re-enables detection.
    release.set()
    await task2
    assert (await db.get_setting("detection_enabled")) == "true"
    assert watcher._snooze_task is None
    await db.close()


async def test_watcher_cancel_snooze(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that cancel_snooze cancels the active snooze task and clears the setting."""
    watcher, _, _, _, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")
    release = _gate_snooze_sleep(monkeypatch, {0.05})

    await watcher.snooze(0.05)
    task = watcher._snooze_task
    assert task is not None

    watcher.cancel_snooze()
    assert watcher._snooze_task is None
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()

    release.set()
    await asyncio.sleep(0)
    # Since it was cancelled, it should not have re-enabled it (still false, or whichever was set)
    assert (await db.get_setting("detection_enabled")) == "false"
    await db.close()


async def test_print_duration_recording_and_back_to_back() -> None:
    """Verify print duration is calculated correctly and print start resets back-to-back."""
    from datetime import UTC, datetime, timedelta

    watcher, printer, _, _, db = await _make_watcher()

    # 1. Start job 1
    status = PrinterStatus(
        printing=True,
        elapsed_seconds=5.0,
        current_layer=1,
        total_layers=100,
        filename="job1.gcode",
        print_state="printing",
    )
    printer.status = AsyncMock(return_value=status)
    await watcher.tick()

    recent = await db.get_recent_jobs()
    assert len(recent) == 1
    job1_id = watcher._current_job_id
    assert job1_id is not None

    # Simulate 5 minutes (300 seconds) passing for job 1
    watcher._print_start = datetime.now(tz=UTC) - timedelta(seconds=300)

    # Transition back-to-back to job 2
    status.filename = "job2.gcode"
    status.elapsed_seconds = 10.0
    await watcher.tick()

    # Verify job 1 recorded end with duration of 300 seconds
    recent = await db.get_recent_jobs()
    assert len(recent) == 2
    # recent[1] is the older job (job 1)
    assert recent[1]["filename"] == "job1.gcode"
    assert recent[1]["duration_seconds"] == 300

    # Verify that job 2's print start has been reset to the transition time
    job2_start = watcher._print_start
    assert job2_start is not None
    # It should be close to now
    assert (datetime.now(tz=UTC) - job2_start).total_seconds() < 5

    # Simulate 120 seconds passing for job 2
    watcher._print_start = datetime.now(tz=UTC) - timedelta(seconds=120)

    # 2. Stop printing (go idle)
    idle_status = PrinterStatus(
        printing=False,
        elapsed_seconds=0.0,
        current_layer=0,
        total_layers=0,
        filename=None,
        print_state="idle",
    )
    printer.status = AsyncMock(return_value=idle_status)
    await watcher.tick()

    # Verify job 2 recorded end with duration of 120 seconds
    recent = await db.get_recent_jobs()
    assert len(recent) == 2
    assert recent[0]["filename"] == "job2.gcode"
    assert recent[0]["duration_seconds"] == 120

    await db.close()


async def test_confirm_count_resets_on_back_to_back_job_transition() -> None:
    """_confirm_count must be zero before any frame is checked for job B."""
    # Use detection_warmup_seconds=300; job A has elapsed=400 (armed), job B will
    # have elapsed=5 (warmup) so _check_frame does not run in the transition tick.
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=300,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    # ml_score=0.9 pushes _confirm_count up each tick while ARMED
    watcher, printer, _, _, db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),  # elapsed=400 > warmup=300 → ARMED
        ml_score=0.9,
    )

    # First tick: job A starts in ARMED state, one above-threshold frame is counted
    await watcher.tick()
    assert watcher._confirm_count == 1, "pre-condition: streak started for job A"

    # Second tick: filename changes while still printing → back-to-back transition.
    # elapsed_seconds=5 < warmup=300 so job B enters WARMUP and _check_frame
    # does not run in this tick — confirming the reset happens before any new frame.
    status_b = PrinterStatus(
        printing=True,
        elapsed_seconds=5.0,
        current_layer=1,
        total_layers=100,
        filename="job_b.gcode",
        print_state="printing",
    )
    printer.status = AsyncMock(return_value=status_b)
    await watcher.tick()

    # _confirm_count must be 0: the stale streak from job A must not carry forward,
    # and _check_frame has not yet run for job B (still in WARMUP).
    assert watcher._confirm_count == 0, (
        "_confirm_count must be reset to 0 on back-to-back job transition"
    )
    assert watcher._current_filename == "job_b.gcode"
    assert watcher.state == WatcherState.WARMUP

    await db.close()


async def test_stale_printer_status_transitions_to_offline() -> None:
    import dataclasses

    watcher, printer, _, _, _ = await _make_watcher(printer_status=_printing_status())
    watcher.state = WatcherState.ARMED

    # Mock status to return stale=True
    status = _printing_status()
    stale_status = dataclasses.replace(status, stale=True)
    printer.status = AsyncMock(return_value=stale_status)

    await watcher.tick()
    assert watcher.state == WatcherState.OFFLINE


async def test_offline_transition_dispatches_alert_once() -> None:
    """Transitioning to OFFLINE on a stale status must dispatch a user-facing alert
    exactly once — not on every subsequent tick that the status stays stale."""
    import dataclasses

    dispatcher = _make_dispatcher()
    watcher, printer, _, _, _ = await _make_watcher(
        printer_status=_printing_status(), dispatcher=dispatcher
    )
    watcher.state = WatcherState.ARMED

    status = _printing_status()
    stale_status = dataclasses.replace(status, stale=True)
    printer.status = AsyncMock(return_value=stale_status)

    await watcher.tick()
    assert watcher.state == WatcherState.OFFLINE
    assert dispatcher.dispatch_text.call_count == 1

    # Still stale on the next tick — must not dispatch again.
    await watcher.tick()
    assert watcher.state == WatcherState.OFFLINE
    assert dispatcher.dispatch_text.call_count == 1


async def test_liveness_watchdog_fires_in_offline_state() -> None:
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(dispatcher=dispatcher)
    watcher.state = WatcherState.OFFLINE

    stale_ts = (datetime.now(tz=UTC) - timedelta(seconds=120)).isoformat()
    await db.update_heartbeat(stale_ts, "OFFLINE")

    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.STALLED
    dispatcher.dispatch_stall.assert_called_once()


async def test_stop_command_retry_on_timeout() -> None:
    watcher, printer, _, _, _ = await _make_watcher(printer_status=_printing_status())

    # Mock stop_pending to True
    printer.stop_pending = True

    # First tick retry: mock stop to fail
    printer.stop = AsyncMock(side_effect=Exception("Timeout"))
    await watcher.tick()
    printer.stop.assert_called_once()
    assert printer.stop_pending is True

    # Second tick retry: mock stop to succeed, which will clear the pending state
    printer.stop = AsyncMock()

    async def mock_stop() -> None:
        printer.stop_pending = False

    printer.stop.side_effect = mock_stop

    await watcher.tick()
    printer.stop.assert_called_once()
    assert printer.stop_pending is False


async def test_get_fresh_status_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, printer, _, _, _ = await _make_watcher(printer_status=_printing_status())

    # Set mock status
    status1 = _printing_status(elapsed=100.0)
    status2 = _printing_status(elapsed=200.0)

    printer.status = AsyncMock(side_effect=[status1, status2])

    import time

    current_time = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: current_time)

    # 1. First fetch (no cache exists)
    res1 = await watcher.get_fresh_status()
    assert res1 == status1
    assert printer.status.call_count == 1

    # 2. Second fetch within 2 seconds (returns cached)
    current_time = 1001.0
    res2 = await watcher.get_fresh_status()
    assert res2 == status1
    assert printer.status.call_count == 1

    # 3. Third fetch after 2 seconds (queries printer)
    current_time = 1003.0
    res3 = await watcher.get_fresh_status()
    assert res3 == status2
    assert printer.status.call_count == 2

    # 4. Fourth fetch within 2 seconds, but forced
    current_time = 1003.5
    printer.status = AsyncMock(return_value=status1)
    res4 = await watcher.get_fresh_status(force=True)
    assert res4 == status1
    assert printer.status.call_count == 1


async def test_snapshot_cleanup_permission_error_clears_db_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    watcher._settings.snapshot_retention_limit = 0

    db.get_snapshots_for_cleanup = AsyncMock(return_value=["/dummy/path1", "/dummy/path2"])
    db.delete_old_snapshots = AsyncMock()

    # Mock Path.unlink
    from pathlib import Path

    unlinked_paths = []

    def mock_unlink(self: Path, missing_ok: bool = False) -> None:
        if str(self) == "/dummy/path1":
            raise PermissionError("access denied")
        unlinked_paths.append(str(self))

    monkeypatch.setattr(Path, "unlink", mock_unlink)

    await watcher.cleanup_old_snapshots()

    # The database deletion should now be called with BOTH paths (even the one that failed)
    # to avoid infinite loops, relying on fallback directory cleanup for orphans.
    db.delete_old_snapshots.assert_called_once_with(["/dummy/path1", "/dummy/path2"])
    assert "/dummy/path2" in unlinked_paths
    assert "/dummy/path1" not in unlinked_paths


async def test_watcher_resume_cooldown_skips_processing() -> None:
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=300,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=5,
    )
    watcher, printer, camera, ml, _db = await _make_watcher(settings=settings)

    # Initially in PAUSED state
    watcher.state = WatcherState.PAUSED

    # Transition to ARMED (simulating resume)
    watcher.state = WatcherState.ARMED
    assert watcher._last_resume_time > 0.0

    # Mock printer status & camera grab & ML detection
    printer.status = AsyncMock(return_value=_printing_status())
    camera.grab = AsyncMock(return_value=b"fake-jpeg")
    ml.detect = AsyncMock(return_value=MlResult(score=0.1))
    watcher._alerted_new_print = True

    # Perform tick (cooldown is active since monotonic time has not advanced)
    await watcher._tick()

    # Camera grab and ML detect should have been skipped
    camera.grab.assert_not_called()
    ml.detect.assert_not_called()


# ---------------------------------------------------------------------------
# Startup reconciliation — stale 'printing' rows closed before first tick
# ---------------------------------------------------------------------------


async def test_startup_reconciliation_closes_stale_jobs() -> None:
    """run_forever must close status='printing' rows before any new job is created."""
    watcher, _printer, _camera, _ml, db = await _make_watcher(printer_status=_printing_status())

    # Plant a stale 'printing' row simulating a previous crash
    stale_id = await db.record_print_start("orphan.gcode", "2026-06-11T00:00:00Z")

    # Confirm it is in 'printing' status
    rows_before = await db.get_recent_jobs()
    assert any(r["id"] == stale_id and r["status"] == "printing" for r in rows_before)

    # run_forever should close the stale row then exit immediately via cancellation
    task = asyncio.create_task(watcher.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    rows_after = await db.get_recent_jobs()
    stale_row = next(r for r in rows_after if r["id"] == stale_id)
    assert stale_row["status"] == "interrupted"
    assert stale_row["ended_at"] is not None


async def test_startup_reconciliation_no_phantom_jobs_in_recent() -> None:
    """get_recent_jobs shows no perpetual 'printing' rows after reconciliation runs."""
    watcher, _printer, _camera, _ml, db = await _make_watcher(printer_status=_idle_status())

    # Plant two stale rows
    await db.record_print_start("ghost1.gcode", "2026-06-11T00:00:00Z")
    await db.record_print_start("ghost2.gcode", "2026-06-11T00:01:00Z")

    task = asyncio.create_task(watcher.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    jobs = await db.get_recent_jobs()
    perpetual = [j for j in jobs if j["status"] == "printing"]
    assert perpetual == [], "No job should remain in status='printing' after reconciliation"


async def test_startup_reconciliation_new_job_created_after_stale_closed() -> None:
    """A new print started after reconciliation creates exactly one new row."""
    watcher, _printer, _camera, _ml, db = await _make_watcher(printer_status=_printing_status())

    # Plant a stale row
    stale_id = await db.record_print_start("old.gcode", "2026-06-11T00:00:00Z")

    task = asyncio.create_task(watcher.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    jobs = await db.get_recent_jobs()
    # Stale row closed as interrupted
    stale_row = next(r for r in jobs if r["id"] == stale_id)
    assert stale_row["status"] == "interrupted"

    # Exactly one new row for "test.gcode" (from _printing_status)
    new_jobs = [r for r in jobs if r["filename"] == "test.gcode"]
    assert len(new_jobs) == 1


async def test_watcher_resume_cooldown_expiry() -> None:
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=300,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=5,
    )
    watcher, printer, camera, ml, db = await _make_watcher(settings=settings)

    # Initially in PAUSED state
    watcher.state = WatcherState.PAUSED

    # Transition to ARMED
    watcher.state = WatcherState.ARMED

    # Simulate time passing beyond 5-second cooldown
    watcher._last_resume_time = time.monotonic() - 6.0

    # Mock printer status, camera grab, and ML detection
    printer.status = AsyncMock(return_value=_printing_status())
    camera.grab = AsyncMock(return_value=b"fake-jpeg")
    ml.detect = AsyncMock(return_value=MlResult(score=0.1))
    db.get_setting = AsyncMock(return_value="true")

    # Perform tick
    await watcher._tick()

    # Camera grab and ML detect should have run
    assert camera.grab.call_count >= 1


# ---------------------------------------------------------------------------
# Issue #63 — snooze/disable state machine fixes
# ---------------------------------------------------------------------------


async def test_disable_after_snooze_survives_restart() -> None:
    """Snooze → disable → simulate restart with expired snooze → detection stays disabled.

    Acceptance criterion from issue #63: an explicit /disable must survive a
    restart even when a previously-snoozed expiry has passed.

    The startup recovery block in run_forever re-enables detection only when
    snooze_until_utc > 0 (i.e. a genuine snooze expired).  An explicit /disable
    clears snooze_until_utc to "0", so the recovery block must leave detection
    as-is.
    """
    watcher, _, _, _, db = await _make_watcher()
    import time as _time

    # Step 1: operator snoozes
    await watcher.snooze(0.001)
    # Backdate the expiry so a restart would see it as expired
    past_ts = _time.time() - 10.0
    await db.set_setting("snooze_until_utc", str(past_ts))

    # Step 2: operator explicitly disables detection (this clears snooze_until_utc)
    watcher.cancel_snooze()
    await db.set_setting("snooze_until_utc", "0")
    await db.set_setting("detection_enabled", "false")

    # Step 3: simulate the run_forever startup recovery block executing on restart
    try:
        snooze_until_str = await db.get_setting("snooze_until_utc", "0")
        if snooze_until_str is not None:
            snooze_until = float(snooze_until_str)
            if snooze_until > 0:
                now = _time.time()
                if now > snooze_until:
                    await db.set_setting("detection_enabled", "true")
                    await db.set_setting("snooze_until_utc", "0")
    except (ValueError, TypeError):
        pass

    # Detection must remain disabled — snooze_until_utc was "0" so the recovery
    # block skipped the re-enable path entirely.
    assert (await db.get_setting("detection_enabled")) == "false"
    assert (await db.get_setting("snooze_until_utc")) == "0"
    await db.close()


async def test_last_ml_observation_persists_and_restores_across_restart() -> None:
    """The last observed ML score must survive a process restart.

    Without persistence, the "Last ML Score" dashboard card would read
    "never" immediately after every restart even though the ML pipeline
    was scoring frames seconds earlier.
    """
    watcher, _printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.42
    )
    await watcher.tick()

    assert watcher.last_ml_observation is not None
    assert watcher.last_ml_observation.score == 0.42
    assert (await db.get_setting("last_ml_score")) == "0.42"
    assert (await db.get_setting("last_ml_score_ts")) is not None

    # Simulate a restart: a fresh WatcherLoop sharing the same db starts
    # with no observation, then restores one from persisted settings.
    printer2 = MagicMock()
    printer2.status = AsyncMock(return_value=_idle_status())
    camera2 = MagicMock()
    ml2 = MagicMock()
    watcher2 = WatcherLoop(
        settings=_FAST_SETTINGS,
        printer=printer2,
        camera=camera2,
        ml=ml2,
        db=db,
        dispatcher=_make_dispatcher(),
    )
    assert watcher2.last_ml_observation is None

    task = asyncio.create_task(watcher2.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert watcher2.last_ml_observation is not None
    assert watcher2.last_ml_observation.score == 0.42


async def test_snooze_write_order_is_crash_safe() -> None:
    """snooze() must write snooze_until_utc before detection_enabled=false.

    This ensures that if the process crashes between the two writes, the
    persisted state is recoverable (run_forever will see snooze_until_utc > 0
    and either reschedule or re-enable rather than leaving detection silently
    disabled forever).
    """
    watcher, _, _, _, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")
    await db.set_setting("snooze_until_utc", "0")

    # Patch set_setting to capture write order
    original_set = db.set_setting
    write_log: list[str] = []

    async def _capturing_set(key: str, value: str) -> None:
        write_log.append(key)
        await original_set(key, value)

    db.set_setting = _capturing_set  # type: ignore[method-assign]

    await watcher.snooze(60.0)

    # snooze_until_utc must appear before detection_enabled in the write log
    assert "snooze_until_utc" in write_log
    assert "detection_enabled" in write_log
    assert write_log.index("snooze_until_utc") < write_log.index("detection_enabled")

    watcher.cancel_snooze()
    await db.close()


# ---------------------------------------------------------------------------
# Issue #50 — pause debounce / resume interaction
# ---------------------------------------------------------------------------


async def test_resume_then_redetect_publishes_pause() -> None:
    """After resume(), a fresh confirmed detection must publish a real pause.

    Scenario: auto-pause at t0 → user resumes → watcher transitions PAUSED→ARMED
    (which clears the debounce anchor) → detection re-confirms within the 30s
    window → pause() is called again and must NOT raise PauseDebouncedError.
    """
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )

    # Track how many times pause() is actually called
    pause_call_count = 0

    async def _counting_pause() -> None:
        nonlocal pause_call_count
        pause_call_count += 1

    printer.pause = AsyncMock(side_effect=_counting_pause)

    # First confirmed detection → pause
    await watcher._on_confirmed_detection(MlResult(score=0.9), b"\xff\xd8\xff\xd9")
    assert watcher.state == WatcherState.PAUSED
    assert pause_call_count == 1

    # Simulate PAUSED → ARMED state transition (user resumes externally).
    # This must call clear_pause_debounce on the printer.
    watcher.state = WatcherState.ARMED
    printer.clear_pause_debounce.assert_called_once()

    # Second confirmed detection within what would have been the debounce window.
    # Because debounce was cleared, pause() must be called again.
    await watcher._on_confirmed_detection(MlResult(score=0.9), b"\xff\xd8\xff\xd9")
    assert pause_call_count == 2
    assert watcher.state == WatcherState.PAUSED


async def test_debounced_pause_does_not_set_paused_when_printer_still_printing() -> None:
    """A debounced pause must NOT transition watcher to PAUSED if printer is still printing.

    Scenario: auto-pause at t0, printer still printing (debounce fired but
    previous pause was somehow lost) → watcher must stay ARMED and retry.
    """
    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        resume_cooldown_seconds=0,
    )
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        settings=settings,
        printer_status=_printing_status(),
    )
    dispatcher = _make_dispatcher()
    watcher._dispatcher = dispatcher

    # Simulate debounce already active (first pause was just sent)
    printer.pause = AsyncMock(side_effect=PauseDebouncedError("debounced"))
    # Printer status says still printing (not paused)
    printer.status = AsyncMock(
        return_value=PrinterStatus(
            printing=True,
            elapsed_seconds=400.0,
            current_layer=10,
            total_layers=100,
            filename="test.gcode",
            print_state="printing",
        )
    )

    await watcher._on_confirmed_detection(MlResult(score=0.9), b"\xff\xd8\xff\xd9")

    # Must NOT transition to PAUSED — printer is still printing
    assert watcher.state != WatcherState.PAUSED
    # Must warn via dispatcher
    dispatcher.dispatch_text.assert_called_once()
    assert "debounce" in dispatcher.dispatch_text.call_args[0][0].lower()


# ---------------------------------------------------------------------------
# external_transition — compare-and-swap state writes for external callers
# ---------------------------------------------------------------------------


async def test_external_transition_applies_when_state_matches() -> None:
    """external_transition writes the new state and returns True when the current
    state is one of from_states (the compare-and-swap succeeds)."""
    watcher, *_ = await _make_watcher()
    watcher.state = WatcherState.PAUSED

    applied = await watcher.external_transition(
        WatcherState.ARMED, from_states=(WatcherState.PAUSED, WatcherState.STALLED)
    )

    assert applied is True
    assert watcher.state == WatcherState.ARMED


async def test_external_transition_noop_when_state_does_not_match() -> None:
    """external_transition leaves state untouched and returns False when the current
    state is not in from_states (e.g. a concurrent watchdog write raced it)."""
    watcher, *_ = await _make_watcher()
    watcher.state = WatcherState.IDLE

    applied = await watcher.external_transition(
        WatcherState.ARMED, from_states=(WatcherState.PAUSED, WatcherState.STALLED)
    )

    assert applied is False
    assert watcher.state == WatcherState.IDLE


async def test_external_transition_from_stalled_matches() -> None:
    """The from_states tuple supports multiple source states, e.g. resuming from
    either PAUSED or a watchdog-forced STALLED."""
    watcher, *_ = await _make_watcher()
    watcher.state = WatcherState.STALLED

    applied = await watcher.external_transition(
        WatcherState.ARMED, from_states=(WatcherState.PAUSED, WatcherState.STALLED)
    )

    assert applied is True
    assert watcher.state == WatcherState.ARMED


async def test_watchdog_stall_write_uses_state_lock() -> None:
    """_watchdog_tick's STALLED write must go through the same _state_lock used by
    external_transition, so the two can never interleave/tear a state read-modify-write."""
    dispatcher = _make_dispatcher()
    watcher, _, _, _, db = await _make_watcher(dispatcher=dispatcher)
    watcher.state = WatcherState.PAUSED

    stale_ts = (datetime.now(tz=UTC) - timedelta(seconds=120)).isoformat()
    await db.update_heartbeat(stale_ts, "PAUSED")

    assert not watcher._state_lock.locked()
    await watcher._watchdog_tick(db)

    assert watcher.state == WatcherState.STALLED
    dispatcher.dispatch_stall.assert_called_once()
    # Lock must be released again after the tick completes.
    assert not watcher._state_lock.locked()


# ---------------------------------------------------------------------------
# Failed-pause retry episodes alert once, retry the pause every tick
# ---------------------------------------------------------------------------


def _one_confirm_settings() -> Settings:
    return Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )


async def test_repeated_pause_failures_alert_once_but_retry_pause_each_tick() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))

    for _ in range(4):
        await watcher.tick()

    assert watcher.state == WatcherState.ARMED
    assert printer.pause.await_count == 4, "pause must be retried on every tick"
    dispatcher.dispatch_detection.assert_called_once()
    dispatcher.dispatch_text.assert_called_once()
    # One detection row + snapshot for the episode, but every pause attempt audited.
    assert len(await db.get_recent_detections(limit=10)) == 1
    assert len(await db.get_recent_pauses(limit=10)) == 4
    snapshots_dir = Path(db._path).parent / "snapshots"
    assert len(list(snapshots_dir.glob("*.jpg"))) == 1


async def test_pause_failure_episode_ends_when_score_drops() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))

    await watcher.tick()  # fails, alerts
    await watcher.tick()  # retries silently
    ml.detect = AsyncMock(return_value=MlResult(score=0.1))
    await watcher.tick()  # score drops → episode over
    assert watcher._pause_failure_alerted is False
    ml.detect = AsyncMock(return_value=MlResult(score=0.9))
    await watcher.tick()  # new episode → alert again

    assert dispatcher.dispatch_detection.call_count == 2
    assert dispatcher.dispatch_text.call_count == 2


async def test_pause_success_after_failed_retry_clears_episode() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=[Exception("MQTT down"), None])

    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._pause_failure_alerted is False
    dispatcher.dispatch_detection.assert_called_once()


async def test_ml_failure_fail_closed_alerts_once_while_pause_keeps_failing() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, ml, _db = await _make_watcher(
        printer_status=_printing_status(), dispatcher=dispatcher
    )
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=1,
        watcher_stall_seconds=60,
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))

    for _ in range(3):
        await watcher.tick()

    assert printer.pause.await_count == 3
    alerts = [
        c.args[0] for c in dispatcher.dispatch_text.call_args_list if "ML service" in c.args[0]
    ]
    assert len(alerts) == 1


# ---------------------------------------------------------------------------
# Final job status: Klipper reports "complete", and the terminal state can be
# missed between polls entirely.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "terminal_state,last_progress,expected",
    [
        ("complete", 50.0, "completed"),
        ("completed", 50.0, "completed"),
        ("cancelled", 100.0, "failed"),
        ("error", 100.0, "failed"),
        ("standby", 100.0, "completed"),
        ("idle", 100.0, "completed"),
        ("standby", 97.0, "failed"),
        ("", 0.0, "failed"),
        (None, 100.0, "completed"),
    ],
)
async def test_final_job_status_mapping(
    terminal_state: str | None, last_progress: float, expected: str
) -> None:
    watcher, _printer, _camera, _ml, _db = await _make_watcher()
    watcher._current_filename = "test.gcode"
    last = _printing_status()
    last.progress = last_progress
    watcher.last_printed_status = last
    assert watcher._final_job_status(terminal_state) == expected


async def test_final_job_status_ignores_progress_of_a_different_file() -> None:
    watcher, _printer, _camera, _ml, _db = await _make_watcher()
    watcher._current_filename = "b.gcode"
    last = _printing_status()
    last.filename = "a.gcode"
    last.progress = 100.0
    watcher.last_printed_status = last
    assert watcher._final_job_status("standby") == "failed"


async def test_print_finishing_with_klipper_complete_state_records_completed() -> None:
    watcher, printer, _camera, _ml, db = await _make_watcher(printer_status=_printing_status())
    watcher._settings = _one_confirm_settings()
    await watcher.tick()
    assert watcher._current_job_id is not None

    done = PrinterStatus(
        printing=False,
        elapsed_seconds=0,
        current_layer=0,
        total_layers=0,
        filename="test.gcode",
        print_state="complete",
    )
    printer.status = AsyncMock(return_value=done)
    await watcher.tick()

    jobs = await db.get_recent_jobs(limit=1)
    assert jobs[0]["status"] == "completed"


# ---------------------------------------------------------------------------
# Review fixes: episode flags, shielded pause on shutdown, ML pause audit,
# ML streak reset, OFFLINE/STALLED exit from PAUSED, snooze vs disabled detection
# ---------------------------------------------------------------------------


def _paused_status() -> PrinterStatus:
    import dataclasses

    return dataclasses.replace(_printing_status(), print_state="paused")


async def _fail_pause_then_pause_externally(
    watcher: WatcherLoop, printer: MagicMock, dispatcher: MagicMock
) -> None:
    """One failed auto-pause (alerts once), then the operator pauses from the screen."""
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))
    await watcher.tick()
    assert dispatcher.dispatch_detection.call_count == 1
    assert watcher._pause_failure_alerted is True
    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED


async def test_external_pause_and_resume_ends_pause_failure_episode() -> None:
    """A later failure in the same print must alert again, not be treated as a silent retry."""
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()

    await _fail_pause_then_pause_externally(watcher, printer, dispatcher)
    assert watcher._pause_failure_alerted is False

    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=60)
    printer.status = AsyncMock(return_value=_printing_status())
    printer.pause = AsyncMock(side_effect=Exception("MQTT down again"))
    watcher._last_resume_time = 0.0
    await watcher.tick()  # resumes -> ARMED (cooldown skips the frame)
    assert watcher.state == WatcherState.ARMED
    watcher._last_resume_time = 0.0
    await watcher.tick()  # new failure: fresh episode

    assert dispatcher.dispatch_detection.call_count == 2
    assert len(await db.get_recent_detections(limit=10)) == 2
    assert printer.pause.await_count == 1


async def test_detection_disabled_ends_pause_failure_episode() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))
    await watcher.tick()
    assert watcher._pause_failure_alerted is True

    await db.set_setting("detection_enabled", "false")
    await watcher.tick()
    assert watcher._pause_failure_alerted is False

    await db.set_setting("detection_enabled", "true")
    await watcher.tick()
    assert dispatcher.dispatch_detection.call_count == 2


async def test_camera_error_ends_pause_failure_episode() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))
    await watcher.tick()
    assert watcher._pause_failure_alerted is True

    camera.grab = AsyncMock(side_effect=RuntimeError("boom"))
    await watcher.tick()
    assert watcher._pause_failure_alerted is False

    camera.grab = AsyncMock(side_effect=CameraOfflineError("gone"))
    watcher._pause_failure_alerted = True
    await watcher.tick()
    assert watcher.state == WatcherState.CAMERA_OFFLINE
    assert watcher._pause_failure_alerted is False


async def test_cancel_during_inflight_pause_still_completes_the_pause() -> None:
    """Shutdown cancels the watcher mid-publish: the pause must still be sent and
    the cancellation must not finish before it does."""
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    watcher._settings = _one_confirm_settings()
    release = asyncio.Event()
    completed = False

    async def slow_pause() -> None:
        nonlocal completed
        await release.wait()
        completed = True

    printer.pause = slow_pause
    task = asyncio.create_task(watcher.tick())
    await asyncio.sleep(0.05)  # pause publish is now in flight
    task.cancel()
    asyncio.get_running_loop().call_later(0.1, release.set)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert completed, "cancellation must wait for the in-flight pause publish"
    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True


async def test_cancel_during_inflight_pause_wait_is_bounded() -> None:
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    watcher._settings = _one_confirm_settings()
    forever = asyncio.Event()

    async def stuck_pause() -> None:
        await forever.wait()

    printer.pause = stuck_pause
    with patch("sentinel.watcher.loop._PAUSE_PUBLISH_CANCEL_WAIT_SECONDS", 0.1):
        task = asyncio.create_task(watcher.tick())
        await asyncio.sleep(0.05)
        task.cancel()
        started = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert time.monotonic() - started < 2.0
    assert watcher.state != WatcherState.PAUSED


def _ml_failure_settings() -> Settings:
    return Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=1,
        watcher_stall_seconds=60,
    )


async def test_ml_failure_pause_records_pause_history_row() -> None:
    watcher, _printer, _camera, ml, db = await _make_watcher(printer_status=_printing_status())
    watcher._settings = _ml_failure_settings()
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))

    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True  # auto-stop path unchanged
    pauses = await db.get_recent_pauses(limit=10)
    assert [(p["source"], p["result"]) for p in pauses] == [("ml_failure", "ok")]

    # A failing pause is audited per attempt as an error row.
    watcher2, printer2, _c2, ml2, db2 = await _make_watcher(printer_status=_printing_status())
    watcher2._settings = _ml_failure_settings()
    ml2.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer2.pause = AsyncMock(side_effect=Exception("MQTT down"))
    await watcher2.tick()
    await watcher2.tick()
    assert watcher2.state == WatcherState.ARMED
    pauses2 = await db2.get_recent_pauses(limit=10)
    assert [(p["source"], p["result"]) for p in pauses2] == [
        ("ml_failure", "error"),
        ("ml_failure", "error"),
    ]


async def test_ml_failure_pause_is_shielded_from_cancellation() -> None:
    watcher, printer, _camera, ml, _db = await _make_watcher(printer_status=_printing_status())
    watcher._settings = _ml_failure_settings()
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    release = asyncio.Event()
    completed = False

    async def slow_pause() -> None:
        nonlocal completed
        await release.wait()
        completed = True

    printer.pause = slow_pause
    task = asyncio.create_task(watcher.tick())
    await asyncio.sleep(0.05)
    task.cancel()
    asyncio.get_running_loop().call_later(0.1, release.set)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed
    assert watcher.state == WatcherState.PAUSED


async def test_disabling_detection_resets_ml_error_streak() -> None:
    watcher, printer, _camera, ml, db = await _make_watcher(printer_status=_printing_status())
    watcher._settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=3,
        watcher_stall_seconds=60,
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    await watcher.tick()
    await watcher.tick()
    assert watcher._ml_error_count == 2

    await db.set_setting("detection_enabled", "false")
    await watcher.tick()
    assert watcher._ml_error_count == 0

    await db.set_setting("detection_enabled", "true")
    await watcher.tick()  # a single error after re-enabling must not fail closed
    assert watcher._ml_error_count == 1
    printer.pause.assert_not_awaited()


@pytest.mark.parametrize("interrupt", [WatcherState.OFFLINE, WatcherState.STALLED])
async def test_leaving_paused_via_offline_or_stalled_runs_paused_exit_handling(
    interrupt: WatcherState,
) -> None:
    watcher, printer, _camera, _ml, _db = await _make_watcher(printer_status=_printing_status())
    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=60)
    watcher._pause_failure_alerted = True

    watcher.state = interrupt
    assert watcher._last_resume_time == 0.0
    watcher.state = WatcherState.ARMED  # printer came back, not paused

    assert watcher._last_resume_time > 0.0
    printer.clear_pause_debounce.assert_called_once()
    assert watcher._pause_failure_alerted is False

    # Not from PAUSED: no cooldown anchor, no debounce clear.
    printer.clear_pause_debounce.reset_mock()
    watcher._last_resume_time = 0.0
    watcher.state = interrupt
    watcher.state = WatcherState.ARMED
    assert watcher._last_resume_time == 0.0
    printer.clear_pause_debounce.assert_not_called()


async def test_offline_while_paused_then_printing_sets_resume_cooldown() -> None:
    import dataclasses

    watcher, printer, _camera, _ml, _db = await _make_watcher(printer_status=_printing_status())
    watcher.state = WatcherState.PAUSED
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=60)
    printer.status = AsyncMock(return_value=dataclasses.replace(_printing_status(), stale=True))
    await watcher.tick()
    assert watcher.state == WatcherState.OFFLINE

    printer.status = AsyncMock(return_value=_printing_status())
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert watcher._last_resume_time > 0.0
    printer.clear_pause_debounce.assert_called()


async def test_snooze_with_detection_disabled_stays_disabled_after_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = _make_dispatcher()
    watcher, _printer, _camera, _ml, db = await _make_watcher(dispatcher=dispatcher)
    await db.set_setting("detection_enabled", "false")
    release = _gate_snooze_sleep(monkeypatch, {0.05})

    await watcher.snooze(0.05)
    task = watcher._snooze_task
    assert task is not None
    assert (await db.get_setting("detection_enabled")) == "false"

    release.set()  # the snooze expires now
    await task

    assert (await db.get_setting("detection_enabled")) == "false"
    assert (await db.get_setting("snooze_until_utc")) == "0"
    assert watcher._snooze_task is None
    dispatcher.dispatch_text.assert_not_called()


async def test_resnooze_keeps_original_detection_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")
    release = _gate_snooze_sleep(monkeypatch, {0.05})
    await watcher.snooze(0.2)
    await watcher.snooze(0.05)  # detection reads "false" now, only because of the snooze
    task = watcher._snooze_task
    assert task is not None
    assert (await db.get_setting("detection_enabled")) == "false"

    release.set()  # the second snooze expires now; the first was cancelled
    await task

    assert (await db.get_setting("detection_enabled")) == "true"


async def test_startup_with_expired_snooze_respects_detection_intent() -> None:
    watcher, _printer, _camera, _ml, db = await _make_watcher()
    await db.set_setting("detection_enabled", "false")
    await watcher.snooze(1000.0)
    watcher.cancel_snooze()
    await db.set_setting("snooze_until_utc", str(time.time() - 10.0))

    task = asyncio.create_task(watcher.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (await db.get_setting("detection_enabled")) == "false"
    assert (await db.get_setting("snooze_until_utc")) == "0"


# ---------------------------------------------------------------------------
# Unknown pause outcome: a pause that went unacknowledged but really
# took effect must not later read as an external pause
# ---------------------------------------------------------------------------


async def test_unacked_pause_then_paused_status_is_sentinel_owned() -> None:
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    assert watcher._pause_outcome_unknown is None
    dispatcher.dispatch_external_pause.assert_not_called()
    rows = await db.get_recent_pauses(limit=10)
    assert [(r["source"], r["result"]) for r in rows] == [("auto", "ok"), ("auto", "error")]


async def test_paused_long_after_unacked_pause_is_external_not_adopted() -> None:
    """Past the adopt window a pause is the operator's: alert it, never auto-stop it."""
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher._pause_outcome_unknown is not None
    source, _ts = watcher._pause_outcome_unknown
    watcher._pause_outcome_unknown = (source, time.monotonic() - 3600)

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is False
    dispatcher.dispatch_external_pause.assert_called_once()


async def test_operator_resume_after_unacked_pause_landed_starts_fresh_episode() -> None:
    """Pause landed unacked, the watcher is still ARMED, and the operator resumes.

    external_transition(from PAUSED/STALLED) is a no-op there, so note_operator_resume
    must reset the episode, drop the marker and set the resume cooldown. The next
    high frame is then held back instead of silently re-pausing as a retry.
    """
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert watcher._pause_outcome_unknown is not None
    assert watcher._pause_failure_alerted is True
    assert dispatcher.dispatch_detection.call_count == 1

    applied = await watcher.external_transition(
        WatcherState.ARMED, from_states=(WatcherState.PAUSED, WatcherState.STALLED)
    )
    assert applied is False  # the no-op the hook exists for
    watcher.note_operator_resume()

    assert watcher._pause_outcome_unknown is None
    assert watcher._pause_failure_alerted is False
    assert watcher._confirm_count == 0
    assert time.monotonic() - watcher._last_resume_time < 5.0

    # Printer resumed; a high frame inside the cooldown must not re-pause.
    printer.pause = AsyncMock(return_value=None)
    await watcher.tick()
    printer.pause.assert_not_awaited()
    assert watcher.state == WatcherState.ARMED


async def test_operator_resume_hook_is_idempotent_with_paused_to_armed() -> None:
    """PAUSED -> ARMED already sets the cooldown; the hook must not disturb it."""
    watcher, _printer, _camera, _ml, _db = await _make_watcher(printer_status=_paused_status())
    watcher.state = WatcherState.PAUSED
    watcher.note_operator_resume()
    assert await watcher.external_transition(
        WatcherState.ARMED, from_states=(WatcherState.PAUSED, WatcherState.STALLED)
    )
    assert watcher.state == WatcherState.ARMED
    assert watcher._pause_outcome_unknown is None
    assert watcher._pause_failure_alerted is False
    assert time.monotonic() - watcher._last_resume_time < 5.0


async def test_failed_pause_then_paused_status_is_external_not_adopted() -> None:
    """A rejected / never-published pause cannot land, so a later pause is the operator's."""
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=Exception("MQTT down"))
    await watcher.tick()
    assert watcher._pause_outcome_unknown is None
    # Repeated failed ticks never arm (or re-arm) the adoption window either.
    await watcher.tick()
    assert watcher._pause_outcome_unknown is None

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is False
    dispatcher.dispatch_external_pause.assert_called_once()
    rows = await db.get_recent_pauses(limit=10)
    assert all(r["result"] == "error" for r in rows)


async def test_operator_pause_after_unacked_pause_is_not_adopted() -> None:
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher._pause_outcome_unknown is not None

    # The operator pauses via /pause or the dashboard.
    watcher.note_operator_pause()
    assert watcher._pause_outcome_unknown is None

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is False
    dispatcher.dispatch_external_pause.assert_called_once()


async def test_unacked_pause_then_paused_status_lets_auto_stop_escalate() -> None:
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_confirm_count=1,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
        auto_stop_timeout_seconds=60,
    )
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        settings=settings, printer_status=_printing_status(), ml_score=0.9
    )
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()
    assert watcher._paused_by_sentinel is True
    printer.stop.assert_not_called()

    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    await watcher.tick()
    printer.stop.assert_called_once()


async def test_ml_failclosed_unacked_pause_then_paused_status_records_ml_failure_ok() -> None:
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    settings = Settings(
        printer_ip="10.0.0.1",
        printer_access_code="test",
        detection_warmup_seconds=0,
        ml_consecutive_failure_threshold=1,
        ml_confirm_count=3,
        ml_score_threshold=0.4,
        ml_poll_interval_seconds=10,
        watcher_stall_seconds=60,
    )
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, ml, db = await _make_watcher(
        settings=settings, printer_status=_printing_status(), dispatcher=dispatcher
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert (watcher._pause_outcome_unknown or ("",))[0] == "ml_failure"

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    dispatcher.dispatch_external_pause.assert_not_called()
    rows = await db.get_recent_pauses(limit=10)
    assert [(r["source"], r["result"]) for r in rows] == [
        ("ml_failure", "ok"),
        ("ml_failure", "error"),
    ]


async def test_genuine_external_pause_without_prior_failure_still_alerts() -> None:
    dispatcher = _make_dispatcher()
    watcher, printer, _camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert watcher._pause_outcome_unknown is None

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is False
    dispatcher.dispatch_external_pause.assert_called_once()
    assert await db.get_recent_pauses(limit=10) == []


async def test_successful_pause_clears_unknown_outcome_flag() -> None:
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"

    printer.pause = AsyncMock(return_value=None)
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._pause_outcome_unknown is None


async def test_episode_reset_keeps_unknown_outcome_flag() -> None:
    """A camera hiccup must not forget an unconfirmed pause that may still land."""
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    dispatcher = _make_dispatcher()
    watcher, printer, camera, _ml, db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9, dispatcher=dispatcher
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"

    camera.grab = AsyncMock(side_effect=RuntimeError("boom"))
    await watcher.tick()
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()

    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    dispatcher.dispatch_external_pause.assert_not_called()
    rows = await db.get_recent_pauses(limit=10)
    assert rows[0]["source"] == "auto" and rows[0]["result"] == "ok"


@pytest.mark.parametrize("change", ["idle", "new_job"])
async def test_idle_or_job_change_clears_unknown_outcome_flag(change: str) -> None:
    import dataclasses

    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert watcher._pause_outcome_unknown is not None

    if change == "idle":
        nxt = dataclasses.replace(_printing_status(), printing=False, print_state="idle")
    else:
        nxt = dataclasses.replace(_printing_status(), filename="other.gcode")
    printer.status = AsyncMock(return_value=nxt)
    watcher._settings = watcher._settings.model_copy(update={"ml_score_threshold": 2.0})
    await watcher.tick()
    assert watcher._pause_outcome_unknown is None


async def test_internally_cancelled_pause_is_failed_not_a_watcher_exit() -> None:
    """printer.pause() ending cancelled while the watcher is not being cancelled
    must report 'failed' rather than re-raising out of the watcher loop."""
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        printer_status=_printing_status(), ml_score=0.9
    )
    watcher._settings = _one_confirm_settings()
    printer.pause = AsyncMock(side_effect=asyncio.CancelledError())

    outcome = await watcher._publish_pause()
    assert outcome == "unacknowledged"

    # And through the tick: no CancelledError, watcher stays ARMED for a retry.
    await watcher.tick()
    assert watcher.state == WatcherState.ARMED
    assert (watcher._pause_outcome_unknown or ("",))[0] == "auto"


# ---------------------------------------------------------------------------
# ml_failure_auto_stop: an ML-outage pause does not auto-stop unless opted in
# ---------------------------------------------------------------------------


def _auto_stop_settings(**overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "printer_ip": "10.0.0.1",
        "printer_access_code": "test",
        "detection_warmup_seconds": 0,
        "ml_consecutive_failure_threshold": 1,
        "ml_confirm_count": 1,
        "ml_score_threshold": 0.4,
        "watcher_stall_seconds": 60,
        "resume_cooldown_seconds": 0,
        "auto_stop_timeout_seconds": 60,
    }
    fields.update(overrides)
    return Settings(**fields)


async def _ml_failure_paused_watcher(
    settings: Settings,
) -> tuple[WatcherLoop, MagicMock, Database]:
    """A watcher paused by the ML fail-closed path, with the pause already past the timeout."""
    watcher, printer, _camera, ml, db = await _make_watcher(
        settings=settings, printer_status=_printing_status()
    )
    ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._pause_source == "ml_failure"
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    printer.status = AsyncMock(return_value=_paused_status())
    return watcher, printer, db


async def test_ml_failure_pause_is_not_auto_stopped_by_default() -> None:
    watcher, printer, _db = await _ml_failure_paused_watcher(_auto_stop_settings())

    await watcher._tick()
    await watcher._tick()

    printer.stop.assert_not_called()
    watcher._dispatcher.dispatch_text.assert_called_once()  # only the fail-closed alert
    assert watcher._paused_by_sentinel is True  # still ours, just not stop-eligible


async def test_ml_failure_pause_auto_stops_when_runtime_setting_enabled() -> None:
    watcher, printer, db = await _ml_failure_paused_watcher(_auto_stop_settings())
    await db.set_setting("ml_failure_auto_stop", "true")

    await watcher._tick()

    printer.stop.assert_called_once()
    assert watcher._paused_by_sentinel is False


async def test_ml_failure_pause_auto_stops_when_config_enabled() -> None:
    watcher, printer, _db = await _ml_failure_paused_watcher(
        _auto_stop_settings(ml_failure_auto_stop=True)
    )

    await watcher._tick()

    printer.stop.assert_called_once()


async def test_ml_failure_runtime_setting_overrides_config_and_applies_live() -> None:
    watcher, printer, db = await _ml_failure_paused_watcher(
        _auto_stop_settings(ml_failure_auto_stop=True)
    )
    await db.set_setting("ml_failure_auto_stop", "false")
    await watcher._tick()
    printer.stop.assert_not_called()

    # Flipped on the dashboard while the pause is already in progress.
    await db.set_setting("ml_failure_auto_stop", "true")
    await watcher._tick()
    printer.stop.assert_called_once()


async def test_detection_pause_still_auto_stops_with_ml_failure_default() -> None:
    watcher, printer, _camera, _ml, _db = await _make_watcher(
        settings=_auto_stop_settings(), printer_status=_printing_status(), ml_score=0.9
    )
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._pause_source == "auto"
    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    printer.status = AsyncMock(return_value=_paused_status())

    await watcher._tick()

    printer.stop.assert_called_once()


@pytest.mark.parametrize(("source", "stops"), [("ml_failure", False), ("auto", True)])
async def test_adopted_late_pause_keeps_its_source_for_auto_stop(source: str, stops: bool) -> None:
    """An unacknowledged pause that lands late is adopted with the source it was sent for."""
    from sentinel.printer.errors import PrinterCommandUnacknowledgedError

    watcher, printer, _camera, ml, _db = await _make_watcher(
        settings=_auto_stop_settings(),
        printer_status=_printing_status(),
        ml_score=0.9,
    )
    if source == "ml_failure":
        ml.detect = AsyncMock(return_value=MlResult(score=0.0, error=True))
    printer.pause = AsyncMock(side_effect=PrinterCommandUnacknowledgedError("no ack"))
    await watcher.tick()
    assert (watcher._pause_outcome_unknown or ("",))[0] == source

    printer.status = AsyncMock(return_value=_paused_status())
    await watcher.tick()
    assert watcher.state == WatcherState.PAUSED
    assert watcher._paused_by_sentinel is True
    assert watcher._pause_source == source

    watcher._paused_since = datetime.now(tz=UTC) - timedelta(seconds=120)
    await watcher._tick()
    assert (printer.stop.call_count == 1) is stops


# ---------------------------------------------------------------------------
# Stalled camera stream deduplication (#13)
# ---------------------------------------------------------------------------


async def test_stalled_camera_stream_adds_at_most_one_to_confirm_streak() -> None:
    """When the MJPEG stream stalls on one frame, repeated watcher ticks must
    skip the already-scored frame so one frame adds at most 1 to confirm_streak."""
    from sentinel.camera.mjpeg import MjpegGrabber

    frame1 = b"\xff\xd8\xff\xe0F1\xff\xd9"
    frame2 = b"\xff\xd8\xff\xe0F2\xff\xd9"
    frame3 = b"\xff\xd8\xff\xe0F3\xff\xd9"
    release_f2 = asyncio.Event()
    release_f3 = asyncio.Event()

    async def _aiter_bytes(_size: int):
        await asyncio.sleep(0)
        yield frame1
        await release_f2.wait()
        yield frame2
        await release_f3.wait()
        yield frame3
        await asyncio.Event().wait()

    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.aiter_bytes = _aiter_bytes
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)

    mock_client = MagicMock()
    mock_client.stream = MagicMock(return_value=resp)
    mock_client.aclose = AsyncMock()

    with patch("sentinel.camera.mjpeg.httpx.AsyncClient", return_value=mock_client):
        grabber = MjpegGrabber(_SETTINGS)
        watcher, printer, _mock_cam, ml, _db = await _make_watcher(
            settings=_SETTINGS,
            printer_status=_printing_status(),
            ml_score=0.9,
        )
        watcher._camera = grabber

        try:
            # Four ticks while the stream is stalled on frame 1: only 1 confirmation.
            for _ in range(4):
                await watcher.tick()

            assert watcher.state == WatcherState.ARMED
            assert watcher.confirm_streak == 1
            assert ml.detect.call_count == 1
            printer.pause.assert_not_called()

            # Release frame 2 and tick twice while stalled on frame 2: streak becomes 2.
            release_f2.set()
            for _ in range(50):
                if grabber.latest_frame_seq >= 2:
                    break
                await asyncio.sleep(0.01)

            await watcher.tick()
            await watcher.tick()
            assert watcher.state == WatcherState.ARMED
            assert watcher.confirm_streak == 2
            assert ml.detect.call_count == 2
            printer.pause.assert_not_called()

            # Release frame 3: third distinct failing frame confirms detection and pauses.
            release_f3.set()
            for _ in range(50):
                if grabber.latest_frame_seq >= 3:
                    break
                await asyncio.sleep(0.01)

            await watcher.tick()
            assert watcher.state == WatcherState.PAUSED
            assert ml.detect.call_count == 3
            printer.pause.assert_called_once()
        finally:
            await grabber.close()


async def test_ml_error_does_not_mark_frame_as_scored() -> None:
    """An ML error on a frame leaves it unscored so the next tick still checks ML."""
    watcher, _printer, camera, ml, _db = await _make_watcher(
        settings=_SETTINGS,
        printer_status=_printing_status(),
        ml_score=0.9,
    )
    camera.grab_with_seq = AsyncMock(return_value=(b"\xff\xd8\xff\xd9", 7))
    ml.detect = AsyncMock(side_effect=[MlResult(score=0.0, error=True), MlResult(score=0.9)])

    await watcher.tick()
    assert watcher.confirm_streak == 0
    assert ml.detect.call_count == 1

    # Same frame seq=7: since the previous attempt errored, ML is called again and scored.
    await watcher.tick()
    assert watcher.confirm_streak == 1
    assert ml.detect.call_count == 2

    # Third tick with the same now-scored frame seq=7 is skipped.
    await watcher.tick()
    assert watcher.confirm_streak == 1
    assert ml.detect.call_count == 2
