from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config.local.json"
REFERENCE_TASK = "reference-advisor"
DISCOVERY_KINDS = ["chapter", "section", "front_matter", "appendix", "other"]
TEXT_CANDIDATE_EXTENSIONS = [".tex", ".md", ".qmd", ".rmd", ".rst", ".txt"]
VERBOSE = False

DISCOVERY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "source_relpath": {"type": "string"},
                    "title": {"type": "string"},
                    "kind": {"type": "string", "enum": DISCOVERY_KINDS},
                    "include_in_rotation": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": [
                    "source_relpath",
                    "title",
                    "kind",
                    "include_in_rotation",
                    "reason",
                ],
            },
        }
    },
    "required": ["chapters"],
}

SENTENCE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "chapter_complete": {"type": "boolean"},
        "completion_reason": {"type": "string"},
        "sentence": {"type": "string"},
        "context_excerpt": {"type": "string"},
        "why_under_referenced": {"type": "string"},
        "suggested_search_queries": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 3,
        },
    },
    "required": [
        "chapter_complete",
        "completion_reason",
        "sentence",
        "context_excerpt",
        "why_under_referenced",
        "suggested_search_queries",
    ],
}

REFERENCE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "supports_sentence": {"type": "boolean"},
        "support_strength": {
            "type": "string",
            "enum": ["strong", "moderate", "weak", "none"],
        },
        "decision_reason": {"type": "string"},
        "references": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "source_type": {"type": "string"},
                    "why_relevant": {"type": "string"},
                    "insertion_note": {"type": "string"},
                },
                "required": [
                    "title",
                    "url",
                    "source_type",
                    "why_relevant",
                    "insertion_note",
                ],
            },
        },
    },
    "required": ["supports_sentence", "support_strength", "decision_reason", "references"],
}


@dataclass
class Settings:
    thesis_dir: Path
    advisor_subdir: str
    loop_interval_seconds: int
    max_iterations: int
    random_seed: Optional[int]
    codex_command: str
    codex_model: Optional[str]
    discovery_timeout_seconds: int
    selection_timeout_seconds: int
    reference_timeout_seconds: int
    source_globs: List[str]

    @property
    def advisor_root(self) -> Path:
        return self.thesis_dir / self.advisor_subdir

    @property
    def manifest_path(self) -> Path:
        return self.advisor_root / "manifest.json"

    @property
    def events_path(self) -> Path:
        return self.advisor_root / "events.jsonl"


class WorkerError(RuntimeError):
    pass


def set_verbose(enabled: bool) -> None:
    global VERBOSE
    VERBOSE = enabled


def _format_verbose_payload(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, (dict, list)):
        return json.dumps(payload, indent=2, sort_keys=True)
    return str(payload)


