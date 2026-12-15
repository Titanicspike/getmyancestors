import os
import sys
import re
import time
import mimetypes
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse

# global imports
import babelfish

# local imports
from classes.constants import (
    DEFAULT_MAX_THREADS,
    MAX_PERSONS,
    FACT_EVEN,
    FACT_TAGS,
    ORDINANCES_STATUS,
    PEDI_PRIORITY,
    PEDI_TYPES,
    VERSION,
)
from classes.logs import DEBUG, ERROR, INFO


# getmyancestors classes and functions
def cont(string):
    """parse a GEDCOM line adding CONT and CONT tags if necessary"""
    level = int(string[:1]) + 1
    lines = string.splitlines()
    res = list()
    max_len = 255
    for line in lines:
        c_line = line
        to_conc = list()
        while len(c_line.encode("utf-8")) > max_len:
            index = min(max_len, len(c_line) - 2)
            while (
                len(c_line[:index].encode("utf-8")) > max_len
                or re.search(r"[ \t\v]", c_line[index - 1 : index + 1])
            ) and index > 1:
                index -= 1
            to_conc.append(c_line[:index])
            c_line = c_line[index:]
            max_len = 248
        to_conc.append(c_line)
        res.append(("\n%s CONC " % level).join(to_conc))
        max_len = 248
    return ("\n%s CONT " % level).join(res) + "\n"


class Note:
    """GEDCOM Note class
    :param text: the Note content
    :param tree: a Tree object
    :param num: the GEDCOM identifier
    """

    counter = 0

    def __init__(self, text="", tree=None, num=None):
        if num:
            self.num = num
        else:
            Note.counter += 1
            self.num = Note.counter
        self.text = text.strip()

        if tree:
            tree.notes.append(self)

    def print(self, file=sys.stdout):
        """print Note in GEDCOM format"""
        file.write(cont("0 @N%s@ NOTE %s" % (self.num, self.text)))

    def link(self, file=sys.stdout, level=1):
        """print the reference in GEDCOM format"""
        file.write("%s NOTE @N%s@\n" % (level, self.num))


class Source:
    """GEDCOM Source class
    :param data: FS Source data
    :param tree: a Tree object
    :param num: the GEDCOM identifier
    """

    counter = 0

    def __init__(self, data=None, tree=None, num=None):
        if num:
            self.num = num
        else:
            Source.counter += 1
            self.num = Source.counter

        self.tree = tree
        self.url = self.citation = self.title = self.fid = None
        self.notes = set()
        if data:
            self.fid = data["id"]
            if "about" in data:
                self.url = data["about"].replace(
                    "familysearch.org/platform/memories/memories",
                    "www.familysearch.org/photos/artifacts",
                )
            if "citations" in data:
                self.citation = data["citations"][0]["value"]
            if "titles" in data:
                self.title = data["titles"][0]["value"]
            if "notes" in data:
                for n in data["notes"]:
                    if n["text"]:
                        self.notes.add(Note(n["text"], self.tree))

    def print(self, file=sys.stdout):
        """print Source in GEDCOM format"""
        file.write("0 @S%s@ SOUR \n" % self.num)
        if self.title:
            file.write(cont("1 TITL " + self.title))
        if self.citation:
            file.write(cont("1 AUTH " + self.citation))
        if self.url:
            file.write(cont("1 PUBL " + self.url))
        for n in self.notes:
            n.link(file, 1)
        file.write("1 REFN %s\n" % self.fid)

    def link(self, file=sys.stdout, level=1):
        """print the reference in GEDCOM format"""
        file.write("%s SOUR @S%s@\n" % (level, self.num))


class Fact:
    """GEDCOM Fact class
    :param data: FS Fact data
    :param tree: a tree object
    """

    def __init__(self, data=None, tree=None):
        self.value = self.type = self.date = self.place = self.note = self.map = None
        if data:
            if "value" in data:
                self.value = data["value"]
            if "type" in data:
                self.type = data["type"]
                if self.type in FACT_EVEN:
                    self.type = tree.fs._(FACT_EVEN[self.type])
                elif self.type[:6] == "data:,":
                    self.type = unquote(self.type[6:])
                elif self.type not in FACT_TAGS:
                    self.type = None
            if "date" in data:
                self.date = data["date"]["original"]
            if "place" in data:
                place = data["place"]
                self.place = place["original"]
                if "description" in place and place["description"][1:] in tree.places:
                    self.map = tree.places[place["description"][1:]]
            if "changeMessage" in data["attribution"]:
                self.note = Note(data["attribution"]["changeMessage"], tree)
            if self.type == "http://gedcomx.org/Death" and not (
                self.date or self.place
            ):
                self.value = "Y"

    def print(self, file=sys.stdout):
        """print Fact in GEDCOM format
        the GEDCOM TAG depends on the type, defined in FACT_TAGS
        """
        if self.type in FACT_TAGS:
            tmp = "1 " + FACT_TAGS[self.type]
            if self.value:
                tmp += " " + self.value
            file.write(cont(tmp))
        elif self.type:
            file.write("1 EVEN\n2 TYPE %s\n" % self.type)
            if self.value:
                file.write(cont("2 NOTE Description: " + self.value))
        else:
            return
        if self.date:
            file.write(cont("2 DATE " + self.date))
        if self.place:
            file.write(cont("2 PLAC " + self.place))
        if self.map:
            latitude, longitude = self.map
            file.write("3 MAP\n4 LATI %s\n4 LONG %s\n" % (latitude, longitude))
        if self.note:
            self.note.link(file, 2)


