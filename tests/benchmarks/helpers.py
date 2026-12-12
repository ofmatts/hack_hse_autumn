"""Общие построители данных для тестов бенчмарка."""

import json
from pathlib import Path


def task_row(idx: int, prompt: str = "промпт", language: str = "en") -> dict:
    return {
        "idx": idx,
        "language": language,
        "theme": "Health",
        "prompt": prompt,
        "license": "CC BY 4.0",
        "content": {
            "task": f"задача {idx}",
            "rubric": {"info_recall": ["a", "b"], "analysis": ["c"], "presentation": []},
            "blocked": {"title": "T", "authors": [], "urls": ["https://bad.example/x/"]},
        },
    }


def write_tasks(directory: str, rows: list[dict]) -> Path:
    path = Path(directory) / "tasks.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return path


def judged_row(idx: int, scores: dict, model: str = "m") -> dict:
    return {"model": model, "idx": idx, "result": {"task": "t", "scores": scores}}
