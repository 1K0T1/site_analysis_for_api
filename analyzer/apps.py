from django.apps import AppConfig


class AnalyzerConfig(AppConfig):
    name = "analyzer"

    def ready(self) -> None:
        import analyzer.signals  # noqa: F401
