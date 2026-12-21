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

Bloco 1 do roadmap — segurança/base: backup externo automatizado e
testado (`deploy/backup-db.sh` + `deploy/testar-restauracao.sh`, com
retenção, cópia externa e criptografia opcionais por variável de
ambiente), 2FA TOTP por usuário (app autenticador, códigos de
recuperação de uso único, reset pelo admin), auditoria ampliada com
tela `/auditoria` só para admin (filtros e paginação) e exportação
completa em `/exportar` (zip de CSVs + metadados, só admin,
registrada em auditoria). Passo a passo na seção "Segurança (Bloco 1)".

Bloco 2 do roadmap — dinheiro/documento: cobranças Pix vinculadas a
orçamento/pagamento (modo manual com a chave da clínica gerando
BR Code/QR localmente, ou provedor configurável por env com webhook
fail-closed e baixa idempotente no financeiro), conciliação de
recebimentos por importação OFX/CSV com casamento sugerido, fila de
NFS-e (manual ou provedor agregador por env) e assinatura/aceite
eletrônico com link de uso único, hash SHA-256 e trilha (modo
interno não é assinatura qualificada ICP-Brasil; provedor externo
configurável por env). Passo a passo na seção
"Dinheiro/documento (Bloco 2)".

**Stack:** Python 3.12 + Flask + SQLAlchemy, PostgreSQL em produção
(Docker Compose), SQLite para teste local, QR gerado com `segno`
(SVG, sem CDN), interface server-side em pt-BR responsiva.
Senhas com hash forte (scrypt via Werkzeug), sessão com cookie
HttpOnly/SameSite, proteção CSRF em todos os POSTs, bloqueio após
tentativas repetidas de login, 2FA TOTP opcional por usuário,
auditoria ampliada (inclusive visualização de prontuário).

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
| `BACKUP_DIR` | pasta local dos backups (padrão `dados/backups`) |
| `BACKUP_RETENTION_DAYS` | retenção dos backups em dias (padrão 30) |
| `BACKUP_EXTERNAL_DEST` | destino externo: pasta montada ou `usuario@host:/caminho` |
| `BACKUP_EXTERNAL_METHOD` | `auto` (padrão), `rsync`, `scp` ou `cp` |
| `BACKUP_GPG_RECIPIENT` | criptografa o backup com a chave pública GPG indicada |
| `BACKUP_ENCRYPTION_PASSPHRASE_FILE` | arquivo `chmod 600` com a frase-senha (openssl) |
| `BACKUP_ENCRYPTION_PASSPHRASE` | frase-senha direto na variável (prefira o arquivo/GPG) |
| `BACKUP_CRON_SCHEDULE` | agenda do cron do backup (padrão `12 3 * * *`) |
| `PIX_KEY` | chave Pix da clínica (modo manual, sem provedor) |
| `PIX_MERCHANT_NAME/CITY` | nome/cidade no BR Code (25/15 caracteres) |
| `PIX_PROVIDER/API_URL/API_TOKEN` | provedor Pix (só com os três preenchidos) |
| `PIX_WEBHOOK_SECRET` | segredo do webhook Pix (sem ele, webhook desligado) |
| `NFSE_PROVIDER/API_URL/API_TOKEN` | provedor agregador de NFS-e |
| `NFSE_MUNICIPALITY_CODE` | código IBGE do município |
| `NFSE_SERVICE_CODE/DESCRIPTION` | item da lista de serviços e descrição padrão |
| `NFSE_ISS_PERCENT` | alíquota de ISS padrão (%) |
| `NFSE_CLINIC_CNPJ` | CNPJ da clínica (enviado ao provedor) |
| `NFSE_CLINIC_MUNICIPAL_REGISTRATION` | inscrição municipal da clínica |
| `SIGNATURE_PROVIDER/API_URL/API_TOKEN` | provedor externo de assinatura |
| `SIGNATURE_LINK_DAYS` | validade do link de aceite (padrão 7, máx. 30) |
| `INTEGRATION_HTTP_TIMEOUT` | timeout (s) das chamadas a provedores (padrão 15) |
| `INSURANCE_API_URL/TOKEN` | API genérica de convênio (elegibilidade/autorização); vazio = manual registrado |
| `INSURANCE_ALERT_DAYS` | janela dos alertas de autorização/glosa (padrão 7 dias) |
| `CLINIC_CNPJ` | CNPJ da clínica (XML TISS; se vazio usa `NFSE_CLINIC_CNPJ`) |
| `CLINIC_CNES` | CNES da clínica (obrigatório no XML TISS) |
| `INSURANCE_PROVIDER_NAME` | nome do profissional executante no XML |
| `INSURANCE_PROVIDER_CRO/UF` | CRO e UF do executante (obrigatórios no XML) |
| `INSURANCE_PROVIDER_CBOS` | CBOS do executante (padrão 223208, cirurgião-dentista clínico) |
| `TISS_VERSION` | versão do componente de comunicação TISS no XML (padrão 4.03.00; confira a acordada com cada operadora) |
| `CRM_STALE_BUDGET_DAYS` | dias parado numa etapa aberta do funil p/ virar alerta (padrão 7) |
| `CRM_RECALL_MONTHS` | recall: última visita há mais de X meses (padrão 6) |
| `CRM_NO_SHOW_DAYS` | segmento falta recente: janela em dias (padrão 30) |
| `CRM_BIRTHDAY_DAYS` | segmento aniversário: próximos X dias (padrão 7) |
| `CRM_CAMPAIGN_MAX` | teto de destinatários por campanha de recall (padrão 50) |
| `CRM_RECALL_RESPONSE_DAYS` | janela p/ resposta/agendamento/conversão contarem p/ a campanha (padrão 30) |
| `CRM_WAITLIST_OFFER_HOURS` | validade da oferta de encaixe em horas (padrão 4) |
| `CRM_WAITLIST_OFFER_LIMIT` | quantos da lista recebem a oferta do mesmo horário (padrão 3) |
| `WHATSAPP_TEMPLATE_RECALL` | template aprovado de recall na Meta (fora da janela de 24h) |
| `ATTACHMENTS_DIR` | pasta dos anexos do prontuário, fora de `static/` (Compose: volume `clinica_anexos` em `/app/dados/anexos`) |
| `ATTACHMENT_MAX_MB` | tamanho máximo por anexo em MB (padrão 20) |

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

