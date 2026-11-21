"""flowfast test & benchmark harness. Writes bench/out/results.json (not committed).

Run from the repo root with gflow-cli's interpreter:
    & "$env:APPDATA\\uv\\tools\\gflow-cli\\Scripts\\python.exe" bench\\run_tests.py [--only T3,T4]

Every test is independent and records either its measurements or its error.
Credits are read before and after each model test so cost is measured, not assumed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flowfast.engine import Engine  # noqa: E402
from flowfast.wire import WireError  # noqa: E402

PY = sys.executable
GFLOW = shutil.which("gflow-cli") or "gflow-cli"
OUT = ROOT / "bench" / "out"
RESULTS = ROOT / "bench" / "out" / "results.json"
PROMPTS = [
    "a small red teapot on a wooden table, studio light",
    "a paper boat floating on a puddle, overcast morning",
    "a brass compass on an old map, warm lamp light",
    "a cactus in a terracotta pot, minimalist white background",
    "a vintage bicycle leaning on a yellow wall",
    "a bowl of ramen seen from above, steam rising",
    "a lighthouse at dusk, long exposure clouds",
    "a stack of colorful macarons on a marble counter",
]
results: dict[str, dict] = {}


def save() -> None:
    RESULTS.write_text(json.dumps(results, indent=2), encoding="utf-8")


def record(name: str, data: dict) -> None:
    results[name] = data
    save()
    print(f"[{name}] {json.dumps(data)[:600]}", flush=True)


def summary(xs: list[float]) -> dict:
    if not xs:
        return {}
    return {"n": len(xs), "min": round(min(xs), 2), "median": round(statistics.median(xs), 2),
            "max": round(max(xs), 2), "mean": round(statistics.mean(xs), 2)}


def chrome_rss_mb(profile_hint: str) -> float | None:
    ps = ("Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{profile_hint}*' }} | "
          "Measure-Object -Property WorkingSetSize -Sum | ForEach-Object { $_.Sum }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                             text=True, timeout=30).stdout.strip()
        return round(int(out) / 1e6, 1) if out else 0.0
    except Exception:  # noqa: BLE001
        return None


def run_wall(cmd: list[str], env: dict | None = None, timeout: int = 400) -> tuple[float, int, str]:
    t0 = time.perf_counter()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=ROOT,
                       env={**os.environ, "GFLOW_CLI_UPDATE_CHECK": "0", **(env or {})},
                       encoding="utf-8", errors="replace")
    return time.perf_counter() - t0, p.returncode, (p.stdout + p.stderr)[-1500:]


# ---------------------------------------------------------------------------- tests


def t1_gflow_baseline() -> None:
    """gflow-cli's own UI-automation route (default: scratch project per call)."""
    walls, codes = [], []
    for i in range(2):
        w, rc, tail = run_wall([GFLOW, "image", "t2i", PROMPTS[i], "--model", "nano2-lite",
                                "--aspect", "1:1", "--out", str(OUT / "t1"), "--json"])
        walls.append(w)
        codes.append(rc)
    record("T1_gflow_ui_automation", {"wall_s": summary(walls), "exit_codes": codes,
                                      "last_output_tail": tail[-300:]})


def t2_flowfast_cold_cli() -> None:
    """New process per image: python start + browser launch + arm + mint + generate."""
    walls, inner = [], []
    for i in range(4):
        w, rc, out = run_wall([PY, "-m", "flowfast", "t2i", PROMPTS[i + 2], "--out",
                               str(OUT / "t2")])
        walls.append(w)
        try:
            inner.append(json.loads(out[out.index("{"):])["timings"])
        except Exception:  # noqa: BLE001
            inner.append({"rc": rc, "tail": out[-300:]})
    record("T2_flowfast_cold_cli", {"wall_s": summary(walls), "inner_timings": inner})


