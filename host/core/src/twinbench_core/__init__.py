"""TwinBench pure core.

Device models, fault injectors, scenarios, timeline assertions and the host<->target link codec.
Nothing here performs I/O, reads a clock or uses global randomness: time, data and random
generators are passed in as arguments. The boundary is enforced by import-linter
and by ``tests/test_purity.py``.
"""

__version__ = "0.1.0"