## Segurança (Bloco 1)

### Backup externo automatizado e testado

O backup roda no servidor, fora do contêiner do app, a partir da
pasta do projeto:

```bash
# 1) configure no .env (ver .env.example): destino externo e, se
#    quiser, criptografia. Exemplos:
#    BACKUP_EXTERNAL_DEST=/mnt/backup-loddi
#    BACKUP_EXTERNAL_DEST=usuario@outro-servidor:/backups/loddi
#    BACKUP_RETENTION_DAYS=30
#    BACKUP_ENCRYPTION_PASSPHRASE_FILE=/home/guilherme/.backup-loddi.pass
#    (crie esse arquivo com uma frase-senha longa e chmod 600,
#     e guarde uma cópia FORA do servidor)
# 2) rode uma vez na mão e confira a saída:
bash deploy/backup-db.sh
# 3) agende no cron (03:12 todo dia; BACKUP_CRON_SCHEDULE muda):
bash deploy/backup-db.sh --instalar
crontab -l
# 4) teste a restauração (banco temporário, produção intacta):
bash deploy/testar-restauracao.sh
```

O que o script faz: `pg_dump` do PostgreSQL comprimido em
`dados/backups/clinica-AAAA-MM-DD.sql.gz` (permissão 600, checksum
`.sha256` ao lado), criptografia opcional (GPG com chave pública ou
openssl AES-256 com frase-senha — com criptografia, só o arquivo
cifrado fica em disco), cópia para o destino externo (pasta
local/montada via `cp`, remoto via `rsync`/`scp` usando a chave SSH
já configurada — nenhuma credencial no código) e retenção
configurável. Sem `BACKUP_EXTERNAL_DEST`, ele avisa que o backup é
só local. A retenção no destino remoto não é apagada pelo script.

`deploy/testar-restauracao.sh [arquivo] [--manter]` confere o
checksum, descriptografa se preciso, restaura num banco temporário
`clinica_restore_test_*` dentro do contêiner do banco, imprime as
contagens das tabelas principais e apaga o banco temporário. Rode
ao configurar, depois de qualquer mudança no backup e
periodicamente (ex.: mensal): backup que nunca foi restaurado é só
uma esperança.

Restauração de verdade (emergência, substitui o banco atual — pare o
app antes e confirme o arquivo):

```bash
docker compose stop app
gunzip -c dados/backups/clinica-AAAA-MM-DD.sql.gz | \
  docker compose exec -T db psql -U clinica -d clinica
docker compose up -d
```

(Backup cifrado: descriptografe antes — `openssl enc -d
-aes-256-cbc -pbkdf2 -pass file:...` para `.enc`, `gpg -d` para
`.gpg` — ou adapte o comando a partir do `testar-restauracao.sh`.)

### 2FA (verificação em duas etapas) por usuário

Cada usuário ativa o próprio 2FA em **Minha conta → Ativar 2FA**:
confirma a senha, lê o QR Code com um app autenticador
(Google/Microsoft Authenticator, Authy), digita o código de 6
dígitos e guarda os 8 códigos de recuperação mostrados uma única
vez (papel em gaveta trancada ou gerenciador de senhas). A partir
daí o login pede senha + código; sem o celular, um código de
recuperação vale para um login. O mesmo código TOTP não entra duas
vezes. Em Minha conta também dá para gerar novos códigos de
recuperação e desativar o 2FA (senha + código). Se alguém perder o
celular e os códigos, um admin usa **Usuários → Resetar 2FA**
(registrado em auditoria; as sessões da pessoa são encerradas e ela
reativa no próximo acesso). Recomendado ativar para todos, começando
pelos admins.

### Auditoria

**Auditoria** (menu, só admin) mostra quem fez o quê e quando
(horário de São Paulo), com filtros por usuário, ação, entidade e
período e paginação. São registrados, entre outros: login (com/sem
2FA, falhas de 2FA, logout), criação/edição/visualização de
paciente, visualização de prontuário, anamnese/evoluções, agenda,
orçamentos, recebimentos e visualização do financeiro, estoque
(produto, entrada, baixa, etiqueta), usuários e 2FA
(ativar/desativar/resetar/recuperação), WhatsApp (resposta,
triagem, automação, oportunidade, confirmações), Pix (criação,
baixa manual/webhook/conciliação, cancelamento), conciliação,
NFS-e e assinaturas/aceites, e exportações.

### Exportação completa

**Exportar dados** (menu, só admin) baixa
`loddi-exportacao-AAAAMMDD-HHMM.zip` com CSVs (`;`, UTF-8) de
pacientes, anamnese, agenda, evoluções, orçamentos e itens,
pagamentos, cobranças Pix, conciliação, NFS-e, assinaturas (sem
token do link nem IP do aceite), produtos/lotes/movimentos de
estoque, resumo das
conversas de WhatsApp (sem o corpo das mensagens) e usuários (sem
senhas nem segredos de 2FA), mais `metadados.json` com contagens.
Valores monetários vão em centavos. A exportação fica registrada em
auditoria. Serve para portabilidade/LGPD e cópia legível — **não**
substitui o backup do banco.

