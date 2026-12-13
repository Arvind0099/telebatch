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
| `fetch(ctx)` | yes | write into `ctx.work_dir`, return `Fetched(path)` |
| `lane(url)` | no | `Lane.LIGHT` for small files; default `HEAVY` |
| `identity(url)` | no | two links with the same identity are the same file. Use the site's own id if it has one |

`ctx` offers

| | |
|---|---|
| `ctx.url`, `ctx.job.quality`, `ctx.job.title` | what is wanted |
| `ctx.http` | a shared aiohttp session that refuses private networks |
| `ctx.target("mp4")` | a clean path for the result |
| `await ctx.run([...])` | run a program: timeouts, kill on cancel and the failure log are taken care of |
| `ctx.progress.start("Downloading")`, `.update(done, total)`, `.set(percent)` | the live card |
| `ctx.cookies_file` | a private copy of the owner's cookies, or `None` |
| `ctx.settings` | limits and timeouts |

Raise

| | |
|---|---|
| `JobError("reason")` | try again (`ATTEMPTS` times, with growing pauses) |
| `PermanentError("reason")` | trying again is pointless |
| `UnsupportedURL("reason")` | not mine after all: the next source may try |

The reason is shown to people; put tool output into the second argument (`detail`).

A plugin that fails to load is logged and skipped. Plugins run inside the bot with all
its rights, so only use code you trust.

A built-in source goes into `telebatch/sources/` instead, with a test in
`tests/test_sources.py` (it starts a real web server on your machine; no internet).
