"""Fixed, public two-qubit protocol for Quantinuum Helios and its emulator."""
from guppylang import guppy
from guppylang.std.builtins import output
from guppylang.std.quantum import cx, h, measure, qubit


@guppy
def bell_calibration() -> None:
    first, second = qubit(), qubit()
    h(first)
    cx(first,second)
    output("first",measure(first).read())
    output("second",measure(second).read())
