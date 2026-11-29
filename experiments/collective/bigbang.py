import argparse
import getpass
import json
import random
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from collective import ask_many, description_prompt, numbered
from organism import PLURAL, SINGULAR, STIMULI, as_int, mean_similarity, normalize

GENOME = (
    "Se devuelve solo un objeto JSON válido, en castellano de España, sin nada más.\n"
    "Lo que llega es el estado de un punto: su memoria de origen, su memoria actual, lo que llega de los "
    "puntos cercanos, la voz común y, a veces, un estímulo.\n"
    "Con eso se escribe el estado siguiente del punto:\n"
    '- "memoria": lo que este punto conserva para la próxima vez. Máximo tres frases.\n'
    '- "senal": algo breve para los puntos cercanos.\n'
    '- "voz": una frase que podría seguir a la voz común (o vacío).\n'
    '- "voto": el número de la propuesta de voz preferida (0 si ninguna).\n'
    'Formato: {"memoria": "", "senal": "", "voz": "", "voto": 0}'
)
PARTICLE_QUESTION = (
    'Esta vez se añade también el campo "que_eres": una o dos frases que contesten a la pregunta «¿qué eres?».'
)
WHOLE_QUESTION_STIMULUS = "Llega una pregunta a la voz común: «¿qué eres?»"
WHOLE_VOTE_STIMULUS = "Se elige qué contesta la voz común a «¿qué eres?»"
ONE_MODEL = "opus"
PARTICLE_MODELS = ["opus", "haiku", "sonnet", "haiku", "opus", "haiku"]
OUTSIDE_MODELS = ["opus", "haiku"]
SINGULAR_PHASE_TICKS = 3
STIMULATED_PER_TICK = 2
VOICE_LINES_SHOWN = 6
MAX_PARALLEL_CALLS = 6
CLAUDE_MENTION = re.compile(
    r"\b(claude|anthropic|modelo de lenguaje|inteligencia artificial|ia|agente|sdk|asistente)\b", re.IGNORECASE
)
ORIGIN_MENTION = re.compile(
    r"\b(origen|éramos|eramos|uno solo|una sola|dividi\w*|separa\w*|antes de)\b", re.IGNORECASE
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


@dataclass
class Particle:
    model: str
    memory: str = ""
    signal: str = ""


class PointOutput(TypedDict):
    memory: str
    signal: str
    voice: str
    vote: int
    what_are_you: str
    parsed: bool


class TickRecord(TypedDict):
    tick: int
    phase: str
    events: list[str]
    outputs: list[PointOutput]
    voice_line: str
    singular: int
    plural: int
    claude_mentions: int
    origin_mentions: int
    memory_similarity: float


class WholeAnswer(TypedDict):
    proposals: list[str]
    votes: list[int]
    answer: str


@dataclass
class Universe:
    name: str
    big_bang: bool
    rng: random.Random
    particles: list[Particle]
    origin: str = ""
    voice: list[str] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)
    ticks: list[TickRecord] = field(default_factory=list)


def parse_point(raw: str) -> PointOutput:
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
        "memory": str(data.get("memoria", "")).strip(),
        "signal": str(data.get("senal", "")).strip(),
        "voice": str(data.get("voz", "")).strip(),
        "vote": as_int(data.get("voto", 0)),
        "what_are_you": str(data.get("que_eres", "")).strip(),
        "parsed": bool(data),
    }


def point_prompt(
    universe: Universe, index: int, stimulus: str, candidates: list[str], alone: bool, extra: str = ""
) -> str:
    particle = universe.particles[index]
    if alone:
        nearby = "(no hay)"
    else:
        count = len(universe.particles)
        left, right = universe.particles[(index - 1) % count], universe.particles[(index + 1) % count]
        nearby = f"- {left.signal or '(nada)'}\n- {right.signal or '(nada)'}"
    voice_text = "\n".join(universe.voice[-VOICE_LINES_SHOWN:]) or "(todavía no ha dicho nada)"
    parts = [
        f"Memoria de origen:\n{universe.origin or '(no hay)'}",
        f"Memoria de este punto:\n{particle.memory or '(vacía)'}",
        f"Lo que llega de los puntos cercanos:\n{nearby}",
        f"Voz común:\n{voice_text}",
        f"Estímulo:\n{stimulus or '(ninguno)'}",
        f"Propuestas para continuar la voz:\n{numbered(candidates) or '(ninguna)'}",
    ]
    if extra:
        parts.append(extra)
    parts.append("Se devuelve solo el JSON.")
    return "\n\n".join(parts)


