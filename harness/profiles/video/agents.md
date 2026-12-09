## Video studio profile

Two kinds of work. Don't mix them in one feature.

**1. Engine features** (code in `src/`, `scripts/`, `ui/`): done = `harness verify <id>`, and `make check` stays green.

**2. Episodes** (`projects/<channel>/<episode>/`, usually gitignored local data). Each episode is 4 features, one per stage:
`harness add --template episode --set ep=projects/<channel>/<episode>`

| stage  | done when (`.harness/tools/check_episode.py <ep> --stage …`)                          |
|--------|---------------------------------------------------------------------------------------|
| script | script file parses; channel rules hold (sources, pauses, word counts)                  |
| media  | every shot in `media/`, `out/storyboard.png` built, **owner approved the storyboard**  |
| voices | clips exist per language; channel voice checks pass (e.g. whisper)                     |
| render | every deliverable in `out/<lang>/` meets size / fps / duration / LUFS / dub sync / SRT; **owner listened** |

Rules:
- Channel rules live in `channels/<id>/brief.md` (how to make it) and `.harness/checks/<id>.json` (what gets checked).
  Read the brief before any episode work. Rules files are owner-only. If a rule looks wrong, say so in progress.md. Don't work around it.
- Exit code 3 from the checker = only owner approval is missing. Stop and report. Never approve your own work
  (`harness approve` is blocked for agents).
- Long jobs (drawing, voicing, full renders) run in the background with a timeout and a stall watchdog. Don't block on them.
- Voice clips are cached by text hash. After changing voice settings, delete `voice-<lang>/` before re-voicing.
- Fix the content, not the check: don't speed up voices to hit a duration, don't loosen a rule to pass.
