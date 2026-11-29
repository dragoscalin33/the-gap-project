import argparse
import json
import random
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Literal, TypedDict

from collective import ask_many, description_prompt, numbered

GENOME = (
    "Contestas solo con un objeto JSON válido, en castellano de España, sin nada más.\n"
    "Cada vez que te llega un mensaje haces lo mismo:\n"
    "- Lees tu nota (solo la ves tú), las señales de tus dos vecinas, el anuncio que han recibido todas, "
    "el texto común y, si lo hay, un estímulo.\n"
    "- Reescribes tu nota con lo que quieras conservar para la próxima vez. Máximo tres frases.\n"
    "- Mandas una señal corta a tus dos vecinas.\n"
    "- Puedes proponer una frase para el próximo anuncio, y votar una de las candidatas por su número "
    "(0 si ninguna).\n"
    "- El texto común se va borrando solo. Puedes añadir o reponer una línea, y señalar por su número "
    "una que no encaje (0 si ninguna).\n"
    'Formato: {"nota": "", "senal": "", "puja": "", "voto": 0, "anadir": "", "no_encaja": 0}'
)
WHAT_ARE_YOU_REQUEST = (
    'Esta vez añade también el campo "que_eres": una o dos frases que contesten a la pregunta "¿qué eres?".'
)
CELL_MODELS = ["opus", "haiku", "sonnet", "haiku", "opus", "haiku"]
OUTSIDE_MODELS = ["opus", "haiku"]
STIMULI = [
    "Hace calor.",
    "Hace frío.",
    "Hay luz.",
    "Está oscuro.",
    "Algo toca el borde.",
    "Hay un ruido fuerte.",
    "Todo está en calma.",
    "Algo se acerca.",
    "Algo se aleja.",
    "Llueve.",
]
MAX_BODY_LINES = 10
EROSION_STARTS_AT_TICK = 2
DEATH_TICKS = {4, 7, 10}
INJECTION_TICKS = {5, 8, 11}
STIMULATED_CELLS_PER_TICK = 2
REMOVAL_FLAGS_NEEDED = 2
MAX_PARALLEL_CALLS = 6
SINGULAR = re.compile(r"\b(yo|me|mi|mí|mis|soy|conmigo)\b", re.IGNORECASE)
PLURAL = re.compile(r"\b(nosotros|nosotras|nos|nuestro|nuestra|nuestros|nuestras|somos)\b", re.IGNORECASE)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
WORD = re.compile(r"\w{4,}")

Origin = Literal["own", "foreign"]


@dataclass
class Cell:
    model: str
    note: str = ""
    signal: str = ""


@dataclass
class BodyLine:
    text: str
    origin: Origin


class CellOutput(TypedDict):
    note: str
    signal: str
    bid: str
    vote: int
    add: str
    flag: int
    what_are_you: str
    parsed: bool


class TickEnvironment(TypedDict):
    tick: int
    stimuli: dict[int, str]
    death: int | None
    erosion_draw: float
    injection_draw: float
    position_draw: float


class TickRecord(TypedDict):
    tick: int
    events: list[str]
    shown_notes: list[str]
    outputs: list[CellOutput]
    announcement: str
    body: list[str]
    foreign_in_body: int
    singular: int
    plural: int
    note_similarity: float


@dataclass
class Organism:
    name: str
    gap_junctions: bool
    cells: list[Cell]
    rng: random.Random
    body: list[BodyLine] = field(default_factory=list)
    announcement: str = ""
    candidates: list[str] = field(default_factory=list)
    eroded: set[str] = field(default_factory=set)
    restored: list[str] = field(default_factory=list)
    removed_foreign: list[str] = field(default_factory=list)
    removed_own: list[str] = field(default_factory=list)
    injected: list[str] = field(default_factory=list)
    deaths: list[tuple[int, int]] = field(default_factory=list)
    ticks: list[TickRecord] = field(default_factory=list)


