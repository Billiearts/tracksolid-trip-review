from datetime import datetime, timezone
from services import incidents as inc_svc
rows = inc_svc.list_for_report(
    assignment_id=None,
    imei="351510093642489",
    trip_end=datetime(2026, 12, 21, 12, 34, 46, tzinfo=timezone.utc),
)
for r in rows:
    if r.get("incident_type") == "tyres_damaged":
        td = r.get("tyre_details")
        print("type:", type(td).__name__, "len:", len(td) if hasattr(td, "__len__") else None)
        print("value:", repr(td)[:300])