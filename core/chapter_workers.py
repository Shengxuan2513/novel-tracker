"""Limit live tasks as well as simultaneous requests during long downloads."""
import asyncio


async def run_chapter_workers(items, concurrency, process):
    """Pass each row once to process, draining workers before their client closes."""
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("并发数必须是正整数。")
    pending = iter(items)

    async def worker():
        # Advancing a shared iterator has no await point, so needs no async lock.
        for item in pending:
            await process(item)

    tasks = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(items)))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
