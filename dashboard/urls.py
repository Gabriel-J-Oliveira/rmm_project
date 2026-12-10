from django.urls import path

from . import views

app_name = 'dashboard'

urlpatterns = [
    path('', views.index, name='index'),
    path('endpoints/<uuid:pk>/terminal-grants/', views.endpoint_terminal_grants,
         name='endpoint-terminal-grants'),
]
