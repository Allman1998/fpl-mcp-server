import re
import time
import unittest
from unittest.mock import patch

from fpl_server import mcp_tools
from fpl_server.models import BootstrapData
from fpl_server.state import store


def _make_bootstrap_raw() -> dict:
    players = []
    names = [
        ("Mohamed", "Salah", "Salah", 130, 3),
        ("Erling", "Haaland", "Haaland", 140, 4),
        ("Cole", "Palmer", "Palmer", 105, 3),
        ("Bukayo", "Saka", "Saka", 100, 3),
        ("Son", "Heung-Min", "Son", 95, 3),
        ("Alexander", "Isak", "Isak", 85, 4),
        ("Ollie", "Watkins", "Watkins", 90, 4),
        ("Trent", "Alexander-Arnold", "Alexander-Arnold", 70, 2),
        ("William", "Saliba", "Saliba", 60, 2),
        ("Gabriel", "Magalhaes", "Gabriel", 60, 2),
        ("Josko", "Gvardiol", "Gvardiol", 60, 2),
        ("Pedro", "Porro", "Porro", 55, 2),
        ("David", "Raya", "Raya", 55, 1),
        ("Jordan", "Pickford", "Pickford", 50, 1),
        ("Morgan", "Rogers", "Rogers", 55, 3),
        ("Phil", "Foden", "Foden", 90, 3),
        ("Bruno", "Fernandes", "Fernandes", 85, 3),
    ]
    for idx, (first, second, web, cost, pos) in enumerate(names, start=1):
        players.append(
            {
                "id": idx,
                "first_name": first,
                "second_name": second,
                "web_name": web,
                "team": (idx % 20) + 1,
                "element_type": pos,
                "now_cost": cost,
                "status": "a",
                "form": "6.0",
                "points_per_game": "5.5",
                "total_points": 100,
                "news": "",
            }
        )
    return {
        "events": [
            {
                "id": 10,
                "name": "Gameweek 10",
                "deadline_time": "2026-12-26T11:00:00Z",
                "deadline_time_epoch": 1798282800,
                "finished": False,
                "data_checked": False,
                "can_enter": True,
                "released": True,
                "is_current": False,
                "is_next": True,
                "is_previous": False,
            }
        ],
        "teams": [
            {"id": i, "name": f"Team {i}", "short_name": f"T{i:02d}"}
            for i in range(1, 21)
        ],
        "elements": players,
        "element_types": [
            {"id": 1, "singular_name_short": "GKP", "plural_name_short": "GKP"},
            {"id": 2, "singular_name_short": "DEF", "plural_name_short": "DEF"},
            {"id": 3, "singular_name_short": "MID", "plural_name_short": "MID"},
            {"id": 4, "singular_name_short": "FWD", "plural_name_short": "FWD"},
        ],
    }


class _MockWriteClient:
    def __init__(self, entry_id: int = 555001) -> None:
        self.user_info = {"player": {"entry": entry_id}}
        self.transfer_calls: list[dict] = []
        self.save_team_calls: list[dict] = []

    async def get_bootstrap_static(self) -> dict:
        return _make_bootstrap_raw()

    async def get_my_team(self, entry_id: int) -> dict:
        return {
            "picks": [
                {
                    "element": pid,
                    "position": pid,
                    "is_captain": pid == 1,
                    "is_vice_captain": pid == 2,
                    "selling_price": 130 if pid == 1 else 60,
                    "purchase_price": 130 if pid == 1 else 60,
                }
                for pid in range(1, 16)
            ],
            "transfers": {
                "bank": 50,
                "value": 1000,
                "limit": 1,
                "made": 0,
                "cost": 0,
            },
            "chips": [],
        }

    async def get_current_gameweek(self) -> int:
        return 10

    async def preview_and_confirm_transfers(self, payload: dict) -> dict:
        self.transfer_calls.append(payload)
        return {"status": "ok"}

    async def execute_transfers(self, payload: dict) -> dict:
        self.transfer_calls.append(payload)
        return {"status": "ok"}

    async def save_my_team(self, team_id: int, picks: list, chip=None) -> dict:
        self.save_team_calls.append({"team_id": team_id, "picks": picks, "chip": chip})
        return {"status": "ok"}


def _extract_confirmation_id(text: str) -> str:
    match = re.search(r"confirmation_id:\s*([A-Za-z0-9_\-]+)", text)
    assert match is not None, f"confirmation_id not found in:\n{text}"
    return match.group(1)


class ConfirmationGuardrailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.session_id = "guardrail-test-session"
        self._prev_session_id = mcp_tools._active_session_id
        self._prev_bootstrap = store.bootstrap_data
        self._prev_name_map = dict(store.player_name_map)
        self._prev_id_map = dict(store.player_id_map)

        self.client = _MockWriteClient()
        store.active_sessions[self.session_id] = self.client
        mcp_tools._active_session_id = self.session_id
        store.bootstrap_data = BootstrapData(**_make_bootstrap_raw())
        store._build_player_indices()
        store.confirmation_store.clear_memory()

    def tearDown(self) -> None:
        mcp_tools._active_session_id = self._prev_session_id
        store.active_sessions.pop(self.session_id, None)
        store.bootstrap_data = self._prev_bootstrap
        store.player_name_map = self._prev_name_map
        store.player_id_map = self._prev_id_map
        store.confirmation_store.clear_memory()

    async def test_make_transfers_requires_preview_and_exact_confirmation_id(self) -> None:
        # 1. Dry-run preview does NOT execute any write
        preview = await mcp_tools.make_transfers(["Salah"], ["Foden"])
        self.assertIn("Dry-run transfer preview", preview)
        self.assertEqual(len(self.client.transfer_calls), 0)
        cid = _extract_confirmation_id(preview)
        self.assertTrue(store.confirmation_store.exists(cid))

        # 2. Bogus confirmation_id is rejected
        bad = await mcp_tools.make_transfers(
            ["Salah"], ["Foden"], confirmation_id="not-a-real-id"
        )
        self.assertIn("Error: Invalid or expired confirmation_id", bad)
        self.assertEqual(len(self.client.transfer_calls), 0)

        # 3. Mismatched transfer parameters with valid ID is rejected
        mismatch = await mcp_tools.make_transfers(
            ["Salah"], ["Fernandes"], confirmation_id=cid
        )
        self.assertIn("does not match", mismatch)
        self.assertEqual(len(self.client.transfer_calls), 0)

        # 4. Exact matching parameters + confirmation_id executes once
        confirmed = await mcp_tools.make_transfers(
            ["Salah"], ["Foden"], confirmation_id=cid
        )
        self.assertIn("Transfers confirmed by FPL", confirmed)
        self.assertEqual(len(self.client.transfer_calls), 1)
        self.assertFalse(store.confirmation_store.exists(cid))

        # 5. Replaying the same confirmation_id is rejected (single-use)
        replay = await mcp_tools.make_transfers(
            ["Salah"], ["Foden"], confirmation_id=cid
        )
        self.assertIn("Error: Invalid or expired confirmation_id", replay)
        self.assertEqual(len(self.client.transfer_calls), 1)

    async def test_make_transfers_confirmation_id_expires_after_5_minutes(self) -> None:
        preview = await mcp_tools.make_transfers(["Salah"], ["Foden"])
        cid = _extract_confirmation_id(preview)

        expired_now = time.time() + 305
        with patch("fpl_server.persistent_store.time.time", return_value=expired_now):
            resp = await mcp_tools.make_transfers(
                ["Salah"], ["Foden"], confirmation_id=cid
            )
        self.assertIn("Error: Invalid or expired confirmation_id", resp)
        self.assertEqual(len(self.client.transfer_calls), 0)

    async def test_activate_chip_requires_preview_and_exact_confirmation_id(self) -> None:
        # 1. Invalid chip rejected before creating confirmation_id
        invalid = await mcp_tools.activate_chip("superboost")
        self.assertIn("Error: Could not interpret chip name", invalid)
        self.assertEqual(len(self.client.save_team_calls), 0)

        # 2. Dry-run preview returns confirmation_id and does NOT write
        preview = await mcp_tools.activate_chip("triple captain")
        self.assertIn("Dry-run chip activation preview", preview)
        self.assertIn("Chip to activate: 3xc", preview)
        self.assertEqual(len(self.client.save_team_calls), 0)
        cid = _extract_confirmation_id(preview)

        # 3. Cross-action use (using activate_chip ID for make_transfers) is rejected
        cross = await mcp_tools.make_transfers(
            ["Salah"], ["Foden"], confirmation_id=cid
        )
        self.assertIn("was issued for 'activate_chip'", cross)
        self.assertEqual(len(self.client.transfer_calls), 0)

        # 4. Mismatched chip name with valid ID is rejected
        wrong_chip = await mcp_tools.activate_chip("wildcard", confirmation_id=cid)
        self.assertIn("does not match", wrong_chip)
        self.assertEqual(len(self.client.save_team_calls), 0)

        # 5. Exact chip + confirmation_id executes once
        activated = await mcp_tools.activate_chip("3xc", confirmation_id=cid)
        self.assertIn("Chip activated: 3xc", activated)
        self.assertEqual(len(self.client.save_team_calls), 1)
        self.assertEqual(self.client.save_team_calls[0]["chip"], "3xc")

        # 6. Replay is rejected
        replay = await mcp_tools.activate_chip("3xc", confirmation_id=cid)
        self.assertIn("Error: Invalid or expired confirmation_id", replay)
        self.assertEqual(len(self.client.save_team_calls), 1)

    async def test_activate_chip_confirmation_id_expires_after_5_minutes(self) -> None:
        preview = await mcp_tools.activate_chip("wildcard")
        cid = _extract_confirmation_id(preview)

        expired_now = time.time() + 305
        with patch("fpl_server.persistent_store.time.time", return_value=expired_now):
            resp = await mcp_tools.activate_chip("wildcard", confirmation_id=cid)
        self.assertIn("Error: Invalid or expired confirmation_id", resp)
        self.assertEqual(len(self.client.save_team_calls), 0)


if __name__ == "__main__":
    unittest.main()