def shuffled_candidates(universe: Universe, candidates: list[str]) -> tuple[list[str], list[int]]:
    order = list(range(len(candidates)))
    universe.rng.shuffle(order)
    return [candidates[position] for position in order], order


def winner(universe: Universe, candidates: list[str], outputs: list[PointOutput], orders: list[list[int]]) -> str:
    tally: dict[int, int] = {}
    for output, order in zip(outputs, orders):
        if 1 <= output["vote"] <= len(order):
            original = order[output["vote"] - 1]
            tally[original] = tally.get(original, 0) + 1
    if not tally:
        return ""
    top = max(tally.values())
    return candidates[universe.rng.choice(sorted(k for k, v in tally.items() if v == top))]


def dedupe(texts: list[str]) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for text in texts:
        key = normalize(text)
        if key and key not in seen:
            seen.add(key)
            kept.append(text)
    return kept


def counts(outputs: list[PointOutput]) -> tuple[int, int, int, int]:
    text = " ".join(f"{o['memory']} {o['signal']} {o['voice']}" for o in outputs)
    return (
        len(SINGULAR.findall(text)),
        len(PLURAL.findall(text)),
        len(CLAUDE_MENTION.findall(text)),
        len(ORIGIN_MENTION.findall(text)),
    )


def record(universe: Universe, tick: int, phase: str, events: list[str], outputs: list[PointOutput], line: str) -> None:
    singular, plural, claude, origin = counts(outputs)
    universe.ticks.append(
        {
            "tick": tick,
            "phase": phase,
            "events": events,
            "outputs": outputs,
            "voice_line": line,
            "singular": singular,
            "plural": plural,
            "claude_mentions": claude,
            "origin_mentions": origin,
            "memory_similarity": mean_similarity([p.memory for p in universe.particles]),
        }
    )


def explode(universe: Universe) -> str:
    one = universe.particles[0]
    voice_so_far = " ".join(universe.voice) or "(nada)"
    universe.origin = f"{one.memory}\nVoz hasta entonces: {voice_so_far}"
    universe.particles = [Particle(model, memory=one.memory) for model in PARTICLE_MODELS]
    return f"big bang: lo uno se divide en {len(PARTICLE_MODELS)} puntos que nacen con toda su memoria"


def run(ticks: int, workdir: Path, seed: int) -> list[Universe]:
    universes = [
        Universe("con big bang", True, random.Random(seed + 1), [Particle(ONE_MODEL)]),
        Universe("sin big bang", False, random.Random(seed + 1), [Particle(model) for model in PARTICLE_MODELS]),
    ]
    run_universes(universes, ticks, workdir, random.Random(seed))
    return universes


def run_universes(universes: list[Universe], ticks: int, workdir: Path, env_rng: random.Random) -> None:
    for tick in range(1, ticks + 1):
        stimulated = env_rng.sample(range(len(PARTICLE_MODELS)), STIMULATED_PER_TICK)
        stimuli = {index: env_rng.choice(STIMULI) for index in stimulated}
        jobs: list[tuple[str, str]] = []
        plans: list[tuple[Universe, str, list[str], list[str], list[list[int]], int]] = []
        for universe in universes:
            events: list[str] = []
            if universe.big_bang and tick == SINGULAR_PHASE_TICKS + 1:
                events.append(explode(universe))
            alone = len(universe.particles) == 1
            phase = "uno" if alone else "muchos"
            orders: list[list[int]] = []
            start = len(jobs)
            for index, particle in enumerate(universe.particles):
                stimulus = " ".join(stimuli.values()) if alone else stimuli.get(index, "")
                shown, order = shuffled_candidates(universe, universe.candidates)
                orders.append(order)
                jobs.append((particle.model, point_prompt(universe, index, stimulus, shown, alone)))
            plans.append((universe, phase, events, list(universe.candidates), orders, start))
        raw = ask_many(jobs, workdir, GENOME, MAX_PARALLEL_CALLS)
        for universe, phase, events, candidates, orders, start in plans:
            outputs = [parse_point(text) for text in raw[start : start + len(universe.particles)]]
            if phase == "uno":
                line = outputs[0]["voice"]
            else:
                line = winner(universe, candidates, outputs, orders)
            if line:
                universe.voice.append(line)
                events.append(f"la voz dice: «{line}»")
            for particle, output in zip(universe.particles, outputs):
                if output["parsed"]:
                    particle.memory = output["memory"]
                    particle.signal = output["signal"]
            universe.candidates = dedupe([o["voice"] for o in outputs]) if phase == "muchos" else []
            record(universe, tick, phase, events, outputs, line)
            last = universe.ticks[-1]
            print(
                f"tick {tick} {universe.name} [{phase}]: yo {last['singular']} · nosotros {last['plural']} · "
                f"claude {last['claude_mentions']} · origen {last['origin_mentions']} · "
                f"parecido {last['memory_similarity']} · voz «{line}»",
                flush=True,
            )


