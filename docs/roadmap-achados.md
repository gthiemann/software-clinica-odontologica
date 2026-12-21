# Roadmap — achados e self-tests

Registro por bloco do que foi implementado, como foi testado
(self-test a cada avanço), bugs achados/corrigidos, decisões,
limitações e pendências. Atualizar a cada bloco entregue.

## Bloco 1 — Segurança/base (2026-12-20)

### Achado inicial

- Base: `main` no commit `253ae9a` do repo
  `gthiemann/software-clinica-odontologica` (Flask/SQLAlchemy,
  `app.py` monolítico com 1794 linhas, `whatsapp.py`, `templates/`,
  `tests/`).
- Suíte inicial: **25 testes passando** (pytest, SQLite temporário).
- As imagens binárias do site não vieram na sincronização local
  desta cópia de trabalho — **não apagar do repositório**; `site/` e
  `whatsapp_gateway/` não foram tocados neste bloco.
- Já existiam e foram reaproveitados: `AuditLog` (cobertura parcial,
  sem tela), limite de login no banco, `session_version`, QR com
  `segno`, migração leve `_ensure_columns`, `deploy/backup-db.sh`
  (dump local diário com retenção fixa de 30 dias, sem cópia
  externa, sem criptografia e sem teste de restauração).

### Implementado

1. **Backup externo automatizado e testado**
   - `deploy/backup-db.sh` estendido: retenção configurável
     (`BACKUP_RETENTION_DAYS`), pasta local configurável
     (`BACKUP_DIR`), cópia externa por `BACKUP_EXTERNAL_DEST`
     (pasta local/montada via `cp` ou `usuario@host:/caminho` via
     `rsync`/`scp` com a chave SSH do servidor, sem credencial no
     código), criptografia opcional por env (GPG com chave pública
     `BACKUP_GPG_RECIPIENT` ou openssl AES-256 com frase-senha em
     arquivo `chmod 600` `BACKUP_ENCRYPTION_PASSPHRASE_FILE`; com
     criptografia só o arquivo cifrado fica em disco), checksum
     `.sha256` ao lado, `gzip -t` de conferência, trava `flock`
     contra execuções simultâneas, aviso quando não há destino
     externo. `--instalar` agenda o cron (`BACKUP_CRON_SCHEDULE`,
     padrão 03:12 diário).
   - Novo `deploy/testar-restauracao.sh`: confere checksum,
     descriptografa (`.enc`/`.gpg`), restaura num banco temporário
     `clinica_restore_test_*` no contêiner do PostgreSQL, imprime
     contagens das tabelas principais e apaga o banco temporário
     (`--manter` para inspeção). Nunca escreve no banco de produção.
   - README: seção "Segurança (Bloco 1)" com passo a passo
     (configurar, rodar, cron, testar restauração, restauração de
     emergência) e variáveis novas na tabela e no `.env.example`.
2. **2FA TOTP por usuário** (stdlib: `hmac`/`hashlib`/`base64`,
   RFC 6238, sem dependência nova)
   - Ativação em **Minha conta** (`/minha-conta`): confirma senha,
     QR `otpauth://` via `segno` + segredo manual mostrados só
     durante a ativação (segredo fica na sessão até confirmar com
     um código válido; ativação abandonada não grava nada).
   - 8 códigos de recuperação de uso único, mostrados uma vez,
     guardados só como hash SHA-256; regeneráveis e desativação do
     2FA exigem senha + código.
   - Login com 2FA ativo pede o segundo fator em `/login/2fa`
     (sessão só nasce depois; pendência expira em 5 min; falhas
     contam no mesmo limite de 8/10 min; mesmo código TOTP não
     entra duas vezes — antirreplay por contador).
   - Admin reseta o 2FA de outro usuário em **Usuários → Resetar
     2FA** (auditado, sessões da pessoa encerradas).
   - Colunas novas em `users` via migração leve idempotente
     (`totp_secret`, `totp_enabled`, `totp_enabled_at`,
     `totp_recovery_hashes`, `totp_last_counter`), compatível com
     PostgreSQL e SQLite.
