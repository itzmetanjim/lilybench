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
    if judged := [(t["task"], c) for t in ran for c in t["checks"] if c.get("ai")]:
        out["ai"] = {"checks": len(judged), "tasks": len({name for name, _ in judged}),
                     "by": sorted({c["check"].removeprefix("AI judge ") + (" (the agent itself)" if c["self"] else "")
                                   for _, c in judged})}
    out["sent_as"] = {k: dict(Counter(str(t["sent_as"].get(k)) for t in ran if t.get("sent_as")))
                      for k in ("bot_id", "app_id")}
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
    return notes


def many(n: int, what: str) -> str:
    return f"{n} {what}" + ("" if n == 1 else "s")


def pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def _table(rows: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows]
    return "```\n" + "\n".join(lines) + "\n```"


def name_of(meta: dict) -> str:
    agent = meta["setup"]["agent"]
    return meta["label"] or agent["name"] or agent["id"]


def title(meta: dict) -> str:
    suite = meta["suite"]
    return (f"*{name_of(meta)}* on {suite['name']} v{suite['version']}, run `{meta['id']}`, "
            f"asked with the {meta['setup']['sender']['kind']} token, seed {meta['seed']}"
            + (f", {at_a_time(meta)} at a time" if at_a_time(meta) > 1 else ""))


def at_a_time(meta: dict) -> int:
    return meta["config"].get("parallel", 1)


def headline(meta: dict, s: dict) -> list[str]:
    if not s["trials"]:
        return ["Nothing could be run."]
    lo, hi = s["interval"]
    lines = [f"*Pass rate {pct(s['pass_rate'])}* (95% interval {pct(lo)} to {pct(hi)}), "
             f"{many(len(s['tasks']), 'task')}, {many(s['trials'], 'trial')}"]
    if s["trials"] > len(s["tasks"]):
        lines.append(f"Passed every time: {pct(s['always'])} of tasks")
    lines.append(f"Unwanted actions: {s['unwanted']} of {s['trials']} trials")
    if "first_s" in s:
        lines.append(f"First answer: median {s['first_s']['median']:.1f} s, p90 {s['first_s']['p90']:.1f} s. "
                     f"Finished: median {s['done_s']['median']:.1f} s, p90 {s['done_s']['p90']:.1f} s")
    if s["silent"] or s["timed_out"]:
        lines.append(f"No answer at all: {s['silent']}. Out of time: {s['timed_out']}")
    if "usage" in s:
        u = s["usage"]
        lines.append("Reported by the agent, per trial: " + ", ".join(f"{k} {v:.4g}" for k, v in u["mean"].items())
                     + f" ({u['trials']} trials)")
    if "ai" in s:
        lines.append(f"AI-judged: {many(s['ai']['checks'], 'verdict')} in {many(s['ai']['tasks'], 'task')}, by {', '.join(s['ai']['by'])}")
    if s["errors"]:
        lines.append(f"Couldn't run: {s['errors']} trials (not counted above)")
    if skipped := meta.get("skipped"):
        lines += ["Skipped:", *(f"• {name}: {why}" for name, why in skipped.items())]
    return lines


def why_not(t: dict) -> str:
    if t["error"]:
        return f"couldn't run: {t['error']}"
    return "; ".join([f"missed: {c['check']}" + (f": {c['detail'][:300]} <{c['link']}|verdict>" if c.get("ai") else "")
                      for c in t["checks"] if not c["ok"]]
                     + [f"unwanted: {v}" for v in t["violations"]] + t["notes"])


def render(meta: dict, trials: list[dict]) -> list[str]:
    """The report as Slack messages."""
    s = summarize(trials)
    parts = ["\n".join([title(meta), *headline(meta, s), *sender_notes(meta, s)])]
    if s["tasks"]:
        parts.append(_table([["category", "pass", "tasks"]] + [
            [c, pct(v["rate"]), str(v["tasks"])] for c, v in s["categories"].items()]) + "\n" + _table(
            [["task", "pass", "checks", "unwanted"]] + [
                [n, f"{v['passed']}/{v['trials']}", pct(v["score"]), str(v["violations"] or "")] for n, v in s["tasks"].items()]))
    if bad := [t for t in trials if t["status"] != "pass"]:
        parts.append("\n".join(["Not passed:", *(
            f"• {t['task']} #{t['trial'] + 1}: {why_not(t)}" + (f" <{t['link']}|see it>" if t["link"] else "") for t in bad)]))
    return parts


