"""Engine: wire client + warm minter, with the policies that keep it fast.

* The browser starts lazily, on the first call that needs cookies or a token.
* One "session" project is created once and reused (override per call).
* Tokens are minted just-in-time, one per generate call; mints are serialized,
  generate calls run concurrently (``max_parallel``).
* After ``idle_shutdown_s`` without a generation the browser is closed; the
  next call relaunches it (~2 s). Set 0 to keep it warm forever.
* A rejected generate is retried once with a freshly minted token.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from flowfast.minter import Minter
from flowfast.wire import (ASPECTS, MODELS, UPSCALE_KEYS, VIDEO_ASPECTS, VIDEO_MODELS, FlowWire,
                           Image, NoImages, SignedOut, Video, WireError, mp4_dims)


_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_WORKFLOW = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}(_[a-z]+)?")


def _public(vid: Video) -> dict[str, Any]:
    """A video record without its signed, short-lived URL."""
    out = asdict(vid)
    out.pop("url", None)
    return out


# Turnaround views for 3D modelling (image-to-3D needs the sides an asset concept lacks).
VIEW_TEMPLATE = (
    "The exact same object as in the reference image, seen {view}, same camera height and "
    "3/4 elevation, same scale, same style, colours and materials, centred on a plain white "
    "background. Show only what is visible from this side; do not copy details that only "
    "exist on other sides."
)
VIEW_PROMPTS = {
    "back": "from directly behind (rotated 180 degrees)",
    "left": "from its left side (rotated 90 degrees clockwise when viewed from above)",
    "right": "from its right side (rotated 90 degrees counter-clockwise when viewed from above)",
    "front": "from directly in front",
    "back_left": "from behind and to the left (rotated 135 degrees)",
    "back_right": "from behind and to the right (rotated 225 degrees)",
    "front_left": "from the front-left (rotated 45 degrees)",
    "front_right": "from the front-right (rotated 315 degrees)",
    "top": "from directly above (top-down view)",
}


SIDECAR_SUFFIX = ".flow.json"
_RETRY_DELAYS = (2.0, 5.0)  # after attempt 1 and 2; 3 attempts in all


def sidecar_path(image: Path) -> Path:
    return image.with_name(image.stem + SIDECAR_SUFFIX)


def read_sidecar(image: Path) -> dict[str, Any] | None:
    try:
        return json.loads(sidecar_path(image).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_sidecar(image: Path, im: Image, *, project: str, model: str, prompt: str,
                  refs: list[str]) -> None:
    """``<stem>.flow.json`` next to a downloaded image: its Flow identity, so the file can
    be passed back as a reference without uploading it again. No URLs, no tokens."""
    if not image.is_file():
        return
    sidecar_path(image).write_text(json.dumps({
        "media_id": im.media_id, "project_id": project, "workflow_id": im.workflow_id,
        "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
        "model": model, "seed": im.seed, "width": im.width, "height": im.height,
        "prompt": prompt, "refs": refs,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }, indent=2), encoding="utf-8")


def _flagged(e: WireError) -> bool:
    return "UNUSUAL_ACTIVITY" in str(e)


async def _retrying(fn, timings: dict[str, float] | None = None):  # noqa: ANN001, ANN202
    """Run ``fn`` (which mints its own fresh token) up to 3 times on a WireError.

    ``PUBLIC_ERROR_UNUSUAL_ACTIVITY`` mostly hits the first token after a cold start; a
    short pause before re-minting clears it in practice. Other errors retry at once.
    """
    for i in range(len(_RETRY_DELAYS) + 1):
        try:
            return await fn()
        except WireError as e:
            if i == len(_RETRY_DELAYS) or isinstance(e, NoImages):
                raise  # an empty reply is Google's answer, not a glitch: don't resend
            if timings is not None:
                timings["retries"] = timings.get("retries", 0) + 1
            await asyncio.sleep(_RETRY_DELAYS[i] if _flagged(e) else 0.2)
    raise AssertionError("unreachable")


def _image_size(ref: str | Path) -> tuple[int, int] | None:
    """Pixel size of a local PNG/JPEG (or from a media id's sidecar-less default: None)."""
    p = Path(str(ref))
    if not p.is_file():
        return None
    side = read_sidecar(p)
    if side and side.get("width") and side.get("height"):
        return int(side["width"]), int(side["height"])
    b = p.read_bytes()
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
    i = 2
    while b[:2] == b"\xff\xd8" and i + 9 < len(b):
        if b[i] != 0xFF:
            break
        marker, seg = b[i + 1], int.from_bytes(b[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(b[i + 7:i + 9], "big"), int.from_bytes(b[i + 5:i + 7], "big")
        i += 2 + seg
    return None


def _gflow_home() -> Path:
    """gflow-cli's default home (its ``platformdirs.user_data_dir("gflow-cli", "ffroliva")``)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "ffroliva" / "gflow-cli"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "gflow-cli"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gflow-cli"


def _session_project_file() -> Path:
    return Path(os.environ.get("GFLOW_CLI_HOME") or _gflow_home()) / "flowfast_session_project"


def _gflow_profile() -> tuple[Path, str | None]:
    """Resolve gflow-cli's signed-in Chrome profile and its Chrome channel.

    Reads gflow-cli's files directly (no import), so flowfast installs on its own:
    ``FLOWFAST_PROFILE_DIR`` (a full path) wins; otherwise the profile name comes from
    ``FLOWFAST_PROFILE`` / ``GFLOW_CLI_PROFILE`` / ``default_profile`` in gflow-cli's
    config.toml / the only ``profile_*`` dir, under ``GFLOW_CLI_HOME`` or gflow-cli's own
    default home (``_gflow_home``: Windows, macOS and Linux).
    """
    if os.environ.get("FLOWFAST_PROFILE_DIR"):
        pdir = Path(os.environ["FLOWFAST_PROFILE_DIR"])
    else:
        home = Path(os.environ.get("GFLOW_CLI_HOME") or _gflow_home())
        name = os.environ.get("FLOWFAST_PROFILE") or os.environ.get("GFLOW_CLI_PROFILE")
        if not name:
            try:
                m = re.search(r'^default_profile\s*=\s*"([^"]+)"',
                              (home / "config.toml").read_text(encoding="utf-8"), re.M)
                name = m.group(1) if m else None
            except OSError:
                name = None
        if not name:
            found = sorted(home.glob("profile_*"))
            if len(found) != 1:
                raise RuntimeError(
                    f"no gflow-cli profile to use under {home} (found {len(found)}); "
                    "sign in with `gflow auth login` or set FLOWFAST_PROFILE(_DIR)")
            name = found[0].name.removeprefix("profile_")
        pdir = home / f"profile_{name}"
    if not pdir.is_dir():
        raise RuntimeError(f"gflow-cli profile not found: {pdir} (run `gflow auth login`)")
    marker = pdir / ".gflow_browser_strategy"
    channel = "chrome" if marker.is_file() and marker.read_text().strip() == "chrome" else None
    return pdir, channel


class Engine:
    def __init__(self, *, profile_dir: Path | None = None, channel: str | None = None,
                 headless: bool = True, idle_shutdown_s: float = 600, max_parallel: int = 8,
                 project_title: str = "flowfast", out_dir: Path | None = None) -> None:
        if profile_dir is None:
            profile_dir, channel = _gflow_profile()
        self.minter = Minter(profile_dir, channel=channel, headless=headless)
        self.wire: FlowWire | None = None
        self.idle_shutdown_s = idle_shutdown_s
        self.project_title = project_title
        self.session_project: str | None = None
        self.out_dir = out_dir or Path.cwd() / "out"
        self._sem = asyncio.Semaphore(max_parallel)
        self._start_lock = asyncio.Lock()
        self._last_use = time.monotonic()
        self._cookie_ts = 0.0
        self._idle_task: asyncio.Task[None] | None = None
        self._project_lock = asyncio.Lock()
        self.stats = {"uploads": 0, "refs_by_media_id": 0, "refs_by_sidecar": 0,
                      "refs_by_upload_cache": 0, "retries": 0}
        self._uploads: dict[tuple[str, str], tuple[str, str]] = {}
        self._upload_locks: dict[tuple[str, str], asyncio.Lock] = {}

    # -- lifecycle --------------------------------------------------------------

    async def _ensure(self) -> FlowWire:
        async with self._start_lock:
            if not self.minter.running or self.wire is None:
                await self.minter.start()
                cookies = await self.minter.cookies()
                ua = (self.minter.user_agent or "Mozilla/5.0").replace("HeadlessChrome", "Chrome")
                if self.wire is None:
                    self.wire = FlowWire(cookies, ua, browser_fetch=self.minter.fetch)
                else:
                    self.wire.set_cookies(cookies)
                self._cookie_ts = time.monotonic()
                try:
                    await self.wire.shell(force=True)
                except SignedOut:
                    # cookies read a beat too early after launch: re-read once
                    await asyncio.sleep(1.0)
                    self.wire.set_cookies(await self.minter.cookies())
                    await self.wire.shell(force=True)
            elif time.monotonic() - self._cookie_ts > 300:
                self.wire.set_cookies(await self.minter.cookies())  # pick up rotations
                self._cookie_ts = time.monotonic()
            if self.idle_shutdown_s and self._idle_task is None:
                self._idle_task = asyncio.create_task(self._idle_watch())
        self._last_use = time.monotonic()
        return self.wire

    async def _idle_watch(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.idle_shutdown_s))
            if self.minter.running and time.monotonic() - self._last_use > self.idle_shutdown_s:
                async with self._start_lock:
                    await self.minter.stop()

    async def aclose(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        await self.minter.stop()
        if self.wire:
            await self.wire.aclose()

    # -- operations ---------------------------------------------------------------

    async def credits(self) -> int:
        return await (await self._ensure()).credits()

    async def create_project(self, title: str) -> str:
        return await (await self._ensure()).create_project(title)

    async def project(self, project: str | None) -> str:
        if project:
            return project
        async with self._project_lock:
            if self.session_project is None:
                pfile = _session_project_file()
                try:
                    saved = pfile.read_text(encoding="utf-8").strip()
                    if saved:
                        self.session_project = saved
                except OSError:
                    pass
                if self.session_project is None:
                    self.session_project = await self.create_project(self.project_title)
                    try:
                        pfile.parent.mkdir(parents=True, exist_ok=True)
                        pfile.write_text(self.session_project, encoding="utf-8")
                    except OSError:
                        pass
        return self.session_project

    async def upload(self, ref: str | Path, *, project: str | None = None) -> tuple[str, str]:
        """Upload a local image once per (content, project); returns (media_id, filename).

        A bare media UUID is passed through. Parallel callers for the same file share
        one upload, so N views of one asset cost one ``maseQ``.
        """
        ref_s = str(ref)
        if _UUID.fullmatch(ref_s):  # a Flow media id: generated or uploaded earlier
            self.stats["refs_by_media_id"] += 1
            return ref_s, f"{ref_s}.jpg"
        path = Path(ref_s)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        # A file flowfast generated carries a sidecar with its media id. Reuse it when the
        # bytes are unchanged (an edited file, e.g. background removed, is uploaded anew).
        side = read_sidecar(path)
        if side and side.get("sha256") == digest and side.get("media_id"):
            self.stats["refs_by_sidecar"] += 1
            return str(side["media_id"]), path.name
        proj = await self.project(project)
        key = (digest, proj)
        lock = self._upload_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._uploads:
                self.stats["refs_by_upload_cache"] += 1
                return self._uploads[key]
            wire = await self._ensure()
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"

            async def attempt() -> str:
                token = await self.minter.mint("UPLOAD_IMAGE", project=proj)
                return await wire.upload_image(project=proj, data=data, mime=mime,
                                               filename=path.name, token=token)

            media = await _retrying(attempt)
            self.stats["uploads"] += 1
            self._uploads[key] = (media, path.name)
            return self._uploads[key]

    async def t2i(self, prompt: str, **kw: Any) -> dict[str, Any]:
        return await self.generate(prompt, **kw)

    async def i2i(self, prompt: str, refs: list[str | Path], **kw: Any) -> dict[str, Any]:
        if not refs:
            raise ValueError("i2i needs at least one reference image")
        return await self.generate(prompt, refs=refs, **kw)

    async def views(self, assets: list[str | Path], *, views: list[str] | None = None,
                    template: str | None = None, model: str = "nano2",
                    aspect: str = "1:1", out_dir: Path | None = None,
                    project: str | None = None) -> dict[str, Any]:
        """Every asset x every view, all in flight at once (bounded by ``max_parallel``).

        Each asset is uploaded once; each view is one generate call referencing it.
        Output: ``<out_dir>/<asset stem>_<view>.jpg``.
        """
        views = views or ["back", "left", "right"]
        unknown = [v for v in views if v not in VIEW_PROMPTS]
        if unknown and template is None:
            raise ValueError(f"unknown views {unknown}; known: {sorted(VIEW_PROMPTS)}")
        tpl = template or VIEW_TEMPLATE
        d = out_dir or self.out_dir
        t0 = time.perf_counter()

        async def one(asset: str | Path, view: str) -> dict[str, Any]:
            prompt = tpl.format(view=VIEW_PROMPTS.get(view, view))
            try:
                r = await self.generate(prompt, refs=[asset], model=model, aspect=aspect,
                                        project=project, out_dir=d,
                                        out_name=f"{Path(str(asset)).stem}_{view}")
                return {"asset": str(asset), "view": view, "ok": True,
                        "path": r["images"][0]["path"] if r["images"] else None,
                        "timings": r["timings"]}
            except Exception as e:  # noqa: BLE001 - one failed view must not sink the batch
                return {"asset": str(asset), "view": view, "ok": False, "error": str(e)[:300]}

        rows = await asyncio.gather(*(one(a, v) for a in assets for v in views))
        wall = time.perf_counter() - t0
        ok = sum(r["ok"] for r in rows)
        return {"wall_s": round(wall, 2), "ok": ok, "failed": len(rows) - ok,
                "images_per_min": round(ok / wall * 60, 1) if wall else None, "results": rows}

    async def generate(self, prompt: str, *, model: str = "nano2-lite", aspect: str = "1:1",
                       count: int = 1, project: str | None = None, download: bool = True,
                       out_dir: Path | None = None, refs: list[str | Path] | None = None,
                       out_name: str | None = None) -> dict[str, Any]:
        if model not in MODELS and not model.isupper():
            raise ValueError(f"unknown model {model!r}; known: {sorted(MODELS)}")
        if aspect not in ASPECTS:
            raise ValueError(f"unknown aspect {aspect!r}; known: {sorted(ASPECTS)}")
        if not 1 <= count <= 4:
            raise ValueError("count must be 1-4")
        t0 = time.perf_counter()
        wire = await self._ensure()
        proj = await self.project(project)
        timings: dict[str, float] = {"ready": time.perf_counter() - t0}
        ref_pairs: list[tuple[str, str]] = []
        if refs:
            s = time.perf_counter()
            ref_pairs = list(await asyncio.gather(*(self.upload(r, project=proj) for r in refs)))
            timings["upload"] = time.perf_counter() - s
        async with self._sem:
            async def attempt() -> list[Image]:
                s = time.perf_counter()
                token = await self.minter.mint("IMAGE_GENERATION", project=proj)
                timings["mint"] = timings.get("mint", 0) + time.perf_counter() - s
                s = time.perf_counter()
                try:
                    return await wire.generate_images(project=proj, prompt=prompt, token=token,
                                                      model=model, aspect=aspect, count=count,
                                                      refs=ref_pairs)
                finally:
                    timings["generate"] = timings.get("generate", 0) + time.perf_counter() - s

            images = await _retrying(attempt, timings)
        if download:
            s = time.perf_counter()
            d = out_dir or self.out_dir
            d.mkdir(parents=True, exist_ok=True)

            def name(i: int, im: Image) -> str:
                if out_name is None:
                    return f"{im.media_id}.jpg"
                return f"{out_name}.jpg" if len(images) == 1 else f"{out_name}_{i + 1}.jpg"

            await asyncio.gather(*(wire.download(im, str(d / name(i, im)))
                                   for i, im in enumerate(images)))
            for im in images:
                write_sidecar(Path(im.path or ""), im, project=proj, model=model, prompt=prompt,
                              refs=[m for m, _ in ref_pairs])
            timings["download"] = time.perf_counter() - s
        self._last_use = time.monotonic()
        timings["total"] = time.perf_counter() - t0
        return {"project_id": proj, "model": model, "aspect": aspect,
                "refs": [m for m, _ in ref_pairs],
                "images": [asdict(i) for i in images],
                "timings": {k: round(v, 3) for k, v in timings.items()}}

    # -- video ----------------------------------------------------------------------

    async def models(self) -> list[dict]:
        """Flow's live video model catalog (keys, durations, aspects, credit cost per tier)."""
        return await (await self._ensure()).video_catalog()

    async def video(self, prompt: str, *, start: str | Path | None = None,
                    model: str = "veo-lite", duration: int | None = None,
                    aspect: str = "16:9", project: str | None = None, download: bool = True,
                    out_dir: Path | None = None, out_name: str | None = None,
                    upscale: str | None = None, timeout_s: float = 900) -> dict[str, Any]:
        """Text-to-video, or image-to-video with ``start`` (path or media id).

        ``upscale="1080p"`` also fetches Flow's free 1080p upscale of the finished clip.

        Video COSTS CREDITS (Veo 3.1 Lite: 10 per clip on tier 1). Submit, then poll
        ``jwpduf`` every 5 s like the app, then ``as29s`` for the signed URL. A submit is
        re-sent only when Flow refused it (UNUSUAL_ACTIVITY), never after an unclear
        failure, so one call can never bill twice.
        """
        if aspect not in VIDEO_ASPECTS:
            raise ValueError(f"video aspect must be one of {sorted(VIDEO_ASPECTS)}")
        mode = "t2v" if start is None else "i2v"
        key = VIDEO_MODELS[model](mode, duration) if model in VIDEO_MODELS else model
        if model not in VIDEO_MODELS and "_" not in model:
            raise ValueError(f"unknown video model {model!r}; known: {sorted(VIDEO_MODELS)} "
                             "or a raw key from `flowfast models`")
        t0 = time.perf_counter()
        wire = await self._ensure()
        proj = await self.project(project)
        timings: dict[str, float] = {"ready": time.perf_counter() - t0}
        start_id, size = None, None
        if start is not None:
            s = time.perf_counter()
            start_id, _ = await self.upload(start, project=proj)
            size = _image_size(start)
            timings["upload"] = time.perf_counter() - s

        async def submit(token: str) -> Video:
            return await wire.generate_video(project=proj, prompt=prompt, token=token, key=key,
                                             aspect=aspect, start=start_id, start_size=size)

        vid = await self._submit_once(submit, proj, timings)
        vid = await self._await_render(vid, timings, timeout_s=timeout_s, project=proj)
        side = {"model": key, "aspect": aspect, "prompt": prompt, "start": start_id}
        if download:
            await self._save_video(vid, proj, side, out_dir=out_dir,
                                   name=out_name or vid.media_id, timings=timings)
        out: dict[str, Any] = {"project_id": proj, "model": key, "aspect": aspect,
                               "start": start_id, "video": _public(vid)}
        if upscale:
            up = await self._upscale(vid.workflow_id, vid.media_id, proj, aspect=aspect,
                                     scale=upscale, download=download, out_dir=out_dir,
                                     name=f"{out_name or vid.media_id}_{upscale}",
                                     side={**side, "source_workflow_id": vid.workflow_id},
                                     timings=timings)
            out["upscaled"] = _public(up)
        self._last_use = time.monotonic()
        timings["total"] = time.perf_counter() - t0
        out["timings"] = {k: round(v, 3) for k, v in timings.items()}
        return out

    async def upscale(self, source: str | Path, *, scale: str = "1080p",
                      aspect: str | None = None, download: bool = True,
                      out_dir: Path | None = None, out_name: str | None = None,
                      timeout_s: float = 900) -> dict[str, Any]:
        """Upscale a finished clip: a flowfast mp4 (its ``.flow.json`` sidecar) or a workflow id.

        ``1080p`` is free (Flow's own "download 1080p"); ``4k`` costs credits and is only
        offered on higher tiers, so Flow refuses it otherwise (nothing is billed then).
        """
        t0 = time.perf_counter()
        wire = await self._ensure()
        timings: dict[str, float] = {"ready": time.perf_counter() - t0}
        p = Path(str(source))
        side = read_sidecar(p) if p.is_file() else None
        if side and side.get("workflow_id"):
            wf, media, proj = side["workflow_id"], side["media_id"], side["project_id"]
            aspect = aspect or side.get("aspect")
            stem = out_name or f"{p.stem}_{scale}"
        elif _WORKFLOW.fullmatch(str(source)):
            rec = await wire.media(str(source))
            if rec is None or not rec.done or not rec.project_id:
                raise WireError("as29s", f"{source}: no finished video record")
            wf, media, proj = rec.workflow_id, rec.media_id, rec.project_id
            stem = out_name or f"{media}_{scale}"
        else:
            raise ValueError(f"{source}: pass a flowfast .mp4 (with its .flow.json sidecar) "
                             "or a video workflow id")
        aspect = aspect or "16:9"
        up = await self._upscale(wf, media, proj, aspect=aspect, scale=scale,
                                 download=download, out_dir=out_dir, name=stem,
                                 side={"source_workflow_id": wf, "aspect": aspect},
                                 timings=timings, timeout_s=timeout_s)
        timings["total"] = time.perf_counter() - t0
        return {"project_id": proj, "source_workflow_id": wf, "scale": scale,
                "video": _public(up), "timings": {k: round(v, 3) for k, v in timings.items()}}

    # -- video helpers ------------------------------------------------------------

    async def _upscale(self, workflow_id: str, media_id: str, project: str, *, aspect: str,
                       scale: str, download: bool, out_dir: Path | None, name: str,
                       side: dict[str, Any], timings: dict[str, float],
                       timeout_s: float = 900) -> Video:
        if scale not in UPSCALE_KEYS:
            raise ValueError(f"upscale must be one of {sorted(UPSCALE_KEYS)}")
        if aspect not in VIDEO_ASPECTS:
            raise ValueError(f"video aspect must be one of {sorted(VIDEO_ASPECTS)}")
        wire = await self._ensure()
        key = UPSCALE_KEYS[scale]

        async def submit(token: str) -> Video:
            return await wire.upscale_video(project=project, workflow_id=workflow_id,
                                            media_id=media_id, token=token, key=key,
                                            aspect=aspect)

        sub: dict[str, float] = {}
        up = await self._submit_once(submit, project, sub)
        up = await self._await_render(up, sub, timeout_s=timeout_s, project=project)
        if download:
            await self._save_video(up, project, {**side, "model": key}, out_dir=out_dir,
                                   name=name, timings=sub)
            dims = mp4_dims(Path(str(up.path)).read_bytes())
            need = {"1080p": 1080, "4k": 2160}[scale]
            if dims is None or min(dims) < need:
                raise WireError("upscale", f"{up.path}: got {dims}, not {scale} "
                                "(Flow returned a preview or the original; re-run, it is free)")
        for k, v in sub.items():
            timings[f"upscale_{k}"] = v
        return up

    async def _submit_once(self, submit, project: str,  # noqa: ANN001
                           timings: dict[str, float]) -> Video:
        """Mint + submit. Re-sent only when Flow refused it (UNUSUAL_ACTIVITY), never after
        an unclear failure, so one call can never bill twice."""
        async with self._sem:
            for i in range(len(_RETRY_DELAYS) + 1):
                s = time.perf_counter()
                token = await self.minter.mint("VIDEO_GENERATION", project=project)
                timings["mint"] = timings.get("mint", 0) + time.perf_counter() - s
                s = time.perf_counter()
                try:
                    vid = await submit(token)
                    timings["submit"] = time.perf_counter() - s
                    return vid
                except WireError as e:
                    if not _flagged(e) or i == len(_RETRY_DELAYS):
                        raise
                    self.stats["retries"] += 1
                    timings["retries"] = timings.get("retries", 0) + 1
                    await asyncio.sleep(_RETRY_DELAYS[i])
        raise AssertionError("unreachable")

    async def _await_render(self, vid: Video, timings: dict[str, float], *, timeout_s: float,
                            project: str) -> Video:
        """Poll ``jwpduf`` every 5 s like the app, then ``as29s`` for the signed URL.
        Polling holds no local resources, so it runs outside the semaphore."""
        wire = await self._ensure()
        s = time.perf_counter()
        deadline = time.monotonic() + timeout_s
        while not vid.done:
            if vid.failed:
                raise WireError("jwpduf", f"video {vid.workflow_id} failed with status {vid.status}")
            if time.monotonic() > deadline:
                raise WireError("jwpduf", f"video {vid.workflow_id} not done after {timeout_s:.0f}s "
                                f"(still in project {project}; nothing is lost)")
            await asyncio.sleep(5)
            self._last_use = time.monotonic()
            got = [v for v in await wire.video_status([vid.workflow_id])
                   if v.workflow_id == vid.workflow_id]
            if got:
                vid = got[0]
        timings["render"] = time.perf_counter() - s
        rec = await wire.media(vid.workflow_id)
        if rec and rec.url:
            vid.url, vid.size = rec.url, rec.size or vid.size
        return vid

    async def _save_video(self, vid: Video, project: str, side: dict[str, Any], *,
                          out_dir: Path | None, name: str, timings: dict[str, float]) -> None:
        wire = await self._ensure()
        s = time.perf_counter()
        d = out_dir or self.out_dir
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{name}.mp4"
        await wire.download_video(vid, str(path))
        sidecar_path(path).write_text(json.dumps({
            "media_id": vid.media_id, "project_id": project, "workflow_id": vid.workflow_id,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), **side,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, indent=2), encoding="utf-8")
        timings["download"] = time.perf_counter() - s

    async def fetch_video(self, workflow_id: str, *, out_dir: Path | None = None,
                          out_name: str | None = None) -> dict[str, Any]:
        """Download an existing clip by workflow id (free; e.g. one whose download failed)."""
        wire = await self._ensure()
        vid = await wire.media(workflow_id)
        if vid is None or not vid.done:
            raise WireError("as29s", f"{workflow_id}: no finished video record")
        d = out_dir or self.out_dir
        d.mkdir(parents=True, exist_ok=True)
        await wire.download_video(vid, str(d / f"{out_name or vid.media_id}.mp4"))
        out = asdict(vid)
        out.pop("url", None)
        return {"video": out}

    def status(self) -> dict[str, Any]:
        return {"browser_running": self.minter.running, "armed_project": self.minter.armed_project,
                "session_project": self.session_project, **self.minter.stats, **self.stats}
