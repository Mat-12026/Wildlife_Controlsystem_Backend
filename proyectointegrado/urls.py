"""
URL configuration for proyectointegrado project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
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
from django.contrib import admin
from django.urls import path, include
from django.contrib.auth import views as auth_views
from WLA.views import (
    servicios_parciales,
    tarifas_v1_redirect,
    reservas_activas_redirect,
    servicios_cacheados,
    clientes_v1_redirect,
)

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('WLA.urls')),
    path('login/', auth_views.LoginView.as_view(template_name='WLA/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('api/servicios/parcial/', servicios_parciales, name='servicios-parciales'),
    path('api/servicios/parcial/', servicios_parciales, name='servicios-parciales'),
    path('api/servicios/cache/', servicios_cacheados, name='servicios-cache'),
    path('api/tarifas-v1/', tarifas_v1_redirect, name='tarifas-v1'),
    path('api/reservas-activas/', reservas_activas_redirect, name='reservas-activas'),
    path('api/clientes-v1/', clientes_v1_redirect, name='clientes-v1'),
]
