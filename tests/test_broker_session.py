"""The gateway session: expired-session vs defect, paper only, read-only by construction."""

from __future__ import annotations

import dataclasses
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import LONG_UPTIME_S
from ib_fakes import FakeIB, FakeSdk

from crucible_trader.broker_session import (
    BOOT_GRACE_S,
    CONNECT_TIMEOUT_S,
    GATEWAY_NOT_READY_PREFIX,
    IB_ERROR_PAPER_DISCLAIMER,
    IBC_LOG_DIR,
    READY_DEADLINE_S,
    READY_POLL_S,
    REAUTH_STEP,
    RETIRED_BUILD_STEP,
    SESSION_UNAVAILABLE_PREFIX,
    BrokerSessionUnavailableError,
    BrokerSettingsError,
    GatewayAddress,
    GatewayNotReadyError,
    OrderRefusedError,
    ReadOnlyBroker,
    connect,
    load_sdk,
    master_address_from_env,
    port_listening,
    read_uptime_s,
    retired_build_in_ibc_log,
    wait_for_port,
)
from crucible_trader.ib_desupport import IB_WARNING_DESUPPORT, UPGRADE_STEP

ADDRESS = GatewayAddress("127.0.0.1", 4002, 7)
ENV = {
    "CRUCIBLE_TRADER_IB_HOST": "h",
    "CRUCIBLE_TRADER_IB_PORT": "4002",
    "CRUCIBLE_TRADER_IB_CLIENT_ID": "7",
}


class FakeMonotonic:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Port:
    """A gateway port that starts listening after ``refusals`` probes."""

    def __init__(self, refusals: float) -> None:
        self.refusals = refusals
        self.probes = 0

    def __call__(self, host: str, port: int) -> bool:
        self.probes += 1
        return self.probes > self.refusals


class TestMasterAddress:
    """alpha-engine-config-I12376: the reconcile's address is the gateway's
    Master API client ID, and never the order-capable session's own id."""

    def test_the_master_client_id_is_the_reconciles_client_id(self) -> None:
        env = {**ENV, "CRUCIBLE_TRADER_IB_MASTER_CLIENT_ID": "42"}
        assert master_address_from_env(env) == GatewayAddress("h", 4002, 42)

    def test_an_unset_master_client_id_is_refused_and_never_defaults(self) -> None:
        with pytest.raises(BrokerSettingsError, match="CRUCIBLE_TRADER_IB_MASTER_CLIENT_ID"):
            master_address_from_env(ENV)

    def test_the_traders_own_client_id_is_still_required(self) -> None:
        env = {**ENV, "CRUCIBLE_TRADER_IB_MASTER_CLIENT_ID": "42"}
        del env["CRUCIBLE_TRADER_IB_CLIENT_ID"]
        with pytest.raises(BrokerSettingsError, match="CRUCIBLE_TRADER_IB_CLIENT_ID"):
            master_address_from_env(env)

    def test_a_master_id_equal_to_the_order_capable_id_is_refused(self) -> None:
        env = {**ENV, "CRUCIBLE_TRADER_IB_MASTER_CLIENT_ID": "7"}
        with pytest.raises(BrokerSettingsError, match="must never be it"):
            master_address_from_env(env)

    def test_a_non_integer_master_id_is_refused(self) -> None:
        env = {**ENV, "CRUCIBLE_TRADER_IB_MASTER_CLIENT_ID": "master"}
        with pytest.raises(BrokerSettingsError, match="MASTER_CLIENT_ID must be integers"):
            master_address_from_env(env)


