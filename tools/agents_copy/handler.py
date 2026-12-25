from backend import subagents


async def run(id: int, action: str = "diff", files: list | None = None) -> str:
    return await subagents.copy(id, action or "diff", files)