3. **Auditoria ampliada**
   - `AuditLog` ganhou coluna `details` (migração leve) e índices
     (`created_at`, `user_id`, `action`, `entity`).
   - Cobertura nova onde faltava, sem duplicar a existente: login
     (com/sem 2FA), falha de 2FA, logout, ativar/desativar/resetar
     2FA e gerar códigos de recuperação, visualizar paciente,
     visualizar financeiro, visualizar etiqueta de estoque,
     responder/automação/status de oportunidade no WhatsApp, envio
     de confirmação (individual e em lote), exportação; criação de
     usuário passou a registrar o id e o perfil.
   - Tela `/auditoria` só admin: filtros por usuário, ação (contém),
     entidade e período (datas locais de São Paulo convertidas para
     o UTC gravado), paginação de 50, horário exibido em
     America/Sao_Paulo.
4. **Exportação completa testada**
   - `GET /exportar` só admin gera `loddi-exportacao-AAAAMMDD-HHMM.zip`
     com CSVs (`;`, UTF-8 com BOM, valores em centavos, proteção
     contra fórmula de planilha): pacientes, anamnese, agenda,
     evoluções, orçamentos, itens, pagamentos, produtos, lotes e
     movimentos de estoque, resumo das conversas de WhatsApp (sem
     corpo das mensagens) e usuários (sem senhas/segredos de 2FA),
     mais `metadados.json` com contagens. Registrada em auditoria.
   - Menu ganhou Auditoria/Exportar dados (admin) e Minha conta.

### Self-tests (números)

- Novos: `tests/test_roadmap1_seguranca.py` com **9 testes**
  cobrindo TOTP (vetor da RFC 6238 + antirreplay), ativar 2FA,
  login com/sem código, código errado, replay, recuperação de uso
  único, reset pelo admin (e 403 para não-admin), desativar,
  auditoria (registro, filtros, paginação, 403 não-admin),
  exportação (zip válido relido com contagens, metadados, nenhum
  segredo no zip, só admin), backup externo criptografado +
  retenção + teste de restauração (docker simulado por stub) e
  migração leve em banco antigo sem as colunas novas (duas subidas).
- Suíte completa: **25 → 34 testes, todos passando**.
- Smoke HTTP via test client: **25/25 rotas** (login, dashboard,
  pacientes, prontuário, agenda, orçamentos, financeiro, estoque,
  WhatsApp, usuários, minha conta/senha, auditoria, exportar,
  ativação de 2FA e login com segundo fator) + servidor real
  subindo e respondendo `/saude` e `/login`.
- Scripts: `bash -n` nos dois; ramo GPG do backup exercitado à mão
  com chave descartável (cifrou, copiou para o externo e abriu);
  ramo openssl + cópia externa local + retenção + restauração
  cobertos pelo teste automatizado com stub do docker.
- Dockerfile conferido: copia `app.py`, `whatsapp.py`, `templates/`
  e `static/` — os templates novos entram por `templates/`, nenhum
  módulo Python novo foi criado, e `deploy/`/`docs/` não entram na
  imagem (correto: backup roda no servidor, fora do contêiner).
  Nenhuma alteração necessária.

### Bugs achados/corrigidos

- Nenhum bug pré-existente foi encontrado nos fluxos tocados; a
  suíte original seguiu verde sem ajustes nos testes antigos.
- Lacunas corrigidas (não eram bugs, era cobertura faltante):
  auditoria sem tela e sem registro de login/exportação/resposta
  de WhatsApp; backup sem cópia externa, sem criptografia e sem
  teste de restauração; criação de usuário auditada sem o id.

### Decisões

- TOTP implementado com a stdlib dentro do `app.py` (padrão
  monolítico atual), sem dependência nova; janela de ±1 período
  para relógio do celular, com antirreplay por contador.
