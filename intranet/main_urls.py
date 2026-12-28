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

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

if settings.USE_LOCAL_MEDIA:
    from intranet.local_media import local_media
    urlpatterns += [re_path(r'^media/(?P<scope>public|private)/(?P<name>.+)$', local_media)]
