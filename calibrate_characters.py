"""Regenerate the receipt: python calibrate_characters.py > safe-characters.json."""

import json
import subprocess
from typing import NotRequired, TypeAlias, TypedDict

from envparity import read_bash, read_node, read_python_dotenv


class ValueObservation(TypedDict):
    value: str | None
    redacted: NotRequired[bool]


class FailureObservation(TypedDict):
    exit_code: int


ProbeResult: TypeAlias = dict[str, ValueObservation | FailureObservation]


class CharacterCalibration(TypedDict):
    character: str
    included: bool
    positions: dict[str, ProbeResult]


class CalibrationReceipt(TypedDict):
    versions: dict[str, str]
    characters: list[CharacterCalibration]


def probe(literal: str) -> ProbeResult:
    bash_result: ValueObservation | FailureObservation
    # Only fixed, single-character probes and their fixed contexts reach bash.
    text = f"K={literal}\n"
    try:
        _, bash = read_bash(text, ["K"])
        value = bash.get("K")
        if literal == "~" and value is not None and value.startswith("/"):
            bash_result = {"value": "<home-directory>", "redacted": True}
        else:
            bash_result = {"value": value}
    except subprocess.CalledProcessError as error:
        bash_result = {"exit_code": error.returncode}
    _, node = read_node(text)
    _, dotenv = read_python_dotenv(text)
    return {
        "bash": bash_result,
        "node": {"value": node.get("K")},
        "python-dotenv": {"value": dotenv.get("K")},
    }


def calibrate() -> CalibrationReceipt:
    versions = {
        "bash": read_bash("K=1\n", ["K"])[0],
        "node": read_node("K=1\n")[0],
        "python-dotenv": read_python_dotenv("K=1\n")[0],
    }
    characters: list[CharacterCalibration] = []
    for code in range(0x21, 0x7F):
        character = chr(code)
        positions = {
            "start": character,
            "middle": f"a{character}b",
            "end": f"ab{character}",
        }
        results = {position: probe(literal) for position, literal in positions.items()}
        included = all(
            outcome == {"value": positions[position]}
            for position, outcomes in results.items()
            for outcome in outcomes.values()
        )
        characters.append({"character": character, "included": included, "positions": results})
    return {"versions": versions, "characters": characters}


if __name__ == "__main__":
    receipt = calibrate()
    # Keep one character and all nine observations together for review.
    print("{\n  \"versions\": " + json.dumps(receipt["versions"]) + ',\n  "characters": [')
    print(",\n".join(f"    {json.dumps(entry)}" for entry in receipt["characters"]))
    print("  ]\n}")
