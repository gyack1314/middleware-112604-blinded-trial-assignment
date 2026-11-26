"""Convenience entry point: ``python run.py [scenario ...]``."""

from allocation_middleware.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
