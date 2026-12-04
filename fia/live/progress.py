from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context


class GenerationCancelled(Exception):
    pass


generation_progress: ContextVar[Callable[[str | None], None] | None] = ContextVar("generation_progress", default=None)


def checkpoint(stage: str | None = None) -> None:
    callback = generation_progress.get()
    if callback is not None:
        callback(stage)


def submit(pool: ThreadPoolExecutor, action, *args):
    return pool.submit(copy_context().run, action, *args)
