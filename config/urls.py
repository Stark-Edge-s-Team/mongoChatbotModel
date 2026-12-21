from django.contrib import admin
from django.urls import include, path, re_path

handler404 = "rag.api_errors.not_found"
handler500 = "rag.api_errors.server_error"

urlpatterns = [
    path("admin/", admin.site.urls),
    re_path(r"^(?:api/)?auth/", include("rag.auth_urls")),
    path("", include("rag.urls")),
]
