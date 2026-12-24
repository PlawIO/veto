import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from veto import Veto, VetoOptions
from veto.cloud.policy_cache import PolicyCache
from veto.cloud.types import ValidationResponse


def make_mock_client(response=None):
    client = MagicMock()
    client.fetch_policy = AsyncMock(return_value=response)
    client.log_decision = MagicMock()
    return client


DETERMINISTIC_POLICY = {
    "toolName": "send_email",
    "mode": "deterministic",
    "constraints": [{"argumentName": "to", "enabled": True, "regex": "^[^@]+@[^@]+$"}],
    "version": 1,
}

LLM_POLICY = {
    "toolName": "execute_trade",
    "mode": "llm",
    "constraints": [],
    "version": 1,
}

POLICY_WITH_RATE_LIMITS = {
    **DETERMINISTIC_POLICY,
    "rateLimits": {"callLimits": [{"maxCalls": 10, "windowSeconds": 60}]},
}


class TestPolicyCache:
    def test_return_none_on_cache_miss(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client)
        assert cache.get("send_email") is None

    @pytest.mark.asyncio
    async def test_return_cached_policy_after_background_fetch(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client)

        cache.get("send_email")  # triggers background fetch
        await asyncio.sleep(0.1)

        result = cache.get("send_email")
        assert result is not None
        assert result.tool_name == "send_email"
        assert result.mode == "deterministic"
        assert len(result.constraints) == 1

    @pytest.mark.asyncio
    async def test_cache_llm_policies(self):
        client = make_mock_client(LLM_POLICY)
        cache = PolicyCache(client)

        cache.get("execute_trade")
        await asyncio.sleep(0.1)

        result = cache.get("execute_trade")
        assert result is not None
        assert result.mode == "llm"

    @pytest.mark.asyncio
    async def test_detect_rate_limits(self):
        client = make_mock_client(POLICY_WITH_RATE_LIMITS)
        cache = PolicyCache(client)

        cache.get("send_email")
        await asyncio.sleep(0.1)

        result = cache.get("send_email")
        assert result is not None
        assert result.has_rate_limits is True

    @pytest.mark.asyncio
    async def test_detect_session_constraints(self):
        policy = {**DETERMINISTIC_POLICY, "sessionConstraints": {"maxCalls": 5}}
        client = make_mock_client(policy)
        cache = PolicyCache(client)

        cache.get("send_email")
        await asyncio.sleep(0.1)

        result = cache.get("send_email")
        assert result is not None
        assert result.has_session_constraints is True

    @pytest.mark.asyncio
    async def test_return_stale_and_trigger_refresh(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client, fresh_seconds=0.05, max_seconds=0.5)

        cache.get("send_email")
        await asyncio.sleep(0.1)
        assert cache.get("send_email") is not None

        # Wait past fresh time
        await asyncio.sleep(0.1)
        client.fetch_policy.reset_mock()

        result = cache.get("send_email")
        assert result is not None  # returns stale value
        await asyncio.sleep(0.1)
        client.fetch_policy.assert_called_once()

    @pytest.mark.asyncio
    async def test_return_none_when_fully_expired(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client, fresh_seconds=0.05, max_seconds=0.1)

        cache.get("send_email")
        await asyncio.sleep(0.05)
        assert cache.get("send_email") is not None

        await asyncio.sleep(0.2)
        result = cache.get("send_email")
        assert result is None

    @pytest.mark.asyncio
    async def test_handle_fetch_failure(self):
        client = make_mock_client(None)
        cache = PolicyCache(client)

        cache.get("nonexistent")
        await asyncio.sleep(0.1)

        assert cache.get("nonexistent") is None

    @pytest.mark.asyncio
    async def test_invalidate_specific_tool(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client)

        cache.get("send_email")
        await asyncio.sleep(0.1)
        assert cache.get("send_email") is not None

        cache.invalidate("send_email")
        assert cache.get("send_email") is None

    @pytest.mark.asyncio
    async def test_invalidate_all(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client)

        cache.get("send_email")
        await asyncio.sleep(0.1)
        assert cache.get("send_email") is not None

        cache.invalidate_all()
        assert cache.get("send_email") is None

    @pytest.mark.asyncio
    async def test_no_duplicate_concurrent_refreshes(self):
        client = make_mock_client(DETERMINISTIC_POLICY)
        cache = PolicyCache(client)

        cache.get("send_email")
        cache.get("send_email")
        cache.get("send_email")

        await asyncio.sleep(0.1)
        assert client.fetch_policy.call_count == 1


class TestWhoDecides:
    """A cached policy can refuse a call, but only the server can let one run."""

    async def decide_twice(self, server, arguments, *constraints):
        """The answers before and after the policy is cached."""
        veto = await Veto.init(VetoOptions(api_key="k", mode="strict", log_level="silent"))
        client = make_mock_client(
            {"toolName": "send", "mode": "deterministic", "version": 1, "constraints": list(constraints)}
        )
        client.validate = AsyncMock(return_value=ValidationResponse(decision=server))
        veto._cloud_client = client
        veto._policy_cache = PolicyCache(client)

        answers = []
        for _ in range(2):
            answers.append((await veto.guard("send", arguments)).decision)
            await asyncio.sleep(0.01)
        return answers, client

    @pytest.mark.parametrize(
        ("limit", "value"),
        [
            ({"notRegex": "rm -rf"}, "rm -rf /"),
            ({"notRegex": "PROD", "caseInsensitive": True}, "prod"),
            ({"notEnum": ["production"]}, "production"),
            ({"mustBe": True}, False),
            ({"in": ["US"]}, "KP"),
            ({"notIn": ["KP"]}, "KP"),
            ({"dynamicMaximum": "arguments.balance"}, 900),
            ({"maximum": 1000}, 5),
            ({"enum": ["prod"]}, "prod"),
        ],
    )
    async def test_the_server_decides_when_the_cached_policy_does_not_refuse(self, limit, value):
        answers, client = await self.decide_twice("deny", {"value": value}, {"argumentName": "value", **limit})
        assert answers == ["deny", "deny"]
        assert client.validate.await_count == 2
        client.log_decision.assert_not_called()

    @pytest.mark.parametrize("value", [5000, "5000", [5000], {"value": 5000}])
    async def test_the_cached_policy_refuses_a_call_that_breaks_a_limit(self, value):
        limit = {"argumentName": "value", "maximum": 1000}
        answers, client = await self.decide_twice("allow", {"value": value}, limit)
        assert answers == ["allow", "deny"]
        assert client.validate.await_count == 1
        [[logged]] = [call.args for call in client.log_decision.call_args_list]
        assert (logged["decision"], logged["source"]) == ("deny", "client")

    @pytest.mark.parametrize("others", [[], [{"argumentName": "value", "maximum": 2000}]])
    async def test_the_server_asks_for_the_approval_that_a_broken_limit_needs(self, others):
        limit = {"argumentName": "value", "maximum": 1000, "action": "require_approval"}
        answers, client = await self.decide_twice("require_approval", {"value": 5000}, *others, limit)
        assert answers == ["require_approval", "require_approval"]
        client.log_decision.assert_not_called()

    @pytest.mark.parametrize(
        ("limit", "value"),
        [
            ({"enum": ["US"], "caseInsensitive": True}, "us"),
            ({"enum": ["1", "2"]}, 2),
            ({"enum": ["name", "email"]}, ["name"]),
        ],
    )
    async def test_the_server_decides_about_values_it_may_compare_in_its_own_way(self, limit, value):
        answers, _ = await self.decide_twice("allow", {"value": value}, {"argumentName": "value", **limit})
        assert answers == ["allow", "allow"]
