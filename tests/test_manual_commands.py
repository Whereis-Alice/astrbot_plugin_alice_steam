import unittest

from support import _load_module


class ManualCommandsTest(unittest.TestCase):
    def test_short_manual_query_aliases_are_available_by_default(self):
        module = _load_module()
        plugin = module.AliceSteamMonitor.__new__(module.AliceSteamMonitor)
        plugin.config = {}

        self.assertIn("steam更新", plugin._manual_game_query_commands())
        self.assertIn("工坊更新", plugin._manual_workshop_query_commands())
        self.assertIn("免费游戏", plugin._manual_free_games_history_commands())
