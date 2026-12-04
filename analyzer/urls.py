from django.urls import path, reverse_lazy
from django.contrib.auth import views as auth_views
from . import views

urlpatterns = [
    path('', views.index_view, name='index'),
    path('register/', views.register_view, name='register'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('analyze/', views.analyze_view, name='analyze'),
    path(
        'analyze/projects/<uuid:project_id>/files/<int:file_id>/',
        views.download_file_view,
        name='download_file',
    ),
    path(
        'analyze/projects/<uuid:project_id>/zip/<str:file_type>/',
        views.download_zip_view,
        name='download_zip',
    ),
    path(
        'analyze/projects/<uuid:project_id>/extract-links/',
        views.extract_links_view,
        name='extract_links',
    ),
    path(
        'analyze/projects/<uuid:project_id>/extract-media/',
        views.extract_media_view,
        name='extract_media',
    ),
    path(
        'analyze/projects/<uuid:project_id>/capture-flow/',
        views.capture_flow_view,
        name='capture_flow',
    ),
    path(
        'analyze/projects/<uuid:project_id>/analyze-js/',
        views.analyze_js_view,
        name='analyze_js',
    ),
    path(
        'analyze/projects/<uuid:project_id>/delete/',
        views.delete_project_view,
        name='delete_project',
    ),
    path(
        'analyze/projects/<uuid:project_id>/files/<int:file_id>/beautify/',
        views.beautify_js_view,
        name='beautify_js',
    ),
    path(
        'analyze/projects/<uuid:project_id>/files/<int:file_id>/deobfuscate/',
        views.deobfuscate_js_view,
        name='deobfuscate_js',
    ),
    path(
        'analyze/projects/<uuid:project_id>/files/<int:file_id>/ai-analyze/',
        views.ai_analyze_file_view,
        name='ai_analyze_file',
    ),
    # Password reset email form
    path(
        'password-reset/',
        auth_views.PasswordResetView.as_view(
            template_name='restore_gmail.html',
            success_url=reverse_lazy('password_reset_done'),
        ),
        name='password_reset',
    ),
    # Password reset email sent confirmation
    path(
        'password-reset/done/',
        auth_views.PasswordResetDoneView.as_view(
            template_name='restore_gmail_done.html',
        ),
        name='password_reset_done',
    ),
    # New password confirmation form
    path(
        'reset/<uidb64>/<token>/',
        auth_views.PasswordResetConfirmView.as_view(
            template_name='restore_password.html',
            success_url=reverse_lazy('password_reset_complete'),
        ),
        name='password_reset_confirm',
    ),
    # Password reset completion page
    path(
        'reset/done/',
        auth_views.PasswordResetCompleteView.as_view(
            template_name='restore_password_complete.html',
        ),
        name='password_reset_complete',
    ),
]