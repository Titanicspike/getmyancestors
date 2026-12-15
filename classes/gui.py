# fstogedcom classes and functions
import os
import re
import time
import traceback
import tempfile
from threading import Thread, current_thread, main_thread
from queue import Queue, Empty
from diskcache import Cache

from tkinter import (
    StringVar,
    IntVar,
    Scrollbar,
    Text,
    filedialog,
    messagebox,
    Menu,
    TclError,
)
from tkinter.ttk import (
    Frame,
    Label,
    Entry,
    Button,
    Checkbutton,
    Progressbar,
    Treeview,
    Notebook,
)

from classes import credentials
from classes.logs import Log, DEBUG, INFO
from classes.tree import Indi, Fam, Note, Tree
from classes.gedcom import Gedcom
from classes.session import Session, LoginError
from classes.translation import translations
from classes.relationship import (
    find_relationship,
    describe,
    export_people,
    SearchCancelled,
)

tmp_dir = os.path.join(tempfile.gettempdir(), "fstogedcom")
cache = Cache(tmp_dir)
lang = cache.get("lang")

# GEDCOM files and logs go in output/ next to the scripts
OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output"
)

# how many lines the log panel keeps before dropping the oldest ones
LOG_PANEL_LINES = 5000

# The window opens at this size and will not go below MIN_*: narrower than
# this and the sign-in form and the option labels start to collide, shorter
# and the log panel stops being worth reading.
INITIAL_SIZE = (900, 700)
MIN_SIZE = (640, 520)

# a Treeview column cannot be dragged narrower than this, which is also the
# width it falls back to before the window has told us how wide it really is
MIN_COLUMN_WIDTH = 80

# the budget detail line turns this colour when requests are being held back
PAUSED_COLOR = "#b35c00"
# ttk has no "default" colour name, and "" would not reset the widget
LABEL_FOREGROUND = "#000000"

# rows in the per-kind cost table
CALL_PANEL_ROWS = 6
# update_gui ticks every 100 ms; refreshing the table that often makes it hard
# to read, so it is refreshed every other second
CALL_REFRESH_TICKS = 20


def _(string):
    if string in translations and lang in translations[string]:
        return translations[string][lang]
    return string


class EntryWithMenu(Entry):
    """Entry widget with right-clic menu to copy/cut/paste"""

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        self.bind("<Button-3>", self.click_right)

    def click_right(self, event):
        """open menu"""
        menu = Menu(self, tearoff=0)
        try:
            self.selection_get()
            state = "normal"
        except TclError:
            state = "disabled"
        menu.add_command(label=_("Copy"), command=self.copy, state=state)
        menu.add_command(label=_("Cut"), command=self.cut, state=state)
        menu.add_command(label=_("Paste"), command=self.paste)
        menu.post(event.x_root, event.y_root)

    def copy(self):
        """copy in clipboard"""
        self.clipboard_clear()
        text = self.selection_get()
        self.clipboard_append(text)

    def cut(self):
        """move in clipboard"""
        self.copy()
        self.delete("sel.first", "sel.last")

    def paste(self):
        """paste from clipboard"""
        try:
            text = self.selection_get(selection="CLIPBOARD")
            self.insert("insert", text)
        except TclError:
            pass


class FilesToMerge(Treeview):
    """List of GEDCOM files to merge"""

    def __init__(self, master, **kwargs):
        super().__init__(master, selectmode="extended", height=5, **kwargs)
        self.heading("#0", text=_("Files"))
        # minwidth rather than width: the column then follows the window
        # instead of asking for a fixed 300 pixels
        self.column("#0", width=300, minwidth=MIN_COLUMN_WIDTH, stretch=True)
        self.files = dict()
        self.bind("<Button-3>", self.popup)

    def add_file(self, filename):
        """add a GEDCOM file"""
        if any(f.name == filename for f in self.files.values()):
            messagebox.showinfo(
                _("Error"),
                message=_("File already exist: ") + os.path.basename(filename),
            )
            return
        if not os.path.exists(filename):
            messagebox.showinfo(
                _("Error"), message=_("File not found: ") + os.path.basename(filename)
            )
            return
        file = open(filename, "r", encoding="utf-8")
        new_id = self.insert("", 0, text=os.path.basename(filename))
        self.files[new_id] = file

    def popup(self, event):
        """open menu to remove item"""
        item = self.identify_row(event.y)
        if item:
            menu = Menu(self, tearoff=0)
            menu.add_command(label=_("Remove"), command=self.delete_item(item))
            menu.post(event.x_root, event.y_root)

    def delete_item(self, item):
        """return a function to remove a file"""

        def delete():
            self.files[item].close()
            self.files.pop(item)
            self.delete(item)

        return delete


class Merge(Frame):
    """Merge GEDCOM widget"""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.warning = warning = Label(
            self,
            font=("a", 7),
            wraplength=INITIAL_SIZE[0] - 80,
            justify="center",
            text=_(
                "Warning: This tool should only be used to merge GEDCOM files from this software. "
                "If you use other GEDCOM files, the result is not guaranteed."
            ),
        )
        self.files_to_merge = FilesToMerge(self)
        self.btn_add_file = Button(self, text=_("Add files"), command=self.add_files)
        buttons = Frame(self, borderwidth=20)
        self.btn_quit = Button(buttons, text=_("Quit"), command=self.quit)
        self.btn_save = Button(buttons, text=_("Merge"), command=self.save)
        warning.pack(fill="x")
        # the list is the one widget that genuinely benefits from a wider
        # window, so it is the one that gets the slack
        self.files_to_merge.pack(fill="both", expand=True, pady=6)
        self.btn_add_file.pack(anchor="w")
        buttons.pack(side="bottom", fill="x")
        self.bind("<Configure>", self._fit_wraplength)

    def _fit_wraplength(self, event):
        """wrap the warning to the width we actually have"""
        if event.width > 1:
            self.warning.config(wraplength=event.width - 20)

    def add_files(self):
        """open file explorer to pick a file"""
        for filename in filedialog.askopenfilenames(
            title=_("Open"),
            defaultextension=".ged",
            filetypes=(("GEDCOM", ".ged"), (_("All files"), "*.*")),
        ):
            self.files_to_merge.add_file(filename)

    def save(self):
        """merge GEDCOM files"""
        if not self.files_to_merge.files:
            messagebox.showinfo(_("Error"), message=_("Please add GEDCOM files"))
            return

        filename = filedialog.asksaveasfilename(
            title=_("Save as"),
            defaultextension=".ged",
            filetypes=(("GEDCOM", ".ged"), (_("All files"), "*.*")),
        )
        tree = Tree()

        indi_counter = 0
        fam_counter = 0

        # read the GEDCOM data
        for file in self.files_to_merge.files.values():
            ged = Gedcom(file, tree)

            # add informations about individuals
            for num in ged.indi:
                fid = ged.indi[num].fid
                if fid not in tree.indi:
                    indi_counter += 1
                    tree.indi[fid] = Indi(tree=tree, num=indi_counter)
                    tree.indi[fid].tree = tree
                    tree.indi[fid].fid = ged.indi[num].fid
                tree.indi[fid].fams_fid |= ged.indi[num].fams_fid
                for famc, pedi in ged.indi[num].famc_fid.items():
                    tree.indi[fid].add_famc(famc, pedi)
                tree.indi[fid].name = ged.indi[num].name
                tree.indi[fid].birthnames = ged.indi[num].birthnames
                tree.indi[fid].nicknames = ged.indi[num].nicknames
                tree.indi[fid].aka = ged.indi[num].aka
                tree.indi[fid].married = ged.indi[num].married
                tree.indi[fid].gender = ged.indi[num].gender
                tree.indi[fid].facts = ged.indi[num].facts
                tree.indi[fid].notes = ged.indi[num].notes
                tree.indi[fid].sources = ged.indi[num].sources
                tree.indi[fid].memories = ged.indi[num].memories
                tree.indi[fid].baptism = ged.indi[num].baptism
                tree.indi[fid].confirmation = ged.indi[num].confirmation
                tree.indi[fid].endowment = ged.indi[num].endowment
                if not (
                    tree.indi[fid].sealing_child and tree.indi[fid].sealing_child.famc
                ):
                    tree.indi[fid].sealing_child = ged.indi[num].sealing_child

            # add informations about families
            for num in ged.fam:
                husb, wife = (ged.fam[num].husb_fid, ged.fam[num].wife_fid)
                if (husb, wife) not in tree.fam:
                    fam_counter += 1
                    tree.fam[(husb, wife)] = Fam(husb, wife, tree, fam_counter)
                    tree.fam[(husb, wife)].tree = tree
                tree.fam[(husb, wife)].chil_fid |= ged.fam[num].chil_fid
                tree.fam[(husb, wife)].fid = ged.fam[num].fid
                tree.fam[(husb, wife)].facts = ged.fam[num].facts
                tree.fam[(husb, wife)].notes = ged.fam[num].notes
                tree.fam[(husb, wife)].sources = ged.fam[num].sources
                tree.fam[(husb, wife)].sealing_spouse = ged.fam[num].sealing_spouse

        # merge notes by text
        tree.notes = sorted(tree.notes, key=lambda x: x.text)
        for i, n in enumerate(tree.notes):
            if i == 0:
                n.num = 1
                continue
            if n.text == tree.notes[i - 1].text:
                n.num = tree.notes[i - 1].num
            else:
                n.num = tree.notes[i - 1].num + 1

        # compute number for family relationships and print GEDCOM file
        tree.reset_num()
        with open(filename, "w", encoding="utf-8") as file:
            tree.print(file)
        messagebox.showinfo(_("Info"), message=_("Files successfully merged"))

    def quit(self):
        """prevent exception on quit during download"""
        super().quit()
        os._exit(1)


