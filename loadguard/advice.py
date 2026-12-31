"""What a new job may need, from its earlier runs, and whether that fits now. Only words and figures: the queue
itself (jobs.tick) decides, and `outlook` asks the same rule."""
import dataclasses
import math
import os
import re
import time

from . import jobs
from .memory import GB, MB, size

STEP = GB // 4                # limits are offered in quarters of a GB, as the window counts them


@dataclasses.dataclass
class Suggestion:
    cap: int                  # 0: nothing to offer, only something to say
    text: str
    needed: int = 0           # what the earlier run is known to have needed
    sure: bool = True         # False: it needed more than that, so the offer is a guess


def gb(n):
    """A limit to choose, exactly: 1.25 GB, not 1.2."""
    return f"{math.floor(n / GB * 100 + .001) / 100:g} GB"


def _hit_limit(j):
    """True, or "probably" for a container: docker gives no more than the code."""
    if j["state"] == jobs.OVER_LIMIT:
        return True
    own = re.search(r"\s(-m|--memory)\b", j["command"])       # then it was not this limit
    if j["state"] == jobs.FAILED and j["exit"] == 137 and not own and (jobs.folder(j["id"]) / "docker").exists():
        return "probably"
    return False


def _from(runs, which):
    """From the last run that finished; a later one that was stopped by its limit asks for more.
    One that failed, or was stopped by hand, does not show what a full run needs."""
    best, most = None, jobs.largest_cap()
    for j in runs:
        when = time.strftime("%d %b, %H:%M", time.localtime(j["ended"] or 0))
        if hit := _hit_limit(j):
            need, cap = j["cap"], j["cap"] * 3 // 2
            text = (f"{which} ({when}) was {'probably ' if hit != True else ''}ended at its {gb(need)} limit. "
                    "It needs more than that; how much more is not known.")
        elif jobs.peak_known(j):
            need, cap = j["peak"], max(j["peak"] * 5 // 4, j["peak"] + 128 * MB)
            text = f"{which} that finished ({when}) used up to {size(need)}."
        elif j["state"] == jobs.DONE:
            break                  # it finished, but nobody was there to see what it took
        else:
            continue
        cap = min(math.ceil(cap / STEP) * STEP, most)
        if best is None or need > best.needed:
            if cap <= need * 1.02:
                best = Suggestion(0, f"{text} This is about the most a job can get on this computer.", need)
            else:
                best = Suggestion(cap, text, need, not hit)
        if j["state"] == jobs.DONE:
            break
    return best


def _for_one(command, name, cwd, ended):
    name, same = jobs.one_line(name or ""), [j for j in ended if j["command"] == command.strip()]
    choices = [([j for j in same if j["cwd"] == cwd], "The last run"),
               ([j for j in ended if name and j["name"] == name], f"The last run of {name}")]
    for j in same:
        if j["cwd"] != cwd:        # another project's `make`, perhaps: only when nothing nearer is known, and it is said
            choices.append(([k for k in same if k["cwd"] == j["cwd"]], f"The last run in {jobs.settings.plain(j['cwd'])}"))
    return next((a for runs, which in choices if (a := _from(runs, which))), None)


def suggest(commands, name, cwd, found):
    """A memory limit for these commands from earlier jobs among `found`, or None when nothing is known.
    The steps of a chain share one limit, so it takes the step that needs most, and a run of every one of them."""
    ended = sorted((j for j in found if j["state"] in jobs.ENDED), key=lambda j: -(j["ended"] or 0))
    commands, cwd = [c for c in commands if c.strip()], os.path.abspath(os.path.expanduser(cwd))
    if len(commands) < 2:
        return _for_one(commands[0], name, cwd, ended) if commands else None
    each = [_for_one(c, None, cwd, ended) for c in commands]
    if not any(each):
        return None
    if None in each:
        no = [str(i) for i, a in enumerate(each, 1) if a is None]
        return Suggestion(0, f"No limit to suggest: there is no earlier full run of step {', '.join(no)}.")
    i = max(range(len(each)), key=lambda i: (each[i].needed, each[i].cap))
    a = each[i]
    return Suggestion(a.cap, f"Step {i + 1} needs the most. {a.text}", a.needed, a.sure)


FITS, TIGHT, ONLY_IF, WAIT, NEVER = "fits", "tight", "only_if", "wait", "never"


def outlook(cap, steps, found, s, options):
    """What the queue would do with a new job of this limit at this moment: (one of the words above, a sentence).
    found: every job with the memory it holds now."""
    active = [j for j, _ in found if j["state"] in jobs.ACTIVE]
    grow = sum(max(0, j["cap"] - used) for j, used in found if j["state"] in jobs.ACTIVE)
    waiting = [j for j, _ in found if j["state"] == jobs.WAITING]
    ahead = any(jobs.ready(j, [k for k, _ in found]) for j in waiting)      # a step that waits for another holds up nobody
    spare = jobs.reserve(s, options)
    first = "The first step" if steps > 1 else "It"
    needs = f"{first.lower()} needs {size(cap + spare)} (the limit and a reserve of {size(spare)})"
    if cap + spare > s.total:
        return NEVER, f"Never fits: {needs}, and this computer has {size(s.total)}. {first} would wait for ever."
    room = s.available - grow
    if not jobs.blocked(cap, [], grow, s, options):
        text = f"Fits now: {needs}, and {size(room)} is available"
        text += ", even if the running jobs take all they may." if grow else "."
        kind, left = FITS, room - cap
        if left < s.total * options["warn_pct"] / 100:
            kind = TIGHT
            text = text.replace("Fits now", "Just fits now")
            text += f" If it takes all of its limit, only {size(left)} is left and you get a warning."
        if len(active) >= options["parallel"] or ahead:
            text += f" But {first.lower()} waits for its turn: " + (
                f"{len(waiting)} waiting job{'s are' if len(waiting) > 1 else ' is'} before it." if waiting else f"{jobs.title(active[0])} is running.")
        else:
            text += f" {first} can start at once."
        if steps > 1:
            text += " Every later step is checked when its turn comes."
        return kind, text
    if active and not jobs.blocked(cap, [], 0, s, options):
        return ONLY_IF, (f"Fits only if what is running takes no more than now: {needs}, {size(s.available)} is available, "
                         f"but running jobs may still take {size(grow)}. So {first.lower()} will wait.")
    return WAIT, (f"Does not fit now: {needs}, but only {size(room)} is available" + (" after what running jobs may still take" if grow else "")
                  + f". {first} will wait until there is room. Started by hand before that, it may cause a shortage.")
