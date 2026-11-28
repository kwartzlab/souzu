"""Tests for souzu.status_board."""

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from anyio import Path as AsyncPath
from pytest_mock import MockerFixture

from souzu.bambu.discovery import BambuDevice
from souzu.bambu.mqtt import BambuMqttConnection
from souzu.job_tracking import JobState, PrinterState, PrintJob, round_eta
from souzu.slack.client import SlackApiError, SlackClient
from souzu.status_board import StatusBoard

TZ = ZoneInfo("America/Toronto")


def _device(name: str) -> BambuDevice:
    return BambuDevice(
        device_id=f"ID_{name}",
        device_name=name,
        ip_address="192.168.1.100",
        filename_prefix=name,
    )


def _job(eta: datetime | None = None, state: JobState = JobState.RUNNING) -> PrintJob:
    return PrintJob(duration=timedelta(hours=1), eta=eta, state=state)


def _state(job: PrintJob | None = None, *, connected: bool = True) -> PrinterState:
    connection = MagicMock(spec=BambuMqttConnection)
    connection.connected = connected
    return PrinterState(job, connection=connection)


def _in(delta: timedelta) -> datetime:
    return datetime.now(tz=TZ) + delta


def _token(eta: datetime) -> str:
    """The Slack date token timestamp for an ETA after rounding."""
    return f"<!date^{int(round_eta(eta)[0].timestamp())}^"


def _texts(blocks: list[dict[str, Any]]) -> list[str]:
    texts = []
    for block in blocks:
        if "text" in block:
            texts.append(block["text"]["text"])
        for element in block.get("elements", []):
            texts.append(element["text"])
    return texts


