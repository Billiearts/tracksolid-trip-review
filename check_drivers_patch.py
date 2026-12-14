from services import drivers as d

# Should now include the hold keys in the returned dict.
a = d.list_assignments(limit=1)
if a:
    assert "hold_for_attribution" in a[0], a[0].keys()

# Hold helpers should exist.
assert callable(d.resolve_trip_assignment)
assert callable(d.apply_attribution_hold)

# Sanity: _HOLD_REASONS includes the four documented reasons.
assert d._HOLD_REASONS == frozenset({"accident","breakdown","recovery","demo"})
print("OK")