"""Controller state-machine tests. No real CLI, no real Qt event loop."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import pytest
from PyQt6.QtCore import QCoreApplication

from vpnpilot.cli import CLIResult, ProtonCLI
from vpnpilot.controller import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    MIN_REFRESH_INTERVAL_SECONDS,
    POLL_INTERVAL_SECONDS,
    Controller,
)
from vpnpilot.detect import Detector
from vpnpilot.preset import PresetFlags, PresetStore, PresetTarget, TargetKind
from vpnpilot.state import AuthState, ConnectionInfo, ConnState


@dataclass
class ScriptedDetector(Detector):
    """Yields a queue of ConnectionInfo answers, last one repeats."""

    answers: list[ConnectionInfo]
    calls: int = 0

    async def detect(self) -> ConnectionInfo:
        i = min(self.calls, len(self.answers) - 1)
        self.calls += 1
        return self.answers[i]


class BlockingDetector(Detector):
    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def detect(self) -> ConnectionInfo:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return ConnectionInfo(state=ConnState.DISCONNECTED)


class ScriptedCLI(ProtonCLI):
    def __init__(self, *, connect_result: CLIResult, disconnect_result: CLIResult):
        self._connect_result = connect_result
        self._disconnect_result = disconnect_result
        self.connect_calls: list[dict] = []
        self.disconnect_calls = 0

    async def connect(self, **kwargs):  # type: ignore[override]
        self.connect_calls.append(kwargs)
        return self._connect_result

    async def disconnect(self):  # type: ignore[override]
        self.disconnect_calls += 1
        return self._disconnect_result

    async def status(self):  # type: ignore[override]
        return CLIResult(0, "", "")


class MemoryPersistence:
    def __init__(self, poll_interval: str | None = None) -> None:
        self._poll_interval = poll_interval
        self.saved_poll_intervals: list[str] = []
        self.emails: list[str] = []

    def note_email(self, email: str | None) -> None:
        if email:
            self.emails.append(email)

    def last_email(self) -> str | None:
        return self.emails[-1] if self.emails else None

    def poll_interval_key(self) -> str | None:
        return self._poll_interval

    def set_poll_interval_key(self, key: str) -> None:
        self._poll_interval = key
        self.saved_poll_intervals.append(key)


@pytest.fixture
def qapp():
    # QObject signals need a QCoreApplication. Reuse a single instance per session.
    app = QCoreApplication.instance() or QCoreApplication([])
    return app


@pytest.mark.asyncio
async def test_connect_preset_emits_transitioning_then_connected(qapp, tmp_path):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[
            ConnectionInfo(
                state=ConnState.CONNECTED,
                interface="proton0",
                server="US-WA#1",
                city="Seattle",
                country="US",
            ),
        ]
    )
    store = PresetStore(path=tmp_path / "presets.json")
    seattle = store.load()[0]
    ctrl = Controller(cli, detector, poll_interval=0.05, preset_store=store)
    captured: list[ConnectionInfo] = []
    ctrl.state_changed.connect(captured.append)

    ctrl.connect_preset(seattle.id)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break

    assert cli.connect_calls == [{"city": "Seattle"}]
    states = [info.state for info in captured]
    assert ConnState.TRANSITIONING in states
    assert ConnState.CONNECTED in states


@pytest.mark.asyncio
async def test_disconnect_calls_cli(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[
            ConnectionInfo(state=ConnState.DISCONNECTED),
        ]
    )
    ctrl = Controller(cli, detector)
    ctrl.disconnect()
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break
    assert cli.disconnect_calls == 1


@pytest.mark.asyncio
async def test_overlapping_refreshes_share_one_detector_call(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = BlockingDetector()
    ctrl = Controller(cli, detector)

    first = asyncio.create_task(ctrl._refresh_state())
    await detector.started.wait()
    second = asyncio.create_task(ctrl._refresh_state())
    await asyncio.sleep(0)

    assert detector.calls == 1

    detector.release.set()
    await asyncio.gather(first, second)
    assert detector.calls == 1


def test_default_polling_is_conservative(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector)

    assert ctrl._poll_interval == POLL_INTERVAL_SECONDS
    assert ctrl._poll_interval == DEFAULT_POLL_INTERVAL_SECONDS
    assert ctrl.poll_interval_key == "10m"
    assert ctrl._min_refresh_interval == MIN_REFRESH_INTERVAL_SECONDS


def test_persisted_poll_interval_is_loaded(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    persistence = MemoryPersistence("5m")
    ctrl = Controller(cli, detector, persistence=persistence)

    assert ctrl.poll_interval_key == "5m"
    assert ctrl._poll_interval == 300.0


def test_invalid_persisted_poll_interval_falls_back_to_default(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    persistence = MemoryPersistence("bogus")
    ctrl = Controller(cli, detector, persistence=persistence)

    assert ctrl.poll_interval_key == "10m"
    assert ctrl._poll_interval == DEFAULT_POLL_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_completed_refreshes_are_rate_limited(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector, min_refresh_interval=30.0)

    await ctrl._refresh_state()
    await ctrl._refresh_state()
    await ctrl._refresh_state()

    assert detector.calls == 1


@pytest.mark.asyncio
async def test_forced_refresh_bypasses_rate_limit(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector, min_refresh_interval=30.0)

    await ctrl._refresh_state()
    await ctrl._refresh_state(force=True)

    assert detector.calls == 2


@pytest.mark.asyncio
async def test_manual_only_disables_periodic_polling_after_startup_poll(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    persistence = MemoryPersistence("manual")
    ctrl = Controller(cli, detector, persistence=persistence)

    ctrl.start()
    await asyncio.sleep(0.02)

    assert detector.calls == 1
    assert ctrl._poll_task is not None
    assert ctrl._poll_task.done()


@pytest.mark.asyncio
async def test_changing_poll_interval_reschedules_without_immediate_refresh(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    persistence = MemoryPersistence("30m")
    ctrl = Controller(cli, detector, persistence=persistence)

    ctrl.start()
    await asyncio.sleep(0.02)
    assert detector.calls == 1

    ctrl.set_poll_interval_key("5m")
    await asyncio.sleep(0.02)

    assert ctrl.poll_interval_key == "5m"
    assert ctrl._poll_interval == 300.0
    assert persistence.saved_poll_intervals == ["5m"]
    assert detector.calls == 1


@pytest.mark.asyncio
async def test_manual_refresh_forces_refresh(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector, min_refresh_interval=30.0)

    await ctrl._refresh_state()
    ctrl.force_refresh()
    await asyncio.sleep(0.02)

    assert detector.calls == 2


@pytest.mark.asyncio
async def test_post_signin_refresh_waits_for_old_probe_then_gets_fresh_auth(qapp):
    class AuthRaceDetector(Detector):
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def detect(self):
            self.calls += 1
            if self.calls == 1:
                self.started.set()
                await self.release.wait()
                return ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT)
            return ConnectionInfo(
                state=ConnState.DISCONNECTED,
                auth=AuthState.SIGNED_IN,
                account_email="user@example.com",
            )

    detector = AuthRaceDetector()
    cli = ScriptedCLI(connect_result=CLIResult(0, "", ""), disconnect_result=CLIResult(0, "", ""))
    ctrl = Controller(cli, detector, poll_interval=None)
    old_probe = asyncio.create_task(ctrl._refresh_state())
    await detector.started.wait()
    ctrl.refresh_after_signin()
    await asyncio.sleep(0)
    detector.release.set()
    await old_probe
    for _ in range(10):
        await asyncio.sleep(0)
    assert ctrl.current.auth is AuthState.SIGNED_IN
    assert detector.calls == 2
    ctrl.stop()


@pytest.mark.asyncio
async def test_cli_failure_surfaces_via_error_signal(qapp, tmp_path):
    cli = ScriptedCLI(
        connect_result=CLIResult(
            1,
            "Server list is outdated, updating... This may take a moment.\n"
            "Error: boom: server unreachable\n",
            "",
        ),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    store = PresetStore(path=tmp_path / "presets.json")
    seattle = store.load()[0]
    ctrl = Controller(cli, detector, preset_store=store)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)
    ctrl.connect_preset(seattle.id)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break
    assert errors and "boom" in errors[0]


@pytest.mark.parametrize("failure", [None, "cleanup", "wifi", "profile changed"])
async def test_proton_recovers_saved_wifi_mismatch_on_request(qapp, monkeypatch, failure):
    profile_uuid = "7985c60b-48e5-4896-bd71-6c8e624d18bf"
    path = "/org/freedesktop/NetworkManager/Devices/2"
    commands = []
    profile_changed = False

    async def run(argv, *, timeout):
        match argv:
            case ["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active"]:
                active = "" if profile_changed else f"Home:{profile_uuid}:802-11-wireless:wlan0\n"
                return CLIResult(0, active, "")
            case ["nmcli", "-e", "no", "-g", "GENERAL.DBUS-PATH", "device", "show", "wlan0"]:
                return CLIResult(0, path + "\n", "")
            case [
                "nmcli",
                "-e",
                "no",
                "-g",
                "connection.interface-name",
                "connection",
                "show",
                "uuid",
                ident,
            ] if ident == profile_uuid:
                return CLIResult(0, "wlan0\n", "")
            case [
                "busctl",
                "--system",
                "--json=short",
                "call",
                "org.freedesktop.NetworkManager",
                obj,
                "org.freedesktop.NetworkManager.Device",
                "GetAppliedConnection",
                "u",
                "0",
            ] if obj == path:
                data = [{"connection": {"uuid": {"type": "s", "data": profile_uuid}}}, 1]
                return CLIResult(0, json.dumps({"type": "a{sa{sv}}t", "data": data}), "")
            case ["nmcli", "-w", "30", "connection", "up", "uuid", ident, "ifname", "wlan0"] if (
                ident == profile_uuid
            ):
                commands.append("reactivate")
                return (
                    CLIResult(1, "", "Error: Wi-Fi activation failed")
                    if failure == "wifi"
                    else CLIResult(0, "", "")
                )
        raise AssertionError(argv)

    class RecoveryCLI(ScriptedCLI):
        async def connect(self, **kwargs):
            commands.append("connect")
            result = await super().connect(**kwargs)
            self._connect_result = CLIResult(0, "", "")
            return result

        async def disconnect(self):
            commands.append("cleanup")
            return await super().disconnect()

    monkeypatch.setattr("vpnpilot.networkmanager._run_command", run)
    cli = RecoveryCLI(
        connect_result=CLIResult(1, "Server list is outdated, updating...\n", ""),
        disconnect_result=CLIResult(1, "", "Error: Cleanup failed")
        if failure == "cleanup"
        else CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector, poll_interval=None)
    errors, offers = [], []
    ctrl.error_occurred.connect(errors.append)
    ctrl.wifi_recovery_needed.connect(offers.append)

    ctrl.connect_to_server_id("US-WA#187")
    await ctrl._in_flight
    assert commands == ["connect"]
    assert "connection.interface-name" in errors[-1]
    [offer] = offers

    profile_changed = failure == "profile changed"
    ctrl.reconnect_wifi_and_retry(offer)
    await ctrl._in_flight

    if failure == "profile changed":
        assert commands == ["connect"]
        assert "Wi-Fi connection changed" in errors[-1]
    elif failure == "cleanup":
        assert commands == ["connect", "cleanup"]
        assert "Cleanup failed" in errors[-1]
    elif failure == "wifi":
        assert commands == ["connect", "cleanup", "reactivate"]
        assert "Wi-Fi activation failed" in errors[-1]
    else:
        assert commands == ["connect", "cleanup", "reactivate", "connect"]
        assert cli.connect_calls == [{"server_id": "US-WA#187"}] * 2
    assert offers == [offer]


@pytest.mark.asyncio
async def test_connect_disconnect_refreshes_bypass_cooldown(qapp, tmp_path):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[
            ConnectionInfo(state=ConnState.DISCONNECTED),
            ConnectionInfo(state=ConnState.CONNECTED),
            ConnectionInfo(state=ConnState.DISCONNECTED),
        ]
    )
    store = PresetStore(path=tmp_path / "presets.json")
    seattle = store.load()[0]
    ctrl = Controller(cli, detector, min_refresh_interval=30.0, preset_store=store)

    await ctrl._refresh_state()
    ctrl.connect_preset(seattle.id)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break
    ctrl.disconnect()
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break

    assert detector.calls == 3


@pytest.mark.asyncio
async def test_disconnect_not_gated_on_auth_state(qapp):
    # disconnect should remain callable even when SIGNED_OUT — it works
    # at the CLI level and is the recovery path if detection is wrong.
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[
            ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT),
        ]
    )
    ctrl = Controller(cli, detector)
    await ctrl._refresh_state()  # learn SIGNED_OUT

    ctrl.disconnect()
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break
    assert cli.disconnect_calls == 1


@pytest.mark.parametrize(
    "target_kind, target_value, flags, expected_kwargs",
    [
        (TargetKind.CITY, "Seattle", PresetFlags(), {"city": "Seattle"}),
        (TargetKind.CITY, "US::Seattle", PresetFlags(), {"city": "Seattle"}),
        (
            TargetKind.COUNTRY,
            "US",
            PresetFlags(p2p=True),
            {"country": "US", "p2p": True},
        ),
        (
            TargetKind.SERVER_ID,
            "US-WA#187",
            PresetFlags(),
            {"server_id": "US-WA#187"},
        ),
        (
            TargetKind.NONE,
            "",
            PresetFlags(secure_core=True),
            {"secure_core": True},
        ),
        (
            TargetKind.COUNTRY,
            "US",
            PresetFlags(tor=True, random=True),
            {"country": "US", "tor": True, "random_server": True},
        ),
    ],
)
@pytest.mark.asyncio
async def test_connect_preset_routes_to_cli(
    qapp, tmp_path, target_kind, target_value, flags, expected_kwargs
):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    store = PresetStore(path=tmp_path / "presets.json")
    store.load()
    p = store.add(
        name="case",
        target=PresetTarget(kind=target_kind, value=target_value),
        flags=flags,
    )
    ctrl = Controller(cli, detector, preset_store=store)

    ctrl.connect_preset(p.id)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break

    assert cli.connect_calls == [expected_kwargs]


@pytest.mark.asyncio
async def test_connect_preset_blocked_when_signed_out(qapp, tmp_path):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT)]
    )
    store = PresetStore(path=tmp_path / "presets.json")
    presets = store.load()
    ctrl = Controller(cli, detector, preset_store=store)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)

    await ctrl._refresh_state()  # learn SIGNED_OUT

    ctrl.connect_preset(presets[0].id)
    await asyncio.sleep(0.02)
    assert cli.connect_calls == []
    assert errors and "sign in" in errors[0].lower()


@pytest.mark.parametrize(
    "state, expected_error",
    [
        (ConnState.CAPTIVE_PORTAL, "captive portal"),
        (ConnState.NETWORK_LIMITED, "limited"),
        (ConnState.NETWORK_OFFLINE, "offline"),
    ],
)
@pytest.mark.asyncio
async def test_connect_preset_blocked_when_network_unavailable(
    qapp, tmp_path, state, expected_error
):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=state, auth=AuthState.SIGNED_IN)])
    store = PresetStore(path=tmp_path / "presets.json")
    presets = store.load()
    ctrl = Controller(cli, detector, preset_store=store)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)

    await ctrl._refresh_state()

    ctrl.connect_preset(presets[0].id)
    await asyncio.sleep(0.02)
    assert detector.calls == 2
    assert cli.connect_calls == []
    assert errors and expected_error in errors[0].lower()


@pytest.mark.parametrize(
    "cached_state, action, expected_kwargs",
    [
        (ConnState.NETWORK_LIMITED, "preset", {"city": "Seattle"}),
        (ConnState.NETWORK_OFFLINE, "location", {"country": "DE"}),
        (ConnState.CAPTIVE_PORTAL, "server", {"server_id": "US-WA#187"}),
    ],
)
async def test_connect_rechecks_cached_network_warning(
    qapp, tmp_path, cached_state, action, expected_kwargs
):
    cli = ScriptedCLI(connect_result=CLIResult(0, "", ""), disconnect_result=CLIResult(0, "", ""))
    detector = ScriptedDetector(
        answers=[
            ConnectionInfo(state=cached_state),
            ConnectionInfo(state=ConnState.DISCONNECTED),
            ConnectionInfo(state=ConnState.CONNECTED),
        ]
    )
    store = PresetStore(path=tmp_path / "presets.json")
    preset = store.load()[0]
    ctrl = Controller(cli, detector, poll_interval=None, preset_store=store)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)
    await ctrl._refresh_state()
    assert ctrl.current.state is cached_state

    if action == "preset":
        ctrl.connect_preset(preset.id)
    elif action == "location":
        ctrl.connect_to_location("DE")
    else:
        ctrl.connect_to_server_id("us-wa#187")
    if ctrl._in_flight is not None:
        await ctrl._in_flight

    assert cli.connect_calls == [expected_kwargs]
    assert ctrl.current.state is ConnState.CONNECTED
    assert errors == []


@pytest.mark.parametrize("click_connect", [False, True])
async def test_recovery_refresh_samples_after_an_older_probe(qapp, click_connect):
    class RecoveryDetector(BlockingDetector):
        async def detect(self):
            self.calls += 1
            if self.calls == 2:
                self.started.set()
                await self.release.wait()
            state = ConnState.NETWORK_LIMITED if self.calls <= 2 else ConnState.DISCONNECTED
            return ConnectionInfo(state=state)

    cli = ScriptedCLI(connect_result=CLIResult(0, "", ""), disconnect_result=CLIResult(0, "", ""))
    detector = RecoveryDetector()
    ctrl = Controller(cli, detector, poll_interval=None)
    await ctrl._refresh_state()
    older_refresh = asyncio.create_task(ctrl._refresh_state(force=True))
    await asyncio.wait_for(detector.started.wait(), timeout=1)

    if click_connect:
        ctrl.connect_to_location("DE")
        recovery = ctrl._in_flight
    else:
        ctrl._on_network_properties_changed(
            "org.freedesktop.NetworkManager", {"Connectivity": 4}, []
        )
        recovery = ctrl._network_refresh_task
    await asyncio.sleep(0)
    detector.release.set()
    await older_refresh
    if recovery is not None:
        await asyncio.wait_for(recovery, timeout=1)

    assert ctrl.current.state is ConnState.DISCONNECTED
    assert cli.connect_calls == ([{"country": "DE"}] if click_connect else [])


@pytest.mark.asyncio
async def test_connect_preset_missing_id_emits_error(qapp, tmp_path):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    store = PresetStore(path=tmp_path / "presets.json")
    store.load()
    ctrl = Controller(cli, detector, preset_store=store)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)

    ctrl.connect_preset("does-not-exist")
    await asyncio.sleep(0.02)
    assert cli.connect_calls == []
    assert errors and "not found" in errors[0].lower()


@pytest.mark.asyncio
async def test_connect_preset_without_store_emits_error(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector)  # no preset_store
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)

    ctrl.connect_preset("any-id")
    await asyncio.sleep(0.02)
    assert cli.connect_calls == []
    assert errors and "preset" in errors[0].lower()


@pytest.mark.parametrize(
    "country_code, city, expected_kwargs",
    [
        ("DE", None, {"country": "DE"}),
        ("US", "Seattle", {"city": "Seattle"}),
        ("GB", "London", {"city": "London"}),
    ],
)
@pytest.mark.asyncio
async def test_connect_to_location_routes_to_cli(qapp, country_code, city, expected_kwargs):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector)

    ctrl.connect_to_location(country_code, city)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break

    assert cli.connect_calls == [expected_kwargs]


@pytest.mark.asyncio
async def test_connect_to_location_blocked_when_signed_out(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT)]
    )
    ctrl = Controller(cli, detector)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)
    await ctrl._refresh_state()

    ctrl.connect_to_location("DE", None)
    await asyncio.sleep(0.02)
    assert cli.connect_calls == []
    assert errors and "sign in" in errors[0].lower()


@pytest.mark.parametrize(
    "server_id, expected_kwarg",
    [
        ("US-WA#187", {"server_id": "US-WA#187"}),
        ("IT#23", {"server_id": "IT#23"}),
        ("US-GA#29-TOR", {"server_id": "US-GA#29-TOR"}),
        ("SE-US#1", {"server_id": "SE-US#1"}),
        ("us-wa#187", {"server_id": "US-WA#187"}),  # normalised to uppercase
    ],
)
@pytest.mark.asyncio
async def test_connect_to_server_id_valid(qapp, server_id, expected_kwarg):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector)

    ctrl.connect_to_server_id(server_id)
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break

    assert cli.connect_calls == [expected_kwarg]


@pytest.mark.parametrize(
    "bad_id",
    ["INVALID", "US#", "US-WA-187", "US-WA#187-INVALID", "#123", ""],
)
def test_connect_to_server_id_invalid_raises(qapp, bad_id):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    ctrl = Controller(cli, detector)

    with pytest.raises(ValueError):
        ctrl.connect_to_server_id(bad_id)
    assert cli.connect_calls == []


@pytest.mark.asyncio
async def test_connect_to_server_id_blocked_when_signed_out(qapp):
    cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )
    detector = ScriptedDetector(
        answers=[ConnectionInfo(state=ConnState.DISCONNECTED, auth=AuthState.SIGNED_OUT)]
    )
    ctrl = Controller(cli, detector)
    errors: list[str] = []
    ctrl.error_occurred.connect(errors.append)
    await ctrl._refresh_state()

    ctrl.connect_to_server_id("US-WA#187")
    await asyncio.sleep(0.02)
    assert cli.connect_calls == []
    assert errors and "sign in" in errors[0].lower()


@pytest.mark.asyncio
async def test_duplicate_command_while_in_flight_is_ignored(qapp, tmp_path):
    slow_cli = ScriptedCLI(
        connect_result=CLIResult(0, "", ""),
        disconnect_result=CLIResult(0, "", ""),
    )

    async def slow_connect(**kwargs):
        slow_cli.connect_calls.append(kwargs)
        await asyncio.sleep(0.05)
        return CLIResult(0, "", "")

    slow_cli.connect = slow_connect  # type: ignore[assignment]

    detector = ScriptedDetector(answers=[ConnectionInfo(state=ConnState.DISCONNECTED)])
    store = PresetStore(path=tmp_path / "presets.json")
    seattle = store.load()[0]
    ctrl = Controller(slow_cli, detector, preset_store=store)
    ctrl.connect_preset(seattle.id)
    ctrl.connect_preset(seattle.id)  # should be ignored
    ctrl.connect_preset(seattle.id)  # ditto

    for _ in range(40):
        await asyncio.sleep(0.01)
        if ctrl._in_flight and ctrl._in_flight.done():
            break
    assert len(slow_cli.connect_calls) == 1
