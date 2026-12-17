"""Bind statistic descriptions to native codes and names in one config package."""

import re

from market_data_foundation.canonical.model import require

_CODE = re.compile(r"88[01][0-9]{3}")
_SECTION = "#FUNC_TDXStatZS,"
_SUBDIVISIONS = re.compile(r"^其它为细分统计指数，按(.+?)等进行细分[。．.]")
_REASON = "sector_identity_statistic_help_ambiguous"


def _help(lines):
    titles, context, prefixes, repo = {}, None, set(), None
    in_section = False
    for number, line in enumerate(lines, 1):
        if line.startswith("#"):
            in_section = line.startswith(_SECTION)
            continue
        if not in_section:
            continue
        group = _SUBDIVISIONS.match(line)
        if group:
            require(context is None, _REASON)
            context = dict(context_line=number, context_definition=line)
            labels = group[1].split("、")
            prefixes = set(labels) | {n.removesuffix("板") for n in labels}
            prefixes.discard("")
        if "逆回购按平均价格计算" in line:
            require(repo is None, _REASON)
            repo = dict(file="ihelp.dat", line=number, definition=line)
            continue
        title, colon, definition = line.partition("：")
        if colon and title and definition:
            require(title not in titles, _REASON)
            titles[title] = dict(file="ihelp.dat", line=number, definition=definition)
    return titles, context, prefixes, repo


def _labelled(lines):
    direct = {}
    for number, line in enumerate(lines, 1):
        fields = line.split("|")
        if (
            len(fields) >= 3
            and fields[0] == "1"
            and _CODE.fullmatch(fields[1])
            and fields[-1].endswith("统计指数")
        ):
            code = fields[1]
            require(code not in direct, _REASON)
            direct[code] = dict(file="ilong.dat", line=number, definition=fields[-1])
    return direct


def _short_name(name, title, prefixes):
    # A subdivision name abbreviates the statistic label after its universe
    # prefix (e.g. 主板总值 / 总市值). The code must also identify the base metric.
    starts = [p for p in prefixes if name.startswith(p)]
    if not starts:
        return False
    tail = name[max(map(len, starts)) :]
    return _subsequence(tail, title)


def _subsequence(abbrev, title):
    if len(abbrev) < 2:
        return False
    letters = iter(title)
    return all(ch in letters for ch in abbrev)


def statistic_proofs(files, directory, configured):
    """Return only proofs derivable from same-batch GetCode and source docs."""
    titles, context, prefixes, repo = _help(files["ihelp.dat"])
    labelled = _labelled(files["ilong.dat"])
    known = {}
    for code, name in directory.items():
        if not _CODE.fullmatch(code) or code in configured:
            continue
        if code in labelled:
            known[code] = labelled[code]
        elif name == "通用回购" and repo:
            # The source wording says 逆回购; GetCode calls it 通用回购.
            known[code] = repo
        elif code[-2] == "0" and name in titles:
            known[code] = titles[name]
        elif context and code[-2] != "0":
            # Last digit identifies the corresponding base statistic within a
            # decade. Resolve it through the unmodified GetCode directory.
            base = code[:4] + "0" + code[-1]
            title = directory.get(base)
            if (
                base not in configured
                and title in titles
                and _short_name(name, title, prefixes)
            ):
                known[code] = titles[title] | context
    return known
