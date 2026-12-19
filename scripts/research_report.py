"""Generate the shared, immutable archival comparison for UI and thesis."""
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STUDIES = {
    "Ранжирование, 1 месяц проверки": "research-cycle-2026-12-19-val1.jsonl",
    "Ранжирование, 2 месяца проверки": "research-cycle-2026-12-19-val2.jsonl",
    "Событийные импульсы": "research-event-impulse-2026-12-19.jsonl",
    "Вероятность барьерного исхода": "research-barrier-probability-2026-12-19.jsonl",
    "Калибровка барьерного исхода": "research-calibrated-barrier-2026-12-19.jsonl",
}


def summarize(root=ROOT):
    data = []
    for label, file in STUDIES.items():
        records = [json.loads(line) for line in (root/"docs"/file).read_text().splitlines()]
        rows = [r for r in records if "month" in r or "test_month" in r]
        for r in rows:
            if "test_month" in r:
                r["month"] = r["test_month"]
                r["stress"] = r["doubled_cost_test"]
        assert [r["month"] for r in rows] == [f"2026-{i:02}" for i in range(1, 9)], file
        monthly = [{"month": r["month"], "net": r["test"]["net"],
                    "stress": r["stress"]["net"], "fills": r["test"]["trades"]} for r in rows]
        data.append(dict(label=label, source=file, monthly=monthly,
                         net=math.prod(1+r["net"] for r in monthly)-1,
                         stress=math.prod(1+r["stress"] for r in monthly)-1,
                         active=sum(r["fills"]>0 for r in monthly),
                         target=sum(r["net"]>=.1 for r in monthly),
                         fills=sum(r["fills"] for r in monthly)))
    return data


if __name__ == "__main__":
    path = ROOT/"apps/web/src/data/research-summary.json"
    path.write_text(json.dumps(summarize(), ensure_ascii=False, indent=2)+"\n")
