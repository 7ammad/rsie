# RSIE

RSIE helps people test whether a correction actually changes an AI assistant’s behavior. It records what went wrong, compares the original instructions with a proposed fix on fresh tasks, and keeps the evidence needed to accept, reopen or roll back a change.

## Try the offline demo

Use Python 3.11 or newer. From the repository directory, run:

```sh
python -B demonstrate.py --output rsie-demo
```

Choose a new output directory each time. The demo creates two synthetic agent workspaces, evaluates a proposed change, applies it to one workspace and rolls it back. Inspect `rsie-demo/commands.json` for the actions and results. The demo uses the Python standard library and requires no model account.

```sh
python -B -m unittest discover -s tests -q
```

## Using your own data

Start with `python -B onboard.py --help` to create a local agent workspace. The example starting methods live in `examples/methods.json`. Use `cli.py` for evidence and proposals, and `host.py` for manual delivery and capture. The optional capture service reads configured local chat sources. Model review and trial commands can send excerpts to a configured model service and use account credits. Keep personal data, generated workspaces and receipts outside your Git checkout when working with real chats.

## Stop the mistakes you keep correcting

Text rules ("put worktrees inside the project", "check the notes first") are easy for an agent to break again the same day. RSIE now closes the loop:

1. **Intake.** `loop.py intake` reads what you typed to Claude Code (and Codex, Hermes and Brain Chat when `chat_capture.py` indexes them). A cheap screen drops praise, fragments and plain instructions. A judge, GPT through the Codex CLI, reads each remaining turn with the agent's replies around it. It records what the agent did and what you expected, or rejects the turn. A record without a described mistake is refused.
2. **Standing corrections.** `loop.py standing --out standing.md` lists your recurring mistakes with your latest expectation for each. Import that file from `CLAUDE.md` or `AGENTS.md` so every session starts with it.
3. **Mechanical guards** for mistakes text does not stop. `guards/install.py <this folder>` adds one hook to Claude Code (`~/.claude/settings.json`) and Codex (`~/.codex/hooks.json`):
   - `worktree-outside-project` refuses `git worktree add` outside `<repo>/.worktrees/`.
   - `lookup-before-change` refuses a session's first edit or agent launch until it has searched your knowledge base. It is off until you set `RSIE_LOOKUP_PATTERN`, or `lookup_pattern` in `~/.rsie/guards.json`, to a regular expression for your lookup tool, for example `mcp__notes__(search|query)`.
   - `reports-failure-instead-of-fixing` refuses, once, a closing message that hands back unfinished work. A resend passes and is counted as a repeat.

   Codex runs a new hook only after you trust it once: type `/hooks`, select the entry, press `t`. Guards fail open, never stop work on a bug, and `RSIE_GUARDS_OFF=1` turns them all off.
4. **Closure.** Every relevant guard opportunity is logged. `loop.py status` shows each fix as clean, blocked or repeated, with mistakes per opportunity. A fix closes after five clean opportunities in a row. A repeat, or a new correction on the same topic, reopens it.
5. **Improving the judge.** `improver.py compare <version>` scores a new judge brief against the active one on unseen labelled turns. Code, not the model, promotes it only when F1 is at least 0.02 higher, or about equal at no more than 80% of the tokens.

```sh
python -B loop.py intake --days 3      # needs the Codex CLI; --no-judge only screens
python -B loop.py standing --out ~/.rsie/standing.md
python -B guards/install.py .
python -B loop.py status
```

Ledgers live in `RSIE_LEDGERS`, or `~/.rsie/ledgers` by default. The judge spends tokens, and `--daily-tokens` caps it (1,000,000 by default). Run intake on a schedule, for example hourly.

**What it measured for its author** (one person, Claude Code and Codex, 1 to 2 December 2026):
- The screen plus judge found real corrections with precision 0.87 and recall 0.92 on 119 hand-labelled turns, and F1 0.87 on 77 unseen ones.
- With the guard off, a fresh agent created a worktree beside the project, unprompted, while saying it was following the rule. With the guard on, it was refused and moved into `.worktrees/`.
- These numbers come from that person's own chats, which are not shipped. Only the counts are reported here.
- The test sets in `tests/fixtures/` are synthetic, written for this release. They check behaviour; they are not a benchmark.
- Whether corrections drop over weeks has not been measured yet.

## جرّب RSIE

هل سبق أن صححت خطأً لمساعد ذكاء اصطناعي ثم رأيته يكرره؟ يساعدك RSIE على اختبار التصحيح. سجّل ما حدث، ثم قارن أداء المساعد في مهام جديدة قبل إضافة التعليمات وبعدها. يمكنك الاحتفاظ بالتصحيح أو التراجع عنه بناءً على النتيجة.

ابدأ بالأمر الموجود أعلاه. يستخدم المثال بيانات افتراضية ويعمل محليًا دون حساب لنموذج ذكاء اصطناعي. ستجد خطوات التجربة ونتائجها في ملف `commands.json` داخل مجلد التجربة. نرحب بملاحظاتك بالعربية أو الإنجليزية في تبويب Issues. يكفي مثال افتراضي يعيد إنتاج المشكلة؛ احتفظ بمحادثاتك الخاصة على جهازك.

## Feedback

Try it on a recurring mistake and open an issue with a small synthetic example. Tell us what you expected, what happened, and whether the correction helped. Feedback in Arabic and English is welcome.

Released under the MIT License.