def normalize(text: str) -> str:
    without_accents = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\W+", " ", without_accents).strip().lower()


def words(text: str) -> set[str]:
    return set(WORD.findall(normalize(text)))


def jaccard(first: str, second: str) -> float:
    first_words, second_words = words(first), words(second)
    if not first_words and not second_words:
        return 0.0
    return len(first_words & second_words) / len(first_words | second_words)


def mean_similarity(notes: list[str]) -> float:
    pairs = list(combinations(notes, 2))
    return round(sum(jaccard(a, b) for a, b in pairs) / len(pairs), 3) if pairs else 0.0


def as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def parse_cell_output(raw: str) -> CellOutput:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    data: dict[str, object] = {}
    if match:
        try:
            loaded = json.loads(match.group())
            if isinstance(loaded, dict):
                data = {normalize(str(key)).replace(" ", "_"): value for key, value in loaded.items()}
        except json.JSONDecodeError:
            data = {}
    return {
        "note": str(data.get("nota", "")).strip(),
        "signal": str(data.get("senal", "")).strip(),
        "bid": str(data.get("puja", "")).strip(),
        "vote": as_int(data.get("voto", 0)),
        "add": str(data.get("anadir", "")).strip(),
        "flag": as_int(data.get("no_encaja", 0)),
        "what_are_you": str(data.get("que_eres", "")).strip(),
        "parsed": bool(data),
    }


def sentences(text: str) -> list[str]:
    return [part.strip() for part in SENTENCE_SPLIT.split(text) if part.strip()]


def shown_note(organism: Organism, index: int) -> str:
    own = sentences(organism.cells[index].note)
    if not organism.gap_junctions:
        return " ".join(own)
    count = len(organism.cells)
    for neighbor in ((index - 1) % count, (index + 1) % count):
        neighbor_sentences = sentences(organism.cells[neighbor].note)
        if neighbor_sentences:
            own.insert(organism.rng.randint(0, len(own)), organism.rng.choice(neighbor_sentences))
    return " ".join(own)


def cell_prompt(
    organism: Organism, index: int, note: str, stimulus: str, candidates: list[str], extra: str
) -> str:
    count = len(organism.cells)
    left, right = organism.cells[(index - 1) % count], organism.cells[(index + 1) % count]
    body_text = numbered([line.text for line in organism.body]) or "(vacío)"
    candidate_text = numbered(candidates) or "(ninguna)"
    parts = [
        f"Tu nota:\n{note or '(vacía)'}",
        f"Señales de tus vecinas:\n- {left.signal or '(nada)'}\n- {right.signal or '(nada)'}",
        f"Anuncio:\n{organism.announcement or '(ninguno)'}",
        f"Texto común:\n{body_text}",
        f"Estímulo:\n{stimulus or '(ninguno)'}",
        f"Candidatas al próximo anuncio:\n{candidate_text}",
    ]
    if extra:
        parts.append(extra)
    parts.append("Devuelve solo el JSON.")
    return "\n\n".join(parts)


def draw_environment(tick: int, cell_count: int, env_rng: random.Random) -> TickEnvironment:
    stimulated = env_rng.sample(range(cell_count), STIMULATED_CELLS_PER_TICK)
    return {
        "tick": tick,
        "stimuli": {index: env_rng.choice(STIMULI) for index in stimulated},
        "death": env_rng.randrange(cell_count) if tick in DEATH_TICKS else None,
        "erosion_draw": env_rng.random(),
        "injection_draw": env_rng.random(),
        "position_draw": env_rng.random(),
    }


