#!/bin/bash
# Põe a Loddi no domínio próprio, separada do iothiemann (precisa de sudo):
#   https://loddi.com.br e www  -> site da clínica (arquivos em /var/www/loddi, do usuário dono da pasta)
#   https://sistema.loddi.com.br -> sistema da clínica (Docker, 127.0.0.1:8087)
#   https://clinica.iothiemann.com.br -> passa a redirecionar para sistema.loddi.com.br
#                                        (etiquetas de estoque já impressas continuam valendo)
# Server blocks e certificado próprios: não mexe no site nem no certificado do iothiemann.
#   sudo bash ~/clinica_odontologica/deploy/nginx-loddi.sh
# Antes: na GoDaddy, registros A "@" e "sistema" -> IP do servidor, e "www" (CNAME "@" ou A).
set -euo pipefail

DOMINIO=loddi.com.br
SISTEMA="sistema.$DOMINIO"
PORTA="${PORTA:-8087}"
RAIZ=/var/www/loddi
ANTIGO=/etc/nginx/sites-available/clinica.iothiemann.com.br
PASTA="$(cd "$(dirname "$0")/.." && pwd)"
DONO="${SUDO_USER:-$(stat -c %U "$PASTA")}"
DATA=$(date +%Y%m%d-%H%M%S)

[ "$(id -u)" = 0 ] || { echo "Rode com sudo." >&2; exit 1; }
curl -fsS -m 5 "http://127.0.0.1:$PORTA/saude" >/dev/null || { echo "O sistema não responde em 127.0.0.1:$PORTA." >&2; exit 1; }
[ -f "$PASTA/site/index.html" ] || { echo "Falta o site em $PASTA/site/." >&2; exit 1; }
PROVISORIO=0
if grep -q 'class="preencher"' "$PASTA/site/index.html"; then
    # Site completo ainda sem responsável técnico/CRO (exigência do CFO): publica a página
    # "em breve" para o domínio já ganhar certificado; o publicar-site.sh troca depois.
    PROVISORIO=1
fi

echo "== DNS"
IP=$(dig +short iothiemann.com.br @8.8.8.8 | tail -1)
for nome in "$DOMINIO" "www.$DOMINIO" "$SISTEMA"; do
    ip=$(dig +short "$nome" @8.8.8.8 | tail -1)
    if [ "$ip" != "$IP" ]; then
        echo "$nome aponta para '${ip:-nada}', e não para este servidor ($IP). Ajuste na GoDaddy e rode de novo." >&2
        exit 1
    fi
    echo "   $nome -> $ip"
done

echo "== site em $RAIZ"
install -d -o "$DONO" -g "$DONO" -m 755 "$RAIZ"
sudo -u "$DONO" bash "$PASTA/deploy/publicar-site.sh"
[ "$PROVISORIO" = 1 ] && echo "   (página provisória 'em breve' até preencher o responsável técnico e o CRO)"

echo "== server blocks"
SITE_CONF="/etc/nginx/sites-available/$DOMINIO"
SIS_CONF="/etc/nginx/sites-available/$SISTEMA"
if [ -e "$SITE_CONF" ]; then echo "   $SITE_CONF já existe: mantido"; else
cat > "$SITE_CONF" <<NGINX
# Site da Loddi Odontologia & Saúde (arquivos estáticos) — gerado por clinica_odontologica/deploy/nginx-loddi.sh.
# O certbot acrescenta o bloco 443 e o redirecionamento.
server {
    listen 80;
    server_name $DOMINIO www.$DOMINIO;
    root $RAIZ;
    index index.html;
    charset utf-8;

    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    add_header Content-Security-Policy "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'" always;

    location / { try_files \$uri \$uri/ =404; }
    location ~ /\\. { deny all; }
}
NGINX
echo "   criado $SITE_CONF"; fi

if [ -e "$SIS_CONF" ]; then echo "   $SIS_CONF já existe: mantido"; else
cat > "$SIS_CONF" <<NGINX
# Sistema da Loddi (Docker, 127.0.0.1:$PORTA) — gerado por clinica_odontologica/deploy/nginx-loddi.sh.
# O certbot acrescenta o bloco 443 e o redirecionamento.
server {
    listen 80;
    server_name $SISTEMA;
    client_max_body_size 2m;

    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy same-origin always;

    location / {
        proxy_pass http://127.0.0.1:$PORTA;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
NGINX
echo "   criado $SIS_CONF"; fi

ln -sfn "$SITE_CONF" "/etc/nginx/sites-enabled/$DOMINIO"
ln -sfn "$SIS_CONF" "/etc/nginx/sites-enabled/$SISTEMA"
nginx -t
systemctl reload nginx

echo "== certificado (só para os nomes da Loddi; os do iothiemann não mudam)"
certbot --nginx -d "$DOMINIO" -d "www.$DOMINIO" -d "$SISTEMA" --redirect
nginx -t && systemctl reload nginx

echo "== clinica.iothiemann.com.br -> $SISTEMA"
if [ -f "$ANTIGO" ] && grep -q "proxy_pass http://127.0.0.1:$PORTA;" "$ANTIGO"; then
    cp -p "$ANTIGO" "/etc/nginx/clinica.iothiemann.com.br.bak-$DATA"
    sed -i "s|proxy_pass http://127.0.0.1:$PORTA;|return 301 https://$SISTEMA\$request_uri;|" "$ANTIGO"
    if nginx -t 2>/dev/null; then
        systemctl reload nginx
        echo "   redirecionando (cópia anterior em /etc/nginx/clinica.iothiemann.com.br.bak-$DATA)"
    else
        cp -p "/etc/nginx/clinica.iothiemann.com.br.bak-$DATA" "$ANTIGO"
        echo "   nginx recusou a troca; mantido como estava" >&2
    fi
else
    echo "   nada a fazer (já redireciona ou não existe)"
fi

echo
for u in "https://$DOMINIO/" "https://www.$DOMINIO/" "https://$SISTEMA/saude" "https://clinica.iothiemann.com.br/login"; do
    curl -sS -o /dev/null -m 10 -w "$u -> %{http_code} %{redirect_url}\n" "$u" || true
done
echo
echo "Falta (sem sudo): PUBLIC_URL=https://$SISTEMA e CLINIC_NAME no .env do sistema, e recriar o app."
