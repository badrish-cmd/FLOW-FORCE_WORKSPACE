from django.urls import path

from . import views

app_name = "sales_followup"

urlpatterns = [
    path("", views.followup_list, name="list"),
    path("ffe/", views.followup_list, {"company": "FFE"}, name="list_ffe"),
    path("followed-up/", views.followed_up, name="followed_up"),
    path("my/", views.my_enquiries, name="my"),
    path("my/ffe/", views.my_enquiries, {"company": "FFE"}, name="my_ffe"),
    path("my/new/", views.new_enquiry, name="new"),
    path("my/ffe/new/", views.new_enquiry, {"company": "FFE"}, name="new_ffe"),
    path("weekly-report/", views.weekly_report, name="weekly"),
    path("<int:pk>/log/", views.log_followup, name="log"),
    path("monitor/", views.monitor, name="monitor"),
    path("access/", views.team_access, name="access"),
    path("crm/connect/", views.crm_connect, name="crm_connect"),
    path("crm/disconnect/", views.crm_disconnect, name="crm_disconnect"),
    path("<int:pk>/", views.followup_detail, name="detail"),
    path("entries/<int:entry_id>/edit/", views.entry_edit, name="entry_edit"),
    path("entries/<int:entry_id>/delete/", views.entry_delete, name="entry_delete"),
]
