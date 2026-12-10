import unittest
from weatherbot.portfolio import scenarios,target_increment

class PortfolioTests(unittest.TestCase):
    def test_complementary_pair_has_constant_payout(self):
        p=[dict(market_id='a',side='YES',shares=10,cost=3),dict(market_id='a',side='NO',shares=10,cost=6)]
        self.assertEqual(scenarios([{'id':'a'},{'id':'b'}],p),{'a':1,'b':1})

    def test_two_no_positions_can_lose_together(self):
        p=[dict(market_id='a',side='NO',shares=10,cost=8),dict(market_id='b',side='NO',shares=10,cost=8)]
        self.assertEqual(scenarios([{'id':'a'},{'id':'b'},{'id':'c'}],p),{'a':-6,'b':-6,'c':4})

    def test_target_is_not_rebought_each_cycle(self):
        self.assertEqual(target_increment(8,5,10,5),3)
        self.assertEqual(target_increment(8,8,10,5),0)
        self.assertEqual(target_increment(3,8,10,5),0)
