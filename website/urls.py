from django.urls import path

from . import views

app_name = 'website'

urlpatterns = [
    path('',         views.home,    name='home'),
    path('about/',   views.about,   name='about'),
    path('team/',    views.team,    name='team'),
    path('pricing/', views.pricing, name='pricing'),
    path('contact/', views.contact, name='contact'),
    path('terms/',   views.terms,   name='terms'),
    path('privacy/', views.privacy, name='privacy'),
]