class TestAddress:
    def test_every_missing_variable_is_named_and_nothing_defaults(self) -> None:
        with pytest.raises(BrokerSettingsError, match="CRUCIBLE_TRADER_IB_CLIENT_ID, .*PORT"):
            GatewayAddress.from_env({"CRUCIBLE_TRADER_IB_HOST": "h"})

    def test_a_non_integer_port_is_refused(self) -> None:
        with pytest.raises(BrokerSettingsError, match="integers"):
            GatewayAddress.from_env(
                {
                    "CRUCIBLE_TRADER_IB_HOST": "h",
                    "CRUCIBLE_TRADER_IB_PORT": "paper",
                    "CRUCIBLE_TRADER_IB_CLIENT_ID": "7",
                }
            )

    def test_a_complete_address_resolves(self) -> None:
        assert GatewayAddress.from_env(
            {
                "CRUCIBLE_TRADER_IB_HOST": " h ",
                "CRUCIBLE_TRADER_IB_PORT": "4002",
                "CRUCIBLE_TRADER_IB_CLIENT_ID": "7",
            }
        ) == GatewayAddress("h", 4002, 7)

    def test_the_readiness_timing_defaults_when_unset(self) -> None:
        address = GatewayAddress.from_env(ENV)
        assert (address.ready_deadline_s, address.boot_grace_s) == (READY_DEADLINE_S, BOOT_GRACE_S)
        # The cold-boot reading only holds if the grace outlasts the whole wait.
        assert BOOT_GRACE_S > READY_DEADLINE_S

    def test_the_readiness_timing_is_overridable(self) -> None:
        address = GatewayAddress.from_env(
            {
                **ENV,
                "CRUCIBLE_TRADER_IB_READY_DEADLINE_S": "60",
                "CRUCIBLE_TRADER_IB_BOOT_GRACE_S": " 0 ",
            }
        )
        assert (address.ready_deadline_s, address.boot_grace_s) == (60.0, 0.0)

    @pytest.mark.parametrize("raw", ["soon", "-1", "nan"])
    def test_a_malformed_timing_override_is_refused_not_defaulted(self, raw) -> None:
        with pytest.raises(BrokerSettingsError, match="CRUCIBLE_TRADER_IB_READY_DEADLINE_S"):
            GatewayAddress.from_env({**ENV, "CRUCIBLE_TRADER_IB_READY_DEADLINE_S": raw})

    def test_the_process_environment_is_the_default_source(self, monkeypatch) -> None:
        for var, value in (
            ("CRUCIBLE_TRADER_IB_HOST", "h"),
            ("CRUCIBLE_TRADER_IB_PORT", "1"),
            ("CRUCIBLE_TRADER_IB_CLIENT_ID", "2"),
        ):
            monkeypatch.setenv(var, value)
        assert GatewayAddress.from_env() == GatewayAddress("h", 1, 2)


def test_the_sdk_is_imported_lazily_by_name(monkeypatch) -> None:
    marker = object()
    monkeypatch.setitem(sys.modules, "ib_async", marker)
    assert load_sdk() is marker


class TestPortProbe:
    def test_a_listening_port_is_listening(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            assert port_listening("127.0.0.1", server.getsockname()[1]) is True

    def test_a_closed_port_is_not_listening(self) -> None:
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        assert port_listening("127.0.0.1", port) is False

    def test_a_timed_out_probe_is_not_listening(self, monkeypatch) -> None:
        def stalls(address, timeout):
            raise TimeoutError("timed out")

        monkeypatch.setattr(socket, "create_connection", stalls)
        assert port_listening("127.0.0.1", 4002) is False

    def test_any_other_socket_error_is_a_defect(self, monkeypatch) -> None:
        def unresolvable(address, timeout):
            raise socket.gaierror("Name or service not known")

        monkeypatch.setattr(socket, "create_connection", unresolvable)
        with pytest.raises(socket.gaierror):
            port_listening("no-such-host", 4002)


class TestUptime:
    def test_the_first_field_is_seconds_since_boot(self, tmp_path) -> None:
        path = tmp_path / "uptime"
        path.write_text("58.21 112.40\n")
        assert read_uptime_s(str(path)) == 58.21

    def test_an_unpublished_uptime_is_none(self, tmp_path) -> None:
        assert read_uptime_s(str(tmp_path / "absent")) is None


class TestWaitForPort:
    def test_a_listening_port_returns_without_sleeping(self) -> None:
        clock = FakeMonotonic()
        assert wait_for_port(ADDRESS, probe=Port(0), sleep=clock.sleep, monotonic=clock)
        assert clock.sleeps == []

    def test_it_polls_until_the_port_listens(self) -> None:
        clock, port = FakeMonotonic(), Port(11)
        assert wait_for_port(ADDRESS, probe=port, sleep=clock.sleep, monotonic=clock)
        assert port.probes == 12
        assert clock.sleeps == [READY_POLL_S] * 11

    def test_it_gives_up_at_the_deadline_and_never_sleeps_past_it(self) -> None:
        clock, port = FakeMonotonic(), Port(float("inf"))
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=12.0)
        assert not wait_for_port(address, probe=port, sleep=clock.sleep, monotonic=clock)
        assert clock.sleeps == [5.0, 5.0, 2.0]
        # A final probe at the deadline itself, after the last sleep.
        assert port.probes == 4

    def test_a_zero_deadline_probes_once(self) -> None:
        clock, port = FakeMonotonic(), Port(float("inf"))
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=0.0)
        assert not wait_for_port(address, probe=port, sleep=clock.sleep, monotonic=clock)
        assert (port.probes, clock.sleeps) == (1, [])


