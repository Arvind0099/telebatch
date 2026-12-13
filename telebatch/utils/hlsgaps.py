"""Pieces an HLS server no longer has, and a copy of the playlist without them.

Looked for only AFTER a download stopped at a missing piece, never up front:
a lecture has thousands of pieces, each a slow first request on a cold CDN,
so a check before every download would cost minutes for a rare case.

Why not let the tool skip them: yt-dlp with parallel pieces (-N) can't skip
cleanly. It fails, or (with --keep-fragments) puts the previous piece's data
into the gap. So the gaps are taken out of a copy of the playlist and the tool
downloads that copy from the start, in a fresh folder: tools resume pieces by
NUMBER, and every number after a gap has moved.

AES-128 without an IV attribute uses each piece's media sequence number as
its IV (RFC 8216, 5.2). Leaving a piece out renumbers every later one, so from
the first gap on each piece gets its own #EXT-X-KEY with its original IV.

Only a clear 404/410 counts as gone. A 403, a 5xx or a timeout counts as
there: an expired signature or a flaky CDN must not cut healthy pieces out of
a video. The check sends the caller's `headers(url)` (the variables' headers,
each only to its own domains) but no cookies; a CDN that wants cookies
answers 403 everywhere, nothing is "gone", and the caller's second run fails
as before.

The copy is read by the tool with local files allowed (file://), so every
address written into it must be a public http(s) one: a remote playlist that
names file:///… must never make the bot read a file from its own disk and
upload it. Tags that carry other addresses are left out of the copy.

Pure apart from `find_gaps`, which takes an aiohttp session, a `check`
callable for every address (the caller's private-network guard) and an
optional `headers` callable, so nothing here imports the bot.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

MAX_PLAYLIST_BYTES = 8 * 1024 * 1024
CHECKERS = 16                 # pieces checked at once (the shared session allows 16 per host)
GONE = frozenset({404, 410})
MAX_REDIRECTS = 8
LISTED = 12                   # piece numbers named per track in the note
PIECE_TAGS = ("#EXTINF", "#EXT-X-BYTERANGE", "#EXT-X-PROGRAM-DATE-TIME", "#EXT-X-GAP", "#EXT-X-BITRATE")
UNSAFE = "unsafe address in the playlist"

_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_BOM = "﻿"
_SPACE = _BOM + " \t\r\n"
# Groups of the master that are not copied: the new master names only its own sound.
_GROUPS = frozenset({"AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS"})

Headers = Callable[[str], dict[str, str]]  # url → the headers to send there


def _no_headers(url: str) -> dict[str, str]:
    return {}


class RepairError(ValueError):
    """The playlist can't be repaired: not HLS, unsafe, or not cuttable."""


class NotHLS(RepairError):
    pass


class Unsafe(RepairError):
    pass


def _pairs(line: str) -> list[tuple[str, str]]:
    """The attributes of a tag as written: [(name, raw value with quotes)]."""
    body = line.split(":", 1)[1] if ":" in line else ""
    return _ATTR.findall(body)


def attrs(line: str) -> dict[str, str]:
    """'#EXT-X-KEY:METHOD=AES-128,URI="k"' → {"METHOD": "AES-128", "URI": "k"}"""
    return {k: v.strip('"') for k, v in _pairs(line)}


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


def is_playlist(text: str) -> bool:
    return text.lstrip(_SPACE).startswith("#EXTM3U")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.lstrip(_BOM).splitlines() if line.strip()]


def _height(attributes: dict[str, str]) -> int:
    match = re.fullmatch(r"\d+x(\d+)", attributes.get("RESOLUTION", ""))
    return int(match.group(1)) if match else 0


def _quoted(value: str) -> str:
    """A value fit for a quoted attribute of a playlist we write."""
    return re.sub(r'["\x00-\x1f]', "", value)


