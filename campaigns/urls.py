from django.urls import path

from . import views, views_automations

app_name = "campaigns"

urlpatterns = [
    path("campaigns/", views.campaign_list, name="list"),
    path("campaigns/new/", views.campaign_create, name="create"),
    path("campaigns/<int:campaign_id>/", views.campaign_detail, name="detail"),
    path("campaigns/<int:campaign_id>/export/", views.campaign_recipient_export, name="recipient_export"),
    path("campaigns/<int:campaign_id>/edit/", views.campaign_edit, name="edit"),
    path("campaigns/<int:campaign_id>/clone/", views.campaign_clone, name="clone"),
    path("campaigns/<int:campaign_id>/action/", views.campaign_action, name="action"),
    path("campaigns/api/audience-preview/", views.audience_preview_ajax, name="audience_preview"),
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