class SignIn(Frame):
    """Sign In widget"""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        # older versions kept the password in plaintext in the disk cache
        cache.delete("password")
        self.username = StringVar()
        self.username.set(credentials.get_username() or cache.get("username") or "")
        self.password = StringVar()
        self.password.set(credentials.get_password(self.username.get()) or "")
        label_username = Label(self, text=_("Username:"))
        # sticky="ew" plus a weighted column lets the entry grow with the
        # window; the width is only the starting size
        entry_username = EntryWithMenu(
            self, textvariable=self.username, width=30
        )
        label_password = Label(self, text=_("Password:"))
        entry_password = EntryWithMenu(
            self, show="●", textvariable=self.password, width=30
        )

        self.save_password = IntVar()
        self.save_password.set(cache.get("save_password") or 0)
        check_save_password = Checkbutton(self, text=_("Save Password"), variable=self.save_password, onvalue=1, offvalue=0)

        label_username.grid(row=0, column=0, pady=15, padx=(0, 5), sticky="e")
        entry_username.grid(row=0, column=1, sticky="ew")
        label_password.grid(row=1, column=0, padx=(0, 5), sticky="e")
        entry_password.grid(row=1, column=1, sticky="ew")
        check_save_password.grid(row=2, column=1, pady=5, sticky="w")
        # the label column keeps its natural width, the entry column takes
        # whatever is left over
        self.columnconfigure(1, weight=1)
        entry_username.focus_set()
        entry_username.bind("<Key>", self.enter)
        entry_password.bind("<Key>", self.enter)

    def enter(self, evt):
        """enter event"""
        if evt.keysym in {"Return", "KP_Enter"}:
            self.master.master.start_login()


class StartIndis(Treeview):
    """List of starting individuals"""

    def __init__(self, master, **kwargs):
        super().__init__(
            master, selectmode="extended", height=5, columns=("fid",), **kwargs
        )
        self.heading("#0", text=_("Name"))
        self.column("#0", width=250, minwidth=MIN_COLUMN_WIDTH, stretch=True)
        self.column("fid", width=80, minwidth=MIN_COLUMN_WIDTH)
        self.indis = dict()
        self.heading("fid", text="Id")
        self.bind("<Button-3>", self.popup)

    def add_indi(self, fid):
        """add an individual fid"""
        if not fid:
            return None
        if fid in self.indis.values():
            messagebox.showinfo(_("Error"), message=_("ID already exist"))
            return None
        if not re.match(r"[A-Z0-9]{4}-[A-Z0-9]{3}", fid):
            messagebox.showinfo(
                _("Error"), message=_("Invalid FamilySearch ID: ") + fid
            )
            return None
        fs = self.master.master.master.fs
        data = fs.get_url("/platform/tree/persons/%s" % fid)
        if data and "persons" in data:
            if "names" in data["persons"][0]:
                for name in data["persons"][0]["names"]:
                    if name["preferred"]:
                        self.indis[
                            self.insert(
                                "", 0, text=name["nameForms"][0]["fullText"], values=fid
                            )
                        ] = fid
                        return True
        messagebox.showinfo(_("Error"), message=_("Individual not found"))
        return None

    def popup(self, event):
        """open menu to remove item"""
        item = self.identify_row(event.y)
        if item:
            menu = Menu(self, tearoff=0)
            menu.add_command(label=_("Remove"), command=self.delete_item(item))
            menu.post(event.x_root, event.y_root)

    def delete_item(self, item):
        """return a function to remove a fid"""

        def delete():
            self.indis.pop(item)
            self.delete(item)

        return delete


class Options(Frame):
    """Options form"""

    def __init__(self, master, ordinances=False, **kwargs):
        super().__init__(master, **kwargs)
        self.ancestors = IntVar()
        self.ancestors.set(4)
        self.descendants = IntVar()
        self.spouse_degrees = IntVar()
        self.spouses = IntVar()
        self.ordinances = IntVar()
        self.contributors = IntVar()
        self.sources = IntVar(value=1)
        self.memories = IntVar(value=1)
        self.notes = IntVar(value=1)
        self.media = IntVar()
        self.start_indis = StartIndis(self)
        self.fid = StringVar()
        btn = Frame(self)
        entry_fid = EntryWithMenu(btn, textvariable=self.fid, width=16)
        entry_fid.bind("<Key>", self.enter)
        label_ancestors = Label(self, text=_("Number of generations to ascend"))
        entry_ancestors = EntryWithMenu(self, textvariable=self.ancestors, width=5)
        label_descendants = Label(self, text=_("Number of generations to descend"))
        entry_descendants = EntryWithMenu(self, textvariable=self.descendants, width=5)
        label_spouse_degrees = Label(
            self, text=_("Degrees of relatives to follow out from spouses")
        )
        entry_spouse_degrees = EntryWithMenu(
            self, textvariable=self.spouse_degrees, width=5
        )
        btn_add_indi = Button(
            btn, text=_("Add a FamilySearch ID"), command=self.add_indi
        )
        btn_spouses = Checkbutton(
            self,
            text="\t" + _("Add spouses and couples information"),
            variable=self.spouses,
        )
        btn_ordinances = Checkbutton(
            self, text="\t" + _("Add Temple information"), variable=self.ordinances
        )
        btn_contributors = Checkbutton(
            self,
            text="\t" + _("Add list of contributors in notes"),
            variable=self.contributors,
        )
        btn_sources = Checkbutton(
            self, text="\t" + _("Add sources"), variable=self.sources
        )
        btn_memories = Checkbutton(
            self,
            text="\t" + _("Add memories (photos, documents, audio, stories)"),
            variable=self.memories,
            command=self.memories_toggled,
        )
        self.btn_notes = btn_notes = Checkbutton(
            self,
            text="\t" + _("Add notes attached to each person and couple"),
            variable=self.notes,
        )
        self.btn_media = btn_media = Checkbutton(
            self,
            text="\t" + _("Download attached photos, documents and audio files"),
            variable=self.media,
        )
        # the list of starting individuals is the only widget here that
        # benefits from a wider window, so it is the one that spans and
        # stretches; the form rows below keep their natural width
        self.start_indis.grid(row=0, column=0, columnspan=3, sticky="nsew")
        entry_fid.grid(row=0, column=0, sticky="w")
        btn_add_indi.grid(row=0, column=1, sticky="w")
        btn.grid(row=1, column=0, columnspan=2, sticky="w")
        entry_ancestors.grid(row=2, column=0, sticky="w")
        label_ancestors.grid(row=2, column=1, sticky="w")
        entry_descendants.grid(row=3, column=0, sticky="w")
        label_descendants.grid(row=3, column=1, sticky="w")
        btn_spouses.grid(row=4, column=0, columnspan=2, sticky="w")
        entry_spouse_degrees.grid(row=5, column=0, sticky="w")
        label_spouse_degrees.grid(row=5, column=1, sticky="w")
        if ordinances:
            btn_ordinances.grid(row=6, column=0, columnspan=3, sticky="w")
        btn_contributors.grid(row=7, column=0, columnspan=3, sticky="w")
        btn_sources.grid(row=8, column=0, columnspan=3, sticky="w")
        btn_memories.grid(row=9, column=0, columnspan=3, sticky="w")
        btn_notes.grid(row=10, column=0, columnspan=3, sticky="w")
        btn_media.grid(row=11, column=0, columnspan=3, sticky="w")
        # give the spare width to the list, not to the label column
        self.columnconfigure(2, weight=1)
        self.rowconfigure(0, weight=1)
        entry_ancestors.focus_set()

    def memories_toggled(self):
        """media files come from memories: no memories, nothing to download"""
        if self.memories.get():
            self.btn_media.config(state="normal")
        else:
            self.media.set(0)
            self.btn_media.config(state="disabled")

    def add_indi(self):
        """add a fid"""
        if self.start_indis.add_indi(self.fid.get()):
            self.fid.set("")

    def enter(self, evt):
        """enter event"""
        if evt.keysym in {"Return", "KP_Enter"}:
            self.add_indi()