## Dinheiro/documento (Bloco 2)

Pix, conciliação de extrato, NFS-e e assinatura/aceite eletrônico.
Tudo funciona **sem contratar nada**: cada integração tem modo
manual/fila e só chama provedor externo se as variáveis dele
estiverem preenchidas no `.env` do servidor (nunca no código).
Credenciais ficam só no `.env`; depois de editar, rode
`docker compose up -d --build`.

### Pix — modo manual (só a chave da clínica)

1. No `.env`: `PIX_KEY=<chave Pix da clínica>` (CPF/CNPJ, e-mail,
   telefone ou chave aleatória), `PIX_MERCHANT_NAME=<nome que
   aparece no banco, até 25 caracteres>` e
   `PIX_MERCHANT_CITY=<cidade, até 15>`.
2. Suba o app e abra **Pix → Nova cobrança** (paciente/orçamento,
   valor — vazio usa o saldo do orçamento —, vencimento, descrição).
   O QR e o copia-e-cola (BR Code/EMV com CRC16) são gerados
   localmente, sem rede.
3. Envie ao paciente o **link compartilhável** da tela da cobrança
   (ou imprima). Quando o dinheiro cair, baixe com **Confirmar
   recebimento** (só admin/financeiro) ou pela conciliação do
   extrato. A baixa cria o recebimento no financeiro uma única vez.

Limitação do modo manual: o banco não avisa o sistema — a
confirmação é humana ou pela conciliação. Cobrança vencida continua
pagável pelo QR (o vencimento é informativo).

### Pix — modo provedor (baixa automática por webhook)

1. Contrate/tenha um provedor Pix (banco/PSP) com API e preencha
   `PIX_PROVIDER=<nome>`, `PIX_API_URL=<base da API>`,
   `PIX_API_TOKEN=<token>` e `PIX_WEBHOOK_SECRET=<segredo que você
   inventa, ex.: openssl rand -hex 32>`.
2. Cadastre no provedor o webhook
   `https://sistema.loddi.com.br/webhooks/pix` (troque pelo seu
   `PUBLIC_URL`) enviando o segredo no header `X-Webhook-Secret`
   ou assinatura `X-Signature: sha256=<HMAC-SHA256 do corpo>`.
   Sem `PIX_WEBHOOK_SECRET` o webhook fica desligado (503);
   segredo errado é recusado (403) — fail-closed.
3. Contrato genérico esperado da API (JSON, `Authorization:
   Bearer <PIX_API_TOKEN>`): `POST {PIX_API_URL}/charges` com
   `{txid, amount_cents, description, due_date, patient_name,
   budget_id, webhook_url}` devolvendo `{id, status, payload}`
   (copia-e-cola); `GET {PIX_API_URL}/charges/{id}` devolvendo
   `{status}` (`paid` baixa); webhook `POST /webhooks/pix` com
   `{txid ou id, status: "paid", amount_cents, endToEndId}`.
   Se o seu provedor usa outro formato, é preciso um adaptador —
   fale com quem mantém o código antes de contratar.
4. Teste com uma cobrança de valor baixo: pague, confira a baixa
   automática no financeiro e a auditoria. Webhook repetido não
   duplica o recebimento; valor divergente é recusado (409).

### Conciliação de recebimentos (OFX/CSV)

**Conciliação** (só admin/financeiro): importe o extrato do banco
em OFX ou CSV com cabeçalho `data;descricao;valor` (valor com sinal
ou sufixo `D`/`C`). Reimportar o mesmo arquivo não duplica. Para
cada crédito pendente o sistema sugere casamentos por valor, data e
descrição (cobrança Pix pendente, orçamento com saldo ou
recebimento já registrado); **Confirmar casamento** baixa/vincula o
pagamento, **Ignorar** tira da lista (dá para reabrir). O topo
mostra o relatório de pendentes/conciliados/ignorados.

### NFS-e — fila manual ou provedor agregador

1. Fila manual (sem contratar): **NFS-e → Enfileirar** a partir de
   um pagamento/orçamento (tomador, serviço, valor, ISS %). Emita no
   portal da prefeitura e registre o número em **Registrar manual**.
   Configure os padrões no `.env`: `NFSE_ISS_PERCENT`,
   `NFSE_SERVICE_CODE` (item da lista de serviços),
   `NFSE_MUNICIPALITY_CODE` (código IBGE), 
   `NFSE_SERVICE_DESCRIPTION`.
2. Provedor agregador: preencha `NFSE_PROVIDER`, `NFSE_API_URL`,
   `NFSE_API_TOKEN`, mais os dados fiscais da clínica
   `NFSE_CLINIC_CNPJ` e `NFSE_CLINIC_MUNICIPAL_REGISTRATION`
   (inscrição municipal) e os padrões acima. Contrato genérico
   (JSON, Bearer): `POST {NFSE_API_URL}/invoices` devolvendo
   `{id, status, number, verification_code, pdf_url}`;
   `GET {NFSE_API_URL}/invoices/{id}`; `POST
   {NFSE_API_URL}/invoices/{id}/cancel`. Status acompanhados:
   pendente → enviada → autorizada (ou erro, com **Reenviar**), e
   cancelada. Agregadores reais têm formatos próprios — confirme o
   contrato/adaptador antes de contratar; a alíquota de ISS e o
   código de serviço devem ser validados com a contabilidade.

### Assinatura eletrônica / aceite registrado