def verbose_log(action: str, payload: Any = None) -> None:
    if not VERBOSE:
        return
    print("[verbose] {}".format(action), file=sys.stderr)
    rendered = _format_verbose_payload(payload)
    if rendered:
        print(rendered, file=sys.stderr)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha1_text(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()


def slugify(value: str) -> str:
    lowered = value.lower()
    lowered = re.sub(r"[^a-z0-9]+", "-", lowered)
    return lowered.strip("-") or "chapter"


def load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    verbose_log("write_json", {"path": str(path), "payload": payload})


def append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
    verbose_log("append_text", {"path": str(path), "text": text})


def load_settings(path: Path) -> Settings:
    if not path.exists():
        raise FileNotFoundError("Config file not found: {}".format(path))
    data = load_json(path)
    thesis_dir = resolve_thesis_dir(Path(data["thesis_dir"]).expanduser())
    loop_cfg = data.get("loop", {})
    codex_cfg = data.get("codex", {})
    discovery_cfg = data.get("discovery", {})
    return Settings(
        thesis_dir=thesis_dir,
        advisor_subdir=data.get("advisor_subdir", "writing-advisor"),
        loop_interval_seconds=int(loop_cfg.get("interval_seconds", 3600)),
        max_iterations=int(loop_cfg.get("max_iterations", 0)),
        random_seed=loop_cfg.get("random_seed"),
        codex_command=str(codex_cfg.get("command", "codex")),
        codex_model=codex_cfg.get("model"),
        discovery_timeout_seconds=int(codex_cfg.get("discovery_timeout_seconds", 300)),
        selection_timeout_seconds=int(codex_cfg.get("selection_timeout_seconds", 300)),
        reference_timeout_seconds=int(codex_cfg.get("reference_timeout_seconds", 420)),
        source_globs=list(discovery_cfg.get("source_globs", ["sections/*.tex", "chapters/*.tex"])),
    )


def resolve_thesis_dir(path: Path) -> Path:
    path = path.resolve()
    if path.is_file():
        if path.name != "main.tex":
            raise ValueError("If thesis_dir points to a file it must be main.tex")
        return path.parent
    main_tex = path / "main.tex"
    if main_tex.exists():
        return path
    matches = sorted(path.rglob("main.tex"))
    if len(matches) == 1:
        return matches[0].parent
    if len(matches) > 1:
        raise ValueError("Multiple main.tex files found below {}".format(path))
    return path


def resolve_include_candidate(base_dir: Path, thesis_dir: Path, target: str) -> Optional[Path]:
    options = [base_dir / target]
    thesis_prefix = thesis_dir.name + "/"
    if target.startswith(thesis_prefix):
        options.append(thesis_dir.parent / target)
        options.append(thesis_dir.parent / target[len(thesis_prefix):])
    for candidate in options:
        if candidate.suffix != ".tex":
            candidate = candidate.with_suffix(".tex")
        candidate = candidate.resolve()
        if candidate.exists() and candidate.suffix == ".tex" and candidate.name != "main.tex":
            return candidate
    return None


def discover_source_files(settings: Settings) -> List[Path]:
    main_tex = settings.thesis_dir / "main.tex"
    ordered: List[Path] = []
    if main_tex.exists():
        body = main_tex.read_text(encoding="utf-8", errors="ignore")
        for match in re.finditer(r"\\(?:input|include)\{([^}]+)\}", body):
            target = match.group(1).strip()
            candidate = resolve_include_candidate(main_tex.parent, settings.thesis_dir, target)
            if candidate is not None:
                ordered.append(candidate)
    discovered: List[Path] = list(ordered)
    for pattern in settings.source_globs:
        for candidate in sorted(settings.thesis_dir.glob(pattern)):
            if candidate.is_file() and candidate.suffix == ".tex" and candidate.name != "main.tex":
                discovered.append(candidate.resolve())

    fallback = [
        candidate.resolve()
        for candidate in sorted(settings.thesis_dir.rglob("*"))
        if candidate.is_file()
        and candidate.suffix.lower() in TEXT_CANDIDATE_EXTENSIONS
        and candidate.name != "main.tex"
        and settings.advisor_subdir not in candidate.parts
    ]
    discovered.extend(fallback)
    return dedupe_paths(discovered)


def dedupe_paths(paths: List[Path]) -> List[Path]:
    seen = set()
    result = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


def infer_title(tex_path: Path) -> str:
    text = tex_path.read_text(encoding="utf-8", errors="ignore")
    match = re.search(r"\\(?:chapter|section)\*?\{([^}]+)\}", text)
    if match:
        return clean_latex(match.group(1))
    return tex_path.stem.replace("_", " ")


def clean_latex(text: str) -> str:
    text = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^}]*)\}", r"\1", text)
    text = text.replace("{", "").replace("}", "")
    text = re.sub(r"\\[a-zA-Z]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def preview_text(path: Path, max_chars: int = 900) -> str:
    text = path.read_text(encoding="utf-8", errors="ignore")
    text = re.sub(r"(?m)^\s*%.*$", "", text)
    text = re.sub(r"\\(?:cite|citep|citet|ref|label)\{[^}]*\}", "", text)
    text = clean_latex(text)
    return text[:max_chars]


def build_discovery_candidates(settings: Settings) -> List[Dict[str, str]]:
    files = discover_source_files(settings)
    candidates = []
    for source_path in files:
        relpath = source_path.relative_to(settings.thesis_dir).as_posix()
        candidates.append(
            {
                "source_relpath": relpath,
                "title_hint": infer_title(source_path),
                "preview": preview_text(source_path),
            }
        )
    verbose_log("build_discovery_candidates", {"count": len(candidates), "candidates": candidates})
    return candidates


def build_discovery_prompt(settings: Settings, candidates: List[Dict[str, str]]) -> str:
    main_tex = settings.thesis_dir / "main.tex"
    include_lines: List[str] = []
    if main_tex.exists():
        body = main_tex.read_text(encoding="utf-8", errors="ignore")
        include_lines = re.findall(r"\\(?:input|include)\{([^}]+)\}", body)
    return textwrap.dedent(
        """
        You are identifying the top-level structure of a writing project so a reference advisor can
        maintain one work folder per logical unit.

        Requirements:
        - Use only the candidate files provided below.
        - Return the substantive top-level writing units in reading order.
        - Prefer chapters or sections that represent real thesis content.
        - Use `kind` values from: {kinds}.
        - Set `include_in_rotation=false` for units that should not receive ongoing reference sweeps
          by default, such as acknowledgements or other non-substantive front matter.
        - Appendices may be included or excluded based on whether they contain substantive claims.
        - Use the exact `source_relpath` strings from the candidate list.
        - Keep the output conservative: do not invent units or duplicate files.

        Thesis root: {thesis_dir}
        main.tex include order hints:
        {include_lines}

        Candidate files:
        {candidates}

        Return JSON only.
        """
    ).format(
        kinds=", ".join(DISCOVERY_KINDS),
        thesis_dir=settings.thesis_dir,
        include_lines=json.dumps(include_lines, indent=2),
        candidates=json.dumps(candidates, indent=2),
    ).strip()


def build_manifest(settings: Settings) -> Dict[str, Any]:
    candidates = build_discovery_candidates(settings)
    discovery = run_codex_worker(
        settings=settings,
        worker_name="discovery",
        prompt=build_discovery_prompt(settings, candidates),
        schema=DISCOVERY_SCHEMA,
        cwd=settings.thesis_dir,
        timeout_seconds=settings.discovery_timeout_seconds,
        enable_search=False,
    )
    candidate_map = {item["source_relpath"]: item for item in candidates}
    used = {}
    chapters = []
    for raw in discovery["chapters"]:
        source_relpath = raw["source_relpath"]
        if source_relpath not in candidate_map:
            raise WorkerError("Discovery worker returned unknown source_relpath: {}".format(source_relpath))
        source_path = settings.thesis_dir / source_relpath
        stem_slug = slugify(source_path.stem)
        count = used.get(stem_slug, 0) + 1
        used[stem_slug] = count
        slug = stem_slug if count == 1 else "{}-{}".format(stem_slug, count)
        chapters.append(
            {
                "index": len(chapters) + 1,
                "slug": slug,
                "title": raw["title"].strip() or infer_title(source_path),
                "source_relpath": source_relpath,
                "kind": raw["kind"],
                "include_in_rotation": raw["include_in_rotation"],
                "selection_reason": raw["reason"],
            }
        )
    manifest = {
        "generated_at": utc_now(),
        "generated_by": "codex-structure-worker",
        "thesis_dir": str(settings.thesis_dir),
        "advisor_root": str(settings.advisor_root),
        "candidate_count": len(candidates),
        "chapters": chapters,
    }
    verbose_log("build_manifest", manifest)
    return manifest


def ensure_workspace(settings: Settings, refresh: bool = False) -> Dict[str, Any]:
    settings.advisor_root.mkdir(parents=True, exist_ok=True)
    if refresh or not settings.manifest_path.exists():
        verbose_log("ensure_workspace", {"mode": "rebuild", "refresh": refresh})
        manifest = build_manifest(settings)
        write_json(settings.manifest_path, manifest)
    else:
        verbose_log("ensure_workspace", {"mode": "reuse", "manifest_path": str(settings.manifest_path)})
        manifest = load_json(settings.manifest_path)
    for chapter in manifest["chapters"]:
        chapter_dir = settings.advisor_root / chapter["slug"]
        task_dir = chapter_dir / REFERENCE_TASK
        task_dir.mkdir(parents=True, exist_ok=True)
        write_json(chapter_dir / "chapter.json", chapter)
        status_path = task_dir / "status.json"
        if not status_path.exists():
            write_json(
                status_path,
                {
                    "done": False,
                    "completed_reason": "",
                    "attempted_sentences": [],
                    "last_run_at": None,
                    "last_result": None,
                },
            )
        notes_path = task_dir / "referencing.txt"
        if not notes_path.exists():
            notes_path.write_text(
                "# Reference advisor notes for {title}\n"
                "Source: {source}\n\n".format(
                    title=chapter["title"],
                    source=chapter["source_relpath"],
                ),
                encoding="utf-8",
            )
    return manifest


def chapter_paths(settings: Settings, chapter: Dict[str, Any]) -> Dict[str, Path]:
    chapter_dir = settings.advisor_root / chapter["slug"]
    task_dir = chapter_dir / REFERENCE_TASK
    return {
        "chapter_dir": chapter_dir,
        "task_dir": task_dir,
        "notes": task_dir / "referencing.txt",
        "status": task_dir / "status.json",
        "source": settings.thesis_dir / chapter["source_relpath"],
    }


def load_status(settings: Settings, chapter: Dict[str, Any]) -> Dict[str, Any]:
    return load_json(chapter_paths(settings, chapter)["status"])


def save_status(settings: Settings, chapter: Dict[str, Any], status: Dict[str, Any]) -> None:
    write_json(chapter_paths(settings, chapter)["status"], status)


def log_event(settings: Settings, payload: Dict[str, Any]) -> None:
    append_text(settings.events_path, json.dumps(payload, sort_keys=True) + "\n")


def select_chapter(settings: Settings, manifest: Dict[str, Any], rng: random.Random) -> Optional[Dict[str, Any]]:
    unfinished = []
    for chapter in manifest["chapters"]:
        if not chapter.get("include_in_rotation", True):
            continue
        status = load_status(settings, chapter)
        if not status.get("done"):
            unfinished.append(chapter)
    if not unfinished:
        verbose_log("select_chapter", {"selected": None, "reason": "no unfinished actionable chapters"})
        return None
    selected = rng.choice(unfinished)
    verbose_log(
        "select_chapter",
        {"selected": selected["slug"], "candidates": [chapter["slug"] for chapter in unfinished]},
    )
    return selected


def notes_excerpt(path: Path, max_chars: int = 5000) -> str:
    text = path.read_text(encoding="utf-8", errors="ignore")
    return text[-max_chars:]


def run_codex_worker(
    settings: Settings,
    worker_name: str,
    prompt: str,
    schema: Dict[str, Any],
    cwd: Path,
    timeout_seconds: int,
    enable_search: bool,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        schema_path = temp_dir / "schema.json"
        output_path = temp_dir / "output.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        command = [settings.codex_command]
        if enable_search:
            command.append("--search")
        command.extend([
            "exec",
        ])
        if settings.codex_model:
            command.extend(["-m", settings.codex_model])
        command.extend([
            "-C",
            str(cwd),
            "-s",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--color",
            "never",
            "--output-schema",
            str(schema_path),
            "-o",
            str(output_path),
            "-",
        ])
        verbose_log(
            "codex_worker.start",
            {
                "worker": worker_name,
                "command": command,
                "cwd": str(cwd),
                "timeout_seconds": timeout_seconds,
                "enable_search": enable_search,
                "prompt": prompt,
                "schema": schema,
            },
        )
        try:
            completed = subprocess.run(
                command,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            verbose_log("codex_worker.timeout", {"worker": worker_name, "timeout_seconds": timeout_seconds})
            raise WorkerError("Codex worker timed out after {}s".format(timeout_seconds)) from exc
        verbose_log(
            "codex_worker.completed",
            {
                "worker": worker_name,
                "returncode": completed.returncode,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
            },
        )
        if completed.returncode != 0:
            raise WorkerError(
                "Codex worker failed with exit code {}\nSTDOUT:\n{}\nSTDERR:\n{}".format(
                    completed.returncode,
                    completed.stdout,
                    completed.stderr,
                )
            )
        if not output_path.exists():
            raise WorkerError("Codex worker did not write an output file")
        payload = output_path.read_text(encoding="utf-8").strip()
        if not payload:
            raise WorkerError("Codex worker returned an empty payload")
        try:
            parsed = json.loads(payload)
            verbose_log(
                "codex_worker.output",
                {"worker": worker_name, "raw": payload, "parsed": parsed},
            )
            return parsed
        except json.JSONDecodeError as exc:
            raise WorkerError("Codex worker returned invalid JSON: {}".format(payload)) from exc


def build_selector_prompt(settings: Settings, chapter: Dict[str, Any], status: Dict[str, Any]) -> str:
    processed = status.get("attempted_sentences", [])[-20:]
    paths = chapter_paths(settings, chapter)
    return textwrap.dedent(
        """
        You are a focused thesis reference-gap finder.

        Read only this thesis file: {source_relpath}

        Task:
        - Find exactly one sentence, or at most two adjacent sentences, that look under-referenced.
        - Only choose a passage if there is a clear insertion point for 1-3 citations.
        - First check whether the passage already seems sufficiently referenced nearby.
        - Prefer direct factual, historical, technical, dataset, benchmark, or quantitative claims with an obvious primary source.
        - Avoid vague community-adoption or popularity claims unless they are likely to have direct support from a survey, benchmark, or explicit literature review.
        - Avoid broad literature suggestions with no precise anchor.
        - Do not suggest anything already attempted.
        - If there is no good candidate left in this file, set chapter_complete=true.
        - If the file is front matter or otherwise not a good referencing target, also set chapter_complete=true.

        Chapter title: {title}
        Already attempted passages (latest first):
        {attempted}

        Existing notes excerpt:
        {notes}

        Return JSON only.
        """
    ).format(
        source_relpath=chapter["source_relpath"],
        title=chapter["title"],
        attempted=json.dumps(processed, indent=2),
        notes=notes_excerpt(paths["notes"]),
    ).strip()


def build_reference_prompt(
    chapter: Dict[str, Any],
    candidate: Dict[str, Any],
) -> str:
    return textwrap.dedent(
        """
        Find papers or high-quality scholarly sources that support one very specific thesis sentence.

        Requirements:
        - Use web search.
        - Prefer arXiv when useful, but only when it clearly supports the exact claim.
        - Only return sources with a clear insertion point for this sentence.
        - Only set supports_sentence=true if support is direct and strong.
        - If the fit is only indirect, trend-based, or requires a substantial inference, set supports_sentence=false.
        - For claims about prevalence, popularity, "state-of-the-art systems", or community adoption, require a direct survey/review/benchmark/explicit literature-characterization source. Do not use a paper proposing a new method as support unless it directly and explicitly substantiates the claim.
        - Prefer primary sources for specific technical or quantitative claims.
        - If no strong fit exists, set supports_sentence=false and support_strength=none.
        - Use support_strength values: strong, moderate, weak, none.
        - `moderate` or `weak` means supports_sentence must be false.
        - Keep the list short: at most 3 references.
        - Do not invent bibliographic details.

        Chapter title: {title}
        Source file: {source_relpath}
        Sentence needing support:
        {sentence}

        Local context:
        {context}

        Why it may need references:
        {reason}

        Suggested search queries:
        {queries}

        Return JSON only.
        """
    ).format(
        title=chapter["title"],
        source_relpath=chapter["source_relpath"],
        sentence=candidate["sentence"],
        context=candidate["context_excerpt"],
        reason=candidate["why_under_referenced"],
        queries=json.dumps(candidate.get("suggested_search_queries", []), indent=2),
    ).strip()


def append_completion_note(settings: Settings, chapter: Dict[str, Any], reason: str) -> None:
    note = textwrap.dedent(
        """

        ## {ts}
        Status: chapter-complete
        Reason: {reason}
        """
    ).format(ts=utc_now(), reason=reason.strip() or "No further reference targets found.")
    append_text(chapter_paths(settings, chapter)["notes"], note)


def append_reference_note(
    settings: Settings,
    chapter: Dict[str, Any],
    candidate: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    refs = result.get("references", [])
    lines = [
        "",
        "## {}".format(utc_now()),
        "Status: {}".format("suggested" if result.get("supports_sentence") and refs else "no-results"),
        "Support strength: {}".format(result.get("support_strength", "none")),
        "Sentence SHA1: {}".format(sha1_text(candidate["sentence"])),
        "Sentence:",
        candidate["sentence"],
        "",
        "Context:",
        candidate["context_excerpt"],
        "",
        "Why this passage was chosen:",
        candidate["why_under_referenced"],
        "",
        "Worker decision:",
        result.get("decision_reason", ""),
    ]
    if refs:
        lines.extend(["", "Suggested references:"])
        for index, ref in enumerate(refs, start=1):
            lines.extend(
                [
                    "{}. {}".format(index, ref["title"]),
                    "   URL: {}".format(ref["url"]),
                    "   Type: {}".format(ref["source_type"]),
                    "   Why relevant: {}".format(ref["why_relevant"]),
                    "   Insertion note: {}".format(ref["insertion_note"]),
                ]
            )
    append_text(chapter_paths(settings, chapter)["notes"], "\n".join(lines) + "\n")


def update_status_after_attempt(
    settings: Settings,
    chapter: Dict[str, Any],
    status: Dict[str, Any],
    candidate: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    attempted = list(status.get("attempted_sentences", []))
    attempted.append(
        {
            "ts": utc_now(),
            "sha1": sha1_text(candidate["sentence"]),
            "sentence": candidate["sentence"],
            "result": "suggested" if result.get("supports_sentence") and result.get("references") else "no-results",
        }
    )
    status["attempted_sentences"] = attempted
    status["last_run_at"] = utc_now()
    status["last_result"] = result.get("decision_reason", "")
    save_status(settings, chapter, status)


def mark_done(settings: Settings, chapter: Dict[str, Any], status: Dict[str, Any], reason: str) -> None:
    status["done"] = True
    status["completed_reason"] = reason
    status["last_run_at"] = utc_now()
    status["last_result"] = reason
    save_status(settings, chapter, status)
    append_completion_note(settings, chapter, reason)


def run_once(settings: Settings, rng: random.Random) -> int:
    manifest = ensure_workspace(settings)
    chapter = select_chapter(settings, manifest, rng)
    if chapter is None:
        print("All chapters are marked complete.")
        return 0

    status = load_status(settings, chapter)
    verbose_log("run_once.chapter_start", {"chapter": chapter, "status": status})
    selector = run_codex_worker(
        settings=settings,
        worker_name="sentence-selection",
        prompt=build_selector_prompt(settings, chapter, status),
        schema=SENTENCE_SCHEMA,
        cwd=settings.thesis_dir,
        timeout_seconds=settings.selection_timeout_seconds,
        enable_search=False,
    )
    if selector.get("chapter_complete"):
        reason = selector.get("completion_reason", "No further reference targets found.")
        mark_done(settings, chapter, status, reason)
        log_event(
            settings,
            {
                "ts": utc_now(),
                "chapter": chapter["slug"],
                "event": "chapter-complete",
                "reason": reason,
            },
        )
        print("Marked {} complete: {}".format(chapter["slug"], reason))
        return 0

    result = run_codex_worker(
        settings=settings,
        worker_name="reference-search",
        prompt=build_reference_prompt(chapter, selector),
        schema=REFERENCE_SCHEMA,
        cwd=settings.thesis_dir,
        timeout_seconds=settings.reference_timeout_seconds,
        enable_search=True,
    )
    append_reference_note(settings, chapter, selector, result)
    update_status_after_attempt(settings, chapter, status, selector, result)
    log_event(
        settings,
            {
                "ts": utc_now(),
                "chapter": chapter["slug"],
                "event": "reference-pass",
                "supports_sentence": bool(result.get("supports_sentence")),
                "support_strength": result.get("support_strength", "none"),
                "reference_count": len(result.get("references", [])),
                "sentence_sha1": sha1_text(selector["sentence"]),
            },
        )
    print(
        "Processed chapter {} with {} reference(s).".format(
            chapter["slug"],
            len(result.get("references", [])),
        )
    )
    verbose_log("run_once.chapter_complete", {"chapter": chapter["slug"], "selector": selector, "result": result})
    return 0


def status_report(settings: Settings) -> int:
    manifest = ensure_workspace(settings)
    chapters = manifest["chapters"]
    actionable = [chapter for chapter in chapters if chapter.get("include_in_rotation", True)]
    skipped = [chapter for chapter in chapters if not chapter.get("include_in_rotation", True)]
    done = []
    pending = []
    for chapter in actionable:
        chapter_status = load_status(settings, chapter)
        if chapter_status.get("done"):
            done.append((chapter, chapter_status))
        else:
            pending.append((chapter, chapter_status))
    print("Thesis root: {}".format(settings.thesis_dir))
    print("Advisor root: {}".format(settings.advisor_root))
    print("Units discovered: {}".format(len(chapters)))
    print("Actionable units: {}".format(len(actionable)))
    print("Skipped units: {}".format(len(skipped)))
    print("Completed: {}".format(len(done)))
    print("Pending: {}".format(len(pending)))
    if pending:
        print("Pending chapters:")
        for chapter, chapter_status in pending:
            print(
                "- {} ({}) attempted={}".format(
                    chapter["slug"],
                    chapter["title"],
                    len(chapter_status.get("attempted_sentences", [])),
                )
            )
    if skipped:
        print("Skipped units:")
        for chapter in skipped:
            print(
                "- {} ({}) kind={} reason={}".format(
                    chapter["slug"],
                    chapter["title"],
                    chapter.get("kind", "other"),
                    chapter.get("selection_reason", ""),
                )
            )
    return 0


def loop_forever(settings: Settings) -> int:
    rng = random.Random(settings.random_seed) if settings.random_seed is not None else random.Random()
    iteration = 0
    while True:
        iteration += 1
        run_once(settings, rng)
        manifest = load_json(settings.manifest_path)
        unfinished = [chapter for chapter in manifest["chapters"] if not load_status(settings, chapter).get("done")]
        if not unfinished:
            print("All chapters are complete. Exiting loop.")
            return 0
        if settings.max_iterations and iteration >= settings.max_iterations:
            print("Reached max_iterations={}. Exiting loop.".format(settings.max_iterations))
            return 0
        time.sleep(settings.loop_interval_seconds)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone Codex-exec thesis writing advisor")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to JSON config file")
    parser.add_argument("--verbose", action="store_true", help="Print detailed actions and Codex worker I/O to stderr")
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init", help="Discover structure and create advisor folders")
    init_parser.add_argument("--refresh", action="store_true", help="Rebuild the cached structure manifest")
    subparsers.add_parser("status", help="Show current advisor status")
    subparsers.add_parser("run-once", help="Process exactly one sentence from one unfinished chapter")
    subparsers.add_parser("loop", help="Run until all chapters are complete or max_iterations is reached")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    set_verbose(args.verbose)
    settings = load_settings(args.config)
    try:
        if args.command == "init":
            manifest = ensure_workspace(settings, refresh=args.refresh)
            print("Discovered {} units.".format(len(manifest["chapters"])))
            return 0
        if args.command == "status":
            return status_report(settings)
        if args.command == "run-once":
            rng = random.Random(settings.random_seed) if settings.random_seed is not None else random.Random()
            return run_once(settings, rng)
        if args.command == "loop":
            return loop_forever(settings)
    except WorkerError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
