"""Logging configuration, called once at program start (CLI or API).

LOG_FORMAT=text  readable lines for a developer's terminal (default)
LOG_FORMAT=json  one JSON object per line, for log tools (Grafana Loki, Datadog,
                 CloudWatch...) that search and chart fields like doc= or status=.

Rule everywhere in DocFlow: log facts about processing (ids, statuses, timings,
token counts), never document contents, names, amounts or API keys.
"""

import json
import logging
import sys
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    handler = logging.StreamHandler(sys.stderr)  # logs to stderr, so stdout stays clean for JSON output
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # Third-party libraries are chatty at INFO (one line per HTTP request); keep only their warnings.
    for noisy in ("httpx", "httpx2", "google_genai", "google.genai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