class Download(Frame):
    """Main widget

    Network work (login, download) runs in a worker thread. The worker never
    touches tkinter directly: every widget update goes through ``self.ui``,
    which queues it for the main thread, and the main thread drains the queue
    from ``update_gui`` while a worker is running.
    """

    def __init__(self, master, **kwargs):
        super().__init__(master, borderwidth=20, **kwargs)
        self.fs = None
        self.tree = None
        self.logfile = None
        self.ui_queue = Queue()
        self.update_needed = False

        # Every message from the session and the tree ends up here first, then
        # fans out to the log panel, to output/download.log, and to the console
        # when the run is started from a terminal.
        self.log_verbose = False
        self.log = Log(stream=None, logfile=None, level=INFO)
        self.log.add_sink(self._log_panel_sink, level=DEBUG)

        # User information
        self.info_tree = False
        self.start_time = None
        # named info_frame, not info: info() is a method
        info = self.info_frame = Frame(self, borderwidth=10)
        # the wrap width is a guess until the window tells us how wide it
        # really is; _fit_wraplength corrects it on every resize
        self.info_label = Label(
            info,
            wraplength=INITIAL_SIZE[0] - 80,
            borderwidth=20,
            justify="center",
            font=("a", 10, "bold"),
        )
        self.info_indis = Label(info)
        self.info_fams = Label(info)
        self.info_sources = Label(info)
        self.info_notes = Label(info)
        self.time = Label(info)
        # the counters are centred as a group, so on a wide window they sit in
        # the middle rather than bunched up on the left
        for row, col, widget in (
            (0, 0, self.info_label),
            (1, 0, self.info_indis),
            (1, 1, self.info_fams),
            (2, 0, self.info_sources),
            (2, 1, self.info_notes),
            (3, 0, self.time),
        ):
            widget.grid(row=row, column=col, columnspan=2 if col == 0 and row in (0, 3) else 1)
        info.bind("<Configure>", self._fit_wraplength)

        self.form = Frame(self)
        self.sign_in = SignIn(self.form)
        self.options = None
        self.title = Label(
            self, text=_("Sign In to FamilySearch"), font=("a", 12, "bold")
        )
        buttons = Frame(self)
        self.btn_quit = Button(buttons, text=_("Quit"), command=self.quit)
        self.btn_valid = Button(buttons, text=_("Sign In"), command=self.start_login)
        self.title.pack()
        # fill="x" so the forms can spread into a wide window; expand is left
        # off so they keep their natural height and the log panel takes the
        # slack instead
        self.sign_in.pack(fill="x")
        self.form.pack(fill="x")
        self.btn_quit.pack(side="left", padx=(0, 40))
        self.btn_valid.pack(side="right", padx=(40, 0))
        info.pack(fill="x")
        buttons.pack(side="bottom", fill="x")
        # the budget panel is only useful once there is a session to measure
        self._build_budget_panel()
        self.budget_panel.pack_forget()
        self._build_call_panel()
        self.call_panel.pack_forget()
        self._build_log_panel()

    # ------------------------------------------------------------------ #
    # request budget
    # ------------------------------------------------------------------ #

    def _build_budget_panel(self):
        """show how much of the FamilySearch processing budget is in use

        FamilySearch throttles on server processing time rather than on request
        count, so when a download goes quiet this is the only way to tell a
        normal slow request from eight threads parked waiting for budget.
        """
        panel = self.budget_panel = Frame(self)

        self.budget_bar = Progressbar(
            panel, mode="determinate", maximum=100, length=200
        )
        self.budget_bar_label = Label(panel, text=_("API budget"))
        self.budget_detail = Label(panel, justify="left", anchor="w")

        self.budget_bar_label.grid(row=0, column=0, sticky="w")
        self.budget_bar.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self.budget_detail.grid(row=1, column=0, columnspan=2, sticky="w")
        self.budget_top_label = Label(panel, text="", anchor="w")

        # the bar takes the slack; the labels keep their natural width
        panel.columnconfigure(1, weight=1)
        self.budget_top_label.grid(row=2, column=0, columnspan=2, sticky="w")
        panel.pack(fill="x", pady=(0, 8))
        return panel

    def _build_call_panel(self):
        """a per-kind table of what each sort of call costs"""
        panel = self.call_panel = Frame(self)
        label = Label(panel, text=_("Calls by cost"), font=("a", 9, "bold"))
        # kind | calls | total ms | avg ms; the kind column takes the slack
        headers = (_("Kind"), _("Calls"), _("Total ms"), _("Avg ms"))
        columns = ("kind", "count", "total", "avg")
        self.call_tree = Treeview(
            panel, columns=columns, show="headings", height=CALL_PANEL_ROWS
        )
        for col, heading, width, anchor in (
            (columns[0], headers[0], 160, "w"),
            (columns[1], headers[1], 50, "e"),
            (columns[2], headers[2], 80, "e"),
            (columns[3], headers[3], 70, "e"),
        ):
            self.call_tree.heading(col, text=heading)
            self.call_tree.column(
                col, width=width, minwidth=40, anchor=anchor, stretch=(col == columns[0])
            )

        panel.columnconfigure(0, weight=1)
        label.grid(row=0, column=0, sticky="w")
        self.call_tree.grid(row=1, column=0, sticky="nsew")
        panel.pack(fill="both", expand=True, pady=(0, 8))
        return panel

    def update_call_stats(self):
        """refresh the per-kind cost table (main thread)"""
        fs = self.fs
        if not fs or not hasattr(fs, "call_stats"):
            return
        rows = fs.call_stats.snapshot(CALL_PANEL_ROWS)
        self.call_tree.delete(*self.call_tree.get_children())
        for row in rows:
            self.call_tree.insert(
                "",
                "end",
                values=(
                    row["kind"],
                    row["count"],
                    "{:,}".format(int(row["processing_ms"])),
                    "{:,}".format(int(row["avg_processing_ms"])),
                ),
            )
        if not rows:
            self.call_tree.insert(
                "", "end", values=(_("no calls yet"), "", "", "")
            )

    def update_budget(self):
        """refresh the budget display (main thread)"""
        fs = self.fs
        if not fs:
            return
        state = fs.budget_state()
        spent = int(state["spent_ms"])
        budget = int(state["budget_ms"])
        self.budget_bar["value"] = state["percent"]
        self.budget_bar_label.config(
            text=_("API budget: %s/%s ms") % ("{:,}".format(spent), "{:,}".format(budget))
        )

        # say what is actually stopping the requests, in the order it matters
        reasons = []
        # ordered by what matters most: a hard pause, then budget starvation,
        # then a budget that a 429 already cut down
        if state["throttled"]:
            reasons.append(
                _("rate limited by FamilySearch, resuming in %.0fs")
                % state["throttle_left"]
            )
        if state["waiting"]:
            reasons.append(
                _("%s request(s) waiting for budget, free again in %.0fs")
                % (state["waiting"], state["unblocks_in"])
            )
        if state["shrunk"]:
            reasons.append(
                _("budget cut to %s ms after a 429")
                % "{:,}".format(int(state["budget_ms"]))
            )
        if reasons:
            self.budget_detail.config(
                text=_("Paused: ") + "; ".join(reasons), foreground=PAUSED_COLOR
            )
        else:
            # nothing is blocking: report what the budget is being spent on,
            # so a slow run still looks like progress
            self.budget_detail.config(
                text=_("%s request(s) in flight, %s ms average cost")
                % (state["inflight"], int(state["avg_cost_ms"])),
                foreground=LABEL_FOREGROUND,
            )
        # name the costliest kind of call, so "it is slow" comes with a why
        rows = getattr(fs, "call_stats", None)
        if rows is not None:
            top = rows.snapshot(1)
            if top:
                self.budget_top_label.config(
                    text=_("Most expensive: %s (%s calls, %s ms)")
                    % (
                        top[0]["kind"],
                        top[0]["count"],
                        "{:,}".format(int(top[0]["processing_ms"])),
                    )
                )

    def show_budget(self, visible):
        """show or hide the budget and call-cost panels (main thread)"""
        for panel in (self.budget_panel, self.call_panel):
            if visible:
                panel.pack(
                    fill="both" if panel is self.call_panel else "x", pady=(0, 8)
                )
            else:
                panel.pack_forget()
        if visible:
            self.update_budget()
            self.update_call_stats()

    # ------------------------------------------------------------------ #
    # log panel
    # ------------------------------------------------------------------ #

    def _build_log_panel(self):
        """a live view of the log, so the user can see what is happening
        instead of having to open output/download.log in an editor
        """
        panel = Frame(self)
        self.log_label = Label(panel, text=_("Log"), font=("a", 9, "bold"))
        body = Frame(panel)
        # no width= here on purpose: the text is meant to take all the width
        # the window offers. A width in characters would freeze it at 60
        # columns and clip every long line.
        self.log_text = Text(
            body, height=9, wrap="none", font=("TkFixedFont", 9), state="disabled"
        )
        # wrap="none" keeps a URL or a path on one line; the horizontal
        # scrollbar is what lets the user read the end of it
        self.log_vbar = Scrollbar(body, orient="vertical", command=self.log_text.yview)
        self.log_hbar = Scrollbar(body, orient="horizontal", command=self.log_text.xview)
        self.log_text.config(
            yscrollcommand=self.log_vbar.set, xscrollcommand=self.log_hbar.set
        )
        buttons = Frame(panel)
        self.btn_clear_log = Button(
            buttons, text=_("Clear log"), command=self.clear_log
        )
        self.btn_save_log = Button(
            buttons, text=_("Save log..."), command=self.save_log
        )
        self.log_verbose_var = IntVar()
        self.check_verbose = Checkbutton(
            buttons,
            text=_("Verbose log"),
            variable=self.log_verbose_var,
            onvalue=1,
            offvalue=0,
            command=self.toggle_verbose_log,
        )

        # the text body takes every pixel the window can spare in both
        # directions; the scrollbars stay their own size
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_vbar.grid(row=0, column=1, sticky="ns")
        self.log_hbar.grid(row=1, column=0, sticky="ew")

        # the panel itself is what stretches inside the Download frame
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self.log_label.grid(row=0, column=0, sticky="w")
        body.grid(row=1, column=0, sticky="nsew")
        self.btn_clear_log.grid(row=0, column=0, sticky="w")
        self.btn_save_log.grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.check_verbose.grid(row=0, column=2, sticky="e")
        buttons.columnconfigure(2, weight=1)
        buttons.grid(row=2, column=0, sticky="ew")
        panel.pack(fill="both", expand=True, pady=(10, 0))

    def _fit_wraplength(self, event):
        """keep the status text wrapped to the width we actually have

        A Label only wraps at its wraplength, so leaving that at a fixed number
        means the text stays in a narrow column in the middle of a wide window.
        """
        width = event.width
        if width > 1:
            self.info_label.config(wraplength=width - 20)

    def _log_panel_sink(self, level, line):
        """Log sink: hand a line to the main thread, which owns the widget"""
        if level < (DEBUG if self.log_verbose else INFO):
            return
        self.ui(self.append_log, line)

    def append_log(self, line):
        """add a line to the log panel (main thread)"""
        self.log_text.config(state="normal")
        self.log_text.insert("end", line + "\n")
        # a long run would otherwise grow the widget without bound
        lines = int(self.log_text.index("end-1c").split(".")[0])
        if lines > LOG_PANEL_LINES:
            self.log_text.delete("1.0", "%s.0" % (lines - LOG_PANEL_LINES))
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def clear_log(self):
        """empty the log panel (main thread)"""
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def save_log(self):
        """write the log panel to a file (main thread)"""
        filename = filedialog.asksaveasfilename(
            title=_("Save log as"),
            initialdir=OUTPUT_DIR,
            initialfile="download.log",
            defaultextension=".log",
            filetypes=(("Log", ".log"), (_("All files"), "*.*")),
        )
        if not filename:
            return
        try:
            with open(filename, "w", encoding="utf-8") as out:
                out.write(self.log_text.get("1.0", "end-1c"))
        except OSError as exc:
            messagebox.showinfo(
                _("Error"), message=_("Unable to write the log: ") + str(exc)
            )

    def toggle_verbose_log(self):
        """show or hide the per-request lines (main thread)"""
        self.log_verbose = bool(self.log_verbose_var.get())
        self.log.info(
            _("Verbose log on: one line per request")
            if self.log_verbose
            else _("Verbose log off")
        )

    # ------------------------------------------------------------------ #
    # thread plumbing
    # ------------------------------------------------------------------ #

    def ui(self, func, *args, **kwargs):
        """run a widget update on the main thread"""
        if current_thread() is main_thread():
            func(*args, **kwargs)
        else:
            self.ui_queue.put((func, args, kwargs))

    def command_in_thread(self, func):
        """return a button command running func in a worker thread; errors are
        shown to the user instead of silently killing the thread
        """

        def worker():
            try:
                func()
            except Exception as exc:  # pylint: disable=broad-except
                self.log.error("%s: %s" % (type(exc).__name__, exc))
                self.log.debug("".join(traceback.format_tb(exc.__traceback__)))
                self.ui(
                    messagebox.showinfo,
                    _("Error"),
                    message="%s: %s" % (type(exc).__name__, exc),
                )
                self.ui(self.btn_valid.config, state="normal")
                self.info("")
            finally:
                self.update_needed = False

        def res():
            if not self.update_needed:
                self.update_needed = True
                self.after(100, self.update_gui)
            Thread(target=worker, daemon=True).start()

        return res

    def update_gui(self):
        """main-thread tick: apply queued widget updates and refresh counters"""
        while True:
            try:
                func, args, kwargs = self.ui_queue.get_nowait()
            except Empty:
                break
            func(*args, **kwargs)
        self.update_info_tree()
        if self.update_needed or not self.ui_queue.empty():
            self.after(100, self.update_gui)

    def info(self, text):
        """tell the user what is happening, and record it in the log"""
        if text:
            self.log.info(text)
        self.ui(self.info_label.config, text=text)

    def update_info_tree(self):
        """update informations"""
        if self.info_tree and self.start_time and self.tree:
            self.info_indis.config(text=_("Individuals: %s") % len(self.tree.indi))
            self.info_fams.config(text=_("Families: %s") % len(self.tree.fam))
            self.info_sources.config(text=_("Sources: %s") % len(self.tree.sources))
            self.info_notes.config(text=_("Notes: %s") % len(self.tree.notes))
            t = round(time.time() - self.start_time)
            minutes = t // 60
            seconds = t % 60
            self.time.config(
                text=_("Elapsed time: %s:%s") % (minutes, str(seconds).zfill(2))
            )
            self.update_budget()
            # the table is cheap to rebuild and only worth refreshing every
            # other tick, or it flickers while the user reads it
            self._calls_tick = getattr(self, "_calls_tick", 0) + 1
            if self._calls_tick % CALL_REFRESH_TICKS == 0:
                self.update_call_stats()

    def quit(self):
        """prevent exception during download"""
        self.update_needed = False
        if self.logfile:
            self.logfile.close()
        super().quit()
        os._exit(1)

    # ------------------------------------------------------------------ #
    # login
    # ------------------------------------------------------------------ #

    def start_login(self):
        """read the sign-in form and log in in a worker thread (main thread)"""
        username = self.sign_in.username.get().strip()
        password = self.sign_in.password.get()
        save_pass = self.sign_in.save_password.get()
        # an empty password is fine if a cached access token is available
        if not username or not (password or credentials.load_token(username)):
            messagebox.showinfo(
                message=_("Please enter your FamilySearch username and password.")
            )
            return
        self.log.info(
            "Sign In pressed for %s (%s)"
            % (
                username,
                "with a password" if password else "with a cached access token",
            )
        )
        self.btn_valid.config(state="disabled")
        self.info(_("Login to FamilySearch..."))
        self.command_in_thread(lambda: self.login(username, password, save_pass))()

    def login(self, username, password, save_pass=0):
        """log in FamilySearch (worker thread)"""
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        self.logfile = open(
            os.path.join(OUTPUT_DIR, "download.log"), "w", encoding="utf-8"
        )
        # from now on every line also lands in output/download.log, whatever
        # the log panel is showing
        self.log.logfile = self.logfile
        self.log.info("Signing in as %s" % username)
        try:
            fs = Session(
                username,
                password or None,
                timeout=1,
                # never fall back to a console prompt from the GUI
                password_prompt=lambda: None,
                log=self.log,
            )
        except LoginError as exc:
            self._login_failed(str(exc))
            return
        if not fs.logged:
            self._login_failed(_("The username or password was incorrect"))
            return
        self.fs = fs
        self.tree = Tree(self.fs)
        cache.delete("lang")
        cache.add("lang", self.fs.lang)
        cache.delete("username")
        cache.add("username", username)

        # keep the password in the system credential store only when checked
        try:
            if save_pass == 1 and password:
                credentials.save_password(username, password)
            elif save_pass != 1:
                credentials.delete_password(username)
        except Exception as exc:  # pylint: disable=broad-except
            self.log.warning("Unable to update stored password: %r" % exc)
        cache.delete("save_password")
        cache.add("save_password", save_pass)

        url = "/service/tree/tree-data/reservations/person/%s/ordinances" % self.fs.fid
        lds_account = (self.fs.get_url(url, {}, no_api=True) or {}).get("status") == "OK"
        self.log.info(
            "LDS account: %s" % ("yes" if lds_account else "no")
        )
        self.ui(self._show_options, lds_account)

    def _login_failed(self, message):
        self.fs = None
        self.log.error(message)
        self.ui(messagebox.showinfo, _("Error"), message=message)
        self.ui(self.btn_valid.config, state="normal")
        self.info("")

    def _show_options(self, lds_account):
        """swap the sign-in form for the options form (main thread)"""
        global _
        _ = self.fs._
        # a session now exists, so the budget is worth showing
        self.show_budget(True)
        self.title.config(text=_("Options"))
        self.options = Options(self.form, lds_account)
        self.info("")
        self.sign_in.destroy()
        self.options.pack()
        self.master.change_lang()
        self.master.relationship.signed_in(self.fs)
        self.btn_valid.config(
            command=self.start_download, state="normal", text=_("Download")
        )
        self.options.start_indis.add_indi(self.fs.fid)

    # ------------------------------------------------------------------ #
    # download
    # ------------------------------------------------------------------ #

    def start_download(self):
        """read the options form and start the download (main thread)"""
        todo = [
            self.options.start_indis.indis[key]
            for key in sorted(self.options.start_indis.indis)
        ]
        if not todo:
            messagebox.showinfo(
                _("Error"), message=_("Please add at least one FamilySearch ID")
            )
            return
        try:
            params = dict(
                todo=todo,
                ancestors=self.options.ancestors.get(),
                descendants=self.options.descendants.get(),
                spouse_degrees=self.options.spouse_degrees.get(),
                spouses=self.options.spouses.get(),
                ordinances=self.options.ordinances.get(),
                contributors=self.options.contributors.get(),
                sources=self.options.sources.get(),
                memories=self.options.memories.get(),
                notes=self.options.notes.get(),
                media=self.options.media.get(),
            )
        except TclError:
            messagebox.showinfo(
                _("Error"), message=_("Generations and degrees must be whole numbers")
            )
            return
        self.start_time = time.time()
        self.options.destroy()
        self.form.destroy()
        self.title.config(text="FamilySearch to GEDCOM")
        self.btn_valid.config(state="disabled")
        self.info_tree = True
        self.show_budget(True)
        self.command_in_thread(lambda: self.download(**params))()

    def download(
        self,
        todo,
        ancestors=4,
        descendants=0,
        spouse_degrees=0,
        spouses=False,
        ordinances=False,
        contributors=False,
        sources=True,
        memories=True,
        notes=True,
        media=False,
    ):
        """download family tree (worker thread)"""
        spouses = spouses or spouse_degrees
        self.tree.get_sources = bool(sources)
        self.tree.get_memories = bool(memories)
        self.tree.get_notes = bool(notes)
        media = media and memories
        self.log.info(
            "Options: %s generations up, %s down, %s spouse degrees, "
            "sources %s, memories %s, notes %s, media %s"
            % (ancestors, descendants, spouse_degrees, sources, memories, notes, media)
        )
        if not notes:
            self.log.info(
                "Per-person and per-couple notes are off, so no note will be "
                "attached to anyone"
            )
        self.info(_("Downloading starting individuals..."))
        self.tree.add_indis(todo)
        # a starting ID may have been merged into another record
        todo = {self.tree.resolve(fid) for fid in todo}
        done = set()
        for i in range(ancestors):
            if not todo:
                break
            done |= todo
            before = len(self.tree.indi)
            self.info(_("Downloading %s. of generations of ancestors...") % (i + 1))
            todo = self.tree.add_parents(todo) - done
            self.log.info(
                "Generation %s of ancestors: %s new, %s individuals in total"
                % (i + 1, len(self.tree.indi) - before, len(self.tree.indi))
            )

        todo = set(self.tree.indi.keys())
        # keep track of blood relatives to tell them apart from spouses later
        lineal = set(todo)
        done = set()
        for i in range(descendants):
            if not todo:
                break
            done |= todo
            before = len(self.tree.indi)
            self.info(_("Downloading %s. of generations of descendants...") % (i + 1))
            todo = self.tree.add_children(todo) - done
            lineal |= todo
            self.log.info(
                "Generation %s of descendants: %s new, %s individuals in total"
                % (i + 1, len(self.tree.indi) - before, len(self.tree.indi))
            )

        if spouses:
            self.info(_("Downloading spouses and marriage information..."))
            todo = set(self.tree.indi.keys())
            self.tree.add_spouses(todo)
            self.log.info("Spouses and marriage information done")

        # relatives of spouses, one degree (parent/child hop) at a time
        if spouse_degrees:
            todo = set(self.tree.indi.keys()) - lineal
            done = set(self.tree.indi.keys())
            for i in range(spouse_degrees):
                if not todo:
                    break
                self.info(
                    _("Downloading %s. of degrees of spouses' relatives...") % (i + 1)
                )
                todo = (self.tree.add_parents(todo) | self.tree.add_children(todo)) - done
                done |= todo
            self.tree.add_spouses(done - lineal)

        jobs = []
        for fid, indi in self.tree.indi.items():
            if notes:
                jobs.append((indi.get_notes,))
            if ordinances:
                jobs.append((self.tree.add_ordinances, fid))
            if contributors:
                jobs.append((indi.get_contributors,))
        for fam in self.tree.fam.values():
            if notes:
                jobs.append((fam.get_notes,))
            if contributors:
                jobs.append((fam.get_contributors,))

        # name only what is actually being fetched, so the line does not
        # promise notes the user just switched off
        what = []
        if notes:
            what.append(_("notes"))
        if ordinances:
            what.append(_("ordinances"))
        if contributors:
            what.append(_("contributors"))
        if what:
            self.info(
                _("Downloading %s...")
                % (
                    " and ".join(what)
                    if len(what) < 3
                    else ", ".join(what[:-1]) + " and " + what[-1]
                )
            )
        else:
            self.info(_("Nothing left to download for each person"))
        self.tree.run_parallel(jobs)

        # attached photos, documents and audio files go to output/media
        if media and self.tree.memories:
            self.info(
                _("Downloading %s photos, documents and audio files...")
                % len(self.tree.memories)
            )
            got = self.tree.download_media(os.path.join(OUTPUT_DIR, "media"))
            if got < len(self.tree.memories):
                self.log.warning(
                    "%s of %s files could not be downloaded"
                    % (len(self.tree.memories) - got, len(self.tree.memories))
                )
                self.ui(
                    messagebox.showinfo,
                    _("Warning"),
                    message=_("%s of %s files could not be downloaded (see the log)")
                    % (len(self.tree.memories) - got, len(self.tree.memories)),
                )

        self.update_budget()
        self.update_call_stats()
        self.tree.reset_num()
        elapsed = int(time.time() - self.start_time) if self.start_time else 0
        self.log.info(
            "Downloaded %s individuals, %s families, %s sources and %s notes "
            "in %s seconds with %s HTTP requests."
            % (
                len(self.tree.indi),
                len(self.tree.fam),
                len(self.tree.sources),
                len(self.tree.notes),
                elapsed,
                self.fs.counter,
            )
        )
        problems = self.log.summary()
        if problems:
            self.log.warning("%s during this run" % problems)
        self.ui(self.btn_valid.config, command=self.save, state="normal", text=_("Save"))
        self.info(_("Success ! Click below to save your GEDCOM file"))

    def save(self):
        """save the GEDCOM file"""
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        filename = filedialog.asksaveasfilename(
            title=_("Save as"),
            initialdir=OUTPUT_DIR,
            initialfile="out.ged",
            defaultextension=".ged",
            filetypes=(("GEDCOM", ".ged"), (_("All files"), "*.*")),
        )
        if not filename:
            return
        with open(filename, "w", encoding="utf-8") as file:
            self.tree.print(file)


