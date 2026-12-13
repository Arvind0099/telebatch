"""A template for your own source. Files that start with "_" are ignored:
copy this to plugins/mysite.py and change it. See docs/ADDING_A_SOURCE.md.
"""
from urllib.parse import urlsplit

from telebatch.core.errors import JobError, PermanentError
from telebatch.core.models import Lane
from telebatch.core.variables import merge_headers
from telebatch.sources import FetchContext, Fetched, Source, VarSpec
from telebatch.utils.aio import in_thread


class MySite(Source):
    name = "mysite"
    # Keys or tokens this source needs: the owner sets them on the dashboard
    # (System -> Variables) or with /sharedvar. Read them with ctx.var().
    variables = (VarSpec("MYSITE_KEY", "MySite key", "From your account page on files.example.com"),)

    def score(self, url: str) -> int:
        # 0 = not mine, 90+ = made for this site
        return 90 if urlsplit(url).hostname == "files.example.com" else 0

    def lane(self, url: str) -> Lane:
        return Lane.LIGHT  # small files; use HEAVY for videos

    async def fetch(self, ctx: FetchContext) -> Fetched:
        ctx.progress.start("Downloading")
        key = ctx.var("MYSITE_KEY")  # "" when nobody has set it
        if not key:
            raise PermanentError("MYSITE_KEY is not set (System -> Variables on the dashboard)")
        # Headers of variables for this host, then your own (yours win). No
        # automatic redirects: the next host would get the same headers.
        headers = merge_headers(ctx.headers_for(ctx.url), {"X-Api-Key": key})
        async with ctx.http.get(ctx.url, headers=headers, allow_redirects=False) as response:
            if 300 <= response.status < 400:
                raise PermanentError("the site sent the file somewhere else")
            if response.status == 404:
                raise PermanentError("the file does not exist")  # no retry
            if response.status != 200:
                raise JobError(f"the server answered {response.status}")  # is retried
            target = ctx.target("pdf")
            done = 0
            # Files are opened and written in a worker thread: a slow disk
            # must never hold up the event loop the whole bot runs on.
            out = await in_thread(open, target, "wb")
            try:
                async for chunk in response.content.iter_chunked(256 * 1024):
                    await in_thread(out.write, chunk)
                    done += len(chunk)
                    ctx.progress.update(done, response.content_length or 0)
            finally:
                await in_thread(out.close)
        return Fetched(target)
