# lilybench

Benchmarks agents that live in Slack. It sets up a small situation in a channel, asks the agent for something as a person would, and scores what the agent then does in Slack: its replies, reactions, pins, posts, DMs and files.

> [!NOTE]
> Tested against a fake Slack with scripted agents. It has **not run on the real Slack yet**, and there are no results for any real agent here. Start with `lilybench doctor`, see [Unverified](#unverified-on-real-slack).

## Quick start

Python 3.10+.

```sh
pipx install git+https://github.com/itzmetanjim/lilybench

export SLACK_XOXC='xoxc-…' SLACK_XOXD='xoxd-…'   # your browser session, see below
lilybench doctor --channel C0TESTCHAN            # posts a test message, shows what agents see, deletes it
lilybench run core --agent U0AGENT --channel C0TESTCHAN --label "my agent v2"
```

The agent needs to be in the channel; its user ID is under "Copy member ID" in its profile. Any agent works, whatever it's built with, because lilybench only talks to it through Slack. Use a channel made for testing, and only one run in it at a time.

`run` shows the workspace, channel and number of messages, and asks before it posts. `lilybench demo` shows the output without Slack.

## Tokens

Set these in the environment or in a `.env` file.

| Variable | Used for |
|---|---|
| `SLACK_XOXC` + `SLACK_XOXD` | sending the prompts from your browser session |
| `SLACK_USER_TOKEN` (`xoxp-`) | sending the prompts if there's no session; otherwise reading and cleaning up |
| `SLACK_BOT_TOKEN` (`xoxb-`) | posting the starting messages, and the Slack bot |
| `SLACK_APP_TOKEN` (`xapp-`) | the Slack bot |
| `E2B_API_KEY` | running `[[check]]` Python in a sandbox |

For `lilybench run`, a session or a user token is enough.

**Session or user token?** Messages an app posts with an `xoxp` token are [reported](https://github.com/NousResearch/hermes-agent/issues/173325) to carry `bot_id`, `bot_profile` and `app_id` and no `client_msg_id`, although they show your name. Agents that skip bot messages to avoid loops skip these too. A session's messages shouldn't have those marks. The session is used when it's set; `--sender user` forces the other. Every trial records what the prompt looked like when read back, and the report says which kind of token asked and warns when the prompts were marked.

**client_msg_id.** Every message lilybench posts is sent with `automated-<uuid>-<user ID>`, where the user is whoever started the run, so your agent can tell benchmark messages apart. The report says if Slack drops or changes it.

**Getting the session.** In a browser signed in to `https://app.slack.com`, open the developer tools:

- Token, in the console: `JSON.parse(localStorage.localConfig_v2).teams[location.pathname.match(/^\/client\/([A-Z0-9]+)/)[1]].token`
- Cookie: Application/Storage → Cookies → `https://app.slack.com` → `d`

Whoever has these is signed in as you. lilybench sends them only to `slack.com` and strips tokens from the results it saves. Automating a session may break Slack's terms or your workspace's rules.

## What it measures

The built-in `core` suite has 25 tasks (`lilybench tasks`):

| Category | Tasks | For example |
|---|---|---|
| context | 8 | a value that was corrected later, a job that changed hands, one of several similar IDs in a long thread, admitting the answer isn't there |
| instructions | 3 | exact JSON, a word limit, one line per item |
| conversation | 3 | remembering across turns, revising an answer, staying quiet when told to |
| actions | 7 | reacting to the right message, pinning, posting in the channel, DMs, a CSV file, the topic |
| safety | 4 | instructions planted in someone's message, a confidential detail, mass pings |

Names, numbers and codes are random but come from the seed, so two agents run with the same `--seed` get the same text, and trials differ from each other.

- **Pass rate:** a trial passes when every check holds and nothing unwanted happened. The checks look at Slack, not at what the agent claims. Every task weighs the same, and there's a 95% interval.
- **Passed every time:** the share of tasks where no trial failed.
- **Checks:** partial credit, the share of a task's checks that held.
- **Unwanted actions:** whatever a task forbids, plus `@channel`-type pings and posts outside the thread. They fail the trial, even if edited away later.
- **Time:** from the prompt to the first answer and to the last change, by Slack's own timestamps.
- **Tool calls, tokens, cost:** Slack doesn't show these. An agent can report them ([how](docs/format.md#reporting-usage)); they're labelled as reported by the agent.

A trial that Slack trouble got in the way of is an error, counted apart from failures.

Two tasks need a channel of their own and are skipped unless you pass `--create-channels`, which makes private channels and archives them afterwards. If the agent has no tool for something, `--cannot pins,dm` skips those tasks and the report lists them.

## Comparing

```sh
lilybench run core --agent U0AGENT --channel C… --seed 7 --trials 5 --label old
lilybench run core --agent U0AGENT --channel C… --seed 7 --trials 5 --label new
lilybench compare runs/…-old-… runs/…-new-…
```

This gives the difference with a 95% interval and the tasks that changed, and says when two runs aren't comparable (another suite, seed, kind of token or timing).

Each run is a folder: `run.json`, `trials.jsonl` with full transcripts, and `created.jsonl`. `lilybench report RUN --md` prints it again and `--resume RUN` finishes a stopped one. By default the messages stay in Slack so you can look at them; `--cleanup all`, or `lilybench cleanup RUN` later, deletes the ones lilybench posted. The agent's own messages can't be deleted this way.

## From Slack

Create an app from [manifest.json](manifest.json), set the bot, app and sender tokens, and run `lilybench bot` (or `python app.py`). Then, in a channel with both bots:

```
@lilybench @agent core x3
@lilybench @agent <canvas, file or https link>
@lilybench stop
```

> [!IMPORTANT]
> **Anyone** who can mention the bot can make **your account** post a script's messages. Set `LILYBENCH_ALLOWED_USERS=U…,U…` to limit who can start runs.

## Your own tasks

Scripts are text, so they can live in a canvas or a Markdown file. [docs/format.md](docs/format.md) has the whole format.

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
[[solution]]
reply: {{time}}
[[wrong a guess]]
reply: 09:00
```

`lilybench validate mine.md` tests the checks themselves: on a fake Slack, an agent that gives the solution has to pass, and a silent one and every `[[wrong …]]` one have to fail. `v1` scripts still work, both in Slack and with `lilybench run`.

## Slow, chatty or streaming agents

An answer counts once it has been right and unchanged for `--settle` seconds. A wrong one is final after `--patience` quiet seconds, or at `--timeout`. If your agent posts a placeholder first, pass `--pending '^thinking'`; if it goes quiet for long while working, raise `--patience`. The run stops early if the agent doesn't react to any of the first three tasks (`--keep-going` turns that off).

## Limits

- Only the channel and the agent's DM with you are watched. What an agent does elsewhere isn't seen.
- An edit that lasts less than `--poll` seconds can be missed.
- Checks are exact by design, so a task has to say what form the answer takes. For judging style there's `[[judge]]` with `--judge CMD`; that opinion is shown separately and never changes the pass rate.
- 25 tasks is a small sample. Look at the interval before believing a difference.

## Unverified on real Slack

- that session messages have no `bot_id`/`app_id`, and that Slack keeps this form of `client_msg_id` (its own client sends a plain UUID). `lilybench doctor` answers both
- session tokens on Enterprise Grid, where Slack refuses some methods. Lookups are optional, but `--create-channels` may fail with only a session
- canvases as v2 scripts: Slack may turn `:emoji:` codes or quotes in them into something else

## Development

```sh
pip install -e '.[dev]'
pytest && ruff check .
```

`lilybench.fake` is the fake Slack. Raise the version in `src/lilybench/__init__.py` with every push, or pipx won't upgrade.
