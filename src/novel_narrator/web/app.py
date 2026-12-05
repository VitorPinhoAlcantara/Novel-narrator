import time
from pathlib import Path
from urllib.parse import quote

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from novel_narrator.cli.menus import file_picker, list_volumes, parse_numbers
from novel_narrator.config import load_config
from novel_narrator.log import format_duration
from novel_narrator.outputs.files import fetch_chapter_files, needs_files
from novel_narrator.pipeline.audiobook import AudiobookSession
from novel_narrator.pipeline.progress import describe_entry
from novel_narrator.pipeline.runner import OUTPUT_NAMES, describe_outputs, run_chapters
from novel_narrator.publish import abs_api, abs_server
from novel_narrator.sources.base import SourceError
from novel_narrator.sources.centralnovel import CentralNovel
from novel_narrator.sources.epub import EpubSource, estimated_duration_s
from novel_narrator.web.jobs import JobQueue

STATUS_NAMES = {
    "queued": "na fila",
    "running": "rodando",
    "stopping": "pausando",
    "paused": "pausado",
    "done": "concluído",
    "failed": "com falhas",
    "canceling": "cancelando",
    "canceled": "cancelado",
}


def create_app(config=None, source=None, jobs=None):
    config = config or load_config()
    source = source or CentralNovel(retries=config["download"]["max_retries"])
    jobs = jobs or JobQueue("data/jobs.json")
    novels = {}
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    templates.env.globals.update(
        output_names=OUTPUT_NAMES,
        status_names=STATUS_NAMES,
        describe_outputs=describe_outputs,
        format_duration=format_duration,
        describe_entry=describe_entry,
        clock=lambda t: time.strftime("%H:%M", time.localtime(t)),
        running_count=lambda: sum(1 for j in jobs.jobs.values() if j.active),
    )
    app = FastAPI(title="Novel Narrator")
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    def page(request, name, **context):
        return templates.TemplateResponse(request, name, context)

    def load_novel(url):
        if url not in novels:
            try:
                novel = source.novel(url)
                novels[url] = (novel, source.chapters(novel))
            except SourceError as exc:
                raise HTTPException(502, f"Nao foi possivel carregar a novel: {exc}") from exc
        return novels[url]

    def novel_task(task_source, novel, outputs, overwrite, run_config=config, book_mode=False):
        download = run_config["download"]

        def run(job):
            redo = overwrite or job.redo
            salt = time.time_ns() if job.redo else None
            audio = (
                AudiobookSession(task_source, novel, run_config, book_mode=book_mode, seed_salt=salt)
                if "audio" in outputs
                else None
            )
            if audio is not None:
                job.on_stop.append(audio.abort)
            return run_chapters(
                job.chapters,
                novel.title,
                outputs,
                fetch=lambda c: fetch_chapter_files(task_source, run_config, novel.title, c, outputs, redo),
                audio=audio,
                overwrite=redo,
                parallel=download["parallel"],
                lookahead=download["lookahead_chapters"],
                on_done=job.progress,
                stop=job.stop,
                needs_download=lambda c: needs_files(run_config, novel.title, c, outputs, redo),
            )

        return run

    def prepare(spec):
        """Rebuild a job's task from its saved recipe; returns (all chapters, task)."""
        overwrite = spec["overwrite"]
        run_config = {**config, "abs": {**config["abs"], **library_destination(spec.get("library", ""))}}
        if spec["kind"] == "novel":
            novel, chapters = load_novel(spec["url"])
            return chapters, novel_task(source, novel, set(spec["outputs"]), overwrite, run_config)
        book = EpubSource(spec["path"])
        return book.chapters(), novel_task(book, book.novel(), {"audio"}, overwrite, run_config, book_mode=True)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = ""):
        link = source.parse_url(q.strip()) if q.strip() else None
        if link:
            return RedirectResponse(f"/novel?url={quote(link, safe='')}", status_code=303)
        error = ""
        try:
            novels_found = source.search(q, limit=20) if q.strip() else source.popular(limit=12)
        except SourceError as exc:
            novels_found, error = [], str(exc)
        return page(request, "index.html", query=q, novels=novels_found, error=error, jobs=jobs.recent()[:5])

    @app.get("/novel", response_class=HTMLResponse)
    def novel_page(request: Request, url: str):
        parsed = source.parse_url(url)
        if not parsed:
            raise HTTPException(400, "Link de novel invalido")
        novel, chapters = load_novel(parsed)
        volumes = []
        for name in list_volumes(chapters):
            numbers = [c.number for c in chapters if c.volume == name]
            volumes.append({"name": name, "count": len(numbers), "first": min(numbers), "last": max(numbers)})
        defaults = {"audio" if k == "audiobook" else k for k, on in config["outputs"].items() if on}
        try:
            libraries = abs_api.list_libraries(config["abs"])
        except requests.RequestException:
            libraries = []  # without the list, the audio goes to the library in the settings
        return page(
            request,
            "novel.html",
            novel=novel,
            chapters=chapters,
            volumes=volumes,
            defaults=defaults,
            libraries=libraries,
            default_library=config["abs"]["library"],
        )

    @app.post("/novel/run")
    async def novel_run(request: Request):
        form = await request.form()
        novel, chapters = load_novel(form["url"])
        volumes = set(form.getlist("volumes"))
        try:
            numbers = set(parse_numbers(form.get("numbers", "")))
        except ValueError as exc:
            raise HTTPException(400, "Formato de capitulos invalido (use 1,2,10-15)") from exc
        selected = [c for c in chapters if c.volume in volumes or c.number in numbers]
        outputs = set(form.getlist("outputs"))
        if not selected or not outputs:
            raise HTTPException(400, "Escolha pelo menos um capitulo e uma saida")
        spec = {
            "kind": "novel",
            "url": form["url"],
            "outputs": sorted(outputs),
            "overwrite": form.get("overwrite") == "on",
            "library": form.get("library", "") if "audio" in outputs else "",
        }
        job = jobs.submit(novel.title, selected, outputs, prepare(spec)[1], spec)
        return RedirectResponse(f"/jobs/{job.id}", status_code=303)

    @app.get("/epub", response_class=HTMLResponse)
    def epub_page(request: Request, path: str = ""):
        book, error, libraries = None, "", []
        if path:
            try:
                book = EpubSource(path.strip().strip("\"'"))
            except Exception as exc:
                error = f"Nao foi possivel ler o arquivo: {exc}"
            try:
                libraries = abs_api.list_libraries(config["abs"])
            except requests.RequestException as exc:
                error = error or f"Nao foi possivel listar as bibliotecas do Audiobookshelf: {exc}"
        return page(
            request,
            "epub.html",
            path=path,
            book=book,
            error=error,
            libraries=libraries,
            default_library=config["abs"]["library"],
            estimate=estimated_duration_s,
        )

    @app.get("/epub/pick")
    def epub_pick():
        # The server only listens on 127.0.0.1, so the native dialog opens on the user's own screen.
        path = file_picker()
        return RedirectResponse(f"/epub?path={quote(path, safe='')}" if path else "/epub", status_code=303)

    @app.post("/epub/run")
    async def epub_run(request: Request):
        form = await request.form()
        book = EpubSource(form["path"])
        wanted = {int(n) for n in form.getlist("chapters")}
        selected = [c for c in book.chapters() if c.number in wanted]
        if not selected:
            raise HTTPException(400, "Escolha pelo menos um capitulo")
        spec = {
            "kind": "epub",
            "path": form["path"],
            "library": form.get("library", ""),
            "overwrite": form.get("overwrite") == "on",
        }
        job = jobs.submit(book.novel().title, selected, {"audio"}, prepare(spec)[1], spec)
        return RedirectResponse(f"/jobs/{job.id}", status_code=303)

    def library_destination(name):
        try:
            return abs_api.library_destination(config["abs"], name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        line = jobs.line()
        history = [j for j in jobs.recent() if j.id not in {k.id for k in line}]
        return page(request, "jobs.html", line=line, history=history)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        return page(request, "job.html", job=find_job(job_id))

    @app.get("/jobs/{job_id}/status", response_class=HTMLResponse)
    def job_status(request: Request, job_id: int):
        return page(request, "_job_status.html", job=find_job(job_id))

    @app.get("/jobs/{job_id}/log", response_class=HTMLResponse)
    def job_log(request: Request, job_id: int):
        job = find_job(job_id)
        return templates.TemplateResponse(
            request, "_job_log.html", {"job": job}, status_code=200 if job.active else 286
        )

    @app.post("/jobs/{job_id}/retry")
    def job_retry(job_id: int):
        job = find_job(job_id)
        if job.active or not job.failures:
            raise HTTPException(400, "Nada para tentar de novo")
        return RedirectResponse(f"/jobs/{jobs.retry(job).id}", status_code=303)

    @app.post("/jobs/{job_id}/redo-warned")
    def job_redo_warned(job_id: int):
        job = find_job(job_id)
        if job.active or not job.warned:
            raise HTTPException(400, "Nenhum capitulo com alerta")
        return RedirectResponse(f"/jobs/{jobs.redo_warned(job).id}", status_code=303)

    @app.post("/jobs/{job_id}/pause")
    def job_pause(job_id: int):
        jobs.pause(find_job(job_id))
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/cancel")
    def job_cancel(job_id: int):
        jobs.cancel(find_job(job_id))
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/resume")
    def job_resume(job_id: int):
        jobs.resume(find_job(job_id))
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/move")
    async def job_move(request: Request, job_id: int):
        to = (await request.form()).get("to")
        if to not in ("top", "up", "down", "bottom"):
            raise HTTPException(400, "Posicao invalida")
        jobs.move(find_job(job_id), to)
        return RedirectResponse("/jobs", status_code=303)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, test: bool = False):
        checks = []
        if test:
            try:
                libraries = abs_api.list_libraries(config["abs"])
                checks.append((True, f"API: {len(libraries)} biblioteca(s): {', '.join(x['name'] for x in libraries)}"))
            except requests.RequestException as exc:
                checks.append((False, f"API: {exc}"))
            error = abs_server.check_destination(config["abs"])
            checks.append((not error, error or "Destino acessivel"))
        return page(request, "settings.html", config=config, checks=checks)

    def find_job(job_id):
        if job_id not in jobs.jobs:
            raise HTTPException(404, "Trabalho nao encontrado")
        return jobs.jobs[job_id]

    jobs.restore(prepare)
    return app
