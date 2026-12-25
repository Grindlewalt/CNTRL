from backend import subagents


async def run(tasks: list, context: str = "", wait: bool = False) -> str:
    return await subagents.spawn(tasks, context or "", bool(wait))