def _connect(ib: FakeIB, *, port: Port, uptime_s: float | None) -> FakeMonotonic:
    clock = FakeMonotonic()
    connect(
        ADDRESS,
        readonly=True,
        sdk_loader=FakeSdk(ib),
        probe=port,
        uptime=lambda: uptime_s,
        sleep=clock.sleep,
        monotonic=clock,
    )
    return clock


class TestBootRace:
    """The 10-07 postclose reconcile: connect ~58s after a cold boot, refused."""

    def test_a_gateway_that_opens_inside_the_wait_connects(self) -> None:
        ib, port = FakeIB(), Port(20)
        clock = _connect(ib, port=port, uptime_s=58.0)
        assert ib.connected_with is not None
        assert sum(clock.sleeps) == 20 * READY_POLL_S

    def test_a_port_still_closed_on_a_fresh_box_is_not_ready_not_reauth(self) -> None:
        ib = FakeIB()
        with pytest.raises(GatewayNotReadyError) as raised:
            _connect(ib, port=Port(float("inf")), uptime_s=58.0 + READY_DEADLINE_S)
        message = str(raised.value)
        assert message.startswith(GATEWAY_NOT_READY_PREFIX)
        assert "did not open its API port within 300s" in message
        assert "HUMAN ACTION" not in message and "re-authenticate" not in message
        # The SDK is never asked to connect to a port that never listened.
        assert ib.connected_with is None

    def test_it_is_still_a_session_unavailable_error_for_existing_callers(self) -> None:
        assert issubclass(GatewayNotReadyError, BrokerSessionUnavailableError)

    @pytest.mark.parametrize("error", [ConnectionRefusedError("refused"), TimeoutError("slow")])
    def test_a_refused_api_connect_on_a_fresh_box_is_not_ready(self, error) -> None:
        with pytest.raises(GatewayNotReadyError, match=GATEWAY_NOT_READY_PREFIX):
            _connect(FakeIB(connect_error=error), port=Port(0), uptime_s=120.0)

    def test_an_account_less_session_on_a_fresh_box_is_not_ready(self) -> None:
        ib = FakeIB(accounts=())
        with pytest.raises(GatewayNotReadyError, match="manages no account"):
            _connect(ib, port=Port(0), uptime_s=120.0)
        # Every account-less attempt is disconnected: one at t=0, then one per poll.
        assert ib.disconnected == 1 + READY_DEADLINE_S / READY_POLL_S

    @pytest.mark.parametrize("uptime_s", [BOOT_GRACE_S, LONG_UPTIME_S, None])
    def test_past_the_boot_grace_or_with_no_uptime_it_is_the_human_action(self, uptime_s) -> None:
        with pytest.raises(BrokerSessionUnavailableError) as raised:
            _connect(FakeIB(), port=Port(float("inf")), uptime_s=uptime_s)
        assert not isinstance(raised.value, GatewayNotReadyError)
        assert str(raised.value).startswith(SESSION_UNAVAILABLE_PREFIX)
        assert REAUTH_STEP in str(raised.value)


#: The IBC login dialog of the 2026-12-17 failure (alpha-engine-config-I16299).
RETIRED_DIALOG = (
    "IBC: detected dialog entitled: Login; event=Opened\n"
    "IBC: The version of the application you are running, 1044.1g, is no longer "
    "supported. Please download the current version...\n"
)


def _ibc_log(log_dir: Path, name: str, text: str, mtime: float) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / name
    path.write_text(text)
    os.utime(path, (mtime, mtime))
    return path


def _closed_port_raise(log_dir: Path, *, uptime_s: float | None) -> BaseException:
    """What :func:`connect` raises for a port that never opened."""
    clock = FakeMonotonic()
    ib = FakeIB()
    with pytest.raises(BrokerSessionUnavailableError) as raised:
        connect(
            dataclasses.replace(ADDRESS, ibc_log_dir=log_dir),
            readonly=True,
            sdk_loader=FakeSdk(ib),
            probe=Port(float("inf")),
            uptime=lambda: uptime_s,
            sleep=clock.sleep,
            monotonic=clock,
        )
    assert ib.connected_with is None
    return raised.value