**Assinaturas**: crie o documento (termo de consentimento a partir
do modelo, orçamento ou texto livre), copie o link de uso único
(expira em `SIGNATURE_LINK_DAYS` dias, padrão 7) e envie ao
paciente. Na página pública ele lê o documento, vê o hash SHA-256,
digita nome/CPF e aceita; ficam registrados nome, CPF, data/hora,
IP e navegador, com trilha de auditoria. Link usado/expirado/
cancelado não aceita novo aceite; **Gerar novo link** invalida o
anterior. Atenção: no modo interno isso é **aceite eletrônico
registrado, não assinatura qualificada ICP-Brasil** (está escrito
no documento e na tela) — valide o modelo do termo com o
responsável técnico.

Provedor externo de assinatura: preencha `SIGNATURE_PROVIDER`,
`SIGNATURE_API_URL`, `SIGNATURE_API_TOKEN`. Contrato genérico
(JSON, Bearer): `POST {SIGNATURE_API_URL}/documents` com título,
conteúdo, hash e dados do assinante, devolvendo `{id, sign_url}` —
o link do provedor aparece na tela do documento. Se o provedor
falhar, o link de aceite interno é gerado mesmo assim e o erro fica
registrado. O retorno de status do provedor (webhook) ainda não é
automático: confira no provedor e, se preciso, cancele/reemita aqui.

## Convênio sem glosa evitável (Bloco 3)

Operadoras, tabela TUSS, elegibilidade/autorização, guia GTO/TISS
com validação pré-envio, lote, retorno, glosa/recurso e baixa do
recebimento. Menu **Convênios** (admin/financeiro/recepção; cadastro
de operadora/tabela, baixa, glosa e importação de retorno são só
admin/financeiro; prontuário continua só dentista/admin).

### Ativação (sem contratar nada)

1. Preencha no `.env` os dados do prestador que vão no XML:
   `CLINIC_CNES`, `INSURANCE_PROVIDER_CRO`,
   `INSURANCE_PROVIDER_CRO_UF`, `INSURANCE_PROVIDER_NAME` (e
   `CLINIC_CNPJ` se ainda não houver `NFSE_CLINIC_CNPJ`). Sem
   CNES/CRO a validação pré-envio barra a guia — de propósito.
2. Suba o app (`docker compose up -d --build`) e cadastre cada
   operadora em **Convênios**: nome, registro ANS, **código do
   prestador na operadora** (o código da clínica no contrato),
   prazos (validade da autorização, envio da guia, recurso de
   glosa), se exige autorização prévia, carências e documentos
   exigidos.
3. Cadastre a **tabela de procedimentos** de cada operadora
   (código TUSS × valor do contrato), um a um ou importando CSV
   `codigo_tuss;descricao;valor`. É contra ela que a validação
   confere código fora da tabela e valor divergente.
4. Vincule o paciente à operadora no cadastro (operadora,
   carteirinha, validade, plano) e, se quiser, o orçamento/atendimento
   (itens do orçamento ganharam campo de código TUSS).

### Dia a dia

- **Elegibilidade/autorização** (**Convênios → Autorizações**): sem
  API, verifique/solicite no portal ou telefone da operadora e
  registre resultado, protocolo, número da guia/senha e validade.
  Autorização vencendo/vencida aparece em alerta (janela
  `INSURANCE_ALERT_DAYS`, padrão 7 dias; o menu mostra a contagem).
- **Guia** (**Convênios → Guias**, ou botão "Gerar guia de convênio"
  no orçamento): nasce do orçamento/atendimento autorizado (itens
  copiados com TUSS) ou manual. **Validar pré-envio** aponta, em
  linguagem acionável: sem autorização (quando a operadora exige),
  autorização vencida/negada, código fora da tabela, valor
  divergente da tabela, carteirinha ausente/vencida, prazo de envio
  vencido, operadora sem registro ANS/código do prestador e
  CNES/CRO não configurados. Guia com erro não fecha lote nem é
  enviada.
- **Lote** (**Convênios → Lotes**): até 100 guias da mesma
  operadora, numeração automática. Fechar valida todas; depois
  baixe o **XML TISS** (`mensagemTISS/loteGuias/guiaOdontologia`,
  versão em `TISS_VERSION`), envie no portal/API da operadora e
  registre o protocolo de envio aqui.
- **Retorno**: importe o arquivo simplificado da operadora ou
  registre manualmente. Formatos aceitos — CSV com cabeçalho
  `guia;status;valor_pago;protocolo;motivo_glosa_codigo;motivo_glosa;valor_glosa`
  (guia = número da guia do prestador) ou XML
  `<retorno><guia numero="" status="" valorPago="" protocolo=""><glosa codigo="" valor="" motivo=""/></guia></retorno>`.
  A importação baixa o recebimento no financeiro (forma "Convênio",
  vinculado ao orçamento), cria as glosas com prazo de recurso e
  não duplica ao reimportar o mesmo arquivo. Recebimento também
  pode ser baixado manualmente na tela da guia (admin/financeiro).
- **Glosas e recursos** (**Convênios → Glosas**): valor, código do
  motivo ANS, data da notificação e prazo de recurso (calculado
  pelo prazo da operadora, editável), com alerta de prazo
  próximo/vencido. Recurso com texto, protocolo, envio e resultado;
  recurso deferido com valor recuperado baixa o recebimento no
  financeiro.

### API de convênio (opcional)

