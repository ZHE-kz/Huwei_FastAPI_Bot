import time
import unittest
import sys
import types
from unittest.mock import patch

from fastapi import HTTPException, Request

beacon_stub = types.ModuleType("beacon_core")
beacon_stub.BEACON_COLLECTION = "BeaconConfig"
beacon_stub.normalize_beacon_config = lambda data: data
sys.modules["beacon_core"] = beacon_stub
firestore_stub = types.ModuleType("firestore_client")
firestore_stub.get_db = lambda: None
sys.modules["firestore_client"] = firestore_stub
puzzle_stub = types.ModuleType("puzzle_core")
puzzle_stub.PUZZLE_COLLECTION = "PuzzleDB"
puzzle_stub.force_clear_puzzle_cache = lambda: None
puzzle_stub.load_puzzle_config = lambda: None
puzzle_stub.normalize_stage = lambda stage_id, data: {"stage_id": stage_id, **data}
sys.modules["puzzle_core"] = puzzle_stub
prompt_stub = types.ModuleType("prompt_store")
prompt_stub.list_prompts = lambda: []
prompt_stub.save_prompt = lambda *args, **kwargs: False
sys.modules["prompt_store"] = prompt_stub

import admin_tools


class AdminProxyAuthTest(unittest.TestCase):
    def request(self, token):
        return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})

    @patch.object(admin_tools, "PUZZLE_ADMIN_SECRET", "test-signing-secret")
    def test_accepts_scoped_digital_archive_token(self):
        token = admin_tools.sign_access({"exp": int(time.time()) + 60, "aud": "digital-archive-admin", "scope": "puzzles"})
        self.assertIsNone(admin_tools.require_access(self.request(token)))

    @patch.object(admin_tools, "PUZZLE_ADMIN_SECRET", "test-signing-secret")
    def test_rejects_unscoped_token(self):
        token = admin_tools.sign_access({"exp": int(time.time()) + 60})
        with self.assertRaises(HTTPException) as raised:
            admin_tools.require_access(self.request(token))
        self.assertEqual(raised.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
