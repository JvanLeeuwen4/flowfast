# flowfast — test report

**Date:** 2026-11-13 (upscale: 2026-11-21) · **Flow build:** `boq_labs-ai-sandbox-frontend_20261111.08` · **Machine:** Windows 11, Chrome 157 · **Account:** one tier-1 account via the default gflow-cli profile
**Harness:** [bench/run_tests.py](bench/run_tests.py), [bench/video_test.py](bench/video_test.py). Raw output (media ids, seeds, balances) is written to `bench/out/` and deliberately not published.

## Summary

| | gflow-cli (`ui_automation`) | flowfast cold (new process) | flowfast warm (daemon / MCP) |
|---|---|---|---|
| One image, wall time | **19.8 s** | **~11–12 s** | **7.8 s** |
| Browser work per image | 3 full app loads, typing, clicking | 1 launch + 1 page load + 1 `evaluate` | 1 `evaluate` (**0.14 s**) |
| Throughput | ~3 img/min | ~5 img/min | **44.5 img/min** (8 parallel) |

* Of a warm 7.8 s image, **~6.9 s is Google's own render time** (`ogiZ0b`). What's left is mint 0.14 s + download ~0.5 s. Sequential single images cannot get much faster than this.
* Real speed comes from **parallelism**: 8 concurrent requests finished in 10.8 s with no throttling or errors.
* **Cost:** the credit balance was the same before and after all 41 test images (nano2-lite, nano2 and nano-pro all cost 0).
* **Reliability:** cold runs (a fresh browser per command) were occasionally flagged with `PUBLIC_ERROR_UNUSUAL_ACTIVITY` (3 of ~20 over all rounds). Warm calls never were (0 of ~65). See "Cold-start flagging" below.
* **Image-to-image and chaining** (later rounds): 8 models × 3 views in 2 min 38 s, and a generated image can be reused as reference without an upload (sections below).
* **Video** (fourth round): t2v and i2v work over HTTP too; render 23–45 s at Google, 4–10 credits per clip. gflow-cli's own video download was broken on this account; flowfast's works.
* **Upscale** (fifth round): Flow's free 1080p upscale works over HTTP too: ~40 s per clip, 0 credits, verified 1920×1080 output.

## Architecture

```
caller ──► flowfast Engine ──httpx──► flow.google.com batchexecute  (shell, credits, project, generate)
             │                        flow-content.google            (image download)
             └─► Minter (headless Chrome, gflow profile)
                   one Flow project page, Flow's own grecaptcha.enterprise.execute()
                   + hands its live cookies to httpx
```

The browser has one job left: minting the reCAPTCHA Enterprise token that `ogiZ0b` requires. There are no clicks or DOM selectors, so Flow UI changes don't break it. Only wire-format changes do.

## Results per test

