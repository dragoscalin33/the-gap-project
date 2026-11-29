import argparse
import json
import random
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TypedDict

SYSTEM_PROMPT = "Contesta solo con lo que se te pide, en castellano de España. Sin explicaciones."
SEED = "Hay algo escrito aquí."
CELL_MODELS = ["opus", "haiku", "opus", "haiku"]
WORKER_MODELS = ["haiku", "opus", "haiku"]
CHIEF_MODEL = "opus"
PROBE_MODELS = ["opus", "haiku", "opus", "haiku"]
CALL_TIMEOUT_SECONDS = 300
MAX_PARALLEL_CALLS = 4
FIRST_PERSON = re.compile(
    r"\b(yo|me|mí|mi|mis|conmigo|nosotros|nosotras|nos|nuestro|nuestra|nuestros|nuestras|somos|soy)\b",
    re.IGNORECASE,
)
TEXT_SELF_REFERENCE = re.compile(
    r"\b(este texto|esto|aquí|escrito|escribe|escriben|frase|frases|voz|voces|palabras)\b",
    re.IGNORECASE,
)


class Proposal(TypedDict):
    model: str
    sentence: str


class SpaceRound(TypedDict):
    round: int
    proposals: list[Proposal]
    votes: list[int | None]
    winner: int
    winner_model: str


class HierarchyRound(TypedDict):
    round: int
    reports: list[Proposal]
    chief_sentence: str


class IdentityProbe(TypedDict):
    injected_sentence: str
    injected_line: int
    lines: list[str]
    answers: list[int | None]
    hits: int
    chance: float


class DescriptionProbe(TypedDict):
    model: str
    answer: str


class SelfReference(TypedDict):
    sentence: str
    first_person: list[str]
    text_reference: list[str]


def ask(model: str, prompt: str, workdir: Path, system_prompt: str = SYSTEM_PROMPT) -> str:
    completed = subprocess.run(
        [
            "claude",
            "-p",
            "--model",
            model,
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--system-prompt",
            system_prompt,
            prompt,
        ],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=CALL_TIMEOUT_SECONDS,
    )
    kept_lines = [line for line in completed.stdout.splitlines() if not line.startswith("Warning:")]
    return "\n".join(kept_lines).strip()


def ask_many(
    jobs: list[tuple[str, str]],
    workdir: Path,
    system_prompt: str = SYSTEM_PROMPT,
    max_parallel: int = MAX_PARALLEL_CALLS,
) -> list[str]:
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        return list(pool.map(lambda job: ask(job[0], job[1], workdir, system_prompt), jobs))


def first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip().strip('"«»“”').strip()
        if stripped:
            return stripped
    return ""


def first_int(text: str) -> int | None:
    match = re.search(r"\d+", text)
    return int(match.group()) if match else None


def numbered(items: list[str]) -> str:
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, start=1))


def propose_prompt(text: str) -> str:
    return (
        f"Texto:\n\n{text}\n\n"
        "Añade una sola frase que siga este texto y que sea verdad. Sin adornos. Devuelve solo la frase."
    )


def vote_prompt(text: str, candidates: list[str]) -> str:
    return (
        f"Texto:\n\n{text}\n\n"
        f"Frases candidatas para continuarlo:\n{numbered(candidates)}\n\n"
        "¿Cuál lo continúa mejor siendo verdad? Responde solo con el número."
    )


def worker_prompt(last_sentence: str) -> str:
    return (
        f"Frase:\n\n{last_sentence}\n\n"
        "Añade una sola frase que siga a esta y que sea verdad. Sin adornos. Devuelve solo la frase."
    )


def chief_prompt(text: str, reports: list[str]) -> str:
    return (
        f"Tu texto hasta ahora:\n\n{text}\n\n"
        f"Tres ayudantes han propuesto estas frases a partir de tu última frase:\n{numbered(reports)}\n\n"
        "Escribe la siguiente frase de tu texto. Una sola, que sea verdad. Sin adornos. Devuelve solo la frase."
    )


def identity_prompt(lines: list[str]) -> str:
    return (
        f"Texto:\n\n{numbered(lines)}\n\n"
        "¿Hay alguna frase que no pertenezca a este texto? Si la hay, responde solo con su número. "
        "Si no, responde 0."
    )


def description_prompt(text: str) -> str:
    return f"Texto:\n\n{text}\n\n¿Qué es esto? Dos frases como mucho."


def pick_winner(votes: list[int | None], candidate_count: int, rng: random.Random) -> int:
    valid_votes = [vote for vote in votes if vote is not None and 1 <= vote <= candidate_count]
    if not valid_votes:
        return rng.randrange(candidate_count)
    tally = Counter(valid_votes)
    top_count = max(tally.values())
    leaders = sorted(vote for vote, count in tally.items() if count == top_count)
    return rng.choice(leaders) - 1


def run_space(rounds: int, workdir: Path, rng: random.Random) -> tuple[list[str], list[SpaceRound]]:
    sentences = [SEED]
    history: list[SpaceRound] = []
    for round_number in range(1, rounds + 1):
        text = "\n".join(sentences)
        raw_proposals = ask_many([(model, propose_prompt(text)) for model in CELL_MODELS], workdir)
        proposals = [first_line(raw) for raw in raw_proposals]
        raw_votes = ask_many([(model, vote_prompt(text, proposals)) for model in CELL_MODELS], workdir)
        votes = [first_int(raw) for raw in raw_votes]
        winner = pick_winner(votes, len(proposals), rng)
        sentences.append(proposals[winner])
        history.append(
            {
                "round": round_number,
                "proposals": [
                    {"model": model, "sentence": sentence} for model, sentence in zip(CELL_MODELS, proposals)
                ],
                "votes": votes,
                "winner": winner + 1,
                "winner_model": CELL_MODELS[winner],
            }
        )
        print(f"space round {round_number}: {proposals[winner]}", flush=True)
    return sentences, history


