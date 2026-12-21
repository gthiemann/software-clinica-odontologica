FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py whatsapp.py ./
COPY templates ./templates
COPY static ./static
# Bloco 6: biblioteca de POPs embutida (minutas .md + indice.json;
# atualizar com scripts/importar_pops.py, sem .docx na imagem).
COPY pops ./pops
COPY scripts/importar_pops.py ./scripts/importar_pops.py

RUN useradd --system --no-create-home clinica
# Anexos do prontuário (Bloco 5): no Compose esta pasta é o volume
# clinica_anexos. Criar com o dono certo faz o volume novo nascer
# gravável pelo usuário do app. NUNCA servir esta pasta como static.
RUN mkdir -p /app/dados/anexos && chown -R clinica /app/dados
USER clinica

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/saude', timeout=4)"

CMD ["gunicorn", "--preload", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "60", "app:app"]
