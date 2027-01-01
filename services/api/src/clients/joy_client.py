import asyncio

from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, Runner, RunResult, TResponseInputItem
from openai import AsyncOpenAI

from src.config import JoyConfig


class JoyClient:
    """Keep SDK settings local to this Flask app and HTTP connections local to each event loop."""

    def __init__(self, config: JoyConfig):
        self.config = config

    async def run(self, agent: Agent, messages: list[TResponseInputItem]) -> RunResult:
        config = self.config
        async with asyncio.timeout(config.timeout_seconds), AsyncOpenAI(
            api_key=config.api_key.get_secret_value(),
            timeout=config.timeout_seconds,
            max_retries=config.max_retries,
        ) as client:
            run_config = RunConfig(
                model=OpenAIResponsesModel(model=config.model, openai_client=client),
                model_settings=ModelSettings(
                    max_tokens=config.max_output_tokens, store=config.store, parallel_tool_calls=False,
                ),
                tracing_disabled=config.tracing_disabled,
                trace_include_sensitive_data=config.trace_include_sensitive_data,
            )
            return await Runner.run(agent, messages, run_config=run_config, max_turns=config.max_turns)
