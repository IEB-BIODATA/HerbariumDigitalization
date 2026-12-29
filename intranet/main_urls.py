"""intranet URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.conf.urls import include
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.contrib.auth.views import LogoutView
from django.urls import re_path
from django.contrib.auth.decorators import login_required
from django.urls import path
from django.views.static import serve


urlpatterns = [
    re_path(r'^admin/', admin.site.urls),
    re_path(r'^', include('apps.home.urls'), name='index'),
    re_path(r'^', include('apps.digitalization.urls')),
    re_path(r'^catalog/', include('apps.catalog.urls'), name='index'),
    re_path(r'^accounts/login/', auth_views.LoginView.as_view(), name='login'),
    re_path(r'^logout/', LogoutView.as_view(next_page=settings.LOGOUT_REDIRECT_URL), name='logout'),
]

handler404 = 'intranet.views.handler404'
handler500 = 'intranet.views.handler500'


if settings.DEBUG and settings.DEV_HYBRID_STORAGE:

    urlpatterns += static(
        settings.DEV_MEDIA_URL + "media/public/",
        document_root=(
            settings.DEV_MEDIA_ROOT / "media/public"
        ),
    )

    urlpatterns += [
        path(
            "__dev_media__/media/private/<path:path>",
            login_required(serve),
            {
                "document_root": (
                    settings.DEV_MEDIA_ROOT / "media/private"
                )
            },
        ),
    ]

#if settings.DEBUG:
#    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
#    urlpatterns += static('media/', document_root=settings.MEDIA_ROOT)
