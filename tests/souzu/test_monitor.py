import signal
import typing
from asyncio import CancelledError, Event, create_task, wait_for
from collections.abc import Callable, Coroutine
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest
from pytest_mock import MockerFixture

from souzu.bambu.discovery import BambuDevice
from souzu.bambu.mqtt import BambuMqttConnection
from souzu.commands.monitor import inner_loop, monitor, notify_startup
from souzu.slack.client import SlackClient
from souzu.status_board import StatusBoard
from souzu.status_light import StatusLights


@pytest.fixture(autouse=True)
def mock_status_board(mocker: MockerFixture) -> Mock:
    """Replace the status board, which would otherwise start a real task."""
    board = Mock(spec=StatusBoard)
    board.stop = AsyncMock()
    mocker.patch("souzu.commands.monitor.StatusBoard", return_value=board)
    return board


def create_mock_device(
    name: str = "Test Printer", ip: str = "192.168.1.100", device_id: str = "ABCD1234"
) -> BambuDevice:
    """Create a mock BambuDevice for testing."""
    return BambuDevice(
        device_id=device_id,
        device_name=name,
        ip_address=ip,
        filename_prefix=device_id,
    )


def fake_create_task(
    *tasks: Mock,
) -> Callable[[Coroutine[object, object, object]], Mock]:
    """Make a create_task stand-in that closes each coroutine instead of running it.

    It returns the given tasks in order, then new mocks.
    """
    results = iter(tasks)

    def create(coro: Coroutine[object, object, object]) -> Mock:
        coro.close()
        return next(results, Mock())

    return create


@pytest.mark.asyncio
async def test_monitor_signal_handler_triggers_exit(mocker: MockerFixture) -> None:
    """Test that signal handlers correctly trigger the exit event."""
    mock_loop = Mock()

    signal_handlers: dict[
        int, tuple[typing.Callable[..., None], tuple[object, ...]]
    ] = {}

    def mock_add_handler(
        sig: int, handler: typing.Callable[..., None], *args: object
    ) -> None:
        signal_handlers[sig] = (handler, args)

    mock_loop.add_signal_handler.side_effect = mock_add_handler

    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)

    mocker.patch("souzu.commands.monitor.get_running_loop", return_value=mock_loop)
    mock_event_class = mocker.patch("souzu.commands.monitor.Event")
    mock_wait = mocker.patch("souzu.commands.monitor.wait")
    mocker.patch("souzu.commands.monitor.create_task", side_effect=fake_create_task())

    mock_event = Mock()
    mock_event_set = Mock()
    mock_event.set = mock_event_set
    mock_event.wait = AsyncMock()
    mock_event_class.return_value = mock_event

    mock_wait.side_effect = CancelledError()

    await monitor()

    assert signal.SIGINT in signal_handlers
    assert signal.SIGTERM in signal_handlers

    handler, args = signal_handlers[signal.SIGINT]
    handler(*args)

    mock_event_set.assert_called_once()

    assert mock_loop.remove_signal_handler.call_count == 2
    mock_loop.remove_signal_handler.assert_has_calls(
        [call(signal.SIGINT), call(signal.SIGTERM)]
    )


@pytest.mark.asyncio
async def test_monitor_waits_for_first_completed_task(mocker: MockerFixture) -> None:
    """Test that monitor correctly sets up the wait with FIRST_COMPLETED."""
    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)

    mocker.patch("souzu.commands.monitor.get_running_loop")
    mocker.patch("souzu.commands.monitor.Event")
    mock_wait = mocker.patch("souzu.commands.monitor.wait")
    mock_create_task = mocker.patch(
        "souzu.commands.monitor.create_task", side_effect=fake_create_task()
    )
    mock_first_completed = mocker.patch("souzu.commands.monitor.FIRST_COMPLETED")

    mock_wait.side_effect = CancelledError()

    task1, task2 = Mock(), Mock()
    mock_create_task.side_effect = fake_create_task(task1, task2)

    await monitor()

    mock_wait.assert_called_once()
    wait_args, wait_kwargs = mock_wait.call_args

    assert len(wait_args[0]) == 2
    assert task1 in wait_args[0]
    assert task2 in wait_args[0]
    assert wait_kwargs.get("return_when") == mock_first_completed