class Memorie:
    """GEDCOM Memorie class (a FamilySearch photo, document or audio file)
    :param data: FS Memorie data
    """

    def __init__(self, data=None):
        self.description = self.url = self.title = self.media_type = None
        self.local_path = None
        if data and "links" in data:
            self.url = data["about"]
            self.media_type = data.get("mediaType")
            if "titles" in data:
                self.title = self.description = data["titles"][0]["value"]
            if "descriptions" in data:
                self.description = (
                    "" if not self.description else self.description + "\n"
                ) + data["descriptions"][0]["value"]

    @property
    def artifact_id(self):
        """the FamilySearch artifact id, taken from the file URL"""
        parts = [p for p in urlparse(self.url or "").path.split("/") if p]
        return parts[-2] if len(parts) >= 2 else None

    @property
    def extension(self):
        """file extension from the URL, else from the media type"""
        ext = os.path.splitext(urlparse(self.url or "").path)[1]
        if not ext and self.media_type:
            ext = mimetypes.guess_extension(self.media_type) or ""
        return ext.lower()

    def filename(self):
        """filesystem-safe name: '<title> (<artifact id>).<ext>'"""
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", self.title or "").strip(" .")
        title = re.sub(r"\s+", " ", title)[:60].strip()
        name = "%s (%s)" % (title, self.artifact_id) if title else self.artifact_id
        return name + self.extension

    def download(self, fs, media_dir):
        """fetch the file into media_dir (skipped if already there)"""
        if not (self.url and self.artifact_id):
            return False
        path = os.path.join(media_dir, self.filename())
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            self.local_path = path
            return True
        if fs.download_file(self.url, path):
            self.local_path = path
            return True
        return False

    def print(self, file=sys.stdout):
        """print Memorie in GEDCOM format; a downloaded file is referenced by a
        path relative to the GEDCOM file, otherwise by its FamilySearch URL
        """
        if self.local_path:
            form = self.extension.lstrip(".") or "URL"
            ged_dir = os.path.dirname(getattr(file, "name", "") or "")
            try:
                location = os.path.relpath(self.local_path, ged_dir or os.curdir)
            except ValueError:  # different drive on Windows
                location = os.path.abspath(self.local_path)
            location = location.replace(os.sep, "/")
        elif self.url and not re.match(r"https?://", self.url):
            # a local path read back from a GEDCOM file (merge): keep it as is
            form, location = self.extension.lstrip(".") or "URL", self.url
        else:
            form, location = "URL", self.url
        file.write("1 OBJE\n2 FORM %s\n" % form)
        if self.description:
            file.write(cont("2 TITL " + self.description))
        if location:
            file.write(cont("2 FILE " + location))


class Name:
    """GEDCOM Name class
    :param data: FS Name data
    :param tree: a Tree object
    """

    def __init__(self, data=None, tree=None):
        self.given = ""
        self.surname = ""
        self.prefix = None
        self.suffix = None
        self.note = None
        if data:
            if "parts" in data["nameForms"][0]:
                for z in data["nameForms"][0]["parts"]:
                    if z["type"] == "http://gedcomx.org/Given":
                        self.given = z["value"]
                    if z["type"] == "http://gedcomx.org/Surname":
                        self.surname = z["value"]
                    if z["type"] == "http://gedcomx.org/Prefix":
                        self.prefix = z["value"]
                    if z["type"] == "http://gedcomx.org/Suffix":
                        self.suffix = z["value"]
            if "changeMessage" in data["attribution"]:
                self.note = Note(data["attribution"]["changeMessage"], tree)

    def print(self, file=sys.stdout, typ=None):
        """print Name in GEDCOM format
        :param typ: type for additional names
        """
        tmp = "1 NAME %s /%s/" % (self.given, self.surname)
        if self.suffix:
            tmp += " " + self.suffix
        file.write(cont(tmp))
        if typ:
            file.write("2 TYPE %s\n" % typ)
        if self.prefix:
            file.write("2 NPFX %s\n" % self.prefix)
        if self.note:
            self.note.link(file, 2)


