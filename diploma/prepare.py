"""Deterministic build from versioned research files. No web access."""
import json
from pathlib import Path
import re
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD = HERE/".build"
BUILD.mkdir(exist_ok=True)
cls = (ROOT/"vkr-class/vkr.cls").read_text()
cls = cls.replace(r"\setmainfont{Times New Roman}", r"\IfFontExistsTF{Times New Roman}{\setmainfont{Times New Roman}}{\setmainfont{Liberation Serif}}")
cls = cls.replace(r"\pdfpagewidth=#5", r"\ifdefined\pdfpagewidth\pdfpagewidth=#5\fi").replace(r"\pdfpageheight=#6", r"\ifdefined\pdfpageheight\pdfpageheight=#6\fi")
# The original class uses a custom caption implementation and custom list macros.
(BUILD/"vkr.cls").write_text(cls)
plt.rcParams.update({"font.family":"DejaVu Sans", "font.size":9, "pdf.fonttype":42})
data = json.loads((ROOT/"apps/web/src/data/research-summary.json").read_text())
labels = ["Ранг, 1 мес.", "Ранг, 2 мес.", "Импульсы", "Вероятность", "Калибровка"]
fig, ax = plt.subplots(figsize=(7.1,3.8))
xs = range(len(data))
ax.bar([x-.18 for x in xs],[100*d["net"] for d in data],.36,label="Сценарные затраты",color="#275d91")
ax.bar([x+.18 for x in xs],[100*d["stress"] for d in data],.36,label="Двойные затраты",color="#bc6744")
ax.set_xticks(list(xs),labels,rotation=12)
ax.set_ylabel("Составной результат, %")
ax.axhline(0,color="black",linewidth=.7)
ax.grid(axis="y",alpha=.22)
ax.legend()
fig.tight_layout()
fig.savefig(BUILD/"returns.pdf")
plt.close(fig)
fig, ax = plt.subplots(figsize=(7.1,4))
for d,label in zip(data,labels):
    ax.plot([m["month"][-2:] for m in d["monthly"]],[100*m["net"] for m in d["monthly"]],marker="o",label=label)
ax.axhline(10,ls="--",color="black",label="Цель")
ax.axhline(0,color="gray",linewidth=.8)
ax.set(xlabel="Месяц 2026 года",ylabel="Чистая доходность, %")
ax.grid(alpha=.22); ax.legend(ncol=2,fontsize=8)
fig.tight_layout(); fig.savefig(BUILD/"months.pdf"); plt.close(fig)

def diagram(file, nodes, links):
    fig,ax=plt.subplots(figsize=(7.2,3.5)); ax.set(xlim=(0,10),ylim=(0,5));ax.axis("off")
    for x,y,label in nodes:
        ax.add_patch(FancyBboxPatch((x-.98,y-.36),1.96,.72,boxstyle="round,pad=.08",facecolor="#eef3f8",edgecolor="#275d91"))
        ax.text(x,y,label,ha="center",va="center",fontsize=9)
    for i,j in links:
        x,y,_=nodes[i]; X,Y,_=nodes[j]
        ax.add_patch(FancyArrowPatch((x,y),(X,Y),arrowstyle="-|>",mutation_scale=12,color="#506070",shrinkA=43,shrinkB=43))
    fig.tight_layout();fig.savefig(BUILD/file,bbox_inches="tight");plt.close(fig)

diagram("architecture.pdf",[(1.2,4,"Vue / UI"),(5,4,"HTTP API"),(8.7,4,"Диспетчер"),(1.2,1.8,"MOEX / ISS"),(5,1.8,"Ядро Python"),(8.7,1.8,"Модели / RL"),(5,.55,"SQLite / файлы")],[(0,1),(1,2),(1,4),(2,5),(3,4),(4,5),(4,6)])
diagram("hrm.pdf",[(1.1,4,"Окна OHLCV"),(3.7,4,"GRU быстрый"),(6.3,4,"GRU медленный"),(8.8,4,"Внимание"),(8.8,1.5,"Актёр"),(6.3,1.5,"Критик"),(3.7,1.5,"Маски действий"),(1.1,1.5,"Симулятор")],[(0,1),(1,2),(2,3),(3,4),(3,5),(4,6),(6,7)])