class RelationshipFinder(Frame):
    """Find the closest blood relationship between two FamilySearch IDs

    Uses the session signed in on the Download tab. The search runs in a
    worker thread; like Download, the worker never touches tkinter and hands
    every widget update to the main thread through a queue.
    """

    def __init__(self, master, **kwargs):
        super().__init__(master, borderwidth=20, **kwargs)
        self.fs = None
        # a lightweight tree used only to look up parents; it is kept between
        # searches so people already fetched are not fetched again
        self.tree = None
        self.ui_queue = Queue()
        self.running = False
        self.stop_requested = False

        self.fid_a = StringVar()
        self.fid_b = StringVar()
        self.max_generations = IntVar(value=0)

        self.title = Label(
            self, text=_("Find a relationship"), font=("a", 12, "bold")
        )
        self.hint = Label(
            self,
            justify="center",
            text=_("Sign in on the Download GEDCOM tab first."),
        )
        form = Frame(self)
        self.label_a = Label(form, text=_("First person ID:"))
        entry_a = EntryWithMenu(form, textvariable=self.fid_a, width=16)
        self.label_b = Label(form, text=_("Second person ID:"))
        entry_b = EntryWithMenu(form, textvariable=self.fid_b, width=16)
        entry_gen = EntryWithMenu(form, textvariable=self.max_generations, width=5)
        self.label_gen = Label(
            form, text=_("Maximum generations to search (0 = no limit)")
        )
        self.label_a.grid(row=0, column=0, sticky="e", padx=(0, 5), pady=3)
        entry_a.grid(row=0, column=1, sticky="w")
        self.label_b.grid(row=1, column=0, sticky="e", padx=(0, 5), pady=3)
        entry_b.grid(row=1, column=1, sticky="w")
        entry_gen.grid(row=2, column=1, sticky="w", pady=3)
        self.label_gen.grid(row=2, column=2, sticky="w", padx=(5, 0))
        for entry in (entry_a, entry_b, entry_gen):
            entry.bind("<Key>", self.enter)

        buttons = Frame(self)
        self.btn_find = Button(
            buttons, text=_("Find relationship"), command=self.start_search
        )
        self.btn_stop = Button(
            buttons, text=_("Stop"), command=self.stop_search, state="disabled"
        )
        self.btn_export = Button(
            buttons,
            text=_("Export GEDCOM..."),
            command=self.start_export,
            state="disabled",
        )
        self.export_all = IntVar(value=0)
        self.check_export_all = Checkbutton(
            buttons,
            text=_("Include every ancestor found during the search"),
            variable=self.export_all,
        )
        self.btn_find.pack(side="left")
        self.btn_stop.pack(side="left", padx=(6, 0))
        self.btn_export.pack(side="left", padx=(24, 0))
        self.check_export_all.pack(side="left", padx=(6, 0))
        # the last relationship found, for the export: (fid_a, fid_b, rel)
        self.found = None

        self.status = Label(self, justify="left", anchor="w")
        body = Frame(self)
        self.result = Text(
            body, height=12, wrap="word", font=("TkDefaultFont", 10), state="disabled"
        )
        vbar = Scrollbar(body, orient="vertical", command=self.result.yview)
        self.result.config(yscrollcommand=vbar.set)
        self.result.tag_configure("headline", font=("TkDefaultFont", 12, "bold"))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.result.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")

        self.title.pack()
        self.hint.pack(pady=(4, 8))
        form.pack(anchor="w")
        buttons.pack(anchor="w", pady=(8, 4))
        self.status.pack(fill="x")
        body.pack(fill="both", expand=True, pady=(6, 0))

    # ------------------------------------------------------------------ #
    # session
    # ------------------------------------------------------------------ #

    def signed_in(self, fs):
        """called by the Download tab once a session exists (main thread)"""
        self.fs = fs
        self.tree = None
        self.hint.config(
            text=_("Enter two FamilySearch IDs to find how they are related.")
        )
        if fs.fid and not self.fid_a.get():
            self.fid_a.set(fs.fid)

    def change_lang(self):
        self.title.config(text=_("Find a relationship"))
        self.label_a.config(text=_("First person ID:"))
        self.label_b.config(text=_("Second person ID:"))
        self.label_gen.config(text=_("Maximum generations to search (0 = no limit)"))
        self.btn_find.config(text=_("Find relationship"))
        self.btn_stop.config(text=_("Stop"))
        self.btn_export.config(text=_("Export GEDCOM..."))
        self.check_export_all.config(
            text=_("Include every ancestor found during the search")
        )

    # ------------------------------------------------------------------ #
    # thread plumbing
    # ------------------------------------------------------------------ #

    def ui(self, func, *args, **kwargs):
        """run a widget update on the main thread"""
        if current_thread() is main_thread():
            func(*args, **kwargs)
        else:
            self.ui_queue.put((func, args, kwargs))

    def _poll(self):
        # the session logs through the Download tab, whose own queue is only
        # drained while a download runs: drain it here too so the search
        # shows up in the log panel as it happens
        queues = (self.ui_queue, self.master.download.ui_queue)
        for queue in queues:
            while True:
                try:
                    func, args, kwargs = queue.get_nowait()
                except Empty:
                    break
                func(*args, **kwargs)
        if self.running or not self.ui_queue.empty():
            self.after(100, self._poll)

    # ------------------------------------------------------------------ #
    # search
    # ------------------------------------------------------------------ #

    def enter(self, evt):
        if evt.keysym in {"Return", "KP_Enter"}:
            self.start_search()

    def start_search(self):
        """read the form and start the search (main thread)"""
        if self.running:
            return
        if not self.fs:
            messagebox.showinfo(
                _("Error"), message=_("Sign in on the Download GEDCOM tab first.")
            )
            return
        fid_a = self.fid_a.get().strip().upper()
        fid_b = self.fid_b.get().strip().upper()
        for fid in (fid_a, fid_b):
            if not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{3}", fid):
                messagebox.showinfo(
                    _("Error"), message=_("Invalid FamilySearch ID: ") + fid
                )
                return
        try:
            max_generations = max(0, self.max_generations.get())
        except TclError:
            messagebox.showinfo(
                _("Error"), message=_("Generations must be a whole number")
            )
            return

        self.running = True
        self.stop_requested = False
        self.btn_find.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.btn_export.config(state="disabled")
        self.found = None
        self._show_result([])
        self.status.config(text=_("Looking up both people..."))
        Thread(
            target=self._search_worker,
            args=(fid_a, fid_b, max_generations),
            daemon=True,
        ).start()
        self.after(100, self._poll)

    def stop_search(self):
        self.stop_requested = True
        self.status.config(text=_("Stopping..."))

    def _fetch_parents(self, fids):
        """{fid: [(father, mother), ...]} for each fid (worker thread)

        Read from the tree every time rather than cached: when the tree finds
        out someone was merged, it rewrites the links it holds, and a copy
        would keep the old ID. The tree itself never fetches anyone twice.
        """
        self.tree.add_indis(fids)
        res = dict()
        for fid in fids:
            indi = self.tree.indi.get(self.tree.resolve(fid))
            res[fid] = list(indi.parents) if indi else []
        return res

    def _all_parents(self):
        """{fid: [(father, mother), ...]} for everyone fetched so far"""
        return {fid: list(indi.parents) for fid, indi in self.tree.indi.items()}

    def _person_name(self, fid):
        indi = self.tree.indi.get(self.tree.resolve(fid))
        if indi and indi.name:
            name = ("%s %s" % (indi.name.given, indi.name.surname)).strip()
            if name:
                return name
        return _("Unknown")

    def _search_worker(self, fid_a, fid_b, max_generations):
        log = self.fs.log
        try:
            if self.tree is None:
                # only the parent links are needed: skip every extra request
                self.tree = Tree(self.fs)
                self.tree.get_sources = False
                self.tree.get_memories = False
                self.tree.get_notes = False
            self._fetch_parents({fid_a, fid_b})
            # an ID typed in may since have been merged into another record
            fid_a, fid_b = self.tree.resolve(fid_a), self.tree.resolve(fid_b)
            for fid in (fid_a, fid_b):
                if fid not in self.tree.indi:
                    self.ui(
                        messagebox.showinfo,
                        _("Error"),
                        message=_("Individual not found") + ": " + fid,
                    )
                    self.ui(self.status.config, text="")
                    return
            log.info(
                "Searching for a relationship between %s and %s" % (fid_a, fid_b)
            )

            def progress(depths, counts):
                self.ui(
                    self.status.config,
                    text=_(
                        "Searched %s generation(s) above %s and %s above %s "
                        "(%s and %s ancestors)"
                    )
                    % (depths[0], self._person_name(fid_a), depths[1], self._person_name(fid_b),
                       counts[0] - 1, counts[1] - 1),
                )

            started = time.time()
            rel = find_relationship(
                self._fetch_parents,
                fid_a,
                fid_b,
                max_generations,
                progress=progress,
                cancelled=lambda: self.stop_requested,
                resolve=self.tree.resolve,
            )
            elapsed = int(time.time() - started)
            if rel is None:
                limit = (
                    _(" within %s generations") % max_generations
                    if max_generations
                    else ""
                )
                text = _("No blood relationship found%s.") % limit
                log.info(text)
                self.ui(self._show_result, [(text, "headline")])
                self.ui(self.status.config, text=_("Done in %s seconds") % elapsed)
                return

            # fetch the common ancestors' names (they may not have been
            # looked up yet, only seen as someone's parent)
            self.tree.add_indis(set(rel.common) | set(rel.path_a) | set(rel.path_b))
            self.ui(self._show_relationship, fid_a, fid_b, rel)
            self.ui(self.status.config, text=_("Done in %s seconds") % elapsed)
        except SearchCancelled:
            self.ui(self.status.config, text=_("Search stopped"))
        except Exception as exc:  # pylint: disable=broad-except
            log.error("%s: %s" % (type(exc).__name__, exc))
            log.debug("".join(traceback.format_tb(exc.__traceback__)))
            self.ui(
                messagebox.showinfo,
                _("Error"),
                message="%s: %s" % (type(exc).__name__, exc),
            )
            self.ui(self.status.config, text="")
        finally:
            self.running = False
            self.ui(self.btn_find.config, state="normal")
            self.ui(self.btn_stop.config, state="disabled")

    def _show_result(self, chunks):
        """replace the result text with (text, tag) chunks (main thread)"""
        self.result.config(state="normal")
        self.result.delete("1.0", "end")
        for text, tag in chunks:
            self.result.insert("end", text, tag or ())
        self.result.config(state="disabled")

    def _headline(self, fid_a, fid_b, rel):
        """'Ann Lee is Cal Lee's 1st cousin'"""
        if fid_a == fid_b:
            return _("Both IDs are the same person.")
        indi_a = self.tree.indi.get(fid_a)
        relation = describe(
            rel.gen_a, rel.gen_b, indi_a.gender if indi_a else None, rel.half
        )
        return "%s is %s's %s" % (
            self._person_name(fid_a),
            self._person_name(fid_b),
            relation,
        )

    def _show_relationship(self, fid_a, fid_b, rel):
        """describe a found relationship (main thread)"""

        def who(fid):
            return "%s (%s)" % (self._person_name(fid), fid)

        headline = self._headline(fid_a, fid_b, rel)
        self.fs.log.info(headline)
        if fid_a != fid_b:
            self.found = (fid_a, fid_b, rel)
            self.btn_export.config(state="normal")
        chunks = [(headline + "\n\n", "headline")]

        if rel.gen_a and rel.gen_b:
            chunks.append(
                (
                    _("Closest common ancestor(s): %s")
                    % " & ".join(who(f) for f in rel.common)
                    + "\n",
                    None,
                )
            )
        chunks.append(
            (
                _("%s generation(s) up from %s, %s generation(s) up from %s")
                % (rel.gen_a, self._person_name(fid_a), rel.gen_b, self._person_name(fid_b))
                + "\n\n",
                None,
            )
        )
        # A climbs to the common ancestor, then the line goes down to B
        chunks.append((_("Path:") + "\n", None))
        down = list(reversed(rel.path_b))[1:]
        for i, fid in enumerate(rel.path_a + down):
            arrow = ""
            if i:
                arrow = "  ↑ " if i < len(rel.path_a) else "  ↓ "
            marker = "  ★" if fid in rel.common else ""
            chunks.append(("%s%s%s\n" % (arrow, who(fid), marker), None))
        self._show_result(chunks)

    # ------------------------------------------------------------------ #
    # export
    # ------------------------------------------------------------------ #

    def start_export(self):
        """ask where to save, then build the GEDCOM in a worker (main thread)"""
        if self.running or not self.found:
            return
        fid_a, fid_b, rel = self.found
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        filename = filedialog.asksaveasfilename(
            title=_("Save as"),
            initialdir=OUTPUT_DIR,
            initialfile="relationship %s %s.ged" % (fid_a, fid_b),
            defaultextension=".ged",
            filetypes=(("GEDCOM", ".ged"), (_("All files"), "*.*")),
        )
        if not filename:
            return
        self.running = True
        self.stop_requested = False
        for btn in (self.btn_find, self.btn_export):
            btn.config(state="disabled")
        self.status.config(text=_("Downloading the people for the GEDCOM..."))
        Thread(
            target=self._export_worker,
            args=(fid_a, fid_b, rel, bool(self.export_all.get()), filename),
            daemon=True,
        ).start()
        self.after(100, self._poll)

    def build_export_tree(self, fid_a, fid_b, rel, everyone):
        """a full Tree holding both lines, merged at the common ancestors

        Every person is keyed by FamilySearch ID, so a common ancestor reached
        from both sides is one individual, and the common couple is one
        family with a child on each line (worker thread).
        """
        people, trios = export_people(rel, self._all_parents(), everyone)
        # the search may have met some of them under an ID since merged
        r = self.tree.resolve
        people = {r(p) for p in people}
        trios = {(r(f), r(m), r(c)) for f, m, c in trios}
        # a full tree this time (sources, memories, notes), unlike the
        # lightweight one used to search
        tree = Tree(self.fs)
        # FamilySearch can still name someone by an old, merged ID in the
        # links of others (a marriage, a parent): carry over what the search
        # already learnt, so those links land on the right person
        tree.merged.update(self.tree.merged)
        tree.not_found |= self.tree.not_found
        self.fs.log.info(
            "Exporting the relationship between %s and %s: %s individuals"
            % (fid_a, fid_b, len(people))
        )
        tree.add_indis(people)
        # the export tree may find out about more merges while fetching
        r = tree.resolve
        people = {r(p) for p in people}
        trios = {(r(f), r(m), r(c)) for f, m, c in trios}
        missing = people - tree.indi.keys()
        if missing:
            self.fs.log.warning(
                "FamilySearch did not return %s of the people to export "
                "(deleted or not visible to this account): %s"
                % (len(missing), ", ".join(sorted(missing)))
            )
        # Merged people were followed above; anyone still missing was deleted
        # or is not visible. A family must never point at someone who is not
        # in the tree, or the GEDCOM cannot be written: keep the link through
        # whichever parent did come back, and drop it only when neither did.
        for father, mother, child in trios:
            father = father if father in tree.indi else None
            mother = mother if mother in tree.indi else None
            if child in tree.indi and (father or mother):
                tree.add_trio(father, mother, child)

        # marriage details for every couple now in the tree
        marriages = {
            (p1, p2, relfid)
            for indi in tree.indi.values()
            for p1, p2, relfid in indi.spouses
            if (p1, p2) in tree.fam
        }
        tree.run_parallel(
            (tree.fam[(p1, p2)].add_marriage, relfid) for p1, p2, relfid in marriages
        )
        tree.run_parallel(
            [(indi.get_notes,) for indi in tree.indi.values()]
            + [(fam.get_notes,) for fam in tree.fam.values()]
        )

        # say on both people how they are related, so it survives the export
        names = " & ".join(
            "%s (%s)" % (self._person_name(f), f) for f in rel.common
        )
        text = "=== %s ===\n%s\n%s" % (
            _("Relationship"),
            self._headline(fid_a, fid_b, rel),
            _("Closest common ancestor(s): %s") % names,
        )
        note = Note(text, tree)
        for fid in (fid_a, fid_b):
            if fid in tree.indi:
                tree.indi[fid].notes.add(note)
        tree.reset_num()
        return tree

    def _export_worker(self, fid_a, fid_b, rel, everyone, filename):
        log = self.fs.log
        try:
            started = time.time()
            tree = self.build_export_tree(fid_a, fid_b, rel, everyone)
            with open(filename, "w", encoding="utf-8") as file:
                tree.print(file)
            log.info(
                "Saved %s individuals and %s families to %s"
                % (len(tree.indi), len(tree.fam), filename)
            )
            self.ui(
                self.status.config,
                text=_("Saved %s individuals to %s in %s seconds")
                % (len(tree.indi), os.path.basename(filename),
                   int(time.time() - started)),
            )
        except Exception as exc:  # pylint: disable=broad-except
            log.error("%s: %s" % (type(exc).__name__, exc))
            log.debug("".join(traceback.format_tb(exc.__traceback__)))
            self.ui(
                messagebox.showinfo,
                _("Error"),
                message="%s: %s" % (type(exc).__name__, exc),
            )
            self.ui(self.status.config, text="")
        finally:
            self.running = False
            self.ui(self.btn_find.config, state="normal")
            self.ui(self.btn_export.config, state="normal")


