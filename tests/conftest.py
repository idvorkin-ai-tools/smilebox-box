# Share test_server's fixtures (clock, client) with the other test files.
from tests.test_server import client, clock  # noqa: F401
