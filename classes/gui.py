# fstogedcom classes and functions
import os
import re
import time
import tempfile
from threading import Thread, current_thread, main_thread
from queue import Queue, Empty
from diskcache import Cache

from tkinter import (
    StringVar,
    IntVar,
    filedialog,
    messagebox,
    Menu,
    TclError,
)
from tkinter.ttk import Frame, Label, Entry, Button, Checkbutton, Treeview, Notebook

from classes import credentials
from classes.tree import Indi, Fam, Tree
from classes.gedcom import Gedcom
from classes.session import Session, LoginError
from classes.translation import translations

tmp_dir = os.path.join(tempfile.gettempdir(), "fstogedcom")
cache = Cache(tmp_dir)
lang = cache.get("lang")

# GEDCOM files and logs go in output/ next to the scripts
OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output"
)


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
        self.column("#0", width=300)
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
        warning = Label(
            self,
            font=("a", 7),
            wraplength=300,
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
        warning.pack()
        self.files_to_merge.pack()
        self.btn_add_file.pack()
        self.btn_quit.pack(side="left", padx=(0, 40))
        self.btn_save.pack(side="right", padx=(40, 0))
        buttons.pack(side="bottom")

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
        entry_username = EntryWithMenu(self, textvariable=self.username, width=30)
        label_password = Label(self, text=_("Password:"))
        entry_password = EntryWithMenu(
            self, show="●", textvariable=self.password, width=30
        )

        self.save_password = IntVar()
        self.save_password.set(cache.get("save_password") or 0)
        check_save_password = Checkbutton(self, text=_("Save Password"), variable=self.save_password, onvalue=1, offvalue=0)

        label_username.grid(row=0, column=0, pady=15, padx=(0, 5))
        entry_username.grid(row=0, column=1)
        label_password.grid(row=1, column=0, padx=(0, 5))
        entry_password.grid(row=1, column=1)
        check_save_password.grid(row=2, column=1, pady=5)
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
        self.column("#0", width=250)
        self.column("fid", width=80)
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
        self.btn_media = btn_media = Checkbutton(
            self,
            text="\t" + _("Download attached photos, documents and audio files"),
            variable=self.media,
        )
        self.start_indis.grid(row=0, column=0, columnspan=3)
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
        btn_media.grid(row=10, column=0, columnspan=3, sticky="w")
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

        # User information
        self.info_tree = False
        self.start_time = None
        info = Frame(self, borderwidth=10)
        self.info_label = Label(
            info,
            wraplength=350,
            borderwidth=20,
            justify="center",
            font=("a", 10, "bold"),
        )
        self.info_indis = Label(info)
        self.info_fams = Label(info)
        self.info_sources = Label(info)
        self.info_notes = Label(info)
        self.time = Label(info)
        self.info_label.grid(row=0, column=0, columnspan=2)
        self.info_indis.grid(row=1, column=0)
        self.info_fams.grid(row=1, column=1)
        self.info_sources.grid(row=2, column=0)
        self.info_notes.grid(row=2, column=1)
        self.time.grid(row=3, column=0, columnspan=2)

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
        self.sign_in.pack()
        self.form.pack()
        self.btn_quit.pack(side="left", padx=(0, 40))
        self.btn_valid.pack(side="right", padx=(40, 0))
        info.pack()
        buttons.pack(side="bottom")
        self.pack()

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
                if self.fs:
                    self.fs.write_log("ERROR: %r" % exc)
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
        """display informations (safe from any thread)"""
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
        self.btn_valid.config(state="disabled")
        self.info(_("Login to FamilySearch..."))
        self.command_in_thread(lambda: self.login(username, password, save_pass))()

    def login(self, username, password, save_pass=0):
        """log in FamilySearch (worker thread)"""
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        self.logfile = open(
            os.path.join(OUTPUT_DIR, "download.log"), "w", encoding="utf-8"
        )
        try:
            fs = Session(
                username,
                password or None,
                verbose=True,
                logfile=self.logfile,
                timeout=1,
                # never fall back to a console prompt from the GUI
                password_prompt=lambda: None,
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
            self.fs.write_log("Unable to update stored password: %r" % exc)
        cache.delete("save_password")
        cache.add("save_password", save_pass)

        url = "/service/tree/tree-data/reservations/person/%s/ordinances" % self.fs.fid
        lds_account = (self.fs.get_url(url, {}, no_api=True) or {}).get("status") == "OK"
        self.ui(self._show_options, lds_account)

    def _login_failed(self, message):
        self.fs = None
        self.ui(messagebox.showinfo, _("Error"), message=message)
        self.ui(self.btn_valid.config, state="normal")
        self.info("")

    def _show_options(self, lds_account):
        """swap the sign-in form for the options form (main thread)"""
        global _
        _ = self.fs._
        self.title.config(text=_("Options"))
        self.options = Options(self.form, lds_account)
        self.info("")
        self.sign_in.destroy()
        self.options.pack()
        self.master.change_lang()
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
        media=False,
    ):
        """download family tree (worker thread)"""
        spouses = spouses or spouse_degrees
        self.tree.get_sources = bool(sources)
        self.tree.get_memories = bool(memories)
        media = media and memories
        self.info(_("Downloading starting individuals..."))
        self.tree.add_indis(todo)
        todo = set(todo)
        done = set()
        for i in range(ancestors):
            if not todo:
                break
            done |= todo
            self.info(_("Downloading %s. of generations of ancestors...") % (i + 1))
            todo = self.tree.add_parents(todo) - done

        todo = set(self.tree.indi.keys())
        # keep track of blood relatives to tell them apart from spouses later
        lineal = set(todo)
        done = set()
        for i in range(descendants):
            if not todo:
                break
            done |= todo
            self.info(_("Downloading %s. of generations of descendants...") % (i + 1))
            todo = self.tree.add_children(todo) - done
            lineal |= todo

        if spouses:
            self.info(_("Downloading spouses and marriage information..."))
            todo = set(self.tree.indi.keys())
            self.tree.add_spouses(todo)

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
            jobs.append((indi.get_notes,))
            if ordinances:
                jobs.append((self.tree.add_ordinances, fid))
            if contributors:
                jobs.append((indi.get_contributors,))
        for fam in self.tree.fam.values():
            jobs.append((fam.get_notes,))
            if contributors:
                jobs.append((fam.get_contributors,))

        self.info(
            _("Downloading notes")
            + (
                (("," if contributors else _(" and")) + _(" ordinances"))
                if ordinances
                else ""
            )
            + (_(" and contributors") if contributors else "")
            + "..."
        )
        self.tree.run_parallel(jobs)

        # attached photos, documents and audio files go to output/media
        if media and self.tree.memories:
            self.info(
                _("Downloading %s photos, documents and audio files...")
                % len(self.tree.memories)
            )
            got = self.tree.download_media(os.path.join(OUTPUT_DIR, "media"))
            if got < len(self.tree.memories):
                self.ui(
                    messagebox.showinfo,
                    _("Warning"),
                    message=_("%s of %s files could not be downloaded (see download.log)")
                    % (len(self.tree.memories) - got, len(self.tree.memories)),
                )

        self.tree.reset_num()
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


class FStoGEDCOM(Notebook):
    """Main notebook"""

    def __init__(self, master, **kwargs):
        super().__init__(master, width=400, **kwargs)
        self.download = Download(self)
        self.merge = Merge(self)
        self.add(self.download, text=_("Download GEDCOM"))
        self.add(self.merge, text=_("Merge GEDCOMs"))
        self.pack()

    def change_lang(self):
        """update text with user's language"""
        self.tab(self.index(self.download), text=_("Download GEDCOM"))
        self.tab(self.index(self.merge), text=_("Merge GEDCOMs"))
        self.download.btn_quit.config(text=_("Quit"))
        self.merge.btn_quit.config(text=_("Quit"))
        self.merge.btn_save.config(text=_("Merge"))
        self.merge.btn_add_file.config(text=_("Add files"))