def pick(master: str, base: str, quality: str) -> tuple[str, list[dict[str, str]], str]:
    """(variant URL, its sound renditions, its #EXT-X-STREAM-INF line), chosen
    the way the download's format selector chooses: for a number, the tallest
    picture not taller than it (else the smallest); otherwise the tallest.
    Ties go to the higher bandwidth, like yt-dlp's own order. Renditions keep
    their attributes, with URI made absolute."""
    lines = _lines(master)
    variants, audio = [], {}
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            uri = next((x for x in lines[i + 1:] if not x.startswith("#")), None)
            if uri:
                a = attrs(line)
                bandwidth = int(a["BANDWIDTH"]) if a.get("BANDWIDTH", "").isdigit() else 0
                variants.append((bandwidth, _height(a), urljoin(base, uri), a.get("AUDIO"), line))
        elif line.startswith("#EXT-X-MEDIA:"):
            a = attrs(line)
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                audio.setdefault(a.get("GROUP-ID"), []).append({**a, "URI": urljoin(base, a["URI"])})
    if not variants:
        raise NotHLS("no variant in the master playlist")
    chosen = variants
    if quality.isdigit() and any(v[1] for v in variants):
        fitting = [v for v in variants if v[1] and v[1] <= int(quality)]
        chosen = fitting or [min((v for v in variants if v[1]), key=lambda v: (v[1], -v[0]))]
    _, _, url, group, line = max(chosen, key=lambda v: (v[1], v[0]))
    return url, audio.get(group, []) if group else [], line


def pieces(media: str, base: str) -> list[tuple[int, str]]:
    """[(index, absolute URL)] of a media playlist; indexes count from 0."""
    found = [line for line in _lines(media) if not line.startswith("#")]
    return [(i, urljoin(base, uri)) for i, uri in enumerate(found)]


def durations(media: str) -> list[float]:
    """The #EXTINF length of every piece, in playlist order."""
    out, held = [], 0.0
    for line in _lines(media):
        if line.startswith("#EXTINF:"):
            try:
                held = float(line[8:].split(",", 1)[0])
            except ValueError:
                held = 0.0
        elif not line.startswith("#"):
            out.append(held)
            held = 0.0
    return out


def _safe(check: Callable[[str], object], url: str) -> str:
    """Only http(s) addresses the guard accepts may be written."""
    if urlsplit(url).scheme not in ("http", "https"):
        raise Unsafe(UNSAFE)
    try:
        check(url)
    except Exception:
        raise Unsafe(UNSAFE) from None
    return url


def _with_uri(line: str, base: str, check: Callable[[str], object]) -> str:
    """A KEY or MAP tag rebuilt from its attributes, its URI absolute and
    checked. Rebuilt rather than edited: nothing that wasn't understood (a
    second URI, stray text) reaches the tool."""
    tag, found = line.split(":", 1)[0], attrs(line)
    if "URI" not in found and (tag == "#EXT-X-MAP" or found.get("METHOD", "NONE") != "NONE"):
        raise RepairError(f"{tag} without an address")
    out = []
    for name, value in _pairs(line):
        if name == "URI":
            value = '"' + _safe(check, urljoin(base, value.strip('"'))) + '"'
        out.append(f"{name}={value}")
    return f"{tag}:{','.join(out)}"


def without(media: str, base: str, gone: set[int], check: Callable[[str], object]) -> str:
    """The media playlist with the pieces at indexes `gone` left out, every
    address absolute and checked, and explicit IVs where the sequence number
    was the IV. Raises RepairError when that can't be done safely."""
    lines = _lines(media)
    if not lines or lines[0] != "#EXTM3U":
        raise NotHLS("not an HLS playlist")
    seq = next((int(x.split(":", 1)[1]) for x in lines if x.startswith("#EXT-X-MEDIA-SEQUENCE:")
                and x.split(":", 1)[1].strip().isdigit()), 0)
    out: list[str] = []
    held: list[str] = []
    key: dict[str, str] = {}
    key_line = ""
    index, gap = 0, False
    for line in lines:
        if line.startswith("#EXT-X-KEY:"):
            key_line = _with_uri(line, base, check)
            key = attrs(key_line)
            out.append(key_line)
        elif line.startswith("#EXT-X-MAP:"):
            out.append(_with_uri(line, base, check))
        elif line.startswith("#EXT-X-BYTERANGE") and "@" not in line:
            # Without an offset a range starts where the previous one ended:
            # leaving a piece out would shift every piece after it.
            raise RepairError("byte ranges without offsets can't be cut")
        elif line.startswith(PIECE_TAGS):
            held.append(line)  # belongs to the next piece, and goes with it
        elif line.startswith("#"):
            if "URI=" not in line:  # parts, hints, reports: not needed, never followed
                out.append(line)
        else:
            url = _safe(check, urljoin(base, line))
            if index in gone:
                gap = True
            else:
                if gap and key.get("METHOD") == "AES-128" and "IV" not in key:
                    out.append(f"{key_line},IV=0x{seq + index:032x}")
                out += held
                out.append(url)
            held, index = [], index + 1
    return "\n".join(out) + "\n"


@dataclass
class Track:
    name: str        # "video", "audio0", "audio1" …
    url: str         # its playlist, after redirects
    text: str
    total: int = 0
    gone: list[int] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def share(self) -> float:
        return len(self.gone) / self.total if self.total else 0.0


