"""Bounded in-process extraction queue for the web dashboard."""
import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import os
from uuid import uuid4

from core.library_files import is_library_file
from core.versioned_download import file_version


ACTIVE = {"queued", "running", "cancelling"}


def result_status(paths):
    if not paths:
        return "failed"
    if any(Path(path).stem.endswith("（未完整）") for path in paths.values()):
        return "partial"
    return "completed"


@dataclass
class ExtractionJob:
    arguments: dict
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "queued"
    created: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    messages: deque = field(default_factory=lambda: deque(maxlen=150))
    files: list = field(default_factory=list)
    versions: dict = field(default_factory=dict)

    def snapshot(self, detail=False):
        data = {
            "id": self.id, "state": self.state, "created": self.created,
            "target": self.arguments["input_target"], "files": self.files,
        }
        if detail:
            data["messages"] = list(self.messages)
            data["versions"] = dict(self.versions)
        return data


class ExtractionQueue:
    """A single worker limits concurrent network load and file collisions.

    Disconnects do not affect the worker. The queue lives only for the lifetime
    of this service. Completed chapter files are managed by ChapterStorage.
    """
    def __init__(self, factory, directory, capacity=8, history=20):
        self.factory = factory
        self.directory = str(Path(directory).resolve())
        self.capacity = capacity
        self.history = history
        self.jobs = {}
        self._tasks = {}
        self._semaphore = None
        self._closed = False

    def submit(self, arguments):
        if self._closed:
            raise RuntimeError("服务正在关闭。")
        if self._semaphore is None:
            # Construct on the running loop (including on Python 3.8).
            self._semaphore = asyncio.Semaphore(1)
        for job in self.jobs.values():
            if job.arguments == arguments and job.state in ("queued", "running"):
                return job
        if len(self._tasks) >= self.capacity:
            raise RuntimeError("提取队列已满，稍后再试。")
        job = ExtractionJob(arguments.copy())
        self.jobs[job.id] = job
        task = asyncio.create_task(self._run(job))
        self._tasks[job.id] = task
        task.add_done_callback(lambda done: self._finished(job, done))
        return job

    def _finished(self, job, task):
        if task.cancelled():
            job.state = "cancelled"
        self._tasks.pop(job.id, None)
        finished = [key for key in self.jobs if key not in self._tasks]
        for key in finished[:max(0, len(finished) - self.history)]:
            del self.jobs[key]

    async def _run(self, job):
        async def log(message):
            job.messages.append(str(message).replace(self.directory + os.sep, "")[:1500])

        async with self._semaphore:
            job.state = "running"
            try:
                engine = self.factory()
                paths = await engine.extract(**job.arguments, log_callback=log)
                job.files = [Path(path).name for path in (paths or {}).values()]
                for name in job.files:
                    path = Path(self.directory, name)
                    try:
                        if is_library_file(path):
                            job.versions[name] = file_version(path.stat())
                    except OSError:
                        # An external move must not turn a successful export into a failure.
                        continue
                job.state = result_status(paths)
                if job.state == "failed":
                    await log("未生成有效文件，请核对书名、作者或目录网址。")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                job.state = "failed"
                await log(f"提取失败，{error}")

    async def cancel(self, job):
        task = self._tasks.get(job.id)
        if task and not task.done() and job.state in ("queued", "running"):
            job.state = "cancelling"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
