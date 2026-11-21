# Flow wire map (captured 2026-11-13, build boq_labs-ai-sandbox-frontend_20261111.08)

All calls: `POST https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids=<id>&source-path=...&bl=<cfb2h>&f.sid=<FdrFJe>&hl=en&_reqid=<n>&rt=c`
Body: `f.req=[[["<rpcid>","<json payload>",null,"generic"]]]&at=<SNlM0e>`.
`at` / `f.sid` / `bl` come from one GET of `https://flow.google.com/` with the profile cookies.

| rpcid    | what                     | payload                                                                 | needs reCAPTCHA |
|----------|--------------------------|-------------------------------------------------------------------------|-----------------|
| `nzlxg`  | credit balance           | `[]` → `[825,1,2,2,null,825,[ts]]`                                       | no |
| `jHPbke` | create project           | `["projects/*",[null,["<title>"]],[null,22]]` → `["<project_id>",[title]]` | no |
| `o8DA4`  | rename project           | `["projects/<id>",["<title>"],[["project_title"]],[null,22]]`           | no |
| `ve2Lsc` | region check             | `[]`                                                                    | no |
| `ogiZ0b` | **generate image** (sync, ~7 s) | see `generate_image()` in wire_t2i.py; token sits in `[..., [token,1]]` | **yes**, action `IMAGE_GENERATION` |
| `YhhmEf` / `eb1hJf` / `jwpduf` / `as29s` | video submit t2v / i2v / poll / result | see "Video" below | submit: yes, `VIDEO_GENERATION` |

Result images: signed `https://flow-content.google/image/<media_id>?Expires=…&Signature=…` — plain GET, no cookies.

## Timings for one nano2-lite image

| route                          | total  | browser work                     |
|--------------------------------|--------|----------------------------------|
| `gflow image t2i` (ui_automation) | ~20.5 s | full app load ×3, typing + clicking |
| `poc/wire_t2i.py`              | ~10.9 s | 1 headless page load + 1 `evaluate` |
| …with a warm minter (2nd+ image) | ~8 s   | 1 `evaluate` (~1 s)              |

The ~7 s left is Flow's own server-side generation time.

## Image-to-image (captured 2026-11-13 from `gflow image i2i`)

| rpcid   | what | payload | reCAPTCHA action |
|---------|------|---------|------------------|
| `maseQ` | upload reference | `[ctx, "<base64>", "image/jpeg", 1, null,null,null,null, "<filename>", null, "<UUID>", "<UUID>"]` → `[[media_id, project_id, workflow_id, ...], [...]]` | `UPLOAD_IMAGE` |
| `ogiZ0b` | generate with refs | item: `[null,null,[[media_id,null,null,null,1]], seed, aspect, model, null, ctx, [[[null,[[media_id,filename]]],["  <prompt>"]]], ...]` | `IMAGE_GENERATION` |
| `as29s` | read one media record (signed URL) | `["<media_id>"]` | none |

`ctx` = `[null,22,null,null,null,"<project_id>",null,null,null,null,["<recaptcha token>",1]]`.
Model names on flow.google.com: nano2-lite `HARBOR_SEAL`, nano2 `BELUGA`, nano-pro `GEM_PIX_2`. `NARWHAL` and `IMAGEN_3_5` → rpc code 5.

## Video (captured 2026-11-13 from `gflow video t2v` / `gflow video i2v`)

The HAR files were deleted after extraction: a HAR holds the profile's session cookies. Only the
catalog reply is kept (`poc/har/HTrJv.json`, no secrets).

gflow-cli does not build these requests itself: it types in the web composer and watches the page's
traffic. The shapes below were read from those captures and replayed by flowfast (both work).