body = (HERE/"content.md").read_text()
body += """
# СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ {.unnumbered}

1. ГОСТ 7.32-2017. Система стандартов по информации, библиотечному и издательскому делу. Отчёт о научно-исследовательской работе. Структура и правила оформления.
2. Schulman J., Wolski F., Dhariwal P., Radford A., Klimov O. Proximal Policy Optimization Algorithms. 2017. URL: https://arxiv.org/abs/1707.06347
3. Sutton R. S., Barto A. G. Reinforcement Learning: An Introduction. 2nd edition. MIT Press, 2018. URL: http://incompleteideas.net/book/the-book-2nd.html
4. Bailey D. H., Borwein J. M., López de Prado M., Zhu Q. J. The Probability of Backtest Overfitting. Journal of Computational Finance, 2017. DOI: 10.21314/JCF.2016.322.
5. Vaswani A. et al. Attention Is All You Need. 2017. URL: https://arxiv.org/abs/1706.03762
6. Московская биржа. Информационно-статистический сервер ISS. URL: https://iss.moex.com/iss/reference/
7. Документация Vue.js. URL: https://vuejs.org/
8. Документация Element Plus. URL: https://element-plus.org/
9. Документация FastAPI. URL: https://fastapi.tiangolo.com/
10. SQLite. Write-Ahead Logging. URL: https://sqlite.org/wal.html
11. Stable-Baselines3. Документация. URL: https://stable-baselines3.readthedocs.io/
12. PyTorch. Документация. URL: https://pytorch.org/docs/
13. OpenAI API. Документация. URL: https://platform.openai.com/docs/
14. Chaplygin A. LaTeX-шаблон ВКР. URL: https://github.com/alex-chaplygin/vkr-class
15. Traider Pro. Исходный код и отчёты экспериментов. URL: https://github.com/uia-zyx/uia-zyx-traider-pro

Дата обращения к электронным источникам: 19.12.2026.

# ПРИЛОЖЕНИЕ А. Протоколы и результаты исследований {.unnumbered}

В приложение включены исторические технические отчёты проекта. Они отражают состояние на момент выполнения соответствующих экспериментов; параметры, статусы и ранее перечисленные дефекты не следует трактовать как утверждение об актуальном состоянии всех модулей. Для сопоставления используются указанные в каждом отчёте условия. Сырые JSON и сценарии воспроизведения находятся в репозитории. Данные разных периодов не объединяются в единую доходность.

"""
body += """
Дополнительные материалы, сохранённые в репозитории и учтённые в аналитических главах: аудит от 16.12.2026 (проверка корректности расчёта, экономического результата и переноса качества); отчёт об обучении PPO, SAC, TD3 и ранжирующих моделей (ошибки оборота и награды); диагностика активного внутридневного режима (частота операций и расходы); исследование памяти на 30 бумагах (сравнение самостоятельных политик); аудит лаборатории PPO от 18.12.2026 (выбор контрольного чекпоинта). Полные исходные документы: audit-report-2026-12-16.md, model-training-report.md, intraday-active.md, memory-30.md и ppo-lab-audit.md в каталоге docs.

"""
files = [
"moex-hourly-audit.md","moex-speculative.md",
"intraday-study.md","portfolio-policies.md","trade-audit.md","session-30.md",
"hrm-ppo-review.md","automatic-training-review.md","research-cycle-2026-12-19.md",
"research-2026-12-19-direction.md","research-2026-12-19-neutral.md","research-event-impulse-2026-12-19.md","ai-news.md","gpu-training.md"]
for file in files:
    md = (ROOT/"docs"/file).read_text()
    md = re.sub(r"^(#{1,4})\s+(.+)$",lambda m: "#"*min(len(m[1])+1,4)+" "+m[2]+" {.unnumbered}",md,flags=re.M)
    body+=("\n\n" if file=="gpu-training.md" else "\n\\clearpage\n\n")+md+"\n\n"
body += """
# ПРИЛОЖЕНИЕ Б. Сравнение месячных результатов {.unnumbered}

Данные извлечены из зафиксированных журналов JSONL. Исполнения означают фактические исполнения в модели, а не количество законченных торговых циклов. Стресс использует двойной сценарий расходов. Нулевая доходность при нулевой активности означает отказ от торговли.

"""
body += "\nОбозначения: Р1 — ранжирование с одним месяцем проверки, Р2 — с двумя, И — импульс, В — вероятность, К — калибровка.\n\n"
for title,key in [("Чистая доходность, %","net"),("Двойные издержки, %","stress"),("Исполнения, шт.","fills")]:
    body += "\n**"+title+"**\n\n| Месяц | Р1 | Р2 | И | В | К |\n|---|---:|---:|---:|---:|---:|\n"
    for i in range(8):
        nums=[d["monthly"][i][key] for d in data]
        cells = [f"{v*100:.2f}" if key!="fills" else str(v) for v in nums]
        body += "| "+data[0]["monthly"][i]["month"]+" | "+" | ".join(cells)+" |\n"
    body += "\n"
body += """
# ПРИЛОЖЕНИЕ В. Примеры интерфейса {.unnumbered}

Изображения зафиксированы в репозитории в ходе предыдущих проверок. Они иллюстрируют общие сценарии, а не гарантируют визуальное соответствие последней версии каждого элемента.

"""
for file,label in [("screener-1440-dark.png","Скринер в тёмной теме"),("screener-1440-light.png","Скринер в светлой теме")]:
    if (ROOT/"docs/screenshots"/file).exists():
        body += "\n\\begin{figure}[H]\n\\centering\n\\includegraphics[width=.72\\linewidth]{../docs/screenshots/"+file+"}\n\\caption{"+label+"}\n\\end{figure}\n"
(BUILD/"body.md").write_text(body)
