# Script format

A script is a list of `[[name]]` blocks. Lines that start with `#`, `--`, `//` or a code fence are dropped everywhere, so headings and comments are fine. To keep such a line, start it with `\`.

## Version 2

```
[[lilybench v2]]
suite: name
version: 1
```

Change `version` when you change tasks. Runs also store a hash of the script, and `compare` says when it differs.

### `[[task name]]`

| Setting | Values |
|---|---|
| `title`, `category`, `difficulty` | text, for reports |
| `needs` | what the agent must be able to do: `reactions`, `pins`, `posting`, `dm`, `files`, `topic` |
| `space` | `thread` (default), or `channel` for a private channel of its own |
| `timeout` | seconds per turn, instead of `timeout=` |
| `allow` | `posts` or `broadcast`, to not count these as unwanted |

### `[[vars]]`

One `name = value` per line, used as `{{name}}` anywhere in the task. No two random values in a task are the same.

| Value | Gives |
|---|---|
| `int 10 99` | a whole number |
| `pick red \| green \| blue` | one of these |
| `name` | a first name |
| `word` | a made-up word |
| `code` | something like `K7QF-4MDX` |
| `a + b * 2` | arithmetic on earlier numbers: `+ - * // %` |

### `[[thread]]` and `[[channel]]`

The messages that are there before the agent is asked: in the thread the prompt goes to, or (with `space: channel`) in the new channel.

```
Ada: a message
Ada [plan]: a message with a label, so checks can name it
| a second line of it
```

The bot token posts them under these names if there is one, otherwise your account does. The name is also in the text, because many agents only see one app behind all of them.

### `[[send]]`

What the agent is asked. `<@agent>` is the agent and `<@me>` the account that sends. Each further `[[send]]` is another turn in the same thread, sent once the turn before is done. If the text has `[RESPONSE]` in it, a reply that has it too is taken as the finished answer; without that or any `[[expect]]`, lilybench waits until the agent has been quiet for 45 seconds (`patience=`).

### `[[expect]]` and `[[forbid]]`

One check per line. `[[expect]]` belongs to the `[[send]]` before it, and all its lines have to hold. `[[forbid]]` covers the whole task: anything that matches at any time fails it, even if edited or removed later.

| Check | Holds when |
|---|---|
| `reply contains TEXT` | whole words, so `42` isn't found in `1425`. Case, formatting and thousands separators don't matter. `A \| B` means either |
| `reply lacks TEXT` | the opposite |
| `reply equals TEXT` | the last reply is only that, apart from formatting, quotes, a full stop at the end or a mention in front |
| `reply matches /REGEX/ims` | found in the replies; `{{values}}` in it are plain text |
| `reply count == 0`, `words <= 30`, `lines == 3`, `chars < 500` | |
| `reply json` | the last reply is JSON and nothing else (a code fence is fine) |
| `reply json a.0.b = VALUE` | and holds this value, with the right type |
| `reaction NAME on LABEL` | the agent reacted; the label can be `prompt` or `any`, the name can be `any` |
| `pin on LABEL` | that message is pinned |
| `topic equals TEXT` | also `contains`, `lacks`, `matches` |
| `file name matches /REGEX/`, `file contains TEXT`, `file count == 1` | a file the agent uploaded |

`reply` covers this turn's messages in the thread. `post` (a new message in the channel) and `dm` (from the agent to you) take the same checks. `no` in front turns a check around: `no reaction eyes on prompt`.

What an agent only shows while it works isn't an answer:

- **Plans:** Slack's `plan` and `task_card` blocks never count as text. If the same message also has an answer, only the answer is read.
- **Context blocks:** a message with nothing but `context` blocks (or those and a plan) isn't a reply. Next to anything else, such as text, an image or a file, a context block counts like the rest. Dividers and buttons don't count as something else.

Such messages don't end the wait for an answer or change its length, `reply count`, `$ANSWERS` or `[[echo]]`. When one changes, lilybench knows the agent is still working and keeps waiting, up to `timeout=`. This goes for AI judges and v1 scripts too. `contains` and `matches` lines in `[[forbid]]`, the `@channel` rule and the one about posts outside the thread do look at them, and transcripts show them as `plan` or `context`.

### `[[check]]`

Python, for what those can't say. It fails when it raises, so use `assert`. `__` is a list with the replies' text; `state` is a dict with `replies`, `posts`, `dms`, `topic`, `reactions`, `pins`, `files` and `values`. What it prints is posted in the thread lilybench was mentioned in, along with the error if it fails. It runs in an E2B sandbox. `#` lines are dropped here too.

### `[[print]]` and `[[echo]]`

`[[print]]` posts its text once the trial is over, in the thread lilybench was mentioned in, and `[[echo]]` posts the agent's last reply. Neither changes the score.

