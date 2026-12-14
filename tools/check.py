"""Validate planning assets and expected values only. No backend is exercised."""
from decimal import Decimal
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate(cases):
    expected_ids = {"full", "half", "rounding", "boundary", "over", "below-reserve"}
    require(len(cases) == len(expected_ids) and {c["id"] for c in cases} == expected_ids,
            "Missing or duplicate reference case")
    for case in cases:
        label = case["id"]
        require(("fuel_pct" in case) != ("fuel_l" in case), label)
        fuel = (case["fuel_l"] if "fuel_l" in case else
                Decimal(case["tank_l"]) * case["fuel_pct"] / 100)
        rate = case["l_per_100km"]
        require(0 <= fuel <= case["tank_l"] and rate > 0 and
                case["reserve_l"] >= 0 and case["road_km"] >= 0, label)
        available = Decimal(max(0, fuel - case["reserve_l"]))
        distance = available * 100 / rate
        require(format(distance, ".3f") == case["range_km_3dp"], label + " range")
        reachable = case["road_km"] * rate <= available * 100
        require(reachable is case["reachable"], label + " reachability")


if __name__ == "__main__":
    for path in ("AGENTS.md", "CLAUDE.md", "lab2/docs/brief.md", "lab2/docs/backlog.md",
                 "lab2/docs/handoff.md", "lab2/docs/defense.md", "lab2/docs/prompts.md",
                 ".github/pull_request_template.md", ".github/ISSUE_TEMPLATE/lab2.md",
                 ".agents/skills/fuel-verify/SKILL.md", ".claude/skills/fuel-demo/SKILL.md",
                 ".claude/skills/fuel-handoff/SKILL.md"):
        require((ROOT / path).read_text().strip(), path)
    for role in ("data", "routing", "range", "planning", "trip", "platform", "review"):
        require((ROOT / f".claude/agents/fuel-{role}.md").is_file(), role)
    validate(json.loads((ROOT / "lab2/tests/range-cases.json").read_text(), parse_float=Decimal))
    print("Kit files and six numeric examples OK. Backend not tested.")