def _closed_port_error(log_dir: Path, *, uptime_s: float | None) -> str:
    return str(_closed_port_raise(log_dir, uptime_s=uptime_s))


class TestRetiredBuild:
    """alpha-engine-config-I16299: IB retired gateway build 1044 on 2026-12-15, the
    port never opened, and the page said "re-authenticate", which was wrong."""

    def test_the_dialog_in_the_newest_ibc_log_names_the_upgrade(self, tmp_path) -> None:
        _ibc_log(tmp_path, "ibc-old.txt", "IBC: Login completed\n", 1_000.0)
        _ibc_log(tmp_path, "ibc-new.txt", RETIRED_DIALOG, 2_000.0)
        message = _closed_port_error(tmp_path, uptime_s=LONG_UPTIME_S)
        assert message.startswith(SESSION_UNAVAILABLE_PREFIX)
        assert RETIRED_BUILD_STEP in message
        assert UPGRADE_STEP in message and "re-authenticate" not in message

    def test_a_retired_build_on_a_fresh_box_is_not_read_as_a_boot_race(self, tmp_path) -> None:
        _ibc_log(tmp_path, "ibc.txt", RETIRED_DIALOG, 2_000.0)
        raised = _closed_port_raise(tmp_path, uptime_s=120.0)
        # Re-running on the same build fails the same way, so not "still starting".
        assert not isinstance(raised, GatewayNotReadyError)
        assert RETIRED_BUILD_STEP in str(raised)

    def test_the_dialog_only_in_an_older_log_is_the_reauth_step(self, tmp_path) -> None:
        _ibc_log(tmp_path, "ibc-old.txt", RETIRED_DIALOG, 1_000.0)
        _ibc_log(tmp_path, "ibc-new.txt", "IBC: Login dialog opened\n", 2_000.0)
        message = _closed_port_error(tmp_path, uptime_s=LONG_UPTIME_S)
        assert REAUTH_STEP in message and RETIRED_BUILD_STEP not in message

    def test_no_log_dir_falls_back_to_the_reauth_step(self, tmp_path) -> None:
        message = _closed_port_error(tmp_path / "absent", uptime_s=LONG_UPTIME_S)
        assert REAUTH_STEP in message and RETIRED_BUILD_STEP not in message

    def test_an_unreadable_log_falls_back_to_the_reauth_step(self, tmp_path, monkeypatch) -> None:
        _ibc_log(tmp_path, "ibc.txt", RETIRED_DIALOG, 2_000.0)

        def unreadable(self, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(self))

        # Patched rather than chmod 000, which root (a CI container) reads anyway.
        monkeypatch.setattr(Path, "open", unreadable)
        assert retired_build_in_ibc_log(tmp_path) is False
        message = _closed_port_error(tmp_path, uptime_s=LONG_UPTIME_S)
        assert REAUTH_STEP in message and RETIRED_BUILD_STEP not in message

    def test_an_empty_log_dir_or_a_log_dir_that_is_a_file_is_false(self, tmp_path) -> None:
        assert retired_build_in_ibc_log(tmp_path) is False
        not_a_dir = _ibc_log(tmp_path, "ibc.txt", RETIRED_DIALOG, 2_000.0)
        assert retired_build_in_ibc_log(not_a_dir) is False

    def test_a_refused_api_connect_is_not_checked_against_the_log(self, tmp_path) -> None:
        # The port opened, so the build was accepted: the dialog is not this failure.
        _ibc_log(tmp_path, "ibc.txt", RETIRED_DIALOG, 2_000.0)
        with pytest.raises(BrokerSessionUnavailableError) as raised:
            connect(
                dataclasses.replace(ADDRESS, ibc_log_dir=tmp_path),
                readonly=True,
                sdk_loader=FakeSdk(FakeIB(connect_error=ConnectionRefusedError("refused"))),
                probe=Port(0),
                uptime=lambda: LONG_UPTIME_S,
            )
        assert REAUTH_STEP in str(raised.value)

    def test_the_log_dir_is_configured_from_the_environment(self) -> None:
        assert GatewayAddress.from_env(ENV).ibc_log_dir == IBC_LOG_DIR
        env = {**ENV, "CRUCIBLE_TRADER_IBC_LOG_DIR": " /srv/ibc/logs "}
        assert GatewayAddress.from_env(env).ibc_log_dir == Path("/srv/ibc/logs")


