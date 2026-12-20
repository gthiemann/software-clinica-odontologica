# Software de gestão para clínica odontológica — MVP

Incremento 1: login com perfis, pacientes (particular/convênio),
agenda por dentista, prontuário básico (anamnese + evolução),
orçamentos, financeiro básico (recebimentos), estoque com
etiquetagem QR e baixa por leitura/digitação do código, dashboard.

Incremento 2 — WhatsApp oficial (Cloud API da Meta): webhook com
verificação e assinatura, caixa de entrada com triagem de demandas
(agendamento, orçamento, dúvida, urgência/dor, convênio, outro),
confirmação de presença com botões confirmar/remarcar/cancelar
atualizando a agenda, oportunidades de orçamento a partir das
conversas, interação natural em pt-BR por intenções (saudação,
agendar, preço, convênio, endereço/horário, dor/urgência, humano,
opt-out) com guardrails — sem diagnóstico, preço fechado só com
avaliação, urgência chama humano. Sem credenciais Meta, o envio é
simulado e registrado; nada sai de verdade.

Incremento 3 — correções/recomendações pós-implantação: timestamps
gravados em UTC (criação, consentimento, mensagens, movimentações)
são exibidos em America/Sao_Paulo pelo filtro `localtime` (horários
da agenda, já locais, não são deslocados); prontuário (anamnese e
evoluções) em rota própria `/pacientes/<id>/prontuario`, restrito a
dentista e admin — recepção e financeiro recebem 403 e não veem o
atalho, mas mantêm cadastro/agenda e financeiro/orçamentos; cada
usuário troca a própria senha em "Minha senha" (senha atual
obrigatória, mínimo de 10 caracteres, outras sessões encerradas via
`users.session_version`, troca registrada em auditoria); limite de
tentativas de login (8 falhas em 10 min) gravado na tabela
`login_attempts`, valendo entre workers e após restart.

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
cd ~/clinica   # ou /opt/clinica, conforme a instalação
# 1) BACKUP antes de atualizar (ver seção Backup)
docker compose exec -T db pg_dump -U clinica clinica | gzip > backups/clinica-$(date +%F-%H%M).sql.gz
# 2) código novo
git pull
# 3) variáveis novas no .env, se houver (ver .env.example)
nano .env
# 4) subir — as tabelas/colunas novas são criadas sozinhas na subida,
#    sem apagar dados (migração leve idempotente)
docker compose up -d --build
curl http://127.0.0.1:8087/saude
docker compose logs -f app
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
| `CLINIC_ADDRESS/HOURS/INSURERS` | usados nas respostas automáticas do WhatsApp |
| `WHATSAPP_TOKEN` | token permanente da Cloud API (só no .env do servidor) |
| `WHATSAPP_PHONE_NUMBER_ID` | ID do número na WABA (não é o número em si) |
| `WHATSAPP_VERIFY_TOKEN` | token inventado por você, igual no webhook da Meta |
| `WHATSAPP_APP_SECRET` | App Secret da Meta (valida assinatura do webhook) |
| `WHATSAPP_TEMPLATE_CONFIRMATION` | nome do template aprovado de confirmação |
| `WHATSAPP_TEMPLATE_LANG` | idioma do template (padrão `pt_BR`) |
| `WHATSAPP_LLM_ENABLED/API_KEY` | LLM opcional nas respostas (desligado) |

## WhatsApp por QR Code (teste, sem a Meta)

Alternativa para testar sem a Cloud API: o contêiner `wa-gateway`
(`whatsapp_gateway/`, Node + Baileys, a mesma base do bot da manutenção)
conecta o número como **dispositivo vinculado**, como o WhatsApp Web.

1. No `.env`: `WHATSAPP_GATEWAY_TOKEN=$(openssl rand -hex 32)` e
   `docker compose up -d --build`.
2. Entre como admin → **WhatsApp → Conectar por QR Code** (ou
   `/whatsapp/conexao`) e leia o QR no celular do número
   (Dispositivos conectados → Conectar dispositivo). Também dá para
   conectar por código.
3. Só **conversas individuais** são tratadas (grupos ficam com o
   celular/outros bots). Com `WHATSAPP_QR_ONLY_PATIENTS=1` (padrão), só
   quem já está cadastrado como paciente é atendido; o resto é ignorado
   e não fica gravado.
4. Sem janela de 24h nem templates: a confirmação vai como texto e o
   paciente responde CONFIRMAR, REMARCAR ou CANCELAR.

Não é a API oficial: uso para teste. Envio automático em volume por esse
caminho pode levar a bloqueio do número. Com `WHATSAPP_TOKEN` e
`WHATSAPP_PHONE_NUMBER_ID` preenchidos, a Cloud API tem prioridade.

## WhatsApp oficial — o que providenciar na Meta

Pré-requisitos (conta do Guilherme; **nenhum token/senha vai para o
chat nem para o repositório — só para o `.env` do servidor**):