@dataclass
class Plan:
    """What the check found. `playlists` (file name → text) and `entry` are
    set only when something is gone; otherwise the original link is fine.
    `hosts` holds one written address per host, for a DNS check."""
    tracks: list[Track]
    playlists: dict[str, str] = field(default_factory=dict)
    entry: str = ""
    hosts: list[str] = field(default_factory=list)

    @property
    def missing(self) -> dict[str, list[int]]:
        return {t.name: t.gone for t in self.tracks if t.gone}

    @property
    def left_out(self) -> int:
        return sum(len(t.gone) for t in self.tracks)

    @property
    def seconds(self) -> float:
        return sum(t.seconds for t in self.tracks)

    def worst(self) -> Track:
        """The track with the largest share of its pieces gone."""
        return max(self.tracks, key=lambda t: t.share)

    def too_many(self, percent: float) -> Track | None:
        """The track that lost more than `percent` % of its pieces (or all of
        them): not worth uploading. None when every track is within."""
        worst = self.worst()
        if worst.gone and (worst.share * 100 > percent or len(worst.gone) >= worst.total):
            return worst
        return None


def label(name: str, tracks: list[str]) -> str:
    if name == "video":
        return "picture" if len(tracks) > 1 else ""
    number = int(name[5:] or 0)
    return "sound" if number == 0 else f"sound {number + 1}"


def note(plan: Plan) -> str:
    """'Left out 2 pieces the server no longer has (picture: 5, 12), about
    4 s. The video jumps there.' Pieces count from 1."""
    if not plan.left_out:
        return ""
    names = [t.name for t in plan.tracks]
    parts = []
    for track in plan.tracks:
        if not track.gone:
            continue
        numbers = ", ".join(str(i + 1) for i in track.gone[:LISTED]) + (" …" if len(track.gone) > LISTED else "")
        name = label(track.name, names)
        parts.append(f"{name}: {numbers}" if name else numbers)
    n = plan.left_out
    seconds = f", about {plan.seconds:.0f} s" if plan.seconds >= 0.5 else ""
    return (f"Left out {n} piece{'s' if n != 1 else ''} the server no longer has "
            f"({'; '.join(parts)}){seconds}. The video jumps there.")


# ── network ─────────────────────────────────────────────────────────
async def _get_text(session, url: str, check: Callable[[str], object], timeout: float,
                    headers: Headers = _no_headers) -> tuple[str, str]:
    """(text, final URL). Redirects are followed by hand so every hop passes
    `check` and gets the headers of its own address; at most
    MAX_PLAYLIST_BYTES are read, and an answer that doesn't start like a
    playlist is not read further."""
    import aiohttp
    limit = aiohttp.ClientTimeout(total=timeout)
    for _ in range(MAX_REDIRECTS):
        _safe(check, url)
        async with session.get(url, headers=headers(url), timeout=limit, allow_redirects=False) as response:
            if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                url = urljoin(url, response.headers["Location"])
                continue
            if response.status in (408, 429) or response.status >= 500:
                raise aiohttp.ClientResponseError(response.request_info, (), status=response.status,
                                                  message=f"the playlist answered {response.status}")
            if response.status != 200:
                raise RepairError(f"the playlist answered {response.status}")
            body, looked = bytearray(), False
            async for chunk in response.content.iter_chunked(65536):
                body += chunk
                if not looked and len(start := bytes(body[:4096]).lstrip(b"\xef\xbb\xbf \t\r\n")) >= 7:
                    looked = True
                    if not start.startswith(b"#EXTM3U"):
                        raise NotHLS("not an HLS playlist")  # a web page, or the video itself
                if len(body) > MAX_PLAYLIST_BYTES:
                    raise RepairError("the playlist is too large")
            return body.decode("utf-8", "replace"), str(response.url)
    raise RepairError("too many redirects")


