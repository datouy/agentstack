"""Minimal OpenAI Agents SDK agent; replaykit supplies the offline provider URL."""

from __future__ import annotations

import asyncio

from agents import Agent, Runner


async def main() -> None:
    agent = Agent(
        name="release-checker",
        instructions="Read the requested repository change and report concrete risks.",
    )
    result = await Runner.run(agent, "Summarize the risk in this repository.")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
