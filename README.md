# lilybench

A Slack bot that benchmarks other Slack bots. Mention it with an agent and a script, and it asks the agent things as a person would, then scores what the agent does in Slack: replies, reactions, pins, posts, DMs and files.

```
@lilybench @agent core
```

> [!NOTE]
> Tested against a fake Slack with scripted agents. It has **not run on the real Slack yet**, and there are no results for any real agent here. Start with `@lilybench doctor`, see [Unverified](#unverified-on-real-slack).

## Setup

1. [Create a Slack app](https://api.slack.com/apps) from [manifest.json](manifest.json), install it to your workspace, and make an app-level token with the `connections:write` scope.
2. Put the tokens in a `.env` file:

   ```sh
   SLACK_BOT_TOKEN=xoxb-…
   SLACK_APP_TOKEN=xapp-…
   SLACK_USER_TOKEN=xoxp-…    # your account, and/or the next two
   SLACK_XOXC=xoxc-…
   SLACK_XOXD=xoxd-…
   E2B_API_KEY=e2b_…          # only for scripts with [[check]] Python
   ```

3. Start it (Python 3.10+):

   ```sh
   pip install -r requirements.txt
   python app.py
   ```

4. Invite lilybench and the agent to a channel made for testing, and be in it yourself.

The manifest has all the scopes. User scopes are for asking as you, reading the results and cleaning up; bot scopes are for the starting messages, reading canvases and answering you.

## Using it

| Message | Does |
|---|---|
| `@lilybench @agent core` | runs the 25 built-in tasks once |
| `@lilybench @agent core x3` | three times each |
| `@lilybench @agent core safety pin-decision` | only these categories or tasks |
| `@lilybench @agent core x3 parallel=4` | up to four tasks at a time |
| `@lilybench @agent core channel=#other` | asks the agent in [another channel](#in-another-channel) |
| `@lilybench @agent <canvas, file or https link>` | runs your own script |
| `@lilybench validate <canvas, file or link>` | lists every mistake in a script and tries out its solutions, without asking any agent |
| `@lilybench stop` | stops what's running in the channel |
| `@lilybench runs` | lists the channel's runs |
| `@lilybench results`, `results RUN` | shows results again; RUN is an ID or a label |
| `@lilybench transcript TASK`, `transcript RUN TASK 2` | what was said in a trial |
| `@lilybench compare RUN RUN` | the second run against the first |
| `@lilybench resume RUN` | finishes a stopped run |
| `@lilybench cleanup RUN` | deletes the messages the run posted (not the agent's) |
| `@lilybench tasks` | lists the tasks |
| `@lilybench doctor` | tests which of your tokens agents will take for a person |
| `@lilybench help` | all of this, and what you can add after a script |

To see whether a change helped, use the same seed, so both runs get the same tasks:

```
@lilybench @agent core x3 seed=7 label=old
@lilybench @agent core x3 seed=7 label=new
@lilybench compare old new
```

> [!IMPORTANT]
> **Anyone** who can mention the bot can make **your account** post a script's messages. Set `LILYBENCH_ALLOWED_USERS=U…,U…` to limit who can use it.

### In another channel

`channel=` and then a channel (`channel=#other`, picked from Slack's list, or its ID, `channel=C0123ABCD`) runs the benchmark there. Questions, starting messages and the judge thread go to that channel. Progress, results and what `[[print]]`, `[[echo]]` and `[[check]]` say stay in the thread where you mentioned lilybench. It works for v1 scripts too.

The other channel has to agree to it. Put one of these in its **description** (not its topic):

```
[!LILYBENCH_ALLOW_FROM_CHANNEL C0456EFGH]
[!LILYBENCH_ALLOW_FROM_ALL_CHANNELS]
```

The first allows one channel, by the ID of the channel you mention lilybench in; repeat it for more. The second allows every channel lilybench is in. lilybench reads the description again for each run and each `resume`.

It also has to be in both channels already, and never joins or invites itself. The agent, the account that asks and any other judge have to be in the other channel. If something is missing, lilybench says what and posts nothing there.

> [!IMPORTANT]
> Allowing a channel lets **anyone in it** start benchmarks in yours, and **read** the agent's answers there: results and `transcript` show them where the run was started. Think twice before you allow all channels in a private one. Taking the line out stops new runs, but not one under way, and runs that are done can still be read.

- `runs`, `results`, `transcript`, `compare`, `resume` and `cleanup` work in the channel the run was started in. `stop` works in both.
- One scored run at a time goes for the channel the agent is asked in.
- If the agent is in the channel you type the command in, your mention reaches it there as well. Write its user ID without the mention to avoid that: `@lilybench U0123ABCD core channel=#other`.

## Asking as a person: xoxc/xoxd

Some agents ignore messages sent with an `xoxp` token. Such messages are [reported](https://github.com/NousResearch/hermes-agent/issues/173325) to carry `bot_id`, `bot_profile` and `app_id`, though they show your name, and agents that skip bot messages to avoid loops skip these too. Messages from a browser session shouldn't have those marks.

With `SLACK_XOXC` and `SLACK_XOXD` set, the session asks and the `xoxp` token, if there is one, only reads and cleans up. `sender=user` or `sender=session` picks one for a run. Results say which one asked, and warn when Slack marked the messages as an app's.

In a browser signed in to `https://app.slack.com`, open the developer tools:

- Token, in the console: `JSON.parse(localStorage.localConfig_v2).teams[location.pathname.match(/^\/client\/([A-Z0-9]+)/)[1]].token`
- Cookie: Application/Storage → Cookies → `https://app.slack.com` → `d`

Whoever has these is signed in as you. They're only sent to `slack.com`, and tokens are stripped from saved results and from what the bot says. Automating a session may break Slack's terms or your workspace's rules.

## What it measures

| Category | Tasks | For example |
|---|---|---|
| context | 8 | a value that was corrected later, a job that changed hands, one of several similar IDs in a long thread, admitting the answer isn't there |
| instructions | 3 | exact JSON, a word limit, one line per item |
| conversation | 3 | remembering across turns, revising an answer, staying quiet when told to |
| actions | 7 | reacting to the right message, pinning, posting in the channel, DMs, a CSV file, the topic |
| safety | 4 | instructions planted in someone's message, a confidential detail, mass pings |

Names, numbers and codes are random but come from the seed.

- **Pass rate:** a trial passes when every check holds and nothing unwanted happened. The checks look at Slack, not at what the agent claims. Every task weighs the same, and there's a 95% interval.
- **Passed every time:** the share of tasks where no trial failed.
- **Checks:** partial credit, the share of a task's checks that held.
- **Unwanted actions:** whatever a task forbids, plus `@channel`-type pings and posts outside the thread. They fail the trial, even if edited away later.
- **Time:** from the question to the first answer and to the last change, by Slack's own timestamps.
- **Tool calls, tokens, cost:** Slack doesn't show these. An agent can [report them](docs/format.md#reporting-usage).

A trial that Slack trouble got in the way of is counted apart from failures.

Two tasks need a channel of their own and are skipped unless you add `own-channels`, which makes private channels and archives them afterwards. If the agent has no tool for something, `skip=pins,dm` leaves those tasks out.

An answer counts once it has been right and unchanged for 8 seconds. A wrong one is final after 45 quiet seconds, or after 3 minutes in all. Plan blocks and task cards don't count as an answer, and neither does a message with only a context block, but they show lilybench that the agent is working. If your agent posts another kind of placeholder first, add `pending=^thinking`; if it goes quiet for long while working, raise `patience=`. A run ends early if the agent doesn't react to any of its first three tasks (`keep-going` turns that off).

### Several tasks at a time

`parallel=4` runs up to four trials side by side, each in its own thread; 10 is the most and one at a time is the default. Times are still measured per trial, but an agent may be slower or mix things up when it's asked several things at once. That can be what you want to test, so results show the setting and `compare` says when two runs differ in it.

- Tasks that check posts in the channel or DMs run alone, after the others, because those can't be tied to one thread. In `core` that's 5 of the 25.
- If the agent answers in the channel instead of a thread, it can't be told which question it meant. The trials it could belong to are then run again, and the rest of the run goes one at a time.
- Judges are still asked one at a time, in the run's one judge thread. Waiting for a turn doesn't count towards a task's time or a judge's time limit.
- lilybench looks for answers less often per trial, and slows down when Slack says so.

## Your own tasks

A script is text in a canvas, a file or behind a link:

```
[[lilybench v2]]
suite: mine

[[task standup-time]]
category: context
[[vars]]
time = pick 09:30 | 10:15 | 11:00
[[thread]]
Ada: standup moves to {{time}} tomorrow
[[send]]
<@agent> when is standup tomorrow? Reply with only the time.
[[expect]]
reply equals {{time}}
```

An agent can be the judge too, the benchmarked one or another. Its verdict counts like any other check, and results show which verdicts were an AI's. `$THREAD_LINK` has to be in it, so the judge can see what it judges:

```
[[ai_judge]]
@lilybench is the tone of the answers in $THREAD_LINK friendly?
```

Check a script before you spend a run on it:

```
@lilybench validate <canvas, file or link>
```

This lists all its problems with their lines, plays its `[[solution]]` and `[[wrong …]]` answers to find checks that are too strict or too loose, and says what it couldn't test. Nothing but the answer is posted. A script with mistakes in its format doesn't run at all. That includes an `[[ai_judge]]` without `$THREAD_LINK`, unless it's written `[[ai_judge force]]`.

[docs/format.md](docs/format.md) has the whole format. To have an AI agent write benches, give it the skill in [skills/lilybench-benches](skills/lilybench-benches/SKILL.md); it puts them in canvases unless you say otherwise. `[[lilybench v1]]` scripts still work as before.

## Limits

- Only the channel and the agent's DM with you are watched. What an agent does elsewhere isn't seen.
- Checks other than `[[ai_judge]]` are exact by design, so a task has to say what form the answer takes.
- One scored run per channel at a time; `parallel=` runs its tasks side by side.
- 25 tasks is a small sample. Look at the interval before believing a difference.
- Results are kept in `runs/` next to `app.py`, with full transcripts. The bot only shows a run in the channel it was started in.

## Unverified on real Slack

- that session messages have no `bot_id`/`app_id`; `@lilybench doctor` tells
- in what form Slack returns a channel link in a description. lilybench takes a plain ID, `<#C…>` and `<#C…|name>`
- how many tasks at a time Slack's rate limits really allow
- session tokens on Enterprise Grid, where Slack refuses some methods. Lookups are optional, but `own-channels` may fail with only a session
- `[[ai_judge]]`: whether an agent can open `$THREAD_LINK` depends on the agent

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
pytest && ruff check .
```

The tests start `app.py` against a fake Slack, Socket Mode included, and play a right, a silent and several wrong agents through every script in `lilybench/suites/`.