class TestConnect:
    @pytest.mark.parametrize("error", [ConnectionRefusedError("refused"), TimeoutError("slow")])
    def test_a_refused_or_timed_out_connect_is_the_human_action(self, error) -> None:
        with pytest.raises(BrokerSessionUnavailableError) as raised:
            connect(ADDRESS, readonly=True, sdk_loader=FakeSdk(FakeIB(connect_error=error)))
        assert str(raised.value).startswith(SESSION_UNAVAILABLE_PREFIX)
        assert REAUTH_STEP in str(raised.value)

    def test_any_other_connect_failure_is_a_defect_and_propagates_as_itself(self) -> None:
        with pytest.raises(ValueError, match="bad client id"):
            connect(
                ADDRESS,
                readonly=True,
                sdk_loader=FakeSdk(FakeIB(connect_error=ValueError("bad client id"))),
            )

    def test_a_session_managing_no_account_is_not_logged_in(self) -> None:
        ib = FakeIB(accounts=())
        with pytest.raises(BrokerSessionUnavailableError, match="not logged in"):
            connect(ADDRESS, readonly=True, sdk_loader=FakeSdk(ib))
        assert ib.disconnected == 1

    def test_a_live_account_is_refused(self) -> None:
        ib = FakeIB(accounts=("U1234",))
        with pytest.raises(OrderRefusedError, match="non-paper"):
            connect(ADDRESS, readonly=False, sdk_loader=FakeSdk(ib))
        assert ib.disconnected == 1

    def test_a_paper_session_connects_with_the_requested_readonly_flag(self) -> None:
        ib = FakeIB()
        assert connect(ADDRESS, readonly=True, sdk_loader=FakeSdk(ib)) is ib
        assert ib.connected_with == {
            "host": "127.0.0.1",
            "port": 4002,
            "clientId": 7,
            "timeout": CONNECT_TIMEOUT_S,
            "readonly": True,
        }


class TestReadOnlyBroker:
    def test_reads_delegate(self) -> None:
        ib = FakeIB(positions={"AAA": 3})
        broker = ReadOnlyBroker(ib)
        assert broker.managedAccounts() == ["DU1"]
        assert [p.contract.symbol for p in broker.positions()] == ["AAA"]
        assert [r.tag for r in broker.accountSummary()] == ["TotalCashValue", "NetLiquidation"]

    @pytest.mark.parametrize("name", ["placeOrder", "cancelOrder", "reqGlobalCancel", "client"])
    def test_every_other_attribute_is_refused(self, name) -> None:
        ib = FakeIB()
        with pytest.raises(OrderRefusedError, match="read-only"):
            getattr(ReadOnlyBroker(ib), name)
        assert ib.order_calls == [] and ib.cancel_calls == 0

    def test_it_cannot_be_modified(self) -> None:
        with pytest.raises(OrderRefusedError, match="cannot be modified"):
            ReadOnlyBroker(FakeIB())._client = object()


class FlakyIB(FakeIB):
    """A gateway whose API connect fails with ``errors`` in turn, and whose
    session manages no account for the first ``account_less`` connects, before
    it serves a logged-in paper session."""

    def __init__(self, *, errors=(), account_less: int = 0) -> None:
        super().__init__()
        self.errors = list(errors)
        self.account_less = account_less
        self.attempts = 0
        self.connects = 0

    def connect(self, host, port, clientId, timeout, readonly):  # noqa: N803 - SDK spelling
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        self.connects += 1
        super().connect(host, port, clientId, timeout, readonly)

    def managedAccounts(self):  # noqa: N802 - SDK spelling
        return [] if self.connects <= self.account_less else super().managedAccounts()


class Uptime:
    """Box uptime that counts how often it was read."""

    def __init__(self, seconds: float | None) -> None:
        self.seconds = seconds
        self.reads = 0

    def __call__(self) -> float | None:
        self.reads += 1
        return self.seconds


def _connect_timed(
    ib: FakeIB, *, uptime_s: float | None, address: GatewayAddress = ADDRESS, port=None
) -> tuple[object, FakeMonotonic, Uptime]:
    clock, up = FakeMonotonic(), Uptime(uptime_s)
    client = connect(
        address,
        readonly=True,
        sdk_loader=FakeSdk(ib),
        probe=Port(0) if port is None else port,
        uptime=up,
        sleep=clock.sleep,
        monotonic=clock,
    )
    return client, clock, up


#: The 10-08 23:08Z run: box up 82s, port listening (a proxy accepts TCP before
#: the gateway's login completes), the single SDK connect timed out.
FRESH_UPTIME_S = 82.0


