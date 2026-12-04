"""Retired provider callback safety, independent of historical engines."""
from pathlib import Path
import unittest


class RetiredProviderCallbackTests(unittest.TestCase):
    def test_retired_provider_callbacks_cannot_start_business_actions(self):
        """Historical provider buttons are routed to the safe Edge home only."""
        source=(Path(__file__).parent.parent/"bot_final_v49-2.py").read_text()
        entry=source.index('if d.startswith("apps_cz_") or d.startswith("u7:") or d.startswith("apps_cz7_"):')
        redirect=source.index('query,context,"apps_edge_quick_home",role=role',entry)
        exit_guard=source.index('        return',redirect)
        self.assertLess(entry,redirect)
        self.assertLess(redirect,exit_guard)
        self.assertNotIn('await _cloudzy_rich_admin_callback(',source)
        self.assertNotIn('await _cloudzy_quick_edge.handle_callback(',source)
        self.assertNotIn('await _cloudzy_07.handle_callback(',source)
        self.assertNotIn('await _cloudzy_admin_panel.handle_callback(',source)


if __name__ == "__main__":
    unittest.main()
