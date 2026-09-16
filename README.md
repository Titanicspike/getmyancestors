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

Leave out sources or memories. Both are skipped at download time, so the run
also makes far fewer requests. Text stories are memories too, so
`--no-memories` drops those notes as well:

```
python getmyancestors.py -i LF7T-Y4C -o output/out.ged --no-sources --no-memories
```

Merge two GEDCOM files:

```
python mergemyancestors.py -i output/a.ged output/b.ged -o output/merged.ged
```

Graphical interface:

```
python fstogedcom.py
```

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
| `-o FILE` | output GEDCOM (default stdout) |
| `-l FILE` | log file (default stderr) |
| `-v` | verbose |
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
classes/              shared code: session, tree, gedcom, gui, credentials
output/               GEDCOM files, logs and downloaded media (ignored by git)
.env                  FS_USERNAME (ignored by git)
```