class TestSdkConnectRetry:
    def test_a_healthy_gateway_connects_on_the_first_attempt_and_adds_nothing(self) -> None:
        ib = FlakyIB()
        client, clock, up = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib
        assert (ib.attempts, clock.sleeps, ib.disconnected, up.reads) == (1, [], 0, 0)

    def test_a_timed_out_connect_inside_the_grace_is_retried_until_it_succeeds(self) -> None:
        ib = FlakyIB(errors=[TimeoutError("slow"), ConnectionRefusedError("refused")] * 2)
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib and ib.connected_with is not None
        assert ib.attempts == 5
        assert clock.sleeps == [READY_POLL_S] * 4
        # Each failed attempt's half-open session is dropped before the next.
        assert ib.disconnected == 4

    def test_an_account_less_session_inside_the_grace_is_retried_until_logged_in(self) -> None:
        ib = FlakyIB(account_less=2)
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib
        assert (ib.attempts, ib.disconnected, clock.sleeps) == (3, 2, [READY_POLL_S] * 2)

    def test_retries_stop_at_the_deadline_as_not_ready_and_never_sleep_past_it(self) -> None:
        ib = FlakyIB(errors=[TimeoutError("slow")] * 100)
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=12.0)
        with pytest.raises(GatewayNotReadyError) as raised:
            _connect_timed(ib, uptime_s=FRESH_UPTIME_S, address=address)
        message = str(raised.value)
        assert message.startswith(GATEWAY_NOT_READY_PREFIX)
        assert "TimeoutError: slow" in message and "after 4 attempts over 12s" in message
        assert "HUMAN ACTION" not in message and "re-authenticate" not in message
        assert isinstance(raised.value.__cause__, TimeoutError)
        assert ib.attempts == 4

    def test_the_last_sleep_is_clipped_to_the_deadline(self) -> None:
        clock, up = FakeMonotonic(), Uptime(FRESH_UPTIME_S)
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=12.0)
        with pytest.raises(GatewayNotReadyError):
            connect(
                address,
                readonly=True,
                sdk_loader=FakeSdk(FlakyIB(errors=[TimeoutError("slow")] * 100)),
                probe=Port(0),
                uptime=up,
                sleep=clock.sleep,
                monotonic=clock,
            )
        assert clock.sleeps == [5.0, 5.0, 2.0]
        assert clock.now == 12.0

    def test_the_deadline_is_shared_with_the_port_wait(self) -> None:
        clock = FakeMonotonic()
        ib = FlakyIB(errors=[TimeoutError("slow")] * 100)
        with pytest.raises(GatewayNotReadyError):
            connect(
                ADDRESS,
                readonly=True,
                sdk_loader=FakeSdk(ib),
                probe=Port(10),
                uptime=lambda: FRESH_UPTIME_S,
                sleep=clock.sleep,
                monotonic=clock,
            )
        # 50s waiting for the port, then the SDK retries for the rest: 300s in all.
        assert clock.now == READY_DEADLINE_S
        assert ib.attempts == 1 + (READY_DEADLINE_S - 10 * READY_POLL_S) / READY_POLL_S

    def test_an_account_less_session_to_the_deadline_is_not_ready(self) -> None:
        ib = FlakyIB(account_less=1000)
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=10.0)
        with pytest.raises(GatewayNotReadyError, match="manages no account") as raised:
            _connect_timed(ib, uptime_s=FRESH_UPTIME_S, address=address)
        assert "after 3 attempts" in str(raised.value)
        assert raised.value.__cause__ is None
        assert ib.disconnected == 3

    @pytest.mark.parametrize("uptime_s", [BOOT_GRACE_S, LONG_UPTIME_S, None])
    @pytest.mark.parametrize("account_less", [0, 1])
    def test_past_the_grace_or_with_no_uptime_there_is_one_attempt(
        self, uptime_s, account_less
    ) -> None:
        errors = [] if account_less else [TimeoutError("slow")]
        ib = FlakyIB(errors=errors, account_less=account_less)
        with pytest.raises(BrokerSessionUnavailableError) as raised:
            _connect_timed(ib, uptime_s=uptime_s)
        assert not isinstance(raised.value, GatewayNotReadyError)
        message = str(raised.value)
        assert message.startswith(SESSION_UNAVAILABLE_PREFIX) and REAUTH_STEP in message
        assert "attempts" not in message
        assert ib.attempts == 1

    def test_a_defect_on_a_retry_propagates_as_itself(self) -> None:
        ib = FlakyIB(errors=[TimeoutError("slow"), ValueError("bad client id")])
        with pytest.raises(ValueError, match="bad client id"):
            _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert ib.attempts == 2

    def test_a_live_account_found_after_a_retry_is_still_refused(self) -> None:
        ib = FlakyIB(errors=[TimeoutError("slow")])
        ib.accounts = ["U1234"]
        with pytest.raises(OrderRefusedError, match="non-paper"):
            _connect_timed(ib, uptime_s=FRESH_UPTIME_S)