Se um dia houver uma API/agregador de elegibilidade/autorização,
preencha `INSURANCE_API_URL` e `INSURANCE_API_TOKEN` (só no `.env`
do servidor). Contrato genérico esperado (JSON, `Authorization:
Bearer <INSURANCE_API_TOKEN>`): `POST {INSURANCE_API_URL}/eligibility`
com `{operator_ans, card_number, patient_name, patient_cpf}`
devolvendo `{eligible, protocol, details}`; `POST
{INSURANCE_API_URL}/authorizations` com `{operator_ans,
card_number, patient_name, tuss_code, description, quantity,
budget_id}` devolvendo `{id, status, guide_number, protocol,
valid_until}`; `GET {INSURANCE_API_URL}/authorizations/{id}` para
consultar status. Operadoras/portais reais têm formatos próprios
(webservice TISS com certificado, por exemplo) — confirme o
contrato/adaptador antes de contratar; sem API, o fluxo manual
registrado funciona inteiro.

### Limitações do Bloco 3

- O XML segue a estrutura TISS odontológica sintetizada
  (cabeçalho, lote, guiaOdontologia, procedimentos TUSS, total,
  hash MD5 no epílogo), mas **não foi validado contra o XSD de
  nenhuma operadora real**: antes do primeiro envio de verdade,
  confira com a operadora a versão acordada (`TISS_VERSION`),
  códigos de domínio (tipo de atendimento/faturamento, tabela 22)
  e campos condicionais (situação inicial/odontograma, anexos).
  O envio em si continua sendo pelo portal/API da operadora — o
  sistema gera o arquivo e registra protocolo/retorno.
- Elegibilidade/autorização por API usam contrato genérico
  documentado; nenhum provedor/portal real foi testado.
- A tabela TUSS é a que a clínica cadastrar/importar: o sistema
  não baixa tabela oficial nem reajustes automaticamente.
- Glosa/recurso são controle interno (texto e prazos); o recurso
  em si é enviado pelo canal da operadora.


## CRM (Bloco 4)

Funil de orçamentos, recall/resgate consentido e lista de espera da
agenda, reaproveitando o WhatsApp existente (Cloud API > gateway QR >
simulado, opt-out e guardrails: sem diagnóstico, sem preço fechado,
urgência/humano sempre oferecidos). Menu **CRM** (recepção/admin
operam; dentista vê só o funil dos orçamentos vinculados a ele;
financeiro não opera CRM).

### Funil de orçamentos (**CRM → Funil**)

- Etapas fixas: **Novo → Contatado → Negociação → Aprovado**, com
  **Perdido** (motivo obrigatório: preço, sem resposta, fez em outro
  lugar, adiou, convênio não cobriu, medo/desconforto, outro + texto
  livre) e **Concluído**. O status antigo do orçamento continua
  existindo e anda junto (rascunho=novo, apresentado=contatado/
  negociação, aprovado=aprovado/concluído, recusado/expirado=perdido),
  então guia de convênio, Pix e assinatura não mudam. Orçamentos
  antigos ganham a etapa do status na primeira subida.
- Quadro por etapa com quantidade e **valor total**, tempo parado na
  etapa e alerta de orçamento parado há mais de
  `CRM_STALE_BUDGET_DAYS` (menu mostra a contagem junto com tarefas
  vencidas). Mover etapa também na tela do orçamento.
- Orçamento ganhou **dentista responsável** e **origem** (balcão,
  WhatsApp, indicação, Instagram, convênio, recall, outro) — preencher
  na criação ou na tela do orçamento é o que alimenta a conversão.
- **Tarefas/follow-up** com responsável e vencimento (no funil ou no
  orçamento); atrasadas ficam em destaque.
- **Conversão** por período (padrão últimos 90 dias), por dentista e
  por origem: quantos orçamentos chegaram a aprovado/concluído
  (histórico de etapas) e o valor convertido.

### Recall/resgate consentido (**CRM**)

- Segmentos calculados: última visita há mais de `CRM_RECALL_MONTHS`
  meses sem consulta futura; orçamento aprovado sem agendar;
  orçamento parado no funil; faltou nos últimos `CRM_NO_SHOW_DAYS`
  dias e não remarcou; aniversário nos próximos `CRM_BIRTHDAY_DAYS`
  dias. A tela mostra, por segmento, quantos **podem receber**
  (consentimento de contato registrado + sem opt-out + com telefone)
  e quantos estão bloqueados — a base de consentimento aparece, não
  some.
- Campanha de WhatsApp com **mensagem modelo editável** (`{nome}`,
  `{clinica}`; o sistema recusa preço fechado com `R$` na mensagem),
  **limite de envio** (`CRM_CAMPAIGN_MAX`) e **registro por
  paciente**: enviado/simulado/bloqueado (com motivo)/falhou, depois
  respondeu/agendou/converteu — marcados automaticamente quando o
  paciente responde, agenda ou aprova orçamento dentro de
  `CRM_RECALL_RESPONSE_DAYS`, ou corrigidos manualmente na campanha.
  Métrica de retorno: % de resposta e de agendamento por campanha.
- **Nunca envia** para quem está sem consentimento ou em opt-out
  (fica bloqueado com registro). Sem credencial WhatsApp, registra
  como **simulado** e nada sai. Na Cloud API fora da janela de 24h,
  só sai com template de recall aprovado em
  `WHATSAPP_TEMPLATE_RECALL`; sem ele, bloqueia com o motivo (o
  gateway QR de teste não tem janela, mas continua sendo só
  teste/uso interno).

### Lista de espera da agenda (**CRM → Lista de espera**)

- Paciente entra com dentista (opcional), procedimento, janela de
  datas, período preferido (manhã/tarde/noite/qualquer), prioridade
  e a confirmação de que pediu para ser chamado para encaixe.
