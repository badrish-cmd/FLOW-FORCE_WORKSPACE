"""Table types: their system columns and which date column drives reminders, mails and sorting."""

# Types that behave like SALES: one row per customer activity, follow-ups logged, a date column that
# drives the reminder/alert mails (repeated daily while the row is due) and the default sorting.
FOLLOW_UP_TYPES = ("SALES", "PPIC", "SITE_VISIT")

REMINDER_DATE_COLUMN = {
    "SALES": "FOLLOW_UP_DATE",
    "PPIC": "FOLLOW_UP_DATE",
    "SITE_VISIT": "VISIT_START_DATE",
    "LIST_PID": "DUE_DATE_FLOW_FORCE",
    "LOGS": "RETURN_DATE",
}

# Every column name that sets a row's task due date when edited.
DUE_DATE_COLUMNS = ["DUE_DATE", "FOLLOW_UP_DATE", "RETURN_DATE", "DUE_DATE_FLOW_FORCE", "DUE_DATE_CUSTOMER", "VISIT_DATE"]

# Row STATUS values (upper case, spaces as _) that complete the row's task, per type.
COMPLETED_STATUSES = {"SITE_VISIT": ["CLOSED"]}


# The column that names a row (task name in mails and lists).
NAME_COLUMN = {"SALES": "CUSTOMER_NAME", "SITE_VISIT": "CUSTOMER_NAME", "PPIC": "TASK_NAME"}


def name_column(job_type):
    return NAME_COLUMN.get(job_type, "TASK_NAME")


def reminder_column(job_type):
    return REMINDER_DATE_COLUMN.get(job_type, "DUE_DATE")


# (name, data_type, mandatory, dropdown options). Mandatory follows SALES: number, dates that drive the
# row, customer and the two mail flags.
SYSTEM_COLUMNS = {
    # Kept simple on request: task list with a follow-up date (Linda's PPIC).
    "PPIC": [
        ("S_NO", "NUMBER", True, None),
        ("DATE", "DATE", True, None),
        ("PID", "TEXT", False, None),
        ("TASK_NAME", "TEXT", True, None),
        ("FOLLOW_UP_DATE", "DATE", True, None),
        ("STATUS", "DROPDOWN", False, "Planning,In progress,On hold,Completed"),
        ("REMARKS", "TEXT", False, None),
        ("INITIAL_MAIL", "TEXT", True, None),
        ("ALERT_MAIL", "TEXT", True, None),
    ],
    # (name, type, mandatory, options, role): role columns are ordinary columns (any name can be changed);
    # the logic finds them by role. No mail-flag columns: mails are tracked in the background.
    "SITE_VISIT": [
        ("S_NO", "NUMBER", False, None, "s_no"),
        ("ENTRY_DATE", "DATE", False, None, "entry_date"),
        ("ENQUIRY_NO", "TEXT", True, None, "enquiry"),
        ("PID", "TEXT", False, None, "pid"),
        ("CUSTOMER_NAME", "TEXT", True, None, "customer"),
        ("SITE_LOCATION", "TEXT", True, None, "site"),
        ("SALES_PIC", "USER", False, None, "sales_pic"),
        ("VISIT_TEAM", "TEXT", False, None, "team"),
        ("VISIT_START_DATE", "DATE", True, None, "visit_start"),
        ("VISIT_START_TIME", "TIME", False, None, "visit_start_time"),
        ("VISIT_END_DATE", "DATE", False, None, "visit_end"),
        ("VISIT_END_TIME", "TIME", False, None, "visit_end_time"),
        ("VISIT_PURPOSE", "DROPDOWN", False, "Survey,Installation,SAT,Commissioning,Service,Warranty,Meeting", "purpose"),
        ("WORK_DONE", "TEXT", False, None, "work_done"),
        ("PENDING_ACTION", "TEXT", False, None, "pending_action"),
        ("REPORT_DUE_DATE", "DATE", False, None, "report_due"),
        ("REPORT_NO", "TEXT", False, None, "report_no"),
        ("REPORT", "FILE", False, None, "report"),
        ("NEXT_VISIT_DATE", "DATE", False, None, "next_visit"),
        ("STATUS", "DROPDOWN", False, "Planned,Visited,Report pending,Closed", "status"),
        ("REMARKS", "TEXT", False, None, "remarks"),
    ],
}