# ── alpha-engine-config-I12189: a login that is still completing ─────────────
#
# The 2026-10-09 cold start (measured by crucible-executor, I12220): the API
# port opened ~71s after StartInstances and the gateway answered the first
# accepted connect with IB error 10141 -- the paper-trading disclaimer IBC has
# not clicked away yet. `ib_async` then drops the session with a PLAIN
# `ConnectionError("Socket connection broken while connecting")`, which is
# neither of the two exceptions the retry used to read as not-ready, so the
# trader's reconcile failed on it as a defect, with no retry, inside the boot
# grace -- the boot race the readiness wait exists to absorb.

SOCKET_BROKEN = "Socket connection broken while connecting"


class _Event:
    """`ib_async`'s eventkit `Event`, as much of it as `_attempt_session` uses."""

    def __init__(self) -> None:
        self.handlers: list = []

    def connect(self, handler) -> None:
        self.handlers.append(handler)

    def disconnect(self, handler) -> None:
        self.handlers.remove(handler)

    def emit(self, *args) -> None:
        for handler in list(self.handlers):
            handler(*args)


class DisclaimerIB(FlakyIB):
    """A gateway still at the paper-trading disclaimer for its first
    ``disclaimed`` connects: each emits IB error 10141 on ``errorEvent`` and
    then either drops the socket (``drops=True``, what `ib_async` does) or
    returns a connected session anyway."""

    def __init__(
        self, *, disclaimed: int, drops: bool = True, code: int = IB_ERROR_PAPER_DISCLAIMER
    ) -> None:
        super().__init__()
        self.errorEvent = _Event()
        self.disclaimed = disclaimed
        self.drops = drops
        self.code = code

    def connect(self, host, port, clientId, timeout, readonly):  # noqa: N803 - SDK spelling
        if self.attempts < self.disclaimed:
            self.errorEvent.emit(-1, self.code, "an IB error message")
            if self.drops:
                self.attempts += 1
                raise ConnectionError(SOCKET_BROKEN)
        super().connect(host, port, clientId, timeout, readonly)


class TestLoginStillCompleting:
    @pytest.mark.parametrize(
        "error",
        [ConnectionError(SOCKET_BROKEN), ConnectionResetError("reset"), BrokenPipeError("pipe")],
    )
    def test_a_dropped_api_session_inside_the_grace_is_retried(self, error) -> None:
        ib = FlakyIB(errors=[error, error])
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib and ib.connected_with is not None
        assert (ib.attempts, ib.disconnected, clock.sleeps) == (3, 2, [READY_POLL_S] * 2)

    def test_the_disclaimer_drop_is_retried_until_the_login_completes(self) -> None:
        ib = DisclaimerIB(disclaimed=3)
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib and ib.connected_with is not None
        assert ib.attempts == 4 and clock.sleeps == [READY_POLL_S] * 3
        # The error handler is detached after every attempt, never accumulated.
        assert ib.errorEvent.handlers == []

    def test_a_connect_that_returns_through_the_disclaimer_is_dropped_and_retried(self) -> None:
        ib = DisclaimerIB(disclaimed=2, drops=False)
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib
        assert (ib.attempts, ib.disconnected, clock.sleeps) == (3, 2, [READY_POLL_S] * 2)
        assert ib.errorEvent.handlers == []

    def test_a_disclaimer_to_the_deadline_is_not_ready_and_names_the_disclaimer(self) -> None:
        ib = DisclaimerIB(disclaimed=1000)
        address = GatewayAddress("127.0.0.1", 4002, 7, ready_deadline_s=10.0)
        with pytest.raises(GatewayNotReadyError) as raised:
            _connect_timed(ib, uptime_s=FRESH_UPTIME_S, address=address)
        message = str(raised.value)
        assert message.startswith(GATEWAY_NOT_READY_PREFIX)
        assert f"IB error {IB_ERROR_PAPER_DISCLAIMER}" in message and SOCKET_BROKEN in message
        assert "after 3 attempts" in message
        assert "HUMAN ACTION" not in message and "re-authenticate" not in message
        assert isinstance(raised.value.__cause__, ConnectionError)

    @pytest.mark.parametrize("uptime_s", [BOOT_GRACE_S, LONG_UPTIME_S, None])
    def test_past_the_grace_a_dropped_session_is_the_human_action_in_one_attempt(
        self, uptime_s
    ) -> None:
        ib = FlakyIB(errors=[ConnectionError(SOCKET_BROKEN)])
        with pytest.raises(BrokerSessionUnavailableError) as raised:
            _connect_timed(ib, uptime_s=uptime_s)
        assert not isinstance(raised.value, GatewayNotReadyError)
        assert REAUTH_STEP in str(raised.value) and SOCKET_BROKEN in str(raised.value)
        assert ib.attempts == 1

    def test_an_unrelated_error_code_on_a_connect_is_not_read_as_the_disclaimer(self) -> None:
        # 2104 "Market data farm connection is OK" arrives on every healthy connect.
        ib = DisclaimerIB(disclaimed=1, drops=False, code=2104)
        client, clock, _ = _connect_timed(ib, uptime_s=FRESH_UPTIME_S)
        assert client is ib
        assert (ib.attempts, ib.disconnected, clock.sleeps) == (1, 0, [])