async def _gone(session, urls: list[str], timeout: float, on_checked: Callable[[int, int], None] | None,
                headers: Headers = _no_headers) -> set[str]:
    """Which of these addresses answer 404/410 to a one-byte GET (HEAD is
    unreliable on CDNs). No redirects are followed: a redirect means the
    piece is somewhere, and following it could lead into a private network."""
    import aiohttp
    limit = aiohttp.ClientTimeout(total=timeout)
    queue, gone, done = list(reversed(urls)), set(), 0

    async def one(url: str) -> None:
        sent = {k: v for k, v in headers(url).items() if k.lower() != "range"}
        sent["Range"] = "bytes=0-0"
        for attempt in range(2):
            try:
                async with session.get(url, headers=sent, timeout=limit,
                                       allow_redirects=False) as response:
                    if response.status in GONE:
                        gone.add(url)
                    # A small answer is read so the connection can be used again;
                    # a server that ignores Range would send the whole piece: closed.
                    if response.content_length is not None and response.content_length <= 65536:
                        await response.read()
                return
            except Exception:  # anything but a clear "gone" counts as there
                if attempt == 0:
                    await asyncio.sleep(1)

    async def worker() -> None:
        nonlocal done
        while queue:
            await one(queue.pop())
            done += 1
            if on_checked:
                on_checked(done, len(urls))

    await asyncio.gather(*(worker() for _ in range(min(CHECKERS, len(urls)))))
    return gone


async def find_gaps(session, url: str, quality: str, check: Callable[[str], object], *,
                    timeout: float = 15, on_checked: Callable[[int, int], None] | None = None,
                    headers: Headers | None = None) -> Plan:
    """Fetch the playlist(s) of `url`, check every piece, and if some are
    gone, build the copies to download instead. `headers(address)` gives the
    headers for one request (the variables' headers of that address's domain).

    Raises RepairError (not HLS, unsafe address, byte ranges without
    offsets, a playlist that answers 4xx); network trouble raises the
    aiohttp/timeout error as it is (worth another try). Whether too much is
    missing is the caller's decision (`Plan.too_many`).
    """
    headers = headers or _no_headers
    text, final = await _get_text(session, url, check, 30, headers)
    if not is_playlist(text):
        raise NotHLS("not an HLS playlist")
    stream_inf, audio = "", []
    if is_master(text):
        video_url, audio, stream_inf = pick(text, final, quality)
        body, where = await _get_text(session, video_url, check, 30, headers)
        tracks = [Track("video", where, body)]
        for n, rendition in enumerate(audio):
            body, where = await _get_text(session, rendition["URI"], check, 30, headers)
            tracks.append(Track(f"audio{n}", where, body))
    else:
        tracks = [Track("video", final, text)]

    hosts: dict[str, str] = {}

    def checked(address: str) -> None:
        check(address)
        hosts.setdefault(urlsplit(address).hostname or "", address)

    for track in tracks:
        if not is_playlist(track.text) or is_master(track.text):
            raise NotHLS("not an HLS media playlist")
        without(track.text, track.url, set(), checked)  # every address checked before any request
    # Audio only, with separate sound: the picture is not downloaded, so its pieces don't matter.
    looked_at = [t for t in tracks if not (quality == "audio" and t.name == "video" and len(tracks) > 1)]
    listed = {t.name: pieces(t.text, t.url) for t in tracks}
    unique = list(dict.fromkeys(u for t in looked_at for _, u in listed[t.name]))
    gone_urls = await _gone(session, unique, timeout, on_checked, headers) if unique else set()
    for track in tracks:
        track.total = len(listed[track.name])
        if track in looked_at:
            track.gone = [i for i, u in listed[track.name] if u in gone_urls]
            lengths = durations(track.text)
            track.seconds = sum(lengths[i] for i in track.gone if i < len(lengths))

    plan = Plan(tracks, hosts=list(hosts.values()))
    if not plan.left_out:
        return plan
    for track in tracks:
        plan.playlists[f"{track.name}.m3u8"] = without(track.text, track.url, set(track.gone), check)
    if stream_inf:
        lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
        defaults = [r.get("DEFAULT", "").upper() == "YES" for r in audio]
        first = defaults.index(True) if True in defaults else 0
        for n, rendition in enumerate(audio):
            name = _quoted(rendition.get("NAME") or "") or f"audio{n}"
            language = _quoted(rendition.get("LANGUAGE") or "")
            lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="{name}"'
                         + (f',LANGUAGE="{language}"' if language else "")
                         + f',DEFAULT={"YES" if n == first else "NO"},AUTOSELECT=YES,URI="audio{n}.m3u8"')
        # The variant's own description (resolution, codecs), without the groups that are not copied.
        kept = [f"{k}={v}" for k, v in _pairs(stream_inf) if k not in _GROUPS and k != "URI"]
        if audio:
            kept.append('AUDIO="aud"')
        lines += [f"#EXT-X-STREAM-INF:{','.join(kept) or 'BANDWIDTH=1'}", "video.m3u8"]
        plan.playlists["master.m3u8"] = "\n".join(lines) + "\n"
        plan.entry = "master.m3u8"
    else:
        plan.entry = "video.m3u8"
    return plan