- Segredo do 2FA só é gravado após confirmação com código válido;
  códigos de recuperação só como hash; exportação nunca inclui
  senhas, segredos de 2FA nem corpo de mensagens de WhatsApp.
- Ativar/desativar 2FA e reset pelo admin encerram as outras
  sessões (`session_version`), para o segundo fator valer de fato.
- Backup: um único script estendido em vez de um segundo script
  paralelo; destino externo e criptografia 100% por variável de
  ambiente; retenção remota não é apagada pelo script (evitar
  apagar arquivo em servidor de terceiros por engano).
- Exportação em CSV `;` + BOM para abrir direto no Excel pt-BR.

### Limitações

- Backup/restauração não foram exercitados contra o PostgreSQL de
  produção nem contra um destino externo real (sem acesso ao
  servidor nesta cópia): validados com stub do docker, openssl e
  GPG locais. O primeiro uso no servidor deve seguir o passo a
  passo do README e rodar `testar-restauracao.sh` na hora.
- Cópia externa remota (`rsync`/`scp`) depende da chave SSH já
  configurada no servidor para o destino; não há suporte a nuvem
  com credencial própria (S3 etc.) neste bloco.
- 2FA é opcional por usuário (não há imposição por perfil ainda);
  quem perde celular + códigos depende do reset por um admin.
- Auditoria registra visualizações de paciente/prontuário/financeiro
  e ações de escrita; não registra listagens (agenda, pacientes,
  estoque) nem o conteúdo alterado (antes/depois).
- Exportação é fotografia legível para portabilidade/LGPD; não é
  formato de reimportação e não substitui o backup do banco.

### Pendências de Guilherme

1. **Destino do backup externo**: definir para onde a cópia sai do
   servidor (pasta montada/mídia externa ou outro servidor via
   SSH), preencher `BACKUP_EXTERNAL_DEST` no `.env` do servidor,
   decidir a criptografia (frase-senha em arquivo ou GPG — guardando
   a cópia fora do servidor), rodar `bash deploy/backup-db.sh`,
   instalar o cron e rodar `bash deploy/testar-restauracao.sh`.
2. **Ativar o 2FA** em Minha conta para o admin e orientar a equipe
   (começando por quem acessa prontuário), guardando os códigos de
   recuperação fora do computador.
3. Conferir a tela `/auditoria` e baixar uma exportação de teste
   para validar o formato no Excel/planilha da clínica.

## Bloco 2 — Dinheiro/documento (2026-12-20)

### Achado inicial

- Base: Bloco 1 entregue, **34 testes passando**, `app.py` com
  2366 linhas. `site/` e `whatsapp_gateway/` não foram tocados.
