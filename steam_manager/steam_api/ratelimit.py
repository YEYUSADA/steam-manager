"""统一限速与指数退避重试装饰器。

所有对 Steam（及第三方汇率）的 HTTP 调用都经由 :func:`with_retry` 包裹：

* 首次尝试前：随机延迟 ``[min_delay, max_delay]`` 秒（默认 1–2 秒，模拟人工节奏，
  降低触发 Steam 限流的概率）；
* 失败（仅限可重试异常）后：第 n 次重试前等待
  ``min(backoff_base * 2 ** (n - 1) + jitter, max_backoff)`` 秒；
* 总尝试次数 = ``max_retries + 1``；全部失败抛出 :class:`SteamTransientError`。

装饰器既可用于普通函数，也可用于方法：若被装饰对象（``self``）带有
``retry_policy`` 属性，则优先使用实例级策略。
"""

from __future__ import annotations

import functools
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, TypeVar, Union, cast

import httpx

from steam_manager.steam_api.errors import SteamTransientError

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True)
class RetryPolicy:
    """限速与重试策略（秒）。"""

    min_delay: float = 1.0
    max_delay: float = 2.0
    max_retries: int = 3
    backoff_base: float = 1.5
    max_backoff: float = 20.0
    jitter: float = 0.5

    def validate(self) -> None:
        """校验参数合法性，避免负延迟 / 负重试次数导致死循环。"""
        if self.min_delay < 0 or self.max_delay < self.min_delay:
            raise ValueError("延迟区间非法：需满足 0 <= min_delay <= max_delay")
        if self.max_retries < 0:
            raise ValueError("max_retries 不能为负")
        if self.backoff_base <= 0:
            raise ValueError("backoff_base 必须为正数")


_DEFAULT_POLICY = RetryPolicy()


def get_default_policy() -> RetryPolicy:
    """返回全局默认策略。"""
    return _DEFAULT_POLICY


def configure_default_policy(policy: RetryPolicy) -> None:
    """覆盖全局默认策略（CLI 启动时从配置文件注入）。

    Args:
        policy: 新策略，内部会先做合法性校验。
    """
    global _DEFAULT_POLICY
    policy.validate()
    _DEFAULT_POLICY = policy


def policy_from_config(config: Any) -> RetryPolicy:
    """从 Config 读取 ``http.*`` 字段构造策略。

    Args:
        config: :class:`steam_manager.config.Config` 实例

    Returns:
        校验后的 RetryPolicy。
    """
    policy = RetryPolicy(
        min_delay=float(config.get("http.min_delay_seconds", 1.0)),
        max_delay=float(config.get("http.max_delay_seconds", 2.0)),
        max_retries=int(config.get("http.max_retries", 3)),
        backoff_base=float(config.get("http.backoff_base_seconds", 1.5)),
    )
    policy.validate()
    return policy


def compute_backoff(policy: RetryPolicy, retry_index: int, rng: random.Random) -> float:
    """计算第 ``retry_index`` 次重试（从 1 开始）前的退避时间。

    Args:
        policy: 重试策略
        retry_index: 第几次重试，1 表示首次失败后的等待
        rng: 随机源（注入以便测试确定化）

    Returns:
        等待秒数 = ``min(base * 2^(retry_index-1) + jitter, max_backoff)``。
    """
    base = policy.backoff_base * (2 ** (retry_index - 1))
    return min(base + rng.uniform(0.0, policy.jitter), policy.max_backoff)


def with_retry(
    func: Optional[F] = None,
    *,
    policy: Optional[RetryPolicy] = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: Optional[random.Random] = None,
) -> Union[F, Callable[[F], F]]:
    """限速 + 指数退避重试装饰器。

    可作 ``@with_retry`` 或 ``@with_retry(policy=..., sleep=..., rng=...)`` 使用。

    Args:
        func: 被装饰函数（直接使用时由 Python 传入）
        policy: 固定策略；为 None 时依次回退到实例 ``retry_policy``、全局默认策略
        sleep: 睡眠函数（测试可注入假实现）
        rng: 随机源（测试可注入固定种子 Random）

    Returns:
        装饰后的函数。

    Raises:
        SteamTransientError: 所有尝试均失败后抛出，``__cause__`` 指向最后一次异常。
        SteamError: 不可重试的 Steam 错误原样透传。
    """
    random_source = rng or random.Random()

    def decorator(target: F) -> F:
        @functools.wraps(target)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            bound_policy = (
                policy
                or getattr(args[0], "retry_policy", None)
                or get_default_policy()
            )
            if not isinstance(bound_policy, RetryPolicy):  # pragma: no cover - 防御性检查
                bound_policy = get_default_policy()
            bound_policy.validate()
            last_exc: Optional[BaseException] = None
            total_attempts = bound_policy.max_retries + 1
            for attempt in range(total_attempts):
                # 首次尝试：随机限速；重试：指数退避（前一次失败后等待）
                delay = (
                    random_source.uniform(bound_policy.min_delay, bound_policy.max_delay)
                    if attempt == 0
                    else compute_backoff(bound_policy, attempt, random_source)
                )
                if delay > 0:
                    sleep(delay)
                try:
                    return target(*args, **kwargs)
                except (SteamTransientError, httpx.TransportError, httpx.TimeoutException) as exc:
                    last_exc = exc
                    if attempt + 1 < total_attempts:
                        logger.warning(
                            "%s 第 %d/%d 次尝试失败：%s；准备退避重试",
                            getattr(target, "__name__", "call"),
                            attempt + 1,
                            total_attempts,
                            exc,
                        )
                    continue
                # 其余异常（SteamAuthError 等）不重试，直接向上抛
            raise SteamTransientError(
                f"{getattr(target, '__name__', 'call')} 重试 {bound_policy.max_retries} 次后仍失败：{last_exc}"
            ) from last_exc

        return cast(F, wrapper)

    if func is not None:
        return decorator(func)
    return decorator
