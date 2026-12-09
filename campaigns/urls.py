from django.urls import path

from . import views, views_analytics, views_automations, views_continuous, views_followups

app_name = "campaigns"

urlpatterns = [
    path("campaigns/", views.campaign_list, name="list"),
    path("campaigns/new/", views.campaign_create, name="create"),
    path("campaigns/analytics/", views_analytics.campaign_analytics, name="analytics"),
    path("campaigns/<int:campaign_id>/", views.campaign_detail, name="detail"),
    path("campaigns/<int:campaign_id>/lead/<int:contact_id>/", views.campaign_lead_panel, name="lead_panel"),
    path("campaigns/<int:campaign_id>/export/", views.campaign_recipient_export, name="recipient_export"),
    path("campaigns/<int:campaign_id>/edit/", views.campaign_edit, name="edit"),
    path("campaigns/<int:campaign_id>/clone/", views.campaign_clone, name="clone"),
    path("campaigns/<int:campaign_id>/action/", views.campaign_action, name="action"),
    # Relaunch: follow-up texts (Day 1 / 4 / 9 / 45) to leads of a completed campaign that stay silent
    path("campaigns/<int:campaign_id>/relaunch/", views_followups.relaunch_settings, name="relaunch"),
    path("campaigns/<int:campaign_id>/relaunch/save/", views_followups.relaunch_save, name="relaunch_save"),
    path("campaigns/<int:campaign_id>/relaunch/launch/", views_followups.relaunch_launch, name="relaunch_launch"),
    path("campaigns/<int:campaign_id>/relaunch/stop/", views_followups.relaunch_stop, name="relaunch_stop"),
    path("campaigns/<int:campaign_id>/relaunch/preview/", views_followups.relaunch_preview,
         name="relaunch_preview"),
    path("campaigns/api/audience-preview/", views.audience_preview_ajax, name="audience_preview"),
    path("campaigns/api/preview-message/", views.preview_message, name="preview_message"),

    # Continuous campaigns (new leads from a connected CRM)
    path("campaigns/continuous/new/", views_continuous.continuous_create, name="continuous_create"),
    path("campaigns/continuous/save/", views_continuous.continuous_save, name="continuous_save"),
    path("campaigns/sources/connect/", views_continuous.source_connect, name="source_connect"),
    path("campaigns/sources/<int:source_id>/status/", views_continuous.source_status, name="source_status"),
    path("campaigns/sources/<int:source_id>/age/", views_continuous.source_age, name="source_age"),
    path("campaigns/<int:campaign_id>/live/", views_continuous.continuous_live, name="continuous_live"),
    path("campaigns/<int:campaign_id>/continuous-action/", views_continuous.continuous_action,
         name="continuous_action"),
    path("campaigns/test-send/", views.campaign_test_send, name="test_send"),

    # Automations (birthday, policy renewal) inside Campaigns
    path("campaigns/automations/", views_automations.automation_list, name="automations"),
    path("campaigns/automations/new/", views_automations.automation_edit, name="automation_create"),
    path("campaigns/automations/<int:automation_id>/", views_automations.automation_edit, name="automation_edit"),
    path("campaigns/automations/<int:automation_id>/activity/", views_automations.automation_activity,
         name="automation_activity"),
    path("campaigns/automations/<int:automation_id>/action/", views_automations.automation_action,
         name="automation_action"),

    # Templates (inside Campaigns)
    path("campaigns/templates/", views.templates_index, name="templates"),
    path("campaigns/templates/new/", views.template_create, name="template_create"),
    path("campaigns/templates/<int:template_id>/edit/", views.template_edit, name="template_edit"),
    path("campaigns/templates/<int:template_id>/delete/", views.template_delete, name="template_delete"),
    path("campaigns/templates/api/list/", views.templates_api_list, name="templates_api_list"),
    path("campaigns/templates/categories/new/", views.category_create, name="category_create"),
    path("campaigns/templates/categories/delete/", views.category_delete, name="category_delete"),
    path("campaigns/templates/categories/rename/", views.category_rename, name="category_rename"),
    path("campaigns/templates/reset-defaults/", views.templates_reset_defaults, name="templates_reset_defaults"),
]