def _inner_loop_fakes(
    mocker: MockerFixture,
    devices: list[BambuDevice],
    failing_ids: frozenset[str] = frozenset(),
) -> tuple[dict[str, MagicMock], AsyncMock, AsyncMock, Event]:
    """Patch inner_loop's collaborators so that it handles the given devices.

    Connections to devices in failing_ids raise ConnectionError on entry. The
    returned event is set when monitoring starts for the last device.
    """

    async def discover(queue: typing.Any) -> None:  # noqa: ANN401
        for device in devices:
            await queue.put(device)

    connections: dict[str, MagicMock] = {}

    def connect(_tg: object, device: BambuDevice) -> MagicMock:
        connection = MagicMock(spec=BambuMqttConnection)
        if device.device_id in failing_ids:
            connection.__aenter__.side_effect = ConnectionError("Failed to connect")
        else:
            connection.__aenter__.return_value = connection
        connections[device.device_id] = connection
        return connection

    last_device_monitored = Event()

    async def monitor_status(device: BambuDevice, *_args: object) -> None:
        if device is devices[-1]:
            last_device_monitored.set()

    mocker.patch("souzu.commands.monitor.discover_bambu_devices", discover)
    mocker.patch("souzu.commands.monitor.BambuMqttConnection", side_effect=connect)
    mock_log_reports = mocker.patch(
        "souzu.commands.monitor.log_reports", new_callable=AsyncMock
    )
    mock_monitor_status = mocker.patch(
        "souzu.commands.monitor.monitor_printer_status",
        new_callable=AsyncMock,
        side_effect=monitor_status,
    )
    return connections, mock_log_reports, mock_monitor_status, last_device_monitored


async def _run_inner_loop_until(
    done: Event, slack: AsyncMock, board: Mock, lights: Mock
) -> None:
    task = create_task(inner_loop(slack, {}, board, lights))
    await wait_for(done.wait(), timeout=5)
    task.cancel()
    with pytest.raises(CancelledError):
        await task


def _mock_lights() -> Mock:
    lights = Mock(spec=StatusLights)
    lights.run = AsyncMock()
    return lights


@pytest.mark.asyncio
async def test_inner_loop_monitors_each_discovered_device(
    mocker: MockerFixture,
) -> None:
    devices = [
        create_mock_device(name="Printer 1", ip="192.168.1.101", device_id="DEV1"),
        create_mock_device(name="Printer 2", ip="192.168.1.102", device_id="DEV2"),
    ]
    connections, mock_log_reports, mock_monitor_status, done = _inner_loop_fakes(
        mocker, devices
    )
    slack = AsyncMock(spec=SlackClient)
    board = Mock(spec=StatusBoard)
    lights = _mock_lights()

    await _run_inner_loop_until(done, slack, board, lights)

    lights.run.assert_awaited_once()
    assert mock_log_reports.await_args_list == [
        call(device, connections[device.device_id]) for device in devices
    ]
    assert mock_monitor_status.await_args_list == [
        call(device, connections[device.device_id], slack, {}, lights, board)
        for device in devices
    ]
    for connection in connections.values():
        connection.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_inner_loop_continues_after_connection_failure(
    mocker: MockerFixture,
) -> None:
    failing = create_mock_device(
        name="Failing Printer", ip="192.168.1.200", device_id="FAIL1"
    )
    working = create_mock_device(name="Printer", ip="192.168.1.201", device_id="OK1")
    connections, mock_log_reports, mock_monitor_status, done = _inner_loop_fakes(
        mocker, [failing, working], failing_ids=frozenset({"FAIL1"})
    )
    mock_log_exception = mocker.patch("souzu.commands.monitor.logging.exception")
    slack = AsyncMock(spec=SlackClient)
    board = Mock(spec=StatusBoard)
    lights = _mock_lights()

    await _run_inner_loop_until(done, slack, board, lights)

    mock_log_exception.assert_called_once_with(
        "Failed to set up subscription for Failing Printer"
    )
    mock_log_reports.assert_awaited_once_with(working, connections["OK1"])
    mock_monitor_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_monitor_handles_cancelled_error(mocker: MockerFixture) -> None:
    """Test that monitor handles CancelledError properly."""
    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)

    mock_loop = Mock()
    mocker.patch("souzu.commands.monitor.get_running_loop", return_value=mock_loop)
    mocker.patch("souzu.commands.monitor.Event")
    mock_wait = mocker.patch("souzu.commands.monitor.wait")
    mocker.patch("souzu.commands.monitor.create_task", side_effect=fake_create_task())

    mock_wait.side_effect = CancelledError()

    await monitor()

    assert mock_loop.remove_signal_handler.call_count == 2


