from django.db.models import Q
from .models import Table, Column, TableAccess, ColumnAccess

def get_accessible_tables(user):
    """
    Get a queryset of all tables accessible by the given user based on role and sharing rules.
    """
    if not user.is_authenticated:
        return Table.objects.none()

    # Inactive tables stay visible (marked "Inactive", read-only for non-admins).
    if user.role in ["SUPER_ADMIN", "ADMIN"]:
        return Table.objects.all()

    qs = Table.objects.all()

    # For DEPARTMENT_ADMIN
    if user.role == "DEPARTMENT_ADMIN":
        shared_filters = Q(user=user)
        if user.department:
            shared_filters |= Q(department=user.department)
        
        shared_table_ids = TableAccess.objects.filter(shared_filters).values_list("table_id", flat=True)
        
        # They can see tables they created, tables of their department, or tables shared with them/their department
        q_filter = Q(created_by=user) | Q(id__in=shared_table_ids)
        if user.department:
            q_filter |= Q(department=user.department)
            
        return qs.filter(q_filter).distinct()

    # For EMPLOYEE, they see tables shared with them/department, created by them, or in their department
    if user.role == "EMPLOYEE":
        shared_filters = Q(user=user)
        if user.department:
            shared_filters |= Q(department=user.department)
        
        shared_table_ids = TableAccess.objects.filter(shared_filters).values_list("table_id", flat=True)
        q_filter = Q(id__in=shared_table_ids) | Q(created_by=user)
        if user.department:
            q_filter |= Q(department=user.department)
            if user.department.name.upper() == "SALES":
                q_filter |= Q(job_type="SALES")
        return qs.filter(q_filter).distinct()

    # Fallback
    return Table.objects.none()

def is_read_only(user, table):
    """An inactive table is read-only for everyone except Admins / Super Admins."""
    return not table.is_active and getattr(user, "role", None) not in ["SUPER_ADMIN", "ADMIN"]


def has_table_access(user, table, required_level="VIEW"):
    """
    Check if a user has a specific level of access to a Table.
    required_level: 'VIEW', 'EDIT', or 'ADMIN'
    """
    if not user.is_authenticated:
        return False

    if user.role in ["SUPER_ADMIN", "ADMIN"]:
        return True

    if required_level in ("EDIT", "ADMIN") and is_read_only(user, table):
        return False

    # If the user is the owner/creator of the table
    if table.created_by == user:
        return True

    # Dept Admin have admin level access in their department
    if user.role == "DEPARTMENT_ADMIN" and user.department and table.department == user.department:
        return True

    # Employees in the department have VIEW and EDIT access to their department's tables
    if user.department and table.department == user.department:
        if required_level in ["VIEW", "EDIT"]:
            return True

    # Sales team members have VIEW and EDIT access to SALES job_type tables
    if user.department and user.department.name.upper() == "SALES" and table.job_type == "SALES":
        if required_level in ["VIEW", "EDIT"]:
            return True

    # Check explicit access rules
    access_filters = Q(table=table)
    user_q = Q(user=user)
    if user.department:
        user_q |= Q(department=user.department)
    
    access_rules = TableAccess.objects.filter(access_filters & user_q)
    if not access_rules.exists():
        return False

    # Check access levels hierarchy: ADMIN > EDIT > VIEW
    levels_hierarchy = {
        "VIEW": 1,
        "EDIT": 2,
        "ADMIN": 3
    }
    
    max_user_level = 0
    for rule in access_rules:
        level_value = levels_hierarchy.get(rule.access_level, 0)
        if level_value > max_user_level:
            max_user_level = level_value

    required_value = levels_hierarchy.get(required_level, 1)
    return max_user_level >= required_value