async def _wait_for(condition: Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


@pytest.fixture
def config(mocker: MockerFixture) -> MagicMock:
    config = mocker.patch("souzu.status_board.CONFIG")
    config.slack.print_notification_channel = "C_PRINT"
    config.timezone = TZ
    return config


@pytest.fixture
def slack() -> MagicMock:
    slack = MagicMock(spec=SlackClient)
    slack.post_to_channel = AsyncMock(return_value="111.222")
    slack.edit_message = AsyncMock()
    slack.pin_message = AsyncMock()
    return slack


@pytest.fixture
def state_file(tmp_path: Path) -> AsyncPath:
    return AsyncPath(tmp_path / "state" / "status_board.json")


@pytest.fixture
def board(slack: MagicMock, state_file: AsyncPath, config: MagicMock) -> StatusBoard:
    return StatusBoard(slack, state_file, debounce_seconds=0, retry_seconds=0)


class TestRender:
    def test_no_printers(self, board: StatusBoard) -> None:
        text, blocks = board.render()
        assert text == "No printers found yet."
        assert _texts(blocks)[0] == "No printers found yet."

    def test_mixed_states(self, board: StatusBoard) -> None:
        eta = _in(timedelta(hours=2))
        board.register(_device("Charlie"), _state(_job(state=JobState.PAUSED)))
        board.register(_device("alpha"), _state())
        board.register(_device("Bravo"), _state(_job(eta)))

        text, blocks = board.render()

        assert text == "Printer status: 1 of 3 printers available"
        summary, printers, updated = _texts(blocks)
        assert summary == ":large_green_circle: *1 of 3 printers available*"
        alpha, bravo, charlie = printers.split("\n")
        assert alpha == ":white_check_mark: *alpha*: available"
        assert bravo.startswith(":progress_bar: *Bravo*: printing, done around ")
        assert f"{_token(eta)}{{time}}|" in bravo
        assert charlie == ":warning: *Charlie*: paused"
        assert updated.startswith("Updated <!date^")

    def test_one_printer(self, board: StatusBoard) -> None:
        board.register(_device("Alpha"), _state())
        text, _ = board.render()
        assert text == "Printer status: 1 of 1 printer available"

    def test_all_busy_names_earliest_eta(self, board: StatusBoard) -> None:
        soon = _in(timedelta(minutes=40))
        later = _in(timedelta(hours=3))
        board.register(_device("Alpha"), _state(_job(later)))
        board.register(_device("Bravo"), _state(_job(soon)))

        text, blocks = board.render()

        assert text == "Printer status: All printers busy"
        summary = _texts(blocks)[0]
        assert summary.startswith(":red_circle: *All printers busy.* Next one done ")
        assert _token(soon) in summary
        assert _token(later) not in summary

    def test_all_busy_without_eta(self, board: StatusBoard) -> None:
        board.register(_device("Alpha"), _state(_job(state=JobState.PAUSED)))
        board.register(_device("Bravo"), _state(_job(eta=None)))

        _, blocks = board.render()

        summary, printers, _ = _texts(blocks)
        assert summary == ":red_circle: *All printers busy.*"
        assert printers.split("\n")[1] == ":progress_bar: *Bravo*: printing"

    def test_far_eta_shows_day(self, board: StatusBoard) -> None:
        eta = _in(timedelta(hours=10))
        board.register(_device("Alpha"), _state(_job(eta)))

        _, blocks = board.render()

        assert f"{_token(eta)}{{date_short_pretty}} at {{time}}|" in _texts(blocks)[1]

    def test_escapes_names(self, board: StatusBoard) -> None:
        board.register(_device("<A&B>"), _state())
        _, blocks = board.render()
        assert "*&lt;A&amp;B&gt;*" in _texts(blocks)[1]

    def test_offline_printer_is_not_available(self, board: StatusBoard) -> None:
        board.register(_device("Alpha"), _state())
        board.register(_device("Bravo"), _state(connected=False))

        text, blocks = board.render()

        assert text == "Printer status: 1 of 2 printers available"
        assert _texts(blocks)[1].split("\n")[1] == ":electric_plug: *Bravo*: offline"

    def test_offline_overrides_job(self, board: StatusBoard) -> None:
        board.register(
            _device("Alpha"), _state(_job(_in(timedelta(hours=1))), connected=False)
        )
        _, blocks = board.render()
        assert _texts(blocks)[1] == ":electric_plug: *Alpha*: offline"

    def test_no_connection_is_offline(self, board: StatusBoard) -> None:
        board.register(_device("Alpha"), PrinterState())
        _, blocks = board.render()
        assert _texts(blocks)[1] == ":electric_plug: *Alpha*: offline"

    def test_all_offline(self, board: StatusBoard) -> None:
        board.register(_device("Alpha"), _state(connected=False))
        board.register(_device("Bravo"), _state(connected=False))

        text, blocks = board.render()

        assert text == "Printer status: All printers offline"
        assert _texts(blocks)[0] == ":red_circle: *All printers offline.*"

    def test_busy_and_offline_names_eta(self, board: StatusBoard) -> None:
        eta = _in(timedelta(minutes=40))
        board.register(_device("Alpha"), _state(_job(eta)))
        board.register(_device("Bravo"), _state(connected=False))

        text, blocks = board.render()

        assert text == "Printer status: No printers available"
        summary = _texts(blocks)[0]
        assert summary.startswith(":red_circle: *No printers available.* Next one ")
        assert _token(eta) in summary

    def test_reads_state_when_rendering(self, board: StatusBoard) -> None:
        state = _state()
        board.register(_device("Alpha"), state)
        state.current_job = _job(state=JobState.PAUSED)
        _, blocks = board.render()
        assert _texts(blocks)[1] == ":warning: *Alpha*: paused"


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_posts_pins_and_saves(
        self, board: StatusBoard, slack: MagicMock, state_file: AsyncPath
    ) -> None:
        board.start()
        board.register(_device("Alpha"), _state())
        await _wait_for(lambda: slack.pin_message.await_count > 0)
        await board.stop()

        slack.post_to_channel.assert_awaited_once()
        args, kwargs = slack.post_to_channel.call_args
        assert args == ("C_PRINT", "Printer status: 1 of 1 printer available")
        assert "available" in _texts(kwargs["blocks"])[1]
        slack.pin_message.assert_awaited_once_with("C_PRINT", "111.222")
        saved = json.loads(await state_file.read_text())
        assert saved == {"channel": "C_PRINT", "ts": "111.222"}

    @pytest.mark.asyncio
    async def test_edits_saved_message(
        self, board: StatusBoard, slack: MagicMock, state_file: AsyncPath
    ) -> None:
        await state_file.parent.mkdir(parents=True)
        await state_file.write_text(json.dumps({"channel": "C_PRINT", "ts": "9.9"}))

        board.start()
        board.register(_device("Alpha"), _state())
        await _wait_for(lambda: slack.edit_message.await_count > 0)
        await board.stop()

        first_edit = slack.edit_message.call_args_list[0]
        assert first_edit.args[:2] == ("C_PRINT", "9.9")
        assert "available" in _texts(first_edit.kwargs["blocks"])[1]
        slack.post_to_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_coalesces_changes(
        self, slack: MagicMock, state_file: AsyncPath, config: MagicMock
    ) -> None:
        board = StatusBoard(slack, state_file, debounce_seconds=0.1)
        board.start()
        for name in ("Alpha", "Bravo", "Charlie"):
            board.register(_device(name), _state())
        await _wait_for(lambda: slack.pin_message.await_count > 0)
        await asyncio.sleep(0.2)
        await board.stop()

        slack.post_to_channel.assert_awaited_once()
        assert "3 of 3" in slack.post_to_channel.call_args.args[1]

    @pytest.mark.asyncio
    async def test_retries_after_failure(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        slack.post_to_channel.side_effect = [SlackApiError("ratelimited"), "111.222"]

        board.start()
        board.register(_device("Alpha"), _state())
        await _wait_for(lambda: slack.pin_message.await_count > 0)
        await board.stop()

        assert slack.post_to_channel.await_count == 2

    @pytest.mark.asyncio
    async def test_stop_marks_offline(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        board.start()
        board.register(_device("Alpha"), _state())
        await _wait_for(lambda: slack.pin_message.await_count > 0)
        await board.stop()

        args, kwargs = slack.edit_message.call_args
        assert args[:2] == ("C_PRINT", "111.222")
        assert "not running" in args[2]
        assert "not running" in _texts(kwargs["blocks"])[0]

    @pytest.mark.asyncio
    async def test_stop_without_message(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        board.start()
        await board.stop()
        slack.edit_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_corrupt_state_file(
        self, board: StatusBoard, slack: MagicMock, state_file: AsyncPath
    ) -> None:
        await state_file.parent.mkdir(parents=True)
        await state_file.write_text("not json")

        board.start()
        board.register(_device("Alpha"), _state())
        await _wait_for(lambda: slack.pin_message.await_count > 0)
        await board.stop()

        slack.post_to_channel.assert_awaited_once()


class TestPublish:
    @pytest.mark.asyncio
    async def test_skips_unchanged_content(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        board.register(_device("Alpha"), _state())
        await board._publish()
        await board._publish()

        slack.post_to_channel.assert_awaited_once()
        slack.edit_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_edits_changed_content(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        state = _state()
        board.register(_device("Alpha"), state)
        await board._publish()
        state.current_job = _job(state=JobState.PAUSED)
        await board._publish()

        slack.post_to_channel.assert_awaited_once()
        args, kwargs = slack.edit_message.call_args
        assert args[:3] == ("C_PRINT", "111.222", "Printer status: All printers busy")
        assert "paused" in _texts(kwargs["blocks"])[1]

    @pytest.mark.asyncio
    async def test_edits_when_printer_disconnects(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        state = _state()
        board.register(_device("Alpha"), state)
        await board._publish()
        connection = cast(MagicMock, state.connection)
        connection.connected = False
        await board._publish()

        args, kwargs = slack.edit_message.call_args
        assert args[2] == "Printer status: All printers offline"
        assert "offline" in _texts(kwargs["blocks"])[1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error", ["message_not_found", "cant_update_message", "edit_window_closed"]
    )
    async def test_replaces_message_that_cannot_be_edited(
        self, board: StatusBoard, slack: MagicMock, error: str
    ) -> None:
        state = _state()
        board.register(_device("Alpha"), state)
        await board._publish()
        slack.edit_message.side_effect = SlackApiError("gone", error)
        slack.post_to_channel.return_value = "333.444"
        state.current_job = _job(state=JobState.PAUSED)

        await board._publish()

        assert slack.post_to_channel.await_count == 2
        slack.pin_message.assert_awaited_with("C_PRINT", "333.444")

    @pytest.mark.asyncio
    async def test_transient_edit_error_does_not_post(
        self, board: StatusBoard, slack: MagicMock
    ) -> None:
        state = _state()
        board.register(_device("Alpha"), state)
        await board._publish()
        slack.edit_message.side_effect = SlackApiError("slow down", "ratelimited")
        state.current_job = _job(state=JobState.PAUSED)

        with pytest.raises(SlackApiError):
            await board._publish()

        slack.post_to_channel.assert_awaited_once()
        slack.edit_message.side_effect = None
        await board._publish()
        assert slack.edit_message.await_count == 2

    @pytest.mark.asyncio
    async def test_pin_failure_is_not_fatal(
        self, board: StatusBoard, slack: MagicMock, state_file: AsyncPath
    ) -> None:
        slack.pin_message.side_effect = SlackApiError("no scope", "missing_scope")
        board.register(_device("Alpha"), _state())

        await board._publish()

        assert await state_file.exists()

    @pytest.mark.asyncio
    async def test_channel_change_posts_new_message(
        self, board: StatusBoard, slack: MagicMock, config: MagicMock
    ) -> None:
        board.register(_device("Alpha"), _state())
        await board._publish()
        config.slack.print_notification_channel = "C_OTHER"

        await board._publish()

        assert slack.post_to_channel.call_args.args[0] == "C_OTHER"
        slack.edit_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_channel(
        self, board: StatusBoard, slack: MagicMock, config: MagicMock
    ) -> None:
        config.slack.print_notification_channel = None
        board.register(_device("Alpha"), _state())

        await board._publish()

        slack.post_to_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_slack_disabled(
        self, board: StatusBoard, slack: MagicMock, state_file: AsyncPath
    ) -> None:
        slack.post_to_channel.return_value = None
        board.register(_device("Alpha"), _state())

        await board._publish()

        slack.pin_message.assert_not_awaited()
        assert not await state_file.exists()
