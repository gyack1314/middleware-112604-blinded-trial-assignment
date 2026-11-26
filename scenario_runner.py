"""Compatibility module for running JSONL drills."""

from allocation_middleware.scenario import outputs_to_jsonl, run_file, run_records

__all__ = ["run_file", "run_records", "outputs_to_jsonl"]

if __name__ == "__main__":
    from allocation_middleware.cli import main

    raise SystemExit(main())
