"""Serialize watcher read/modify/write transactions with Tochi reply actions."""
import fcntl
import inspect
from functools import wraps

def transaction(path):
    def decorate(function):
        if inspect.iscoroutinefunction(function):
            @wraps(function)
            async def run(*args, **kwargs):
                with path.with_suffix('.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    return await function(*args, **kwargs)
        else:
            @wraps(function)
            def run(*args, **kwargs):
                with path.with_suffix('.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    return function(*args, **kwargs)
        return run
    return decorate
