"""限速/指数退避装饰器测试。"""

from __future__ import annotations

import random

import pytest

from steam_manager.steam_api.errors import (
    SteamAuthError,
    SteamError,
    SteamTransientError,
)
from steam_manager.steam_api.ratelimit import RetryPolicy, with_retry


def test_first_attempt_random_delay_then_exponential_backoff():
    sleeps = []
    rng = random.Random(42)
    calls = {"n": 0}
    policy = RetryPolicy(min_delay=1.0, max_delay=2.0, max_retries=3, backoff_base=1.5, jitter=0.0)

    @with_retry(policy=policy, sleep=sleeps.append, rng=rng)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 4:
            raise SteamTransientError("boom")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 4
    assert 1.0 <= sleeps[0] <= 2.0
    assert sleeps[1:] == pytest.approx([1.5, 3.0, 6.0])  # 第 1/2/3 次重试前


def test_exhausted_retries_raise_transient_with_cause_after_max_retries_plus_one_attempts():
    sleeps = []
    calls = {"n": 0}
    policy = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=3, backoff_base=2.0, jitter=0.0)

    @with_retry(policy=policy, sleep=sleeps.append, rng=random.Random(1))
    def always_fail():
        calls["n"] += 1
        raise SteamTransientError("still failing")

    with pytest.raises(SteamTransientError) as excinfo:
        always_fail()
    assert calls["n"] == 4  # 1 次首次 + 3 次重试
    assert sleeps == pytest.approx([2.0, 4.0, 8.0])
    assert isinstance(excinfo.value.__cause__, SteamTransientError)
    assert "重试 3 次后仍失败" in str(excinfo.value)


def test_backoff_is_capped_by_max_backoff_and_includes_jitter():
    sleeps = []
    policy = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=4, backoff_base=10.0, max_backoff=25.0, jitter=1.0)

    @with_retry(policy=policy, sleep=sleeps.append, rng=random.Random(7))
    def fail():
        raise SteamTransientError("x")

    with pytest.raises(SteamTransientError):
        fail()
    # 首次尝试延迟为 0 → 不调用 sleep；随后 4 次重试分别 10+j、20+j、25、25
    assert len(sleeps) == 4
    assert all(delay <= 25.0 for delay in sleeps)
    assert sleeps[2] == pytest.approx(25.0)
    assert sleeps[3] == pytest.approx(25.0)
    assert 10.0 <= sleeps[0] <= 11.0


def test_non_retryable_steam_error_is_not_retried():
    sleeps = []
    calls = {"n": 0}
    policy = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=3, jitter=0.0)

    @with_retry(policy=policy, sleep=sleeps.append, rng=random.Random(1))
    def forbidden():
        calls["n"] += 1
        raise SteamAuthError("cookie expired")

    with pytest.raises(SteamAuthError):
        forbidden()
    assert calls["n"] == 1


def test_instance_policy_from_self_is_used():
    sleeps = []
    policy = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=1, backoff_base=3.0, jitter=0.0)

    class Client:
        retry_policy = policy

        def __init__(self) -> None:
            self.calls = 0

        @with_retry(sleep=sleeps.append, rng=random.Random(1))
        def call(self):
            self.calls += 1
            if self.calls == 1:
                raise SteamTransientError("temporary")
            return "done"

    client = Client()
    assert client.call() == "done"
    assert sleeps == pytest.approx([3.0])  # 首次 0，重试退避 base*2^0


def test_plain_steam_error_propagates_unchanged():
    @with_retry(policy=RetryPolicy(min_delay=0, max_delay=0, max_retries=2, jitter=0), sleep=lambda s: None)
    def bad():
        raise SteamError("permanent")

    with pytest.raises(SteamError, match="permanent"):
        bad()


def test_invalid_policy_rejected():
    with pytest.raises(ValueError):
        RetryPolicy(min_delay=2.0, max_delay=1.0).validate()
    with pytest.raises(ValueError):
        RetryPolicy(max_retries=-1).validate()
    with pytest.raises(ValueError):
        RetryPolicy(backoff_base=0).validate()