| rpcid | what | payload | reCAPTCHA |
|-------|------|---------|-----------|
| `HTrJv` | model catalog (what the picker shows) | `[]` → groups `[name, [[key, _, _, _, cost_per_tier, _, _, inputs, …, aspects@12, …, duration@16], …], …, tag, …, [y,m,d] end]` | no |
| `YhhmEf` | submit **t2v** | `[[[ [null,null,[[["<prompt>"]]]], "<key>", <aspect>, null, [null,null,null,null,"<UUID>","<UUID>"] ]], ctx, ["<batch UUID>", 2]]` | `VIDEO_GENERATION` |
| `eb1hJf` | submit **i2v** | item: `[ [null,null,[[["<prompt>"]]]], "<key>", <aspect>, null, [null,"<start media_id>",null,null,null,[top,left,bottom,right]], [null,null,null,null,"<UUID>","<UUID>"] ]` | `VIDEO_GENERATION` |
| `jwpduf` | status poll (app: every 5 s) | `[null,null,[["<workflow_id>"]]]` | no |
| `as29s` | media record | `["<workflow_id>"]` → signed `flow-content.google/video/<workflow_id>?Expires…` (the original mp4, plain GET) | no |
| `nprQif` / `MZZa6b` | start+end frame / ingredients (r2v) | not captured | yes |

* Submit reply: `[null, <credits left>, [[media_id, …]], [[record]]]`. The record is
  `[workflow_id, project_id, media_id, null, null, DETAILS, null, MEDIA_INFO]`, with
  `DETAILS[8] = [status]` (6 submitted, 2 running, 3 done) and `DETAILS[13]` = mp4 byte size.
* Video aspect enum: `1` = 9:16 (portrait keys only allow 1), `2` = 16:9 (verified: 1280×720).
* i2v crop box: fractions of the start frame, `0` sent as `null`. For a square frame into 16:9 the
  composer sent `[0.21875, null, 0.78125, 1]`, i.e. `[top, left, bottom, right]`, centred.
* **Download trap:** the app itself calls `as29s` as `[id, null, [1]]`. That reply carries an
  `lh3.googleusercontent.com/asb/…` link, which 302s via `lh3.google.com/rd-asb` (needs Google
  cookies) to the **poster JPEG**; `=m18` / `=m22` on it give 360p/720p transcodes. Calling
  `as29s` with only the workflow id returns the direct `flow-content.google/video/…` link to the
  original mp4 (size matched `DETAILS[13]` exactly). gflow-cli 0.92/0.97 follows the first link
  with redirects disabled and fails with "signed media URL returned HTTP 302".
* **Upscale** (captured 2026-11-21 from the editor's Download → 1080p): `p0UkFb`
  `[[item], ctx, [uuid]]`, `item` = 32 slots: `[0]=[null, workflow_id]`, `[2]=aspect enum`,
  `[4]=[null, media_id, null, null, uuid]`, `[6]=2`, `[31]="veo_3_1_upsampler_1080p"`; ctx carries a
  `VIDEO_GENERATION` token. The reply is a new record `<workflow_id>_upsampled`, polled with `jwpduf`
  and fetched with `as29s` like any render. 0 credits; 1920×1080 output, also from a 360p source.
* reCAPTCHA actions in the app bundle: `IMAGE_GENERATION`, `VIDEO_GENERATION`, `UPLOAD_IMAGE`,
  `AUDIO_GENERATION`, `TEXT_GENERATION`, `CHAT_GENERATION`, `APP_GENERATION`.

### Extracting a request from a HAR

```python
import json, re, urllib.parse
har = json.load(open("poc/har/t2v.har", encoding="utf-8"))
for e in har["log"]["entries"]:
    if "batchexecute" not in e["request"]["url"]:
        continue
    freq = urllib.parse.parse_qs(e["request"].get("postData", {}).get("text", "")).get("f.req", [""])[0]
    rpc = re.search(r'\[\[\["(\w+)"', freq)
    if rpc and rpc.group(1) in ("YhhmEf", "eb1hJf", "ogiZ0b", "maseQ"):
        print(rpc.group(1), re.sub(r"[A-Za-z0-9_\-+/=]{200,}", "<TOKEN/BLOB>", freq)[:1500])
```
