# Software de gestão para clínica odontológica — MVP

Primeiro incremento funcional: login com perfis, pacientes
(particular/convênio), agenda por dentista, prontuário básico
(anamnese + evolução), orçamentos, financeiro básico (recebimentos),
estoque com etiquetagem QR e baixa por leitura/digitação do código,
dashboard do dia.

**Stack:** Python 3.12 + Flask + SQLAlchemy, PostgreSQL em produção
(Docker Compose), SQLite para teste local, QR gerado com `segno`
(SVG, sem CDN), interface server-side em pt-BR responsiva.
Senhas com hash forte (scrypt via Werkzeug), sessão com cookie
HttpOnly/SameSite, proteção CSRF em todos os POSTs, bloqueio após
tentativas repetidas de login, auditoria básica (inclusive
visualização de prontuário).

## Rodar local (desenvolvimento/teste)

```bash
cd app
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
ADMIN_PASSWORD='uma-senha-forte' SECRET_KEY='dev' python app.py
# abra http://127.0.0.1:8000 — login: admin / a senha acima
```

Sem `DATABASE_URL`, usa SQLite (`clinica.db` na pasta). O usuário
admin inicial só é criado na primeira subida, se não houver usuários
e `ADMIN_PASSWORD` estiver definida.

Testes automatizados (fluxos completos via HTTP):

```bash
pip install pytest
python -m pytest tests/ -q
```

## Implantar no servidor (iothiemann.com.br)

A stack é isolada em Docker Compose (app + PostgreSQL). A porta do
app fica só em `127.0.0.1:8087` (configurável via `APP_PORT`) e o
PostgreSQL não é exposto — o proxy web existente publica o
subdomínio com HTTPS. Não conflita com os serviços atuais
(web 80/443, MQTT, Samba).

No seu computador, copie a pasta para o servidor:

```bash
rsync -av --exclude .venv --exclude '*.db' app/ guilherme@iothiemann.com.br:/opt/clinica/
```

No servidor:

```bash
cd /opt/clinica
cp .env.example .env
# edite o .env: senhas do banco e do admin, SECRET_KEY, PUBLIC_URL
# gere segredos com: openssl rand -hex 32
nano .env
docker compose up -d --build
docker compose ps
docker compose logs -f app   # Ctrl+C para sair dos logs
curl http://127.0.0.1:8087/saude
```

Depois de entrar com o admin e criar os usuários da equipe, apague
`ADMIN_PASSWORD` do `.env` e rode `docker compose up -d` de novo.

### Proxy reverso (nginx) + HTTPS

Aponte o DNS de `clinica.iothiemann.com.br` para o servidor e
adicione um vhost no nginx existente:

```nginx
server {
    listen 80;
    server_name clinica.iothiemann.com.br;
    location / {
        proxy_pass http://127.0.0.1:8087;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d clinica.iothiemann.com.br
```

Mantenha `COOKIE_SECURE=1` e `PUBLIC_URL=https://clinica.iothiemann.com.br`
no `.env` (a URL pública entra no QR das etiquetas de estoque).

### Atualizar

```bash
cd /opt/clinica
# backup antes (ver abaixo), depois copie os arquivos novos e:
docker compose up -d --build
```

## Variáveis de ambiente

| Variável | Uso |
|---|---|
| `POSTGRES_DB/USER/PASSWORD` | banco do Compose (senha obrigatória) |
| `SECRET_KEY` | assinatura da sessão (obrigatória, longa e aleatória) |
| `CLINIC_NAME` | nome exibido na interface |
| `PUBLIC_URL` | URL pública usada no QR das etiquetas |
| `COOKIE_SECURE` | `1` atrás de HTTPS (produção), `0` só em teste http |
| `APP_PORT` | porta local (127.0.0.1) do app, padrão 8087 |
| `ADMIN_USERNAME/NAME/PASSWORD` | admin inicial, só na primeira subida |
| `DATABASE_URL` | uso fora do Compose (ex.: `sqlite:///clinica.db`) |

## Backup

Backup diário do PostgreSQL (rode no servidor; ajuste o destino e
copie para fora do servidor — nuvem/mídia externa criptografada):

```bash
mkdir -p /opt/clinica/backups
docker compose -f /opt/clinica/docker-compose.yml exec -T db \
  pg_dump -U clinica clinica | gzip > /opt/clinica/backups/clinica-$(date +%F).sql.gz
find /opt/clinica/backups -name '*.sql.gz' -mtime +30 -delete
```

Agende no cron (`crontab -e`), por exemplo todo dia às 2h:

```cron
0 2 * * * cd /opt/clinica && docker compose exec -T db pg_dump -U clinica clinica | gzip > backups/clinica-$(date +\%F).sql.gz && find backups -name '*.sql.gz' -mtime +30 -delete
```

Restauração (teste periodicamente num ambiente separado):

```bash
gunzip -c backups/clinica-AAAA-MM-DD.sql.gz | \
  docker compose exec -T db psql -U clinica -d clinica
```

## Perfis

- **admin**: tudo, inclusive usuários
- **recepção**: pacientes, agenda, orçamentos, baixa de estoque
  (não vê financeiro nem edita prontuário)
- **dentista**: agenda, pacientes, prontuário/evolução, orçamentos,
  baixa de estoque
- **financeiro**: financeiro, estoque completo (produto/entrada),
  orçamentos

Dentistas são usuários com perfil `dentista` (criados em Usuários);
são eles que aparecem na agenda.

## Limitações deste incremento

- Sem WhatsApp/Instagram ainda (confirmação, triagem, postagens) —
  próximo incremento, via integração oficial Meta
- Sem odontograma visual, anexos de imagem/raio-X, prescrição/atestado
- Sem pesquisa automática de preços/compras, TISS/guias, contas a
  pagar, parcelas/inadimplência, relatórios além do dashboard
- Sem migração de esquema automatizada (Alembic): mudanças futuras de
  tabela serão tratadas com script de migração antes de atualizar
- Leitura de QR pela câmera depende do navegador (Chrome/Android com
  BarcodeDetector); leitor USB e digitação do código sempre funcionam
