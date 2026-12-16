from django.urls import path

from . import views

app_name = "cal_kit"

urlpatterns = [
    path("", views.calendar_view, name="calendar"),
    path("events.json", views.events_json_view, name="events_json"),
    path("check-conflict/", views.conflict_check_view, name="check_conflict"),
    path("save/", views.save_event_view, name="save_event"),
    path("events/editor/", views.event_editor_view, name="event_editor_new"),
    path("events/<int:pk>/editor/", views.event_editor_view, name="event_editor_edit"),
    path("move/<str:pk>/", views.move_event_view, name="move_event"),
    path("delete/<str:pk>/", views.delete_event_view, name="delete_event"),
    path("feed.ics", views.ical_feed_view, name="ical_feed"),
    path("categories/save/", views.save_category_view, name="save_category"),
    path("categories/<int:pk>/delete/", views.delete_category_view, name="delete_category"),
    path("offerings/", views.offering_list_view, name="offering_list"),
    path("programs/", views.program_list_view, name="program_list"),
    path("consistency/", views.course_consistency_view, name="course_consistency"),
    path("offerings/editor/", views.offering_editor_view, name="offering_editor_new"),
    path("offerings/<int:pk>/editor/", views.offering_editor_view, name="offering_editor_edit"),
    path("offerings/reorder/", views.offering_reorder_view, name="offering_reorder"),
    path("offerings/<int:pk>/duplicate/", views.offering_duplicate_view, name="offering_duplicate"),
    path("offerings/<int:pk>/toggle-active/", views.offering_toggle_active_view, name="offering_toggle_active"),
    path("offerings/<int:pk>/approve/", views.offering_approve_view, name="offering_approve"),
    path("offerings/<int:pk>/create-event/", views.offering_create_event_view, name="offering_create_event"),
    path("offerings/<int:pk>/delete/", views.offering_delete_view, name="offering_delete"),
    path("billing/", views.billing_overview_view, name="billing_overview"),
    path("events/<int:pk>/billing/", views.event_billing_view, name="event_billing"),
    path("events/<int:pk>/billing/session-action/", views.event_session_action_view, name="event_session_action"),
    path("events/<int:pk>/billing/notify/", views.event_notify_participants_view, name="event_notify_participants"),
    path("events/<int:pk>/billing/csv/", views.event_billing_csv_view, name="event_billing_csv"),
    path("events/<int:pk>/billing/credit-note.pdf", views.event_credit_note_pdf_view, name="event_credit_note_pdf"),
    path("events/<int:pk>/billing/to-finance/", views.event_billing_to_finance_view, name="event_billing_to_finance"),
    path("events/<int:pk>/billing/add-cost/", views.event_billing_add_cost_view, name="event_billing_add_cost"),
    path("events/<int:pk>/billing/override/", views.event_billing_override_view, name="event_billing_override"),
    path("events/<int:pk>/recap/", views.recap_manage_view, {"target_type": "event"}, name="event_recap"),
    path("offerings/<int:pk>/recap/", views.recap_manage_view, {"target_type": "offering"}, name="offering_recap"),
    path("programs/<int:pk>/recap/", views.recap_manage_view, {"target_type": "program"}, name="program_recap"),
]