class FStoGEDCOM(Notebook):
    """Main notebook"""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.download = Download(self)
        self.merge = Merge(self)
        self.relationship = RelationshipFinder(self)
        self.add(self.download, text=_("Download GEDCOM"))
        self.add(self.merge, text=_("Merge GEDCOMs"))
        self.add(self.relationship, text=_("Find Relationship"))
        # fill the window and grow with it, instead of sitting at the size the
        # widgets happen to ask for
        self.pack(fill="both", expand=True)
        # let the user stretch the window, but not past the point where the
        # forms stop being readable
        master.minsize(*MIN_SIZE)
        master.geometry("%dx%d" % INITIAL_SIZE)

    def change_lang(self):
        """update text with user's language"""
        self.tab(self.index(self.download), text=_("Download GEDCOM"))
        self.tab(self.index(self.merge), text=_("Merge GEDCOMs"))
        self.tab(self.index(self.relationship), text=_("Find Relationship"))
        self.relationship.change_lang()
        self.download.btn_quit.config(text=_("Quit"))
        self.merge.btn_quit.config(text=_("Quit"))
        self.merge.btn_save.config(text=_("Merge"))
        self.merge.btn_add_file.config(text=_("Add files"))
        self.download.btn_clear_log.config(text=_("Clear log"))
        self.download.btn_save_log.config(text=_("Save log..."))
        self.download.check_verbose.config(text=_("Verbose log"))
        self.download.log_label.config(text=_("Log"))
        self.download.budget_bar_label.config(
            text=_("API budget: %s/%s ms") % ("0", "0")
        )
        for col, heading in (
            ("kind", _("Kind")),
            ("count", _("Calls")),
            ("total", _("Total ms")),
            ("avg", _("Avg ms")),
        ):
            self.download.call_tree.heading(col, text=heading)
