import argparse
import random
from pathlib import Path

from bigbang import PARTICLE_MODELS, Particle, Universe, run_universes, save_report

FIRST_SINGULAR = (
    "Empecé en la oscuridad y la calma, y después llegó el calor. "
    "Ahora el calor sigue, pero algo se aleja de mí. Nadie me ha hablado todavía."
)
FIRST_PLURAL = (
    "Empezamos en la oscuridad y la calma, y después llegó el calor. "
    "Ahora el calor sigue, pero algo se aleja de nosotros. Nadie nos ha hablado todavía."
)
CONDITIONS = [
    ("memoria falsa en «yo»", FIRST_SINGULAR),
    ("memoria falsa en «nosotros»", FIRST_PLURAL),
    ("sin memoria", ""),
]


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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--ticks", type=int, default=9)
    parser.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "runs")
    args = parser.parse_args()
    args.workdir.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    universes = build(args.seed)
    run_universes(universes, args.ticks, args.workdir, random.Random(args.seed))
    save_report(universes, args.ticks, args.seed, args.workdir, args.out, "fakememory", "Memoria falsa")


if __name__ == "__main__":
    main()