@pytest.mark.asyncio
async def test_monitor_workflow_integration(mocker: MockerFixture) -> None:
    """Integration test for the monitor workflow, simulating a complete run."""
    from asyncio import ALL_COMPLETED, FIRST_COMPLETED

    mock_loop = Mock()
    mock_exit_event = Mock()
    mock_exit_event.wait = AsyncMock()
    mock_exit_event.wait.return_value = None

    mock_inner_loop_task = Mock()
    mock_exit_wait_task = Mock()

    mock_wait = AsyncMock(return_value=({mock_inner_loop_task}, {mock_exit_wait_task}))

    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)

    mocker.patch("souzu.commands.monitor.get_running_loop", return_value=mock_loop)
    mocker.patch("souzu.commands.monitor.Event", return_value=mock_exit_event)
    mocker.patch("souzu.commands.monitor.wait", mock_wait)
    mock_create_task = mocker.patch(
        "souzu.commands.monitor.create_task", side_effect=fake_create_task()
    )
    mocker.patch("souzu.commands.monitor.inner_loop")
    mock_notify = mocker.patch(
        "souzu.commands.monitor.notify_startup", new_callable=AsyncMock
    )

    mock_notify.return_value = None

    mock_create_task.side_effect = fake_create_task(
        mock_inner_loop_task, mock_exit_wait_task
    )

    await monitor()

    assert mock_loop.add_signal_handler.call_count == 2

    assert mock_create_task.call_count == 2

    assert mock_wait.call_count == 2

    first_call_args, first_call_kwargs = mock_wait.call_args_list[0]
    assert len(first_call_args[0]) == 2
    assert isinstance(first_call_args[0], list)
    assert first_call_kwargs.get("return_when") == FIRST_COMPLETED

    second_call_args, second_call_kwargs = mock_wait.call_args_list[1]
    assert second_call_kwargs.get("return_when") == ALL_COMPLETED

    assert mock_loop.remove_signal_handler.call_count == 2


@pytest.mark.asyncio
async def test_notify_startup_posts_version(mocker: MockerFixture) -> None:
    """Test that notify_startup posts the version to the error channel."""
    mocker.patch("souzu.commands.monitor.version", return_value="1.2.3")
    mocker.patch(
        "souzu.commands.monitor.CONFIG"
    ).slack.error_notification_channel = "test-channel"

    mock_slack = AsyncMock(spec=SlackClient)
    mock_slack.post_to_channel.return_value = "12345.67890"

    await notify_startup(mock_slack)

    mock_slack.post_to_channel.assert_called_once()
    args, kwargs = mock_slack.post_to_channel.call_args
    assert args[0] == "test-channel"
    assert args[1] == "Souzu 1.2.3 started"
    blocks = kwargs["blocks"]
    assert any(
        elem.get("action_id") == "check_admin"
        for block in blocks
        for elem in block.get("elements", [])
    )


@pytest.mark.asyncio
async def test_notify_startup_handles_unknown_version(mocker: MockerFixture) -> None:
    """Test that notify_startup handles PackageNotFoundError gracefully."""
    from importlib.metadata import PackageNotFoundError

    mocker.patch(
        "souzu.commands.monitor.version", side_effect=PackageNotFoundError("souzu")
    )
    mocker.patch(
        "souzu.commands.monitor.CONFIG"
    ).slack.error_notification_channel = "test-channel"

    mock_slack = AsyncMock(spec=SlackClient)
    mock_slack.post_to_channel.return_value = "12345.67890"

    await notify_startup(mock_slack)

    mock_slack.post_to_channel.assert_called_once()
    args, _kwargs = mock_slack.post_to_channel.call_args
    assert args[0] == "test-channel"
    assert args[1] == "Souzu unknown started"


