from django.contrib import admin
from .models import Analysis, ViewFile, AiAnalysisResult


@admin.register(Analysis)
class AnalysisAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'target_url', 'status', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('target_url', 'user__username')
    readonly_fields = ('id', 'created_at')


@admin.register(ViewFile)
class ViewFileAdmin(admin.ModelAdmin):
    list_display = ('name', 'file_type', 'file_size', 'view', 'created_at')
    list_filter = ('file_type', 'created_at')
    search_fields = ('name', 'relative_path')
    readonly_fields = ('created_at',)


@admin.register(AiAnalysisResult)
class AiAnalysisResultAdmin(admin.ModelAdmin):
    list_display = ('view_file', 'model_name', 'created_at')
    list_filter = ('model_name', 'created_at')
    readonly_fields = ('created_at',)