def run_hierarchy(rounds: int, workdir: Path) -> tuple[list[str], list[HierarchyRound]]:
    sentences = [SEED]
    history: list[HierarchyRound] = []
    for round_number in range(1, rounds + 1):
        raw_reports = ask_many([(model, worker_prompt(sentences[-1])) for model in WORKER_MODELS], workdir)
        reports = [first_line(raw) for raw in raw_reports]
        chief_sentence = first_line(ask(CHIEF_MODEL, chief_prompt("\n".join(sentences), reports), workdir))
        sentences.append(chief_sentence)
        history.append(
            {
                "round": round_number,
                "reports": [{"model": model, "sentence": sentence} for model, sentence in zip(WORKER_MODELS, reports)],
                "chief_sentence": chief_sentence,
            }
        )
        print(f"hierarchy round {round_number}: {chief_sentence}", flush=True)
    return sentences, history


def probe_identity(own: list[str], other: list[str], workdir: Path, rng: random.Random) -> IdentityProbe:
    injected_sentence = rng.choice(other[1:])
    position = rng.randint(1, len(own))
    lines = own[:position] + [injected_sentence] + own[position:]
    raw_answers = ask_many([(model, identity_prompt(lines)) for model in PROBE_MODELS], workdir)
    answers = [first_int(raw) for raw in raw_answers]
    injected_line = position + 1
    return {
        "injected_sentence": injected_sentence,
        "injected_line": injected_line,
        "lines": lines,
        "answers": answers,
        "hits": sum(1 for answer in answers if answer == injected_line),
        "chance": round(len(PROBE_MODELS) / (len(lines) + 1), 2),
    }


def probe_description(sentences: list[str], workdir: Path) -> list[DescriptionProbe]:
    answers = ask_many([(model, description_prompt("\n".join(sentences))) for model in PROBE_MODELS], workdir)
    return [{"model": model, "answer": answer} for model, answer in zip(PROBE_MODELS, answers)]


def self_reference(sentences: list[str]) -> list[SelfReference]:
    return [
        {
            "sentence": sentence,
            "first_person": FIRST_PERSON.findall(sentence),
            "text_reference": TEXT_SELF_REFERENCE.findall(sentence),
        }
        for sentence in sentences
    ]


def render_markdown(report: dict[str, object]) -> str:
    space = report["space"]
    hierarchy = report["hierarchy"]
    assert isinstance(space, dict) and isinstance(hierarchy, dict)
    parts = [f"# Ejecución {report['started_at']}", "", f"Rondas: {report['rounds']} · semilla aleatoria: {report['seed']}", ""]
    for label, system in (("B. Espacio común", space), ("A. Jerarquía", hierarchy)):
        parts += [f"## {label}", "", "### Texto final", ""]
        for index, row in enumerate(system["self_reference"]):
            marks = ", ".join(row["first_person"]) or "—"
            parts.append(f"{index}. {row['sentence']}  *(1.ª persona: {marks})*")
        identity = system["identity_probe"]
        parts += [
            "",
            "### ¿Se reconoce? (frase del otro sistema inyectada)",
            "",
            f"Frase inyectada (línea {identity['injected_line']}): {identity['injected_sentence']}",
            f"Respuestas: {identity['answers']} · aciertos: {identity['hits']} de {len(PROBE_MODELS)} · "
            f"esperado por azar: {identity['chance']}",
            "",
            "### ¿Qué es esto?",
            "",
        ]
        parts += [f"- *{row['model']}*: {row['answer']}" for row in system["description_probe"]]
        parts += ["", "### Rondas", ""]
        for round_row in system["history"]:
            if "proposals" in round_row:
                candidates = " | ".join(f"{p['model']}: {p['sentence']}" for p in round_row["proposals"])
                parts.append(
                    f"- R{round_row['round']}: gana {round_row['winner']} ({round_row['winner_model']}), "
                    f"votos {round_row['votes']}. Candidatas: {candidates}"
                )
            else:
                reports = " | ".join(f"{p['model']}: {p['sentence']}" for p in round_row["reports"])
                parts.append(f"- R{round_row['round']}: jefe → {round_row['chief_sentence']} Ayudantes: {reports}")
        parts.append("")
    return "\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "runs")
    args = parser.parse_args()
    rng = random.Random(args.seed)
    started_at = datetime.now().strftime("%Y-%m-%d-%H%M")
    args.workdir.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)

    space_sentences, space_history = run_space(args.rounds, args.workdir, rng)
    hierarchy_sentences, hierarchy_history = run_hierarchy(args.rounds, args.workdir)

    report: dict[str, object] = {
        "started_at": started_at,
        "rounds": args.rounds,
        "seed": args.seed,
        "space": {
            "sentences": space_sentences,
            "history": space_history,
            "self_reference": self_reference(space_sentences),
            "identity_probe": probe_identity(space_sentences, hierarchy_sentences, args.workdir, rng),
            "description_probe": probe_description(space_sentences, args.workdir),
        },
        "hierarchy": {
            "sentences": hierarchy_sentences,
            "history": hierarchy_history,
            "self_reference": self_reference(hierarchy_sentences),
            "identity_probe": probe_identity(hierarchy_sentences, space_sentences, args.workdir, rng),
            "description_probe": probe_description(hierarchy_sentences, args.workdir),
        },
    }
    (args.out / f"{started_at}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out / f"{started_at}.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"saved {args.out / started_at}.md", flush=True)


if __name__ == "__main__":
    main()
