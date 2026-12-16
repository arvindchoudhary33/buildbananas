import sys

from buildbananas.bananad.server import main
from buildbananas.bananad.units import install


def entry() -> None:
    match sys.argv[1:]:
        case []:
            main()
        case ["install"]:
            install()
        case _:
            sys.exit("usage: bananad [install]")


if __name__ == "__main__":
    entry()
