"""Start from the installed broker bytecode before forking the worker pair.

Running the much larger daemon.py as a script parses it in the parent and
retains the compiler's scratch pages in the supervisor and both children.
"""
from daemon import main

if __name__ == "__main__":
    main()