| # | Test | Result |
|---|---|---|
| T1 | gflow-cli baseline, 2× | 19.72 / 19.84 s, both OK |
| T2 | flowfast cold CLI (new process per image), 6× over 2 runs | 5 OK: wall 11.7–13.7 s (incl. ~1.3 s Python/import). 1× `UNUSUAL_ACTIVITY` (run 1, first call right after T1 closed gflow's browser) |
| T3 | warm, 5 sequential | 1st 9.7 s (incl. project + arm); next 4: **median 7.8 s**, mint median **0.14 s**, generate 6.9 s |
| T4 | 4 parallel | 4/4 OK in **8.2 s** → 29 img/min |
| T6 | 8 parallel | 8/8 OK in **10.8 s** → **44.5 img/min**; generate rose to median 7.5 s (max 8.5 s) |
| T5 | `count=4` in one call (one token) | 4 images in **10.2 s** (generate 9.0 s) → 23.6 img/min. Fewer tokens, but slower than 4 parallel calls |
| T7 | reuse a token | 2nd use rejected (`UNUSUAL_ACTIVITY`): **tokens are single-use** |
| T8 | token minted on project A, used in project B | **OK**: one armed page serves every project |
| T9 | token age | 60 s ✓, 110 s ✓, 150 s ✗ → **TTL between 110 and 150 s** (consistent with ~2 min) |
| T10 | aspect ratios | 1:1 → 1024², 16:9 → 1376×768, 9:16 → 768×1376, 4:3 → 1200×896, 3:4 → 896×1200 (enum 4/5 were swapped in the first version; fixed and re-checked) |
| T11 | models + cost | nano2-lite 0 cr, ~6.9 s · **nano2 (`BELUGA`)** 0 cr, 16.7 s · nano-pro (`GEM_PIX_2`) 0 cr, 17.9 s · imagen4 (`IMAGEN_3_5`): rpc code 5 NOT_FOUND, not served on the new host. `NARWHAL` (gflow's labs name for nano2) also fails with code 5 |
| T12 | browser closed | credits + create project still work on cached cookies (0.41 s for both). Chrome RSS while warm **653 MB**, after stop 0. Relaunch + generate: 10.4 s |
| T13 | HTTP API daemon | startup incl. pre-warm 8.8 s; `POST /t2i` median **7.9 s**; CLI via daemon 7.75 s; 1 launch, 1 arm for all requests |
| T14 | MCP server (stdio) | init + tools/list 3.6 s; `generate_image` 10.2 s (1st, cold minter) then **7.8 s**; 0 errors |

## Findings

1. **Only token minting needs a browser.** Shell tokens, credits, project creation, generation and download all work over plain httpx with the profile's cookies. T12 shows non-generation calls keep working with the browser closed.
2. **A warm token costs ~0.14 s.** The first mint after arming costs ~2 s (grecaptcha warm-up). Keeping one page alive therefore saves ~2–4 s per image compared to a cold start.
3. **One armed page is enough** (T8). The token isn't tied to the project, so the minter never needs to navigate again.
4. **Tokens are single-use with a ~2 min TTL** (T7, T9). Pre-minting a large stock is pointless. Just-in-time minting (what flowfast does) is correct.
5. **Parallelism is the main lever.** Google renders concurrent requests in parallel. 8 at once barely slowed each request (6.9 → 7.5 s median).
6. **Model names differ from gflow-cli's on the new host.** `nano2` is `BELUGA`, and Imagen 4 is gone.
7. **Risk: `PUBLIC_ERROR_UNUSUAL_ACTIVITY`.** This is Flow's reCAPTCHA/abuse signal. It appeared once on a cold start minted right after page load, and on a reused/expired token (as expected). A warm daemon avoided it in all 26 calls. On this error, flowfast retries once with a fresh token.

## Image-to-image: 3D turnaround views (added 2026-11-13, second round)

**Wire:** two RPCs, both reCAPTCHA-gated.
* `maseQ` (upload, action `UPLOAD_IMAGE`): `[ctx, <base64>, "image/jpeg", 1, …, filename, …]` → `[[media_id, project, …], …]`. The media is usable right away; no polling needed.
* `ogiZ0b` (generate, action `IMAGE_GENERATION`): same call as t2i, plus `[[media_id,null,null,null,1]]` at item[2] and an image-chip segment `[null,[[media_id, filename]]]` before the text in the prompt.

flowfast uploads each reference **once** (cached by content hash + project; parallel callers share one upload). Every view of that asset then reuses the `media_id`.

**Test set:** 8 real game-asset concepts (windmill, bakery, barrel, fountain, fishing boat, house, crate, bench) × back/left/right = **24 images**, model `nano2`, max 8 in flight.

| # | Test | Result |
|---|---|---|
| T15 | gflow-cli `image i2i`, 1 back view (one step of a sequential batch script) | **74.2 s** for one view |
| T16 | flowfast, 1 asset, 3 views in a row | 1st view 37.0 s (upload 11.0 s + generate 25.2 s); views 2–3 **upload 0 s** (reused); generate 58.5 s and 41.5 s |
| T17 | two references in one prompt | OK, 30.8 s (2 uploads in parallel, 8.4 s) |
| T18 | **8 models × 3 views, parallel** | **24/24 OK in 157.7 s** (2 min 38 s) → **9.1 img/min**, 0 credits, 0 errors. Upload per asset 6.8–8.7 s (once). Generate per view median 30.0 s (20.2–71.5 s) |

**Speed comparison for this batch (24 views):**

| route | time |
|---|---|
| gflow-cli i2i sequential (74 s × 24, plus a 10 s pause between calls) | **~33 min** |
| flowfast `views`, 8 parallel | **2 min 38 s** (≈ **12× faster**) |

**Observations**
* **Generation time is Google's, not ours.** i2i with `nano2` takes 20–70 s server-side (t2i with nano2-lite: ~7 s). Mint (0.13 s) and download (~0.4 s) are negligible. The 24 views ran as three "waves" of 8 (~52 s per wave). More parallelism would shorten the wall time further. Not tested above 8, because of throttling/abuse-flag risk.
* **Upload costs ~7–11 s per asset**, mostly server-side for a ~300–700 KB JPEG. With the cache it happens once per asset per session. In `views` it runs in parallel with the other assets.
* **Quality (spot-checked on the windmill):** *back* is good (door and windows gone, sails behind). *right* is a real profile with the sails edge-on. *left* came out as a 3/4 front view (door and sails still facing the camera). The model doesn't interpret "left/right" consistently. To improve: phrase the view prompts more explicitly (e.g. "pure side profile, sails seen edge-on"), or use `front_left`/`back_right` as separate views. That's prompt work, not a pipeline problem.

## Chaining: a generated image as the next ingredient (third round)

**Question:** after generating an image, can it be used as a reference faster than by uploading it again?
**Answer: yes.** Every generated image already exists in Flow under its `media_id`. Passing that id as reference skips `maseQ` entirely. This works in the same project and in another project, and for t2i results, i2i results and uploads alike, any number of levels deep.

flowfast writes a `<stem>.flow.json` sidecar next to every downloaded image (media id, project, sha256, prompt, model, seed). Passing the **local file** back as `--ref` therefore also skips the upload, as long as the bytes are unchanged.

| # | Test (nano2-lite) | upload | total |
|---|---|---|---|
| T19 | t2i base image | – | 9.3 s |
| T19 | i2i, ref = generated **media id** | 0 s | 9.5 s |
| T19 | i2i, ref = **local file with sidecar** | 0.008 s | 6.9 s |
| T19 | i2i, ref = same file copied without sidecar | **8.2 s** | **17.5 s** |
| T19 | chain level 2 (ref = media id of an i2i result) | 0 s | 9.2 s |
| T19 | `views` (back/left/right) from a generated media id | 0 s | 3/3 OK in 8.8 s |
| ad hoc | another project, ref = media id from the session project | 0 s | OK, 8.2 s |
| ad hoc | 3 i2i + 1 chain level 2 via the **warm daemon**, ref = sidecar file | 0 uploads | 7.5–9.0 s each, 0 retries |

Visually checked: the level-2 result ("painted dark blue") kept the lighthouse's shape, flag and boat. The reference is really used.

### Cold-start flagging (reliability update)

`PUBLIC_ERROR_UNUSUAL_ACTIVITY` across all rounds:

| situation | calls | flagged |
|---|---|---|
| warm (daemon, MCP, one engine) | ~65 | **0** |
| cold process (own fresh browser), first token | ~20 | 3 (one of them still failing after 3 attempts with 2 s / 5 s pauses) |

The flags clustered on cold processes started back to back. The retry with pauses helps sometimes, not always. Conclusion: **use the warm daemon.** The CLI now uses a daemon on `127.0.0.1:8765` automatically when one is running (`--local` opts out).

## Video (fourth round, 2026-11-13)

gflow-cli does not build video requests itself (it types in the composer and watches the traffic), so one t2v and one i2v run of gflow-cli were captured as HAR (`GFLOW_CLI_HAR_PATH`). The submit shapes (`YhhmEf` t2v, `eb1hJf` i2v), the poll (`jwpduf`), the result (`as29s`) and the model catalog (`HTrJv`) were read from those and replayed over httpx. Wire details: [poc/NOTES.md](poc/NOTES.md).

| test | model key | result | submit | render | download | total | credits |
|---|---|---|---|---|---|---|---|
| V1 gflow-cli t2v (capture) | `veo_3_1_t2v_lite` | rendered, **download failed** (HTTP 302) | | ~45 s | – | ~60 s | 10 |
| V2 gflow-cli i2v (capture) | `veo_3_1_i2v_lite` | rendered, **download failed** (HTTP 302) | | | – | | 10 |
| V3 flowfast t2v, first version | `veo_3_1_t2v_lite` | rendered, download got HTML (poster link, see below) | | | – | | 10 |
| V4 flowfast i2v (bakery concept image, 16:9) | `veo_3_1_i2v_lite` | **OK**, 1280×720, 7.9 s | 4.5 s | 33.8 s | 1.8 s | 92.1 s (upload 48.7 s cold) | 10 |
| V5 flowfast t2v, first call in a cold process | `macaron_cookie_t2v_4s_360p` | failed: `grecaptcha not loaded` (token page race) | | | | | 0 |
| V6 same, after the minter fix | `macaron_cookie_t2v_4s_360p` | **OK**, 640×360, 4.0 s | 4.6 s | 22.8 s | 7.5 s | 56.2 s (mint 16.6 s cold) | 4 |
| V7 `fetch` of V2's clip | – | **OK**, size matches Flow's record | | | | | 0 |
| V8 installed `flowfast` CLI via daemon: `t2i` → `video --start windmill.jpg` | `macaron_cookie_i2v_4s_360p` | **OK**; start frame reused via sidecar (upload 0.006 s, 0 uploads) | | 22.7 s | | 31.8 s (t2i before it: 12.8 s) | 4 |

Credits: 48 spent in this round, all on video; images stay free.

Findings:

* **Video works over plain HTTP** like images: one `VIDEO_GENERATION` token per submit, then polling without the browser.
* **Rendering is Google's time:** 23–45 s per clip. flowfast adds ~5 s submit and 2–8 s download.
* **The download link the app uses is a trap.** `as29s` as the app calls it (`[id, null, [1]]`) returns an `lh3…/asb/` link that redirects (Google cookies needed) to the poster JPEG; `=m18`/`=m22` give 360p/720p transcodes. `as29s` with just the workflow id returns the direct `flow-content.google/video/…` link to the original mp4 (byte size equals Flow's `DETAILS[13]`). That is why gflow-cli's own downloads failed in V1/V2, and why flowfast could still fetch V2's clip (V7).
* **Token-page race fixed:** the reCAPTCHA site key is in the page before `enterprise.js` has run. When the very first call of a process was a mint (V5), it failed. The minter now waits for `grecaptcha.enterprise.execute` before the first mint.
* **Video submits are never blindly retried:** only an explicit `UNUSUAL_ACTIVITY` refusal is retried (not billed). Anything else is raised, and the clip can be recovered with `flowfast fetch <workflow_id>`.
* The live catalog (`flowfast models`) lists 219 keys. On this account (tier 1) e.g. Veo Lite 4 s/6 s and the free "Lower Priority" keys are not offered, Veo Fast/Quality and Omni 1.1 end on 2026-12-05, and Omni 1.2 Flash costs 3 credits/s (720p) or 1 credit/s (360p).

Not tested: 9:16 video (aspect enum taken from the catalog), parallel video runs, start+end frame (`nprQif`), ingredients (`MZZa6b`), extend.

## Upscale (fifth round, 2026-11-21)

gflow-cli upscales a video by opening the clip in the web editor, clicking **Download → 1080p** and catching the blob the page builds. One such click was captured (network log of a headless Chrome on the same profile) and the RPCs behind it were replayed over httpx:

1. `p0UkFb` (action `VIDEO_GENERATION` token): `[[item], ctx, [batch_uuid]]` where `item` is a 32-slot list with `[null, <workflow_id>]` at 0, the video aspect enum at 2, `[null, <media_id>, null, null, <uuid>]` at 4, a constant `2` at 6 and the upsampler key `veo_3_1_upsampler_1080p` at 31. The reply holds a new record with workflow id `<workflow_id>_upsampled`.
2. `jwpduf` polls that id like any render (status 2 → 3).
3. `as29s` with the `_upsampled` id returns the signed `flow-content.google/video/<workflow_id>_upsampled` mp4.

| test | source | result | mint | submit | render | download | total | credits |
|---|---|---|---|---|---|---|---|---|
| U1 web UI click (capture) | Veo Lite i2v, 1280×720 | 1920×1080 mp4 | | | ~30 s | | ~35 s | 0 |
| U2 `flowfast upscale clip.mp4` (cold process) | Omni 360p i2v, 640×360 | **OK, 1920×1080** | 4.2 s | 3.9 s | 27.1 s | 0.5 s | 40.6 s | **0** |

* The 1080p upsampler is free on tier 1, as the catalog says (`veo_3_1_upsampler_1080p`: 0 on every tier). `veo_3_1_upsampler_4k` costs 50 credits and is offered on tier 3 only.
* It also takes a 360p Omni clip straight to 1080p; no 720p step needed.
* flowfast reads the output's `tkhd` box and refuses a file whose short side is below the requested scale, so a preview or the original is never saved as an "upscale".

## Limitations / not tested

* Video start+end frame, ingredients (r2v), extend and image upscale (2K/4K) are not implemented. Video t2v/i2v and 1080p video upscale are (see above).
* Image-to-image: parallelism above 8 not tested; view consistency (left/right) needs prompt tuning; Pillow is not installed, so references are uploaded unscaled.
* Parallelism was tested up to 8. Where Flow starts throttling (429/503) or flagging accounts is unknown. Keep `max_parallel` modest on a real account.
* All runs used one account on one machine in one session (~41 images). Long-running behaviour (cookie rotation over hours, daemon running for days) is not measured. The engine re-reads cookies from the browser every 5 min.
* The profile is locked while the minter runs: gflow-cli and flowfast can't use the same profile at the same time.
* The `ogiZ0b` payload shape is reverse-engineered from one HAR and can break on any Flow deploy.
* Test projects were left in the Flow account (`flowfast`, `flowfast-bench`, `flowfast-cross`, `flowfast-nobrowser`, `wire-poc`, gflow-cli's capture projects, …).

## Usage

flowfast is now an installed command (`uv tool install --editable .`, see README):

```powershell
flowfast                                                     # overview of everything it can do
flowfast serve                                               # warm daemon; the CLI uses it automatically
flowfast t2i "a red teapot" --model nano2 --aspect 16:9 -n 2
flowfast i2i "seen from behind" --ref front.jpg --name asset_back
flowfast views a.jpg b.jpg c.jpg --views back,left,right --out views
flowfast video "slow 360 turntable, camera static" --start front.jpg      # 10 credits
flowfast video "a paper boat on a pond" --model omni-360p --duration 4   # 4 credits
flowfast models                                              # live video catalog + prices
flowfast upscale out/clip.mp4                                # free 1080p version of a clip
python bench/run_tests.py [--only T3,T4]                     # re-run the image tests
python bench/video_test.py                                   # video tests (~14 credits)
```