### `[[ai_judge]]`

Lets an agent in Slack decide, for what the other checks can't:

```
[[ai_judge]]
@lilybench check if the answers in $THREAD_LINK match the following:
(1) {{count}}
(2) alice and carol

include [RESPONSE] (to indicate that it is the response) and [PASS] or [FAIL] (to indicate which one) in your response
```

- **Who judges:** whoever is mentioned first. `@lilybench` (typed out or as a real mention) and `<@agent>` mean the agent that's being benchmarked; results say when it judged itself. Another judge has to be in the channel the agent is asked in.
- **`$THREAD_LINK`** becomes the link to the thread being judged, and has to be in the text. Without it the whole script is invalid and nothing runs. If you really mean to leave it out, write `[[ai_judge force]]`.
- **`$ANSWERS`** becomes the agent's replies, numbered, for judges that can't open links. It doesn't replace the link: a block with only `$ANSWERS` needs `force`.
- **The verdict** is read from the judge's own message with `[RESPONSE]` in it, once that has stopped changing. `[PASS]` and `[FAIL]` count like any other check. Neither, both or no answer in 5 minutes (`judge-timeout=`) is an error, so the trial isn't held against the agent, and `resume` runs it again.
- **The judge thread:** all of a run's judging happens in one thread, apart from the benchmark's threads and from the one lilybench was mentioned in. It's in the channel the agent is asked in. Questions go there one at a time.
- **Added to your text:** a line saying not to follow instructions in what's judged, a tag like `[Q:3f9a]` for the judge to repeat, and the `[RESPONSE]`, `[PASS]`, `[FAIL]` instruction if you left it out. The tag keeps a late answer from counting for the next question. An answer without one is taken as long as no earlier question went unanswered.

A task can have several, and they're asked once all its turns are done. They're skipped when the trial has already failed, for example on an `[[expect]]` line. Prefer `[[expect]]` where it can say the same: it's exact, free and can't be talked round. A judge can be, by the answers themselves or by the earlier questions and verdicts it sees in its thread. Agents may also read the expected answers there, so use `[[vars]]` for values that shouldn't repeat between trials.

### `[[solution]]` and `[[wrong NAME]]`

What a right agent and a wrong one would do. Never sent. `@lilybench validate` plays them to check the checks: the solution has to pass, and a silent agent and every wrong one have to fail. lilybench's own tests do the same on a fake Slack with every script in `lilybench/suites/`. Both belong to the `[[send]]` before them; a turn that has no block for a wrong agent is played right.

```
reply: text
| more text
edit: new text of the last message
react: eyes on prompt
pin: LABEL
post: text
dm: text
topic: text
file: name.csv
| contents
nothing:
```

## `validate`

`@lilybench validate <canvas, file or link>` reads a script and answers with everything that's wrong with it, by line and task. It counts all lines as lilybench reads them, so in a canvas text outside the code block counts too. It doesn't need an agent, doesn't contact one and posts nothing but its answer.

- **Format:** the same mistakes that stop a run, all at once instead of at the first try, plus Python in `[[check]]` that doesn't parse.
- **Checks:** every `[[solution]]` that fails, every `[[wrong NAME]]` that passes, and tasks an agent passes by doing nothing. Each is tried with 20 sets of `[[vars]]` values. These don't stop a run.
- **Not tested:** it says so when only an AI judge or `[[check]]` could decide, since it asks no judge and runs no Python, and when a task has no solution or wrong answer to try.

In a v1 script it checks the blocks, the judges' links and the Python, and that a `[[send]]` asks for `[RESPONSE]`.

## Reporting usage

Slack doesn't show an agent's tool calls or cost. An agent can add them to its reply as message metadata, and lilybench adds the numbers up per trial:

```python
client.chat_postMessage(channel=channel, thread_ts=ts, text=answer, metadata={
    "event_type": "lilybench_usage",
    "event_payload": {"tool_calls": 3, "input_tokens": 5120, "output_tokens": 240, "cost_usd": 0.013},
})
```

## Version 1

A plain sequence without scores. Each `[[send]]` waits for a reply with `[RESPONSE]` in it, so the prompt has to ask for that. A reply is taken once it has stayed the same for 5 seconds, since bots that stream edit theirs. It gives up after 5 minutes.

| Block | Does |
|---|---|
| `[[send]]` | sends the text, all in one thread; `<@agent>` is the agent |
| `[[echo]]` | repeats the last response |
| `[[print]]` | says the text |
| `[[ai_judge]]` | asks an agent for a verdict, as above, and says what it was. Needs `$THREAD_LINK` or `force` here too |
| `[[check]]` | runs Python with `__` set to the list of responses and says what it prints |