async def t3_warm_sequential(eng: Engine) -> None:
    """Warm engine: 5 images back to back. First call pays launch + project + arm."""
    rows = []
    for i in range(5):
        t0 = time.perf_counter()
        r = await eng.t2i(PROMPTS[i], out_dir=OUT / "t3")
        rows.append({"wall": round(time.perf_counter() - t0, 3), **r["timings"]})
    warm = [r["wall"] for r in rows[1:]]
    record("T3_warm_sequential", {"first_call": rows[0], "warm_wall_s": summary(warm),
                                  "warm_mint_s": summary([r["mint"] for r in rows[1:]]),
                                  "warm_generate_s": summary([r["generate"] for r in rows[1:]]),
                                  "rows": rows, "status": eng.status()})


async def _parallel(eng: Engine, n: int, tag: str) -> dict:
    eng._sem = asyncio.Semaphore(n)  # noqa: SLF001
    t0 = time.perf_counter()
    res = await asyncio.gather(*(eng.t2i(PROMPTS[i % len(PROMPTS)], out_dir=OUT / tag)
                                 for i in range(n)), return_exceptions=True)
    wall = time.perf_counter() - t0
    ok = [r for r in res if isinstance(r, dict)]
    errs = [repr(r)[:300] for r in res if not isinstance(r, dict)]
    return {"n": n, "wall_s": round(wall, 2), "ok": len(ok), "errors": errs,
            "images_per_min": round(len(ok) / wall * 60, 1),
            "per_request_total_s": summary([r["timings"]["total"] for r in ok]),
            "per_request_mint_s": summary([r["timings"]["mint"] for r in ok]),
            "per_request_generate_s": summary([r["timings"]["generate"] for r in ok])}


async def t4_parallel(eng: Engine) -> None:
    record("T4_parallel_4", await _parallel(eng, 4, "t4"))


async def t5_batch_count4(eng: Engine) -> None:
    """One generate call with count=4 -> one token for four images."""
    t0 = time.perf_counter()
    r = await eng.t2i(PROMPTS[5], count=4, out_dir=OUT / "t5")
    record("T5_one_call_count_4", {"wall_s": round(time.perf_counter() - t0, 2),
                                    "images": len(r["images"]), "timings": r["timings"]})


async def t6_parallel_8(eng: Engine) -> None:
    record("T6_parallel_8", await _parallel(eng, 8, "t6"))


async def t7_token_single_use(eng: Engine) -> None:
    wire = await eng._ensure()  # noqa: SLF001
    proj = await eng.project(None)
    token = await eng.minter.mint(project=proj)
    first = await wire.generate_images(project=proj, prompt=PROMPTS[6], token=token)
    try:
        await wire.generate_images(project=proj, prompt=PROMPTS[7], token=token)
        second = "ACCEPTED (token reusable)"
    except WireError as e:
        second = f"rejected: {str(e)[:200]}"
    record("T7_token_single_use", {"first": f"ok, {len(first)} image(s)", "second_same_token": second})


async def t8_cross_project(eng: Engine) -> None:
    """Minter armed on the session project; generate in a fresh project B."""
    wire = await eng._ensure()  # noqa: SLF001
    b = await wire.create_project("flowfast-cross")
    token = await eng.minter.mint(project=eng.minter.armed_project or b)
    try:
        imgs = await wire.generate_images(project=b, prompt=PROMPTS[1], token=token)
        res = f"ok, {len(imgs)} image(s)"
    except WireError as e:
        res = f"rejected: {str(e)[:200]}"
    record("T8_token_cross_project", {"armed_on": eng.minter.armed_project, "generated_in": b,
                                       "result": res})


async def t9_token_ttl(eng: Engine) -> None:
    wire = await eng._ensure()  # noqa: SLF001
    proj = await eng.project(None)
    out = {}
    tokens = {}
    for age in (60, 110, 150):
        tokens[age] = (time.monotonic(), await eng.minter.mint(project=proj))
    for age in (60, 110, 150):
        minted_at, tok = tokens[age]
        await asyncio.sleep(max(0, age - (time.monotonic() - minted_at)))
        try:
            await wire.generate_images(project=proj, prompt=PROMPTS[3], token=tok)
            out[f"{age}s"] = "accepted"
        except WireError as e:
            out[f"{age}s"] = f"rejected: {str(e)[:160]}"
    record("T9_token_ttl", out)


