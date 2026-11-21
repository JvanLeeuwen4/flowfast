"""Live video test: t2v (Omni 360p 4s) and i2v (Veo Lite from a test asset in $FLOWFAST_TEST_ASSETS) in parallel,
then a free 1080p upscale of the t2v clip. Optional: FLOWFAST_RECOVER_WORKFLOW=<workflow id> also
re-downloads an existing clip (e.g. one gflow-cli rendered but could not download).
COSTS ~14 credits. Results go to bench/out/ (not committed)."""
import asyncio, json, os, time
from pathlib import Path
from flowfast.engine import Engine

OUT = Path("bench/out/video")
ASSET = Path(os.environ.get("FLOWFAST_TEST_ASSETS", "assets")) / "bakery.jpg"

async def main():
    eng = Engine(idle_shutdown_s=0)
    res = {}
    try:
        res["credits_before"] = await eng.credits()
        t = time.perf_counter()
        async def run(name, coro):
            try:
                return name, await coro
            except Exception as e:  # noqa: BLE001
                return name, {"error": str(e)[:400]}
        rows = await asyncio.gather(
            run("t2v_omni360p_4s", eng.video("a red paper boat drifting on a calm pond, gentle ripples",
                                             model="omni-360p", duration=4, aspect="16:9",
                                             out_dir=OUT, out_name="t2v_omni360p_4s")),
            run("i2v_veo_lite", eng.video("slow 360 degree turntable rotation of the building, "
                                          "camera static, plain background",
                                          start=ASSET, model="veo-lite", aspect="16:9",
                                          out_dir=OUT, out_name="i2v_bakery_turntable")),
            *([run("recover", eng.fetch_video(os.environ["FLOWFAST_RECOVER_WORKFLOW"],
                                              out_dir=OUT, out_name="recovered"))]
              if os.environ.get("FLOWFAST_RECOVER_WORKFLOW") else []),
        )
        res.update(dict(rows))
        if "video" in res["t2v_omni360p_4s"]:
            _, res["upscale_1080p"] = await run("upscale_1080p", eng.upscale(
                OUT / "t2v_omni360p_4s.mp4", out_dir=OUT))
        res["wall_s"] = round(time.perf_counter() - t, 1)
        res["credits_after"] = await eng.credits()
    finally:
        await eng.aclose()
    print(json.dumps(res, indent=1))
    Path("bench/out/video_results.json").write_text(json.dumps(res, indent=1))

asyncio.run(main())