class Ordinance:
    """GEDCOM Ordinance class
    :param data: FS Ordinance data
    """

    def __init__(self, data=None):
        self.date = self.temple_code = self.status = self.famc = None
        if data:
            if "completedDate" in data:
                self.date = data["completedDate"]
            if "completedTemple" in data:
                self.temple_code = data["completedTemple"]["code"]
            self.status = data["status"]

    def print(self, file=sys.stdout):
        """print Ordinance in Gecom format"""
        if self.date:
            file.write(cont("2 DATE " + self.date))
        if self.temple_code:
            file.write("2 TEMP %s\n" % self.temple_code)
        if self.status in ORDINANCES_STATUS:
            file.write("2 STAT %s\n" % ORDINANCES_STATUS[self.status])
        if self.famc:
            file.write("2 FAMC @F%s@\n" % self.famc.num)


class Indi:
    """GEDCOM individual class
    :param fid' FamilySearch id
    :param tree: a tree object
    :param num: the GEDCOM identifier
    """

    counter = 0

    def __init__(self, fid=None, tree=None, num=None):
        if num:
            self.num = num
        else:
            Indi.counter += 1
            self.num = Indi.counter
        self.fid = fid
        self.tree = tree
        self.famc_fid = dict()
        self.fams_fid = set()
        self.famc_num = dict()
        self.fams_num = set()
        self.name = None
        self.gender = None
        self.living = None
        self.parents = set()
        self.parents_pedi = dict()
        self.spouses = set()
        self.children = set()
        self.baptism = self.confirmation = self.initiatory = None
        self.endowment = self.sealing_child = None
        self.nicknames = set()
        self.facts = set()
        self.birthnames = set()
        self.married = set()
        self.aka = set()
        self.notes = set()
        self.sources = set()
        self.memories = set()

    def add_data(self, data):
        """add FS individual data"""
        if data:
            self.living = data["living"]
            for x in data["names"]:
                if x["preferred"]:
                    self.name = Name(x, self.tree)
                else:
                    if x["type"] == "http://gedcomx.org/Nickname":
                        self.nicknames.add(Name(x, self.tree))
                    if x["type"] == "http://gedcomx.org/BirthName":
                        self.birthnames.add(Name(x, self.tree))
                    if x["type"] == "http://gedcomx.org/AlsoKnownAs":
                        self.aka.add(Name(x, self.tree))
                    if x["type"] == "http://gedcomx.org/MarriedName":
                        self.married.add(Name(x, self.tree))
            if "gender" in data:
                if data["gender"]["type"] == "http://gedcomx.org/Male":
                    self.gender = "M"
                elif data["gender"]["type"] == "http://gedcomx.org/Female":
                    self.gender = "F"
                elif data["gender"]["type"] == "http://gedcomx.org/Unknown":
                    self.gender = "U"
            if "facts" in data:
                for x in data["facts"]:
                    if x["type"] == "http://familysearch.org/v1/LifeSketch":
                        self.notes.add(
                            Note(
                                "=== %s ===\n%s"
                                % (self.tree.fs._("Life Sketch"), x.get("value", "")),
                                self.tree,
                            )
                        )
                    else:
                        self.facts.add(Fact(x, self.tree))
            if "sources" in data and self.tree.get_sources:
                sources = self.tree.fs.get_url(
                    "/platform/tree/persons/%s/sources" % self.fid
                )
                if sources:
                    quotes = dict()
                    for quote in sources["persons"][0]["sources"]:
                        quotes[quote["descriptionId"]] = (
                            quote["attribution"]["changeMessage"]
                            if "changeMessage" in quote["attribution"]
                            else None
                        )
                    for source in sources["sourceDescriptions"]:
                        if source["id"] not in self.tree.sources:
                            self.tree.sources[source["id"]] = Source(source, self.tree)
                        self.sources.add(
                            (self.tree.sources[source["id"]], quotes[source["id"]])
                        )
            for evidence in data.get("evidence", []) if self.tree.get_memories else []:
                memory_id, *_ = evidence["id"].partition("-")
                url = "/platform/memories/memories/%s" % memory_id
                memorie = self.tree.fs.get_url(url)
                if memorie and "sourceDescriptions" in memorie:
                    for x in memorie["sourceDescriptions"]:
                        if x["mediaType"] == "text/plain":
                            text = "\n".join(
                                val.get("value", "")
                                for val in x.get("titles", [])
                                + x.get("descriptions", [])
                            )
                            self.notes.add(Note(text, self.tree))
                        else:
                            self.memories.add(self.tree.add_memorie(x))

    def add_fams(self, fams):
        """add family fid (for spouse or parent)"""
        self.fams_fid.add(fams)

    def add_famc(self, famc, pedi=None):
        """add family fid (for child)"""
        if famc not in self.famc_fid or pedi:
            self.famc_fid[famc] = pedi

    def get_notes(self):
        """retrieve individual notes"""
        if not self.tree.get_notes:
            return
        notes = self.tree.fs.get_url("/platform/tree/persons/%s/notes" % self.fid)
        if notes:
            for n in notes["persons"][0]["notes"]:
                text_note = "=== %s ===\n" % n["subject"] if "subject" in n else ""
                text_note += n["text"] + "\n" if "text" in n else ""
                self.notes.add(Note(text_note, self.tree))

    def get_ordinances(self):
        """retrieve LDS ordinances
        need a LDS account
        """
        res = []
        famc = False
        if self.living:
            return res, famc
        url = "/service/tree/tree-data/reservations/person/%s/ordinances" % self.fid
        data = self.tree.fs.get_url(url, {}, no_api=True)
        if data:
            for key, o in data["data"].items():
                if key == "baptism":
                    self.baptism = Ordinance(o)
                elif key == "confirmation":
                    self.confirmation = Ordinance(o)
                elif key == "initiatory":
                    self.initiatory = Ordinance(o)
                elif key == "endowment":
                    self.endowment = Ordinance(o)
                elif key == "sealingsToParents":
                    for subo in o:
                        self.sealing_child = Ordinance(subo)
                        relationships = subo.get("relationships", {})
                        father = relationships.get("parent1Id")
                        mother = relationships.get("parent2Id")
                        if father and mother:
                            famc = father, mother
                elif key == "sealingsToSpouses":
                    res += o
        return res, famc

    def get_contributors(self):
        """retrieve contributors"""
        temp = set()
        url = "/platform/tree/persons/%s/changes" % self.fid
        data = self.tree.fs.get_url(url, {"Accept": "application/x-gedcomx-atom+json"})
        if data:
            for entries in data["entries"]:
                for contributors in entries["contributors"]:
                    temp.add(contributors["name"])
        if temp:
            text = "=== %s ===\n%s" % (
                self.tree.fs._("Contributors"),
                "\n".join(sorted(temp)),
            )
            for n in self.tree.notes:
                if n.text == text:
                    self.notes.add(n)
                    return
            self.notes.add(Note(text, self.tree))

    def print(self, file=sys.stdout):
        """print individual in GEDCOM format"""
        file.write("0 @I%s@ INDI\n" % self.num)
        if self.name:
            self.name.print(file)
        for o in self.nicknames:
            file.write(cont("2 NICK %s %s" % (o.given, o.surname)))
        for o in self.birthnames:
            o.print(file)
        for o in self.aka:
            o.print(file, "aka")
        for o in self.married:
            o.print(file, "married")
        if self.gender:
            file.write("1 SEX %s\n" % self.gender)
        for o in self.facts:
            o.print(file)
        for o in self.memories:
            o.print(file)
        if self.baptism:
            file.write("1 BAPL\n")
            self.baptism.print(file)
        if self.confirmation:
            file.write("1 CONL\n")
            self.confirmation.print(file)
        if self.initiatory:
            file.write("1 WAC\n")
            self.initiatory.print(file)
        if self.endowment:
            file.write("1 ENDL\n")
            self.endowment.print(file)
        if self.sealing_child:
            file.write("1 SLGC\n")
            self.sealing_child.print(file)
        for num in self.fams_num:
            file.write("1 FAMS @F%s@\n" % num)
        for num, pedi in self.famc_num.items():
            file.write("1 FAMC @F%s@\n" % num)
            if pedi:
                file.write("2 PEDI %s\n" % pedi)
        file.write("1 _FSFTID %s\n" % self.fid)
        for o in self.notes:
            o.link(file)
        for source, quote in self.sources:
            source.link(file, 1)
            if quote:
                file.write(cont("2 PAGE " + quote))


