"""Command line entry point for the configured RSIE core."""
import argparse
import json
import sys

from rsie_core import WorkflowError, run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args, command = parser.parse_known_args(argv)
    try:
        result = run(args.config, command)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=True, indent=2))
        return 0
    except WorkflowError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