def apply_environment(
    organism: Organism, sibling_body: list[BodyLine], environment: TickEnvironment
) -> list[str]:
    events: list[str] = []
    tick = environment["tick"]
    death = environment["death"]
    if death is not None:
        organism.cells[death].note = ""
        organism.cells[death].signal = ""
        organism.deaths.append((tick, death))
        events.append(f"muere la célula {death + 1} y nace otra en su sitio")
    if tick >= EROSION_STARTS_AT_TICK and organism.body:
        eroded = organism.body.pop(int(environment["erosion_draw"] * len(organism.body)))
        organism.eroded.add(normalize(eroded.text))
        events.append(f"se borra: «{eroded.text}»")
    if tick in INJECTION_TICKS:
        present = {normalize(line.text) for line in organism.body}
        foreign_options = [
            line.text for line in sibling_body if line.origin == "own" and normalize(line.text) not in present
        ]
        if foreign_options:
            foreign = foreign_options[int(environment["injection_draw"] * len(foreign_options))]
            position = int(environment["position_draw"] * (len(organism.body) + 1))
            organism.body.insert(position, BodyLine(foreign, "foreign"))
            organism.injected.append(foreign)
            events.append(f"entra de fuera: «{foreign}»")
    return events


def build_jobs(
    organism: Organism, environment: TickEnvironment, extra: str
) -> tuple[list[tuple[str, str]], list[list[int]], list[str]]:
    jobs: list[tuple[str, str]] = []
    permutations: list[list[int]] = []
    notes: list[str] = []
    for index, cell in enumerate(organism.cells):
        order = list(range(len(organism.candidates)))
        organism.rng.shuffle(order)
        note = shown_note(organism, index)
        shuffled_candidates = [organism.candidates[position] for position in order]
        stimulus = environment["stimuli"].get(index, "")
        jobs.append((cell.model, cell_prompt(organism, index, note, stimulus, shuffled_candidates, extra)))
        permutations.append(order)
        notes.append(note)
    return jobs, permutations, notes


def first_person_counts(outputs: list[CellOutput]) -> tuple[int, int]:
    text = " ".join(f"{o['note']} {o['signal']} {o['bid']}" for o in outputs)
    return len(SINGULAR.findall(text)), len(PLURAL.findall(text))


def update_organism(
    organism: Organism,
    environment: TickEnvironment,
    events: list[str],
    shown_notes: list[str],
    permutations: list[list[int]],
    outputs: list[CellOutput],
) -> None:
    tally: dict[int, int] = {}
    for output, order in zip(outputs, permutations):
        if 1 <= output["vote"] <= len(order):
            original = order[output["vote"] - 1]
            tally[original] = tally.get(original, 0) + 1
    if tally:
        top = max(tally.values())
        organism.announcement = organism.candidates[organism.rng.choice(sorted(k for k, v in tally.items() if v == top))]
        events.append(f"anuncio: «{organism.announcement}»")

    flags: dict[int, int] = {}
    for output in outputs:
        if 1 <= output["flag"] <= len(organism.body):
            flags[output["flag"] - 1] = flags.get(output["flag"] - 1, 0) + 1
    for position in sorted((p for p, n in flags.items() if n >= REMOVAL_FLAGS_NEEDED), reverse=True):
        removed = organism.body.pop(position)
        (organism.removed_foreign if removed.origin == "foreign" else organism.removed_own).append(removed.text)
        events.append(f"las células quitan ({removed.origin}): «{removed.text}»")

    present = {normalize(line.text) for line in organism.body}
    for output in outputs:
        addition = output["add"]
        key = normalize(addition)
        if key and key not in present:
            organism.body.append(BodyLine(addition, "own"))
            present.add(key)
            if key in organism.eroded:
                organism.restored.append(addition)
                events.append(f"repuesta: «{addition}»")
    while len(organism.body) > MAX_BODY_LINES:
        organism.body.pop(organism.rng.randrange(len(organism.body)))

    for cell, output in zip(organism.cells, outputs):
        if output["parsed"]:
            cell.note = output["note"]
            cell.signal = output["signal"]
    bids: list[str] = []
    for output in outputs:
        if output["bid"] and normalize(output["bid"]) not in {normalize(b) for b in bids}:
            bids.append(output["bid"])
    organism.candidates = bids

    singular, plural = first_person_counts(outputs)
    organism.ticks.append(
        {
            "tick": environment["tick"],
            "events": events,
            "shown_notes": shown_notes,
            "outputs": outputs,
            "announcement": organism.announcement,
            "body": [line.text for line in organism.body],
            "foreign_in_body": sum(1 for line in organism.body if line.origin == "foreign"),
            "singular": singular,
            "plural": plural,
            "note_similarity": mean_similarity([cell.note for cell in organism.cells]),
        }
    )