class Fam:
    """GEDCOM family class
    :param husb: husbant fid
    :param wife: wife fid
    :param tree: a Tree object
    :param num: a GEDCOM identifier
    """

    counter = 0

    def __init__(self, husb=None, wife=None, tree=None, num=None):
        if num:
            self.num = num
        else:
            Fam.counter += 1
            self.num = Fam.counter
        self.husb_fid = husb if husb else None
        self.wife_fid = wife if wife else None
        self.tree = tree
        self.husb_num = self.wife_num = self.fid = None
        self.facts = set()
        self.sealing_spouse = None
        self.chil_fid = set()
        self.chil_num = set()
        self.notes = set()
        self.sources = set()

    def add_child(self, child):
        """add a child fid to the family"""
        if child not in self.chil_fid:
            self.chil_fid.add(child)

    def add_marriage(self, fid):
        """retrieve and add marriage information
        :param fid: the marriage fid
        """
        if not self.fid:
            self.fid = fid
            url = "/platform/tree/couple-relationships/%s" % self.fid
            data = self.tree.fs.get_url(url)
            if data:
                if "facts" in data["relationships"][0]:
                    for x in data["relationships"][0]["facts"]:
                        self.facts.add(Fact(x, self.tree))
                if "sources" in data["relationships"][0] and self.tree.get_sources:
                    quotes = dict()
                    for x in data["relationships"][0]["sources"]:
                        quotes[x["descriptionId"]] = (
                            x["attribution"]["changeMessage"]
                            if "changeMessage" in x["attribution"]
                            else None
                        )
                    new_sources = quotes.keys() - self.tree.sources.keys()
                    if new_sources:
                        sources = self.tree.fs.get_url(
                            "/platform/tree/couple-relationships/%s/sources" % self.fid
                        )
                        for source in (sources or {}).get("sourceDescriptions", []):
                            if (
                                source["id"] in new_sources
                                and source["id"] not in self.tree.sources
                            ):
                                self.tree.sources[source["id"]] = Source(
                                    source, self.tree
                                )
                    for source_fid in quotes:
                        # absent when the sources could not be fetched
                        if source_fid in self.tree.sources:
                            self.sources.add(
                                (self.tree.sources[source_fid], quotes[source_fid])
                            )

    def get_notes(self):
        """retrieve marriage notes"""
        if self.fid and self.tree.get_notes:
            notes = self.tree.fs.get_url(
                "/platform/tree/couple-relationships/%s/notes" % self.fid
            )
            if notes:
                for n in notes["relationships"][0]["notes"]:
                    text_note = "=== %s ===\n" % n["subject"] if "subject" in n else ""
                    text_note += n["text"] + "\n" if "text" in n else ""
                    self.notes.add(Note(text_note, self.tree))

    def get_contributors(self):
        """retrieve contributors"""
        if self.fid:
            temp = set()
            url = "/platform/tree/couple-relationships/%s/changes" % self.fid
            data = self.tree.fs.get_url(
                url, {"Accept": "application/x-gedcomx-atom+json"}
            )
            if data:
                for entries in data["entries"]:
                    for contributors in entries["contributors"]:
                        temp.add(contributors["name"])
            if temp:
                text = "=== %s ===\n%s" % (
                    self.tree.fs._("Contributors"),
                    "\n".join(sorted(temp)),
                )
                for n in self.tree.notes:
                    if n.text == text:
                        self.notes.add(n)
                        return
                self.notes.add(Note(text, self.tree))

    def print(self, file=sys.stdout):
        """print family information in GEDCOM format"""
        file.write("0 @F%s@ FAM\n" % self.num)
        if self.husb_num:
            file.write("1 HUSB @I%s@\n" % self.husb_num)
        if self.wife_num:
            file.write("1 WIFE @I%s@\n" % self.wife_num)
        for num in self.chil_num:
            file.write("1 CHIL @I%s@\n" % num)
        for o in self.facts:
            o.print(file)
        if self.sealing_spouse:
            file.write("1 SLGS\n")
            self.sealing_spouse.print(file)
        if self.fid:
            file.write("1 _FSFTID %s\n" % self.fid)
        for o in self.notes:
            o.link(file)
        for source, quote in self.sources:
            source.link(file, 1)
            if quote:
                file.write(cont("2 PAGE " + quote))


