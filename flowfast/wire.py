"""Flow's batchexecute RPCs over plain httpx. No browser in this module.

Every call is ``POST /_/AiSandboxAngularFrontend/data/batchexecute?rpcids=<id>``
with the profile's cookies and the page token ``at`` (``SNlM0e``) read from one
GET of the app shell. See poc/NOTES.md for the captured wire map.
"""

from __future__ import annotations

import base64
import json
import random
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlencode

import httpx

ORIGIN = "https://flow.google.com"
BATCH = f"{ORIGIN}/_/AiSandboxAngularFrontend/data/batchexecute"
CLIENT = 22  # the [null, 22] tool context every Flow RPC carries

MODELS = {
    "nano2-lite": "HARBOR_SEAL",
    "nano2": "BELUGA",  # Nano Banana 2.1; NARWHAL (labs name) -> rpc code 5 on flow.google.com
    "nano-pro": "GEM_PIX_2",
    "nano3": "BELUGA_THINKING_MED",  # Nano Banana 3; catalog: tier 3 only (0 credits)
    # imagen4 (IMAGEN_3_5) is not served on flow.google.com: rpc code 5 (NOT_FOUND)
}
# Flow's ImageAspectRatio enum, as sent in the generate request (verified by output size).
ASPECTS = {"1:1": 1, "9:16": 2, "16:9": 3, "3:4": 4, "4:3": 5}

# Video aspect enum (catalog: "portrait" keys allow only 1, "landscape" keys only 2).
VIDEO_ASPECTS = {"9:16": 1, "16:9": 2}
# Friendly video model names -> Flow model key builder (duration in seconds).
# The live catalog (`flowfast models`) is the source of truth; these are shortcuts.
VIDEO_MODELS = {
    "veo-lite": lambda mode, d: {"t2v": "veo_3_1_t2v_lite", "i2v": "veo_3_1_i2v_lite",
                                 "fl": "veo_3_1_interpolation_lite"}[mode]
    if d in (None, 8) else f"veo_3_1_{'t2v' if mode == 't2v' else 'i2v_s'}_lite_{d}s"
    + ("_fl" if mode == "fl" else ""),
    "omni": lambda mode, d: f"macaron_cookie_{ {'t2v': 't2v', 'i2v': 'i2v', 'fl': 'i2v_fl'}[mode] }"
    f"_{d or 8}s",
    "omni-360p": lambda mode, d: f"macaron_cookie_{ {'t2v': 't2v', 'i2v': 'i2v', 'fl': 'i2v_fl'}[mode] }"
    f"_{d or 8}s_360p",
}
VIDEO_STATUS = {6: "submitted", 2: "running", 3: "done"}
# Upscale targets -> Flow's upsampler keys (catalog). 1080p: 0 credits on every tier;
# 4k: tier 3 only (50 credits), refused on lower tiers.
UPSCALE_KEYS = {"1080p": "veo_3_1_upsampler_1080p", "4k": "veo_3_1_upsampler_4k"}

_XSSI = ")]}'"
_URL_RE = re.compile(r"https://flow-content\.google/image/[^\"\\\s]+")
# Since Dec 2026 some replies carry only a signed lh3 URL instead of flow-content.google.
_LH3_RE = re.compile(r"https://lh3\.googleusercontent\.com/asb/[^\"\\\s]+")


class WireError(RuntimeError):
    def __init__(self, rpcid: str, msg: str, *, status: int | None = None, raw: str = "") -> None:
        super().__init__(f"{rpcid}: {msg}")
        self.rpcid, self.status, self.raw = rpcid, status, raw


class SignedOut(WireError):
    pass


class NoImages(WireError):
    """Google answered the generate call without any image (filtered or a silent block)."""


@dataclass
class Image:
    media_id: str
    workflow_id: str | None
    url: str
    width: int | None = None
    height: int | None = None
    seed: int | None = None
    path: str | None = None


@dataclass
class Video:
    workflow_id: str
    project_id: str | None
    media_id: str
    status: int | None
    url: str | None = None
    size: int | None = None
    key: str | None = None
    path: str | None = None

    @property
    def done(self) -> bool:
        return self.status == 3

    @property
    def failed(self) -> bool:
        return self.status is not None and self.status not in VIDEO_STATUS


@dataclass
class _Shell:
    at: str
    fsid: str | None
    bl: str | None


