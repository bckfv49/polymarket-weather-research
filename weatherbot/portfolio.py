"""Scenario risk and incremental target sizing for mutually exclusive outcomes."""
def scenarios(bins, positions):
    result={}
    cost=sum(p['cost'] for p in positions)
    for winner in bins:
        payout=sum(p['shares'] for p in positions
                   if (p['market_id']==winner['id'])==(p['side']=='YES'))
        result[winner['id']]=payout-cost
    return result


def target_increment(target, committed, cash_cap, step_cap):
    return max(0.,min(target-committed,cash_cap,step_cap))
