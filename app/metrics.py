from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass


@dataclass
class _Stats:
    count: int = 0
    errors_5xx: int = 0
    total_duration_ms: float = 0.0


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_route: dict[tuple[str, str, int], _Stats] = defaultdict(_Stats)
        self._total = _Stats()

    def observe(self, *, method: str, path: str, status_code: int, duration_ms: float) -> None:
        key = (method.upper(), path, status_code)
        with self._lock:
            s = self._by_route[key]
            s.count += 1
            s.total_duration_ms += duration_ms
            if status_code >= 500:
                s.errors_5xx += 1
            self._total.count += 1
            self._total.total_duration_ms += duration_ms
            if status_code >= 500:
                self._total.errors_5xx += 1

    def snapshot(self) -> dict:
        with self._lock:
            by_route = []
            for (method, path, status_code), s in sorted(self._by_route.items()):
                avg = (s.total_duration_ms / s.count) if s.count else 0.0
                by_route.append({
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "count": s.count,
                    "errors_5xx": s.errors_5xx,
                    "total_duration_ms": round(s.total_duration_ms, 3),
                    "avg_duration_ms": round(avg, 3),
                })
            total = self._total
            avg_total = (total.total_duration_ms / total.count) if total.count else 0.0
            return {
                "total_requests": total.count,
                "total_5xx_errors": total.errors_5xx,
                "total_duration_ms": round(total.total_duration_ms, 3),
                "avg_duration_ms": round(avg_total, 3),
                "routes": by_route,
            }

    def reset(self) -> None:
        with self._lock:
            self._by_route.clear()
            self._total = _Stats()


metrics = MetricsRegistry()
