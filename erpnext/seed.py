"""Load fake data and the two service users into ERPNext. Safe to run twice.

Run through `python manage.py seed`. Each record is looked up by a fixed key
first and created only if missing, so existing records are never changed.
"""

import os
from datetime import date

import frappe
from frappe.permissions import add_permission, update_permission_property
from frappe.permissions import rights as ALL_RIGHTS

SITE = "frontend"
COMPANY = "Northwind Demo Ltd"
ABBR = "NDL"
BANK_LEDGER = "Operating Account"
ITEM = "Professional Services"
INVOICES_PER_SUPPLIER = 6  # without a purchase order, so the gateway rejects them

# Everything here is fictional. Account numbers are deliberately unreal.
SUPPLIERS = [
    ("Ashgrove Office Supplies", "000100010001"),
    ("Bluepeak Logistics", "000200020002"),
    ("Cedarline Consulting", "000300030003"),
    ("Dunmore Facilities", "000400040004"),
    ("Eastgate Software", "000500050005"),
]

ROLE = "Payment Gateway"
SERVICE_USER = "gateway-svc@example.com"
# The only permissions the gateway gets. Anything not listed is refused by ERPNext.
PERMISSIONS = {
    "Supplier": ["read"],
    "Bank Account": ["read"],
    "Purchase Invoice": ["read"],
    "Purchase Order": ["read"],
    "Payment Entry": ["read", "create", "submit"],
    # ERPNext looks up the two ledger accounts while validating a payment.
    # "select" allows that lookup without opening the account records.
    "Account": ["select"],
}
RECON_ROLE = "Payment Reconciliation"
RECON_USER = "recon-svc@example.com"
# The reconciler (C-10) only reads.
RECON_PERMISSIONS = {
    "GL Entry": ["read"],
    "Payment Entry": ["read"],
    "Bank Account": ["read"],
}
# user: (role, permissions, where its API key is in .env)
SERVICE_USERS = {
    SERVICE_USER: (ROLE, PERMISSIONS, "ERP_API"),
    RECON_USER: (RECON_ROLE, RECON_PERMISSIONS, "RECON_API"),
}


def ensure(doctype, filters, values=None, submit=False):
    """Return the record matching filters, creating it if there is none."""
    name = frappe.db.exists(doctype, filters)
    if name:
        return name
    doc = frappe.get_doc({"doctype": doctype, **filters, **(values or {})})
    doc.insert()
    if submit:
        doc.submit()
    print(f"created {doctype}: {doc.name}")
    return doc.name


def setup_company():
    if frappe.db.exists("Company", COMPANY):
        # The bank ledger is set last, so without it an earlier setup was cut short.
        if not frappe.db.get_value("Company", COMPANY, "default_bank_account"):
            raise SystemExit(
                "Company setup was interrupted earlier and can't be repaired. "
                "Run: python manage.py reset --yes, then up and seed again."
            )
        return
    from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

    # No email is passed: with one, the wizard would create a second admin user.
    result = setup_complete({
        "language": "English",
        "country": "United States",
        "timezone": "UTC",
        "currency": "USD",
        "company_name": COMPANY,
        "company_abbr": ABBR,
        "chart_of_accounts": "Standard",
        "fy_start_date": "2026-01-01",
        "fy_end_date": "2026-12-31",
        "bank_account": BANK_LEDGER,
        "enable_telemetry": 0,
        "setup_demo": 0,
    })
    if not frappe.db.exists("Company", COMPANY):
        raise SystemExit(f"ERPNext setup failed: {result}")
    # Setup changes table structures, which makes MariaDB commit partway through.
    # Commit the rest now, so a later failure can't leave half a company behind.
    frappe.db.commit()
    print(f"created Company: {COMPANY}")


def setup_fiscal_years():
    # Payments use today's date, so every year up to next year must exist.
    for year in range(2026, date.today().year + 2):
        start, end = f"{year}-01-01", f"{year}-12-31"
        if not frappe.db.exists(
            "Fiscal Year", {"year_start_date": start, "year_end_date": end}
        ):
            ensure("Fiscal Year", {"year": str(year)},
                   {"year_start_date": start, "year_end_date": end})


