import datetime as dt

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import cache_page
from django.views.generic.base import RedirectView
from django.views.i18n import JavaScriptCatalog

# Django
urlpatterns = [
    path("admin/", admin.site.urls),
    path("i18n/", include("django.conf.urls.i18n")),
    path(
        "jsi18n/",
        cache_page(86400, key_prefix=f"js18n-{dt.datetime.now().astimezone().strftime("%Y%m%d")}")(
            JavaScriptCatalog.as_view()
        ),
        name="javascript-catalog",
    ),
]
# Vendor
urlpatterns += [
    path("ckeditor5/", include("django_ckeditor_5.urls"))
    # path("search/", include("haystack.urls"))
]
# Railgun S
urlpatterns += [path("favicon.ico", RedirectView.as_view(url=f"{settings.STATIC_URL}favicon.ico", permanent=True))]

urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

admin.site.site_header = _("app_name")
admin.site.site_title = _("app_name")
