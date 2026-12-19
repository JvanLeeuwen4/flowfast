"""MCP server (stdio) over the same Engine. The minter stays warm for the session.

    python -m flowfast mcp

Claude Code config (.mcp.json):
    {"mcpServers": {"flowfast": {"command": "<gflow venv python>",
                                  "args": ["-m", "flowfast", "mcp"],
                                  "cwd": "<this repo>"}}}
"""

from __future__ import annotations

import functools
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError

from flowfast.engine import Engine

_state: dict[str, Engine] = {}

# Google's ErrorInfo reasons -> a hint the model can act on.
_HINTS = {
    "PUBLIC_ERROR_MODEL_ACCESS_DENIED": "Google denies this account access to the model "
    "(not a flowfast bug); try another model.",
    "PUBLIC_ERROR_UNUSUAL_ACTIVITY": "Google flagged unusual activity on this account and "
    "is refusing generations; stop sending requests and wait before retrying.",
}


def _reported(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Re-raise failures as ToolError: the MCP SDK hides any other exception's text
    from the client ("Error executing tool <name>"), which leaves the caller guessing."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except (ToolError, MCPError):
            raise
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            hints = [h for reason, h in _HINTS.items() if reason in msg]
            raise ToolError(" ".join([msg, *hints])) from exc

    return wrapper


@asynccontextmanager
async def _lifespan(_server: MCPServer) -> AsyncIterator[dict]:
    _state["engine"] = Engine(out_dir=Path.cwd() / "out")
    try:
        yield {}
    finally:
        await _state["engine"].aclose()


server = MCPServer(name="flowfast", version="0.1.0", lifespan=_lifespan)


@server.tool()
@_reported
async def generate_image(prompt: str, model: str = "nano2-lite", aspect: str = "1:1",
                         count: int = 1, project_id: str | None = None) -> dict:
    """Generate 1-4 images with Google Flow (Nano Banana / Imagen) and save them locally.

    model: nano2-lite | nano2 | nano-pro | nano3 (Nano Banana 3, tier 3 only). aspect: 1:1 | 9:16 | 16:9 | 4:3 | 3:4.
    Returns local file paths, signed URLs and per-step timings.
    """
    return await _state["engine"].t2i(prompt, model=model, aspect=aspect, count=count,
                                      project=project_id)


@server.tool()
@_reported
async def generate_image_from_references(prompt: str, references: list[str],
                                         model: str = "nano2", aspect: str = "1:1",
                                         count: int = 1, project_id: str | None = None,
                                         output_name: str | None = None) -> dict:
    """Image-to-image: prompt + 1..n reference images (absolute local paths or Flow media ids).

    Each local file is uploaded once per session and reused, so repeated calls with the
    same reference skip the upload. Saves results locally; returns paths and timings.
    """
    return await _state["engine"].i2i(prompt, references, model=model, aspect=aspect,
                                      count=count, project=project_id, out_name=output_name)


@server.tool()
@_reported
async def generate_views(assets: list[str], views: list[str] | None = None,
                         model: str = "nano2", aspect: str = "1:1",
                         output_dir: str | None = None, template: str | None = None) -> dict:
    """Turnaround views for 3D modelling: every asset image x every view, run in parallel.

    assets: absolute paths of front/concept images (one per model).
    views: any of back, left, right, front, front_left, front_right, back_left, back_right,
    top (default back, left, right). template: optional custom prompt with a {view} slot.
    Output files: <output_dir>/<asset stem>_<view>.jpg.
    """
    return await _state["engine"].views(assets, views=views, model=model, aspect=aspect,
                                        template=template,
                                        out_dir=Path(output_dir) if output_dir else None)


@server.tool()
@_reported
async def generate_video(prompt: str, start_image: str | None = None, model: str = "veo-lite",
                         duration: int | None = None, aspect: str = "16:9",
                         project_id: str | None = None, output_name: str | None = None,
                         upscale: str | None = None) -> dict:
    """Generate one video with Google Flow (Veo / Omni). COSTS CREDITS (veo-lite: 10,
    omni-360p 4s: 4, omni 4s: 12; see list_video_models).

    start_image: optional absolute path or Flow media id -> image-to-video (e.g. a turntable
    of a 3D asset). model: veo-lite | omni | omni-360p | a raw key. aspect: 16:9 | 9:16.
    Waits until the clip is rendered (~25-60 s) and saves the mp4 locally.
    upscale: "1080p" also saves Flow's upscaled version (free, ~30-40 s extra).
    """
    return await _state["engine"].video(prompt, start=start_image, model=model,
                                        duration=duration, aspect=aspect, project=project_id,
                                        out_name=output_name, upscale=upscale)


@server.tool()
@_reported
async def upscale_video(source: str, scale: str = "1080p", aspect: str | None = None,
                        output_dir: str | None = None, output_name: str | None = None) -> dict:
    """Upscale a video Flow already rendered. 1080p is FREE (0 credits); 4k needs tier 3.

    source: absolute path of an mp4 flowfast saved (it reads the .flow.json sidecar) or the
    clip's workflow id. aspect: only needed without a sidecar (16:9 | 9:16, default 16:9).
    Saves <name>_1080p.mp4 locally (~30-40 s).
    """
    return await _state["engine"].upscale(source, scale=scale, aspect=aspect,
                                          out_dir=Path(output_dir) if output_dir else None,
                                          out_name=output_name)


@server.tool()
@_reported
async def list_video_models() -> dict:
    """Flow's live video model catalog: keys, durations, aspects and credit cost per tier."""
    return {"models": await _state["engine"].models()}


@server.tool()
@_reported
async def get_credits() -> dict:
    """Current Google Flow credit balance."""
    return {"credits": await _state["engine"].credits()}


@server.tool()
@_reported
async def create_project(title: str) -> dict:
    """Create a new Flow project and return its id."""
    return {"project_id": await _state["engine"].create_project(title)}


def run() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    server.run("stdio")
