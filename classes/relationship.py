"""Find the closest blood relationship between two people

The search climbs both people's ancestry at the same time and stops as soon
as no undiscovered common ancestor could give a closer relationship than the
best one already found, so close relatives are found after a few generations
even when no generation limit is set.

The search itself knows nothing about FamilySearch: it is given a
``fetch_parents`` callback, which keeps it testable without a network.
"""


class SearchCancelled(Exception):
    """raised when the caller asks the search to stop"""


class Relationship:
    """the result of a successful search

    :param gen_a: generations from person A up to the common ancestor(s)
    :param gen_b: generations from person B up to the common ancestor(s)
    :param common: the common ancestors at that distance (one or two)
    :param path_a: fids from A up to the first common ancestor, inclusive
    :param path_b: fids from B up to the first common ancestor, inclusive
    :param half: True when the two share only one parent at the top
    :param searched: every fid either side reached during the search
    """

    def __init__(self, gen_a, gen_b, common, path_a, path_b, half, searched=()):
        self.gen_a = gen_a
        self.gen_b = gen_b
        self.common = common
        self.path_a = path_a
        self.path_b = path_b
        self.half = half
        self.searched = set(searched)


def _path(side, top):
    """fids from the starting person up to top, using the child links"""
    chain = [top]
    while side[chain[-1]][1] is not None:
        chain.append(side[chain[-1]][1])
    chain.reverse()
    return chain


def find_relationship(
    fetch_parents,
    fid_a,
    fid_b,
    max_generations=0,
    progress=None,
    cancelled=None,
    resolve=None,
):
    """search the ancestors of fid_a and fid_b for the closest common ancestor

    :param fetch_parents: callable(set of fids) -> {fid: [(father, mother), ...]}
    :param max_generations: how far up each side may go; 0 means no limit
    :param progress: optional callable(generations, ancestor counts), each a
        pair (A side, B side), called after every generation
    :param cancelled: optional callable returning True to stop the search
    :param resolve: optional callable(fid) -> the fid that person is now kept
        under. A parent can be seen under an old ID before fetching them shows
        it was merged into another record; without this, one person could sit
        under two IDs and a common ancestor be missed.
    :return: a Relationship, or None if no common ancestor was found
    """
    # per side: fid -> (generation, the child it was reached from)
    sides = ({fid_a: (0, None)}, {fid_b: (0, None)})
    frontiers = [{fid_a}, {fid_b}]
    depths = [0, 0]
    # every couple seen, used afterwards to tell full from half relationships
    couples = dict()

    def best_pair():
        """the closest (gen A, gen B) among the common ancestors found so far"""
        common = sides[0].keys() & sides[1].keys()
        if not common:
            return None
        return min(
            ((sides[0][f][0], sides[1][f][0]) for f in common),
            key=lambda g: (g[0] + g[1], max(g)),
        )

    def canonicalise():
        """re-key everyone seen under an ID since merged into another"""
        for i in (0, 1):
            side = sides[i]
            renamed = {f: resolve(f) for f in side if resolve(f) != f}
            if not renamed:
                continue
            for old, new in renamed.items():
                entry = side.pop(old)
                if new not in side or side[new][0] > entry[0]:
                    side[new] = entry
            for f, (gen, child) in side.items():
                if child in renamed:
                    side[f] = (gen, renamed[child])
            # the frontier is everyone at the current depth: a survivor met
            # closer than that has already been climbed from
            frontiers[i] = {
                resolve(f)
                for f in frontiers[i]
                if side[resolve(f)][0] == depths[i]
            }

    def can_grow(i):
        return frontiers[i] and (not max_generations or depths[i] < max_generations)

    def bounds():
        """lowest gen A + gen B any not-yet-found common ancestor could have,
        per side that would have to climb further to find it
        """
        res = {}
        for i in (0, 1):
            if not can_grow(i):
                continue
            # anything this side finds next is at least one generation further
            # up than it has been. On the other side it is either already
            # known (and not yet common) or, if that side can still climb,
            # beyond its current depth; known ones are never deeper than that.
            known = [g for f, (g, _) in sides[1 - i].items() if f not in sides[i]]
            if known:
                res[i] = depths[i] + 1 + min(known)
            elif can_grow(1 - i):
                res[i] = depths[i] + 1 + depths[1 - i] + 1
        return res

    while True:
        if cancelled and cancelled():
            raise SearchCancelled()
        best = best_pair()
        todo = bounds()
        if best is not None:
            todo = {i: low for i, low in todo.items() if low < sum(best)}
        if not todo:
            break
        # climb the side holding the search back; on a tie, the cheaper one
        i = min(todo, key=lambda i: (todo[i], len(frontiers[i])))
        parents = fetch_parents(frontiers[i])
        if resolve:
            merged = dict()
            for child, cs in parents.items():
                merged.setdefault(resolve(child), []).extend(
                    (resolve(f), resolve(m)) for f, m in cs
                )
            parents = merged
            canonicalise()
        side = sides[i]
        found = set()
        for child in frontiers[i]:
            for couple in parents.get(child, ()):
                couples.setdefault(child, set()).add(couple)
                for parent in couple:
                    if parent and parent not in side:
                        side[parent] = (depths[i] + 1, child)
                        found.add(parent)
        frontiers[i] = found
        depths[i] += 1
        if progress:
            progress(tuple(depths), (len(sides[0]), len(sides[1])))

    best = best_pair()
    if best is None:
        return None
    common = sorted(
        f
        for f in sides[0].keys() & sides[1].keys()
        if (sides[0][f][0], sides[1][f][0]) == best
    )
    top = common[0]
    path_a = _path(sides[0], top)
    path_b = _path(sides[1], top)

    half = False
    if len(common) == 1 and best[0] and best[1]:
        # the shared ancestor's child on each side: a half relationship is one
        # where those two children are known to have different other parents
        def partner(child):
            r = resolve or (lambda f: f)
            for couple in couples.get(child, ()):
                couple = tuple(r(p) for p in couple)
                if top in couple:
                    return couple[1] if couple[0] == top else couple[0]
            return None

        other_a, other_b = partner(path_a[-2]), partner(path_b[-2])
        half = bool(other_a and other_b and other_a != other_b)

    return Relationship(
        best[0], best[1], common, path_a, path_b, half, sides[0].keys() | sides[1].keys()
    )


