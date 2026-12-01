"""The default sign-in limiter: a bounded fixed window per client."""

import argparse

import pytest

from hinoki import Access, Hinoki, Mount, errors, serve
from hinoki.admin import Admin
from hinoki.admin.users import AdminAccounts, limits
from hinoki.admin.users.limits import (
    FREE_FAILURES,
    DatabaseLoginWindow,
    LoginWindow,
    UserBackoff,
    window_key,
)
from hinoki.auth import BaseAuth
from hinoki.ratelimit import RateLimitContext
from hinoki.serve import warn_admin_login_window
from hinoki.wsgi import WSGIAdapter


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def context(client: str | None) -> RateLimitContext:
    return RateLimitContext("POST", "/admin/login", client, None, lambda kind: kind)


def test_the_window_refuses_with_the_seconds_left_and_then_reopens() -> None:
    clock = Clock()
    policy = LoginWindow(limit=2, window=60, clock=clock)
    policy.check(context("203.0.113.1"))
    policy.check(context("203.0.113.1"))
    clock.now += 10

    with pytest.raises(errors.TooManyRequests) as refused:
        policy.check(context("203.0.113.1"))
    policy.check(context("203.0.113.2"))  # another address has its own window
    clock.now += 60
    policy.check(context("203.0.113.1"))  # the window ended

    assert refused.value.retry_after == 51


def test_an_ipv6_host_counts_by_its_64_prefix() -> None:
    policy = LoginWindow(limit=1, window=60, clock=Clock())
    policy.check(context("2001:db8:1:2::1"))

    with pytest.raises(errors.TooManyRequests):
        policy.check(context("2001:db8:1:2:ffff::9"))  # same /64
    policy.check(context("2001:db8:1:3::1"))  # another /64
    assert window_key("not an address") == "not an address"


def test_ipv4_mapped_addresses_share_only_their_ipv4_hosts_window() -> None:
    policy = LoginWindow(limit=1, window=60, clock=Clock())
    policy.check(context("::ffff:203.0.113.1"))
    policy.check(context("::ffff:198.51.100.2"))

    with pytest.raises(errors.TooManyRequests):
        policy.check(context("203.0.113.1"))


def test_clients_without_an_address_share_a_larger_window() -> None:
    policy = LoginWindow(limit=2, window=60, clock=Clock())

    for _ in range(2 * limits.UNKNOWN_FACTOR):
        policy.check(context(None))
    with pytest.raises(errors.TooManyRequests):
        policy.check(context(None))
    policy.check(context("203.0.113.1"))  # a known address is unaffected


def test_the_table_never_exceeds_its_bound_and_drops_the_oldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "MAX_CLIENTS", 3)
    clock = Clock()
    policy = LoginWindow(limit=5, window=60, clock=clock)
    for index in range(5):  # all inside one window: nothing has expired
        clock.now += 1
        policy.check(context(f"198.51.100.{index}"))

    assert list(policy.windows) == [
        f"/admin/login|198.51.100.{index}" for index in (2, 3, 4)
    ]


def test_a_full_table_never_forgets_a_blocked_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "MAX_CLIENTS", 2)
    clock = Clock()
    policy = LoginWindow(limit=1, window=60, clock=clock)
    policy.check(context("198.51.100.1"))  # now blocked
    clock.now += 1
    policy.check(context("198.51.100.2"))

    with pytest.raises(errors.TooManyRequests):
        policy.check(context("198.51.100.3"))  # would have evicted the block
    with pytest.raises(errors.TooManyRequests):
        policy.check(context("198.51.100.1"))
    clock.now += 60
    policy.check(context("198.51.100.3"))  # the oldest block has expired


def test_expired_windows_leave_the_table() -> None:
    clock = Clock()
    policy = LoginWindow(limit=5, window=60, clock=clock)
    policy.check(context("198.51.100.1"))
    clock.now += 61

    policy.check(context("198.51.100.2"))

    assert list(policy.windows) == ["/admin/login|198.51.100.2"]


def test_sign_in_and_password_change_count_apart() -> None:
    policy = LoginWindow(limit=1, window=60, clock=Clock())
    policy.check(context("203.0.113.1"))
    other = RateLimitContext(
        "POST", "/admin/password", "203.0.113.1", None, lambda kind: kind
    )

    policy.check(other)  # its own window
    with pytest.raises(errors.TooManyRequests):
        policy.check(context("203.0.113.1"))


def test_a_user_is_delayed_after_repeated_failures_from_any_address() -> None:
    clock = Clock()
    backoff = UserBackoff(clock=clock)
    for _ in range(FREE_FAILURES):
        backoff.check("ada")
        backoff.failed("ada")
    backoff.check("ada")  # the free failures carry no delay
    backoff.failed("ada")

    with pytest.raises(errors.TooManyRequests):
        backoff.check("ada")
    backoff.check("grace")  # other names are unaffected
    clock.now += 3
    backoff.check("ada")
    backoff.succeeded("ada")
    assert "ada" not in backoff.failures


def test_multi_worker_warns_only_for_in_memory_login_window(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "s" * 40

    class Nobody(BaseAuth[str]):
        async def authenticate(self, credentials: object) -> None:
            return None

    # Default LoginWindow mounted under a Mount warns when workers > 1.
    app_default = Hinoki(include=[Mount("/ops", Admin(secret=secret))])
    warn_admin_login_window(app_default, workers=1)
    assert capsys.readouterr().err == ""

    warn_admin_login_window(app_default, workers=4)
    err = capsys.readouterr().err
    assert "LoginWindow" in err
    assert "4 workers" in err
    assert "DatabaseLoginWindow" in err

    # DatabaseLoginWindow does not warn.
    app_db = Hinoki(
        include=[
            Admin(
                secret=secret,
                users=AdminAccounts(login_limit=DatabaseLoginWindow()),
            )
        ]
    )
    warn_admin_login_window(app_db, workers=4)
    assert capsys.readouterr().err == ""

    # Custom access without AdminAccounts does not warn.
    app_access = Hinoki(include=[Admin(secret=secret, access=Access(auth=Nobody()))])
    warn_admin_login_window(app_access, workers=4)
    assert capsys.readouterr().err == ""


def test_run_wsgi_warns_for_multi_worker_in_memory_login_window(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = Hinoki(include=[Admin(secret="s" * 40)])
    adapter = WSGIAdapter(app)

    monkeypatch.setattr(serve, "load_wsgi_target", lambda _target: adapter)
    monkeypatch.setattr(serve, "choose_server", lambda *_args: "granian")
    monkeypatch.setattr(serve, "run_granian", lambda *_args, **_kwargs: 0)

    args = argparse.Namespace(target="demo:wsgi", workers=3, interface="wsgi")
    assert serve.run_wsgi(args, reload=False) == 0
    err = capsys.readouterr().err
    assert "LoginWindow" in err
    assert "3 workers" in err
