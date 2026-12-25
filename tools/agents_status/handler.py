from backend import subagents


async def run(ids: list | None = None) -> str:
    return await subagents.status(ids)