def setup_suppliers():
    ensure("Bank", {"bank_name": "Fictional Demo Bank"})
    for name, account_no in SUPPLIERS:
        ensure("Supplier", {"supplier_name": name},
               {"supplier_group": "Services", "supplier_type": "Company"})
        ensure("Bank Account", {"party_type": "Supplier", "party": name}, {
            "account_name": name,
            "bank": "Fictional Demo Bank",
            "bank_account_no": account_no,
        })


def setup_invoices():
    ensure("Item", {"item_code": ITEM}, {
        "item_name": ITEM, "item_group": "Services", "stock_uom": "Nos",
        "is_stock_item": 0,
    })
    for s, (supplier, _) in enumerate(SUPPLIERS, start=1):
        for n in range(1, INVOICES_PER_SUPPLIER + 1):
            # The supplier's own invoice number is the fixed key.
            ensure("Purchase Invoice", {"bill_no": f"SEED-{s:02d}-{n:03d}"}, {
                "supplier": supplier,
                "company": COMPANY,
                "set_posting_time": 1,
                "posting_date": f"2026-11-{n * 4:02d}",
                "bill_date": f"2026-11-{n * 4:02d}",
                "due_date": "2027-01-31",
                "items": [{"item_code": ITEM, "qty": 1, "rate": 100 * s + 25 * n}],
            }, submit=True)


def setup_orders():
    """One purchase order for each supplier, with an invoice for each of its two lines."""
    for s, (supplier, _) in enumerate(SUPPLIERS, start=1):
        order = frappe.get_doc("Purchase Order", ensure(
            "Purchase Order", {"order_confirmation_no": f"SEED-PO-{s:02d}"}, {
                "supplier": supplier, "company": COMPANY,
                "transaction_date": "2026-12-01", "schedule_date": "2026-12-31",
                "items": [{"item_code": ITEM, "qty": 1, "rate": rate,
                           "schedule_date": "2026-12-31"} for rate in (200 * s, 200 * s + 50)],
            }, submit=True))
        for line in order.items:
            ensure("Purchase Invoice", {"bill_no": f"SEED-PO-{s:02d}-{line.idx}"}, {
                "supplier": supplier, "company": COMPANY, "set_posting_time": 1,
                "posting_date": f"2026-12-{5 + 10 * line.idx}",
                "bill_date": f"2026-12-{5 + 10 * line.idx}", "due_date": "2027-01-31",
                "items": [{"item_code": ITEM, "qty": 1, "rate": line.rate,
                           "purchase_order": order.name, "po_detail": line.name}],
            }, submit=True)


def setup_service_user(email, role, permissions, variable):
    name = email.split("@")[0]
    ensure("Role", {"role_name": role}, {"desk_access": 0})
    for doctype, rights in permissions.items():
        rule = {"parent": doctype, "role": role, "permlevel": 0}
        if not frappe.db.exists("Custom DocPerm", rule):
            add_permission(doctype, role, 0, ptype=rights[0])
        # Set every right explicitly: ERPNext turns some on by default.
        held = frappe.db.get_value("Custom DocPerm", rule, ALL_RIGHTS, as_dict=True)
        for right in ALL_RIGHTS:
            if bool(held[right]) != (right in rights):
                update_permission_property(doctype, role, 0, right, int(right in rights))
                print(f"{role}: {doctype} {right} = {right in rights}")

    # No password is set, so this user can only authenticate with its API key.
    ensure("User", {"email": email}, {
        "first_name": name, "send_welcome_email": 0,
        "roles": [{"role": role}],
    })
    user = frappe.get_doc("User", email)
    key, secret = os.environ[f"{variable}_KEY"], os.environ[f"{variable}_SECRET"]
    if user.api_key != key or user.get_password("api_secret", False) != secret:
        user.api_key, user.api_secret = key, secret
        user.save()
        print(f"set {name} API key from .env")


def main():
    frappe.init(SITE)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        frappe.flags.mute_emails = True
        setup_company()
        setup_fiscal_years()
        setup_suppliers()
        setup_invoices()
        setup_orders()
        for email, settings in SERVICE_USERS.items():
            setup_service_user(email, *settings)
        frappe.db.commit()
        frappe.clear_cache()

        unpaid = frappe.db.count(
            "Purchase Invoice",
            {"docstatus": 1, "outstanding_amount": [">", 0], "bill_no": ["like", "SEED-%"]},
        )
        print(f"suppliers={frappe.db.count('Supplier')} unpaid seeded invoices={unpaid}")
    except BaseException:
        frappe.db.rollback()
        raise
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main()