- `Payment` existente é só recebimento já baixado (não há "conta a
  receber"): a cobrança Pix pendente e o saldo do orçamento passam
  a ser os "pagamentos em aberto" da conciliação.
- `docker-compose.yml` lista as variáveis do app uma a uma: sem
  acrescentar as novas lá, o `.env` não chegaria ao contêiner —
  acrescentadas (20 variáveis `PIX_*`/`NFSE_*`/`SIGNATURE_*`).
- `fmt_money` não tratava valor negativo (nunca houve): débito de
  extrato sairia "R$ -81,50" para −8050 centavos. Corrigido com
  teste de regressão.
- Havia um servidor de smoke esquecido do Bloco 1 escutando na
  porta 18099 com código antigo em memória (respondia `/saude` mas
  404 nas rotas novas); encerrado antes do smoke deste bloco.

### Implementado

1. **Pix** (`PixCharge`, telas `/pix`, `/pix/<id>`, pública
   `/cobranca/<txid>`, webhook `/webhooks/pix`)
   - Cobrança vinculada a paciente/orçamento (valor vazio = saldo
     do orçamento), vencimento, descrição, status
     pendente/paga/cancelada/erro (+ selo "vencida"), tela
     imprimível com QR (`segno`), copia-e-cola e link
     compartilhável (txid aleatório de 64 bits; a página pública
     mostra só clínica/valor/vencimento/QR).
   - **Manual**: BR Code EMV gerado localmente com `PIX_KEY` +
     `PIX_MERCHANT_NAME/CITY` (nome/cidade sem acento, 25/15
     caracteres, txid, valor, CRC16-CCITT-FALSE implementado na
     stdlib). Baixa por confirmação manual (admin/financeiro) ou
     conciliação.
   - **Provedor** (`PIX_PROVIDER/API_URL/API_TOKEN`): cliente HTTP
     genérico `provider_http_json` (urllib, JSON, Bearer, timeout
     `INTEGRATION_HTTP_TIMEOUT`) — `POST /charges`,
     `GET /charges/{id}` (consultar), reenviar em erro. Webhook
     **fail-closed**: sem `PIX_WEBHOOK_SECRET` → 503; segredo errado
     (`X-Webhook-Secret` ou HMAC `X-Signature: sha256=...`) → 403;
     valor divergente → 409 sem baixar; cobrança desconhecida →
     404. Baixa idempotente nos três caminhos (manual, webhook,
     conciliação/consulta): cria um único `Payment`, auditado.
2. **Conciliação** (`BankStatementEntry`, `/conciliacao`, só
   admin/financeiro)
   - Importação OFX (SGML, `STMTTRN/FITID`) e CSV com cabeçalho
     `data;descricao;valor` (sinal ou sufixo D/C), parse só com
     stdlib, limite de 5 MB. Fingerprint SHA-256 (com ocorrência no
     arquivo) impede duplicar ao reimportar o mesmo extrato sem
     fundir dois lançamentos idênticos do mesmo arquivo.
   - Casamento sugerido por valor/data/descrição (nome do paciente
     e txid/referência no extrato pontuam) contra cobrança Pix
     pendente, orçamento com saldo (parcial permitido) e
     recebimento já registrado ainda não conciliado (só vincula,
     sem duplicar). Confirmar baixa/vincula; ignorar/reabrir;
     relatório pendentes/conciliados/ignorados com totais.
     Candidatos montados uma vez por tela (sem N+1).
3. **NFS-e** (`NfseInvoice`, `/nfse`, só admin/financeiro)
   - Fila a partir de pagamento/orçamento: tomador (nome/CPF-CNPJ/
     e-mail, padrão do paciente), serviço, valor, ISS % configurável
     (guardado em bps, ISS em centavos calculado), código de
     serviço e município por env/formulário.
   - **Sem provedor**: fica pendente na fila manual; "enviar" avisa
     e não inventa envio; registro de número/código manual marca
     autorizada. **Com provedor** (`NFSE_PROVIDER/API_URL/TOKEN` +
     `NFSE_CLINIC_CNPJ`, `NFSE_CLINIC_MUNICIPAL_REGISTRATION`):
     `POST /invoices`, `GET /invoices/{id}`, `POST
     /invoices/{id}/cancel`, status
     pendente/enviada/autorizada/erro/cancelada, tentativas e
     retry. Cliente testado com mock (monkeypatch), sem rede.
4. **Assinatura eletrônica** (`SignableDocument`, `/assinaturas`,
   pública `/assinar/<token>`)
   - Termo de consentimento a partir de modelo, orçamento gerado
     dos itens/total, ou texto livre; hash SHA-256 do conteúdo;
     token de uso único guardado só como hash, expira em
     `SIGNATURE_LINK_DAYS` (padrão 7, máx. 30), link mostrado uma
     vez (gerar novo invalida o anterior), cancelamento.
   - Página pública mostra documento + hash + aviso de que é
     **aceite eletrônico registrado, não assinatura qualificada
     ICP-Brasil** (também no texto do documento); aceite com
     nome/CPF digitados (CPF validado por dígito verificador),
     registro de IP/data/hora/user-agent, trilha de auditoria na
     tela do documento. Reuso/expiração/cancelamento negados
     (410/404 conforme o caso).
   - **Provedor externo** (`SIGNATURE_PROVIDER/API_URL/TOKEN`):
     `POST /documents` devolve `sign_url`, exibido na tela; se o
     provedor falhar, o aceite interno é gerado mesmo assim e o
     erro fica registrado.
5. **Transversal**: menu e atalhos (orçamento → Pix/assinatura/
   NFS-e; financeiro → Pix/conciliação/NFS-e e "emitir NFS-e" por
   recebimento), auditoria em todas as ações novas, exportação
   ganhou `pix_cobrancas.csv`, `conciliacao_extrato.csv`,
   `nfse.csv` e `assinaturas.csv` (sem token do link, sem
   IP/user-agent), README com seção "Dinheiro/documento (Bloco 2)"
   e passo a passo de ativação, `.env.example` com as variáveis
   novas. Tabelas novas via `create_all` (migração leve idempotente
   existente; nenhuma coluna nova em tabela antiga). Nenhum módulo
   Python novo: Dockerfile inalterado (`app.py` + `templates/`
   já copiados).

### Self-tests (números)

- Novos: `tests/test_roadmap2_dinheiro.py` com **14 testes**:
  BR Code (vetor CRC-16/CCITT-FALSE `"123456789" → 29B1`, estrutura
  EMV, CRC do payload), cobrança manual + página pública + baixa
  manual idempotente, Pix sem configuração não cria cobrança,
  webhook (503 sem segredo, 403 segredo errado, baixa, replay
  idempotente, 409 valor divergente, assinatura HMAC), provedor Pix
  com mock (criar/consultar/baixar, erro 500 + retry), parse
  OFX/CSV + `fmt_money` negativo, conciliação (importar, reimportar
  sem duplicar, sugestão com motivos, confirmar baixando a
  cobrança, replay sem duplicar, ignorar/reabrir, CSV), perfis
  (recepção 403 em conciliação/NFS-e, 200 em Pix), NFS-e fila
  manual (enviar sem provedor fica pendente, número manual,
  cancelar), NFS-e provedor com mock (enviar→enviada,
  consultar→autorizada, cancelar no provedor, erro 422 + retry),
  assinatura (link, hash, token fora do banco, CPF inválido negado,
  aceite com IP/UA, reuso negado, disclaimer), expiração 410 +
  novo link invalidando o antigo + documento de orçamento,
  provedor de assinatura com mock + fallback interno, exportação
  com os CSVs novos e sem o token.
- Suíte completa: **34 → 48 testes, todos passando**.
- Smoke HTTP via test client: **30/30 rotas** (existentes: saúde,
  login, dashboard, pacientes, prontuário, agenda, orçamentos,
  financeiro, estoque, WhatsApp, usuários, minha conta/senha,
  auditoria, exportar; novas: Pix lista/detalhe/pública,
  conciliação, NFS-e, assinaturas lista/detalhe/pública, webhook
  Pix sem segredo → 503).
- Servidor real (`python app.py`, SQLite temporário): `/saude` 200,
  `/login` 200, `/pix` sem login → 302 para login, webhook sem
  segredo → 503.
- Migração: cópia do banco sem as 4 tabelas novas subiu duas vezes,
  criou `pix_charges`, `bank_statement_entries`, `nfse_invoices`,
  `signable_documents` e preservou os dados existentes.

### Bugs achados/corrigidos

- `fmt_money` com negativo (ver achado inicial) — corrigido.
- Sugestões de conciliação faziam uma consulta de saldo por
  orçamento **por lançamento** (N+1 quadrático numa tela de extrato
  mensal); candidatos agora são montados uma vez por requisição,
  com soma de pagamentos agrupada.
- Nenhum bug pré-existente nos fluxos antigos: a suíte do Bloco 1
  seguiu verde sem ajustes nos testes antigos.

### Decisões

- Tudo no `app.py` monolítico e só stdlib (urllib/re/hashlib),
  sem dependência nova, seguindo o padrão dos blocos anteriores.
- Contrato de provedor **genérico e documentado** (JSON + Bearer)
  em vez de fingir integração com um provedor específico: nenhum
  provedor foi contratado nem escolhido; provedor real com formato
  próprio exige adaptador (dito no README antes da contratação).
- "Pagamento em aberto" da conciliação = cobrança Pix pendente ou
  saldo de orçamento; recebimento já registrado casa por vínculo
  (sem duplicar), que é o fluxo do Pix manual confirmado na mão.
- Token de assinatura só como hash e link mostrado uma vez
  (regenerável), em vez de guardar o token em claro para reexibir.
- Página pública da cobrança usa o txid aleatório como link (ele
  já vai no payload que o paciente recebe) e expõe o mínimo.
- ISS guardado em basis points inteiros; valores sempre em
  centavos inteiros, como o restante do sistema.

### Limitações

- Pix manual não tem confirmação automática do banco (baixa manual
  ou conciliação); vencimento do BR Code estático é informativo —
  cobrança "vencida" continua pagável pelo QR.
- Nenhum provedor real foi testado (sem credencial/contratação):
  Pix/NFS-e/assinatura externos validados só com mock do cliente
  HTTP genérico. Reenviar NFS-e "enviada" pode duplicar no
  provedor se ele não deduplicar pelo `external_id` enviado.
- Status de assinatura feita no provedor externo não volta por
  webhook (conferir no provedor); aceite interno não é assinatura
  qualificada ICP-Brasil nem substitui validação jurídica do termo.
- Conciliação casa créditos com recebimentos; débitos só podem ser
  ignorados (sem contas a pagar neste bloco). CSV exige cabeçalho
  reconhecível; OFX de banco com formato exótico pode precisar de
  ajuste no parser. Upload limitado a 5 MB (413 acima disso).
- IP do aceite usa o primeiro `X-Forwarded-For` quando presente
  (atrás do proxy reverso); é registro declarativo, não prova
  forense. Modelo de termo de consentimento é ponto de partida e
  precisa de validação do responsável técnico por procedimento.

### Pendências de Guilherme

1. **Pix manual (sem contratar nada)**: informar/preencher no
   `.env` do servidor `PIX_KEY` (chave Pix da clínica),
   `PIX_MERCHANT_NAME` e `PIX_MERCHANT_CITY`, subir o app e testar
   uma cobrança de valor baixo pagando pelo próprio banco,
   conferindo nome/valor e a baixa manual/conciliação.
2. **Pix com baixa automática (opcional)**: decidir se contrata um
   provedor/PSP Pix e qual; com ele, preencher
   `PIX_PROVIDER/API_URL/API_TOKEN`, gerar `PIX_WEBHOOK_SECRET`,
   cadastrar o webhook `PUBLIC_URL/webhooks/pix` no provedor e
   confirmar se o formato dele bate com o contrato genérico do
   README (senão, adaptador antes de assinar).
3. **NFS-e**: dados fiscais validados com a contabilidade —
   alíquota de ISS (`NFSE_ISS_PERCENT`), código do serviço
   (`NFSE_SERVICE_CODE`), código IBGE do município
   (`NFSE_MUNICIPALITY_CODE`), CNPJ e inscrição municipal
   (`NFSE_CLINIC_CNPJ`, `NFSE_CLINIC_MUNICIPAL_REGISTRATION`); e
   decidir entre fila manual (portal da prefeitura) ou contratar
   agregador (`NFSE_PROVIDER/API_URL/API_TOKEN`, conferindo o
   contrato/adaptador).
4. **Assinatura**: validar o modelo do termo de consentimento com
   o responsável técnico (adaptar por procedimento) e decidir se o
   aceite interno basta ou se contrata provedor de assinatura
   (`SIGNATURE_PROVIDER/API_URL/API_TOKEN`), sabendo que o interno
   não é ICP-Brasil.
5. Testar a conciliação com um extrato real (OFX/CSV) do banco da
   clínica e conferir as sugestões de casamento com recebimentos
   de verdade antes de usar no fechamento do mês.
