#!/bin/bash
# Publica a clínica em https://clinica.iothiemann.com.br, num server block próprio (precisa de sudo).
# Subdomínio separado de propósito: em iothiemann.com.br/<caminho> os apps dividem a mesma origem
# no navegador, e uma falha de XSS em um alcançaria os prontuários.
#   1. confere que o DNS aponta para este servidor (registro A "clinica" na GoDaddy);
#   2. cria o server block e emite o certificado só dele (não mexe nos outros sites).
#   sudo bash ~/clinica_odontologica/deploy/nginx-subdominio.sh
# Desfazer: sudo rm /etc/nginx/sites-enabled/clinica.iothiemann.com.br && sudo systemctl reload nginx
set -euo pipefail

DOMINIO="${DOMINIO:-clinica.iothiemann.com.br}"
PORTA="${PORTA:-8087}"
SITE="/etc/nginx/sites-available/$DOMINIO"

[ "$(id -u)" = 0 ] || { echo "Rode com sudo." >&2; exit 1; }
curl -fsS -m 5 "http://127.0.0.1:$PORTA/saude" >/dev/null || { echo "O sistema não responde em 127.0.0.1:$PORTA." >&2; exit 1; }

IP_SERVIDOR=$(dig +short iothiemann.com.br @8.8.8.8 | tail -1)
IP_DNS=$(dig +short "$DOMINIO" @8.8.8.8 | tail -1)
if [ -z "$IP_DNS" ]; then
    echo "$DOMINIO ainda não existe no DNS. Crie na GoDaddy o registro A '${DOMINIO%%.*}' -> $IP_SERVIDOR e rode de novo." >&2
    exit 1
fi
if [ "$IP_DNS" != "$IP_SERVIDOR" ]; then
    echo "$DOMINIO aponta para $IP_DNS, e não para este servidor ($IP_SERVIDOR). Corrija na GoDaddy." >&2
    exit 1
fi

if [ -e "$SITE" ]; then
    echo "$SITE já existe: não vou sobrescrever (o certbot pode já ter editado)."
else
    cat > "$SITE" <<NGINX
# Clínica odontológica (Docker, 127.0.0.1:$PORTA) — gerado por clinica_odontologica/deploy/nginx-subdominio.sh.
# O certbot acrescenta o bloco 443 e o redirecionamento.
server {
    listen 80;
    server_name $DOMINIO;

    # O sistema não recebe arquivos; só formulários.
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
    echo "Criado $SITE"
fi
ln -sfn "$SITE" "/etc/nginx/sites-enabled/$DOMINIO"
nginx -t
systemctl reload nginx
echo "Emitindo o certificado (só para $DOMINIO; os outros certificados não mudam)…"
certbot --nginx -d "$DOMINIO" --redirect
nginx -t && systemctl reload nginx

echo
curl -sS -o /dev/null -w "https://$DOMINIO/saude -> HTTP %{http_code}\n" "https://$DOMINIO/saude" || true
echo "OK: https://$DOMINIO/"
