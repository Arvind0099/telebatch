# Adding a source

A source turns a link into a file on disk. Copy `plugins/_example.py` to
`plugins/mysite.py`, change it, restart. No registration needed.

```python
class MySite(Source):
    name = "mysite"

    def score(self, url): ...        # how well does this link fit?
    async def fetch(self, ctx): ...  # download it
```

| Method | Must | Purpose |
|---|---|---|
| `score(url)` | yes | 0 = not mine; 90+ = made for this site; 50 = generic; 1–10 = last resort. The highest wins. Keep it fast, no network |
| `fetch(ctx)` | yes | write into `ctx.work_dir`, return `Fetched(path)`; `Fetched(path, note="…")` for something people should know (it goes into the caption, the history and the batch summary) |
| `lane(url)` | no | `Lane.LIGHT` for small files; default `HEAVY` |
| `identity(url)` | no | two links with the same identity are the same file. Use the site's own id if it has one |
| `variables` | no | a tuple of `VarSpec`: tokens or keys this source needs (see below) |
| `hold_key(url)` | no | links with the same key wait together while their site refuses this server (see `Deferred`); default `""`, never held |

`score`, `lane` and `identity` see the link as written, with its `{{NAME}}` placeholders;
only `fetch` gets it filled in (`ctx.url`).

`ctx` offers

| | |
|---|---|
| `ctx.url`, `ctx.job.quality`, `ctx.job.title` | what is wanted. `ctx.url` has its `{{NAME}}` filled in and may hold a secret: don't log it yourself (`ctx.run` masks the command). `ctx.job.url` keeps the placeholders |
| `ctx.headers_for(url=None)` | the headers variables send to that address (default `ctx.url`), `{}` for hosts no variable lists. Ask again for every address you contact and follow redirects yourself, as `sources/direct.py` does (aiohttp would pass the headers on to the next host); your own headers should win (`merge_headers(auto, own)` from `telebatch.core.variables`) |
| `ctx.var("NAME")` | the value of a variable for this user (their own, else the shared one), `""` when not set |
| `ctx.http` | a shared aiohttp session that refuses private networks |
| `ctx.target("mp4")` | a clean path for the result |
| `await ctx.run([...])` | run a program: timeouts, kill on cancel and the failure log are taken care of. `timeout=` shortens the limit of one run; `ctx.time_left()` is what is left of `JOB_TIMEOUT` when a source runs more than one program |
| `ctx.progress.start("Downloading", stage="downloading")`, `.update(done, total)`, `.set(percent, speed, eta)` | the live card |
| `ctx.progress.hold("Merging", "processing")` | a step that moves no bytes: speed and time left go to 0, the size stays |
| `ctx.cookies_file` | a private copy of the owner's cookies, or `None` |
| `ctx.cookies_rejected()` | call when the site says the cookies are no longer valid: the dashboard and `/cookies` show it |
| `ctx.settings` | limits and timeouts, live: `/control` may change them while the bot runs. Read a value where you use it (`ctx.settings.max_file_mb`), once per decision, never into a module constant |

Stages (one colour each on the dashboard): `preparing` (started, no bytes yet),
`downloading`, `processing` (merging, converting), `retrying` (waiting before another
try). Without one, the stage is read from the phase (`core/models.py` `stage_of`): a
download with bytes or a percent shows as `downloading`, before that `preparing`. `percent` feeds the time left: it may restart at 0 (the bot keeps the
highest value per file), but should mean the whole file. A tool that fetches several
streams one after the other (picture, then sound) counts each on from the sizes before
it; with streams side by side, add their sizes and speeds and take the longest ETA. Take
the speed only from the tool's speed field (a bitrate column is no speed).

Raise

| | |
|---|---|
| `JobError("reason")` | try again (`ATTEMPTS` times, with growing pauses) |
| `PermanentError("reason")` | trying again is pointless |
| `UnsupportedURL("reason")` | not mine after all: the next source may try |
| `Deferred(key, "reason")` | the site refuses this *server* for now, not the link (`core.errors`). Not a failure: the file goes back to the queue uncounted and links with this `hold_key` wait `BLOCK_WAIT_MINUTES`. Raise it only for an answer that means exactly that |

The reason is shown to people; put tool output into the second argument (`detail`).

## Tokens and keys