def export_people(rel, parents, everyone=False):
    """who goes into a GEDCOM of this relationship, and how they are linked

    Both lines are written into a single tree keyed by fid, so the common
    ancestors appear once, as one family with a child on each line: that is
    where the two lines merge.

    :param parents: {fid: [(father, mother), ...]} for the people searched
    :param everyone: also include every ancestor reached during the search,
        not only the two lines down from the common ancestors
    :return: (set of fids, set of (father, mother, child) links)
    """
    core = set(rel.path_a) | set(rel.path_b) | set(rel.common)
    if everyone:
        core |= rel.searched
    people = set(core)
    trios = set()
    for child in core:
        for father, mother in parents.get(child, ()):
            # keep the couple a line goes through, with both parents so the
            # family is complete; leave out unrelated parent sets (e.g. an
            # adoptive couple on a direct-line-only export)
            if father in core or mother in core:
                people |= {p for p in (father, mother) if p}
                trios.add((father, mother, child))
    return people, trios


# ---------------------------------------------------------------------- #
# naming the relationship
# ---------------------------------------------------------------------- #


def ordinal(n):
    """1 -> 1st, 2 -> 2nd, 11 -> 11th"""
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return "%d%s" % (n, suffix)


def _greats(n):
    """0 -> '', 1 -> 'great-', 2 -> '2nd great-'"""
    if n <= 0:
        return ""
    if n == 1:
        return "great-"
    return "%s great-" % ordinal(n)


def _gendered(gender, male, female, neutral):
    return {"M": male, "F": female}.get(gender, neutral)


def _times_removed(n):
    if n == 0:
        return ""
    if n == 1:
        return " once removed"
    if n == 2:
        return " twice removed"
    return " %d times removed" % n


def describe(gen_a, gen_b, gender_a=None, half=False):
    """what person A is to person B, e.g. '2nd cousin once removed'

    :param gen_a: generations from A up to the common ancestor
    :param gen_b: generations from B up to the common ancestor
    :param gender_a: 'M', 'F' or anything else for a neutral term
    """
    g = gender_a
    halfp = "half-" if half else ""
    if gen_a == 0 and gen_b == 0:
        return "the same person"
    if gen_a == 0:
        # A is B's ancestor
        if gen_b == 1:
            return _gendered(g, "father", "mother", "parent")
        return _greats(gen_b - 2) + _gendered(
            g, "grandfather", "grandmother", "grandparent"
        )
    if gen_b == 0:
        # A is B's descendant
        if gen_a == 1:
            return _gendered(g, "son", "daughter", "child")
        return _greats(gen_a - 2) + _gendered(
            g, "grandson", "granddaughter", "grandchild"
        )
    if gen_a == 1 and gen_b == 1:
        return halfp + _gendered(g, "brother", "sister", "sibling")
    if gen_a == 1:
        # A is a sibling of one of B's ancestors
        return halfp + _greats(gen_b - 2) + _gendered(
            g, "uncle", "aunt", "aunt/uncle"
        )
    if gen_b == 1:
        # A descends from one of B's siblings
        return halfp + _greats(gen_a - 2) + _gendered(
            g, "nephew", "niece", "niece/nephew"
        )
    degree = min(gen_a, gen_b) - 1
    removed = abs(gen_a - gen_b)
    return "%s%s cousin%s" % (halfp, ordinal(degree), _times_removed(removed))
