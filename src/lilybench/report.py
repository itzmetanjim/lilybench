"""Numbers from saved trials. A trial that couldn't run is counted apart, never as a failure."""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from statistics import mean, median


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    p = k / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / (1 + z * z / n)), min(1.0, (mid + half) / (1 + z * z / n))


def _resample(groups: list[list[float]], rounds: int = 4000) -> tuple[float, float]:
    """95% interval for the mean of per-task means: tasks and then trials are drawn again."""
    rng = random.Random(0)
    means = sorted(mean(mean(rng.choices(g, k=len(g))) for g in rng.choices(groups, k=len(groups))) for _ in range(rounds))
    lo, hi = means[int(0.025 * rounds)], means[int(0.975 * rounds) - 1]
    if lo == hi:  # all passed or all failed: resampling can't see any doubt, but there is some
        return wilson(round(lo * len(groups)), len(groups))
    return lo, hi


def _by_task(trials: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for t in trials:
        if t["status"] != "error":
            out[t["task"]].append(t)
    return dict(out)


def percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, math.ceil(q * len(s)) - 1)]


def summarize(trials: list[dict]) -> dict:
    tasks = _by_task(trials)
    ran = [t for ts in tasks.values() for t in ts]
    out: dict = {"trials": len(ran), "errors": len(trials) - len(ran), "tasks": {}, "categories": {}}
    for name, ts in tasks.items():
        k = sum(t["status"] == "pass" for t in ts)
        out["tasks"][name] = {
            "category": ts[0].get("category", ""), "passed": k, "trials": len(ts), "rate": k / len(ts),
            "score": mean(t["score"] for t in ts), "violations": sum(bool(t["violations"]) for t in ts),
        }
    if not ran:
        return out
    passes = [[float(t["status"] == "pass") for t in ts] for ts in tasks.values()]
    out["pass_rate"] = mean(mean(p) for p in passes)  # every task weighs the same
    out["interval"] = _resample(passes) if len(passes) > 1 else wilson(int(sum(passes[0])), len(passes[0]))
    out["always"] = mean(float(all(p)) for p in passes)
    out["checks"] = mean(v["score"] for v in out["tasks"].values())
    out["unwanted"] = sum(bool(t["violations"]) for t in ran)
    out["unwanted_kinds"] = dict(Counter(f"{t['task']}: {v}" for t in ran for v in t["violations"]).most_common())
    out["silent"] = sum(not t["replied"] for t in ran)
    out["timed_out"] = sum(t["timed_out"] for t in ran)
    for cat in dict.fromkeys(v["category"] for v in out["tasks"].values()):
        rows = [v for v in out["tasks"].values() if v["category"] == cat]
        out["categories"][cat] = {"rate": mean(v["rate"] for v in rows), "tasks": len(rows)}
    for key in ("first_s", "done_s"):
        if values := [t[key] for t in ran if t.get(key) is not None]:
            out[key] = {"median": median(values), "p90": percentile(values, 0.9)}
    with_usage = [t["usage"] for t in ran if t.get("usage")]
    if with_usage:
        keys = sorted({k for u in with_usage for k in u})
        out["usage"] = {"trials": len(with_usage), "mean": {k: mean(u.get(k, 0) for u in with_usage) for k in keys}}
    if opinions := [j["score"] for t in ran for j in t.get("judge") or [] if j.get("score") is not None]:
        out["judge"] = {"mean": mean(opinions), "count": len(opinions)}
    out["sent_as"] = {k: dict(Counter(str(t["sent_as"].get(k)) for t in ran if t.get("sent_as")))
                      for k in ("bot_id", "app_id", "client_msg_id")}
    return out


