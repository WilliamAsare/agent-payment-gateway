"""Print the effective ERPNext permissions of each service user as JSON.

Asks ERPNext's own permission check about every document type, so rights that
come from built-in roles (All, Guest) are included, not just our custom role.
"""

import json
from datetime import datetime, timezone

import frappe
from frappe.permissions import rights

from seed import SERVICE_USERS, SITE

frappe.init(SITE)
frappe.connect()

doctypes = frappe.get_all("DocType", filters={"istable": 0}, pluck="name", order_by="name")
reports = {}
for email, (_, permissions, _) in SERVICE_USERS.items():
    frappe.set_user(email)
    effective = {}
    for doctype in doctypes:
        held = [r for r in rights if frappe.has_permission(doctype, r)]
        if held:
            effective[doctype] = held

    frappe.set_user("Administrator")
    user = frappe.get_doc("User", email)
    reports[email.split("@")[0]] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": "frappe.has_permission(doctype, right) as the user, for every non-child DocType",
        "doctypes_checked": len(doctypes),
        "user": user.name,
        "user_type": user.user_type,
        "assigned_roles": [r.role for r in user.roles],
        "effective_roles": sorted(frappe.get_roles(email)),
        "granted_by_seed": permissions,
        "effective_permissions": effective,
    }
print(json.dumps(reports))
frappe.destroy()
