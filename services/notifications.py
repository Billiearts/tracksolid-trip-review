import logging
from services.supabase_client import admin_client

log = logging.getLogger(__name__)

def create_notification(user_id: str, title: str, message: str, link: str = None):
    """Create a notification for a specific user."""
    if not user_id:
        return
    try:
        admin_client().table("user_notifications").insert({
            "user_id": user_id,
            "title": title,
            "message": message,
            "link": link
        }).execute()
    except Exception as exc:
        log.error("Failed to create notification: %s", exc)

def notify_admins(title: str, message: str, link: str = None):
    """Send a notification to all admins."""
    try:
        resp = admin_client().table("profiles").select("id").in_("role", ["admin", "super_admin"]).execute()
        admins = [r["id"] for r in (resp.data or [])]
        
        if not admins:
            return
            
        payload = [{
            "user_id": uid,
            "title": title,
            "message": message,
            "link": link
        } for uid in admins]
        
        admin_client().table("user_notifications").insert(payload).execute()
    except Exception as exc:
        log.error("Failed to notify admins: %s", exc)