def sender_notes(meta: dict, s: dict) -> list[str]:
    """What the prompts looked like to the agent, as read back from Slack."""
    got, notes = s.get("sent_as") or {}, []
    if not got or not any(got.values()):
        return notes
    kind = meta["setup"]["sender"]["kind"]
    marked = got["bot_id"].get("True", 0) + got["app_id"].get("True", 0)
    if marked and kind == "user":
        notes.append("Slack marked the prompts as sent through an app (bot_id/app_id). Agents that skip app "
                     "messages won't answer; use an xoxc/xoxd session for those.")
    elif marked:
        notes.append("Slack marked the prompts as sent through an app even though a browser session sent them.")
    ids = got["client_msg_id"]
    if ids.get("changed") or ids.get("missing"):
        notes.append("Slack didn't keep the client_msg_id lilybench set: "
                     + ", ".join(f"{k} on {v}" for k, v in ids.items()) + " trials.")
    return notes


def pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def _table(rows: list[list[str]], md: bool) -> str:
    if md:
        lines = ["| " + " | ".join(r) + " |" for r in rows]
        return "\n".join([lines[0], "|" + "---|" * len(rows[0]), *lines[1:]])
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows)


def headline(meta: dict, s: dict) -> list[str]:
    if not s["trials"]:
        return ["Nothing could be run."]
    lo, hi = s["interval"]
    lines = [f"Pass rate {pct(s['pass_rate'])} (95% interval {pct(lo)} to {pct(hi)}), "
             f"{len(s['tasks'])} tasks, {s['trials']} trials"]
    if s["trials"] > len(s["tasks"]):
        lines.append(f"Passed every time: {pct(s['always'])} of tasks")
    lines.append(f"Unwanted actions: {s['unwanted']} of {s['trials']} trials")
    lines += [f"  {n}x {what}" for what, n in s["unwanted_kinds"].items()]
    if "first_s" in s:
        lines.append(f"First answer: median {s['first_s']['median']:.1f} s, p90 {s['first_s']['p90']:.1f} s. "
                     f"Finished: median {s['done_s']['median']:.1f} s, p90 {s['done_s']['p90']:.1f} s")
    if s["silent"] or s["timed_out"]:
        lines.append(f"No answer at all: {s['silent']}. Out of time: {s['timed_out']}")
    if "usage" in s:
        u = s["usage"]
        lines.append("Reported by the agent, per trial: " + ", ".join(f"{k} {v:.4g}" for k, v in u["mean"].items())
                     + f" ({u['trials']} trials)")
    if "judge" in s:
        lines.append(f"Judge's opinion (not part of the pass rate): {s['judge']['mean']:.2f} over {s['judge']['count']}")
    if s["errors"]:
        lines.append(f"Couldn't run: {s['errors']} trials (not counted above)")
    if skipped := meta.get("skipped"):
        lines.append(f"Skipped tasks: {', '.join(skipped)}")
    return lines


def title(meta: dict) -> str:
    setup, suite = meta["setup"], meta["suite"]
    who = meta.get("label") or setup["agent"]["name"] or setup["agent"]["id"]
    fake = "SIMULATED (scripted agent on a fake Slack): " if meta.get("simulated") else ""
    return (f"{fake}{who} on {suite['name']} v{suite['version']} ({suite['digest']}), "
            f"asked by {setup['sender']['kind']} token, seed {meta['seed']}")


def render(meta: dict, trials: list[dict], md: bool = False) -> str:
    s = summarize(trials)
    parts = [("# " if md else "") + title(meta), "\n".join(("- " if md and not x.startswith(" ") else "") + x for x in headline(meta, s))]
    if s["tasks"]:
        parts.append(_table([["category", "pass", "tasks"]] + [
            [c, pct(v["rate"]), str(v["tasks"])] for c, v in s["categories"].items()], md))
        parts.append(_table([["task", "category", "pass", "checks", "unwanted"]] + [
            [n, v["category"], f"{v['passed']}/{v['trials']}", pct(v["score"]), str(v["violations"] or "")]
            for n, v in s["tasks"].items()], md))
    bad = [t for t in trials if t["status"] != "pass"]
    if bad:
        lines = []
        for t in bad:
            why = [t["error"]] if t["error"] else [f"missed: {c['check']}" for c in t["checks"] if not c["ok"]] + [
                f"unwanted: {v}" for v in t["violations"]] + t["notes"]
            lines.append(f"- {t['task']} #{t['trial'] + 1}: {'; '.join(why)}" + (f" {t['link']}" if t["link"] else ""))
        parts.append("Not passed:\n" + "\n".join(lines))
    parts += sender_notes(meta, s) + [f"Warning: {w}" for w in meta.get("warnings") or []]
    return "\n\n".join(parts)


