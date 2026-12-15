# coding: utf-8

# global imports
from __future__ import print_function
import re
import sys
import time
import traceback
import getpass
import argparse

# local imports
from classes import credentials
from classes.logs import Log, LEVEL_NAMES
from classes.tree import Tree
from classes.session import (
    Session,
    LoginError,
    DEFAULT_RATE_LIMIT,
    DEFAULT_MAX_THREADS,
    DEFAULT_BUDGET_MS,
)



def main():
    parser = argparse.ArgumentParser(
        description="Retrieve GEDCOM data from FamilySearch Tree (4 Jul 2016)",
        add_help=False,
        usage="getmyancestors [-u username] [-p password] [options]",
    )
    parser.add_argument(
        "-u",
        "--username",
        metavar="<STR>",
        type=str,
        help="FamilySearch username [FS_USERNAME from the environment or .env]",
    )
    parser.add_argument(
        "-p",
        "--password",
        metavar="<STR>",
        type=str,
        help="FamilySearch password [looked up in the system credential store, "
        "then prompted for if needed]",
    )
    parser.add_argument(
        "--save-credentials",
        action="store_true",
        default=False,
        help="After a successful login, store the username in .env and the "
        "password in the system credential store [False]",
    )
    parser.add_argument(
        "--forget-credentials",
        action="store_true",
        default=False,
        help="Delete the stored username, password and cached access token, "
        "then exit",
    )
    parser.add_argument(
        "--no-token-cache",
        action="store_true",
        default=False,
        help="Do not reuse or store the FamilySearch access token between runs "
        "[False]",
    )
    parser.add_argument(
        "-i",
        "--individuals",
        metavar="<STR>",
        nargs="+",
        type=str,
        help="List of individual FamilySearch IDs for whom to retrieve ancestors",
    )
    parser.add_argument(
        "-a",
        "--ascend",
        metavar="<INT>",
        type=int,
        default=4,
        help="Number of generations to ascend [4]",
    )
    parser.add_argument(
        "-d",
        "--descend",
        metavar="<INT>",
        type=int,
        default=0,
        help="Number of generations to descend [0]",
    )
    parser.add_argument(
        "-m",
        "--marriage",
        action="store_true",
        default=False,
        help="Add spouses and couples information [False]",
    )
    parser.add_argument(
        "-s",
        "--spouse-degrees",
        metavar="<INT>",
        type=int,
        default=0,
        help="Number of degrees (parent/child hops) to download out from spouses "
        "of relatives (implies -m) [0]",
    )
    parser.add_argument(
        "-r",
        "--get-contributors",
        action="store_true",
        default=False,
        help="Add list of contributors in notes [False]",
    )
    parser.add_argument(
        "-c",
        "--get_ordinances",
        action="store_true",
        default=False,
        help="Add LDS ordinances (need LDS account) [False]",
    )
    parser.add_argument(
        "--media-dir",
        metavar="<DIR>",
        type=str,
        default=None,
        help="Download attached photos, documents and audio files into this "
        "folder and reference them from the GEDCOM [off]",
    )
    parser.add_argument(
        "--no-sources",
        action="store_true",
        default=False,
        help="Do not download or save sources [False]",
    )
    parser.add_argument(
        "--no-memories",
        action="store_true",
        default=False,
        help="Do not download or save memories: photos, documents, audio and "
        "text stories [False]",
    )
    parser.add_argument(
        "--no-notes",
        action="store_true",
        default=False,
        help="Do not download the notes attached to each person and each "
        "couple. Those are one request per person, so this is by far the "
        "biggest saving available on a deep tree. Life sketches, memory "
        "stories and contributors are separate features and are kept. [False]",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Log every request to the console; repeat for raw response "
        "details [-v is INFO, -vv is DEBUG and per-response TRACE]",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="count",
        default=0,
        help="Log less to the console: warnings only, then errors only. "
        "The log file keeps every message whatever this is set to.",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        metavar="<INT>",
        type=int,
        default=60,
        help="Timeout in seconds [60]",
    )
    parser.add_argument(
        "--budget",
        metavar="<INT>",
        type=int,
        default=DEFAULT_BUDGET_MS,
        help="FamilySearch server processing time to use per minute, in ms "
        "(FamilySearch throttles on this; their example limit is 18000) [%s]"
        % DEFAULT_BUDGET_MS,
    )
    parser.add_argument(
        "--rate-limit",
        metavar="<INT>",
        type=int,
        default=DEFAULT_RATE_LIMIT,
        help="Hard ceiling on requests per second, all threads [%s]" % DEFAULT_RATE_LIMIT,
    )
    parser.add_argument(
        "--threads",
        metavar="<INT>",
        type=int,
        default=DEFAULT_MAX_THREADS,
        help="Max concurrent requests [%s]" % DEFAULT_MAX_THREADS,
    )
    parser.add_argument(
        "--show-password",
        action="store_true",
        default=False,
        help="Show password in .settings file [False]",
    )
    parser.add_argument(
        "--save-settings",
        action="store_true",
        default=False,
        help="Save settings into file [False]",
    )
    parser.add_argument(
        "-o",
        "--outfile",
        metavar="<FILE>",
        type=argparse.FileType("w", encoding="UTF-8"),
        default=sys.stdout,
        help="output GEDCOM file [stdout]",
    )
    parser.add_argument(
        "-l",
        "--logfile",
        metavar="<FILE>",
        type=argparse.FileType("w", encoding="UTF-8"),
        default=False,
        help="output log file [stderr]",
    )
    parser.add_argument(
        "--client_id", metavar="<STR>", type=str, help="Use Specific Client ID"
    )
    parser.add_argument(
        "--redirect_uri", metavar="<STR>", type=str, help="Use Specific Redirect Uri"
    )

    # extract arguments from the command line
    try:
        parser.error = parser.exit
        args = parser.parse_args()
    except SystemExit:
        parser.print_help(file=sys.stderr)
        sys.exit(2)
    if args.individuals:
        for fid in args.individuals:
            if not re.match(r"[A-Z0-9]{4}-[A-Z0-9]{3}", fid):
                sys.exit("Invalid FamilySearch ID: " + fid)

    if args.forget_credentials:
        username = args.username or credentials.get_username()
        credentials.forget(username)
        print("Stored FamilySearch credentials removed.", file=sys.stderr)
        sys.exit(0)

    # one log for the whole run: the GEDCOM goes to stdout, so every message
    # goes to stderr and to the log file, whatever the console verbosity
    log = Log(stream=sys.stderr, logfile=args.logfile or None)
    level = log.set_verbosity(args.verbose, args.quiet)
    log.info("Console verbosity: %s" % LEVEL_NAMES[level])
    if args.logfile:
        log.info("Logging everything to %s" % args.logfile.name)

    # username: command line, then environment / .env, then prompt
    if not args.username:
        args.username = credentials.get_username()
        if args.username:
            log.info("Using the username from the environment or .env")
    if not args.username:
        args.username = input("Enter FamilySearch username: ")

    # password: command line, then system credential store; otherwise leave it
    # to the session, which only prompts if the cached access token is unusable
    if not args.password:
        args.password = credentials.get_password(args.username)
        if args.password:
            log.info("Using the stored password for %s" % args.username)
    if args.save_credentials and not args.password:
        args.password = getpass.getpass("Enter FamilySearch password: ")
    if args.no_token_cache:
        log.info("Not reusing or storing the access token")

    time_count = time.time()

    def parse_action(act):
        """the value of an argument, as it should be shown to a user"""
        if not args.show_password and act.dest == "password":
            return "******"
        value = getattr(args, act.dest)
        return str(getattr(value, "name", value))

    # Report settings used when getmyancestors is executed
    if args.save_settings and args.outfile.name != "<stdout>":
        formatting = "{:74}{:\t>1}\n"
        settings_name = args.outfile.name.split(".")[0] + ".settings"
        try:
            with open(settings_name, "w") as settings_file:
                settings_file.write(
                    formatting.format("time stamp: ", time.strftime("%X %x %Z"))
                )
                for action in parser._actions:
                    settings_file.write(
                        formatting.format(
                            action.option_strings[-1], parse_action(action)
                        )
                    )
        except OSError as exc:
            log.warning("Unable to write %s: %s" % (settings_name, repr(exc)))
    # the same settings, in the log, for reproducing a run that misbehaved
    for action in parser._actions:
        if action.dest == "password":
            continue
        log.debug(
            "setting %s = %s"
            % (action.option_strings[-1], parse_action(action))
        )

    # initialize a FamilySearch session and a family tree object
    log.info(
        "Logging in to FamilySearch: %s threads, %s requests/s, %s ms of "
        "processing per %ss"
        % (args.threads, args.rate_limit, args.budget, 60)
    )
    try:
        fs = Session(
            args.username,
            args.password,
            args.client_id,
            args.redirect_uri,
            timeout=args.timeout,
            rate_limit=args.rate_limit,
            use_token_cache=not args.no_token_cache,
            max_threads=args.threads,
            budget_ms=args.budget,
            password_prompt=lambda: getpass.getpass("Enter FamilySearch password: "),
            log=log,
        )
    except LoginError as exc:
        log.error(str(exc))
        sys.exit(1)
    if not fs.logged:
        log.error("Login failed")
        sys.exit(2)

    if args.save_credentials:
        credentials.save_username(args.username)
        try:
            credentials.save_password(args.username, fs.password)
        except Exception as exc:
            log.warning("Unable to store the password: %s" % repr(exc))
        else:
            log.info(
                "Username saved to %s; password saved to the system "
                "credential store." % credentials.ENV_FILE
            )
    _ = fs._
    tree = Tree(fs)
    tree.get_sources = not args.no_sources
    tree.get_memories = not args.no_memories
    tree.get_notes = not args.no_notes
    if args.no_notes:
        # say it out loud: this is the option that changes the run's length the
        # most, and it is easy to forget it was on when reading the output
        log.info(
            "Per-person and per-couple notes are off (--no-notes), so no note "
            "will be attached to anyone"
        )
    if args.no_memories and args.media_dir:
        log.warning("--media-dir is ignored because --no-memories is set")
        args.media_dir = None

    # check LDS account
    if args.get_ordinances:
        test = fs.get_url(
            "/service/tree/tree-data/reservations/person/%s/ordinances" % fs.fid, {}, no_api=True
        )
        if not test or test["status"] != "OK":
            log.error("Need an LDS account")
            sys.exit(2)

    def phase(title, before, after):
        """log what a phase produced: how many individuals it added, and how
        many the tree holds now
        """
        added = len(after) - before
        log.info(
            "%s: %s new, %s individuals in total"
            % (title, added, len(after))
        )

    try:
        # add list of starting individuals to the family tree
        todo = args.individuals if args.individuals else [fs.fid]
        log.info(_("Downloading starting individuals..."))
        tree.add_indis(todo)

        # download ancestors
        todo = set(tree.indi.keys())
        done = set()
        for i in range(args.ascend):
            if not todo:
                break
            done |= todo
            before = len(tree.indi)
            todo = tree.add_parents(todo) - done
            phase(
                _("Generation %s of ancestors") % (i + 1),
                before,
                tree.indi,
            )

        # download descendants
        todo = set(tree.indi.keys())
        # keep track of blood relatives to tell them apart from spouses later
        lineal = set(todo)
        done = set()
        for i in range(args.descend):
            if not todo:
                break
            done |= todo
            before = len(tree.indi)
            todo = tree.add_children(todo) - done
            lineal |= todo
            phase(
                _("Generation %s of descendants") % (i + 1),
                before,
                tree.indi,
            )

        # download spouses
        if args.marriage or args.spouse_degrees:
            log.info(_("Downloading spouses and marriage information..."))
            before = len(tree.indi)
            todo = set(tree.indi.keys())
            tree.add_spouses(todo)
            phase(_("Spouses and marriage information"), before, tree.indi)

        # download relatives of spouses, one degree (parent/child hop) at a time
        if args.spouse_degrees:
            todo = set(tree.indi.keys()) - lineal
            done = set(tree.indi.keys())
            for i in range(args.spouse_degrees):
                if not todo:
                    break
                before = len(tree.indi)
                todo = (tree.add_parents(todo) | tree.add_children(todo)) - done
                done |= todo
                phase(
                    _("Degree %s of spouses' relatives") % (i + 1),
                    before,
                    tree.indi,
                )
            # add marriage information for the newly added individuals
            before = len(tree.indi)
            tree.add_spouses(done - lineal)
            phase(_("Spouses of relatives"), before, tree.indi)

        # download ordinances, notes and contributors
        jobs = []
        for fid, indi in tree.indi.items():
            if not args.no_notes:
                jobs.append((indi.get_notes,))
            if args.get_ordinances:
                jobs.append((tree.add_ordinances, fid))
            if args.get_contributors:
                jobs.append((indi.get_contributors,))
        for fam in tree.fam.values():
            if not args.no_notes:
                jobs.append((fam.get_notes,))
            if args.get_contributors:
                jobs.append((fam.get_contributors,))

        # name only what is actually being fetched, so the line does not
        # promise notes that --no-notes just turned off
        what = []
        if not args.no_notes:
            what.append(_("notes"))
        if args.get_ordinances:
            what.append(_("ordinances"))
        if args.get_contributors:
            what.append(_("contributors"))
        if what:
            log.info(
                _("Downloading %s...")
                % (" and ".join(what) if len(what) < 3 else ", ".join(what[:-1]) + " and " + what[-1])
            )
        else:
            log.info(_("Nothing left to download for each person"))
        tree.run_parallel(jobs)

        # download attached photos, documents and audio files
        if args.media_dir and tree.memories:
            log.info(
                _("Downloading %s photos, documents and audio files...")
                % len(tree.memories)
            )
            got = tree.download_media(args.media_dir)
            if got < len(tree.memories):
                log.warning(
                    "%s of %s files could not be downloaded (see the log for why)"
                    % (len(tree.memories) - got, len(tree.memories))
                )

    except Exception as exc:  # pylint: disable=broad-except
        # report it like a person, not like a stack trace, but keep the trace
        # for whoever turns on -vv
        log.debug(traceback.format_exc())
        log.error("%s: %s" % (type(exc).__name__, exc))
        raise SystemExit(1) from None
    finally:
        # compute number for family relationships and print GEDCOM file
        tree.reset_num()
        tree.print(args.outfile)
        log.info(
            _(
                "Downloaded %s individuals, %s families, %s sources and %s notes "
                "in %s seconds with %s HTTP requests."
            )
            % (
                str(len(tree.indi)),
                str(len(tree.fam)),
                str(len(tree.sources)),
                str(len(tree.notes)),
                str(round(time.time() - time_count)),
                str(fs.counter),
            )
        )
        problems = log.summary()
        if problems:
            log.warning("%s during this run" % problems)
        # which calls actually ate the budget: the most useful thing to know
        # when a run is slow
        stats = fs.call_stats.summary(5)
        if stats:
            log.info("Calls by cost (server processing time):")
            for line in stats.splitlines():
                log.info("  " + line)


if __name__ == "__main__":
    main()
