from django.urls import path, reverse_lazy
from django.views.generic import RedirectView
from django.views.decorators.cache import never_cache
from django.views.i18n import JavaScriptCatalog
from . import views
from . import retail_views
from django.contrib.auth import views as auth_views
from .pwa import service_worker

urlpatterns = [
    path("tradecore-jsi18n/", never_cache(JavaScriptCatalog.as_view(domain="django")), name="tradecore_jsi18n"),
    path("mauzo/cash-shift/", retail_views.cash_shift_view, name="cash_shift"),
    path("mauzo/cash-shift/<int:shift_id>/report/", retail_views.cash_shift_report, name="cash_shift_report"),
    path("stoo/product/<int:product_id>/retail/", retail_views.product_profile_view, name="retail_product_profile"),
    path("stoo/product/<int:product_id>/tracking/", retail_views.tracking_register, name="retail_tracking"),
    path("api/product-options/<int:product_id>/", retail_views.product_options, name="product_options"),
    path("api/address-options/", retail_views.address_options, name="address_options"),
    path("setup/business-features/", retail_views.business_features_onboarding, name="business_features_onboarding"),
    path("settings/business-features/", retail_views.business_features_view, name="business_features"),
    path("api/held-carts/", retail_views.held_carts_api, name="held_carts_api"),
    path("api/held-carts/<int:cart_id>/", retail_views.held_carts_api, name="held_cart_detail"),
    path("service-worker.js", service_worker, name="service_worker"),
    # --- DASHBOARD & AUTHENTICATION ---
    path("demo/start/", views.quick_demo_start, name="quick_demo_start"),
    path("demo/feedback/", views.submit_demo_feedback, name="submit_demo_feedback"),
    path('', views.dashboard, name='dashboard'),
    # Installed versions may still launch the former manifest start URL.
    path('dashboard/', RedirectView.as_view(pattern_name='dashboard', permanent=False, query_string=True), name='pwa_dashboard_legacy'),
    path('login/', views.login_view, name='login'),
    path('register/', views.register_view, name='register'),
    path('logout/', views.logout_view, name='logout'),
    path('api/user/lock-screensaver/asset/', views.lock_screensaver_asset, name='lock_screensaver_asset'),
    
    # --- WAFANYAKAZI ---
    path('wafanyakazi/', views.wafanyakazi_view, name='wafanyakazi'),
    path('wafanyakazi/<int:user_id>/edit/', views.hariri_mfanyakazi, name='hariri_mfanyakazi'),
    path('sajili-mfanyakazi/', views.sajili_mfanyakazi, name='sajili_mfanyakazi'),
    path('badili-hali/<int:user_id>/', views.badili_hali_mfanyakazi, name='badili_hali_mfanyakazi'),
    path('futa-mfanyakazi/<int:user_id>/', views.futa_mfanyakazi, name='futa_mfanyakazi'),
    
    # --- KURASA NYINGINEZO ---
    path('wateja/', views.wateja_view, name='wateja'),
    path('wateja/<int:customer_id>/edit/', views.edit_mteja, name='edit_mteja'),
    path('wateja/<int:customer_id>/invoices/<str:invoice_number>/payments/', views.record_invoice_payment, name='record_invoice_payment'),
    path('wateja/<int:customer_id>/invoices/<str:invoice_number>/payments/<int:payment_id>/edit/', views.edit_invoice_payment, name='edit_invoice_payment'),
    path('wateja/<int:customer_id>/opening-balance/payments/', views.record_opening_balance_payment, name='record_opening_balance_payment'),
    path('wateja/<int:customer_id>/opening-balance/payments/<int:payment_id>/edit/', views.edit_opening_payment, name='edit_opening_payment'),
    path('proforma/create/', views.create_proforma, name='create_proforma'),
    path('proforma/<int:proforma_id>/', views.proforma_detail, name='proforma_detail'),
    path('proforma/<int:proforma_id>/pdf/', views.proforma_pdf, name='proforma_pdf'),
    path('shared/proforma/<str:token>/', views.shared_proforma, name='shared_proforma'),
    path('shared/proforma/<str:token>/pdf/', views.shared_proforma_pdf, name='shared_proforma_pdf'),
    path('shared/invoice/<str:token>/', views.shared_receipt, name='shared_receipt'),
    path('wateja/import/', views.import_customers, name='import_customers'),
    path('mauzo/', views.mauzo_view, name='mauzo'),
    path('receipt/<int:sale_id>/', views.receipt_view, name='receipt'),
    path('receipt/<int:sale_id>/pdf/', views.receipt_pdf, name='receipt_pdf'),
    path('ujumbe/', views.ujumbe_view, name='ujumbe'),
    path('matumizi/', views.matumizi_view, name='matumizi'),
    path('ripoti/', views.ripoti_view, name='ripoti'),
    path('ripoti/daily/', views.daily_report_view, name='daily_report'),
    path('ripoti/daily/pdf/', views.daily_report_pdf, name='daily_report_pdf'),
    path('ripoti/daily/public/<str:token>/pdf/', views.daily_report_pdf_public, name='daily_report_pdf_public'),
    path('stoo/', views.inventory_view, name='stoo_bidhaa'),
    path('stoo/search/', views.product_search_api, name='product_search_api'),
    path('stoo/scan/', views.inventory_scan_api, name='inventory_scan_api'),
    path('stoo/snapshot/', views.inventory_snapshot_api, name='inventory_snapshot_api'),
    path('stoo/product/<int:product_id>/detail/', views.inventory_product_detail, name='inventory_product_detail'),
    path('stoo/stock-in/', views.inventory_stock_in, name='inventory_stock_in'),
    path('stoo/transfer/', views.inventory_transfer, name='inventory_transfer'),
    path('stoo/adjustment/', views.inventory_adjustment, name='inventory_adjustment'),
    path('stoo/stock-take/', views.inventory_stock_take, name='inventory_stock_take'),
    path('stoo/inventory-report.pdf', views.inventory_full_report_pdf, name='inventory_full_report_pdf'),
    path('stoo/import/', views.import_products, name='import_products'),
    path('stoo/import-stock/', views.import_stock_to_location, name='import_stock_to_location'),
    path('stoo/phone-scanner/', views.phone_scanner_page, name='phone_scanner_page'),
    path('stoo/phone-scanner/start/', views.phone_scanner_start, name='phone_scanner_start'),
    path('stoo/phone-scanner/poll/', views.phone_scanner_poll, name='phone_scanner_poll'),
    path('stoo/phone-scanner/stop/', views.phone_scanner_stop, name='phone_scanner_stop'),
    path('stoo/phone-scanner/heartbeat/', views.phone_scanner_heartbeat, name='phone_scanner_heartbeat'),
    path('stoo/phone-scanner/scan/', views.phone_scanner_receive, name='phone_scanner_receive'),
    path('stoo/ask/', views.tradecore_inventory_question, name='tradecore_inventory_question'),
    path('stoo/product/<int:product_id>/edit/', views.edit_product, name='edit_product'),
    path('stoo/product/<int:product_id>/delete/', views.delete_product, name='delete_product'),
    path('stoo/product/<int:product_id>/barcode/', views.print_product_barcode, name='print_product_barcode'),
    path('stoo/product/<int:product_id>/barcode/regenerate/', views.regenerate_product_barcode, name='regenerate_product_barcode'),
    
    path('sajili-bidhaa/', views.sajili_bidhaa, name='sajili_bidhaa'),
    path('sajili-mteja-haraka/', views.sajili_mteja_haraka, name='sajili_mteja_haraka'), 
    path('upload_profile_picture/', views.upload_profile_picture, name='upload_profile_picture'),
    path('delete_profile_picture/', views.delete_profile_picture, name='delete_profile_picture'),
    path('api/user/preferences/', views.user_preferences_api, name='user_preferences_api'),
    path('api/business/profile/', views.business_profile_settings_api, name='business_profile_settings_api'),
    path('api/user/lock-screensaver/', views.lock_screensaver_api, name='lock_screensaver_api'),
    path('api/auth/lock-session/', views.lock_session, name='lock_session'),
    path('api/auth/unlock-session/', views.unlock_session, name='auth_unlock_session'),
    path('api/session/unlock/', views.unlock_session, name='unlock_session'),
    path('api/notifications/feed/', views.notifications_feed_api, name='notifications_feed_api'),
    
    path("password-reset/", auth_views.PasswordResetView.as_view(
        template_name="registration/password_reset_form.html",
        email_template_name="registration/password_reset_email.txt",
        subject_template_name="registration/password_reset_subject.txt",
        success_url=reverse_lazy("password_reset_done"),
    ), name="password_reset"),

    path("password-reset/done/", auth_views.PasswordResetDoneView.as_view(
        template_name="registration/password_reset_done.html",
    ), name="password_reset_done"),

    path("password-reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(
        template_name="registration/password_reset_confirm.html",
        success_url=reverse_lazy("password_reset_complete"),
    ), name="password_reset_confirm"),

    path("password-reset/complete/", auth_views.PasswordResetCompleteView.as_view(
        template_name="registration/password_reset_complete.html",
    ), name="password_reset_complete"),

    
    path("purchase-requests/smart-create/", views.create_smart_reorder_request, name="smart_reorder_create"),
    path("purchase-requests/create/", views.create_purchase_request, name="purchase_request_create"),
    path("purchase-requests/comparison/", views.purchase_request_comparison, name="purchase_request_comparison"),
    path("purchase-requests/<int:request_id>/detail/", views.purchase_request_detail, name="purchase_request_detail"),
    path("purchase-requests/<int:request_id>/approve/", views.approve_purchase_request, name="purchase_request_approve"),
    path("purchase-requests/<int:request_id>/request-changes/", views.request_purchase_request_changes, name="purchase_request_changes"),
    path("purchase-requests/<int:request_id>/reject/", views.reject_purchase_request, name="purchase_request_reject"),
    path("notifications/<int:notification_id>/read/", views.mark_notification_read, name="notification_mark_read"),
    path("notifications/<int:notification_id>/delete/", views.delete_notification, name="notification_delete"),
    path("notifications/mark-all-read/", views.mark_all_notifications_read, name="notifications_mark_all_read"),
    path("notifications/clear/", views.clear_notifications, name="notifications_clear_all"),
    path("notifications/live/dismiss/", views.dismiss_live_notification_alert, name="notifications_dismiss_live"),
    path("notifications/purchase-requests/mark-read/", views.mark_pending_purchase_request_notifications_read, name="notifications_mark_pending_orders_read"),
    path("notifications/purchase-requests/dismiss/", views.dismiss_pending_purchase_request_alerts, name="notifications_dismiss_pending_orders"),
    path(
        "returns/<int:return_id>/approve/",
        views.approve_sale_return,
        name="sale_return_approve",
    ),
    path(
        "returns/<int:return_id>/reject/",
        views.reject_sale_return,
        name="sale_return_reject",
    ),

    path('control/login/', views.control_room_login, name='control_room_login'),
    path('control/logout/', views.control_room_logout, name='control_room_logout'),
    path('control/', views.control_room, name='control_room'),
    path('control/feedback/<int:feedback_id>/reply/', views.control_room_feedback_reply, name='control_room_feedback_reply'),
    path('billing/', views.billing_page, name='billing'),
    path('billing/mobile/initiate/', views.initiate_mobile_payment, name='initiate_mobile_payment'),
    path('billing/mobile/status/', views.mobile_payment_status, name='mobile_payment_status'),
    path('billing/mobile/recheck/', views.recheck_mobile_payment, name='recheck_mobile_payment'),
    path('billing/bank/submit/', views.submit_bank_payment, name='submit_bank_payment'),
    path('billing/flutterwave/webhook/', views.flutterwave_webhook, name='flutterwave_webhook'),
    path('ujumbe/daily-report/settings/', views.daily_report_settings_api, name='daily_report_settings_api'),
    path('ujumbe/whatsapp/send/', views.whatsapp_send_api, name='whatsapp_send_api'),
    path('api/send-daily-report/', views.tuma_daily_report_whatsapp, name='send_daily_report'),

]