async def t10_aspects(eng: Engine) -> None:
    out = {}
    for a in ("16:9", "9:16", "4:3", "3:4"):
        try:
            r = await eng.t2i(PROMPTS[4], aspect=a, out_dir=OUT / "t10")
            im = r["images"][0]
            out[a] = {"w": im["width"], "h": im["height"], "generate_s": r["timings"]["generate"]}
        except Exception as e:  # noqa: BLE001
            out[a] = f"error: {str(e)[:200]}"
    record("T10_aspect_ratios", out)


async def t11_models(eng: Engine) -> None:
    out = {}
    for m in ("nano2", "imagen4"):
        before = await eng.credits()
        try:
            r = await eng.t2i(PROMPTS[2], model=m, out_dir=OUT / "t11")
            after = await eng.credits()
            im = r["images"][0]
            out[m] = {"credit_cost": before - after, "generate_s": r["timings"]["generate"],
                      "w": im["width"], "h": im["height"]}
            if before - after > 0:
                out["_stopped"] = f"stopped after {m}: it cost credits"
                break
        except Exception as e:  # noqa: BLE001
            out[m] = f"error: {str(e)[:200]}"
    record("T11_models_and_cost", out)


async def t12_browser_free(eng: Engine) -> None:
    """Close the browser; see what still works on cached cookies, and the relaunch cost."""
    wire = await eng._ensure()  # noqa: SLF001
    proj = await eng.project(None)
    rss_warm = chrome_rss_mb("gflow")
    await eng.minter.stop()
    out: dict = {"chrome_rss_mb_while_warm": rss_warm, "chrome_rss_mb_after_stop": chrome_rss_mb("gflow")}
    t0 = time.perf_counter()
    try:
        out["credits_without_browser"] = await wire.credits()
        out["create_project_without_browser"] = bool(await wire.create_project("flowfast-nobrowser"))
    except Exception as e:  # noqa: BLE001
        out["without_browser_error"] = str(e)[:200]
    out["wire_calls_s"] = round(time.perf_counter() - t0, 2)
    t0 = time.perf_counter()
    r = await eng.t2i(PROMPTS[0], project=proj, out_dir=OUT / "t12")
    out["relaunch_then_generate"] = {"wall_s": round(time.perf_counter() - t0, 2), **r["timings"]}
    record("T12_browser_free_window", out)


