"""flowfast CLI: Google Flow images and video over plain HTTP requests.

Run ``flowfast`` without arguments for an overview, ``flowfast <command> -h`` for details.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from flowfast import __version__
from flowfast.wire import ASPECTS, MODELS, UPSCALE_KEYS, VIDEO_ASPECTS, VIDEO_MODELS

DEFAULT_DAEMON = "http://127.0.0.1:8765"

OVERVIEW = """\
flowfast - Google Flow (Nano Banana images, Veo/Omni video) without UI automation.

It sends the same requests as the flow.google.com web app, directly over HTTP. A hidden
Chrome on your gflow-cli profile is only used to mint the reCAPTCHA token each request
needs (~0.15 s once warm). Requires a profile signed in once with `gflow auth login`.

WHAT IT CAN DO
  t2i      text -> image                                          free, ~7 s warm
  i2i      image(s) + text -> image (edit, restyle, combine)      free, ~10-20 s
  views    3D turnaround: N assets x back/left/right/... at once  free, 8 assets x 3 = ~2.5 min
  video    text -> video, or image -> video (--start)             COSTS CREDITS, ~25-60 s
  models   Flow's live video model list with credit prices
  upscale  upscale a finished video to 1080p                       free, ~30-40 s
  fetch    re-download an existing video by workflow id           free
  credits  show your credit balance
  serve    keep a warm daemon on http://127.0.0.1:8765 (recommended; the CLI uses it
           automatically when it is running)
  mcp      run as an MCP server (stdio) for Claude Code and other agents