- Ao **cancelar uma consulta futura** (na agenda ou pelo WhatsApp),
  o sistema sugere os candidatos compatíveis (dentista, janela,
  período, procedimento; prioridade e tempo de espera ordenam) e
  oferece o horário por WhatsApp aos primeiros
  `CRM_WAITLIST_OFFER_LIMIT`, com validade de
  `CRM_WAITLIST_OFFER_HOURS` horas. Sem consentimento de encaixe,
  opt-out ou fora da janela da Cloud API, a oferta fica registrada
  como bloqueada e a recepção confirma manualmente.
- O paciente responde **ACEITAR ENCAIXE** (cria o agendamento
  confirmado, sai da lista e encerra as outras ofertas do horário)
  ou **RECUSAR ENCAIXE** (segue na lista); a recepção também confirma
  ou recusa manualmente na tela. Oferta vencida expira ao abrir o
  CRM, ao responder no WhatsApp ou pelo cron
  `docker compose exec app python app.py crm-expirar-ofertas`.
  Registro completo em ofertas/auditoria/exportação.

### Limitações do Bloco 4

- Etapas do funil são fixas (prazos/limites são por variável de
  ambiente); renomear/criar etapa é mudança de código, de propósito,
  para a conversão não quebrar.
- Segmento é fotografia do momento do envio; não há campanha
  agendada/recorrente nem régua automática de follow-up (a tarefa é
  manual, o alerta é visual no menu/telas).
- Conversão do recall é por janela de dias e último envio: se o
  paciente agenda/aprova por outro motivo dentro da janela, conta
  para a campanha — é métrica operacional, não prova de causa.
- Oferta de encaixe para vários pacientes é por ordem de resposta;
  quem perde volta para a lista automaticamente. Fora da janela de
  24h da Cloud API não há template de encaixe neste bloco (recepção
  confirma manualmente).
- Texto padrão de recall e prazos são ponto de partida: a clínica
  precisa aprovar os textos e definir os prazos finais (ver
  `docs/roadmap-achados.md`, Bloco 4).


## Clínico (Bloco 5)

Odontograma visual e anexos no prontuário, nas abas **Prontuário /
Odontograma / Anexos** da tela do paciente. Acesso **só dentista e
admin** (decisão restritiva: é dado clínico, igual ao prontuário —
recepção e financeiro recebem 403 também na leitura). Tudo auditado
(visualizar/registrar/anular odontograma, anexar/visualizar/baixar/
excluir anexo).

### Odontograma (**Prontuário → Odontograma**)

- Dentição **permanente (FDI 11–48)** ou **decídua (51–85)**,
  alternável na tela; desenho em SVG gerado no servidor, sem CDN.
  Clique numa face (V/L/M/D/O-I) para selecioná-la ou no número para
  o dente inteiro; sem JavaScript, use o seletor de dente + caixas
  de face do formulário.
- Condições: hígido, cárie, restauração, selante, fratura,
  endodontia, coroa, prótese, implante, ausente, extração indicada,
  resto radicular, incluso/impactado e outro — cada uma com cor no
  desenho e na legenda. Ausente/extração indicada ganham um X.
- Etapa do lançamento: **condição atual**, **planejado** (contorno
  tracejado; não muda o estado atual) ou **executado** (passa a ser
  o estado). Planejado/executado pedem o texto do procedimento e
  podem vincular um **orçamento do paciente**.
- O estado atual é **derivado do histórico**: vale o lançamento
  vigente mais recente por dente/face. Correção é **anular com
  motivo** e lançar de novo — nada é editado/apagado, e o histórico
  por dente mostra quem/quando/o quê (inclusive anulados, riscados).
- Botão **Imprimir** gera a folha do odontograma (cabeçalho com
  paciente/dentição/data, desenho, legenda e histórico) pelo
  imprimir do navegador.

### Anexos do prontuário (**Prontuário → Anexos**)

- Upload de **JPG, PNG, WebP, PDF ou DICOM (.dcm)**, até
  `ATTACHMENT_MAX_MB` (padrão 20 MB). A validação confere extensão
  **e** conteúdo (magic bytes): executável renomeado não entra.
  DICOM precisa do formato padrão com preâmbulo `DICM` — arquivo cru
  de sensor sem preâmbulo é recusado; exporte do software do sensor
  em DICOM padrão ou JPG/PNG.
- Categoria (foto/radiografia/documento/exame/outro), descrição,
  dente FDI opcional e vínculo opcional a uma evolução (na lista de
  evoluções, "anexar arquivo" já pré-seleciona).
- O arquivo fica em `ATTACHMENTS_DIR` (fora de `static/`), com nome
  aleatório e SHA-256 gravado; não existe URL pública nem
  adivinhável — abrir/baixar passa sempre pela rota autenticada
  (dentista/admin), com `nosniff` e sem cache compartilhado.
  Miniatura na lista: se o Pillow estiver instalado no ambiente, é
  gerada uma miniatura; sem ele (padrão, sem dependência nova), a
  lista mostra o original reduzido por CSS.
- **Exclusão é lógica e auditada**: some da lista/download, mas o
  binário permanece no disco para recuperação; purga definitiva é
  manual no servidor, fora do sistema.
- A exportação (`/exportar`) traz `odontograma.csv` completo e
  `anexos_metadados.csv` **só com metadados** (sem binário e sem o
  nome armazenado; o SHA-256 permite conferir a cópia).

### ⚠️ Backup do volume de anexos (obrigatório)

Os arquivos anexados **não estão no banco** nem na exportação CSV.
No Docker Compose eles vivem no volume **`clinica_anexos`**
(`/app/dados/anexos`). O backup precisa copiar **banco + volume de
anexos juntos**, senão uma restauração traz os metadados (nome,
hash, vínculo) sem os arquivos. Exemplo manual no servidor:

