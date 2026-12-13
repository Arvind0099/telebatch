# Variables: tokens and keys for downloads

Some sites want a token in the link, an `Authorization` header or an API key. Save it
once as a **variable**, together with the domains it belongs to, and the bot uses it
for those domains only. A value can be saved, never read back.

## Three ways to use one

| Saved with | Used as |
|---|---|
| domains | `{{NAME}}` in a link of one of those domains is replaced by the value at download time |
| domains and a header name | the same, and the header is also sent with every download from those domains |
| no domain (`-`) | only a plugin can read it, with `ctx.var("NAME")` |

```
/sharedvar CDN_TOKEN cdn.example.com
abc123…                                   ← the value, on the second line

https://cdn.example.com/lecture-1.m3u8?token={{CDN_TOKEN}}    ← a line of a batch file
```

```
/var MY_AUTH api.example.com Authorization
Bearer eyJhbGciOi…
```

The first message line is `NAME domains [Header]`; domains are separated by commas
(`site.com,cdn.site.com`, at most 10). A domain covers its subdomains: `site.com`
also allows `cdn.site.com`. Names are 2 to 40 letters, digits or `_`, starting with a
letter; `site token` becomes `SITE_TOKEN`. In a link, write the name in capitals:
`{{SITE_TOKEN}}` (spaces inside the braces are fine, `{{site_token}}` is left alone).

## The domains are the protection

Batch files come from other people and get passed around. Without the domain list a
line pointing at someone else's server would receive your token. So:

* A value is put into a link only when the link's host is one of its domains. The host
  is read strictly, before anything is filled in: links with `user:password@`,
  backslashes, IP addresses or other schemes never get a value, and neither does a
  placeholder in the host part (`https://{{X}}.site.com/`).
* A header goes only to its domains. The direct download checks this again at every
  redirect: a redirect to a domain that is not listed loses the header. If a site
  redirects to its own CDN on another domain, list that domain too.
* **yt-dlp sends the headers you give it with every request of that download**, also to
  other hosts it visits on the way (the site's API, its CDN, redirects). Only list
  sites you trust as the domains of a header variable.
* Changing the domains or the header of a saved variable needs the value again.
  Someone who sees your dashboard (or steals its session) can't point your token at
  their own server.
* A header the download sets itself (`Range`, `Accept-Encoding`, …) always wins.
  `Host`, `Content-Length`, `Connection`, `Range` and cookies can't be variables;
  sign-in cookies are the owner's `/cookies` file.

A link that can't be filled fails at once, without retries, with a reason such as
`variable CDN_TOKEN is not set (add it with /var or on the dashboard)` or
`variable CDN_TOKEN may not be sent to other.com (its domains: cdn.example.com)`.

## Shared and personal

* **Shared** variables are the owner's (`/sharedvar`, or *System → Variables* on the
  dashboard). Every batch may use them. Batches from the dashboard run as the first
  owner.
* **Personal** variables (`/var`) belong to one user and are used for that user's
  batches only. A personal variable replaces a shared one of the same name entirely,
  domains included. At most 20 per user, 100 shared.
* When a user's access is taken away (`/deny`, or *Remove* on the dashboard), their
  personal variables are deleted.

## What is never shown

* Links keep their `{{NAME}}` everywhere they are stored or shown: the queue, the
  library, failures, exports, captions. The value is filled in only for the download
  itself, so a changed token never changes a file's identity ("already in the
  library" stays true) and *Retry* uses the new value.
* The bot deletes the message that carries a value as soon as it arrives (if it
  can't, it asks you to). Its replies show the name, the domains, the length and,
  for values of 16 characters or more, the last 4 characters.
* Every value (also its URL-encoded forms) is replaced by `<NAME>` in log lines, stored
  commands, failure details and the log download. Values shorter than 6 characters are
  not hidden there: they would blank out ordinary text.
* Variables are stored under `secret:` keys: never in the Telegram backup, but in
  MongoDB if you use it (that is how they survive a new disk).

Values may not contain `"`, `\`, line breaks or `{{ }}`, and header values must be
plain ASCII: that rules out header injection and broken command arguments.

## For plugins

A source can declare what it needs; the owner then sees it on the dashboard with your
label and help text and sets it there or with `/sharedvar`:

```python
from telebatch.sources import Source, VarSpec

class MySite(Source):
    name = "mysite"
    variables = (VarSpec("MYSITE_KEY", "MySite API key", "From your account page"),)

    async def fetch(self, ctx):
        key = ctx.var("MYSITE_KEY")   # the user's own, else the shared one; "" when not set
```

Declared variables never go into links or headers. See
[ADDING_A_SOURCE.md](ADDING_A_SOURCE.md).
