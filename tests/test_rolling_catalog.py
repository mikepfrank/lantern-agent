import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from lantern.codex_session import BASE_INSTRUCTIONS, CodexError, run_turn
from lantern.rolling_catalog import CARRIER_DISPLAY_NAME, CARRIER_WINDOW, catalog_resolved, write_catalog


MODEL = "qwen/qwen3.8-27b"


class RollingCatalogTests(unittest.TestCase):
    def test_catalog_and_startup_validation(self):
        with TemporaryDirectory() as tmp:
            path = write_catalog(tmp, MODEL, BASE_INSTRUCTIONS)
            record, = json.loads(path.read_text(encoding="utf-8"))["models"]
            self.assertEqual(record["slug"], MODEL)
            self.assertEqual(record["context_window"], CARRIER_WINDOW)
            self.assertEqual(record["max_context_window"], CARRIER_WINDOW)
            self.assertEqual(record["truncation_policy"], {"mode": "bytes", "limit": 10000})
            self.assertEqual(record["input_modalities"], ["text", "image"])
            self.assertEqual(record["model_messages"]["instructions_template"], BASE_INSTRUCTIONS)

            config = {"model_catalog_json": str(path), "model_context_window": CARRIER_WINDOW,
                      "model_auto_compact_token_limit": CARRIER_WINDOW}
            model = {"model": MODEL, "id": MODEL, "displayName": CARRIER_DISPLAY_NAME}
            listing = {"data": [model], "nextCursor": None}
            self.assertTrue(catalog_resolved(config, listing, path, MODEL))
            for change in ({"model_catalog_json": None}, {"model_context_window": 272000},
                           {"model_auto_compact_token_limit": 244800}):
                with self.subTest(change=change):
                    self.assertFalse(catalog_resolved({**config, **change}, listing, path, MODEL))
            for alternate in ({"data": []}, {"data": [{**model, "displayName": MODEL}]},
                              {"data": [{**model, "model": "another/model"}]},
                              {"data": [model, model]}, {**listing, "nextCursor": "1"}):
                with self.subTest(alternate=alternate):
                    self.assertFalse(catalog_resolved(config, alternate, path, MODEL))

    def test_failed_preflight_stops_before_thread_start_and_removes_private_catalog(self):
        methods = []
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()

            async def request(method, params):
                methods.append(method)
                if method == "initialize":
                    return {"codexHome": str(home)}
                if method == "config/read":
                    path, = home.glob("rolling-catalog-*/models.json")
                    return {"config": {"model_catalog_json": str(path), "model_context_window": CARRIER_WINDOW,
                                       "model_auto_compact_token_limit": CARRIER_WINDOW}}
                self.assertEqual(method, "model/list")
                self.assertEqual(params, {"modelProvider": "lantern", "includeHidden": True})
                return {"data": []}

            process = Mock()
            process.wait = AsyncMock(return_value=0)
            with patch("lantern.codex_session._check_config"), \
                    patch("lantern.codex_session._Peer.request", side_effect=request), \
                    patch("lantern.codex_session._Peer.send", new_callable=AsyncMock), \
                    patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process):
                with self.assertRaisesRegex(CodexError, "stopped before inference"):
                    asyncio.run(run_turn(codex_bin="codex", codex_home=home, workspace=home, model=MODEL,
                                         provider="lantern", persona="Test.", prompt="Hello", tools=[], dispatch=None,
                                         rolling_input=True))
            self.assertEqual(methods, ["initialize", "config/read", "model/list"])
            self.assertEqual(list(home.glob("rolling-catalog-*")), [])
            process.stdin.close.assert_called_once_with()