```bash
# banco (como já é feito) + volume de anexos no mesmo carimbo
docker compose exec -T db pg_dump -U clinica clinica | gzip > backups/clinica-$(date +%F-%H%M).sql.gz
docker run --rm -v clinica_anexos:/anexos:ro -v "$PWD/backups:/destino" \
  alpine tar czf /destino/anexos-$(date +%F-%H%M).tar.gz -C /anexos .
```

Confira o nome real do volume com `docker volume ls` (o Compose
prefixa o nome do projeto). Incluir o volume no
`deploy/backup-db.sh` automatizado é pendência registrada em
`docs/roadmap-achados.md` (Bloco 5) — até lá, rode o comando acima
junto ao backup do banco.

### Limitações do Bloco 5

- Sem visualizador DICOM no navegador: DICOM baixa para abrir no
  software do sensor/visualizador da clínica. Sem edição de imagem,
  medidas ou contraste de radiografia.
- Sem Pillow (padrão), a "miniatura" é o arquivo original reduzido
  por CSS — foto grande pesa na abertura do prontuário. Instalar
  Pillow no ambiente ativa miniaturas de verdade sem mudar código.
- Odontograma é registro clínico, não plano de tratamento completo:
  não gera orçamento automaticamente a partir do planejado (o
  vínculo é manual, por orçamento já existente), não tem faces
  compostas pré-definidas (ex.: MOD) nem notação de raízes/canais.
- Exclusão lógica não apaga o binário: o disco só libera espaço com
  purga manual no servidor.

## Preços, POPs, BI e IA assistiva (Bloco 6, final)

### Pesquisa de preços dentro do software (**Preços**, admin/financeiro)

- **Histórico por produto** ligado ao estoque QR: cada observação
  guarda preço, frete, fornecedor/representante, data, validade, URL
  e origem (manual, **cotação de representante**, importação CSV ou
  coleta de fonte cadastrada). O **preço da última compra** vem do
  lote mais recente (com custo) e a média, de todos os lotes.
- **Painel de oportunidades**: melhor preço observado fresco (últimos
  `PRICE_OBSERVATION_MAX_AGE_DAYS`, padrão 90, sem validade vencida)
  pelo menos `PRICE_OPPORTUNITY_THRESHOLD_PERCENT` (padrão 10%) abaixo
  da última compra, com queda % vs última compra e vs média, economia
  por unidade e o saldo/mínimo. Marque **Aproveitei** ou **Ignorar**
  (sai do painel; reabrir volta para "nova").
- **Alerta de estoque mínimo com melhor preço conhecido** também na
  tela de Estoque e no BI.
- **Importação CSV** (`;`): `produto;preco;fornecedor;data;url;frete;validade`
  (produto pelo nome exato ou id; linhas erradas são listadas e não
  entram).
- **Coleta automática web — desligada por padrão e por fonte.** Cadastre
  a fonte (produto, URL, regex opcional com grupo 1 = preço; sem regex
  usa o primeiro "R$ …" da página). Só coleta se a fonte estiver
  **ativa E com os termos confirmados** na tela (a clínica confirma que
  os termos daquela fonte permitem consulta automática — respeite
  robots/termos de cada site; na dúvida, não ative e registre manual).
  Coleta manual em **Coletar agora** ou em lote pelo cron:
  `docker compose exec app python app.py precos-coletar`
  (timeout `PRICE_COLLECT_TIMEOUT`, padrão 10 s; erro fica registrado
  na fonte; URL local/privada é recusada).

### POPs/checklists embutidos (**POPs**, todos os perfis leem)

- Biblioteca das **13 áreas** (implantodontia + 12) em `pops/`
  (Markdown + `indice.json`, vai na imagem Docker; **sem .docx**).
  Atualizar após revisão: `python3 scripts/importar_pops.py <pasta-fonte>`
  (copia os `protocolos-*-pop.md` e indexa os nomes dos Word).
- ⚠️ **Status visível em todas as telas: minuta aguardando validação e
  assinatura do responsável técnico (RT)** — não é protocolo aprovado;
  as marcações `[DECISÃO RT]` seguem em aberto.
- Busca na biblioteca, leitura do texto completo por área, seções,
  **modelos/formulários listados** (do texto e dos Word individuais) e
  **checklists executáveis**: iniciar (com paciente/atendimento
  opcionais), marcar itens com responsável e observação por item,
  salvar, concluir (pendência exige justificativa) ou cancelar.
  Concluir **com paciente** (só dentista/admin) registra a execução
  como **evolução no prontuário** + auditoria; checklist de rotina sem
  paciente pode ser concluído pela recepção.

### BI e alertas acionáveis (**BI**)

- Faltas/no-show 90 dias (taxa e lista), orçamentos parados no funil,
  conversão do funil por etapa, ocupação da agenda 7/30 dias
  (minutos ÷ 8h/dia útil/dentista — aproximação), recall devido.
- Admin/financeiro veem também: glosas a vencer/vencidas, autorizações
  vencendo, estoque mínimo com melhor preço, lotes vencendo
  (`BI_EXPIRY_DAYS`), oportunidades de preço e **fluxo de caixa
  30/60/90** (recebido no período, a receber de orçamentos aprovados
  menos recebimentos vinculados, convênio pendente das guias).
- Cada alerta tem **link de ação** (ficha, orçamento, guia, preços,
  financeiro, CRM…). **Dentista vê só o seu** (atendimentos,
  orçamentos e pacientes dele; sem financeiro/convênio/estoque);
  recepção não acessa o BI.

