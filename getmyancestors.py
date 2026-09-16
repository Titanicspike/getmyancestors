# coding: utf-8

# global imports
from __future__ import print_function
import re
import sys
import time
from urllib.parse import unquote
import getpass
import argparse

# local imports
from classes import credentials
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
        "-v",
        "--verbose",
        action="store_true",
        default=False,
        help="Increase output verbosity [False]",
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

    # username: command line, then environment / .env, then prompt
    if not args.username:
        args.username = credentials.get_username()
    if not args.username:
        args.username = input("Enter FamilySearch username: ")

    # password: command line, then system credential store; otherwise leave it
    # to the session, which only prompts if the cached access token is unusable
    if not args.password:
        args.password = credentials.get_password(args.username)
        if args.password:
            print(
                "Using stored password for %s" % args.username, file=sys.stderr
            )
    if args.save_credentials and not args.password:
        args.password = getpass.getpass("Enter FamilySearch password: ")

    time_count = time.time()

    # Report settings used when getmyancestors is executed
    if args.save_settings and args.outfile.name != "<stdout>":

        def parse_action(act):
            if not args.show_password and act.dest == "password":
                return "******"
            value = getattr(args, act.dest)
            return str(getattr(value, "name", value))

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
            print(
                "Unable to write %s: %s" % (settings_name, repr(exc)), file=sys.stderr
            )

    # initialize a FamilySearch session and a family tree object
    print("Login to FamilySearch...", file=sys.stderr)
    try:
        fs = Session(
            args.username,
            args.password,
            args.client_id,
            args.redirect_uri,
            args.verbose,
            args.logfile,
            args.timeout,
            args.rate_limit,
            use_token_cache=not args.no_token_cache,
            max_threads=args.threads,
            budget_ms=args.budget,
            password_prompt=lambda: getpass.getpass("Enter FamilySearch password: "),
        )
    except LoginError as exc:
        sys.exit(str(exc))
    if not fs.logged:
        sys.exit(2)

    if args.save_credentials:
        credentials.save_username(args.username)
        try:
            credentials.save_password(args.username, fs.password)
        except Exception as exc:
            print(
                "Unable to store the password: %s" % repr(exc), file=sys.stderr
            )
        else:
            print(
                "Username saved to %s; password saved to the system "
                "credential store." % credentials.ENV_FILE,
                file=sys.stderr,
            )
    _ = fs._
    tree = Tree(fs)
    tree.get_sources = not args.no_sources
    tree.get_memories = not args.no_memories
    if args.no_memories and args.media_dir:
        print(
            "WARNING: --media-dir is ignored because --no-memories is set",
            file=sys.stderr,
        )
        args.media_dir = None

    # check LDS account
    if args.get_ordinances:
        test = fs.get_url(
            "/service/tree/tree-data/reservations/person/%s/ordinances" % fs.fid, {}, no_api=True
        )
        if not test or test["status"] != "OK":
            print("Need an LDS account")
            sys.exit(2)

    try:
        # add list of starting individuals to the family tree
        todo = args.individuals if args.individuals else [fs.fid]
        print(_("Downloading starting individuals..."), file=sys.stderr)
        tree.add_indis(todo)

        # download ancestors
        todo = set(tree.indi.keys())
        done = set()
        for i in range(args.ascend):
            if not todo:
                break
            done |= todo
            print(
                _("Downloading %s. of generations of ancestors...") % (i + 1),
                file=sys.stderr,
            )
            todo = tree.add_parents(todo) - done

        # download descendants
        todo = set(tree.indi.keys())
        # keep track of blood relatives to tell them apart from spouses later
        lineal = set(todo)
        done = set()
        for i in range(args.descend):
            if not todo:
                break
            done |= todo
            print(
                _("Downloading %s. of generations of descendants...") % (i + 1),
                file=sys.stderr,
            )
            todo = tree.add_children(todo) - done
            lineal |= todo

        # download spouses
        if args.marriage or args.spouse_degrees:
            print(_("Downloading spouses and marriage information..."), file=sys.stderr)
            todo = set(tree.indi.keys())
            tree.add_spouses(todo)

        # download relatives of spouses, one degree (parent/child hop) at a time
        if args.spouse_degrees:
            todo = set(tree.indi.keys()) - lineal
            done = set(tree.indi.keys())
            for i in range(args.spouse_degrees):
                if not todo:
                    break
                print(
                    _("Downloading %s. of degrees of spouses' relatives...") % (i + 1),
                    file=sys.stderr,
                )
                todo = (tree.add_parents(todo) | tree.add_children(todo)) - done
                done |= todo
            # add marriage information for the newly added individuals
            tree.add_spouses(done - lineal)

        # download ordinances, notes and contributors
        jobs = []
        for fid, indi in tree.indi.items():
            jobs.append((indi.get_notes,))
            if args.get_ordinances:
                jobs.append((tree.add_ordinances, fid))
            if args.get_contributors:
                jobs.append((indi.get_contributors,))
        for fam in tree.fam.values():
            jobs.append((fam.get_notes,))
            if args.get_contributors:
                jobs.append((fam.get_contributors,))

        print(
            _("Downloading notes")
            + (
                (("," if args.get_contributors else _(" and")) + _(" ordinances"))
                if args.get_ordinances
                else ""
            )
            + (_(" and contributors") if args.get_contributors else "")
            + "...",
            file=sys.stderr,
        )
        tree.run_parallel(jobs)

        # download attached photos, documents and audio files
        if args.media_dir and tree.memories:
            print(
                _("Downloading %s photos, documents and audio files...")
                % len(tree.memories),
                file=sys.stderr,
            )
            got = tree.download_media(args.media_dir)
            if got < len(tree.memories):
                print(
                    "WARNING: %s of %s files could not be downloaded (see log)"
                    % (len(tree.memories) - got, len(tree.memories)),
                    file=sys.stderr,
                )

    finally:
        # compute number for family relationships and print GEDCOM file
        tree.reset_num()
        tree.print(args.outfile)
        print(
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
            ),
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
