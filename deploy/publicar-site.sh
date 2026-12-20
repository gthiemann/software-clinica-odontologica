#!/bin/bash
# Atualiza o site da Loddi (loddi.com.br) a partir de site/ — sem sudo; a pasta /var/www/loddi é do usuário.
# A primeira publicação (pasta, nginx e certificado) é feita pelo deploy/nginx-loddi.sh.
# Enquanto o site/index.html tiver campos a preencher (responsável técnico / CRO, exigência do CFO),
# publica no lugar dele a página provisória site/em-breve.html.
#   bash ~/clinica_odontologica/deploy/publicar-site.sh
set -euo pipefail
cd "$(dirname "$0")/.."
RAIZ=/var/www/loddi
[ -d "$RAIZ" ] && [ -w "$RAIZ" ] || { echo "$RAIZ não existe ou não é seu: rode antes o deploy/nginx-loddi.sh." >&2; exit 1; }
rsync -a --delete --chmod=D755,F644 --exclude em-breve.html site/ "$RAIZ/"
if grep -q 'class="preencher"' site/index.html; then
    install -m 644 site/em-breve.html "$RAIZ/index.html"
    echo "Publicada a página provisória (o site completo ainda tem campos a preencher)."
else
    echo "Publicado o site completo em $RAIZ ($(find "$RAIZ" -type f | wc -l) arquivos)."
fi