def t13_api_daemon() -> None:
    import httpx

    proc = subprocess.Popen([PY, "-m", "flowfast", "serve", "--port", "8765", "--out",
                             str(OUT / "t13")], cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    t0 = time.perf_counter()
    try:
        while True:
            try:
                httpx.get("http://127.0.0.1:8765/status", timeout=2)
                break
            except httpx.HTTPError:
                if time.perf_counter() - t0 > 90:
                    raise
                time.sleep(0.3)
        startup = time.perf_counter() - t0
        walls = []
        for i in range(3):
            s = time.perf_counter()
            r = httpx.post("http://127.0.0.1:8765/t2i", json={"prompt": PROMPTS[i]}, timeout=180)
            r.raise_for_status()
            walls.append(time.perf_counter() - s)
        cli = run_wall([PY, "-m", "flowfast", "t2i", PROMPTS[5], "--daemon", "http://127.0.0.1:8765"])
        record("T13_api_daemon", {"startup_incl_prewarm_s": round(startup, 2),
                                  "post_t2i_wall_s": summary(walls),
                                  "cli_via_daemon_wall_s": round(cli[0], 2),
                                  "status": httpx.get("http://127.0.0.1:8765/status").json()})
    finally:
        proc.terminate()
        proc.wait(30)


def t14_mcp_stdio() -> None:
    proc = subprocess.Popen([PY, "-m", "flowfast", "mcp"], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                            encoding="utf-8")
    assert proc.stdin and proc.stdout

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def recv(want_id: int) -> dict:
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed stdout")
            msg = json.loads(line)
            if msg.get("id") == want_id:
                return msg

    try:
        t0 = time.perf_counter()
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "bench", "version": "0"}}})
        init = recv(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = [t["name"] for t in recv(2)["result"]["tools"]]
        init_s = time.perf_counter() - t0
        walls, errs = [], []
        for i in range(2):
            s = time.perf_counter()
            send({"jsonrpc": "2.0", "id": 10 + i, "method": "tools/call", "params": {
                "name": "generate_image", "arguments": {"prompt": PROMPTS[i + 4]}}})
            r = recv(10 + i)
            walls.append(time.perf_counter() - s)
            if "error" in r or r.get("result", {}).get("isError"):
                errs.append(json.dumps(r)[:300])
        record("T14_mcp_stdio", {"protocol": init.get("result", {}).get("protocolVersion"),
                                 "init_and_list_s": round(init_s, 2), "tools": tools,
                                 "generate_image_wall_s": [round(w, 2) for w in walls],
                                 "errors": errs})
    finally:
        proc.terminate()
        proc.wait(30)


# ---------------------------------------------------------------------------- main

ASYNC_TESTS = {"T3": t3_warm_sequential, "T4": t4_parallel, "T5": t5_batch_count4,
               "T6": t6_parallel_8, "T7": t7_token_single_use, "T8": t8_cross_project,
               "T10": t10_aspects, "T11": t11_models, "T9": t9_token_ttl,
               "T12": t12_browser_free}
SYNC_BEFORE = {"T1": t1_gflow_baseline, "T2": t2_flowfast_cold_cli}


# ---------------------------------------------------------------------------- i2i tests

# Folder with front/concept images (*.jpg) for the i2i / views tests.
WB = Path(os.environ.get("FLOWFAST_TEST_ASSETS", "assets"))
ASSETS = [WB / f"{n}.jpg" for n in ("windmill", "bakery", "barrel", "fountain", "fishing_boat",
                                     "house_pastel_01", "crate_wood", "bench")]
BACK_PROMPT = ("The exact same object as in the reference image, seen from directly behind "
               "(rotated 180 degrees), same camera height and 3/4 elevation, same scale, same "
               "style, colours and materials, centred on a plain white background. Show only what "
               "the back looks like; do not copy front-only details such as the door or sign to "
               "the back.")


def t15_gflow_i2i_baseline() -> None:
    """The UI-automation baseline: one gflow-cli i2i call per view."""
    w, rc, tail = run_wall([GFLOW, "image", "i2i", BACK_PROMPT, "--ref", str(ASSETS[0]),
                            "--aspect", "1:1", "--model", "nano2", "-o",
                            str(OUT / "t15" / "windmill_back.jpg"), "--json"])
    record("T15_gflow_i2i_baseline", {"wall_s": round(w, 2), "exit_code": rc,
                                      "tail": tail[-200:] if rc else ""})


async def t16_i2i_upload_reuse(eng: Engine) -> None:
    """Upload cost once, then 3 sequential i2i calls on the same reference."""
    rows = []
    for v in ("back", "left", "right"):
        r = await eng.views([ASSETS[1]], views=[v], model="nano2", out_dir=OUT / "t16")
        rows.append(r["results"][0])
    record("T16_i2i_upload_reuse", {
        "first_call_timings": rows[0].get("timings"),
        "reuse_timings": [r.get("timings") for r in rows[1:]],
        "errors": [r.get("error") for r in rows if not r["ok"]]})


async def t17_two_refs(eng: Engine) -> None:
    """Two reference images in one prompt (style + object)."""
    r = await eng.i2i("Combine both reference images: the building from the first image painted "
                      "in the colours of the second image, plain white background",
                      [ASSETS[0], ASSETS[5]], model="nano2", out_dir=OUT / "t17",
                      out_name="windmill_x_house")
    record("T17_two_references", {"ok": bool(r["images"]), "refs": len(r["refs"]),
                                  "timings": r["timings"]})


async def t18_views_8x3(eng: Engine) -> None:
    """The 3D workflow: 8 models x (back, left, right) = 24 images, max 8 in flight."""
    before = await eng.credits()
    eng._sem = asyncio.Semaphore(8)  # noqa: SLF001
    eng._uploads.clear()  # noqa: SLF001 - measure uploads inside the batch
    r = await eng.views(ASSETS, views=["back", "left", "right"], model="nano2",
                        out_dir=OUT / "views")
    after = await eng.credits()
    ok = [x for x in r["results"] if x["ok"]]
    record("T18_views_8_models_x_3", {
        "wall_s": r["wall_s"], "ok": r["ok"], "failed": r["failed"],
        "images_per_min": r["images_per_min"], "credit_cost": before - after,
        "per_view_total_s": summary([x["timings"]["total"] for x in ok]),
        "per_view_generate_s": summary([x["timings"]["generate"] for x in ok]),
        "upload_s": summary([x["timings"]["upload"] for x in ok if "upload" in x["timings"]]),
        "errors": [f'{Path(x["asset"]).stem}/{x["view"]}: {x["error"][:150]}'
                   for x in r["results"] if not x["ok"]]})


async def t19_chaining(eng: Engine) -> None:
    """Re-use a just-generated image as ingredient: by media id, by local file + sidecar,
    and (for comparison) by a copy of the file without sidecar, which must upload."""
    import shutil

    d = OUT / "t19"
    base = await eng.t2i("a cute pastel toy windmill, 3D render, plain white background",
                         model="nano2-lite", out_dir=d, out_name="base")
    mid, path = base["images"][0]["media_id"], Path(base["images"][0]["path"])
    prompt = "The exact same object seen from directly behind, plain white background"
    s0 = dict(eng.stats)
    by_id = await eng.i2i(prompt, [mid], model="nano2-lite", out_dir=d, out_name="by_media_id")
    by_side = await eng.i2i(prompt, [path], model="nano2-lite", out_dir=d, out_name="by_sidecar")
    copy = d / "base_copy_no_sidecar.jpg"
    shutil.copy(path, copy)
    by_upload = await eng.i2i(prompt, [copy], model="nano2-lite", out_dir=d, out_name="by_upload")
    second = await eng.i2i("Same object, painted dark blue", [by_id["images"][0]["media_id"]],
                           model="nano2-lite", out_dir=d, out_name="chain_level2")
    views = await eng.views([mid], views=["back", "left", "right"], model="nano2-lite",
                            out_dir=d)
    delta = {k: eng.stats[k] - s0[k] for k in eng.stats}
    record("T19_chaining", {
        "t2i_base": base["timings"],
        "ref_by_media_id": by_id["timings"],
        "ref_by_local_file_with_sidecar": by_side["timings"],
        "ref_by_local_file_needs_upload": by_upload["timings"],
        "chain_level_2": second["timings"],
        "views_from_generated_media_id": {"wall_s": views["wall_s"], "ok": views["ok"],
                                          "failed": views["failed"]},
        "engine_stats_delta": delta,
        "sidecar_written": (d / "base.flow.json").exists()})


ASYNC_TESTS |= {"T16": t16_i2i_upload_reuse, "T17": t17_two_refs, "T18": t18_views_8x3,
                "T19": t19_chaining}
SYNC_BEFORE |= {"T15": t15_gflow_i2i_baseline}
SYNC_AFTER = {"T13": t13_api_daemon, "T14": t14_mcp_stdio}


async def run_async(only: set[str] | None) -> None:
    eng = Engine(out_dir=OUT, idle_shutdown_s=0, project_title="flowfast-bench")
    try:
        results["_credits_start"] = {"credits": await eng.credits()}
        for key, fn in ASYNC_TESTS.items():
            if only and key not in only:
                continue
            try:
                await fn(eng)
            except Exception as e:  # noqa: BLE001
                record(f"{key}_FAILED", {"error": repr(e)[:500], "trace": traceback.format_exc()[-800:]})
        results["_credits_end"] = {"credits": await eng.credits()}
        save()
    finally:
        await eng.aclose()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    a = ap.parse_args()
    only = set(a.only.split(",")) if a.only else None
    global results
    if RESULTS.exists() and only:
        results = json.loads(RESULTS.read_text(encoding="utf-8"))
    OUT.mkdir(parents=True, exist_ok=True)
    for key, fn in SYNC_BEFORE.items():
        if not only or key in only:
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                record(f"{key}_FAILED", {"error": repr(e)[:500]})
    if not only or only & set(ASYNC_TESTS):
        asyncio.run(run_async(only))
    for key, fn in SYNC_AFTER.items():
        if not only or key in only:
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                record(f"{key}_FAILED", {"error": repr(e)[:500]})
    print("done ->", RESULTS)


if __name__ == "__main__":
    main()
