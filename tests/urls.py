from django.urls import path

from railguns.urls import urlpatterns as railguns_urlpatterns

from .app.endpoints import api

urlpatterns = [*railguns_urlpatterns, path("", api.urls)]  # Django 读 ROOT_URLCONF 的 urlpatterns
