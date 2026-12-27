"""Run the Shopify Store Desk dashboard harness when Node is available."""

import shutil
import subprocess
import unittest
from pathlib import Path


class TestShopifyStoreDeskUI(unittest.TestCase):
	def test_store_dashboard_and_forms(self):
		node = shutil.which("node")
		if not node:
			self.skipTest("Node.js is not installed")
		harness = Path(__file__).with_name("test_shopify_store_ui.js")
		result = subprocess.run(
			[node, str(harness)],
			capture_output=True,
			text=True,
			check=False,
		)
		self.assertEqual(
			result.returncode,
			0,
			f"Shopify Store UI harness failed:\n{result.stdout}\n{result.stderr}",
		)
		self.assertIn("Shopify Store Desk UI harness passed", result.stdout)
