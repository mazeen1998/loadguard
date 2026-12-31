import os
import sys

from . import cli


def main():
    args = sys.argv[1:]
    if args and (args[0] in cli.COMMANDS or args[0] in ("-h", "--help", "--version")):
        return cli.main(args)
    if args and args != ["--background"]:
        print(f"loadguard: unknown command {args[0]}. See {cli.settings.command()} --help", file=sys.stderr)
        return 2
    os.environ.setdefault("GSK_RENDERER", "cairo")      # a third of the memory of the GL renderer's
    from .app import run
    return run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
