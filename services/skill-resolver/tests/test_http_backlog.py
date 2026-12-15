"""The resolver's HTTP server queues a burst of connections instead of resetting them.

Regression: it kept socketserver's listen backlog of 5. A JIT pull exports a skill and every skill it links to at
once (9router + 7 others). Against the live server over the tailnet, concurrent exports failed with ECONNRESET by
concurrency: 0/60 at 5, 1/72 at 6, 14/96 at 8, 106/192 at 16, so linked skills went unstaged at random.
On loopback the accept queue drains too fast to reproduce that, so this checks the server's queue size itself.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from multi_client_resolver.central_core import CentralResolverCore  # noqa: E402
from multi_client_resolver.central_http import make_server  # noqa: E402
from multi_client_resolver.central_store import CentralSkillStore  # noqa: E402


class BacklogTests(unittest.TestCase):
    def test_server_listen_queue_holds_a_linked_skill_burst(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = make_server(CentralResolverCore(store=CentralSkillStore(Path(tmp) / "s.db"), ranker=None,
                                                     registry={}), "127.0.0.1", 0)
            try:
                # a pull fans out to at most 16 linked skills; several sessions may pull at once
                self.assertGreaterEqual(server.request_queue_size, 64)
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
