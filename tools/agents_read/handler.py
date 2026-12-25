from backend import subagents


async def run(id: int, offset: int = 0, limit: int | None = None) -> str:
    return await subagents.read(id, offset, limit)
