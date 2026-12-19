import sys


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "supervise"
    if cmd == "google-auth":
        from .gcal import authorize

        authorize()
    elif cmd == "vault":
        from .vault import cli

        cli(sys.argv[2:])
    elif cmd == "doctor":
        from .doctor import main as doctor

        doctor()
    elif cmd == "supervise":
        from .supervisor import main as supervise

        supervise()
    elif cmd == "run":
        from .bot import main as run_bot

        run_bot()
    else:
        raise SystemExit("usage: python -m home_agent [supervise | run | doctor | google-auth | vault ...]")


if __name__ == "__main__":
    main()
