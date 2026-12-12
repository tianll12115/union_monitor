"""Keep the restored daily cache separate from this run's evidence."""
import json
from pathlib import Path

from repository_store import atomic_json


def stage_cache(root):
    parent = root / "evidence"
    current = parent / "triton"
    previous = parent / "triton-previous"
    if parent.is_symlink() or current.is_symlink() or previous.is_symlink() or previous.exists():
        raise ValueError("Cannot safely isolate the previous Triton cache")
    if not current.exists():
        return

    # The runner is ephemeral. Keep the restored directory intact outside the
    # current artifact and cache, including on partial or failed collections.
    current.rename(previous)
    current.mkdir()
    for name in ("identity-migrations.json", "enriched-runs.json"):
        source = previous / name
        if source.is_symlink():
            raise ValueError(f"Unexpected symbolic link in the Triton cache: {name}")
        if not source.exists():
            continue
        records = json.loads(source.read_bytes())
        if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
            raise ValueError(f"Invalid recovery records in the Triton cache: {name}")
        if name == "enriched-runs.json":
            records = [row for row in records if (row.get("pr_evidence") or {}).get("method") == "unresolved"]
            name = "previous-unresolved.json"
        atomic_json(current / name, records)


if __name__ == "__main__":
    stage_cache(Path(__file__).resolve().parents[1])