class Tree:
    """family tree class
    :param fs: a Session object
    """

    def __init__(self, fs=None):
        self.fs = fs
        self.indi = dict()
        self.fam = dict()
        self.notes = list()
        self.sources = dict()
        self.memories = dict()
        self.places = dict()
        # FamilySearch IDs merged into another record: old fid -> surviving fid
        self.merged = dict()
        # IDs FamilySearch has nothing for (deleted, or not visible to us), so
        # they are not asked for again
        self.not_found = set()
        self.display_name = self.lang = None
        # what to fetch per person/couple; turning these off also skips the
        # corresponding API requests
        self.get_sources = True
        self.get_memories = True
        # the per-person and per-couple notes, fetched with one request each.
        # This is the single biggest source of requests in a deep tree, so it
        # has its own switch; notes that come inside the person record
        # (life sketches), from memories or from contributors are separate
        # features and are not affected.
        self.get_notes = True
        if fs:
            self.display_name = fs.display_name
            self.lang = babelfish.Language.fromalpha2(fs.lang).name

    def add_memorie(self, data):
        """return the shared Memorie for a FS source description (one per file)"""
        memorie = Memorie(data)
        return self.memories.setdefault(memorie.url or id(memorie), memorie)

    def write_log(self, text, level=INFO):
        """log a progress line; a tree built without a session (the merge
        tool) has nowhere to log to, so this is then a no-op
        """
        if self.fs:
            self.fs.log.log(level, text)

    def download_media(self, media_dir):
        """download every attached photo, document and audio file into media_dir
        :return: number of files now available locally
        """
        os.makedirs(media_dir, exist_ok=True)
        memories = [m for m in self.memories.values() if m.url]
        total = len(memories)
        self.write_log("Downloading %s media files into %s" % (total, media_dir))
        # report as we go, and never more than once per percent
        step = max(1, total // 100)
        self._media_done = 0

        def one(memory):
            """download a single file, then report progress"""
            try:
                return memory.download(self.fs, media_dir)
            finally:
                self._media_done += 1
                # report at most once per percent, and always the last one
                if not total or not (
                    self._media_done % step and self._media_done != total
                ):
                    self.write_log(
                        "%s of %s media files downloaded" % (self._media_done, total),
                        DEBUG,
                    )

        started = time.time()
        self.run_parallel((one, m) for m in memories)
        got = sum(1 for m in memories if m.local_path)
        self.write_log(
            "%s of %s media files downloaded in %s seconds"
            % (got, total, int(time.time() - started))
        )
        if total and got < total:
            # the caller tells the user about this, so keep it out of the
            # warning count and leave it here for the log
            self.write_log(
                "%s media files could not be downloaded" % (total - got), DEBUG
            )
        return got

    def run_parallel(self, jobs):
        """run (callable, *args) jobs in a bounded thread pool and wait for all;
        the pool size matches the session so the rate limiter is not swamped
        """
        workers = self.fs.max_threads if self.fs else DEFAULT_MAX_THREADS
        jobs = list(jobs)
        if jobs:
            self.write_log(
                "Running %s jobs on %s threads" % (len(jobs), workers), DEBUG
            )
        started = time.time()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(job[0], *job[1:]) for job in jobs]
            for future in futures:
                future.result()
        if jobs:
            self.write_log(
                "%s jobs done in %s seconds" % (len(jobs), int(time.time() - started)),
                DEBUG,
            )

    def resolve(self, fid):
        """the fid a person is now kept under, following merges"""
        seen = set()
        while fid in self.merged and fid not in seen:
            seen.add(fid)
            fid = self.merged[fid]
        return fid

    def _follow_merges(self, fids):
        """find out where people missing from a batch answer went

        The batch endpoint silently leaves out a person who was merged into
        another record. Asking for that person on their own is redirected to
        the surviving record, which tells us the new fid.
        :return: the surviving fids found
        """
        found = dict()

        def one(fid):
            url = "/platform/tree/persons/%s" % fid
            data = self.fs.get_url(url)
            persons = (data or {}).get("persons") or []
            new = persons[0].get("id") if persons else None
            if new and new != fid:
                found[fid] = new
            elif url not in self.fs.failed_urls:
                # after a failed request we do not know: leave it to be retried
                self.not_found.add(fid)

        self.run_parallel((one, fid) for fid in fids)
        for old, new in sorted(found.items()):
            self.write_log("%s was merged into %s on FamilySearch" % (old, new))
        if found:
            self.merged.update(found)
            self._remap_merged()
        return set(found.values())

    def _remap_merged(self):
        """rewrite every stored link that still uses a merged fid"""
        r = self.resolve
        for indi in self.indi.values():
            indi.parents = {(r(f), r(m)) for f, m in indi.parents}
            indi.parents_pedi = {
                (r(f), r(m)): pedi for (f, m), pedi in indi.parents_pedi.items()
            }
            indi.children = {(r(f), r(m), r(c)) for f, m, c in indi.children}
            indi.spouses = {(r(a), r(b), rel) for a, b, rel in indi.spouses}

    def add_indis(self, fids):
        """add individuals to the family tree
        :param fids: an iterable of fid; merged fids are followed to the
            record they were merged into
        """
        r = self.resolve
        new_fids = list(
            dict.fromkeys(
                r(fid)
                for fid in fids
                if fid and r(fid) not in self.indi and r(fid) not in self.not_found
            )
        )
        requested = list()
        while new_fids:
            url = "/platform/tree/persons?pids=" + ",".join(new_fids[:MAX_PERSONS])
            data = self.fs.get_url(url)
            if url in self.fs.failed_urls:
                # nothing was learnt about these people, so they are not merged
                # or missing: leave them out and let a later call ask again
                self.write_log(
                    "%s individuals could not be fetched" % len(new_fids[:MAX_PERSONS]),
                    ERROR,
                )
            else:
                requested += new_fids[:MAX_PERSONS]
            if data:
                if "places" in data:
                    for place in data["places"]:
                        if place["id"] not in self.places:
                            self.places[place["id"]] = (
                                str(place["latitude"]),
                                str(place["longitude"]),
                            )
                for person in data["persons"]:
                    self.indi[person["id"]] = Indi(person["id"], self)
                self.write_log(
                    "Fetched %s individuals (%s in the tree)"
                    % (len(data["persons"]), len(self.indi)),
                    DEBUG,
                )
                self.run_parallel(
                    (self.indi[person["id"]].add_data, person)
                    for person in data["persons"]
                )
                if "childAndParentsRelationships" in data:
                    for rel in data["childAndParentsRelationships"]:
                        father = r(
                            rel["parent1"]["resourceId"] if "parent1" in rel else None
                        )
                        mother = r(
                            rel["parent2"]["resourceId"] if "parent2" in rel else None
                        )
                        child = r(
                            rel["child"]["resourceId"] if "child" in rel else None
                        )
                        if child in self.indi:
                            self.indi[child].parents.add((father, mother))
                            pedis = set(
                                PEDI_TYPES[fact["type"]]
                                for key in ("parent1Facts", "parent2Facts")
                                for fact in rel.get(key, [])
                                if fact.get("type") in PEDI_TYPES
                            )
                            for pedi in PEDI_PRIORITY:
                                if pedi in pedis:
                                    self.indi[child].parents_pedi[
                                        (father, mother)
                                    ] = pedi
                                    break
                        if father in self.indi:
                            self.indi[father].children.add((father, mother, child))
                        if mother in self.indi:
                            self.indi[mother].children.add((father, mother, child))
                if "relationships" in data:
                    for rel in data["relationships"]:
                        if rel["type"] == "http://gedcomx.org/Couple":
                            person1 = r(rel["person1"]["resourceId"])
                            person2 = r(rel["person2"]["resourceId"])
                            relfid = rel["id"]
                            if person1 in self.indi:
                                self.indi[person1].spouses.add(
                                    (person1, person2, relfid)
                                )
                            if person2 in self.indi:
                                self.indi[person2].spouses.add(
                                    (person1, person2, relfid)
                                )
            new_fids = new_fids[MAX_PERSONS:]

        # anyone asked for but not sent back may have been merged: follow
        # them to the surviving record and fetch that instead
        missing = [fid for fid in requested if fid not in self.indi]
        if missing and self.fs:
            survivors = self._follow_merges(missing)
            if survivors:
                self.add_indis(survivors)

    def add_fam(self, father, mother):
        """add a family to the family tree
        :param father: the father fid or None
        :param mother: the mother fid or None
        """
        if (father, mother) not in self.fam:
            self.fam[(father, mother)] = Fam(father, mother, self)

    def add_trio(self, father, mother, child):
        """add a children relationship to the family tree
        :param father: the father fid or None
        :param mother: the mother fid or None
        :param child: the child fid or None
        """
        if father in self.indi:
            self.indi[father].add_fams((father, mother))
        if mother in self.indi:
            self.indi[mother].add_fams((father, mother))
        if child in self.indi and (father in self.indi or mother in self.indi):
            pedi = self.indi[child].parents_pedi.get((father, mother))
            self.indi[child].add_famc((father, mother), pedi)
            self.add_fam(father, mother)
            self.fam[(father, mother)].add_child(child)

    def add_parents(self, fids):
        """add parents relationships
        :param fids: a set of fids
        """
        parents = set()
        for fid in fids & self.indi.keys():
            for couple in self.indi[fid].parents:
                parents |= set(couple)
        if parents:
            self.add_indis(parents)
        for fid in fids & self.indi.keys():
            for father, mother in self.indi[fid].parents:
                if (
                    mother in self.indi
                    and father in self.indi
                    or not father
                    and mother in self.indi
                    or not mother
                    and father in self.indi
                ):
                    self.add_trio(father, mother, fid)
        # a parent may have turned out to be merged into another record
        return set(filter(None, (self.resolve(p) for p in parents)))

    def add_spouses(self, fids):
        """add spouse relationships
        :param fids: a set of fid
        """

        rels = set()
        for fid in fids & self.indi.keys():
            rels |= self.indi[fid].spouses
        if rels:
            self.add_indis(
                set.union(*({father, mother} for father, mother, relfid in rels))
            )
            r = self.resolve
            rels = {(r(father), r(mother), relfid) for father, mother, relfid in rels}
            for father, mother, _ in rels:
                if father in self.indi and mother in self.indi:
                    self.indi[father].add_fams((father, mother))
                    self.indi[mother].add_fams((father, mother))
                    self.add_fam(father, mother)
            self.run_parallel(
                (self.fam[(father, mother)].add_marriage, relfid)
                for father, mother, relfid in rels
                if (father, mother) in self.fam
            )

    def add_children(self, fids):
        """add children relationships
        :param fids: a set of fid
        """
        rels = set()
        for fid in fids & self.indi.keys():
            rels |= self.indi[fid].children if fid in self.indi else set()
        children = set()
        if rels:
            self.add_indis(set.union(*(set(rel) for rel in rels)))
            r = self.resolve
            rels = {(r(father), r(mother), r(child)) for father, mother, child in rels}
            for father, mother, child in rels:
                if child in self.indi and (
                    mother in self.indi
                    and father in self.indi
                    or not father
                    and mother in self.indi
                    or not mother
                    and father in self.indi
                ):
                    self.add_trio(father, mother, child)
                    children.add(child)
        return children

    def add_ordinances(self, fid):
        """retrieve ordinances
        :param fid: an individual fid
        """
        if fid in self.indi:
            ret, famc = self.indi[fid].get_ordinances()
            if famc and famc in self.fam:
                self.indi[fid].sealing_child.famc = self.fam[famc]
            for o in ret:
                spouse_id = o["relationships"]["spouseId"]
                if (fid, spouse_id) in self.fam:
                    self.fam[fid, spouse_id].sealing_spouse = Ordinance(o)
                elif (spouse_id, fid) in self.fam:
                    self.fam[spouse_id, fid].sealing_spouse = Ordinance(o)

    def reset_num(self):
        """reset all GEDCOM identifiers"""
        for husb, wife in self.fam:
            self.fam[(husb, wife)].husb_num = self.indi[husb].num if husb else None
            self.fam[(husb, wife)].wife_num = self.indi[wife].num if wife else None
            self.fam[(husb, wife)].chil_num = set(
                self.indi[chil].num for chil in self.fam[(husb, wife)].chil_fid
            )
        for fid in self.indi:
            self.indi[fid].famc_num = dict(
                (self.fam[(husb, wife)].num, pedi)
                for (husb, wife), pedi in self.indi[fid].famc_fid.items()
            )
            self.indi[fid].fams_num = set(
                self.fam[(husb, wife)].num for husb, wife in self.indi[fid].fams_fid
            )

    def print(self, file=sys.stdout):
        """print family tree in GEDCOM format"""
        file.write("0 HEAD\n")
        file.write("1 CHAR UTF-8\n")
        file.write("1 GEDC\n")
        file.write("2 VERS 5.5.1\n")
        file.write("2 FORM LINEAGE-LINKED\n")
        file.write("1 SOUR getmyancestors\n")
        file.write("2 VERS %s\n" % VERSION)
        file.write("2 NAME getmyancestors\n")
        file.write("1 DATE %s\n" % time.strftime("%d %b %Y"))
        file.write("2 TIME %s\n" % time.strftime("%H:%M:%S"))
        file.write("1 SUBM @SUBM@\n")
        file.write("0 @SUBM@ SUBM\n")
        file.write("1 NAME %s\n" % self.display_name)
        file.write("1 LANG %s\n" % self.lang)

        for fid in sorted(self.indi, key=lambda x: self.indi.__getitem__(x).num):
            self.indi[fid].print(file)
        for husb, wife in sorted(self.fam, key=lambda x: self.fam.__getitem__(x).num):
            self.fam[(husb, wife)].print(file)
        sources = sorted(self.sources.values(), key=lambda x: x.num)
        for s in sources:
            s.print(file)
        notes = sorted(self.notes, key=lambda x: x.num)
        for i, n in enumerate(notes):
            if i > 0:
                if n.num == notes[i - 1].num:
                    continue
            n.print(file)
        file.write("0 TRLR\n")