1. App no [Meta for Developers](https://developers.facebook.com)
   com o produto **WhatsApp** adicionado.
2. **WABA** (WhatsApp Business Account) da clínica vinculada ao app e
   o número da clínica registrado na Cloud API. Atenção: número que
   entra na Cloud API sai do app WhatsApp Business comum — avalie usar
   o número atual ou um número dedicado.
3. **Token permanente**: usuário do sistema (System User) no Business
   Manager com permissões `whatsapp_business_messaging` e
   `whatsapp_business_management`, gerando token sem expiração.
   Vai em `WHATSAPP_TOKEN`. O `WHATSAPP_PHONE_NUMBER_ID` aparece na
   tela de configuração da API do app.
4. **Webhook**: na configuração do WhatsApp do app, Callback URL
   `https://clinica.iothiemann.com.br/webhooks/whatsapp` (precisa de
   HTTPS público válido — o túnel SSH não serve para a Meta) e Verify
   Token igual ao `WHATSAPP_VERIFY_TOKEN` do `.env`. Assine o campo
   `messages`. Copie o **App Secret** para `WHATSAPP_APP_SECRET`.
5. **Template de confirmação** aprovado (categoria utilidade), para
   falar fora da janela de 24h. Sugestão de texto com 3 variáveis
   (nome, data/hora, dentista), nome `confirmacao_consulta`:

   > Olá, {{1}}! Aqui é da clínica. Sua consulta está agendada para
   > {{2}} com {{3}}. Você confirma presença? Responda CONFIRMAR,
   > REMARCAR ou CANCELAR.

   Com botões de resposta rápida no template, os payloads devem ser
   `confirmar`, `remarcar`, `cancelar` (o sistema também entende a
   resposta digitada). Dentro da janela de 24h o sistema manda
   botões interativos ligados ao agendamento específico.
6. Preencha `CLINIC_ADDRESS`, `CLINIC_HOURS` e `CLINIC_INSURERS` no
   `.env` para as respostas automáticas ficarem completas.

### Como funciona no dia a dia

- Paciente chama no WhatsApp → conversa cai na **caixa de entrada**
  já triada (categoria, prioridade, responsável), vinculada ao
  paciente pelo telefone quando houver cadastro.
- A automação responde o básico em pt-BR; dor/urgência e pedido de
  atendente pausam a automação e chamam a equipe. Qualquer conversa
  pode ser assumida/pausada manualmente.
- Confirmação: botão **WhatsApp ✓?** em cada consulta da agenda, ou
  **Enviar confirmações das próximas 48h** na caixa de entrada.
  Rotina diária por cron no servidor:

  ```cron
  0 8 * * 1-6 cd ~/clinica && docker compose exec -T app python app.py confirmacoes-whatsapp
  ```

  Só envia para paciente com consentimento registrado e sem opt-out
  (responder "parar" encerra as automáticas).
- Preço/orçamento vira **oportunidade** com status e follow-up;
  agendamento pode ser criado direto da conversa.

### Roteiro de teste com número real

1. Sem credenciais Meta: suba o sistema, abra **WhatsApp** — deve
   aparecer o aviso de modo simulado.
2. Com credenciais e webhook configurados: de um celular pessoal,
   mande "oi" para o número da clínica → a conversa aparece na caixa
   de entrada e a automação responde.
3. Mande "quanto custa um implante?" → demanda de orçamento +
   oportunidade criadas, resposta sem preço fechado.
4. Cadastre esse celular como paciente com consentimento, agende
   para amanhã e clique em **WhatsApp ✓?** na agenda → chega a
   confirmação com botões; toque em **Confirmar** → agenda muda para
   confirmado. Repita testando **Cancelar** → consulta cancelada e
   demanda alta para a recepção.
5. Mande "estou com dor" → demanda urgente e automação pausada.
   Mande "parar" → opt-out registrado.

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
- **recepção**: pacientes (cadastro), agenda, orçamentos, baixa de
  estoque (não vê financeiro nem prontuário)
- **dentista**: agenda, pacientes, prontuário/evolução, orçamentos,
  baixa de estoque
- **financeiro**: financeiro, estoque completo (produto/entrada),
  orçamentos (não vê prontuário)

Dentistas são usuários com perfil `dentista` (criados em Usuários);
são eles que aparecem na agenda.

## Limitações deste incremento

- Sem Instagram, resgate de carteira e prospecção ainda (base de
  conversas/oportunidades já preparada)
- Interação natural por regras/intenções em pt-BR; LLM é ponto de
  extensão opcional desligado (`whatsapp.py: llm_reply`)
- Sem odontograma visual, anexos de imagem/raio-X, prescrição/atestado
- Sem pesquisa automática de preços/compras, TISS/guias, contas a
  pagar, parcelas/inadimplência, relatórios além do dashboard
- Sem Alembic: tabelas novas via `create_all` e colunas novas via
  migração leve idempotente na subida; backup antes de atualizar
- Leitura de QR pela câmera depende do navegador (Chrome/Android com
  BarcodeDetector); leitor USB e digitação do código sempre funcionam
