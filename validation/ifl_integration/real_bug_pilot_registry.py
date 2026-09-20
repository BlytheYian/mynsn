"""Frozen-input configuration for the three Real Bug Pilot pairs."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCREENING = ROOT / "pilot_screening_sources"


@dataclass(frozen=True)
class PilotPair:
    pair_id: str
    project: str
    image_digest: str
    fixed_commit: str
    buggy_commit: str
    fixed_source_hash: str
    buggy_source_hash: str
    source: str
    target_module: str
    target_callable: str
    input_schema: dict[str, str]
    oracle_version: str
    reproduction_command: str
    dependency_lock_hash: str
    input_validator: str = "none"
    expected_exceptions: tuple[str, ...] = ()
    line_length: int | None = None
    timeout: int = 5
    network_policy: str = "none"

    def checkout(self, version: str) -> Path:
        if version not in {"fixed", "buggy"}:
            raise ValueError("version must be fixed or buggy")
        return SCREENING / f"{self.pair_id}-{version}"


PAIRS = {
    "black-17": PilotPair(
        pair_id="black-17", project="black",
        image_digest="ifl-pilot-black17@sha256:8f9896d710c8cfd75e33066f6dae2b335e1f45f852e9f0d884d08f3ddb44d8c9",
        fixed_commit="7fc6ce990669464f5172b63fafa3724f5f308be3",
        buggy_commit="bbc09a4f013f2a584f143f3f5e3f76f6082367d4",
        fixed_source_hash="2e42d3be17b5adf9bd3afd2447aef1631c70cde3ccd17e0cbc037768517ac585",
        buggy_source_hash="83e7a61f48db2022518fd414b7f77ef76bdb730aa65be80226308bab55d6d0a6",
        source="black.py", target_module="black", target_callable="format_str",
        input_schema={"content": "str"}, oracle_version="historical-regression-v1",
        reproduction_command="python -m unittest -q tests.test_black.BlackTestCase.test_empty",
        dependency_lock_hash="black17.Dockerfile:sha256-pinned",
        input_validator="python-source-v1",
        line_length=88,
    ),
    "youtube-dl-7": PilotPair(
        pair_id="youtube-dl-7", project="youtube-dl",
        image_digest="python@sha256:b53f496ca43e5af6994f8e316cf03af31050bf7944e0e4a308ad86c001cf028b",
        fixed_commit="d01949dc89feb2441f251e42e8a6bfa4711b9715",
        buggy_commit="63a64948342ebfe46db8c258765e698a04a61904",
        fixed_source_hash="cdb079e8babb54076e4115351b691e16920a69ba119438e29a2aadbfc40aea48",
        buggy_source_hash="d59133ed817a9ac4c74d1a5fab25c1f879298f2ed0cb32880718d30da5e96362",
        source="youtube_dl/utils.py", target_module="youtube_dl.utils", target_callable="js_to_json",
        input_schema={"code": "str"}, oracle_version="historical-regression-v1",
        reproduction_command="python -m unittest -q test.test_utils.TestUtil.test_js_to_json_realworld",
        dependency_lock_hash="stdlib-only",
    ),
    "httpie-3": PilotPair(
        pair_id="httpie-3", project="httpie",
        image_digest="ifl-pilot-httpie3@sha256:ce2ef35cc78fe39e014f2cb2295031fbc93ae90f52b8a87f9ca6652b9ff34a3e",
        fixed_commit="589887939507ff26d36ec74bd2c045819cfa3d56",
        buggy_commit="8c33e5e3d31d3cd6476c4d9bc963a4c529f883d2",
        fixed_source_hash="9104351ec45f8fd146b6454efeb6eaafef17d8824d2f0df6a2b12ce60e674f30",
        buggy_source_hash="0b169aedd0049a2ae9f3d47fd9122517dab7f1822a548536924cbe487f76ebb8",
        source="httpie/sessions.py", target_module="httpie.sessions", target_callable="Session.update_headers",
        input_schema={"name": "str", "value": "optional_str"},
        oracle_version="historical-regression-v1",
        reproduction_command="Session('/tmp/x').update_headers({'X-Test': None})",
        dependency_lock_hash="httpie3.Dockerfile:sha256-pinned",
    ),
}
