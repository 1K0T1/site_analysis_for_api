import uuid
from django.conf import settings
from django.db import models

# Site analysis project model
class Analysis(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('failed', 'Failed')
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    target_url = models.URLField(max_length=2048)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    error_message = models.TextField(blank=True, null=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='projects',
        db_index=True,
)
    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} — {self.target_url[:50]} ({self.status})"

# Downloaded project artifact file
class ViewFile(models.Model):
    FILE_TYPE_CHOICES = [
        ('html', 'HTML документ'),
        ('js', 'JavaScript скрипт'),
        ('media', 'Медиа'),
        ('json', 'JSON ответ'),
        ('other', 'Прочее'),
    ]
    view = models.ForeignKey(
        Analysis,
        on_delete=models.CASCADE,
        related_name='files',
    )
    name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=10, choices=FILE_TYPE_CHOICES)
    relative_path = models.CharField(max_length=1024)
    file_size = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['view', 'file_type']),
        ]

    def __str__(self):
        return f"{self.name} ({self.file_type})"

# Stored AI analysis result
class AiAnalysisResult(models.Model):
    view_file = models.ForeignKey(
        ViewFile,
        on_delete=models.CASCADE,
        related_name='ai_analyses',
    )
    prompt_addition = models.TextField(blank=True, null=True)
    response_text = models.TextField()
    model_name = models.CharField(max_length=100, default='gemini-3-flash-preview')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"AI анализ {self.view_file.name}"