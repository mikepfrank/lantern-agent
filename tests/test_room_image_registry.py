"""The private worker exposes image creation only when its separate allowance is enabled."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lantern.__main__ import main


class RoomImageRegistry(unittest.TestCase):
    def test_private_room_and_generation_switches(self):
        async def start(state, store, turn, route, *, on_start, **kwargs):
            on_start()

        for private, independent, key, limit, expected in (
                (True, True, "fixture", "2", {"generate_image", "share_image", "view_image"}),
                (True, True, "fixture", "0", {"share_image", "view_image"}),
                (True, True, "", "2", {"share_image", "view_image"}),
                (False, True, "fixture", "2", set()),
                (True, False, "fixture", "2", set())):
            with self.subTest(private=private, independent=independent, key=bool(key), limit=limit), \
                    TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, OPENROUTER_API_KEY="fixture", OPENAI_API_KEY=key,
                               LANTERN_IMAGE_DAILY_USD=limit), \
                    patch("lantern.__main__.serve", start), patch("lantern.__main__.install_room_tools") as install:
                args = SimpleNamespace(command="worker", state=Path(tmp), codex="unused", persona=None,
                                       route="fastest", private_lightsail_cli=private, heritage_dir=None,
                                       heartbeat_minutes=60 if independent else None)
                asyncio.run(main(args))
                names = {tool["name"] for tool in install.call_args.args[2]}
                self.assertEqual(names & {"generate_image", "share_image", "view_image"}, expected)
