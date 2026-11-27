from collections import OrderedDict, deque


class FairModelQueue:
    """Single-owner round-robin queue of unique model executions."""

    def __init__(self, capacity, per_stream):
        self.capacity = capacity
        self.per_stream = per_stream
        self.pending = OrderedDict()
        self.size = 0

    def push(self, stream_id, task):
        backlog = self.pending.get(stream_id)
        if self.size >= self.capacity or (backlog is not None and len(backlog) >= self.per_stream):
            return False
        self.pending.setdefault(stream_id, deque()).append(task)
        self.size += 1
        return True

    def pop(self):
        stream_id, backlog = self.pending.popitem(last=False)
        task = backlog.popleft()
        self.size -= 1
        if backlog:
            self.pending[stream_id] = backlog
        return task

    def remove_task(self, task):
        """Remove one specific task object without disturbing fair order."""
        for stream_id, backlog in list(self.pending.items()):
            for index, candidate in enumerate(backlog):
                if candidate is task:
                    del backlog[index]
                    self.size -= 1
                    if not backlog:
                        del self.pending[stream_id]
                    return True
        return False

    def tasks(self):
        for backlog in list(self.pending.values()):
            for task in list(backlog):
                yield task

    def backlog(self, stream_id):
        """Number of queued executions owned by one camera."""
        return len(self.pending.get(stream_id, ()))

    def remove_stream(self, stream_id):
        self.size -= len(self.pending.pop(stream_id, ()))

    def expire(self, now):
        expired = []
        for stream_id, backlog in list(self.pending.items()):
            remaining = deque()
            for task in backlog:
                if task["deadline"] <= now:
                    self.size -= 1
                    expired.append(task)
                else:
                    remaining.append(task)
            if remaining:
                self.pending[stream_id] = remaining
            else:
                del self.pending[stream_id]
        return expired