def get_column_access_level(user, column):
    """
    Check the permission level for a column for a user.
    Returns: 'HIDDEN', 'READ_ONLY', or 'EDITABLE'
    """
    if not user.is_authenticated:
        return "HIDDEN"

    if user.role in ["SUPER_ADMIN", "ADMIN"]:
        return "EDITABLE"

    # If the user is table creator or department admin for this table
    table = column.table
    if table.created_by == user:
        return "EDITABLE"

    if user.role == "DEPARTMENT_ADMIN" and user.department and table.department == user.department:
        return "EDITABLE"

    # System columns default to read-only for employees or editable based on context
    # S_NO, DATE, DUE_DATE, TASK_NAME, INITIAL_MAIL, ALERT_MAIL
    # Let's check ColumnAccess
    try:
        access_rule = ColumnAccess.objects.get(column=column, user=user)
        return access_rule.access_level
    except ColumnAccess.DoesNotExist:
        # Default behavior:
        if table.job_type in ["LIST_PID", "GENERAL"]:
            if has_table_access(user, table, "EDIT"):
                return "EDITABLE"
            return "READ_ONLY"

        # System columns default to read-only for employees or editable based on context
        # S_NO, DATE, DUE_DATE, TASK_NAME, INITIAL_MAIL, ALERT_MAIL
        if column.is_system_column:
            if column.name == "S_NO":
                return "READ_ONLY"
            if column.name in ["INITIAL_MAIL", "ALERT_MAIL"]:
                # Only admins can edit email status columns directly
                if user.role in ["SUPER_ADMIN", "ADMIN", "DEPARTMENT_ADMIN"]:
                    return "EDITABLE"
                return "READ_ONLY"
            # DUE_DATE, TASK_NAME, DATE: editable if they have edit permission on the table
            if has_table_access(user, table, "EDIT"):
                return "EDITABLE"
            return "READ_ONLY"

        # Non-system columns: editable if they have table EDIT access
        if has_table_access(user, table, "EDIT"):
            return "EDITABLE"
        return "READ_ONLY"

def get_employees_with_table_access(table):
    """
    Get all active employees who have access (VIEW, EDIT, or ADMIN) to the table.
    For LIST_PID tables, this includes creators, departmental admins, super admins, 
    and users matching explicit access rules.
    """
    from employee_management.models import EmployeeUser
    from tables.models import TableAccess
    from django.db.models import Q
    
    all_employees = EmployeeUser.objects.filter(is_active=True)
    
    q_filter = Q(role__in=["SUPER_ADMIN", "ADMIN"])
    
    if table.created_by:
        q_filter |= Q(id=table.created_by.id)
        
    if table.department:
        q_filter |= Q(role="DEPARTMENT_ADMIN", department=table.department)
        
    access_rules = TableAccess.objects.filter(table=table)
    user_ids = access_rules.filter(user__isnull=False).values_list("user_id", flat=True)
    dept_ids = access_rules.filter(department__isnull=False).values_list("department_id", flat=True)
    
    if user_ids:
        q_filter |= Q(id__in=user_ids)
    if dept_ids:
        q_filter |= Q(department_id__in=dept_ids)
        
    return all_employees.filter(q_filter).distinct()

def get_employees_with_editor_or_admin_access(table):
    """
    Get all active employees who have ADMIN or EDIT access to the given table.
    This includes Super Admins, Admins, Department Admins (for the table's department),
    the table creator, and users/departments with explicit EDIT or ADMIN TableAccess.
    """
    from employee_management.models import EmployeeUser
    from tables.models import TableAccess
    from django.db.models import Q

    all_employees = EmployeeUser.objects.filter(is_active=True)

    q_filter = Q(role__in=["SUPER_ADMIN", "ADMIN"])

    if table.created_by:
        q_filter |= Q(id=table.created_by.id)

    if table.department:
        q_filter |= Q(role="DEPARTMENT_ADMIN", department=table.department)

    edit_access_rules = TableAccess.objects.filter(table=table, access_level__in=["EDIT", "ADMIN"])
    user_ids = edit_access_rules.filter(user__isnull=False).values_list("user_id", flat=True)
    dept_ids = edit_access_rules.filter(department__isnull=False).values_list("department_id", flat=True)

    if user_ids:
        q_filter |= Q(id__in=user_ids)
    if dept_ids:
        q_filter |= Q(department_id__in=dept_ids)

    return all_employees.filter(q_filter).distinct()


