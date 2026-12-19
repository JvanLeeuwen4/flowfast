"""The only browser left: one warm headless Flow page that mints reCAPTCHA tokens.

No clicks, no selectors, no UI state. It loads a Flow project page once (that is
where Flow injects ``recaptcha/enterprise.js``) and then calls Flow's own
``grecaptcha.enterprise.execute`` whenever a generate RPC needs a token. It also
hands its live cookies to the httpx client, so the browser's own cookie rotation
keeps the wire session fresh.

The launch mirrors gflow-cli's generation context (same profile, channel and
flags) so the token comes from the same browser Flow already sees for this account.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

ORIGIN = "https://flow.google.com"
_BLOCK = re.compile(r"\.(png|jpe?g|webp|gif|mp4|webm|woff2?|ttf)(\?|$)|/asb/|flow-content\.google|"
                    r"play\.google\.com/log|googletagmanager|google-analytics")
_SITE_KEY_JS = """() => {
  for (const s of document.querySelectorAll('script[src*="recaptcha/enterprise.js"]')) {
    const m = (s.getAttribute('src') || '').match(/[?&]render=([^&]+)/); if (m) return m[1];
  }
  return null; }"""
_READY_JS = ("() => typeof grecaptcha !== 'undefined' && !!grecaptcha.enterprise "
             "&& typeof grecaptcha.enterprise.execute === 'function'")
_MINT_JS = """async ([k, a]) => new Promise((res, rej) => {
  if (typeof grecaptcha === 'undefined' || !grecaptcha.enterprise) return rej(new Error('grecaptcha not loaded'));
  grecaptcha.enterprise.ready(() => grecaptcha.enterprise.execute(k, {action: a}).then(res, rej));
})"""


class MinterError(RuntimeError):
    pass


class Minter:
    def __init__(self, profile_dir: Path, *, channel: str | None, headless: bool = True) -> None:
        self.profile_dir = profile_dir
        self.channel = channel
        self.headless = headless
        self._pw: Any = None
        self._ctx: Any = None
        self._page: Any = None
        self.site_key: str | None = None
        self.armed_project: str | None = None
        self.user_agent: str | None = None
        self._lock = asyncio.Lock()
        self.stats = {"launches": 0, "arms": 0, "mints": 0}

    @property
    def running(self) -> bool:
        return self._ctx is not None

    async def start(self) -> None:
        if self.running:
            return
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        try:
            self._ctx = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=self.headless,
                channel=self.channel,
                viewport={"width": 1280, "height": 720},
                locale="en-US",
                ignore_default_args=["--enable-automation", "--no-sandbox"],
                args=["--password-store=basic", "--disable-blink-features=AutomationControlled",
                      "--disable-dev-shm-usage"],
            )
        except Exception:
            await self._pw.stop()
            self._pw = None
            raise
        self.stats["launches"] += 1
        self._page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        await self._page.route(_BLOCK, lambda route: route.abort())
        self.user_agent = await self._page.evaluate("navigator.userAgent")

    async def cookies(self) -> list[tuple[str, str]]:
        await self.start()
        return [(c["name"], c["value"]) for c in await self._ctx.cookies(f"{ORIGIN}/")]

    async def fetch(self, url: str) -> tuple[int, str, bytes]:
        """GET ``url`` with the browser context's full cookie store (all domains, redirects
        followed); returns (status, content type, body). Not routed, so ``_BLOCK`` does not
        apply. Needed for lh3 image URLs, which httpx with the flow cookies gets 403 on."""
        await self.start()
        r = await self._ctx.request.get(url, headers={"referer": f"{ORIGIN}/"})
        return r.status, r.headers.get("content-type", ""), await r.body()

    async def arm(self, project: str, *, timeout_s: float = 20.0) -> None:
        """Load one project page so ``grecaptcha.enterprise`` is present. Done once."""
        await self.start()
        await self._page.goto(f"{ORIGIN}/project/{project}", wait_until="domcontentloaded")
        deadline = time.monotonic() + timeout_s
        key = None
        # The site key is in the <script> tag before enterprise.js has run: wait for both,
        # or the first mint can race it ("grecaptcha not loaded", seen 2026-11-13).
        while time.monotonic() < deadline:
            key = key or await self._page.evaluate(_SITE_KEY_JS)
            if key and await self._page.evaluate(_READY_JS):
                break
            await asyncio.sleep(0.1)
        else:
            raise MinterError(f"reCAPTCHA not ready after {timeout_s}s on {self._page.url} "
                              f"(site key {'found' if key else 'missing'})")
        self.site_key, self.armed_project = key, project
        self.stats["arms"] += 1

    async def mint(self, action: str = "IMAGE_GENERATION", *, project: str) -> str:
        async with self._lock:
            if not self.site_key:
                await self.arm(project)
            try:
                token = await self._page.evaluate(_MINT_JS, [self.site_key, action])
            except Exception:
                # page navigated / crashed / grecaptcha gone: re-arm once
                await self.arm(project)
                token = await self._page.evaluate(_MINT_JS, [self.site_key, action])
            self.stats["mints"] += 1
            return str(token)

    async def stop(self) -> None:
        if self._ctx is not None:
            try:
                await self._ctx.close()
            finally:
                self._ctx = self._page = None
                self.site_key = self.armed_project = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None
