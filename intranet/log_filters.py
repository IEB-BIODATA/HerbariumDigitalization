import logging

PROJECT_PREFIXES = ("apps", "intranet", "__main__")


class ProjectLevelFilter(logging.Filter):
    def __init__(self, project_level="INFO", others_level="WARNING"):
        super().__init__()
        self.project_level = logging.getLevelName(project_level)
        self.others_level = logging.getLevelName(others_level)

    def _is_project(self, name: str) -> bool:
        if name == "root":
            return True
        return any(name == prefix or name.startswith(prefix + ".") for prefix in PROJECT_PREFIXES)

    def filter(self, record: logging.LogRecord) -> bool:
        threshold = self.project_level if self._is_project(record.name) else self.others_level
        return record.levelno >= threshold