def transcript(trial: dict) -> str:
    """One trial, line by line."""
    head = f"*{trial['task']} #{trial['trial'] + 1}: {trial['status']}*" + (f" <{trial['link']}|see it>" if trial["link"] else "")
    lines = [head, *([why_not(trial)] if trial["status"] != "pass" else [])]
    for e in trial["transcript"]:
        who = {"start": e.get("who"), "prompt": "lilybench asks", "judge": f"AI judge {e.get('who')}"}.get(e["type"], f"agent, {e['type']}")
        what = e.get("text") or e.get("name") or ""
        if e.get("files"):
            what = f"{what} [files: {', '.join(str(f) for f in e['files'])}]".strip()
        lines.append(f"{e['t']:.1f} s  {who}" + (f" on {e['on']}" if e.get("on") else "") + f": {what}" + (f" <{e['link']}|see it>" if e.get("link") else ""))
    return "\n".join(lines)


def compare(a: tuple[dict, list[dict]], b: tuple[dict, list[dict]]) -> list[str]:
    """B against A on the tasks both ran. Pairs share a seed, so both agents got the same text."""
    (ma, ta), (mb, tb) = a, b
    ga, gb = _by_task(ta), _by_task(tb)
    both = [t for t in ga if t in gb]
    parts = [f"A: {title(ma)}\nB: {title(mb)}"]
    differ = [what for what, x, y in (
        ("script", ma["suite"]["digest"], mb["suite"]["digest"]), ("seed", ma["seed"], mb["seed"]),
        ("kind of sender", ma["setup"]["sender"]["kind"], mb["setup"]["sender"]["kind"]),
        ("who posts the starting messages", ma["setup"]["seeds_by"], mb["setup"]["seeds_by"]),
        ("timing settings", *({k: v for k, v in m["config"].items() if k in ma["config"] and k in mb["config"] and k != "parallel"}
                              for m in (ma, mb))),
        ("how many tasks ran at a time", at_a_time(ma), at_a_time(mb)),
        ("AI judge", {c["ai"] for t in ta for c in t["checks"] if c.get("ai")}, {c["ai"] for t in tb for c in t["checks"] if c.get("ai")}),
        ("set of tasks", set(ga), set(gb))) if x != y]
    if differ:
        parts.append("Not a like-for-like comparison: the runs differ in " + ", ".join(differ) + ".")
    if not both:
        return ["\n".join([*parts, "The runs have no task in common."])]

    def rates(g: dict[str, list[dict]], t: str) -> list[float]:
        return [float(x["status"] == "pass") for x in g[t]]

    diffs = [mean(rates(gb, t)) - mean(rates(ga, t)) for t in both]
    rng = random.Random(0)
    draws = sorted(mean(mean(rng.choices(rates(gb, t), k=len(gb[t]))) - mean(rng.choices(rates(ga, t), k=len(ga[t])))
                        for t in rng.choices(both, k=len(both))) for _ in range(4000))
    lo, hi = draws[100], draws[3899]
    verdict = "B is better" if lo > 0 else "A is better" if hi < 0 else "the runs don't show which is better"
    parts.append(f"*B minus A: {100 * mean(diffs):+.0f} points* (95% interval {100 * lo:+.0f} to {100 * hi:+.0f}), "
                 f"{len(both)} shared tasks: {verdict}")
    sa, sb = summarize([x for t in both for x in ga[t]]), summarize([x for t in both for x in gb[t]])
    rows = [["", "A", "B"], ["pass rate", pct(sa["pass_rate"]), pct(sb["pass_rate"])],
            ["passed every time", pct(sa["always"]), pct(sb["always"])],
            ["trials with unwanted actions", f"{sa['unwanted']}/{sa['trials']}", f"{sb['unwanted']}/{sb['trials']}"]]
    for key, name in (("first_s", "first answer, median s"), ("done_s", "finished, median s")):
        rows.append([name, *(f"{x[key]['median']:.1f}" if key in x else "-" for x in (sa, sb))])
    parts.append(_table(rows))
    changed = sorted((t for t in both if sa["tasks"][t]["rate"] != sb["tasks"][t]["rate"]),
                     key=lambda t: sb["tasks"][t]["rate"] - sa["tasks"][t]["rate"])
    if changed:
        parts.append(_table([["task", "A", "B"]] + [
            [t, *(f"{x['tasks'][t]['passed']}/{x['tasks'][t]['trials']}" for x in (sa, sb))] for t in changed]))
    return ["\n".join(parts)]
