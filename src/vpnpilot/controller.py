"""Glue between the CLI, the detector, and the UI.

The controller owns the canonical state. It emits Qt signals for state
changes so the tray (and any future main window) can subscribe without
knowing about polling or subprocess details.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot
from PyQt6.QtDBus import QDBusConnection

from .backend import ProtonCLIBackend, VPNBackend
from .cli import CLIResult, ProtonCLI
from .detect import Detector
from .networkmanager import (
    NM_BACKEND_NAME,
    NMConnection,
    find_wifi_profile_mismatch,
    reconnect_wifi,
)
from .preset import PresetStore, preset_to_connect_kwargs
from .state import NETWORK_UNAVAILABLE_STATES, AuthState, ConnectionInfo, ConnState
from .user_state import NullPersistence, Persistence

_SERVER_ID_RE = re.compile(r"^[A-Z]{2}(-[A-Z]{2,3})?#\d+(-TOR)?$")
DEFAULT_POLL_INTERVAL_KEY = "10m"
DEFAULT_POLL_INTERVAL_SECONDS = 600.0
POLL_INTERVAL_CHOICES: dict[str, float | None] = {
    "manual": None,
    "2m": 120.0,
    "5m": 300.0,
    "10m": DEFAULT_POLL_INTERVAL_SECONDS,
    "30m": 1800.0,
}
POLL_INTERVAL_SECONDS = DEFAULT_POLL_INTERVAL_SECONDS
MIN_REFRESH_INTERVAL_SECONDS = 30.0
_PERSISTED_POLL_INTERVAL = object()
_NM_SERVICE = "org.freedesktop.NetworkManager"
_NM_PROPERTIES_SIGNAL = (
    _NM_SERVICE,
    "/org/freedesktop/NetworkManager",
    "org.freedesktop.DBus.Properties",
    "PropertiesChanged",
)
_NETWORK_UNAVAILABLE_MESSAGES = {
    ConnState.CAPTIVE_PORTAL: "Authenticate with the captive portal, then try connecting again.",
    ConnState.NETWORK_LIMITED: "Network connectivity is limited; reconnect, then try again.",
    ConnState.NETWORK_OFFLINE: "Network is offline; reconnect, then try again.",
}

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WifiRetry:
    profile: NMConnection
    target: dict
    error: str


class Controller(QObject):
    state_changed = pyqtSignal(object)  # ConnectionInfo
    error_occurred = pyqtSignal(str)
    wifi_recovery_needed = pyqtSignal(object)  # WifiRetry

    def __init__(
        self,
        cli: ProtonCLI,
        detector: Detector,
        *,
        backend: VPNBackend | None = None,
        poll_interval: float | None | object = _PERSISTED_POLL_INTERVAL,
        min_refresh_interval: float = MIN_REFRESH_INTERVAL_SECONDS,
        persistence: Persistence | None = None,
        preset_store: PresetStore | None = None,
    ) -> None:
        super().__init__()
        self._cli = cli
        self._detector = detector
        self._backend = backend or ProtonCLIBackend(cli, detector)
        self._min_refresh_interval = min_refresh_interval
        self._persistence = persistence or NullPersistence()
        self._poll_interval_key = DEFAULT_POLL_INTERVAL_KEY
        if poll_interval is _PERSISTED_POLL_INTERVAL:
            self._poll_interval_key = self._load_poll_interval_key()
            self._poll_interval = POLL_INTERVAL_CHOICES[self._poll_interval_key]
        else:
            self._poll_interval = poll_interval
        self._preset_store = preset_store
        self._current = ConnectionInfo(state=ConnState.DISCONNECTED)
        self._in_flight: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._signin_refresh_task: asyncio.Task | None = None
        self._network_bus: QDBusConnection | None = None
        self._network_refresh_task: asyncio.Task | None = None
        self._network_refresh_pending = False
        self._last_refresh_started_at: float | None = None
        self._last_error: str | None = None
        self._wifi_retry: WifiRetry | None = None
        self._stopping = asyncio.Event()

    @property
    def current(self) -> ConnectionInfo:
        return self._current

    @property
    def poll_interval_key(self) -> str:
        return self._poll_interval_key

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self) -> None:
        if self._stopping.is_set():
            return
        if self._network_bus is None:
            bus = QDBusConnection.systemBus()
            if bus.connect(*_NM_PROPERTIES_SIGNAL, self._on_network_properties_changed):
                self._network_bus = bus
            else:
                log.debug("NetworkManager connectivity notifications unavailable")
        if self._poll_task is None:
            self._poll_task = asyncio.create_task(
                self._poll_loop(initial_poll=True), name="vpnpilot-poll"
            )

    def stop(self) -> None:
        self._stopping.set()
        if self._network_bus is not None:
            self._network_bus.disconnect(
                *_NM_PROPERTIES_SIGNAL, self._on_network_properties_changed
            )
            self._network_bus = None
        if self._network_refresh_task is not None:
            self._network_refresh_task.cancel()
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        if self._signin_refresh_task is not None:
            self._signin_refresh_task.cancel()

    # ----- public actions -----

    def connect_preset(self, preset_id: str) -> None:
        # Gate on auth: connect fails noisily at the CLI when signed out,
        # so prevent the round-trip and emit a clear in-app error instead.
        # Disconnect is intentionally not gated — it works even with no
        # session, and we want it available as a recovery path if our
        # detection is somehow wrong.
        if self._signed_out_gate():
            return
        if self._preset_store is None:
            self._emit_error("No presets configured.")
            return
        preset = self._preset_store.get(preset_id)
        if preset is None:
            self._emit_error("Preset not found.")
            return
        self._spawn(self._do_connect(**preset_to_connect_kwargs(preset)))

    def connect_to_location(self, country_code: str, city: str | None = None) -> None:
        """Connect to a specific country or city.

        Routes through the same _do_connect path as connect_preset.
        Gated on auth state — no-ops with error signal when signed out.
        """
        if self._signed_out_gate():
            return
        if city:
            self._spawn(self._do_connect(city=city))
        else:
            self._spawn(self._do_connect(country=country_code))

    def connect_to_server_id(self, server_id: str) -> None:
        """Connect to a specific server by ID (e.g. US-WA#187, US-GA#29-TOR).

        Normalises the ID to uppercase, validates against the server-ID regex
        from docs/cli-reference.md, and raises ValueError on mismatch so the
        caller can surface a client-side error without a round-trip.
        Gated on auth state — no-ops with error signal when signed out.
        """
        if self._signed_out_gate():
            return
        normalized = server_id.strip().upper()
        if not _SERVER_ID_RE.match(normalized):
            raise ValueError(f"Invalid server ID: {server_id!r}")
        self._spawn(self._do_connect(server_id=normalized))

    def disconnect(self) -> None:
        self._spawn(self._do_disconnect())

    def reconnect_wifi_and_retry(self, retry: WifiRetry) -> None:
        if retry is self._wifi_retry and not self._stopping.is_set():
            self._spawn(self._do_wifi_retry(retry))

    def force_refresh(self) -> None:
        """Schedule an out-of-band detection pass.

        Used by the sign-in panel's Recheck button and 5s auto-poll.
        Schedules on the running asyncio loop; if there is none, no-ops
        (which is what we want during shutdown).
        """
        try:
            asyncio.get_running_loop().create_task(self._refresh_state(force=True))
        except RuntimeError:
            log.debug("force_refresh: no running loop, ignoring")

    def refresh_after_signin(self) -> None:
        """Ensure account detection starts after authentication completed.

        Normal manual refreshes share an existing probe. A probe already in
        flight when sign-in completed may have sampled the old account state,
        so wait for it before requesting a fresh one.
        """
        if self._signin_refresh_task is not None and not self._signin_refresh_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._signin_refresh_task = loop.create_task(self._refresh_state(force=True, fresh=True))

    @pyqtSlot(str, "QVariantMap", "QStringList")
    def _on_network_properties_changed(
        self, interface: str, changed: dict, invalidated: list[str]
    ) -> None:
        if interface != _NM_SERVICE or self._stopping.is_set():
            return
        if "Connectivity" not in changed and "Connectivity" not in invalidated:
            return
        self._network_refresh_pending = True
        if self._network_refresh_task is None or self._network_refresh_task.done():
            self._network_refresh_task = asyncio.create_task(self._refresh_after_network_change())

    async def _refresh_after_network_change(self) -> None:
        while self._network_refresh_pending:
            # Wait until a VPN action or an older status probe has completed.
            action = self._in_flight
            if action is not None and not action.done():
                await asyncio.wait((action,))
                continue
            pending = self._refresh_task
            if pending is not None and not pending.done():
                await asyncio.shield(pending)
                continue
            self._network_refresh_pending = False
            await self._refresh_state(force=True, network_event=True)

    def set_poll_interval_key(self, key: str) -> None:
        if key not in POLL_INTERVAL_CHOICES:
            key = DEFAULT_POLL_INTERVAL_KEY
        if key == self._poll_interval_key:
            return
        self._poll_interval_key = key
        self._poll_interval = POLL_INTERVAL_CHOICES[key]
        self._persistence.set_poll_interval_key(key)
        self._reschedule_poll_loop()

    # ----- internals -----

    def _load_poll_interval_key(self) -> str:
        key = self._persistence.poll_interval_key()
        if key in POLL_INTERVAL_CHOICES:
            return key
        return DEFAULT_POLL_INTERVAL_KEY

    def _reschedule_poll_loop(self) -> None:
        if self._poll_task is None:
            return
        self._poll_task.cancel()
        if self._poll_interval is None:
            self._poll_task = None
            return
        self._poll_task = asyncio.create_task(
            self._poll_loop(initial_poll=False), name="vpnpilot-poll"
        )

    def _spawn(self, coro) -> None:
        if self._in_flight and not self._in_flight.done():
            log.info("ignoring action — another command is in flight")
            coro.close()
            return
        self._in_flight = asyncio.create_task(coro)

    def _signed_out_gate(self) -> bool:
        if (
            self._current.auth is not AuthState.SIGNED_OUT
            or self._current.backend == NM_BACKEND_NAME
        ):
            return False
        self._emit_error("Sign in to ProtonVPN first.")
        return True

    async def _network_unavailable_gate(self) -> bool:
        if self._current.state not in NETWORK_UNAVAILABLE_STATES:
            return False
        # A probe started before the click may have sampled the old network.
        await self._refresh_state(force=True, fresh=True)
        message = _NETWORK_UNAVAILABLE_MESSAGES.get(self._current.state)
        if message is None:
            return False
        self._emit_error(message)
        return True

    async def _do_connect(self, *, retry_proton: bool = False, **kwargs) -> None:
        self._wifi_retry = None
        if (
            await self._network_unavailable_gate()
            or self._stopping.is_set()
            or self._signed_out_gate()
        ):
            return
        previous = self._current
        log.info("connect requested: %s", _summarize_connect_kwargs(kwargs))
        self._set(ConnectionInfo(state=ConnState.TRANSITIONING))
        connect = self._cli.connect if retry_proton else self._backend.connect
        result = await connect(**kwargs)
        # Force an immediate detection pass so we don't wait for the next poll tick.
        await self._refresh_state(force=True, fresh=True)
        if result.ok:
            return
        error = _error_line(result)
        log.warning("connect failed: rc=%s message=%r", result.returncode, error)
        if (
            not retry_proton
            and not self._stopping.is_set()
            and NM_BACKEND_NAME not in {self._backend.name, previous.backend, self._current.backend}
            and previous.state not in {ConnState.CONNECTED, ConnState.EXTERNAL_VPN_ACTIVE}
            and self._current.state not in {ConnState.CONNECTED, ConnState.EXTERNAL_VPN_ACTIVE}
            and _may_be_proton_setup_failure(result, error)
        ):
            profile = await find_wifi_profile_mismatch()
            if profile is not None and not self._stopping.is_set():
                detail = (
                    f"The saved Wi-Fi profile and active connection on {profile.device} "
                    "have different connection.interface-name settings. "
                    "Reconnecting Wi-Fi will briefly interrupt the network."
                )
                error = f"{error}\n\n{detail}" if error else f"VPN setup failed. {detail}"
                retry = WifiRetry(profile, kwargs, error)
                self._wifi_retry = retry
                self._emit_error(error)
                self.wifi_recovery_needed.emit(retry)
                return
        self._emit_error(error or f"VPN setup failed (exit code {result.returncode}).")

    async def _do_wifi_retry(self, retry: WifiRetry) -> None:
        self._wifi_retry = None
        await self._refresh_state(force=True, fresh=True)
        if self._stopping.is_set() or self._signed_out_gate():
            return
        if self._current.state in {ConnState.CONNECTED, ConnState.EXTERNAL_VPN_ACTIVE}:
            self._emit_error("A VPN connection is already active.")
            return
        if await find_wifi_profile_mismatch() != retry.profile:
            self._emit_error("The Wi-Fi connection changed. Start a new VPN connection attempt.")
            return
        if self._stopping.is_set():
            return
        self._set(ConnectionInfo(state=ConnState.TRANSITIONING))
        cleanup = await self._cli.disconnect()
        if not cleanup.ok:
            await self._refresh_state(force=True, fresh=True)
            self._emit_error(f"Could not clean up the failed VPN attempt. {_short_err(cleanup)}")
            return
        if await find_wifi_profile_mismatch() != retry.profile:
            await self._refresh_state(force=True, fresh=True)
            self._emit_error("The Wi-Fi connection changed. Start a new VPN connection attempt.")
            return
        if self._stopping.is_set():
            return
        result = await reconnect_wifi(retry.profile)
        await self._refresh_state(force=True, fresh=True)
        if result.ok:
            await self._do_connect(retry_proton=True, **retry.target)
        else:
            self._emit_error(f"Could not reconnect Wi-Fi. {_short_err(result)}")

    async def _do_disconnect(self) -> None:
        self._wifi_retry = None
        log.info("disconnect requested")
        self._set(ConnectionInfo(state=ConnState.TRANSITIONING))
        result = await self._backend.disconnect()
        if not result.ok:
            log.warning("disconnect failed: rc=%s stderr=%r", result.returncode, result.stderr)
            self._emit_error(_short_err(result))
        await self._refresh_state(force=True, fresh=True)

    async def _poll_loop(self, *, initial_poll: bool) -> None:
        try:
            if initial_poll and not self._stopping.is_set():
                await self._poll_once()
            while self._poll_interval is not None and not self._stopping.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=self._poll_interval)
                if not self._stopping.is_set():
                    await self._poll_once()
        except asyncio.CancelledError:
            pass

    async def _poll_once(self) -> None:
        # Don't trample a transitioning indicator while a command is in flight.
        # (Command coroutines call _refresh_state directly to bypass this.)
        if self._in_flight and not self._in_flight.done():
            return
        await self._refresh_state()

    async def _refresh_state(
        self, *, force: bool = False, fresh: bool = False, network_event: bool = False
    ) -> None:
        pending = self._refresh_task
        if pending is not None and not pending.done():
            await asyncio.shield(pending)
            if not fresh or self._stopping.is_set():
                return
            await self._refresh_state(force=force)
            return
        if self._stopping.is_set():
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if (
            not force
            and self._last_refresh_started_at is not None
            and now - self._last_refresh_started_at < self._min_refresh_interval
        ):
            log.debug("refresh skipped: cooldown active")
            return
        self._last_refresh_started_at = now
        self._refresh_task = asyncio.create_task(
            self._run_refresh_state(network_event=network_event), name="vpnpilot-refresh"
        )
        try:
            await asyncio.shield(self._refresh_task)
        finally:
            if self._refresh_task is not None and self._refresh_task.done():
                self._refresh_task = None

    async def _run_refresh_state(self, *, network_event: bool) -> None:
        log.debug("refreshing status")
        try:
            info = await self._backend.detect()
        except Exception:  # noqa: BLE001
            log.exception("detector raised; treating as disconnected")
            self._last_error = "detector error"
            info = ConnectionInfo(state=ConnState.UNKNOWN, error="detector error")
        if network_event and self._in_flight is not None and not self._in_flight.done():
            # The action will sample the network itself before publishing its result.
            return
        if info.error:
            self._last_error = info.error
            log.info("status refresh result: %s error=%s", info.state.value, info.error)
        else:
            log.info("status refresh result: %s", info.state.value)
        self._set(info)

    def _set(self, info: ConnectionInfo) -> None:
        if info == self._current:
            return
        self._current = info
        # Cache the email whenever we observe a signed-in state. The
        # persistence layer no-ops on None or unchanged values.
        self._persistence.note_email(info.account_email)
        self.state_changed.emit(info)

    def _emit_error(self, message: str) -> None:
        self._last_error = message
        self.error_occurred.emit(message)


def _error_line(result: CLIResult) -> str | None:
    lines = []
    for raw in (result.stderr + "\n" + result.stdout).splitlines():
        line = "".join(char for char in raw if char.isprintable()).strip()
        if line and not line.casefold().startswith(
            ("server list is outdated, updating", "usage:", "try '", "traceback (")
        ):
            lines.append(line)
    for line in lines:
        if "reapply" in line.casefold() and "connection.interface-name" in line:
            return line[:400]
    for line in lines:
        if line.casefold().startswith("error:"):
            return line[:400]
    return lines[0][:400] if lines else None


def _short_err(result: CLIResult) -> str:
    return _error_line(result) or f"command exited {result.returncode}"


def _may_be_proton_setup_failure(result: CLIResult, error: str | None) -> bool:
    message = (error or "").casefold()
    return (
        result.timed_out
        or "connection failed." in message
        or ("reapply" in message and "connection.interface-name" in message)
        or (error is None and "server list is outdated, updating" in result.stdout.casefold())
    )


def _summarize_connect_kwargs(kwargs: dict) -> str:
    parts = []
    for key in ("country", "city", "server_id"):
        if kwargs.get(key):
            parts.append(f"{key}={kwargs[key]}")
    for key in ("p2p", "secure_core", "tor", "random_server"):
        if kwargs.get(key):
            parts.append(key)
    return ", ".join(parts) or "fastest"
