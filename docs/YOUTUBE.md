# YouTube

YouTube is the site yt-dlp is used for most, and the hardest one to download from a
server. Three things decide whether it works: a signed-in cookie jar, a JavaScript
runtime for yt-dlp, and the server's IP address.

## Cookies

From a server's address YouTube often answers *"Sign in to confirm you're not a
bot"*. A cookie jar of a signed-in browser gets past that.

How to export a jar that keeps working:

1. Open a **private window** and sign in to YouTube there (a spare account is safest).
2. In the same tab open `youtube.com/robots.txt`.
3. Export with the "Get cookies.txt LOCALLY" extension (allow it in private windows).
4. **Close the window. Do not sign out**: signing out ends the session.

Cookies taken from a browser where YouTube stays open are rotated and stop working
within minutes.

Then, as the owner:

* send the file to the bot with the caption `/cookies` (or reply to it with
  `/cookies`). The bot deletes the message: it holds a live session. Or
* on the dashboard's *System* page, *Upload*, *Paste* or drop the file on the
  *Cookies* card.

`/cookies` alone shows the state, `/cookies clear` removes the jar. The jar is any
Netscape `cookies.txt` (at most 1 MB): pasted text with spaces instead of tabs, a
missing header line, a BOM or Windows line ends are put right before it is saved. One
jar serves every site yt-dlp downloads from; YouTube's sign-in cookies are only
counted for the summary.

The bot and the dashboard show how many cookies there are, how many of them are
YouTube's sign-in cookies, when those expire, and whether YouTube has rejected
them, never a value. The jar is stored under a `secret:` key: never logged, never
in an answer of the API, never in a backup (with MongoDB it is in your MongoDB).
Every download gets its own copy, because yt-dlp writes the jar back when it ends.

**Rejected cookies.** When YouTube says the cookies *are no longer valid*, the file
fails with "YouTube rejected the cookies", the card says *rejected by YouTube* and
`/cookies` says when. Export them again as above. A new jar clears the mark; it
lives in memory only, so after a restart the next YouTube download finds out again.

## JavaScript runtime

Since late 2025 yt-dlp needs a JavaScript runtime to solve YouTube's challenges.
Without it YouTube gives only some formats or none, with cookies or without.
`requirements.txt` installs `yt-dlp[default,deno]`: the challenge scripts
(`yt-dlp-ejs`, in the version yt-dlp pins) and `deno`. node 22 or newer, QuickJS
and bun work too: `JS_RUNTIMES` (default `auto`) picks what is installed, deno
first (`utils/jsruntime.py`, [DEPLOY.md](DEPLOY.md#javascript-for-youtube)).

The start-up log has a line for it (`YouTube: yt-dlp …, challenge solver yt-dlp-ejs …,
JS runtime deno 2.5.6`, a warning when something is missing, and why), and so have
`python -m telebatch check`, `/cookies` and the *Cookies* card.

The container updates yt-dlp on every start (`UPDATE_YTDLP`) together with the
`yt-dlp-ejs` it pins; deno stays the one of the image. deno keeps a cache in
`DENO_DIR` (`/tmp/deno` in the image).

## When YouTube refuses the server

Sometimes YouTube refuses the server's IP address itself: yt-dlp prints *Unable to
download API page: HTTP Error 403*, even with good cookies, for every video. The same
video works from another address in the same minute.

The bot then:

1. runs the download once more, at once, with other player clients
   (`YOUTUBE_FALLBACK_CLIENTS`). They often still get the video. That job keeps
   them for later tries;
2. refused again, puts the file back in the queue. Nothing is marked failed or
   counted. YouTube links wait `BLOCK_WAIT_MINUTES` (30), every other link goes on.
   The queue page shows a banner, the batch card the waiting links, and every user
   whose links wait gets one message per series of waits;
3. tries again when the wait is over. A YouTube download that works ends the wait at
   once.

Both settings are live (group *YouTube* on the *Settings* page, or `/control`): a new
`YOUTUBE_FALLBACK_CLIENTS` applies to the next download, a new `BLOCK_WAIT_MINUTES` to
the next wait (one that has begun keeps its end).

A restart (on Heroku also a redeploy) usually gets the server another address.
Waiting links are queued in the database: after a stop or a crash they continue as
usual, and a crash during the wait counts against no file. With
`BLOCK_WAIT_MINUTES=0` refused links fail at once, with the reason "YouTube refuses
this server's IP (403)".

Only this message on a YouTube link counts as a refusal of the server. A 403 on the
video data itself, *Sign in to confirm* and every other site are handled as before.

## Troubleshooting

| You see | Do this |
|---|---|
| *YouTube wants a sign-in* | Upload cookies as above |
| *YouTube rejected the cookies* | Export them again from a private window, upload, close the window without signing out |
| *YouTube refuses this server* (links wait) | Nothing; or restart/redeploy for another IP address |
| *challenge solver … missing* / *JS runtime missing*, few formats | `pip install "yt-dlp[default,deno]"` (the image has both), or install node 22+; check `JS_RUNTIMES` |
