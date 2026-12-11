"""Thin Claude wrapper for the agent: one structured call, returns the parsed object and token usage."""

from __future__ import annotations

from typing import Protocol, TypeVar

from pydantic import BaseModel

from stockbot.usage import TokenUsage

T = TypeVar("T", bound=BaseModel)


class AgentLLMError(RuntimeError):
    pass


class AgentLLM(Protocol):
    provider: str
    model_name: str

    def structured(self, system: str, user: str, output_type: type[T], max_tokens: int = 3000) -> tuple[T, TokenUsage]: ...


class ClaudeAgentLLM:
    provider = "anthropic"

    def __init__(self, api_key: str, model: str, timeout: float = 120.0) -> None:
        from anthropic import Anthropic

        self.model_name = model
        self._client = Anthropic(api_key=api_key, timeout=timeout, max_retries=3)

    def structured(self, system: str, user: str, output_type: type[T], max_tokens: int = 3000) -> tuple[T, TokenUsage]:
        try:
            msg = self._client.messages.parse(
                model=self.model_name,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=output_type,
            )
        except Exception as e:
            raise AgentLLMError(f"Claude request failed: {e}") from e
        usage = TokenUsage(msg.usage.input_tokens, msg.usage.output_tokens) if msg.usage else TokenUsage(0, 0)
        if msg.stop_reason == "max_tokens" or msg.parsed_output is None:
            err = AgentLLMError(f"no usable output (stop_reason={msg.stop_reason})")
            err.usage = usage  # still billed
            raise err
        return msg.parsed_output, usage


class OpenAIAgentLLM:
    provider = "openai"

    def __init__(self, api_key: str, model: str, timeout: float = 120.0) -> None:
        from openai import OpenAI

        self.model_name = model
        self._client = OpenAI(api_key=api_key, timeout=timeout, max_retries=3)

    def structured(self, system: str, user: str, output_type: type[T], max_tokens: int = 3000) -> tuple[T, TokenUsage]:
        try:
            r = self._client.responses.parse(
                model=self.model_name, instructions=system, input=user,
                text_format=output_type, max_output_tokens=max_tokens,
            )
        except Exception as e:
            raise AgentLLMError(f"OpenAI request failed: {e}") from e
        usage = TokenUsage(r.usage.input_tokens, r.usage.output_tokens) if r.usage else TokenUsage(0, 0)
        if r.output_parsed is None:
            err = AgentLLMError("no usable output")
            err.usage = usage
            raise err
        return r.output_parsed, usage


def make_agent_llm(provider: str, model: str, anthropic_key: str, openai_key: str) -> AgentLLM:
    if provider == "anthropic":
        if not anthropic_key:
            raise AgentLLMError("ANTHROPIC_API_KEY must be set for an anthropic agent")
        return ClaudeAgentLLM(anthropic_key, model)
    if provider == "openai":
        if not openai_key:
            raise AgentLLMError("OPENAI_API_KEY must be set for an openai agent")
        return OpenAIAgentLLM(openai_key, model)
    raise AgentLLMError(f"agent provider must be anthropic or openai (got {provider!r})")
