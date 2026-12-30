"""Print every enabled ERPNext user and whether they can post payments, as JSON.

Uses ERPNext's own permission check for each user. Also shows who holds an API
key and who could give themselves access by changing roles.
"""

import json
from datetime import datetime, timezone

import frappe

from seed import SITE

frappe.init(SITE)
frappe.connect()
names = frappe.get_all("User", filters={"enabled": 1}, pluck="name", order_by="name")
users = []
for name in names:
    users.append({
        "user": name,
        "can_submit_payment_entry": bool(frappe.has_permission("Payment Entry", "submit", user=name)),
        "can_submit_journal_entry": bool(frappe.has_permission("Journal Entry", "submit", user=name)),
        "can_change_permissions": bool(frappe.has_permission("Custom DocPerm", "write", user=name)),
        "has_api_key": bool(frappe.db.get_value("User", name, "api_key")),
    })
print(json.dumps({
    "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "query": "User where enabled = 1; frappe.has_permission per user",
    "record_count": len(users),
    "enabled_users_in_database": frappe.db.sql("select count(*) from tabUser where enabled=1")[0][0],
    "api_keys_in_database": frappe.db.sql(
        "select count(*) from tabUser where ifnull(api_key, '') != ''")[0][0],
    "oauth_tokens_in_database": frappe.db.count("OAuth Bearer Token"),
    "users": users,
}))
frappe.destroy()
