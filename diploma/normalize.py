"""Pandoc table adaptation for the narrow page layout in the VKR class."""
import re
from pathlib import Path
p=Path(".build/body.tex")
s=p.read_text().replace("₽","руб.")
def tab(m):
    cols=m[1]
    n=len(cols)
    if n==1:return m[0]
    spec="".join(r">{\raggedright\arraybackslash}p{\dimexpr(\linewidth-"+str(2*(n-1))+r"\tabcolsep)/"+str(n)+r"\relax}" for _ in cols)
    return r"\begin{longtable}[]{@{}"+spec+"@{}}"
s=re.sub(r"\\begin\{longtable\}\[\]\{\@\{\}([lrc]+)\@\{\}\}",tab,s)
s=s.replace(r"\begin{longtable}",r"\begingroup\small\begin{longtable}").replace(r"\end{longtable}",r"\end{longtable}\endgroup")
# Break long identifiers; keep ordinary prose in the source font.
s = re.sub(r"\\texttt\{([^{}\n]+)\}", lambda m: r"\texttt{" + re.sub(r"([_./-])",r"\1\\allowbreak{}",m[1]) + "}",s)
# New numbered sections begin on the page where the TOC reference is written.
s = re.sub(r"(?m)^(\\section\*?\{)",r"\\clearpage\n\1",s)
# Allow long case-sensitive names in research tables to wrap at underscores.
s = re.sub(r"\\_(?!\\allowbreak)",lambda _: r"\_\allowbreak{}",s)
# Decrease type only in broad quantitative tables.
s = re.sub(r"\\begingroup\\small(\\begin\{longtable\}\[\]\{.*?)(?=\\toprule)",lambda m: (r"\begingroup\footnotesize" if m[1].count(r"p{")>=6 else r"\begingroup\small")+m[1],s,flags=re.S)
# Broad tables get more available width from padding; split long words manually.
s=s.replace(r"\begingroup\footnotesize\begin{longtable}",r"\begingroup\footnotesize\setlength{\tabcolsep}{3pt}\begin{longtable}")
for word,broken in {"Доходность":r"Доход\allowbreak{}ность","Исполнения":r"Испол\allowbreak{}нения","unfiltered":r"un\allowbreak{}filtered","MeanReversion":r"Mean\allowbreak{}Reversion","LightGBM":r"Light\allowbreak{}GBM","HistGradientBoosting":r"Hist\allowbreak{}Gradient\allowbreak{}Boosting","RandomForest":r"Random\allowbreak{}Forest","проскальзывание":r"проскаль\allowbreak{}зывание","Двойное":r"Двой\allowbreak{}ное"}.items():
    # Only inside table environments; keep body text and code unchanged.
    s=re.sub(r"\\begin\{longtable\}.*?\\end\{longtable\}",lambda m:m[0].replace(word,broken),s,flags=re.S)
p.write_text(s)
