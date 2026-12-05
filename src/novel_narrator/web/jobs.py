import itertools
import os
import threading
import time
from dataclasses import dataclass, field

from novel_narrator.log import add_listener, remove_listener
from novel_narrator.models import Chapter
from novel_narrator.pipeline import progress
from novel_narrator.pipeline.progress import Tracker
from novel_narrator.pipeline.state import load_json, write_json_atomic

MAX_LINES = 400
SAVED_FIELDS = ("id", "title", "status", "done", "total", "base", "error", "created", "redo", "spec")
_save_lock = threading.Lock()


@dataclass
class Job:
    id: int
    title: str
    chapters: list
    outputs: set
    task: object
    status: str = "queued"
    done: int = 0
    total: int = 0
    lines: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    error: str = ""
    created: float = field(default_factory=time.time)
    remaining: list = field(default_factory=list)
    base: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    on_stop: list = field(default_factory=list)
    tracker: Tracker = field(default_factory=Tracker)
    redo: bool = False
    spec: dict = field(default_factory=dict)

    @property
    def warned(self):
        return [e["key"] for e in self.tracker.chapters.values() if e["state"] == "warn"]

    @property
    def active(self):
        return self.status in ("queued", "running", "stopping", "canceling")

    @property
    def percent(self):
        return int(100 * self.done / self.total) if self.total else 0

    def progress(self, done, total):
        self.done, self.total = self.base + done, self.base + total


def _chapter(c):
    return [c.volume, c.number, c.title]


def _unchapter(item):
    volume, number, title = item
    return Chapter(number, title, volume)


class JobQueue:
    path = None

    def __init__(self, path=None):
        self.jobs = {}
        self.path = path
        self.order = []  # every job id, in the order the line runs them
        self._wake = threading.Condition()
        self._ids = itertools.count(1)
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, title, chapters, outputs, task, spec=None):
        job = Job(next(self._ids), title, list(chapters), set(outputs), task, total=len(chapters), spec=spec or {})
        self.jobs[job.id] = job
        self.order.append(job.id)
        self.save()
        self._notify()
        return job

    def save(self):
        if not self.path:
            return
        data = [
            {
                **{name: getattr(job, name) for name in SAVED_FIELDS},
                "outputs": sorted(job.outputs),
                "chapters": [_chapter(c) for c in job.chapters],
                "remaining": [_chapter(c) for c in job.remaining],
                "failures": [{"chapter": _chapter(f["chapter"]), "reason": f["reason"]} for f in job.failures],
            }
            for job in map(self.jobs.get, self.order)
            if job.spec  # jobs without a recipe can't be rebuilt after a restart
        ]
        with _save_lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            write_json_atomic(self.path, data)

    def restore(self, prepare):
        """Reload saved jobs; prepare(spec) -> (all chapters, task) rebuilds each task when it runs."""
        if not self.path:
            return

        def task(job):
            chapters, run = prepare(job.spec)
            by_key = {(str(c.volume).strip(), c.number): c for c in chapters}
            job.chapters = [by_key.get((str(c.volume).strip(), c.number), c) for c in job.chapters]
            return run(job)

        saved = load_json(self.path) or []
        for item in saved:
            job = Job(
                **{name: item[name] for name in SAVED_FIELDS if name in item},
                chapters=[_unchapter(c) for c in item["chapters"]],
                outputs=set(item["outputs"]),
                task=task,
                remaining=[_unchapter(c) for c in item["remaining"]],
                failures=[{"chapter": _unchapter(f["chapter"]), "reason": f["reason"]} for f in item["failures"]],
            )
            self.jobs[job.id] = job
            self.order.append(job.id)
            if job.status == "canceling":
                job.status = "canceled"
            elif job.status in ("running", "stopping"):  # cut off by the restart: it continues from where it was
                job.status, job.done = "queued", job.base
        if self.jobs:
            self._ids = itertools.count(max(self.jobs) + 1)
        self._notify()

    def pause(self, job):
        if job.status == "queued":
            job.remaining, job.status = list(job.chapters), "paused"
            self.save()
        elif job.status == "running":
            job.status = "stopping"
            job.stop.set()
            for hook in job.on_stop:
                hook()

    def cancel(self, job):
        if job.status in ("queued", "paused"):
            job.status = "canceled"
            self.save()
            self._notify()
        elif job.status in ("running", "stopping"):
            self.pause(job)
            job.status = "canceling"
            self.save()

    def resume(self, job):
        if job.status != "paused" or not job.remaining:
            return
        job.chapters, job.remaining, job.base = job.remaining, [], job.done
        job.stop, job.on_stop = threading.Event(), []
        job.status = "queued"
        self.save()
        self._notify()

    def retry(self, job):
        return self.submit(job.title, [f["chapter"] for f in job.failures], job.outputs, job.task, job.spec)

    def redo_warned(self, job):
        keys = set(job.warned)
        chapters = [c for c in job.chapters if (str(c.volume).strip(), c.number) in keys]
        redo = self.submit(job.title, chapters, job.outputs, job.task, job.spec)
        redo.redo = True
        self.save()
        return redo

    def recent(self):
        return sorted(self.jobs.values(), key=lambda j: j.id, reverse=True)

    def line(self):
        """Jobs still to finish, in running order; a paused one holds back everything after it."""
        return [
            job
            for job in map(self.jobs.get, self.order)
            if job.status in ("queued", "running", "stopping", "canceling")
            or (job.status == "paused" and job.remaining)
        ]

    def move(self, job, where):
        line = [j.id for j in self.line()]
        if job.id not in line:
            return
        at = line.index(job.id)
        to = {"top": 0, "up": at - 1, "down": at + 1, "bottom": len(line) - 1}[where]
        line.insert(max(0, min(to, len(line) - 1)), line.pop(at))
        self.order = [i for i in self.order if i not in line] + line
        self.save()
        self._notify()

    def _next(self):
        line = self.line()
        return line[0] if line and line[0].status == "queued" else None

    def _notify(self):
        with self._wake:
            self._wake.notify_all()

    def _work(self):
        while True:
            with self._wake:
                while (job := self._next()) is None:
                    self._wake.wait()
            self.run(job)

    def run(self, job):
        def listen(tag, message):
            job.lines.append(f"[{tag}] {message}")
            del job.lines[:-MAX_LINES]

        job.status = "running"
        self.save()
        add_listener(listen)
        progress.add_listener(job.tracker)
        try:
            result = job.task(job)
            job.failures += result["failures"]
            job.remaining = result.get("stopped", [])
            if job.status == "canceling":
                job.status = "canceled"
            elif job.remaining:
                job.status = "paused"
            else:
                job.status = "failed" if job.failures else "done"
        except Exception as exc:
            job.error = str(exc)
            job.status = "canceled" if job.status == "canceling" else "failed"
        finally:
            remove_listener(listen)
            progress.remove_listener(job.tracker)
            self.save()
