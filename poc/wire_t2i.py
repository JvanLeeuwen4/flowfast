"""Proof of concept: Google Flow text-to-image without UI automation.

Everything is a plain batchexecute POST over httpx with the profile's cookies,
except one thing: the reCAPTCHA Enterprise token that the generate RPC (ogiZ0b)
requires. That token is minted by Flow's own grecaptcha in a headless page, the
same way gflow-cli already does it (api/recaptcha.py) — no clicking, no DOM
selectors.

Run with gflow-cli's own interpreter so its helpers (cookie reader, profile
paths, batchexecute parser) are importable:

    & "$env:APPDATA\\uv\\tools\\gflow-cli\\Scripts\\python.exe" poc\\wire_t2i.py "prompt"

Flags:
    --no-generate   only do the free calls (shell tokens, credits, create project)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import secrets
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import httpx

from gflow_cli.api.transports.batchexecute import parse_frames, rpc_errors
from gflow_cli.browser_manager import channel_for_profile
from gflow_cli.paths import default_home, profile_subdir
from gflow_cli.profile_store import resolve_profile

ORIGIN = "https://flow.google.com"
BATCH = f"{ORIGIN}/_/AiSandboxAngularFrontend/data/batchexecute"
CLIENT = 22  # the [null,22] context every Flow RPC carries (tool id)
ASPECT = {"1:1": 1, "9:16": 2, "16:9": 3, "4:3": 4, "3:4": 5}  # unverified except 1:1
MODELS = {"nano2-lite": "HARBOR_SEAL", "nano2": "NARWHAL", "nano-pro": "GEM_PIX_2"}


def t() -> float:
    return time.perf_counter()


class FlowWire:
    def __init__(self, cookies: list[tuple[str, str]], ua: str) -> None:
        self.headers = {
            "user-agent": ua or "Mozilla/5.0",
            "accept-language": "en-US,en;q=0.9",
            "cookie": "; ".join(f"{n}={v}" for n, v in cookies),
        }
        self.client = httpx.AsyncClient(timeout=60, follow_redirects=False, trust_env=False)
        self.reqid = 1000 + secrets.randbelow(9000)
        self.at = self.fsid = self.bl = None

    async def shell(self) -> None:
        r = await self.client.get(f"{ORIGIN}/", headers={**self.headers, "accept": "text/html"})
        r.raise_for_status()

        def wiz(k: str) -> str | None:
            m = re.search(rf'"{k}":"([^"]*)"', r.text)
            return m.group(1) if m else None

        self.at, self.fsid, self.bl = wiz("SNlM0e"), wiz("FdrFJe"), wiz("cfb2h")
        if not self.at:
            raise SystemExit("signed out: no SNlM0e in app shell (run `gflow auth renew`)")

    async def rpc(self, rpcid: str, payload: object, source_path: str = "/") -> object:
        self.reqid += 100_000
        q = {"rpcids": rpcid, "source-path": source_path, "bl": self.bl, "f.sid": self.fsid,
             "hl": "en", "_reqid": str(self.reqid), "rt": "c"}
        body = urlencode({
            "f.req": json.dumps([[[rpcid, json.dumps(payload, separators=(",", ":")), None, "generic"]]]),
            "at": self.at,
        })
        r = await self.client.post(
            f"{BATCH}?{urlencode(q)}", content=body,
            headers={**self.headers,
                     "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                     "x-same-domain": "1", "origin": ORIGIN, "referer": f"{ORIGIN}/"},
        )
        if r.status_code != 200:
            raise RuntimeError(f"{rpcid}: HTTP {r.status_code}: {r.text[:300]}")
        frames = [p for rid, p in parse_frames(r.text) if rid == rpcid]
        if not frames or frames[0] is None:
            raise RuntimeError(f"{rpcid}: no payload; errors={rpc_errors(r.text)} raw={r.text[:400]}")
        return frames[0]

    async def credits(self) -> object:
        return await self.rpc("nzlxg", [])

    async def create_project(self, title: str) -> str:
        res = await self.rpc("jHPbke", ["projects/*", [None, [title]], [None, CLIENT]])
        return res[0]

    async def generate_image(self, project: str, prompt: str, model: str, aspect: str,
                             token: str, count: int = 1) -> object:
        ctx = [None, CLIENT, None, None, None, project, None, None, None, None, [token, 1]]
        batch_id = str(uuid.uuid4()).upper()
        items = [
            [None, None, None, random.randrange(1, 2**31), ASPECT[aspect], model, None, ctx,
             [[[prompt]]], None, None, None, str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]
            for _ in range(count)
        ]
        return await self.rpc("ogiZ0b", [None, items, 1, ctx, [batch_id]],
                              source_path=f"/project/{project}")


class Minter:
    """Long-lived headless Flow page: hands out cookies and reCAPTCHA tokens.

    The only browser left in the pipeline. No clicks, no selectors: it loads a
    Flow page once and calls Flow's own grecaptcha.enterprise.execute on demand.
    """

    async def start(self, profile_dir: Path) -> None:
        from playwright.async_api import async_playwright

        self.pw = await async_playwright().start()
        self.ctx = await self.pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir), headless=True,
            channel=channel_for_profile(profile_dir),
            ignore_default_args=["--enable-automation", "--no-sandbox"],
            args=["--password-store=basic", "--disable-blink-features=AutomationControlled"],
        )
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        await self.page.route(
            re.compile(r"\.(png|jpe?g|webp|mp4|woff2?)(\?|$)|/asb/|flow-content\.google"),
            lambda r: r.abort())
        self.ua = await self.page.evaluate("navigator.userAgent")
        self.key = None

    async def arm(self, project: str) -> None:
        """Load a project page once: that is where Flow injects recaptcha/enterprise.js."""
        await self.page.goto(f"{ORIGIN}/project/{project}", wait_until="domcontentloaded")
        for _ in range(80):
            self.key = await self.page.evaluate(
                """() => { for (const s of document.querySelectorAll('script[src*="recaptcha/enterprise.js"]')) {
                     const m = (s.getAttribute('src')||'').match(/[?&]render=([^&]+)/); if (m) return m[1]; }
                     return null; }""")
            if self.key:
                break
            await asyncio.sleep(0.25)

    async def cookies(self) -> list[tuple[str, str]]:
        return [(c["name"], c["value"]) for c in await self.ctx.cookies(f"{ORIGIN}/")]

    async def mint(self, action: str) -> str:
        if not self.key:
            raise RuntimeError("no reCAPTCHA site key on the Flow page")
        return await self.page.evaluate(
            """async ([k, a]) => new Promise((res, rej) => grecaptcha.enterprise.ready(
                 () => grecaptcha.enterprise.execute(k, {action: a}).then(res, rej)))""",
            [self.key, action])

    async def stop(self) -> None:
        await self.ctx.close()
        await self.pw.stop()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt", nargs="?", default="a small blue teapot on a wooden table, studio light")
    ap.add_argument("--model", default="nano2-lite", choices=MODELS)
    ap.add_argument("--aspect", default="1:1", choices=ASPECT)
    ap.add_argument("--project")
    ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
    ap.add_argument("--no-generate", action="store_true")
    a = ap.parse_args()

    profile_dir = profile_subdir(default_home(), resolve_profile(None))
    timings: dict[str, float] = {}
    m = Minter()
    s = t(); await m.start(profile_dir); timings["browser_start(once)"] = t() - s
    w = FlowWire(await m.cookies(), m.ua)

    s = t(); await w.shell(); timings["shell"] = t() - s
    s = t(); before = await w.credits(); timings["credits"] = t() - s
    print("credits before:", before)

    project = a.project
    if not project:
        s = t(); project = await w.create_project("wire-poc"); timings["create_project"] = t() - s
    print("project:", project)
    if a.no_generate:
        print("timings:", {k: round(v, 2) for k, v in timings.items()})
        await m.stop()
        return

    s = t(); await m.arm(project); timings["arm_page(once)"] = t() - s
    s = t(); token = await m.mint("IMAGE_GENERATION"); timings["mint_token"] = t() - s
    print("token length:", len(token))
    s = t()
    res = await w.generate_image(project, a.prompt, MODELS[a.model], a.aspect, token)
    timings["generate"] = t() - s
    urls = sorted(set(re.findall(r"https://flow-content\.google/image/[^\"\\]+", json.dumps(res))))
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    s = t()
    for i, u in enumerate(urls):
        u = u.replace("\\u003d", "=").replace("\\u0026", "&")
        img = await w.client.get(u)
        p = out / f"wire_{project[:8]}_{i}.jpg"; p.write_bytes(img.content)
        print("saved:", p, len(img.content), "bytes")
    timings["download"] = t() - s
    print("credits after:", await w.credits())
    await m.stop()
    print("timings:", {k: round(v, 2) for k, v in timings.items()})


if __name__ == "__main__":
    asyncio.run(main())