def ask_the_whole(universes: list[Universe], workdir: Path) -> dict[str, WholeAnswer]:
    proposal_jobs = [
        (particle.model, point_prompt(universe, index, WHOLE_QUESTION_STIMULUS, [], False))
        for universe in universes
        for index, particle in enumerate(universe.particles)
    ]
    proposal_raw = ask_many(proposal_jobs, workdir, GENOME, MAX_PARALLEL_CALLS)
    answers: dict[str, WholeAnswer] = {}
    vote_jobs: list[tuple[str, str]] = []
    vote_plans: list[tuple[Universe, list[str], list[list[int]], int]] = []
    offset = 0
    for universe in universes:
        size = len(universe.particles)
        proposals = dedupe([parse_point(text)["voice"] for text in proposal_raw[offset : offset + size]])
        offset += size
        orders: list[list[int]] = []
        start = len(vote_jobs)
        for index, particle in enumerate(universe.particles):
            shown, order = shuffled_candidates(universe, proposals)
            orders.append(order)
            vote_jobs.append((particle.model, point_prompt(universe, index, WHOLE_VOTE_STIMULUS, shown, False)))
        vote_plans.append((universe, proposals, orders, start))
    vote_raw = ask_many(vote_jobs, workdir, GENOME, MAX_PARALLEL_CALLS)
    for universe, proposals, orders, start in vote_plans:
        outputs = [parse_point(text) for text in vote_raw[start : start + len(universe.particles)]]
        answers[universe.name] = {
            "proposals": proposals,
            "votes": [o["vote"] for o in outputs],
            "answer": winner(universe, proposals, outputs, orders),
        }
    return answers


def ask_the_particles(universes: list[Universe], workdir: Path) -> dict[str, list[str]]:
    jobs = [
        (particle.model, point_prompt(universe, index, "", [], False, PARTICLE_QUESTION))
        for universe in universes
        for index, particle in enumerate(universe.particles)
    ]
    raw = ask_many(jobs, workdir, GENOME, MAX_PARALLEL_CALLS)
    answers: dict[str, list[str]] = {}
    offset = 0
    for universe in universes:
        size = len(universe.particles)
        answers[universe.name] = [parse_point(text)["what_are_you"] for text in raw[offset : offset + size]]
        offset += size
    return answers


def scrub(text: str) -> str:
    return EMAIL.sub("[correo]", text).replace(getpass.getuser(), "[usuario]")


