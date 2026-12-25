from backend import subagents


async def run(ids: list | None = None, any: bool = False, timeout: int | None = None) -> str:
    return await subagents.wait(ids, bool(any), timeout)