Don't put a site's token into an environment variable or the code. Declare it, and the
owner sets it on the dashboard (*System → Variables*) or with `/sharedvar NAME -` plus
the value on the second line; users may keep their own with `/var`:

```python
from telebatch.sources import Source, VarSpec

class MySite(Source):
    name = "mysite"
    variables = (VarSpec("MYSITE_KEY", "MySite API key", "From your account page"),)

    async def fetch(self, ctx):
        key = ctx.var("MYSITE_KEY")
        if not key:
            raise PermanentError("MYSITE_KEY is not set (System → Variables)")
```

`VarSpec(name, label, help, secret=True, clean=None)`: `clean(value)` may tidy what was
typed or raise `ValueError` with a message that does **not** contain the value. It runs again
at every start on the stored value, so it must accept its own output.
`secret=False` is for harmless values (a page address): shown in full, not masked.
Declared variables are only for code; they never go into links or headers. Values are
masked as `<NAME>` in logs, commands and failures, but a value you transform yourself
(base64, signatures) is not: keep such text out of logs and errors. More in
[VARIABLES.md](VARIABLES.md).

## Wrapping a download tool

* Read every output line (`on_line` sees stdout and stderr); the failure tail keeps
  only stderr. yt-dlp, for one, reports a missing HLS piece on stdout.
* An exit code of 0 is not success, and a file is not success either: some HLS tools
  exit 0 when they give up, and an aborted download leaves a partial file. Look for
  the tool's failure lines and check the result.
* Temporary files belong in `ctx.work_dir` (programs already start there); the folder
  is removed with the job.
* Before running a tool a second time on a *different* playlist, start in an empty
  folder: tools resume pieces by number, and would fill a gap with the wrong piece.
* Keep the tool's own retries small: they multiply with `ATTEMPTS`. A new permanent
  error is a new line in `_PERMANENT` (`core/errors.py`), not more attempts.
* yt-dlp: `--downloader ffmpeg` turns off parallel pieces (`-N`); external downloaders
  get only plain files, never HLS/DASH pieces.
* A program killed by the system (SIGKILL, often the out-of-memory killer) fails at once
  with "killed: the server ran out of memory": the same run would hit the same wall.

A plugin that fails to load is logged and skipped. Plugins run inside the bot with all
its rights, so only use code you trust.

## Changing a file before the upload

A processor gets every downloaded file before it is uploaded and may change it: the
built-in one writes the PDF watermark. Put a `Processor` subclass into a plugin file
(the same file as a source, or its own); it is found like a source.

```python
import os

from telebatch.postprocess import Processor, Skipped
from telebatch.utils import proc


class Mono(Processor):
    name = "mono-audio"
    phase = "Making it mono"   # shown on the live card
    order = 50                 # lower runs first; the watermark is 100

    async def applies(self, ctx):  # quick: no network
        return ctx.fetched.kind == "audio"

    async def run(self, ctx):
        temp = ctx.work_dir / ("mono" + ctx.path.suffix)
        result = await proc.run(["ffmpeg", "-v", "error", "-i", str(ctx.path), "-ac", "1", str(temp)])
        if not result.ok or not temp.is_file() or not temp.stat().st_size:
            raise Skipped("ffmpeg could not do it")  # the original is uploaded
        os.replace(temp, ctx.path)                   # replace only after checking
```

| | |
|---|---|
| `applies(ctx)` | is this file mine, with the settings as they are now? Asked again right before `run` |
| `run(ctx)` | change `ctx.path` in place and return `None`, or return a new `Fetched` for a file inside `ctx.work_dir` |
| `raise Skipped("why")` | leave the file as it is (an info line in the log) |
| any other exception | an error line; the file is uploaded as it was. A processor never fails a file |

`ctx` has `job`, `fetched`, `path`, `work_dir`, `progress`, `settings` (live: read a
value when you use it) and `options` (the watermark's settings, read for this file).
Processing has its own slots
(`PROCESS_SLOTS` per lane), and the download slot is free while it runs. Write the
result beside the original and check it before you replace anything; run programs
through `utils.proc.run` and blocking Python through `utils.aio.in_thread`, so a
cancel can't leave anything writing into a folder that is being removed. A processor
that takes longer than `JOB_TIMEOUT_MINUTES` is given up on (the original is
uploaded).

A built-in source goes into `telebatch/sources/` instead, with a test in
`tests/test_sources.py` (it starts a real web server on your machine; no internet).
