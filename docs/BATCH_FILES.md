# Batch files

Send the bot a `.txt` or `.json` file (or paste the links in a message), or use
**+ New batch** on the dashboard's Queue page. Both read the file the same way
(`telebatch/core/batchfile.py`, `parse_batch`).

## TXT

One link per line. The first `http(s)://` link in a line is the link; the text in front
of it is the title, so titles may contain colons. Without a title, the file name in the
link is used.

```
# a comment
Intro: https://example.com/intro.mp4
https://example.com/notes/Chapter%201.pdf
THUMBNAIL: https://example.com/cover.jpg
```

Blank lines, `#` comments and `THUMBNAIL:` lines (written by some link extractors) are
skipped. A cover picture is never downloaded as a file.

### Several batches in one file

```
Intro: https://example.com/intro.mp4                  -> My file #1
[[Polity]]
Class 1: https://example.com/p1.mp4                   -> Polity #1
Class 2: https://example.com/shared.mp4               -> Polity #2
[[History]] Class 1: https://example.com/h1.mp4       -> History #1 (this line only)
Class 3: https://example.com/p3.mp4                   -> Polity #3
[[History]]
Class 2: https://example.com/shared.mp4               -> History #2
```

* `[[Name]]` alone on a line puts every line below it into that batch, until the next
  such line. Written in front of a line, it is for that line only.
* Lines before the first `[[Name]]` go to the batch the file is sent as: the caption of
  the file, else its name (`My file.txt` → *My file*); for pasted links *Links
  YYYY-MM-DD* in `TIMEZONE`; on the dashboard the *Name* field.
* Names are compared without case: `[[polity]]` joins `[[Polity]]` (the first spelling
  is shown). A batch that appears again continues its numbering. `[[ ]]` is skipped and
  the lines below stay where they were. A header with nothing under it makes no batch.
* Every batch is numbered from 1, in file order.
* The batch API (`/api/v1`, [API.md](API.md)) takes one batch per request: a text with
  several is refused, one `[[Name]]` goes into the batch the request names.

## JSON

```json
{
  "Polity": {"Class 1": "https://example.com/p1.mp4",
             "Class 2": ["https://example.com/shared.mp4"]},
  "History": {"Class 1": {"url": "https://example.com/h1.mp4"}},
  "Loose notes": "https://example.com/notes.pdf"
}
```

* A value that is a link, a list starting with a link (the rest is ignored) or an
  object with `url`/`link` is one file; its key is the title. Anything else at the top
  is a batch of such entries, and so is a list of two or more links and nothing else
  (`"Physics": ["https://…", "https://…"]`, titles from the links). Batches can't be
  nested.
* A list works as well: `["https://…", {"title": "…", "url": "…", "batch": "Polity"}]`.
  `batch` puts that one entry into a batch. Use the list when one batch repeats a title
  (JSON objects keep only the last of two equal keys).
* `{"name": "…", "items": [ … ]}` is one batch.

A `.json` file must be valid JSON. Other text is read as TXT when it is not.

## Repeated links

Two links are the same file when the source that would download them says so
(`Source.file_id`: for most sources the link without its changing signature, `token`,
`expires` and such).

* In one batch: the first one is kept (title and number), the others are left out and
  counted (*N repeated links left out*). They use no number.
* In two batches: the file stays in both, with each batch's own number and title. It
  is downloaded **once**; the other batch gets it as *known*.

## Limits and skipped lines

* `MAX_BATCH_FILE_MB` (default 4): the file, or the text pasted on the dashboard.
* `MAX_BATCH_ITEMS` (default 5000): links of the whole file, every batch together.
* Lines that can't be used come back with their line number (for JSON: the entry
  number) and the reason. The bot shows five and sends the full list as a `.txt`; the
  dashboard shows them before you start. Long key-like runs and credentials in a
  skipped line are hidden.
* Nothing usable: nothing is queued and no batch is made.
* One locked batch in the file: nothing of the file is queued.

## The failed-files file

At the end of a batch with failures the bot sends them as a batch file, each under its
`[[batch]]`. Send it back as it is and every line returns to its batch.

## Thumbnails

An upload gets the user's own `/thumb`; without one the owner's default for its kind
(videos and audio share one, documents have their own); without that, videos get a frame
from the middle. The owner sets the defaults on the dashboard's System page or with
`/defthumb video` / `/defthumb document` as the caption of a photo (`/defthumb video clear`
removes one). Any JPG, PNG or WebP picture becomes a JPEG of at most 320 px, because
Telegram ignores bigger thumbnails. `THUMBNAIL:` lines of a batch file are not used.
