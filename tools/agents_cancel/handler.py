from backend import subagents


async def run(ids: list | str) -> str:
    return await subagents.cancel(ids)
