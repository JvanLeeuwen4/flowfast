"""Local HTTP API daemon: keeps one Engine (and its warm minter) alive.

    python -m flowfast serve            # http://127.0.0.1:8765

    POST /t2i       {"prompt": "...", "model": "nano2-lite", "aspect": "1:1", "count": 1}
    POST /i2i       {"prompt": "...", "refs": ["C:/abs/a.jpg" | media id, ...]}
    POST /views     {"assets": ["C:/abs/a.jpg", ...], "views": ["back", "left", "right"]}
    POST /video     {"prompt": "...", "start": null | path | media id, "model": "veo-lite"}
    GET  /models    live video model catalog
    GET  /credits
    POST /projects  {"title": "..."}
    GET  /status
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from flowfast.engine import Engine
from flowfast.wire import WireError

_engine: Engine | None = None


@asynccontextmanager
async def _lifespan(app: FastAPI):  # noqa: ANN202
    global _engine
    _engine = Engine(out_dir=Path(app.state.out_dir), idle_shutdown_s=app.state.idle)
    if app.state.prewarm:
        await _engine.project(None)  # launch browser + create session project
        await _engine.minter.arm(await _engine.project(None))
    yield
    await _engine.aclose()


app = FastAPI(title="flowfast", lifespan=_lifespan)
app.state.out_dir = str(Path.cwd() / "out")
app.state.idle = 600.0
app.state.prewarm = True


class T2I(BaseModel):
    prompt: str
    model: str = "nano2-lite"
    aspect: str = "1:1"
    count: int = Field(1, ge=1, le=4)
    project: str | None = None
    download: bool = True
    out_dir: str | None = None
    out_name: str | None = None


class I2I(T2I):
    model: str = "nano2"
    refs: list[str] = Field(min_length=1)  # absolute paths (on this machine) or media ids


class Views(BaseModel):
    assets: list[str] = Field(min_length=1)
    views: list[str] | None = None
    template: str | None = None
    model: str = "nano2"
    aspect: str = "1:1"
    project: str | None = None
    out_dir: str | None = None


class VideoReq(BaseModel):
    prompt: str
    start: str | None = None  # absolute path or media id -> image-to-video
    model: str = "veo-lite"
    duration: int | None = None
    aspect: str = "16:9"
    project: str | None = None
    download: bool = True
    out_dir: str | None = None
    out_name: str | None = None
    upscale: str | None = None  # "1080p" (free) or "4k" (tier 3)


class UpscaleReq(BaseModel):
    source: str  # absolute path of a flowfast mp4 (with sidecar) or a workflow id
    scale: str = "1080p"
    aspect: str | None = None
    out_dir: str | None = None
    out_name: str | None = None


class NewProject(BaseModel):
    title: str


def _eng() -> Engine:
    assert _engine is not None
    return _engine


async def _call(coro):  # noqa: ANN001, ANN202
    try:
        return await coro
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except WireError as e:
        raise HTTPException(502, {"error": str(e), "status": e.status}) from e


def _dir(p: str | None) -> Path | None:
    return Path(p) if p else None


@app.post("/t2i")
async def t2i(req: T2I) -> dict:
    return await _call(_eng().t2i(req.prompt, model=req.model, aspect=req.aspect,
                                  count=req.count, project=req.project, download=req.download,
                                  out_dir=_dir(req.out_dir), out_name=req.out_name))


@app.post("/i2i")
async def i2i(req: I2I) -> dict:
    return await _call(_eng().i2i(req.prompt, req.refs, model=req.model, aspect=req.aspect,
                                  count=req.count, project=req.project, download=req.download,
                                  out_dir=_dir(req.out_dir), out_name=req.out_name))


@app.post("/views")
async def views(req: Views) -> dict:
    return await _call(_eng().views(req.assets, views=req.views, template=req.template,
                                    model=req.model, aspect=req.aspect, project=req.project,
                                    out_dir=_dir(req.out_dir)))


@app.post("/video")
async def video(req: VideoReq) -> dict:
    return await _call(_eng().video(req.prompt, start=req.start, model=req.model,
                                    duration=req.duration, aspect=req.aspect,
                                    project=req.project, download=req.download,
                                    out_dir=_dir(req.out_dir), out_name=req.out_name,
                                    upscale=req.upscale))


@app.post("/upscale")
async def upscale(req: UpscaleReq) -> dict:
    return await _call(_eng().upscale(req.source, scale=req.scale, aspect=req.aspect,
                                      out_dir=_dir(req.out_dir), out_name=req.out_name))


class FetchReq(BaseModel):
    workflow_id: str
    out_dir: str | None = None
    out_name: str | None = None


@app.post("/fetch")
async def fetch(req: FetchReq) -> dict:
    return await _call(_eng().fetch_video(req.workflow_id, out_dir=_dir(req.out_dir),
                                          out_name=req.out_name))


@app.get("/models")
async def models() -> dict:
    return {"models": await _eng().models()}


@app.get("/credits")
async def credits() -> dict:
    return {"credits": await _eng().credits()}


@app.post("/projects")
async def projects(req: NewProject) -> dict:
    return {"project_id": await _eng().create_project(req.title)}


@app.get("/status")
async def status() -> dict:
    return _eng().status()


def serve(host: str = "127.0.0.1", port: int = 8765, *, out_dir: str | None = None,
          idle: float = 600, prewarm: bool = True) -> None:
    import uvicorn

    if out_dir:
        app.state.out_dir = out_dir
    app.state.idle, app.state.prewarm = idle, prewarm
    uvicorn.run(app, host=host, port=port, log_level="warning")