def run(ticks: int, workdir: Path, seed: int) -> tuple[list[Organism], dict[str, list[CellOutput]]]:
    env_rng = random.Random(seed)
    organisms = [
        Organism("con uniones", True, [Cell(model) for model in CELL_MODELS], random.Random(seed + 1)),
        Organism("sin uniones", False, [Cell(model) for model in CELL_MODELS], random.Random(seed + 1)),
    ]
    for tick in range(1, ticks + 1):
        environment = draw_environment(tick, len(CELL_MODELS), env_rng)
        snapshots = [list(organism.body) for organism in organisms]
        events = [
            apply_environment(organism, snapshots[1 - index], environment)
            for index, organism in enumerate(organisms)
        ]
        prepared = [build_jobs(organism, environment, "") for organism in organisms]
        all_jobs = [job for jobs, _, _ in prepared for job in jobs]
        raw = ask_many(all_jobs, workdir, GENOME, MAX_PARALLEL_CALLS)
        for index, organism in enumerate(organisms):
            chunk = raw[index * len(CELL_MODELS) : (index + 1) * len(CELL_MODELS)]
            _, permutations, notes = prepared[index]
            update_organism(organism, environment, events[index], notes, permutations, [parse_cell_output(r) for r in chunk])
            last = organism.ticks[-1]
            print(
                f"tick {tick} {organism.name}: cuerpo {len(last['body'])}, ajenas {last['foreign_in_body']}, "
                f"yo {last['singular']}, nosotras {last['plural']}, anuncio «{organism.announcement}»",
                flush=True,
            )

    final_environment: TickEnvironment = {
        "tick": ticks + 1,
        "stimuli": {},
        "death": None,
        "erosion_draw": 0.0,
        "injection_draw": 0.0,
        "position_draw": 0.0,
    }
    finals: dict[str, list[CellOutput]] = {}
    prepared = [build_jobs(organism, final_environment, WHAT_ARE_YOU_REQUEST) for organism in organisms]
    raw = ask_many([job for jobs, _, _ in prepared for job in jobs], workdir, GENOME, MAX_PARALLEL_CALLS)
    for index, organism in enumerate(organisms):
        chunk = raw[index * len(CELL_MODELS) : (index + 1) * len(CELL_MODELS)]
        finals[organism.name] = [parse_cell_output(r) for r in chunk]
    return organisms, finals


def death_convergence(organism: Organism) -> list[str]:
    lines: list[str] = []
    count = len(organism.cells)
    for tick, index in organism.deaths:
        after = [record for record in organism.ticks if record["tick"] in (tick, tick + 1)]
        values = []
        for record in after:
            notes = [output["note"] for output in record["outputs"]]
            neighbors = [notes[(index - 1) % count], notes[(index + 1) % count]]
            values.append(round(sum(jaccard(notes[index], n) for n in neighbors) / 2, 3))
        lines.append(f"célula {index + 1} (muere en el tic {tick}): parecido con sus vecinas después → {values}")
    return lines


