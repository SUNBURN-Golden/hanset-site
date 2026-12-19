import sys


def run():
    try:
        from .cli import main
        return main()
    except ModuleNotFoundError:
        if sys.argv[1:] != ['collect', 'health', '--json']:
            raise
        import json
        from .preflight import environment
        print(json.dumps({'state': 'error', 'reason': 'dependency_missing', **environment()}))
        return 2


if __name__ == '__main__':
    raise SystemExit(run())