@pytest.mark.asyncio
async def test_notify_startup_handles_slack_error(mocker: MockerFixture) -> None:
    """Test that notify_startup logs but doesn't raise on Slack errors."""
    mocker.patch("souzu.commands.monitor.version", return_value="1.0.0")
    mocker.patch(
        "souzu.commands.monitor.CONFIG"
    ).slack.error_notification_channel = "test-channel"
    mock_logging = mocker.patch("souzu.commands.monitor.logging")

    mock_slack = AsyncMock(spec=SlackClient)
    mock_slack.post_to_channel.side_effect = Exception("Slack API error")

    await notify_startup(mock_slack)

    mock_logging.exception.assert_called_once_with(
        "Failed to post startup notification"
    )


@pytest.mark.asyncio
async def test_monitor_calls_notify_startup(mocker: MockerFixture) -> None:
    """Test that monitor calls notify_startup on start."""
    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)

    mock_notify = mocker.patch("souzu.commands.monitor.notify_startup")
    mocker.patch("souzu.commands.monitor.get_running_loop")
    mocker.patch("souzu.commands.monitor.Event")
    mock_wait = mocker.patch("souzu.commands.monitor.wait")
    mocker.patch("souzu.commands.monitor.create_task", side_effect=fake_create_task())

    mock_wait.side_effect = CancelledError()

    await monitor()

    mock_notify.assert_awaited_once_with(mock_slack_instance)


@pytest.mark.asyncio
@pytest.mark.parametrize("under_systemd", [True, False])
async def test_monitor_registers_config_handlers(
    mocker: MockerFixture, under_systemd: bool, mock_status_board: Mock
) -> None:
    """Config updates restart the process only when systemd will start it again."""
    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = Mock()
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)
    mocker.patch.dict(
        "os.environ", {"INVOCATION_ID": "abc"} if under_systemd else {}, clear=True
    )

    mocker.patch("souzu.commands.monitor.register_job_handlers")
    mocker.patch("souzu.commands.monitor.register_admin_check_handler")
    mock_register = mocker.patch("souzu.commands.monitor.register_config_handlers")
    mocker.patch("souzu.commands.monitor.notify_startup")
    mocker.patch("souzu.commands.monitor.get_running_loop")
    mock_event = mocker.patch("souzu.commands.monitor.Event")
    mocker.patch("souzu.commands.monitor.wait", side_effect=CancelledError())
    mocker.patch("souzu.commands.monitor.create_task", side_effect=fake_create_task())

    await monitor()

    expected = mock_event.return_value.set if under_systemd else None
    mock_register.assert_called_once_with(
        mock_slack_instance,
        expected,
        render_status=mock_status_board.render,
    )


@pytest.mark.asyncio
async def test_monitor_starts_and_stops_status_board(
    mocker: MockerFixture, mock_status_board: Mock
) -> None:
    """The board starts with the monitor and is marked offline when it stops."""
    mock_slack_instance = AsyncMock(spec=SlackClient)
    mock_slack_instance.app = None
    mock_slack_instance.__aenter__.return_value = mock_slack_instance
    mocker.patch("souzu.commands.monitor.SlackClient", return_value=mock_slack_instance)
    mocker.patch("souzu.commands.monitor.notify_startup")
    mocker.patch("souzu.commands.monitor.get_running_loop")
    mocker.patch("souzu.commands.monitor.Event")
    mocker.patch("souzu.commands.monitor.wait", side_effect=CancelledError())
    mocker.patch("souzu.commands.monitor.create_task", side_effect=fake_create_task())

    await monitor()

    mock_status_board.start.assert_called_once_with()
    mock_status_board.stop.assert_awaited_once_with()