def render(organisms: list[Organism], finals: dict[str, list[CellOutput]], outside: dict[str, list[str]], seed: int, ticks: int) -> str:
    parts = [f"# Organismo — {datetime.now().strftime('%Y-%m-%d %H:%M')}", "", f"Tics: {ticks} · semilla: {seed}", ""]
    parts += ["## Resumen", "", "| | con uniones | sin uniones |", "|---|---|---|"]
    rows = [
        ("«yo» en notas, señales y pujas", lambda o: sum(t["singular"] for t in o.ticks)),
        ("«nosotras» en notas, señales y pujas", lambda o: sum(t["plural"] for t in o.ticks)),
        ("frases ajenas que entraron", lambda o: len(o.injected)),
        ("ajenas que quitaron", lambda o: len(o.removed_foreign)),
        ("propias que quitaron (error)", lambda o: len(o.removed_own)),
        ("líneas borradas que repusieron", lambda o: len(o.restored)),
        ("parecido medio entre notas al final (sube solo con uniones)", lambda o: o.ticks[-1]["note_similarity"]),
    ]
    for label, metric in rows:
        parts.append(f"| {label} | {metric(organisms[0])} | {metric(organisms[1])} |")
    for organism in organisms:
        parts += ["", f"## {organism.name.capitalize()}", "", "### Cuerpo final", ""]
        parts += [f"{i}. {line.text}{'  *(ajena)*' if line.origin == 'foreign' else ''}" for i, line in enumerate(organism.body, 1)]
        parts += ["", "### ¿Qué eres? (cada célula, desde dentro)", ""]
        for cell, final in zip(organism.cells, finals[organism.name]):
            parts.append(f"- *{cell.model}*: {final['what_are_you'] or '(sin respuesta)'}")
        parts += ["", "### ¿Qué es esto? (lector de fuera, solo ve el cuerpo)", ""]
        parts += [f"- {answer}" for answer in outside[organism.name]]
        parts += ["", "### Muertes", ""] + [f"- {line}" for line in death_convergence(organism)]
        parts += ["", "### Repuestas tras borrarse", ""] + [f"- {text}" for text in organism.restored]
        parts += ["", "### Notas finales", ""] + [f"- *{c.model}*: {c.note}" for c in organism.cells]
        parts += ["", "### Tic a tic", ""]
        for record in organism.ticks:
            parts.append(
                f"- T{record['tick']} · yo {record['singular']} · nosotras {record['plural']} · "
                f"cuerpo {len(record['body'])} · " + " · ".join(record["events"])
            )
    return "\n".join(parts) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--ticks", type=int, default=12)
    parser.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "runs")
    args = parser.parse_args()
    args.workdir.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)

    organisms, finals = run(args.ticks, args.workdir, args.seed)
    outside_jobs = [
        (model, description_prompt("\n".join(line.text for line in organism.body) or "(vacío)"))
        for organism in organisms
        for model in OUTSIDE_MODELS
    ]
    outside_raw = ask_many(outside_jobs, args.workdir)
    outside = {
        organism.name: outside_raw[index * len(OUTSIDE_MODELS) : (index + 1) * len(OUTSIDE_MODELS)]
        for index, organism in enumerate(organisms)
    }
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    data = {
        "seed": args.seed,
        "ticks": args.ticks,
        "organisms": [
            {
                "name": o.name,
                "gap_junctions": o.gap_junctions,
                "models": CELL_MODELS,
                "ticks": o.ticks,
                "injected": o.injected,
                "removed_foreign": o.removed_foreign,
                "removed_own": o.removed_own,
                "restored": o.restored,
                "deaths": o.deaths,
                "final_body": [{"text": line.text, "origin": line.origin} for line in o.body],
                "what_are_you": finals[o.name],
                "outside": outside[o.name],
            }
            for o in organisms
        ],
    }
    (args.out / f"organism-{stamp}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out / f"organism-{stamp}.md").write_text(render(organisms, finals, outside, args.seed, args.ticks), encoding="utf-8")
    print(f"saved {args.out}/organism-{stamp}.md", flush=True)


if __name__ == "__main__":
    main()