# --- IB warning 2172 on the trader's own session (alpha-engine-config-I16368) ---

WARNING_2172 = "API version will be desupported on 20261215. Please upgrade."


class DesupportIB(FakeIB):
    """A gateway that emits IB warning 2172 during the connect handshake."""

    def __init__(self, *, drops: bool = False) -> None:
        super().__init__()
        self.errorEvent = _Event()
        self.drops = drops
        self.events: list[str] = []

    def connect(self, host, port, clientId, timeout, readonly):  # noqa: N803 - SDK spelling
        self.errorEvent.emit(-1, IB_WARNING_DESUPPORT, WARNING_2172)
        self.events.append("connect returned")
        if self.drops:
            raise ConnectionError(SOCKET_BROKEN)
        super().connect(host, port, clientId, timeout, readonly)


class TestDesupportWarning:
    def _launch(self, ib: DesupportIB, texts: list[str]):
        def launch(text: str) -> None:
            # Launched after the SDK connect returned, never inside its callback.
            assert ib.events == ["connect returned"]
            texts.append(text)

        return launch

    def test_the_trader_session_launches_the_2172_report_after_the_connect(
        self, monkeypatch
    ) -> None:
        import crucible_trader.ib_desupport as desupport

        ib, texts = DesupportIB(), []
        monkeypatch.setattr(desupport, "_launch_replay", self._launch(ib, texts))
        clock = FakeMonotonic()
        client = connect(
            ADDRESS,
            readonly=True,
            sdk_loader=FakeSdk(ib),
            probe=Port(0),
            uptime=Uptime(LONG_UPTIME_S),
            sleep=clock.sleep,
            monotonic=clock,
        )
        assert client is ib and ib.errorEvent.handlers == []
        assert texts == [WARNING_2172]

    def test_an_explicit_launch_gets_the_report_even_when_the_connect_fails(self) -> None:
        ib, texts = DesupportIB(drops=True), []
        clock = FakeMonotonic()
        with pytest.raises(BrokerSessionUnavailableError):
            connect(
                ADDRESS,
                readonly=True,
                sdk_loader=FakeSdk(ib),
                probe=Port(0),
                uptime=Uptime(LONG_UPTIME_S),
                sleep=clock.sleep,
                monotonic=clock,
                desupport_launch=self._launch(ib, texts),
            )
        assert texts == [WARNING_2172] and ib.errorEvent.handlers == []

    def test_the_order_path_does_not_import_krepis_or_the_box_senders(self) -> None:
        """The broker session (the order router, the kill switch) loads no alert
        sender until a 2172 report is due, and then only in the replay child."""
        code = (
            "import sys, crucible_trader.broker_session; "
            "print(sorted(m for m in sys.modules "
            "if m.split('.')[0] == 'krepis' or m == 'crucible_trader.box.notify'))"
        )
        done = subprocess.run(  # noqa: S603 -- our own interpreter
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
        )
        assert done.stdout.strip() == "[]"