### IA assistiva com revisão humana (**IA assistiva**)

- Três rascunhos: **evolução** a partir das notas digitadas pelo
  dentista (tela IA ou prontuário), **resumo de conversa WhatsApp** e
  **triagem sugerida** (botões na tela da conversa).
- ⚠️ **Nunca autônomo**: nada é enviado ao paciente, diagnosticado ou
  gravado sem um humano **revisar, editar e aprovar** marcando a
  confirmação de revisão. Evolução aprovada vira evolução no
  prontuário; triagem aprovada atualiza a demanda; resumo aprovado
  fica só registrado. Rejeitar não aplica nada.
- **Desligada sem chave**: sem `AI_API_URL`/`AI_API_KEY`/`AI_MODEL` no
  `.env`, a tela avisa e usa um **modelo local simples** (template que
  estrutura o que foi digitado / regras de intenção na triagem, sem
  inventar conteúdo). Para ativar, configure um provedor
  **OpenAI-compatível** (`AI_PROVIDER`, `AI_API_URL` base,
  `AI_API_KEY` só no servidor, `AI_MODEL`, `AI_TIMEOUT`): o sistema
  chama `POST {AI_API_URL}/chat/completions`. O conteúdo das notas/
  conversa é enviado ao provedor — avalie LGPD/contrato antes de
  ativar com dado real de paciente.
- Uso auditado (gerar/aprovar/rejeitar, provedor/modelo/fallback) e a
  **chave nunca é gravada** no banco, na auditoria nem na exportação.
  Rascunho é do autor (admin vê todos); financeiro não acessa.

A exportação (`/exportar`) ganhou `precos_fontes.csv`,
`precos_observacoes.csv`, `pop_checklists.csv`,
`pop_checklist_itens.csv` e `ia_rascunhos.csv` (sem chave de IA).

### Limitações do Bloco 6

- Coleta web é um extrator simples (regex/primeiro "R$"): site com
  JavaScript, login, captcha ou preço por apresentação/quantidade
  exige registro manual/CSV ou ajuste da regex — e sempre respeitando
  os termos da fonte. Não compara marca/apresentação sozinho: confira
  se o preço é do mesmo item antes de aproveitar.
- POPs embutidos são as minutas atuais; checklist concluído registra
  a execução, mas não substitui a validação/assinatura do RT nem o
  treinamento da equipe. Modelos Word continuam fora do sistema
  (só listados).
- BI é operacional (sem contas a pagar, vencimento de parcelas nem
  DRE): "a receber" é o total aberto de aprovados e a ocupação usa
  capacidade aproximada de 8h/dia útil.
- IA pode errar/inventar mesmo com prompt restritivo: a revisão humana
  é a barreira — não aprove sem ler. Sem chave, o template local não
  resume de verdade, só estrutura.

## Perfis

- **admin**: tudo, inclusive usuários
- **recepção**: pacientes (cadastro), agenda, orçamentos, CRM completo
  (funil, tarefas, campanhas de recall, lista de espera), baixa de
  estoque, cobranças Pix, assinaturas e convênios (elegibilidade,
  autorização, guias e lotes; não cadastra operadora/tabela, não
  baixa recebimento nem importa retorno; não vê financeiro,
  conciliação, NFS-e, prontuário, odontograma nem anexos); lê POPs,
  executa checklist de rotina (com paciente só dentista/admin conclui)
  e gera rascunho de IA de WhatsApp; não vê Preços nem BI
- **dentista**: agenda, pacientes, prontuário/evolução,
  odontograma e anexos clínicos, orçamentos,
  funil do CRM só dos orçamentos vinculados a ele (não move etapa,
  não vê campanha/lista de espera), baixa de estoque, POPs/checklists
  (conclui com paciente), BI só dos dados dele e IA assistiva
  (rascunho de evolução/resumo/triagem com aprovação dele)
- **financeiro**: financeiro, Pix, conciliação, NFS-e, assinaturas,
  convênios completo (operadoras/tabelas, baixa, glosas/recursos),
  estoque completo (produto/entrada), orçamentos (não vê prontuário,
  odontograma, anexos nem CRM), pesquisa de preços/oportunidades,
  leitura de POPs e BI financeiro (não acessa IA assistiva)

Dentistas são usuários com perfil `dentista` (criados em Usuários);
são eles que aparecem na agenda.

## Limitações deste incremento

- Sem Instagram e prospecção de novos clientes ainda (resgate de
  carteira/recall consentido entrou no Bloco 4; base de
  conversas/oportunidades já preparada)
- Interação natural por regras/intenções em pt-BR; LLM é ponto de
  extensão opcional desligado (`whatsapp.py: llm_reply`)
- Sem prescrição/atestado (odontograma visual e anexos de
  imagem/raio-X entraram no Bloco 5)
- Pesquisa de preços é por observação/fonte cadastrada (coleta web
  desligada por padrão, sem comparador automático de marca/
  apresentação); sem contas a pagar, parcelas/inadimplência nem DRE
  (BI é operacional)
- Pix manual não tem confirmação automática do banco; provedores
  Pix/NFS-e/assinatura usam contrato HTTP genérico documentado —
  provedor real com formato próprio exige adaptador
- Aceite eletrônico interno não é assinatura qualificada ICP-Brasil;
  status de assinatura em provedor externo não volta por webhook
- Sem Alembic: tabelas novas via `create_all` e colunas novas via
  migração leve idempotente na subida; backup antes de atualizar
- Leitura de QR pela câmera depende do navegador (Chrome/Android com
  BarcodeDetector); leitor USB e digitação do código sempre funcionam
