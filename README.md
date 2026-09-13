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

Merge two GEDCOM files:

```
python mergemyancestors.py -i output/a.ged output/b.ged -o output/merged.ged
```

Graphical interface:

```
python fstogedcom.py
```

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
| `-o FILE` | output GEDCOM (default stdout) |
| `-l FILE` | log file (default stderr) |
| `-v` | verbose |
| `--rate-limit N` | max requests per second |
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
output/               GEDCOM files and logs (ignored by git)
.env                  FS_USERNAME (ignored by git)
```
