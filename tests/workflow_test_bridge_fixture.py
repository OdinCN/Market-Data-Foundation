"""Deterministic subprocess cases for the test-only ASGI transport."""

import sys


def main():
    scenario = sys.argv[1]
    if not sys.stdin.readline():
        raise RuntimeError("fixture request missing")
    if scenario == "teardown":
        if not sys.stdin.readline():
            raise RuntimeError("second fixture request missing")
        # A complete acknowledgement and an incomplete frame from one write.
        sys.stdout.write('{"ready":true}\n{"body":"partial')
        sys.stdout.flush()
        sys.stdin.read()
    elif scenario == "truncated":
        sys.stdout.write('{"body":"partial')
    elif scenario == "complete":
        sys.stdout.write('{"ready":true}\n')
    else:
        raise ValueError(scenario)


if __name__ == "__main__":
    main()
