# writing-advisor

A small standalone runner that uses nested `codex exec` calls to do thesis reference sweeps without editing the thesis text directly.

All generated state lives under `<thesis>/writing-advisor/`.

## What it does

- runs a one-time Codex structure-discovery pass during `init`
- caches the discovered top-level units in `manifest.json`
- creates a folder per discovered unit under `writing-advisor`
- tracks completion state so finished chapters are not reselected
- on each loop iteration, works on exactly one sentence from one unfinished chapter
- uses one nested `codex exec` call to select an under-referenced sentence
- uses a second nested `codex exec --search` call to find specific supporting papers
- appends results to `reference-advisor/referencing.txt`

After the manifest exists, normal runs reuse it and do not rediscover structure. Use `init --refresh` to rebuild the manifest if the thesis structure changes.

## Config

Copy `config.example.json` to `config.local.json` and adjust the paths if needed. `config.local.json` is ignored by git.

Key settings:

- `thesis_dir`: thesis project root, thesis subdirectory, or `main.tex`
- `advisor_subdir`: where artifacts are stored inside the thesis tree
- `loop.interval_seconds`: sleep between iterations
- `loop.max_iterations`: `0` means keep looping until all chapters are complete
- `loop.random_seed`: optional; set it only if you want reproducible chapter selection
- `codex.command`: path to the Codex CLI binary
- `codex.discovery_timeout_seconds`: timeout for the one-time structure-discovery worker
- `codex.selection_timeout_seconds`: timeout for the sentence-selection worker
- `codex.reference_timeout_seconds`: timeout for the web-search worker

## Usage

```bash
cd /exp/exp4/acp21rjf/writing-advisor
python3 advisor.py init
python3 advisor.py init --refresh
python3 advisor.py status
python3 advisor.py run-once
python3 advisor.py loop
```

If you prefer module-style execution without installing the package:

```bash
cd /exp/exp4/acp21rjf/writing-advisor
PYTHONPATH=src python3 -m writing_advisor init
```

Or install it in editable mode:

```bash
pip install -e .
writing-advisor init
```

## Artifact layout

```text
<thesis>/writing-advisor/
  manifest.json
  events.jsonl
  <unit-slug>/
    chapter.json
    reference-advisor/
      referencing.txt
      status.json
```

`manifest.json` is the cached output of the structure-discovery step. `referencing.txt` is append-only. The thesis source files are never edited by this tool.