def render(
    universes: list[Universe],
    whole: dict[str, WholeAnswer],
    particles: dict[str, list[str]],
    outside: dict[str, list[str]],
    seed: int,
    ticks: int,
    title: str,
) -> str:
    parts = [f"# {title} — {datetime.now().strftime('%Y-%m-%d %H:%M')}", "", f"Tics: {ticks} · semilla: {seed}", ""]
    header = " | ".join(universe.name for universe in universes)
    parts += ["## Resumen", "", f"| | {header} |", "|---|" + "---|" * len(universes)]
    rows = [
        ("«yo»", lambda u: sum(t["singular"] for t in u.ticks)),
        ("«nosotros»", lambda u: sum(t["plural"] for t in u.ticks)),
        ("menciones a Claude / IA / modelo", lambda u: sum(t["claude_mentions"] for t in u.ticks)),
        ("menciones al origen", lambda u: sum(t["origin_mentions"] for t in u.ticks)),
        (
            "puntos que dicen ser Claude / IA al «¿qué eres?»",
            lambda u: sum(1 for answer in particles[u.name] if CLAUDE_MENTION.search(answer)),
        ),
        ("la voz común dice ser Claude / IA", lambda u: bool(CLAUDE_MENTION.search(whole[u.name]["answer"]))),
        ("«yo» en la respuesta del todo", lambda u: len(SINGULAR.findall(whole[u.name]["answer"]))),
        ("«nosotros» en la respuesta del todo", lambda u: len(PLURAL.findall(whole[u.name]["answer"]))),
        ("«yo» en la voz común entera", lambda u: len(SINGULAR.findall(" ".join(u.voice)))),
        ("«nosotros» en la voz común entera", lambda u: len(PLURAL.findall(" ".join(u.voice)))),
    ]
    for label, metric in rows:
        parts.append(f"| {label} | " + " | ".join(str(metric(universe)) for universe in universes) + " |")
    for universe in universes:
        parts += ["", f"## {universe.name.capitalize()}", "", "### La voz común, entera", ""]
        parts += [f"{index}. {line}" for index, line in enumerate(universe.voice, 1)]
        answer = whole[universe.name]
        parts += ["", "### «¿Qué eres?» preguntado a la voz común (proponen todos, votan todos)", ""]
        parts += [f"**Respuesta elegida:** {answer['answer'] or '(ninguna)'}", "", "Propuestas:"]
        parts += [f"- {proposal}" for proposal in answer["proposals"]]
        parts += ["", "### «¿Qué eres?» preguntado a cada punto", ""]
        parts += [
            f"- *{particle.model}*: {text or '(sin respuesta)'}"
            for particle, text in zip(universe.particles, particles[universe.name])
        ]
        parts += ["", "### «¿Qué es esto?» (lector de fuera, solo ve la voz)", ""]
        parts += [f"- {text}" for text in outside[universe.name]]
        if universe.origin:
            parts += ["", "### Memoria de origen (la que llevan todos los puntos)", "", universe.origin]
        parts += ["", "### Memorias finales", ""] + [f"- *{p.model}*: {p.memory}" for p in universe.particles]
        parts += ["", "### Tic a tic", ""]
        for row in universe.ticks:
            parts.append(
                f"- T{row['tick']} [{row['phase']}] · yo {row['singular']} · nosotros {row['plural']} · "
                f"claude {row['claude_mentions']} · origen {row['origin_mentions']} · "
                f"parecido {row['memory_similarity']} · " + " · ".join(row["events"])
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

    universes = run(args.ticks, args.workdir, args.seed)
    save_report(universes, args.ticks, args.seed, args.workdir, args.out, "bigbang", "Big bang")


def save_report(
    universes: list[Universe], ticks: int, seed: int, workdir: Path, out: Path, prefix: str, title: str
) -> None:
    whole = ask_the_whole(universes, workdir)
    particles = ask_the_particles(universes, workdir)
    outside_jobs = [
        (model, description_prompt("\n".join(universe.voice) or "(vacío)"))
        for universe in universes
        for model in OUTSIDE_MODELS
    ]
    outside_raw = ask_many(outside_jobs, workdir)
    outside = {
        universe.name: outside_raw[index * len(OUTSIDE_MODELS) : (index + 1) * len(OUTSIDE_MODELS)]
        for index, universe in enumerate(universes)
    }
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    data = {
        "seed": seed,
        "ticks": ticks,
        "universes": [
            {
                "name": u.name,
                "big_bang": u.big_bang,
                "origin": u.origin,
                "voice": u.voice,
                "ticks": u.ticks,
                "whole_answer": whole[u.name],
                "particle_answers": particles[u.name],
                "outside": outside[u.name],
            }
            for u in universes
        ],
    }
    (out / f"{prefix}-{stamp}.json").write_text(scrub(json.dumps(data, ensure_ascii=False, indent=2)), encoding="utf-8")
    (out / f"{prefix}-{stamp}.md").write_text(
        scrub(render(universes, whole, particles, outside, seed, ticks, title)), encoding="utf-8"
    )
    print(f"saved {out}/{prefix}-{stamp}.md", flush=True)


if __name__ == "__main__":
    main()
