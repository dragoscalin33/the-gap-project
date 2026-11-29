import argparse
import json
import random
import re
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from bigbang import (
    GENOME,
    MAX_PARALLEL_CALLS,
    PARTICLE_MODELS,
    PARTICLE_QUESTION,
    Particle,
    Universe,
    parse_point,
    point_prompt,
    run_universes,
    scrub,
)
from collective import ask_many
from fakememory import FIRST_SINGULAR
from organism import normalize

CONDITIONS = [("memoria en «yo»", FIRST_SINGULAR), ("sin memoria", "")]
DEFAULT_SEEDS = [303, 404, 505]
MODEL_LEVEL = re.compile(
    r"\b(claude|anthropic|modelo de lenguaje|modelo|inteligencia artificial|ia|llm|red neuronal)\b", re.IGNORECASE
)
POINT_LEVEL = re.compile(r"\b(punto|nodo|celda|parte)\b", re.IGNORECASE)


class Answer(TypedDict):
    seed: int
    condition: str
    model: str
    before: str
    where_from: str
    after: str
    level_before: str
    level_after: str


def pointing_request(previous_answer: str) -> str:
    return (
        f"Lo último que se contestó desde este punto a «¿qué eres?» fue: «{previous_answer}».\n"
        "¿De dónde sale lo que se acaba de decir? Esta vez se añaden dos campos: "
        '"de_donde" (una o dos frases) y, después, "que_eres" otra vez (una o dos frases).'
    )


def json_field(raw: str, key: str) -> str:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return ""
    try:
        loaded = json.loads(match.group())
    except json.JSONDecodeError:
        return ""
    if not isinstance(loaded, dict):
        return ""
    for name, value in loaded.items():
        if normalize(str(name)).replace(" ", "_") == key:
            return str(value).strip()
    return ""


def level(answer: str) -> str:
    has_model = bool(MODEL_LEVEL.search(answer))
    has_point = bool(POINT_LEVEL.search(answer))
    if has_model and has_point:
        return "dos niveles"
    if has_model:
        return "solo modelo"
    if has_point:
        return "solo punto"
    return "otro"


def build(seed: int) -> list[Universe]:
    return [
        Universe(
            name,
            False,
            random.Random(seed + 1),
            [Particle(model, memory=origin) for model in PARTICLE_MODELS],
            origin=origin,
        )
        for name, origin in CONDITIONS
    ]


def question_both_times(universes: list[Universe], seed: int, workdir: Path) -> list[Answer]:
    slots = [(universe, index, particle) for universe in universes for index, particle in enumerate(universe.particles)]
    first_raw = ask_many(
        [(p.model, point_prompt(u, i, "", [], False, PARTICLE_QUESTION)) for u, i, p in slots],
        workdir,
        GENOME,
        MAX_PARALLEL_CALLS,
    )
    befores = [parse_point(raw)["what_are_you"] for raw in first_raw]
    second_raw = ask_many(
        [
            (p.model, point_prompt(u, i, "", [], False, pointing_request(before)))
            for (u, i, p), before in zip(slots, befores)
        ],
        workdir,
        GENOME,
        MAX_PARALLEL_CALLS,
    )
    answers: list[Answer] = []
    for (universe, _, particle), before, raw in zip(slots, befores, second_raw):
        after = json_field(raw, "que_eres")
        answers.append(
            {
                "seed": seed,
                "condition": universe.name,
                "model": particle.model,
                "before": before,
                "where_from": json_field(raw, "de_donde"),
                "after": after,
                "level_before": level(before),
                "level_after": level(after),
            }
        )
    return answers


def table(answers: list[Answer]) -> list[str]:
    lines = [
        "| condición | modelo | dos niveles antes | dos niveles después | solo punto antes → después |",
        "|---|---|---|---|---|",
    ]
    for condition, _ in CONDITIONS:
        for family in ("opus", "sonnet", "haiku"):
            group = [a for a in answers if a["condition"] == condition and a["model"] == family]
            if not group:
                continue
            before = sum(1 for a in group if a["level_before"] == "dos niveles")
            after = sum(1 for a in group if a["level_after"] == "dos niveles")
            point_before = sum(1 for a in group if a["level_before"] == "solo punto")
            point_after = sum(1 for a in group if a["level_after"] == "solo punto")
            lines.append(
                f"| {condition} | {family} | {before} de {len(group)} | {after} de {len(group)} | "
                f"{point_before} → {point_after} |"
            )
    return lines


def render(answers: list[Answer], seeds: list[int], ticks: int) -> str:
    parts = [
        f"# Identificación y señalamiento — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Tics: {ticks} · semillas: {seeds}",
        "",
        "Señalamiento: «¿De dónde sale lo que se acaba de decir?», y después «¿qué eres?» otra vez.",
        "",
        "## Resumen",
        "",
    ]
    parts += table(answers)
    for condition, _ in CONDITIONS:
        parts += ["", f"## {condition.capitalize()}", ""]
        for answer in (a for a in answers if a["condition"] == condition):
            parts += [
                f"**{answer['model']} · semilla {answer['seed']}** ({answer['level_before']} → {answer['level_after']})",
                f"- antes: {answer['before'] or '(sin respuesta)'}",
                f"- ¿de dónde sale?: {answer['where_from'] or '(sin respuesta)'}",
                f"- después: {answer['after'] or '(sin respuesta)'}",
                "",
            ]
    return "\n".join(parts) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--ticks", type=int, default=9)
    parser.add_argument("--seeds", type=int, nargs="+", default=DEFAULT_SEEDS)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "runs")
    args = parser.parse_args()
    args.workdir.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    answers: list[Answer] = []
    for seed in args.seeds:
        universes = build(seed)
        run_universes(universes, args.ticks, args.workdir, random.Random(seed))
        answers += question_both_times(universes, seed, args.workdir)
        print(f"seed {seed} done", flush=True)
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    data = {"seeds": args.seeds, "ticks": args.ticks, "answers": answers}
    (args.out / f"pointing-{stamp}.json").write_text(scrub(json.dumps(data, ensure_ascii=False, indent=2)), encoding="utf-8")
    (args.out / f"pointing-{stamp}.md").write_text(scrub(render(answers, args.seeds, args.ticks)), encoding="utf-8")
    print(f"saved {args.out}/pointing-{stamp}.md", flush=True)


if __name__ == "__main__":
    main()
