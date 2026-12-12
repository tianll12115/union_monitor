"""Bounded independent reads over a shared, rate-limited source client."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock


def ordered_reads(read_record, ordered, workers):
    """Read at most workers items at once, in input order, stopping dispatch on error."""
    if workers <= 1 or len(ordered) <= 1:
        return list(map(read_record, ordered))

    records = [None] * len(ordered)
    remaining = iter(enumerate(ordered))
    lock = Lock()
    stopped = False

    def observe():
        nonlocal stopped
        while True:
            with lock:
                task = None if stopped else next(remaining, None)
            if task is None:
                return
            index, item = task
            try:
                records[index] = read_record(item)
            except Exception:
                with lock:
                    stopped = True
                raise

    # Workers refill independently, without leaving queued work after a failure.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            completions = as_completed(pool.submit(observe) for _ in range(min(workers, len(ordered))))
            for future in completions:
                future.result()
        finally:
            with lock:
                stopped = True
    return records