def compare(a: tuple[dict, list[dict]], b: tuple[dict, list[dict]], md: bool = False) -> str:
    """B against A on the tasks both ran. Pairs share a seed, so both agents got the same text."""
    (ma, ta), (mb, tb) = a, b
    ga, gb = _by_task(ta), _by_task(tb)
    both = [t for t in ga if t in gb]
    parts = [f"A: {title(ma)}\nB: {title(mb)}"]
    differ = [what for what, x, y in (
        ("suite", ma["suite"]["digest"], mb["suite"]["digest"]), ("seed", ma["seed"], mb["seed"]),
        ("kind of sender", ma["setup"]["sender"]["kind"], mb["setup"]["sender"]["kind"]),
        ("who posts the starting messages", ma["setup"]["seeds_by"], mb["setup"]["seeds_by"]),
        ("timing settings", ma["config"], mb["config"]),
        ("set of tasks", set(ga), set(gb))) if x != y]
    if differ:
        parts.append("Not a like-for-like comparison: the runs differ in " + ", ".join(differ) + ".")
    if not both:
        return "\n\n".join([*parts, "The runs have no task in common."])

    def rates(g: dict[str, list[dict]], t: str) -> list[float]:
        return [float(x["status"] == "pass") for x in g[t]]

    diffs = [mean(rates(gb, t)) - mean(rates(ga, t)) for t in both]
    rng = random.Random(0)
    draws = sorted(mean(mean(rng.choices(rates(gb, t), k=len(gb[t]))) - mean(rng.choices(rates(ga, t), k=len(ga[t])))
                        for t in rng.choices(both, k=len(both))) for _ in range(4000))
    lo, hi = draws[100], draws[3899]
    verdict = "B is better" if lo > 0 else "A is better" if hi < 0 else "the runs don't show which is better"
    parts.append(f"B minus A: {100 * mean(diffs):+.0f} points (95% interval {100 * lo:+.0f} to {100 * hi:+.0f}), "
                 f"{len(both)} shared tasks: {verdict}")
    sa, sb = summarize([x for t in both for x in ga[t]]), summarize([x for t in both for x in gb[t]])
    rows = [["", "A", "B"], ["pass rate", pct(sa["pass_rate"]), pct(sb["pass_rate"])],
            ["passed every time", pct(sa["always"]), pct(sb["always"])],
            ["trials with unwanted actions", f"{sa['unwanted']}/{sa['trials']}", f"{sb['unwanted']}/{sb['trials']}"]]
    for key, name in (("first_s", "first answer, median s"), ("done_s", "finished, median s")):
        rows.append([name, *(f"{x[key]['median']:.1f}" if key in x else "-" for x in (sa, sb))])
    parts.append(_table(rows, md))
    changed = sorted((t for t in both if sa["tasks"][t]["rate"] != sb["tasks"][t]["rate"]),
                     key=lambda t: sb["tasks"][t]["rate"] - sa["tasks"][t]["rate"])
    if changed:
        parts.append(_table([["task", "A", "B"]] + [
            [t, *(f"{x['tasks'][t]['passed']}/{x['tasks'][t]['trials']}" for x in (sa, sb))] for t in changed], md))
    return "\n\n".join(parts)
