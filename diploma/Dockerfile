FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    texlive-xetex texlive-latex-extra texlive-lang-cyrillic \
    fonts-liberation fonts-dejavu pandoc python3 python3-matplotlib poppler-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /work
CMD ["sh", "diploma/build.sh"]