EXAMPLES
  flowfast t2i "a lighthouse on a cliff, watercolor" --aspect 16:9
  flowfast i2i "paint it dark blue" --ref out/lighthouse.jpg
  flowfast views assets/*.jpg --views back,left,right --out views/
  flowfast video "a paper boat on a pond" --model omni-360p --duration 4
  flowfast video "slow 360 turntable, camera static" --start assets/house.jpg --upscale 1080p
  flowfast upscale out/clip.mp4        # 1080p version of an earlier clip (free)
  flowfast serve                       # in a second terminal: everything gets faster

CHAINING
  Every downloaded file gets a <name>.flow.json sidecar with its Flow media id. Passing
  that file to --ref / --start again skips the upload (unless the file was edited).
  A bare media id works too.

IF IT STOPS WORKING
  flowfast copies Flow's private web protocol. When Google changes it, look at what the
  original gflow-cli (github.com/ffroliva/gflow-cli) changed: see README "When it breaks".
"""


def _abs(paths: list[str]) -> list[str]:
    return [p if not Path(p).exists() else str(Path(p).resolve()) for p in paths]


def _abs1(p: str | None) -> str | None:
    return _abs([p])[0] if p else None


def _request(a: argparse.Namespace) -> tuple[str, dict]:
    common = {"project": a.project, "out_dir": str(Path(a.out).resolve())}
    if a.cmd == "video":
        return "video", {**common, "prompt": a.prompt, "start": _abs1(a.start),
                         "model": a.model, "duration": a.duration, "aspect": a.aspect,
                         "out_name": a.name, "upscale": a.upscale}
    common |= {"model": a.model, "aspect": a.aspect}
    if a.cmd == "t2i":
        return "t2i", {**common, "prompt": a.prompt, "count": a.count, "out_name": a.name}
    if a.cmd == "i2i":
        return "i2i", {**common, "prompt": a.prompt, "refs": _abs(a.ref), "count": a.count,
                       "out_name": a.name}
    return "views", {**common, "assets": _abs(a.assets),
                     "views": a.views.split(",") if a.views else None, "template": a.template}


async def _local(op: str, body: dict, parallel: int) -> dict:
    from flowfast.engine import Engine

    eng = Engine(idle_shutdown_s=0, max_parallel=parallel)
    out_dir = Path(body.pop("out_dir"))
    try:
        if op == "views":
            return await eng.views(body.pop("assets"), out_dir=out_dir, **body)
        if op == "video":
            return await eng.video(body.pop("prompt"), out_dir=out_dir, **body)
        return await getattr(eng, op)(out_dir=out_dir, **body)
    finally:
        await eng.aclose()


async def _simple(op: str, *args: object, **kw: object) -> object:
    from flowfast.engine import Engine

    eng = Engine(idle_shutdown_s=0)
    try:
        return await getattr(eng, op)(*args, **kw)
    finally:
        await eng.aclose()


def _running_daemon() -> str | None:
    """The local daemon's URL when one answers; a warm minter beats a cold browser."""
    import httpx

    try:
        httpx.get(f"{DEFAULT_DAEMON}/status", timeout=0.5).raise_for_status()
        return DEFAULT_DAEMON
    except httpx.HTTPError:
        return None


def _daemon(url: str, op: str, body: dict | None = None) -> dict:
    import httpx

    r = (httpx.post(f"{url}/{op}", json=body, timeout=1200) if body is not None
         else httpx.get(f"{url}/{op}", timeout=120))
    if r.status_code >= 400:
        sys.exit(f"flowfast: daemon error {r.status_code}: {r.text[:500]}")
    return r.json()


def _print_models(models: list[dict], show_all: bool) -> None:
    rows = [m for m in models if show_all or any(v for v in m["cost"].values())]
    print(f"{'key':<44} {'model':<26} {'sec':>3}  {'aspects':<11} credits (tier1/2/3)")
    for m in rows:
        asp = ",".join({1: "9:16", 2: "16:9"}.get(a, str(a)) for a in m["aspects"])
        cost = "/".join("-" if m["cost"].get(t) is None else str(m["cost"][t]) for t in (1, 2, 3))
        print(f"{m['key']:<44} {m['group'][:26]:<26} {m['duration'] or '':>3}  {asp:<11} {cost}")
    if not show_all:
        print(f"\n{len(rows)} of {len(models)} keys shown (those with a price on some tier; "
              "--all for every key). Pass any key to `flowfast video --model <key>`.")


def main() -> None:
    fmt = argparse.RawDescriptionHelpFormatter
    ap = argparse.ArgumentParser(prog="flowfast", description=OVERVIEW, formatter_class=fmt)
    ap.add_argument("--version", action="version", version=f"flowfast {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="<command>")

    def run_opts(p: argparse.ArgumentParser) -> None:
        p.add_argument("--project", help="Flow project id (default: one session project)")
        p.add_argument("--out", default="out", help="output directory (default: ./out)")
        p.add_argument("--daemon", help=f"daemon URL (default: {DEFAULT_DAEMON} when it runs)")
        p.add_argument("--local", action="store_true",
                       help="run in this process even when a daemon is running")
        p.add_argument("--parallel", type=int, default=8, help="max concurrent generations")

    def img_opts(p: argparse.ArgumentParser, model: str) -> None:
        p.add_argument("--model", default=model, choices=sorted(MODELS),
                       help=f"nano2-lite (fast), nano2 (best for edits), nano-pro, nano3 (Nano Banana 3, tier 3) (default {model})")
        p.add_argument("--aspect", default="1:1", choices=sorted(ASPECTS))
        run_opts(p)

    t = sub.add_parser("t2i", help="text -> image (free)", formatter_class=fmt,
                       description="Text to image. 1-4 images per call, ~7 s warm.",
                       epilog='example:\n  flowfast t2i "a red fox, studio light" -n 4 --aspect 16:9')
    t.add_argument("prompt")
    t.add_argument("-n", "--count", type=int, default=1, help="1-4 images in one call")
    t.add_argument("--name", help="output file stem (default: media id)")
    img_opts(t, "nano2-lite")

    i = sub.add_parser("i2i", help="image(s) + text -> image (free)", formatter_class=fmt,
                       description="Image to image: edit, restyle or combine reference images.",
                       epilog='examples:\n  flowfast i2i "make it night" --ref photo.jpg\n'
                              '  flowfast i2i "put the cat in the room" --ref cat.jpg --ref room.jpg\n'
                              '  flowfast i2i "add snow" --ref 46310151-5da6-...   (media id)')
    i.add_argument("prompt")
    i.add_argument("--ref", action="append", required=True,
                   help="image path or Flow media id; repeatable")
    i.add_argument("-n", "--count", type=int, default=1)
    i.add_argument("--name", help="output file stem (default: media id)")
    img_opts(i, "nano2")

    v = sub.add_parser("views", help="3D turnaround views for many assets at once (free)",
                       formatter_class=fmt,
                       description="Every asset x every view, all in parallel. Each asset is "
                                   "uploaded once.\nOutput: <out>/<asset>_<view>.jpg",
                       epilog="views: back, left, right, front, front_left, front_right, "
                              "back_left, back_right, top\n\nexample:\n"
                              "  flowfast views models/*.jpg --views back,left,right --out views")
    v.add_argument("assets", nargs="+", help="front/concept images, one per model")
    v.add_argument("--views", help="comma list (default back,left,right)")
    v.add_argument("--template", help="custom prompt with a {view} placeholder")
    img_opts(v, "nano2")

    vd = sub.add_parser(
        "video", help="text -> video, or image -> video with --start (COSTS CREDITS)",
        formatter_class=fmt,
        description="Generate one video clip and wait for it (~25-60 s). This costs credits:\n"
                    "  veo-lite (8 s, 720p)          10 credits\n"
                    "  omni-360p --duration 4         4 credits   (cheap tests)\n"
                    "  omni --duration 4 (720p)      12 credits   (3-10 s allowed)\n"
                    "Live prices per tier: `flowfast models`.",
        epilog='examples:\n  flowfast video "a paper boat on a pond" --model omni-360p --duration 4\n'
               '  flowfast video "slow 360 degree turntable, camera static" --start house.jpg\n'
               '  flowfast video "..." --model veo_3_1_t2v_lite   (any raw key)')
    vd.add_argument("prompt")
    vd.add_argument("--start", help="start frame: image path or media id (image -> video)")
    vd.add_argument("--model", default="veo-lite",
                    help=f"{', '.join(sorted(VIDEO_MODELS))} or a raw key (default veo-lite)")
    vd.add_argument("--duration", type=int, help="seconds (omni: 3-10; veo-lite: 8)")
    vd.add_argument("--aspect", default="16:9", choices=sorted(VIDEO_ASPECTS))
    vd.add_argument("--name", help="output file stem (default: media id)")
    vd.add_argument("--upscale", choices=sorted(UPSCALE_KEYS),
                    help="also fetch Flow's upscaled clip (1080p is free; 4k needs tier 3)")
    run_opts(vd)

    up = sub.add_parser(
        "upscale", help="upscale a finished video to 1080p (free)", formatter_class=fmt,
        description="Ask Flow for the upscaled version of a clip it already rendered (what the\n"
                    "web viewer's Download -> 1080p does). 1080p costs no credits; 4k is offered\n"
                    "on tier 3 only. Output: <name>_1080p.mp4 + sidecar, ~30-40 s.",
        epilog="examples:\n  flowfast upscale out/boat.mp4\n"
               "  flowfast upscale <workflow-id>     (from the video command's JSON output)")
    up.add_argument("source", help="a flowfast .mp4 (with its .flow.json) or a video workflow id")
    up.add_argument("--scale", default="1080p", choices=sorted(UPSCALE_KEYS))
    up.add_argument("--aspect", choices=sorted(VIDEO_ASPECTS),
                    help="source aspect when there is no sidecar (default 16:9)")
    up.add_argument("--out", default="out")
    up.add_argument("--name", help="output file stem (default: <source>_<scale>)")

    m = sub.add_parser("models", help="Flow's live video models and credit prices")
    m.add_argument("--all", action="store_true", help="also keys not offered on any tier")
    m.add_argument("--json", action="store_true")

    f = sub.add_parser("fetch", help="download an existing video by workflow id (free)")
    f.add_argument("workflow_id")
    f.add_argument("--out", default="out")
    f.add_argument("--name")

    sub.add_parser("credits", help="show your credit balance")
    sub.add_parser("status", help="show the running daemon's state")
    s = sub.add_parser("serve", help="run the warm HTTP daemon (recommended)",
                       description=f"HTTP API on {DEFAULT_DAEMON}: POST /t2i /i2i /views /video, "
                                   "GET /models /credits /status.")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--idle", type=float, default=600,
                   help="close the hidden browser after N idle seconds (0 = never)")
    s.add_argument("--out", default=None, help="default output directory")
    s.add_argument("--no-prewarm", action="store_true")
    sub.add_parser("mcp", help="run as an MCP server over stdio")
    a = ap.parse_args()

    if a.cmd is None:
        print(OVERVIEW)
        return
    if a.cmd in ("t2i", "i2i", "views", "video"):
        op, body = _request(a)
        daemon = a.daemon or (None if a.local else _running_daemon())
        if daemon:
            print(f"[flowfast] using daemon {daemon}", file=sys.stderr)
        if op == "video":
            print("[flowfast] video costs credits; rendering takes ~25-60 s", file=sys.stderr)
        res = _daemon(daemon, op, body) if daemon else asyncio.run(_local(op, body, a.parallel))
        print(json.dumps(res, indent=2))
    elif a.cmd == "models":
        daemon = _running_daemon()
        models = _daemon(daemon, "models")["models"] if daemon else asyncio.run(_simple("models"))
        if a.json:
            print(json.dumps(models, indent=2))
        else:
            _print_models(models, a.all)
    elif a.cmd == "upscale":
        daemon = _running_daemon()
        body = {"source": _abs1(a.source), "scale": a.scale, "aspect": a.aspect,
                "out_dir": str(Path(a.out).resolve()), "out_name": a.name}
        if daemon:
            res = _daemon(daemon, "upscale", body)
        else:
            src = body.pop("source")
            body["out_dir"] = Path(body["out_dir"])
            res = asyncio.run(_simple("upscale", src, **body))
        print(json.dumps(res, indent=2))
    elif a.cmd == "fetch":
        daemon = _running_daemon()  # the profile can only be open in one process
        body = {"workflow_id": a.workflow_id, "out_dir": str(Path(a.out).resolve()),
                "out_name": a.name}
        res = (_daemon(daemon, "fetch", body) if daemon else
               asyncio.run(_simple("fetch_video", a.workflow_id, out_dir=Path(a.out),
                                   out_name=a.name)))
        print(json.dumps(res, indent=2))
    elif a.cmd == "credits":
        daemon = _running_daemon()
        print(_daemon(daemon, "credits")["credits"] if daemon else asyncio.run(_simple("credits")))
    elif a.cmd == "status":
        daemon = _running_daemon()
        print(json.dumps(_daemon(daemon, "status"), indent=2) if daemon
              else f"no daemon on {DEFAULT_DAEMON} (start one with `flowfast serve`)")
    elif a.cmd == "serve":
        from flowfast.api import serve

        serve(port=a.port, out_dir=a.out, idle=a.idle, prewarm=not a.no_prewarm)
    elif a.cmd == "mcp":
        from flowfast.mcp_server import run

        run()


if __name__ == "__main__":
    main()
