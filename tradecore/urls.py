"""
URL configuration for tradecore project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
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
from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path

from django.http import HttpResponse
from . import seo

def llms_txt(request):
    content = (
        "# TradeCore BMS\n"
        "> TradeCore (TradeCore BMS) is an all-in-one cloud Point of Sale (POS), inventory, credit tracking, and business management system developed by Meron Tech (a subsidiary of Meron Company Ltd) in Dodoma, Tanzania.\n\n"
        "## What TradeCore Does\n"
        "- Fast Point of Sale (POS) checkout, barcode scanning, and thermal receipt printing.\n"
        "- Real-time stock and inventory management across multiple branches and stores.\n"
        "- Customer credit (mkopo) tracking, partial payments, and automated debt ledger.\n"
        "- Business expense tracking, staff role permissions, and instant profit/loss reports.\n\n"
        "## Official Links\n"
        "- Web Application: https://tradecore.merontech.co.tz/\n"
        "- Developer: Meron Tech (https://merontech.co.tz)\n"
    )
    return HttpResponse(content, content_type="text/plain; charset=utf-8")

urlpatterns = [
    path('admin/', admin.site.urls),
    path('robots.txt', seo.robots_txt, name='robots_txt'),
    path('sitemap.xml', seo.sitemap_xml, name='sitemap_xml'),
    path('llms.txt', llms_txt, name='llms_txt'),
    path('', include('pos_app.urls')),
    path('', seo.tradecore_public_home, name='tradecore_public_home'),
    path('tradecore/', seo.tradecore_public_home, name='tradecore_public_alias'),
    path('i18n/', include('django.conf.urls.i18n')),
]
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

