from pathlib import Path
import re
root=Path(".")
s=(root/".build/body.md").read_text()
sections=re.split(r"(?m)^(# .+)$",s)
parts={sections[i]:sections[i+1] for i in range(1,len(sections)-1,2)}
def find(start):
    return next(v for k,v in parts.items() if k.startswith("# "+start))
def write(name,txt):
    (root/".build"/(name+".md")).write_text(txt)
write("Введение","# ВВЕДЕНИЕ {.unnumbered}\n"+find("ВВЕДЕНИЕ"))
a=find("Анализ предметной области")
analysis,req=a.split("## Требования к системе",1)
write("Анализ","# Анализ предметной области\n"+analysis)
write("ТехЗадание","# Техническое задание\n\n## Основание и назначение разработки\n\nОснованием для разработки является тема ВКР. Назначение системы -- изучение алгоритмов и проверка торговых решений на исторических данных.\n\n## Требования к системе\n"+req+"\n## Требования к испытаниям\n\nКонтрольный период не участвует в подборе параметров. Проверяются исполнение заявок, расчёт издержек, ограничение доступного капитала и воспроизводимость исследования. Реальная торговля не является предметом проведённых испытаний.\n")
write("ТехПроект","# Технический проект\n"+find("Проектирование информационной системы")+"\n## Математические модели и алгоритмы\n"+re.sub(r"(?m)^## ","### ",find("Математические модели")))
work="# Рабочий проект\n"+find("Реализация и интерфейс")+"\n## Методика и результаты исследований\n"+re.sub(r"(?m)^## ","### ",find("Методика и результаты"))+"\n## Проверка, эксплуатация и перспективы\n"+find("Проверка, эксплуатация")
# Historic research belongs to the working project, not the graphic appendix.
work+="\n## Протоколы и результаты исследований\n"+find("ПРИЛОЖЕНИЕ А")+"\n## Сравнение месячных результатов\n"+find("ПРИЛОЖЕНИЕ Б")
# Remove forced breaks between the archival report subsections, retaining normal heading formatting.
# Keep the measured historical reports and their explicit limitations intact.
write("РабочийПроект",work)
write("Заключение","# ЗАКЛЮЧЕНИЕ {.unnumbered}\n"+find("ЗАКЛЮЧЕНИЕ"))
src=find("СПИСОК ИСПОЛЬЗОВАННЫХ")
items=re.findall(r"(?m)^\d+\. (.+)$",src)
def latex(s):
    s=re.sub(r"https?://[^\s]+",lambda m:r"\url{"+m[0]+"}",s)
    return s
(root/"СписокИсточников.tex").write_text(r"\addcontentsline{toc}{section}{СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ}"+"\n"+r"\begin{thebibliography}{99}"+"\n"+"\n".join(r"\bibitem{source"+str(i)+"} "+latex(s) for i,s in enumerate(items,1))+"\n"+r"\end{thebibliography}"+"\n")