def parse_frames(text: str) -> tuple[dict[str, object], list[list]]:
    """Return ({rpcid: decoded payload}, [error frames]) from a batchexecute reply."""
    if text.startswith(_XSSI):
        text = text[len(_XSSI):]
    payloads: dict[str, object] = {}
    errors: list[list] = []
    dec = json.JSONDecoder()
    i = 0
    while i < len(text):
        # chunk-length line, then a JSON array
        while i < len(text) and text[i] in " \r\n":
            i += 1
        j = text.find("\n", i)
        if j < 0:
            break
        i = j + 1
        try:
            arr, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            break
        i = end
        for item in arr if isinstance(arr, list) else []:
            if not isinstance(item, list) or not item:
                continue
            if item[0] == "wrb.fr":
                rpcid, body = item[1], item[2]
                if body is None:
                    errors.append(item)
                else:
                    payloads[rpcid] = json.loads(body)
            elif item[0] == "er":
                errors.append(item)
    return payloads, errors


@dataclass
class FlowWire:
    cookies: list[tuple[str, str]]
    user_agent: str
    timeout: float = 90.0
    _shell: _Shell | None = None
    _reqid: int = field(default_factory=lambda: 1000 + secrets.randbelow(9000))
    # Set by the engine: GET through the browser's cookie store -> (status, ctype, body).
    browser_fetch: Callable[[str], Awaitable[tuple[int, str, bytes]]] | None = None
    client: httpx.AsyncClient = field(init=False)

    def __post_init__(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=10),
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
        )

    # -- plumbing -----------------------------------------------------------------

    def set_cookies(self, cookies: list[tuple[str, str]]) -> None:
        self.cookies = cookies

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "user-agent": self.user_agent,
            "accept-language": "en-US,en;q=0.9",
            "cookie": "; ".join(f"{n}={v}" for n, v in self.cookies),
        }

    async def shell(self, *, force: bool = False) -> _Shell:
        if self._shell and not force:
            return self._shell
        r = await self.client.get(f"{ORIGIN}/", headers={**self._headers, "accept": "text/html"})
        if r.status_code != 200:
            raise WireError("shell", f"HTTP {r.status_code}", status=r.status_code)

        def wiz(k: str) -> str | None:
            m = re.search(rf'"{k}":"([^"]*)"', r.text)
            return m.group(1) if m else None

        at = wiz("SNlM0e")
        if not at:
            raise SignedOut("shell", "app shell carries no `at` token: profile is signed out",
                            status=200, raw=r.text[:300])
        self._shell = _Shell(at, wiz("FdrFJe"), wiz("cfb2h"))
        return self._shell

    async def rpc(self, rpcid: str, payload: object, *, source_path: str = "/") -> object:
        for attempt in (0, 1):
            sh = await self.shell(force=attempt == 1)
            self._reqid += 100_000
            q = {"rpcids": rpcid, "source-path": source_path, "bl": sh.bl, "f.sid": sh.fsid,
                 "hl": "en", "_reqid": str(self._reqid), "rt": "c"}
            body = urlencode({
                "f.req": json.dumps(
                    [[[rpcid, json.dumps(payload, separators=(",", ":")), None, "generic"]]]),
                "at": sh.at,
            })
            r = await self.client.post(
                f"{BATCH}?{urlencode({k: v for k, v in q.items() if v is not None})}",
                content=body,
                headers={**self._headers,
                         "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                         "x-same-domain": "1", "origin": ORIGIN, "referer": f"{ORIGIN}/"},
            )
            if r.status_code in (400, 401) and attempt == 0:
                continue  # stale `at`: re-read the shell once
            if r.status_code != 200:
                raise WireError(rpcid, f"HTTP {r.status_code}", status=r.status_code, raw=r.text[:2000])
            payloads, errors = parse_frames(r.text)
            if rpcid in payloads:
                return payloads[rpcid]
            raise WireError(rpcid, f"no payload, errors={json.dumps(errors)[:500]}",
                            status=200, raw=r.text[:2000])
        raise AssertionError("unreachable")

    # -- RPCs ---------------------------------------------------------------------

    async def credits(self) -> int:
        res = await self.rpc("nzlxg", [])
        return int(res[0])  # type: ignore[index]

    async def create_project(self, title: str) -> str:
        res = await self.rpc("jHPbke", ["projects/*", [None, [title]], [None, CLIENT]])
        return str(res[0])  # type: ignore[index]

    async def upload_image(self, *, project: str, data: bytes, mime: str, filename: str,
                           token: str) -> str:
        """``maseQ``: upload a reference image into ``project``; returns its media id.

        Needs a reCAPTCHA token minted with action ``UPLOAD_IMAGE``.
        """
        ctx = [None, CLIENT, None, None, None, project, None, None, None, None, [token, 1]]
        payload = [ctx, base64.b64encode(data).decode("ascii"), mime, 1, None, None, None, None,
                   filename, None, str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]
        res = await self.rpc("maseQ", payload, source_path=f"/project/{project}")
        # reply: [[media_id, project_id, workflow_id, ...], [workflow record]]
        head = res[0] if isinstance(res, list) and res else None  # type: ignore[index]
        media = head[0] if isinstance(head, list) and head else head
        if not isinstance(media, str):
            raise WireError("maseQ", f"unexpected upload reply: {json.dumps(res)[:300]}")
        return media

    async def generate_images(self, *, project: str, prompt: str, token: str,
                              model: str = "nano2-lite", aspect: str = "1:1",
                              count: int = 1, seed: int | None = None,
                              refs: list[tuple[str, str]] | None = None) -> list[Image]:
        """``ogiZ0b``: synchronous text/image-to-image; one reCAPTCHA token per call.

        ``refs``: ``[(media_id, filename), ...]`` of uploaded reference images. Each becomes
        an image chip in the prompt (as the composer sends it), followed by the text.
        """
        ctx = [None, CLIENT, None, None, None, project, None, None, None, None, [token, 1]]
        refs = refs or []
        ref_list = [[m, None, None, None, 1] for m, _ in refs] or None
        segments: list = [[None, [[m, fn]]] for m, fn in refs]
        segments.append([("  " + prompt) if refs else prompt])
        items = [
            [None, None, ref_list,
             (seed + i) if seed is not None else random.randrange(1, 2**31),
             ASPECTS[aspect], MODELS.get(model, model), None, ctx, [segments],
             None, None, None, str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]
            for i in range(count)
        ]
        res = await self.rpc("ogiZ0b", [None, items, 1, ctx, [str(uuid.uuid4()).upper()]],
                             source_path=f"/project/{project}")
        images = _parse_images(res)
        if not images:
            # Google answered without images (filtered, or a silent block): not a success.
            raise NoImages("ogiZ0b", f"no images in reply (asked {count}): "
                            f"{json.dumps(res)[:500]}", status=200)
        return images

    # -- video --------------------------------------------------------------------

    async def video_catalog(self) -> list[dict]:
        """``HTrJv``: Flow's own model catalog (what the model picker shows).

        Returns one dict per model key: key, group, duration, aspects, inputs, cost per tier.
        Includes image-free keys only (video + upsamplers); read live so new keys show up.
        """
        res = await self.rpc("HTrJv", [])
        return _parse_catalog(res)

    async def generate_video(self, *, project: str, prompt: str, token: str, key: str,
                             aspect: str = "16:9", start: str | None = None,
                             start_size: tuple[int, int] | None = None) -> Video:
        """Submit one video; returns at once (Flow renders async, poll with ``video_status``).

        t2v goes out on ``YhhmEf``; with a ``start`` frame (media id) on ``eb1hJf``
        (shapes in poc/NOTES.md). Needs a ``VIDEO_GENERATION`` token. The start frame carries
        the crop the composer would apply: ``[top, left, bottom, right]`` as fractions,
        centred, to the video's aspect (``start_size`` = the frame's pixel size; square if
        unknown).
        """
        ctx = [None, CLIENT, None, None, None, project, None, None, None, None, [token, 1]]
        batch = str(uuid.uuid4()).upper()
        ids = [None, None, None, None, str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]
        text = [None, None, [[[prompt]]]]
        if start is None:
            rpcid = "YhhmEf"
            item = [text, key, VIDEO_ASPECTS[aspect], None, ids]
        else:
            rpcid = "eb1hJf"
            frame = [None, start, None, None, None, _center_crop(start_size or (1, 1), aspect)]
            item = [text, key, VIDEO_ASPECTS[aspect], None, frame, ids]
        payload = [[item], ctx, [batch, 2]]
        res = await self.rpc(rpcid, payload, source_path=f"/project/{project}")
        recs = _video_records(res)
        if not recs:
            raise WireError(rpcid, f"no generation record in reply: {json.dumps(res)[:300]}")
        return recs[0]

    async def upscale_video(self, *, project: str, workflow_id: str, media_id: str, token: str,
                            key: str = "veo_3_1_upsampler_1080p",
                            aspect: str = "16:9") -> Video:
        """``p0UkFb``: upscale a finished clip (what the viewer's download → 1080p does).

        Returns at once with a new record whose workflow id is ``<workflow>_upsampled``;
        poll it with ``video_status`` and fetch it with ``media`` like any video. Needs a
        ``VIDEO_GENERATION`` token. The 1080p upsampler costs 0 credits (measured 2026-11-21).
        Shape captured from the web app; slot 6 is a constant 2 in every capture.
        """
        ctx = [None, CLIENT, None, None, None, project, None, None, None, None, [token, 1]]
        item: list = [None] * 32
        item[0] = [None, workflow_id]
        item[2] = VIDEO_ASPECTS[aspect]
        item[4] = [None, media_id, None, None, str(uuid.uuid4()).upper()]
        item[6] = 2
        item[31] = key
        payload = [[item], ctx, [str(uuid.uuid4()).upper()]]
        res = await self.rpc("p0UkFb", payload, source_path=f"/project/{project}/edit/{media_id}")
        recs = [r for r in _video_records(res) if r.workflow_id.endswith("_upsampled")]
        if not recs:
            raise WireError("p0UkFb", f"no upscale record in reply: {json.dumps(res)[:300]}")
        return recs[0]

    async def video_status(self, workflow_ids: list[str]) -> list[Video]:
        """``jwpduf``: the poll the app itself runs every 5 s."""
        res = await self.rpc("jwpduf", [None, None, [[w] for w in workflow_ids]])
        return _video_records(res)

    async def media(self, workflow_id: str) -> Video | None:
        """``as29s`` with the bare workflow id: the record with a signed
        ``flow-content.google/video/<workflow>`` URL (the original mp4, no cookies needed).

        The app itself sends ``[id, null, [1]]``, which returns an ``lh3.../asb/`` link
        instead: that one is the poster JPEG, and its ``=m18``/``=m22`` variants are 360p/720p
        transcodes, not the original. Measured 2026-11-13.
        """
        res = await self.rpc("as29s", [workflow_id])
        recs = _video_records([res])
        if not recs:
            return None
        m = _VIDEO_URL_RE.search(json.dumps(res))
        recs[0].url = m.group(0).encode().decode("unicode_escape") if m else None
        return recs[0]

    async def download_video(self, vid: Video, path: str) -> str:
        """GET the signed mp4 URL; check the bytes are an mp4 of the size Flow reported."""
        if not vid.url:
            raise WireError("download", f"video {vid.media_id} has no URL")
        r = await self.client.get(vid.url)
        if r.status_code != 200:
            raise WireError("download", f"HTTP {r.status_code}", status=r.status_code)
        if r.content[4:8] != b"ftyp":
            raise WireError("download", f"not an mp4 ({r.headers.get('content-type')})")
        if vid.size and len(r.content) != vid.size:
            raise WireError("download", f"size {len(r.content)} != reported {vid.size}")
        with open(path, "wb") as fh:
            fh.write(r.content)
        vid.path = path
        return path

    async def download(self, img: Image, path: str) -> str:
        url = img.url
        if _LH3_RE.match(url) and "=" not in url.rsplit("/", 1)[-1]:
            url += "=s0"  # lh3 otherwise redirects to a 512 px thumbnail; s0 = original size
        if _LH3_RE.match(img.url):
            if self.browser_fetch is None:
                raise WireError("download", "lh3 image URL needs the browser (no browser_fetch)")
            status, ctype, body = await self.browser_fetch(url)
        else:
            r = await self.client.get(url)
            status, ctype, body = r.status_code, r.headers.get("content-type", ""), r.content
        if status != 200 or not ctype.startswith("image/"):
            raise WireError("download", f"HTTP {status}, {ctype or 'no content type'}: {url[:120]}",
                            status=status)
        with open(path, "wb") as fh:
            fh.write(body)
        img.path = path
        return path

    async def aclose(self) -> None:
        await self.client.aclose()


def _parse_images(res: object) -> list[Image]:
    out: list[Image] = []
    entries = res[0] if isinstance(res, list) and res and isinstance(res[0], list) else []
    for e in entries:
        if not (isinstance(e, list) and e and isinstance(e[0], str)):
            continue
        blob = json.dumps(e)
        m = _URL_RE.search(blob) or _LH3_RE.search(blob)
        if not m:
            continue
        url = m.group(0).encode().decode("unicode_escape")
        dims = _find_dims(e)
        seed = None
        try:
            seed = int(e[6][0][1])
        except (IndexError, TypeError, ValueError):
            pass
        out.append(Image(media_id=e[0], workflow_id=e[2] if len(e) > 2 else None, url=url,
                         width=dims[0] if dims else None, height=dims[1] if dims else None,
                         seed=seed))
    return out


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Workflow ids: a uuid, or a uuid with a suffix for derived clips (``<uuid>_upsampled``).
_WORKFLOW_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(_[a-z]+)?$")
_ASB_RE = re.compile(r"https://flow-content\.google/video/[^\"\\\s]+")
_VIDEO_URL_RE = re.compile(r"https://flow-content\.google/video/[^\"\s]+")


def _center_crop(size: tuple[int, int], aspect: str) -> list:
    """Centred crop box ``[top, left, bottom, right]`` (fractions; 0 sent as null, as the
    app does). A square frame into 16:9 gives ``[0.21875, null, 0.78125, 1]`` (captured)."""
    w, h = size
    aw, ah = (16, 9) if aspect == "16:9" else (9, 16)
    target, src = aw / ah, w / h
    if src > target:  # too wide: trim left/right
        f = target / src
        box = [0.0, (1 - f) / 2, 1.0, (1 + f) / 2]
    else:  # too tall: trim top/bottom
        f = src / target
        box = [(1 - f) / 2, 0.0, (1 + f) / 2, 1.0]
    return [None if v == 0 else (1 if v == 1 else round(v, 6)) for v in box]


def _video_records(node: object) -> list[Video]:
    """Find generation records ``[workflow, project, media, _, _, DETAILS, _, MEDIA_INFO]`` by
    shape, wherever the wrapper puts them (the same approach gflow-cli uses)."""
    out: list[Video] = []

    def walk(n: object) -> None:
        if not isinstance(n, list):
            return
        if (len(n) > 5 and isinstance(n[0], str) and _WORKFLOW_RE.match(n[0])
                and isinstance(n[2], str) and _UUID_RE.match(n[2]) and isinstance(n[5], list)):
            d = n[5]
            status = d[8][0] if len(d) > 8 and isinstance(d[8], list) and d[8] else None
            m = _ASB_RE.search(json.dumps(n))
            key = None
            try:
                key = d[6][1][0][0]
            except (IndexError, TypeError):
                pass
            out.append(Video(workflow_id=n[0], project_id=n[1] if isinstance(n[1], str) else None,
                             media_id=n[2], status=status, url=m.group(0) if m else None,
                             size=d[13] if len(d) > 13 and isinstance(d[13], int) else None,
                             key=key))
            return
        for c in n:
            walk(c)

    walk(node)
    return out


def _parse_catalog(res: object) -> list[dict]:
    out: list[dict] = []

    def walk(n: object) -> None:
        if not isinstance(n, list):
            return
        if (len(n) > 2 and isinstance(n[0], str) and isinstance(n[1], list) and n[1]
                and isinstance(n[1][0], list) and n[1][0] and isinstance(n[1][0][0], str)):
            ends = [x for x in n if isinstance(x, list) and len(x) == 3
                    and all(isinstance(i, int) for i in x)]
            for m in n[1]:
                if not (isinstance(m, list) and m and isinstance(m[0], str)):
                    continue
                g = (lambda i, m=m: m[i] if len(m) > i else None)
                cost = {}
                for c in g(4) or []:
                    try:
                        cost[c[0]] = c[1][0][1] if c[1] and c[1][0] else None
                    except (IndexError, TypeError):
                        pass
                out.append({"key": m[0], "group": n[0], "duration": g(16),
                            "aspects": [a for a in (g(12) or [[]])[0]],
                            "inputs": g(7), "cost": cost,
                            "ends": "-".join(map(str, ends[0])) if ends else None})
            return
        for c in n:
            walk(c)

    walk(res)
    return out


def mp4_dims(data: bytes) -> tuple[int, int] | None:
    """``(width, height)`` of the largest track in an mp4's ``moov/trak/tkhd`` boxes.
    tkhd ends with width/height as 16.16 fixed point; audio tracks are 0x0."""
    import struct

    def boxes(s: int, e: int):  # noqa: ANN202
        p = s
        while p + 8 <= e:
            size, kind = struct.unpack_from(">I4s", data, p)
            h = 8
            if size == 1 and p + 16 <= e:
                size, h = struct.unpack_from(">Q", data, p + 8)[0], 16
            elif size == 0:
                size = e - p
            if size < h or p + size > e:
                return
            yield kind, p + h, p + size
            p += size

    def walk(s: int, e: int):  # noqa: ANN202
        for kind, b, x in boxes(s, e):
            if kind in (b"moov", b"trak"):
                yield from walk(b, x)
            elif kind == b"tkhd" and x - b >= 84:
                w, h = struct.unpack_from(">II", data, x - 8)
                yield w >> 16, h >> 16

    return max(walk(0, len(data)), key=lambda d: d[0] * d[1], default=None)


def _find_dims(node: object) -> tuple[int, int] | None:
    if isinstance(node, list):
        if (len(node) == 2 and all(isinstance(x, int) for x in node)
                and all(256 <= x <= 8192 for x in node)):
            return node[0], node[1]
        for child in node:
            if (found := _find_dims(child)) is not None:
                return found
    return None
