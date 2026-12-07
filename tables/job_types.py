"""Table types: their system columns and which date column drives reminders, mails and sorting."""

# Types that behave like SALES: one row per customer activity, follow-ups logged, a date column that
# drives the reminder/alert mails (repeated daily while the row is due) and the default sorting.
FOLLOW_UP_TYPES = ("SALES", "PPIC", "SITE_VISIT")

REMINDER_DATE_COLUMN = {
    "SALES": "FOLLOW_UP_DATE",
    "PPIC": "FOLLOW_UP_DATE",
    "SITE_VISIT": "VISIT_DATE",
    "LIST_PID": "DUE_DATE_FLOW_FORCE",
    "LOGS": "RETURN_DATE",
}

# Every column name that sets a row's task due date when edited.
DUE_DATE_COLUMNS = ["DUE_DATE", "FOLLOW_UP_DATE", "RETURN_DATE", "DUE_DATE_FLOW_FORCE", "DUE_DATE_CUSTOMER", "VISIT_DATE"]

# Row STATUS values (upper case, spaces as _) that complete the row's task, per type.
COMPLETED_STATUSES = {"SITE_VISIT": ["CLOSED"]}


def reminder_column(job_type):
    return REMINDER_DATE_COLUMN.get(job_type, "DUE_DATE")


# (name, data_type, mandatory, dropdown options). Mandatory follows SALES: number, dates that drive the
# row, customer and the two mail flags.
SYSTEM_COLUMNS = {
    "PPIC": [
        ("S_NO", "NUMBER", True, None),
        ("DATE", "DATE", True, None),
        ("PID", "TEXT", False, None),
        ("CUSTOMER_NAME", "TEXT", True, None),
        ("PROJECT_DESCRIPTION", "TEXT", False, None),
        ("PLAN_START_DATE", "DATE", False, None),
        ("PLAN_END_DATE", "DATE", False, None),
        ("FOLLOW_UP_DATE", "DATE", True, None),
        ("PIC", "USER", False, None),
        ("SITE_VISIT", "DROPDOWN", False, "Not required,Planned,Done"),
        ("DOCUMENTATION", "DROPDOWN", False, "Pending,In progress,Completed"),
        ("STATUS", "DROPDOWN", False, "Planning,In progress,On hold,Completed"),
        ("REMARKS", "TEXT", False, None),
        ("INITIAL_MAIL", "TEXT", True, None),
        ("ALERT_MAIL", "TEXT", True, None),
    ],
    "SITE_VISIT": [
        ("S_NO", "NUMBER", True, None),
        ("DATE", "DATE", True, None),
        ("PID", "TEXT", False, None),
        ("CUSTOMER_NAME", "TEXT", True, None),
        ("SITE_LOCATION", "TEXT", False, None),
        ("SALES_PIC", "USER", False, None),
        ("VISIT_TEAM", "TEXT", False, None),
        ("VISIT_DATE", "DATE", True, None),
        ("VISIT_TIME", "TEXT", False, None),
        ("VISIT_PURPOSE", "DROPDOWN", False, "Survey,Installation,SAT,Commissioning,Service,Warranty,Meeting"),
        ("WORK_DONE", "TEXT", False, None),
        ("PENDING_ACTION", "TEXT", False, None),
        ("NEXT_VISIT_DATE", "DATE", False, None),
        ("STATUS", "DROPDOWN", False, "Planned,Visited,Report pending,Closed"),
        ("REMARKS", "TEXT", False, None),
        ("INITIAL_MAIL", "TEXT", True, None),
        ("ALERT_MAIL", "TEXT", True, None),
    ],
}
