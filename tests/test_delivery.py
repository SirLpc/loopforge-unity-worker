import unittest

from pull_requests import HistoricalDeliveryTarget


class HistoricalDeliveryPolicyTests(unittest.TestCase):
    def test_pool_policy_preserves_the_normalized_historical_target(self):
        binding = HistoricalDeliveryTarget("gitlab", "https://example.invalid/api/v4/", "team/game", "fixture-token")
        self.assertEqual((binding.provider, binding.api, binding.repository),
                         ("gitlab", "https://example.invalid/api/v4", "team/game"))
