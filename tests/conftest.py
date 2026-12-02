# Share test_server's and test_auth's fixtures (clock, client, fake, app_client) with the other test files.
from tests.test_auth import app_client, fake  # noqa: F401
from tests.test_server import client, clock  # noqa: F401
