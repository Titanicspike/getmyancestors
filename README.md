getmyancestors
==============

Personal scripts that download family trees from FamilySearch as GEDCOM files.
Based on https://github.com/Linekio/getmyancestors (GPL, see LICENSE), trimmed
down to run straight from this folder.

Setup
-----

Once, from this folder:

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

Then log in once and store the credentials:

```
python getmyancestors.py --save-credentials -o output/out.ged
```

The username goes into `.env` (`FS_USERNAME=...`) and the password into Windows
Credential Manager. The FamilySearch access token is cached there too, so later
runs skip the password login until the token expires. Neither file is committed.

To wipe everything that was stored:

```
python getmyancestors.py --forget-credentials
```

Everyday use
------------

Downloads and logs go in `output/`, which git ignores.

Four generations of ancestors for yourself:

```
python getmyancestors.py -o output/out.ged
```

Six generations of ancestors for LF7T-Y4C, with a verbose log:

```
python getmyancestors.py -a 6 -i LF7T-Y4C -o output/out.ged -l output/out.log -v
```

One generation of descendants plus spouses and marriage information:

```
python getmyancestors.py -d 1 -m -i LF7T-Y4C -o output/out.ged
```

Descendants, then two degrees of relatives out from every spouse:

```
python getmyancestors.py -d 1 -s 2 -i LF7T-Y4C -o output/out.ged
```

Ancestors and descendants of several people at once:

```
python getmyancestors.py -a 6 -d 2 -m -i L4S5-9X4 LHWG-18F -o output/out.ged
```

Include LDS ordinances (needs an LDS account):

```
python getmyancestors.py -c -i LF7T-Y4C -o output/out.ged
```

Also download the attached photos, documents and audio files. They land in
the given folder, named `<title> (<artifact id>).<ext>`, and the GEDCOM's
`OBJE` records point at them with a path relative to the GEDCOM file, so keep
the two together:

```
python getmyancestors.py -i LF7T-Y4C -o output/out.ged --media-dir output/media
```

Leave out sources, memories or notes. Each is skipped at download time, so the
run also makes far fewer requests. Text stories are memories too, so
`--no-memories` drops those notes as well:

```
python getmyancestors.py -i LF7T-Y4C -o output/out.ged --no-sources --no-memories
```

`--no-notes` drops the notes attached to each person and each couple. That is
**one request per person and one per couple**, so on a deep tree it is by far
the biggest saving available — usually more than halving the number of
requests. Life sketches, memory stories and contributors are separate features
and are kept:

```
python getmyancestors.py -a 6 -i LF7T-Y4C -o output/out.ged --no-notes
```

The **Calls by cost** table tells you whether it was worth it: if `tree/notes`
is the top row, that is what `--no-notes` would have skipped.

Merge two GEDCOM files:

```
python mergemyancestors.py -i output/a.ged output/b.ged -o output/merged.ged
```

Graphical interface:

```
python fstogedcom.py
```

Logging
-------

Both front ends report the same messages. The default is quiet enough to read
while a download runs: one line per phase, plus anything that was skipped,
retried or failed.

The command line walks up and down that with `-v` and `-q`:

| flag | console shows |
| --- | --- |
| `-qq` | errors only |
| `-q` | warnings and errors |
| *(none)* | the above, plus progress |
| `-v` | plus one line per request |
| `-vv` | plus the status code and processing time of every response |

```
python getmyancestors.py -i LF7T-Y4C -o output/out.ged -v
```

The important part: `--logfile` always records everything, whatever the console
is set to. So a quiet console does not mean a quiet log, and `-qq -l out.log` is
a good way to get a full trace without it scrolling past:

```
python getmyancestors.py -i LF7T-Y4C -o output/out.ged -qq -l output/out.log
```

A run ends with a count of what it downloaded and a count of the warnings and
errors it hit along the way. Unexpected failures are reported as one readable
line; the traceback is kept for `-vv`.

In the GUI, the same log appears in the **Log** panel at the bottom of the
window, from the sign-in onwards. **Verbose log** adds the per-request lines,
**Clear log** empties it, and **Save log...** writes it to a file. Whatever the
panel is showing, `output/download.log` gets every line.

A run also ends with a table of what each sort of call cost, so you can see
what the budget was actually spent on:

```
tree/notes                 1200 calls   180,000 ms total     150 ms avg
tree                       800 calls    32,000 ms total      40 ms avg
media                       45 calls    31,500 ms total     700 ms avg
```

The rows are ordered by total server processing time, which is what the budget
is spent in. The kinds are the shape of the API path (`tree/notes`,
`tree/sources`, `media`, `users`...), so every individual's notes call rolls up
into one line instead of a thousand. This is the quickest way to see that, say,
`--no-sources` would cut the run's processing time by half.

### Why is the download going so slowly?

The GUI shows an **API budget** bar above the log, and a **Calls by cost** table
under it. The bar is the sliding one-minute total of `X-PROCESSING-TIME` against
the budget, and the line under it says what is actually holding requests back:

| the line reads | meaning |
| --- | --- |
| `N request(s) in flight, M ms average cost` | running normally |
| `Paused: N request(s) waiting for budget, free again in Xs` | the budget is spent; requests resume when the oldest charge leaves the window |
| `Paused: rate limited by FamilySearch, resuming in Xs` | a 429 (or 503) came back, and every thread is paused |
| `Paused: budget cut to N ms after a 429` | a 429 already lowered the budget; the bar is now against a smaller ceiling |

The most expensive kind of call is also named under the bar, so a quiet run
comes with an explanation rather than just looking stuck. Media downloads are
usually the expensive ones, and the table shows the average so you can judge
whether `--media-dir` is worth the wait.

Claude Desktop (MCP)
--------------------

`mcp_server.py` lets Claude look people up in the tree and draft edits. Set it
up once:

```
pip install -r requirements-mcp.txt
python mcp_server.py --login
```

then add it to Claude Desktop's config (Settings > Developer > Edit Config),
with the full paths of this folder's `.venv\Scripts\python.exe` as `command`
and of `mcp_server.py` in `args`.

### Editing the tree

Claude can only draft: a name, a fact, a source, or a memory (JPEG, PNG, PDF,
MP3 or text, up to 15 MB), each of them new or a change to an existing one. A
source can be tagged with the names and facts it supports. A new one can include
a scan or photo, which is uploaded as a memory that the source then links to.
FamilySearch refuses a second copy of a file, so a scan that several sources
share is uploaded once, and the others link to that upload.
Changing a source's text changes it for everyone it is attached to. The file of
a memory and the text of a story cannot be changed. Drafts are files in
`output/proposals/`.

It can also draft changes to families: add a new parent, spouse or child, link
two people who are already in the tree, add or change a marriage, say what kind
of parent someone is (biological, adoptive, step, foster or guardian), replace
or remove a wrong link, and delete a person. A new person is first searched for,
and the review page lists possible duplicates. FamilySearch only allows deleting
someone if nobody else contributed to them. Merging is not supported.

To go through the drafts:

```
python review.py
```

This opens a page on this computer with every draft next to the current value.
You can correct a draft, reject it, or submit it. An edit is sent once, only if
the person has not changed since the draft, and is then read back to check it
was saved. The page can undo it afterwards, unless the entry was changed again.

FamilySearch requires approval for apps that write to its tree and restricts
the use of its data with AI. This project has neither approval nor its own app
key, so use this sparingly and at your own risk.

Rate limiting
-------------

FamilySearch throttles per account on *server processing time* per window,
not on request count (their documented example is 18 seconds of processing
per minute), and reports each request's cost in the `X-PROCESSING-TIME`
header. The scripts keep a sliding one-minute total of that header and hold
new requests until the total is under the budget (`--budget`, default 15000
ms). In-flight requests are charged a running average so the threads cannot
all start at once on the last bit of budget. Cheap requests therefore go fast
and expensive ones slow the download down automatically.

On top of that there is a hard ceiling of `--rate-limit` requests per second
and at most `--threads` requests in flight. If a 429 (or a 503 carrying
`Retry-After`) still gets through, every thread pauses for the server's
`Retry-After` time, or 5 seconds doubling up to 2 minutes, and the budget is
lowered by a quarter; once things stay quiet it creeps back up. Each log line
shows the status code and the processing time of that request, and every
pause reports how much processing time was spent in the last minute, so you
can see how close to the limit a run gets.

Options
-------

Run `python getmyancestors.py -h` for the full list. The main ones:

| flag | meaning |
| --- | --- |
| `-i ID [ID ...]` | starting FamilySearch IDs (default: you) |
| `-a N` | generations of ancestors (default 4) |
| `-d N` | generations of descendants (default 0) |
| `-m` | add spouses and marriages |
| `-s N` | degrees of relatives to follow out from spouses (implies `-m`) |
| `-r` | add contributors in notes |
| `-c` | add LDS ordinances |
| `--media-dir DIR` | download attached photos, documents and audio into DIR |
| `--no-sources` | skip sources entirely |
| `--no-memories` | skip memories: photos, documents, audio and text stories |
| `--no-notes` | skip the notes attached to each person and each couple (one request each) |
| `-o FILE` | output GEDCOM (default stdout) |
| `-l FILE` | log file: always every message, whatever `-v` / `-q` say |
| `-v`, `-vv` | more on the console (see [Logging](#logging)) |
| `-q`, `-qq` | less on the console |
| `--budget N` | server processing time to use per minute, in ms (default 15000) |
| `--rate-limit N` | hard ceiling on requests per second, all threads (default 20) |
| `--threads N` | max concurrent requests (default 8) |
| `--save-settings` | write a `.settings` file next to the output |
| `-u`, `-p` | override the stored username / password for one run |
| `--no-token-cache` | always do a full password login |

Layout
------

```
getmyancestors.py     command line downloader
fstogedcom.py         GUI (fstogedcom.png is its icon)
mergemyancestors.py   merge GEDCOM files
mcp_server.py         MCP server: look people up and draft edits
review.py             review page: submit or reject the drafts
classes/              shared code: session, tree, gedcom, gui, credentials, logs
output/               GEDCOM files, logs and downloaded media (ignored by git)
.env                  FS_USERNAME (ignored by git)
```
